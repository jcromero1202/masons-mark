"""Run a command on exactly what a commit of the named paths would contain.

In a shared folder a test run says little about your commit: it also sees the lines that others are still
writing, and it sees files that you forgot to name. This builds the tree that `masons-mark commit` would record now,
puts it in a clean copy outside the repository, runs the command there, and deletes the copy.

* The tree is built under the commit lock, with the same steps as a commit. The command runs after the lock is
  released: a long test run holds nobody up. Nothing is committed, and nothing in the shared folder changes, the records of who wrote what
  included: the check reads a copy of those.
* The copy holds committed and committable files only. What git ignores (an environment, `node_modules`, a build) comes along when `--with`
  names it, and a Python environment also when it is active. The check then has its own (`private.py`): the command can install
  something in it, and an "editable" package in it is the one of the copy.
* Another Python can still lead back to the shared folder. `watch/` lets it point to the copy too where it can, and reports every shared file
  that Python opens all the same. Then the result says nothing about the commit, and the answer is "not checked", whatever the command said.
* The full path of the shared folder, in the command or in a variable, stands for the copy.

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
import re
import shlex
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
from . import private as P
from . import turns as T

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_NOT_CHECKED, EXIT_REFUSED = 0, 1, 2, 3, 5
COPIED_CONFIG = r"^(core\.(autocrlf|eol|safecrlf|symlinks|filemode|ignorecase)|filter\..*|user\.(name|email)|extensions\.objectformat)$"
GIT_TIES = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"}
CUT_OFF = 128 + signal.SIGPIPE
STOPS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
LOOKS = 5                       # how often to look again when a record changes meanwhile
SHOWN = 5                       # files that are named in a message
# A pipe into one of these can end before the program in front of it is done, which then may fail for that reason alone.
STOPS_EARLY = re.compile(r"(?<!\|)\|&?\s*(?:\S*/)?(?:head\b|(?:[ef]?grep|rg)\s[^|;&]*?(?<=\s)(?:-\w*[qm]|--quiet|--silent|--max-count)|sed\s[^|;&]*\d\s*q\b)")
# What says which packages a project needs.
NEEDS = re.compile(r"(?:.*/)?(?:pyproject\.toml|setup\.(?:py|cfg)|requirements[^/]*\.txt|package\.json|(?:uv|poetry|yarn)\.lock|package-lock\.json|pnpm-lock\.yaml)")

USAGE = """\
usage: masons-mark check [--with <path>]... [--claim <path>]... [--timeout <seconds>] --run '<command>' -- <path>...

Run a command on exactly what `masons-mark commit` would commit for these paths: the last commit plus your
own lines, in a clean copy outside the repository. Use it before you commit.
--with <path> gives the copy an ignored file or folder of its own, such as .venv, node_modules or .env.
An active Python environment comes along by itself.
The command starts in the top folder of the copy, wherever you are, and runs through bash (sh when there is
none). In bash a pipe fails when any part of it fails.
Exit 0: the command succeeded. 1: it failed. 2: this call is wrong. 3: not checked, and the text says why.
5: this commit would be refused.
"""


class NotChecked(Exception):
    """There is no answer. The text says why."""


class Refused(Exception):
    """A commit would be refused now. The reasons are printed already."""


@dataclass
class Options:
    command: str = ""
    extras: list[str] = field(default_factory=list)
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
        if name not in ("--run", "--with", "--claim", "--timeout"):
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
            (opts.extras if name == "--with" else opts.claims).append(value)
    if not opts.command:
        raise C.UsageError("name the command: --run '<command>'")
    if not opts.paths:
        raise C.UsageError("name the paths of the commit after `--`")
    return opts


# ── what the commit would contain ────────────────────────────────────────────


def _tree(repo: Path, opts: Options, paths: list[str], me: str, index: str, skipped: list[str] | None = None) -> tuple[str, str, list[str]]:
    """(HEAD, tree, files): what `commit._commit_locked` would record now, with its steps in its order.

    The caller holds the commit lock. Raises Refused when a commit would be refused. `skipped` gets what a commit goes on without."""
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
        if skipped is not None:
            skipped.append("whose turn it is could not be read")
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


@contextlib.contextmanager
def _variable(name: str, value: str) -> Iterator[None]:
    before = os.environ.get(name)
    os.environ[name] = value
    try:
        yield
    finally:
        os.environ.pop(name)
        if before is not None:
            os.environ[name] = before


@contextlib.contextmanager
def _no_hooks(folder: str) -> Iterator[None]:
    """Let git run no hook of this repository: one for `post-index-change` also runs for a temporary index, in the shared folder."""
    empty = os.path.join(folder, "no-hooks")
    os.mkdir(empty)
    # Where `git -c` leaves its settings for the git calls below it. The last one there wins over every other place.
    ours = "'core.hooksPath=" + empty.replace("'", "'\\''") + "'"
    with _variable("GIT_CONFIG_PARAMETERS", f"{os.environ.get('GIT_CONFIG_PARAMETERS', '')} {ours}".strip()):
        yield


def _sign(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


def _own_records(repo: Path, folder: str) -> dict[Path, tuple[int, int, int] | None]:
    """To look at the records is to renew them: a line that nobody reported yet gets "unknown" as its author at that moment. A check may
    come at any moment, also in the middle of somebody's edit, so it looks at a copy. Returns what each record was when it was copied."""
    root, seen = L.state_root(repo), {}
    for at, _, files in os.walk(root):
        there = os.path.join(folder, root.name, os.path.relpath(at, root))
        os.makedirs(there, mode=0o700, exist_ok=True)
        for file in files:
            path = Path(at, file)
            seen[path] = _sign(path)
            with contextlib.suppress(FileNotFoundError):        # replaced meanwhile
                shutil.copy2(path, there)
    return seen


