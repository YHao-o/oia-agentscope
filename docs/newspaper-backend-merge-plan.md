# 小龙报后端合并方案

## 1. 文档目的

本文用于把 `综合智能应用门户小龙报版` 中的小龙报后端能力合并到当前 `cia-agentscope` 版本。

本方案只覆盖后端，不包含小龙报阅读页面、PDF 页面或其他前端工程。

目标是保留当前门户的 AgentScope 主框架、聊天链路、智能体编排、OpenSandbox、Redis 和会话存储，同时增加小龙报的读报接口、新闻与天气采集、报期存储和独立采集进程。

## 2. 结论与默认架构

小龙报代码本身不依赖 AgentScope 智能体编排。它的核心依赖是 FastAPI、Pydantic、aiomysql、httpx、JWT 用户身份、Bocha HTTP 接口、OpenAI 兼容的模型 HTTP 接口和 MySQL。

建议采用两部分部署形态。

```text
现有门户 API 进程
    └── /api/newspaper
        └── 小龙报读报路由
            └── NewspaperDAO
                └── MySQL newspaper_* 表

独立 newspaper-worker 进程，固定一个副本
    ├── Bocha 搜索新闻
    ├── Bocha 搜索并解析北京天气
    ├── 调用内网模型改写和校验新闻短讯
    └── 通过 NewspaperDAO 写入同一个 MySQL 数据库
```

读报 API 并入当前 FastAPI 宿主，便于复用当前 JWT、同源访问和数据库连接池。耗时、重试和定时任务保持独立进程，避免影响聊天服务的生命周期和副本扩展。

## 3. 明确复用边界

### 3.1 鉴权复用

小龙报接口直接复用当前版本的 `app.dependencies.current_user`。

- 不新增登录接口。
- 不新增 JWT 格式。
- 不新增 JWT 密钥。
- 不新增小龙报专用用户表。
- 通过当前 JWT 的 `user_id` 关联小龙报读者订阅。
- 继续使用当前版本的 Authorization Bearer 认证方式。

小龙报路由中的 `_reader_id` 只负责把当前用户的 `user_id` 转成合法字符串，并限制长度。它不改变当前 JWT 的签发、校验和刷新逻辑。

第一阶段不拆出独立的小龙报 API 服务，因此不需要重复实现 JWT 校验。如果未来把小龙报 API 独立成单独服务，再让该服务复用相同的 JWT 密钥、签名算法和 `user_id` claim。

第一阶段的授权决策是所有已登录用户可以访问小龙报。栏目订阅只按 JWT 中的 `user_id` 隔离。当前 `current_user` 只负责身份认证，不提供小龙报业务授权。如果后续需要按部门、角色或管理端权限限制访问，再单独增加小龙报权限点，不在第一阶段把读报接口耦合到 AgentScope 的智能体权限体系。

### 3.2 Bocha 复用

当前版本已经有 Bocha 配置。

- `BOCHA_API_BASE`
- `BOCHA_API_KEY`

合并后，小龙报的新闻和天气采集统一读取这两个配置。独立版中同时兼容 `BOCHA_URL` 的逻辑不应原样带入，避免维护两套地址变量。

小龙报保留一个框架无关的 Bocha HTTP 客户端，负责以下工作。

- 发送新闻栏目搜索请求。
- 发送北京天气、气象预警和洗车指数搜索请求。
- 校验响应状态和响应结构。
- 返回 Bocha 的搜索结果给新闻筛选器或天气解析器。

当前 `tools/bocha_search_tools.py` 属于 AgentScope 工具注册体系，不直接让日报 worker 调用它。小龙报 worker 直接调用框架无关的 HTTP 客户端，避免采集任务依赖 AgentScope 工具上下文、智能体注册或用户请求。

合并后两个 Bocha 客户端有意并存。`tools/bocha_search_tools.py` 继续服务聊天工具的 citation 编号、`ToolChunk` 和请求级来源合并逻辑。`app/services/bocha_web_search.py` 只服务小龙报 worker 的搜索和天气采集，不把日报采集改接到聊天工具，以免破坏现有引用行为。

### 3.3 大模型和 key 复用

当前版本的模型配置位于 `config/model_config.yml`，默认模型使用以下环境变量。

- `LLM_BASE_URL`
- `LLM_MODEL_NAME`
- `LLM_API_KEY`

小龙报编辑器继续使用 OpenAI 兼容的 `/chat/completions` HTTP 接口。建议的配置解析顺序如下。

