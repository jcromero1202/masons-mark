"""Line-level edit ownership for several sessions sharing one git working tree.

The model, in four rules:

* An edit is observed as the change it made on disk: the HEAD-to-worktree diff of the
  file before and after the tool call. The tool's own description of the edit is never
  used, because edit tools repeat unchanged context and patches carry context lines, so
  payload text over-claims.
* A line belongs to the session whose tool call made it appear, for exactly as long as
  it stays uncommitted. It leaves the HEAD-to-worktree diff the moment a commit carries
  it, so ownership needs no expiry clock. The post-commit hook also retires the
  committed lines' credits (``settle_commit``): a record left holding them would hand
  them to the next identical line anyone writes.
* At commit time a file shared with another live session is split. Each session
  commits only its own lines (``masons_mark.commit``), and the pre-commit guard refuses
  a plain ``git commit`` that would carry another live session's lines.
* ``git commit --amend`` is refused when HEAD is not this session's own unpushed
  commit, because a concurrent commit can land on top of yours seconds before you amend.

Contract for a hot-path hook: standard library only, every entry point fails open on an
internal error, and only a positive foreign-ownership finding ever blocks (exit 1). No
file content is stored; line keys are truncated SHA-1 hashes.

State lives in ``<git common dir>/masons-mark/`` (mode 0700), or in
``$MASONS_MARK_STATE_DIR`` when set.
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

UNKNOWN = "?"
DEFAULT_LIVE_TTL_SECS = 6 * 3600
EXIT_REFUSED = 1  # the ONLY code a caller treats as a block; anything else is fail-open
DIRTY_SCAN_CAP = 300
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit"})
SHELL_TOOLS = frozenset({"Bash"})
COMMIT_HINT = "masons-mark commit -m <message> -- <paths>"


# ── configuration from the environment ───────────────────────────────────────


def current_session(env: Mapping[str, str] | None = None) -> str:
    """The calling session's id. Empty means unknown, and an unknown caller owns nothing."""
    env = os.environ if env is None else env
    for name in ("MASONS_MARK_SESSION", "CODEX_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        value = (env.get(name) or "").strip()
        if value:
            return value
    return ""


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
    return _csv(env, "MASONS_MARK_CLAIM")


def _adopted(session: str, adopt: list[str]) -> bool:
    return "any" in adopt or any(session.startswith(prefix) for prefix in adopt)


# ── git helpers ──────────────────────────────────────────────────────────────


def _git(repo: Path, *args: str, env: Mapping[str, str] | None = None,
         check: bool = False, binary: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=not binary, env=dict(env) if env is not None else None,
                          check=check, timeout=30)


def repo_of(path: Path) -> Path | None:
    probe = path if path.is_dir() else path.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    out = _git(probe, "rev-parse", "--show-toplevel")
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


@functools.lru_cache(maxsize=64)
def _common_dir(repo: str) -> Path:
    out = _git(Path(repo), "rev-parse", "--git-common-dir")
    raw = out.stdout.strip()
    if out.returncode != 0 or not raw:
        raise RuntimeError(f"not a git repository: {repo}")
    path = Path(raw)
    return (path if path.is_absolute() else Path(repo) / path).resolve()


def git_common_dir(repo: Path) -> Path:
    return _common_dir(str(repo))


def _in_head(repo: Path, rel: str, rev: str = "HEAD") -> bool:
    return _git(repo, "cat-file", "-e", f"{rev}:{rel}").returncode == 0


# ── storage ──────────────────────────────────────────────────────────────────


def state_dir(repo: Path) -> Path:
    """Where this repository's ownership records live. Created on first use, mode 0700."""
    override = os.environ.get("MASONS_MARK_STATE_DIR")
    root = Path(override) if override else git_common_dir(repo) / "masons-mark"
    for sub in ("files", "live", "commits", "warned"):
        (root / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def _digest(*parts: str) -> str:
    return hashlib.sha1("\0".join(parts).encode("utf-8", "surrogateescape")).hexdigest()


def line_key(sign: str, text: str) -> str:
    return sign + hashlib.sha1(text.encode("utf-8", "surrogateescape")).hexdigest()[:20]


def _record_path(repo: Path, rel: str) -> Path:
    return state_dir(repo) / "files" / (_digest(str(repo), rel) + ".json")


def touch_live(repo: Path, session: str) -> None:
    if not session or session == UNKNOWN:
        return
    (state_dir(repo) / "live" / _digest(session)).write_text(session + "\n", encoding="utf-8")


def last_seen(repo: Path, session: str) -> float | None:
    try:
        return (state_dir(repo) / "live" / _digest(session)).stat().st_mtime
    except OSError:
        return None


def is_live(repo: Path, session: str, now: float | None = None) -> bool:
    seen = last_seen(repo, session)
    return seen is not None and ((now or time.time()) - seen) <= live_ttl()


@functools.lru_cache(maxsize=256)
def session_label(session: str) -> str:
    """Human label for a session id. Display only; a cheap fixed-depth lookup."""
    if not session or session == UNKNOWN:
        return "an unknown origin"
    short = session if len(session) <= 24 else session[:8]
    if (os.environ.get("MASONS_MARK_LABELS") or "").strip() == "0":
        return f"session {short}"
    home = Path.home()
    try:
        if any((home / ".claude" / "projects").glob(f"*/{session}.jsonl")):
            return f"Claude Code session {short}"
        codex = home / ".codex" / "sessions"
        if codex.is_dir() and next(codex.glob(f"*/*/*/rollout-*{session}*.jsonl"), None):
            return f"Codex session {short}"
    except OSError:
        pass
    return f"session {short}"


def _age(repo: Path, session: str) -> str:
    seen = last_seen(repo, session)
    if seen is None:
        return "last activity unknown"
    mins = int((time.time() - seen) // 60)
    return f"active {mins} min ago" if mins < 120 else f"active {mins // 60} h ago"


# ── diffs ────────────────────────────────────────────────────────────────────


@dataclass
class Hunk:
    old_start: int
    old_len: int
    minus: list[str] = field(default_factory=list)
    plus: list[str] = field(default_factory=list)


def _parse_hunks(diff_text: str) -> tuple[list[Hunk], bool]:
    hunks: list[Hunk] = []
    binary = False
    for raw in diff_text.split("\n"):
        if raw.startswith("Binary files ") or raw.startswith("GIT binary patch"):
            binary = True
        m = HUNK_RE.match(raw)
        if m:
            hunks.append(Hunk(int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)))
            continue
        if not hunks or raw.startswith("\\"):
            continue
        if raw.startswith("-") and not raw.startswith("--- "):
            hunks[-1].minus.append(raw[1:])
        elif raw.startswith("+") and not raw.startswith("+++ "):
            hunks[-1].plus.append(raw[1:])
    return hunks, binary


def worktree_hunks(repo: Path, rel: str) -> tuple[list[Hunk], bool]:
    """HEAD-to-worktree hunks for one path; an untracked file is one all-plus hunk."""
    full = repo / rel
    if not _in_head(repo, rel):
        if not full.is_file():
            return [], False
        data = full.read_bytes()
        if b"\0" in data[:8192]:
            return [], True
        lines = data.decode("utf-8", "surrogateescape").split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        return [Hunk(0, 0, [], lines)], False
    out = _git(repo, "diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames", "HEAD", "--", rel)
    return _parse_hunks(out.stdout)


def staged_hunks(repo: Path, rel: str, env: Mapping[str, str] | None = None) -> tuple[list[Hunk], bool]:
    out = _git(repo, "diff", "--cached", "-U0", "--no-color", "--no-ext-diff", "--no-renames",
               "HEAD", "--", rel, env=env)
    return _parse_hunks(out.stdout)


def _keys(hunks: Iterable[Hunk]) -> Counter:
    counts: Counter = Counter()
    for h in hunks:
        for line in h.minus:
            counts[line_key("-", line)] += 1
        for line in h.plus:
            counts[line_key("+", line)] += 1
    return counts


def _binary_key(repo: Path, rel: str) -> str:
    try:
        return "~" + hashlib.sha1((repo / rel).read_bytes()).hexdigest()[:20]
    except OSError:
        return "~deleted"


# ── observation ──────────────────────────────────────────────────────────────


class _FileState:
    """Per-path ownership record: key -> owners, one entry per occurrence, oldest first."""

    def __init__(self, repo: Path, rel: str) -> None:
        self.path = _record_path(repo, rel)
        self.repo, self.rel = repo, rel
        self._fh = None
        self.data: dict = {"path_hash": _digest(rel), "lines": {}, "stat": None}

    def __enter__(self) -> _FileState:
        self._fh = open(self.path, "a+", encoding="utf-8")
        fcntl.flock(self._fh, fcntl.LOCK_EX)
        self._fh.seek(0)
        raw = self._fh.read()
        if raw.strip():
            try:
                self.data = json.loads(raw)
            except ValueError:
                pass
        return self

    def save(self) -> None:
        assert self._fh is not None
        self._fh.seek(0)
        self._fh.truncate()
        json.dump(self.data, self._fh, separators=(",", ":"))
        self._fh.flush()

    def __exit__(self, *exc: object) -> None:
        if self._fh is not None:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()


def _stat_sig(full: Path) -> list[int] | None:
    try:
        st = full.stat()
        return [st.st_mtime_ns, st.st_size]
    except OSError:
        return None


def observe(repo: Path, rel: str, owner: str) -> dict[str, list[str]]:
    """Reconcile the recorded owners with the file's current diff; new lines go to `owner`."""
    hunks, binary = worktree_hunks(repo, rel)
    current = Counter({_binary_key(repo, rel): 1}) if binary else _keys(hunks)
    with _FileState(repo, rel) as state:
        lines: dict[str, list[str]] = state.data.get("lines") or {}
        merged: dict[str, list[str]] = {}
        for key, count in current.items():
            owners = list(lines.get(key, []))[:count]
            owners.extend([owner] * (count - len(owners)))
            merged[key] = owners
        state.data["lines"] = merged
        state.data["stat"] = _stat_sig(repo / rel)
        state.data["updated"] = time.time()
        state.save()
    if owner != UNKNOWN:
        touch_live(repo, owner)
    return merged


def claim(repo: Path, rel: str, me: str) -> int:
    """Hand every unattributed pending line of `rel` to `me`. Returns how many moved."""
    observe(repo, rel, UNKNOWN)
    moved = 0
    with _FileState(repo, rel) as state:
        lines: dict[str, list[str]] = state.data.get("lines") or {}
        for owners in lines.values():
            for i, owner in enumerate(owners):
                if owner == UNKNOWN:
                    owners[i] = me
                    moved += 1
        state.data["lines"] = lines
        state.save()
    touch_live(repo, me)
    return moved


def recorded_stat(repo: Path, rel: str) -> list[int] | None:
    try:
        return json.loads(_record_path(repo, rel).read_text(encoding="utf-8")).get("stat")
    except (OSError, ValueError):
        return None


def has_state(repo: Path, rel: str) -> bool:
    return _record_path(repo, rel).exists()


def dirty_paths(repo: Path) -> list[str]:
    out = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if out.returncode != 0:
        return []
    entries = out.stdout.split("\0")
    paths: list[str] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status, rel = entry[:2], entry[3:]
        if "R" in status or "C" in status:
            i += 1  # the rename source follows as its own NUL field
        if rel.endswith("/"):
            continue
        paths.append(rel)
    return paths[:DIRTY_SCAN_CAP]


def scan_after_shell(repo: Path, owner: str) -> list[str]:
    """After a shell call: attribute every dirty file whose bytes moved since last seen."""
    changed = []
    for rel in dirty_paths(repo):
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

    @property
    def shared(self) -> bool:
        return bool(self.foreign)


def evaluate(repo: Path, rel: str, me: str, *, claims: Iterable[str] = (),
             env: Mapping[str, str] | None = None, now: float | None = None) -> Verdict:
    env = os.environ if env is None else env
    adopt = adopt_list(env)
    lines = observe(repo, rel, UNKNOWN)  # refresh: anything unrecorded becomes unknown
    owners_all = {o for owners in lines.values() for o in owners}
    live_foreign = {o for o in owners_all
                    if o not in (me, UNKNOWN) and not _adopted(o, adopt) and is_live(repo, o, now)}
    claimed = rel in set(claims) or "any" in adopt
    allowed: Counter = Counter()
    foreign: Counter = Counter()
    auto: Counter = Counter()
    unknown = 0
    ambiguous = 0
    for key, owners in lines.items():
        mine_here = 0
        for owner in owners:
            if owner == me or (owner != UNKNOWN and _adopted(owner, adopt)):
                allowed[key] += 1
                mine_here += 1
            elif owner == UNKNOWN:
                if not live_foreign or claimed:
                    allowed[key] += 1
                else:
                    unknown += 1
            elif owner in live_foreign:
                foreign[owner] += 1
            else:  # a session that has gone quiet: adopted, and said so
                allowed[key] += 1
                auto[owner] += 1
        if mine_here and any(o in live_foreign for o in owners):
            ambiguous += mine_here
    return Verdict(rel, allowed, dict(foreign), unknown, dict(auto), ambiguous)


def _describe_foreign(repo: Path, v: Verdict) -> str:
    return "; ".join(f"{n} line(s) from {session_label(s)} ({_age(repo, s)})"
                     for s, n in v.foreign.items())


# ── split staging (the commit lane) ──────────────────────────────────────────


def own_content(repo: Path, rel: str, allowed: Counter) -> bytes:
    """HEAD's text with only the allowed diff lines applied (first occurrences win)."""
    head = _git(repo, "show", f"HEAD:{rel}", binary=True).stdout.decode("utf-8", "surrogateescape")
    head_lines = head.split("\n")
    trailing_newline = head.endswith("\n")
    if trailing_newline:
        head_lines.pop()
    hunks, _ = worktree_hunks(repo, rel)
    budget = Counter(allowed)
    out: list[str] = []
    cursor = 0  # index into head_lines
    for h in hunks:
        start = h.old_start - 1 if h.old_len > 0 else h.old_start
        out.extend(head_lines[cursor:start])
        for idx, line in enumerate(h.minus):
            key = line_key("-", line)
            if budget[key] > 0:
                budget[key] -= 1  # deletion is ours: drop the HEAD line
            else:
                out.append(head_lines[start + idx])
        for line in h.plus:
            key = line_key("+", line)
            if budget[key] > 0:
                budget[key] -= 1
                out.append(line)
        cursor = start + h.old_len
    out.extend(head_lines[cursor:])
    text = "\n".join(out)
    worktree_text = (repo / rel).read_bytes().decode("utf-8", "surrogateescape")
    if out and (trailing_newline or worktree_text.endswith("\n")):
        text += "\n"
    return text.encode("utf-8", "surrogateescape")


@dataclass
class StageResult:
    code: int                                  # 0 staged, 3 git add failed, 5 unsplittable
    split: list[str] = field(default_factory=list)
    ambiguous: dict[str, int] = field(default_factory=dict)


def stage(repo: Path, index_file: str, me: str, paths: list[str], claims: list[str],
          env: Mapping[str, str] | None = None) -> StageResult:
    """Stage `paths` into a PRIVATE index, splitting files shared with live sessions."""
    env = dict(os.environ if env is None else env)
    genv = {**env, "GIT_INDEX_FILE": index_file}
    expanded = _git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                    "--", *paths, env=genv)
    candidates = [p for p in expanded.stdout.split("\0") if p] if expanded.returncode == 0 else []
    refusals: list[str] = []
    notes: list[str] = []
    split: list[str] = []
    for rel in sorted(set(candidates)):
        if not has_state(repo, rel):
            continue
        v = evaluate(repo, rel, me, claims=claims, env=env)
        if v.auto_adopted:
            notes.append(f"{rel}: adopting lines from a quiet session: " + ", ".join(
                f"{n} from {session_label(s)} ({_age(repo, s)})" for s, n in v.auto_adopted.items()))
        if not v.shared:
            continue
        _hunks, binary = worktree_hunks(repo, rel)
        if binary or not _in_head(repo, rel) or not (repo / rel).exists():
            refusals.append(f"  {rel}: shared with {_describe_foreign(repo, v)}, and a binary, new "
                            "or deleted file cannot be split line by line.")
            continue
        if v.unknown:
            refusals.append(f"  {rel}: shared with {_describe_foreign(repo, v)}; {v.unknown} "
                            "line(s) have no recorded author (a shell edit or another process). "
                            f"If they are yours, run `masons-mark claim {rel}` or re-run with "
                            f"--claim {rel}.")
            continue
        split.append(rel)
    for note in notes:
        print("masons-mark: " + note, file=sys.stderr)
    if refusals:
        print("masons-mark: REFUSED. These files hold another live session's uncommitted "
              "lines and cannot be split safely:", file=sys.stderr)
        print("\n".join(refusals), file=sys.stderr)
        print("  Taking over that session's work on purpose? Re-run with "
              "MASONS_MARK_ADOPT=<id-prefix>.", file=sys.stderr)
        return StageResult(5)
    added = _git(repo, "add", "-A", "--", *paths, env=genv)
    if added.returncode != 0:
        sys.stderr.write(added.stderr)
        return StageResult(3)
    result = StageResult(0, split=split)
    for rel in split:
        v = evaluate(repo, rel, me, claims=claims, env=env)
        blob_text = own_content(repo, rel, v.allowed)
        blob = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin",
                               f"--path={rel}"], input=blob_text, capture_output=True,
                              timeout=30, check=True).stdout.decode().strip()
        mode = (_git(repo, "ls-tree", "HEAD", "--", rel).stdout.split() or ["100644"])[0]
        _git(repo, "update-index", "--cacheinfo", f"{mode},{blob},{rel}", env=genv, check=True)
        print(f"masons-mark: {rel}: split. Committing your lines only; leaving "
              f"{_describe_foreign(repo, v)} in the working tree.", file=sys.stderr)
        if v.ambiguous:
            result.ambiguous[rel] = v.ambiguous
    return result


