# 作业自动归档后台核心（A 交付）

本文是后台归档 worker、持久化模型和部署开关的接口说明。路由、前端和 ZIP 打包分别
由 B/C 负责；A 只通过下述稳定契约调用它们，不在后台任务中执行浏览器自动化。

## 1. 持久化与状态

`assignment_archives` 每条作业最多一行（`assignment_id` 唯一）。核心字段：

| 字段 | 语义 |
| --- | --- |
| `status` | `queued / running / ready / failed / deleting / deleted` |
| `progress` | 打包进度 0–100；清理进度另看 `cleanup_done/cleanup_total` |
| `archived_at` | 正式 ZIP 发布成功时间 T；**非空才代表已发布** |
| `teacher_expires_at` | 严格等于 `archived_at + 168h` |
| `storage_id` / `sha256` / `archive_size` | 正式 ZIP 对象及整包摘要 |
| `original_size` / `file_count` | 快照附件总字节数和附件数 |
| `snapshot_json` | 可比较、可审计的稳定 JSON 快照 |
| `cleanup_status` | `pending / running / completed / failed`，管理页另显示 `cleanup_done` |
| `deleted_at` / `deleted_by` | 管理员彻底删除后的墓碑审计 |

管理员彻底删除后，只要作业仍然存在，就保留同一行并设为 `status=deleted`，不物理
删除快照或审计字段；该行继续占用作业唯一键，因此截止扫描不会重新归档。若教师随后
普通删除该作业，这条墓碑记录会随作业一起清理，否则作业外键将永远阻止删除。失败
构建的 `archived_at` 为空，管理员删除失败归档时只删候选对象，**绝不删除原件**。

扩展明细：

* `archive_cleanup_items`：每个原始 `storageId` 一条安全清理任务，记录期望大小、
  SHA-256、状态、尝试次数、共享引用/缺失/租约跳过原因。
* `archive_download_tokens`：`token_hash` 主键、归档/用户/会话、过期与核销时间。
  为实现“彻底删除等待在途下载”，B 在开始流式响应时写 `started_at` 与
  `lease_expires_at`，响应结束后写 `completed_at`；未使用的链接可由 A 在进入删除时
  直接失效。
* `assignment_archive_state`：单行状态表。首次真正启用扫描时持久化
  `first_enabled_at`；只自动归档 `deadline >= first_enabled_at` 且已截止的作业。
  该表同时保存全局单打包租约，保证多实例同时只执行一个小编码任务。

所有时间均为北京时间 naive `datetime`，与 `app.core.clock.now_cn_naive()` 一致。

## 2. B/C 接口契约

### C：`app/services/archive_package.py`

```python
capture_snapshot(repository, assignment_id) -> dict
build_verified_archive(storage, snapshot, attempt_id, progress) -> dict
verify_stored_archive(storage, storage_id, sha256) -> bool
```

* 快照顶层必须有平铺 `files` 列表；每项至少含 `storageId`、`size`、`name`。
  推荐同时含 64 位小写 `sha256`。若快照没有声明摘要，A 会使用严格构建并回读校验后的
  `manifest.files[].sha256` 作为原件身份基线；两者都缺失时只标记
  `skipped/source-sha256-unavailable`，不会删除原件。
* `build_verified_archive` 返回 `storage_id, filename, sha256, archive_size,
  original_size, file_count, manifest`；`progress` 为单参数百分比回调，A 会据此续租。
* 对象键必须按 `attempt_id` 隔离且不可覆盖；成功结果必须已回读校验。失败/异常绝不
  向 A 返回可删除原件的授权。
* A 发布前会在作业写锁内重新调用 `capture_snapshot`，并进行稳定 JSON 全量比较。

### B：API 与上传路径

* 上传、断点完成、重交、截止/延期修改应在同一个短事务中调用
  `app.services.assignment_lock.assignment_write_lock(repository, assignment_id)`。
  该 helper 在 PostgreSQL 使用 `SELECT ... FOR UPDATE`，SQLite 使用
  `BEGIN IMMEDIATE`。同一把锁由 A 的首次快照和发布前复核使用。
* 管理重试契约：失败构建只需把 `status` 从 `failed` 改为 `queued`；清理失败只需把
  `cleanup_status` 从 `failed` 改为 `pending`，并把 `cleanup_next_attempt_at` 置空/到期。
  A 会重置该归档的失败明细并重新执行所有安全校验。
* 管理彻底删除只设置 `status=deleting`、`deleted_by`、`deletion_next_attempt_at`；
  不得直接删存储对象。A 完成后再写 `status=deleted`、`deleted_at` 与审计汇总。
* 所有下载入口先检查 `archived_at IS NOT NULL`、`status=ready`。每次签发和兑换都应
  重新检查 `Course.teacher_id`、当前教师归属、管理员角色和
  `now < teacher_expires_at`。B 的流式响应必须维护 token 的下载租约。
* 正式归档后旧单附件入口应关闭；学生永远不能下载整班 ZIP。

## 3. 后台流程

1. 每轮扫描首次启用时间之后、已截止且没有归档行的作业，入 `queued`。截止延长发生在
   打包前时删除未开始的队列行。
2. 数据库状态表先取得全局打包租约，再由 `UPDATE ... WHERE` 原子领取一个
   `queued` 或租约超时的 `running` 行。心跳线程持续续租；崩溃后新进程可回收。
3. 作业写锁内捕获并持久化快照；释放事务后流式打包。发布前再次取同一作业锁、重捕
   快照、比较稳定摘要，并检查截止时间。成功后同一短事务写正式对象、T、T+168h、
   附件清理明细和 `ready`。
