"""Who else is here: a note when a session opens or closes, a check that a message reaches its reader, and what is running.

None of them decides about a file. The note comes after a call that ran, and the check looks only at calls that send
a message to another agent session. Both read the turn record without its lock. All that is kept is what this session
was told last, in a file of its own. Any doubt or error means no note, and lets the message go.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from . import ledger as L
from . import turns as T
from . import words

LOOK_SECS = 60                  # a session that died without a word is noticed this often
NEWS_SECS = 8                   # a hook with less time left than this says nothing about others
ROWS = 10                       # commands of one session that are listed
MESSAGE_TOOLS = frozenset({"SendMessage"})
_ID = re.compile(r"(?<![0-9A-Za-z-])[0-9a-f]{7,40}(?![0-9A-Za-z])")
_TO = re.compile(r"(?P<name>.*?)(?:\s+\[(?P<ref>[0-9a-f]+)\])?", re.S)


def is_off() -> bool:
    return T.is_off() or (os.environ.get("MASONS_MARK_NOTES") or "").strip() == "0"


# ── opened and closed ────────────────────────────────────────────────────────


def _closed(state: T.State, procs: T.Processes) -> set[str]:
    """Sessions known to be over: they said so, or their agent's process is gone. A quiet one is not."""
    return {sid for sid, s in state["sessions"].items() if s.get("ended") or (
        procs.known and s.get("agent") and s.get("host") == T._host() and not procs.alive(s["agent"]))}


def _left(repo: Path, state: T.State, gone: list[str]) -> dict[str, str]:
    """session -> the files in which it still has uncommitted lines."""
    dirty = L.dirty_paths(repo, cap=None)[0] if gone else []
    lines, left = L.open_files(repo, dirty), {}
    for sid in gone:
        files = sorted({*lines.get(sid, []), *(rel for rel, turn in state["turns"].items() if sid in turn["shell"] and rel in dirty)})
        left[sid] = ", ".join(files[:6]) + (f" (+{len(files) - 6} more)" if len(files) > 6 else "")
    return left


def news(repo: Path, me: str) -> str:
    """Which other sessions opened or closed in this working tree since `me` was told last; the first time,
    which are open."""
    record = T._state_path(repo)
    if is_off() or not me or not record.exists():
        return ""
    state, told = T._load(record), record.with_suffix(".told") / f"{L._digest(me)}.json"
    ended = sorted(sid for sid, s in state["sessions"].items() if s.get("ended"))
    try:
        last = json.loads(told.read_text(encoding="utf-8"))
        known, before = set(last["open"]), [last["sessions"], last["ended"]]
        age = time.time() - told.stat().st_mtime
    except (OSError, ValueError, KeyError, TypeError):
        known, before, age = None, None, 0.0
    now = [sorted(state["sessions"]), ended]
    if now == before and 0 <= age < LOOK_SECS:
        return ""
    procs = T.Processes()
    opened, closed = T._open(state, procs) - {me}, _closed(state, procs) - {me}
    told.parent.mkdir(mode=0o700, exist_ok=True)
    part = told.with_suffix(f".{os.getpid()}.tmp")
    part.write_text(json.dumps({"open": sorted(((known or set()) | opened) - closed), "sessions": now[0], "ended": ended}),
                    encoding="utf-8")
    os.replace(part, told)
    if known is None:
        return ("Other agent sessions are open in this working tree: " + ", ".join(map(L.session_label, sorted(opened)))
                + f". `{L.COMMAND} status` shows their files.") if opened else ""
    lines = [f"{L.session_label(sid)} opened in this working tree." for sid in sorted(opened - known)]
    for sid, left in _left(repo, state, sorted(known & closed)).items():
        lines.append(f"{L.session_label(sid)} closed." + (f" It left uncommitted lines in {left}." if left else ""))
    return "\n".join(lines)


# ── what is running ──────────────────────────────────────────────────────────


def _for(secs: float) -> str:
    mins = max(0, int(secs)) // 60
    return f"{max(0, int(secs))} s" if not mins else f"{mins} min" if mins < 120 else f"{mins // 60} h {mins % 60} min"


def _works_in(repo: Path, folder: object) -> bool | None:
    """Whether this folder is in this working tree, and not in another one that lies inside it. None if that is not known."""
    if not isinstance(folder, str) or not folder:
        return None
    if not Path(folder).is_relative_to(repo):
        return False
    tree = L.repo_of(Path(folder))
    return None if tree is None else tree == repo


def _is_its_process(procs: T.Processes, s: dict) -> bool:
    """Whether the process with the number in this record is the one that wrote it, and not a later one."""
    return procs.known and isinstance(s["pid"], int) and isinstance(s["started"], (int, float)) and (
        0 < procs.start(s["pid"]) <= s["started"] / 1000 + T.START_SLACK_SECS)


