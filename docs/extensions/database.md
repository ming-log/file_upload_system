# 数据库扩展：SQLite、PostgreSQL、显式迁移与唯一性

本说明对应数据库工作包。默认部署仍使用文件 SQLite；PostgreSQL 是可选后端，连接串必须使用
`postgresql+psycopg://`。本次没有自动把现有 SQLite 切换到 PostgreSQL，也没有在导入或启动时
修改已存在业务库的表结构。

## 1. 支持范围与依赖

- SQLite：默认 `sqlite+pysqlite:///./homework.db`，保留现有文件、登录和数据访问方式。
- PostgreSQL：安装可选依赖后使用 psycopg 3：

  ```bash
  cd backend
  ./.venv/bin/python -m pip install -e ".[postgres]"
  ```

- 连接串示例：

  ```bash
  DATABASE_URL="postgresql+psycopg://<user>:<password>@<host>:5432/<database>"
  ```

  也可以传入不带驱动名的 `postgresql://`，引擎会规范化为
  `postgresql+psycopg://`。不要把真实连接串、密码或 `.env*` 内容写入日志、工单或提交。
- 连接池可通过 `DATABASE_POOL_SIZE`、`DATABASE_MAX_OVERFLOW` 和
  `DATABASE_POOL_RECYCLE_SECONDS` 调整；未设置时分别为 5、10、1800 秒。

## 2. 启动与多实例安全边界

`create_all()` 只在数据库**完全没有表**时初始化新库。已存在任意表时它不做 DDL、不补列、
不建扩展表、不清理数据。因此：

- 应用导入并按现有接线启动时，未迁移旧库仍可按原有核心表运行；
- 新空库可在首次启动时创建核心表和本次扩展表；
- 已经存在但尚未升级的旧库，数据库级唯一键和新增索引不会自动出现，需由运维显式执行迁移；
- 已有业务库的结构升级、索引和唯一键回填不会发生在普通重启中。

空库初始化是并发安全的：PostgreSQL 使用事务级 advisory lock，SQLite 使用
`BEGIN IMMEDIATE`，并在取得锁后再次检查是否已有表。多个实例同时启动不会竞争执行
`CREATE TABLE`。

## 3. 显式升级现有数据库

先暂停写入并完成同点备份，再在副本演练。升级命令不会读取 `.env`，必须显式给出连接串：

```bash
cd backend
./.venv/bin/python -m app.migrate_database upgrade \
  --database-url "sqlite+pysqlite:////secure/offline-copy.db"
```

```bash
cd backend
./.venv/bin/python -m app.migrate_database upgrade \
  --database-url "postgresql+psycopg://<user>:<password>@<host>:5432/<database>"
```

命令具有以下行为：

1. 预检核心五表是否存在；缺表时拒绝自动补建。
2. 预检重复教职工账号和同校重复学号；发现问题时在 DDL 前失败，不改数据。
3. 创建或复用两张身份键扩展表，并为提交、班级等查询创建缺失索引。
4. 对旧版 `users.account` / `users.student_id` 全局唯一约束执行显式移除：
   - PostgreSQL 使用 `ALTER TABLE ... DROP CONSTRAINT`；
   - SQLite 在一个 `BEGIN IMMEDIATE` 事务内重建 `users` 表，逐行保留数据并核对行数，
     随后执行 `foreign_key_check`。
5. 从核心表重新派生身份键，清空并回填仅由迁移拥有的扩展键表。
6. 任一步失败都回滚；重复执行是幂等的。

输出只包含键数量、索引数量和行数，不打印账号、密码或完整路径。升级前仍应对实际旧库做
完整备份和 `integrity_check`。

## 4. 数据库唯一性设计

### 4.1 身份命名空间

新增表：

| 表 | 主键/唯一键 | 作用 |
|---|---|---|
| `staff_account_keys` | `UNIQUE(account)`，`user_id -> users.id ON DELETE CASCADE` | 管理员/教师账号在教职工命名空间内唯一 |
| `student_school_keys` | `UNIQUE(school_key, student_id)`，`user_id -> users.id ON DELETE CASCADE` | 学号只在学校内唯一；学校标识为稳定摘要 |

