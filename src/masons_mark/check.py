"""Run a command on exactly what a commit of the named paths would contain.

In a shared folder a test run says little about your commit: it also sees the lines that others are still
writing, and it sees files that you forgot to name. This builds the tree that `masons-mark commit` would record now,
puts it in a clean copy outside the repository, runs the command there, and deletes the copy.

* The tree is built under the commit lock, with the same steps as a commit. The command runs after the lock is
  released: a long test run holds nobody up. Nothing is committed, and nothing in the shared folder changes.
* The copy holds committed and committable files only. What git ignores (an environment, a build) is not there; `--link`
  puts a link to it in the copy.
* A Python package that was installed "editable" points back to the shared folder. `watch/sitecustomize.py` lets it point
  to the copy, and reports every shared file that Python opens all the same. Then the result says nothing about the
  commit, and the answer is "not checked", whatever the command said.

Exit codes:

    0  the command succeeded
    1  the command failed
    2  usage error, or a merge/rebase/cherry-pick is in progress
    3  not checked: there is nothing to commit, the copy could not be made, or the command could not be started,
       was stopped by --timeout, or used files of the shared folder
    5  a commit of these paths would be refused now; the text says why
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import commit as C
from . import ledger as L
from . import turns as T

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_NOT_CHECKED, EXIT_REFUSED = 0, 1, 2, 3, 5
COPIED_CONFIG = r"^(core\.(autocrlf|eol|safecrlf|symlinks|filemode|ignorecase)|filter\..*|user\.(name|email)|extensions\.objectformat)$"
SHOWN = 5                       # files that are named in a message

USAGE = """\
usage: masons-mark check [--link <path>]... [--claim <path>]... [--timeout <seconds>] --run '<command>' -- <path>...

