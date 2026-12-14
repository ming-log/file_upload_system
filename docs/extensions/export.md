# 异步导出扩展

本文说明当前工作区的持久化导出任务实现。旧的同步导出接口继续保留；新页面默认创建
异步任务，由 Web 进程内有界执行器自动消费，单机开发/部署不需要额外常驻进程。需要重启
恢复或跨实例扩容时，再启动独立 worker。

## 1. 行为概览

- 支持按作业或整门课程导出。
- `archive` 模式生成 ZIP：提交状态表、附件、缺失清单和含字节数/SHA-256 的 manifest。
- `status` 模式只生成带 UTF-8 BOM 的提交状态表 CSV，不读取附件；没有学生提交或没有附件
  也可生成。
- 每次读取、每次领取、生成结束和创建下载凭据时，都重新核对当前账号角色及课程/作业
  归属。管理员可管理全部；教师只能管理本人班级与课程；学生不能创建导出任务。
- 任务按当前用户隔离。历史列表只返回本人任务；其他用户的作业 ID 或任务 ID 返回 404，
  下载凭据也不会暴露给其他账号。
- 队列状态包括：`queued`、`running`、`retrying`、`succeeded`、`partial`、`failed`、
  `cancelled`、`expired`。`partial` 表示 ZIP 已生成，但至少一个附件缺失或字节数不一致；
  缺失项在任务结果的 `result.missing` 中明示，不在前端静默跳过。
- 可取消排队任务；运行中任务设置取消标记，由生成线程在分块检查点停止。
- 失败任务支持手动重试；存储超时/失败等瞬态错误会按 `EXPORT_JOB_MAX_ATTEMPTS` 自动重试。
- 成功后文件默认保留 72 小时，过期后任务状态变为 `expired`，文件与下载凭据被清理。

扩展表为 `export_jobs` 与 `export_job_download_tokens`。它们**不加入现有业务 ORM 元数据**，
应用导入或启动时不执行新 DDL；第一次实际调用导出接口或 worker 时才执行带存在性
检查的幂等建表。未调用导出功能的旧库不需要迁移即可运行原业务。

## 2. HTTP 接口

