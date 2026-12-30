import os
import shutil
import subprocess
from datetime import datetime, timezone

import pytest
from stage2_files import make_writable_and_change, row, write_run

from collector import hashes, storage

JAN3 = datetime(2030, 1, 3, 0, 0, 30, tzinfo=timezone.utc)   # first tick of Jan 3
JAN4 = datetime(2030, 1, 4, 0, 0, 30, tzinfo=timezone.utc)


@pytest.fixture
def data(tmp_path):
    """Files from Jan 1, Jan 2 and just after midnight on Jan 3."""
    write_run(tmp_path, "2030-01-01T23:45:00+00:00", "full", [row("KXAAA-E1-T1")])
    write_run(tmp_path, "12:00", "full", [row("KXAAA-E1-T1")])
    write_run(tmp_path, "12:15", "failed")
    write_run(tmp_path, "23:59", "burst", [row("KXAAA-E1-T1")])
    storage.write_once(tmp_path / "snapshots/gaps/20300102T130000Z_gap.json", b"{}")
    storage.write_once(tmp_path / "snapshots/lifecycle/20300102T120000Z.jsonl.gz", b"x")
    write_run(tmp_path, "2030-01-03T00:00:05+00:00", "full", [row("KXAAA-E1-T1")])
    return tmp_path


def listed(path):
    return [line.split("  ", 1)[1] for line in path.read_text().splitlines()]


def check(data_dir):
    report = hashes.verify(data_dir / "snapshots", data_dir / "hashes")
    return report, "\n".join(hashes.describe(report))


# --- lists ---

def test_a_list_holds_every_file_up_to_its_day(data):
    path = hashes.write_due_list(data, JAN3)
    assert path == data / "hashes" / "2030-01-02.sha256"
    assert listed(path) == [
        "2030-01-01/20300101T234500Z_full.jsonl.gz",
        "2030-01-02/20300102T120000Z_full.jsonl.gz",
        "2030-01-02/20300102T121500Z_failed.jsonl.gz",
        "2030-01-02/20300102T235900Z_burst.jsonl.gz",
        "gaps/20300102T130000Z_gap.json",
        "lifecycle/20300102T120000Z.jsonl.gz"]       # not Jan 3's file


