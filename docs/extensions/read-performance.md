# 扩展版列表读取性能诊断与优化

本文记录 2026-12-14 当前工作区针对扩展版容量验收中读取 p95 超标的独立诊断、实现、
查询计划和最终复测。修改只涉及读取聚合、异步导出队列的惰性初始化/领取与清理，以及
专项性能回归测试；没有修改 `telemetry.py`、`extension_capacity.py`、验收数据规模、
权限规则、响应字段或前端交互。

## 1. 验收基线与目标

`docs/extensions/acceptance.md` 记录的同一合成场景为 30 班 × 50 人 × 每班 10 个作业，
共 1,500 名学生、300 个作业和 15,000 条提交；20 并发读取 300 秒。基线总 p95 为
1,602.566 ms，四条读取路由中：

| 路由 | 基线 p95 |
|---|---:|
| `GET /classes/summary` | 705.296 ms |
| `GET /assignments/summary` | 714.987 ms |
| `GET /users` | 740.227 ms |
| `GET /export-jobs` | 2,516.204 ms |

目标仍为同一数据集、同一 20 并发和 300 秒实际读取窗口下，列表 p95 ≤ 300 ms；不借助
缩小数据、放宽权限、删除响应字段、跳过断言或缓存旧成绩达成。

## 2. 根因

### 2.1 `/export-jobs` 每个请求重复 DDL、清理写和执行器唤醒

每个 HTTP 请求都会新建短生命周期 `ExportJobService`/`ExportJobStore`。原实现的
`_schema_ready` 是实例字段，因此每次列表请求都会再次执行 `create_all(checkfirst=True)`
的表/索引探测。列表还会无条件调用 `cleanup_expired()`，即使没有过期任务也会执行
`DELETE`（零行删除在 SQLite 仍需写事务）；随后路由无条件调度内联执行器，空队列执行器
又执行一次 `UPDATE ... WHERE id=(candidate)`，同样需要写锁。多个写锁请求与所有 SQLite
读取竞争，直接放大了 `/users`、两类 summary 的排队时间。

### 2.2 两个 summary 的逐行相关子查询

班级摘要原来对每个班执行 4 个相关标量子查询；作业摘要对每个作业执行学生数、提交数
两个相关子查询。在 300 个作业的场景中，这相当于数百次重复的范围计数。优化前的
SQLite 计划包含按外层班级/作业重复查找子查询，成本随列表行数增长。

### 2.3 `/assignments/summary` 的 Python 行物化在混合并发下成为主瓶颈

去除相关子查询后，完整数据集的 SQL 聚合本身约 20–30 ms，但 300 行 SQLAlchemy
结果、数据类、字典和 FastAPI 二次编码仍在持有 GIL 的线程中执行。在 20 路混合读取中，
同一请求的数据库事件约 27 ms，而 Python 侧总墙钟可达约 1.1 s；线程 CPU 约 64 ms。
因此仅改 SQL 仍不能让该路由 p95 达标，必须避免把 300 行再次逐行反序列化和编码。

## 3. 实现

### 3.1 导出任务热路径

文件：`backend/app/services/export_job_service.py`、
`backend/app/api/routes/export_jobs.py`。

- 扩展表的惰性探测按进程内 Engine 缓存；每个进程/Engine 首次真实使用仍执行原 DDL，
  后续请求不再重复检查表和索引，多进程仍各自探测一次并保留建表竞争重试。
- 空队列 `claim_next` 先做覆盖索引只读探测，存在候选时才执行带 `claim_token` 的原子
  compare-and-set；并发领取冲突会重试下一个候选，保留多实例租约恢复语义。
- 列表仅当当前页确实存在已到期成品时才检查并清理；无过期任务时零 `UPDATE`/`DELETE`。
  清理有候选时先移除受 `EXPORT_JOB_DIR` 边界约束的文件，再在单个短事务标记过期并清
  过期 token。
