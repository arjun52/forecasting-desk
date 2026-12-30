"""publish_hashes.sh against a local throwaway git repo standing in for GitHub."""

import os
import re
import shutil
import subprocess

import pytest
from conftest import REPO

SCRIPT = REPO / "deploy" / "publish_hashes.sh"
LIST = "{}  2030-01-02/20300102T120000Z_full.jsonl.gz\n".format("a" * 64)

pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="git is not installed")


def git(*args, cwd, check=True):
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          env=ENV, check=False)
    if check and done.returncode:
        raise AssertionError(done.stderr)
    return done.stdout.strip()


# Ignore the developer's own git settings, such as commit signing.
ENV = os.environ | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
ME = ["-c", "user.name=Someone", "-c", "user.email=someone@example.invalid"]


@pytest.fixture
def hub(tmp_path):
    """A bare 'GitHub' repo with a README, the server's clone, and the lists folder."""
    remote, seed, clone, lists = (tmp_path / name for name in ("github.git", "seed", "clone",
                                                                "lists"))
    git("init", "--quiet", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    git("config", "receive.denyNonFastForwards", "true", cwd=remote)
    git("clone", "--quiet", str(remote), str(seed), cwd=tmp_path)
    (seed / "README.md").write_text("Daily hash lists.\n")
    git("add", "README.md", cwd=seed)
    git(*ME, "commit", "--quiet", "-m", "Start", cwd=seed)
    git("push", "--quiet", "origin", "main", cwd=seed)
    git("clone", "--quiet", str(remote), str(clone), cwd=tmp_path)
    lists.mkdir()

    def publish():
        return subprocess.run([str(SCRIPT), str(lists), str(clone)], env=ENV,
                              capture_output=True, text=True)

    def add_list(day, text=LIST):
        path = lists / f"{day}.sha256"
        path.write_text(text)
        path.chmod(0o444)

    def on_github():
        git("fetch", "--quiet", "origin", cwd=seed)
        return sorted(git("ls-tree", "--name-only", "origin/main", cwd=seed).split())

    def web_edit(name, text):
        """A commit made on GitHub itself, not by the publisher."""
        git("pull", "--quiet", "origin", "main", cwd=seed)
        path = seed / name
        if path.exists():
            path.chmod(0o644)
        path.write_text(text)
        git("add", name, cwd=seed)
        git(*ME, "commit", "--quiet", "-m", f"Edit {name} on the web", cwd=seed)
        git("push", "--quiet", "origin", "main", cwd=seed)
        return git("rev-parse", "HEAD", cwd=seed)

    publish.add_list, publish.on_github, publish.web_edit = add_list, on_github, web_edit
    publish.remote, publish.seed, publish.clone, publish.lists = remote, seed, clone, lists
    return publish


def test_new_lists_are_pushed(hub):
    hub.add_list("2030-01-01")
    hub.add_list("2030-01-02", LIST.replace("a", "b"))
    done = hub()
    assert done.returncode == 0, done.stderr
    assert hub.on_github() == ["2030-01-01.sha256", "2030-01-02.sha256", "README.md"]
    assert git("show", "origin/main:2030-01-02.sha256", cwd=hub.seed) + "\n" == \
        LIST.replace("a", "b")
    author = git("log", "-1", "--format=%an <%ae>|%s", "origin/main", cwd=hub.seed)
    assert author == ("hash-publisher <hash-publisher@example.invalid>|"
                      "Add hash lists: 2030-01-01 2030-01-02")


def test_nothing_new_makes_no_commit(hub):
    hub.add_list("2030-01-01")
    hub()
    head = git("rev-parse", "HEAD", cwd=hub.clone)
    done = hub()
    assert done.returncode == 0 and "Nothing new to publish" in done.stdout
    assert git("rev-parse", "HEAD", cwd=hub.clone) == head


def test_a_failed_push_is_retried_next_run(hub):
    hub.add_list("2030-01-01")
    hub()
    hidden = hub.remote.with_name("away.git")
    hub.remote.rename(hidden)                     # GitHub unreachable
    hub.add_list("2030-01-02")
    failed = hub()
    assert failed.returncode == 1 and "trying again next run" in failed.stderr
    hidden.rename(hub.remote)
    hub.add_list("2030-01-03")
    done = hub()
    assert done.returncode == 0, done.stderr
    assert hub.on_github() == ["2030-01-01.sha256", "2030-01-02.sha256", "2030-01-03.sha256",
                               "README.md"]


def test_a_failed_push_after_committing_keeps_the_commit(hub):
    hub.add_list("2030-01-01")
    hook = hub.remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    failed = hub()
    assert failed.returncode == 1 and "will be pushed next run" in failed.stderr
    assert git("rev-list", "--count", "origin/main..HEAD", cwd=hub.clone) == "1"
    hook.unlink()
    assert hub().returncode == 0 and hub.on_github()[0] == "2030-01-01.sha256"


def test_a_changed_old_list_is_refused(hub):
    hub.add_list("2030-01-01")
    hub()
    head = git("rev-parse", "HEAD", cwd=hub.clone)
    path = hub.lists / "2030-01-01.sha256"
    path.chmod(0o644)
    path.write_text(LIST.replace("a", "c"))
    hub.add_list("2030-01-02")
    done = hub()
    assert done.returncode == 1 and "2030-01-01.sha256 in the clone differs" in done.stderr
    assert git("rev-parse", "HEAD", cwd=hub.clone) == head
    assert git("status", "--porcelain", cwd=hub.clone) == ""   # the new list wasn't copied
    assert hub.on_github() == ["2030-01-01.sha256", "README.md"]


def test_rewritten_history_is_refused(hub):
    hub.add_list("2030-01-01")
    hub()
    git("config", "receive.denyNonFastForwards", "false", cwd=hub.remote)
    git("checkout", "--quiet", "--orphan", "other", cwd=hub.seed)
    (hub.seed / "README.md").write_text("Rewritten.\n")
    git("add", "README.md", cwd=hub.seed)
    git(*ME, "commit", "--quiet", "-m", "Rewrite", cwd=hub.seed)
    git("push", "--quiet", "--force", "origin", "other:main", cwd=hub.seed)
    hub.add_list("2030-01-02")
    done = hub()
    assert done.returncode == 1 and "GitHub's main has commits this clone doesn't" in done.stderr
    assert "Nothing was committed or pushed" in done.stderr


def test_an_untracked_file_in_the_clone_is_refused(hub):
    (hub.clone / "notes.txt").write_text("x")
    hub.add_list("2030-01-01")
    done = hub()
    assert done.returncode == 1 and "untracked" in done.stderr
    assert hub.on_github() == ["README.md"]


def test_only_list_names_are_published(hub):
    hub.add_list("2030-01-01")
    (hub.lists / "notes.sha256").write_text("x")
    (hub.lists / ".tmp-abc").write_text("x")
    done = hub()
    assert done.returncode == 0 and "Skipping notes.sha256" in done.stderr
    assert hub.on_github() == ["2030-01-01.sha256", "README.md"]


def test_web_edit_then_recovery_by_reset(hub):
    """README recovery, case 1: an edit on GitHub that touches no list."""
    hub.add_list("2030-01-01")
    hub()
    hub.remote.rename(hub.remote.with_name("away.git"))
    hub.add_list("2030-01-02")
    assert hub().returncode == 1                          # committed, not pushed
    hub.remote.with_name("away.git").rename(hub.remote)
    hub.web_edit("README.md", "Daily hash lists, explained better.\n")
    refused = hub()
    assert refused.returncode == 1 and "GitHub's main has commits" in refused.stderr

    git("fetch", "--quiet", "origin", cwd=hub.clone)
    assert git("diff", "--name-only", "HEAD...origin/main", cwd=hub.clone) == "README.md"
    git("reset", "--quiet", "--hard", "origin/main", cwd=hub.clone)
    done = hub()
    assert done.returncode == 0, done.stderr
    assert hub.on_github() == ["2030-01-01.sha256", "2030-01-02.sha256", "README.md"]


def test_web_edit_of_a_list_then_recovery_by_revert(hub):
    """README recovery, case 2: an edit on GitHub that changed a list."""
    hub.add_list("2030-01-01")
    hub()
    edit = hub.web_edit("2030-01-01.sha256", "tampered\n")
    hub.add_list("2030-01-02")
    assert "GitHub's main has commits" in hub().stderr
    git("fetch", "--quiet", "origin", cwd=hub.clone)
    git("reset", "--quiet", "--hard", "origin/main", cwd=hub.clone)
    assert "2030-01-01.sha256 in the clone differs" in hub().stderr   # still refused
    git(*ME, "revert", "--no-edit", edit, cwd=hub.clone)
    done = hub()
    assert done.returncode == 0, done.stderr
    assert "2030-01-02.sha256" in hub.on_github()          # also fetches
    assert git("show", "origin/main:2030-01-01.sha256", cwd=hub.seed) + "\n" == LIST
    subjects = git("log", "--format=%s", "origin/main", cwd=hub.seed).splitlines()
    assert subjects[:3] == ["Add hash lists: 2030-01-02",
                            'Revert "Edit 2030-01-01.sha256 on the web"',
                            "Edit 2030-01-01.sha256 on the web"]


def test_never_force_pushes():
    text = SCRIPT.read_text()
    pushes = [line for line in text.splitlines() if re.search(r"\bgit\b.*\bpush\b", line)]
    assert pushes and not any(re.search(r"--force|\s-f\b|\+", line) for line in pushes)


def test_usage_errors(tmp_path):
    def run(*args):
        return subprocess.run([str(SCRIPT), *map(str, args)], capture_output=True).returncode
    assert run() == 2 and run(tmp_path) == 2
    assert run(tmp_path / "none", tmp_path) == 2 and run(tmp_path, tmp_path) == 2


def test_the_units_run_as_the_publisher_user():
    service = (REPO / "deploy/systemd/publish-hashes.service").read_text()
    timer = (REPO / "deploy/systemd/publish-hashes.timer").read_text()
    for line in ("User=hashpub", "SupplementaryGroups=collector", "ProtectSystem=strict",
                 "StateDirectory=hashpub", "ExecStart=/opt/forecasting-desk/deploy/"
                 "publish_hashes.sh /var/lib/collector/hashes /var/lib/hashpub/hash-repo"):
        assert f"\n{line}\n" in service, line
    assert "\nOnCalendar=*-*-* *:05:00\n" in timer and "\nPersistent=true\n" in timer


# --- review findings ---

def test_a_run_that_fails_after_copying_does_not_stop_publishing(hub):
    """F7: if a run fails after copying a list in (here the commit fails, as it would
    on a full disk), the clone is left as it was and the next run publishes."""
    hub.add_list("2030-01-01")
    hook = hub.clone / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    assert hub().returncode != 0
    hook.unlink()
    done = hub()
    assert done.returncode == 0, done.stderr
    assert hub.on_github() == ["2030-01-01.sha256", "README.md"]


def test_a_restored_server_gets_its_lists_back_and_keeps_publishing(hub, tmp_path):
    """F8: after a rebuild, the restore must bring back the published lists too.
    Without them, the first tick lists the restored files again under a day the
    hash repo already has, and the publisher refuses from then on."""
    from datetime import datetime, timezone

    from stage2_files import row, write_run

    from collector import hashes

    def day(text):
        return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)

    old = tmp_path / "old-server"
    write_run(old, "2030-01-01T12:00:00+00:00", "full", [row("KXAAA-30JAN01-T1")])
    hashes.write_due_list(old, day("2030-01-02T00:01:00"))
    write_run(old, "2030-01-02T12:00:00+00:00", "full", [row("KXAAA-30JAN02-T1")])
    hashes.write_due_list(old, day("2030-01-03T00:01:00"))
    for path in (old / "hashes").glob("*.sha256"):
        shutil.copy2(path, hub.lists / path.name)
    assert hub().returncode == 0
    assert hub.on_github() == ["2030-01-01.sha256", "2030-01-02.sha256", "README.md"]

    # The server is lost on Jan 3 and rebuilt the same day from the backup.
    def rebuilt(name, restore_lists):
        new = tmp_path / name
        shutil.copytree(old / "snapshots", new / "snapshots")
        if restore_lists:      # from a clone of the hash repo, as the README says
            (new / "hashes").mkdir()
            git("pull", "--quiet", "origin", "main", cwd=hub.seed)
            for path in hub.seed.glob("*.sha256"):
                shutil.copy2(path, new / "hashes" / path.name)
        written = hashes.write_due_list(new, day("2030-01-03T10:01:00"))
        clone = tmp_path / f"{name}-clone"
        git("clone", "--quiet", str(hub.remote), str(clone), cwd=tmp_path)
        done = subprocess.run([str(SCRIPT), str(new / "hashes"), str(clone)], env=ENV,
                              capture_output=True, text=True)
        return written, done

    written, done = rebuilt("snapshots-only", restore_lists=False)
    assert written is not None and done.returncode == 1
    assert "2030-01-02.sha256 in the clone differs" in done.stderr

    written, done = rebuilt("with-lists", restore_lists=True)
    assert written is None and done.returncode == 0, done.stderr

    readme = (REPO / "deploy" / "README.md").read_text()
    restoring = readme[readme.index("**Restoring.**"):readme.index("## 8.")]
    assert "/var/lib/collector/hashes/" in restoring
    assert (restoring.index("/var/lib/collector/hashes/")
            < restoring.index("Then start the timer"))


