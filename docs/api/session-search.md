# 会话搜索 — 前端对接文档

> 接口：`GET /sessions/search`
> 按关键词搜索当前登录用户的全部会话消息，返回命中段落摘要与所属会话，支持分页。
> 所有请求需携带本系统 JWT：`Authorization: Bearer <token>`。

---

## 一、接口概览

| 项目 | 说明 |
|---|---|
| 方法 / 路径 | `GET /sessions/search` |
| 鉴权 | `Authorization: Bearer <access_token>`（必填） |
| 数据范围 | 仅当前 token 对应用户的会话；已删除的会话与消息不返回 |
| 排序 | 按首次命中时间倒序（最新在前），翻页稳定 |
| 去重 | 同一 `message_pair_id` 只返回一次，取其首次命中消息的摘要 |
| 摘要 | 命中词前 10 字符 + 命中词 + 后 20 字符 |

---

## 二、请求参数

### Headers

| 字段 | 必填 | 说明 |
|---|---|---|
| Authorization | 是 | `Bearer <access_token>` |

### Query

| 参数 | 类型 | 必填 | 默认 | 约束 | 说明 |
|---|---|---|---|---|---|
| keyword | string | 是 | — | 1~100 字符 | 搜索关键词，前后空白会被去除；纯空白视为非法 |
| page | int | 否 | 1 | ≥ 1 | 页码，从 1 开始 |
| page_size | int | 否 | 20 | 1~50 | 每页条数 |

示例：

```
GET /sessions/search?keyword=FICC&page=1&page_size=20
```

---

## 三、成功响应

HTTP 200：

```json
{
  "code": 200,
  "msg": "success",
  "data": {
    "items": [
      {
        "session_id": "a1b2c3d4e5f6",
        "session_name": "FICC业务准入咨询",
        "message_pair_id": "p_20261228_103000_ab12",
        "role": "user",
        "snippet": "…我们今天这边需要办理FICC业务准入的资质申请，麻烦帮忙确认一下需要…",
        "hit_at": "2026-12-28T10:30:15"
      }
    ],
    "pagination": {
      "page": 1,
      "page_size": 20,
      "total": 45,
      "total_pages": 3,
      "has_more": true
    }
  }
}
```

### items[]

| 字段 | 类型 | 说明 |
|---|---|---|
| session_id | string | 会话 ID，用于跳转会话详情 |
| session_name | string | 会话标题；未命名会话为空串 |
| message_pair_id | string \| null | 本轮问答 ID，用于定位/高亮该轮对话；历史未配对消息为 `null` |
| role | string | 命中消息的角色：`user` 或 `assistant` |
| snippet | string | 命中摘要，规则见第四节 |
| hit_at | string | 该轮首次命中时间，ISO 8601 |

### pagination

| 字段 | 类型 | 说明 |
|---|---|---|
| page | int | 当前页码 |
| page_size | int | 当前每页条数 |
| total | int | 命中去重后的总条数（按 `message_pair_id` 计，非消息条数） |
| total_pages | int | 总页数 |
| has_more | bool | 是否还有下一页 |

> `pagination` 结构与 `GET /sessions` 完全一致，可直接复用同一分页组件。

---

## 四、snippet 摘要规则

`snippet` = **命中词前 10 个字符 + 命中词本身 + 后 20 个字符**；任一侧被截断时，该侧追加 `…`。

以 `keyword=FICC` 为例：

```
原始消息：好的，我们今天这边需要办理FICC业务准入的资质申请，麻烦帮忙确认一下需要准备哪些材料以及后续步骤
                  └── 前10 ──┘     └────────── 后20 ──────────┘
snippet：…我们今天这边需要办理FICC业务准入的资质申请，麻烦帮忙确认一下需要…
           └── 前10 ──┘              └────────── 后20 ──────────┘
```

- 前 10 字符：`我们今天这边需要办理`（左侧"好的，"被截掉，因此带前导 `…`）
- 命中词：`FICC`
- 后 20 字符：`业务准入的资质申请，麻烦帮忙确认一下需要`（右侧仍有内容，因此带尾随 `…`）

### 字段说明

| 项目 | 说明 |
|---|---|
| 窗口 | 命中词前 10 字符 + 命中词 + 后 20 字符 |
| 省略号 | 仅在被截断的一侧添加；距消息开头/结尾不足 10/20 字符时不添加 |
| 计数单位 | 按字符计（中文每字 1，标点 1），非字节 |
| 位置选取 | 取该条消息内容中**首次出现**关键词的位置 |
| 最大长度 | 10 + 关键词字符数 + 20 + 至多 2 个省略号 |

### 边界情况

