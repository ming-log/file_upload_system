# 作业提交系统前端

React 18 + TypeScript + Vite 6 单页应用，保留蓝白中文界面、桌面侧栏和移动端适配。开发环境通过 `/api` 代理连接 FastAPI；生产由 Nginx 提供静态文件、SPA 回退、API 反向代理和大文件传输边界。

## 环境与命令

- Node.js **20 或更高版本**；Docker 使用 `node:20-alpine`。
- 使用 pnpm；镜像固定 pnpm 10.33，不要用 npm 改写锁文件。
- 开发代理默认指向 `http://localhost:8000`，可用 `VITE_API_TARGET` 覆盖。

```bash
cd frontend
pnpm install --frozen-lockfile
pnpm dev

pnpm test
pnpm typecheck
out="$(mktemp -d /tmp/file-upload-frontend-build.XXXXXX)"
pnpm exec vite build --outDir "$out" --emptyOutDir
```

`pnpm test` 运行 `src/`、`tests/` 下的 Node 测试；`pnpm check` 依次执行测试、类型检查和默认构建。本地验证不要向仓库写 `dist/`。浏览器、响应式、读屏器和真实上传容量由协调者按项目规则统一验收，不能把静态构建当作完整回归。

## 页面与交互

| 路径 | 页面 |
| --- | --- |
| `/users` | 管理员用户管理、单个/批量创建与失败重试 |
| `/classes`、`/classes/:classId` | 班级筛选、学生名单与 Excel 导入 |
| `/courses` | 课程管理 |
| `/assignments` | 作业管理与进度 |
| `/assignments/:assignmentId/submissions` | 名单筛选、附件与异步导出 |
| `/my-assignments` | 学生待办、提交、重交与断点上传 |
| `/profile` | 资料、邮箱验证、改密和会话管理 |

关键行为：

- 后端无时区时间按北京时间解析，聚合时间带 `+08:00`；截止状态使用服务器时钟校准，解析失败禁用提交。
- 学生状态区分“待提交、已交可替换、已截止未交、已交已截止”；重交整单替换附件和备注。
- 小文件继续走原 multipart 快速提交；大文件按 SHA-256 和分片续传，刷新后只保存操作 ID/上传 ID/文件描述，不保存 `File` 正文和令牌。
- 发送邮箱验证码遇到 429 时采用服务端 `retry_after_seconds`；改密/换邮箱成功后先替换新令牌，再刷新 `/me`。
- 退出登录尽力撤销服务端会话；网络失败仍清理本机令牌，但明确提示服务器会话可能尚存。
- 异步导出先创建任务并轮询状态，再凭短时一次性 URL 下载；不在前端持久保存 Bearer 令牌或导出内部路径。
- 批量导入先解析、预览、确认，再提交；失败行可原地修正并只重试失败项，错误清单不回显密码。

## Nginx 与大文件

当前 `nginx.conf`：

- `client_max_body_size 600m`，与后端默认 `SUBMISSION_MAX_REQUEST_MB=600` 对齐；
- `/api/*` 转发到 `homework_backend` upstream；
- `proxy_request_buffering off`、`proxy_buffering off`，上传和导出直接流式转发；
- 连接超时 10 秒，读写/发送超时 1800 秒；
- `X-Forwarded-For` 用 `$remote_addr` 重写，不接受客户端伪造；
- 根 server 默认关闭静态访问日志；`/api/` 使用 `api_sanitized` JSON 格式，不含 URI、查询串、客户端地址、User-Agent、Referer 或正文，并转发 Nginx 生成的 `X-Request-ID`；
- `/assets/*` 长期缓存，HTML 重新验证，缺失静态资源返回 404，前端路由回退 `index.html`。

单机 Compose 中 upstream 只有 `backend` 一个服务名；多实例 Compose 中 Docker DNS 把该名称解析为全部后端副本地址。扩展/重建后端副本后要重新创建 `frontend`，让 Nginx 刷新地址表。前面如还有负载均衡、CDN 或 WAF，必须同步开放请求体与超时。

修改请求上限时，要同时调整 `SUBMISSION_MAX_REQUEST_MB`、业务总量、作业单件限制和所有上游代理。Nginx 配置在镜像内，改完必须重建前端镜像并执行 `nginx -t`。不得把 `/api/export-jobs/downloads/{token}` 或名单搜索查询串重新加入 access log。

## 会话与安全边界

令牌当前保存在 `localStorage`，通过 Bearer 头发送；服务端会话可由个人中心撤销。若未来改为 HttpOnly 同源会话，必须同步设计代理、CSRF、上传下载与登出，不能只改前端存储位置。正式环境必须 HTTPS 且 `CORS_ORIGINS` 只列真实访问来源。

自动测试覆盖时间解析、截止状态、附件混选、名单筛选、CSV 安全、批量导入映射、断点续传纯逻辑和导出状态辅助函数。真实代理 413/504、大文件、真实软键盘和存储故障仍需部署环境验证。