def resync_shared_index(repo: Path, old_head: str, env: Mapping[str, str] | None = None) -> int:
    """After a private-index commit, move the SHARED index to the new HEAD for the
    committed paths, but only entries nobody staged (still at the old HEAD's blob).

    Skipping this leaves the shared index holding the old blobs, which is a staged
    revert that the next plain `git commit` from any session would ship."""
    env = {k: v for k, v in (os.environ if env is None else env).items() if k != "GIT_INDEX_FILE"}
    changed = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames",
                   old_head, "HEAD", env=env).stdout.split("\0")
    paths = [p for p in changed if p]
    if not paths:
        return 0

    def tree(rev: str) -> dict[str, str]:
        out = _git(repo, "ls-tree", "-r", "-z", rev, "--", *paths, env=env).stdout
        got = {}
        for rec in out.split("\0"):
            if "\t" in rec:
                meta, path = rec.split("\t", 1)
                mode, _kind, sha = meta.split()
                got[path] = f"{mode} {sha}"
        return got

    index = {}
    for rec in _git(repo, "ls-files", "-s", "-z", "--", *paths, env=env).stdout.split("\0"):
        if "\t" in rec:
            meta, path = rec.split("\t", 1)
            mode, sha, _stage = meta.split()
            index[path] = f"{mode} {sha}"
    old, new = tree(old_head), tree("HEAD")
    lines = []
    for p in paths:
        if index.get(p) == new.get(p) or index.get(p) != old.get(p):
            continue  # already current, or someone staged something of their own
        if p in new:
            mode, sha = new[p].split()
            lines.append(f"{mode} {sha}\t{p}")
        else:
            lines.append(f"0 {'0' * 40}\t{p}")
    if not lines:
        return 0
    done = None
    for attempt in range(8):
        done = subprocess.run(["git", "-C", str(repo), "update-index", "--index-info"],
                              input="\n".join(lines) + "\n", capture_output=True, text=True,
                              env=env, timeout=30)
        if done.returncode == 0:
            return 0
        time.sleep(0.25 * (attempt + 1))
    if done is not None:
        sys.stderr.write(done.stderr)
    return 1