所有带鉴权接口仍使用现有 `Authorization: Bearer <token>`。路径在浏览器经 `/api` 代理。

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/export-jobs` | 创建任务。请求体：`{"scopeType":"assignment|course","scopeId":"...","exportType":"archive|status"}` |
| `GET` | `/export-jobs?status=&page=1&pageSize=20` | 列出当前用户任务与生成状态，支持状态筛选 |
| `GET` | `/export-jobs/{jobId}` | 获取当前用户单个任务、进度、缺件清单与错误信息 |
| `POST` | `/export-jobs/{jobId}/cancel` | 取消本人任务 |
| `POST` | `/export-jobs/{jobId}/retry` | 将本人 `failed/cancelled/expired/partial` 任务重新排队 |
| `POST` | `/export-jobs/{jobId}/download-token` | 重新校验权限后签发短时一次性下载 URL |
| `GET` | `/export-jobs/downloads/{token}` | 下载已生成文件；无需 Bearer，但凭据本人绑定、短时且一次性 |

任务响应不会返回数据库内部路径、worker 标识、租约或对象存储 `storageId`。缺件清单只含
作业名、学生标识、原文件名、相对 ZIP 路径、原因和可选字节数。

下载默认 ttl 为 120 秒。浏览器点击“下载”时先带 Bearer 请求 `download-token`，随后用同源
一次性 URL 交给浏览器直接保存，前端不读取整包 Blob。URL 只含高熵随机凭据，数据库只存
其 SHA-256；该凭据与任务 owner 绑定，使用一次后返回 410，过期也需要重新申请。

## 3. 单机默认运行

`POST /export-jobs` 和任务重试会触发进程内有界线程池；列表/单任务查询仅在返回
`queued`、`retrying` 或租约已过期的 `running` 任务时唤醒执行器，空列表不会启动线程。
默认并发为 1，因此默认 UI 不需要额外 worker 进程。队列本身保存在数据库中：

- 页面刷新、Web 重启后仍能读取历史任务；
- 重启时仍处于 `running` 的任务会在租约过期后由下一次含活动任务的查询、新任务创建、
  Web 内联协调器或独立 worker 恢复领取；
- 独立 worker 与内联执行器可同时存在，领取使用带条件的单行更新和唯一 `claim_token`，
  同一任务不会在同一租约周期内被两个执行者同时成功领取。

过期成品的定时回收与任务 claim 解耦：默认内联模式在第一次调度导出执行器时为该 Engine
启动一个进程级 daemon 清理协调线程；独立 worker 在启动时清理一次，随后由一个固定间隔
协调线程负责该 worker 进程的清理，不随 `--concurrency` 增加线程。两个路径都先只读探测
到期成品/短期凭据，无到期项时不执行 `UPDATE`/`DELETE`，也不依赖用户打开历史列表。

## 4. 独立 worker 与多实例

在 `backend` 目录、使用与 Web 进程相同的环境变量启动：

```bash
./.venv/bin/python -m app.export_worker --concurrency 2
./.venv/bin/python -m app.export_worker --once --concurrency 4
```

`--once` 处理当前可领取任务后退出，适合 cron 或一次性运维；不加时持续轮询。worker 不读取
邮件，也不输出凭据或附件内容。常驻 worker 只有一个清理协调循环，默认每 300 秒执行，
可用 `--cleanup-interval-seconds` 或 `EXPORT_JOB_CLEANUP_INTERVAL_SECONDS` 调整；
`--once` 只在启动时执行一次清理，不额外启动定时线程。

多实例/多进程必须满足：

1. 各进程的 `DATABASE_URL` 指向同一个共享 SQL 数据库。
2. 各进程的 `EXPORT_JOB_DIR` 指向同一共享工作目录，并保证相同路径在不同容器内可见。
3. 各容器/进程具有读写该目录的权限和足够的临时盘配额。
4. 不要在多个实例中使用各自独立的 SQLite 文件；SQLite 默认单机使用。若坚持多实例
   SQLite，必须自行保证同一数据库文件共享与锁语义，生产更建议使用支持并发事务的数据库。

`EXPORT_TEMP_DIR` 仍是同步导出和生成过程中的临时目录。默认任务成品目录为
`$EXPORT_TEMP_DIR/jobs`；显式设置 `EXPORT_JOB_DIR` 可把持久成品放到独立共享卷。

## 5. 环境变量

本次没有修改 Compose、配置文件或依赖锁。部署时可直接通过现有环境变量注入机制设置：

| 变量 | 默认值 | 作用 |
|---|---:|---|
| `EXPORT_JOB_DIR` | `$EXPORT_TEMP_DIR/jobs` 或系统临时目录下 | 任务成品共享目录 |
| `EXPORT_JOB_RETENTION_HOURS` | `72` | 成功/部分成功文件保留小时数 |
| `EXPORT_JOB_LEASE_SECONDS` | `max(300, EXPORT_TIMEOUT_SECONDS+120)` | 领取租约；生成分块期间会续租 |
| `EXPORT_JOB_MAX_ATTEMPTS` | `3` | 瞬态失败自动尝试上限 |
| `EXPORT_JOB_DOWNLOAD_TOKEN_SECONDS` | `120` | 一次性下载 URL 有效期 |
| `EXPORT_JOB_DISK_RESERVE_MB` | `256` | 保存成品前为共享临时盘保留的最小空闲空间 |
| `EXPORT_JOB_INLINE_WORKER` | `true` | 是否由 Web 进程内执行器自动消费 |
| `EXPORT_JOB_INLINE_CONCURRENCY` | `1` | 每个 Web 进程的内联消费并发上限 |
| `EXPORT_JOB_CLEANUP_INTERVAL_SECONDS` | `300` | 内联/独立 worker 过期清理协调间隔；启动清理不受影响 |

`EXPORT_MAX_MB`、`EXPORT_TIMEOUT_SECONDS`、`EXPORT_CHUNK_SIZE_MB` 继续限制单任务成品、
生成耗时和读写分块。保存任务成品前还会检查共享盘剩余空间，至少额外保留
`EXPORT_JOB_DISK_RESERVE_MB`；临时盘总容量仍应覆盖生成并发数 × 单任务上限及预留空间。

## 6. 兼容性

- 原有 `GET /courses/{id}/submissions/export` 与
  `GET /assignments/{id}/submissions/export` 未删除，旧客户端仍可同步下载。
- 新前端不再为 ZIP 调用同步 Blob 接口；单附件下载与未交名单 CSV 保持原行为。
- 现有上传临时目录、清理任务、邮件服务、认证与业务表不动。
- 未迁移旧库在第一次导出前仍按原方式启动和运行；导出功能首次使用时只创建扩展表，
  不修改业务表、不清理业务数据。

## 7. 自动验证

后端测试必须在独立 `mktemp` 目录中，只复制 `backend/app`、`backend/tests`、
`backend/pyproject.toml`，不复制 `.env*`：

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
AUTH_SECRET_KEY="test-only-secret-key-0123456789abcdef" \
APP_ENV=test SMTP_HOST=127.0.0.1 SMTP_PORT=1 SMTP_TLS=none \
"$repo/backend/.venv/bin/python" -m pytest -q
```

专项测试位于 `backend/tests/integration/test_export_jobs.py`，覆盖：

- 应用导入/健康检查不创建扩展表，首次接口使用才创建；
- 默认内联执行、部分缺件、manifest/状态表、一次性下载与重复使用拒绝；
- 无提交课程的状态表生成；
- 跨教师隔离以及角色变化后短时凭据重新鉴权；
- 双 worker 原子领取不同任务、过期租约恢复；
- 取消、失败、手动重试，以及不依赖列表轮询的定时过期文件/短期凭据清理；
- 并发清理幂等、空闲清理只读，验证无到期项不会引入 SQLite 写锁。

本次复验：导出生命周期专项 11/11、读取性能专项 4/4 通过；完整后端隔离测试退出码 0
（本机可选 PostgreSQL 模块因未安装 `psycopg` 跳过 1 项），独立 worker
`--once --concurrency 2` 空队列启动/退出成功。

读取路由优化、查询计划和 300 秒容量结果见
[read-performance.md](read-performance.md)；缩减双后端、共享 PostgreSQL/目录和独立导出
进程的联调记录见
[deployment.md#9-协调者已实测的隔离联调](deployment.md#9-协调者已实测的隔离联调)。

前端在 `frontend` 下执行：

```bash
pnpm test
pnpm typecheck
out="$(mktemp -d /tmp/file-upload-frontend-build.XXXXXX)"
pnpm exec vite build --outDir "$out" --emptyOutDir
```

浏览器交互、真实多容器共享卷、真实 MinIO、代理超时和大文件容量仍需协调者按项目规则
使用 Playwright MCP 及隔离环境验收。自动测试不访问真实用户数据、`.env*`、生产数据库、
SMTP 或生产存储。
