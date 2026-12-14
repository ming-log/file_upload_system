#!/usr/bin/env python3
"""Validate and safely extract the shared-volume archive used by the drill."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any


class ArchiveValidationError(RuntimeError):
    pass


def _validate_members(archive: tarfile.TarFile) -> list[tarfile.TarInfo]:
    members = archive.getmembers()
    if not members:
        raise ArchiveValidationError("archive is empty")
    seen: set[str] = set()
    max_members = 100_000
    max_uncompressed_bytes = 4 * 1024 * 1024 * 1024
    total_bytes = 0
    for member in members:
        name = member.name
        if not name or "\x00" in name or "\\" in name:
            raise ArchiveValidationError("archive contains an invalid member name")
        path = PurePosixPath(name)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise ArchiveValidationError(f"unsafe archive member: {name!r}")
        if path.parts[0] not in {"uploaded_files", "tmp"}:
            raise ArchiveValidationError(f"unexpected archive root: {name!r}")
        if name in seen:
            raise ArchiveValidationError(f"duplicate archive member: {name!r}")
        seen.add(name)
        if not (member.isdir() or member.isreg()):
            raise ArchiveValidationError(f"non-regular archive member: {name!r}")
        if member.isreg():
            if member.size < 0:
                raise ArchiveValidationError(f"negative member size: {name!r}")
            total_bytes += member.size
        if len(members) > max_members or total_bytes > max_uncompressed_bytes:
            raise ArchiveValidationError("archive exceeds drill safety limits")
    return members


def inspect_archive(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        raise ArchiveValidationError("archive must be a regular file")
    try:
        with tarfile.open(path, mode="r:gz") as archive:
            members = _validate_members(archive)
    except (tarfile.TarError, OSError) as error:
        raise ArchiveValidationError(f"invalid gzip tar archive: {error}") from error
    files = [member for member in members if member.isreg()]
    return {
        "status": "valid",
        "archive": path.name,
        "archiveBytes": path.stat().st_size,
        "members": len(members),
        "directories": len(members) - len(files),
        "files": len(files),
        "fileBytes": sum(member.size for member in files),
        "roots": sorted({PurePosixPath(member.name).parts[0] for member in members}),
    }


def safe_extract(path: Path, destination: Path) -> dict[str, Any]:
    destination = destination.resolve()
    if not destination.is_dir() or destination.is_symlink():
        raise ArchiveValidationError("destination must be an existing, non-symlink directory")
    report = inspect_archive(path)
    try:
        with tarfile.open(path, mode="r:gz") as archive:
            members = _validate_members(archive)
            for member in (item for item in members if item.isdir()):
                target = destination.joinpath(*PurePosixPath(member.name).parts)
                if target.exists() and not target.is_dir():
                    raise ArchiveValidationError(f"directory target conflicts: {member.name!r}")
                target.mkdir(parents=True, exist_ok=True)
            for member in (item for item in members if item.isreg()):
                parts = PurePosixPath(member.name).parts
                target = destination.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() or target.is_symlink():
                    raise ArchiveValidationError(f"file target already exists: {member.name!r}")
                source = archive.extractfile(member)
                if source is None:
                    raise ArchiveValidationError(f"cannot read archive member: {member.name!r}")
                with source, target.open("xb") as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
                    output.flush()
                    os.fsync(output.fileno())
                    os.chmod(target, member.mode & 0o777)
    except (tarfile.TarError, OSError) as error:
        raise ArchiveValidationError(f"safe extraction failed: {error}") from error
    return {**report, "status": "extracted", "destination": str(destination)}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inspect_parser = commands.add_parser("inspect")
    inspect_parser.add_argument("--archive", required=True, type=Path)
    extract_parser = commands.add_parser("safe-extract")
    extract_parser.add_argument("--archive", required=True, type=Path)
    extract_parser.add_argument("--destination", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "inspect":
            result = inspect_archive(args.archive)
        else:
            result = safe_extract(args.archive, args.destination)
    except ArchiveValidationError as error:
        print(f"archive rejected: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
