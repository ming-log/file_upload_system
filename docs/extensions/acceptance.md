# 扩展版权限矩阵、故障注入与容量验收

本文对应 2026-12-14 当前工作区中的扩展版验收工作包。后续有限修订在不改业务表、
权限、接口字段、依赖锁或部署服务的前提下，完成了列表读取查询优化与导出过期回收协调；
容量、RSS、故障和 1 GiB 结果均来自隔离的合成环境，不读取用户数据或生产服务。

## 1. 隔离边界

- 所有自动测试都从独立的 `mktemp` 目录运行，只复制 `backend/app`、`backend/tests` 和 `backend/pyproject.toml`，不复制 `.env*`。
- 测试数据库、存储、上传临时目录、导出目录、邮件和存储服务均由测试显式注入或指向临时位置；不连接现有服务、真实 SMTP、真实 MinIO、生产数据库或用户附件。
- 容量工具额外复制 `backend/tools`，自行创建新的 SQLite、临时盘和仅监听 `127.0.0.1` 的临时 uvicorn 进程。工具在导入应用前把 dotenv 路径指向不存在文件，避免读取开发者 `.env*`。
- 观测实现只在进程内存中聚合计数和采样；不写业务库，不在导入或启动时执行 DDL/迁移。
- 文档和报告只保留合成环境、规模、耗时、字节数、计数和资源值；不保留账号、请求正文、文件名、完整路径、认证头、密码、验证码或连接串。

## 2. 请求与进程观测

### 2.1 请求 ID 与日志

所有 HTTP 响应都返回 `X-Request-ID`。合法入站值必须为 1–128 位 `[A-Za-z0-9._:-]`；缺失或不合规时由服务端生成随机值。请求 ID 同时挂载到 `request.state.request_id`。

请求日志使用 `app.telemetry` logger，单行 JSON 包含：

| 字段 | 含义 |
|---|---|
| `requestId` | 上游传入或服务端生成的请求 ID |
| `method` / `route` | HTTP 方法与**路由模板**，例如 `GET /assignments/{assignment_id}`；未匹配时仅为 `<unmatched>` |
| `status` / `durationMs` | 最终状态码与单调时钟耗时 |
| `errorCode` | 业务错误码；无业务码时为 `HTTP_<status>` |
| `inFlight` | 当前进程在途 HTTP 请求数 |
| `rssMiB` | 最近一次缓存采样的进程 RSS |
| `eventLoopLagMs` | 最近一次事件循环心跳延迟 |

日志不包含查询串、完整 URL、路径参数原值、请求正文、响应正文、`Authorization`、密码、验证码、学生/教师账号、文件名或异常消息。异常日志只记录异常类型。

### 2.2 管理员快照

新增 `GET /internal/observability`，只允许管理员。响应包含：

- 请求总数、在途数、按方法/状态码/错误码计数；
- 有界延迟样本的 p50/p95/p99/max（最多 4096 条，路由标签最多 256 个）；
- 事件循环 0.5 秒心跳延迟的 p50/p95/p99/max（最多 2048 条）；
- RSS、虚拟内存、线程数、打开文件描述符和临时盘总量/余量；
- 最近 25 个路由标签的请求计数。

快照本身不返回业务实体、账号、文件名、存储键、完整路径或环境变量值。该请求在读取快照时仍处于 `inFlight=1` 是预期行为。

### 2.3 配置

无需新增依赖或修改锁文件。可用环境变量：

| 变量 | 默认值 | 说明 |
|---|---:|---|
| `TELEMETRY_ENABLED` | `true` | 关闭时完全不安装请求 ID、日志、采样和管理员快照 |
| `TELEMETRY_LOG_REQUESTS` | `true` | 是否逐请求输出单行 JSON 日志 |
| `TELEMETRY_EXPOSE_ENDPOINT` | `true` | 是否注册管理员快照接口 |
| `TELEMETRY_LOOP_INTERVAL_SECONDS` | `0.5` | 事件循环心跳间隔，最小 0.05 秒 |
| `TELEMETRY_RESOURCE_CACHE_SECONDS` | `5` | RSS/线程/FD/磁盘采样缓存，最小 0.05 秒 |