| 原始内容 | keyword | snippet |
|---|---|---|
| `FICC尾尾尾尾尾` | FICC | `FICC尾尾尾尾尾`（前侧无省略号） |
| `头头头头头FICC` | FICC | `头头头头头FICC`（后侧无省略号） |
| `看FICC呀` | FICC | `看FICC呀`（两侧均不足，无省略号） |

---

## 五、错误响应

### 业务错误（HTTP 200，`code` 非 200）

```json
{ "code": 400, "msg": "关键词不能为空", "data": {} }
```

| code | msg | 触发条件 |
|---|---|---|
| 400 | 关键词不能为空 | keyword 去除空白后为空 |

### 鉴权错误（HTTP 401）

```json
{ "detail": "缺少或无效的 Authorization 头" }
```

| detail | 触发条件 |
|---|---|
| 缺少或无效的 Authorization 头 | 无 Authorization 头，或非 Bearer 格式 |
| 登录已过期, 请重新登录 | access token 已过期 |
| 登录凭证无效 | 签名错误、格式损坏，或误用 refresh token 访问接口 |

### 参数校验错误（HTTP 422）

由 FastAPI 校验产生，返回标准 `detail` 数组：

| 场景 | 说明 |
|---|---|
| keyword 缺失、为空串、长度 > 100 | 由框架参数校验返回 422 |
| page < 1 | 非法页码，返回 422 |
| page_size < 1 或 > 50 | 非法每页条数，返回 422 |

> 区分：`keyword=""`（空串）由框架返回 422；`keyword="   "`（纯空白，长度 ≥ 1）通过框架校验后由业务层返回 400。

---

## 六、匹配与排序行为

- **匹配模式**：≥ 2 字的关键词走 `messages.content` 上的 ngram 全文索引做**精确短语匹配**（语义等同子串包含）；单字符关键词或全文索引不可用时自动回退 `LIKE`，前端无感知。
- **大小写 / 中文**：中文无需分词，直接传原文；英文大小写敏感性由数据库排序规则决定。
- **去重粒度**：同一 `message_pair_id` 下无论 user 与 assistant 命中几条，只返回一条，取**首次命中**（最早那条）消息的摘要与时间。
- **未配对消息**：`message_pair_id` 为 `null` 的历史消息各自独立成条，不做合并。
- **翻页稳定性**：分页在去重后的组粒度上进行，同一轮问答不会跨页拆分；翻页期间若无新增消息，结果集不变。

---

## 七、调用示例

### cURL

```bash
curl -X GET "https://<host>/sessions/search?keyword=FICC&page=1&page_size=20" \
  -H "Authorization: Bearer <access_token>"
```

### fetch

```js
const res = await fetch(
  `/sessions/search?keyword=${encodeURIComponent(keyword)}&page=1&page_size=20`,
  { headers: { Authorization: `Bearer ${token}` } }
);
const { code, msg, data } = await res.json();
if (code !== 200) throw new Error(msg);
// data.items / data.pagination
```

---

## 八、前端接入要点

1. **分页组件复用**：`pagination` 与 `GET /sessions` 同构，可直接复用。
2. **跳转定位**：点击结果项时用 `session_id` 打开会话，并用 `message_pair_id` 滚动定位到该轮问答。
3. **请求时机**：`keyword` 为空不要发请求（会返回 400）；建议输入后做 300ms 防抖。
4. **关键词高亮**：`snippet` 已含上下文与省略号，可直接展示；需高亮时对 `snippet` 内的关键词做**文本转义后**的标记替换，禁止直接拼接 HTML。
5. **空结果**：`items` 为空数组且 `total = 0`，与"无数据"同义，不需要额外错误提示。
6. **容量预期**：建议首次进入搜索页用 `page=1&page_size=20`；如需一次展示更多，`page_size` 最大 50。

---

## 附：服务端实现说明（后端维护用）

| 项目 | 说明 |
|---|---|
| 代码位置 | 路由 `app/routes/sessions.py` · 服务 `app/services/session_service.py` · DAO `app/dao/mysql_session_dao.py` |
| 索引 | `messages.content` 上的 `FULLTEXT ... WITH PARSER ngram`，DDL 见 `app/dao/init_mysql.py`，幂等、存量库启动自动补建 |
| 去重实现 | SQL `GROUP BY COALESCE(message_pair_id, CONCAT('__id_', id))` + `MIN(id)`，先 COUNT 再分页 |
| 摘要窗口 | DAO `_build_snippet`，窗口大小 10 / 20 为固定常量 |
| 回退策略 | `MATCH` 执行异常时自动改走 `LIKE` 并记录告警日志 |
| 上线注意 | 需重启服务建索引；大表首次建 FULLTEXT 为同步 DDL，会有短暂耗时 |
