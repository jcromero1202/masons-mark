"""Command-line entry point. Every hook-facing command fails open on an internal error."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from . import __version__
from . import ledger as L

USAGE = f"""\
masons-mark {__version__}: line-level ownership for several agent sessions in one git working tree

usage: masons-mark [-C <dir>] <command> [args]

commands:
  commit -m <msg> -- <paths>   commit only your own lines of the named paths
  status                       list other sessions and the files they have open lines in
  claim <path>...              take ownership of unattributed lines (your own shell edits)
  install [--force]            write the git hook shims; print the Claude Code settings
  hook                         agent hook entry: reads a Claude Code hook payload on stdin
  guard-staged                 pre-commit: refuse another live session's staged lines
  guard-amend [--parent-pid N] pre-commit: refuse amending a HEAD this session did not make
  settle                       post-commit: record the commit's owner and retire its credits

Session identity: MASONS_MARK_SESSION, else CODEX_SESSION_ID, else CLAUDE_CODE_SESSION_ID.
"""

HOOK_COMMANDS = {"hook", "guard-staged", "guard-amend", "settle"}


def _toplevel() -> Path | None:
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                         timeout=30)
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def _verdict(rc: int) -> int:
    """A guard's refusal is exit 1 plus the token `refuse` on stdout. The token is what
    lets the hook shim tell a refusal from an interpreter that exited 1 on its own."""
    if rc == L.EXIT_REFUSED:
        print("refuse")
    return rc


def _run(cmd: str, args: list[str]) -> int:
    if cmd == "hook":
        payload = json.loads(sys.stdin.read() or "{}")
        context = L.hook(payload)
        if context:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": payload.get("hook_event_name") or "PostToolUse",
                "additionalContext": context}}))
        return 0
    if cmd == "commit":
        from .commit import run
        return run(args)
    if cmd == "install":
        from .install import install
        unknown = [a for a in args if a != "--force"]
        if unknown:
            print(f"masons-mark install: unknown argument {unknown[0]}", file=sys.stderr)
            return 2
        return install(Path.cwd(), force="--force" in args)
    repo = _toplevel()
    if repo is None:
        if cmd in HOOK_COMMANDS:
            return 0
        print("masons-mark: not inside a git repository", file=sys.stderr)
        return 2
    me = L.current_session()
    if cmd == "guard-staged":
        return _verdict(L.guard_staged(repo, me))
    if cmd == "guard-amend":
        pid = None
        if args[:1] == ["--parent-pid"] and len(args) > 1:
            pid = int(args[1])
        if pid is not None and not L.parent_is_amend(pid):
            return 0
        return _verdict(L.guard_amend(repo, me))
    if cmd == "settle":
        if not L.is_off():
            L.record_commit(repo, me)
        return 0
    if cmd == "status":
        print(L.status(repo, me))
        return 0
    if cmd == "claim":
        if not me:
            print("masons-mark claim: no session identity. Set MASONS_MARK_SESSION (or run "
                  "inside an agent that exports CODEX_SESSION_ID or CLAUDE_CODE_SESSION_ID).",
                  file=sys.stderr)
            return 2
        if not args:
            print("masons-mark claim: name at least one path", file=sys.stderr)
            return 2
        for raw in args:
            full = (Path.cwd() / raw).resolve()
            try:
                rel = str(full.relative_to(repo.resolve()))
            except ValueError:
                print(f"masons-mark claim: {raw} is outside this repository", file=sys.stderr)
                return 2
            n = L.claim(repo, rel, me)
            print(f"masons-mark: {rel}: {n} unattributed line(s) now belong to "
                  f"{L.session_label(me)}")
        return 0
    print(USAGE, end="", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["-C"] and len(args) > 1:
        os.chdir(args[1])
        args = args[2:]
    if not args or args[0] in ("-h", "--help", "help"):
        print(USAGE, end="")
        return 0 if args else 2
    if args[0] == "--version":
        print(__version__)
        return 0
    cmd, rest = args[0], args[1:]
    try:
        return _run(cmd, rest)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - a hot-path hook must fail open
        if cmd in HOOK_COMMANDS:
            print(f"masons-mark {cmd}: skipped after internal error "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
            return 0
        print(f"masons-mark {cmd}: internal error {type(exc).__name__}: {exc}", file=sys.stderr)
        return 6 if cmd == "commit" else 2