- `GET /export-jobs` 和单任务轮询只有在响应含 queued/retrying/running 且
  `has_claimable()` 为真时唤醒内联执行器；空列表不再启动执行器。创建和重试仍立即调度，
  独立 worker、过期租约恢复、取消、重试、过期和一次性下载权限均保留。
- 过期回收不依赖页面轮询：独立 worker 启动时清理一次，随后由一个固定间隔协调循环执行；
  默认内联模式在第一次调度导出时启动一个进程级、按时间节流的后台清理线程。清理循环
  与 claim/list 热路径解耦，无到期成品和短期凭据时只读探测、不取得 SQLite 写锁。间隔由
  `EXPORT_JOB_CLEANUP_INTERVAL_SECONDS` 控制（默认 300 秒），独立 worker 也可用
  `--cleanup-interval-seconds` 覆盖。

### 3.2 班级与作业 summary

文件：`backend/app/api/overview_queries.py`、`backend/app/api/routes/overview.py`。

- 班级摘要将学生、课程、作业、提交改为预分组子查询后一次外连接；作业摘要将班级学生
  数按班、有效提交数按作业各聚合一次，不再逐行相关计数。
- 作业结果改为列级读取，保留原有权限和字段，仅移除不必要的 ORM 实体实例化。
- SQLite 使用单个受限 `SELECT` 在数据库内生成原有 JSON 文档，避免 300 行再次进入
  Python 逐行物化、FastAPI `jsonable_encoder` 和二次编码；所有值仍是 SQLAlchemy 绑定
  参数，教师范围仍在同一 SQL 中下推。PostgreSQL 或缺少 JSON1 的 SQLite 自动回退到
  原行模式，响应字段、顺序语义和权限不变。
- 未增加任何进程内业务结果缓存，因此不会返回旧成绩或跨用户结果。

优化后 SQLite `EXPLAIN QUERY PLAN` 使用：

- `ix_users_class_role` 按班级读取学生；
- `ix_assignments_course_deadline` 按课程汇总作业；
- `ix_submissions_assignment_student` 按作业汇总提交；
- 小结果集 `MATERIALIZE class_students/course_students/submission_counts`；
- 未再出现逐外层行的相关标量子查询。

## 4. 专项自动回归

新增 `backend/tests/integration/test_read_performance_regression.py`，使用 15,000 条
提交的隔离 SQLite 文件库，覆盖：

- 两个 summary 均只执行固定集合查询，并验证 `EXPLAIN QUERY PLAN` 命中预期索引；
- SQLite JSON 快速路径的字段、总数、计数和 `serverNow` 与既有契约一致；
- 连续空 `/export-jobs` 轮询不写库、不启动内联执行器，扩展表探测不会逐请求重复；
- 空队列 `claim_next` 只读；
- 不调用列表接口时，按时清理循环仍可回收成品和短期下载凭据；
- 并发清理同一过期任务幂等，无到期项的并发/连续清理不执行写语句；
- 20 并发四路由短读回归全部成功且无秒级锁风暴。

不降低原测试断言；专项容量 SLA 仍由 `tools/extension_capacity.py` 的独立进程完整
300 秒场景给出。

本次执行结果：读取专项回归 4/4、导出生命周期与定时清理回归 11/11 通过；完整后端测试
在独立临时副本中 100% 完成，退出码为 0（本机原 `.venv` 未安装可选 `psycopg`，因此该
环境跳过 PostgreSQL 专项 1 项；协调者已在含 PG 的独立复核中运行 364/364）；独立 worker
`--once --concurrency 2` 空队列隔离启动/退出码为 0；前端 `pnpm test` 47/47、
`pnpm typecheck` 和独立 `/tmp` 生产构建通过；部署静态配置测试 6/6 通过。
清理协调修订后的 `small` 隔离冒烟再次得到 24/24 读取成功，总 p95 76.482 ms、RSS 峰值
190.9 MiB；它用于确认空队列读取未因新增定时器产生写锁回归，不替代第 5 节 300 秒结果。

## 5. 最终 300 秒实测

### 5.1 环境与隔离

