"""The commit lane: stage named paths into a private index and commit only your lines.

Several sessions share one index and one HEAD. A plain `git add` + `git commit` commits
the whole shared index, so another session's staged file rides along under your
message, and a file you share with another session goes in whole. This lane:

1. takes one lock per repository, so two lane commits never interleave;
2. builds a PRIVATE index from HEAD holding only the paths you name;
3. for a file that another LIVE session also has uncommitted lines in, stages only
   your lines (the ledger's split) and leaves theirs in the working tree, or refuses
   when it cannot be sure what your version of the file is;
4. commits with that index as its own git invocation, so every git hook runs and its
   output reaches you verbatim, and refuses if HEAD moved in the meantime (a commit
   that landed in between would otherwise be reverted by the older private index);
5. moves the shared index to the new HEAD for exactly the committed paths nobody else
   had staged (skipping this would leave a staged revert behind).

When ownership cannot be established (an internal error, a failed git step), the lane
commits NOTHING. Committing whole files is a deliberate choice: MASONS_MARK_OFF=1.

Exit codes, distinct so a caller can tell why:

    0  committed
    2  usage error, or a merge/rebase/cherry-pick is in progress (nothing committed)
    3  nothing could be staged from the given paths, or a git step failed
    4  `git commit` failed or a hook blocked it, or the lock was held too long
    5  a named file holds another live session's lines and cannot be split safely, or
       another open session changed it through the shell
    6  ownership could not be established (internal error); nothing committed
    7  `git commit` ended abnormally or failed after HEAD moved, or an error came after
       HEAD moved: do not retry blindly (`masons-mark repair` finishes or explains)
       (another commit may have landed): check `git log` before retrying
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import ledger as L
from . import turns as T

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_STAGE_FAILED = 3
EXIT_COMMIT_FAILED = 4
EXIT_UNSPLITTABLE = 5
EXIT_LEDGER_ERROR = 6
EXIT_INDETERMINATE = 7  # HEAD moved and this command cannot say its commit finished normally
DEFAULT_LOCK_WAIT_SECS = 120
MAX_LOCK_WAIT_SECS = 24 * 3600
HEAD_MOVED_RETRIES = 2
WHOLE_TREE = {"-A", "-a", "--all"}

USAGE = """\
usage: masons-mark commit (-m <message> | -F <message-file>) [--claim <path>]... \
[--repo <dir>] -- <path>...

Stage exactly the named paths into a private index and commit them. In a file that
another live session also has uncommitted lines in, only your lines are committed.
Paths are relative to --repo when given, else to the current directory (as with git -C).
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


def _say_if_possible(text: str) -> None:
    """`_say` for a warning after a landed commit: a closed stderr must not change the exit.
    Unbuffered, because Python also fails at exit when it cannot flush what `print` left."""
    try:
        os.write(2, L._enc(f"masons-mark: {text}\n"))
    except OSError:
        pass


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
        elif tok in WHOLE_TREE:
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
        opts.message_file = str(mf.resolve())  # git runs elsewhere; keep the file we checked
    return opts


def normalize_paths(base: Path, top: Path, raw_paths: list[str]) -> list[str]:
    """Repository-relative literal paths. Pathspec magic is never interpreted, and a path
    that names the whole tree or lies outside the repository is refused."""
    out = []
    real_top = os.path.realpath(top)
    real_base = os.path.realpath(base)
    for p in raw_paths:
        if not p:
            raise UsageError("an empty path was given")
        if p.startswith(":"):
            raise UsageError(f"path '{p}' looks like git pathspec magic, which can name\n"
                             "  the whole tree. This command takes literal paths only; name the\n"
                             "  files or directories you changed.")
        joined = os.path.normpath(os.path.join(real_base, p))
        rel = os.path.relpath(joined, real_top)
        if rel == ".":
            raise UsageError(f"path '{p}' names the whole tree. This working tree is shared;\n"
                             "  name the files or directories you changed.")
        if rel == ".." or rel.startswith(".." + os.sep):
            raise UsageError(f"path '{p}' is outside this repository")
        if rel == ".git" or rel.startswith(".git" + os.sep):
            raise UsageError(f"path '{p}' is inside .git")
        out.append(rel)
    return out


def _git(repo: Path, *args: str, env: dict | None = None, input_text: str | None = None,
         literal: bool = True) -> subprocess.CompletedProcess:
    genv = dict(os.environ if env is None else env)
    if literal:
        genv["GIT_LITERAL_PATHSPECS"] = "1"
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, env=genv,
                         input=None if input_text is None else input_text.encode(), timeout=600)
    return subprocess.CompletedProcess(out.args, out.returncode, L._dec(out.stdout),
                                       L._dec(out.stderr))