1. 如果配置中存在 `models.newspaper_editor`，使用该配置。
2. 如果不存在或配置不完整，回退到当前已有的 `models.default`。
3. `models.default` 继续读取当前 `LLM_BASE_URL`、`LLM_MODEL_NAME` 和 `LLM_API_KEY`。

不新增或兼容 `PORTAL_MODEL_DEFAULT_URL`、`PORTAL_MODEL_DEFAULT_NAME` 和 `PORTAL_MODEL_DEFAULT_KEY` 这套独立版变量。合并后统一使用当前 `config/model_config.yml`、`LLM_BASE_URL`、`LLM_MODEL_NAME` 和 `LLM_API_KEY`，避免出现两套编辑模型配置入口。

日报 worker 运行在独立进程，不能依赖门户进程的 `app.state`。当前 `load_model_config` 位于 `chat_service.py`，直接从该文件导入会连带导入 AgentScope 模型类。为保持 worker 的独立边界，建议把其中的通用 YAML 加载和 `${ENV_NAME}` 展开逻辑抽到轻量的 `app/utils/model_config.py`，再由 `chat_service.py` 和 newspaper editor 共同复用。独立版有 `app.utils.config_values`，当前版本没有该文件，合并后的实现不能引用当前版本不存在的导入路径。配置缺失时沿用当前加载器的空值语义，最终由编辑器转换为 `EditorUnavailable`。该适配不调用 AgentScope 模型对象，也不改变当前聊天模型的加载逻辑。

### 3.4 互联网访问范围

小龙报后端允许的外部或网络请求只有以下两类。

| 请求 | 用途 | 地址来源 |
| --- | --- | --- |
| Bocha HTTP 请求 | 新闻栏目搜索、天气搜索 | `BOCHA_API_BASE` |
| 模型 HTTP 请求 | 新闻短讯改写和独立校验 | `models.newspaper_editor` 或 `models.default` 的 `base_url` |

新闻来源链接只作为搜索结果字段保存和返回。当前小龙报采集代码不逐篇抓取新闻网站正文，也不直接请求气象网站。用户在浏览器点击来源链接后，浏览器是否访问外部网站属于前端和用户网络行为。

## 4. 代码迁移范围

### 4.0 先做基线差异分析

独立版和当前版本是同一项目的分叉目录，共享文件存在显著差异。落地前先对两侧的 `app/main.py`、`app/config.py`、`app/dependencies.py`、`app/services/chat_service.py`、`app/services/file_parse_service.py`、`app/dao/init_mysql.py`、`app/routes/__init__.py`、`config/model_config.yml`、`tools/`、`pytest.ini` 和部署文件做逐文件 diff。

差异分析遵循以下规则。

- 只提取小龙报相关文件和必要的最小代码片段。
- 只把 newspaper 相关 hunk 合并到当前文件。
- 禁止用独立版整文件覆盖当前版本的共享文件。
- 保留当前版本已有的 JWT、聊天、制度问答、Redis、OpenSandbox、日志和数据库初始化逻辑。
- 合并后重新检查导入关系和应用启动路径。

### 4.0.1 模型配置抽取的固定做法

当前版本有三个模型配置调用点需要一起处理。

- `app/main.py` 导入并调用 `load_model_config`。
- `app/services/file_parse_service.py` 导入并调用 `load_model_config`。
- `app/services/chat_service.py` 自身提供 `load_model_config`，同时还包含 AgentScope 模型创建逻辑。

本方案固定采用单一实现和兼容导出方式。

1. 新增 `app/utils/model_config.py`，迁移当前 `chat_service.py` 中通用的 YAML 读取和 `${ENV_NAME}` 展开逻辑，保留当前缺失环境变量展开为空字符串的语义。
2. `app/main.py` 和 `app/services/file_parse_service.py` 改为从 `app.utils.model_config` 导入 `load_model_config`。
3. `app/services/chat_service.py` 从 `app.utils.model_config` 导入同名函数，保留模块级 re-export，兼容已有外部调用。`chat_service.py` 不再保留第二份实现。
4. newspaper editor 和 worker 只从 `app.utils.model_config` 导入，不导入 `chat_service.py`，避免 worker 被 AgentScope 模型类连带加载。

这样只有一个模型配置实现，现有聊天和文件解析调用仍保持兼容，小龙报 worker 也能保持框架无关。

### 4.1 第一阶段保留现有目录结构

独立版文件本来就位于当前项目使用的 `app/routes`、`app/models`、`app/dao` 和 `app/services` 目录。第一阶段直接沿用这些路径，减少导入修改和后续同步成本。

