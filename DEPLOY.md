# 生产部署与运维

本文提供已验证配置的部署入口、密钥与初始化、Nginx/大文件边界、备份恢复和回滚。正式灰度的角色、受控入口、分阶段放行/暂停/撤回、三角色业务验收和脱敏观察判定见 [docs/release/README.md](docs/release/README.md)；候选与预检分别以 [docs/release/candidate.md](docs/release/candidate.md) 和 [docs/release/preflight.md](docs/release/preflight.md) 为准。扩展能力的参数依据、可选多实例拓扑和静态测试范围见 [docs/extensions/deployment.md](docs/extensions/deployment.md)；数据库显式迁移见 [docs/upgrade-guide.md](docs/upgrade-guide.md)。

> 真实 `.env*`、连接串、口令、学生附件和生产服务不进入仓库、聊天、工单或测试。所有数据迁移、清理、备份恢复先在维护窗口和脱敏隔离副本演练。

## 1. 模式选择

| 场景 | Compose | 数据库 | 导出消费 |
| --- | --- | --- | --- |
| 本地开发，零外部服务 | `docker-compose.yml` | volume 内文件 SQLite | Web 进程内 |
| 普通单机生产 | `docker-compose.prod.yml` | 默认文件 SQLite，可显式使用 PostgreSQL | Web 进程内 |
| 可选多实例 | `docker-compose.multi.yml` | 同一 PostgreSQL | 独立 `export-worker` |

多实例要求两个以上 Web 副本共享同一数据库、同一 `AUTH_SECRET_KEY`、同一附件目录和同一 `UPLOAD_TEMP_DIR`/`EXPORT_TEMP_DIR`/`EXPORT_JOB_DIR`。共享暂存盘必须支持可靠 `flock` 与 SQLite 写锁；不要把 `resumable` 元数据放到普通网络文件系统。更推荐 MinIO 保存正式附件，独立本地块卷保存暂存与导出成品。

## 2. 发布前检查

1. 后端全量 pytest、前端 `pnpm test`、`pnpm typecheck` 和独立输出目录 Vite 构建均无收集错误或失败。
2. 后端镜像必须安装 PostgreSQL 可选依赖；当前 `backend/Dockerfile` 使用 `pip install ".[postgres]"`。
3. 生产模板不放弱密钥。`AUTH_SECRET_KEY` 至少 32 字符，多实例所有进程一致；`ADMIN_PASSWORD`、`POSTGRES_PASSWORD` 使用独立强随机值。
4. Uvicorn 必须使用 `--no-access-log --log-config /app/uvicorn-logging.json`；Nginx `/api/` 只能使用脱敏结构化 access log，不能记录 URI、查询串或下载 token。
5. 用合成变量执行配置静态检查，绝不读取真实 `.env.prod`：

```bash
python3 -m unittest tests/deployment/test_deployment_configuration.py -v
```

6. 检查 `frontend/nginx.conf` 的请求体上限、超时、`X-Forwarded-For` 重写和 `api_sanitized` 日志字段；用 Nginx 1.27 执行 `nginx -t`。若前面还有代理，必须同步检查。
7. 确认回滚镜像能读取 Argon2id、当前提交 `files` 格式，并理解新 JWT `sid`/`cred` 的会话撤销语义；旧格式 JWT 升级默认需重新登录，而均识别 `sid`/`cred` 的兼容版本间才可保持共享会话。
8. 按 [候选记录](docs/release/candidate.md) 固化制品来源、摘要、单机/多实例模式和兼容回滚目标，不假设具体候选包格式。
9. 由授权操作员使用限权环境文件执行 `python3 ops/release/preflight.py --mode single|multi --env-file 路径`，只把脱敏结论写入 [预检记录](docs/release/preflight.md)。
10. 确认正式灰度窗口、外部受控入口/授权名单、三角色验收人和观察阈值已批准；缺项保持待定，不得用真实账号或学生附件补证。

## 3. 构建、导出和回滚标签

```bash
docker compose build backend frontend
docker save \
  homework-upload-system-backend:local \
  homework-upload-system-frontend:local \
  | gzip -c > homework-upload-system-images.tar.gz
sha256sum homework-upload-system-images.tar.gz \
  > homework-upload-system-images.tar.gz.sha256
```

在加载新镜像前给当前可用版本标记回滚标签：

```bash
stamp="$(date +%Y%m%d%H%M)"
docker tag homework-upload-system-backend:local "homework-upload-system-backend:rollback-$stamp"
docker tag homework-upload-system-frontend:local "homework-upload-system-frontend:rollback-$stamp"
```

服务器部署目录至少包含：

