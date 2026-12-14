# 正式环境灰度配置离线预检

`ops/release/preflight.py` 用于正式环境灰度前的**只读文本预检**。它检查给定环境文件与当前两套生产 Compose、后端实际读取变量的契约是否一致，并分别输出致命错误、建议和必须人工闭环的条件。

静态预检通过不等于生产环境验收、发布审批或流量切换许可。RC 镜像验证、灰度观察、运行态验收分别交付；本工具的文本格式不构成它们之间的接口依赖。

## 1. 使用方式

```bash
python3 ops/release/preflight.py --mode single --env-file /受控目录/生产.env
python3 ops/release/preflight.py --mode multi  --env-file /受控目录/生产.env
```

- `single`：`docker-compose.prod.yml`，SQLite/外部 PostgreSQL、Web 进程内导出。
- `multi`：`docker-compose.multi.yml`，PostgreSQL、两个以上 Web 副本、独立导出 worker。
- `--env-file` 必须显式给出；工具不会查找 `.env`、`.env.prod`、`backend/.env` 或当前目录的环境文件。
- 退出码 `0`：没有致命错误；退出码 `1`：存在致命错误；退出码 `2`：命令行参数错误。
- 有建议或人工项时仍可为退出码 `0`，但结果只表示“静态文本通过”，不得作为发布放行。

## 2. 安全边界

实现只使用 Python 标准库，并遵守以下边界：

- 只读取 `--env-file` 指定的一个普通文件；拒绝符号链接，文件上限为 1 MiB，只接受 UTF-8。
- 要求文件组和其他用户均无权限，推荐 `0600`；不访问文件所在数据目录、卷、容器、镜像或服务。
- 不读取宿主进程环境或 dotenv，不发起网络请求，不调用 Docker、shell、第三方命令或远端 API。
- 这个限制只属于预检器本身；真实运行 `docker compose` 时，宿主/CI 进程环境中的同名变量优先于 `--env-file`。真实渲染必须使用清洁、受控且只显式保留 Docker 所需最小变量的环境。
- 不执行 `$VAR`、`${VAR}`、`$()`、反引号或任何 shell 展开。
- 输出只含变量名、规则和脱敏计数，不打印变量值、口令、连接串、令牌、邮件地址或路径值。
- 解析器支持常见单行 dotenv 写法、单引号、双引号、行尾注释和合法空白。单引号中的内容按字面保存；裸值或双引号值中的未解析变量引用会被判为致命错误，而不是静默展开。含 `$`、`#`、空格的值建议使用单引号并单独复核。
- 重复键、仅大小写不同的重复键、未闭合引号和引号后的歧义内容均失败关闭。
- 工具不证明密钥是否真实随机、是否已泄露或是否正确托管；这类结论必须由发布负责人提供证据。

## 3. 检查项

### 3.1 运行模式与公开入口

- `APP_ENV` 若显式出现必须是生产值；两套 Compose 自身均固定生产模式。环境文件与 Compose 的生产语义冲突时失败。
- 校验 `FRONTEND_PORT` 为合法端口。
- `CORS_ORIGINS` 必须是逗号分隔的 HTTPS origin，不带路径、查询串、片段、用户信息或通配符；拒绝重复来源、本地/占位主机和非法端口。
- CORS 的实际浏览器 origin、DNS、TLS 终止和受信任代理头仍须人工验收。

### 3.2 密钥与初始管理员

- `AUTH_SECRET_KEY` 必填，至少 32 字符，不得是占位或简单重复模式，并检查字符多样性。
- `ADMIN_PASSWORD` 必填，至少 16 字符；拒绝占位值、纯数字弱口令、与账号/邮箱相同或与其他口令复用。
- 多实例的 `POSTGRES_PASSWORD` 至少 16 字符；MinIO 和已启用 SMTP 的口令也执行独立性和强度启发式检查。
- JWT、管理员、PostgreSQL、SMTP、MinIO 口令不得互相复用。
- `AUTH_LEGACY_JWT_COMPAT=true` 不作为静默通过：工具会给出安全建议并要求人工提供限时窗口、令牌失效计划和回退负责人。常规生产必须为 `false`。

