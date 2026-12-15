# 作业提交系统后端

FastAPI + SQLAlchemy 2.x 后端，保留现有 REST 路径、数组响应和中文错误语义。管理员拥有全局权限，教师按本人班级/课程/作业隔离，学生只能访问本班任务和本人提交。完整生产部署见 [DEPLOY.md](../DEPLOY.md)，扩展参数与多实例边界见 [docs/extensions/deployment.md](../docs/extensions/deployment.md)。

## 目录与能力

```text
backend/
├── app/
│   ├── main.py                     # 应用工厂、CORS、健康检查
│   ├── config.py                   # backend/.env 加载；真实环境变量优先
│   ├── db.py                       # SQLite/PostgreSQL 引擎；仅空库初始化
│   ├── db_constraints.py           # 身份键扩展表
│   ├── migrate_database.py         # 显式升级、离线 SQLite -> PostgreSQL
│   ├── migrate_passwords.py        # 离线历史明文密码迁移
│   ├── create_admin.py             # 幂等创建首个管理员
│   ├── export_worker.py            # 独立异步导出 worker
│   ├── cleanup_resumable.py        # 断点上传超时清理
│   ├── maintenance.py              # 附件盘点、重试与离线备份恢复 CLI
│   ├── telemetry.py                # 无路径/查询串/正文的结构化请求指标
│   ├── api/                        # 路由、权限范围、序列化、错误映射
│   ├── services/                   # 认证、共享状态、传输、导出、维护
│   └── adapters/                   # 本地磁盘/MinIO、SMTP
├── tests/                          # 属性、单元、集成和数据库测试
├── uvicorn-logging.json            # 生产日志配置：关闭 access logger，保留 telemetry/错误
└── pyproject.toml
```

### 认证与共享状态

- 新密码使用 Argon2id；读接口不返回密码或哈希。历史明文仍可登录，但只在离线维护窗口显式迁移。
- 图形验证码、邮箱验证码、冷却、限流、服务端会话和撤销水位保存在数据库 `ext_auth_*` 表；不使用进程内字典。
- JWT 带 `sid` 和不可逆凭据指纹 `cred`；退出、撤销设备、改密/换邮箱后旧令牌失效。
- 多实例必须共享同一 `DATABASE_URL` 和相同 `AUTH_SECRET_KEY`。扩展表在首次认证功能使用时独立、幂等创建；应用导入不会迁移业务库。
- `/me/sessions` 可查看和撤销当前用户会话。邮箱验证成功会轮换令牌，前端先写入新令牌再读取 `/me`。

### 提交、断点续传与导出

- 原有 multipart 提交接口保留。学生可上传多个附件，服务端复核实际字节数、扩展名、数量和总大小。
- `/submissions/resumable` 提供分片上传、续传、整单校验、幂等完成和取消；元数据库与分片位于 `UPLOAD_TEMP_DIR/resumable`，完成前重新校验班级和截止时间。
- `/export-jobs` 默认单机由 Web 内有界线程池消费；多实例使用 `python -m app.export_worker`。任务使用数据库租约和 `claim_token` 原子领取，成品保存在共享 `EXPORT_JOB_DIR`。
- 原有同步 ZIP 下载保留。新异步下载使用短时一次性 URL；数据库和响应不暴露内部路径或对象存储凭据。
- `python -m app.maintenance` 默认只读盘点；实际删除必须同时传 `--execute --confirm-delete`。
- 作业截止后的自动归档由 `app.archive_worker` 负责：首次启用时间、单打包租约、稳定快照、T+168h 权限、T+144h 提醒、逐文件安全清理和管理员删除墓碑均持久化。开关默认关闭；接口、灰度步骤与风险见 [assignment-archive-core.md](../docs/assignment-archive-core.md)。

## 开发启动

需要 Python 3.11+；项目 Docker 镜像使用 Python 3.12。默认文件 SQLite + 本地磁盘，无需外部服务。

```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
python -m pip install -e ".[test]"
python -m app.create_admin --account admin --email admin@example.invalid
python -m uvicorn app.main:app --reload --port 8000
```

