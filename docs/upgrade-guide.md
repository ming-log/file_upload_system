# 升级与交付指南

本文对应 2026-12-14 当前工作区代码，说明密码、权限、共享认证、断点续传、异步导出、数据库迁移和多实例部署的兼容边界。生产操作入口见 [DEPLOY.md](../DEPLOY.md)，正式灰度的受控入口、分阶段验收、暂停/撤回和观察判定见 [release/README.md](release/README.md)，扩展参数和静态验证见 [extensions/deployment.md](extensions/deployment.md)。

> 升级前先备份，并在隔离副本演练。不要读取或复制真实 `.env*`、生产数据库、学生附件或凭据到测试目录、日志、聊天和提交。

## 1. 当前变更概览

| 范围 | 当前实现 | 升级注意 |
| --- | --- | --- |
| 密码 | 新写入统一 Argon2id；读接口不含密码；历史明文可登录但不自动改写 | 共享/默认口令仍需受控轮换；离线迁移可选但建议 |
| 权限 | 管理员全局；教师按本人班级/课程/作业；学生本班和本人 | 旧数组接口保留，但对象级校验按当前代码执行 |
| 会话 | JWT 30 分钟，包含 `sid` 和 `cred`；每请求复核数据库会话、账号、角色、密码和邮箱指纹 | 默认拒绝没有 `sid`/`cred` 的旧 JWT，升级后需重新登录 |
| 验证码/限流 | 图形/邮箱验证码、冷却、限流和会话在数据库扩展表中共享 | 多实例必须共享数据库和相同 `AUTH_SECRET_KEY` |
| 上传 | 原 multipart 接口保留；新增多文件断点续传 | 断点元数据库在 `UPLOAD_TEMP_DIR/resumable`，不迁移业务表 |
| 导出 | 原同步 ZIP 接口保留；新增持久化异步导出和一次性下载 | 单机默认 Web 内联消费，多实例启用独立 worker |
| 数据库 | 默认 SQLite；可选 PostgreSQL；空库幂等初始化；已有库显式升级 | 应用导入/启动不自动迁移已有业务库 |
| 维护 | 附件盘点默认 dry-run；显式二次确认才删除 | 首次生产清理前先备份并审核候选 |
| 部署 | 普通单机 Compose 保留；新增可选 PostgreSQL 多实例 Compose | 统一强密钥、共享上传/分片/导出卷、Nginx 负载均衡与大文件配置 |
| 日志 | Uvicorn 默认 access log 关闭；Nginx `/api/` 使用无路径/查询串的 JSON 访问日志；应用保留路由模板级 telemetry 和必要错误告警 | 不得把下载 token 或名单搜索词重新记入 access log；error log 限权、短保留 |

## 2. 版本、依赖与镜像

- 后端 Python 3.11+，Docker 使用 Python 3.12。
- 前端 Node.js 20+，pnpm；镜像固定 pnpm 10.33。
- 默认 SQLite + 本地磁盘不需要外部服务。
- PostgreSQL 使用 psycopg 3：本地可 `python -m pip install -e ".[postgres]"`；Docker 镜像已通过 `pip install ".[postgres]"` 安装。
- 不要修改依赖锁或安装系统服务；临时验证依赖只能隔离安装。

```bash
cd backend
python -m pip install -e ".[test]"

cd ../frontend
pnpm install --frozen-lockfile
pnpm test
pnpm typecheck
out="$(mktemp -d /tmp/file-upload-frontend-build.XXXXXX)"
pnpm exec vite build --outDir "$out" --emptyOutDir
```

构建成功不能替代测试、类型检查或浏览器验收。

## 3. 兼容性判断

### 3.1 可直接启动

- 全新空库：启动时创建核心表；首个管理员由 `create_admin` 或 multi `init` 显式创建。
- 已有核心业务表且无需新身份键/索引：应用启动不执行 DDL，原业务可运行；认证/导出扩展表在功能首次使用时独立创建。
- 旧客户端继续使用原数组 API、同步导出和单数 `file` 上传字段。
- 历史明文密码可继续登录，但不会在登录时自动哈希。

### 3.2 必须显式升级