def _live(repo: Path) -> set[str]:
    """Every session that counts as live. Not only those with lines in these files: a look can take a name out of the records that it reads."""
    marks = L.state_root(repo) / "live"
    return {sid for sid in (m.read_text(encoding="utf-8").strip() for m in (marks.iterdir() if marks.is_dir() else ())) if L.is_live(repo, sid)}


def _build(repo: Path, opts: Options, paths: list[str], me: str) -> tuple[str, str, list[str]]:
    lock = C._lock(repo)
    if lock is None:
        raise NotChecked(f"a commit held the lock for {C.lock_wait_secs()} s")
    try:
        if busy := L.operation_in_progress(repo):
            raise NotChecked(f"{busy} is in progress")
        for _ in range(LOOKS):
            with L.held(), tempfile.TemporaryDirectory(prefix="masons-mark-index.") as folder, _no_hooks(folder):
                seen = _own_records(repo, folder)
                with _variable("MASONS_MARK_STATE_DIR", folder):
                    head, tree, files = _tree(repo, opts, paths, me, os.path.join(folder, "index"))
                    live = _live(repo)
                # An edit of another session that was reported after the copy was made is in the file, and nobody's in the copy.
                if live - {me} == _live(repo) - {me} and all(_sign(path) == seen.get(path) for path in (T._state_path(repo), *(L._record_path(repo, rel) for rel in files))):
                    return head, tree, files
        raise NotChecked("other sessions kept changing these files. Run the check again")
    finally:
        lock.close()


# ── the copy ─────────────────────────────────────────────────────────────────


def _environment(repo: Path) -> dict[str, str]:
    """This environment without what ties it to the shared repository."""
    said = subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, timeout=30)
    if said.returncode != 0 or not said.stdout.strip():
        raise NotChecked("git did not say which variables tie a command to a repository")
    return {k: v for k, v in os.environ.items() if k not in {*said.stdout.split(), *GIT_TIES, "MASONS_MARK_STATE_DIR", "OLDPWD"}}


def _copy(repo: Path, copy: Path, head: str, tree: str, env: dict[str, str]) -> None:
    """A repository of its own with this HEAD and the tree in its index and folder. It borrows the objects."""
    def git(*args: str, where: Path = copy, given: str = "") -> str:
        out = subprocess.run(["git", "-C", str(where), *args], input=os.fsencode(given), capture_output=True, env=env, timeout=600)
        if out.returncode != 0:
            raise NotChecked("the copy could not be made: " + (L._dec(out.stderr).strip() or f"git {args[0]} failed"))
        return L._dec(out.stdout)

    copy.mkdir()
    form = git("rev-parse", "--show-object-format", where=repo).strip()
    git("init", "-q", "--template=", f"--object-format={form}")
    common, mine = L.git_common_dir(repo).resolve(), copy / ".git"
    if not (mine / "HEAD").is_file() or os.path.realpath(git("rev-parse", "--absolute-git-dir").rstrip("\n")) != os.path.realpath(mine):
        raise NotChecked("git does not take the copy for a repository of its own")    # what follows writes in it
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
    if tags := git("for-each-ref", "--format=create %(refname) %(objectname)", "refs/tags", where=repo):
        git("update-ref", "--stdin", given=tags)        # a build may take its version from them
    git("read-tree", tree)
    git("checkout-index", "-a", "-f", "-q")
    git("update-index", "-q", "--refresh")