def running(repo: Path, me: str) -> str:
    """The commands that this session and the other open ones in this working tree are running, for `masons-mark status`.

    Of `me` only those in the background and those of its subagents: what it does itself it knows, and one of them is this
    question. A session whose log cannot be read, or of which nothing says that it works in this very working tree, is said to
    be "not known", never left out as if it did nothing."""
    if words.is_off():
        return ""
    now, ttl = time.time(), L.live_ttl()
    seen = {sid: at for sid, at in L._live_sessions(repo).items() if now - at <= ttl}
    procs, here, closed = T.Processes(), {me}, set()
    if T.active(repo) and not T.is_off():
        state = T._load(T._state_path(repo))
        closed = _closed(state, procs)
        here |= set(state["sessions"])
        for sid, s in state["sessions"].items():    # one that is quiet for a night still has its work, if its agent is there
            if procs.known and s.get("agent") and s.get("host") == T._host() and procs.alive(s["agent"]):
                seen.setdefault(sid, s.get("seen", 0))
    for s in words.places():    # quiet for longer than that, or in another working tree of this repository
        inside = _works_in(repo, s["cwd"])
        if inside:
            if _is_its_process(procs, s):
                here.add(s["session"])
                seen.setdefault(s["session"], 0)
        elif inside is False and s["session"] not in here:
            seen.pop(s["session"], None)
    seen = {sid: at for sid, at in seen.items() if sid not in closed}
    sids = [me] * bool(me) + sorted(set(seen) - {me}, key=lambda sid: -seen[sid])
    if not sids:
        return ""
    # Names are put in here and not over the whole text: a description may speak about a session too.
    called = dict(zip(sids, words.dress("\n".join(map(L.session_label, sids))).split("\n"), strict=True))
    rows = []
    asked = words.running([sid for sid in sids if sid in here])
    for sid in sids:
        who, found = "you" if sid == me else called[sid], asked.get(sid)
        if found is None:
            rows.append(f"- {who}: not known")
            continue
        found = sorted((c for c in found if sid != me or c["behind"] or c["sub"]), key=lambda c: c["from"])
        rows += [f"- {who}: " + (f'"{c["why"]}"' if c["why"] else "a command without a description") + f", for {_for(now - c['from'])}"
                 + (", in the background" if c["behind"] else "") + (", by a subagent" if c["sub"] else "")
                 + ("" if c["behind"] else " (or it still waits for permission)") for c in found[:ROWS]]
        if len(found) > ROWS:
            rows.append(f"- {who}: and {len(found) - ROWS} more")
        if not found:
            rows.append(f"- {who}: nothing" + (" in the background" if sid == me else ""))
    return "Commands that have not ended (this does not say whether they get anywhere):\n" + "\n".join(rows)


# ── messages ─────────────────────────────────────────────────────────────────


def _about(repo: Path | None, text: str, ids: set[str]) -> dict[str, str]:
    """The sessions this text speaks about -> the commit by which it does, or nothing if by their own id."""
    found: dict[str, str] = {}
    for word in dict.fromkeys(_ID.findall(text)):
        owners, commit = {sid for sid in ids if len(word) >= 8 and sid.replace("-", "").startswith(word)}, ""
        if not owners and repo is not None:
            made = [p.name for p in (L.state_root(repo) / "commits").glob(f"{word}*")]
            owners, commit = {L.commit_owner(repo, made[0])} - {""} if len(made) == 1 else set(), word
        if len(owners) == 1:
            found.setdefault(owners.pop(), commit)
    return found


def wrong_reader(repo: Path | None, me: str, given: dict[str, Any], secs: float) -> str:
    """Why this message would reach the wrong session, or nothing.

    Only a message to the name of an open Claude Code session is judged. The sender's way through is to write the
    reader's own id in the message: then it knows who it writes to."""
    to, body = given.get("to"), given.get("message")
    if is_off() or not isinstance(to, str) or body is None:
        return ""
    body = body if isinstance(body, str) else json.dumps(body)
    name, ref = _TO.fullmatch(to.strip()).group("name", "ref")
    sessions = {s["session"]: s for s in words.open_sessions(secs)}
    readers = [s for s in sessions.values() if s["name"] == name and s["session"] != me]
    if not readers or (len(readers) > 1 and ref):
        return ""

    def shown(sid: str) -> str:
        called = words.one_line(sessions.get(sid, {}).get("name"), words.NAME_CHARS)
        return f"session {sid[:8]}" + (f' ("{called}")' if called else "")

    if len(readers) > 1:
        return (f"Not sent: {len(readers)} open sessions have that name: " + ", ".join(shown(s["session"]) for s in readers)
                + ". List the sessions and use the name with its [ref].")
    reader = readers[0]["session"]
    seen = set(L._live_sessions(repo)) if repo is not None else set()
    about = _about(repo, body, {*sessions, *seen})
    about.pop(me, None)
    if reader in body or reader in about or not (about or readers[0]["derived"]):
        return ""
    lines = [f"Not sent: that name belongs to {shown(reader)}"
             + (", and Claude Code made it up: it is not an id." if readers[0]["derived"] else ".")]
    for sid, commit in about.items():
        lines.append("The message is about " + (f"{commit}, which was committed by " if commit else "") + shown(sid)
                     + (". Send it there instead." if sid in sessions else ", which is not open in Claude Code, so nobody would read it there."))
    own = reader if any(sid[:8] == reader[:8] for sid in {*sessions, *seen} - {reader}) else reader[:8]
    lines.append(f"If {reader[:8]} is the right one, write {own} in the message and send it again.")
    return "\n".join(lines)


# ── the hooks ────────────────────────────────────────────────────────────────


def _where(payload: dict) -> tuple[Path | None, str]:
    return (L.repo_of(Path(str(payload.get("cwd") or os.getcwd()))),
            L.current_session(os.environ, str(payload.get("session_id") or "")))


def check(payload: dict, secs: float) -> str:
    """Why this message must not be sent, or nothing. Writes nothing."""
    given = payload.get("tool_input")
    if payload.get("hook_event_name") != "PreToolUse" or payload.get("tool_name") not in MESSAGE_TOOLS or not isinstance(given, dict):
        return ""
    return wrong_reader(*_where(payload), given, secs)


def note(payload: dict, secs: float) -> str:
    """What to tell the session after its call."""
    if secs < NEWS_SECS or payload.get("hook_event_name") not in T.END_EVENTS or payload.get("tool_name") not in L.SHELL_TOOLS | L.EDIT_TOOLS:
        return ""
    repo, me = _where(payload)
    return news(repo, me) if repo is not None else ""
