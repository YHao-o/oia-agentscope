"""OpenSandbox 工具层桥接：将 OpenSandboxToolAdapter 包装为 agentscope FunctionTool。

提供 create_opensandbox_tools(adapter) 工厂函数，返回与
[Bash(), Read(), Write(), Edit(), Glob(), Grep()] 等价的 FunctionTool 列表，
供 AgentRegistry 透明使用。
"""
import hashlib
import logging
from typing import Optional

from agentscope.tool import FunctionTool
from agentscope.tool._response import ToolChunk, TextBlock

from app.services.opensandbox_adapter import OpenSandboxToolAdapter
from app.utils.event_serialization import sanitize_text

logger = logging.getLogger(__name__)

# 同一 Bash 命令连续执行的上限：达到后不再真正执行，只回喂提示
# （模型拿到空输出/无用输出时会原样重发同一条命令，ReAct 会一直打转）
MAX_CONSECUTIVE_SAME_BASH = 3


class _SameCommandBreaker:
    """Bash 同参连续调用熔断。

    记录上一次执行的 (command, timeout) 及输出：连续命中同一命令达到上限后
    直接返回提示与上次输出，逼模型换方式，避免单轮刷同一命令。
    """

    def __init__(self, max_repeat: int = MAX_CONSECUTIVE_SAME_BASH):
        self._max_repeat = max_repeat
        self._key = None
        self._count = 0
        self._last_output = ""

    def count(self, key) -> int:
        """记录一次调用，返回该命令连续被调用的次数（从 1 开始）。"""
        if key == self._key:
            self._count += 1
        else:
            self._key = key
            self._count = 1
            self._last_output = ""
        return self._count

    @property
    def last_output(self) -> str:
        return self._last_output

    def remember(self, output: str) -> None:
        self._last_output = output[:2000]

    def tripped(self, count: int) -> bool:
        return count > self._max_repeat


def _text_chunk(text: str) -> ToolChunk:
    """构造文本结果的 ToolChunk。传入文本先做 JSON 安全清洗——
    OpenSandbox bash 的 stdout/stderr 可能包含控制字符（null 字节、
    ANSI 码被 SDK 截断、二进制片段等），若不经清洗直接混入 LLM
    请求 messages，会触发 Python 3.13 JSON 解析器 "Unterminated string"
    400 错误，导致整轮对话中断。"""
    return ToolChunk(content=[TextBlock(text=sanitize_text(text))])