def _home(shared: str) -> str:
    """A new folder for the copy: where temporary files go, or in the cache folder when only that one is on the disk of the repository."""
    first = tempfile.gettempdir()
    cache = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache"), "masons-mark")
    choice = first
    with contextlib.suppress(OSError):
        if os.stat(first).st_dev != os.stat(shared).st_dev and os.stat(os.path.dirname(cache)).st_dev == os.stat(shared).st_dev:
            os.makedirs(cache, mode=0o700, exist_ok=True)
            choice = cache
    if P.inside(os.path.realpath(choice), shared):
        raise NotChecked("the folder for temporary files is inside the repository. Set TMPDIR to one outside it")
    return os.path.realpath(tempfile.mkdtemp(prefix="masons-mark-check.", dir=choice))


def _ignored(repo: Path, rel: str) -> bool:
    return C._git(repo, "check-ignore", "-q", "--", rel, literal=False).returncode == 0


def _active(env: dict[str, str]) -> list[str]:
    """The Python environments that are active in this shell: those on the PATH, and those that are named."""
    entries = [os.path.abspath(p) for p in env.get("PATH", "").split(os.pathsep) if p]      # a relative one is about where the caller is
    on_path = [os.path.dirname(p) for p in entries if os.path.basename(p) == "bin" and P.is_environment(os.path.dirname(p))]
    named = [env[k] for k in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT") if os.path.isabs(env.get(k, "")) and P.is_environment(env[k])]
    return list(dict.fromkeys(os.path.normpath(e) for e in [*on_path, *named]))


def _names(repo: Path) -> list[str]:
    """How a command may write the full path of this folder: as git does, without links, as the shell of the caller has it, from the home folder."""
    real, here = os.path.realpath(repo), os.environ.get("PWD", "")
    below = os.path.relpath(os.path.realpath(os.getcwd()), real)
    top = here if below == "." else here.removesuffix(os.sep + below)
    names = [str(repo), real, *([top] if os.path.isabs(top) and os.path.realpath(top) == real else [])]
    if real.startswith("/private/") and os.path.realpath(real[len("/private"):]) == real:
        names.append(real[len("/private"):])            # macOS: /tmp and /var are links
    home = os.path.expanduser("~")
    return list(dict.fromkeys(names + [h + n[len(home):] for n in names if n != home and P.inside(n, home) for h in ("~", "$HOME", "${HOME}")]))


def _take(repo: Path, folder: str, copy: Path, extras: list[str], files: list[str], env: dict[str, str]) -> tuple[dict[str, str], P.Moves]:
    """Give the copy its own version of what git ignores, and let `env` name it. Returns environment -> the one of this check, and what moved."""
    shared, moves, mine = os.path.realpath(repo), P.Moves(os.path.realpath(repo), str(copy), lambda rel: _ignored(repo, rel)), {}
    moves.add(str(copy), *_names(repo))
    wanted = []
    for rel in extras:
        if not os.path.exists(repo / rel):
            raise NotChecked(f"--with {rel}: there is no such file or folder")
        if os.path.lexists(copy / rel):
            raise NotChecked(f"--with {rel}: it is part of the commit, so the copy has it. Name only what git ignores")
        real = os.path.realpath(repo / rel)         # a link that git ignores can lead to a file that it does not
        if not P.is_environment(real) and not (os.path.isdir(real) and os.path.basename(real) == "node_modules"):
            names = {rel, *([os.path.relpath(real, shared)] if P.inside(real, shared) else [])}
            listed = C._git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *sorted(names))
            if listed.returncode != 0 or listed.stdout:
                raise NotChecked(f"--with {rel}: git does not ignore {_some(L._nul(listed.stdout)) or 'it'}, and your commit will not have it. "
                                 "Name it after `--` if the commit needs it")
        wanted.append((str(repo / rel), copy / rel))
    for n, source in enumerate(_active(env)):
        real = os.path.realpath(source)
        if any(real == os.path.realpath(s) for s, _ in wanted):
            continue
        rel = os.path.relpath(real, shared) if P.inside(real, shared) else ""
        there = copy / rel if rel and not os.path.lexists(copy / rel) else Path(folder) / f"environment-{n}" / os.path.basename(real)
        wanted.append((source, there))
    for source, target in wanted:
        P.take(source, str(target), moves)
        if P.is_environment(target):
            mine[source] = str(target)
    if moves.copied:
        _say("NOTE files were copied, because hard links are not possible from there. A TMPDIR on the same disk as the repository is faster")
    with open(copy / ".git/info/exclude", "a", encoding="utf-8", errors="surrogateescape") as file:
        file.writelines("/" + re.sub(r"([\\*?\[\] ])", r"\\\1", os.path.relpath(t, copy)) + "\n" for _, t in wanted if P.inside(str(t), str(copy)))
    _activate(env, mine, [mine[s] for s, t in wanted[:len(extras)] if s in mine])
    for name, value in env.items():
        if name != "HOME":
            env[name] = os.fsdecode(moves.text(os.fsencode(value), lacking=False))
    if mine or any(t.name == "node_modules" for _, t in wanted):
        _say_needs(repo, files)
    return mine, moves


