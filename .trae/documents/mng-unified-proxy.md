# mng 统一透传接口（前端接入说明）

## 一句话

后端新增统一透传入口 `ANY /api/mng/{key}`。前端**按 mng 文档原样传参**，只把 URL 换成 `/api/mng/{key}`，其它（方法、query、body、Content-Type、响应）完全不变。

## 调用约定

- **URL**：`/api/mng/{key}`，`key` 从下方白名单表查
- **方法**：必须与白名单登记一致，否则返回 405
- **请求头**：
  - `Authorization: Bearer {token}` 必带（本服务先验签再原样转发给 mng）
  - `Content-Type` 按 mng 文档设置（`application/json` / `multipart/form-data` 等），原样透传
- **query / body**：原样透传，按 mng 文档传
- **响应**：状态码、body、content-type 原样返回，按 mng 文档处理

## 当前白名单

| key | 方法 | mng 路径 | 用途 |
|---|---|---|---|
| `feedback.add` | POST | `/api/feedbacks` | 提交系统反馈 |
| `feedback.attachments` | POST | `/api/feedbacks/attachments` | 上传反馈附件 |

> 后续新增 key 会在这张表追加，前端无需改其它代码。

## 示例：提交系统反馈（含附件）

```javascript
const token = '...' // 用户登录后拿到的 JWT

// 1) 上传附件（可选）
const form = new FormData()
form.append('files', fileInput.files[0])
form.append('files', fileInput.files[1])

const uploadRes = await fetch('/api/mng/feedback.attachments', {
  method: 'POST',
  headers: { Authorization: `Bearer ${token}` },
  body: form, // 不要手动设 Content-Type，浏览器会自动带 boundary
}).then(r => r.json())
// uploadRes.data.attachments 即附件列表

// 2) 提交反馈
const res = await fetch('/api/mng/feedback.add', {
  method: 'POST',
  headers: {
    Authorization: `Bearer ${token}`,
    'Content-Type': 'application/json',
  },
  body: JSON.stringify({
    content: '点击登录按钮后页面白屏。',
    feedbackType: 'bug',          // suggestion / bug / complaint / other
    contact: '13800000000',        // 可选
    attachments: uploadRes.data.attachments, // 可选
  }),
}).then(r => r.json())

// res.data.feedbackNo 是反馈编号，可用于对外追踪
```

字段细节、错误码、附件大小限制等请以 mng 的《系统反馈接口文档》为准，本服务不额外校验、不改写。

## 错误响应（本服务自己产生）

| HTTP | 场景 | body |
|---|---|---|
| 401 | 缺少/无效/过期 token | `{"detail": "..."}` |
| 404 | key 不在白名单 | `{"detail": "未知的 mng 透传 key: xxx"}` |
| 405 | 方法与白名单不一致 | `{"detail": "{key} 仅支持 {METHOD}"}` |
| 500 | `MNG_INTENT_URL` 未配置 | `{"detail": "MNG_INTENT_URL not configured"}` |

mng 自己返回的错误（400/404/422/500 等）原样透传给前端，结构遵循 mng 文档的 `{code, message, data}` 封包。

## 旧接口保持不变

以下 4 个旧透传接口**继续可用、不受本次改动影响**，前端无需迁移：

- `GET /api/presentation/cards`
- `GET /api/presentation/custom-components`
- `POST /systemFeedbacks/add`
- `GET /api/portal/notifications`

新接口请一律走 `/api/mng/{key}`。

## 附件 URL 访问

mng 返回的附件 `url` 是 `/api/uploads/feedbacks/...` 相对路径，**直接拼本服务前端域名即可**（由前端 dev server / Nginx `/api` 路由处理），不需要也不能改成 `/api/mng/...`。
