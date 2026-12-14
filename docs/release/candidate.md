# 灰度候选镜像离线包：构建、校验与交付

本文说明 `ops/release/candidate.py` 如何从当前 dirty working tree 构建前后端候选镜像，
以及如何复用已核验镜像证据重新封装说明、生成嵌套交付目录和单文件离线归档。工具只用于发布
准备，不部署、不切流、不访问现有容器/卷/数据，也不读取真实 `.env*`。当前源码候选必须以
`main@3389ef2` 的 HEAD 为基线，并包含允许列表内全部未提交运行时源码。

## 1. 安全边界

- 构建上下文按镜像使用显式允许列表，不用 `git archive HEAD`；3389ef2 之后允许列表内的未提交
  业务源码会进入候选。整个仓库、真实 dotenv、数据、日志、隐藏运行文件、缓存和密钥不会进入上下文。
- 后端上下文：`.dockerignore`、`Dockerfile`、`README.md`、`pyproject.toml`、
  `uvicorn-logging.json`、`app/**`。
- 前端上下文：`.dockerignore`、`Dockerfile`、`index.html`、`nginx.conf`、`package.json`、
  `pnpm-lock.yaml`、`pnpm-workspace.yaml`、`postcss.config.mjs`、`tsconfig.json`、
  `vite.config.ts`、`public/**`、`src/**`。前端 `tests/**` 不进入镜像。
- 所有上下文文件拒绝符号链接、仓库越界、隐藏路径、`.env*`、`*.key`、`*.pem`、数据库、
  日志和缓存。公开 `.env.prod.example`、`backend/.env.example` 及 Docker/Compose 配置只计算
  SHA256 指纹，不复制进上下文。
- 构建、复装和交付只创建唯一私有目录及候选唯一标签，不覆盖已有文件或标签。冒烟只创建本轮
  唯一网络、容器名、临时环境文件和 `127.0.0.1` 动态端口，使用 tmpfs，不挂载现有数据卷。
- 默认构建后删除本轮候选标签和临时工作目录；`--keep-images` 只保留本轮唯一标签用于临时检查。
- 不提交、暂存、外发或推送任何候选目录、归档、清单或凭据。

## 2. 从当前源码构建

在仓库根目录设置新的私有输出目录。变量必须引用，不能使用尖括号占位文本：

```sh
OUTPUT_DIR="${OUTPUT_DIR:?set a new private absolute directory under /var/tmp}"
python3 ops/release/candidate.py build \
  --repo . \
  --base-commit 3389ef2 \
  --output-dir "$OUTPUT_DIR"
```

若构建主机无法稳定访问 PyPI，可使用受组织批准、无凭据的 HTTPS 索引。该参数只影响构建期
`pip` 环境，不改变依赖集合或运行时环境：

```sh
OUTPUT_DIR="${OUTPUT_DIR:?set a new private absolute directory under /var/tmp}"
PIP_INDEX_URL="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"
python3 ops/release/candidate.py build \
  --output-dir "$OUTPUT_DIR" \
  --pip-index-url "$PIP_INDEX_URL"
```

构建实际执行双 `docker build`、`docker save`、gzip、Compose 静默配置校验和隔离冒烟。
Dockerfile 基础标签固定为 `python:3.12-slim`、`node:20-alpine`、`nginx:1.27-alpine`；
构建依赖可能需要网络。受控主机禁止 Docker bridge 外联时，工具只对构建 `RUN` 使用 host
网络下载公开依赖；源码仍受严格允许列表约束。离线核验和候选运行不需要网络。

镜像候选目录包含：

