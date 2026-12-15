# 扩展部署：共享状态、多实例与运维验证

本文把当前工作区的认证共享状态、断点续传、异步导出、数据库扩展、附件维护和日志隐私能力落到可执行的部署方案。默认的 SQLite 单机模式仍由 [`docker-compose.yml`](../../docker-compose.yml) 和 [`docker-compose.prod.yml`](../../docker-compose.prod.yml) 提供；需要多 Web 实例时再使用独立的 [`docker-compose.multi.yml`](../../docker-compose.multi.yml)。第 9 节记录了本轮真实隔离多实例、双 SMTP 模式、迁移 CLI 和灾备恢复结果；MinIO 灾备见 [`disaster-drill.md`](disaster-drill.md)，代理容量/HTTPS/1 GiB 导出见 [`proxy-drill.md`](proxy-drill.md)。

## 1. 三种运行模式

| 模式 | 数据库 | 文件与临时盘 | 导出消费方式 | 适用边界 |
| --- | --- | --- | --- | --- |
| 本地开发 | 文件 SQLite | 单个 `backend_data` volume | Web 进程内默认消费 | 零外部服务；不要把开发占位密钥用于生产 |
| 单机生产 | 默认文件 SQLite，也可显式用 PostgreSQL | `./data/backend` | Web 进程内默认消费 | 一个后端实例；保留现有部署路径 |
| 可选多实例 | 独立 PostgreSQL 服务 | `uploaded_files`、`shared_tmp` 命名卷 | 固定关闭 Web 内联消费，独立 `export-worker` | 两个或更多兼容 Web 副本、共享文件系统、统一密钥 |

多实例不是把 SQLite 文件挂给多个容器。验证码、限流、服务端会话和导出队列使用同一个 PostgreSQL；本地附件、断点分片、同步导出临时文件、异步导出成品和维护任务状态必须由所有 Web/worker 看到相同的路径。生产更推荐 MinIO + 独立共享暂存盘；不要用不保证 POSIX 锁和一致性的网络文件系统承载 `resumable_metadata.sqlite3` 和 `flock` 文件。

## 2. 实际配置参数

以下默认值来自当前源码，不是容量承诺。

### 2.1 数据库与认证

| 变量 | 默认/要求 | 部署含义 |
| --- | --- | --- |
| `DATABASE_URL` | 本地开发回退文件 SQLite | 多实例必须为同一个 `postgresql+psycopg://` 连接串 |
| `DATABASE_POOL_SIZE` | `5` | 每个进程的连接池常驻连接数 |
| `DATABASE_MAX_OVERFLOW` | `10` | 每个进程的临时超额连接数 |
| `DATABASE_POOL_RECYCLE_SECONDS` | `1800` | 连接回收周期 |
| `AUTH_SECRET_KEY` | 生产至少 32 字符；多实例必须相同 | JWT、验证码摘要、限流桶和会话凭据指纹的共享密钥 |
| `AUTH_LEGACY_JWT_COMPAT` | `false` | 仅限时迁移窗口；不能提供逐会话撤销 |

`ext_auth_*` 认证扩展表在第一次验证码、登录或受保护接口使用时幂等创建。所有实例需要同一数据库和相同 `AUTH_SECRET_KEY`。生产数据库账号应具备创建这些扩展表的权限，或由 DBA 在变更窗口预先创建；不能退回进程内验证码字典。

### 2.2 上传、断点续传与存储

