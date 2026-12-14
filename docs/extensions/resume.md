# 学生多附件断点续传

本文说明当前工作区新增的多文件断点续传协议、持久化边界、配置、临时盘和隔离验证步骤。实现保留原有 multipart 提交接口；旧客户端和使用 `/submissions`、`/assignments/{id}/submissions` 的调用方不需要迁移。

## 1. 能力与边界

- 学生一次可选择多个文件；每个文件按固定分片上传，客户端在刷新或断网后重新选择原文件，客户端核对文件描述和整文件 SHA-256 后，只补传服务器缺失的分片。
- 分片使用客户端声明的 `X-Chunk-SHA256` 校验；服务端再次核对序号、实际字节数、分片摘要和整文件摘要。相同分片幂等重传，不重复占用磁盘；同一序号内容不同会拒绝，避免不同文件混入同一暂存记录。
- 暂存元数据保存在共享暂存目录内的独立 SQLite 数据库，文件正文只保存在同一共享暂存目录的分片文件中。业务数据库和现有表结构不改动。
- 应用导入和启动时不创建新表、不迁移、不清理业务库。扩展元数据表仅在第一次调用断点上传服务时初始化；已有旧库未迁移也能直接启动和继续使用原有接口。
- 完成提交时再次核对当前学生是否仍属于该作业课程班级，并再次核对服务器时间是否晚于截止时间。通过后复用现有存储保存、提交 UPSERT、失败补偿、旧附件回收和邮件通知流程。
- 客户端生成并持久化同一个 `operationId`；重复创建和重复完成返回同一份回执。同一学生、作业的完成提交使用跨进程文件锁串行化，较旧上传晚到时返回 `STALE_UPLOAD`，不会覆盖更新的回执。
- 邮件通知由扩展元数据中的唯一通知领取标记控制；重复完成不会再次排入通知。该语义是“至多一次”，进程在领取通知后崩溃时不会重发，部署方应将邮件发送成功率纳入监控。

## 2. 存储布局

```text
$UPLOAD_TEMP_DIR/
  resumable/
    resumable_metadata.sqlite3   # 独立扩展元数据；首次断点 API 调用时创建
    sessions/<uploadId>/files/<fileId>/00000000.chunk
    locks/<student-assignment-hash>.lock
```

- `UPLOAD_TEMP_DIR` 必须是所有后端实例共享的可靠本地/POSIX 文件系统目录；完成提交串行化依赖 `flock`。不要把 `resumable_metadata.sqlite3` 放入业务数据库备份，也不要把它当作业务提交的唯一真源。
- 元数据库为 WAL、`synchronous=FULL`。元数据只有上传 ID、学生/作业/课程 ID、文件描述、分片摘要、分片状态和最终回执；不保存文件正文、Bearer 令牌、邮箱验证码或密码。
- 成功完成后删除该上传的分片目录，仅保留回执元数据以支持幂等重查；取消和超时会删除分片目录。已完成回执和已取消记录默认保留 7 天用于排障后清理。
- 断点接口会在每次请求开头机会式清理已超时会话。生产环境如希望不依赖流量触发，可用显式命令清理（不会读取 `.env`，也不会触碰业务库）：

```bash
cd backend
UPLOAD_TEMP_DIR=/shared/upload-tmp   ./.venv/bin/python -m app.cleanup_resumable
```

也可用 `--upload-temp-dir /shared/upload-tmp` 显式覆盖。本次实现没有新增应用启动后台线程。

## 3. 配置

现有传输配置继续生效：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `UPLOAD_TEMP_DIR` | 系统临时目录下 `homework-resumable-uploads` | 共享暂存根目录；断点元数据库和分片都位于其下 |
| `SUBMISSION_MAX_FILES` | `10` | 单次作业整单文件件数上限 |
| `SUBMISSION_MAX_TOTAL_MB` | `550` | 整单业务上限；仍受单件大小和代理边界约束 |
| `SUBMISSION_MAX_REQUEST_MB` | `600` | 代理请求边界；分片请求远小于该值 |
| `SUBMISSION_COMMENT_MAX_CHARS` | `5000` | 完成提交备注上限 |
| `STORAGE_TIMEOUT_SECONDS` | `30` | 完成时写对象存储超时 |