`school_key` 由规范化后的学校名称（NFKC、空白折叠、大小写折叠）计算 SHA-256。同一学校的
不同班级得到相同键；学校改名或学生转班时，键在同一数据库事务内更新。不同学校可以存在
相同学号。

两张扩展表彼此独立，因此：

- 学生 `2026001` 与教师账号 `2026001` 可以同时存在；
- 学生登录只查询学生命名空间（学校+学号），教职工登录只查询 `admin/teacher`；
- 重复教职工账号返回 `DUPLICATE_ACCOUNT`（HTTP 409）；
- 同校重复学号返回 `DUPLICATE_STUDENT_ID`（HTTP 409）；
- 跨校同学号允许。

应用层仍保留查重以提供即时、可读的错误；扩展键的唯一约束负责并发最终裁决。路由捕获
数据库唯一冲突并转换为上述业务错误，不把 SQL 或驱动异常返回给用户。

### 4.2 转班、改校与并发

- 学生编辑可带可选 `classId`。路由同时校验原班级和目标班级的管理权限。
- 学生转班、改学号、班级改校均在同一事务中更新核心行和学生学校键。
- 目标学校存在同号学生时，事务整体回滚，班级/学号/键保持原值。
- 两个请求同时插入同校同学号时，数据库只会提交一个，另一个得到
  `DUPLICATE_STUDENT_ID`。
- 两名教师同时把班级改到同一学校并产生同学号冲突时，至少一个事务回滚，不会出现半迁移。

未执行显式升级的旧库仍依赖应用层查重，因此只能保证常规请求的明确错误，不能获得上述
跨连接并发保证。生产启用多实例前应完成 `upgrade` 并验证扩展表存在。

## 5. 索引与查询验证

新库由模型元数据创建，旧库由 `upgrade` 幂等补齐以下索引：

| 索引 | 表列 | 主要查询 |
|---|---|---|
| `ix_users_class_role` | `users(class_id, role)` | 班级学生、班级/角色过滤 |
| `ix_classes_teacher_id` | `classes(teacher_id)` | 教师班级列表 |
| `ix_courses_teacher_class` | `courses(teacher_id, class_id)` | 教师课程与班级课程 |
| `ix_assignments_course_deadline` | `assignments(course_id, deadline)` | 课程作业按截止时间 |
| `ix_submissions_assignment_student` | `submissions(assignment_id, student_id)` | 作业名单与提交查询 |

新增提交索引与现有唯一约束 `uq_submissions_student_assignment(student_id,
assignment_id)` 前缀不同，不能互相替代：名单查询以 `assignment_id` 为入口，因此必须存在
assignment 前缀索引。

自动测试执行 SQLite `EXPLAIN QUERY PLAN`，要求上述班级、用户和提交查询分别命中
`ix_users_class_role`、`ix_classes_teacher_id`、`ix_submissions_assignment_student`。
PostgreSQL 集成测试通过 `pg_indexes` 核对索引实际存在；容量评估仍应在合成大库上用
`EXPLAIN (ANALYZE, BUFFERS)` 复测，不能把空表计划当成性能结论。

## 6. 离线 SQLite 副本迁移到全新 PostgreSQL

### 6.1 前提

- 源必须是离线 SQLite 文件副本，不接受 `:memory:`，也不能指向仍写入的线上库。
- 目标必须是全新、空的 PostgreSQL 数据库；任意业务 schema 只要已有表都会直接拒绝，
  绝不覆盖已有数据。
- 源库先通过 `PRAGMA integrity_check` 和 `PRAGMA foreign_key_check`。
- 源库的重复教职工账号或同校重复学号会阻止迁移，需人工确认和处理。
- 迁移不复制 `ext_auth_*` 验证码、冷却、限流和会话状态。这些是短期认证状态，应在新库
  重新生成；业务用户、班级、课程、作业和提交会复制。
- 附件对象存储不在此命令范围内。数据库和附件必须按同一时间点备份、恢复并另行核对。

### 6.2 执行