# ── git-native guards ────────────────────────────────────────────────────────


def guard_staged(repo: Path, me: str, env: Mapping[str, str] | None = None) -> int:
    """pre-commit: refuse a commit whose index carries another LIVE session's lines."""
    env = dict(os.environ if env is None else env)
    if not me or is_off(env):
        # An unidentified committer (a person at a terminal, a script, a scheduled job)
        # owns nothing, so EVERY line would read as foreign. Fail open, as guard_amend
        # does: only a positive finding about a known caller may block.
        return 0
    names = _git(repo, "diff", "--cached", "--name-only", "-z", "--no-renames", env=env)
    problems: list[str] = []
    for rel in [p for p in names.stdout.split("\0") if p]:
        if not has_state(repo, rel):
            continue
        v = evaluate(repo, rel, me, claims=claims_from_env(env), env=env)
        if not v.shared:
            continue
        hunks, binary = staged_hunks(repo, rel, env=env)
        staged = Counter({"~bin": 1}) if binary else _keys(hunks)
        over = sum(max(0, n - v.allowed.get(k, 0)) for k, n in staged.items())
        if over:
            problems.append(f"  {rel}: {over} staged line(s) are not yours: "
                            f"{_describe_foreign(repo, v)}"
                            + (f"; {v.unknown} line(s) of unknown origin" if v.unknown else ""))
    if not problems:
        return 0
    mode = (env.get("MASONS_MARK_ENFORCE") or "1").strip()
    print("masons-mark: this commit would ship another live session's uncommitted lines:",
          file=sys.stderr)
    print("\n".join(problems), file=sys.stderr)
    print(f"  Commit with `{COMMIT_HINT}`, which stages only your own lines.\n"
          "  Taking over that session's work on purpose: MASONS_MARK_ADOPT=<id-prefix> (or any).\n"
          "  Your own shell edits: `masons-mark claim <path>`, or MASONS_MARK_CLAIM=<path>[,<path>].",
          file=sys.stderr)
    if mode == "0":
        print("  (MASONS_MARK_ENFORCE=0: reporting only, commit allowed.)", file=sys.stderr)
        return 0
    return EXIT_REFUSED