- 健康检查：`GET /health`
- OpenAPI：`GET /docs`
- 管理员可通过 `/internal/observability` 查看内存聚合的请求、错误码、延迟、事件循环和进程资源快照；不写业务库。
- PostgreSQL 驱动仅在需要时安装：`python -m pip install -e ".[postgres]"`；Docker 镜像默认包含。
- 直接访问后端时路径不带 `/api`；Nginx 或 Vite 把浏览器 `/api/*` 去前缀后转发。
- 开发 Compose 不自动创建管理员；新 volume 首次启动后执行一次 `python -m app.create_admin`。已有管理员时命令幂等跳过。
- 生产容器和手工启动必须保持 `--no-access-log --log-config ./uvicorn-logging.json`：默认 access log 会记录下载 token 路径和名单查询串。应用 telemetry 只记录 request ID、路由模板、状态码、耗时和错误码，不含 URI 实际值、查询串、正文、Authorization 或账号。

## 主要接口

| 方法与路径 | 说明 |
| --- | --- |
| `GET /auth/schools`、`GET /auth/captcha` | 学校列表与图形验证码 |
| `POST /auth/login/student`、`POST /auth/login/teacher` | 学生/教职工登录 |
| `POST /auth/email/send-code`、`POST /auth/email/verify` | 邮箱验证/换邮箱/改密 |
| `POST /auth/logout` | 撤销当前服务端会话 |
| `GET /me`、`PUT /me`、`GET /me/sessions` | 当前用户、资料与会话 |
| `DELETE /me/sessions/{id}`、`DELETE /me/sessions` | 撤销指定/其他会话 |
| `POST /assignments/{id}/submissions` | 兼容 multipart 提交/整单重交 |
| `POST /submissions/resumable` | 创建多文件断点上传 |
| `GET /submissions/resumable/{uploadId}` | 查询已传分片和缺失分片 |
| `PUT /submissions/resumable/{uploadId}/files/{fileId}/chunks/{index}` | 原始二进制分片上传 |
| `POST /submissions/resumable/{uploadId}/verify` | 分片与整文件摘要校验 |
| `POST /submissions/resumable/{uploadId}/complete` | 幂等完成并保存提交 |
| `DELETE /submissions/resumable/{uploadId}` | 取消并清理暂存 |
| `POST/GET /export-jobs` | 创建/列出当前用户异步导出任务 |
| `POST /export-jobs/{id}/cancel`、`/retry` | 取消/重试任务 |
| `POST /export-jobs/{id}/download-token` | 创建短时一次性下载 URL |
| `GET /export-jobs/downloads/{token}` | 一次性下载成品 |
| `/users`、`/classes`、`/courses`、`/assignments`、`/submissions` | 原数组接口及受控 CRUD |

教师详情、写入、名单、附件和导出都执行对象级归属校验；角色变化、账号失效、密码清空或会话撤销会在下一次受保护请求生效。具体错误码与断点协议见 [sessions.md](../docs/extensions/sessions.md)、[resume.md](../docs/extensions/resume.md)、[export.md](../docs/extensions/export.md)。

## 环境变量

应用加载 `backend/.env`，但已存在的真实环境变量优先。模板见 [.env.example](.env.example)；禁止提交或共享真实文件。