断点上传新增可选变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `SUBMISSION_RESUME_CHUNK_MB` | `4` | 客户端/服务端分片大小；单个分片请求最大为该值 |
| `SUBMISSION_RESUME_MAX_CHUNKS` | `10000` | 单个操作所有文件分片总数上限 |
| `SUBMISSION_RESUME_TTL_SECONDS` | `86400` | 暂存会话从最近活动起算的空闲超时 |

作业级单件上限仍取 `Assignment.max_file_size_mb`；整单上限由现有 `effective_total_bytes` 计算，至少容纳该作业的单件上限，但不会超过请求边界。

## 4. API

所有路径都要求 `Authorization: Bearer <token>`，仅 `student` 角色可调用，并沿用未验证学生业务门控。会话同时绑定学生、作业、课程和当前班级；其他学生访问返回 `404`，外班学生即使拿到上传 ID 也会被作业范围校验拒绝。

### 4.1 创建与幂等创建

`POST /submissions/resumable`

```json
{
  "assignmentId": "assignment-id",
  "operationId": "6f0f7c6f-...",
  "files": [
    {
      "clientId": "file-client-id-1",
      "name": "report.pdf",
      "size": 10485760,
      "lastModified": 1700000000000,
      "type": "application/pdf",
      "sha256": "64-hex-characters"
    }
  ]
}
```

- `operationId` 由客户端生成，只允许字母、数字和 `._:-`，长度 1-128。
- 同一学生携带相同 `operationId` 再加相同文件描述和摘要时返回原会话，不重复创建；作业或文件清单不同返回 `409 RESUME_OPERATION_CONFLICT`。
- 返回会话包含 `uploadId`、`files[].fileId`、`chunkSize`、`chunkCount`、`uploadedChunks`、`missingChunks`、`uploadedBytes` 和过期时间。客户端不应把 `uploadId` 当作登录凭证。

### 4.2 查询与整单校验

- `GET /submissions/resumable/{uploadId}`：返回已传分片和文件进度，可用于刷新恢复。
- `POST /submissions/resumable/{uploadId}/verify`：逐片校验磁盘字节数/SHA-256，再复算整文件摘要；缺失或损坏返回稳定错误码。

### 4.3 上传/重传分片

`PUT /submissions/resumable/{uploadId}/files/{fileId}/chunks/{index}`

请求体为原始二进制分片（不要 multipart），并携带：

```text
Content-Type: application/octet-stream
X-Chunk-SHA256: <分片 SHA-256 小写或大写十六进制>
```

- 非末片字节数必须等于 `chunkSize`，末片必须等于声明文件大小减去偏移。
- 已成功且摘要相同：`200`，`duplicate: true`，不重写文件。
- 同序号摘要不同：`409 CHUNK_CONFLICT`。
- 摘要、字节数或序号错误：`422`。
- 该请求有 120 秒过程租约；租约内重复并发请求返回 `409 CHUNK_IN_PROGRESS`，租约过期后允许同摘要接管。

### 4.4 完成提交

`POST /submissions/resumable/{uploadId}/complete`

```json
{"comment": "提交说明"}
```

- `200 {"status":"completed","submission":{...}}`：已保存。再次调用返回完全相同的提交 ID、服务器保存时间和附件引用，不重复保存、不发第二封邮件。
- `202 {"status":"committing"}`：另一个完成请求正在处理。客户端应使用 `GET` 轮询或重试完成接口；最终仍只产生一条提交。
- `409 STALE_UPLOAD`：已有更新时间更晚的提交回执，旧上传不会覆盖它。
- `409 RESUME_INCOMPLETE`：仍有缺失或损坏分片。
- `409 FILE_DIGEST_MISMATCH`：整文件摘要与创建时声明不一致，常见于刷新后选错文件。
- `422 DEADLINE_PASSED`：拿到分片后才超过截止时间，服务端不复用旧回执、不写入新提交。
- 完成提交会再次执行课程/班级归属校验，避免学生换班后继续使用旧会话。