def commit_owner(repo: Path, sha: str) -> str:
    try:
        return (state_dir(repo) / "commits" / sha).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _debit(repo: Path, owners: list[str], n: int, me: str, now: float | None = None) -> list[str]:
    """Remove `n` credits a commit consumed: the committer's first, then unknown, then quiet
    sessions, and a live peer's last (only a commit that adopted its lines takes them)."""
    def rank(owner: str) -> int:
        if me and owner == me:
            return 0
        if owner == UNKNOWN:
            return 1
        return 2 if not is_live(repo, owner, now) else 3
    order = sorted(range(len(owners)), key=lambda i: (rank(owners[i]), i))
    drop = set(order[:n])
    return [o for i, o in enumerate(owners) if i not in drop]


def settle_commit(repo: Path, me: str, sha: str = "HEAD", now: float | None = None) -> list[str]:
    """Retire the ownership a commit consumed, so committed lines stop carrying credits.

    Without this a file's record kept the credits of lines already committed until the
    file was next observed, and `observe` then kept the OLDEST owners when the count
    shrank. A later session's identical lines (a blank line, a closing brace) were then
    credited to whoever edited the file first, and if that session was still live the
    commit lane withheld them as foreign, stranding them in the working tree.
    """
    parents = _git(repo, "rev-list", "--parents", "-n", "1", sha).stdout.split()
    if len(parents) < 2:
        return []  # root commit: nothing was recorded against a prior HEAD
    parent = parents[1]
    names = _git(repo, "diff", "--name-only", "--no-renames", parent, sha).stdout.split("\n")
    settled: list[str] = []
    for rel in (p for p in names if p):
        if not has_state(repo, rel):
            continue
        out = _git(repo, "diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames",
                   parent, sha, "--", rel)
        hunks, binary = _parse_hunks(out.stdout)
        committed = Counter({_binary_key(repo, rel): 1}) if binary else _keys(hunks)
        with _FileState(repo, rel) as state:
            lines: dict[str, list[str]] = state.data.get("lines") or {}
            for key, n in committed.items():
                if key in lines:
                    lines[key] = _debit(repo, lines[key], n, me, now)
            state.data["lines"] = {k: v for k, v in lines.items() if v}
            state.save()
        observe(repo, rel, UNKNOWN)  # reconcile what is left against the new HEAD
        settled.append(rel)
    return settled


