"""显式离线密码迁移工具（默认只读预检）。

该工具不会随应用启动，也不会读取 ``.env`` 或默认数据库路径。必须显式传入离线副本的
``--database-url``；预检不写入，只有同时提供 ``--apply`` 和
``--confirm-offline-copy`` 才会把历史明文密码替换为 Argon2id 哈希。

推荐流程（数据库与附件写入均已暂停，并使用脱敏副本）::

    python -m app.migrate_passwords \
      --database-url sqlite+pysqlite:////tmp/homework-copy.db

    python -m app.migrate_passwords \
      --database-url sqlite+pysqlite:////tmp/homework-copy.db \
      --apply --confirm-offline-copy

    # 再次运行预检，确认 pending=0；随后在副本上完成登录与业务回归。

应用和 ``create_admin`` 均不会自动调用本模块。
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass

from sqlalchemy import select

from app.db import create_db_engine, create_session_factory
from app.models import User
from app.services.password_service import (
    hash_password,
    is_argon2id_hash,
    verify_password,
)

__all__ = ["MigrationReport", "inspect_passwords", "migrate_passwords", "main"]


@dataclass(frozen=True)
class MigrationReport:
    total_nonempty: int
    already_hashed: int
    pending_plaintext: int
    empty: int
    migrated: int = 0


def inspect_passwords(database_url: str) -> MigrationReport:
    engine = create_db_engine(database_url)
    session = create_session_factory(engine)()
    try:
        users = list(session.scalars(select(User)).all())
        nonempty = [u for u in users if u.password]
        hashed = sum(1 for u in nonempty if is_argon2id_hash(u.password))
        return MigrationReport(
            total_nonempty=len(nonempty),
            already_hashed=hashed,
            pending_plaintext=len(nonempty) - hashed,
            empty=len(users) - len(nonempty),
        )
    finally:
        session.close()
        engine.dispose()


def migrate_passwords(database_url: str, *, apply: bool) -> MigrationReport:
    """预检或迁移；``apply=True`` 时必须在 CLI 层显式确认离线副本。"""
    engine = create_db_engine(database_url)
    session = create_session_factory(engine)()
    try:
        users = list(session.scalars(select(User)).all())
        nonempty = [u for u in users if u.password]
        plaintext = [u for u in nonempty if not is_argon2id_hash(u.password)]
        report = MigrationReport(
            total_nonempty=len(nonempty),
            already_hashed=len(nonempty) - len(plaintext),
            pending_plaintext=len(plaintext),
            empty=len(users) - len(nonempty),
        )
        if not apply or not plaintext:
            return report

        for user in plaintext:
            original = user.password or ""
            hashed = hash_password(original)
            if not verify_password(original, hashed):
                raise RuntimeError("迁移后的 Argon2id 哈希自检失败，已回滚")
            user.password = hashed
        session.commit()
        return MigrationReport(
            total_nonempty=report.total_nonempty,
            already_hashed=report.already_hashed + len(plaintext),
            pending_plaintext=0,
            empty=report.empty,
            migrated=len(plaintext),
        )
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.migrate_passwords",
        description="在显式指定的离线数据库副本上预检或迁移历史明文密码。",
    )
    parser.add_argument(
        "--database-url",
        required=True,
        help="离线副本数据库连接串；必填，不读取 .env 或应用默认数据库",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="实际写入 Argon2id 哈希；默认仅预检",
    )
    parser.add_argument(
        "--confirm-offline-copy",
        action="store_true",
        help="确认目标为已停止写入的离线副本；与 --apply 同时使用",
    )
    args = parser.parse_args(argv)
    if args.apply and not args.confirm_offline_copy:
        print(
            "--apply 需要同时提供 --confirm-offline-copy；未写入任何数据。",
            file=sys.stderr,
        )
        return 2

    report = migrate_passwords(args.database_url, apply=args.apply)
    mode = "migrated" if args.apply else "dry-run"
    print(
        f"mode={mode} total_nonempty={report.total_nonempty} "
        f"already_hashed={report.already_hashed} "
        f"pending_plaintext={report.pending_plaintext} empty={report.empty} "
        f"migrated={report.migrated}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