| 变量 | 默认值 | 说明 |
| --- | ---: | --- |
| `SUBMISSION_MAX_FILES` | `10` | 整单文件数 |
| `SUBMISSION_MAX_TOTAL_MB` | `550` | 整单业务上限 |
| `SUBMISSION_MAX_REQUEST_MB` | `600` | 代理/应用请求边界 |
| `SUBMISSION_CHUNK_SIZE_MB` | `1` | multipart 落盘读取块 |
| `SUBMISSION_COMMENT_MAX_CHARS` | `5000` | 备注上限 |
| `SUBMISSION_RESUME_CHUNK_MB` | `4` | 断点上传分片大小 |
| `SUBMISSION_RESUME_MAX_CHUNKS` | `10000` | 单操作总片数上限 |
| `SUBMISSION_RESUME_TTL_SECONDS` | `86400` | 暂存空闲超时 |
| `STORAGE_TIMEOUT_SECONDS` | `30` | 单次存储操作超时 |
| `STORAGE_IO_CONCURRENCY` | `4` | 每进程固定存储 I/O 槽 |
| `STORAGE_DIR` | `/data/uploaded_files`（Compose） | 本地附件根目录；多实例使用共享卷 |
| `UPLOAD_TEMP_DIR` | `/data/tmp/upload`（Compose） | 请求临时文件及 `resumable/` 元数据库、分片 |
| `TMPDIR` | `/data/tmp`（Compose） | 通用临时文件根目录 |

断点元数据是 `UPLOAD_TEMP_DIR/resumable/resumable_metadata.sqlite3`，不是业务数据库。它只在功能首次使用时创建扩展结构，不修改 `homework.db` 或 PostgreSQL 业务表。完成提交仍会再次校验班级、截止时间和整文件摘要。

### 2.3 异步导出与维护

| 变量 | 默认值 | 说明 |
| --- | ---: | --- |
| `EXPORT_TEMP_DIR` | `/data/tmp/export`（Compose） | 同步/生成阶段临时目录 |
| `EXPORT_JOB_DIR` | `$EXPORT_TEMP_DIR/jobs` | 异步成品共享目录 |
| `EXPORT_MAX_MB` | `1024` | 单任务成品上限 |
| `EXPORT_TIMEOUT_SECONDS` | `1800` | 生成超时 |
| `EXPORT_CHUNK_SIZE_MB` | `1` | 流式读写块 |
| `EXPORT_JOB_RETENTION_HOURS` | `72` | 成功成品保留期 |
| `EXPORT_JOB_LEASE_SECONDS` | `max(300, EXPORT_TIMEOUT_SECONDS+120)` | 任务租约；多实例必须允许续租 |
| `EXPORT_JOB_MAX_ATTEMPTS` | `3` | 瞬态失败自动尝试上限 |
| `EXPORT_JOB_DOWNLOAD_TOKEN_SECONDS` | `120` | 一次性下载凭据有效期 |
| `EXPORT_JOB_DISK_RESERVE_MB` | `256` | 保存成品前保留的空闲空间 |
| `EXPORT_JOB_INLINE_WORKER` | `true` | 单机默认由 Web 进程消费；multi 固定 `false` |
| `EXPORT_JOB_INLINE_CONCURRENCY` | `1` | 每个 Web 进程的内联并发 |
| `MAINTENANCE_STATE_DIR` | `/data/tmp/maintenance`（Compose） | 独立维护任务状态库 |
| `MAINTENANCE_ORPHAN_RETENTION_SECONDS` | `86400` | 孤立附件最短保留期 |
| `MAINTENANCE_TASK_MAX_ATTEMPTS` | `8` | 清理任务最大尝试次数 |
| `MAINTENANCE_TASK_LEASE_SECONDS` | `300` | 清理任务租约 |
| `ASSIGNMENT_ARCHIVE_ENABLED` | `false` | 开启截止扫描与打包；首次启用时间会持久化 |
| `ASSIGNMENT_ARCHIVE_CLEANUP_ENABLED` | `false` | 分离开关；确认回读校验和容量后才允许删原件 |
| `ASSIGNMENT_ARCHIVE_REMINDER_ENABLED` | `false` | T+144h 教师到期提醒 |
| `ASSIGNMENT_ARCHIVE_POLL_SECONDS` | `30` | 后台调度轮询 |
| `ASSIGNMENT_ARCHIVE_LEASE_SECONDS` | `300` | 全局单打包任务租约 |
| `ASSIGNMENT_ARCHIVE_CLEANUP_LEASE_SECONDS` | `300` | 单归档清理租约 |
| `ASSIGNMENT_ARCHIVE_REMINDER_LEASE_SECONDS` | `120` | 提醒领取租约 |
| `ASSIGNMENT_ARCHIVE_DELETION_LEASE_SECONDS` | `300` | 管理员彻底删除租约 |
| `ASSIGNMENT_ARCHIVE_CLEANUP_BATCH_SIZE` | `50` | 每轮单归档最多清理项 |
| `ASSIGNMENT_ARCHIVE_REMINDER_MAX_ATTEMPTS` | `3` | 提醒失败上限，随后通知管理员 |
| `ASSIGNMENT_ARCHIVE_RETRY_BASE_SECONDS` | `300` | 清理/提醒退避基数 |
| `ARCHIVE_TEMP_DIR` | `/data/tmp/archive`（Compose） | 无流式 writer 时候选 ZIP 临时目录 |
| `ARCHIVE_MAX_BYTES` | `17179869184` | 单个正式归档大小上限 |
| `ARCHIVE_CAPACITY_RESERVE_BYTES` | `536870912` | 打包前保留的存储余量 |
| `ARCHIVE_DOWNLOAD_TOKEN_SECONDS` | `120` | 归档一次性链接有效期 |
| `ARCHIVE_DOWNLOAD_LEASE_SECONDS` | `86400` | 在途下载最长删除等待租约 |