def record_commit(repo: Path, me: str) -> None:
    """post-commit: remember who made HEAD, then settle the credits it consumed."""
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    if sha and me:
        (state_dir(repo) / "commits" / sha).write_text(me + "\n", encoding="utf-8")
        touch_live(repo, me)
    if sha:
        settle_commit(repo, me, sha)


def _is_amend_flag(arg: str) -> bool:
    # git accepts any unambiguous prefix of a long option; "--am" is already unique.
    return len(arg) >= 4 and "--amend".startswith(arg)


def parent_is_amend(pid: int) -> bool:
    """Is the git process that ran this hook a `git commit --amend`?

    A hook cannot tell `--amend -m` from a plain commit through its own inputs, so
    read the parent process's argv: /proc on Linux, `ps` elsewhere."""
    args: list[str] = []
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        args = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
    except OSError:
        try:
            out = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True,
                                 text=True, timeout=10)
            args = out.stdout.split()
        except (OSError, subprocess.SubprocessError):
            return False
    for arg in args:
        if arg == "--":
            break
        if _is_amend_flag(arg):
            return True
    return False


def guard_amend(repo: Path, me: str, env: Mapping[str, str] | None = None) -> int:
    """pre-commit under --amend: only this session's own, unpushed HEAD may be rewritten."""
    env = os.environ if env is None else env
    if is_off(env) or (env.get("MASONS_MARK_ALLOW_AMEND") or "") == "1":
        return 0
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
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
    stamp = state_dir(repo) / "warned" / _digest(me, str(repo), rel, ",".join(sorted(v.foreign)))
    if stamp.exists():
        return None
    stamp.touch()
    return (f"Shared file: {rel} also holds uncommitted work: {_describe_foreign(repo, v)}. "
            f"That is fine. Commit with `{COMMIT_HINT}` and only YOUR lines are committed; "
            "theirs stay in the working tree. Keep using the edit tools on this file (shell "
            "edits cannot be attributed), and re-read it before a large rewrite.")


