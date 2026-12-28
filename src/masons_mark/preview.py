"""What `masons-mark commit` would record for one session right now. Commits nothing.

It works on a copy of the ownership records, in an index of its own, and writes new git objects to a temporary
folder. HEAD, the shared index, the files and the records stay as they are. The only thing it may add to the
repository is the empty lock file that `masons-mark commit` uses too.

Its answer says who wrote the lines, as far as the agents reported it. It says nothing about whether they work."""

from __future__ import annotations

import bisect
import contextlib
import functools
import hashlib
import io
import json
import os
import shutil
import tempfile
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator
from pathlib import Path

from . import __version__
from . import check as K
from . import commit as C
from . import doctor as D
from . import ledger as L
from . import turns as T

SCHEMA = 1                       # of the JSON answer: a field may be added, never change its meaning
MAX_FILES = 300                  # changed files; more than this is answered with "not_checked"
MAX_BYTES = 200 * 1024 * 1024    # of changed files, as they are and as they were, to read twice
MAX_TEXT = 512 * 1024            # per file, for a side-by-side view
MAX_LINES, MAX_WIDTH = 40, 240   # per edit, for a report
TRIES = 4
LOCK_SECS = "5"
IN_DOUBT = "?!"                  # the owner of a line of this session's own edit whose start was not reported. Never in a record
# What would make this another commit than the plain one that is being previewed.
STEERS = ("MASONS_MARK_OFF", "MASONS_MARK_ADOPT", "MASONS_MARK_CLAIM", "MASONS_MARK_CLAIM_JSON", "MASONS_MARK_SESSION",
          "MASONS_MARK_TURNS", "MASONS_MARK_EXPECT_HEAD", "CODEX_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "GIT_DIR", "GIT_WORK_TREE",
          "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE")
CODES = {"ready": 0, "nothing": 3, "refused": 5}      # as `commit`; anything else is 4: no answer


class NoAnswer(Exception):
    """The commit cannot be previewed. The text says why."""

    def __init__(self, text: str, state: str = "not_checked") -> None:
        super().__init__(text)
        self.state = state


