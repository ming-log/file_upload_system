# 作业提交系统

面向学生、教师和管理员的作业提交与教学管理系统，保留蓝白中文界面、桌面侧栏和移动端适配。功能覆盖账号与验证、班级/课程/作业、多附件提交与重交、名单筛选、异步导出、断点续传、会话撤销和附件维护。

当前工作区代码是唯一功能依据；生产部署见 [DEPLOY.md](DEPLOY.md)，扩展部署与参数见 [docs/extensions/deployment.md](docs/extensions/deployment.md)，升级和回滚见 [docs/upgrade-guide.md](docs/upgrade-guide.md)。

## 已实现范围

**核心业务：**

- 管理员全局管理；教师仅管理本人班级、课程、作业及相关提交/导出；学生仅访问本班任务和本人提交。
- 新密码使用 Argon2id，读接口不返回密码或哈希；历史明文可登录但不在登录时自动改写。
- 未验证学生只访问 `/me`、邮箱验证和会话管理；业务接口由后端角色与验证门控保护。
- 学生提交支持多附件、截止复核、整单重交、旧附件引用保护和存储/数据库失败补偿。
- 原有 `/users`、`/classes`、`/courses`、`/assignments`、`/submissions` 数组接口继续保留。

**扩展能力：**

- 图形/邮箱验证码、冷却、限流和服务端会话存入共享数据库扩展表；JWT 带 `sid`/`cred`，支持退出、逐会话撤销及改密/换邮箱后失效。
- 学生多文件断点续传使用共享暂存目录中的独立元数据库和分片；刷新后重选文件可只补传缺失分片。
- 持久化异步导出默认由 Web 进程内有界执行器消费；需要多实例时使用独立 `export_worker`，任务通过数据库租约原子领取。
- 附件维护 CLI 默认只读盘点，实际删除必须显式二次确认；提供 SQLite + 附件离线备份/隔离恢复工具。
- 默认文件 SQLite 单机零外部服务；可选 PostgreSQL 迁移、增量身份键/索引升级和多实例 Compose。
- 生产 Uvicorn 默认关闭 access log；Nginx `/api/` 使用不含路径/查询串/客户端地址的结构化脱敏日志，应用保留路由模板级 telemetry、请求 ID 和必要错误告警。
- 前端保留懒加载、路由深链接、移动端布局、页面级错误/重试和响应式名单；新增断点上传与导出任务状态。

## 技术栈

- 后端：Python 3.11+、FastAPI、SQLAlchemy 2.x、Pydantic v2、JWT、Argon2id。
- 前端：React 18、TypeScript、Vite 6、Tailwind CSS 4、Radix UI、React Router。
- 数据：默认文件 SQLite；可选 PostgreSQL 16 + psycopg 3；附件默认本地磁盘，也可配置 MinIO。
- 部署：前后端容器；Nginx 提供静态文件、SPA 回退、API 反向代理和大文件流式转发。

## 本地开发

### 后端

```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
python -m pip install -e ".[test]"
python -m app.create_admin --account admin --email admin@example.invalid
python -m uvicorn app.main:app --reload --port 8000
```

接口文档位于 `http://localhost:8000/docs`，健康检查为 `/health`。需要 PostgreSQL 时再安装 `python -m pip install -e ".[postgres]"`；容器镜像已包含该驱动。已有库升级前先备份，并显式执行 `python -m app.migrate_database upgrade`，不要在应用启动时自动迁移。

### 前端

```bash
cd frontend
pnpm install --frozen-lockfile
pnpm dev
```

前端默认在 `http://localhost:5173`，Vite 将 `/api` 代理到 `http://localhost:8000`。可用 `VITE_API_TARGET` 覆盖后端地址；不要改用 npm 改写锁文件。

## Docker 运行模式

### 本地开发 Compose

```bash
docker compose up -d --build
docker compose exec backend python -m app.create_admin \
  --account admin --email admin@example.invalid
```

使用单个 `backend_data` volume，默认文件 SQLite + 本地附件 + Web 内联导出 worker，零外部服务。已有管理员时初始化命令幂等跳过。开发配置的开发占位密钥不可用于生产。

### 普通单机生产

```bash
cp .env.prod.example .env.prod
chmod 600 .env.prod
# 填写 AUTH_SECRET_KEY、ADMIN_PASSWORD、CORS_ORIGINS 等
docker compose -f docker-compose.prod.yml --env-file .env.prod config -q
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --force-recreate
```

默认数据库 `/data/homework.db`、附件 `/data/uploaded_files`，临时/导出/维护目录位于 `/data/tmp`。缺失或弱 `AUTH_SECRET_KEY` 会阻止启动；管理员口令只用于一次性初始化，Web 进程启动前会 `unset`。

### 可选多实例