计数和延迟使用固定上限，不在请求热路径排序或遍历全部历史；资源读取默认每 5 秒最多一次，单请求热路径只追加一个延迟值并输出一条结构化日志。`/internal/observability` 可被部署层限制为只允许管理网访问，但应用自身仍执行管理员鉴权。

## 3. 全路由权限矩阵

`backend/tests/integration/test_extension_matrix.py` 先比较 OpenAPI 的**方法 + 路径模板**集合，再逐项请求当前应用的 59 个操作。新增或删除路由若未更新矩阵，测试会先失败，不能靠遗漏路由“通过”权限检查。

覆盖主体：

| 主体 | 预期 |
|---|---|
| 匿名 | 公共接口可访问；受保护接口均为 401 `UNAUTHENTICATED` |
| 管理员 | 全局业务接口、用户管理和观测快照可访问 |
| 教师甲 / 教师乙 | 各自班级、课程、作业、提交和导出范围；对方对象为 403 |
| 已验证学生甲 / 学生乙 | 本班列表和本人提交；对方作业、提交和文件为 403 |
| 未验证学生 | `/me`、会话和邮箱验证流程可用；业务数据与导出均为 403 |
| 角色变化后的旧令牌 | 全部受保护路由返回 401，不沿用签发时角色 |

矩阵检查覆盖旧数组接口、聚合读取、同步/异步导出、断点续传、单文件下载、邮箱/会话流程、用户/班级/学生/课程/作业 CRUD、观测快照，以及无需 Bearer 的一次性导出下载。

另有对象级回归验证：教师不能读取或修改另一教师班级，不能导出对方课程/作业；学生不能提交到其他班作业、不能读取他人提交文件；管理员列表保持全局，教师和学生列表保持 SQL 范围过滤。

## 4. 存储故障注入

`backend/tests/integration/test_extension_matrix_faults.py` 使用固定上限的存储执行器作为故障替身：

- 20 个不同学生同时提交；
- 每个存储写入阻塞 5 秒，接口存储超时为 100 ms；
- 20 个请求全部在 1 秒断言上限内返回 504 和 `STORAGE_TIMEOUT`；
- 存储工作线程峰值不超过固定上限 4；
- 阻塞结束后线程总数仍不超过 4；
- 请求临时目录为 0、提交记录增量为 0、无迟到对象被登记；
- 进程 RSS 增量断言小于 128 MiB。

该测试只验证失败关闭和回收，不把替身结果写成真实 MinIO、代理超时或容器盘满测试。

## 5. 容量工具

工具：`backend/tools/extension_capacity.py`。它可参数化执行：

- 合成 30 班 × 50 人 × 每班 10 个作业，共 15,000 条提交；
- 20 并发读取 5 分钟（`full` 默认 `read_duration_seconds=300`）；
- 10 路 × 20 MiB 上传；
- 20 路存储阻塞故障注入（5 秒阻塞、100 ms 超时）；
- 可选的 1,024 MiB 合成附件与异步 ZIP 导出；
- 大包默认使用 `complete` 数据路径：目标作业全班每位应交学生都有实际隔离存储对象，要求导出
  `succeeded`、缺件为 0；`--package-mode partial` 保留原先仅一个大包对象、其余 49 份缺件的
  可复现记录；
- 启动前检查可用内存、临时盘、CPU 和预期空间，不足时拒绝运行；
- 全程记录 RSS 峰值、工作目录字节数、延迟分位数、响应字节、临时目录回收、提交计数差和观测快照。

默认 `small` 规模用于日常回归；`full` 必须显式加 `--confirm-full`，不能误触发。所有字段都可用命令行覆盖，完整组合不等于已实测组合，文档不会把未执行参数写成通过。

```bash
# 在独立副本中运行；不要复制 .env*
repo="$PWD"
tmp="$(mktemp -d /tmp/file-upload-capacity.XXXXXX)"
cp -a backend/app backend/tools backend/pyproject.toml "$tmp"/
cd "$tmp"
"$repo/backend/.venv/bin/python" tools/extension_capacity.py --profile small

# 完整核心负载（不含 1 GiB 大包时显式覆盖 package-mib=0）
"$repo/backend/.venv/bin/python" tools/extension_capacity.py \
  --profile full --confirm-full --package-mib 0 \
  --report /tmp/extension-capacity-report.json

# 单独验证 1 GiB 大包流水线时，可缩短读取并按需减少上传
"$repo/backend/.venv/bin/python" tools/extension_capacity.py \
  --profile full --confirm-full \
  --read-requests 1 --read-duration-seconds 0 \
  --uploads 1 --upload-mib 1 --fault-requests 1 \
  --package-mib 1024 --report /tmp/extension-package-report.json

# 仅需复现原先 49 份缺件场景时显式增加：
#   --package-mode partial
```