`export_jobs` 和 `export_job_download_tokens` 在功能首次使用时创建，不进入核心 ORM 元数据。多实例 worker 使用数据库条件更新和 `claim_token` 原子领取；成品路径在所有进程中必须相同。Web 进程的普通导入/启动不会执行业务库迁移，也不会自动清理数据。

作业归档使用核心 ORM 扩展表，必须通过 `python -m app.migrate_database upgrade` 显式迁移。任意归档开关开启后，Web lifespan 会启动进程内调度线程；多实例共享数据库中的首次启用时间、全局单打包租约和逐行领取租约。完整生命周期和安全边界见 [assignment-archive-core.md](../assignment-archive-core.md)。

### 2.4 日志、telemetry 与告警

| 变量 | 默认值 | 说明 |
| --- | ---: | --- |
| `TELEMETRY_ENABLED` | `true` | 安装请求 ID、聚合指标和事件循环采样 |
| `TELEMETRY_LOG_REQUESTS` | `true` | 每个请求输出一条安全 JSON 汇总；不含实际路径/查询串/正文/凭据 |
| `TELEMETRY_EXPOSE_ENDPOINT` | `true` | 提供管理员专用 `/internal/observability` 快照 |
| `TELEMETRY_LOOP_INTERVAL_SECONDS` | `0.5` | 事件循环延迟采样间隔 |
| `TELEMETRY_RESOURCE_CACHE_SECONDS` | `5` | 进程资源读取缓存 |

Uvicorn 默认 access log 必须保持关闭；安全 telemetry 不能替代上游错误日志。Nginx 脱敏 access log、应用 JSON telemetry 与受管日志系统中的错误告警应分别设置保留期和访问权限。

## 3. 可选多实例拓扑

`docker-compose.multi.yml` 包含：

- `postgres`：独立 PostgreSQL 16，只有 Compose 内网访问，不发布数据库端口；
- `init`：一次性、幂等创建首个管理员；通过 `bootstrap` profile 显式执行；
- `migrate`：一次性、幂等结构升级；通过 `migrate` profile 显式执行，不随 Web 启动；
- `backend`：同一镜像的多个副本，`EXPORT_JOB_INLINE_WORKER=false`；
- `export-worker`：独立常驻导出消费进程；
- `frontend`：Nginx 静态文件与原 `/api` 反向代理；Docker DNS 会把 `backend` 服务名解析为全部副本地址；
- `ops`：默认只显示维护 CLI 帮助，作为一次性运维命令容器。

三个共享点缺一不可：

1. Web 和 worker 的 `DATABASE_URL` 完全一致；
2. `AUTH_SECRET_KEY` 完全一致且不写入日志、镜像或 Git；
3. `uploaded_files` 与 `shared_tmp` 两个卷在所有 Web/worker 上挂载到同一路径。

