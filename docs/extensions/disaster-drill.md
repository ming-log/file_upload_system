# PostgreSQL 16 + MinIO 与 SQLite + LocalDisk 灾备演练记录

本文记录 2026-12-14 在隔离合成环境完成的一次真实恢复演练。它不是流程草案：
教师/学生登录、多附件提交、回执摘要、PostgreSQL 16 `pg_dump`、真实本地 MinIO
版本化 bucket、源服务停止、全新 PostgreSQL 实例和全新 bucket 恢复、应用重启、
附件下载、新提交与 ZIP 导出均由 `backend/tools/disaster_drill.py` 实际执行并通过。

## 1. 本次结论

| 场景 | 结果 | 关键观测 |
| --- | --- | --- |
| 真实 PostgreSQL 16 + MinIO | 通过 | PostgreSQL 16.16；`pg_dump` custom 28,587 B；bucket 版本化 `Enabled` |
| 对象同点副本 | 通过 | 6 个对象版本，其中 4 个数据版本、2 个 delete marker；内容寻址 blob 4 个、286,766 B |
| 源不可用后恢复 | 通过 | 源应用、PostgreSQL、MinIO 均停止，三个端口均确认关闭，源 PG 容器已不存在；源应用副本删除，源数据/对象目录改为不可用路径 |
| 全新目标 | 通过 | 新容器、新端口、新 PostgreSQL 数据目录、新 MinIO 进程、新版本化 bucket |
| 数据库一致性 | 通过 | 恢复前后 `users=2, classes=1, courses=1, assignments=1, submissions=1`，引用完全一致，悬空外键 0 |
| 应用重启 | 通过 | 两次启动均健康；重启后教师/学生重新登录成功 |
| 历史会话 | 通过 | 恢复同一 `AUTH_SECRET_KEY` 和会话表后，冻结前服务端会话可继续访问；另外新登录也成功 |
| 临时任务 | 通过 | 冻结前 `queued` 导出任务恢复后严格为无缺件 `succeeded`（2/2 文件、missing=0）；源断点上传临时会话不被误认领，重新查询为 404 |
| 每份附件 | 通过 | 两份原始附件恢复下载字节数/SHA-256 与回执一致；恢复后新附件下载摘要一致 |
| 重新导出 ZIP | 通过 | 正常恢复态严格为 2 份附件 + 2 个控制项、missing=0；替换后严格为 1 份附件 + 2 个控制项、missing=0；全部 manifest 成员摘要复核 |
| 恢复前统一预检 | 通过 | 落盘总清单、dump、数据库快照、对象 manifest、blob 实际字节数、最新对象和数据库引用摘要全部在目标写入前核对 |
| 失败关闭 | 通过 | 篡改/缺件对象和损坏 dump 均实际调用真实恢复入口并被拒绝且目标未创建；非空 PG guard 与已存在 bucket 也实际调用恢复入口，原 sentinel 不变 |
| SQLite + LocalDisk CLI | 通过 | 现有 `python -m app.maintenance backup create/verify/restore` 全链路通过；损坏/缺件/已存在目标均拒绝 |

最终证据目录：

```text
/var/tmp/fus-disaster-drill.b96b8d028fc3/
```

核心文件：

```text
drill-report.json                 # 脱敏结构化总报告
SHA256SUMS                       # 证据文件摘要清单
events.jsonl                     # 时间顺序事件
logs/                            # CLI、pg_dump、应用和对象存储日志
pg-backup/manifest.json          # 数据库/对象同点总清单
pg-backup/database.dump          # PostgreSQL custom dump
pg-backup/database-snapshot.json # 表计数与提交引用
pg-backup/object-manifest.json   # 每个 MinIO 版本的 key/versionId/bytes/SHA-256
pg-backup/objects/blobs/         # 按 SHA-256 内容寻址的异地对象副本
recovery-object-manifest.json    # 恢复后的新版本 ID 与摘要核对
recovered-export-*.zip           # 恢复后导出的 ZIP
```

本次最终报告 SHA-256 为
`d072470305d8dfd3a70b552ff17955670e49a44baae5681db077fc9c99852aca`；
`pg-backup/manifest.json` 为
`58dc0f6849e79b8b27100a97468a013db6aab05aa6ef4e66aa793f0d3162393b`。

