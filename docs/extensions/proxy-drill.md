# 生产代理容量、HTTPS 与 1 GiB 导出边界实测

本文记录 2026-12-14 在工作区扩展版上完成的独立代理演练。目标是补齐此前容量验收中尚未覆盖的
真实 Uvicorn 进程、真实 `frontend/nginx.conf`、HTTPS 入口、600 MiB 请求边界和 1 GiB 异步导出
文件流。结论只适用于本文所述的合成 SQLite/local-disk 隔离环境，不等同于生产 PostgreSQL、
MinIO、Docker 资源配额或真实广域网 SLA。

## 1. 隔离与实现边界

- 源码只显式复制 `backend/app`、`backend/tools`、`backend/pyproject.toml` 和
  `frontend/nginx.conf` 到独立 `/var/tmp` 临时目录；未复制 `.env*`、数据库、上传目录、对象存储、
  证书、日志或任何真实运行数据。
- Uvicorn 使用独立子进程，只通过临时 Unix Domain Socket 向 Nginx 提供应用，不开放后端 TCP
  端口。Nginx 容器唯一发布端口是 Docker 动态分配、绑定 `127.0.0.1` 的 HTTPS 端口；容器内部
  未发布 HTTP 80。
- 使用已缓存的 `nginx:1.27-alpine`，实测版本 `nginx/1.27.5`，镜像 ID
  `sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10`。
- 真实配置源文件 SHA-256 为
  `46cd7fe7d4d6d34abd8d20b56fec3a964b04b71a2e2ab331354c9f422d234c5f`。临时副本中只把
  `server backend:8000;` 替换为测试 Unix Socket upstream，替换次数断言为 1；其余代理设置保持
  不变。渲染后文件 SHA-256 为
  `99194d44686c482a7b0421f7b509aacdbb31eec20074f47b28670ef2f31881c6`。
- TLS 使用本次运行生成、只供演练客户端信任的临时 CA 和服务端证书，SAN 覆盖
  `localhost`/`127.0.0.1`。Python `httpx` 显式使用该 CA 校验证书；未安装或修改主机信任库。
  CA 指纹为 `AD:DD:CF:A3:4E:F4:23:75:5D:DA:5C:01:67:60:3F:3C:4D:53:07:6B:EB:9E:B1:97:CD:4C:7C:01:EB:8D:68:C0`。
- 为保持真实 Nginx 服务文件“只替换 upstream”，HTTPS 终止放在同容器内的独立临时 TLS
  server 中，再代理到真实配置的 HTTP server。该 TLS 层设置
  `client_max_body_size 0` 和关闭请求/响应缓冲，确保 413 边界仍由真实配置的
  `client_max_body_size 600m` 决定。
- 合成数据、随机密码和内网令牌只存在临时进程/目录中；报告不含账号、密码、Bearer、
  Cookie、请求正文、存储键、私钥、连接串或完整工作目录。
- 只创建并清理本次唯一命名的容器、Unix Socket、SQLite、LocalDisk 和临时目录；未操作现有
  容器、标签、卷、服务或开发端口 5173/8000，未访问真实邮件服务。

## 2. 实测矩阵

| 场景 | 发送量 | 预期 | 实测 |
|---|---:|---|---|
| 单件合法上限 | 10 并发 × 20 MiB，共 200 MiB | 全部 200 | 10/10 成功；回执 SHA-256 与下载 SHA-256 全部一致 |
| 应用单件超限 | 20 MiB + 1 B | JSON 413 `FILE_TOO_LARGE` | 413 JSON；提交和存储计数不变；暂存目录 0 |
| Nginx 600 MiB 下侧 | 文件 629,080,064 B；multipart `Content-Length` 629,080,499 B | 代理与应用均接受 | 200；下载 629,080,064 B，回执/下载 SHA-256 同为 `dc32f2e7f82b363636b816aa95e5e37bd91d221a2142307a1224fbebf90b4840` |
| Nginx 600 MiB 上侧 | 文件 629,145,600 B；multipart `Content-Length` 629,146,036 B | Nginx 本地 413，不进入应用 | 413 HTML；无应用 JSON；提交/存储计数不变；请求和 Nginx client/proxy 暂存文件均为 0 |
| 异步导出 | 1 GiB 高熵附件，经 TLS/Nginx 创建、轮询和下载 | succeeded、缺件 0、manifest/CRC 正确 | 全部通过，详见第 4 节 |