def test_lists_can_be_checked_with_standard_tools(data):
    hashes.write_due_list(data, JAN3)
    tool = (["sha256sum", "-c"] if shutil.which("sha256sum") else ["shasum", "-a", "256", "-c"])
    done = subprocess.run([*tool, str(data / "hashes" / "2030-01-02.sha256")],
                          cwd=data / "snapshots", capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.count(": OK") == 6


def test_a_list_is_written_once_a_day(data):
    path = hashes.write_due_list(data, JAN3)
    content = path.read_bytes()
    write_run(data, "2030-01-02T23:59:30+00:00", "burst", [row("KXAAA-E1-T1")])
    assert hashes.write_due_list(data, JAN3.replace(hour=23)) is None
    assert path.read_bytes() == content
    assert oct(path.stat().st_mode)[-3:] == "444"


def test_a_changed_list_is_never_rewritten(data):
    path = hashes.write_due_list(data, JAN3)
    make_writable_and_change(path, b"tampered\n")
    assert hashes.write_due_list(data, JAN3) is None
    assert path.read_bytes() == b"tampered\n"


def test_each_file_is_in_exactly_one_list(data):
    hashes.write_due_list(data, JAN3)
    # Written on Jan 3 but named for Jan 2, like a backfilled lifecycle file.
    storage.write_once(data / "snapshots/lifecycle/20300102T235900Z.jsonl.gz", b"late")
    write_run(data, "2030-01-04T00:00:01+00:00", "full", [row("KXAAA-E1-T1")])
    second = hashes.write_due_list(data, JAN4)
    assert listed(second) == ["2030-01-03/20300103T000005Z_full.jsonl.gz",
                              "lifecycle/20300102T235900Z.jsonl.gz"]
    everything = listed(data / "hashes/2030-01-02.sha256") + listed(second)
    assert len(everything) == len(set(everything)) == 8
    # No list holds a file dated after its day.
    for name in ("2030-01-02.sha256", "2030-01-03.sha256"):
        day = name[:10]
        assert all(str(storage.file_date(f)) <= day for f in listed(data / "hashes" / name))


def test_after_days_off_one_list_covers_everything(data):
    path = hashes.write_due_list(data, datetime(2030, 1, 7, 9, tzinfo=timezone.utc))
    assert path.name == "2030-01-06.sha256" and len(listed(path)) == 7


def test_an_empty_day_still_gets_a_list(tmp_path):
    path = hashes.write_due_list(tmp_path, JAN3)
    assert path.read_bytes() == b""
    assert check(tmp_path)[0].failed is False


def test_lists_hold_only_relative_paths(data):
    text = hashes.write_due_list(data, JAN3).read_text()
    assert str(data) not in text and "/Users/" not in text and "/var/" not in text
    assert all(line.split("  ")[1][0] in "0123456789gl" for line in text.splitlines())


# --- names that can't be dated ---

def test_undatable_names_are_hashed_and_fail_verify(data, caplog):
    odd = ["2030-01-02/oddname.jsonl.gz", "newkind/x.json",
           "2030-01-02/20300103T000000Z_full.jsonl.gz"]
    for name in odd:
        storage.write_once(data / "snapshots" / name, b"odd")
    (data / "snapshots/2030-01-02/.tmp-abc").write_bytes(b"in progress")
    path = hashes.write_due_list(data, JAN3)
    assert set(odd) <= set(listed(path)) and ".tmp-abc" not in path.read_text()
    assert all(name in caplog.text for name in odd) and "ERROR" in caplog.text
    report, text = check(data)
    assert report.failed and report.undatable == sorted(odd)
    for name in odd:
        assert f"CANNOT DATE NAME: {name}" in text
    assert "note: temporary file" in text and "2030-01-02/.tmp-abc" in text


def test_an_undatable_name_fails_verify_even_when_unlisted(data):
    hashes.write_due_list(data, JAN3)
    storage.write_once(data / "snapshots/newkind/x.json", b"odd")
    report, text = check(data)
    assert report.failed and "CANNOT DATE NAME: newkind/x.json" in text
    # Counted once, as undatable, and not again as merely not listed yet.
    assert "newkind/x.json" not in report.unlisted
    assert report.unlisted == ["2030-01-03/20300103T000005Z_full.jsonl.gz"]


def test_a_temporary_file_alone_does_not_fail_verify(data):
    hashes.write_due_list(data, JAN3)
    (data / "snapshots/2030-01-03/.tmp-xyz").write_bytes(b"in progress")
    report, text = check(data)
    assert not report.failed and report.temporary == ["2030-01-03/.tmp-xyz"]


# --- verify ---

def test_verify_passes_and_counts(data):
    hashes.write_due_list(data, JAN3)
    report, text = check(data)
    assert not report.failed and report.checked == 6
    assert report.unlisted == ["2030-01-03/20300103T000005Z_full.jsonl.gz"]
    assert "Result: OK" in text and "Not listed yet: 1" in text


def test_a_changed_file_fails_its_hash_check(data):
    hashes.write_due_list(data, JAN3)
    target = data / "snapshots/2030-01-02/20300102T120000Z_full.jsonl.gz"
    expected = storage.sha256_file(target)
    make_writable_and_change(target)
    report, text = check(data)
    assert report.failed and report.checked == 6
    assert report.changed == [("2030-01-02/20300102T120000Z_full.jsonl.gz", expected,
                               storage.sha256_file(target))]
    assert "CHANGED: 2030-01-02/20300102T120000Z_full.jsonl.gz" in text
    assert f"listed:   {expected}" in text and "Result: FAILED" in text


def test_a_deleted_file_is_missing(data):
    hashes.write_due_list(data, JAN3)
    gone = data / "snapshots/gaps/20300102T130000Z_gap.json"
    gone.unlink()
    report, text = check(data)
    assert report.failed and report.missing == ["gaps/20300102T130000Z_gap.json"]
    assert "MISSING: gaps/20300102T130000Z_gap.json" in text


@pytest.mark.parametrize("line", [
    "not a hash line",
    f"{'a' * 64} /etc/passwd",
    f"{'a' * 64}  /etc/passwd",
    f"{'a' * 64}  ../outside.json",
    f"{'a' * 64}  2030-01-02/../../x",
    f"{'a' * 64}  ./2030-01-02/x",
    f"{'A' * 64}  2030-01-02/x"])
def test_bad_list_lines_fail_verify(data, line):
    hashes.write_due_list(data, JAN3)
    storage.write_once(data / "hashes" / "2030-01-03.sha256", f"{line}\n".encode())
    report, text = check(data)
    assert report.failed and len(report.problems) == 1 and "PROBLEM: 2030-01-03.sha256" in text


def test_a_path_listed_with_two_hashes_fails(data):
    hashes.write_due_list(data, JAN3)
    storage.write_once(data / "hashes" / "2030-01-03.sha256",
                       f"{'0' * 64}  gaps/20300102T130000Z_gap.json\n".encode())
    report, text = check(data)
    assert report.failed and "listed with different hashes" in text


def test_no_lists_is_a_failure(data):
    report, text = check(data)
    assert report.failed and "no hash lists found" in text


# --- checking against a clone of the hash repo ---

GIT_ENV = os.environ | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=Someone", "-c", "user.email=someone@example.invalid",
                    *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True)