### 4.5 取消与清理

`DELETE /submissions/resumable/{uploadId}` 将会话标记为 `cancelled` 并立即删除暂存分片目录。已完成提交不能通过该接口撤销；需要重交时使用原有替换提交流程。超时会话在任意断点 API 请求开始时被标记为 `expired` 并删除分片。

## 5. 前端行为

学生“我的作业”提交弹窗保留两种模式：

- **小文件快速提交**：沿用原有单次 multipart 流程及失败补偿。
- **大文件断点续传**：客户端读取文件时增量计算 SHA-256，先创建操作，再逐个上传缺失分片；显示服务器已接收字节和百分比。

刷新或关闭弹窗后，`sessionStorage` 只保存操作 ID、上传 ID、文件描述、整文件摘要、备注和状态，不保存 `File` 正文、认证令牌或邮箱验证码。页面会显示未完成上传入口；重新选择整批文件后，客户端核对名称、大小、修改时间和 SHA-256，不一致会明确列出并拒绝续传。暂停只停止当前等待，服务端分片保留；取消需要再次确认并显式清理服务端暂存。

## 6. 验证步骤

### 6.1 后端隔离测试

严格使用临时副本，不复制 `.env*`，不访问现有业务库：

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
APP_ENV=test \
SMTP_HOST=127.0.0.1 \
SMTP_PORT=1 \
SMTP_TLS=none \
HYPOTHESIS_PROFILE=fast \
"$repo/backend/.venv/bin/python" -m pytest -q
```

专项覆盖：

```bash
"$repo/backend/.venv/bin/python" -m pytest -q tests/integration/test_resumable_uploads.py
```

覆盖内容包括：刷新后重选文件恢复、重复分片去重、错误摘要/字节数/序号、不同文件混合拒绝、跨学生/外班权限、分片和整单限制、会话超时、取消清理、截止时间完成复核、并发重复完成、multipart 旧接口兼容及幂等快速提交。

### 6.2 前端自动检查

```bash
cd frontend
pnpm test
pnpm typecheck
out="$(mktemp -d /tmp/file-upload-frontend-build.XXXXXX)"
pnpm exec vite build --outDir "$out" --emptyOutDir
```

前端单元测试覆盖增量 SHA-256 标准向量、断点状态只保存描述/摘要、重选文件摘要校验、只补传缺失分片及幂等操作 ID。

### 6.3 人工验收建议

由协调者通过 Playwright MCP 在隔离环境执行，不使用生产账号或真实学生文件：

1. 选择大于单件默认界面的合成 PDF/ZIP，切换断点续传，上传一部分后暂停。
2. 刷新页面，确认出现未完成入口；选择另一个同大小文件应被摘要拒绝，重新选择原文件后应从缺失分片继续。
3. 提交成功后核对回执、下载 SHA-256，并重复点击完成/网络重试，确认只有一条提交和一封测试邮件。
4. 取消未完成上传，确认暂存目录消失；等待 TTL 后确认过期会话返回 `410`。
5. 两名学生、两个班级交叉访问上传 ID，确认均按权限范围拒绝。

## 7. 明确限制

- 本次自动化只使用内存/Fake 存储、临时 SQLite 和假邮件；没有验证真实 SMTP、真实 MinIO、代理超时、容器盘配额或生产量级并发。
- 多进程共享依赖共享 POSIX 文件系统和可用的 `flock`；若部署到不支持可靠文件锁的网络文件系统，需要改用数据库/Redis 租约，不能宣称已支持。
- 超时清理默认由请求机会式触发；没有新增应用启动线程或系统服务。运维应配置外部定时清理或监控暂存目录增长。
- 正式浏览器响应式、断网切换、移动端软键盘和真实网络抖动仍需协调者用 Playwright MCP 在隔离测试环境验收。
