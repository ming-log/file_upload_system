# 附件生命周期、持久化清理与离线恢复

本文对应 2026-12-14 当前工作区中新增的附件维护能力。目标是让重交、失败补偿和级联删除
留下的对象不会无限增长，同时把“盘点”和“真正删除”分开，并为 SQLite + 附件提供可执行、
可复算的离线备份与隔离恢复演练。

默认行为是**只读盘点**。应用导入、启动、普通提交和普通列表请求都不会自动创建维护表、
清理业务库或扫描对象存储。维护任务状态保存在独立 SQLite 文件中，只有补偿失败需要登记
重试或运维显式执行 CLI 时才会惰性创建。

## 1. 已实现能力

| 能力 | 行为 |
| --- | --- |
| 重交清理 | 提交成功后仅尝试删除不再被任何提交引用的旧对象；失败时提交仍成功，并登记持久化重试任务 |
| 失败补偿 | 存储已写但数据库失败、幂等重复请求等补偿删除失败时，登记重试任务，不把原请求改为成功或扩大删除范围 |
| 级联删除遗留对象 | 删除班级、课程、作业、学生后数据库不再有引用；全局盘点会在保留期后识别为孤立对象 |
| 本地/MinIO 盘点 | 本地只遍历配置的 `STORAGE_DIR`；MinIO 只列指定 bucket。两者都拒绝绝对路径、反斜杠、`..`、控制字符和维护内部目录 |
| 系统对象判定 | 只有当前适配器生成的 `UUID(32 位十六进制)-文件名` 键才允许被孤立盘点删除；其它文件只计数、不删除 |
| 保留期 | 对象修改时间必须早于当前时间减 `MAINTENANCE_ORPHAN_RETENTION_SECONDS`，默认 24 小时 |
| 引用复检 | 删除调用前再次精确查询所有提交的 `files[].storageId`；查询失败、元数据损坏或引用命中均保留对象 |
| 在途保护 | 盘点排除显式租约和正在运行的任务；正常上传在保留期内天然不可回收。任务自身使用跨进程 SQLite 租约，进程中断后租约过期可重领 |
| 可恢复任务 | 状态为 `pending`、`running`、`retry`、`completed`、`dead_letter`；失败按指数退避，默认最多 8 次 |
| 定时执行 | `schedule` 提供前台循环，适合容器 sidecar、systemd timer 或 cron 包装；本次不安装系统服务 |
| 离线备份 | SQLite 使用 backup API；快照完整性、外键、提交引用、附件 SHA-256 和字节数全部写入 manifest |
| 隔离恢复 | 只恢复到必须不存在的新目录；先在同级 staging 校验和组装，全部通过后原子改名发布 |
| 覆盖保护 | 备份输出已存在时拒绝；恢复目标已存在时拒绝；失败后删除 staging，目标保持不存在 |

## 2. 文件与状态位置

实现文件：

- `backend/app/services/maintenance_service.py`：对象盘点、引用扫描、持久化任务、重试与安全回收；
- `backend/app/services/maintenance_backup.py`：SQLite 快照、附件清单、校验和隔离恢复；
- `backend/app/maintenance.py`：显式 CLI；
- `backend/tests/integration/test_maintenance_lifecycle.py`：生命周期、级联删除、重试、MinIO mock；
- `backend/tests/integration/test_maintenance_backup_restore.py`：备份恢复、篡改保护和覆盖拒绝。

维护状态默认路径：

```text
$MAINTENANCE_STATE_DB
或 $MAINTENANCE_STATE_DIR/maintenance.sqlite3
或 $UPLOAD_TEMP_DIR/maintenance/maintenance.sqlite3
或系统临时目录/homework-upload/maintenance/maintenance.sqlite3
```

生产应显式配置持久化的 `MAINTENANCE_STATE_DIR`，不要把它放在业务库文件中，也不要把
`maintenance.sqlite3` 当作提交的唯一真源。该状态库只保存任务、对象键、状态、尝试次数和
脱敏错误类别，不保存 Bearer 令牌、密码、邮箱验证码、文件正文或 SMTP/MinIO 凭据。

相关变量：

