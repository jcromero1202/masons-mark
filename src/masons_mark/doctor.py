"""Is Mason's Mark being told what happens in this repository? Looks only; runs no hook and changes nothing.

Three answers, never two: it works, it does not, or that cannot be seen from here. A hook of your own may call Mason's Mark
in a way that no reading of it proves, so it is "not known", never "ok"."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
from pathlib import Path

from . import check as K
from . import install as I
from . import ledger as L

OK, FAULT, UNKNOWN = "ok", "fault", "unknown"
MAX_SETTINGS = 4 * 1024 * 1024
#: What each report is for: without the first an edit cannot be told from what was there already.
EVENTS = {"PreToolUse": "the start of an edit", "PostToolUse": "the end of an edit"}
#: The tools that edit files, by agent. ALSO: may be left out, but not in one of the two events alone.
EDITS = {"Claude Code": {"Edit", "Write"}, "Codex": {"apply_patch"}}
ALSO = {"Claude Code": {"MultiEdit", "Bash"}, "Codex": {"Bash"}}
#: All that a plain hook has. With anything else, such as a condition, it may not run for every call.
PLAIN = {"type", "command", "timeout", "statusMessage"}


def _shim_runs(text: str) -> bool:
    """A shim that cannot find the tool lets every commit through, without a word."""
    named = re.search(r"^\s*if \[ -x (.+) \]; then ", text, re.M)
    first = ""
    if named:
        with contextlib.suppress(ValueError, IndexError):
            first = shlex.split(named[1])[0]
    return bool(first and os.access(first, os.X_OK)) or shutil.which("masons-mark") is not None


def git_hooks(repo: Path) -> dict[str, str]:
    """hook -> "ok", "missing", "broken" (there, and does nothing) or "unverified" (not written by us, or changed since)."""
    found = I._hooks_dir(repo)
    if found is None:
        return dict.fromkeys(I.HOOKS, "missing")
    out = {}
    for name in I.HOOKS:
        target = found[1] / name
        state = I._state(target)
        if state == "absent":
            out[name] = "missing"
        elif not os.access(target, os.X_OK):
            out[name] = "broken"
        elif state == "ours":
            text = target.read_text(errors="replace")
            out[name] = "ok" if f"{I.MARKER} ({name})" in text and _shim_runs(text) else "broken"
        else:
            out[name] = "unverified"
    return out


def _settings(repo: Path) -> dict[str, tuple[Path, ...]]:
    home = Path.home()
    return {"Claude Code": (repo / ".claude/settings.json", repo / ".claude/settings.local.json", home / ".claude/settings.json"),
            "Codex": (repo / ".codex/hooks.json", home / ".codex/hooks.json")}


def _covers(matcher: object, tool: str) -> bool | None:
    """Does a hook with this matcher run for the tool? None: that depends on how the agent reads it."""
    if matcher in (None, "", "*"):
        return True
    if not isinstance(matcher, str):
        return False
    if re.fullmatch(r"[\w|]+", matcher):
        return tool in matcher.split("|")
    with contextlib.suppress(re.error):
        return True if re.fullmatch(matcher, tool) else None if re.search(matcher, tool) else False
    return None


def _words(command: str) -> list[str] | None:
    """The words of one plain command; None when the shell would do more with it than run it."""
    reader = shlex.shlex(command.strip(), posix=True, punctuation_chars=True)
    reader.whitespace_split, reader.commenters = True, ""
    try:
        words = list(reader)
    except ValueError:
        return None
    # A line break ends a command. Of an operator without quotes the reader makes a word of its own, which no form below has.
    return None if "\n" in command.strip() or any(set(word) & set("$`*?[") for word in words) else words


def _calls(hook: dict) -> bool | None:
    """True: its command is `masons-mark hook`, in a form that we know, and nothing else. False: that, with a program that is not there.
    None: anything else. It may call Mason's Mark, print its name, or have nothing to do with it."""
    words = _words(hook["command"]) if hook.get("type") == "command" and isinstance(hook.get("command"), str) else None
    if not words or words.pop() != "hook":
        return None
    name = os.path.basename(words[0]) if words else ""
    python = re.fullmatch(r"python[\d.]*(\.exe)?", name) and (words[1:] == ["-m", "masons_mark"] or words[1:3] == ["-I", "-c"] and len(words) == 4 and re.fullmatch(
        r"import sys; sys\.path\.insert\(0, '[^']*'\); from masons_mark\.cli import main; sys\.exit\(main\(\)\)", words[3]))
    if not (python or words[-1:] == ["masons-mark"] and words[:-1] in (["uvx"], ["uv", "run"], ["pipx", "run"]) or len(words) == 1 and name == "masons-mark"):
        return None
    program = os.path.expanduser(words[0])
    if "/" in program and not os.path.isabs(program):       # where that leads depends on the folder or on a variable of the agent
        return None
    return "/" not in program or os.access(program, os.X_OK)


def agents(repo: Path) -> dict[str, str]:
    """agent -> "ok", "ends_only", "starts_only", "partial" (an edit tool is left out), "broken" (the program it names is not there), "off" (all
    hooks are switched off), "unreadable" (a settings file that is no valid JSON: an agent may then run no hook at all), "unverified" (one half
    may be reported by a script of your own, or the hook has a condition) or "not_seen" (not used here, or told only through such a script)."""
    return {agent: _reports(paths, EDITS[agent], ALSO[agent]) for agent, paths in _settings(repo).items()}