- 需要同校学号/教职工账号的数据库唯一约束和新增查询索引。
- 旧 SQLite 有全局学号/账号唯一约束，需要调整唯一性命名空间。
- 需要从离线 SQLite 复制到全新 PostgreSQL。
- 需要启用多实例的共享认证/会话：所有实例必须有数据库创建扩展表权限，或预建 `ext_auth_*` 结构。

### 3.3 旧 JWT 与回滚

新 JWT 带 `sid`（服务端会话）和 `cred`（密码/邮箱指纹）。从旧版本升级到当前版本时，`AUTH_LEGACY_JWT_COMPAT` 默认 `false`，缺少这两个声明的旧 JWT 会被拒绝，因此用户需要重新登录；这是旧令牌格式的一次性兼容切换，不代表服务端共享会话不可用。只有明确限时迁移窗口可设置 `AUTH_LEGACY_JWT_COMPAT=true`；该窗口内旧令牌无法逐会话撤销，不能作为长期配置。

候选与已验证回滚版本都识别 `sid`/`cred` 时，使用同一 `AUTH_SECRET_KEY`、同一数据库会话表和共享状态，已有服务端会话可以跨实例继续使用；不要把它与“旧 JWT 默认需重新登录”混为一谈。回滚到不识别 `sid`/`cred` 的旧镜像会失去服务端会话撤销和改密即时失效保证，因此不是兼容回滚目标。回滚目标必须能读 Argon2id 和当前 `submission.files`；若安全要求不允许，只能恢复到保持新语义的兼容版本或同点备份。

## 4. 升级前备份

在维护窗口：

1. 停止业务写入，确认无在途上传、重交、导出和清理；
2. 对 SQLite 使用 backup API，对 PostgreSQL 使用 `pg_dump --format=custom --no-owner`；
3. 复制同一时间点本地附件或记录 MinIO 版本化快照；
4. 保存数据库完整性/约束检查、附件字节数/SHA-256、任务状态和恢复演练记录；
5. 先把当前数据目录整体改名保留，不直接覆盖。

