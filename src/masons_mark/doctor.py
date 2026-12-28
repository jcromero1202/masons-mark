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
            out[name] = "ok" if _shim_runs(target.read_text(errors="replace")) else "broken"
        else:
            out[name] = "unverified"
    return out


def _settings(repo: Path) -> dict[str, tuple[Path, ...]]:
    home = Path.home()
    return {"Claude Code": (repo / ".claude/settings.json", repo / ".claude/settings.local.json", home / ".claude/settings.json"),
            "Codex": (repo / ".codex/hooks.json", home / ".codex/hooks.json")}


def _edits(agent: str, matcher: object) -> bool:
    """Does this matcher cover the agent's edit tool?"""
    tool = "Edit" if agent == "Claude Code" else "apply_patch"
    if matcher in (None, "", "*"):
        return True
    with contextlib.suppress(re.error, TypeError):
        return re.fullmatch(matcher, tool) is not None
    return False


def agents(repo: Path) -> dict[str, str]:
    """agent -> "ok", "ends_only", "starts_only", "unreadable" (a settings file that is no valid JSON: an agent may then run
    no hook at all) or "not_seen" (not used here, or told through a script of your own)."""
    out = {}
    for agent, paths in _settings(repo).items():
        seen, unreadable = set(), False
        for path in paths:
            try:
                if not path.is_file():
                    continue
                if path.stat().st_size > MAX_SETTINGS:
                    raise ValueError("too large")
                events = json.loads(path.read_text(encoding="utf-8")).get("hooks", {})
                for event, groups in events.items():
                    for group in groups:
                        if _edits(agent, group.get("matcher")) and any(
                                re.search(r"masons[-_]mark\S*\s+hook\b", str(h.get("command", ""))) for h in group.get("hooks", ())):
                            seen.add(event)
            except (OSError, ValueError, AttributeError, TypeError):
                unreadable = True
        told = set(EVENTS) & seen
        out[agent] = "unreadable" if unreadable else "ok" if len(told) == 2 else "not_seen" if not told else (
            "ends_only" if "PostToolUse" in told else "starts_only")
    return out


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
            "broken": "there, but it cannot run or does not find masons-mark, so it does nothing. Run `masons-mark install`",
            "unverified": "a hook of your own, or changed since the install. Whether it calls masons-mark is not known; "
                          "`masons-mark install` prints the lines it needs"}[state])
    found = agents(repo)
    for agent, state in found.items():
        if state == "not_seen" and any(s != "not_seen" for s in found.values()):
            add(agent, UNKNOWN, "no masons-mark hook in its settings. That is right if you do not use it here")
            continue
        add(agent, {"ok": OK, "not_seen": UNKNOWN}.get(state, FAULT), {
            "ok": "its settings report the start and the end of edits",
            "ends_only": "its settings report only the end of edits, so lines of somebody else can be taken for its own. Add the PreToolUse hook; "
                         "`masons-mark install` prints the settings",
            "starts_only": "its settings report only the start of edits, so its lines have no author. Add the PostToolUse hook; "
                           "`masons-mark install` prints the settings",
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
