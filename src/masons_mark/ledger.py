"""Line-level edit ownership for several sessions sharing one git working tree.

The model, in five rules:

* An edit is observed as the change it made on disk: the HEAD-to-worktree diff of the
  file before and after the tool call. The tool's own description of the edit is never
  used, because edit tools repeat unchanged context and patches carry context lines, so
  payload text over-claims.
* A line belongs to the session whose tool call made it appear, for exactly as long as
  it stays uncommitted (in the working tree or staged in the shared index). It leaves the
  diff the moment a commit carries it, so ownership needs no expiry clock. The
  post-commit hook also retires the committed lines' credits (``settle_commit``).
* At commit time a file shared with another live session is split. Each session
  commits only its own lines (``masons_mark.commit``), and the pre-commit guard refuses
  a plain ``git commit`` that would carry another live session's lines.
* When the split cannot be sure what the result should be, it refuses instead of
  guessing: two sessions' changes inside one replacement, a missing final newline, a
  binary or symlink, or a file someone staged by hand. A line that may be another live
  session's (edits whose hook calls overlap, a line seen while another session's edit
  is open, a damaged record) is contested, and a contested line is never free to commit.
* ``git commit --amend`` is refused when HEAD is not this session's own unpushed
  commit, because a concurrent commit can land on top of yours seconds before you amend.

Contract for a hot-path hook: standard library only, every hook entry point fails open
on an internal error, and only a positive foreign-ownership finding ever blocks (exit 1).
The explicit commit command is the opposite: when it cannot establish ownership it
commits nothing. No file content is stored; line keys are truncated SHA-1 hashes.

State lives in ``<git common dir>/masons-mark/`` (mode 0700), or in
``$MASONS_MARK_STATE_DIR/masons-mark/`` when that is set.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import json
import os
import re
import shlex
import shutil
import stat as stat_mod
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

UNKNOWN = "?"
CONTESTED = "!"   # prefix: "!a,b" = written while sessions a and b had edits open; "!" alone = damaged record
DEFAULT_LIVE_TTL_SECS = 6 * 3600
PENDING_TTL_SECS = 120          # an edit hook pair (before/after) is open at most this long
STARTS_KEPT = 100               # per file: starts of edits that did not end yet, or never will (refused, failed)
STATE_TAG = ".masons-mark-state"
STATE_ENTRIES = {STATE_TAG, "files", "live", "commits", "warned", "inflight.json", "inflight",
                 "turns"}
EXIT_REFUSED = 1  # the ONLY code a caller treats as a block; anything else is fail-open
DIRTY_SCAN_CAP = 300
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "apply_patch"})
PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$",
                           re.M)
SHELL_TOOLS = frozenset({"Bash"})
# How this package is called here, in every command a message tells somebody to run.
COMMAND = " ".join((os.environ.get("MASONS_MARK_COMMAND") or "").split()) or "masons-mark"
COMMIT_HINT = f"{COMMAND} commit -m <message> -- <paths>"
IDENTITY_VARS = ("MASONS_MARK_SESSION", "CODEX_SESSION_ID", "CLAUDE_CODE_SESSION_ID")


class Unsplittable(Exception):
    """The split cannot know what the committed file should be, so it refuses."""


class GitError(RuntimeError):
    """A git read that an ownership decision depends on failed. Never read as "nothing"."""


# ── configuration from the environment ───────────────────────────────────────


def current_session(env: Mapping[str, str] | None = None, payload_id: str = "") -> str:
    """The calling session's id. Empty means unknown, and an unknown caller owns nothing.

    One order everywhere (edit hook, git hooks, commit command): an explicit
    MASONS_MARK_SESSION wins, then the id an agent put in its hook payload, then the
    agent's own exported variable."""
    env = os.environ if env is None else env
    for value in ((env.get("MASONS_MARK_SESSION") or "").strip(), payload_id.strip(),
                  *((env.get(name) or "").strip() for name in IDENTITY_VARS[1:])):
        if value:
            return value if valid_session(value) else ""
    return ""


SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}")


def valid_session(value: str) -> bool:
    """Session ids are letters, digits and `._:@+-`, starting with a letter or digit.
    The ledger's own markers (`?` unknown, `!` contested, `,` between names) can never
    be mistaken for one. An invalid id counts as no identity: it owns nothing."""
    return bool(SESSION_RE.fullmatch(value))