def test_a_run_stopped_as_the_commit_finishes_keeps_the_commit(hub):
    """F7: if systemd stops a run while the commit is being made and the commit still
    finishes, the committed list stays, and the next run pushes it."""
    hub.add_list("2030-01-01")
    hook = hub.clone / ".git" / "hooks" / "pre-commit"
    # Send TERM to the publisher script (the parent of git), then let the commit go on.
    hook.write_text('#!/bin/sh\nkill -TERM "$(ps -o ppid= -p "$PPID" | tr -d " ")"\nexit 0\n')
    hook.chmod(0o755)
    stopped = hub()
    assert stopped.returncode == 1 and "Committed" not in stopped.stdout
    hook.unlink()
    assert git("status", "--porcelain", cwd=hub.clone) == ""
    done = hub()
    assert done.returncode == 0, done.stderr
    assert hub.on_github() == ["2030-01-01.sha256", "README.md"]


def test_a_damaged_list_is_put_back_from_the_hash_repo(hub, tmp_path):
    """F9: a damaged list stops new lists and makes the publisher refuse. Putting the
    published copy back, as deploy/README.md says, fixes both."""
    from datetime import datetime, timezone

    from stage2_files import row, write_run

    from collector import hashes

    def day(text):
        return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)

    data = tmp_path / "server"
    lists = data / "hashes"

    def publish():
        return subprocess.run([str(SCRIPT), str(lists), str(hub.clone)], env=ENV,
                              capture_output=True, text=True)

    write_run(data, "2030-01-01T12:00:00+00:00", "full", [row("KXAAA-30JAN01-T1")])
    hashes.write_due_list(data, day("2030-01-02T00:01:00"))
    assert publish().returncode == 0

    damaged = lists / "2030-01-01.sha256"
    damaged.chmod(0o644)
    damaged.write_bytes(b"\xff\xfe not text\n")
    write_run(data, "2030-01-02T12:00:00+00:00", "full", [row("KXAAA-30JAN02-T1")])
    with pytest.raises(ValueError, match="cannot read 2030-01-01.sha256"):
        hashes.write_due_list(data, day("2030-01-03T00:01:00"))
    refused = publish()
    assert refused.returncode == 1 and "2030-01-01.sha256 in the clone differs" in refused.stderr

    # The README's steps: move the damaged list aside, put the published copy back.
    shutil.move(damaged, tmp_path / "2030-01-01.sha256.damaged")
    shutil.copy2(hub.clone / "2030-01-01.sha256", damaged)
    damaged.chmod(0o444)
    written = hashes.write_due_list(data, day("2030-01-03T00:01:00"))
    assert written and written.read_text().endswith(
        "  2030-01-02/20300102T120000Z_full.jsonl.gz\n")
    assert written.read_text().count("\n") == 1
    done = publish()
    assert done.returncode == 0, done.stderr
    assert hub.on_github() == ["2030-01-01.sha256", "2030-01-02.sha256", "README.md"]

    readme = (REPO / "deploy" / "README.md").read_text()
    section = readme[readme.index("### If a hash list is damaged"):readme.index("## 9.")]
    assert "/var/lib/hashpub/hash-repo/DAY.sha256 /var/lib/collector/hashes/" in section