后续如果需要更强的领域隔离，再把这些文件整体迁移到 `app/newspaper/`，这属于第二阶段整理，不作为本次合并前置条件。

### 4.2 独立版到当前版本的迁移映射

| 独立版文件 | 目标文件 | 处理方式 |
| --- | --- | --- |
| `app/routes/newspaper.py` | `app/routes/newspaper.py` | 复用当前 `current_user`，保留 `/api/newspaper` 路由 |
| `app/models/newspaper.py` | `app/models/newspaper.py` | 保留活动、天气、新闻、行情模型和校验 |
| `app/dao/newspaper_dao.py` | `app/dao/newspaper_dao.py` | 保留表结构、订阅、报期、天气和快照读写 |
| `app/services/bocha_web_search.py` | `app/services/bocha_web_search.py` | 改为读取当前 `BOCHA_API_BASE` 和 `BOCHA_API_KEY` |
| `app/services/newspaper_collection.py` | `app/services/newspaper_collection.py` | 保留新闻搜索、来源过滤、去重和候选整理 |
| `app/services/newspaper_bocha_weather.py` | `app/services/newspaper_bocha_weather.py` | 保留天气、预警和洗车指数解析 |
| `app/services/newspaper_editor.py` | `app/services/newspaper_editor.py` | 接入当前模型配置解析，继续调用 OpenAI 兼容接口 |
| `app/services/newspaper_media.py` | `app/services/newspaper_media.py` | 保留来源站点和 URL 规范化逻辑 |
| `app/services/newspaper_summary.py` | `app/services/newspaper_summary.py` | 保留摘要清洗逻辑 |
| `app/services/newspaper_worker.py` | `app/services/newspaper_worker.py` | 改为独立 worker 入口，加载当前配置，检查表存在性，复用日志初始化并处理 SIGTERM/SIGINT |

不迁移独立版的整套应用启动、部署环境和配置文件。

## 5. 后端合并步骤

### 第一步，建立模块边界

沿用现有目录新增小龙报文件，并只修改 newspaper 文件内部导入。

小龙报模块只能依赖以下宿主能力。

- `app.dependencies.current_user`
- `app.config` 中的数据库、Bocha 和配置路径
- MySQL 连接池接口
- 标准库、FastAPI、Pydantic、aiomysql、httpx 和 YAML 解析库

小龙报模块不依赖以下能力。

- `app.agents`
- `app.orchestrator`
- AgentScope runtime
- OpenSandbox
- Redis 会话协调
- 聊天任务注册表
- 会话和消息 DAO

### 第二步，接入 MySQL 表结构

保留独立版 `init_newspaper_tables(pool)` 的幂等建表逻辑。生产环境先通过独立迁移命令创建小龙报表，API 启动可以保留一次幂等初始化作为兼容保护。worker 默认不执行 DDL，只连接已完成迁移的数据库。

API 启动期的兼容初始化必须受开关和 MySQL 命名锁控制。

```env
NEWSPAPER_INIT_DDL=false
```

生产环境由迁移步骤执行 DDL，并将 `NEWSPAPER_INIT_DDL=false`。需要开发环境或首次启动自动建表时，只允许一个 API 副本设置为 `true`。该副本必须通过一个上下文管理器获取固定的 MySQL named lock，锁上下文内部独占一条连接，并在退出时使用同一条连接执行 `RELEASE_LOCK`。不能把加锁和释放实现成两个分别从连接池取连接的函数。

```python
await init_mysql_tables(mysql_pool)
if os.getenv("NEWSPAPER_INIT_DDL", "false").strip().lower() in {"1", "true", "yes", "on"}:
    async with newspaper_schema_lock(mysql_pool) as ddl_connection:
        await init_newspaper_tables_on_connection(ddl_connection)
app.state.newspaper_dao = NewspaperDAO(mysql_pool)
```

`newspaper_schema_lock()` 必须负责获取和释放同一会话的锁。`init_newspaper_tables_on_connection()` 使用该连接执行 DDL，避免上下文示例被实现成锁连接和 DDL 连接分离的伪保护。

独立版 `init_newspaper_tables(pool)` 内部自己获取连接，并在结尾 `commit()`。合并时保留它为获取连接的薄包装，把建表和栏目种子数据写入移到 `init_newspaper_tables_on_connection(connection)`，并在该函数结尾保持显式提交。门户 MySQL 连接池是 `autocommit=False`，漏掉这次提交会让栏目种子数据在释放锁后回滚。