`docker-compose.multi.yml` 增加 PostgreSQL、至少两个 Web 副本、统一签名密钥与共享权限/会话状态、共享附件与暂存卷、独立导出 worker、显式 `init`/`migrate`/`ops` 服务。基本顺序：

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod up -d postgres
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile bootstrap run --rm init
docker compose -f docker-compose.multi.yml --env-file .env.prod up -d
```

完整变量、静态验证、扩容、维护清理、备份与回滚见 [docs/extensions/deployment.md](docs/extensions/deployment.md)。

## 关键配置

| 变量 | 说明 |
| --- | --- |
| `DATABASE_URL` | SQLite 或 `postgresql+psycopg://`；多实例必须指向同一 PostgreSQL |
| `AUTH_SECRET_KEY` | JWT、验证码摘要、限流和会话指纹共享密钥；生产至少 32 字符 |
| `AUTH_LEGACY_JWT_COMPAT` | 旧 JWT 限时兼容，默认 `false` |
| `APP_ENV` | `production` 时拒绝弱/缺失签名密钥 |
| `STORAGE_BACKEND` / `STORAGE_DIR` | 本地磁盘或 MinIO；本地多实例必须共享可靠卷 |
| `SUBMISSION_MAX_REQUEST_MB` | 应用请求边界，默认 600；必须与 Nginx 对齐 |
| `UPLOAD_TEMP_DIR` | 请求临时文件与断点元数据库/分片根目录 |
| `EXPORT_JOB_DIR` | 异步导出成品共享目录 |
| `EXPORT_JOB_INLINE_WORKER` | 单机默认 `true`；多实例固定 `false` |
| `MAINTENANCE_STATE_DIR` | 独立维护任务状态库目录 |
| `TELEMETRY_LOG_REQUESTS` | 输出无实际路径/查询串/正文/凭据的 JSON 请求汇总，默认 `true` |
| `TELEMETRY_EXPOSE_ENDPOINT` | 管理员专用 `/internal/observability` 聚合快照开关 |

完整参数和默认值见 [扩展部署参数表](docs/extensions/deployment.md#2-实际配置参数) 与后端 [.env.example](backend/.env.example)。禁止把真实 `.env*`、连接串、口令或用户数据放入日志、聊天和提交。

## 权限与数据边界

- 管理员/教师按账号登录，学生按“学校 + 学号”登录；同校学号唯一，不同学校可重复。
- 新密码、重置密码和管理员初始口令都写 Argon2id；编辑留空表示不修改。
- 教师不可跨账号读取或修改班级、课程、作业、提交和导出；学生不能访问其他班或其他人的附件。
- 未验证学生业务访问返回门控错误；邮箱验证成功后在事务内撤销旧会话并返回新令牌。
- 截止时刻本身仍允许提交；以服务器完成接收、校验和落库时的时间为准。
- 断点完成会再次校验班级与截止时间；旧上传晚到不能覆盖更新回执。
- 删除、清理和恢复均保留现有级联/引用语义，不猜测性删除非系统生成附件。

## 验证

### 后端隔离测试

只复制 `backend/app`、`backend/tests`、`backend/pyproject.toml` 到 `/tmp`，不复制 `.env*`，显式指定临时数据库、存储、上传/导出目录和假邮件：

```bash
set -euo pipefail
repo="$PWD"
tmp="$(mktemp -d /tmp/file-upload-backend-test.XXXXXX)"
cp -a backend/app backend/tests backend/pyproject.toml "$tmp"/
cd "$tmp"
DATABASE_URL="sqlite+pysqlite:///$tmp/test.db" \
STORAGE_BACKEND=local STORAGE_DIR="$tmp/storage" \
UPLOAD_TEMP_DIR="$tmp/upload-tmp" EXPORT_TEMP_DIR="$tmp/export-tmp" \
EXPORT_JOB_DIR="$tmp/export-tmp/jobs" MAINTENANCE_STATE_DIR="$tmp/maintenance" \
AUTH_SECRET_KEY="test-only-secret-key-0123456789abcdef" \
APP_ENV=test SMTP_HOST=127.0.0.1 SMTP_PORT=1 SMTP_TLS=none \
HYPOTHESIS_PROFILE=fast \
"$repo/backend/.venv/bin/python" -m pytest -q
```

### 前端

```bash
cd frontend
pnpm test
pnpm typecheck
out="$(mktemp -d /tmp/file-upload-frontend-build.XXXXXX)"
pnpm exec vite build --outDir "$out" --emptyOutDir
```

### 部署静态检查

```bash
python3 -m unittest tests/deployment/test_deployment_configuration.py -v

# Nginx 1.27 语法校验；仅启动一次性测试容器，不启动持久服务。
docker run --rm --add-host backend:127.0.0.1 \
  -v "$PWD/frontend/nginx.conf:/etc/nginx/conf.d/default.conf:ro" \
  nginx:1.27-alpine nginx -t
```

部署测试只用临时合成变量和 `docker compose config`，不读取真实 `.env`；静态回归还检查 Uvicorn `--no-access-log`、独立日志配置、Nginx 脱敏访问日志和 telemetry 开关。协调者另用临时 PostgreSQL 16、两个本机 Uvicorn、共享临时目录、独立导出进程和 Nginx 1.27 容器完成缩减拓扑隔离联调，Playwright MCP 验证 5 MiB 断点跨实例补传、教师 ZIP 下载 CRC/SHA-256 一致，以及停首个后端后其余后端继续读取学生回执；这不等于整套生产 Compose 验收。真实 Docker 全栈、共享卷锁、MinIO/SMTP、生产代理、大文件容量和完整灾难恢复仍需隔离或发布环境验收。

## 文档

- [生产部署与运维](DEPLOY.md)
- [扩展部署、参数与多实例](docs/extensions/deployment.md)
- [升级与回滚](docs/upgrade-guide.md)
- [认证共享状态与会话](docs/extensions/sessions.md)
- [断点续传](docs/extensions/resume.md)
- [异步导出](docs/extensions/export.md)
- [数据库与迁移](docs/extensions/database.md)
- [附件维护与恢复](docs/extensions/recovery.md)
- [后端说明](backend/README.md)
- [前端说明](frontend/README.md)
- [体验评审与修改方案](docs/review/README.md)