| 变量 | 默认值 | 说明 |
| --- | ---: | --- |
| `MAINTENANCE_STATE_DIR` | 临时目录下的 `homework-upload/maintenance` | 任务状态库目录；生产建议持久化 |
| `MAINTENANCE_STATE_DB` | 空 | 直接指定任务状态库文件，优先级最高 |
| `MAINTENANCE_ORPHAN_RETENTION_SECONDS` | `86400` | 孤立对象默认保留期 |
| `MAINTENANCE_TASK_MAX_ATTEMPTS` | `8` | 单个对象删除任务最大尝试次数 |
| `MAINTENANCE_TASK_LEASE_SECONDS` | `300` | 任务认领租约；最小 30 秒 |

CLI 不调用 `load_app_env()`。数据库、存储根和状态库必须由命令行或当前进程环境显式提供；
不要使用 `source .env` 后把命令和真实凭据粘贴到日志、工单或聊天记录。

## 3. 安全盘点与回收

### 3.1 默认 dry-run

先把业务库和存储复制到隔离目录，再对副本执行：

```bash
cd backend
./.venv/bin/python -m app.maintenance inventory \
  --database /secure/offline-copy/homework.db \
  --storage-backend local \
  --storage-dir /secure/offline-copy/uploaded_files \
  --state-db /secure/offline-copy/maintenance.sqlite3 \
  --retention-seconds 86400
```

MinIO 使用显式 endpoint/bucket 和当前进程中的测试凭据：

```bash
cd backend
MINIO_ACCESS_KEY='<test-only-access-key>' \
MINIO_SECRET_KEY='<test-only-secret-key>' \
./.venv/bin/python -m app.maintenance inventory \
  --database-url 'sqlite+pysqlite:////secure/offline-copy/homework.db' \
  --storage-backend minio \
  --minio-endpoint '127.0.0.1:9000' \
  --minio-bucket 'homework-restore-test' \
  --minio-secure false \
  --state-db /secure/offline-copy/maintenance.sqlite3
```

输出包含对象数、忽略数、引用数、孤立数、可回收数、保留期保护数、缺失引用列表和最多
`--limit` 个候选。候选只展示对象键、字节数、修改时间和 `systemOwned`，不会返回完整本地
路径。

`missingReferences` 表示数据库仍引用但存储中找不到对象。该结果只报告，不触发任何删除；
应优先用同点备份或其他只读副本修复引用。

### 3.2 明确确认后才执行

在 dry-run 结果、对象总数、保留期和备份均审核后，才可使用：

```bash
./.venv/bin/python -m app.maintenance inventory \
  --database /secure/offline-copy/homework.db \
  --storage-backend local \
  --storage-dir /secure/offline-copy/uploaded_files \
  --state-db /secure/offline-copy/maintenance.sqlite3 \
  --retention-seconds 86400 \
  --execute --confirm-delete
```

`--execute` 缺少 `--confirm-delete` 会直接返回错误且不删除。执行顺序为：

1. 读取全部提交附件引用；任何 malformed `files` 元数据都会使整轮删除失败关闭；
2. 盘点配置根/bucket，只把系统生成键纳入候选；
3. 排除保留期内、已有租约、正在运行和仍被引用的对象；
4. 将候选对象写入独立任务状态库；
5. 每个任务再次校验对象年龄和安全键，并在 `storage.delete()` 前重新精确查询引用；
6. 删除明确返回 `False`、超时或异常时保留对象并进入 `retry`；
7. 达到最大次数进入 `dead_letter`，必须人工检查，不能绕过复核直接批量删除。

本地 `STORAGE_DIR` 或 MinIO bucket 必须只用于本系统附件。维护工具虽然会拒绝目录越界和
非系统命名对象，但无法从任意同格式文件中证明历史归属；不要把日志、临时导出、备份或其它
应用文件与本系统对象放在同一可遍历根目录。

### 3.3 重试与定时执行

查看未完成任务：

```bash
./.venv/bin/python -m app.maintenance tasks list \
  --state-db /secure/maintenance/maintenance.sqlite3
```

只处理到期任务（默认 dry-run）：