表结构只使用 `newspaper_` 前缀，不修改当前门户的既有表。

主要数据关系如下。

```text
newspaper_categories
        ├── newspaper_subscriptions ── newspaper_readers
        └── newspaper_edition_sections ── newspaper_editions

newspaper_editions
        ├── newspaper_edition_weather
        ├── newspaper_edition_staged_weather
        ├── newspaper_edition_activities
        └── newspaper_edition_markets
```

执行迁移的账号需要具备小龙报表所需的 `CREATE TABLE`、索引和外键权限。运行 API 和 worker 的账号至少需要小龙报表的读写权限。若部署环境禁止应用启动 DDL，应通过 `scripts/migrate_newspaper.py` 或同等发布步骤完成迁移后再启动服务。

API 和 worker 的 MySQL 连接池都要显式设置 `init_command="SET time_zone = '+08:00'"`，并在容器环境确认 `TZ=Asia/Shanghai` 或等价的时间配置。小龙报使用 `DATETIME` 和显式北京时间写入，统一连接时区可以消除默认时间函数和读写转换的不一致。

无论 `NEWSPAPER_INIT_DDL` 是否开启，API 启动都要只读探测 `information_schema.tables`。缺表时记录 warning，设置 `app.state.newspaper_schema_ready = False`，并让小龙报路由返回明确的 `503`。如果当前健康接口允许增加字段，可以同时暴露 `newspaper_schema_ready`，但缺表探测本身不阻塞其他聊天和门户接口启动。表存在时设置为 `True`。

独立版在导入时使用 `ZoneInfo("Asia/Shanghai")`。离线镜像必须在启动前检查时区数据。如果基础镜像不提供该数据，优先改为固定 UTC+8 的 `datetime.timezone(timedelta(hours=8))`，避免为本次合并额外引入离线 `tzdata` 依赖。

### 第三步，接入读报路由

在当前 `app/main.py` 的路由注册区增加：

```python
from app.routes import newspaper

app.include_router(newspaper.router)
```

同步检查 `app/routes/__init__.py`。第一阶段沿用现有模块路径时，将 `newspaper` 加入模块导入和 `__all__`，保持路由模块清单一致。该登记不是 FastAPI 自动发现的必要条件，但属于当前项目的显式模块约定。

接口保持独立版约定。

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| `GET` | `/api/newspaper` | 栏目、订阅和已发布报期列表 |
| `GET` | `/api/newspaper/editions/{edition_id}` | 读取指定报期及订阅栏目新闻 |
| `PUT` | `/api/newspaper/subscriptions` | 保存用户栏目订阅 |
| `GET` | `/api/newspaper/masthead` | 读取天气和活动 |
| `GET` | `/api/newspaper/markets` | 读取报期行情快照 |

这些接口都复用 `current_user`。接口只读已发布报期，未发布或不存在的报期不能通过读接口泄露暂存内容。

接口契约在合并时冻结，不要顺手改变字段名和错误语义。

- `Overview` 返回栏目、当前用户订阅栏目和最近已发布报期。
- `Edition` 返回报期、用户订阅栏目中的新闻和已发布天气快照。
- `Masthead` 返回当天已发布天气快照和活动列表，没有天气时返回不可用天气结构。
- `MarketOverview` 没有快照时返回 `status=unavailable` 和空观测值。
- 未登录返回 `401`。
- 无效订阅栏目返回 `422`。
- 合法日期但不存在或未发布的报期返回 `404`。
- 路由响应继续设置 `Cache-Control: no-store`。

路径参数不是合法日期时由 FastAPI 返回参数校验错误，通常是 `422`，不应在文档中写成报期不存在的 `404`。

### 第四步，接入新闻与天气采集

新闻采集流程保持独立版设计。

```text
栏目关键词
    ↓
Bocha 搜索
    ↓
来源过滤、标题和 URL 规范化、去重、日期筛选
    ↓
内网模型改写和独立校验
    ↓
每栏目至少 12 条合格短讯
    ↓
写入报期暂存区
    ↓
全部栏目完成后发布
```

天气流程通过同一个 Bocha 客户端搜索北京天气信息，再解析天气预报、气象预警和洗车指数。天气数据写入按报期保存的天气表。

新闻采集代码不应调用当前 AgentScope 的 Bocha 工具，不应创建智能体，也不应经过用户聊天请求。

### 第五步，接入编辑模型

使用抽出的轻量模型配置加载器，在 newspaper editor 适配层负责：

