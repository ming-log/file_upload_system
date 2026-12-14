# 多实例验证码、限流与服务端会话

本文说明 2026-12-14 当前实现中，图形验证码、邮箱验证码、请求限流、可撤销会话及前端同步的运行条件、配置、接口和兼容边界。

## 1. 已实现能力

| 能力 | 实现 |
| --- | --- |
| 共享范围 | 图形验证码、邮箱验证码、发送冷却、用户/IP 窗口限流、尝试次数、服务端会话全部存放在同一业务数据库的 `ext_auth_*` 表中，不使用进程内字典 |
| 验证码保密 | 数据库只保存带 `AUTH_SECRET_KEY` 的 HMAC-SHA256 摘要；明文验证码仅出现在验证码图片或待发送邮件正文中 |
| 原子消费 | 正确验证码通过带“未消费、尝试次数未变、摘要一致”条件的单行 `UPDATE` 消费；并发复用至多一个请求成功 |
| TTL | 图形验证码 5 分钟；邮箱验证码 10 分钟；过期行在后续认证操作中清理，只清理 `ext_auth_*` |
| 尝试限制 | 邮箱验证码最多 5 次；错误次数耗尽后必须重新发送 |
| 发送冷却 | 同一用户 60 秒内只能成功取得一次邮箱验证码；用户每小时最多 5 次、来源每小时最多 20 次 |
| 登录限流 | 学生按“客户端身份 + 学校 + 学号”每 5 分钟 12 次；教师按“客户端身份 + 账号”每 5 分钟 12 次 |
| 图形验证码限流 | 每个客户端身份 5 分钟 30 次，并有 1 秒刷新冷却 |
| 会话撤销 | JWT 携带 `sid`，每次请求联合读取 `users` 与 `ext_auth_sessions`；退出、指定撤销、撤销其他会话立即生效 |
| 凭据失效 | 新 JWT 还携带不可逆 `cred`，绑定当前密码哈希与邮箱；密码或邮箱改变后旧令牌同时因会话撤销和指纹不一致而失效 |
| 当前客户端同步 | `/auth/email/verify` 在改密/换邮箱事务内撤销全部旧会话，并返回新 `access_token`；前端先替换令牌再读取 `/me` |
| 旧 JWT | 默认拒绝没有 `sid`/`cred` 的旧令牌，升级后需要重新登录。仅在明确限时的迁移窗口可设置 `AUTH_LEGACY_JWT_COMPAT=true`；该窗口不能逐会话撤销 |
| 离线退出 | 前端始终清除本机令牌；网络失败时提示“服务器会话可能保留到到期或被撤销”，不伪报服务端已撤销 |

## 2. 共享条件与部署要求

1. 所有后端实例必须配置相同的 `DATABASE_URL`，并连接到可访问的同一数据库。
2. 所有实例必须配置相同的强 `AUTH_SECRET_KEY`。生产环境仍由现有认证启动校验要求至少 32 字符；密钥不一致会导致验证码摘要和会话内凭据指纹无法互相校验。
3. 数据库账号在首次使用认证扩展功能时需要具备创建 `ext_auth_*` 表和索引的权限。若希望启动前完成结构检查，可由运维显式运行一次性预检命令（见第 4 节）。
4. PostgreSQL 是推荐的多实例后端。SQLite 仅在多个实例确实指向同一文件且有可靠文件锁时可用；它仍受单写者和数据库文件所在文件系统限制，不应把网络文件系统当成通用多实例方案。
5. 生产反向代理必须正确维护客户端 IP。应用在直连方为回环/私网代理时读取首个 `X-Forwarded-For`，否则使用 ASGI 连接的 `client.host`；代理应剥离客户端自带的转发头并重写。
6. 不共享 `DATABASE_URL` 的实例之间不会共享验证码、冷却或会话撤销状态。即使部署多个进程，只要连接同一 PostgreSQL，仍可共享。

限流身份落库前会再做 HMAC 摘要，不在扩展表保存账号或 IP 原文。

## 3. 扩展表与惰性 DDL

新增表均以 `ext_auth_` 为前缀：

- `ext_auth_codes`：验证码摘要、绑定邮箱/用途、签发/到期时间、尝试次数、消费时间；
- `ext_auth_rate_windows`：按固定窗口聚合的共享请求计数；
- `ext_auth_cooldowns`：发送/刷新冷却；
- `ext_auth_sessions`：服务端会话、撤销时间、到期时间和受限长度的 User-Agent；
- `ext_auth_user_security`：用户级撤销水位与修订号。

应用导入和启动阶段不执行这些新表的 DDL，也不修改业务表。第一次实际调用验证码、登录或受保护接口时，`CREATE TABLE/INDEX IF NOT EXISTS` 惰性创建扩展结构；因此未迁移的旧库仍可启动。认证依赖无法写入扩展结构时会失败关闭，不退回进程内状态，也不发放不可撤销令牌。

这不是自动业务迁移：不删除、不重命名、不清理任何业务表。升级前仍应按现有部署指南备份数据库和附件。