数据库中只有随机合成账号、随机口令的 Argon2id 哈希和合成附件；报告/日志不保存明文
口令、验证码、Bearer 令牌、连接串或对象存储凭据。

## 2. 环境与隔离

- 源码基线：`3389ef23e1b792f46dd28de7c1371e2894cf6211`。
- Python：3.14.4；使用 `backend/.venv`，PostgreSQL 驱动从 `/tmp/fus-psycopg.wTSESl` 只读加入。
- PostgreSQL：缓存镜像 `postgres:16-alpine`，镜像 ID
  `sha256:38fc304aa5b136f221507ef048367b45c83eb46f171b72bb944de128966a79d6`，实际版本 16.16。
- MinIO：从官方 Go module `github.com/minio/minio@RELEASE.2025-10-15T17-29-55Z`
  构建的本地二进制；SHA-256
  `c387f32bc5e278e0f787b0ebfc057cc9b34e30a4f098f1e1756643850e1739dd`。
- Docker server：29.1.3。
- 所有应用、PostgreSQL、MinIO 端口只绑定 `127.0.0.1` 动态端口。
- 源、备份和恢复均为**同机独立副本**：独立 `/var/tmp` 源码副本、独立容器/进程、独立数据目录和端口；不是跨主机故障域演练。
- 所有容器名、标签、bucket、数据目录均带本次随机 runId；未使用现有 Compose 项目、卷、容器、端口 5173/8000 或业务数据。
- 代码上下文只将 `backend/app` 与 `backend/pyproject.toml` 显式复制到 `/var/tmp`；没有复制任何
  `.env*`，工具最后还会断言副本中不存在 `.env*`。

## 3. RPO / RTO 口径与真实观测

**RPO 口径**：从冻结完成到最后一次已确认业务写入之间允许丢失的记录数。计划内演练要求冻结后
不再接受写入，并比较 dump 前后 PostgreSQL WAL/LSN。

**RTO 口径**：

- `healthReadySeconds`：从确认源不可用，到恢复应用 `/health` 成功；
- `fullValidationSeconds`：从确认源不可用，到登录、引用、附件、排队任务和导出检查全部完成；
- `restoreOnlySeconds`：从开始恢复到 PostgreSQL 与对象版本均恢复完成。

本次真实观测：

| 指标 | 观测值 |
| --- | ---: |
| 冻结后接受的业务写入 | 0 |
| 观测丢失已确认写入 | 0 |
| 冻结完成到备份 manifest 完成 | 0.204 秒 |
| dump 前后 WAL LSN 是否相同 | 是（`0/19C1900`） |
| 仅数据恢复耗时 | 3.471 秒 |
| 恢复应用健康耗时 | 4.35 秒 |
| 完整业务验证耗时 | 6.087 秒 |

这些数字只代表本机隔离的小型合成数据；生产 RTO 必须另计镜像拉取、大库恢复、对象扇出、
DNS/证书/负载均衡切换和人工审批时间。

## 4. 实测步骤

1. 显式复制应用源码，合成教师、学生、班级、课程、作业；为 MinIO 创建并启用版本化 bucket。
2. 所有业务动作走真实 HTTP API：教师登录、学生验证码登录、提交两份 PDF、校验回执中的
   文件名/字节数/SHA-256、下载两份附件复核。
3. 创建一条 `queued` 导出任务，并创建一条断点上传临时会话，用于恢复后的任务行为检查。
4. 记录冻结开始，停止源应用；再次请求写接口被拒绝，确认没有冻结后写入。
5. 在源写作已停止的同一点：
   - 读取 `pg_current_wal_lsn()`、`txid_current_snapshot()`；
   - `pg_dump --format=custom --no-owner --no-acl`；
   - 枚举 MinIO `versions`，逐个版本读取、计算 SHA-256，并保存到内容寻址 blob；
   - 记录 bucket 版本化状态、每个 `key/versionId/isLatest/deleteMarker/bytes/SHA-256`；
   - 核对数据库中全部 `storageId` 都能在最新非删除对象版本中找到。