工具默认删除自己新建的临时工作目录；加 `--keep-work-dir` 可保留供本机排查，但不得把其中原始数据库、附件或日志当作可提交报告。报告只写计数和资源摘要。

大包限额由隔离工具显式设置并在报告 `exportLimits` 中记录：完整数据路径为合成载荷
`package_mib + 100 MiB` 与默认 1,024 MiB 中的较大值。因此 1,024 MiB 载荷实际使用
`EXPORT_MAX_MB=1124`，比默认值多 100 MiB，用于 ZIP64 头、状态表、manifest 和压缩开销；
核心无大包场景实际使用默认 `EXPORT_MAX_MB=1024`。这个覆盖只存在于容量工具，不改变业务代码
或生产默认配置。

## 6. 本轮实际执行

### 6.1 小规模容量与故障

环境为 Linux、Python 3.14.4、8 vCPU，启动前可用内存约 4.6 GiB、临时盘约 6.5 GiB；仅 loopback 隔离实例。规模为 2 班 / 16 学生 / 4 作业 / 32 提交。

| 项目 | 本轮结果 |
|---|---:|
| 总运行时间 | 2.956 s |
| 读取 | 4 并发、24/24 成功；p50 14.957 ms，p95 95.280 ms，p99 121.250 ms |
| 上传 | 2 路 × 1 MiB，2/2 成功；p95 35.376 ms |
| 故障注入 | 6/6 返回 504 `STORAGE_TIMEOUT`；p95 152.517 ms；线程峰值 4；临时目录 0；提交增量 0 |
| RSS | 峰值 187.1 MiB |
| 工作目录峰值 | 3.0 MiB |
| 事件循环延迟 | p95 1.0 ms，p99 18.6 ms，max 23.0 ms |

### 6.2 完整数据量与 5 分钟读取 soak

同一隔离方式，合成 30 班 / 1,500 学生 / 300 作业 / 15,000 提交；20 并发连续读取 300 秒，并执行 10 路 × 20 MiB 上传和 20 路故障注入。该次未包含 1 GiB 大包，不能当作完整组合已通过。

| 项目 | 本轮结果 |
|---|---:|
| 总运行时间 | 309.901 s |
| 读取 | 300 秒、12,721/12,721 成功；p50 362.740 ms，p95 1,602.566 ms，p99 2,192.550 ms |
| 上传 | 10/10 成功，共 200 MiB；p95 826.098 ms |
| 故障注入 | 20/20 返回 504；p95 309.952 ms；线程峰值 4；临时目录 0；提交增量 0 |
| RSS | 峰值 311.1 MiB |
| 工作目录峰值 | 407.7 MiB |
| 事件循环延迟 | p95 5.0 ms，p99 10.0 ms，max 28.0 ms |

优化前按路由 p95 为 `/export-jobs` 2,516.204 ms、`/users` 740.227 ms、
`/classes/summary` 705.296 ms、`/assignments/summary` 714.987 ms，**该基线不满足**
“20 并发列表 p95 ≤ 300 ms”。后续同口径优化复测见
[read-performance.md](read-performance.md)：30 班/1,500 学生/300 作业/15,000 提交、
20 并发实际读取 300 秒，49,407/49,407 成功；总 p95 **161.060 ms**，四个单路由 p95 分别为
`/classes/summary` **136.999 ms**、`/assignments/summary` **157.754 ms**、
`/users` **146.255 ms**、`/export-jobs` **178.226 ms**，RSS 峰值 **530.6 MiB**。
这是独立 SQLite 合成场景结果，不等于生产 PostgreSQL/MinIO SLA。

### 6.3 原缺件场景记录（保留）