def _reports(paths: tuple[Path, ...], edits: set[str], also: set[str]) -> str:
    sure: dict[str, set[str]] = {event: set() for event in EVENTS}
    maybe: dict[str, set[str]] = {event: set() for event in EVENTS}
    sometimes: set[str] = set()       # tools with a hook of ours that has a condition
    tools, broken, off = {*edits, *also}, False, False
    try:
        for path in paths:
            if not path.is_file():
                continue
            if path.stat().st_size > MAX_SETTINGS:
                return "unreadable"
            settings = json.loads(path.read_text(encoding="utf-8"))
            off = off or settings.get("disableAllHooks") is True
            for event, groups in settings.get("hooks", {}).items():
                for group in groups:
                    for hook in group.get("hooks", ()):
                        if event not in EVENTS:
                            continue
                        calls = _calls(hook)
                        if calls is not None and not set(hook) <= PLAIN:
                            sometimes |= {tool for tool in tools if _covers(group.get("matcher"), tool) is not False}
                            calls = None
                        for tool in tools:
                            covers = _covers(group.get("matcher"), tool)
                            if covers and calls:
                                sure[event].add(tool)
                            elif covers is not False and calls is not False:
                                maybe[event].add(tool)
                            broken = broken or covers is not False and calls is False
    except (OSError, ValueError, AttributeError, TypeError):
        return "unreadable"
    starts, ends = sure["PreToolUse"], sure["PostToolUse"]
    if broken or off and starts | ends:
        return "broken" if broken else "off"
    if not starts | ends:
        return "unverified" if sometimes else "not_seen"
    for state, lost, may in (("ends_only", ends - starts, maybe["PreToolUse"]), ("starts_only", starts - ends, maybe["PostToolUse"]),
                             ("partial", edits - starts - ends, maybe["PreToolUse"] | maybe["PostToolUse"])):
        if lost:
            return state if lost - may else "unverified"
    return "unverified" if sometimes - (starts & ends) else "ok"


def unstarted(repo: Path) -> list[str]:
    """Files with lines at the end of an edit that no start was reported of: the proof that a report got lost."""
    if not L.state_root(repo).is_dir():
        return []
    with K._variable("GIT_OPTIONAL_LOCKS", "0"):      # else `git status` writes a refreshed index
        dirty = sorted(L.dirty_paths(repo)[0])
    records = {rel: L._record(repo, rel) for rel in dirty if L.has_state(repo, rel)}
    return [rel for rel, record in records.items() if L._doubts(record, record.get("lines") or {})]


def look(repo: Path) -> dict:
    """{"state": the worst answer, "checks": [{"what", "state", "text"}]}"""
    checks: list[dict] = []

    def add(what: str, state: str, text: str) -> None:
        checks.append({"what": what, "state": state, "text": text})

    for name, state in git_hooks(repo).items():
        add(f"git hook {name}", {"ok": OK, "unverified": UNKNOWN}.get(state, FAULT), {
            "ok": "in place",
            "missing": "missing. Run `masons-mark install`",
            "broken": "there, but it cannot run, does not find masons-mark, or is the one for another hook, so it does nothing. Run `masons-mark install`",
            "unverified": "a hook of your own, or changed since the install. Whether it calls masons-mark is not known; "
                          "`masons-mark install` prints the lines it needs"}[state])
    found = agents(repo)
    for agent, state in found.items():
        if state == "not_seen" and any(s != "not_seen" for s in found.values()):
            add(agent, UNKNOWN, "no masons-mark hook in its settings. That is right if you do not use it here")
            continue
        add(agent, {"ok": OK, "not_seen": UNKNOWN, "unverified": UNKNOWN}.get(state, FAULT), {
            "ok": "its settings report the start and the end of edits",
            "ends_only": "its settings report only the end of edits, so lines of somebody else can be taken for its own. Add the PreToolUse hook; "
                         "`masons-mark install` prints the settings",
            "starts_only": "its settings report only the start of edits, so its lines have no author. Add the PostToolUse hook; "
                           "`masons-mark install` prints the settings",
            "partial": "its settings leave out a tool that edits files, so lines of those edits have no author. `masons-mark install` prints the settings",
            "broken": "its settings name a masons-mark that is not there. `masons-mark install` prints the settings",
            "off": "its settings switch all hooks off (`disableAllHooks`)",
            "unverified": "for some tools its settings report only the start or the end of a call, unless a hook of your own reports the other. Not known",
            "unreadable": "a settings file cannot be read as JSON. An agent may skip such a file, with every hook in it",
            "not_seen": "no masons-mark hook in its settings. Not known if you do not use it here, or call masons-mark from a script of your own"}[state])
    for rel in unstarted(repo)[:10]:
        add(rel, FAULT, "holds lines of an edit whose start was not reported: a hook failed, or was not there yet")
    states = {c["state"] for c in checks}
    return {"state": FAULT if FAULT in states else UNKNOWN if UNKNOWN in states else OK, "checks": checks}


def report(answer: dict) -> str:
    mark = {OK: "ok       ", FAULT: "PROBLEM  ", UNKNOWN: "not known"}
    lines = [f"{mark[c['state']]}  {c['what']}: {c['text']}." for c in answer["checks"]]
    lines.append({OK: "masons-mark doctor: everything it can see from here is in place.",
                  UNKNOWN: "masons-mark doctor: no problem found, but not everything can be seen from here.",
                  FAULT: "masons-mark doctor: something is not in place; see above."}[answer["state"]])
    return "\n".join(lines)