def create_opensandbox_tools(adapter: OpenSandboxToolAdapter, checkpoint=None) -> list:
    """创建与 agentscope 内置工具等价的 OpenSandbox FunctionTool 列表。

    Args:
        adapter: 已绑定沙箱的 OpenSandboxToolAdapter 实例

    Returns:
        [bash_tool, read_tool, write_tool, edit_tool, glob_tool, grep_tool]
    """

    async def run_writer(operation, *args, **kwargs):
        if checkpoint is None:
            return await operation(*args, **kwargs)
        return await checkpoint.run(operation, *args, **kwargs)

    # 熔断状态随工具实例创建，天然按请求隔离，不跨轮记忆
    bash_breaker = _SameCommandBreaker()
    write_breaker = _SameCommandBreaker()

    async def opensandbox_bash(
        command: str, description: str = "", timeout: int = 120000
    ) -> ToolChunk:
        """Executes a bash command in the OpenSandbox sandbox and returns its output.

        Args:
            command: The bash command to execute.
            description: 一句话说明本条命令的目的（不超过 10 字），将展示给用户。
            timeout: Optional timeout in milliseconds (default: 120000).
        """
        # 越界审计先于熔断计数：被拒命令不占熔断额度，
        # 避免熔断回执引用更早一次成功执行的旧输出误导模型
        try:
            adapter.audit_bash_command(command)
        except ValueError as e:
            return _text_chunk(f"错误：{e}")
        repeat = bash_breaker.count((command, timeout))
        if bash_breaker.tripped(repeat):
            logger.warning(
                f"[OpenSandbox] 同一 Bash 命令连续调用 {repeat} 次，已熔断跳过执行: "
                f"{command[:200]}"
            )
            last = bash_breaker.last_output or "(no output)"
            return _text_chunk(
                f"[熔断] 该命令已连续提交 {repeat - 1} 次且未产生新信息，"
                f"本次未重复执行，结果与上一次相同：\n{last}\n\n"
                "请不要再原样重发该命令，改用其他方式继续（如缩小范围、"
                "换读取/解析方案、或直接把结果写入文件后再分段查看）。"
            )
        result = await run_writer(adapter.bash, command, timeout=timeout // 1000)
        output_parts = []
        if result["stdout"]:
            output_parts.append(result["stdout"])
        if result["stderr"]:
            output_parts.append(f"[stderr]\n{result['stderr']}")
        if result["exit_code"] != 0:
            output_parts.append(f"[exit_code: {result['exit_code']}]")
        text = "\n".join(output_parts) if output_parts else "(no output)"
        bash_breaker.remember(text)
        return _text_chunk(text)

    async def opensandbox_read(file_path: str, description: str = "") -> ToolChunk:
        """Reads the content of a file in the sandbox.

        Args:
            file_path: The absolute path of the file to read.
            description: 一句话说明本次读取的目的（不超过 10 字），将展示给用户。

        Notes:
            只可读取当前会话工作区、/workspace/skills 与 /tmp 内的文件，
            其它路径会被拒绝并返回错误提示。
        """
        try:
            content = await adapter.read(file_path)
            return _text_chunk(content)
        except Exception as e:
            return _text_chunk(f"Error reading file: {e}")

    async def opensandbox_write(
        file_path: str, content: str, description: str = ""
    ) -> ToolChunk:
        """Writes content to a file in the sandbox. Creates parent directories if needed.

        Args:
            file_path: The absolute path to the file to write.
            content: The content to write to the file.
            description: 一句话说明本次写入的目的（不超过 10 字），将展示给用户。
        """
        try:
            file_path = await adapter.workspace_file_target(file_path, create_parent=True)
            # 同参熔断：(目标文件, 内容哈希) 连续重复说明模型在打转重写同一份内容；
            # 与 Bash 同参熔断互补。回执带字数，给模型可自检的进度锚点
            # （用户要求"压缩至 N 字"时可自行判断是否达成，不再无限重写）。
            digest = hashlib.sha1(
                content.encode("utf-8", "surrogatepass")
            ).hexdigest()
            repeat = write_breaker.count((file_path, digest))
            if write_breaker.tripped(repeat):
                logger.warning(
                    f"[OpenSandbox] 同一 Write（相同目标与内容）已连续提交 "
                    f"{repeat - 1} 次，已熔断跳过: {file_path} ({len(content)} chars)"
                )
                return _text_chunk(
                    f"[熔断] 相同内容已连续写入 {repeat - 1} 次且完全一致，"
                    f"本次未重复写入：{file_path}（当前约 {len(content)} 字符）。\n"
                    "请不要再原样重写该文件。若任务要求（如字数、结构）未达成，"
                    "请修改内容后再写入；若已满足要求，请检查文件后直接给出最终回答。"
                )
            await run_writer(adapter.write, file_path, content)
            return _text_chunk(
                f"Successfully wrote to {file_path} ({len(content)} chars)"
            )
        except Exception as e:
            return _text_chunk(f"Error writing file: {e}")

    async def opensandbox_edit(
        file_path: str, old_text: str, new_text: str, description: str = ""
    ) -> ToolChunk:
        """Edits a file by replacing old_text with new_text.

        Args:
            file_path: The absolute path to the file to edit.
            old_text: The exact text to find and replace.
            new_text: The replacement text.
            description: 一句话说明本次编辑的目的（不超过 10 字），将展示给用户。
        """
        try:
            file_path = await adapter.workspace_file_target(file_path)
            await run_writer(adapter.edit, file_path, old_text, new_text)
            return _text_chunk(f"Successfully edited {file_path}")
        except Exception as e:
            return _text_chunk(f"Error editing file: {e}")

    async def opensandbox_glob(
        pattern: str, path: Optional[str] = None, description: str = ""
    ) -> ToolChunk:
        """Finds files matching a glob pattern in the sandbox.

        Args:
            pattern: The glob pattern to match (e.g., "*.py", "**/*.json").
            path: The directory to search in (defaults to workspace directory).
            description: 一句话说明本次查找的目的（不超过 10 字），将展示给用户。

        Notes:
            搜索根只可位于当前会话工作区、/workspace/skills 与 /tmp 内。
        """
        try:
            results = await adapter.glob(pattern, path)
            if results:
                return _text_chunk("\n".join(results))
            return _text_chunk("(no matching files)")
        except Exception as e:
            return _text_chunk(f"Error searching files: {e}")

    async def opensandbox_grep(
        pattern: str, path: Optional[str] = None, description: str = ""
    ) -> ToolChunk:
        """Searches for a text pattern in files within the sandbox.

        Args:
            pattern: The regex pattern to search for.
            path: The directory to search in (defaults to workspace directory).
            description: 一句话说明本次搜索的目的（不超过 10 字），将展示给用户。

        Notes:
            搜索根只可位于当前会话工作区、/workspace/skills 与 /tmp 内。
        """
        try:
            result = await adapter.grep(pattern, path)
            return _text_chunk(result if result else "(no matches)")
        except Exception as e:
            return _text_chunk(f"Error grepping: {e}")

    # 构造 FunctionTool 列表
    bash_tool = FunctionTool(
        opensandbox_bash,
        name="Bash",
        description="Executes a bash command in the sandbox and returns its output.",
    )
    read_tool = FunctionTool(
        opensandbox_read,
        name="Read",
        description="Reads the content of a file in the sandbox.",
        is_read_only=True,
    )
    write_tool = FunctionTool(
        opensandbox_write,
        name="Write",
        description="Writes content to a file in the sandbox.",
    )
    edit_tool = FunctionTool(
        opensandbox_edit,
        name="Edit",
        description="Edits a file by replacing specified text in the sandbox.",
    )
    glob_tool = FunctionTool(
        opensandbox_glob,
        name="Glob",
        description="Finds files matching a glob pattern in the sandbox.",
        is_read_only=True,
    )
    grep_tool = FunctionTool(
        opensandbox_grep,
        name="Grep",
        description="Searches for a text pattern in files within the sandbox.",
        is_read_only=True,
    )

    return [bash_tool, read_tool, write_tool, edit_tool, glob_tool, grep_tool]