def is_off(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return (env.get("MASONS_MARK_OFF") or "").strip() == "1"


def live_ttl(env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    try:
        value = int((env.get("MASONS_MARK_LIVE_TTL") or "").strip())
        return value if value > 0 else DEFAULT_LIVE_TTL_SECS
    except ValueError:
        return DEFAULT_LIVE_TTL_SECS


def _csv(env: Mapping[str, str], name: str) -> list[str]:
    return [p.strip() for p in (env.get(name) or "").split(",") if p.strip()]


def adopt_list(env: Mapping[str, str]) -> list[str]:
    return _csv(env, "MASONS_MARK_ADOPT")


def claims_from_env(env: Mapping[str, str]) -> list[str]:
    """Claimed paths: MASONS_MARK_CLAIM (comma-separated, for people) plus
    MASONS_MARK_CLAIM_JSON (a JSON list, which the commit command uses so that any file
    name survives)."""
    claims = _csv(env, "MASONS_MARK_CLAIM")
    try:
        extra = json.loads(env.get("MASONS_MARK_CLAIM_JSON") or "[]")
    except ValueError:
        extra = []
    if isinstance(extra, list):
        claims += [c for c in extra if isinstance(c, str) and c]
    return claims


def _adopted(session: str, adopt: list[str]) -> bool:
    return "any" in adopt or any(session.startswith(prefix) for prefix in adopt)


# ── git helpers ──────────────────────────────────────────────────────────────


def _dec(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", "surrogateescape")


def _enc(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


def _git(repo: Path, *args: str, env: Mapping[str, str] | None = None, check: bool = False,
         binary: bool = False, input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    """Run git with literal pathspecs and byte-exact output.

    Output is decoded as UTF-8 with surrogate escapes and WITHOUT newline translation, so
    carriage returns and non-UTF-8 file names survive a round trip."""
    genv = dict(os.environ if env is None else env)
    genv["GIT_LITERAL_PATHSPECS"] = "1"
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, env=genv,
                         input=input_bytes, timeout=30)
    if check and out.returncode != 0:
        raise subprocess.CalledProcessError(out.returncode, out.args, out.stdout, out.stderr)
    if binary:
        return out
    return subprocess.CompletedProcess(out.args, out.returncode, _dec(out.stdout), _dec(out.stderr))


def _ok(out: subprocess.CompletedProcess, what: str, allowed: tuple[int, ...] = (0,)
        ) -> subprocess.CompletedProcess:
    """Raise GitError unless `out` exited with an expected status."""
    if out.returncode not in allowed:
        err = out.stderr if isinstance(out.stderr, str) else _dec(out.stderr)
        first = (err.strip().splitlines() or [""])[0]
        raise GitError(f"git {what} failed (exit {out.returncode}){': ' + first if first else ''}")
    return out


def _nul(text: str) -> list[str]:
    return [p for p in text.split("\0") if p]


def repo_of(path: Path) -> Path | None:
    probe = path if path.is_dir() else path.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    out = _git(probe, "rev-parse", "--show-toplevel")
    top = out.stdout.strip("\n")
    return Path(top) if out.returncode == 0 and top else None


@functools.lru_cache(maxsize=64)
def _common_dir(repo: str) -> Path:
    out = _git(Path(repo), "rev-parse", "--git-common-dir")
    raw = out.stdout.strip("\n")
    if out.returncode != 0 or not raw:
        raise RuntimeError(f"not a git repository: {repo}")
    path = Path(raw)
    return (path if path.is_absolute() else Path(repo) / path).resolve()


def git_common_dir(repo: Path) -> Path:
    return _common_dir(str(repo))


def _no_index_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    return {k: v for k, v in (os.environ if env is None else env).items() if k != "GIT_INDEX_FILE"}


@functools.lru_cache(maxsize=64)
def _shared_index_path(repo: str) -> str:
    raw = _git(Path(repo), "rev-parse", "--git-path", "index", env=_no_index_env()).stdout.strip("\n")
    return raw if os.path.isabs(raw) else os.path.join(repo, raw)


def shared_index_env(repo: Path, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """An environment whose git calls read the repository's own (shared) index."""
    return {**_no_index_env(env), "GIT_INDEX_FILE": _shared_index_path(str(repo))}


def head_sha(repo: Path, env: Mapping[str, str] | None = None) -> str:
    """HEAD's commit id, or "" on a branch with no commits yet. Any other failure to
    read HEAD raises GitError: it must never read as "nothing committed"."""
    out = _git(repo, "rev-parse", "--verify", "-q", "HEAD", env=env)
    if out.returncode == 0 and out.stdout.strip():
        return out.stdout.strip()
    ref = _git(repo, "symbolic-ref", "-q", "HEAD", env=env)
    if ref.returncode == 0 and ref.stdout.strip():
        found = _git(repo, "for-each-ref", "--format=%(refname)", ref.stdout.strip(), env=env)
        if found.returncode == 0 and not found.stdout.strip():
            return ""  # HEAD names a branch that has no commits yet
    raise GitError(f"could not read HEAD (exit {out.returncode})")


def base_rev(repo: Path) -> str:
    """HEAD, or the empty tree on a branch with no commits yet."""
    return head_sha(repo) or EMPTY_TREE


def _tree_entry(repo: Path, rel: str, rev: str) -> tuple[str, str] | None:
    """(mode, sha) of `rel` in `rev`, or None when absent."""
    if rev == EMPTY_TREE:
        return None
    out = _ok(_git(repo, "ls-tree", "-z", rev, "--", rel), "ls-tree").stdout
    for rec in _nul(out):
        meta, _, path = rec.partition("\t")
        if path == rel:
            mode, _kind, sha = meta.split()
            return mode, sha
    return None


def _in_head(repo: Path, rel: str, rev: str = "HEAD") -> bool:
    return _tree_entry(repo, rel, rev) is not None


def operation_in_progress(repo: Path) -> str:
    """A merge, rebase, cherry-pick or revert that a commit would interact with."""
    git_dir = _git(repo, "rev-parse", "--absolute-git-dir").stdout.strip("\n")
    if not git_dir:
        return ""
    names = {"MERGE_HEAD": "a merge", "CHERRY_PICK_HEAD": "a cherry-pick",
             "REVERT_HEAD": "a revert", "rebase-merge": "a rebase", "rebase-apply": "a rebase"}
    for name, what in names.items():
        if os.path.exists(os.path.join(git_dir, name)):
            return what
    # A conflicting `git stash pop` (or a checkout -m) leaves unmerged entries and no marker
    # (final review, finding 2): git itself refuses such a commit, and so does this one.
    if _git(repo, "ls-files", "--unmerged", "-z").stdout:
        return "an unresolved conflict"
    return ""


class UnmergedEntry(RuntimeError):
    """A path whose index entry is not one resolved (stage 0) entry."""


def resolved_entry(repo: Path, rel: str, env: Mapping[str, str]) -> str:
    """The single stage-0 `ls-files -s` entry for `rel`, or "" when it is not in the index.
    Never returns a conflict stage: a merge base copied as content is a silent revert."""
    listed = _git(repo, "ls-files", "-s", "-z", "--", rel, env=env)
    if listed.returncode != 0:
        raise subprocess.CalledProcessError(listed.returncode, listed.args, listed.stdout,
                                            listed.stderr)
    # A pathspec also matches a directory's contents (re-review, finding 8: a file
    # replaced by a directory of the same name); only the exact path is this entry.
    entries = [e for e in listed.stdout.split("\0") if e and e.split("\t", 1)[-1] == rel]
    if not entries:
        return ""
    if len(entries) != 1 or entries[0].split("\t", 1)[0].split()[2] != "0":
        raise UnmergedEntry(f"{rel} has unresolved conflict entries in the index")
    return entries[0]


# ── storage ──────────────────────────────────────────────────────────────────


def state_root(repo: Path) -> Path:
    """Where this repository's ownership records live. Never creates anything.

    Always a directory of our own, `masons-mark/`: inside the git common dir, or inside
    the directory named by MASONS_MARK_STATE_DIR (which is never modified itself)."""
    override = os.environ.get("MASONS_MARK_STATE_DIR")
    return (Path(override) if override else git_common_dir(repo)) / "masons-mark"


@functools.lru_cache(maxsize=64)
def _ensure_root(root: str) -> None:
    path = Path(root)
    if path.is_symlink():
        raise RuntimeError(f"state directory {root} is a symlink; refusing to use it")
    if not path.exists():
        path.mkdir(parents=True, mode=0o700)
    elif not path.is_dir():
        raise RuntimeError(f"state directory {root} is not a directory")
    if path.stat().st_uid != os.getuid():
        raise RuntimeError(f"state directory {root} belongs to another user")
    tag = path / STATE_TAG
    if not tag.exists():
        # Only a directory this tool made (empty, or holding nothing but its own entries)
        # is used; anything else is someone's, and is never changed or offered for deletion.
        foreign = [e.name for e in path.iterdir() if e.name not in STATE_ENTRIES
                   and not e.name.endswith((".tmp", ".lock"))]
        if foreign:
            raise RuntimeError(f"{root} exists and holds files masons-mark did not write "
                               f"({foreign[0]}); set MASONS_MARK_STATE_DIR elsewhere")
        tag.write_text("masons-mark state directory; safe to delete\n", encoding="utf-8")
    os.chmod(path, 0o700)
    for sub in ("files", "live", "commits", "warned"):
        child = path / sub
        if child.is_symlink():
            raise RuntimeError(f"{child} is a symlink; refusing to use it")
        child.mkdir(exist_ok=True, mode=0o700)


def state_dir(repo: Path) -> Path:
    """The state directory, created on first use (mode 0700)."""
    root = state_root(repo)
    _ensure_root(str(root))
    return root


def _digest(*parts: str) -> str:
    return hashlib.sha1("\0".join(parts).encode("utf-8", "surrogateescape")).hexdigest()


def line_key(sign: str, text: str) -> str:
    return sign + hashlib.sha1(text.encode("utf-8", "surrogateescape")).hexdigest()[:20]


def _record_path(repo: Path, rel: str) -> Path:
    return state_root(repo) / "files" / (_digest(str(repo), rel) + ".json")


def touch_live(repo: Path, session: str) -> None:
    if not session or session == UNKNOWN:
        return
    (state_dir(repo) / "live" / _digest(session)).write_text(session + "\n", encoding="utf-8")


def last_seen(repo: Path, session: str) -> float | None:
    try:
        return (state_root(repo) / "live" / _digest(session)).stat().st_mtime
    except OSError:
        return None


def is_live(repo: Path, session: str, now: float | None = None) -> bool:
    seen = last_seen(repo, session)
    return seen is not None and ((now or time.time()) - seen) <= live_ttl()


# For `masons_mark.words`, once a message is ready: the sessions this process named, and the lines that say
# which session changed which file. An id that two sessions share once shortened stands for neither.
NAMED: dict[str, str] = {}
WROTE: dict[str, tuple[str, str]] = {}
_held = 0


@contextlib.contextmanager
def held() -> Iterator[None]:
    """Around whatever others wait for: a lock, or a guard's answer. Until it ends no words are looked
    up, and what is written to stderr waits (`words.Dressed`)."""
    global _held
    _held += 1
    try:
        yield
    finally:
        _held -= 1


def is_held() -> bool:
    return _held > 0


def session_label(session: str) -> str:
    """How a message calls a session. Looks nothing up: this is also used while a lock is held."""
    if not session or session == UNKNOWN:
        return "an unknown origin"
    label = f"session {session if len(session) <= 24 else session[:8]}"
    if NAMED.setdefault(label, session) != session:
        NAMED[label] = ""
    return label


def as_arguments(paths: Iterable[str]) -> str:
    """These files, to put behind one of our commands in a message."""
    shown = " ".join(shlex.quote(p) for p in paths)
    return f"-- {shown}" if any(p.startswith("-") for p in paths) else shown


def _age(repo: Path, session: str) -> str:
    seen = last_seen(repo, session)
    if seen is None:
        return "last activity unknown"
    return f"active {_ago(time.time() - seen)}"


def _ago(secs: float) -> str:
    """A short age: seconds under a minute, so a short liveness window reads truthfully."""
    secs = max(0, int(secs))
    if secs < 60:
        return f"{secs} s ago"
    mins = secs // 60
    return f"{mins} min ago" if mins < 120 else f"{mins // 60} h ago"


# ── diffs ────────────────────────────────────────────────────────────────────


@dataclass
class Hunk:
    old_start: int
    old_len: int
    minus: list[str] = field(default_factory=list)
    plus: list[str] = field(default_factory=list)
    new_start: int = 0
    new_len: int = 0
    old_no_eol: bool = False   # the old side's last line has no final newline
    new_no_eol: bool = False


# --inter-hunk-context=0 overrides a diff.interHunkContext setting, which would otherwise
# merge nearby hunks and put unchanged context lines inside them.
DIFF_FLAGS = ("-U0", "--inter-hunk-context=0", "--no-color", "--no-ext-diff", "--no-textconv",
              "--no-renames", "--ignore-submodules=none")


def _parse_hunks(diff_text: str) -> tuple[list[Hunk], bool]:
    """Parse `git diff -U0` output. Inside a hunk every line is content, counted against
    the header's lengths, so a source line such as `-- comment` or `++i` is never
    mistaken for a file header."""
    hunks: list[Hunk] = []
    binary = False
    old_left = new_left = 0
    last = ""
    for raw in diff_text.split("\n"):
        if raw.startswith("\\") and hunks:
            if last == "-":
                hunks[-1].old_no_eol = True
            elif last == "+":
                hunks[-1].new_no_eol = True
            continue
        if old_left > 0 or new_left > 0:
            if raw.startswith("-") and old_left > 0:
                hunks[-1].minus.append(raw[1:])
                old_left -= 1
                last = "-"
                continue
            if raw.startswith("+") and new_left > 0:
                hunks[-1].plus.append(raw[1:])
                new_left -= 1
                last = "+"
                continue
            raise ValueError("unexpected line inside a zero-context diff hunk")
        if raw.startswith("Binary files ") or raw.startswith("GIT binary patch"):
            binary = True
            continue
        m = HUNK_RE.match(raw)
        if m:
            old_len = int(m.group(2)) if m.group(2) is not None else 1
            new_len = int(m.group(4)) if m.group(4) is not None else 1
            hunks.append(Hunk(int(m.group(1)), old_len, new_start=int(m.group(3)),
                              new_len=new_len))
            old_left, new_left, last = old_len, new_len, ""
    if old_left > 0 or new_left > 0:
        raise ValueError("truncated diff hunk")
    return hunks, binary


def _kind(full: Path) -> str:
    try:
        st = full.lstat()
    except OSError:
        return "missing"
    if stat_mod.S_ISLNK(st.st_mode):
        return "link"
    if stat_mod.S_ISDIR(st.st_mode):
        return "dir"
    return "file" if stat_mod.S_ISREG(st.st_mode) else "other"


def worktree_hunks(repo: Path, rel: str) -> tuple[list[Hunk], bool]:
    """HEAD-to-worktree hunks for one path; an untracked file is one all-plus hunk.

    A symlink, a submodule or anything that is not a regular file is reported as binary:
    it has no lines to split."""
    full = repo / rel
    kind = _kind(full)
    base = base_rev(repo)
    entry = _tree_entry(repo, rel, base)
    if kind in ("link", "dir", "other") or (entry and entry[0] in ("120000", "160000")):
        return [], True
    if entry is None:
        if kind != "file":
            return [], False
        data = full.read_bytes()
        if b"\0" in data[:8192]:
            return [], True
        if not data:
            return [], False
        text = _dec(data)
        lines = text.split("\n")
        no_eol = lines[-1] != ""
        if not no_eol:
            lines.pop()
        return [Hunk(0, 0, [], lines, new_start=1, new_len=len(lines), new_no_eol=no_eol)], False
    out = _ok(_git(repo, "diff", *DIFF_FLAGS, base, "--", rel), "diff")
    return _parse_hunks(out.stdout)


def staged_hunks(repo: Path, rel: str, env: Mapping[str, str] | None = None) -> tuple[list[Hunk], bool]:
    """Base-to-index hunks for one path, for the index named by `env` (GIT_INDEX_FILE)."""
    head = head_sha(repo, env=env) or EMPTY_TREE
    out = _ok(_git(repo, "diff", "--cached", *DIFF_FLAGS, head, "--", rel, env=env), "diff --cached")
    return _parse_hunks(out.stdout)


def _keys(hunks: Iterable[Hunk]) -> Counter:
    counts: Counter = Counter()
    for h in hunks:
        for line in h.minus:
            counts[line_key("-", line)] += 1
        for line in h.plus:
            counts[line_key("+", line)] += 1
    return counts


def _blob_key(sha: str) -> str:
    return "~" + sha[:20]


def _binary_key(repo: Path, rel: str) -> str:
    """Key for a file with no lines (binary, symlink, submodule): its git object id, so
    the working copy and a staged copy of the same content carry the same key. A
    symlink is hashed as its target name; the file it points to is never read."""
    full = repo / rel
    try:
        if full.is_symlink():
            data = _enc(os.readlink(full))
            out = _git(repo, "hash-object", "--stdin", "--no-filters", binary=True, input_bytes=data)
        elif full.is_dir():
            return "~dir"
        elif not full.exists():
            return "~deleted"
        else:
            out = _git(repo, "hash-object", "--no-filters", "--", rel, binary=True)
    except OSError:
        return "~deleted"
    _ok(out, "hash-object")
    return _blob_key(_dec(out.stdout).strip())


def _index_entry(repo: Path, rel: str, env: Mapping[str, str] | None = None) -> tuple[str, str] | None:
    """(mode, sha) of `rel` in the index named by `env`, or None when absent."""
    out = _ok(_git(repo, "ls-files", "-s", "-z", "--", rel, env=env), "ls-files")
    for rec in _nul(out.stdout):
        meta, _, path = rec.partition("\t")
        if path == rel:
            mode, sha, _stage = meta.split()
            return mode, sha
    return None


def _worktree_keys(repo: Path, rel: str) -> Counter:
    hunks, binary = worktree_hunks(repo, rel)
    if binary:
        return Counter({_binary_key(repo, rel): 1})
    return _keys(hunks)


def _staged_keys(repo: Path, rel: str) -> Counter:
    """Keys staged in the SHARED index. A staged line stays owned even after its author
    restores the working file, so a plain commit cannot ship it unprotected."""
    env = shared_index_env(repo)
    quiet = _ok(_git(repo, "diff", "--cached", "--quiet", base_rev(repo), "--", rel, env=env),
                "diff --cached", (0, 1))
    if quiet.returncode == 0:
        return Counter()
    hunks, binary = staged_hunks(repo, rel, env=env)
    if binary:
        entry = _index_entry(repo, rel, env=env)
        return Counter({_blob_key(entry[1]) if entry else "~deleted": 1})
    return _keys(hunks)


# ── observation ──────────────────────────────────────────────────────────────


class _FileState:
    """Per-path ownership record: key -> owners, one entry per occurrence, oldest first.

    A separate lock file serializes readers and writers; a write goes to a temporary
    file that replaces the record atomically, so an interrupted hook never leaves a
    half-written record behind. A record that cannot be parsed is reported as corrupt."""

    def __init__(self, repo: Path, rel: str) -> None:
        state_dir(repo)
        self.path = _record_path(repo, rel)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.repo, self.rel = repo, rel
        self._fh = None
        self.corrupt = False
        self.data: dict = {"path_hash": _digest(rel), "lines": {}, "stat": None}

    def __enter__(self) -> _FileState:
        self._fh = open(self.lock_path, "a", encoding="utf-8")
        fcntl.flock(self._fh, fcntl.LOCK_EX)
        self._hold = held()
        self._hold.__enter__()
        try:
            raw: str | None = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raw = None  # no record yet: nobody owns anything
        except (OSError, UnicodeDecodeError):
            raw = ""
        if raw is not None:
            # Every record this code writes has a "lines" map; anything else (an empty
            # file, whitespace, `{}`, a cut-short write) is damaged, never "no owners".
            try:
                data = json.loads(raw) if raw.strip() else None
                if isinstance(data, dict) and isinstance(data.get("lines"), dict):
                    self.data = data
                else:
                    self.corrupt = True
            except ValueError:
                self.corrupt = True
        return self

    def save(self) -> None:
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def __exit__(self, *exc: object) -> None:
        if self._fh is not None:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()
            self._hold.__exit__(None, None, None)


def _stat_sig(full: Path) -> list[int] | None:
    try:
        st = full.lstat()
        return [st.st_mtime_ns, st.st_size]
    except OSError:
        return None


def _contested(*sessions: str) -> str:
    """An owner meaning "one of these sessions wrote it, and which cannot be known"."""
    names: set[str] = set()
    for s in sessions:
        if s and s.startswith(CONTESTED):
            names |= _participants(s)
        elif s and s != UNKNOWN:
            names.add(s)
    return CONTESTED + ",".join(sorted(names))


def _participants(owner: str) -> set[str]:
    return {p for p in owner[1:].split(",") if p} if owner.startswith(CONTESTED) else set()


def _is_session(owner: str) -> bool:
    return bool(owner) and owner != UNKNOWN and not owner.startswith(CONTESTED)


def _call_key(call: str) -> str:
    """What is kept of a call's id. It comes from the agent, so any string must do: an error here would cost the whole observation."""
    return hashlib.sha1(call.encode("utf-8", "surrogatepass")).hexdigest() if call else ""


def _starts(data: dict) -> list[list[str]]:
    """The reported starts of edits without their end: [session, digest of the call's id or ""], oldest first.

    `pending` cannot answer this: it forgets an edit that waited two minutes for its approval, and holds one entry for two
    edits of one session at once. But an edit that began under a release before 0.5.1 is only in there: it counts as one
    start without an id. These are extra facts beside the record, so whatever is damaged here is left out."""
    kept, open_edits = data.get("starts"), data.get("pending")
    starts = [s for s in (kept if isinstance(kept, list) else ())
              if isinstance(s, list) and len(s) == 2 and all(isinstance(x, str) for x in s)]
    known = {s[0] for s in starts}
    return starts + [[session, ""] for session in (open_edits if isinstance(open_edits, dict) else ()) if session not in known]


def _doubts(data: dict, *places: Mapping[str, list[str]]) -> dict[str, dict[str, int]]:
    """owner -> line key -> how many of its lines were there at the end of an edit whose start nobody reported, so that
    somebody unseen may have written them. The owner is a session, or `!<session>`: possibly its own and nobody else's. Only
    that session has to deal with it: `lines` names the owners as ever, for the others and for every other release. Never
    more than the owner has in `places`."""
    found: dict[str, dict[str, int]] = {}
    recorded = data.get("doubts")
    for owner, keys in (recorded.items() if isinstance(recorded, dict) else ()):
        for key, n in (keys.items() if isinstance(keys, dict) else ()):
            owned = sum(list(place.get(key) or ()).count(owner) for place in places)
            if isinstance(n, int) and min(n, owned) > 0:
                found.setdefault(owner, {})[key] = min(n, owned)
    return found


def _doubtful(key: str, owners: list[str], doubts: dict[str, dict[str, int]], session: str) -> list[int]:
    """Where the lines are that a commit of `session` would take without a word although they are in doubt."""
    return [i for owner in (session, _contested(session)) if key in doubts.get(owner, {})
            for i in [i for i, o in enumerate(owners) if o == owner][:doubts[owner][key]]]


def _move_doubts(doubts: dict[str, dict[str, int]], before: str, after: str, keys: Iterable[str]) -> None:
    """The lines get another owner, and their doubts go with them."""
    for key in keys:
        if n := doubts.get(before, {}).pop(key, 0):
            doubts.setdefault(after, {})[key] = doubts.get(after, {}).get(key, 0) + n


def observe(repo: Path, rel: str, owner: str, *, phase: str = "", session: str = "", call: str = ""
            ) -> dict[str, list[str]]:
    """Reconcile the recorded owners with the file's current diff; new lines go to `owner`.

    The diff is read while holding the record's lock, so a slower observer can never
    overwrite a newer record with an older snapshot. If a git read fails, nothing is
    saved. `phase` is "pre" or "post" for an edit tool's hook pair, `call` that call's id if known.

    Only the look before an edit tells its lines from what somebody else had written until then. Without
    it (the hook failed, or the settings do not send it) the new lines are the session's, with a doubt.

    A line that appears while ANOTHER session has an edit of this file open may be that
    session's, so it is recorded as contested (``!<sessions>``), never as unknown: an
    unknown line is free to commit, a contested one is not. When that session's own
    post-hook runs and nobody else's edit overlapped, the contested lines that name only
    it become its own. A record that cannot be read makes every line contested.

    When the file disappears (deleted, moved or renamed), the added lines other sessions
    owned are kept as `vanished`, so committing the deletion is refused while they are
    live; if the file comes back, they are matched again."""
    with _FileState(repo, rel) as state:
        worktree = _worktree_keys(repo, rel)
        staged = _staged_keys(repo, rel)
        lines: dict[str, list[str]] = {} if state.corrupt else (state.data.get("lines") or {})
        vanished: dict[str, list[str]] = {} if state.corrupt else (state.data.get("vanished") or {})
        now = time.time()
        pending = {s: t for s, t in (state.data.get("pending") or {}).items()
                   if isinstance(t, (int, float)) and now - t < PENDING_TTL_SECS}
        others_pending = {s for s in pending if s != session}
        starts, doubts = _starts(state.data), _doubts(state.data, lines, vanished)
        unstarted = False
        fill, staged_fill = owner, UNKNOWN
        if state.corrupt:
            fill = staged_fill = CONTESTED
        elif others_pending:
            fill = staged_fill = _contested(owner, *others_pending)
        if phase == "post" and session:
            call = _call_key(call)
            mine = [s for s in starts if s == [session, call]] or [s for s in starts if s[0] == session and not (s[1] and call)]
            unstarted = not mine
            if mine:
                starts.remove(mine[0])
            pending.pop(session, None)
            solo = _contested(session)
            if unstarted:       # every line seen while only this session's edit was open, and the new ones, below
                doubts[solo] = {key: lines.get(key, []).count(solo) + vanished.get(key, []).count(solo) for key in {*lines, *vanished}}
            if not others_pending:
                _move_doubts(doubts, solo, session, list(doubts.get(solo, ())))
                lines = {k: [session if o == solo else o for o in v] for k, v in lines.items()}
                vanished = {k: [session if o == solo else o for o in v] for k, v in vanished.items()}
        missing = _kind(repo / rel) == "missing"
        if not missing and vanished:  # the file is back: its lines' owners come back too
            for key, owners in vanished.items():
                lines[key] = list(lines.get(key, [])) + owners
            vanished = {}
        merged: dict[str, list[str]] = {}
        for key in set(worktree) | set(staged):
            count = max(worktree[key], staged[key])
            old = list(lines.get(key, []))
            owners = old[:count]
            # Final review, finding 1: identical lines are counted, not located. When their
            # count shrinks and the copies had different owners, which copy went cannot be
            # told, so every survivor is contested among those owners. Keeping the oldest
            # (or newest) owner only chooses which session silently loses its line.
            # Re-review, finding 1: an unknown copy counts as a different owner too, so
            # [?, B] shrinking to one copy leaves a survivor that may be B's.
            if len(old) > count and len(set(old)) > 1:
                owners = [_contested(*old)] * len(owners)
                for name in set(old) & set(doubts):
                    _move_doubts(doubts, name, _contested(*old), [key])
            fresh = max(0, worktree[key] - len(owners))   # new in the working file: the editor's
            owners.extend([fill] * fresh)
            if unstarted and fresh:
                doubt = doubts.setdefault(fill, {})
                doubt[key] = doubt.get(key, 0) + fresh
            owners.extend([staged_fill] * (count - len(owners)))  # seen only staged
            merged[key] = owners
        if missing and not _in_head(repo, rel, base_rev(repo)):
            vanished = {}  # gone and not committed anywhere: nothing left to protect
        elif missing:
            for key, old in lines.items():
                gone = [o for o in old[len(merged.get(key, [])):]
                        if key.startswith("+") and o != owner and o != UNKNOWN]
                if gone:
                    vanished[key] = list(vanished.get(key, [])) + gone
        if phase == "pre" and session:
            pending[session] = now
            starts.append([session, _call_key(call)])
        state.data["starts"] = starts[-STARTS_KEPT:]
        state.data["doubts"] = _doubts({"doubts": doubts}, merged, vanished)
        state.data["lines"] = merged
        state.data["vanished"] = vanished
        state.data["pending"] = pending
        state.data["stat"] = _stat_sig(repo / rel)
        state.data["updated"] = now
        state.save()
    if _is_session(owner):
        touch_live(repo, owner)
    return merged


def claim(repo: Path, rel: str, me: str) -> tuple[int, int]:
    """Hand every unattributed or contested pending line of `rel` to `me`. Returns how many
    added and removed lines moved (a replaced line is one of each). Claiming a contested line
    is a decision: it may be another session's."""
    observe(repo, rel, UNKNOWN)
    added = removed = 0
    with _FileState(repo, rel) as state:
        lines: dict[str, list[str]] = state.data.get("lines") or {}
        doubtful = _doubts(state.data, lines)
        doubts = _doubts(state.data, lines, state.data.get("vanished") or {})
        for key, owners in lines.items():
            mine = set(_doubtful(key, owners, doubtful, me))
            for i, owner in enumerate(owners):
                if i in mine:
                    doubts[owner][key] -= 1
                if owner == UNKNOWN or owner.startswith(CONTESTED) or i in mine:
                    owners[i] = me
                    if key.startswith("-"):
                        removed += 1
                    else:
                        added += 1
        state.data["doubts"] = doubts
        state.data["lines"] = lines
        state.save()
    touch_live(repo, me)
    return added, removed


def _record(repo: Path, rel: str) -> dict:
    try:
        data = json.loads(_record_path(repo, rel).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def recorded_stat(repo: Path, rel: str) -> list[int] | None:
    try:
        return json.loads(_record_path(repo, rel).read_text(encoding="utf-8")).get("stat")
    except (OSError, ValueError, AttributeError):
        return None


def has_state(repo: Path, rel: str) -> bool:
    return _record_path(repo, rel).exists()


def dirty_paths(repo: Path, cap: int | None = DIRTY_SCAN_CAP) -> tuple[list[str], bool]:
    """Dirty paths (files and symlinks; never submodule directories), those with an
    ownership record first. Returns (paths, truncated)."""
    out = _ok(_git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                   "--ignore-submodules=all"), "status")
    entries = out.stdout.split("\0")
    paths: list[str] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status, rel = entry[:2], entry[3:]
        found = [rel]
        if ("R" in status or "C" in status) and i < len(entries):
            found.append(entries[i])  # the rename source follows as its own NUL field
            i += 1
        for one in found:
            if one and not one.endswith("/") and _kind(repo / one) != "dir" and one not in paths:
                paths.append(one)
    paths.sort(key=lambda p: not has_state(repo, p))
    if cap is not None and len(paths) > cap:
        return paths[:cap], True
    return paths, False


def scan_after_shell(repo: Path, owner: str) -> list[str]:
    """After a shell call: attribute every dirty file whose bytes moved since last seen."""
    changed = []
    for rel in dirty_paths(repo)[0]:
        if _stat_sig(repo / rel) != recorded_stat(repo, rel):
            observe(repo, rel, owner)
            changed.append(rel)
    return changed


# ── ownership decisions ──────────────────────────────────────────────────────


@dataclass
class Verdict:
    rel: str
    allowed: Counter                      # key -> occurrences this session may commit
    foreign: dict[str, int]               # live foreign session -> pending line count
    unknown: int                          # unattributed pending lines
    auto_adopted: dict[str, int]          # quiet sessions whose lines were adopted
    ambiguous: int = 0                    # my lines whose text also belongs to a live peer
    contested: int = 0                    # lines that may be a live peer's: never free to commit
    contested_by: set[str] = field(default_factory=set)  # the live peers they may belong to
    contested_keys: set[str] = field(default_factory=set)  # keys with a blocking occurrence
    ambiguous_keys: set[str] = field(default_factory=set)  # allowed keys whose text a live peer also owns
    vanished: dict[str, int] = field(default_factory=dict)  # live peer -> lines lost with the file
    removed: dict[str, int] = field(default_factory=dict)  # owner -> how many of its lines are removals
    unknown_removed: int = 0              # how many unattributed lines are removals
    discarded: int = 0                    # lines (not authors) a deletion would discard
    unstarted: int = 0                    # lines new at the end of an edit of mine whose start was not reported

    @property
    def shared(self) -> bool:
        return bool(self.foreign) or self.contested > 0 or bool(self.vanished)


def evaluate(repo: Path, rel: str, me: str, *, claims: Iterable[str] = (),
             env: Mapping[str, str] | None = None, now: float | None = None) -> Verdict:
    env = os.environ if env is None else env
    adopt = adopt_list(env)
    lines = observe(repo, rel, UNKNOWN)  # refresh: anything unrecorded becomes unknown
    record = _record(repo, rel)
    gone = record.get("vanished") or {}
    doubts = _doubts(record, lines)
    unstarted = 0
    for key in {*doubts.get(me, ()), *doubts.get(_contested(me), ())}:   # to the session itself, nobody knows who wrote these
        lines[key] = list(lines[key])
        for i in _doubtful(key, lines[key], doubts, me):
            lines[key][i] = UNKNOWN
            unstarted += 1
    owners_all = {o for owners in lines.values() for o in owners}
    live_foreign = {o for o in owners_all if _is_session(o) and o != me
                    and not _adopted(o, adopt) and is_live(repo, o, now)}
    claimed = rel in set(claims) or "any" in adopt

    def blockers(owner: str) -> set[str] | None:
        """The live peers a contested line may belong to; None when it is free to take."""
        names = _participants(owner)
        if not names:
            return {"(a damaged ownership record)"}
        live = {n for n in names - {me} if not _adopted(n, adopt) and is_live(repo, n, now)}
        return live or None

    contested_owners = {o: blockers(o) for o in owners_all | {o for v in gone.values() for o in v}
                        if o.startswith(CONTESTED)}
    contested_by = {n for b in contested_owners.values() if b for n in b}
    allowed: Counter = Counter()
    foreign: Counter = Counter()
    auto: Counter = Counter()
    removed: Counter = Counter()
    unknown = 0
    unknown_removed = 0
    ambiguous = 0
    contested = 0
    contested_keys: set[str] = set()
    ambiguous_keys: set[str] = set()
    lost: Counter = Counter()
    discarded = 0
    for owners in gone.values():
        for owner in owners:
            # A claim takes unattributed and contested lines only. A known live peer's line
            # that left with a moved file is taken by adoption alone (final review, finding 4).
            if _is_session(owner) and owner != me and not _adopted(owner, adopt) \
                    and is_live(repo, owner, now):
                lost[owner] += 1
                discarded += 1
            elif claimed:
                continue
            elif owner.startswith(CONTESTED) and contested_owners.get(owner):
                for name in contested_owners[owner] or ():
                    lost[name] += 1
                discarded += 1  # one line, however many sessions may have written it
    for key, owners in lines.items():
        allowed_before = allowed[key]
        for owner in owners:
            if owner == me or (_is_session(owner) and _adopted(owner, adopt)):
                allowed[key] += 1
            elif owner == UNKNOWN:
                if not (live_foreign or contested_by) or claimed:
                    allowed[key] += 1
                else:
                    unknown += 1
                    unknown_removed += key.startswith("-")
            elif owner.startswith(CONTESTED):
                if claimed or not contested_owners.get(owner):
                    allowed[key] += 1
                    if not claimed:
                        for name in _participants(owner) - {me}:
                            auto[name] += 1  # its possible authors have all gone quiet
                            removed[name] += key.startswith("-")
                else:
                    contested += 1
                    contested_keys.add(key)
            elif owner in live_foreign:
                foreign[owner] += 1
                removed[owner] += key.startswith("-")
            else:  # a session that has gone quiet: adopted, and said so
                allowed[key] += 1
                auto[owner] += 1
                removed[owner] += key.startswith("-")
        # Re-review, finding 1: identical copies are counted, not located. Any credit that
        # lets this caller stage the text (its own, adopted, a quiet session's) cannot tell
        # which copy is staged when a live peer owns a copy too.
        here = allowed[key] - allowed_before
        if here and any(o in live_foreign for o in owners):
            ambiguous += here
            ambiguous_keys.add(key)
    return Verdict(rel, allowed, dict(foreign), unknown, dict(auto), ambiguous, contested,
                   contested_by, contested_keys, ambiguous_keys, dict(lost), dict(removed),
                   unknown_removed, discarded, unstarted)


def _unstarted_note(rel: str, v: Verdict) -> str:
    return (f"{rel}: the start of an edit was not reported, so {v.unstarted} line(s) credited to this session may be somebody "
            "else's. Compare them with what you changed. If this comes back, look at the PreToolUse hook in your agent's settings.")


def count_lines(total: int, removed: int) -> str:
    """'3 added line(s)', '1 removed line(s)' or '1 added and 1 removed line(s)'.

    A replaced line is one removal plus one addition, so naming both keeps a
    one-line edit from reading as two unexplained lines."""
    added = total - removed
    if not removed:
        return f"{added} added line(s)"
    if not added:
        return f"{removed} removed line(s)"
    return f"{added} added and {removed} removed line(s)"


def _describe_foreign(repo: Path, v: Verdict) -> str:
    parts = [f"{count_lines(n, v.removed.get(s, 0))} from {session_label(s)} ({_age(repo, s)})"
             for s, n in v.foreign.items()]
    if v.contested:
        who = ", ".join(sorted(session_label(s) if not s.startswith("(") else s
                               for s in v.contested_by))
        parts.append(f"{v.contested} line(s) whose author is uncertain, possibly {who}")
    for s, n in v.vanished.items():
        parts.append(f"{n} uncommitted line(s) by {session_label(s)} that left with the file "
                     "(deleted or moved)")
    return "; ".join(parts)


# ── split staging (the commit lane) ──────────────────────────────────────────


def own_content(repo: Path, rel: str, allowed: Counter) -> bytes:
    """HEAD's text with only the allowed diff lines applied (first occurrences win).

    Raises Unsplittable when the result cannot be known: a replacement hunk (lines
    removed and lines added together) that mixes this session's change with another's,
    because a line-text ledger cannot tell which added line replaced which removed one;
    or a file whose last line has no final newline."""
    base = base_rev(repo)
    head = _dec(_git(repo, "show", f"{base}:{rel}", binary=True, check=True).stdout) \
        if base != EMPTY_TREE else ""
    if head and not head.endswith("\n"):
        raise Unsplittable("its committed version has no final newline")
    head_lines = head.split("\n")[:-1] if head else []  # an empty file has no lines
    hunks, binary = worktree_hunks(repo, rel)
    if binary:
        raise Unsplittable("it is binary, a symlink or a submodule")
    budget = Counter(allowed)
    out: list[str] = []
    cursor = 0  # index into head_lines
    for h in hunks:
        if h.old_no_eol or h.new_no_eol:
            raise Unsplittable("its last line has no final newline")
        start = h.old_start - 1 if h.old_len > 0 else h.old_start
        out.extend(head_lines[cursor:start])
        take_minus = []
        for line in h.minus:
            key = line_key("-", line)
            take_minus.append(budget[key] > 0)
            if budget[key] > 0:
                budget[key] -= 1
        take_plus = []
        for line in h.plus:
            key = line_key("+", line)
            take_plus.append(budget[key] > 0)
            if budget[key] > 0:
                budget[key] -= 1
        decisions = take_minus + take_plus
        if h.minus and h.plus and any(decisions) and not all(decisions):
            first = h.new_start if h.new_len else h.old_start
            raise Unsplittable(
                f"near line {first} your change and another session's change replace the same "
                "or adjacent lines, so which new line replaces which old one cannot be known")
        for idx, keep_out in enumerate(take_minus):
            if not keep_out:
                out.append(head_lines[start + idx])
        for line, keep in zip(h.plus, take_plus, strict=True):
            if keep:
                out.append(line)
        cursor = start + h.old_len
    out.extend(head_lines[cursor:])
    text = "\n".join(out) + ("\n" if out else "")
    return _enc(text)


@dataclass
class StageResult:
    code: int                                  # 0 staged, 3 git add failed, 5 unsplittable
    split: list[str] = field(default_factory=list)
    ambiguous: dict[str, int] = field(default_factory=dict)


def _staged_by_hand(repo: Path, rel: str) -> bool:
    """Does the shared index hold a version of `rel` that differs from both HEAD and the
    working file? (Staging the whole working file adds nothing the split would lose.)"""
    env = shared_index_env(repo)
    if _ok(_git(repo, "diff", "--cached", "--quiet", base_rev(repo), "--", rel, env=env),
           "diff --cached", (0, 1)).returncode == 0:
        return False
    return _ok(_git(repo, "diff", "--quiet", "--", rel, env=env), "diff", (0, 1)).returncode == 1




def stage(repo: Path, index_file: str, me: str, paths: list[str], claims: list[str],
          env: Mapping[str, str] | None = None) -> StageResult:
    """Stage `paths` into a PRIVATE index, splitting files shared with live sessions.

    Every refusal is decided before anything is staged."""
    env = dict(os.environ if env is None else env)
    genv = {**env, "GIT_INDEX_FILE": index_file}
    expanded = _git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                    "--", *paths, env=genv)
    if expanded.returncode != 0:
        sys.stderr.write(expanded.stderr)
        return StageResult(3)
    refusals: list[str] = []
    notes: list[str] = []
    planned: list[tuple[str, Verdict, bytes]] = []
    for rel in sorted(set(_nul(expanded.stdout))):
        if not has_state(repo, rel):
            continue
        v = evaluate(repo, rel, me, claims=claims, env=env)
        if v.auto_adopted:
            notes.append(f"{rel}: adopting lines from a quiet session: " + ", ".join(
                f"{count_lines(n, v.removed.get(s, 0))} from {session_label(s)} ({_age(repo, s)})"
                for s, n in v.auto_adopted.items()))
        if not v.shared:
            if v.unstarted:
                notes.append(_unstarted_note(rel, v))
            continue
        who = _describe_foreign(repo, v)
        if not _in_head(repo, rel, base_rev(repo)) or _kind(repo / rel) != "file":
            refusals.append(f"  {rel}: shared with {who}, and a new, deleted, binary or "
                            "symlinked file cannot be split line by line.")
            continue
        if _staged_by_hand(repo, rel):
            refusals.append(f"  {rel}: shared with {who}, and the shared index holds a staged "
                            "version of it (`git add -p` or similar) that a split would ignore. "
                            f"Unstage it with `git restore --staged -- {rel}` and retry.")
            continue
        if v.contested:
            refusals.append(f"  {rel}: shared with {who}. Those lines appeared while another "
                            "session's edit of this file was open, or their record was damaged, "
                            f"so they may not be yours. If they are, re-run with --claim {rel}.")
            continue
        if v.unknown:
            refusals.append(f"  {rel}: shared with {who}; {count_lines(v.unknown, v.unknown_removed)} have no recorded "
                            "author (a shell edit, another process, two edits at the same moment, "
                            f"or an edit whose start was not reported). If they are yours, run `{COMMAND} claim {as_arguments([rel])}` or "
                            f"re-run with --claim {rel}.")
            continue
        try:
            planned.append((rel, v, own_content(repo, rel, v.allowed)))
        except Unsplittable as why:
            refusals.append(f"  {rel}: shared with {who}; {why}.")
    for note in notes:
        print("masons-mark: " + note, file=sys.stderr)
    if refusals:
        print("masons-mark: REFUSED. Nothing was committed. These files hold another live "
              "session's uncommitted lines and cannot be split safely:", file=sys.stderr)
        print("\n".join(refusals), file=sys.stderr)
        print("  To commit them together, take over that session's lines on purpose with\n"
              "  MASONS_MARK_ADOPT=<id-prefix>, or wait until it has committed. When both of\n"
              "  you changed neighbouring lines, waiting does not help (its commit refuses too):\n"
              "  agree which session commits both changes, and that one adopts the other's.",
              file=sys.stderr)
        return StageResult(5)
    added = _git(repo, "add", "-A", "--", *paths, env=genv)
    if added.returncode != 0:
        sys.stderr.write(added.stderr)
        return StageResult(3)
    result = StageResult(0, split=[rel for rel, _v, _b in planned])
    base = base_rev(repo)
    for rel, v, blob_text in planned:
        blob = _git(repo, "hash-object", "-w", "--stdin", "--no-filters", input_bytes=blob_text,
                    check=True).stdout.strip()
        entry = _tree_entry(repo, rel, base)
        mode = entry[0] if entry else "100644"
        _git(repo, "update-index", "--cacheinfo", f"{mode},{blob},{rel}", env=genv, check=True)
        print(f"masons-mark: {rel}: split. Committing your lines only; leaving "
              f"{_describe_foreign(repo, v)} in the working tree.", file=sys.stderr)
        if v.ambiguous:
            result.ambiguous[rel] = v.ambiguous
    return result


def _tree_map(repo: Path, rev: str, paths: list[str], env: Mapping[str, str]) -> dict[str, str]:
    if rev == EMPTY_TREE:
        return {}
    got = {}
    out = _ok(_git(repo, "ls-tree", "-r", "-z", rev, "--", *paths, env=env), "ls-tree")
    for rec in _nul(out.stdout):
        meta, _, path = rec.partition("\t")
        mode, _kind, sha = meta.split()
        got[path] = f"{mode} {sha}"
    return got


def intent_to_add(repo: Path, paths: list[str], env: Mapping[str, str] | None = None) -> set[str]:
    """Paths whose index entry is only an intent to add (`git add -N`): no staged content,
    although the entry carries the empty blob. `git status --porcelain=v2` reports such an
    entry with an all-zero index mode and a worktree state of A."""
    if not paths:
        return set()
    out = _ok(_git(repo, "status", "--porcelain=v2", "-z", "--untracked-files=no",
                   "--ignore-submodules=all", "--", *paths, env=env), "status")
    found = set()
    for rec in _nul(out.stdout):
        fields = rec.split(" ", 8)
        if len(fields) == 9 and fields[0] == "1" and fields[1][1:] == "A" and fields[4] == "000000":
            found.add(fields[8])
    return found


def _index_map(repo: Path, paths: list[str], env: Mapping[str, str]) -> dict[str, str]:
    got = {}
    out = _ok(_git(repo, "ls-files", "-s", "-z", "--", *paths, env=env), "ls-files")
    for rec in _nul(out.stdout):
        meta, _, path = rec.partition("\t")
        mode, sha, _stage = meta.split()
        got[path] = f"{mode} {sha}"
    return got


def resync_shared_index(repo: Path, old_head: str, env: Mapping[str, str] | None = None, *,
                        made: str = "HEAD", only: list[str] | None = None) -> int:
    """After a private-index commit, move the SHARED index to the new HEAD for the
    committed paths, but only entries nobody staged (still at the old HEAD's blob).

    Skipping this leaves the shared index holding the old blobs, which is a staged
    revert that the next plain `git commit` from any session would ship.

    The compare and the update happen while holding git's own `index.lock`, on a copy
    that then replaces the index atomically, the way git itself writes it. A `git add`
    in that moment fails with "index.lock exists" instead of being silently lost. Any
    failed git read leaves the shared index untouched and returns 1."""
    env = _no_index_env(env)
    old = old_head or EMPTY_TREE
    try:
        # Only what the commit `made` changed (re-review, finding 2: repair after later
        # commits must not move entries those commits changed), within `only` when given.
        paths = _nul(_ok(_git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z",
                              "--no-renames", old, made, env=env), "diff-tree").stdout)
        if only is not None:
            allowed = set(only)
            paths = [p for p in paths if p in allowed]
        if not paths:
            return 0
        before, after = _tree_map(repo, old, paths, env), _tree_map(repo, "HEAD", paths, env)
    except GitError as exc:
        print(f"masons-mark: {exc}", file=sys.stderr)
        return 1
    index_path = _shared_index_path(str(repo))
    lock_path = index_path + ".lock"
    for attempt in range(20):
        try:
            fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        except FileExistsError:
            time.sleep(0.1 * (attempt + 1))
            continue
        copy = f"{index_path}.masons-mark.{os.getpid()}"
        replaced = False
        try:
            if os.path.exists(index_path):
                shutil.copyfile(index_path, copy)
            cenv = {**env, "GIT_INDEX_FILE": copy}
            # Second re-review, finding 3: a conflict's stages are not "unstaged", and
            # collapsing them into one entry would resolve someone's merge. Wait for it.
            conflicted = _nul(_ok(_git(repo, "ls-files", "-u", "-z", "--", *paths, env=cenv),
                                  "ls-files -u").stdout)
            if conflicted:
                names = sorted({rec.partition("\t")[2] for rec in conflicted})
                print(f"masons-mark: {', '.join(names[:5])} {'has' if len(names) == 1 else 'have'} "
                      "unresolved conflict entries in the index, so the shared index was\n"
                      "  not updated. Resolve the conflict (`git status`), then run "
                      f"`{COMMAND} repair`.", file=sys.stderr)
                return 1
            index = _index_map(repo, paths, cenv)
            intent = intent_to_add(repo, paths, cenv)
            records = []
            for p in paths:
                unstaged = index.get(p) == before.get(p) or p in intent  # `add -N` stages nothing
                if index.get(p) == after.get(p) or not unstaged:
                    continue  # already current, or someone staged something of their own
                if p in after:
                    mode, sha = after[p].split()
                    records.append(f"{mode} {sha}\t{p}")
                else:
                    records.append(f"0 {'0' * 40}\t{p}")
            if not records:
                return 0
            _ok(_git(repo, "update-index", "-z", "--index-info", env=cenv,
                     input_bytes=_enc("\0".join(records) + "\0")), "update-index")
            with open(copy, "rb") as fh:
                data = fh.read()
            with os.fdopen(fd, "wb") as out:  # a buffered write writes every byte or raises
                fd = -1
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            if os.path.getsize(lock_path) != len(data):
                raise OSError("the new index was not written completely")
            os.replace(lock_path, index_path)
            replaced = True
            return 0
        except (GitError, OSError) as exc:
            print(f"masons-mark: {exc}", file=sys.stderr)
            return 1
        finally:
            if fd >= 0:
                os.close(fd)
            if not replaced:
                try:
                    os.unlink(lock_path)
                except OSError:
                    pass
            for leftover in (copy, copy + ".lock"):
                try:
                    os.unlink(leftover)
                except OSError:
                    pass
    print("masons-mark: the shared index stayed locked (index.lock) by another git command.",
          file=sys.stderr)
    return 1


# A commit made through the private index is finished only once the shared index has
# moved too. Until then the shared index still holds the files as they were, and a plain
# `git commit` by anyone would commit that older version: a silent revert. The commit
# command writes this marker before committing and removes it after the resync.
def _git_dir(repo: Path) -> str:
    return _git(repo, "rev-parse", "--absolute-git-dir").stdout.strip("\n")


def _inflight_path(repo: Path) -> Path:
    """This worktree's marker. Linked worktrees share the state directory but each has its
    own index, so each has its own marker (final review, finding 3)."""
    key = hashlib.sha256(_git_dir(repo).encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return state_root(repo) / "inflight" / f"{key}.json"


def _legacy_inflight_path(repo: Path) -> Path:
    """Where 0.1.0 kept its one marker. It records no worktree."""
    return state_root(repo) / "inflight.json"


def _has_linked_worktrees(repo: Path) -> bool:
    """True when the repository has a linked worktree, or when that cannot be read."""
    out = _git(repo, "worktree", "list", "--porcelain")
    if out.returncode != 0:
        return True
    return sum(1 for line in out.stdout.splitlines() if line.startswith("worktree ")) > 1


def _marker(repo: Path) -> Path | None:
    """The existing marker for this worktree, else a 0.1.0 marker, else None.

    A 0.1.0 marker is seen from every worktree: with no linked worktree it can only be
    the main worktree's; with one, its owner cannot be told (re-review, finding 3), and
    `_read_inflight` reports it as unplaceable in all of them."""
    for path in (_inflight_path(repo), _legacy_inflight_path(repo)):
        if path.exists():
            return path
    return None


def begin_inflight(repo: Path, old_head: str, paths: list[str], *, tree: str) -> str:
    """Record a commit about to be made: its parent (`old_head`), the tree it will commit
    and its paths, so recovery can prove which commit it is. Returns the marker's id.
    Refuses (RuntimeError) while an earlier commit's marker is unresolved: run
    `repair_inflight` first. A marker without a tree or paths protects nothing, so one is
    never written (ValueError)."""
    if not _OBJECT_ID.fullmatch(tree or "") or not paths:
        raise ValueError("an interrupted-commit marker needs the commit's tree and paths")
    state_dir(repo)
    if _marker(repo) is not None:
        raise RuntimeError("an earlier commit's shared-index update is unfinished")
    path = _inflight_path(repo)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    token = f"{os.getpid()}-{time.time_ns()}"
    tmp = path.with_name(f"inflight.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"id": token, "pid": os.getpid(), "old": old_head or EMPTY_TREE,
                               "tree": tree, "git_dir": _git_dir(repo), "paths": paths,
                               "t": time.time()}), encoding="utf-8")
    os.replace(tmp, path)
    return token


class UnreadableMarker(dict):
    """A marker that exists but cannot be trusted: damaged, or a 0.1.0 marker whose
    worktree cannot be told. It is kept, it protects, and it never authorizes recovery."""

    def explain(self) -> str:
        why = ("was written by 0.1.0, which did not record its worktree, and this repository\n"
               "  has linked worktrees, so which worktree's index it describes cannot be told"
               if self.get("reason") == "legacy" else "is damaged or incomplete")
        return (f"masons-mark: the interrupted-commit marker {self['path']}\n  {why}. It is kept "
                "and nothing is updated automatically. In each worktree, check\n  that the index "
                "matches HEAD for the files committed last (`git status`,\n  `git diff --cached`), "
                f"then delete that file:\n    rm {shlex.quote(self['path'])}")


def _valid_marker(data: object, *, legacy: bool, git_dir: str) -> bool:
    """Every field recovery and the reversal guard act on, present and well formed
    (second re-review, finding 2). A current marker must name this worktree and the tree
    it committed; only a 0.1.0 marker, which never recorded them, may lack them."""
    if not isinstance(data, dict):
        return False
    old, paths, tree = data.get("old"), data.get("paths"), data.get("tree", "")
    if not (isinstance(old, str) and _OBJECT_ID.fullmatch(old)
            and isinstance(paths, list) and paths
            and all(isinstance(p, str) and p for p in paths)
            and isinstance(tree, str) and (not tree or _OBJECT_ID.fullmatch(tree))):
        return False
    return legacy or (bool(tree) and data.get("git_dir") == git_dir)


def _read_inflight(repo: Path) -> dict | None:
    """None, a validated marker, or an UnreadableMarker (re-review, findings 3 and 5)."""
    path = _marker(repo)
    if path is None:
        return None
    if path == _legacy_inflight_path(repo) and _has_linked_worktrees(repo):
        return UnreadableMarker(path=str(path), reason="legacy")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return UnreadableMarker(path=str(path))
    legacy = path == _legacy_inflight_path(repo)
    return data if _valid_marker(data, legacy=legacy, git_dir=_git_dir(repo)) \
        else UnreadableMarker(path=str(path))


def end_inflight(repo: Path, token: str | None = None) -> None:
    """Remove the marker; with `token`, only if it is still that commit's marker.
    Raises OSError when the file system will not delete it: the caller must say so."""
    path = _marker(repo)
    if path is None or (token is not None and (_read_inflight(repo) or {}).get("id") != token):
        return
    path.unlink(missing_ok=True)


def _clear_marker(repo: Path, token: str | None) -> int:
    """`end_inflight` for recovery: 0, or 1 with the file named when it cannot be deleted."""
    try:
        end_inflight(repo, token)
    except OSError as exc:
        print(f"masons-mark: the interrupted commit is dealt with, but its marker\n  {_marker(repo)}\n"
              f"  could not be deleted ({type(exc).__name__}: {exc.strerror or exc}). Delete that file yourself;\n"
              "  until then masons-mark commits refuse.", file=sys.stderr)
        return 1
    return 0


def landed_commit(repo: Path, old: str, tree: str, env: Mapping[str, str] | None = None) -> str:
    """HEAD when it is provably the commit recorded as (parent `old`, `tree`), else "".
    Without a recorded tree only the parent can be checked."""
    head = head_sha(repo, env=env)
    if not head or head == old:
        return ""
    parent = _git(repo, "rev-parse", "-q", "--verify", f"{head}^", env=env).stdout.strip()
    if parent != (old if old != EMPTY_TREE else ""):
        return ""
    if tree and _git(repo, "rev-parse", "-q", "--verify", f"{head}^{{tree}}", env=env).stdout.strip() != tree:
        return ""
    return head


def repair_inflight(repo: Path) -> int:
    """Finish this worktree's interrupted shared-index update, if one is unfinished.

    The caller holds the commit lock, so the commit that wrote the marker has finished
    or died. The index is moved only when HEAD is provably the interrupted commit (its
    recorded parent and tree), and then only entries that still hold the version from
    before that commit. Anything less certain keeps the marker and asks for inspection.
    Returns 0 when nothing is left unfinished, 1 when it still is."""
    data = _read_inflight(repo)
    if data is None:
        return 0
    if isinstance(data, UnreadableMarker):
        print(data.explain(), file=sys.stderr)
        return 1
    old = str(data["old"])
    if (head_sha(repo) or EMPTY_TREE) == old:
        return _clear_marker(repo, data.get("id"))   # the commit never landed
    tree = str(data.get("tree") or "")
    made = landed_commit(repo, old, tree) or _find_landed(repo, old, tree)
    if not made:
        print(f"masons-mark: the interrupted commit (parent {old[:8]}) cannot be identified in\n"
              "  this branch (a hook changed what it committed, or the branch was reset, rebased\n"
              "  or replaced), so updating the index automatically could undo other work. Check `git log` and `git status`, stage\n"
              "  what the index should hold, then delete "
              f"{_marker(repo)}.", file=sys.stderr)
        return 1
    paths = [str(p) for p in data["paths"]]
    undone: list[str] = []
    if paths and made != head_sha(repo):
        genv = dict(os.environ)
        try:
            before, after = _tree_map(repo, old, paths, genv), _tree_map(repo, made, paths, genv)
            now = _tree_map(repo, head_sha(repo) or EMPTY_TREE, paths, genv)
            undone = [p for p in paths if after.get(p) != before.get(p) and now.get(p) == before.get(p)]
        except GitError:
            pass
    if resync_shared_index(repo, old, made=made, only=paths) != 0:
        return 1
    if undone:
        shown = ", ".join(undone[:5]) + (f" (+{len(undone) - 5} more)" if len(undone) > 5 else "")
        print(f"masons-mark: a later commit undid what {made[:8]} changed in {shown}: it was made\n"
              "  from the index that still held the earlier version. Check `git log -p -- "
              f"{undone[0]}`\n  and restore the change if it was not meant to go.",
              file=sys.stderr)
    return _clear_marker(repo, data.get("id"))


def _find_landed(repo: Path, old: str, tree: str, depth: int = 200) -> str:
    """The interrupted commit when later commits landed on top of it: the first-parent
    ancestor of HEAD whose parent is `old` and whose tree is the recorded one. A later
    commit does not make the interrupted one unprovable (finding 3 must not wedge the
    commit command for everyone); only its absence from history does."""
    out = _git(repo, "rev-list", "--first-parent", f"--max-count={depth}", "--parents", "HEAD")
    if out.returncode != 0:
        return ""
    for line in out.stdout.splitlines():
        sha, *parents = line.split()
        first = parents[0] if parents else EMPTY_TREE   # a root commit's parent is "nothing"
        if first == old and (not tree or _git(
                repo, "rev-parse", "-q", "--verify", f"{sha}^{{tree}}").stdout.strip() == tree):
            return sha
    return ""


def _pid_alive(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def guard_reversal(repo: Path, env: Mapping[str, str] | None = None) -> int:
    """pre-commit: refuse a commit whose index still holds the pre-commit version of
    files that a masons-mark commit has just committed (and not yet re-synced)."""
    env = os.environ if env is None else env
    if is_off(env) or (env.get("MASONS_MARK_EXPECT_HEAD") or "").strip():
        return 0
    data = _read_inflight(repo)
    if data is None:
        return 0
    if isinstance(data, UnreadableMarker):
        # Re-review, finding 5: a marker that cannot be trusted still protects.
        print(data.explain().replace("masons-mark: ", "masons-mark: refusing this commit: ", 1),
              file=sys.stderr)
        return EXIT_REFUSED
    old, paths = str(data["old"]), [str(p) for p in data["paths"]]
    genv = dict(env)
    head = head_sha(repo, env=genv) or EMPTY_TREE
    if head == old:
        return 0
    # Fourth re-review: a commit that cannot be identified (a hook changed what it
    # committed and another commit landed at once) may have committed paths this marker
    # does not name. Nothing proves a plain commit safe, so refuse until it is checked.
    tree = str(data.get("tree") or "")
    try:
        made = landed_commit(repo, old, tree, env=genv) or _find_landed(repo, old, tree)
    except GitError:
        made = ""
    if not made:
        running = ("It may still be finishing: retry in a moment. If it is not, check"
                   if _pid_alive(data.get("pid")) else "It is not running. Check")
        print(f"masons-mark: refusing this commit: the commit made by a `masons-mark commit` "
              f"(parent {old[:8]})\n  cannot be identified in this branch (a hook may have changed "
              "what it committed, or another\n  commit landed at once), so this commit could undo "
              f"part of it. {running}\n  `git log -3 --stat` and `git status`, stage what the index "
              f"should hold, then delete\n  {_marker(repo)}.", file=sys.stderr)
        return EXIT_REFUSED
    try:
        before = _tree_map(repo, old, paths, genv)
        now = _tree_map(repo, head, paths, genv)
        index = _index_map(repo, paths, genv)
    except GitError:
        return 0
    undo = [p for p in paths if index.get(p) == before.get(p) and index.get(p) != now.get(p)]
    if not undo:
        return 0
    shown = ", ".join(undo[:5]) + (f" (+{len(undo) - 5} more)" if len(undo) > 5 else "")
    stalled = "" if _pid_alive(data.get("pid")) else (
        " That commit command is no longer running, so the update was interrupted: run "
        f"`{COMMAND} repair`, which finishes it, then retry.")
    print(f"masons-mark: this commit would undo the commit just made by `masons-mark commit` "
          f"({head[:8]}): the index still holds the earlier version of {shown}. It is being "
          f"updated right now; retry in a moment.{stalled}", file=sys.stderr)
    return EXIT_REFUSED


# ── git-native guards ────────────────────────────────────────────────────────


def guard_head(repo: Path, env: Mapping[str, str] | None = None) -> int:
    """pre-commit inside the commit command: refuse when HEAD moved since the command
    built its private index. Committing then would silently revert the commit that
    landed in between, because the private index still holds the older files."""
    env = os.environ if env is None else env
    expect = (env.get("MASONS_MARK_EXPECT_HEAD") or "").strip()
    if not expect or is_off(env):
        return 0
    now = head_sha(repo) or "unborn"
    if now == expect:
        return 0
    print(f"masons-mark: HEAD moved from {expect[:8]} to {now[:8]} while this commit was "
          "being prepared (another commit landed). Refusing, so that commit is not reverted.",
          file=sys.stderr)
    return EXIT_REFUSED


def guard_staged(repo: Path, me: str, env: Mapping[str, str] | None = None) -> int:
    """pre-commit: refuse a commit whose index carries another LIVE session's lines."""
    env = dict(os.environ if env is None else env)
    if guard_head(repo, env) == EXIT_REFUSED or guard_reversal(repo, env) == EXIT_REFUSED:
        return EXIT_REFUSED
    if not me or is_off(env):
        # An unidentified committer (a person at a terminal, a script, a scheduled job)
        # owns nothing, so EVERY line would read as foreign. Fail open, as guard_amend
        # does: only a positive finding about a known caller may block.
        return 0
    names = _ok(_git(repo, "diff", "--cached", "--name-only", "-z", "--no-renames",
                     head_sha(repo, env=env) or EMPTY_TREE, env=env), "diff --cached")
    from_split = bool((env.get("MASONS_MARK_EXPECT_HEAD") or "").strip())  # the commit command
    problems: list[str] = []
    for rel in _nul(names.stdout):
        if not has_state(repo, rel):
            continue
        v = evaluate(repo, rel, me, claims=claims_from_env(env), env=env)
        if not v.shared:
            if v.unstarted and not from_split:     # the commit command has said so
                print("masons-mark: " + _unstarted_note(rel, v), file=sys.stderr)
            continue
        hunks, binary = staged_hunks(repo, rel, env=env)
        if binary:
            entry = _index_entry(repo, rel, env=env)
            staged = Counter({_blob_key(entry[1]) if entry else "~deleted": 1})
        else:
            staged = _keys(hunks)
        refused: Counter = Counter()
        for k, n in staged.items():
            refused[k] = max(0, n - v.allowed.get(k, 0))
            # A key with a contested occurrence is refused even when an allowed occurrence
            # of the same text exists: which of the two is staged cannot be told apart.
            # The same for text both I and a live peer wrote, in a PLAIN commit (final
            # review, finding 1): staging "my" copy and staging theirs look identical in
            # the index. The commit command built its index from its own split, which
            # took only my count of that text and prints a CHECK, so it is not refused:
            # two sessions adding a blank line to one file is the ordinary case.
            if v.allowed.get(k) and (k in v.contested_keys
                                     or (k in v.ambiguous_keys and not from_split)):
                refused[k] = n
        over = sum(refused.values())
        # Additions and removals are counted apart, from the staged lines themselves
        # (final review, finding 9): one replaced line is one of each, not "2 lines".
        over_removed = sum(n for k, n in refused.items() if k.startswith("-"))
        # A staged deletion discards lines that are on record but no longer in the file;
        # they are neither added nor removed lines (re-review, finding 9).
        discarded = v.discarded if v.vanished and _index_entry(repo, rel, env=env) is None else 0
        if over or discarded:
            what = [f"{count_lines(over, over_removed)} staged here are not yours"] if over else []
            if discarded:
                what.append(f"the deletion would discard {discarded} line(s) that are not yours")
            problems.append(f"  {rel}: {'; '.join(what)}: {_describe_foreign(repo, v)}"
                            + (f"; {v.unknown} line(s) of unknown origin" if v.unknown else ""))
    if not problems:
        return 0
    mode = (env.get("MASONS_MARK_ENFORCE") or "1").strip()
    print("masons-mark: this commit would ship another live session's uncommitted lines:",
          file=sys.stderr)
    print("\n".join(problems), file=sys.stderr)
    print(f"  Commit with `{COMMIT_HINT}`, which stages only your own lines.\n"
          "  Taking over that session's work on purpose: MASONS_MARK_ADOPT=<id-prefix> (or any).\n"
          f"  Your own shell edits: `{COMMAND} claim <path>`, or MASONS_MARK_CLAIM=<path>[,<path>].",
          file=sys.stderr)
    if mode == "0":
        print("  (MASONS_MARK_ENFORCE=0: reporting only, commit allowed.)", file=sys.stderr)
        return 0
    return EXIT_REFUSED


_OBJECT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def commit_owner(repo: Path, sha: str) -> str:
    if not _OBJECT_ID.fullmatch(sha):     # an id is a file name here, never a path
        return ""
    try:
        return (state_root(repo) / "commits" / sha).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _debit(repo: Path, owners: list[str], n: int, me: str, now: float | None = None) -> list[str]:
    """Remove `n` credits a commit consumed: the committer's first, then unknown, then quiet
    sessions, and a live peer's last (only a commit that adopted its lines takes them)."""
    def rank(owner: str) -> int:
        if me and owner == me:
            return 0
        if owner == UNKNOWN or owner.startswith(CONTESTED):
            return 1
        return 2 if not is_live(repo, owner, now) else 3
    order = sorted(range(len(owners)), key=lambda i: (rank(owners[i]), i))
    drop = set(order[:n])
    return [o for i, o in enumerate(owners) if i not in drop]


def _parent(repo: Path, sha: str) -> str:
    parents = _git(repo, "rev-list", "--parents", "-n", "1", sha).stdout.split()
    return parents[1] if len(parents) > 1 else EMPTY_TREE


def _commit_keys(repo: Path, sha: str) -> dict[str, Counter]:
    parent = _parent(repo, sha)
    keys: dict[str, Counter] = {}
    names = _ok(_git(repo, "diff", "--name-only", "-z", "--no-renames", parent, sha), "diff")
    for rel in _nul(names.stdout):
        out = _ok(_git(repo, "diff", *DIFF_FLAGS, parent, sha, "--", rel), "diff")
        hunks, binary = _parse_hunks(out.stdout)
        if binary:
            entry = _tree_entry(repo, rel, sha)
            keys[rel] = Counter({_blob_key(entry[1]) if entry else "~deleted": 1})
        else:
            keys[rel] = _keys(hunks)
    return keys


def settle_commit(repo: Path, me: str, sha: str = "HEAD", now: float | None = None,
                  replaced: str = "") -> list[str]:
    """Retire the ownership a commit consumed, so committed lines stop carrying credits.

    Without this a file's record kept the credits of lines already committed until the
    file was next observed, and `observe` then kept the OLDEST owners when the count
    shrank. A later session's identical lines (a blank line, a closing brace) were then
    credited to whoever edited the file first.

    For an amendment, `replaced` is the commit it replaced: only what the amendment
    added on top of that commit is newly committed, so only that is debited."""
    committed = _commit_keys(repo, sha)
    previous = _commit_keys(repo, replaced) if replaced else {}
    settled: list[str] = []
    for rel, keys in committed.items():
        if not has_state(repo, rel):
            continue
        keys = keys - previous.get(rel, Counter())
        with _FileState(repo, rel) as state:
            lines: dict[str, list[str]] = state.data.get("lines") or {}
            for key, n in keys.items():
                if key in lines:
                    lines[key] = _debit(repo, lines[key], n, me, now)
            state.data["lines"] = {k: v for k, v in lines.items() if v}
            state.save()
        observe(repo, rel, UNKNOWN)  # reconcile what is left against the new HEAD
        settled.append(rel)
    return settled


def _committed_sha(repo: Path) -> str:
    """The commit this post-commit hook belongs to: the recent commit whose tree is the
    index just committed. Reading HEAD alone can name another session's commit that
    landed a moment later."""
    head = head_sha(repo)
    if not head:
        return ""
    tree = _git(repo, "write-tree").stdout.strip()
    if not tree:
        return head
    expect = (os.environ.get("MASONS_MARK_EXPECT_HEAD") or "").strip()
    for row in _git(repo, "log", "-n", "6", "--format=%H %T %P", head).stdout.split("\n"):
        parts = row.split()
        if len(parts) < 2 or parts[1] != tree:
            continue
        # From the commit command the parent is known too, so a later commit with the
        # same tree (an empty commit on top) is never mistaken for this one.
        parent = parts[2] if len(parts) > 2 else "unborn"
        if not expect or parent == expect:
            return parts[0]
    return head


def record_commit(repo: Path, me: str, *, amend: bool = False) -> None:
    """post-commit: remember who made the commit, then settle the credits it consumed.
    An amendment is settled by post-rewrite (`settle_rewrite`), which knows what it replaced."""
    sha = _committed_sha(repo)
    if sha and me:
        (state_dir(repo) / "commits" / sha).write_text(me + "\n", encoding="utf-8")
        touch_live(repo, me)
    if sha and not amend:
        settle_commit(repo, me, sha)


def settle_rewrite(repo: Path, me: str, kind: str, pairs_text: str) -> None:
    """post-rewrite: for `git commit --amend`, settle only what the new commit adds."""
    if kind != "amend":
        return
    width = 64 if _git(repo, "rev-parse", "--show-object-format").stdout.strip() == "sha256" else 40
    for row in pairs_text.splitlines():
        parts = row.split()
        if len(parts) < 2:
            continue
        old, new = parts[0], parts[1]
        # Final review, finding 6: the new id becomes a file name under the state directory,
        # so it must be a full id of this repository's format naming a real commit first.
        if not all(len(oid) == width and _OBJECT_ID.fullmatch(oid) and
                   _git(repo, "cat-file", "-t", oid).stdout.strip() == "commit" for oid in (old, new)):
            print(f"masons-mark settle-rewrite: skipped {row.strip()[:120]!r}: not a commit pair",
                  file=sys.stderr)
            continue
        owner = me or commit_owner(repo, old)
        if owner:
            (state_dir(repo) / "commits" / new).write_text(owner + "\n", encoding="utf-8")
        settle_commit(repo, owner, new, replaced=old)


def _is_amend_flag(arg: str) -> bool:
    # git accepts any unambiguous prefix of a long option; "--am" is already unique.
    return len(arg) >= 4 and "--amend".startswith(arg)


# `git commit` options that take their value as the NEXT argument.
_VALUE_SHORT = set("mFCct")
_VALUE_LONG = ("--message", "--file", "--reuse-message", "--reedit-message", "--template",
               "--author", "--date", "--fixup", "--squash", "--cleanup", "--trailer",
               "--pathspec-from-file")
_GIT_GLOBAL_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
                     "--super-prefix", "--exec-path"}


def argv_is_amend(args: list[str]) -> bool:
    """Does this `git ... commit ...` argv amend? Option values are skipped, so a message
    that reads `--amend` is not an amendment, and scanning stops at `--`."""
    i = 1
    while i < len(args):  # git's global options, then the subcommand
        a = args[i]
        if a in _GIT_GLOBAL_VALUE:
            i += 2
            continue
        if a == "commit":
            break
        i += 1  # another global option, or an interpreter's script path before it
    if i >= len(args):
        return False
    i += 1
    while i < len(args):
        a = args[i]
        if a == "--":
            return False
        if a.startswith("--"):
            name, has_value = a.split("=", 1)[0], "=" in a
            if _is_amend_flag(name):
                return True
            if not has_value and len(name) >= 4 and any(o.startswith(name) for o in _VALUE_LONG):
                i += 2
                continue
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            for j, ch in enumerate(a[1:], start=1):
                if ch in _VALUE_SHORT:
                    if j == len(a) - 1:
                        i += 1  # the value is the next argument
                    break       # otherwise the rest of this argument is the value
            i += 1
            continue
        i += 1
    return False


def parent_is_amend(pid: int) -> bool:
    """Is the git process that ran this hook a `git commit --amend`?

    A hook cannot tell `--amend -m` from a plain commit through its own inputs, so
    read the parent process's argv: /proc on Linux, `ps` elsewhere. `ps` joins the
    arguments with spaces, so there a message containing spaces is split into words
    and the answer is a best effort."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        parts = raw.split(b"\0")
        if parts and parts[-1] == b"":
            parts.pop()  # the terminator; an empty argument such as `-m ''` is kept
        args = [a.decode("utf-8", "replace") for a in parts]
    except OSError:
        try:
            out = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True,
                                 text=True, timeout=10)
            args = out.stdout.split()
        except (OSError, subprocess.SubprocessError):
            return False
    return argv_is_amend(args)


def guard_amend(repo: Path, me: str, env: Mapping[str, str] | None = None) -> int:
    """pre-commit under --amend: only this session's own, unpushed HEAD may be rewritten.

    "Unpushed" is judged from local remote-tracking branches: a commit pushed without
    updating them (a push by URL) is not seen as published."""
    env = os.environ if env is None else env
    if is_off(env) or (env.get("MASONS_MARK_ALLOW_AMEND") or "") == "1":
        return 0
    head = head_sha(repo)
    if not head:
        return 0
    remotes = _git(repo, "branch", "-r", "--contains", head).stdout.strip()
    if remotes:
        print(f"masons-mark: amend refused. HEAD {head[:8]} is already on "
              f"{remotes.split()[0]}. Amending rewrites published history; make a follow-up "
              "commit instead.", file=sys.stderr)
        return EXIT_REFUSED
    if not me:
        return 0  # an unidentified caller: no ownership claim to check
    owner = commit_owner(repo, head)
    adopt = adopt_list(env)
    if owner == me or (owner and _adopted(owner, adopt)) or "any" in adopt:
        return 0
    subject = _git(repo, "log", "-1", "--format=%s", head).stdout.strip()
    who = session_label(owner) if owner else "no recorded session (made outside masons-mark)"
    print(f"masons-mark: amend refused. HEAD {head[:8]} \"{subject}\" was committed by {who}, "
          "not by this session. A concurrent commit may have landed on top of yours.\n"
          "  Make a follow-up commit instead. Taking over that session's unpushed commit on "
          f"purpose? Re-run with MASONS_MARK_ADOPT={owner[:8] if owner else 'any'}.",
          file=sys.stderr)
    return EXIT_REFUSED


# ── agent hook entry (Claude Code PreToolUse / PostToolUse payloads) ─────────


def _warn_shared(repo: Path, rel: str, me: str) -> str | None:
    v = evaluate(repo, rel, me)
    if not v.shared:
        return None
    claim_first = (f" But first: {v.unstarted} line(s) of yours came with an edit whose start was not reported, so they may be somebody else's. "
                   f"Compare them with what you changed, then run `{COMMAND} claim {as_arguments([rel])}`, which takes every "
                   "line of this file that has no certain author.") if v.unstarted else ""
    stamp = state_dir(repo) / "warned" / _digest(me, str(repo), rel, ",".join(sorted(v.foreign)), *(["claim"] if claim_first else []))
    if stamp.exists():
        return None
    stamp.touch()
    return (f"Shared file: {rel} also holds uncommitted work: {_describe_foreign(repo, v)}. "
            f"That is fine. Commit with `{COMMIT_HINT}` and only YOUR lines are committed; "
            "theirs stay in the working tree. Keep using the edit tools on this file (shell "
            "edits cannot be attributed), and re-read it before a large rewrite. If your change "
            "and theirs touch adjacent lines, the commit will refuse rather than guess." + claim_first)


def hook(payload: dict, env: Mapping[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    me = current_session(env, str(payload.get("session_id") or ""))
    if not me or is_off(env):
        return None
    event = payload.get("hook_event_name") or ""
    tool = payload.get("tool_name") or ""
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    cwd = str(payload.get("cwd") or os.getcwd())
    if tool in SHELL_TOOLS:
        repo = repo_of(Path(str(tool_input.get("workdir") or cwd)))
        if repo is None:
            return None
        touch_live(repo, me)
        if event != "PostToolUse":
            return None
        # A shell delta is recorded as UNKNOWN, never as this session's: two sessions'
        # shell calls overlap in time, and a delta seen after mine may be theirs.
        # Unknown is safe: it passes in an unshared file and needs a claim only in a
        # shared one.
        warnings = [w for rel in scan_after_shell(repo, UNKNOWN)
                    if (w := _warn_shared(repo, rel, me))]
        return "\n".join(warnings) or None
    targets = edited_paths(tool_input)
    if not targets:
        repo = repo_of(Path(cwd))
        if repo is not None:
            touch_live(repo, me)  # any other tool call still counts as being alive
        return None
    notes = [n for raw in targets if (n := _hook_one(raw, cwd, me, tool, event, str(payload.get("tool_use_id") or "")))]
    if event == "PostToolUse":
        repo = repo_of(Path(cwd))
        mismatch = _identity_mismatch(env, me, repo) if repo is not None else None
        if mismatch:
            notes.insert(0, mismatch)
    return "\n".join(notes) or None


def _identity_mismatch(env: Mapping[str, str], me: str, repo: Path) -> str | None:
    """The edit hook names this session `me` (from its payload), but the shell it runs
    commands in exports a different id, so `masons-mark commit` would not see these
    lines as its own (it refuses rather than mis-commit). Said once per pair."""
    if (env.get("MASONS_MARK_SESSION") or "").strip():
        return None
    exported = next(((env.get(n) or "").strip() for n in IDENTITY_VARS[1:]
                     if (env.get(n) or "").strip()), "")
    if not exported or exported == me:
        return None
    marker = state_dir(repo) / "warned" / _digest("identity", me, exported)
    if marker.exists():
        return None
    marker.touch()
    return (f"masons-mark: your edit hook identifies this session as {me[:12]}, but its shell "
            f"exports {exported[:12]} (an agent started from inside another agent?). Commits "
            "made from that shell will not count these edits as yours. Set "
            f"MASONS_MARK_SESSION={me} in this agent's environment.")


def edited_paths(tool_input: dict) -> list[str]:
    """The files an edit tool call names: `file_path` (Claude Code), or the file headers
    of an apply_patch patch (Codex sends the patch text in `command`)."""
    raw = tool_input.get("file_path") or tool_input.get("path")
    if isinstance(raw, str) and raw:
        return [raw]
    text = tool_input.get("command") or tool_input.get("patch") or tool_input.get("input")
    if isinstance(text, list):
        text = "\n".join(str(t) for t in text)
    if isinstance(text, str) and "*** Begin Patch" in text:
        seen: list[str] = []
        for m in PATCH_FILE_RE.finditer(text):
            path = m.group(1) or m.group(2)
            if path not in seen:
                seen.append(path)
        return seen
    return []


def _hook_one(raw: str, cwd: str, me: str, tool: str, event: str, call: str) -> str | None:
    full = Path(raw if os.path.isabs(raw) else os.path.join(cwd, raw))
    repo = repo_of(full)
    if repo is None:
        return None
    touch_live(repo, me)
    if tool not in EDIT_TOOLS or _kind(full) == "dir":
        return None  # a read is not an edit; never attribute on it
    try:
        rel = os.path.relpath(os.path.realpath(full), os.path.realpath(repo))
    except ValueError:
        return None
    if rel == ".." or rel.startswith(".." + os.sep) or rel == "." or rel == ".git" \
            or rel.startswith(".git" + os.sep):
        return None
    if event == "PreToolUse":
        # Whatever changed since the last observation is not ours; and this edit is open.
        observe(repo, rel, UNKNOWN, phase="pre", session=me, call=call)
        return None
    if event != "PostToolUse":
        return None
    observe(repo, rel, me, phase="post", session=me, call=call)
    return _warn_shared(repo, rel, me)


# ── read-only status ─────────────────────────────────────────────────────────


def _live_sessions(repo: Path) -> dict[str, float]:
    out: dict[str, float] = {}
    live = state_root(repo) / "live"
    for path in live.glob("*") if live.is_dir() else ():
        try:
            session = path.read_text(encoding="utf-8").strip()
            if session and session != UNKNOWN:
                out[session] = path.stat().st_mtime
        except OSError:
            continue
    return out


def open_files(repo: Path, dirty: Iterable[str]) -> dict[str, list[str]]:
    """session -> those of these files in which the ledger has lines of it."""
    found: dict[str, list[str]] = {}
    for rel in dirty:
        try:
            lines = json.loads(_record_path(repo, rel).read_text(encoding="utf-8")).get("lines") or {}
        except (OSError, ValueError, AttributeError):
            continue
        named: set[str] = set()
        for owner in {o for owners in lines.values() for o in owners}:
            named |= _participants(owner) if owner.startswith(CONTESTED) else (
                {owner} if _is_session(owner) else set())
        for owner in named:
            found.setdefault(owner, []).append(rel)
    return found


def status(repo: Path, me: str, now: float | None = None) -> str:
    """READ-ONLY answer to "is another session still working here?".

    Writes nothing (no observation, no heartbeat, no state directory), so asking cannot
    make anyone live. Line ownership is read for files that are dirty right now; a
    recorded owner whose line has since been committed or reverted can still appear until
    that file's next observation, so treat the file list as an upper bound."""
    now = now or time.time()
    ttl = live_ttl()
    seen = _live_sessions(repo)
    try:
        dirty = dirty_paths(repo, cap=None)[0]
    except GitError as exc:
        return f"Could not read the working tree ({exc}); nothing can be said about other sessions."
    held_files = open_files(repo, dirty)
    others = sorted((set(seen) | set(held_files)) - {me}, key=lambda s: -(seen.get(s) or 0.0))
    rows = []
    for session in others:
        last = seen.get(session)
        if last is None:
            when, state = "last tool call unknown", "unknown"
        else:
            mins = int((now - last) // 60)
            when = f"last tool call {_ago(now - last)}"
            state = ("working" if mins < 15 else
                     "idle" if now - last <= ttl else "quiet (lines adoptable)")
        if last is not None and now - last > ttl and session not in held_files:
            continue
        files = sorted(held_files.get(session, []))
        shown = ", ".join(files[:6]) + (f" (+{len(files) - 6} more)" if len(files) > 6 else "")
        rows.append(f"- {session_label(session)}: {state}, {when}; "
                    f"open lines in {len(files)} file(s){': ' + shown if files else ''}")
    if not rows:
        return "No other session is live or owns uncommitted lines in this working tree."
    hours = ttl / 3600
    return ("Other sessions in this working tree (working = tool call in the last 15 min; "
            f"live until {hours:g} h quiet):\n" + "\n".join(rows))