- Linux、Python 3.14.4、8 vCPU；启动前可用内存约 4,725 MiB、临时盘约 6,447 MiB。
- 独立 `mktemp` 副本，仅复制 `backend/app`、`backend/tools`、`backend/tests` 和
  `pyproject.toml`；不复制 `.env*`。
- 新 SQLite、本地临时存储、假邮件；仅监听 `127.0.0.1`；流程结束后删除临时工作目录，
  未启停现有服务、未读取用户数据、未发送真实邮件。
- 命令：`tools/extension_capacity.py --profile full --confirm-full --package-mib 0`。

### 5.2 规模与持续时间

合成数据为 30 班、1,500 学生、300 作业、15,000 提交。读取配置 20 并发、300 秒；
实际进程总耗时 309.48 秒，读取完成 49,407/49,407 次请求，未触发 50,000 请求上限，
因此结果确实覆盖完整 300 秒读取窗口。

### 5.3 结果

| 指标 | 结果 |
|---|---:|
| 总读取 p50 / p95 / p99 / max | 113.185 / **161.060** / 189.124 / 373.556 ms |
| `/classes/summary` p95 | **136.999 ms** |
| `/assignments/summary` p95 | **157.754 ms** |
| `/users` p95 | **146.255 ms** |
| `/export-jobs` p95 | **178.226 ms** |
| 读取成功 | 49,407 / 49,407 |
| 10 × 20 MiB 上传（共 200 MiB） | 10 / 10 成功，788.013 ms p95 |
| 存储故障注入 | 20 / 20 返回 504；320.418 ms p95；提交增量 0；临时目录 0 |
| RSS 峰值 | 530.6 MiB |
| 工作目录峰值 | 387.7 MiB |
| 事件循环 p95 / p99 / max | 8 / 18 / 73 ms |

总读取 p95 和四个单路由 p95 均低于 300 ms，达到本机合成场景目标。

### 5.4 与 1 GiB 大包场景的独立关系

上述 300 秒读取与 1 GiB 异步导出是两次独立的隔离场景，不合并为一次并发组合报告：

- 本页第 5 节：30 班/1,500 学生/300 作业/15,000 提交，20 并发实际读取 300 秒，
  49,407 次成功，RSS 峰值 530.6 MiB；核心场景使用默认 `EXPORT_MAX_MB=1024`，
  且明确以 `--package-mib 0` 未混入大包。
- [acceptance.md 的完整大包路径](acceptance.md#64-完整大包数据路径本轮实测)：1,024 MiB
  高熵附件加 49 个小附件，`succeeded`、缺件 0，总耗时 39.390 秒，RSS 峰值 194.8 MiB；
  工具为 ZIP/manifest 开销显式使用 `EXPORT_MAX_MB=1124`，不是生产默认值，也未与
  300 秒读取合并宣称。

缩减拓扑中的双后端、共享 PostgreSQL/暂存目录、独立导出进程和 Nginx 联调记录见
[deployment.md#9-协调者已实测的隔离联调](deployment.md#9-协调者已实测的隔离联调)；
该记录同样不是单次容量基准或生产 SLA。

## 6. 限制与后续

- 本结果只适用于上述 SQLite、本地盘、8 vCPU、20 并发和合成数据；不是生产 SLA，也不
  代表真实 PostgreSQL、MinIO、Nginx、容器内存/磁盘配额或真实 SMTP 已通过。
- 本次明确以 `--package-mib 0` 复测原 300 秒读取核心场景，没有把 1 GiB 大包组合写成
  已通过；大包与生产级跨实例 PostgreSQL 仍需独立环境和协调者验收。缩减双实例联调见
  [deployment.md#9-协调者已实测的隔离联调](deployment.md#9-协调者已实测的隔离联调)。
- SQLite JSON1 快速路径在 PostgreSQL 上自动回退行模式。若要在 PostgreSQL 获得同等
  收益，应后续以真实测试库基准评估 `json_agg` 路径，不能据本报告推断。
- 请求级认证仍会复核数据库会话和当前账号状态，这是权限正确性所需；本工作没有用宽松
  认证缓存换取吞吐。