### 3.1 合成环境静态检查

以下命令只用于解析配置。不要使用真实 `.env`、真实凭据或真实部署目录。`--no-env-resolution` 禁止 Compose 读取服务级 env 文件；测试代码在临时工作目录中生成一次性合成变量。

```bash
tmp="$(mktemp -d /tmp/file-upload-compose-check.XXXXXX)"
cat > "$tmp/synthetic.env" <<'ENV'
AUTH_SECRET_KEY=compose-config-only-secret-0123456789abcdef
ADMIN_ACCOUNT=admin
ADMIN_PASSWORD=compose-config-only-admin-password
ADMIN_EMAIL=admin@example.invalid
CORS_ORIGINS=https://example.invalid
DATABASE_URL=postgresql+psycopg://homework:compose-config-only-db-password@postgres:5432/homework
POSTGRES_DB=homework
POSTGRES_USER=homework
POSTGRES_PASSWORD=compose-config-only-db-password
FRONTEND_PORT=18880
ENV
COMPOSE_DISABLE_ENV_FILE=1 docker compose \
  -f docker-compose.multi.yml \
  --profile bootstrap --profile migrate --profile ops \
  --env-file "$tmp/synthetic.env" \
  config --no-env-resolution -q

python3 -m unittest tests/deployment/test_deployment_configuration.py -v
```

测试还检查：缺失 `AUTH_SECRET_KEY`/`POSTGRES_PASSWORD` 时解析失败、两个副本、统一密钥与数据库、共享卷、独立 worker、一次性 init/migrate、Nginx 600 MiB 请求边界与 1800 秒超时、流式代理、单机 SQLite 模式仍可解析，以及后端镜像安装 PostgreSQL 驱动。

## 4. 密钥与初始化

### 4.1 生成和注入

`.env.prod.example` 故意留空 `AUTH_SECRET_KEY`、`ADMIN_PASSWORD` 和 `POSTGRES_PASSWORD`。生产必须从受管密钥存储或限权环境文件注入：

```bash
openssl rand -hex 32   # AUTH_SECRET_KEY
openssl rand -hex 24   # URL-safe PostgreSQL 口令示例
```

多实例的 `DATABASE_URL` 也必须显式提供。若 PostgreSQL 口令含有 URL 保留字符，必须按连接串规则编码；最稳妥的是使用不含保留字符的随机串。不要把真实连接串、口令、验证码、Bearer 令牌或 MinIO/SMTP 凭据写入命令日志、工单、聊天和镜像。

### 4.2 首次管理员与服务端会话

`init` 只运行现有幂等的 `python -m app.create_admin`，从 `ADMIN_PASSWORD` 读取口令，不在命令行参数中暴露。已有管理员时跳过，不会重置口令。命令结束即销毁一次性容器环境。

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod up -d postgres
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile bootstrap run --rm init
```

升级已有数据库时，先完成数据库与附件同点备份，再显式运行：

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile migrate run --rm migrate
```

该命令只创建/补齐身份键扩展表与查询索引，不删除业务数据；不把它加入 Web 启动命令。认证与导出扩展表按功能首次使用惰性创建。如果数据库账号没有 `CREATE TABLE/INDEX` 权限，应由 DBA 预先建表，或由运维在变更窗口执行 `docs/extensions/sessions.md`、`docs/extensions/export.md` 给出的显式预检。

## 5. 启动、扩缩容与代理

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod up -d
docker compose -f docker-compose.multi.yml --env-file .env.prod ps
docker compose -f docker-compose.multi.yml --env-file .env.prod logs --tail=200 backend export-worker frontend
curl -fsS "http://127.0.0.1:8880/api/health"
```

`BACKEND_REPLICAS` 默认 2；`EXPORT_WORKER_CONCURRENCY` 默认 2。扩容前确认数据库连接总预算、共享盘容量和存储并发。

Nginx 在启动时将 `backend` 的全部 Docker DNS 地址加入 upstream；如果之后新建或重建了后端副本，重建/重启 `frontend` 让地址表刷新：

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod up -d --force-recreate frontend
```

