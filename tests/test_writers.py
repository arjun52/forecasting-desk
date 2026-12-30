"""Only storage.py and state.py may write, rename, change or delete files.

storage.write_once is the one way to create a file under snapshots/ or
hashes/, and state.py is the one module that writes under state/. Making a
folder (mkdir) and the log file handler in __main__.py, which writes logs/,
are outside this check: neither touches snapshots/, hashes/ or state/.
"""

import ast

import pytest
from conftest import REPO

ALLOWED = {"storage.py", "state.py"}
METHODS = {"write_text", "write_bytes", "unlink", "rename", "chmod", "lchmod", "rmdir", "touch",
           "symlink_to", "hardlink_to", "link_to", "truncate"}
MODULE_CALLS = {
    "os": {"replace", "rename", "renames", "remove", "unlink", "rmdir", "removedirs", "chmod",
           "fchmod", "lchmod", "chown", "link", "symlink", "open", "fdopen", "truncate",
           "ftruncate", "utime"},
    "shutil": {"move", "copy", "copy2", "copyfile", "copytree", "copymode", "copystat",
               "rmtree", "chown"},
    "tempfile": {"mkstemp", "mkdtemp", "NamedTemporaryFile", "TemporaryFile",
                 "SpooledTemporaryFile"},
}


FILE_MODULES = {"gzip", "io", "bz2", "lzma", "codecs", "builtins"}


def _mode(call: ast.Call):
    """The mode given to open(path, mode), gzip.open(path, mode) or path.open(mode)."""
    for keyword in call.keywords:
        if keyword.arg == "mode":
            return keyword.value
    func = call.func
    on_a_path = (isinstance(func, ast.Attribute)
                 and not (isinstance(func.value, ast.Name) and func.value.id in FILE_MODULES))
    position = 0 if on_a_path else 1
    return call.args[position] if len(call.args) > position else None


def writes(source: str) -> list[str]:
    """Every call in the source that could write, rename, change or delete a file."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        owner = func.value.id if (isinstance(func, ast.Attribute)
                                  and isinstance(func.value, ast.Name)) else None
        if owner in MODULE_CALLS and name in MODULE_CALLS[owner]:
            found.append(f"line {node.lineno}: {owner}.{name}")
        elif isinstance(func, ast.Attribute) and name in METHODS:
            found.append(f"line {node.lineno}: .{name}()")
        elif (isinstance(func, ast.Attribute) and name == "replace"
              and len(node.args) == 1 and not node.keywords):
            found.append(f"line {node.lineno}: Path.replace()")   # str.replace takes two
        elif name == "open":
            mode = _mode(node)
            if mode is not None and not (isinstance(mode, ast.Constant)
                                         and isinstance(mode.value, str)
                                         and not set(mode.value) & set("wax+")):
                found.append(f"line {node.lineno}: open() for writing")
    return found


@pytest.mark.parametrize("path", sorted((REPO / "collector").glob("*.py")), ids=lambda p: p.name)
def test_only_storage_and_state_write_files(path):
    if path.name in ALLOWED:
        return
    assert writes(path.read_text()) == [], path.name


def test_the_new_modules_are_checked():
    names = {path.name for path in (REPO / "collector").glob("*.py")}
    assert {"hashes.py"} <= names


@pytest.mark.parametrize("source", [
    "p.write_text('x')", "p.write_bytes(b'x')", "p.unlink()", "p.rename(q)", "p.chmod(0o644)",
    "p.replace(q)", "os.replace(a, b)", "os.remove(a)", "os.chmod(a, 0o644)", "os.link(a, b)",
    "shutil.rmtree(d)", "shutil.move(a, b)", "shutil.copy(a, b)", "tempfile.mkstemp()",
    "open(p, 'w')", "open(p, 'ab')", "open(p, mode='r+')", "gzip.open(p, 'wt')",
    "p.open('x')", "p.open('w', encoding='utf-8')", "open(p, m)", "os.open(p, os.O_RDONLY)",
    "p.touch()"])
def test_the_check_catches_each_kind_of_write(source):
    assert len(writes(source)) == 1, source


@pytest.mark.parametrize("source", [
    "open(p)", "open(p, 'rb')", "gzip.open(p, 'rt', encoding='utf-8')", "p.read_text()",
    "p.open()", "p.open('rb')",
    "text.replace('a', 'b')", "moment.replace(minute=0)", "p.mkdir(parents=True)",
    "storage.write_once(p, b'x')", "shutil.disk_usage(d)"])
def test_the_check_allows_reading(source):
    assert writes(source) == [], source