def lock_wait_secs() -> int:
    """How long to wait for another commit's lock: MASONS_MARK_LOCK_WAIT, 1 second to a day,
    else 120 s. Hooks run under the lock, so a repository with slow hooks needs more."""
    try:
        value = int((os.environ.get("MASONS_MARK_LOCK_WAIT") or "").strip())
        return value if 0 < value <= MAX_LOCK_WAIT_SECS else DEFAULT_LOCK_WAIT_SECS
    except ValueError:
        return DEFAULT_LOCK_WAIT_SECS


def _lock(repo: Path):
    path = L.git_common_dir(repo) / "masons-mark-commit.lock"
    fh = open(path, "a+")
    deadline = time.monotonic() + lock_wait_secs()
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
        ignored = _git(repo, "check-ignore", "-q", "--", p, literal=False).returncode == 0
        tracked = _git(repo, "ls-files", "--error-unmatch", "--", p).returncode == 0
        if ignored and not tracked:
            _say(f"skipping '{p}': it is gitignored and untracked (not committed).")
        else:
            kept.append(p)
    return kept


def _copy_shared_staging(repo: Path, paths: list[str], genv: dict, skip: set[str]) -> list[str]:
    """Carry over what the caller already staged in the SHARED index for named paths.

    A deletion (`git rm`), an untracking (`git rm --cached`) or a partial `git add -p`
    can only be expressed through the index, so a named path keeps exactly that staged
    state. A split file (`skip`) is never overwritten: the ledger refused the split
    before getting here if hand staging would have been lost. An intent-to-add entry
    (`git add -N`) is not staged content and is left out (`--ita-invisible-in-index`);
    a file deliberately staged empty is copied like any other. Returns the paths whose
    shared staging was copied. Raises CalledProcessError on a failed git step."""
    shared = L.shared_index_env(repo, genv)
    base = L.base_rev(repo)
    names = _git(repo, "diff", "--cached", "--ita-invisible-in-index", "--name-only", "-z",
                 "--no-renames", base, "--", *paths, env=shared)
    if names.returncode != 0:
        raise subprocess.CalledProcessError(names.returncode, names.args, names.stdout, names.stderr)
    copied = []
    listed_names = L._nul(names.stdout)
    intent = L.intent_to_add(repo, listed_names, shared)
    for f in listed_names:
        if f in skip or f in intent:
            continue
        entry = L.resolved_entry(repo, f, shared)
        if entry:
            meta = entry.split("\t", 1)[0].split()
            mode, sha = meta[0], meta[1]
            done = _git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{sha},{f}", env=genv)
        else:
            # The exact entry only: `f` may now be a directory whose files are staged
            # (second re-review, finding 6), and `rm --cached` refuses or recurses there.
            done = _git(repo, "update-index", "--force-remove", "--", f, env=genv)
        if done.returncode != 0:
            raise subprocess.CalledProcessError(done.returncode, done.args, done.stdout, done.stderr)
        copied.append(f)
    return copied