def _dirty(repo: Path) -> list[str]:
    with _variable("GIT_OPTIONAL_LOCKS", "0"):      # else `git status` writes in the index of the shared folder
        return L.dirty_paths(repo, cap=None)[0]


def _say_needs(repo: Path, files: list[str]) -> None:
    """The packages are those that are installed now. Say so when the lists of what is needed are being changed, by this commit or by others."""
    if changed := sorted(rel for rel in {*files, *_dirty(repo)} if NEEDS.fullmatch(rel)):
        _say(f"NOTE {_some(changed)} has uncommitted changes. The check uses the packages that are installed now, whoever installed them. To test with "
             "what this commit asks for, let the command install it first")


def _activate(env: dict[str, str], mine: dict[str, str], named: list[str]) -> None:
    """Let the shell of the command find the environments of this check. One that `--with` names is active, before any other."""
    now = {os.path.realpath(before): new for before, new in mine.items()}
    path = []
    for entry in env.get("PATH", os.defpath).split(os.pathsep):
        top, last = os.path.split(entry.rstrip(os.sep))
        new = now.get(os.path.realpath(top)) if last == "bin" else None
        path.append(os.path.join(new, "bin") if new else entry)
    for name in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"):
        if env.get(name) and (new := now.get(os.path.realpath(env[name]))):
            env[name] = new
    if named:
        env["VIRTUAL_ENV"] = named[0]
        path = [os.path.join(e, "bin") for e in named] + path
    env["PATH"] = os.pathsep.join(dict.fromkeys(path))


