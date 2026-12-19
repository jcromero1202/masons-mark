"""The commit lane: stage named paths into a private index and commit only your lines.

Several sessions share one index and one HEAD. A plain `git add` + `git commit` commits
the whole shared index, so another session's staged file rides along under your
message, and a file you share with another session goes in whole. This lane:

1. takes one lock per repository, so two lane commits never interleave;
2. builds a PRIVATE index from HEAD holding only the paths you name;
3. for a file that another LIVE session also has uncommitted lines in, stages only
   your lines (the ledger's split) and leaves theirs in the working tree;
4. commits with that index as its own git invocation, so every git hook runs and its
   output reaches you verbatim;
5. moves the shared index to the new HEAD for exactly the committed paths nobody else
   had staged (skipping this would leave a staged revert behind).

Exit codes, distinct so a caller can tell why:

    0  committed
    2  usage error (nothing staged or committed)
    3  nothing could be staged from the given paths, or `git add` failed
    4  `git commit` failed or a hook blocked it, or the lock was held too long
    5  a named file holds another live session's lines and cannot be split safely
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import ledger as L

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_STAGE_FAILED = 3
EXIT_COMMIT_FAILED = 4
EXIT_UNSPLITTABLE = 5
EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
LOCK_WAIT_SECS = 120
WHOLE_TREE = {".", "./", ":/", "-A", "-a", "--all"}

USAGE = """\
usage: masons-mark commit (-m <message> | -F <message-file>) [--claim <path>]... \
[--repo <dir>] -- <path>...