```bash
cd backend
./.venv/bin/python -m app.migrate_database copy-sqlite-to-postgres \
  --source-database-url "sqlite+pysqlite:////secure/offline-copy.db" \
  --target-database-url "postgresql+psycopg://<user>:<password>@<host>:5432/<new-empty-db>"
```

迁移过程：

1. 预检源库完整性、外键、核心表、身份唯一性并统计五表行数。
2. 连接目标并再次确认所有业务 schema 为空。
3. 在一个 PostgreSQL 事务内创建当前模型表（包括两张身份键扩展表）和索引。
4. 因 `users.class_id` 与 `classes.teacher_id` 构成循环外键，先插入 `class_id` 为空的用户，
   再插入班级，随后回填用户班级，最后按课程、作业、提交顺序导入。
5. 派生身份键并校验目标行数、教职工键计数、学生键计数和所有关键引用。
6. 全部校验通过才提交；任一步异常都回滚，包括本事务内新建的表。

成功输出只包含各表计数和键计数。迁移后可运行登录、班级/课程/作业读取、提交下载与
附件 SHA-256 对账；不要只凭行数相等作为业务验收。

## 7. 自动验证

SQLite 专用测试：

```bash
repo="$PWD"
tmp="$(mktemp -d /tmp/file-upload-db-test.XXXXXX)"
cp -a backend/app backend/tests backend/pyproject.toml "$tmp"/
cd "$tmp"
DATABASE_URL="sqlite+pysqlite:///$tmp/test.db" \
STORAGE_BACKEND=local STORAGE_DIR="$tmp/storage" \
UPLOAD_TEMP_DIR="$tmp/upload-tmp" EXPORT_TEMP_DIR="$tmp/export-tmp" \
AUTH_SECRET_KEY="test-only-secret-key-0123456789abcdef" APP_ENV=test \
"$repo/backend/.venv/bin/python" -m pytest -q tests/database/test_database_extensions.py
```

PostgreSQL 测试需要测试者自行启动的独立一次性实例。测试会用传入的管理连接创建随机
数据库，结束后删除该随机数据库；不接受线上或共享测试库：

```bash
repo="$PWD"
tmp="$(mktemp -d /tmp/file-upload-pg-test.XXXXXX)"
cp -a backend/app backend/tests backend/pyproject.toml "$tmp"/
cd "$tmp"
PYTHONPATH="<psycopg 临时安装目录>:$PYTHONPATH" \
TEST_POSTGRES_ADMIN_URL="postgresql://<test-user>:<test-pass>@127.0.0.1:<port>/postgres" \
DATABASE_URL="sqlite+pysqlite:///$tmp/test.db" APP_ENV=test \
AUTH_SECRET_KEY="test-only-secret-key-0123456789abcdef" \
"$repo/backend/.venv/bin/python" -m pytest -q tests/database/test_postgres_migration.py
```

测试覆盖：迁移前后五表计数、循环外键导入、目标非空拒绝、迁移后校验失败回滚、扩展表
迁移边界、并发空库初始化、并发重复学号、账号/学号同名但登录角色独立、转班/改校回滚、
旧全局唯一约束显式移除及幂等升级。

## 8. 明确限制与剩余工作

- 当前仓库没有引入 Alembic 版本链；本次迁移是一个可重复执行的显式工作包。后续如需更复杂
  结构演进，应引入带 revision 的迁移框架，而不是把 DDL 放回应用导入路径。
- SQLite 旧库移除全局唯一约束需要重建 `users` 表。必须在维护窗口、离线副本演练并保留
  同点备份；应用启动不会自动执行。
- 离线数据迁移不复制附件、`ext_auth_*` 短时状态、外部 SMTP/MinIO 配置。
- 真实负载下的 PostgreSQL 计划、锁等待、连接池容量和长事务回收仍需独立容量测试。
  自动测试只证明约束、迁移事务、回滚和基本查询计划。
- 数据迁移完成后必须再次核对本地附件或 MinIO 版本快照、文件 SHA-256、下载权限和导出
  清单；这些不属于本数据库迁移命令的替代验证。
