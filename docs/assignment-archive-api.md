# 作业归档 API 与权限（B 交付）

所有路径均位于现有 `/api` 前缀之下；成功响应禁止缓存，时间统一以北京时间
`YYYY-MM-DDTHH:mm:ss+08:00` 输出，无值时为 `null`。下载地址只返回同源相对 URL，
不暴露对象存储键、Bearer 令牌或服务器路径。

## 1. 公开响应模型

```json
{
  "id": "archive-id",
  "assignmentId": "assignment-id",
  "courseId": "course-id",
  "assignmentTitle": "作业名称",
  "courseName": "课程名称",
  "teacherName": "当前归档教师快照",
  "status": "queued|running|ready|failed|deleting|deleted",
  "progress": 0,
  "archiveSize": 0,
  "originalSize": 0,
  "fileCount": 0,
  "archivedAt": null,
  "teacherExpiresAt": null,
  "cleanupStatus": "pending",
  "reminderSentAt": null,
  "errorMessage": null,
  "canDownload": false
}
```

`archivedAt != null` 才表示正式包已发布。`canDownload` 由服务端实时计算：

* 管理员：`status=ready`、正式包已发布且未进入删除；
* 教师：额外要求 `Course.teacher_id` 仍为当前用户，且
  `now < teacherExpiresAt`；转课后原教师失权，新教师继承原到期时间；
* 学生：始终为 `false`。

## 2. 路由

| 方法与路径 | 权限 | 说明 |
| --- | --- | --- |
| `GET /api/assignments/{id}/archive` | 管理员、作业教师、本班学生 | 返回 `{"archive": Archive|null}`；跨课程对象返回 403 |
| `POST /api/archives/{id}/download-token` | 管理员、当前作业教师 | 一次性签发；返回 `{"url": "/api/archive-downloads/<43字符>", "expiresAt": ...}` |
| `HEAD /api/archive-downloads/{token}` | 凭据 | 只探测响应头，不核销 |
| `GET /api/archive-downloads/{token}` | 凭据 | 再次检查会话、角色、教师归属和到期时间，原子核销后流式返回 ZIP |
| `GET /api/admin/archives?page=1&pageSize=20&q=&status=` | 管理员 | 返回 `{items, total}`；支持作业、课程、教师、文件名和 ID 模糊查询 |
| `POST /api/admin/archives/{id}/retry` | 管理员 | `failed -> queued`；清理失败时改为 `pending` 并清除下次重试时间；无请求体 |
| `DELETE /api/admin/archives/{id}` | 管理员 | 仅 `ready` 且 `archivedAt != null` 可发起；设置 `deleting`、`deletedBy` 和删除重试时间。`deleting/deleted` 幂等返回且不覆盖原操作者或时间，其他状态 409 |
| `GET /api/admin/archives/eligible` | 管理员 | 已截止且从未有归档行的作业预览 |
| `POST /api/admin/assignments/{id}/archive` | 管理员 | 历史补归档只创建 `queued` 记录，不触发同步打包 |

下载凭据只保存 SHA-256 摘要；同时绑定签发用户、服务端会话和当前凭据指纹。开始流式
响应时写 `startedAt`/`leaseExpiresAt`，结束后写 `completedAt`，供彻底删除等待在途传输。
教师凭据最晚在 `teacherExpiresAt` 失效；签发与兑换均复核当前教师，不信任归档行中的
历史 `teacher_id`。

## 3. 兼容入口关闭与并发保护

* 正式归档后，旧单附件 GET、单附件下载凭据、作业同步导出和异步附件导出均拒绝。
* 课程导出保留状态表与回执，但只包含仍截止在未来的未归档附件，并生成
  `已归档作业.json` 指向归档状态接口。
* 已发布归档会撤销此前生成的临时导出包及其未使用下载链接；执行中的旧导出在发布
  临时包前再次核对，发现截止或归档即标记 `expired` 并删除临时文件。
* 普通上传、断点完成、作业修改/延期和删除在最终短事务中使用
  `assignment_write_lock`；作业一出现归档行，覆盖提交、延期和普通级联删除均返回 409。
* 课程、班级和学生删除在存在归档/已归档提交时返回
  `ARCHIVE_DELETE_REQUIRED`，必须走管理员归档删除确认。

## 4. 验证

```bash
cd backend
./.venv/bin/pytest -q \
  tests/integration/test_assignment_archives.py \
  tests/integration/test_submission_downloads.py \
  tests/integration/test_export_jobs.py \
  tests/integration/test_transfer_upload_download_export.py \
  tests/integration/test_extension_matrix.py
```

覆盖角色矩阵、分页筛选、历史补归档、T+168h 严格边界、转教师、越权、凭据一次性、
下载租约、删除状态、旧附件/同步导出/异步导出旁路、课程导出过滤、截止提交竞态和级联
删除保护。

## 5. 剩余风险与上线检查

* 真实 MinIO 回读、流式中断、对象存储删除确认和独立备份必须在隔离部署验收，不能
  仅以 SQLite/假存储测试替代。
* 下载流租约默认 24 小时；若允许超过该时长的单连接，应通过
  `ARCHIVE_DOWNLOAD_LEASE_SECONDS` 调整，确保管理员彻底删除不会切断仍在传输的响应。
* 教师到期边界依赖数据库存的 `teacher_expires_at`；迁移后应核对它严格等于
  `archived_at + 168h`。
* 旧导出保护采用保守策略：课程内任一附件截止后，旧课程附件包一律撤销并清理，避免
  通过历史包读取已归档原件。状态/回执导出不受影响。
* 普通作业、课程、班级和学生的删除入口均有应用层保护；生产库仍应保留数据库外键
  `RESTRICT` 作为第二道防线。
* 彻底删除 API 不允许处理 `queued/running/failed` 或 `status=ready` 但尚未写入
  `archived_at` 的异常记录；这些记录应通过重试或故障排查恢复，避免永久丢失管理入口。
