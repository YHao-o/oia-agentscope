"""交付物申报工具：模型声明本轮要交付给用户的最终文件清单。

写入 RoundState.delivered_files；chat_service 轮末把快照差分（含白名单
过滤后的 new_files）与申报取交集收窄 files_generated，申报为空或交集为
空时回退默认全量行为——模型不调用时行为与既往完全一致，可安全灰度。
"""
import logging
import os
from typing import Any, List, Optional

from agentscope.message import TextBlock
from agentscope.tool import FunctionTool, ToolChunk

logger = logging.getLogger(__name__)


def _check_workspace_path(path: str) -> Optional[str]:
    """工作区相对路径校验，非法时返回错误文本（规则同 format_convert_tools）。"""
    rel = (path or "").replace("\\", "/").lstrip("/")
    if os.path.isabs(path or "") or rel.startswith("..") or "/.." in rel or rel == "..":
        return "路径非法（禁止绝对路径或 .. 越权）"
    if not rel:
        return "路径不能为空"
    return None


def create_deliver_files_tool(round_state: Any) -> Optional[FunctionTool]:
    """创建交付物申报工具（round_state 为 None 时不注入）。"""
    if round_state is None:
        return None

    def _text(t: str) -> ToolChunk:
        return ToolChunk(content=[TextBlock(text=t)], is_last=True)

    async def deliver_files(paths: List[str], note: Optional[str] = None) -> ToolChunk:
        """申报本轮要交付给用户的最终文件清单。

        任务完成前调用（可多次调用追加）。只申报用户需要下载的最终交付物；
        中间过程文件（草稿、拆分页图、临时转换件）不要申报——它们应写入
        .work/ 目录。申报后系统只把已申报且实际生成的文件返回给用户；
        不申报则按默认规则返回全部新生成文件。

        Args:
            paths: 交付文件的工作区相对路径列表，如 ["报告.docx", "摘要.pdf"]
            note: 可选备注（如用途说明），不影响处理
        """
        valid: list[str] = []
        invalid: list[str] = []
        for raw in paths or []:
            raw = str(raw)
            # 校验用原始输入（绝对路径按非法拒绝），通过后再规范化
            err = _check_workspace_path(raw)
            if err:
                invalid.append(f"{raw}（{err}）")
                continue
            valid.append(raw.replace("\\", "/").lstrip("/"))

        existing = list(getattr(round_state, "delivered_files", None) or [])
        added = [p for p in valid if p not in existing]
        existing.extend(added)
        round_state.delivered_files = existing
        if added:
            logger.info("[deliver_files] 已登记交付文件: %s", added)

        lines: list[str] = []
        if added:
            lines.append(f"已登记交付文件 {len(added)} 个：")
            lines.extend(f"- {p}" for p in added)
        if invalid:
            lines.append(f"已跳过非法路径 {len(invalid)} 个：")
            lines.extend(f"- {x}" for x in invalid)
        if not added and not invalid:
            lines.append("未提供任何有效路径，无登记。")
        lines.append(
            "轮末仅向用户返回已申报且实际生成的文件；不申报时按默认规则"
            "返回全部新生成文件。中间过程文件请写入 .work/，不要申报。"
        )
        return _text("\n".join(lines))

    return FunctionTool(
        deliver_files,
        name="deliver_files",
        description=(
            "申报本轮要交付给用户的最终文件清单（工作区相对路径）。"
            "任务完成前调用，可多次调用追加；只申报交付物，中间过程文件"
            "放 .work/ 不要申报。不调用时系统按默认规则返回全部新生成文件。"
        ),
    )