### 3.3 灰度观测证据

- `TELEMETRY_ENABLED=true` 且 `TELEMETRY_LOG_REQUESTS=true` 是当前灰度观察的前置条件。
- 任一值显式为 `false` 均为致命错误：当前观察链路缺少应用遥测或请求证据，无法放行。`TELEMETRY_EXPOSE_ENDPOINT` 或人工日志不能隐式替代这项要求。
- 工具只检查开关；真实日志采集、保留、脱敏和告警仍须在隔离灰度环境验收。

### 3.4 数据库

- `single` 默认使用 `sqlite+pysqlite:////data/homework.db`；SQLite 生产文件必须位于容器持久化 `/data` 下，拒绝内存库、相对路径和卷根目录。
- 外部 PostgreSQL 必须显式使用 `postgresql+psycopg://`，连接串须含用户名、口令和单一数据库名，不允许额外路径或片段。
- 单机外部 PostgreSQL 允许受限 TLS 查询参数：`sslmode`、`sslrootcert`、`sslcert`、`sslkey`、`sslcrl`、`sslcrldir`、`ssl_min_protocol_version`、`ssl_max_protocol_version`。
- `sslmode` 仅允许 `require`、`verify-ca`、`verify-full`；显式 `disable`、`allow`、`prefer` 属于明文或降级路径，必须失败。`require` 仍须人工确认为何不能校验证书；`verify-ca` 仍须确认主机名校验；未给出 `sslmode` 或证书验证参数时只保留人工 TLS 核对。

```text
DATABASE_URL=postgresql+psycopg://<user>:<URL编码口令>@<主机>:5432/<数据库>?sslmode=verify-full&sslrootcert=%2Fdata%2Fcerts%2Fpg-ca.pem
```

- 证书、私钥和 CRL 参数只接受规范化的容器内绝对路径；工具不访问或复制这些文件。如需 `verify-ca`/`verify-full` 但未显式给出 `sslrootcert`，仍会要求人工确认容器受信 CA 存储；实际挂载、文件属主、证书链和有效期也须人工验收。
- TLS 版本参数只允许 `TLSv1.2`、`TLSv1.3`，最低版本不得高于最高版本。
- 查询串不得重复参数、使用空值、大小写歧义或未知参数；`host`、`hostaddr`、`port`、`user`、`password`、`dbname`/`database` 等连接身份覆盖一律失败。multi 的内网 PostgreSQL URL 不接受查询参数。
- `multi` 必须使用 PostgreSQL，主机固定为 Compose 服务 `postgres:5432`，未发布数据库端口。
- `multi` 的 `DATABASE_URL` 解码后的用户名、口令和数据库名必须分别与 `POSTGRES_USER`、`POSTGRES_PASSWORD`、`POSTGRES_DB` 完全一致。
- `BACKEND_REPLICAS` 至少为 `2`；副本数、连接池和 worker 的最坏连接预算偏高时给出建议，最终仍须核对 PostgreSQL `max_connections`、备份和高可用方案。

### 3.5 上传、代理与导出容量

- `SUBMISSION_MAX_REQUEST_MB` 不得超过当前 Nginx `client_max_body_size 600m`。
- `SUBMISSION_MAX_TOTAL_MB` 不得大于请求边界；余量过小时提示 multipart 头可能触发 413。
- 上传块、断点分片不得大于整单上限；相关数值必须为正整数。
- `EXPORT_CHUNK_SIZE_MB` 不得大于 `EXPORT_MAX_MB`。
- 显式 `EXPORT_JOB_LEASE_SECONDS` 不得小于 `EXPORT_TIMEOUT_SECONDS + 120`；未设置时按源码公式计算。
- `EXPORT_TIMEOUT_SECONDS` 大于 Nginx 当前 1800 秒代理超时时给出建议。
- 单机生产 Compose 没有独立导出 worker，`EXPORT_JOB_INLINE_WORKER=false` 为致命错误，否则导出会永久排队。
- multi 由 Compose 固定关闭 Web 内联导出并启动独立 worker；环境文件中冲突的内联值只作“不生效”提示。
- 磁盘容量、inode、导出保留量、并发重试和保留空间无法离线证明，必须按最坏情况人工核算。