def hook(payload: dict, env: Mapping[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    me = str(payload.get("session_id") or "").strip() or current_session(env)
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
    raw = tool_input.get("file_path") or tool_input.get("path")
    if not isinstance(raw, str) or not raw:
        repo = repo_of(Path(cwd))
        if repo is not None:
            touch_live(repo, me)  # any other tool call still counts as being alive
        return None
    full = Path(raw if os.path.isabs(raw) else os.path.join(cwd, raw))
    repo = repo_of(full)
    if repo is None:
        return None
    touch_live(repo, me)
    if tool not in EDIT_TOOLS:
        return None  # a read is not an edit; never attribute on it
    try:
        rel = str(full.resolve().relative_to(repo.resolve()))
    except ValueError:
        return None
    if rel == ".git" or rel.startswith(".git/"):
        return None
    if event == "PreToolUse":
        observe(repo, rel, UNKNOWN)  # whatever changed since the last observation is not ours
        return None
    if event != "PostToolUse":
        return None
    observe(repo, rel, me)
    return _warn_shared(repo, rel, me)


# ── read-only status ─────────────────────────────────────────────────────────


def _live_sessions(repo: Path) -> dict[str, float]:
    out: dict[str, float] = {}
    live = state_dir(repo) / "live"
    for path in live.glob("*") if live.is_dir() else ():
        try:
            session = path.read_text(encoding="utf-8").strip()
            if session and session != UNKNOWN:
                out[session] = path.stat().st_mtime
        except OSError:
            continue
    return out


def status(repo: Path, me: str, now: float | None = None) -> str:
    """READ-ONLY answer to "is another session still working here?".

    Writes nothing (no observation, no heartbeat), so asking cannot make anyone live.
    Line ownership is read for files that are dirty right now; a recorded owner whose
    line has since been committed or reverted can still appear until that file's next
    observation, so treat the file list as an upper bound.
    """
    now = now or time.time()
    ttl = live_ttl()
    seen = _live_sessions(repo)
    open_files: dict[str, list[str]] = {}
    for rel in dirty_paths(repo):
        try:
            lines = json.loads(_record_path(repo, rel).read_text(encoding="utf-8")).get("lines") or {}
        except (OSError, ValueError):
            continue
        for owner in {o for owners in lines.values() for o in owners}:
            if owner and owner != UNKNOWN:
                open_files.setdefault(owner, []).append(rel)
    others = sorted((set(seen) | set(open_files)) - {me}, key=lambda s: -(seen.get(s) or 0.0))
    rows = []
    for session in others:
        last = seen.get(session)
        if last is None:
            when, state = "last tool call unknown", "unknown"
        else:
            mins = int((now - last) // 60)
            when = f"last tool call {mins} min ago"
            state = ("working" if mins < 15 else
                     "idle" if now - last <= ttl else "quiet (lines adoptable)")
        if last is not None and now - last > ttl and session not in open_files:
            continue
        files = sorted(open_files.get(session, []))
        shown = ", ".join(files[:6]) + (f" (+{len(files) - 6} more)" if len(files) > 6 else "")
        rows.append(f"- {session_label(session)}: {state}, {when}; "
                    f"open lines in {len(files)} file(s){': ' + shown if files else ''}")
    if not rows:
        return "No other session is live or owns uncommitted lines in this working tree."
    hours = ttl / 3600
    return ("Other sessions in this working tree (working = tool call in the last 15 min; "
            f"live until {hours:g} h quiet):\n" + "\n".join(rows))
