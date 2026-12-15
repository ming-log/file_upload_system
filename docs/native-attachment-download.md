# 单个作业附件的浏览器原生下载方案

设计稿 v1 · 适用学生端、教师端及复用同一接口的管理员。下文新增接口、表和配置均待实现。

## 1. 用户体验与范围

用户点击附件后，当前按钮立即显示“正在准备下载…”。授权成功后浏览器开始接收文件，页面提示“已发起下载，请在浏览器下载列表查看进度”。用户可以继续查看其他作业。页面不显示推算的百分比，也不宣称已保存成功。

验收的关键是在慢速网络下，**文件尚未传完时，浏览器就已经出现下载任务，已接收字节持续增长**。具体是否显示速度、百分比、剩余时间由浏览器决定。高速网络下小文件仍可能瞬间完成。

| 当前入口 | 本次处理 |
| --- | --- |
| 学生 MyAssignmentsPage.tsx、教师 AssignmentsPage.tsx 的 downloadFile | 移除先读完整 Blob 再保存的流程 |
| 教师 ExportJobsDialog.tsx 和 exportJobs.ts | 已通过一次性链接下载，保留任务生成、轮询和下载行为 |
| api.ts 的旧同步 ZIP 方法、教师端本地生成的未交名单 CSV | 保持兼容，保留本地 CSV 使用的 downloadBlob |
| 上传、断点续传上传、存储布局 | 不变 |

## 2. 请求流程与契约

以下路径从浏览器视角书写。frontend/nginx.conf 会去掉 /api 前缀，FastAPI 路由沿用现有写法。

~~~mermaid
sequenceDiagram
    actor U as 用户
    participant P as 作业页面
    participant A as FastAPI
    participant D as 共享数据库
    participant B as 浏览器下载管理器
    participant S as 本地磁盘或 MinIO
    U->>P: 点击下载
    P->>A: POST 申请链接，带 Bearer 登录凭据
    A->>D: 复核会话、提交权限、附件归属，保存凭据摘要
    A-->>P: 返回短时 URL 和过期时间
    P->>B: 触发同源下载
    B->>A: GET 一次性 URL
    A->>D: 复核当前权限并原子核销
    A->>S: open_stream
    A-->>B: 响应头，包含文件名和已知长度
    loop 分块发送
        S-->>A: 文件块
        A-->>B: 写入响应
    end
~~~

### 第一步，页面申请链接

~~~http
POST /api/submissions/{submission_id}/file/download-token
Authorization: Bearer <登录凭据>
Content-Type: application/json

{"storageId":"course/assignment/student/object-key"}
~~~

storageId 可能包含斜杠，放在 JSON 请求体内。只接受非空字符串，按现有存储键长度限制校验。客户端不传用户身份、文件名、大小或磁盘路径。

~~~http
HTTP/1.1 200 OK
Cache-Control: no-store
Content-Type: application/json

{"url":"/api/submission-downloads/<随机凭据>","expiresAt":"2026-12-15T10:02:00+08:00"}
~~~

沿用现有 API 错误结构和登录过期处理。未登录返回 401，权限不足返回 403，提交或附件不存在返回 404，参数格式错误返回 422。签发阶段仅查询元数据，避免提前读取文件或重复拉取 MinIO 对象。

### 第二步，浏览器请求文件

~~~http
GET /api/submission-downloads/{token}
~~~

**链接本身就是临时凭据。** 会话复核能确认签发人的权限仍有效，无法证明打开链接的人就是签发人。任何在过期前拿到链接的人都可能抢先使用。禁止复制分享、写入本地持久化存储或上报分析平台。

请求无需自定义 Authorization 头。新增路径独立于提交 ID 路由。成功响应示例使用 10 MiB 文件。

~~~http
HTTP/1.1 200 OK
Content-Type: application/octet-stream
Content-Disposition: attachment; filename="work.zip"; filename*=UTF-8''work.zip
Content-Length: 10485760
Cache-Control: private, no-store
X-Content-Type-Options: nosniff
Referrer-Policy: no-referrer
Accept-Ranges: none
~~~

复用 submissions.py 的 _content_disposition，先清理路径分隔符和控制字符。长度取可信文件元数据，缺失时优先使用打开的流已有的长度信息，不为计算长度读完整文件。未知长度时省略 Content-Length，浏览器可能只显示已下载字节。零字节文件应正常返回 0。

## 3. 后端开发步骤

1. 在 backend/app/api/routes/submissions.py 抽取附件查找函数，原 GET、签发和兑换共用。先执行 require_accessible_submission，再精确匹配 submission.files 中的 storageId。学生须是提交人且仍在课程内，教师和管理员沿用 require_manage_assignment。禁止直接以请求中的对象键调用存储。
2. 新增 backend/app/services/submission_download_service.py。参考 export_job_service.py 的 create_download_token 和 resolve_download_token，独立保存附件授权，避免伪造导出任务。POST 使用 require_roles 和现有登录依赖。使用 secrets.token_urlsafe(32)，只落库 SHA-256 摘要。建议新增 SUBMISSION_DOWNLOAD_TOKEN_SECONDS，默认 120 秒，与导出默认值一致。
3. 在 backend/app/models.py 注册表，纳入现有 app.migrate_database upgrade 和迁移测试。所有副本使用同一数据库和可访问同一对象的存储。无需新增 Redis 或后台下载任务。