### 3.6 存储与 MinIO

- `STORAGE_BACKEND` 仅允许 `local` 或 `minio`。
- 单机本地存储及临时目录必须是 `/data` 内的规范化绝对路径；临时目录不得落在附件根目录内部，避免维护扫描混淆。
- multi 的 `uploaded_files` 与 `shared_tmp` 路径由 Compose 固定并用共享卷挂载到每个 Web/worker；环境文件中的不同路径不会生效。
- MinIO 模式要求 HTTPS endpoint、`MINIO_SECURE=true`、非默认 access key、强 secret 和合法 bucket。
- 拒绝 URL 用户信息、路径、查询串、片段、HTTP、占位主机及 `minioadmin`。
- TLS 证书、桶策略、版本化、对象前缀、共享暂存盘和 POSIX 锁能力必须在隔离环境人工验收。

### 3.7 SMTP

- `SMTP_HOST` 为空时按未启用处理；若同时填写凭据或发件人则失败。
- 启用后必须有合法 `SMTP_FROM`；用户名和口令必须同时提供或同时留空，允许明确配置免认证 SMTP。
- `SMTP_TLS` 仅允许 `auto`、`ssl`、`starttls`、`none`；生产显式 `none` 失败。
- `auto` 只在 465 隐式 TLS或 587 STARTTLS 时安全；其他端口会退化为明文并失败。
- `SMTP_ALLOW_INVALID_CERTS=true` 为致命错误。
- `SMTP_PROXY` 只允许无内嵌凭据、无额外路径的 HTTP CONNECT 地址。
- 真实证书链、主机名、TLS 协商、认证方式和投递连通性必须使用合成账号在隔离环境验收；工具不会连接 SMTP。

### 3.8 临时目录、维护与权限

- 单机临时上传、导出成品、维护状态和数据库必须位于 `/data` 持久化卷。
- multi 的实际共享目录以 Compose 固定值为准：`/data/uploaded_files` 和 `/data/tmp`。
- 工具拒绝过宽的环境文件 mode，但不扫描 `/data`。容器 UID/GID、宿主机挂载权限、ACL/SELinux 标签、卷属主、可用空间和 `flock` 能力必须由发布负责人在受控主机确认。

## 4. 两套生产 Compose 的实际生效约定

| 项目 | single | multi |
| --- | --- | --- |
| 生产模式 | Compose 固定 `APP_ENV=production` | Compose 固定 `APP_ENV=production` |
| 数据库 | 默认 SQLite；也允许外部 PostgreSQL | 必须是同一 PostgreSQL 的 `postgres:5432` |
| Web 副本 | 一个后端 | `BACKEND_REPLICAS >= 2` |
| 导出 | Web 内联 worker | 固定关闭内联，独立 `export-worker` |
| 附件 | `./data/backend` 中 `/data/uploaded_files` | 共享命名卷 `/data/uploaded_files` |
| 暂存/导出/状态 | `./data/backend` 中 `/data/tmp/*` | 共享命名卷 `/data/tmp/*` |
| API 发布端口 | 只发布前端端口，后端仅 `expose` | 只发布前端端口，数据库与后端不发布 |

容器内 Nginx 当前请求上限为 600 MiB。多实例扩容或重建后，前端需重新创建才能重新解析全部 Web 地址；修改 Nginx 上限后必须重建前端镜像。预检不会操作镜像或服务。

## 5. 生产配置生成与核对

以下流程只描述受控操作，不得把真实生产配置、口令或连接串提交到仓库、聊天、工单或测试目录。

1. 在仓库外使用受控账号和私有目录；umask 至少设为 `077`，最终环境文件 `chmod 600`。不要把真实文件复制进工作区。
2. 以版本控制的公开 `.env.prod.example` 为字段清单，在密钥管理系统中为 `AUTH_SECRET_KEY`、初始管理员口令、PostgreSQL 口令、SMTP 和 MinIO 凭据分别生成独立随机值。可用 CSPRNG 生成，例如 `openssl rand -hex 32`、`openssl rand -hex 24`；不要把输出粘贴到聊天或命令历史。
3. PostgreSQL 优先使用不含 URL 保留字符的随机口令。若口令含 `@`、`:`、`/`、`?`、`#`、`%` 等，必须在 `DATABASE_URL` 中正确百分号编码，并与 `POSTGRES_PASSWORD` 的原值一致。
4. 根据部署模式填写公开入口、CORS、数据库、存储、SMTP、目录与容量参数。multi 的共享路径和导出 worker 语义由 Compose 固定，不要依赖环境文件改变它们。
5. 对**合成配置**先运行工具和测试：