6. 停止源 PostgreSQL 和 MinIO，并实际断言源应用/PG/MinIO 端口关闭、源 PG 容器不存在；
   把源 PG/MinIO 数据目录改名为隔离的 `.quarantined` 路径，删除源应用副本。恢复只读取备份
   清单与 `pg-backup`，不读取源目录。
7. 新建 PostgreSQL 容器、新数据目录、新 MinIO 进程和全新版本化 bucket。
8. 两个真实恢复入口都在写入前调用同一预检：校验总 manifest、dump 大小/摘要、数据库快照
   大小/摘要、对象 manifest 大小/摘要、每个 blob 实际字节数/摘要，以及数据库引用对应最新
   对象的字节数/SHA-256。损坏和缺件副本也实际调用这些入口，断言目标未被创建。
9. 非空 PG guard 库和已存在 bucket 也分别实际调用恢复入口，断言明确拒绝且 sentinel 内容不变。
10. `pg_restore --list` 后以 `--exit-on-error` 恢复；按源版本顺序重建对象。恢复后逐 key 核对
    版本内容顺序、最新数据/删除标记状态和 delete marker 数量；时间并列时直接失败，不使用
    versionId 猜测顺序。
11. 由第二个独立应用副本连接新库/新 bucket 启动，验证表计数、提交引用、零悬空引用、
    历史会话、重新登录、排队任务严格 `succeeded`/missing=0 和临时会话不被误判。
12. 重启恢复应用，再次执行教师/学生登录、原附件下载和原数据 ZIP 导出。
13. 生成新附件提交，校验回执与下载摘要，再导出 ZIP。附件数只统计业务附件，状态 CSV 和
    缺失清单作为控制项单独计数；正常态必须是 2 份附件、替换后必须是 1 份，missing 必须为 0。
14. 独立运行默认 SQLite + LocalDisk 场景，使用现有 maintenance CLI 做 create/verify/restore。

## 5. 恢复顺序

推荐恢复顺序必须固定为：

1. 先确认源已停止写入并完成冻结；
2. 先验证 `pg_dump` 摘要、对象 manifest、全部 blob 摘要和引用集合；
3. 再创建空 PostgreSQL 目标库/实例与全新版本化 bucket；
4. 先恢复数据库结构/数据，再重建对象版本；
5. 校验恢复后数据库计数、引用、对象摘要和版本状态；
6. 启动隔离应用副本；
7. 通过教师/学生登录、下载、新提交和导出完成验收；
8. 最后才制定流量切换或 DNS/负载均衡切换。

不要跳过对象哈希校验，不要直接用旧 bucket 覆盖新 bucket，也不要在未完成应用验收前切换用户流量。

## 6. 失败关闭与目标保护

本次实际触发并通过：

- 对象 blob 增加字节：实际调用对象恢复入口，统一预检拒绝，目标 bucket 未创建；
- 对象 blob 缺失：实际调用对象恢复入口，统一预检拒绝，目标 bucket 未创建；
- `pg_dump` 增加字节：实际调用数据库恢复入口，统一预检拒绝，空 guard 库仍为 0 张用户表；
- 非空 PostgreSQL guard 库：实际调用数据库恢复入口，明确拒绝，原 sentinel 仍为 `keep`；
- 已存在 MinIO guard bucket：实际调用对象恢复入口，明确拒绝，原 sentinel 对象仍为 `keep`；
- SQLite 附件篡改/缺件：CLI 退出非零，恢复目标不存在；
- SQLite 已存在目标目录：拒绝，原 `sentinel.txt` 保持不变。

## 7. SQLite + LocalDisk 现有 CLI

同一最终 run 中，默认路径另跑：

```bash
cd backend
./.venv/bin/python -m app.maintenance backup create \
  --database /var/tmp/.../business.db \
  --storage-backend local \
  --storage-dir /var/tmp/.../storage \
  --output /var/tmp/.../backup \
  --confirm-quiesced

./.venv/bin/python -m app.maintenance backup verify \
  --backup /var/tmp/.../backup

./.venv/bin/python -m app.maintenance backup restore \
  --backup /var/tmp/.../backup \
  --target /var/tmp/.../restored \
  --confirm-isolated-restore
```

