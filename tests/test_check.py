"""`masons-mark check`: a command on exactly what a commit would contain.

What matters: the tree is the one that the commit then records, nothing in the shared folder changes, nobody waits for the
command, and an answer that rests on somebody else's lines is never given as an answer.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from masons_mark import check
from masons_mark import commit as C
from masons_mark import ledger as L

from conftest import MM, A, B, as_session, edit, git, mm, shell_edit

OK, FAILED, USAGE, NOT, REFUSED = 0, 1, 2, 3, 5


@pytest.fixture(autouse=True)
def temporary(tmp_path, monkeypatch):
    folder = tmp_path / "temporary"
    folder.mkdir()
    monkeypatch.setenv("TMPDIR", str(folder))
    yield folder
    assert list(folder.iterdir()) == [], "the copy is deleted, whatever happened"


def run(repo: Path, command: str, *paths: str, me: str = A, more: tuple = (), env: dict | None = None):
    return mm(repo, "check", *more, "--run", command, "--", *(paths or ("f.txt",)), env={**as_session(me), **(env or {})})


def both(repo: Path) -> None:
    edit(repo, A, "line 2\n", "line 2 of A\n")
    edit(repo, B, "line 15\n", "line 15 of B\n")


def everything(folder: Path) -> dict:
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file() and "/objects/" not in str(p)}


# ── what is checked is what is committed ─────────────────────────────────────


def test_only_my_lines_are_in_the_copy_and_the_commit_records_the_same_tree(repo):
    both(repo)
    done = run(repo, "grep -q 'of A' f.txt && ! grep -q 'of B' f.txt")
    assert done.returncode == OK, done.stderr
    tree = done.stderr.split("tree ")[1].split(".")[0]
    assert mm(repo, "commit", "-m", "x", "--", "f.txt", env=as_session(A)).returncode == 0
    assert git(repo, "rev-parse", "HEAD^{tree}").stdout.startswith(tree) and len(tree) == 12


def test_a_file_that_the_commit_forgets_is_missing(repo):
    (repo / "helper.py").write_text("X = 1\n")
    (repo / "main.py").write_text("import helper\n")
    command = f"{sys.executable} main.py"
    assert run(repo, command, "main.py").returncode == FAILED
    assert run(repo, command, "main.py", "helper.py").returncode == OK


def test_what_was_staged_by_hand_is_what_is_checked(repo):
    (repo / "f.txt").write_text("staged\n")
    git(repo, "add", "f.txt")
    (repo / "f.txt").write_text("later\n")
    assert run(repo, "grep -qx staged f.txt").returncode == OK
    assert git(repo, "rm", "-qf", "--cached", "f.txt").returncode == 0
    assert run(repo, "test ! -e f.txt").returncode == OK


def test_deleted_files_links_and_the_right_to_run_are_as_in_the_commit(repo):
    (repo / "run.sh").write_text("#!/bin/sh\nexit 0\n")
    (repo / "run.sh").chmod(0o755)
    (repo / "to").symlink_to("run.sh")
    (repo / "f.txt").unlink()
    assert run(repo, "./run.sh && test -L to && ./to && test ! -e f.txt", "run.sh", "to", "f.txt").returncode == OK


def test_the_copy_is_a_repository_with_the_change_staged_on_the_same_commit(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    done = run(repo, f'test "$(git rev-parse HEAD)" = {head} && test "$(git diff --cached --name-only)" = f.txt && git diff --quiet '
                     '&& test "$(basename "$PWD")" = repo && test "$(git rev-parse --absolute-git-dir)" = "$(pwd -P)/.git"')
    assert done.returncode == OK, done.stderr


def test_the_first_commit_can_be_checked(tmp_path):
    new = tmp_path / "new"
    new.mkdir()
    git(new, "init", "-q")
    (new / "a.txt").write_text("a\n")
    done = run(new, "test -e a.txt", "a.txt")
    assert done.returncode == OK, done.stderr


@pytest.mark.parametrize("kind", ["shallow", "worktree", "borrowed", "quoted"])
def test_other_kinds_of_repositories(repo, tmp_path, kind):
    (repo / "f.txt").write_text("second\n")
    git(repo, "commit", "-qam", "second")
    where = tmp_path / ('a "b" ü' if kind == "quoted" else kind)
    if kind == "worktree":
        assert git(repo, "worktree", "add", "-q", str(where)).returncode == 0
    else:
        given = {"shallow": ["--depth=1", f"file://{repo}"], "borrowed": ["--shared", str(repo)], "quoted": [str(repo)]}[kind]
        subprocess.run(["git", "clone", "-q", *given, str(where)], check=True)
    (where / "f.txt").write_text("third\n")
    done = run(where, "grep -qx third f.txt && git log -1 --format=%s | grep -qx second && git status --porcelain | grep -q '^M  f.txt'")
    assert done.returncode == OK, done.stderr


def test_line_ends_are_as_this_repository_wants_them(repo):
    git(repo, "config", "core.autocrlf", "true")
    (repo / "f.txt").write_bytes(b"one\r\ntwo\r\n")
    assert run(repo, f"""{sys.executable} -c "assert open('f.txt','rb').read() == b'one\\r\\ntwo\\r\\n'" """).returncode == OK


def test_the_attributes_of_this_repository_count(repo):
    (repo / ".git/info").mkdir(exist_ok=True)
    (repo / ".git/info/attributes").write_text("*.txt eol=crlf\n")
    (repo / "f.txt").write_bytes(b"one\r\n")
    assert run(repo, f"""{sys.executable} -c "assert open('f.txt','rb').read() == b'one\\r\\n'" """).returncode == OK


def meanwhile(monkeypatch, repo, step):
    """Run the check here, with `step` at the moment that the lines are chosen."""
    monkeypatch.chdir(repo)
    monkeypatch.setenv("MASONS_MARK_SESSION", A)
    before = L.stage
    monkeypatch.setattr(L, "stage", lambda *a, **k: (step(), before(*a, **k))[1])
    return check.run(["--run", "true", "--", "f.txt"])


def test_a_commit_that_lands_meanwhile_is_no_answer(repo, monkeypatch, capfd):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    assert meanwhile(monkeypatch, repo, lambda: git(repo, "commit", "-q", "--allow-empty", "-m", "of somebody else")) == NOT
    assert "another commit landed" in capfd.readouterr().err


def test_a_merge_that_begins_while_it_waits_is_no_answer(repo, monkeypatch, capfd):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("MASONS_MARK_SESSION", A)
    before = C._lock
    monkeypatch.setattr(C, "_lock", lambda r: ((repo / ".git/MERGE_HEAD").write_text(git(repo, "rev-parse", "HEAD").stdout), before(r))[1])
    assert check.run(["--run", "true", "--", "f.txt"]) == NOT
    assert "in progress" in capfd.readouterr().err


def test_the_reasons_of_a_refusal_wait_until_the_lock_is_free(repo, monkeypatch):
    both(repo)
    shell_edit(repo, "line 9\n", "line 9 of nobody\n")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("MASONS_MARK_SESSION", A)
    seen, before = [], L._describe_foreign
    monkeypatch.setattr(L, "_describe_foreign", lambda *a, **k: (seen.append(L.is_held()), before(*a, **k))[1])
    assert check.run(["--run", "true", "--", "f.txt"]) == REFUSED
    assert seen and all(seen) and not L.is_held()


# ── the answers ──────────────────────────────────────────────────────────────


def test_a_command_that_fails(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    done = run(repo, "echo said; echo complained >&2; exit 7")
    assert done.returncode == FAILED and "FAILED (exit 7)" in done.stderr
    passed = run(repo, "true").stderr
    assert re.search(r"tree (\w{12})", done.stderr)[1] == re.search(r"tree (\w{12})", passed)[1]
    assert done.stdout == "said\n" and "complained" in done.stderr


def test_a_command_that_cannot_be_started_is_no_answer(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    (repo / ".git/info").mkdir(exist_ok=True)
    (repo / ".git/info/exclude").write_text(".venv\n__pycache__\n")
    (repo / ".venv").mkdir()
    (repo / ".venv/x").write_text("")
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__/x").write_text("")
    for command in (".venv/bin/python -m pytest", "sh -c '.venv/bin/python; exit 2'"):
        done = run(repo, command)
        assert done.returncode == (NOT if command[0] == "." else FAILED)
        assert "not in the copy, because git ignores it: .venv. If the command needs one: --with .venv" in done.stderr


def test_a_failure_names_the_files_that_were_changed_and_not_named(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    for name, who in (("mine.txt", A), ("theirs.txt", B)):
        L.observe(repo, name, L.UNKNOWN)
        (repo / name).write_text("x\n")
        L.observe(repo, name, who)
    said = run(repo, "false").stderr
    assert "you also changed, and did not name: mine.txt\n" in said
    assert "other sessions have lines that are not committed, so not in the copy, in: theirs.txt\n" in said
    assert "did not name" not in run(repo, "true").stderr
    assert "did not name" not in run(repo, "false", "f.txt", "mine.txt").stderr


def test_a_pipe_does_not_hide_a_failure(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    assert run(repo, "false | cat").returncode == FAILED
    assert run(repo, "true | cat").returncode == OK


def test_a_pipe_that_stops_early_gives_no_answer(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    done = run(repo, "yes | head -1")
    assert done.returncode == NOT and "its result is not known" in done.stderr
    assert run(repo, "exit 141").returncode == FAILED
    assert run(repo, "yes | true").returncode == NOT, "any program can stop reading"


@pytest.mark.parametrize("end, early", [("| head -1", True), ("|head", True), ("2>&1 | /usr/bin/head -n 3", True), ("| grep -q x", True), ("| grep -c -m1 x", True), ("| sed 5q", True),
                                        ("|| head f.txt >&2; exit 1", False), ("| grep x-q", False), ("| tail -1", False), ("| cat; exit 1", False), ("| sed s/q/x/", False)])
def test_a_program_may_fail_because_the_pipe_stopped(repo, end, early):
    """Python ends with 1 when nobody reads on, so the number does not tell the two apart."""
    edit(repo, A, "line 2\n", "line 2 of A\n")
    done = run(repo, f"(echo x-q; exit 1) {end}")
    assert done.returncode == (NOT if early else FAILED), done.stderr
    if early:
        assert run(repo, f"echo x-q x {end}").returncode == OK


def test_without_bash_a_pipe_is_mentioned(repo, monkeypatch, capfd):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("MASONS_MARK_SESSION", A)
    before = check.shutil.which
    monkeypatch.setattr(check.shutil, "which", lambda name, *a, **k: None if name == "bash" else before(name, *a, **k))
    assert check.run(["--run", "false | cat", "--", "f.txt"]) == OK
    assert "only the last part of a pipe decides" in capfd.readouterr().err
    assert check.run(["--run", "false || true", "--", "f.txt"]) == OK
    assert "pipe" not in capfd.readouterr().err


def test_a_commit_that_would_be_refused_is_not_checked(repo):
    both(repo)
    shell_edit(repo, "line 9\n", "line 9 of nobody\n")
    done = run(repo, "echo ran")
    assert done.returncode == REFUSED and "ran" not in done.stdout
    assert mm(repo, "commit", "-m", "x", "--", "f.txt", env=as_session(A)).returncode == C.EXIT_UNSPLITTABLE
    assert run(repo, "grep -q nobody f.txt", more=("--claim", "f.txt")).returncode == OK


def test_a_command_without_a_session_does_not_get_the_lines_of_a_live_one(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    assert run(repo, "true", me="").returncode == REFUSED


def test_a_turn_of_another_session_refuses_as_it_does_for_a_commit(repo):
    def shell(sid, event):
        payload = {"session_id": sid, "hook_event_name": event, "tool_name": "Bash", "tool_use_id": sid + "1", "cwd": str(repo),
                   "tool_input": {"command": "sed -i 's/line 3/line 3 of B/' f.txt"}}
        return mm(repo, "hook", env=as_session(sid), stdin=json.dumps(payload))
    shell(B, "PreToolUse")
    shell_edit(repo, "line 3\n", "line 3 of B\n")
    shell(B, "PostToolUse")
    assert mm(repo, "commit", "-m", "x", "--", "f.txt", env=as_session(A)).returncode == C.EXIT_UNSPLITTABLE
    assert run(repo, "true").returncode == REFUSED


def test_nothing_to_commit_and_ignored_paths(repo):
    assert run(repo, "true").returncode == NOT
    (repo / ".gitignore").write_text("*.log\n")
    (repo / "a.log").write_text("x\n")
    assert run(repo, "true", "a.log").returncode == USAGE


def test_an_interrupted_commit_is_left_to_repair(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    L.begin_inflight(repo, git(repo, "rev-parse", "HEAD").stdout.strip(), ["f.txt"], tree=git(repo, "write-tree").stdout.strip())
    done = run(repo, "true")
    assert done.returncode == NOT and "repair" in done.stderr
    assert L._read_inflight(repo) is not None


@pytest.mark.parametrize("args", [
    [], ["--run", "true"], ["--", "f.txt"], ["--run", "true", "--"], ["--run", "", "--", "f.txt"], ["--run", "a", "--run", "b", "--", "f.txt"],
    ["--timeout", "0", "--run", "true", "--", "f.txt"], ["--timeout=x", "--run", "true", "--", "f.txt"], ["--run"], ["f.txt"],
    ["--run", "true", "--", "."], ["--run", "true", "--", "../x"], ["--fast", "--run", "true", "--", "f.txt"], ["--run", "true", "--with", "..", "--", "f.txt"], ["--run", "true", "--link", "f.txt", "--", "f.txt"]])
def test_a_wrong_call_is_a_usage_error(repo, args):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    assert mm(repo, "check", *args, env=as_session(A)).returncode == USAGE


def test_a_command_that_repairs_the_copy_says_that_the_commit_is_not_repaired(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    done = run(repo, "echo formatted >> f.txt")
    assert done.returncode == OK and "NOTE the command changed f.txt in the copy" in done.stderr


# ── the shared folder ────────────────────────────────────────────────────────


@pytest.mark.parametrize("command", ["echo x > f.txt; echo y > new.txt; git add -A; git -c user.name=t -c user.email=t@t commit -qm z", "false"])
def test_nothing_in_the_shared_folder_changes(repo, command):
    both(repo)
    (repo / "other.txt").write_text("staged by B\n")
    git(repo, "add", "other.txt")
    before, refs = everything(repo), git(repo, "for-each-ref").stdout
    run(repo, command)
    after = everything(repo)
    assert {k for k in {**before, **after} if before.get(k) != after.get(k)} <= {".git/masons-mark-commit.lock"}
    assert git(repo, "for-each-ref").stdout == refs


def test_the_command_runs_outside_the_commit_lock(repo, tmp_path):
    both(repo)
    here, on = tmp_path / "here", tmp_path / "on"
    checking = subprocess.Popen([*MM, "check", "--run", f"touch {here}; while ! test -e {on}; do sleep 0.05; done", "--", "f.txt"],
                                cwd=repo, env={**os.environ, **as_session(A)}, stderr=subprocess.PIPE)
    try:
        wait_for(here)
        assert mm(repo, "commit", "-m", "B", "--", "f.txt", env={**as_session(B), "MASONS_MARK_LOCK_WAIT": "5"}).returncode == 0
    finally:
        on.touch()
        checking.communicate(timeout=60)
    assert checking.returncode == OK


def test_without_a_list_of_variables_from_git_there_is_no_copy(repo, monkeypatch, capfd):
    """With GIT_DIR and GIT_WORK_TREE of the shared folder, what makes the copy would write there."""
    edit(repo, A, "line 2\n", "line 2 of A\n")
    before, real = everything(repo), check.subprocess.run
    monkeypatch.chdir(repo)
    for name, value in (("MASONS_MARK_SESSION", A), ("GIT_DIR", str(repo / ".git")), ("GIT_WORK_TREE", str(repo))):
        monkeypatch.setenv(name, value)
    assert check.run(["--run", 'test "$(git rev-parse --show-toplevel)" = "$(pwd -P)" && test -z "$GIT_DIR$GIT_WORK_TREE"', "--", "f.txt"]) == OK
    monkeypatch.setattr(check.subprocess, "run", lambda args, *a, **k: subprocess.CompletedProcess(args, 1, "", "") if "--local-env-vars" in args else real(args, *a, **k))
    assert check.run(["--run", "true", "--", "f.txt"]) == NOT and "which variables" in capfd.readouterr().err
    monkeypatch.setattr(check, "_environment", lambda repo: dict(os.environ))
    monkeypatch.setattr(check.subprocess, "run", real)
    assert check.run(["--run", "true", "--", "f.txt"]) == NOT and "a repository of its own" in capfd.readouterr().err
    changed = {k for k, v in everything(repo).items() if before.get(k) != v}
    assert changed <= {".git/masons-mark-commit.lock"} and (repo / "f.txt").read_text().count("of A") == 1


def test_the_copy_has_the_tags(repo):
    git(repo, "tag", "v1.2")
    git(repo, "tag", "-am", "said", "v1.3")
    edit(repo, A, "line 2\n", "line 2 of A\n")
    assert run(repo, 'test "$(git describe)" = v1.3 && test "$(git describe --tags --match v1.2)" = v1.2').returncode == OK


def test_the_command_is_not_tied_to_the_shared_repository(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    done = run(repo, 'test -z "$GIT_DIR$GIT_WORK_TREE$GIT_INDEX_FILE$MASONS_MARK_STATE_DIR"', env={"GIT_DIR": str(repo / ".git"), "GIT_WORK_TREE": str(repo)})
    assert done.returncode == OK, done.stderr


def test_temporary_files_inside_the_repository_are_refused(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    (repo / "tmp").mkdir()
    done = run(repo, "true", env={"TMPDIR": str(repo / "tmp")})
    assert done.returncode == NOT and "TMPDIR" in done.stderr and list((repo / "tmp").iterdir()) == []


# ── Python that reaches back ─────────────────────────────────────────────────


PYTHON = f"{sys.executable} "


def package(repo: Path) -> None:
    (repo / "src/demo").mkdir(parents=True)
    (repo / "src/demo/__init__.py").write_text("X = 1\n")
    (repo / "use.py").write_text("import demo\nassert demo.X == 1, demo.__file__\n")
    git(repo, "add", "src", "use.py")
    git(repo, "commit", "-qm", "package")
    edit(repo, B, "X = 1\n", "X = 2\n", "src/demo/__init__.py")
    edit(repo, A, "line 2\n", "line 2 of A\n")


def test_a_package_that_points_to_the_shared_folder_points_to_the_copy(repo):
    package(repo)
    env = {"PYTHONPATH": os.pathsep.join([os.environ.get("PYTHONPATH", ""), str(repo / "src")])}
    assert subprocess.run([sys.executable, "use.py"], cwd=repo, env={**os.environ, **env}, capture_output=True).returncode == 1
    done = run(repo, PYTHON + "use.py && cd / && " + PYTHON + '-c "import demo; assert demo.X == 1"', env=env)
    assert done.returncode == OK, done.stderr


def watched(tmp_path: Path, code: str, installed: dict | None = None, prefix: str = "") -> list[str]:
    """What the watch writes down when Python runs `code` in a copy of `shared`, with these files among its packages."""
    shared, copy, packages, report = (tmp_path / n for n in ("shared", "copy", "packages", "report"))
    for folder in (shared / "demo", copy / "demo", packages):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "__init__.py").write_text(f"WHERE = {folder.parent.name!r}\n")
    for name, text in (installed or {}).items():
        (packages / name).write_text(text.replace("SHARED", str(shared)))
    env = {**os.environ, "PYTHONPATH": str(Path(check.__file__).parent / "watch"), "PACKAGES": str(packages), "SHARED": str(shared),
           "MASONS_MARK_CHECK": json.dumps({"shared": str(shared), "copy": str(copy), "report": str(report)})}
    # `site` reads the start files of the packages before it looks for sitecustomize, so this does the same in that order.
    begin = (f"import sys\nsys.prefix = {str(shared / prefix)!r}\n" if prefix else "") + "import os, site, sys\nsite.addsitedir(os.environ['PACKAGES'])\nsys.modules.pop('sitecustomize', None)\n" \
            "sys.path.insert(0, os.environ['PYTHONPATH'])\nimport sitecustomize\n"
    done = subprocess.run([sys.executable, *(["-S"] if prefix else []), "-c", begin + code], cwd=copy.parent, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return check._opened(report, shared)


#: What setuptools writes for a package that it cannot install with a folder alone.
TABLE = """
import sys
from importlib.util import spec_from_file_location
MAPPING = {"demo": "SHARED/demo"}
class Finder:
    @classmethod
    def find_spec(cls, name, path=None, target=None):
        return spec_from_file_location(name, MAPPING[name] + "/__init__.py") if name in MAPPING else None