## 4. 显式结构预检

在不读取 `.env` 的隔离终端中显式传入连接串即可只创建认证扩展结构：

```bash
cd backend
DATABASE_URL='postgresql+psycopg://user:password@db/app' \
AUTH_SECRET_KEY='至少32字符的共享密钥' \
./.venv/bin/python - <<'PY'
import os
from app.db import create_db_engine, create_session_factory
from app.services.shared_auth_state import SharedAuthState

database_url = os.environ["DATABASE_URL"]
engine = create_db_engine(database_url)
session = create_session_factory(engine)()
try:
    SharedAuthState(session).ensure_schema()
finally:
    session.close()
    engine.dispose()
PY
```

命令中的连接串只通过当前显式环境传入，不要复制真实凭据到日志或文档。若现有数据库账号不允许建表，应先在变更窗口由 DBA 按模块生成的表/索引结构完成迁移，再发布支持共享状态的实例。

## 5. 接口变化

### 认证

- `GET /auth/captcha`：响应接口保持 `captchaId`、`image`；增加共享发放限流。
- `POST /auth/login/student`：请求字段保持不变；验证码校验改为共享一次性消费，并增加请求身份限流。
- `POST /auth/login/teacher`：请求字段保持不变；增加登录限流，响应 `access_token` 现在绑定服务端会话。
- `POST /auth/email/send-code`：请求字段保持不变；增加共享冷却、用户/IP 限频和摘要存储。
- `POST /auth/email/verify`：请求字段保持不变；成功响应在原 `status`、`user` 之外增加 `access_token`、`token_type`。旧会话在同一事务中撤销。
- `POST /auth/logout`：撤销当前 `sid`，返回 `{status, revoked}`。

429 响应使用 `detail.error_code=RATE_LIMITED`，`detail.details.retry_after_seconds` 与 `Retry-After` 响应头同时给出建议等待秒数。

### 会话管理

- `GET /me/sessions`：返回 `currentSessionId` 与有效会话列表，每项含 `current`、`createdAt`、`expiresAt` 和缩短存储的 `userAgent`。
- `DELETE /me/sessions/{id}`：仅能撤销当前用户自己的会话。
- `DELETE /me/sessions`：撤销当前用户除当前会话外的其他全部会话。

个人中心提供当前设备标识、其他设备撤销按钮和“撤销其他所有会话”入口。未验证学生仍可访问 `/me`、邮箱验证和会话管理；业务接口继续受现有验证门控。

## 6. JWT 兼容与回滚

- 新令牌包含 `sub`、`acct`、`role`、`iat`、`exp`、`sid`、`cred`。原 30 分钟过期口径不变。
- 每次受保护请求在一条联合 SELECT 中复核用户、服务端会话和用户撤销状态；随后按需比较角色、账号与 `cred`。没有为会话检查额外增加一条查询。
- 旧令牌没有 `sid` 和 `cred`，无法保证逐会话撤销或改密后立即失效，因此默认拒绝。需要按时限兼容时，可显式设置 `AUTH_LEGACY_JWT_COMPAT=true`，仅接受其原有 `exp` 内仍未到期的旧令牌；应尽快移除该开关。
- 回滚到不支持共享会话的旧镜像会使新令牌中的 `sid`/`cred` 被忽略。若安全要求可撤销会话，旧镜像不是兼容回滚目标；应使用同样支持 `ext_auth_*` 和 Argon2id 的上一版本。
- 扩展表使用 `IF NOT EXISTS`，旧镜像不会读取它们，但也不会清理；回滚后新增会话/验证码记录会留待再次升级时按 TTL 清理。

## 7. 前端行为

- 登录遇到 429 时显示服务端返回的冷却秒数并禁用重复提交；图形验证码刷新失败提供可恢复状态和重试说明。
- 邮箱验证码发送遇到 429 时同步采用服务端冷却，不固定假定 60 秒。
- 改密或换邮箱成功后，专用 `session.ts` 先写入新 `access_token`，再让上下文读取 `/me`；不会继续携带已撤销的旧令牌。
- 退出登录先尽力调用 `/auth/logout`。网络离线时仍然清除本机令牌，但提示会明确说明服务器会话可能尚未撤销。
- 会话列表读取失败与撤销失败均展示原位错误和重试入口，不显示成“没有其他设备”。

## 8. 验证范围与限制

专用测试覆盖：两个独立引擎/会话指向同一 SQLite 文件的跨实例签发与消费、图形验证码跨实例、两个线程并发复用、共享冷却、过期、尝试次数、跨实例撤销、退出、改密轮换、受限用户门控及当前用户校验 SQL 条数。

这些测试使用临时数据库和假邮件，不连接生产服务、真实 SMTP、真实 PostgreSQL 或反向代理。PostgreSQL 兼容性来自 SQLAlchemy Core 类型和 PostgreSQL `ON CONFLICT` 分支的代码路径；发布前仍应在目标 PostgreSQL 版本执行同样的双实例与并发验收。SQLite 部署还需按实际磁盘/容器共享方式验证写锁和权限。