def _live_owned(repo: Path, paths: list[str], genv: dict, env: dict) -> list[str]:
    """Named files in which some live session has uncommitted lines."""
    listed = _git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
                  *paths, env=genv)
    if listed.returncode != 0:
        raise subprocess.CalledProcessError(listed.returncode, listed.args, listed.stdout,
                                            listed.stderr)
    busy = []
    for rel in L._nul(listed.stdout):
        if L.has_state(repo, rel) and L.evaluate(repo, rel, "", env=env).shared:
            busy.append(rel)
    return busy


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
    repo = Path(top.stdout.strip("\n"))
    try:
        paths = normalize_paths(start, repo, opts.paths)
        opts.claims = normalize_paths(start, repo, opts.claims) if opts.claims else []
    except UsageError as exc:
        _say(str(exc))
        return EXIT_USAGE
    busy = L.operation_in_progress(repo)
    if busy:
        _say(f"{busy} is in progress. Finish or abort it first; committing in the middle of\n"
             "  it would mix its state into your commit. Nothing was committed.")
        return EXIT_USAGE
    paths = _keep_paths(repo, paths)
    if not paths:
        _say("every path given is gitignored; nothing to commit.")
        return EXIT_USAGE

    me = "" if L.is_off() else L.current_session()
    git_dir = Path(_git(repo, "rev-parse", "--absolute-git-dir").stdout.strip("\n"))
    lock = _lock(repo)
    if lock is None:
        wait = lock_wait_secs()
        more = ("" if wait == MAX_LOCK_WAIT_SECS else "\n  If this repository's hooks are slow, set "
                f"MASONS_MARK_LOCK_WAIT to more seconds (at most {MAX_LOCK_WAIT_SECS}).")
        _say(f"another session held the commit lock for {wait} s. Nothing was committed; retry.{more}")
        return EXIT_COMMIT_FAILED
    try:
        with L.held():
            for attempt in range(HEAD_MOVED_RETRIES + 1):
                fd, priv_index = tempfile.mkstemp(prefix="masons-mark-index.", dir=str(git_dir))
                os.close(fd)
                os.unlink(priv_index)  # git wants to create the index file itself
                try:
                    code, moved = _commit_locked(repo, opts, paths, me, priv_index)
                finally:
                    for leftover in (priv_index, priv_index + ".lock"):
                        try:
                            os.unlink(leftover)
                        except OSError:
                            pass
                if not moved:
                    return code
                if attempt < HEAD_MOVED_RETRIES:
                    _say("another commit landed while this one was prepared; rebuilding on the new "
                         "HEAD.")
            _say("HEAD kept moving; nothing was committed. Retry in a moment.")
            return EXIT_COMMIT_FAILED
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _commit_locked(repo: Path, opts: Options, paths: list[str], me: str,
                   priv_index: str) -> tuple[int, bool]:
    """One attempt. Returns (exit code, head_moved): head_moved asks the caller to retry."""
    busy = L.operation_in_progress(repo)  # again: one may have started while we waited
    if busy:
        _say(f"{busy} started while this commit waited for the lock. Nothing was committed.")
        return EXIT_USAGE, False
    env = {k: v for k, v in os.environ.items() if k != "GIT_INDEX_FILE"}
    genv = {**env, "GIT_INDEX_FILE": priv_index}
    if L.repair_inflight(repo) != 0:
        _say("an earlier commit is still unfinished and could not be\n"
             "  completed (see the message above). Nothing was committed. Retry, or run\n"
             f"  `{L.COMMAND} repair` to see why.")
        return EXIT_LEDGER_ERROR, False
    old_head = L.head_sha(repo, env=env)
    seeded = _git(repo, "read-tree", *([old_head] if old_head else ["--empty"]), env=genv)
    if seeded.returncode != 0:
        sys.stderr.write(seeded.stderr)
        _say("could not build the private index from HEAD; nothing was committed.")
        return EXIT_STAGE_FAILED, False

    # Step 1: stage the named paths into the private index, split where shared.
    # `-A` scoped to explicit pathspecs means "additions, modifications AND deletions
    # under exactly these paths"; it is not the whole-tree `-A` refused above.
    claims = opts.claims + L.claims_from_env(env)
    result: L.StageResult | None = None
    try:
        if me:
            result = L.stage(repo, priv_index, me, paths, claims, env=env)
            if result.code == EXIT_UNSPLITTABLE:
                return EXIT_UNSPLITTABLE, False
            if result.code != 0:
                _say("`git add` failed; nothing was committed.")
                return EXIT_STAGE_FAILED, False
        else:
            if not L.is_off(env):
                busy = _live_owned(repo, paths, genv, env)
                if busy:
                    _say("REFUSED. This command has no session identity, and these files hold "
                         "uncommitted lines\n  of a live session: " + ", ".join(busy) + ".\n"
                         "  Committing them whole would ship that session's work. Set "
                         "MASONS_MARK_SESSION to\n  the id your edit hook records (see "
                         "docs/agents.md), or MASONS_MARK_OFF=1 to commit\n  whole files on "
                         "purpose. Nothing was committed.")
                    return EXIT_UNSPLITTABLE, False
            added = _git(repo, "add", "-A", "--", *paths, env=genv)
            if added.returncode != 0:
                sys.stderr.write(added.stderr)
                _say("`git add` failed; nothing was committed.")
                return EXIT_STAGE_FAILED, False
        split = result.split if result is not None else []
        copied = _copy_shared_staging(repo, paths, genv, set(split))
    except subprocess.CalledProcessError as exc:
        sys.stderr.write(L._dec(exc.stderr) if isinstance(exc.stderr, bytes) else (exc.stderr or ""))
        _say("a git step failed while staging; nothing was committed.")
        return EXIT_STAGE_FAILED, False
    except Exception as exc:  # noqa: BLE001 - never fall back to whole files silently
        _say(f"could not establish line ownership ({type(exc).__name__}: {exc}).\n"
             "  Nothing was committed. To commit the named files whole on purpose, re-run with\n"
             "  MASONS_MARK_OFF=1 (other sessions' lines in them would go in too).")
        return EXIT_LEDGER_ERROR, False

    staged = L._nul(_git(repo, "diff", "--cached", "--name-only", "-z", "--no-renames",
                         old_head or L.EMPTY_TREE, env=genv).stdout)
    if not staged:
        _say("nothing staged from the given paths; no commit made.")
        print(f"  Paths were: {' '.join(paths)}", file=sys.stderr)
        return EXIT_STAGE_FAILED, False
    try:
        refused, notes = T.commit_check(repo, staged, me, claims, env)
    except Exception as exc:  # noqa: BLE001 - turns only add refusals; the ledger's split stands
        refused, notes = [], [f"turn-taking skipped after internal error {type(exc).__name__}: {exc}"]
    if refused:
        _say("REFUSED: " + T.explain_commit(refused) + ("" if me else "\n  This command has no session "
             "identity: set MASONS_MARK_SESSION if the change is yours.") + "\n  Nothing was committed.")
        return EXIT_UNSPLITTABLE, False
    for note in notes:
        _say(f"NOTE {note}")
    _say(f"staged {len(staged)} file(s):")
    for s in staged:
        print(f"  {s}", file=sys.stderr)

    # Step 2: commit as its own git invocation. Hook output goes straight through.
    # The hooks see the same identity and claims as this command, and the HEAD this
    # private index was built on, so the pre-commit guard can refuse if HEAD moved.
    if L.head_sha(repo, env=env) != old_head:
        return EXIT_COMMIT_FAILED, True
    cenv = {**genv, "MASONS_MARK_EXPECT_HEAD": old_head or "unborn"}
    if me:
        cenv["MASONS_MARK_SESSION"] = me
    cenv.pop("MASONS_MARK_CLAIM", None)
    if claims:
        # JSON, so a path containing a comma or spaces reaches the hook unchanged.
        cenv["MASONS_MARK_CLAIM_JSON"] = json.dumps(sorted(set(claims)))
    sys.stderr.flush()
    msg_args = ["-F", opts.message_file] if opts.message_file else ["-m", opts.message]
    try:
        # The tree this commit will record, so recovery can prove which commit it is.
        # Without it nothing can be proven later, so nothing is committed (re-review 4).
        wrote = _git(repo, "write-tree", env=genv)
        tree = wrote.stdout.strip()
        if wrote.returncode != 0 or not L._OBJECT_ID.fullmatch(tree):
            raise RuntimeError("could not read the tree to be committed")
        token = L.begin_inflight(repo, old_head, staged, tree=tree)
    except (OSError, RuntimeError) as exc:
        _say(f"could not record the commit in progress ({exc}); nothing was committed.")
        return EXIT_LEDGER_ERROR, False
    finished = False
    try:
        code, moved, finished = _commit_and_resync(repo, opts, cenv, env, old_head, result,
                                                   copied, split, msg_args, tree)
        return code, moved
    except Exception as exc:  # noqa: BLE001 - the commit may exist; say so, keep the marker
        # Final review, finding 7: HEAD having moved is not proof that THIS command
        # committed; another session may have. Only the recorded parent and tree prove it.
        # Second re-review, finding 4: evidence that cannot be read proves nothing either.
        try:
            head: str | None = L.head_sha(repo, env=env)
            ours = L.landed_commit(repo, old_head, tree, env=env)
        except Exception:  # noqa: BLE001 - unreadable evidence: exit 7, keep the marker
            head, ours = None, ""
        if ours:
            _say(f"{type(exc).__name__}: {exc}.\n  The commit WAS made ({ours[:8]}), but the shared "
                 f"index was not updated. `{L.COMMAND} repair`\n  (or the next `{L.COMMAND} "
                 "commit`) finishes it; until then the pre-commit hook\n  refuses a plain commit "
                 "that would undo it.")
            return EXIT_OK, False
        if head == old_head:
            _say(f"{type(exc).__name__}: {exc}.\n  Nothing was committed.")
            finished = True
            return EXIT_LEDGER_ERROR, False
        _say(f"{type(exc).__name__}: {exc}.\n  HEAD moved to {(head or '?')[:8]} while this command "
             "was committing, and it cannot tell\n  whether that commit is its own. Check "
             "`git log -3 --stat` before retrying: a blind\n  retry can commit the same "
             f"lines twice. `{L.COMMAND} repair` then finishes or explains.")
        return EXIT_INDETERMINATE, False
    finally:
        sys.stderr.flush()      # whether the commit was made is said now, before anything else can go wrong
        try:
            unmoved = L.head_sha(repo, env=env) == old_head
        except Exception:  # noqa: BLE001 - cannot tell: the marker stays
            unmoved = False
        if finished or unmoved:
            try:
                L.end_inflight(repo, token)
            except Exception as exc:  # noqa: BLE001 - the outcome above stands (third re-review)
                _say_if_possible(
                    f"could not remove the interrupted-commit marker ({type(exc).__name__}); the "
                    f"commit outcome above stands.\n  Run `{L.COMMAND} repair`; if it cannot delete "
                    "the file either, it names the file to delete.\n  Until then commits may refuse.")


