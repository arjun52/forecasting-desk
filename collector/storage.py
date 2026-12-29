"""Write-once files. Everything under snapshots/ is created through write_once."""

import gzip
import json
import os
import shutil
import tempfile
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_once(path: Path, content: bytes) -> Path:
    """Create path with content. Raises FileExistsError if it already exists.

    The content goes to a temporary file first and is hard-linked into place, so
    the final name never holds a partial file and can never replace another one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fchmod(handle.fileno(), 0o444)
            os.fsync(handle.fileno())
        os.link(tmp, path)
    finally:
        os.unlink(tmp)
    _fsync_dir(path.parent)
    return path


def encode_lines(lines: Iterable[str]) -> bytes:
    text = "".join(line + "\n" for line in lines)
    return gzip.compress(text.encode("utf-8"), mtime=0)


def to_line(record: dict) -> str:
    return json.dumps(record, separators=(",", ":"), ensure_ascii=False)


def read_records(path: Path) -> Iterator[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            yield json.loads(line)


def read_header(path: Path) -> dict:
    return next(read_records(path))


def snapshot_path(data_dir: Path, started: datetime, run_type: str) -> Path:
    return (data_dir / "snapshots" / started.strftime("%Y-%m-%d")
            / f"{started.strftime('%Y%m%dT%H%M%SZ')}_{run_type}.jsonl.gz")


def newest_first(data_dir: Path, run_type: str) -> Iterator[Path]:
    """Snapshot files of one type, newest first."""
    root = data_dir / "snapshots"
    if not root.is_dir():
        return
    days = (d for d in root.iterdir() if d.is_dir() and d.name[:1].isdigit())
    for day in sorted(days, reverse=True):
        yield from sorted(day.glob(f"[0-9]*_{run_type}.jsonl.gz"), reverse=True)


def disk_usage(data_dir: Path) -> dict:
    usage = shutil.disk_usage(data_dir)
    return {"total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free}