```text
homework-upload-system-images.tar.gz
homework-upload-system-images.tar.gz.sha256
docker-compose.prod.yml
.env.prod.example
DEPLOY.md
docs/upgrade-guide.md
docs/extensions/deployment.md
docs/release/README.md
docs/release/decision.example.json
ops/release/observe.py
```

多实例另需 `docker-compose.multi.yml`。真实环境文件只保存在受限目录：

```bash
cp .env.prod.example .env.prod
chmod 600 .env.prod
sha256sum -c homework-upload-system-images.tar.gz.sha256
docker load < homework-upload-system-images.tar.gz
```

## 4. 必填配置

### 4.1 普通单机

在 `.env.prod` 中至少填写：

```text
FRONTEND_PORT=<对外端口>
CORS_ORIGINS=https://<实际域名>
AUTH_SECRET_KEY=<至少 32 字符独立随机值>
ADMIN_ACCOUNT=<初始管理员账号>
ADMIN_PASSWORD=<初始管理员强密码>
ADMIN_EMAIL=<管理员邮箱>
DATABASE_URL=sqlite+pysqlite:////data/homework.db
STORAGE_BACKEND=local
STORAGE_DIR=/data/uploaded_files
```

可选 PostgreSQL 连接串必须使用 `postgresql+psycopg://`。模板同时透传上传、断点续传、导出、维护、数据库连接池、SMTP 和 MinIO 参数；以 `.env.prod.example` 和 [扩展部署参数表](docs/extensions/deployment.md#2-实际配置参数) 为准。

作业自动归档的扫描、清理和提醒开关默认均为 `false`。先执行显式迁移，再仅开启
`ASSIGNMENT_ARCHIVE_ENABLED=true` 做灰度打包；确认容量、回读校验和对象备份后再开启
`ASSIGNMENT_ARCHIVE_CLEANUP_ENABLED=true`。首次启用时间会持久化，早于该时刻已截止的
历史作业不会自动入队。详细接口、T+144h/T+168h 边界、管理员删除和独立 worker 命令见
[assignment-archive-core.md](docs/assignment-archive-core.md)。

### 4.2 可选多实例

在 `.env.prod` 中另外设置：

```text
DATABASE_URL=postgresql+psycopg://<用户>:<URL编码后的口令>@postgres:5432/<数据库>
POSTGRES_DB=<数据库>
POSTGRES_USER=<用户>
POSTGRES_PASSWORD=<独立强随机口令>
AUTH_SECRET_KEY=<同一个至少32字符随机值>
ADMIN_ACCOUNT=<初始管理员账号>
ADMIN_PASSWORD=<初始管理员强密码>
ADMIN_EMAIL=<管理员邮箱>
BACKEND_REPLICAS=2
EXPORT_WORKER_CONCURRENCY=2
EXPORT_WORKER_POLL_SECONDS=5
```

`DATABASE_URL` 中的账号、口令和数据库必须与 `POSTGRES_*` 一致。口令含 URL 保留字符时要做 URL 编码；建议生成不含保留字符的随机串。`docker-compose.multi.yml` 不提供敏感默认值，缺失 `AUTH_SECRET_KEY`、`DATABASE_URL`、`POSTGRES_PASSWORD` 等变量时 `docker compose config` 直接失败。

生产 `AUTH_SECRET_KEY` 不能使用开发占位值，也不能在实例间不同；否则 JWT、验证码摘要、限流桶和会话凭据指纹无法互相校验。`AUTH_LEGACY_JWT_COMPAT` 常规保持 `false`，仅在线限时迁移窗口考虑开启。

## 5. 启动与幂等初始化

### 5.1 普通单机

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod config -q
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --force-recreate
docker compose -f docker-compose.prod.yml --env-file .env.prod ps
curl -fsS "http://127.0.0.1:<FRONTEND_PORT>/api/health"
```

启动脚本先运行幂等的 `python -m app.create_admin`：全新空库创建核心表和管理员，已有管理员时跳过；不会重置已有口令。创建后 `unset ADMIN_PASSWORD` 再启动 Uvicorn，Web 进程不继承管理员口令。生产 Uvicorn 固定关闭默认 access log，并由 `backend/uvicorn-logging.json` 只保留安全 telemetry 和 Uvicorn 错误告警。

不经 Compose、手工启动生产后端时必须保持同样参数：

```bash
cd backend
./.venv/bin/python -m uvicorn app.main:app \
  --host 0.0.0.0 --port 8000 \
  --no-access-log \
  --log-config ./uvicorn-logging.json
```

应用的 `create_all` 只在数据库完全没有表时初始化新库；已存在业务库的导入/启动不会补列、建扩展索引或清理数据。验证码/会话和异步导出扩展表在对应功能第一次使用时独立、幂等创建。已有库的身份键和查询索引必须按第 7 节显式迁移。

### 5.2 可选多实例

先启动数据库，再显式创建管理员；Web 启动命令不含 `ADMIN_PASSWORD`：

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod up -d postgres
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile bootstrap run --rm init
docker compose -f docker-compose.multi.yml --env-file .env.prod up -d
docker compose -f docker-compose.multi.yml --env-file .env.prod ps
curl -fsS "http://127.0.0.1:<FRONTEND_PORT>/api/health"
```

`init` 可重复执行。`backend` 的 `EXPORT_JOB_INLINE_WORKER` 在 multi 配置中固定为 `false`，由独立 `export-worker` 原子领取任务。扩容 `BACKEND_REPLICAS` 后需重新创建 `frontend`，让 Nginx 重新读取 Docker DNS 返回的全部后端地址。

## 6. Nginx、大文件与客户端身份

当前 `frontend/nginx.conf`：

- `client_max_body_size 600m`，与默认 `SUBMISSION_MAX_REQUEST_MB=600` 对齐；
- `/api/*` 通过共享 `homework_backend` upstream 转发，Docker DNS 的多 A 记录形成轮询；
- 连接超时 10 秒，请求/响应超时 1800 秒，导出构建预算默认 1800 秒；
- `proxy_request_buffering off` 与 `proxy_buffering off`，大上传/下载直接流式转发；
- 静态哈希资源长期缓存，HTML 重新验证，缺失资源返回 404；
- `X-Forwarded-For` 使用 `$remote_addr` 重写，不信任客户端自带值；
- `/api/` access log 使用 `api_sanitized` JSON 格式，不含 URI、查询串、客户端地址、User-Agent、Referer 或正文；根 server 默认关闭静态访问日志；
- Nginx 生成 `$request_id` 并覆盖客户端 `X-Request-ID`，与应用安全 telemetry 关联；`error_log` 保留必要错误告警，但生产必须限权、短保留且禁止公开。

同步调整请求上限时必须同时检查：浏览器提示、`SUBMISSION_MAX_REQUEST_MB`、`SUBMISSION_MAX_TOTAL_MB`、作业单件上限、Nginx、前置 LB/CDN/WAF 和超时。Nginx 配置在镜像内，修改后必须重建前端镜像。若已有 413，先查最外层代理，不要只改应用。`/api/export-jobs/downloads/{token}` 和名单搜索词不得因修改日志格式重新进入访问日志。

## 7. 显式迁移

迁移前必须完成数据库与附件同点备份，停止写入并确认无在途上传、导出和清理。

单机离线或维护窗口命令不读取 `.env`：

```bash
cd backend
./.venv/bin/python -m app.migrate_database upgrade \
  --database-url "sqlite+pysqlite:////secure/offline-copy.db"
```

多实例 PostgreSQL 通过一次性 Compose 服务显式执行：

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile migrate run --rm migrate
```

该命令幂等补齐身份键扩展表和查询索引，不删除业务数据；不要把迁移加入 Web 启动命令。旧 SQLite 若含全局唯一约束，用户表重建只能在维护窗口和离线副本演练后执行。离线 SQLite 复制到全新 PostgreSQL 的严格流程见 [docs/upgrade-guide.md](docs/upgrade-guide.md) 和 [docs/extensions/database.md](docs/extensions/database.md)。

## 8. 维护清理

多实例 `ops` 服务默认只打印帮助，所有实际操作均为一次性命令：

```bash
# 断点上传超时清理；只操作 /data/tmp/upload/resumable。
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile ops run --rm ops \
  'python -m app.cleanup_resumable --upload-temp-dir /data/tmp/upload'

# 让独立 worker 清一次过期导出成品后退出。
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile ops run --rm --no-deps --entrypoint python ops \
  -m app.export_worker --once --concurrency 1
```

附件盘点默认 dry-run：

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile ops run --rm ops \
  'python -m app.maintenance inventory \
     --database-url "$DATABASE_URL" \
     --storage-backend local \
     --storage-dir /data/uploaded_files \
     --state-db /data/tmp/maintenance/maintenance.sqlite3'
```

审核候选、保留期和缺失引用后才追加 `--execute --confirm-delete`。普通单机用相同 CLI，显式传 `--database-url`/`--database`、存储根和状态库；命令不会读取 `.env`。详见 [docs/extensions/recovery.md](docs/extensions/recovery.md)。

## 9. 备份

### 9.1 SQLite 单机

必须暂停写入、确认无在途上传/导出，使用 SQLite backup API，不能直接复制正在写入的库：

```bash
set -euo pipefail
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
backup_dir="/secure/backups/homework-$stamp"
install -d -m 700 "$backup_dir"

docker compose -f docker-compose.prod.yml --env-file .env.prod stop backend
docker run --rm -i \
  -v "$PWD/data/backend:/source:ro" \
  -v "$backup_dir:/backup" \
  homework-upload-system-backend:local \
  python - <<'PY'
import sqlite3
source = sqlite3.connect("file:/source/homework.db?mode=ro", uri=True)
target = sqlite3.connect("/backup/homework.db")
with target:
    source.backup(target)
print(target.execute("PRAGMA integrity_check;").fetchone()[0])
source.close()
target.close()
PY

tar czf "$backup_dir/uploaded_files.tar.gz" \
  -C "$PWD/data/backend" uploaded_files
find "$backup_dir" -type f -print0 | sort -z | xargs -0 sha256sum \
  > "$backup_dir/SHA256SUMS"
```

`tmp/export/jobs` 中仍在保留期的成品和 `tmp/maintenance` 状态可按业务要求另行归档；它们不是业务提交的唯一真源。正式附件必须与数据库同一时间点。MinIO 使用版本化快照并记录对象前缀与时间点。

### 9.2 PostgreSQL 多实例

停止 `backend` 和 `export-worker` 后执行 `pg_dump --format=custom --no-owner`，并在同一静默窗口归档共享附件/成品卷。完整命令和限制见 [扩展部署的备份章节](docs/extensions/deployment.md#7-备份容灾与回滚)。数据库 dump 与对象存储快照必须能对应到同一点。

备份仍含学生数据和密码哈希，必须加密、限权、分故障域保存并定期恢复演练。

## 10. 恢复与回滚

恢复前先确认备份时间点，备份后的新提交、新账号和清理结果不会自动回来。不要把备份直接解压覆盖现行业务目录。

- SQLite：停止前后端，先把当前 `./data/backend` 整体改名保留，再解包到全新目录；先执行 `PRAGMA integrity_check`、外键检查、提交引用和附件 SHA-256 对账，校验通过后才启动。
- PostgreSQL：`pg_restore --list` 检查后恢复到全新数据库和全新附件根；禁止覆盖现有数据库或 bucket。核对行数、约束、引用集合和合成下载/导出后才切换。
- 镜像回滚：恢复已验证的 `rollback-<时间戳>` 标签，再执行健康检查和最小冒烟。回滚目标必须支持 Argon2id 和当前提交格式。
- 新 JWT 带 `sid`/`cred`；回滚到不校验服务端会话的旧镜像会失去逐会话撤销和改密即时失效保证。安全要求不允许时，应使用兼容回滚目标或恢复到保持新语义的备份。
- 发布后新写入和附件保持有效；兼容回滚只切换代码/入口，不用旧库覆盖当前数据。结构不兼容时只能停写保存现状，并把同点快照恢复到全新数据库和附件目标。
- 完整判定、外部受控入口、单机/多实例差异和撤回顺序见 [灰度操作手册](docs/release/README.md)。观察工具使用半开 `[start, end)` 窗口；关联率分子、分母都覆盖全部请求（含 5xx）。`--output` 只原子排他新建 0600 文件，拒绝覆盖输入、证据或符号链接。

## 11. 验收与明确边界

自动测试可证明配置能解析、必填变量能失败关闭、共享卷/独立 worker/初始化命令存在、Uvicorn 默认访问日志关闭、Nginx access log 脱敏，以及后端扩展测试在临时 SQLite/替身中通过。本轮协调者还用临时 PostgreSQL 16、两个本机 Uvicorn、共享临时目录、独立导出进程和 Nginx 1.27 容器做了缩减拓扑隔离联调，Playwright MCP 验证 5 MiB 断点跨实例补传、教师 ZIP 下载 CRC/SHA-256 一致，以及停止首个后端后其余后端仍读取学生回执；该演练不等于整套生产 Compose 部署。

发布环境仍至少用合成账号和附件验证：三角色登录、未验证门控、重交回执、断点重选文件、异步导出一次性下载与 `unzip -t`、附件 SHA-256、过期清理 dry-run、并发副本共享会话和一次隔离恢复演练。同一观察窗口还用 `ops/release/observe.py` 核算脱敏 Nginx/app JSON 的请求数、5xx 错误率、列表 p95 和样本窗口；样本/字段缺失只能 HOLD，人工三角色缺失保持待定，工具绝不自动发布。真实 MinIO/SMTP、生产代理、大文件容量、共享卷锁和完整灾难恢复仍需验收，容量指标只有保留原始、脱敏测试报告后才能对外宣称。
