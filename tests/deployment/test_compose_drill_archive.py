"""Security tests for the drill's shared-volume archive boundary."""

from __future__ import annotations

import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from tests.deployment.compose_drill_archive import (
    ArchiveValidationError,
    inspect_archive,
    safe_extract,
)


class ComposeDrillArchiveTests(unittest.TestCase):
    def test_regular_archive_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "safe.tar.gz"
            with tarfile.open(archive_path, "w:gz") as archive:
                for name, data in (
                    ("uploaded_files", None),
                    ("uploaded_files/object.pdf", b"pdf"),
                    ("tmp", None),
                    ("tmp/upload", None),
                ):
                    info = tarfile.TarInfo(name)
                    if data is None:
                        info.type = tarfile.DIRTYPE
                        info.mode = 0o700
                        archive.addfile(info)
                    else:
                        info.size = len(data)
                        info.mode = 0o600
                        archive.addfile(info, io.BytesIO(data))
            report = inspect_archive(archive_path)
            self.assertEqual(report["files"], 1)
            self.assertEqual(report["roots"], ["tmp", "uploaded_files"])

    def test_parent_traversal_is_rejected_before_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_path = root / "unsafe.tar.gz"
            with tarfile.open(archive_path, "w:gz") as archive:
                info = tarfile.TarInfo("../escape.txt")
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
            destination = root / "destination"
            destination.mkdir()
            with self.assertRaises(ArchiveValidationError):
                inspect_archive(archive_path)
            with self.assertRaises(ArchiveValidationError):
                safe_extract(archive_path, destination)
            self.assertFalse((root / "escape.txt").exists())
            self.assertEqual(list(destination.iterdir()), [])

    def test_absolute_and_link_members_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, member_type in (
                ("/uploaded_files/absolute.pdf", tarfile.REGTYPE),
                ("uploaded_files/link", tarfile.SYMTYPE),
                ("uploads/other.pdf", tarfile.REGTYPE),
            ):
                archive_path = root / f"bad-{member_type}-{abs(hash(name))}.tar.gz"
                with tarfile.open(archive_path, "w:gz") as archive:
                    info = tarfile.TarInfo(name)
                    info.type = member_type
                    info.linkname = "outside"
                    if member_type == tarfile.REGTYPE:
                        info.size = 1
                        archive.addfile(info, io.BytesIO(b"x"))
                    else:
                        archive.addfile(info)
                with self.assertRaises(ArchiveValidationError):
                    inspect_archive(archive_path)


if __name__ == "__main__":
    unittest.main()