sys.meta_path.append(Finder)
"""


def test_a_package_that_is_installed_with_a_table_comes_from_the_copy(tmp_path):
    files = {"__editable___demo_finder.py": TABLE, "demo.pth": "import __editable___demo_finder\n"}
    assert watched(tmp_path, "import demo; assert demo.WHERE == 'copy', demo.__file__", files) == []


def test_another_kind_of_table_is_reported(tmp_path):
    files = {"_other_finder.py": TABLE, "demo.pth": "import _other_finder\n"}
    assert "demo/__init__.py" in watched(tmp_path, "import demo; assert demo.WHERE == 'shared'", files)


def test_a_folder_that_the_copy_lacks_is_used_and_reported(tmp_path):
    code = "import os; p = os.environ['SHARED'] + '/built'; assert p in sys.path; import made"
    (tmp_path / "shared/built").mkdir(parents=True)
    (tmp_path / "shared/built/made.py").write_text("")
    assert "built/made.py" in watched(tmp_path, code, {"built.pth": "SHARED/built\n"})


@pytest.mark.parametrize("prefix, reported", [("env", ["demo/__init__.py"]), (".", ["env/own.py", "demo/__init__.py"])])
def test_the_files_of_the_python_that_runs_are_nobodys_work(tmp_path, prefix, reported):
    (tmp_path / "shared/env").mkdir(parents=True)
    (tmp_path / "shared/env/own.py").write_text("")
    assert watched(tmp_path, "for f in ('/env/own.py', '/demo/__init__.py'): open(os.environ['SHARED'] + f)", prefix=prefix) == reported


def test_the_folder_of_the_system_is_not_the_folder_of_its_python(tmp_path):
    """A project in /usr/src/app, with the Python of /usr."""
    code = "sys.prefix = os.path.dirname(os.environ['SHARED']); sys.audit"
    assert watched(tmp_path, code + "; open(os.environ['SHARED'] + '/demo/__init__.py')", prefix="..") == ["demo/__init__.py"]


def test_a_link_to_a_file_of_the_shared_folder_is_seen_through(tmp_path):
    code = "os.symlink(os.environ['SHARED'] + '/demo/__init__.py', 'link'); open('link')"
    assert watched(tmp_path, code) == ["demo/__init__.py"]


def test_a_compiled_module_of_the_shared_folder_is_reported(tmp_path):
    code = "sys.audit('import', 'fast', os.environ['SHARED'] + '/fast.so', None, None, None)"
    assert watched(tmp_path, code) == ["fast.so"]


@pytest.mark.parametrize("code", [
    "open(r'{0}/f.txt').read()", "import runpy; runpy.run_path(r'{0}/src/demo/__init__.py')",
    "import os\nif os.fork() == 0:\n    open(r'{0}/f.txt').read()\n    os._exit(0)\nos.wait()"])
def test_a_file_of_the_shared_folder_makes_it_no_check(repo, code, tmp_path):
    package(repo)
    script = tmp_path / "script.py"
    for end in ("", "\nraise SystemExit(1)"):
        script.write_text(code.format(repo) + end)
        done = run(repo, PYTHON + str(script))
        assert done.returncode == NOT and "shared folder" in done.stderr, done.stderr
        assert "PASSED" not in done.stderr and "FAILED" not in done.stderr


def test_a_name_that_leads_to_the_shared_folder_is_seen_through(repo, tmp_path):
    package(repo)
    (tmp_path / "other-name").symlink_to(repo)
    done = run(repo, PYTHON + f"""-c "open(r'{tmp_path}/other-name/f.txt')" """)
    assert done.returncode == NOT and "f.txt" in done.stderr


def test_another_sitecustomize_still_runs(repo, tmp_path):
    package(repo)
    (tmp_path / "own").mkdir()
    (tmp_path / "own/sitecustomize.py").write_text("import builtins\nbuiltins.OWN = 'ran'\n")     # not inherited, as a variable would be
    path = os.pathsep.join([os.environ.get("PYTHONPATH", ""), str(tmp_path / "own")])
    assert run(repo, PYTHON + """-c "assert OWN == 'ran'" """, env={"PYTHONPATH": path}).returncode == OK


def test_the_watch_never_makes_a_command_fail():
    env = {**os.environ, "PYTHONPATH": str(Path(check.__file__).parent / "watch")}
    for given in (None, "", "{", "[]", '{"shared": 1}'):
        env.pop("MASONS_MARK_CHECK", None)
        if given is not None:
            env["MASONS_MARK_CHECK"] = given
        for code in ("print('fine')", "import _masons_mark_watch; _masons_mark_watch.begin(); print('fine')"):
            done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
            assert (done.returncode, done.stdout, done.stderr) == (0, "fine\n", "")


# ── the end ──────────────────────────────────────────────────────────────────


def wait_for(path: Path, secs: float = 20) -> None:
    end = time.monotonic() + secs
    while not path.exists():
        assert time.monotonic() < end, f"{path} did not appear"
        time.sleep(0.05)


def alive(pid: int) -> bool:
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


@pytest.mark.parametrize("how, code", [("ends", OK), ("timeout", NOT), (signal.SIGTERM, 143), (signal.SIGINT, 130)])
def test_what_the_command_started_ends_with_it(repo, tmp_path, how, code):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    pid = tmp_path / "pid"
    command = f"sleep 300 & echo $! > {pid}.new; mv {pid}.new {pid}; " + ("true" if how == "ends" else "wait")
    more = ["--timeout", "2"] if how == "timeout" else []
    checking = subprocess.Popen([*MM, "check", *more, "--run", command, "--", "f.txt"], cwd=repo, env={**os.environ, **as_session(A)},
                                stderr=subprocess.PIPE, text=True)
    wait_for(pid)
    if isinstance(how, signal.Signals):
        checking.send_signal(how)
    said = checking.communicate(timeout=60)[1]
    assert checking.returncode == code, said
    end = time.monotonic() + 10
    while alive(int(pid.read_text())):
        assert time.monotonic() < end
        time.sleep(0.05)


def test_what_does_not_listen_is_killed(repo, tmp_path):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    pid = tmp_path / "pid"
    code = f"import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open(r'{pid}', 'w').write(str(os.getpid())); time.sleep(300)"
    done = run(repo, f'exec {sys.executable} -c "{code}"', more=("--timeout", "3"))
    assert done.returncode == NOT and not alive(int(pid.read_text()))


@pytest.mark.parametrize("during", ["_remove", "_end"])
def test_a_stop_while_it_cleans_up_waits_for_that(repo, monkeypatch, tmp_path, during):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("MASONS_MARK_SESSION", A)
    real, done = getattr(check, during), []

    def stopped(what):
        os.kill(os.getpid(), signal.SIGTERM)
        real(what)
        done.append(what)
    monkeypatch.setattr(check, during, stopped)
    assert check.run(["--run", "sleep 60 & true", "--", "f.txt"]) == 128 + signal.SIGTERM
    assert len(done) == 1


def test_folders_that_the_command_made_read_only_are_deleted_too(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    assert run(repo, "mkdir -p a/b && touch a/b/c && chmod -R a-w a").returncode == OK


def test_a_folder_that_the_copy_links_to_keeps_its_rights(repo, tmp_path):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    (tmp_path / "far").mkdir()
    (tmp_path / "far").chmod(0o500)
    assert run(repo, f"ln -s {tmp_path}/far link").returncode == OK
    assert (tmp_path / "far").stat().st_mode & 0o777 == 0o500


def test_an_ignored_file_deep_in_a_package_is_mentioned(repo):
    (repo / "src/pkg").mkdir(parents=True)
    (repo / "src/pkg/__init__.py").write_text("")
    (repo / ".gitignore").write_text("_version.py\n*.pyc\nzz\n__pycache__\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "package")
    (repo / "src/pkg/_version.py").write_text("")
    (repo / "src/pkg/x.pyc").write_text("")
    (repo / "zz").write_text("")
    edit(repo, A, "line 2\n", "line 2 of A\n")
    assert "ignores it: zz, src/pkg/_version.py. If the command needs one: --with zz\n" in run(repo, "false").stderr
    said = run(repo, "cat src/pkg/_version.py").stderr
    assert "ignores it: src/pkg/_version.py, zz. If the command needs one: --with src/pkg/_version.py\n" in said
    assert run(repo, "cat src/pkg/_version.py", more=("--with", "src/pkg/_version.py")).returncode == OK


# ── no decision of its own ───────────────────────────────────────────────────


def test_a_check_leaves_no_trace_in_the_records(repo, isolated):
    both(repo)
    shell_edit(repo, "line 9\n", "line 9 of nobody\n")
    (repo / "f.txt").write_text((repo / "f.txt").read_text() + "in the middle of an edit\n")
    def records():
        return {str(p.relative_to(isolated)): (p.read_bytes(), p.stat().st_mtime_ns) for p in isolated.rglob("*") if p.is_file()}
    before = records()
    assert before
    for me in (A, B):
        for more in ((), ("--claim", "f.txt")):
            run(repo, "true", me=me, more=more)
    assert records() == before


@pytest.mark.parametrize("times, code, record", [(1, OK, ""), (1, OK, "back"), (99, NOT, "lines"), (99, NOT, "turns")])
def test_an_edit_that_is_reported_while_it_looks_is_not_nobodys(repo, monkeypatch, capfd, times, code, record):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("MASONS_MARK_SESSION", A)
    real, state, done = check._own_records, os.environ["MASONS_MARK_STATE_DIR"], []
    if record == "back":                            # after a day B is no longer live, and comes back
        edit(repo, B, "line 15\n", "line 15 of B\n")
        os.utime(L.state_root(repo) / "live" / L._digest(B), (1, 1))

    def copied(*args):
        seen = real(*args)
        if len(done) < times:
            assert os.environ["MASONS_MARK_STATE_DIR"] == state
            done.append(1)
            if record == "back":
                L.touch_live(repo, B)
            elif times == 1:
                edit(repo, B, "line 15\n", "line 15 of B\n")
            elif record == "lines":
                os.utime(L._record_path(repo, "f.txt"))
            else:
                turns = check.T._state_path(repo)
                turns.parent.mkdir(exist_ok=True)
                turns.write_text(json.dumps(check.T._load(turns)))
        return seen
    monkeypatch.setattr(check, "_own_records", copied)
    assert check.run(["--run", "! grep 'of B' f.txt", "--", "f.txt"]) == code
    assert times == 1 or "kept changing" in capfd.readouterr().err


@pytest.mark.parametrize("more", [(), ("--claim", "f.txt")])
def test_a_name_that_the_look_takes_out_of_the_records_is_no_change(repo, more):
    both(repo)
    (repo / "f.txt").write_text((repo / "f.txt").read_text().replace("line 15 of B", "line 15"))      # undone in a shell that nobody watches
    for mark in (L.state_root(repo) / "live").iterdir():
        if more:                                    # also when nobody counts as live any more
            os.utime(mark, (1, 1))
    done = run(repo, "grep 'of A' f.txt", more=more)
    assert done.returncode == OK, done.stderr


def test_lines_of_a_session_that_is_long_gone_go_along_as_in_a_commit(repo):
    both(repo)
    assert run(repo, "! grep 'of B' f.txt").returncode == OK
    os.utime(L.state_root(repo) / "live" / L._digest(B), (1, 1))
    assert run(repo, "grep 'of B' f.txt").returncode == OK


def test_the_index_of_the_shared_folder_is_not_refreshed(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    (repo / "g.txt").write_text("g\n")
    git(repo, "add", "g.txt")
    os.utime(repo / "g.txt", (1, 1))                # `git status` would write down the new time
    before = (repo / ".git/index").read_bytes()
    for command in ("true", "false"):
        run(repo, command)
    assert (repo / ".git/index").read_bytes() == before


def test_a_check_takes_no_line_and_no_turn(repo):
    both(repo)
    shell_edit(repo, "line 9\n", "line 9 of nobody\n")
    before = [L.evaluate(repo, "f.txt", s) for s in (A, B)]
    for me in (A, B):
        run(repo, "true", me=me)
        run(repo, "true", me=me, more=("--claim", "f.txt"))
    assert [L.evaluate(repo, "f.txt", s) for s in (A, B)] == before


def test_the_list_of_commands_names_it(repo):
    assert "check --run" in mm(repo, "--help").stdout
    assert mm(repo, "check", "--help").returncode == 0