1. 读取 `MODEL_CONFIG_PATH` 并展开当前支持的 `${ENV_NAME}` 占位符。
2. 读取 `models.newspaper_editor`。
3. 缺省时回退 `models.default`。
4. 校验 `base_url`、`model_name` 和可选 `api_key`。
5. 将配置传给 `NewspaperEditor`。

编辑器继续使用以下请求形式。

```text
POST {base_url}/chat/completions
Authorization: Bearer {api_key}
stream: false
response_format: {"type": "json_object"}
```

模型服务地址应配置成内网地址。若当前模型服务不要求 key，可以允许空 key，并由客户端使用内部服务约定的占位认证方式。该行为应通过配置明确，不应硬编码外部云厂商。

### 第六步，增加独立 worker

不要在当前门户 `lifespan` 中默认创建日报调度任务。沿用独立版入口：

```text
python -m app.services.newspaper_worker
```

worker 启动时自己初始化 MySQL 连接池、加载小龙报配置，确认小龙报表已完成迁移，然后运行日报调度。默认不在 worker 中执行 DDL。

启动前查询 `information_schema.tables`，确认全部必需的 `newspaper_*` 表存在。缺表时记录明确的迁移错误并以非零状态退出，不进入重复报 `1146` 的采集重试循环。该检查不能用“第一次查询报错”代替，因为它需要区分配置、权限和遗漏迁移。

支持以下运行模式。

- 常驻调度模式，每天北京时间 08:00 执行。
- `--once`，立即采集当天报期后退出。
- `--rebuild-today`，重建当天报期并在完整后替换。

独立版已有 MySQL 命名锁。合并后继续保留。部署上建议运行一个预期中的 worker 副本，命名锁作为滚动发布、误启动第二个 worker 或故障恢复时的安全兜底。它能防止重复采集，但不能替代单 worker 的资源管理。

worker 必须安装 SIGTERM 和 SIGINT 处理。Linux 容器使用事件循环的 signal handler。Windows 本地运行时，`ProactorEventLoop` 可能不支持 `loop.add_signal_handler`，应捕获 `NotImplementedError` 并退回 `KeyboardInterrupt` 或主线程信号兜底。收到信号后停止下一轮调度，取消当前采集任务，等待编辑器和 HTTP 客户端关闭，最后关闭 MySQL 连接池。`--once` 和 `--rebuild-today` 完成单次任务后直接退出，不进入常驻信号等待循环。若运行环境无法执行优雅取消，允许硬终止作为兜底，暂存区、事务回滚和原子发布保证不会产生半个正式报期。

## 6. 活动和行情的合并范围

第一阶段保留活动和行情的后端数据契约、表结构、模型和读取接口。

已存在的能力包括：

- `newspaper_edition_activities` 表和活动 JSON 结构。
- `newspaper_edition_markets` 表和行情 JSON 结构。
- 活动读取方法 `edition_activities()`。
- 活动写入方法 `save_edition_activities()`。
- 行情读取方法 `edition_markets()`。
- 行情写入方法 `save_edition_markets()`。
- 活动和行情的来源、日期、数值和 HTTPS 链接校验。

独立版源码中没有找到活动和行情的自动生产任务、外部数据适配器、管理接口或调用写入方法的业务流程。因此第一阶段不把它们假设成自动采集能力。

没有快照时：

- 活动返回空列表。
- 行情返回 `unavailable` 和空观测值。

后续可以新增独立的活动写入器和行情写入器，不需要改新闻采集主链。

## 7. 当前版本需要修改的文件

### 必改文件