```bash
./.venv/bin/python -m app.maintenance tasks run \
  --database /secure/offline-copy/homework.db \
  --storage-backend local \
  --storage-dir /secure/offline-copy/uploaded_files \
  --state-db /secure/offline-copy/maintenance.sqlite3
```

显式执行时追加 `--execute --confirm-delete`。前台定时器可用：

```bash
./.venv/bin/python -m app.maintenance schedule \
  --database /secure/offline-copy/homework.db \
  --storage-backend local \
  --storage-dir /secure/offline-copy/uploaded_files \
  --state-db /secure/offline-copy/maintenance.sqlite3 \
  --interval-seconds 3600 \
  --limit 500 \
  --confirm-delete
```

`--max-iterations` 可限制演练轮数。正式环境应先以只读盘点、监控和脱敏副本验证阈值，再由
部署方用 cron/systemd/容器 sidecar 包装该命令；本项目不自动安装系统服务，也不启动应用
内后台线程。

## 4. 离线备份

### 4.1 同点前提

备份命令要求 `--confirm-quiesced`。该确认表示：

- 已暂停业务写入；
- 已确认无在途上传、重交、导出和清理任务；
- 数据库与附件/对象版本属于同一时间点；
- 输出目录位于与运行目录隔离的受控路径。

SQLite backup API 可以生成一致的数据库快照，但它不能自动让附件目录与数据库形成同一时间
点，因此该显式确认不能省略。

```bash
cd backend
backup="/secure/backups/homework-$(date -u +%Y%m%dT%H%M%SZ)"
./.venv/bin/python -m app.maintenance backup create \
  --database /secure/offline-copy/homework.db \
  --storage-backend local \
  --storage-dir /secure/offline-copy/uploaded_files \
  --output "$backup" \
  --confirm-quiesced
```

MinIO 导出把当前列出的对象逐一流式读取到隔离备份，不修改 bucket：

```bash
MINIO_ACCESS_KEY='<backup-read-only-account>' \
MINIO_SECRET_KEY='<backup-read-only-account-secret>' \
./.venv/bin/python -m app.maintenance backup create \
  --database /secure/offline-copy/homework.db \
  --storage-backend minio \
  --minio-endpoint '127.0.0.1:9000' \
  --minio-bucket 'homework' \
  --minio-secure true \
  --output /secure/backups/homework-minio-snapshot \
  --confirm-quiesced
```

备份目录结构：

```text
homework-<timestamp>/
  database.sqlite3       # SQLite backup API 生成，不是直接 cp 活动库
  attachments/           # 仅数据库引用到的附件，流式复制
  manifest.json          # 数据库摘要、每条引用、字节数、SHA-256、声明摘要
  SHA256SUMS             # database.sqlite3 和全部附件
```

创建过程先写同级隐藏 staging，任何缺失附件、摘要/字节不一致、SQLite 损坏或外键违规都会
失败并删除 staging；最终目录只在全部通过后原子改名发布。目标目录已存在时一律拒绝，
不会覆盖旧备份。

### 4.2 只读校验

```bash
./.venv/bin/python -m app.maintenance backup verify --backup "$backup"
```

校验内容包括：

- manifest 格式/版本、所有路径均在备份根目录内且不是符号链接；
- `database.sqlite3` 的字节数与 SHA-256；
- SQLite `PRAGMA integrity_check` 和外键检查；
- 每个附件的字节数、SHA-256、声明摘要、数据库引用集合；
- manifest 与 `SHA256SUMS` 一致；
- 不允许数据库引用缺失附件，也不允许备份夹带未引用附件。

摘要用于完整性复核，不提供来源身份认证。备份仍包含学生数据和密码哈希，应按现有部署规范
加密、限权、分故障域保存并设置保留期。

## 5. 隔离恢复演练

恢复前先完成只读校验，并确保目标目录不存在。推荐：

```bash
restore_root="/secure/restore-drills/homework-$(date -u +%Y%m%dT%H%M%SZ)"
./.venv/bin/python -m app.maintenance backup restore \
  --backup "$backup" \
  --target "$restore_root" \
  --confirm-isolated-restore
```

恢复输出：

