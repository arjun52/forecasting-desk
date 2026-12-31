"""Daily hash lists of every file under snapshots/, and checking files against them.

A list is due once a UTC day has ended. Lists use no state and don't wait for
any other step, so nothing else can hold them up.
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath

from . import storage

log = logging.getLogger(__name__)

LIST_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})\.sha256")
# The format of sha256sum: the hash, two spaces, then the path.
LINE = re.compile(r"([0-9a-f]{64})  (.+)")


def list_day(now: datetime) -> date:
    """The day whose list is due: yesterday, in UTC."""
    return now.date() - timedelta(days=1)


def _safe(path: str) -> bool:
    """A plain relative path inside the snapshot folder."""
    parts = PurePosixPath(path).parts
    return (bool(parts) and not path.startswith("/") and "\\" not in path
            and ".." not in parts and "." not in parts and "/".join(parts) == path)


@dataclass
class Lists:
    # path -> [(list name, hash)], in list order
    entries: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    names: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)


def read_lists(lists_dir: Path) -> Lists:
    found = Lists()
    if not lists_dir.is_dir():
        return found
    for path in sorted(lists_dir.iterdir()):
        # Only .sha256 files are lists. This skips write_once's temporary files,
        # and the .git folder and README of a clone of the hash repo.
        if path.name.startswith(".") or not path.name.endswith(".sha256"):
            continue
        if not LIST_NAME.fullmatch(path.name):
            found.problems.append(f"{path.name}: not a hash list name (YYYY-MM-DD.sha256)")
            continue
        found.names.append(path.name)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:     # not UTF-8, no permission, a folder
            found.problems.append(f"{path.name}: cannot read: {exc!r}")
            found.unreadable.append(path.name)
            continue
        if text and not text.endswith("\n"):
            found.problems.append(f"{path.name}: last line is cut short")
        for number, line in enumerate(text.splitlines(), 1):
            match = LINE.fullmatch(line)
            if not match:
                found.problems.append(f"{path.name} line {number}: malformed: {line[:100]!r}")
            elif not _safe(match.group(2)):
                found.problems.append(f"{path.name} line {number}: path outside the snapshot "
                                      f"folder: {match.group(2)[:100]!r}")
            else:
                found.entries.setdefault(match.group(2), []).append((path.name, match.group(1)))
    return found


def write_due_list(data_dir: Path, now: datetime) -> Path | None:
    """Write yesterday's list if it doesn't exist yet. Returns its path if written.

    It holds every file not in an earlier list whose name is dated yesterday
    or earlier. A file whose name can't be dated goes in too, so it is still
    hashed, and is logged as an error: verify fails on it until the code knows
    that name.
    """
    day = list_day(now)
    lists_dir = data_dir / "hashes"
    target = lists_dir / f"{day.isoformat()}.sha256"
    if target.exists():
        return None
    snapshots = data_dir / "snapshots"
    earlier = read_lists(lists_dir)
    if earlier.unreadable:
        # The files in an unreadable list would be listed again, so no new list is
        # written until it is put back from the hash repo.
        raise ValueError(f"cannot read {', '.join(earlier.unreadable)}; no new list is "
                         "written until it is put back from the hash repo")
    for problem in earlier.problems:
        log.error("hash lists: %s", problem)
    files, _ = storage.data_files(snapshots)
    chosen = []
    for relative in files:
        if relative in earlier.entries:
            continue
        dated = storage.file_date(relative)
        if dated is None:
            log.error("cannot date the name %s; it is in the hash list anyway, and verify "
                      "will fail until the collector knows this name", relative)
            chosen.append(relative)
        elif dated <= day:
            chosen.append(relative)
    lines = [f"{storage.sha256_file(snapshots / relative)}  {relative}\n" for relative in chosen]
    storage.write_once(target, "".join(lines).encode("utf-8"))
    log.info("wrote hash list %s with %d files", target.name, len(lines))
    return target


@dataclass
class Report:
    lists: list[str] = field(default_factory=list)
    checked: int = 0
    changed: list[tuple[str, str, str]] = field(default_factory=list)  # path, expected, actual
    missing: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    undatable: list[str] = field(default_factory=list)
    unlisted: list[str] = field(default_factory=list)
    temporary: list[str] = field(default_factory=list)
    repeated: list[str] = field(default_factory=list)   # same path, same hash, twice

    @property
    def failed(self) -> bool:
        return bool(self.changed or self.missing or self.problems or self.undatable
                    or not self.lists)


def verify(snapshots_dir: Path, lists_dir: Path) -> Report:
    """Recompute the hash of every listed file and compare."""
    lists = read_lists(lists_dir)
    report = Report(lists=lists.names, problems=list(lists.problems))
    files, report.temporary = storage.data_files(snapshots_dir)
    present = set(files)
    for relative, seen in sorted(lists.entries.items()):
        expected = {digest for _, digest in seen}
        if len(expected) > 1:
            report.problems.append(f"{relative}: listed with different hashes in "
                                   f"{', '.join(name for name, _ in seen)}")
            continue
        if len(seen) > 1:
            report.repeated.append(relative)
        if relative not in present:
            report.missing.append(relative)
            continue
        report.checked += 1
        actual = storage.sha256_file(snapshots_dir / relative)
        if actual != seen[0][1]:
            report.changed.append((relative, seen[0][1], actual))
    report.undatable = [f for f in files if storage.file_date(f) is None]
    # Undatable files are reported on their own lines, listed or not.
    report.unlisted = [f for f in files
                       if f not in lists.entries and f not in report.undatable]
    return report


def describe(report: Report) -> list[str]:
    """The report as lines of text, failures first named in full."""
    span = f" ({report.lists[0][:10]} to {report.lists[-1][:10]})" if report.lists else ""
    lines = [f"Hash lists: {len(report.lists)}{span}",
             f"Files checked: {report.checked}, matching: "
             f"{report.checked - len(report.changed)}"]
    if not report.lists:
        lines.append("FAILED: no hash lists found, so nothing was checked")
    for path, expected, actual in report.changed:
        lines.append(f"CHANGED: {path}\n  listed:   {expected}\n  computed: {actual}")
    lines += [f"MISSING: {path}" for path in report.missing]
    lines += [f"PROBLEM: {problem}" for problem in report.problems]
    lines += [f"CANNOT DATE NAME: {path}" for path in report.undatable]
    lines += [f"note: listed twice with the same hash: {path}" for path in report.repeated]
    if report.unlisted:
        lines.append(f"Not listed yet: {len(report.unlisted)} "
                     f"({report.unlisted[0]} to {report.unlisted[-1]})")
    else:
        lines.append("Not listed yet: 0")
    lines += [f"note: temporary file (a write in progress, or one that crashed): {path}"
              for path in report.temporary]
    counts = (f"{len(report.changed)} changed, {len(report.missing)} missing, "
              f"{len(report.problems)} list problems, {len(report.undatable)} undatable names")
    lines.append(f"Result: {'FAILED' if report.failed else 'OK'} ({counts})")
    return lines
