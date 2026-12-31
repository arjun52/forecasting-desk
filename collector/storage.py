"""Write-once files. Everything under snapshots/ is created through write_once."""

import gzip
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterable, Iterator
from datetime import date, datetime, timezone
from pathlib import Path

STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
RUN_TYPES = ("full", "burst", "manual", "failed", "meta")
TEMPORARY_PREFIX = ".tmp-"
# Finder's folder settings, in a copy browsed on a Mac. Only this exact name is
# skipped; any other file whose name can't be dated still fails verify.
NOT_DATA = {".DS_Store"}

# The only names the collector writes under snapshots/, relative to it.
_RUN_FILE = re.compile(r"(\d{4}-\d{2}-\d{2})/(\d{8}T\d{6}Z)_([a-z]+)\.jsonl\.gz")
_LIFECYCLE_FILE = re.compile(r"lifecycle/(\d{8}T\d{6}Z)\.jsonl\.gz")
_GAP_FILE = re.compile(r"gaps/(\d{8}T\d{6}Z)_gap\.json")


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
    fd, tmp = tempfile.mkstemp(prefix=TEMPORARY_PREFIX, dir=path.parent)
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
            / f"{started.strftime(STAMP_FORMAT)}_{run_type}.jsonl.gz")


def parse_stamp(text: str) -> datetime | None:
    """The UTC time in a name such as 20300102T120000Z, or None."""
    try:
        return datetime.strptime(text, STAMP_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def file_time(relative: str) -> datetime | None:
    """The time in the name of a file under snapshots/, given relative to it.

    Only the layouts the collector writes can be dated: run files in a folder
    of the same UTC day, lifecycle files and gap files. Anything else, such as
    a new type, an unknown folder or a file in the wrong day folder, gives None.
    """
    found = _RUN_FILE.fullmatch(relative)
    if found:
        day, stamp, run_type = found.groups()
        moment = parse_stamp(stamp)
        if run_type in RUN_TYPES and moment and moment.strftime("%Y-%m-%d") == day:
            return moment
        return None
    for pattern in (_LIFECYCLE_FILE, _GAP_FILE):
        found = pattern.fullmatch(relative)
        if found:
            return parse_stamp(found.group(1))
    return None


def file_date(relative: str) -> date | None:
    moment = file_time(relative)
    return moment.date() if moment else None


def data_files(snapshots_dir: Path) -> tuple[list[str], list[str]]:
    """Every file under snapshots_dir, relative to it: (data files, temporary files).

    Temporary files belong to a write in progress, or to one that crashed.
    Files named in NOT_DATA are left out of both.
    """
    found, temporary = [], []
    if snapshots_dir.is_dir():
        for path in snapshots_dir.rglob("*"):
            if path.is_file() and path.name not in NOT_DATA:
                relative = path.relative_to(snapshots_dir).as_posix()
                (temporary if path.name.startswith(TEMPORARY_PREFIX) else found).append(relative)
    return sorted(found), sorted(temporary)


def run_files(data_dir: Path, since: datetime | None = None) -> list[tuple[datetime, str, Path]]:
    """Run files as (start time, run type, path), oldest first.

    With since, files from days before since's UTC day are not even listed.
    """
    root = data_dir / "snapshots"
    if not root.is_dir():
        return []
    found = []
    for day in root.iterdir():
        if not day.is_dir() or (since and day.name < since.strftime("%Y-%m-%d")):
            continue
        for path in day.glob("[0-9]*.jsonl.gz"):
            relative = f"{day.name}/{path.name}"
            moment = file_time(relative)
            if moment and _RUN_FILE.fullmatch(relative):
                found.append((moment, _RUN_FILE.fullmatch(relative).group(3), path))
    return sorted(found, key=lambda item: item[2].name)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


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