`client_max_body_size 600m` 与默认 `SUBMISSION_MAX_REQUEST_MB=600` 对齐；超过 600 MiB 的请求应在应用前被拒绝。Nginx 设置 `proxy_request_buffering off`、`proxy_buffering off` 和 1800 秒读写超时，适合大上传与大导出流。若前面还有云负载均衡、CDN、WAF 或宝塔 Nginx，必须同步放开请求体和超时。代理必须剥离客户端自带的 `X-Forwarded-For`；当前 Nginx 用 `$remote_addr` 重写该头，避免伪造限流身份。

## 6. 维护清理命令

所有 `ops` 命令运行在一次性容器中；`--profile ops` 只是启用该运维服务。默认命令仅打印帮助，不会扫描或删除。

### 6.1 断点上传清理

只清理共享暂存目录中的超时会话和分片，不连接业务库：

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile ops run --rm ops \
  'python -m app.cleanup_resumable --upload-temp-dir /data/tmp/upload'
```

### 6.2 过期导出成品

先让 worker 启动时执行一次过期清理，再退出：

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile ops run --rm --no-deps --entrypoint python ops \
  -m app.export_worker --once --concurrency 1
```

### 6.3 附件盘点（默认 dry-run）

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile ops run --rm ops \
  'python -m app.maintenance inventory \
     --database-url "$DATABASE_URL" \
     --storage-backend local \
     --storage-dir /data/uploaded_files \
     --state-db /data/tmp/maintenance/maintenance.sqlite3'
```

审核对象数量、保留期、缺失引用和候选清单后，才可显式追加：

```text
--execute --confirm-delete
```

没有二次确认不会删除。MinIO 模式需把 `--storage-backend local` 改为 `minio`，提供 endpoint/bucket 参数，并让凭据只从进程环境读取。维护工具只接受系统生成的对象键，且删除前会重新核对引用。

## 7. 备份、容灾与回滚

### 7.1 单机 SQLite

必须在维护窗口确认无写入、无在途上传/导出/清理后，使用 SQLite backup API，而不是直接复制活动库。至少保存：

- 数据库快照；
- `uploaded_files` 附件；
- 可选但建议：`tmp/export/jobs` 中仍在保留期的成品，以及 `tmp/maintenance` 任务状态；
- 完整性检查、文件 SHA-256 和恢复演练记录。

仓库提供的 `python -m app.maintenance backup create` 只针对 SQLite + 本地/MinIO 附件，且需要显式传入离线副本参数；不要把它用于仍在写入的生产库。实际命令见 [`DEPLOY.md`](../../DEPLOY.md) 和 [`recovery.md`](recovery.md)。

### 7.2 PostgreSQL + 共享附件

在维护窗口停止 `backend` 和 `export-worker`，确认没有在途生成后：

```bash
backup="/secure/backups/homework-$(date -u +%Y%m%dT%H%M%SZ)"
install -d -m 700 "$backup"
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  exec -T postgres sh -c \
  'pg_dump --format=custom --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  > "$backup/postgres.dump"
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile ops run --rm --no-deps \
  -v "$backup:/backup" ops \
  'tar czf /backup/uploaded_files.tar.gz -C /data uploaded_files'