def _sha(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


# ── the state of the folder ──────────────────────────────────────────────────


def _content(full: Path) -> tuple[str, int]:
    """(what tells this file from another version of it, bytes read)."""
    kind = L._kind(full)
    if kind == "link":
        return "link:" + os.readlink(full), 0
    if kind != "file":
        return kind, 0
    digest, size = hashlib.sha256(), 0
    with open(full, "rb") as file:
        while block := file.read(1 << 20):
            digest.update(block)
            size += len(block)
    return f"{'x' if os.access(full, os.X_OK) else '-'}:{digest.hexdigest()}", size


def _folder(repo: Path) -> tuple[str, str, str, list[str]]:
    """(HEAD, shared index, changed files with their content, their names)."""
    dirty = sorted(L.dirty_paths(repo, cap=None)[0])
    if len(dirty) > MAX_FILES:
        raise NoAnswer(f"{len(dirty)} files have changes; the preview reads at most {MAX_FILES}")
    head, seen, left, there = L.head_sha(repo), {}, MAX_BYTES, set()
    if head and dirty:       # a deleted file is read too
        for entry in L._nul(L._ok(L._git(repo, "ls-tree", "-r", "-l", "-z", head, "--", *dirty), "ls-tree").stdout):
            about, _, rel = entry.partition("\t")
            _, _, blob, size = about.split()
            left -= int(size) if size.isdecimal() else 0
            there.add((rel, blob))
    if dirty:                # and what is staged, which may be in neither
        staged = L._ok(L._git(repo, "ls-files", "-s", "-z", "--", *dirty, env=L.shared_index_env(repo)), "ls-files").stdout
        blobs = [blob for entry in L._nul(staged) if (entry.partition("\t")[2], blob := entry.split()[1]) not in there]
        sizes = L._ok(L._git(repo, "cat-file", "--batch-check=%(objectsize)", input_bytes="\n".join([*blobs, ""]).encode()), "cat-file").stdout if blobs else ""
        left -= sum(int(size) for size in sizes.split("\n") if size.isdecimal())
        if left < 0:
            raise NoAnswer("the changed files are too large for a preview")
    for rel in dirty:
        seen[rel], size = _content(repo / rel)
        left -= size
        if left < 0:
            raise NoAnswer("the changed files are too large for a preview")
    index = L._ok(L._git(repo, "ls-files", "-s", "-z", env=L.shared_index_env(repo)), "ls-files").stdout
    return head, _sha(index), _sha(seen), dirty


# ── who wrote what ───────────────────────────────────────────────────────────


def _owner(repo: Path, me: str, owner: str) -> dict:
    if owner == me:
        return {"kind": "this", "sessions": [me]}
    if owner != IN_DOUBT and L._is_session(owner):
        return {"kind": "other" if L.is_live(repo, owner) else "quiet", "sessions": [owner]}
    if owner.startswith(L.CONTESTED):
        return {"kind": "contested", "sessions": sorted(L._participants(owner))}
    return {"kind": "unknown", "sessions": []}


def _as_seen_by(me: str, record: dict) -> dict[str, list[str]]:
    """Line key -> its different owners, with IN_DOUBT for lines of this session's own edits whose start was not reported."""
    lines = {key: list(owners) for key, owners in (record.get("lines") or {}).items()}
    doubts = L._doubts(record, lines)
    for key, owners in lines.items():
        for i in L._doubtful(key, owners, doubts, me):
            owners[i] = IN_DOUBT
    return {key: sorted(set(owners)) for key, owners in lines.items()}


def _author(who: Callable[[str], dict], me: str, keys: list[str], lines: dict, turn: dict) -> dict:
    """The author of one edit, as far as the records say. Never more certain than they are.

    `who` tells what an owner is to this session. `turn` is about the file as it is now, so it is empty for anything that is not in there."""
    found: list[dict] = []
    shell = sorted(turn.get("shell") or ()) if not turn.get("doubt") else []
    for key in dict.fromkeys(keys):
        owners = lines.get(key) or [L.UNKNOWN]
        if len(owners) > 1:         # the same text in several places, by several writers: which is which is not recorded
            names = sorted({s for o in owners for s in who(o)["sessions"]})
            entry = {"kind": "unclear", "sessions": names}
        else:
            entry = who(owners[0])
        if entry["kind"] == "unknown" and owners != [IN_DOUBT] and len(shell) == 1:   # one shell writer, and the file is as that left it
            entry = {"kind": "shell_this" if shell == [me] else "shell_other", "sessions": shell}
        if entry not in found:
            found.append(entry)
    if len(found) == 1:
        return found[0]
    if found and all(f["kind"] in ("this", "shell_this") for f in found):
        return {"kind": "shell_this", "sessions": [me]}
    return {"kind": "mixed" if found else "unknown", "sessions": sorted({s for f in found for s in f["sessions"]})}


def _keys(hunk: L.Hunk) -> list[str]:
    return [L.line_key("-", t) for t in hunk.minus] + [L.line_key("+", t) for t in hunk.plus]


def _shape(hunk: L.Hunk) -> tuple:
    return (hunk.old_start, hunk.old_len, tuple(hunk.minus), tuple(hunk.plus), hunk.old_no_eol, hunk.new_no_eol)


def _short(texts: list[str]) -> list[str]:
    shown = [t if len(t) <= MAX_WIDTH else t[:MAX_WIDTH] + " …" for t in texts[:MAX_LINES]]
    return shown + ([f"… {len(texts) - MAX_LINES} more lines"] if len(texts) > MAX_LINES else [])


def _end(hunk: L.Hunk) -> int:
    return hunk.old_start + max(hunk.old_len, 1) - 1


def _edits(who: Callable[[str], dict], me: str, lines: dict, turn: dict, going: list[L.Hunk], here: list[L.Hunk]) -> list[dict]:
    """Every edit of a file: first those in the proposed commit, exactly as it has them, then what stays behind."""
    rest, starts, out = {}, [hunk.old_start for hunk in going], []
    for hunk in here:
        rest.setdefault(_shape(hunk), deque()).append(hunk)

    def entry(hunk: L.Hunk, place: str, line: int, turn: dict) -> dict:
        return {"place": place, "line": line, "lines": len(hunk.plus) if line else 0, "old_line": hunk.old_start,
                "removed": _short(hunk.minus), "added": _short(hunk.plus), "minus": len(hunk.minus), "plus": len(hunk.plus), "author": _author(who, me, _keys(hunk), lines, turn)}

    for hunk in going:
        same = rest.get(_shape(hunk))
        # Without one it is not in the folder in this form: staged earlier, or a part of a larger edit. So nothing is known from the shell.
        out.append(entry(hunk, "in", same.popleft().new_start, turn) if same else entry(hunk, "in", 0, {}))
    for hunk in (h for hunks in rest.values() for h in hunks):
        before = bisect.bisect_right(starts, _end(hunk)) - 1       # the last one that begins before the end of this one
        out.append(entry(hunk, "part" if before >= 0 and _end(going[before]) >= hunk.old_start else "out", hunk.new_start, turn))
    return sorted(out, key=lambda e: (e["old_line"], e["place"] != "in"))


def _in_folder(repo: Path, rel: str, before: tuple[str, str] | None, after: tuple[str, str] | None) -> bool:
    """Is the file in the folder of the kind that the commit makes of it? Not after `git rm --cached`, for one."""
    kind = L._kind(repo / rel)
    if after is None:
        return kind == "missing" or kind == "dir" and before is not None and before[0] != "160000"      # a folder may have come in its place
    return after[0] in {"file": ("100644", "100755"), "link": ("120000",), "dir": ("160000",)}.get(kind, ())


def _text(repo: Path, rev: str, rel: str) -> str | None:
    """The file in this tree; "" when it is not there; None when it is no text or too long to show."""
    entry = L._tree_entry(repo, rel, rev)
    if entry is None:
        return ""
    if entry[0] in ("120000", "160000"):
        return None
    if int(L._git(repo, "cat-file", "-s", entry[1], check=True).stdout) > MAX_TEXT:
        return None
    data = L._git(repo, "cat-file", "blob", entry[1], binary=True, check=True).stdout
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


# ── why it stops, and what is safe to do ─────────────────────────────────────


def _reasons(repo: Path, rel: str, v: L.Verdict, turn: dict, opened: set[str], me: str) -> list[dict]:
    """The causes for one file, from the same facts as the refusal of the tool."""
    writers = sorted((set(turn.get("shell", ())) & opened) - {me})
    maybe = sorted((set(turn.get("doubt", ())) & opened) - {me, *writers})
    if writers:
        return [{"file": rel, "why": "shell", "sessions": writers}]
    if maybe:
        return [{"file": rel, "why": "shell_unclear", "sessions": maybe}]
    if not v.shared:
        return []
    peers = sorted({*v.foreign, *v.vanished, *(s for s in v.contested_by if not s.startswith("("))})
    if not L._in_head(repo, rel, L.base_rev(repo)) or L._kind(repo / rel) != "file":
        why = "whole_file"
    elif L._staged_by_hand(repo, rel):
        why = "staged"
    elif v.contested:
        why = "contested"
    elif v.unknown:
        why = "unknown_lines"
    else:
        try:
            L.own_content(repo, rel, v.allowed)
            return []
        except L.Unsplittable as exc:
            why = "adjacent" if "adjacent" in str(exc) else "cannot_split"
    return [{"file": rel, "why": why, "sessions": peers}]


@contextlib.contextmanager
def _own_index(repo: Path, folder: str) -> Iterator[None]:
    """Let every git call read a copy of the index: `git diff` writes in the one it reads, to refresh it, whatever it is told."""
    real, copy = L._shared_index_path, os.path.join(folder, "shared-index")
    with contextlib.suppress(FileNotFoundError):        # there is none before the first `git add`
        shutil.copy2(real(str(repo)), copy)
    L._shared_index_path = lambda _repo: copy
    try:
        with K._variable("GIT_INDEX_FILE", copy):
            yield
    finally:
        L._shared_index_path = real


def _full(session: str, known: set[str]) -> str:
    """The session with this name, or with the short form of it that `masons-mark status` prints."""
    longer = [sid for sid in known if len(session) >= 8 and sid.startswith(session)]
    if session in known or not longer:
        return session
    if len(longer) > 1:
        raise NoAnswer(f"several sessions have a name that begins with {session}: " + ", ".join(sorted(longer)))
    return longer[0]


def _sessions(repo: Path, state: dict, dirty: list[str]) -> list[dict]:
    seen, files = L._live_sessions(repo), L.open_files(repo, dirty)
    for rel, turn in state["turns"].items():
        for sid in turn["shell"] if rel in dirty else ():
            if rel not in files.setdefault(sid, []):
                files[sid].append(rel)
    out = [{"id": sid, "name": L.session_label(sid), "live": L.is_live(repo, sid), "files": sorted(files.get(sid, [])),
            "last_seen": seen.get(sid), "half_reported": bool(state["sessions"].get(sid, {}).get("unwired"))}
           for sid in {*seen, *files} if L.valid_session(sid)]
    return sorted((s for s in out if s["live"] or s["files"]), key=lambda s: (not s["files"], -(s["last_seen"] or 0), s["id"]))


# ── the answer ───────────────────────────────────────────────────────────────


def _look(repo: Path, me: str, short: bool, leave_out: set[str], dirty: list[str], folder: str) -> dict:
    """One look at a copy of the records. The caller holds the commit lock. `short`: `me` may be the short form of a name."""
    known = {*L._live_sessions(repo), *L.open_files(repo, dirty)}
    if short:
        me = _full(me, known)
    new = set(L._nul(L._ok(L._git(repo, "ls-files", "-z", "--others", "--exclude-standard", env=L.shared_index_env(repo)), "ls-files").stdout))
    plain = {rel for rel in dirty if rel in new and not L.has_state(repo, rel)}      # new, and no edit of it was reported: nothing to look up
    verdicts = {rel: L.evaluate(repo, rel, me) for rel in dirty if rel not in plain}     # first: it retires what is recorded and no longer there
    records = {rel: L._record(repo, rel) for rel in dirty}
    if T.active(repo):      # as a commit does: a change since the last shell call has no known writer
        with T._locked(repo) as turns:
            T._scan(repo, turns, T.Processes())
    state = T._load(T._state_path(repo))
    sessions = _sessions(repo, state, dirty)
    answer: dict = {"session": me, "sessions": sessions, "files": [], "reasons": [], "engine_text": "", "tree": "", "state": "choose", "why": "", "paths": []}
    if not me:
        return answer
    mine = next((s for s in sessions if s["id"] == me), None)
    if mine is None and me not in known:
        return {**answer, "why": f"nothing was ever reported here of a session {me}. `masons-mark status` lists those that are known"}
    if mine is None:
        return {**answer, "state": "nothing", "why": "nothing is recorded for this session here"}
    named, said, skipped = [f for f in mine["files"] if f not in leave_out], io.StringIO(), []
    with contextlib.redirect_stderr(said):
        kept = answer["paths"] = C._keep_paths(repo, named)
    opened = T._open(state, T.Processes()) if T.active(repo) else set()
    head, tree, files, index = L.head_sha(repo), "", [], os.path.join(folder, "index")
    if named and not kept:
        answer.update(state="nothing", why="git ignores every file of this session here")
    elif not named:
        answer.update(state="nothing", why="every file of this session is left out" if mine["files"] else "this session has no uncommitted lines here")
    else:
        try:
            with contextlib.redirect_stderr(said):
                head, tree, files = K._tree(repo, K.Options(paths=kept), kept, me, index, skipped)
            answer["state"] = "ready"
        except K.Refused:
            answer["state"] = "refused"
            answer["reasons"] = [r for rel in kept for r in _reasons(repo, rel, verdicts.get(rel) or L.evaluate(repo, rel, me), state["turns"].get(rel, {}), opened, me)]
        except K.NotChecked as exc:
            nothing = "nothing to commit" in str(exc)
            answer.update(state="nothing" if nothing else "not_checked", why=str(exc))
    answer.update(engine_text=said.getvalue().strip().replace("masons-mark check: ", "masons-mark: "), tree=tree)
    if skipped:       # a commit goes on without this check, with a warning. An answer about who wrote it cannot
        return {**answer, "state": "not_checked", "why": skipped[0], "tree": ""}
    base, who = head or L.EMPTY_TREE, functools.cache(lambda owner: _owner(repo, me, owner))
    for rel in sorted({*dirty, *files}, key=lambda r: (r not in files, r not in mine["files"], r)):
        record, turn = records.get(rel, {}), state["turns"].get(rel, {})
        lines = _as_seen_by(me, record)
        here, binary = L.worktree_hunks(repo, rel) if rel not in plain or rel in files else ([], False)
        going, solid, was, becomes = [], False, None, None
        if rel in files:
            going, solid = L._parse_hunks(L._ok(L._git(repo, "diff", *L.DIFF_FLAGS, base, tree, "--", rel), "diff").stdout)
            was, becomes = L._tree_entry(repo, rel, base), L._tree_entry(repo, rel, tree)
            if not _in_folder(repo, rel, was, becomes):
                turn = {}       # staged by somebody, and the folder has something else: the shell calls are about that
        edits = _edits(who, me, lines, turn, going, here)
        whole = rel in files and (solid or not going)      # no lines to show: binary, a link, or only its mode changed
        if whole or not edits:
            if rel in files and L._git(repo, "diff", "--quiet", "--no-ext-diff", "--", rel, env={**os.environ, "GIT_INDEX_FILE": index}).returncode != 0:
                turn = {}       # the commit takes another version than the one in the folder
            edits = [{"place": "in" if rel in files else "out", "line": 0, "lines": 0, "old_line": 0, "removed": [], "added": [], "minus": 0, "plus": 0,
                      "author": _author(who, me, [k for k in lines if k.startswith("~")] or [""], lines, turn)}]
        if becomes and becomes[0] != (was[0] if was else "120000" if becomes[0] == "120000" else "160000" if becomes[0] == "160000" else "100644"):
            # An edit of its own, whatever the content is: no edit tool reports a mode, so only a shell call can answer for it.
            known_by = turn if os.access(repo / rel, os.X_OK) == (becomes[0] == "100755") else {}
            edits = [{"place": "in", "line": 0, "lines": 0, "old_line": 0, "removed": [], "added": [], "minus": 0, "plus": 0, "mode": becomes[0],
                      "author": _author(who, me, [""], lines, known_by)}, *(edits if not was or was[1] != becomes[1] else ())]
        answer["files"].append({
            "path": rel, "in_commit": rel in files, "of_session": rel in mine["files"], "left_out": rel in leave_out, "no_lines": whole or binary,
            "reported": any(o != L.UNKNOWN for owners in lines.values() for o in owners) or bool(turn.get("shell")),
            "edits": edits, "before": _text(repo, base, rel) if rel in files else None, "after": _text(repo, tree, rel) if rel in files else None})
    return answer


def _judge(answer: dict, me: str) -> None:
    """The one line on top. "recorded" needs a record for every edit; anything less names what is missing.

    It says who wrote the lines, as far as the agents reported it. It says nothing about whether they work."""
    answer["doubts"], doubts = [], []
    if answer["state"] != "ready":
        answer["verdict"] = answer["state"]
        return
    kinds = Counter(e["author"]["kind"] for f in answer["files"] for e in f["edits"] if e["place"] == "in")
    doubts += [{"what": kind, "count": count} for kind, count in sorted(kinds.items()) if kind not in ("this", "shell_this")]
    if any(s["id"] == me and s["half_reported"] for s in answer["sessions"]):
        doubts.append({"what": "half_reported", "count": 1})
    if any(s["id"] == me and not s["live"] for s in answer["sessions"]):
        doubts.append({"what": "session_quiet", "count": 1})
    doubts += [{"what": state, "count": 1, "agent": agent} for agent, state in answer["agents"].items() if state not in ("ok", "not_seen")]
    doubts += [{"what": f"hook_{state}", "count": 1, "hook": name} for name, state in answer["hooks"].items() if state != "ok"]
    answer["doubts"] = doubts
    answer["verdict"] = "uncertain" if doubts else "recorded"


def preview(request: dict) -> dict:
    top = L._git(Path(str(request["repo"])), "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip():
        raise NoAnswer("this folder is not in a git repository", "unsupported")
    repo, me = Path(top.stdout.strip("\n")), str(request.get("session") or "")
    if me and not L.valid_session(me):
        raise NoAnswer("this is not a valid session name")
    leave_out = {str(p) for p in request.get("leave_out") or ()}
    common = {"repo": str(repo), "hooks": D.git_hooks(repo), "agents": D.agents(repo)}
    if not L.state_root(repo).is_dir():
        return {**common, "session": me, "state": "no_records", "verdict": "no_records", "why": "no agent has reported an edit in this repository"}
    objects = L._git(repo, "rev-parse", "--git-path", "objects").stdout.strip("\n")
    objects = objects if os.path.isabs(objects) else os.path.join(repo, objects)
    if "\n" in objects:
        raise NoAnswer("the path of the repository contains a line break")
    quoted = '"' + objects.replace("\\", "\\\\").replace('"', '\\"') + '"'
    lock = C._lock(repo)
    if lock is None:
        raise NoAnswer("a commit is being made right now")
    try:
        if busy := L.operation_in_progress(repo):       # looked at here: it may begin while we wait for the lock
            raise NoAnswer(f"{busy} is in progress")
        for _ in range(TRIES):
            with L.held(), tempfile.TemporaryDirectory(prefix="masons-mark-preview.") as folder, K._no_hooks(folder):
                os.mkdir(os.path.join(folder, "objects"))
                with _own_index(repo, folder):
                    before = _folder(repo)
                seen = K._own_records(repo, folder)
                with (K._variable("MASONS_MARK_STATE_DIR", folder), K._variable("GIT_OBJECT_DIRECTORY", os.path.join(folder, "objects")), _own_index(repo, folder),
                      K._variable("GIT_ALTERNATE_OBJECT_DIRECTORIES", quoted)):
                    answer = _look(repo, me, bool(request.get("short")), leave_out, before[3], folder)
                    live = K._live(repo)
                records = (T._state_path(repo), *(L._record_path(repo, rel) for rel in before[3]))
                with _own_index(repo, folder):
                    after = _folder(repo)
                if after == before and live == K._live(repo) and all(K._sign(p) == seen.get(p) for p in records):
                    break
        else:
            raise NoAnswer("files kept changing during the look")
    finally:
        lock.close()
    answer.update(common)
    me = answer["session"]
    _judge(answer, me)
    head, index, files, _ = before
    what = [[f["path"], f["in_commit"], [[e["place"], e["old_line"], e["author"]] for e in f["edits"]]] for f in answer["files"]]
    bound = {"repo": str(repo), "session": me, "engine": __version__, "head": head, "index": index, "folder": files, "tree": answer["tree"],
             "ownership": _sha(what, answer["state"], answer["reasons"], answer["paths"], answer["hooks"], answer["agents"], answer["doubts"])}
    answer["binding"] = {**bound, "id": _sha(bound)[:16]}
    return answer


def answer(repo: Path, session: str, leave_out: list[str], *, short: bool = False) -> dict:
    """The whole answer; an error is an answer too, and never a good one. `short`: somebody typed the name, so its short form will do."""
    base = {"schema": SCHEMA, "engine": __version__, "asked": time.time(), "sessions": [], "files": [], "reasons": [], "doubts": [], "hooks": {},
            "agents": {}, "paths": [], "tree": "", "engine_text": "", "why": "", "binding": None}
    kept = {name: os.environ.pop(name) for name in STEERS if name in os.environ}
    waits = {name: os.environ.get(name) for name in ("GIT_OPTIONAL_LOCKS", "MASONS_MARK_LOCK_WAIT")}
    os.environ.update(GIT_OPTIONAL_LOCKS="0", MASONS_MARK_LOCK_WAIT=LOCK_SECS)
    try:
        return {**base, **preview({"repo": repo, "session": session, "short": short, "leave_out": leave_out})}
    except NoAnswer as exc:
        return {**base, "state": exc.state, "verdict": exc.state, "why": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {**base, "state": "not_checked", "verdict": "not_checked", "why": f"internal error, {type(exc).__name__}: {exc}"}
    finally:
        os.environ.update(kept)
        for name, value in waits.items():
            os.environ.pop(name, None) if value is None else os.environ.update({name: value})


# ── the same for people ──────────────────────────────────────────────────────

WHO = {"this": "this session", "shell_this": "this session, through the shell", "other": "session {}", "quiet": "session {}, quiet for hours",
       "shell_other": "session {}, through the shell", "contested": "not certain: edits of {} at the same moment", "unknown": "nobody reported it",
       "unclear": "not certain: the same text is there more than once", "mixed": "more than one writer"}
DOUBT = {"half_reported": "the start of a shell command of this session was not reported", "session_quiet": "it has been quiet for hours"}


def _who(author: dict) -> str:
    return WHO[author["kind"]].format(" and ".join(map(L.session_label, author["sessions"])) or "somebody unseen")


def report(a: dict) -> str:
    out = []
    ready = a["state"] == "ready"
    places = (("in", "Would be committed:"), ("part", "Only a part of these would be:"), ("out", "Would stay in the working tree:"))
    for place, title in places if ready else (("", "Uncommitted changes:"),):
        rows = [(f, e) for f in a["files"] for e in f["edits"] if e["place"] == place or not place]
        if rows:
            out.append(title)
        for f, e in rows[:200]:
            count = f"its mode, now {e['mode']}" if "mode" in e else "whole file" if f["no_lines"] else f"line {e['line'] or e['old_line']}, +{e['plus']} -{e['minus']}"
            out.append(f"  {f['path']}: {count}: {_who(e['author'])}")
        if len(rows) > 200:
            out.append(f"  … and {len(rows) - 200} more")
    if a["engine_text"]:
        out.append(a["engine_text"])
    for d in a["doubts"]:
        kind = d["what"]
        what = (f"{d['count']} change(s) that would be committed: {WHO[kind].format('another session')}" if kind in WHO else DOUBT[kind] if kind in DOUBT
                else f"git hook {d['hook']}: {kind[5:]}" if "hook" in d else f"{d['agent']}: {kind.replace('_', ' ')}")
        out.append(f"Not certain: {what}.")
    if any("hook" in d or "agent" in d for d in a["doubts"]):
        out.append("`masons-mark doctor` says what to do about the hooks.")
    why = f" ({a['why']})" if a["why"] else ""
    out.append("masons-mark preview: " + {
        "ready": "this commit would go through; nothing was committed.", "refused": "this commit would be refused.",
        "choose": f"{a['why'] or 'no session was named, so there is no commit to preview. Use --session'}.", "nothing": f"nothing to commit{why}.",
        "no_records": f"no records{why}."}.get(a["state"], f"no answer{why}."))
    return "\n".join(out)