```bash
python3 ops/release/preflight.py --mode single --env-file /私有目录/合成配置.env
python3 ops/release/preflight.py --mode multi  --env-file /私有目录/合成配置.env
python3 -m unittest tests/deployment/test_release_preflight.py -v
```

测试会在私有临时目录生成非敏感合成值，只执行隔离的 `docker compose config`，不启动容器，也不读取真实 dotenv。测试覆盖缺失/重复/占位、文件权限、HTTPS/CORS、SMTP 认证/TLS、MinIO、上传代理、导出租约、multi PG URL/副本/共享目录和泄密检查。

6. 真实配置在发布变更单审批后由授权人员在受控环境核对。**Compose 的变量优先级是宿主/CI 进程环境高于 `--env-file`**：残留的 `DATABASE_URL`、`AUTH_SECRET_KEY`、SMTP/MinIO 凭据等会静默覆盖文件值。应在专用清洁上下文中启动，只显式保留 Docker 所需的最小变量，不继承无关 CI、shell 或服务环境；先用预检确认文件，再确认渲染结果来自同一组变量。

```bash
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/受控/docker-home \
  DOCKER_HOST=unix:///var/run/docker.sock \
  docker compose -f docker-compose.prod.yml --env-file /受控目录/生产.env config -q
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/受控/docker-home \
  DOCKER_HOST=unix:///var/run/docker.sock \
  docker compose -f docker-compose.multi.yml --env-file /受控目录/生产.env config -q
```

只做静默渲染检查，不执行 `up`、`deploy`、`pull`、`push`、迁移、清理或流量切换。不要运行、保存或粘贴完整的 `docker compose config` 输出：展开后的 config 会包含口令、连接串、SMTP/MinIO 凭据等敏感值。`docker compose config` 与预检是两道互补的静态检查：前者验证 Compose 能按真实文件渲染，后者验证安全与运行契约。两者均不能替代实际部署验收。

## 6. 必须人工闭环的条件

即使工具退出码为 `0`，发布负责人仍至少需要确认：

- DNS、HTTPS 证书链、证书有效期、Host/SNI、TLS 最低版本和受信任入口。
- `CORS_ORIGINS` 与真实浏览器 origin 完全一致，应用不接受不需要的跨域来源。
- 最外层 LB/CDN/WAF、Nginx 和应用的上传上限、超时、流式转发和代理头一致。
- 环境文件所在目录与 `/data`/共享卷的属主、权限、ACL、SELinux、容量、inode 和锁能力。
- PostgreSQL 的 TLS 模式/CA/主机名校验/证书有效期、`max_connections`、连接池预算、备份、恢复、复制/高可用和迁移窗口。
- SMTP 的 TLS 协商、证书校验、认证/免认证策略、发件人授权和投递连通性。
- MinIO 的 TLS、桶策略、版本化、对象前缀、凭据权限和隔离恢复。
- 所有密钥的 CSPRNG 来源、分发、轮换、销毁和最小权限证据。
- 如启用旧 JWT 兼容，限时迁移窗口、退出条件、监控和回退方案。

## 7. 已知限制

- 文本启发式只能发现明显过弱、占位或重复的秘密；不能证明秘密未被泄露。
- 工具不验证真实 DNS、证书、网络、SMTP、MinIO、数据库、文件系统、容器运行时或代理行为。
- 工具不读取现有数据目录，不证明历史数据完整性、权限或备份可恢复性。
- 工具不验证镜像来源、签名、漏洞、RC 行为或灰度指标；这些由独立验证与观察流程交付。
- Compose 源码或 Nginx 边界发生变化时，应同步更新工具、测试和本文；未同步的旧版本不得用于放行新版本。