```

如果使用 MinIO，必须另做版本化快照或 bucket 复制，并记录与数据库导出对应的时间点；附件 tar 不能替代对象存储快照。备份包含个人信息和密码哈希，必须加密、限权、分故障域保存并设置保留期。

恢复时必须使用新数据库和新卷：先 `pg_restore --list` 检查，再恢复到全新数据库，解包到全新附件根，核对行数、外键、附件字节数与 SHA-256、提交引用集合和一次合成下载/导出。保留原库、原卷和备份后的新增数据，禁止用旧快照覆盖当前目录后宣称恢复成功。未在真实 PostgreSQL/MinIO 环境执行一致性快照或恢复演练，不能宣称容灾已验收。

### 7.3 回滚

- 回滚镜像必须能读取 Argon2id、`submission.files` 格式和旧数组接口；只支持历史明文或旧提交格式的镜像不是兼容回滚目标。
- 新 JWT 带 `sid`/`cred`；回滚到不校验服务端会话的版本会失去逐会话撤销和改密即时失效保证。若安全策略要求这些能力，不得以该旧镜像作为回滚目标。
- 共享 PostgreSQL 表为增量扩展，旧镜像忽略新增表不等于自动兼容新会话语义。
- 回滚后重新验证健康检查、三角色登录、一个合成提交、附件 SHA-256、名单导出和异步导出 `unzip -t`。

## 8. 日志隐私、结构化 telemetry 与告警

`/api/export-jobs/downloads/{token}` 的路径含短时一次性凭据，教师名单搜索的查询串含个人信息，不能进入默认 Nginx/Uvicorn 访问日志。

当前生产日志边界：

- Uvicorn 以 `--no-access-log` 启动；本仓库 Dockerfile、普通生产 Compose 和多实例 Compose 均已固定该参数。
- Uvicorn 使用镜像内 `/app/uvicorn-logging.json`。`uvicorn.access` 没有 handler 且不向上传播；`app.telemetry` 单独以 INFO 写入 stdout。
- 应用 telemetry 只记录 request ID、方法、匹配后的路由模板、状态码、耗时、错误码、并发数、RSS 和事件循环延迟；不写 URI 的实际值、查询串、请求正文、Authorization、账号、姓名、文件名或异常文本。
- Nginx 根 server 默认 `access_log off`；`/api/` 使用 `api_sanitized` JSON 格式，只含时间、代理 request ID、方法、状态码、响应字节数、耗时和 upstream 状态/耗时。不记录 URI、查询串、客户端地址、User-Agent、Referer 或正文。
- Nginx 用自身 `$request_id` 覆盖客户端传入的 `X-Request-ID` 并转发给后端，因此代理和应用遥测可按该随机 ID 关联；该 ID 不是认证凭据。
- Nginx `error_log /dev/stderr warn` 和应用错误 handler 保留必要告警；应用异常 handler 只记录异常类型，不记录异常消息。Nginx 上游故障诊断仍可能包含请求行，生产日志系统必须限权、短保留、禁止公开检索和转发，不能把 error log 当作无敏感信息的业务事件流。
- 管理员可通过受保护的 `/internal/observability` 查看内存聚合快照。该端点由 `TELEMETRY_EXPOSE_ENDPOINT=true` 控制，默认开启但只允许管理员；关闭后不影响进程内告警日志。

源码外手工启动生产后端时必须保持同一安全边界（在 `backend/` 下执行）：

```bash
./.venv/bin/python -m uvicorn app.main:app \
  --host 0.0.0.0 --port 8000 \
  --no-access-log \
  --log-config ./uvicorn-logging.json
```

静态回归检查 Uvicorn 日志配置、Compose 启动参数、Nginx 脱敏 `log_format` 及禁止字段。修改代理配置后还必须执行语法校验：

```bash
docker run --rm --add-host backend:127.0.0.1 \
  -v "$PWD/frontend/nginx.conf:/etc/nginx/conf.d/default.conf:ro" \
  nginx:1.27-alpine nginx -t