| 文件 | 说明 |
| --- | --- |
| `candidate-images.tar.gz` | 前后端双镜像 `docker save` 后的 gzip 归档 |
| `manifest.json` | 基线、源码/配置指纹、标签、镜像 ID、config digest、大小、冒烟与风险元数据 |
| `SHA256SUMS` | 候选目录 7 个受校验文件及清单的 SHA256 |
| `docker-compose.candidate.yml` | 单机与多实例共用的 backend/frontend 字面标签 overlay |
| `docker-compose.candidate.multi.yml` | init/migrate/export-worker/ops 与 postgres 禁拉取 overlay |
| `candidate.py`、`verify.sh` | 自包含离线校验器和入口 |
| `README.md`、`candidate.md` | 实际标签、校验、合成配置和人工项说明 |

候选 manifest 保存逐文件源码 SHA256、上下文树 SHA256、组合源码树 SHA256、公开配置指纹、
构建期 pip 索引适配记录、镜像架构/OS/标签、Docker 镜像 ID、config digest、大小和归档 SHA256。
不得使用 `:latest` 或 `:local`。

## 3. 复用原始证据重新封装

已核验候选可仅替换说明、校验器和校验和，不改镜像归档、候选编号、构建时间、镜像 ID、
冒烟结果或其他原始证据：

```sh
SOURCE_BUNDLE="${SOURCE_BUNDLE:?set the original verified candidate directory}"
REPACKED_DIR="${REPACKED_DIR:?set a new private absolute directory under /var/tmp}"
python3 ops/release/candidate.py repackage \
  --source-bundle "$SOURCE_BUNDLE" \
  --repo . \
  --output-dir "$REPACKED_DIR"
```

复装前先离线核验源包，复装期间逐字节复制镜像归档，并在结束时再次确认源代码包目录摘要未变化。
源 manifest 的 `built_at`、`candidate_version`、`images`、`archive`、上下文、Compose、
冒烟、构建命令和原验证证据保持不变；只重算 `files` 中说明、校验器和归档相关文件的哈希。

## 4. 生成整套交付材料

```sh
SOURCE_BUNDLE="${SOURCE_BUNDLE:?set the original verified candidate directory}"
DELIVERY_DIR="${DELIVERY_DIR:?set a new private absolute directory under /var/tmp}"
python3 ops/release/candidate.py deliver \
  --source-bundle "$SOURCE_BUNDLE" \
  --repo . \
  --output-dir "$DELIVERY_DIR"
```

工具会：

1. 在交付目录下原样生成修订候选 `candidate/`。
2. 按允许列表复制当前 `docker-compose.prod.yml`、`docker-compose.multi.yml`、
   `ops/release` 下 `candidate.py`/`observe.py`/`preflight.py`、`docs/release` 下四份文件、
   `DEPLOY.md`、`docs/upgrade-guide.md` 和 `docs/extensions/**/*.md`。
3. 生成 `decision.pending.json`，只预填候选编号和前后端镜像 ID；模式、窗口、生产预检、
   演练、审批、回滚和最终放行均保持 `pending`，不猜测任何生产结论。
4. 对交付目录生成外层 `SHA256SUMS`。该文件只覆盖交付目录内材料，不进入候选内层 manifest
   白名单；候选内层也没有外层 `SHA256SUMS` 或外层 tar.gz。
5. 在交付目录同级生成单个 tar.gz，其文件名使用交付目录名，包含交付目录本身及外层 `SHA256SUMS`。
6. 在全新临时目录解包，重新检查外层清单、内层 manifest、离线镜像归档，并用解包后的 Compose
   和候选 overlay 执行两类合成 `config --quiet`。

## 5. 离线核验与加载

在包含候选 README 的目录执行：

```sh
CANDIDATE_DIR="$(pwd -P)"
sha256sum -c "$CANDIDATE_DIR/SHA256SUMS"
python3 "$CANDIDATE_DIR/candidate.py" verify --bundle "$CANDIDATE_DIR"
"$CANDIDATE_DIR/verify.sh"
```

校验模式不调用 Docker、不联网、不读取仓库，会拒绝清单、校验和或文件缺失/额外/重复/越界，
拒绝符号链接和特殊归档成员，并核对 OCI/blob 闭包、标签、镜像 ID、config digest、架构和 OS。