| 文件 | 修改内容 |
| --- | --- |
| `app/main.py` | 在保留现有生命周期逻辑的前提下导入小龙报路由，初始化小龙报表，挂载 `newspaper_dao`，并从 `app.utils.model_config` 导入模型配置加载器 |
| `app/config.py` | 确认并复用 `BOCHA_API_BASE`、`BOCHA_API_KEY`、`MODEL_CONFIG_PATH`，不引入重复必填配置 |
| `config/model_config.yml` | 可选新增 `models.newspaper_editor`，默认回退现有 `models.default` |
| `app/services/chat_service.py` | 删除原有重复实现，从 `app.utils.model_config` 导入并保留兼容性 re-export |
| `app/services/file_parse_service.py` | 从 `app.utils.model_config` 导入 `load_model_config` |
| `app/routes/__init__.py` | 登记 `newspaper` 模块 |
| `Dockerfile` | 当前 `COPY app/` 会包含小龙报代码，通常无需新增复制规则，需核对 worker 启动入口 |
| `docker-compose.yml` | 增加独立 newspaper-worker 服务，或提供等价的单独启动配置 |
| `charts/cia-agentscope/values.yaml`、`values-prod.yaml` | 增加 `newspaper.enabled`、`replicas`、`initDdl`，生产默认关闭初始化 DDL；日志目录沿用 `api.log.dir`，不新增 worker 专用日志路径 |
| `charts/cia-agentscope/values.schema.json` | 增加顶层 `newspaper` 属性。该文件为 `additionalProperties: false`，不补 schema 时 `helm template` 会因未知顶层键直接失败 |
| `charts/cia-agentscope/templates/_helpers.tpl`、`api-deployment.yaml` | 抽取 API 当前 Secret 环境变量映射为 API 和 worker 共用 helper |
| `tools/` | 仅做 Bocha 工具依赖和导入差异检查，不把 AgentScope 工具直接作为 worker 依赖 |
| `pytest.ini` | 检查现有配置即可，第一阶段无需修改 |
| `requirements.txt` | 核对现有 FastAPI、Pydantic、aiomysql、httpx、PyYAML 已满足依赖，避免重复添加 |

### 新增文件

| 文件 | 作用 |
| --- | --- |
| `app/routes/newspaper.py`、`app/models/newspaper.py`、`app/dao/newspaper_dao.py`、`app/services/newspaper_*.py` | 小龙报领域模块，第一阶段沿用现有目录 |
| `app/utils/model_config.py` | 新增。唯一的模型配置 YAML 加载和环境变量展开实现，由聊天、文件解析和小龙报共同使用 |
| `tests/test_newspaper_routes.py` | 必需。路由、鉴权、订阅和接口契约测试 |
| `tests/test_newspaper_worker.py` | 必需。缺表退出、暂存、发布、重试和取消测试 |
| `tests/test_newspaper_dao.py` | 可选拆分。表结构和 DAO 测试 |
| `tests/test_newspaper_collection.py` | 可选拆分。Bocha 结果筛选和去重测试 |
| `tests/test_newspaper_editor.py` | 可选拆分。模型请求和校验测试 |
| `scripts/migrate_newspaper.py` | 可选的独立表迁移命令 |
| `charts/cia-agentscope/templates/newspaper-worker-deployment.yaml` | 新增。worker Deployment，复用 API ConfigMap 和 Secret 映射，使用 `Recreate` 发布策略和优雅终止配置 |

### 不修改的主框架区域

第一阶段不修改：

- `app/agents/`
- `app/orchestrator/`
- AgentScope 工具注册和工具协议
- `app/services/chat_service.py` 的聊天逻辑。只允许做模型配置加载函数的轻量抽取和导入替换
- `/chat`、`/sessions`、文件和 OpenSandbox 路径
- Redis 会话控制和聊天任务注册表
- 现有 JWT 签发和校验逻辑

## 8. 配置方案

### 现有配置继续使用

```env
BOCHA_API_BASE=https://内网可访问的博查地址
BOCHA_API_KEY=******
LLM_BASE_URL=http://内网模型服务/v1
LLM_MODEL_NAME=当前模型名
LLM_API_KEY=******
MODEL_CONFIG_PATH=./config/model_config.yml
```

### 可选新增配置

```yaml
models:
  newspaper_editor:
    provider: openai
    model_name: ${LLM_MODEL_NAME}
    base_url: ${LLM_BASE_URL}
    api_key: ${LLM_API_KEY}
    parameters:
      temperature: 0
      max_tokens: 4096
```

如果新闻改写希望使用独立的内网模型，再替换这三个占位符对应的变量即可。聊天默认模型不需要改变。

### 时区和容器环境

API 和 worker 都显式设置：

```env
TZ=Asia/Shanghai
```

Compose 和 Helm 不能只给 worker 设置 `TZ`，API 服务也要设置。镜像还必须确认 `ZoneInfo("Asia/Shanghai")` 所需的时区数据存在，或按前文改用固定 UTC+8 实现。

### 调度配置

门户 API 副本保持现有配置并关闭嵌入式调度。

```env
OIA_NEWSPAPER_SCHEDULER=false
NEWSPAPER_INIT_DDL=false
```

独立 worker 由 Compose command 或 Kubernetes Deployment command 直接启动 `python -m app.services.newspaper_worker`，不增加没有代码读取的 `OIA_NEWSPAPER_WORKER`。如果保留现有门户的 `OIA_NEWSPAPER_SCHEDULER` 兼容逻辑，应确保 API 副本为 `false`，避免同一容器同时运行内嵌调度和独立 worker。