@pytest.mark.skipif(not shutil.which("git"), reason="git is not installed")
def test_verify_works_against_a_clone_of_the_hash_repo(data, tmp_path_factory):
    """As in deploy/README.md section 9d: the clone also holds .git/ and a README."""
    written = hashes.write_due_list(data, JAN3)
    github = tmp_path_factory.mktemp("github")
    git("init", "-q", "-b", "main", cwd=github)
    (github / "README.md").write_text("# Hash lists\n")
    shutil.copy(written, github)
    git("add", ".", cwd=github)
    git("commit", "-q", "-m", "Add hash lists", cwd=github)
    clone = tmp_path_factory.mktemp("mac") / "hash-lists"
    git("clone", "-q", str(github), str(clone), cwd=github)
    assert (clone / ".git").is_dir() and (clone / "README.md").is_file()
    assert (clone / "2030-01-02.sha256").read_bytes() == written.read_bytes()

    report = hashes.verify(data / "snapshots", clone)
    text = "\n".join(hashes.describe(report))
    assert report.problems == [], text
    assert report.lists == ["2030-01-02.sha256"] and report.checked == 6
    assert not report.failed and "Result: OK" in text


def test_only_sha256_files_are_lists_but_bad_list_names_still_fail(data):
    hashes.write_due_list(data, JAN3)
    folder = data / "hashes"
    (folder / "README.md").write_text("notes\n")
    (folder / ".DS_Store").write_bytes(b"\0")
    (folder / ".git").mkdir()
    report, text = check(data)
    assert report.problems == [] and not report.failed, text

    (folder / "notes.sha256").write_text("")
    (folder / "2030-1-3.sha256").write_text("")
    report, text = check(data)
    assert report.failed and len(report.problems) == 2
    assert "PROBLEM: 2030-1-3.sha256: not a hash list name (YYYY-MM-DD.sha256)" in text
    assert "PROBLEM: notes.sha256: not a hash list name (YYYY-MM-DD.sha256)" in text


# --- review findings ---

def test_an_unreadable_list_fails_verify_without_a_traceback(data):
    """F9: a list that isn't UTF-8, or a folder named like a list, is reported as a
    problem, and the other lists are still checked."""
    hashes.write_due_list(data, JAN3)
    (data / "hashes" / "2030-01-03.sha256").write_bytes(b"\xff\xfe not text\n")
    (data / "hashes" / "2030-01-04.sha256").mkdir()
    report, text = check(data)
    assert report.failed and report.checked == 6 and not report.changed
    assert "PROBLEM: 2030-01-03.sha256: cannot read:" in text
    assert "PROBLEM: 2030-01-04.sha256: cannot read:" in text
    assert "Result: FAILED (0 changed, 0 missing, 2 list problems" in text


def test_an_unreadable_list_stops_new_lists_with_a_clear_error(data):
    """F9: while an earlier list can't be read, no new list is written, as before,
    but the error names the list instead of being a bare decoding error."""
    hashes.write_due_list(data, JAN3)
    (data / "hashes" / "2030-01-02.sha256").chmod(0o644)
    (data / "hashes" / "2030-01-02.sha256").write_bytes(b"\xff\xfe not text\n")
    with pytest.raises(ValueError, match="cannot read 2030-01-02.sha256"):
        hashes.write_due_list(data, JAN4)
    assert not (data / "hashes" / "2030-01-03.sha256").exists()


def test_ds_store_files_are_skipped_but_other_dot_files_still_fail(data):
    """F6: Finder's .DS_Store files, on a copy browsed on a Mac, are not data: verify
    and the hash step skip them. Every other file whose name can't be dated, dot-files
    included, still fails verify."""
    hashes.write_due_list(data, JAN3)
    for name in (".DS_Store", "2030-01-02/.DS_Store", "gaps/.DS_Store"):
        (data / "snapshots" / name).write_bytes(b"\0\0\0\1Bud1")
    report, text = check(data)
    assert not report.failed, text
    assert ".DS_Store" not in text and report.checked == 6
    assert ".DS_Store" not in "".join(listed(hashes.write_due_list(data, JAN4)))

    for name in ("2030-01-02/.20300102T120000Z_full.jsonl.gz.Ab12Cd",   # rsync's temp name
                 "2030-01-02/.DS_Store.bak", "lifecycle/.hidden"):
        (data / "snapshots" / name).write_bytes(b"x")
    report, text = check(data)
    assert report.failed
    assert report.undatable == ["2030-01-02/.20300102T120000Z_full.jsonl.gz.Ab12Cd",
                                "2030-01-02/.DS_Store.bak", "lifecycle/.hidden"]