4. 清理开关开启后，逐项核对：正式 ZIP 回读有效、原件大小/摘要未变、没有其他作业
   引用、维护读写租约未知或有效时不删。共享对象标 `skipped/shared-reference`。
5. `archived_at + 144h <= now < teacher_expires_at` 且未发送时，向当前教师发一次提醒；
   失败按 `retry_base_seconds` 指数退避，达到上限后通知管理员。记录尝试次数、下次时间
   与错误，重启后继续。
6. `status=deleting` 由 A 领取。先等待已开始的下载流租约结束；ready 归档再次校验
   正式 ZIP 后才逐项删除专属原件，最后删候选/正式 ZIP，写 `deleted` 墓碑。
   管理员确认删除时，内联 worker 会立即被唤醒，不再额外等待一个完整轮询周期；
   独立 worker 或多实例部署仍由数据库轮询兜底。

## 4. 开关与运行

全部开关默认关闭，适合先迁移、后灰度：

```dotenv
ASSIGNMENT_ARCHIVE_ENABLED=false
ASSIGNMENT_ARCHIVE_CLEANUP_ENABLED=false
ASSIGNMENT_ARCHIVE_REMINDER_ENABLED=false
ASSIGNMENT_ARCHIVE_POLL_SECONDS=30
ASSIGNMENT_ARCHIVE_LEASE_SECONDS=300
ASSIGNMENT_ARCHIVE_CLEANUP_LEASE_SECONDS=300
ASSIGNMENT_ARCHIVE_REMINDER_LEASE_SECONDS=120
ASSIGNMENT_ARCHIVE_DELETION_LEASE_SECONDS=300
ASSIGNMENT_ARCHIVE_CLEANUP_BATCH_SIZE=50
ASSIGNMENT_ARCHIVE_REMINDER_MAX_ATTEMPTS=3
ASSIGNMENT_ARCHIVE_RETRY_BASE_SECONDS=300
ARCHIVE_TEMP_DIR=/tmp/homework-upload/archive
ARCHIVE_MAX_BYTES=17179869184
ARCHIVE_CAPACITY_RESERVE_BYTES=536870912
ARCHIVE_DOWNLOAD_TOKEN_SECONDS=120
ARCHIVE_DOWNLOAD_LEASE_SECONDS=86400
ARCHIVE_STORAGE_FORMAT=tar.zst
ARCHIVE_ZSTD_LEVEL=10
ARCHIVE_DOWNLOAD_ZIP_LEVEL=1
```

默认以 `tar.zst`（Zstandard 固实压缩 + 长距离匹配）存入正式存储，以大幅压缩全班相似代码与文档模板；下载接口自动检测对象格式，对 `.tar.zst` 零落盘实时流式转码为标准 `.zip` 返回给教师/管理员，对历史 `.zip` 对象保持原样直出。

任意开关开启后，FastAPI lifespan 会启动一个进程内 daemon 调度线程；多实例仍受数据库
全局打包租约和单行领取租约保护。也可在前端之外独立运行：

```bash
cd backend
./.venv/bin/python -m app.archive_worker --once
./.venv/bin/python -m app.archive_worker --poll-seconds 30
```

独立 worker 与 Web 必须使用同一 `DATABASE_URL`、`STORAGE_*`、SMTP、维护状态目录和
同一 `AUTH_SECRET_KEY`。`python -m app.archive_worker` 只读取环境变量，不读取 `.env`
之外的隐式数据库；部署时先显式执行：

```bash
cd backend
./.venv/bin/python -m app.migrate_database upgrade --database-url "$DATABASE_URL"
```

迁移只做加法并幂等。已有数据库启动绝不自动 DDL。

## 5. 灰度与验收

1. 先在隔离数据库执行迁移和单测；确认 `assignment_archives`、清理明细、下载 token、
   首次启用状态表及索引存在。
2. 只打开 `ASSIGNMENT_ARCHIVE_ENABLED=true`，`CLEANUP_ENABLED=false`。观察打包成功率、
   T/T+168h、快照变化失败、容量与回读校验。历史已截止作业不会自动入队。
3. 使用模拟存储与模拟邮件打开清理，核对共享引用、失败校验、活动维护租约与重试。
4. 对指定灰度环境打开 `ASSIGNMENT_ARCHIVE_CLEANUP_ENABLED=true`；再打开提醒。发生
   异常先关闭清理和新任务，保留已发布 ZIP 与下载通道。
5. 验收命令：

```bash
cd backend
./.venv/bin/pytest -q \
  tests/database/test_assignment_archive_migration.py \
  tests/integration/test_archive_worker.py
```

## 6. 风险与上线前人工确认

* A 会优先使用快照声明摘要，缺失时使用 C 正式 manifest 中的实际 SHA-256。只有快照
  与 manifest 都无法提供摘要时才安全保留原件并标记跳过。
* B 若未使用作业写锁，第一次快照与发布前复核仍会检测大多数变化，但无法消除上传
  事务与发布提交之间的竞态。
* B 若未维护下载 token 的 `lease_expires_at/completed_at`，A 会按 token 自身过期时间
  保守等待；删除耗时可能延长。
* A 依赖现有 `MaintenanceQueue` 的读写租约；状态库不可达时清理会退回重试，不删除。
* 正式归档对象必须由 C 纳入维护盘点排除和备份范围；本地盘与原件同盘无法抵御磁盘
  故障，生产建议独立对象存储/备份。
* 不接触真实数据库、MinIO、SMTP 或生产服务即可完成自动回归；真实容量、MinIO 回读、
  SMTP 投递、共享卷锁与灾难恢复仍必须在隔离部署环境验收。