## 9. 部署方案

### Compose

保留现有 `app` 服务作为门户 API，再增加一个使用同一镜像的 worker 服务。

现有 `app` 服务也要增加 `TZ: Asia/Shanghai`。生产环境使用迁移脚本时将 `NEWSPAPER_INIT_DDL=false`，不让每个 API 副本自行执行小龙报 DDL。开发环境若需要自动建表，只在一个副本开启该开关，并依赖前文的 MySQL named lock。

```yaml
newspaper-worker:
  image: ${APP_IMAGE:-registry.ccdc.cn:5000/cia-agentscope:latest}
  command: ["python", "-m", "app.services.newspaper_worker"]
  env_file:
    - .env
  environment:
    MYSQL_HOST: mysql
    TZ: Asia/Shanghai
  volumes:
    - ./logs:/app/logs
  depends_on:
    mysql:
      condition: service_healthy
  restart: unless-stopped
```

worker 不需要对外暴露 HTTP 端口，也不需要 Redis。worker 专用入口只检查 MySQL、Bocha 和编辑模型配置。worker 的日志应复用当前项目的日志格式和输出约定，至少包含报期日期、栏目、重试次数、发布结果和异常类型，不输出 key、JWT 或数据库密码。worker 服务要挂载与 API 相同的日志目录，否则文件日志会随容器销毁。

### Kubernetes/Helm

新增 `templates/newspaper-worker-deployment.yaml`，并在 `values.yaml` 增加：

```yaml
newspaper:
  enabled: false
  replicas: 1
  initDdl: false
```

worker 的日志目录沿用 `api.log.dir`（由 `config.tpl` 渲染为 `LOG_DIR` 并写入 API ConfigMap），不单独定义 worker 日志路径，避免 `LOG_DIR` 与挂载路径出现两个真值。

worker Deployment 的环境变量必须复用 API 的完整配置来源，不能只引用 ConfigMap。

- `envFrom` 复用 API Deployment 使用的同一个 ConfigMap。该 ConfigMap 名由 `oia-agentscope.api.fullname` 模板渲染，不是字面量 `api-config`，worker 模板要调用同一模板。
- 复用 `api.existingSecret` 和 `api.existingSecretKeys`。
- 将 `api-deployment.yaml` 当前的 Secret 映射逻辑抽成 Helm helper，由 API 和 worker 共同调用，至少包含 `BOCHA_API_KEY`、`MYSQL_PASSWORD` 以及当前环境实际使用的模型 key。
- 如果模型 key 或模型地址由其他 Secret、挂载文件或 `extraEnv` 提供，worker 必须复用同一来源，不能只复制 ConfigMap。
- worker 使用与 API 相同的镜像、`TZ=Asia/Shanghai`、MySQL 配置、Bocha 配置、模型配置和日志目录挂载。
- `replicas: 1` 作为预期运行状态，MySQL 命名锁作为重复启动时的安全兜底。
- 不暴露 Service，使用独立日志标签。
- API Deployment 明确关闭日报调度，生产 API 副本保持 `NEWSPAPER_INIT_DDL=false`。
- 使用 `strategy.type: Recreate`，避免滚动发布期间短暂启动两个常驻 worker。
- 设置足够的 `terminationGracePeriodSeconds`，配合 worker 的 SIGTERM 处理完成取消和连接释放。没有信号处理时，宽限期不能保证优雅退出。
- 增加 worker 存活检查。第一阶段可以使用进程检查或最近心跳文件，后续再增加独立健康端点。

当前 chart 的 API 默认副本数是 2，因此不要把 API 的多副本环境误设为 `NEWSPAPER_INIT_DDL=true`。`newspaper.enabled` 只控制 worker Deployment，API 路由是否进入镜像仍由代码版本决定。

如果使用 CronJob，需要确保集群时间、容器时区和北京时间 08:00 的换算一致。第一阶段使用常驻 worker 更贴合独立版已有的重试和补采逻辑。

## 10. 测试计划

### 单元测试

- Bocha 配置缺失、地址无效和响应异常。
- 新闻来源过滤、URL 规范化和标题去重。
- 栏目搜索结果日期判断。
- 天气预报、预警和洗车指数解析。
- 编辑模型成功、HTTP 错误、超时和非法 JSON。
- 活动和行情模型校验。

### API 测试