```

本次已用该命令通过 Nginx 1.27 配置检查；它只启动一次性测试容器，不是持久服务，也不证明上游故障时的 error log 完全脱敏。

## 9. 2026-12-14 隔离多实例 Compose 全栈实测

本轮在独立 `/var/tmp` 源码副本中真实构建并启动了完整多实例拓扑。源码副本只显式复制
Compose、后端与前端启动所需文件，未复制任何 `.env*`、业务数据库、附件目录或现有容器
卷；项目名、镜像标签和卷名均带一次性后缀，发布端口只绑定 `127.0.0.1` 的动态端口。
演练使用随机合成账号、密码、数据库口令和自签名本地 SMTP CA，未访问真实账号、外部邮件
服务、MinIO 或开发端口 5173/8000。

### 9.1 构建与启动

- 从官方 `python:3.12-slim`、`node:20-alpine` 和本地已有
  `postgres:16-alpine`、`nginx:1.27-alpine` 完成真实镜像构建，网络未受阻，因此没有
  切换镜像源或离线构建。
- 后端镜像、前端镜像分别使用本项目独有标签；`init`、`migrate`、`export-worker`、
  `ops` 与 Web 副本共用同一后端镜像摘要。
- 启动顺序实测为：`postgres` 健康 → 显式 `migrate` → 显式 `init` → 双 `backend`
  健康 → `export-worker` 与 `frontend` 启动。`init` 的第二次执行确认管理员已存在并跳过。
- 双后端、独立导出 worker、前端、PostgreSQL 和本地 SMTP 捕获器均达到 healthy/运行状态；
  `/api/health`、静态首页和构建产物均通过 Nginx 正常返回。

迁移入口已修复为在模块导入时注册完整 ORM 元数据，Compose 不再使用 `python -c` 包装，
而是直接执行 `python -m app.migrate_database upgrade`。本轮在独立进程分别验证了 SQLite
文件空库和真实临时 PostgreSQL 空库的首次创建、第二次幂等升级，以及数据库表、外键和索引。

### 9.2 SMTP、断点续传与异步导出

- 两个本地 SMTP 捕获器只在演练网络内监听，应用配置为 `SMTP_TLS=starttls`、
  `SMTP_ALLOW_INVALID_CERTS=false`，通过挂载的本地合成 CA 校验证书。认证模式校验一次性
  合成用户名/口令；免认证模式不宣告 AUTH，应用也不会发送 AUTH。两条路径各完成实际邮件投递，
  邮箱验证码与提交成功通知共两次业务邮件均被捕获，协商结果为 TLS 1.3；正文、验证码和
  凭据均未写入脱敏证据。
- 学生完成共享数据库验证码校验并改密；5 MiB 合成 PDF 使用 4 MiB 分片，第 0 片写入
  后端 A，查询和第 1 片经后端 B 完成，证明断点元数据和分片位于共享卷。
- 两个后端并发完成同一断点上传，实际返回一个 `200` 和一个 `202`，数据库最终只有一条
  提交；同一附件从两个后端分别下载均为 5,242,880 字节且 SHA-256 一致。
- 管理员经一个后端创建异步导出，独立 `export-worker` 生成 ZIP，经另一个后端查询成功，
  再通过 Nginx 一次性 URL 下载；ZIP CRC、manifest 文件摘要和二次下载 `410` 均通过。

### 9.3 扩缩容、单实例故障与恢复

- `2 → 3 → 2` 使用 `docker compose up -d --scale backend=3 backend` 和
  `--scale backend=2` 实测成功。每次变更后重建 `frontend`，容器内 Docker DNS 分别解析
  出 3 个和 2 个后端地址，Nginx 连续健康请求全部为 200。
- 停止一个后端容器后，前端代理、认证读取、提交列表和 5 MiB 附件下载继续由剩余实例
  完成；附件 SHA-256 与故障前一致。重新拉起双副本并重建前端后，两个实例均恢复 healthy。
- Nginx 当前不会自动追踪扩缩容后的新地址；生产必须在后端副本地址变化后显式执行：

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  up -d --no-deps --force-recreate frontend
```

### 9.4 PostgreSQL + 本地共享卷灾备恢复

演练先停止 Web、worker 和捕获器，保留 PostgreSQL 以完成 quiesce，然后备份：

- `pg_dump --format=custom --no-owner`；
- `uploaded_files` 与共享 `tmp`（含断点元数据、导出成品）tar；
- `pg_restore --list`、归档路径审查和全部 SHA-256。