600 MiB 边界按 Nginx 请求体计算，不是单件文件大小。下侧 multipart 比 629,145,600 B 小
65,101 B；上侧仅比边界大 436 B。上侧响应为 `text/html; charset=utf-8`，无 `X-Request-ID`；
下侧响应为应用 JSON，带 `X-Request-ID`，两者均返回 `Server: nginx/1.27.5`。

### 2.1 10 × 20 MiB 并发上传和下载

- 请求并发：10；每件精确 20,971,520 B；总上传 209,715,200 B。
- 上传延迟：p50 738.928 ms，p95 742.431 ms，p99 742.599 ms，max 742.641 ms。
- 10/10 成功，回执 `totalSize` 均为 20 MiB，回执 SHA-256 与发送流一致。
- 随后逐件经 HTTPS/Nginx 下载，10/10 的字节数、`Content-Length` 和 SHA-256 均与回执一致；
  下载共 209,715,200 B，p50 107.416 ms，p95 116.231 ms，p50 吞吐 186.212 MiB/s。

### 2.2 应用超限的失败关闭

20 MiB + 1 B 请求实际 multipart `Content-Length` 为 20,971,957 B，小于 600 MiB，因此完整经过
Nginx 并进入应用。应用按实际读取字节数返回 413 `FILE_TOO_LARGE`。前后数据：

- 提交数 10 → 10；
- store 普通文件数 10 → 10；
- 请求暂存目录 0；
- Nginx `client_temp`/`proxy_temp` 文件数 0。

### 2.3 Nginx 600 MiB 两侧的失败关闭

下侧合法提交建立后，再发送 629,146,036 B multipart 请求。上侧由 Nginx 在进入应用前返回
413，未产生新的提交或存储对象：

- 提交数 1 → 1；
- store 普通文件数 11 → 11；
- 请求暂存目录 0；
- Nginx `client_temp`/`proxy_temp` 文件数 0；
- 代理结构化日志中总 413 为 2 个，但 upstream 413 仅 1 个，证明另一个 413 由真实 Nginx
  自身产生。

## 3. 1 GiB 异步导出、manifest 与 CRC

目标作业预置 1 个真实的 LocalDisk 合成附件，输入 1,073,741,824 B，源对象 SHA-256 为
`c91c7eff942f18102a0f086780cafc1584851d0a4d2d41389479c8bd71aacf78`。通过 HTTPS/Nginx
创建异步任务后轮询，任务状态为 `succeeded`，进度 100%，`filesTotal/filesDone=1/1`，
`missingCount=0`。

一次性下载凭据经真实 `/api` 代理获取，ZIP 流式下载结果：

| 项目 | 结果 |
|---|---:|
| 下载字节 / `Content-Length` | 1,074,070,865 / 1,074,070,865 B |
| ZIP SHA-256 | `f76c8e5775e1a95a181767c811e0dc5b522473e745a7bf18c604c10e817c7638` |
| 下载耗时 / 吞吐 | 23.009 s / 44.519 MiB/s |
| ZIP 完整性 | `zipfile.testzip()` 通过（CRC 正确） |
| ZIP 成员 / manifest 条目 | 4 / 3 |
| manifest 覆盖 | 所有非 manifest 成员无遗漏、无重复；每项字节数和 SHA-256 复算一致 |
| 附件 | 1 项，1,073,741,824 B；manifest SHA-256 与源对象一致 |
| 一次性凭据复用 | 第二次请求返回 410 |

隔离工具为 1 GiB 载荷设置 `EXPORT_MAX_MB=1124`，即比默认 1,024 MiB 多 100 MiB，用于
ZIP64、状态表、缺失清单和压缩开销。这是演练显式覆盖值，不是生产默认配置，也未验证默认
1,024 MiB 能否容纳该 1 GiB 载荷。完整 ZIP 在验证后立即删除，临时工作目录由工具清理。

## 4. 响应、日志、资源与限制

Nginx 和 TLS 层分别使用脱敏 JSON access log。本次共记录 146 个请求：

- 总状态：200 × 143、413 × 2、410 × 1；
- upstream 状态：200 × 143、413 × 1、410 × 1；
- 总响应字节：1,912,936,133 B；
- TLS 层 p95 729.5 ms、p99 2,404.75 ms、max 22,724 ms；真实 `api` 层 p95 728.5 ms、
  p99 2,397.6 ms、max 22,687 ms。统计包含上传、600 MiB 下载、1 GiB 导出和巡检请求，不能
  作为纯 API 延迟 SLA。