SQLite 单机备份示例见 [DEPLOY.md](../DEPLOY.md#9-备份)。PostgreSQL 多实例和共享卷示例见 [extensions/deployment.md](extensions/deployment.md#7-备份容灾与回滚)。

## 5. 历史明文密码迁移

迁移是可选的，但未迁移的明文口令仍是安全风险。工具只处理离线副本，不读取 `.env`。

### 5.1 预检

```bash
work="$(mktemp -d /tmp/homework-password-migration.XXXXXX)"
cp /secure/backups/homework-<时间>/homework.db "$work/homework-copy.db"
db_url="sqlite+pysqlite:///$work/homework-copy.db"
cd backend
./.venv/bin/python -m app.migrate_passwords --database-url "$db_url"
```

记录 `total_nonempty`、`already_hashed`、`pending_plaintext` 和 `empty`。只有确认是离线副本后才写入：

```bash
./.venv/bin/python -m app.migrate_passwords \
  --database-url "$db_url" \
  --apply --confirm-offline-copy
```

工具逐条生成 Argon2id、验证新哈希，并在异常时回滚事务。再次预检应得到 `pending_plaintext=0`。随后在隔离副本验证管理员/教师/学生登录、空密码账号仍不可登录、读接口无密码字段。

### 5.2 切换

在维护窗口重新备份生产数据库和附件，确认离线迁移副本完整，再将迁移后的数据库作为新文件启用。原数据库和附件目录改名保留，不能覆盖备份时间点之后的数据。迁移后所有回滚镜像都必须支持 Argon2id。

## 6. 数据库结构升级

### 6.1 单机 SQLite / 已有 PostgreSQL

先停写并备份，再显式执行；命令不读取 `.env`，连接串只通过当前命令环境传入：

```bash
cd backend
./.venv/bin/python -m app.migrate_database upgrade \
  --database-url "sqlite+pysqlite:////secure/offline-copy.db"
```

```bash
cd backend
./.venv/bin/python -m app.migrate_database upgrade \
  --database-url "postgresql+psycopg://<user>:<password>@<host>:5432/<database>"
```

命令预检核心表、重复身份键和参考完整性，创建/补齐身份键扩展表与查询索引。历史 SQLite 全局唯一约束通过维护窗口内的用户表重建处理，要求离线副本演练。任一步失败回滚；重复执行幂等。它不清理业务数据，也不迁移验证码/会话等短时状态。

### 6.2 多实例 PostgreSQL

先完成同点备份，再显式运行：

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile migrate run --rm migrate
```

Web 启动不会自动调用此迁移。新认证/导出扩展表按首次功能使用惰性创建；如果应用账号无建表权限，应由 DBA 预建或执行模块文档中的显式预检。

### 6.3 离线 SQLite 复制到全新 PostgreSQL

前提：源是离线 SQLite 副本，`integrity_check` 和外键检查通过；目标是全新空 PostgreSQL 数据库；附件不在该命令范围内。工具在一个 PostgreSQL 事务内建表、导入、核对行数/引用并提交，任何失败整体回滚。

```bash
cd backend
./.venv/bin/python -m app.migrate_database copy-sqlite-to-postgres \
  --source-database-url "sqlite+pysqlite:////secure/offline-copy.db" \
  --target-database-url "postgresql+psycopg://<user>:<password>@<host>:5432/<new-empty-db>"
```

命令不会复制 `ext_auth_*` 短时状态，也不会复制附件。迁移后仍需按同一时间点恢复/核对附件，并验证登录、权限、下载 SHA-256 和导出 manifest。详见 [extensions/database.md](extensions/database.md)。

## 7. 部署升级

### 7.1 普通单机 Compose

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod config -q
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --force-recreate
docker compose -f docker-compose.prod.yml --env-file .env.prod ps
curl -fsS "http://127.0.0.1:<FRONTEND_PORT>/api/health"
```

生产模板故意留空 `AUTH_SECRET_KEY`、`ADMIN_PASSWORD`；必须通过受管密钥或限权环境注入。现有管理员口令不会被重启或修改 `ADMIN_*` 重置。

### 7.2 可选多实例 Compose

```bash
docker compose -f docker-compose.multi.yml --env-file .env.prod up -d postgres
docker compose -f docker-compose.multi.yml --env-file .env.prod \
  --profile bootstrap run --rm init
# 已有数据库先备份，再显式执行 migrate profile
docker compose -f docker-compose.multi.yml --env-file .env.prod up -d
```

多实例必须满足：

- 所有 Web/worker 使用同一 PostgreSQL 和相同 `AUTH_SECRET_KEY`；
- 所有进程共享同路径的 `uploaded_files`、`UPLOAD_TEMP_DIR`、`EXPORT_TEMP_DIR`、`EXPORT_JOB_DIR` 和 `MAINTENANCE_STATE_DIR`；
- 共享暂存盘支持 POSIX 锁，SQLite 元数据库不是 NFS 一致性假设；
- 独立 worker 固定 `EXPORT_JOB_INLINE_WORKER=false`；
- Nginx 后方 upstream 使用 Docker DNS 全部副本地址，扩容后重建/重启 frontend；
- 请求上限、超时和客户端 IP 转发头在前置所有代理上同步配置。

## 8. 自动验证

### 8.1 后端隔离全量测试

只复制 `app`、`tests`、`pyproject.toml` 到独立 `/tmp`，不复制 `.env*`：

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

测试使用临时 SQLite/存储、假邮件和 MinIO 替身；不访问现有业务库、SMTP、生产服务或真实用户数据。PostgreSQL 专用测试还需要测试者自行启动的一次性实例和显式管理连接串，不能用共享/线上数据库。

### 8.2 前端

```bash
cd frontend
pnpm test
pnpm typecheck
out="$(mktemp -d /tmp/file-upload-frontend-build.XXXXXX)"
pnpm exec vite build --outDir "$out" --emptyOutDir
```

### 8.3 部署静态配置

```bash
python3 -m unittest tests/deployment/test_deployment_configuration.py -v
```

该测试在临时目录使用合成变量运行 `docker compose config --no-env-resolution`，不读取真实 `.env*`、不启动容器；覆盖本地 SQLite、单机生产、多实例共享/必填项、独立 worker、初始化/迁移服务、Nginx 大文件约束和日志隐私静态约束。另用 Nginx 1.27 容器执行 `nginx -t`；这是语法校验，不替代代理联调。

## 9. 发布验收

用合成数据，不使用真实学生数据：

| 项目 | 通过标准 |
| --- | --- |
| 登录/会话 | 三角色登录；退出、撤销设备、改密/换邮箱后旧令牌失效；多实例共享会话 |
| 验证码/限流 | 两个实例可消费同一验证码；并发复用只有一次成功；429 秒数与响应头一致 |
| 权限 | 两位教师互相隔离；学生不能访问其他班/他人附件；未验证学生业务请求被拒绝 |
| 上传 | multipart 旧接口兼容；多文件断点重选、分片去重、整包摘要、截止复核、取消清理 |
| 导出 | 同步旧接口可用；异步任务跨实例领取、取消/重试、一次性下载、manifest 和 SHA-256 对账 |
| 数据库 | 空库并发初始化；显式升级幂等；PostgreSQL 唯一约束和索引存在；未迁移旧库仍可启动核心功能 |
| 维护 | dry-run 不删除；确认执行只回收超期、无引用的系统对象；任务重试和死信可见 |
| 部署 | Nginx `/api`、深链接、413/504 行为、请求体/超时和客户端 IP 符合配置 |
| 恢复 | 数据库与附件同点备份可校验，恢复到全新目录后行数、约束、SHA-256 和合成下载通过 |
| 灰度观察 | 同窗口脱敏 Nginx/app JSON 的样本和字段完整；列表 p95 不混入上传/下载/导出；人工三角色记录齐全 |

## 10. 灰度、回滚与未验证范围

正式流程以 [release/README.md](release/README.md) 为准，候选和预检分别链接 `release/candidate.md` 与 `release/preflight.md`，不假设具体候选包格式。核心顺序为兼容后端 → 外部入口控制的试点班/身份组 → 逐批扩大 → 全量；当前应用没有内置百分比、双库双写或客户端 header 授权能力。

1. 先部署兼容后端，验证健康、共享会话、旧数组 API、同步下载和权限；不可逆迁移前必须先完成数据库与附件同点备份和全新目标恢复演练。
2. 再通过已批准的外部网关/身份组/VPN 入口替换或放出前端，验证路由、上传、断点恢复、名单、同步/异步导出和下载。不得声称系统自身支持按百分比灰度。
3. 每个窗口都用 `ops/release/observe.py` 读取显式指定的脱敏 Nginx/app JSONL，核算请求数、5xx 错误率、列表 p95 和实际样本窗口；时间窗为 `[start, end)`，关联率分子和分母均覆盖窗口内全部请求（含 5xx）。上传、下载、导出不得计入列表 p95。样本/字段缺失只能 HOLD，人工三角色缺失保持 pending，工具绝不自动发布。
4. 默认 5xx 错误率严格大于 2% 为业务硬停止，列表 p95 大于 300 ms 为性能复核 HOLD（不是自动回滚阈值），401/403 大于 5% 为安全复核 HOLD；这些都是可调整的初始复核线，不代表生产 SLO。越权、附件缺失、数据损坏或明确人工失败应直接暂停/撤回，即使统计未越阈值。
5. 回滚优先切回已验证的兼容镜像和外部入口，保留同一数据库、附件及会话；发布后新写入不得被旧备份覆盖。结构不兼容时，停写保存现状，将同点快照恢复到全新数据库/附件目标并单独审批数据合并；回滚目标必须支持 Argon2id、当前文件格式和服务端会话语义。

本轮协调者已在缩减隔离拓扑中实测临时 PostgreSQL 16、两个本机 Uvicorn、共享临时目录、独立导出进程和 Nginx 1.27 容器：Playwright MCP 验证 5 MiB 断点跨实例补传第 2 片、教师导出 ZIP 下载 CRC/SHA-256 一致，以及停止首个后端后其余后端继续读取学生回执。该结果不等于整套生产 Compose、动态扩容、真实 MinIO/SMTP、生产 HTTPS、共享生产卷锁、大文件容量或完整灾难恢复通过；容量、延迟和可用性指标只有保留原始、脱敏报告后才能对外宣称达标。观察工具的隔离测试覆盖正常、5xx 停止/回滚建议、人工停止和样本不足，但仅使用合成日志，不构成生产放行证据。