Stage exactly the named paths into a private index and commit them. In a file that
another live session also has uncommitted lines in, only your lines are committed.
"""


class UsageError(Exception):
    pass


@dataclass
class Options:
    message: str = ""
    message_file: str = ""
    repo: str = ""
    claims: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)


def _say(text: str) -> None:
    print(f"masons-mark: {text}", file=sys.stderr)


def parse_args(argv: list[str]) -> Options:
    opts = Options()
    rest = list(argv)

    def value(flag: str) -> str:
        if not rest:
            raise UsageError(f"{flag} needs a value")
        return rest.pop(0)

    while rest:
        tok = rest.pop(0)
        if tok in ("-F", "--message-file"):
            opts.message_file = value(tok)
        elif tok.startswith("--message-file="):
            opts.message_file = tok.split("=", 1)[1]
        elif tok in ("-m", "--message"):
            opts.message = value(tok)
        elif tok.startswith("--message="):
            opts.message = tok.split("=", 1)[1]
        elif tok == "--repo":
            opts.repo = value(tok)
        elif tok == "--claim":
            opts.claims.append(value(tok))
        elif tok == "--push":
            raise UsageError(
                "--push is refused. Publishing is a separate decision from committing, and a\n"
                "  push started inside this command would be invisible to any tooling that\n"
                "  watches for `git push`. Commit here, then run `git push` yourself.")
        elif tok == "--amend":
            raise UsageError(
                "--amend is refused. In a shared working tree another session's commit can\n"
                "  land on top of yours seconds before you amend. Make a follow-up commit, or\n"
                "  run `git commit --amend` as its own deliberate step (the pre-commit guard\n"
                "  still checks that HEAD is yours).")
        elif tok in ("-a", "-A", "--all"):
            raise UsageError(
                f"{tok} is refused. This working tree is SHARED, and staging everything sweeps\n"
                "  other sessions' work into your commit. Name the paths after `--`.")
        elif tok in ("-h", "--help"):
            print(USAGE, end="")
            raise SystemExit(EXIT_OK)
        elif tok == "--":
            opts.paths = rest
            break
        elif tok.startswith("-"):
            raise UsageError(f"unknown option: {tok}")
        else:
            raise UsageError(f"unexpected argument '{tok}'. Put paths after `--`.")
    if not opts.paths:
        raise UsageError("no paths given. Pass them after `--`; this command never falls back\n"
                         "  to staging everything.")
    for p in opts.paths:
        if p in WHOLE_TREE or p.startswith(":/"):
            raise UsageError(f"path '{p}' would stage the whole tree in a shared working tree.\n"
                             "  Name the files or directories you changed.")
    if not opts.message and not opts.message_file:
        raise UsageError("need --message-file <path> or --message <text>")
    if opts.message and opts.message_file:
        raise UsageError("pass --message-file OR --message, not both")
    if opts.message_file:
        mf = Path(opts.message_file)
        if not mf.is_file():
            raise UsageError(f"message file not found: {opts.message_file}")
        if mf.stat().st_size == 0:
            raise UsageError(f"message file is empty: {opts.message_file}")
    return opts


def _git(repo: Path, *args: str, env: dict | None = None, input_text: str | None = None,
         capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=capture, text=True,
                          env=env, input=input_text, timeout=600)


def _lock(repo: Path):
    path = L.git_common_dir(repo) / "masons-mark-commit.lock"
    fh = open(path, "a+")
    deadline = time.monotonic() + LOCK_WAIT_SECS
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except BlockingIOError:
            if time.monotonic() > deadline:
                fh.close()
                return None
            time.sleep(0.2)


def _keep_paths(repo: Path, paths: list[str]) -> list[str]:
    """Skip an ignored, untracked path with a note, so the rest of the commit goes ahead.

    `git add` on an explicitly named ignored path exits non-zero, which would abort a
    commit that also names real work. A tracked path is never skipped, so the deletion
    of a now-ignored file still commits."""
    kept = []
    for p in paths:
        ignored = _git(repo, "check-ignore", "-q", "--", p).returncode == 0
        tracked = _git(repo, "ls-files", "--error-unmatch", "--", p).returncode == 0
        if ignored and not tracked:
            _say(f"skipping '{p}': it is gitignored and untracked (not committed).")
        else:
            kept.append(p)
    return kept


def _copy_shared_staging(repo: Path, paths: list[str], genv: dict) -> list[str]:
    """Carry over what the caller already staged in the SHARED index for named paths.

    A deletion (`git rm`), an untracking (`git rm --cached`) or a partial `git add -p`
    can only be expressed through the index, so a named path keeps exactly that staged
    state. An intent-to-add entry (`git add -N`) records the EMPTY blob, which nobody
    chose; copying it would commit a 0-byte file, so it is skipped when the working
    file has content. Returns the paths whose shared staging was copied."""
    copied = []
    names = _git(repo, "diff", "--cached", "--name-only", "-z", "--", *paths).stdout
    for f in [n for n in names.split("\0") if n]:
        entry = _git(repo, "ls-files", "-s", "--", f).stdout.strip()
        if entry:
            meta = entry.split("\t", 1)[0].split()
            mode, sha = meta[0], meta[1]
            full = repo / f
            if sha == EMPTY_BLOB and full.is_file() and full.stat().st_size > 0:
                continue
            _git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{sha},{f}", env=genv)
        else:
            _git(repo, "rm", "-q", "--cached", "--ignore-unmatch", "--", f, env=genv)
        copied.append(f)
    return copied


def _worktree_differs_from_head(repo: Path, rel: str) -> bool:
    return _git(repo, "diff", "--quiet", "HEAD", "--", rel).returncode == 1


def run(argv: list[str]) -> int:
    try:
        opts = parse_args(argv)
    except UsageError as exc:
        _say(str(exc))
        return EXIT_USAGE
    start = Path(opts.repo) if opts.repo else Path.cwd()
    top = _git(start, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip():
        _say("not inside a git repository")
        return EXIT_USAGE
    repo = Path(top.stdout.strip())
    paths = _keep_paths(repo, opts.paths)
    if not paths:
        _say("every path given is gitignored; nothing to commit.")
        return EXIT_USAGE

    me = "" if L.is_off() else L.current_session()
    git_dir = Path(_git(repo, "rev-parse", "--absolute-git-dir").stdout.strip())
    lock = _lock(repo)
    if lock is None:
        _say(f"another session held the commit lock for {LOCK_WAIT_SECS} s. Nothing was "
             "committed; retry.")
        return EXIT_COMMIT_FAILED
    fd, priv_index = tempfile.mkstemp(prefix="masons-mark-index.", dir=str(git_dir))
    os.close(fd)
    os.unlink(priv_index)  # git wants to create the index file itself
    try:
        return _commit_locked(repo, opts, paths, me, priv_index)
    finally:
        for leftover in (priv_index, priv_index + ".lock"):
            try:
                os.unlink(leftover)
            except OSError:
                pass
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _commit_locked(repo: Path, opts: Options, paths: list[str], me: str, priv_index: str) -> int:
    env = {k: v for k, v in os.environ.items() if k != "GIT_INDEX_FILE"}
    genv = {**env, "GIT_INDEX_FILE": priv_index}
    old_head = _git(repo, "rev-parse", "--verify", "-q", "HEAD").stdout.strip()
    _git(repo, "read-tree", *(["HEAD"] if old_head else ["--empty"]), env=genv)

    # Step 1: stage the named paths into the private index, split where shared.
    # `-A` scoped to explicit pathspecs means "additions, modifications AND deletions
    # under exactly these paths"; it is not the whole-tree `-A` refused above.
    claims = opts.claims + L.claims_from_env(env)
    result: L.StageResult | None = None
    if me:
        try:
            result = L.stage(repo, priv_index, me, paths, claims, env=env)
        except Exception as exc:  # noqa: BLE001 - a ledger fault falls back to whole files
            _say(f"ledger error ({type(exc).__name__}: {exc}); staging whole files.")
            _git(repo, "read-tree", *(["HEAD"] if old_head else ["--empty"]), env=genv)
            result = None
    if result is not None and result.code == EXIT_UNSPLITTABLE:
        return EXIT_UNSPLITTABLE
    if result is not None and result.code != 0:
        _say("`git add` failed; nothing was committed.")
        return EXIT_STAGE_FAILED
    if result is None:
        added = _git(repo, "add", "-A", "--", *paths, env=genv)
        if added.returncode != 0:
            sys.stderr.write(added.stderr)
            _say("`git add` failed; nothing was committed.")
            return EXIT_STAGE_FAILED
    split = result.split if result is not None else []
    copied = _copy_shared_staging(repo, paths, genv)

    staged = [s for s in _git(repo, "diff", "--cached", "--name-only", env=genv).stdout.split("\n")
              if s]
    if not staged:
        _say("nothing staged from the given paths; no commit made.")
        print(f"  Paths were: {' '.join(paths)}", file=sys.stderr)
        return EXIT_STAGE_FAILED
    _say(f"staged {len(staged)} file(s):")
    for s in staged:
        print(f"  {s}", file=sys.stderr)

    # Step 2: commit as its own git invocation. Hook output goes straight through.
    sys.stderr.flush()
    msg_args = ["-F", opts.message_file] if opts.message_file else ["-m", opts.message]
    done = subprocess.run(["git", "-C", str(repo), "commit", *msg_args], env=genv)
    if done.returncode != 0:
        print(file=sys.stderr)
        _say(f"`git commit` exited {done.returncode}; see the output above.")
        print("  Nothing was committed and the shared index is untouched (staging was "
              "private).\n  Fix the cause and run this command again.", file=sys.stderr)
        if opts.message_file:
            print(f"  Message file preserved at: {opts.message_file}", file=sys.stderr)
        return EXIT_COMMIT_FAILED

    if old_head and L.resync_shared_index(repo, old_head, env=env) != 0:
        _say("WARNING: committed, but the shared index could not be moved to the new HEAD.\n"
             "  Run: git reset -q -- $(git diff-tree --no-commit-id --name-only -r HEAD)")

    # Step 3: say plainly what may need a second look.
    for rel, n in (result.ambiguous.items() if result is not None else ()):
        _say(f"CHECK {rel}: {n} of your line(s) have the same text as another live session's "
             "line(s).\n  The split matches lines by text, so the committed copy may hold their "
             f"line in place of yours.\n  Inspect `git show HEAD:{rel}` and `git diff HEAD -- {rel}`.")
    for rel in copied:
        if rel not in split and (repo / rel).exists() and _worktree_differs_from_head(repo, rel):
            _say(f"NOTE {rel}: committed the version that was already staged in the shared "
                 "index (for example after `git mv` or `git add -p`).\n  The working tree still "
                 f"differs from it. If the rest is yours, `git add {rel}` and commit again.")

    short = _git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "HEAD"
    _say(f"committed {short} on {branch}.")
    return EXIT_OK