实测备份 `database.sqlite3` 94,208 B，SHA-256
`8e55f8d0098e5055cc4ebd54da7012da59ff3bd5e0c353d60b65666ad3e565de`；`integrity=ok`、
外键违规 0、2 个附件、2 个唯一引用。恢复后附件下载与恢复后新提交/导出 ZIP 均通过。

## 8. 可重复执行

准备 PostgreSQL 16 镜像和受控来源的 MinIO 二进制。复跑命令只接收已经校验过的
`--minio-binary`，不包含关闭 sumdb 的构建步骤，也不把该设置作为推荐配置。本次环境曾因
官方旧式下载直链返回 410、线上 sumdb 网络超时，本次构建因此未完成线上校验；这只是
本次证据链中的已知限制。生产应使用制品库中固定版本、组织签名并校验摘要的 MinIO 二进制。

执行完整演练：

```bash
cd /path/to/file_upload_system
backend/.venv/bin/python backend/tools/disaster_drill.py run \
  --repo "$PWD" \
  --python "$PWD/backend/.venv/bin/python" \
  --minio-binary /var/tmp/fus-minio-bootstrap/minio
```

工具每次创建一个新的 `/var/tmp/fus-disaster-drill.<runId>`；也可显式传不存在的
`--evidence-dir`。默认成功/失败后都只清理本 runId 的容器和进程，保留证据目录；源与目标数据
目录均为本工具新创建。

离线安全测试与真实 PostgreSQL 迁移回归：

```bash
cd backend
.venv/bin/pytest -q \
  tests/integration/test_disaster_drill_tool.py \
  tests/integration/test_maintenance_backup_restore.py \
  tests/integration/test_maintenance_lifecycle.py \
  tests/integration/test_storage_minio.py
```

补充部署验证证据：

```text
/var/tmp/fus-deployment-verify.20261214T114220Z.2571332/
```

其中 PostgreSQL 16.16 独立实例上的迁移/约束测试 `4 passed`，维护、真实演练工具和
MinIO 适配器测试 `25 passed`；日志、环境、返回码和 SHA256SUMS 均在该目录。测试容器使用
唯一名称/标签与 `127.0.0.1` 动态端口，结束后只删除该自建容器。

## 9. 回退

- 源 PG/MinIO 数据目录在 failure 阶段仅改名隔离，没有删除；在切换审批前保留，便于回退。
- 备份中的 `database.dump`、对象 manifest、内容寻址 blob 和 SHA256SUMS 是只读复核依据。
- 恢复失败时只清理带本次 runId 标签的容器和本工具启动的进程；不复用或清理现有资源。
- 若恢复验收不通过，停止隔离恢复应用，不切换流量，保留源库/源 bucket 和恢复现场。
- 回退前必须再次冻结恢复环境，单独导出切换后产生的 PostgreSQL 新写入，并复制/记录新对象版本；
  先保护这些新增数据，再切回仍可用的旧服务和旧存储。禁止直接用旧备份覆盖旧库、旧 bucket 或
  恢复环境。

## 10. 明确限制

- 数据是随机合成的小型样本，且源、备份、恢复均为同一主机上的独立副本，不证明跨主机/跨可用区
  故障域、生产容量、超大对象、长事务或并发峰值性能。
- 冻结方式是优雅停止源应用，不是断电/磁盘损坏/半写入破坏演练。
- 新 MinIO 版本 ID 是恢复时重新生成的，不能与源 versionId 相同；验收依据是每个 key 的版本
  内容时间顺序、最新数据/删除标记状态、delete marker 数量及当前引用对象摘要；时间并列直接
  失败，不使用 versionId 猜测。报告保留源/目标 versionId 映射仅供审计。
- 源历史会话可继续使用的前提是恢复到同一 `AUTH_SECRET_KEY` 和同一会话表；如果灾备策略要求
  强制重新登录，应在恢复后显式撤销全部历史会话。
- 断点上传临时元数据属于临时状态，不纳入数据库/对象同点备份；本次验证其不会被新环境误认领。
- 生产切换还需验证 DNS、TLS、反向代理、备份加密、异地传输、权限审批、监控告警和容量。