加载前先通过独立可信渠道核对 `SHA256SUMS` 文件本身的 SHA256。校验和不是数字签名；若交付
通道可能被完全替换，必须补充组织签名或可信介质核验。

```sh
CANDIDATE_DIR="$(pwd -P)"
BACKEND_IMAGE="${BACKEND_IMAGE:?set the backend tag from manifest.json}"
FRONTEND_IMAGE="${FRONTEND_IMAGE:?set the frontend tag from manifest.json}"
docker load --input "$CANDIDATE_DIR/candidate-images.tar.gz"
docker image inspect "$BACKEND_IMAGE" "$FRONTEND_IMAGE"
```

标签必须解析到 manifest 记录的不变镜像 ID；不得重打为 `:local`，不得用其他现存镜像替代。

## 6. Compose 合成配置与持久卷确认

优先运行候选包自带检查。工具创建新的随机合成环境文件，使用最小清洁进程环境、显式
`--env-file`、同一 Compose 项目和 `config --quiet`，不打印展开配置，不启动、拉取或构建容器：

```sh
CANDIDATE_DIR="${CANDIDATE_DIR:?set the extracted candidate directory}"
REPO_ROOT="${REPO_ROOT:?set the release repository or extracted delivery root}"
python3 "$CANDIDATE_DIR/candidate.py" compose-check \
  --repo "$REPO_ROOT" \
  --bundle "$CANDIDATE_DIR"
```

手工复核时同样禁止裸 `docker compose config`，因为它会把口令、连接串和凭据打印到终端：

```sh
CANDIDATE_DIR="${CANDIDATE_DIR:?set the extracted candidate directory}"
REPO_ROOT="${REPO_ROOT:?set the release repository or extracted delivery root}"
COMPOSE_ENV="$(mktemp /var/tmp/file-upload-synthetic.XXXXXXXX.env)"
COMPOSE_PROJECT_NAME="candidate-config-review"
umask 077
trap 'rm -f -- "$COMPOSE_ENV"' EXIT HUP INT TERM
SYNTHETIC_PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
SYNTHETIC_DB_PASSWORD="$(openssl rand -hex 16)"
{
  printf 'AUTH_SECRET_KEY=%s\n' "$(openssl rand -hex 32)"
  printf 'AUTH_LEGACY_JWT_COMPAT=false\n'
  printf 'ADMIN_ACCOUNT=candidate-admin\n'
  printf 'ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 16)"
  printf 'ADMIN_EMAIL=candidate@example.invalid\n'
  printf 'ADMIN_NAME=Candidate-Validation\n'
  printf 'CORS_ORIGINS=http://127.0.0.1:%s\n' "$SYNTHETIC_PORT"
  printf 'DATABASE_URL=postgresql+psycopg://candidate:%s@postgres:5432/candidate\n' "$SYNTHETIC_DB_PASSWORD"
  printf 'POSTGRES_DB=candidate\n'
  printf 'POSTGRES_USER=candidate\n'
  printf 'POSTGRES_PASSWORD=%s\n' "$SYNTHETIC_DB_PASSWORD"
  printf 'FRONTEND_PORT=%s\n' "$SYNTHETIC_PORT"
  printf 'BACKEND_REPLICAS=1\n'
} > "$COMPOSE_ENV"

env -i \
  PATH="$PATH" \
  HOME="$HOME" \
  DOCKER_CONFIG="${DOCKER_CONFIG:-$HOME/.docker}" \
  COMPOSE_DISABLE_ENV_FILE=1 \
  docker compose \
  --project-name "$COMPOSE_PROJECT_NAME" \
  --env-file "$COMPOSE_ENV" \
  -f "$REPO_ROOT/docker-compose.prod.yml" \
  -f "$CANDIDATE_DIR/docker-compose.candidate.yml" \
  config --quiet

env -i \
  PATH="$PATH" \
  HOME="$HOME" \
  DOCKER_CONFIG="${DOCKER_CONFIG:-$HOME/.docker}" \
  COMPOSE_DISABLE_ENV_FILE=1 \
  docker compose \
  --project-name "$COMPOSE_PROJECT_NAME" \
  --env-file "$COMPOSE_ENV" \
  -f "$REPO_ROOT/docker-compose.multi.yml" \
  -f "$CANDIDATE_DIR/docker-compose.candidate.yml" \
  -f "$CANDIDATE_DIR/docker-compose.candidate.multi.yml" \
  --profile bootstrap --profile migrate --profile ops \
  config --quiet
```

