"""The words around a decision: who another session is, and what it said it was doing.

They are apart from every decision. Whoever decides writes its message with plain session ids, saves its
record and lets go of the lock. Only then does the message come here. `dress` asks a second process
(`masons_mark.lookup`), waits for it two seconds at most in the whole life of this one, and puts in what
it answered. Without an answer the message is as it was. Nothing here raises, and nothing is stored.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, TextIO

from . import ledger as L

LOOKUP = Path(__file__).with_name("lookup.py")
ANSWER_BYTES = 256 * 1024       # more than that is no answer
SECS = 2.0                      # for all questions of one process together
RUN_SECS = 6.0                  # each of the two questions that only `status` asks
NAME_CHARS, SAID_CHARS = 60, 120
_spent = 0.0
_agents: dict[str, str] = {}    # session -> its label


def is_off() -> bool:
    return (os.environ.get("MASONS_MARK_LABELS") or "").strip() == "0"


def one_line(text: object, limit: int) -> str:
    """Somebody else's words, fit to stand between double quotes in a message: one line, only
    printable characters, no double quote, at most `limit` long. Anything but a text is empty."""
    if not isinstance(text, str):
        return ""
    shown = "".join(c if c.isprintable() else " " for c in text[:limit * 4]).replace('"', "'")
    shown = " ".join(shown.split())
    return shown if len(shown) <= limit else shown[:limit - 3].rstrip() + "..."


def _ask(question: dict[str, Any], secs: float) -> list[dict]:
    """What the second process answers in this time."""
    helper = subprocess.Popen([sys.executable, "-I", str(LOOKUP)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        out = helper.communicate(json.dumps(question).encode(), timeout=secs)[0]
    except subprocess.TimeoutExpired as late:
        helper.kill()           # and not waited for: a process that waits for a disk may not end
        out = late.output or b""
    return [json.loads(line) for line in out[:ANSWER_BYTES].rpartition(b"\n")[0].splitlines()]


def dress(text: str, secs: float = SECS) -> str:
    """The message with names for the ids of other sessions, and behind a line that says who changed a file
    what that session said it was doing."""
    global _spent
    if not text or is_off() or L.is_held():
        return text
    began = time.monotonic()
    try:
        lines = text.split("\n")
        here = {plain: sid for plain, sid in L.NAMED.items() if sid and plain in text}
        wrote = [line for line in dict.fromkeys(lines) if line in L.WROTE]
        new = [sid for sid in here.values() if sid not in _agents]
        left, said = min(secs, SECS - _spent), {}
        if (new or wrote) and left > 0:
            for answer in _ask({"sessions": new, "changes": [L.WROTE[line] for line in wrote]}, left):
                if "session" in answer:
                    if answer["agent"] not in ("", "Claude Code", "Codex"):
                        raise ValueError(answer["agent"])
                    name = one_line(answer["name"], NAME_CHARS)
                    _agents[answer["session"]] = (answer["agent"] + " ").lstrip() + "session {}" + (f' ("{name}")' if name else "")
                elif quote := one_line(answer["said"], SAID_CHARS):
                    said[wrote[answer["change"]]] = f' It said: "{quote}"'
        if here:
            known = re.compile("(?<![\\w/'-])(?:" + "|".join(map(re.escape, sorted(here, key=len, reverse=True))) + ")(?![\\w/'-]|\\.\\w)")
            command = re.compile(re.escape(L.COMMAND) + r" (?![\w-]+: )|`git ")   # but not "masons-mark claim: ..."

            def named(line: str) -> str:
                paste = command.search(line)    # and what is there to be pasted stays as it is
                before, rest = (line[:paste.start()], line[paste.start():]) if paste else (line, "")
                before = known.sub(lambda m: _agents.get(here[m[0]], "session {}").replace("{}", m[0][len("session "):], 1), before)
                return before + rest + (("" if line.endswith(".") else ".") + said[line] if line in said else "")
            return "\n".join(map(named, lines))
    except Exception:  # noqa: BLE001 - see the text above
        pass
    finally:
        _spent += time.monotonic() - began
    return text


def open_sessions(secs: float = SECS) -> list[dict]:
    """The open sessions of Claude Code, with their names; none if that is not known in time."""
    global _spent
    began = time.monotonic()
    try:
        left = min(secs, SECS - _spent)
        return [s for s in _ask({"open": True}, left) if isinstance(s["session"], str) and isinstance(s["name"], str)
                and isinstance(s["derived"], bool)] if left > 0 and not is_off() else []
    except Exception:  # noqa: BLE001 - see the text above
        return []
    finally:
        _spent += time.monotonic() - began


def places(secs: float = RUN_SECS) -> list[dict]:
    """Where each open session of Claude Code works and which process it is; none if that is not known in time. Not for a hook."""
    try:
        return [s for s in _ask({"where": True}, secs) if isinstance(s["session"], str) and {"cwd", "pid", "started"} <= s.keys()]
    except Exception:  # noqa: BLE001 - see the text above
        return []


def running(sids: list[str], secs: float = RUN_SECS) -> dict[str, list[dict] | None]:
    """session -> the commands it is running; None if that is not known in time. Not for a hook: this may read long logs."""
    found: dict[str, list[dict] | None] = dict.fromkeys(sids)
    try:
        for answer in _ask({"running": sids}, secs):
            if answer["session"] in found and isinstance(answer["running"], list):
                found[answer["session"]] = [{"why": one_line(c["why"], SAID_CHARS), "from": float(c["from"]), "behind": c["behind"] is True,
                                             "sub": c["sub"] is True} for c in answer["running"]]
    except Exception:  # noqa: BLE001 - see the text above
        pass
    return found


class Dressed:
    """A stream whose messages are dressed. What is written while something is held (`ledger.held`)
    waits for the first write or `close` afterwards; a `flush` sends it at once, as it is. A message that
    cannot be written is no reason to fail: the answer of a guard is its exit code and the token, not this."""

    def __init__(self, stream: TextIO | None) -> None:
        self.stream, self.waiting = stream, ""

    def write(self, text: str) -> int:
        self.waiting += text
        if self.waiting.endswith("\n") and not L.is_held():
            self.close()
        return len(text)

    def flush(self) -> None:
        self.close()
        self._try("flush")

    def close(self) -> None:
        text, self.waiting = self.waiting, ""
        if text:
            self._try("write", dress(text))

    def _try(self, name: str, *given: str) -> None:
        try:
            if self.stream is not None:
                getattr(self.stream, name)(*given)
        except (OSError, ValueError):
            self.stream = None  # and never again: Python would try what is left at its end, and exit with 120

    def __getattr__(self, name: str) -> Any:
        return getattr(self.stream, name)