为单独验证大包而不重复 5 分钟读取，使用同一 30 班 / 15,000 提交合成库，缩短读取、上传和故障轮次为各 1 次，再注入 1,024 MiB 高熵附件并生成异步 ZIP。该结果证明大包生成、一次性下载和 ZIP 完整性路径可运行，但不是完整组合并发测试。

| 项目 | 本轮结果 |
|---|---:|
| 总运行时间 | 28.082 s |
| 导出输入 | 1,073,741,824 B（1,024 MiB） |
| 导出状态 | `partial`，进度 100%，缺少 49 个刻意未落盘的合成附件 |
| 实际下载 | 1,074,072,376 B；一次性下载成功 |
| ZIP 校验 | 4 个成员，内置 `zipfile.testzip()` 通过 |
| RSS | 峰值 143.6 MiB |
| 工作目录峰值 | 3,081.3 MiB（源对象、ZIP 和校验下载的临时峰值） |
| 事件循环延迟 | p95 1.0 ms，p99 1.0 ms，max 1.0 ms |

该记录适合作为缺件清单与部分成功场景，实跑时工具传入 `EXPORT_MAX_MB=1124`，默认限制为
1,024 MiB，差异为 +100 MiB。内置 `zipfile.testzip()` 只证明压缩流 CRC 可读，不能证明业务
附件已全部实物入包；因此该记录不再作为完整大包数据路径的通过依据。

### 6.4 完整大包数据路径（本轮实测）

按上面的单独大包命令，在独立副本和独立 `/tmp` 工作目录中实测；未与第 8 组 5 分钟读压测
重叠。该路径为 `complete`：目标作业全班 50 名学生均有实际隔离存储对象，其中 1 个为
1,024 MiB 高熵附件，其余 49 个为带独立摘要的小附件。

| 项目 | 本轮结果 |
|---|---:|
| 工具状态 / 总运行时间 | `succeeded` / 39.390 s |
| 导出状态 / 进度 | `succeeded` / 100% |
| 应交、实物入包 | 50 / 50 名，缺件 0 |
| ZIP 与控制文件 | 53 个成员；manifest 自身不列入自身，manifest 条目 52 个并全部校验 |
| 附件字节逐块比对 | 50/50 个附件与隔离存储源对象逐 1 MiB 块完全一致 |
| 附件 SHA-256 | 50/50 与提交元数据和 manifest 一致 |
| 下载 / 完整性 | 1,074,087,771 B；`zipfile.testzip()` 与全 manifest 校验通过 |
| `EXPORT_MAX_MB` | 实际 1124；默认 1024；增加 100 MiB |
| RSS / 工作目录峰值 | 194.8 MiB / 3,081.5 MiB |
| 事件循环延迟 | p95 1.0 ms，p99 1.0 ms，max 22.0 ms |

该数据路径不是只验证 CRC：工具先核对缺失清单为 0、manifest 对全部归档对象无遗漏无重复，
再按 manifest 逐项重算字节数与 SHA-256，并把 50 个业务附件从 ZIP 解压流与源存储对象逐块
比较。结果不能替代目标机器上的 `unzip -t`、真实 MinIO 或浏览器下载验收，但已排除“文件
记录存在、实物未入 ZIP”的误判。

### 6.5 待执行组合