```text
restore_root/
  database.sqlite3
  storage/               # 按原 storageId 还原的本地附件
  restore-manifest.json  # 恢复时间、数据库摘要、附件数、完整性结果
```

恢复同样在目标同级 staging 中完成：

1. 重新执行全部备份校验；
2. 用 SQLite backup API 从备份快照生成新数据库；
3. 逐件复制附件并复算 SHA-256；
4. 对新数据库执行 `integrity_check`、外键检查；
5. 核对数据库引用集合与恢复附件集合完全相等；
6. 全部通过后才原子改名为目标目录。

校验、复制、权限或引用核对任一步失败都会删除 staging，目标目录保持不存在。恢复命令在目标
已存在时直接失败，不提供 `--force`，不会覆盖现行业务数据库或附件目录。

恢复后应先在完全隔离的后端副本中做以下核对，再讨论切换：

```bash
sqlite3 "$restore_root/database.sqlite3" 'PRAGMA integrity_check;'
find "$restore_root/storage" -type f -print0 | sort -z | xargs -0 sha256sum
```

并核对管理员/教师登录、一个合成学生提交、附件下载 SHA-256、一个作业导出 manifest 和提交
引用数。不得把恢复目录直接同步到生产根目录，也不得覆盖备份时间点之后产生的有效数据。

## 6. PostgreSQL 与 MinIO 一致性路径

上述可执行 CLI 的数据库侧只接受 SQLite 文件。它不会假装能用 SQLite backup API 备份
PostgreSQL。PostgreSQL + MinIO 的正式备份需要在维护窗口使用数据库与对象存储各自的快照
能力，并保存同一时间点标识：

1. 停止写入和全部后台清理，确认无在途上传/导出；
2. 记录数据库当前事务时间/快照标识和 MinIO bucket 版本或复制快照标识；
3. 使用 `pg_dump --format=custom --no-owner` 导出到与生产隔离的目录；需要接近在线的一致性时，
   使用导出事务/快照并在同一快照中读取附件引用；
4. 对 MinIO 使用版本化 bucket、复制快照或维护窗口暂停后的 `mc mirror`。只有确认 bucket 已
   开启版本化并记录对应对象版本，才能把版本化快照称为同点备份；普通 `mc mirror` 在持续
   写入时不是一致性快照；
5. 为该数据库导出生成附件清单，记录每个 `storageId`、字节数和 SHA-256；将数据库备份摘要、
   MinIO 快照/版本标识和 manifest 一起保存；
6. 恢复到**新建** PostgreSQL 数据库和**新建** MinIO bucket/prefix，禁止覆盖现有库或 bucket；
7. 在隔离实例执行 `pg_restore --list`、数据库完整性/约束检查、附件摘要、引用集合核对和一次
   合成提交/下载演练；
8. 全部核对通过后才制定切换，原库、原 bucket 和备份后新增数据必须保留，禁止用旧快照覆盖。

2026-12-14 已在隔离合成环境完成真实 PostgreSQL 16 + 真实 MinIO 版本化 bucket 的恢复演练：
源应用停止写入后执行 custom `pg_dump`，逐个对象版本复制到内容寻址异地副本并记录
`key/versionId/bytes/SHA-256`；随后停止源 PG/MinIO、隔离源目录，在全新 PG 实例和全新
版本化 bucket 中恢复，由第二份独立应用副本启动并完成登录、附件、任务、重启、新提交和 ZIP
导出验收。完整实测证据、RPO/RTO 和复跑命令见
[`docs/extensions/disaster-drill.md`](disaster-drill.md)。真实容量、断电和网络分区仍不在本次
结论范围内；`test_maintenance_lifecycle.py` 的 MinIO mock 仍只验证范围与调用边界。

## 7. 自动化验证

严格在 `/tmp` 独立副本执行，不含 `.env*`：