def _missing(repo: Path, copy: Path, command: str) -> list[str]:
    """What git ignores and the copy does not have, without the caches: first what the command names, then what is at the top."""
    listed = C._git(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", "--no-empty-directory")
    names = [n.rstrip("/") for n in L._nul(listed.stdout)]
    found = [n for n in names if not n.endswith((".egg-info", "_cache", ".log", ".pyc")) and os.path.basename(n) not in ("__pycache__", ".DS_Store")
             and not os.path.lexists(copy / n)]
    return sorted(found, key=lambda n: (n not in command, n.count("/")))


def _not_in_it(repo: Path, me: str, files: list[str]) -> tuple[list[str], list[str]]:
    """Files with uncommitted changes that this commit does not have: those of this session that it did not name, and those of others."""
    if L.is_off():
        return [], []
    dirty = _dirty(repo)
    found = {sid: set(rels) for sid, rels in L.open_files(repo, dirty).items()}
    if T.active(repo) and not T.is_off():
        for rel, turn in T._load(T._state_path(repo))["turns"].items():
            for sid in turn["shell"] if rel in dirty else ():
                found.setdefault(sid, set()).add(rel)
    mine = found.pop(me, set()) if me else set()
    return sorted(mine - set(files)), sorted(set().union(*found.values()))


# ── the command ──────────────────────────────────────────────────────────────


class _Stopped(BaseException):
    """This process was asked to stop. The command and the copy go first."""


@contextlib.contextmanager
def _stoppable() -> Iterator[None]:
    def stop(number: int, _frame: object) -> None:
        raise _Stopped(number)
    before = {n: signal.signal(n, stop) for n in STOPS}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


@contextlib.contextmanager
def _undisturbed() -> Iterator[None]:
    """Around what has to be finished: a stop waits until it is."""
    before = signal.pthread_sigmask(signal.SIG_BLOCK, STOPS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)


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
    bash = shutil.which("bash")
    if not bash and "|" in command.replace("||", ""):
        _say("NOTE there is no bash here, so only the last part of a pipe decides")
    start = [bash, "-o", "pipefail", "-c", command] if bash else ["sh", "-c", command]
    process = subprocess.Popen(start, cwd=copy, env=env, stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        return process.wait(limit or None)
    except subprocess.TimeoutExpired:
        raise NotChecked(f"the command was stopped after {limit} s") from None
    finally:
        with _undisturbed():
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


def _help(repo: Path, copy: Path, me: str, files: list[str], command: str) -> None:
    """What may explain that a command fails here and not in the shared folder."""
    with contextlib.suppress(Exception):
        forgotten, theirs = _not_in_it(repo, me, files)
        if forgotten:
            _say(f"NOTE you also changed, and did not name: {_some(forgotten)}")
        if theirs:
            _say(f"NOTE other sessions have lines that are not committed, so not in the copy, in: {_some(theirs)}")
        if missing := _missing(repo, copy, command):
            _say(f"NOTE not in the copy, because git ignores it: {_some(missing)}. If the command needs one: --with {shlex.quote(missing[0])}")


def _check(repo: Path, opts: Options, paths: list[str], me: str) -> int:
    head, tree, files = _build(repo, opts, paths, me)
    shared = os.path.realpath(repo)
    folder = _home(shared)
    try:
        copy, report, env = Path(folder) / os.path.basename(shared), Path(folder) / "opened", _environment(repo)
        _copy(repo, copy, head, tree, env)
        known = _real_environments(repo, env)
        before = P.remember(known)
        mine, moves = _take(repo, folder, copy, opts.extras, files, env)
        command = os.fsdecode(moves.text(os.fsencode(opts.command)))
        settings = P.settings(shared, str(copy), str(report))
        for environment in mine.values():
            P.watch(environment, settings)
        env.update(PWD=str(copy), PYTHONPATH=os.pathsep.join(filter(None, [str(P.WATCH), env.get("PYTHONPATH")])), MASONS_MARK_CHECK=settings)
        _say(f"{len(files)} file(s) on top of {head[:8] or 'no commit'}, in a clean copy: {opts.command}")
        if command != opts.command:
            _say("NOTE the full path in the command stands for the copy here")
        try:
            code = _execute(command, copy, env, opts.limit)
        finally:
            with _undisturbed():
                astray = P.led_astray(known, before, folder)
            if astray:
                where = _some([os.path.relpath(a, shared) if P.inside(a, shared) else a for a in astray])
                _say(f"NOTE the command installed this copy in an environment that is not the check's own: {where}. What stood there before "
                     "is put back. Give the check its own with --with, or activate it")
        if code in (126, 127):
            _help(repo, copy, me, files, opts.command)
            raise NotChecked(f"a command could not be started (exit {code})")
        if code and (STOPS_EARLY.search(command) or code == CUT_OFF and "|" in command):
            raise NotChecked(f"a part of the pipe can stop before the one in front of it is done (exit {code}), so its result is not known. "
                             "Leave out `| head` or what else stops early")
        if opened := _opened(report, Path(shared)):
            raise NotChecked(f"the command (exit {code}) used files of the shared folder, with everybody's lines in them: {_some(opened)}")
        changed = L._nul(L._dec(subprocess.run(["git", "-C", str(copy), "diff", "--name-only", "-z", "--no-ext-diff"], capture_output=True,
                                               env=env, timeout=600).stdout))
        if changed:
            _say(f"NOTE the command changed {_some(changed)} in the copy. Your commit will not have that change")
        if code:
            _help(repo, copy, me, files, opts.command)
            _say(f"FAILED (exit {code}) on what this commit would contain, tree {tree[:12]}. Nothing was committed.")
            return EXIT_FAILED
        _say(f"PASSED on what this commit would contain, tree {tree[:12]}. After you commit, `git rev-parse HEAD^{{tree}}` "
             "starts with the same when nothing changed since.")
        return EXIT_OK
    finally:
        with _undisturbed():
            _remove(folder)


def _real_environments(repo: Path, env: dict[str, str]) -> list[str]:
    """The environments that a command can reach by their own path: the active ones, and those at the top of the shared folder."""
    return [*_active(env), *(e.path for e in _entries(str(repo)) if e.is_dir() and P.is_environment(e.path))]


def _entries(folder: str) -> list[os.DirEntry]:
    try:
        with os.scandir(folder) as found:
            return list(found)
    except OSError:
        return []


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
        opts.extras = C.normalize_paths(Path.cwd(), repo, opts.extras)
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