| 分组 | 变量 |
| --- | --- |
| 运行 | `APP_ENV`、`AUTH_SECRET_KEY`、`AUTH_LEGACY_JWT_COMPAT`、`CORS_ORIGINS` |
| Telemetry | `TELEMETRY_ENABLED`、`TELEMETRY_LOG_REQUESTS`、`TELEMETRY_EXPOSE_ENDPOINT`、`TELEMETRY_LOOP_INTERVAL_SECONDS`、`TELEMETRY_RESOURCE_CACHE_SECONDS` |
| 数据库 | `DATABASE_URL`、`DATABASE_POOL_SIZE`、`DATABASE_MAX_OVERFLOW`、`DATABASE_POOL_RECYCLE_SECONDS` |
| 存储 | `STORAGE_BACKEND`、`STORAGE_DIR`、`STORAGE_TIMEOUT_SECONDS`、`STORAGE_IO_CONCURRENCY` |
| 上传 | `SUBMISSION_MAX_FILES`、`SUBMISSION_MAX_TOTAL_MB`、`SUBMISSION_MAX_REQUEST_MB`、`SUBMISSION_CHUNK_SIZE_MB`、`SUBMISSION_COMMENT_MAX_CHARS` |
| 断点续传 | `UPLOAD_TEMP_DIR`、`SUBMISSION_RESUME_CHUNK_MB`、`SUBMISSION_RESUME_MAX_CHUNKS`、`SUBMISSION_RESUME_TTL_SECONDS` |
| 附件下载 | `SUBMISSION_DOWNLOAD_TOKEN_SECONDS` |
| 导出 | `EXPORT_TEMP_DIR`、`EXPORT_JOB_DIR`、`EXPORT_MAX_MB`、`EXPORT_TIMEOUT_SECONDS`、`EXPORT_CHUNK_SIZE_MB`、`EXPORT_JOB_*` |
| 维护 | `MAINTENANCE_STATE_DIR`、`MAINTENANCE_ORPHAN_RETENTION_SECONDS`、`MAINTENANCE_TASK_MAX_ATTEMPTS`、`MAINTENANCE_TASK_LEASE_SECONDS` |
| 归档 | `ASSIGNMENT_ARCHIVE_ENABLED`、`ASSIGNMENT_ARCHIVE_CLEANUP_ENABLED`、`ASSIGNMENT_ARCHIVE_REMINDER_ENABLED`、`ASSIGNMENT_ARCHIVE_*` |
| MinIO | `MINIO_ENDPOINT`、`MINIO_REGION`、`MINIO_ACCESS_KEY`、`MINIO_SECRET_KEY`、`MINIO_BUCKET`、`MINIO_SECURE`、`MINIO_NETWORK_TIMEOUT_SECONDS` |
| SMTP | `SMTP_HOST`、`SMTP_PORT`、`SMTP_USERNAME`、`SMTP_PASSWORD`、`SMTP_FROM`、`SMTP_TLS`、`SMTP_ALLOW_INVALID_CERTS`、`SMTP_PROXY` |

生产要求 `AUTH_SECRET_KEY` 至少 32 字符；多实例的所有 Web/worker 必须一致。完整默认值见 [扩展部署参数表](../docs/extensions/deployment.md#2-实际配置参数)。

## 数据库与迁移安全

- SQLite 是默认后端；PostgreSQL 使用 `postgresql+psycopg://`。
- `create_all()` 只在数据库完全没有表时初始化新库。已有库的导入/启动不补列、不建索引、不清理数据。
- 已有库的身份键、查询索引和短时附件下载凭据表使用显式 `python -m app.migrate_database upgrade --database-url ...`。先备份、停写并在副本演练。
- 新库可自动建立核心表、身份键扩展表和短时附件下载凭据表；认证/导出扩展表按首次功能使用惰性创建。
- 离线 SQLite 复制到全新 PostgreSQL、密码迁移和回滚步骤见 [升级指南](../docs/upgrade-guide.md)。

## 隔离测试

后端测试只能复制 `app`、`tests`、`pyproject.toml` 到独立 `/tmp` 目录，不复制 `.env*`，不连接现有业务库、真实 SMTP 或生产服务：

```bash
set -euo pipefail
repo="$PWD"
tmp="$(mktemp -d /tmp/file-upload-backend-test.XXXXXX)"
cp -a backend/app backend/tests backend/pyproject.toml "$tmp"/
cd "$tmp"
DATABASE_URL="sqlite+pysqlite:///$tmp/test.db" \
STORAGE_BACKEND=local \
STORAGE_DIR="$tmp/storage" \
UPLOAD_TEMP_DIR="$tmp/upload-tmp" \
EXPORT_TEMP_DIR="$tmp/export-tmp" \
EXPORT_JOB_DIR="$tmp/export-tmp/jobs" \
MAINTENANCE_STATE_DIR="$tmp/maintenance" \
AUTH_SECRET_KEY="test-only-secret-key-0123456789abcdef" \
APP_ENV=test \
SMTP_HOST=127.0.0.1 \
SMTP_PORT=1 \
SMTP_TLS=none \
HYPOTHESIS_PROFILE=fast \
"$repo/backend/.venv/bin/python" -m pytest -q
```

专项测试覆盖共享认证双实例/并发消费、断点上传恢复与权限、异步导出领取/取消/重试、附件维护回收/备份恢复、PostgreSQL 迁移 SQL 路径，以及请求 ID/telemetry 日志不含查询串、令牌和账号。自动测试使用临时 SQLite、本地临时存储和邮件/存储替身；真实 PostgreSQL、MinIO、SMTP、Nginx、共享卷和容量仍需部署环境验收。
