"""`masons-mark check`: a command on exactly what a commit would contain.

What matters: the tree is the one that the commit then records, nothing in the shared folder changes, nobody waits for the
command, and an answer that rests on somebody else's lines is never given as an answer.
"""

from __future__ import annotations

import json
import os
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
                     f'&& test "$(basename "$PWD")" = repo && case "$(git rev-parse --absolute-git-dir)" in {repo}/*) exit 1;; esac')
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
    assert done.stdout == "said\n" and "complained" in done.stderr


def test_a_command_that_cannot_be_started_is_no_answer(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    done = run(repo, ".venv/bin/python -m pytest")
    assert done.returncode == NOT and "--link" in done.stderr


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
    ["--run", "true", "--", "."], ["--run", "true", "--", "../x"], ["--fast", "--run", "true", "--", "f.txt"], ["--run", "true", "--link", "..", "--", "f.txt"]])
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


def test_the_command_is_not_tied_to_the_shared_repository(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    done = run(repo, 'test -z "$GIT_DIR$GIT_WORK_TREE$GIT_INDEX_FILE$MASONS_MARK_STATE_DIR"', env={"GIT_DIR": str(repo / ".git"), "GIT_WORK_TREE": str(repo)})
    assert done.returncode == OK, done.stderr


def test_temporary_files_inside_the_repository_are_refused(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    (repo / "tmp").mkdir()
    done = run(repo, "true", env={"TMPDIR": str(repo / "tmp")})
    assert done.returncode == NOT and "TMPDIR" in done.stderr and list((repo / "tmp").iterdir()) == []


# ── links ────────────────────────────────────────────────────────────────────


def test_an_ignored_file_or_folder_is_there_only_with_a_link(repo):
    (repo / ".gitignore").write_text("deps\n.env\n")
    (repo / "deps").mkdir()
    (repo / "deps/x").write_text("x")
    (repo / ".env").write_text("y")
    command = "test -e deps/x && test -e .env"
    assert run(repo, command, ".gitignore").returncode == FAILED
    assert run(repo, command, ".gitignore", more=("--link", "deps", "--link=.env")).returncode == OK
    assert (repo / "deps/x").read_text() == "x", "deleting the copy does not follow the link"


def test_a_link_to_what_the_commit_has_or_to_nothing_is_refused(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    assert run(repo, "true", more=("--link", "f.txt")).returncode == NOT
    assert run(repo, "true", more=("--link", "nothing")).returncode == NOT


@pytest.mark.parametrize("name", ["mine", "@us/mine"])
def test_a_folder_that_leads_back_to_the_shared_one_is_refused(repo, name):
    (repo / "packages/mine").mkdir(parents=True)
    link = repo / "node_modules" / name
    link.parent.mkdir(parents=True)
    link.symlink_to(repo / "packages/mine")
    edit(repo, A, "line 2\n", "line 2 of A\n")
    done = run(repo, "true", more=("--link", "node_modules"))
    assert done.returncode == NOT and "packages/mine" in done.stderr


def test_uv_leaves_a_linked_environment_alone(repo):
    (repo / ".gitignore").write_text(".venv\n")
    (repo / ".venv").mkdir()
    assert run(repo, 'test "$UV_NO_SYNC" = 1', ".gitignore", more=("--link", ".venv")).returncode == OK
    assert run(repo, 'test "$UV_NO_SYNC" = 1', ".gitignore", env={"UV_PROJECT_ENVIRONMENT": str(repo / ".venv")}).returncode == OK
    assert run(repo, 'test -z "$UV_NO_SYNC"', ".gitignore", env={"UV_NO_SYNC": ""}).returncode == OK


def test_the_rights_of_a_linked_folder_stay_as_they_are(repo):
    (repo / ".gitignore").write_text("deps\n")
    (repo / "deps").mkdir(mode=0o500)
    (repo / "deps").chmod(0o500)
    assert run(repo, "test -d deps", ".gitignore", more=("--link", "deps")).returncode == OK
    assert (repo / "deps").stat().st_mode & 0o777 == 0o500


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


def watched(tmp_path: Path, code: str, installed: dict | None = None) -> list[str]:
    """What the watch writes down when Python runs `code` in a copy of `shared`, with these files among its packages."""
    shared, copy, packages, report = (tmp_path / n for n in ("shared", "copy", "packages", "report"))
    for folder in (shared / "demo", copy / "demo", packages):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "__init__.py").write_text(f"WHERE = {folder.parent.name!r}\n")
    for name, text in (installed or {}).items():
        (packages / name).write_text(text.replace("SHARED", str(shared)))
    env = {**os.environ, "PYTHONPATH": str(Path(check.__file__).parent / "watch"), "PACKAGES": str(packages), "SHARED": str(shared),
           "MASONS_MARK_CHECK": json.dumps({"shared": str(shared), "copy": str(copy), "report": str(report), "linked": []})}
    # `site` reads the start files of the packages before it looks for sitecustomize, so this does the same in that order.
    begin = "import os, site, sys\nsite.addsitedir(os.environ['PACKAGES'])\nsys.modules.pop('sitecustomize', None)\n" \
            "sys.path.insert(0, os.environ['PYTHONPATH'])\nimport sitecustomize\n"
    done = subprocess.run([sys.executable, "-c", begin + code], cwd=copy.parent, env=env, capture_output=True, text=True)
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


def test_what_is_linked_on_purpose_may_be_read(repo):
    package(repo)
    (repo / ".gitignore").write_text("data\n")
    (repo / "data").mkdir()
    (repo / "data/x").write_text("x")
    assert run(repo, PYTHON + """-c "open('data/x')" """, more=("--link", "data")).returncode == OK


def test_another_sitecustomize_still_runs(repo, tmp_path):
    package(repo)
    (tmp_path / "own").mkdir()
    (tmp_path / "own/sitecustomize.py").write_text("import os\nos.environ['OWN'] = 'ran'\n")
    path = os.pathsep.join([os.environ.get("PYTHONPATH", ""), str(tmp_path / "own")])
    assert run(repo, PYTHON + """-c "import os; assert os.environ['OWN'] == 'ran'" """, env={"PYTHONPATH": path}).returncode == OK


def test_the_watch_never_makes_a_command_fail():
    env = {**os.environ, "PYTHONPATH": str(Path(check.__file__).parent / "watch")}
    for given in (None, "", "{", "[]", '{"shared": 1}'):
        env.pop("MASONS_MARK_CHECK", None)
        if given is not None:
            env["MASONS_MARK_CHECK"] = given
        done = subprocess.run([sys.executable, "-c", "print('fine')"], env=env, capture_output=True, text=True)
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


def test_folders_that_the_command_made_read_only_are_deleted_too(repo):
    edit(repo, A, "line 2\n", "line 2 of A\n")
    assert run(repo, "mkdir -p a/b && touch a/b/c && chmod -R a-w a").returncode == OK


# ── no decision of its own ───────────────────────────────────────────────────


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