def _commit_and_resync(repo: Path, opts: Options, cenv: dict, env: dict, old_head: str,
                       result: L.StageResult | None, copied: list[str], split: list[str],
                       msg_args: list[str], tree: str) -> tuple[int, bool, bool]:
    """Commit, then move the shared index. Returns (code, head_moved, finished): finished
    is False when a commit was or may have been made and the shared index was not moved.
    head_moved (retry) is never True once `git commit` has run (re-review, finding 4)."""
    resync_failed = False
    done = subprocess.run(["git", "-C", str(repo), "commit", *msg_args], env=cenv)
    if done.returncode != 0:
        if L.head_sha(repo, env=env) != old_head:
            ours = L.landed_commit(repo, old_head, tree, env=env) or L._find_landed(repo, old_head, tree)
            print(file=sys.stderr)
            if ours:
                _say(f"`git commit` exited {done.returncode}, but its commit WAS made ({ours[:8]}).\n"
                     "  git did not finish normally, so its post-commit hook may not have run and\n"
                     "  the shared index was not moved. Do not commit these files again; run\n"
                     f"  `{L.COMMAND} repair`, which finishes the index update.")
            else:
                _say(f"`git commit` exited {done.returncode} while HEAD moved to another commit.\n"
                     "  Check `git log -3 --stat` before retrying: a blind retry can commit the\n"
                     f"  same lines twice. `{L.COMMAND} repair` then finishes or explains.")
            return EXIT_INDETERMINATE, False, False
        print(file=sys.stderr)
        _say(f"`git commit` exited {done.returncode}; see the output above.")
        print("  Nothing was committed and the shared index is untouched (staging was "
              "private).\n  Fix the cause and run this command again.", file=sys.stderr)
        if opts.message_file:
            print(f"  Message file preserved at: {opts.message_file}", file=sys.stderr)
        return EXIT_COMMIT_FAILED, False, True

    new_head = L.head_sha(repo, env=env)
    parent = _git(repo, "rev-parse", "-q", "--verify", f"{new_head}^").stdout.strip()
    # Our own commit, even if another landed on top of it a moment later: only what it
    # changed is moved (re-review, finding 2), including files a hook added to it (third
    # re-review). A hook may have rewritten the tree (a formatter), so HEAD with the
    # recorded parent is ours too. Anything less is not guessed (second re-review, 4).
    made = (L.landed_commit(repo, old_head, tree, env=env) or L._find_landed(repo, old_head, tree)
            or (new_head if parent == old_head else ""))
    if not made:
        _say(f"committed, but this command cannot identify its own commit among the ones that\n"
             f"  just landed, so the shared index was not moved. Another commit may have landed\n"
             f"  between preparing and making it: a commit of yours whose parent is not\n"
             f"  {old_head[:8]} may undo that commit's changes. Check `git log -3 --stat`, then\n"
             f"  run `{L.COMMAND} repair`, which finishes or explains.")
        return EXIT_INDETERMINATE, False, False
    if L.resync_shared_index(repo, old_head, env=env, made=made) != 0:
        resync_failed = True  # keep the in-flight marker: the pre-commit guard reads it
        _say("WARNING: committed, but the shared index could not be moved to the new HEAD, so\n"
             "  it still holds the earlier version of the committed files. A plain `git commit`\n"
             "  now would undo this commit; the pre-commit hook refuses that. Run\n"
             f"  `{L.COMMAND} repair` to finish the update (the next `{L.COMMAND} commit` does\n"
             "  it too).")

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

    short = _git(repo, "rev-parse", "--short", made).stdout.strip()
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "HEAD"
    _say(f"committed {short} on {branch}.")
    return EXIT_OK, False, not resync_failed