Run a command (through sh) on exactly what `masons-mark commit` would commit for these paths: the last
commit plus your own lines, in a clean copy outside the repository. Use it before you commit.
--link <path> puts a link to an ignored file or folder in the copy, such as .venv or node_modules.
Exit 0: the command succeeded. 1: it failed. 3: not checked, and the text says why. 5: this commit
would be refused.
"""


class NotChecked(Exception):
    """There is no answer. The text says why."""


class Refused(Exception):
    """A commit would be refused now. The reasons are printed already."""


@dataclass
class Options:
    command: str = ""
    links: list[str] = field(default_factory=list)
    claims: list[str] = field(default_factory=list)
    limit: int = 0
    paths: list[str] = field(default_factory=list)


def _say(text: str) -> None:
    print(f"masons-mark check: {text}", file=sys.stderr, flush=True)


def parse_args(argv: list[str]) -> Options:
    opts, rest = Options(), list(argv)
    while rest:
        arg = rest.pop(0)
        if arg == "--":
            opts.paths = rest
            break
        if arg in ("-h", "--help"):
            print(USAGE, end="")
            raise SystemExit(EXIT_OK)
        name, given, value = arg.partition("=")
        if name not in ("--run", "--link", "--claim", "--timeout"):
            raise C.UsageError(f"unknown option {arg!r}" if arg.startswith("-") else f"unexpected {arg!r}: put the paths after `--`")
        if not given:
            if not rest:
                raise C.UsageError(f"{name} needs a value")
            value = rest.pop(0)
        if not value.strip():
            raise C.UsageError(f"{name} needs a value")
        if name == "--run":
            if opts.command:
                raise C.UsageError("--run can be given once; join commands with `&&`")
            opts.command = value
        elif name == "--timeout":
            if not (value.isascii() and value.isdigit() and int(value) > 0):
                raise C.UsageError("--timeout needs a number of seconds")
            opts.limit = int(value)
        else:
            (opts.links if name == "--link" else opts.claims).append(value)
    if not opts.command:
        raise C.UsageError("name the command: --run '<command>'")
    if not opts.paths:
        raise C.UsageError("name the paths of the commit after `--`")
    return opts


# ── what the commit would contain ────────────────────────────────────────────


def _tree(repo: Path, opts: Options, paths: list[str], me: str, index: str) -> tuple[str, str, list[str]]:
    """(HEAD, tree, files): what `commit._commit_locked` would record now, with its steps in its order.

    The caller holds the commit lock. Raises Refused when a commit would be refused."""
    env = {k: v for k, v in os.environ.items() if k != "GIT_INDEX_FILE"}
    genv = {**env, "GIT_INDEX_FILE": index}
    if L._read_inflight(repo) is not None:
        raise NotChecked(f"an earlier commit was interrupted. Run `{L.COMMAND} repair` first")
    head = L.head_sha(repo, env=env)
    if C._git(repo, "read-tree", *([head] if head else ["--empty"]), env=genv).returncode != 0:
        raise NotChecked("HEAD could not be read")
    claims, split = opts.claims + L.claims_from_env(env), []
    if me:
        result = L.stage(repo, index, me, paths, claims, env=env)
        if result.code == C.EXIT_UNSPLITTABLE:
            raise Refused
        if result.code != 0:
            raise NotChecked("`git add` failed")
        split = result.split
    else:
        if not L.is_off(env) and (busy := C._live_owned(repo, paths, genv, env)):
            _say("these files hold uncommitted lines of a live session, and this command has no session identity: "
                 + ", ".join(busy) + ". Set MASONS_MARK_SESSION.")
            raise Refused
        added = C._git(repo, "add", "-A", "--", *paths, env=genv)
        if added.returncode != 0:
            raise NotChecked("`git add` failed: " + added.stderr.strip())
    C._copy_shared_staging(repo, paths, genv, set(split))
    files = L._nul(C._git(repo, "diff", "--cached", "--name-only", "-z", "--no-renames", head or L.EMPTY_TREE, env=genv).stdout)
    if not files:
        raise NotChecked("there is nothing to commit in these paths")
    try:
        refused, _ = T.commit_check(repo, files, me, claims, env)
    except Exception as exc:  # noqa: BLE001 - as in a commit: turns only add refusals
        refused = []
        _say(f"turn-taking skipped after internal error {type(exc).__name__}: {exc}")
    if refused:
        _say(T.explain_commit(refused))
        raise Refused
    wrote = C._git(repo, "write-tree", env=genv)
    tree = wrote.stdout.strip()
    if wrote.returncode != 0 or not L._OBJECT_ID.fullmatch(tree):
        raise NotChecked("the tree could not be written")
    if L.head_sha(repo, env=env) != head:
        raise NotChecked("another commit landed meanwhile. Run the check again")
    return head, tree, files


def _build(repo: Path, opts: Options, paths: list[str], me: str) -> tuple[str, str, list[str]]:
    lock = C._lock(repo)
    if lock is None:
        raise NotChecked(f"a commit held the lock for {C.lock_wait_secs()} s")
    try:
        if busy := L.operation_in_progress(repo):
            raise NotChecked(f"{busy} is in progress")
        with L.held(), tempfile.TemporaryDirectory(prefix="masons-mark-index.") as folder:
            return _tree(repo, opts, paths, me, os.path.join(folder, "index"))
    finally:
        lock.close()


# ── the copy ─────────────────────────────────────────────────────────────────


def _environment(repo: Path) -> dict[str, str]:
    """This environment without what ties it to the shared repository."""
    tied = subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, timeout=30).stdout.split()
    return {k: v for k, v in os.environ.items() if k not in {*tied, "MASONS_MARK_STATE_DIR", "OLDPWD"}}


def _copy(repo: Path, copy: Path, head: str, tree: str, env: dict[str, str]) -> None:
    """A repository of its own with this HEAD and the tree in its index and folder. It borrows the objects."""
    def git(*args: str, where: Path = copy) -> str:
        out = subprocess.run(["git", "-C", str(where), *args], capture_output=True, env=env, timeout=600)
        if out.returncode != 0:
            raise NotChecked("the copy could not be made: " + (L._dec(out.stderr).strip() or f"git {args[0]} failed"))
        return L._dec(out.stdout)

    copy.mkdir()
    form = git("rev-parse", "--show-object-format", where=repo).strip()
    git("init", "-q", "--template=", f"--object-format={form}")
    common, mine = L.git_common_dir(repo).resolve(), copy / ".git"
    for folder in ("objects/info", "info"):
        (mine / folder).mkdir(parents=True, exist_ok=True)
    objects = str(common / "objects")
    if "\n" in objects:
        raise NotChecked("the path of the repository contains a line break")
    # In quotes, as git reads a path with a special first character or a quote in it.
    quoted = objects.replace("\\", "\\\\").replace('"', '\\"')
    (mine / "objects/info/alternates").write_bytes(os.fsencode(f'"{quoted}"\n'))
    for name in ("shallow", "info/attributes"):
        if (common / name).is_file():
            shutil.copyfile(common / name, mine / name)
    settings = subprocess.run(["git", "-C", str(repo), "config", "--local", "-z", "--get-regexp", COPIED_CONFIG],
                              capture_output=True, env=env, timeout=30).stdout
    for entry in L._nul(L._dec(settings)):
        key, _, value = entry.partition("\n")
        if key != "extensions.objectformat":
            git("config", "--add", key, value)
    if head:
        git("update-ref", "--no-deref", "HEAD", head)
    git("read-tree", tree)
    git("checkout-index", "-a", "-f", "-q")
    git("update-index", "-q", "--refresh")


def _link(repo: Path, copy: Path, links: list[str]) -> list[str]:
    """Put a link to each of these in the copy. Returns where they lead."""
    shared, led = os.path.realpath(repo), []
    for rel in links:
        source, target = repo / rel, copy / rel
        if not os.path.lexists(source):
            raise NotChecked(f"--link {rel}: there is no such file or folder")
        if os.path.lexists(target):
            raise NotChecked(f"--link {rel}: it is part of the commit, so the copy has its own. Link only what git ignores")
        real = os.path.realpath(source)
        # A package of this repository inside node_modules is a link to its folder here, with everybody's lines.
        around = [e for e in _entries(real)] if os.path.isdir(real) else []
        for entry in [*around, *(e for a in around if a.name.startswith("@") for e in _entries(a.path))]:
            to = os.path.realpath(entry.path) if entry.is_symlink() else ""
            if to.startswith(shared + os.sep) and not (to + os.sep).startswith(real + os.sep):
                raise NotChecked(f"--link {rel}: {entry.name} in it leads back to {os.path.relpath(to, shared)} in the shared folder. "
                                 "Install the dependencies in the copy instead, as part of --run")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(real)
        led.append(real)
    return led


def _entries(folder: str) -> list[os.DirEntry]:
    try:
        with os.scandir(folder) as found:
            return list(found)
    except OSError:
        return []


# ── the command ──────────────────────────────────────────────────────────────


class _Stopped(BaseException):
    """This process was asked to stop. The command and the copy go first."""


@contextlib.contextmanager
def _stoppable() -> Iterator[None]:
    def stop(number: int, _frame: object) -> None:
        raise _Stopped(number)
    before = {n: signal.signal(n, stop) for n in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def _end(process: subprocess.Popen) -> None:
    """End the command and everything it started and left behind."""
    for number, secs in ((signal.SIGTERM, 3), (signal.SIGKILL, 5)):
        try:
            os.killpg(process.pid, number)
        except (ProcessLookupError, PermissionError):
            break
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(secs)
    process.poll()


def _execute(command: str, copy: Path, env: dict[str, str], limit: int) -> int:
    sys.stdout.flush()
    process = subprocess.Popen(["sh", "-c", command], cwd=copy, env=env, stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        return process.wait(limit or None)
    except subprocess.TimeoutExpired:
        raise NotChecked(f"the command was stopped after {limit} s") from None
    finally:
        _end(process)


def _opened(report: Path, repo: Path) -> list[str]:
    """Files of the shared folder that Python opened, relative to it."""
    try:
        lines = report.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    found = []
    for line in lines:
        try:
            found.append(os.path.relpath(json.loads(line), repo))
        except (ValueError, TypeError):
            found.append("a file whose name could not be read")
    return list(dict.fromkeys(found))


def _some(names: list[str]) -> str:
    return ", ".join(names[:SHOWN]) + (f" and {len(names) - SHOWN} more" if len(names) > SHOWN else "")


def _check(repo: Path, opts: Options, paths: list[str], me: str) -> int:
    head, tree, files = _build(repo, opts, paths, me)
    shared, folder = os.path.realpath(repo), os.path.realpath(tempfile.mkdtemp(prefix="masons-mark-check."))
    try:
        if folder.startswith(shared + os.sep):
            raise NotChecked("the folder for temporary files is inside the repository. Set TMPDIR to one outside it")
        copy, report, env = Path(folder) / os.path.basename(shared), Path(folder) / "opened", _environment(repo)
        _copy(repo, copy, head, tree, env)
        linked = _link(repo, copy, opts.links)
        watch = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watch")
        env.update(PWD=str(copy), PYTHONPATH=os.pathsep.join(filter(None, [watch, env.get("PYTHONPATH")])),
                   MASONS_MARK_CHECK=json.dumps({"shared": shared, "copy": str(copy), "report": str(report), "linked": linked}))
        if linked or env.get("UV_PROJECT_ENVIRONMENT"):
            env["UV_NO_SYNC"] = "1"     # `uv run` would let a linked environment point to the copy, for everybody
        _say(f"{len(files)} file(s) on top of {head[:8] or 'no commit'}, in a clean copy: {opts.command}")
        code = _execute(opts.command, copy, env, opts.limit)
        if code in (126, 127):
            raise NotChecked(f"the command could not be started (exit {code}). What git ignores is not in the copy: --link <path> puts a "
                             "link to it there, such as .venv or node_modules")
        if opened := _opened(report, Path(shared)):
            raise NotChecked(f"the command (exit {code}) used files of the shared folder, with everybody's lines in them: {_some(opened)}")
        changed = L._nul(L._dec(subprocess.run(["git", "-C", str(copy), "diff", "--name-only", "-z", "--no-ext-diff"], capture_output=True,
                                               env=env, timeout=600).stdout))
        if changed:
            _say(f"NOTE the command changed {_some(changed)} in the copy. Your commit will not have that change")
        if code:
            _say(f"FAILED (exit {code}) on what this commit would contain. Nothing was committed.")
            return EXIT_FAILED
        _say(f"PASSED on what this commit would contain, tree {tree[:12]}. After you commit, `git rev-parse HEAD^{{tree}}` "
             "starts with the same when nothing changed since.")
        return EXIT_OK
    finally:
        _remove(folder)


def _remove(folder: str) -> None:
    """The copy, with folders in it that the command made read-only. Never through a link."""
    for at, folders, _ in os.walk(folder):
        for name in (".", *folders):
            path = os.path.join(at, name)
            if not os.path.islink(path):
                with contextlib.suppress(OSError):
                    os.chmod(path, 0o700)
    shutil.rmtree(folder, ignore_errors=True)
    if os.path.lexists(folder):
        _say(f"NOTE the copy could not be deleted: {folder}")


def run(argv: list[str]) -> int:
    try:
        opts = parse_args(argv)
        top = C._git(Path.cwd(), "rev-parse", "--show-toplevel")
        if top.returncode != 0 or not top.stdout.strip():
            raise C.UsageError("not inside a git repository")
        repo = Path(top.stdout.strip("\n"))
        paths = C.normalize_paths(Path.cwd(), repo, opts.paths)
        opts.claims = C.normalize_paths(Path.cwd(), repo, opts.claims)
        opts.links = C.normalize_paths(Path.cwd(), repo, opts.links)
        if busy := L.operation_in_progress(repo):
            raise C.UsageError(f"{busy} is in progress. Finish or abort it first")
        paths = C._keep_paths(repo, paths)
        if not paths:
            raise C.UsageError("git ignores every path given; there is nothing to commit")
    except C.UsageError as exc:
        _say(str(exc))
        return EXIT_USAGE
    try:
        with _stoppable():
            return _check(repo, opts, paths, "" if L.is_off() else L.current_session())
    except _Stopped as stopped:
        _say("NOT CHECKED: stopped.")
        return 128 + int(stopped.args[0])
    except Refused:
        _say("NOT CHECKED: a commit of these paths would be refused, for the reasons above.")
        return EXIT_REFUSED
    except NotChecked as why:
        _say(f"NOT CHECKED: {why}.")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        _say(f"NOT CHECKED: {type(exc).__name__}: {exc}.")
    return EXIT_NOT_CHECKED