| submission_download_tokens 字段 | 用途 |
| --- | --- |
| token_hash | 64 位十六进制摘要，主键 |
| owner_id、session_id | 签发用户与服务端会话标识，沿用现有会话标识保护方式 |
| auth_snapshot | 用服务端密钥对签发时账号、角色和当前凭据指纹做 HMAC，字段按固定顺序无歧义序列化 |
| submission_id、storage_id | 精确绑定单个附件，类型与原字段对齐 |
| created_at、expires_at、used_at | 采用现有统一时钟，used_at 初始为空，expires_at 建索引 |

4. GET 校验凭据格式并按摘要查找。复用 SharedAuthState.load_user_and_session 和 AuthService 的账户检查，按当前用户重新计算并恒时比较 auth_snapshot，重新构造 CurrentUser 并复核附件权限。登出、会话过期、密码或角色变化、退课、附件移除都应阻止新的下载。若启用了旧版无 session_id 的 JWT 兼容模式，签发时返回专用错误并提示重新登录。
5. 权限通过后执行条件更新。以数据库更新行数为准，只有一行更新成功且事务提交后才能打开文件。签发和兑换均使用短事务，流传输前释放数据库连接，避免慢速下载占满连接池。

~~~sql
UPDATE submission_download_tokens
SET used_at = :now
WHERE token_hash = :hash AND used_at IS NULL AND expires_at > :now;
~~~

6. 复用 open_stream、_iter_stream 和 StreamingResponse，保持现有 1 MiB 分块作为基线。新接口禁止回退到整文件 load。正常完成、客户端取消和读取异常均关闭流、归还 MinIO 连接。已开始的下载可持续超过 120 秒。凭据过期只限制开始时间。
7. 在现有维护流程按 expires_at 分批删除过期记录，包括已用记录。清理前已用或过期返回 410，未知或已清理返回 404。并发重复兑换只有一个成功。HEAD 不核销，首版忽略 Range 并返回完整 200，不声明支持续传。

## 4. 前端与失败处理

- 在 frontend/src/app/api.ts 增加 submissionsApi.createFileDownloadToken，复用现有鉴权、时间同步和错误解析。两个页面调用同一个附件下载辅助函数，按提交和文件组合键防重复点击，签发结束后释放按钮。
- 只接受匹配 `^/api/submission-downloads/[A-Za-z0-9_-]{43}$` 的相对地址，再用 URL 校验同源。拒绝外站、查询串、片段和额外路径。沿用导出功能的同源校验思路，保持两个入口的路径白名单独立。
- 建议用一个按请求创建的同源隐藏 iframe 导航到下载地址，依靠 attachment 触发原生下载。这样 GET 返回错误时不会覆盖作业页面。禁止用 fetch 预读、探测 GET 或预加载链接。不要在触发后立即移除 iframe，以免取消尚未接管的请求。
- GET 失败统一返回不含附件头的同源静态错误页，保留 HTTP 错误码，设置 no-store，仅提供固定错误标识。iframe 的 load 回调只处理可识别的错误页，显示“下载未开始，请重新点击下载”。成功下载通常不会触发 load，不据此判断完成。对未收到回调的 iframe 做延迟回收，回收时机需通过慢首包和长下载测试。若目标浏览器限制 iframe 下载，提供用户主动点击的同源链接重新签发并触发，避免重复使用旧凭据。
- 传输中断由浏览器提示。用户重新点击时重新授权、从头下载。首版不支持断点续传。若以后需要续传，需单独设计会话授权、对象版本校验、Range 和 206 响应。

## 5. 部署、排查与验收

项目内 Nginx 已配置 proxy_buffering off，API 访问日志已省略 URI。上线前核查实际外层网关、CDN、错误日志、应用日志和监控，禁止缓存下载响应或记录原始链接、登录凭据、存储键。公网使用 HTTPS。保留请求 ID、状态码、发送字节数和耗时。

| 测试 | 通过条件 |
| --- | --- |
| 10 MiB 文件，测试代理限速 1 MiB/s | 传输约 10 秒，结束前已出现原生任务，能观察到接收量增长。页面只获取小型授权 JSON |
| 学生、教师分别下载，中文名、空格、零字节、大文件 | 文件名正确，原文件与下载文件 SHA-256 一致，页面仍可操作 |
| 越权提交、跨提交替换对象键、签发后退出或移除附件 | 拒绝且不发送文件内容，原页面保留，重试提示有效 |
| 同一链接并发请求、跨副本签发与兑换、过期后请求 | 最多一次成功。未过期可跨副本使用，过期拒绝，进行中的长下载不被截断 |
| 取消、存储缺失、传输中断、慢首包 | 释放流和数据库连接，无空白跳转，无错误页被保存为附件，重新申请可重试 |
| 本地磁盘与 MinIO、SQLite 与 PostgreSQL | 覆盖迁移、新旧接口兼容、核销并发和过期清理。导出任务及 CSV 回归通过 |

浏览器自动化统一使用 Playwright MCP。分别记录点击到签发完成、GET 到首字节、首字节到传输完成的耗时。若第一段慢，查会话与数据库。若第二段慢，查存储打开、首块读取和代理缓冲。若第三段慢，对比实际吞吐、出口带宽、并发和 CPU。对照同一文件改造前后的结果。

发布顺序为数据库升级 → 全部后端副本上线并验证 → 前端小范围启用 → 学生和教师端全面启用。保留带 Bearer 的旧 GET 和前端上一版构建以便回滚。若失败率升高，先回退前端，待已签发链接过期再按需回退后端，保留新增表。首版不改代理全局参数、不调整机器规格。