```bash
set -euo pipefail
repo="$PWD"
tmp="$(mktemp -d /tmp/file-upload-maintenance-test.XXXXXX)"
cp -a backend/app backend/tests backend/pyproject.toml "$tmp"/
cd "$tmp"
DATABASE_URL="sqlite+pysqlite:///$tmp/test.db" \
STORAGE_BACKEND=local \
STORAGE_DIR="$tmp/storage" \
UPLOAD_TEMP_DIR="$tmp/upload-tmp" \
EXPORT_TEMP_DIR="$tmp/export-tmp" \
MAINTENANCE_STATE_DIR="$tmp/maintenance" \
AUTH_SECRET_KEY="test-only-secret-key-0123456789abcdef" \
APP_ENV=test \
SMTP_HOST=127.0.0.1 \
SMTP_PORT=1 \
SMTP_TLS=none \
HYPOTHESIS_PROFILE=fast \
"$repo/backend/.venv/bin/python" -m pytest -q \
  tests/integration/test_maintenance_lifecycle.py \
  tests/integration/test_maintenance_backup_restore.py
```

专项测试覆盖：

- dry-run 不删除，执行必须有明确确认；
- 已引用、保留期内、非系统命名和带在途租约对象不被删除；
- 盘点后新增引用时，删除前复检保留对象；
- 级联删除后遗留对象可被发现和回收；
- 缺失引用只报告；
- 删除失败任务持久化、跨队列重开保留并在退避后可重试；
- transfer 补偿删除失败自动登记独立任务；
- MinIO mock 盘点不离开指定 bucket；
- SQLite backup API、manifest/SHA256SUMS、隔离恢复、现存目录拒绝、附件篡改和缺失附件失败保护。

## 8. 明确限制

- 自动单元/集成测试仍使用临时 SQLite、本地临时存储、Fake 存储和 MinIO mock；与真实生产库、
  真实生产 MinIO、SMTP 或反向代理隔离。另有一次独立 `/var/tmp` 合成环境的真实 PostgreSQL
  16 + MinIO 版本化 bucket 演练，证据见 `disaster-drill.md`，但不能替代生产容量验收。
- `backend/tools/disaster_drill.py` 已实现隔离的一键演练与保护检查；它不是在线生产一致性快照
  产品，正式备份仍需组织批准的 `pg_dump`、版本化 bucket/复制快照、异地存储和审批流程。
- 同一保留期阈值不能代替业务审核。首次生产执行前应先在脱敏副本 dry-run，保存清单并人工
  核对对象数、字节数、缺失引用和备份。
- 本工具依赖对象键的系统生成格式识别所有权；历史自定义键不会被孤立盘点删除，需要单独
  审计和人工迁移方案。
- 清理不处理断点上传 `resumable` 目录、导出临时 ZIP 或其他临时目录；这些继续由各自 TTL/命令
  管理。
- `schedule` 是前台进程，不会自动创建 cron/systemd/容器 sidecar，也不会绕过确认删除要求。

## 9. 真实隔离演练入口（2026-12-14）

```bash
backend/.venv/bin/python backend/tools/disaster_drill.py run \
  --repo "$PWD" \
  --python "$PWD/backend/.venv/bin/python" \
  --minio-binary /var/tmp/fus-minio-bootstrap/minio
```

该命令只接受 `/var/tmp` 下全新的证据目录，显式复制必需源码且排除 `.env*`，所有容器名/标签、
进程、bucket、数据库和动态端口均按 runId 隔离。最终成功证据目录示例：

```text
/var/tmp/fus-disaster-drill.b96b8d028fc3/
```

本次实测为 PostgreSQL 16.16、自定义 dump 28,587 B、6 个对象版本（4 数据版本/2 delete
marker）、恢复表计数一致、零悬空引用、历史与新登录通过、排队导出任务严格无缺件 succeeded、
断点上传临时会话不再被误认领；重启后原附件摘要、新提交下载和新 ZIP 导出均通过。统一预检
会逐项核对 manifest/dump/数据库快照/对象 manifest/blob 实际大小和引用摘要；篡改、缺件、
非空 PG guard 与已存在 bucket 均实际调用恢复入口并拒绝。ZIP 只统计业务附件，恢复态 2 份、
替换后 1 份，控制项 2 个且 missing=0。RPO 观测为冻结后
0 次写入、0 条已确认写入丢失；RTO 为健康 4.35 秒、完整验证 6.087 秒（仅本次同机小型合成数据）。