资源与超时：

| 项目 | 本轮值/配置 |
|---|---:|
| 启动前可用内存 | 6,434.7 MiB |
| 启动前 `/var/tmp` 可用空间 | 665,754.6 MiB |
| 全程最低系统可用内存 | 5,107.8 MiB |
| 全程最低可用磁盘 | 659,834.6 MiB |
| 后端进程 RSS 峰值 | 144.6 MiB |
| 工具进程 RSS 峰值 | 106.6 MiB |
| 隔离工作目录峰值 / 结束值 | 3,874.4 MiB / 2,850.0 MiB |
| Nginx 结束时内存 / 网络 I/O | 9.254 MiB / 1.5 GB 入、1.94 GB 出 |
| Nginx 请求体上限 | 600 MiB |
| Nginx client body / header timeout | 1,800 s / 60 s |
| Nginx proxy connect / send / read timeout | 10 s / 1,800 s / 1,800 s |
| 应用请求硬边界 / 整单默认上限 / 本组单件上限 | 600 MiB / 550 MiB / 20 MiB |
| 导出超时 / 下载客户端超时 | 1,800 s / 1,800 s |
| 请求与响应代理缓冲 | 均关闭 |

Nginx 进程分时采样仅记录结束时的 `docker stats`，没有独立峰值；后端 RSS、系统内存、磁盘和
工作目录是 200 ms 采样的峰值/最低值。Nginx 8 个 worker 在本机空闲后结束状态为 0% CPU。

局限：

- 使用真实 Uvicorn 进程、真实 FastAPI 应用代码、真实 `frontend/nginx.conf` 与真实 Nginx
  1.27.5 容器，但数据库是合成 SQLite，存储是本地磁盘，不是生产 PostgreSQL/MinIO。
- 未验证 Docker Compose 多副本 DNS、容器内存/磁盘配额、真实外部反向代理链、网络丢包、
  生产证书签发/轮换、Nginx 超时真正触发或真实广域网吞吐。
- 1 GiB 导出使用 `EXPORT_MAX_MB=1124`，并非“默认 1,024 MiB 已通过 1 GiB 包”的证明。
- 本次未使用浏览器、真实账户、真实 SMTP、现有服务或主机配置；仅验证 API/CLI 数据流。

## 5. 重跑方式

工具在启动前检查至少 3 GiB 可用内存和 8 GiB `/var/tmp` 空间；实际峰值工作目录约
3.9 GiB。以下命令只复制源码，不复制任何 `.env*`、数据库或附件：

```bash
repo="$PWD"
run="$(mktemp -d /var/tmp/file-upload-proxy-drill-src.XXXXXX)"
trap 'rm -rf "$run"' EXIT
mkdir -p "$run/backend" "$run/frontend"
cp -a backend/app backend/tools backend/pyproject.toml "$run/backend/"
cp -a frontend/nginx.conf "$run/frontend/"
cd "$run/backend"
"$repo/backend/.venv/bin/python" tools/proxy_drill.py \
  --confirm-1gib --work-root /var/tmp --evidence-root /var/tmp
```

工具会再次显式复制运行源码到自己的唯一工作目录，启动 Uvicorn 子进程和 Nginx 容器，运行全部
场景，最后只删除自建工作目录。标准输出最后一行是脱敏报告路径。可先运行专用纯测试：

```bash
cd "$repo"
backend/.venv/bin/python -m pytest -q backend/tests/unit/test_proxy_drill.py
```

## 6. 本次证据与变化文件

脱敏证据目录：

```text
/var/tmp/file-upload-proxy-drill-evidence-0d3d8bc026e9
```

其中 `proxy-drill-report.json` 含完整结果，`proxy-drill-summary.json` 为精简摘要。证据不含
账号、密码、Bearer、Cookie、请求正文、存储键、私钥或真实连接串。

本次新增/修改：

- `docs/extensions/proxy-drill.md`；
- `backend/tools/proxy_drill.py`；
- `backend/tests/unit/test_proxy_drill.py`。

本轮状态为成功完成；未发现需要修改现有 Nginx 或应用源码的缺陷。生产 PostgreSQL、MinIO、
部署拓扑和多副本上游仍需由对应负责组在实际环境补测。