本节记录两次独立隔离场景：第 6.2 节的 300 秒核心读取压测（RSS 峰值 530.6 MiB）与
第 6.4 节的 1 GiB 完整大包路径（RSS 峰值 194.8 MiB）。前者不包含 1 GiB 包；后者为
大包开销使用 `EXPORT_MAX_MB=1124`（默认 1,024 MiB），且缩短读取/上传/故障轮次，两者
不能合并表述为一次完整组合已通过。详细边界与互链见
[read-performance.md#54-与-1-gib-大包场景的独立关系](read-performance.md#54-与-1-gib-大包场景的独立关系)。
缩减环境中的双后端、共享 PostgreSQL/目录和独立 worker 联调另见
[deployment.md#9-协调者已实测的隔离联调](deployment.md#9-协调者已实测的隔离联调)。

- 30 班 / 15,000 提交、5 分钟读取、10×20 MiB 上传和 20 路故障已在同一隔离报告完成；完整
  1,024 MiB 大包在同一隔离环境另行通过上述完整数据路径验证，但两者尚未合并为同一次组合
  报告，若发布口径要求同一次运行，仍需补测。
- 真实 PostgreSQL、真实 MinIO、Nginx/上游 413/504、容器内存/磁盘配额、真实 SMTP 与浏览器移动端验收仍需独立环境和协调者 Playwright MCP 执行。
- 容量结果只对本文记录的合成规模、数据和本机替代服务有效，不构成生产 SLA。

## 7. 自动命令

后端全量测试（独立目录、无 `.env*`、数据库/存储/上传/导出目录全部显式指向临时位置）：

```bash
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
APP_ENV=test \
SMTP_HOST=127.0.0.1 SMTP_PORT=1 SMTP_TLS=none \
HYPOTHESIS_PROFILE=fast \
"$repo/backend/.venv/bin/python" -m pytest -q
```

专项矩阵与故障注入：

```bash
"$repo/backend/.venv/bin/python" -m pytest -q \
  tests/integration/test_extension_matrix.py \
  tests/integration/test_extension_matrix_faults.py
```

前端按用户要求保留现有命令；本工作包未改前端和依赖：

```bash
cd frontend
pnpm test
pnpm typecheck
out="$(mktemp -d /tmp/file-upload-frontend-build.XXXXXX)"
pnpm exec vite build --outDir "$out" --emptyOutDir
```

协调者已独立执行含 PostgreSQL 专项的 **364 项后端全量测试并全部通过**；未安装
`psycopg` 的隔离环境仍应按既有条件跳过该可选模块，不能把环境缺包误报为断言失败。
本轮新增过期回收协调与读取回归在独立临时库中复验通过。前端 Node 测试 47/47 通过、
`pnpm typecheck` 通过，Vite 6.3.5 在独立 `/tmp` 输出目录构建通过；入口 JS gzip 81.56 kB。
浏览器交互没有在本工作包中执行，按项目规则由协调者使用 Playwright MCP 验收。

## 8. 接口、部署与兼容性

- 现有业务接口路径、请求体、响应体和鉴权方式不变；统一增加 `X-Request-ID` 响应头，并在 CORS 中暴露该响应头供同源前端诊断。
- 统一异常处理器保持 FastAPI 原有 HTTP 异常和字段校验错误响应形态；错误码先写入请求 state，再由请求日志和快照聚合。
- `/internal/observability` 是新增管理员接口；生产应从网关限制为管理网并保留应用层管理员鉴权。若不需要外部拉取，可设置 `TELEMETRY_EXPOSE_ENDPOINT=false`，保留日志。
- 观测模块不新增数据库表、不执行 DDL、不依赖 Redis/Prometheus SDK，也不会在应用导入或启动时修改已有业务库。
- 关闭 `TELEMETRY_ENABLED` 可回退到无新增中间件和端点的行为，不改变业务数据。
- 独立导出 worker 启动时执行一次过期清理，常驻模式再由一个固定间隔协调循环回收成品和
  短期凭据；默认内联模式在首次调度导出后启动进程级节流清理。间隔由
  `EXPORT_JOB_CLEANUP_INTERVAL_SECONDS` 控制（默认 300 秒），不把清理写入 claim/list
  热路径；多实例共享状态联调见 [deployment.md](deployment.md#9-协调者已实测的隔离联调)。

## 9. 明确限制与剩余工作

- 优化后 300 秒核心读取已在记录的 SQLite 合成场景达到总 p95 与四路由 p95 ≤ 300 ms，
  但不能据此推断真实 PostgreSQL、MinIO、Nginx 或容器配额下的生产 SLA。
- 未在真实 PostgreSQL、MinIO、Nginx、代理、容器配额或生产硬件上复测；SQLite 本地结果不能直接外推。
- 事件循环延迟是进程内协作采样，不等同于持续 profiler；RSS 是分配器相关的进程值，不代表容器峰值。
- 容量工具的完整大包路径验证生成、实际一次性下载、全 manifest 闭环、逐项 SHA-256、附件与隔离源对象逐块字节一致及内置 ZIP CRC；仍不等于目标机器 `unzip -t`、真实 MinIO 下载、代理链路或浏览器保存验收。
- 300 秒读取与 1 GiB 大包是两次独立场景，尚未合并为一次同进程并发运行；其各自 RSS、
  限额和限制已在 [read-performance.md](read-performance.md) 与本文第 6 节逐项列明。