`COMPOSE_ENV` 必须是新建的限权合成文件；不得指向真实 dotenv。`env -i` 和
`COMPOSE_DISABLE_ENV_FILE=1` 防止宿主残留的 `DATABASE_URL`、密钥等变量覆盖显式文件。
两个模式必须使用同一个 `COMPOSE_PROJECT_NAME`。

`compose-check` 会确认 volume 身份但不创建或读取卷：

- 单机：`backend` 的 bind 源路径解析为 `REPO_ROOT/data/backend`，容器目标为 `/data`。
- 多实例：命名卷为 `COMPOSE_PROJECT_NAME_postgres_data`、
  `COMPOSE_PROJECT_NAME_uploaded_files`、`COMPOSE_PROJECT_NAME_shared_tmp`，并分别挂载到
  PostgreSQL 数据目录、`/data/uploaded_files`、`/data/tmp`。

overlay 使用构建时生成的唯一字面标签并设置 `pull_policy: never`。获独立审批后，完整部署命令必须继续显式使用同一 `COMPOSE_PROJECT_NAME`、同一
`--env-file`、经批准的基础 Compose 与候选 overlay，并在 `up` 中同时包含
`--detach --no-build --pull never`；不得使用裸 `up`。`--no-build` 禁止现场构建 Dockerfile，
`--pull never` 禁止自动拉取，缺失候选镜像时应失败关闭。具体采用单机还是多实例、服务范围、
启动顺序、迁移与回滚均由人工批准单决定，本文不预设模式。

多实例依赖外部 `postgres:16-alpine`，该镜像不在候选包内，必须由受控镜像仓库或离线介质单独
预加载；overlay 同样设置禁拉取。单机 SQLite 模式不依赖 PostgreSQL。

## 7. 隔离冒烟

构建成功后自动执行隔离冒烟；也可从已核验包重新加载：

```sh
CANDIDATE_DIR="${CANDIDATE_DIR:?set the extracted candidate directory}"
python3 "$CANDIDATE_DIR/candidate.py" smoke --bundle "$CANDIDATE_DIR"
```

只创建唯一新容器、网络、tmpfs 和 `127.0.0.1` 动态端口，检查后端 `/health`、Nginx 首页、
哈希 JS/CSS 与缓存头、缺失资源 404/no-store、`/api/health` 反代。完成后清理本轮精确命名的
容器、网络、临时环境目录和候选标签，不操作现有资源。

## 8. 人工项与风险

1. 通过可信渠道核对候选与交付包 `SHA256SUMS`，并执行独立镜像漏洞/许可证扫描；基础镜像标签
   固定但非 digest，正式发布建议在制品库固化最终镜像 ID 和来源证明。
2. 多实例环境需单独受控预加载 `postgres:16-alpine`，并确认备份、恢复、迁移和回滚负责人。
3. 生产密钥、管理员口令、数据库/SMTP/MinIO 凭据只能由 secret manager 注入。
4. 当前源码候选是 dirty working-tree 快照；源码变化后必须重新构建，不得复用旧包。
5. 干净解包和合成 Compose 检查不替代真实数据库、SMTP、MinIO、认证、TLS、容量、迁移、回滚、
   外部网关或切流演练；`decision.pending.json` 中相关项全部保持 pending。