恢复严格落到新的 Compose 项目、新的 PostgreSQL 数据库和新的命名卷，没有覆盖原库或原卷。
先确认目标库 0 张表，再执行 `pg_restore --exit-on-error --no-owner` 和解包共享卷；随后
验证 9 个已校验外键、核心/扩展表行数、断点元数据、导出成品和附件 5,242,880 字节/
SHA-256。恢复后的全栈重新提供管理员和学生登录、原作业/提交/附件、异步导出成功及一次性
下载 `410`，所需结果与备份点一致。

### 9.5 修复项与安全边界

- 空或缺失的 `SMTP_USERNAME`/`SMTP_PASSWORD` 现在归一化为 `None`，不向 aiosmtplib 传入
  空字符串；不完整凭据也不会触发 AUTH。已配置的完整凭据仍会保留并通过 STARTTLS 发送。
- 演练脚本只接受无参数启动，使用 `mktemp` 原子创建 `/var/tmp/file-upload-compose-drill.*`
  私有目录，拒绝已有路径和符号链接；Docker/Compose 在 `env -i` 最小环境中运行，显式
  `-p` 指定唯一项目，不继承宿主数据库、SMTP、镜像、端口或 `COMPOSE_PROJECT_NAME`。
- 主多实例 Compose 保持原有发布配置；演练 overlay 才把 frontend 和临时 PostgreSQL
  绑定到 `127.0.0.1` 动态端口。

### 9.6 可复跑入口

上述流程已整理为 [`tests/deployment/compose_drill.sh`](../../tests/deployment/compose_drill.sh)：

```bash
tests/deployment/compose_drill.sh
```

脚本无参数运行，会自动创建 `/var/tmp/file-upload-compose-drill.*`、显式复制必要源码、
生成一次性合成凭据与本地 CA、构建镜像、执行认证/免认证 SMTP、迁移、业务和灾备演练。
项目、网络、卷和镜像归属预检全部通过前，退出处理只删除本次新建的空目录，不调用任何
Docker 删除命令；之后也只删除已标记为本轮创建的项目和构建成功的精确镜像标签。结束时
要求资源清理、精确镜像缺席检查、隐私扫描、私有材料删除、校验清单生成和
`sha256sum -c` 全部成功，才会原子写入 `evidence/DRILL_COMPLETE`。证据同时保存
`compose-drill-script.sha256` 和覆盖全部脱敏结果的 `SHA256SUMS.evidence`。脚本拒绝任何
位置参数，不提供固定证据根或复用目录选项，避免误 chmod、误删除或复用带真实数据的路径。

## 10. 验证范围与限制

本轮已经实测：

- 完整 `docker-compose.multi.yml` + 本地 SMTP 覆盖层的真实镜像构建、PostgreSQL 迁移、
  管理员初始化、双后端、worker、frontend 和健康检查；
- 直接模块迁移 CLI 在独立进程中的 SQLite 与 PostgreSQL 空库/幂等升级；
- STARTTLS 下的认证 SMTP 与免认证 SMTP 两条实际投递路径、证书校验及 AUTH 能力检查；
- 跨后端断点续传、并发完成锁、共享数据库和共享卷附件读取；
- 独立 worker 异步 ZIP、manifest/CRC、一次性下载与重放拒绝；
- `2 → 3 → 2` 扩缩容、前端显式重建后的 Docker DNS 更新、单实例故障和恢复；
- PostgreSQL `pg_dump` + 本地共享卷 tar 到新项目/新库/新卷的完整隔离恢复，以及恢复后
  登录、附件、异步导出演练。

仍不能由本演练证明：

- 真实 MinIO、企业 SMTP/外部邮件、真实 HTTPS、负载均衡/CDN/WAF 和真实用户流量；
- NFS/SMB 等网络共享盘上的 SQLite WAL、POSIX `flock`、跨主机一致性；
- 1 GiB 导出、接近 600 MiB 的代理上传、容量上限、长时稳定性和并发压测；
- 生产密钥托管、备份加密/异地保管、恢复切换审批及备份点后的新增数据合并；
- 业务代码其他缺陷的修复；本轮只修复了实测发现的迁移元数据注册和空 SMTP 凭据问题。

`docker compose config` 仍只证明静态配置，不能替代上述真实环境验收。