- 未登录访问 `/api/newspaper` 返回 401。
- 无效 JWT 返回 401。
- 有效 JWT 可以读取栏目和报期。
- 订阅仅影响当前 `user_id`。
- 未发布报期不可读取。
- 没有行情快照时返回 `unavailable`。
- 当前现有 API 路由集合和聊天行为不变。

### DAO 和发布测试

- 小龙报表可以重复初始化。
- 新闻暂存区和正式区分离。
- 每个栏目未满足数量或编辑版本要求时不发布。
- 全部栏目满足条件后才发布。
- 重建当天报期不会产生半成品正式数据。
- 并发 worker 只有一个获得 MySQL 命名锁。

测试工作量按当前版本基线安排。独立版 `tests/test_portal_projection.py` 不能整文件移植，因为它依赖当前版本不存在的 `app.conversations`、分叉侧路径和表结构。只摘取其中小龙报路由暴露断言和行情接口认证断言，按当前版本 `tests/conftest.py` 和测试风格改写。必需新增路由和 worker 测试，DAO、Bocha 采集和编辑器测试按风险拆分为可选独立文件，但核心场景必须覆盖。

### 集成验证

使用脱敏数据库、内网 Bocha 地址和内网模型服务执行：

1. API 进程启动。
2. worker 使用 `--once` 采集当天报期。
3. 检查新闻和天气入库。
4. 使用合法测试账户读取报期。
5. 重启 API 和 worker，确认数据可恢复。
6. 运行现有项目测试，确认聊天、会话、文件、制度问答和沙箱路径没有回归。

## 11. 回滚方案

回滚时按以下顺序处理。

1. 停止 newspaper-worker。
2. 将 API Deployment 或 Compose 回滚到未包含小龙报路由的旧镜像。
3. 保留 `newspaper_*` 表，不删除历史数据。
4. 回滚新增配置和 worker Deployment。
5. 验证现有聊天和管理接口。

小龙报表与现有表没有外键关联，因此停用小龙报不会删除或破坏原有会话数据。再次启用时可以继续使用已有报期数据。

## 12. 实施顺序

建议按以下顺序落地。

1. 对共享文件做逐文件 diff，形成基线差异清单。
2. 按现有目录新增 newspaper 文件，只提取独立版相关 hunk。
3. 接入当前 Bocha 配置和与 `load_model_config` 语义一致的轻量模型配置解析。
4. 完成时区、DDL 权限和数据库连接时区处理。
5. 接入 MySQL 表和 DAO。
6. 接入 `/api/newspaper` 路由和当前 JWT。
7. 加入新闻、天气采集和编辑器测试。
8. 以 `python -m app.services.newspaper_worker --once` 运行 worker 做脱敏环境验证。
9. 增加常驻 newspaper-worker 部署、Recreate 策略和存活检查。
10. 验证 API 和 worker 的日志、错误和重启恢复。
11. 再决定是否补活动、行情的生产流程。

## 13. 未覆盖内容和待确认事项

- 小龙报阅读页面和 PDF 前端不在本次后端方案范围内。
- 独立版中活动和行情只有数据契约、表和读写 DAO，没有发现自动生产流程。
- 独立版 README 声明尚未经过实际生产环境验证。
- Bocha 实际内网访问地址、超时、代理和白名单需要在部署环境确认。
- 当前内网模型是否支持 `response_format.type=json_object` 需要通过一次真实测试确认。
- 日报每个栏目至少 12 条合格短讯的规则沿用独立版，需要业务方确认是否保持。

## 14. 验收标准

完成合并后，应同时满足以下条件。

- 小龙报 API 使用当前门户 JWT，未引入第二套认证。
- 新闻和天气采集只通过配置的 Bocha HTTP 接口获取互联网信息。
- 新闻编辑使用当前模型配置中的内网模型和 key。
- AgentScope 智能体、意图识别、聊天、会话、Redis、OpenSandbox 功能无需改动即可继续工作。
- 小龙报表全部使用 `newspaper_*` 前缀。
- API 副本不会启动重复日报调度。
- 部署预期只有一个独立 worker 运行采集任务，MySQL 命名锁能够阻止误启动的第二个 worker 并发采集。
- 生产 API 副本使用 `NEWSPAPER_INIT_DDL=false`，不执行小龙报 DDL，并在启动时完成只读表存在性探测。
- API 和 worker 容器时区为 `Asia/Shanghai` 或等价的 UTC+8，worker 缺表时以明确非零状态退出。
- 活动和行情没有数据时不会影响新闻报期读取。
- 现有测试通过，小龙报新增测试通过。
- 生产环境验证状态单独记录，不把静态源码检查当成生产验证结果。
