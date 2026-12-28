"""Command-line entry point. Every hook-facing command fails open on an internal error."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, others
from . import ledger as L
from . import turns as T
from .words import Dressed, dress

USAGE = f"""\
masons-mark {__version__}: line-level ownership for several agent sessions in one git working tree

usage: masons-mark [-C <dir>] <command> [args]

commands:
  commit -m <msg> -- <paths>   commit only your own lines of the named paths
  check --run <cmd> -- <paths> run a command on exactly what that commit would contain
  preview [--json]             show what that commit would contain, and who wrote it
  status                       list other sessions, their open files, and the commands that are running
  claim <path>...              take ownership of unattributed lines (your own shell edits)
  wait <path>...               return when it is this session's turn to change the files
  doctor [--json]              check that the hooks are in place
  repair                       finish a commit whose shared-index update was interrupted
  install [--force]            write the git hook shims; print the Claude Code settings
  uninstall [--force]          remove the git hook shims (restoring any hook they replaced)
  hook                         agent hook entry: reads a Claude Code hook payload on stdin
  message-hook                 the same for SendMessage: stops a message to the wrong session
  guard-staged                 pre-commit: refuse another live session's staged lines
  guard-amend [--parent-pid N] pre-commit: refuse amending a HEAD this session did not make
  settle [--parent-pid N]      post-commit: record the commit's owner and retire its credits
  settle-rewrite <kind>        post-rewrite: settle an amendment (old/new pairs on stdin)

Session identity: MASONS_MARK_SESSION, else the hook payload's session_id, else
CODEX_SESSION_ID, else CLAUDE_CODE_SESSION_ID.
"""

HOOK_SECS = 12                  # below the hook timeout: what is left of it goes to the wording
HOOK_COMMANDS = {"hook", "message-hook", "guard-staged", "guard-amend", "settle", "settle-rewrite"}
REWRITE_KINDS = ("amend", "rebase")

# Per-command usage. Every command answers -h/--help with its own entry and exits 0 BEFORE
# it reads the repository, stdin or any state (final review, finding 5: `settle --help`
# recorded the caller as the owner of HEAD, `repair --help` ran recovery).
COMMAND_HELP = {
    "status": ("status", "List the other sessions, the files they have open lines in, and the shell commands of every\nsession in this working tree that have not ended (ten each at most)."),
    "claim": ("claim [--from <id-prefix>] [--] <path>...",
              "Take ownership of the unattributed lines (edits no hook saw, such as your own\n"
              "shell edits) in the named files. Every path is checked before any is claimed:\n"
              "it must be a file inside this repository, existing or a tracked deletion, and\n"
              "not ignored. Use -- before a file name that starts with a dash.\n"
              "Afterwards other sessions can change the file with the edit tool. When another open\n"
              "session changed the file through the shell, the claim is recorded but exits 1, and\n"
              "that session keeps its turn; --from <id-prefix> takes its change over on purpose."),
    "wait": ("wait [--alone] [--timeout <seconds>] [--] <path>...",
             "Return when this session may change the files; run it in the background. Exit 0:\n"
             "your turn. 3: waiting would not end, and the text says what to do instead. 4: the\n"
             "other session still has the file, after an hour or --timeout. --alone waits until\n"
             "the files can be changed through the shell, not only with the edit tool."),
    "preview": ("preview [--json] [--session <id>] [--leave-out <path>]...",
                "Show what `commit` would record for this session (or the one named) if it named all its files: every change,\n"
                "who wrote it, and what would stop it. Commits nothing and changes no record. Exit 0: it would go through.\n"
                "3: nothing to commit. 5: it would be refused. 4: no answer. It ignores MASONS_MARK_ADOPT and its kind."),
    "doctor": ("doctor [--json]",
               "Check that the git hooks run and that the settings of Claude Code and Codex report the start and the end of\n"
               "edits. Changes nothing. Exit 0: no problem found; it says so when something cannot be seen from here. 1: a problem."),
    "repair": ("repair", "Finish a commit whose shared-index update was interrupted."),
    "install": ("install [--force]",
                "Write the git hook shims and print the Claude Code settings. A hook masons-mark\n"
                "did not write, or a shim edited since, is left alone; --force replaces it and\n"
                "keeps the old file (<hook>.masons-mark-backup, or .masons-mark-modified)."),
    "uninstall": ("uninstall [--force]",
                  "Remove the git hook shims, restoring any hook they replaced. A shim edited\n"
                  "since it was written is left in place and named (exit 1)."),
    "hook": ("hook < payload.json", "Agent hook entry: reads one Claude Code hook payload on stdin."),
    "message-hook": ("message-hook < payload.json",
                     "Claude Code hook for SendMessage: stops a message that would reach the wrong session."),
    "guard-staged": ("guard-staged", "pre-commit: refuse another live session's staged lines."),
    "guard-amend": ("guard-amend [--parent-pid N]",
                    "pre-commit: refuse amending a HEAD this session did not make."),
    "settle": ("settle [--parent-pid N]",
               "post-commit: record the commit's owner and retire its credits."),
    "settle-rewrite": ("settle-rewrite amend|rebase < pairs",
                       "post-rewrite: settle an amendment from the old/new commit pairs on stdin."),
}


class Usage(Exception):
    """A command line that cannot run: exit 2 before anything is read or written."""


def _help(cmd: str) -> str:
    usage, text = COMMAND_HELP[cmd]
    return f"usage: masons-mark {usage}\n\n{text}\n"


def parse(cmd: str, args: list[str]) -> dict:
    """Validate one command's whole argument list. Returns {"help": True} for -h/--help."""
    if cmd not in COMMAND_HELP:
        if cmd == "adopt":
            raise Usage("adopt is not a command. Adopt another session's lines on purpose with "
                        "MASONS_MARK_ADOPT=<session-id-prefix> on the commit.")
        raise Usage(f"unknown command {cmd!r}")
    options = args[:args.index("--")] if "--" in args else args
    if "-h" in options or "--help" in options:
        return {"help": True}
    if cmd in ("status", "repair", "hook", "message-hook", "guard-staged"):
        if args:
            raise Usage(f"{cmd} takes no arguments (got {args[0]!r})")
        return {}
    if cmd == "doctor":
        if args not in ([], ["--json"]):
            raise Usage(f"takes only --json (got {' '.join(args)!r})")
        return {"json": bool(args)}
    if cmd == "preview":
        found: dict = {"json": False, "session": "", "leave_out": []}
        rest = list(args)
        while rest:
            arg = rest.pop(0)
            if arg == "--json":
                found["json"] = True
            elif arg in ("--session", "--leave-out"):
                if not rest or not rest[0]:
                    raise Usage(f"{arg} needs a value")
                value = rest.pop(0)
                if arg == "--session":
                    found["session"] = value
                else:
                    found["leave_out"].append(value)
            else:
                raise Usage(f"unknown argument {arg!r}")
        return found
    if cmd in ("install", "uninstall"):
        unknown = [a for a in args if a != "--force"]
        if unknown:
            raise Usage(f"unknown argument {unknown[0]!r}")
        return {"force": bool(args)}
    if cmd in ("guard-amend", "settle"):
        if not args:
            return {"pid": None}
        if (len(args) == 2 and args[0] == "--parent-pid" and args[1].isascii()
                and args[1].isdigit() and int(args[1]) > 0):
            return {"pid": int(args[1])}
        raise Usage("expects at most --parent-pid <positive process id>")
    if cmd == "settle-rewrite":
        if len(args) != 1 or args[0] not in REWRITE_KINDS:
            raise Usage(f"expects exactly one rewrite kind: {' or '.join(REWRITE_KINDS)}")
        return {"kind": args[0]}
    # claim, wait
    paths, literal, rest = [], False, list(args)
    opts: dict = {"source": ""} if cmd == "claim" else {"alone": False, "limit": T.WAIT_SECS}
    while rest:
        arg = rest.pop(0)
        if arg == "--" and not literal:
            literal = True
        elif cmd == "claim" and arg == "--from" and not literal:
            opts["source"] = rest.pop(0) if rest else ""
            if not opts["source"]:
                raise Usage(f"--from needs the other session's id, or at least its first {T.MIN_PREFIX} characters")
        elif cmd == "wait" and arg == "--alone" and not literal:
            opts["alone"] = True
        elif cmd == "wait" and arg == "--timeout" and not literal:
            value = rest.pop(0) if rest else ""
            if not (value.isascii() and value.isdigit() and int(value) > 0):
                raise Usage("--timeout needs a number of seconds")
            opts["limit"] = int(value)
        elif arg.startswith("-") and not literal:
            raise Usage(f"unknown option {arg!r} (put -- before a file name that starts with a dash)")
        else:
            paths.append(arg)
    if not paths:
        raise Usage("name at least one path")
    return {**opts, "paths": paths}


def _toplevel() -> Path | None:
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True,
                         timeout=30)
    top = L._dec(out.stdout).strip("\n")
    return Path(top) if out.returncode == 0 and top else None


def _verdict(rc: int) -> int:
    """A guard's refusal is exit 1 plus the token `refuse` on stdout. The token is what
    lets the hook shim tell a refusal from an interpreter that exited 1 on its own. The reasons
    wait until it is out (`ledger.held`): they may not fit, or take long."""
    if rc == L.EXIT_REFUSED:
        print("refuse", flush=True)
    return rc


def _inside(repo: Path, raw: str) -> str:
    """The repository-relative path for `raw`, or Usage when it names no file of this repository."""
    rel = os.path.relpath(os.path.normpath(os.path.join(os.path.realpath(Path.cwd()), raw)),
                          os.path.realpath(repo))
    if rel in (".", "..") or rel.startswith(".." + os.sep):
        raise Usage(f"{raw} is not a file inside this repository")
    if rel == ".git" or rel.startswith(".git" + os.sep):
        raise Usage(f"{raw} is repository metadata, not a working-tree file")
    if (repo / rel).is_dir():
        raise Usage(f"{raw} is a directory; name the files")
    return rel


def _claimable(repo: Path, raw: str) -> str:
    """The repository-relative path for `raw`, or Usage naming why it cannot be claimed."""
    rel = _inside(repo, raw)
    full = repo / rel
    tracked = L._git(repo, "ls-files", "--error-unmatch", "--", rel).returncode == 0 or \
        L._git(repo, "cat-file", "-e", f"HEAD:{rel}").returncode == 0
    if not full.exists() and not full.is_symlink() and not tracked:
        raise Usage(f"{raw} does not exist and is not a tracked deletion")
    if not tracked:
        # Re-review, finding 6: check-ignore refuses literal pathspecs (exit 128), which
        # read as "not ignored". Ask it plainly, and treat anything but a yes/no as a no-go.
        env = {k: v for k, v in os.environ.items() if k != "GIT_LITERAL_PATHSPECS"}
        ignored = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", "--", rel],
                                 capture_output=True, env=env, timeout=30).returncode
        if ignored == 0:
            raise Usage(f"{raw} is gitignored")
        if ignored != 1:
            raise Usage(f"could not check whether git ignores {raw}")
    return rel


def _turns_event(payload: dict) -> tuple[str, str]:
    """Turn-taking fails on its own: the ledger's part of the hook goes on without it."""
    try:
        return T.hook(payload)
    except Exception as exc:  # noqa: BLE001 - a hook must not stop work
        print(f"masons-mark hook: turn-taking skipped after internal error "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return "", ""


def _message_hook(payload: dict) -> int:
    """The check of a message to another session. An entry point of its own: to `hook`, such a call is any
    other call, which shows that the session is alive."""
    refusal = ""
    with contextlib.suppress(Exception):
        refusal = others.check(payload, HOOK_SECS)
    if refusal:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": refusal}}))
    return 0


def _agent_hook(payload: dict) -> int:
    event, end = payload.get("hook_event_name") or "", time.monotonic() + HOOK_SECS
    # Turns decide first: a refused edit must not be recorded as an open one.
    refusal, _ = _turns_event(payload) if event == "PreToolUse" else ("", "")
    if refusal:
        with contextlib.suppress(OSError, RuntimeError):
            T.still_here(payload)
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": event, "permissionDecision": "deny",
            "permissionDecisionReason": dress(refusal, end - time.monotonic())}}))
        return 0
    context = L.hook(payload) if event not in ("Stop", "SessionEnd") else None
    if event != "PreToolUse":
        _, note = _turns_event(payload)
        context = "\n".join(filter(None, [context, note]))
    if not context:             # what is known already does not wait for news; that is told next time
        with contextlib.suppress(Exception):
            context = others.note(payload, end - time.monotonic())
    if context:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": event or "PostToolUse", "additionalContext": dress(context, end - time.monotonic())}}))
    return 0


def _run(cmd: str, args: list[str], opts: dict) -> int:
    if cmd == "hook":
        return _agent_hook(json.loads(sys.stdin.read() or "{}"))
    if cmd == "message-hook":
        return _message_hook(json.loads(sys.stdin.read() or "{}"))
    if cmd == "commit":
        from .commit import run
        return run(args)
    if cmd == "check":
        from .check import run
        return run(args)
    if cmd in ("install", "uninstall"):
        from .install import install, uninstall
        if cmd == "uninstall":
            return uninstall(Path.cwd(), force=opts["force"])
        return install(Path.cwd(), force=opts["force"])
    repo = _toplevel()
    if repo is None:
        if cmd in HOOK_COMMANDS:
            return 0
        print("masons-mark: not inside a git repository", file=sys.stderr)
        return 2
    me = L.current_session()
    if cmd == "guard-staged":
        with L.held():
            code = L.guard_staged(repo, me)
            if code == 0:
                try:
                    code = T.guard_staged(repo, me)
                except Exception as exc:  # noqa: BLE001 - the ledger's own verdict stands
                    print(f"masons-mark guard-staged: turn-taking skipped after internal error "
                          f"{type(exc).__name__}: {exc}", file=sys.stderr)
            return _verdict(code)
    if cmd == "guard-amend":
        pid = opts["pid"]
        if pid is not None and not L.parent_is_amend(pid):
            return 0
        with L.held():
            return _verdict(L.guard_amend(repo, me))
    if cmd == "settle":
        if not L.is_off():
            pid = opts["pid"]
            L.record_commit(repo, me, amend=pid is not None and L.parent_is_amend(pid))
        return 0
    if cmd == "settle-rewrite":
        if not L.is_off():
            L.settle_rewrite(repo, me, opts["kind"], sys.stdin.read())
        return 0
    if cmd == "repair":
        from .commit import _lock, lock_wait_secs
        lock = _lock(repo)
        if lock is None:
            print(f"masons-mark repair: a commit held the lock for {lock_wait_secs()} s; retry.",
                  file=sys.stderr)
            return 1
        try:
            with L.held():
                rc = L.repair_inflight(repo)
        finally:
            lock.close()
        if rc != 0:
            print("masons-mark repair: a commit is still unfinished (see above).",
                  file=sys.stderr)
            return 1
        print("masons-mark repair: nothing is left unfinished.")
        return 0
    if cmd == "doctor":
        from . import doctor
        found = doctor.look(repo)
        print(json.dumps(found) if opts["json"] else doctor.report(found))
        return int(found["state"] == doctor.FAULT)
    if cmd == "preview":
        from . import preview
        found = preview.answer(repo, opts["session"] or me or "", [_inside(repo, p) for p in opts["leave_out"]], short=bool(opts["session"]))
        print(json.dumps(found) if opts["json"] else dress(preview.report(found)))
        return preview.CODES.get(found["state"], 4)
    if cmd == "status":
        print(dress(L.status(repo, me)))
        try:
            if turns := T.status(repo, me):
                print(dress(turns))
        except Exception as exc:  # noqa: BLE001 - the ledger's own report stands
            print(f"masons-mark status: turn-taking skipped after internal error "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
        try:
            if work := others.running(repo, me):
                print(work)
        except Exception as exc:  # noqa: BLE001 - what stands above stays
            print(f"masons-mark status: running commands not known after internal error "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 0
    if cmd in ("claim", "wait"):
        if not me:
            print(f"masons-mark {cmd}: no session identity. Set MASONS_MARK_SESSION (or run "
                  "inside an agent that exports CODEX_SESSION_ID or CLAUDE_CODE_SESSION_ID).",
                  file=sys.stderr)
            return 2
        if cmd == "wait":
            code, text = T.wait(repo, [_inside(repo, raw) for raw in opts["paths"]], me,
                                alone=opts["alone"], limit=opts["limit"])
            print(dress(text))
            return code
        rels = [_claimable(repo, raw) for raw in opts["paths"]]   # all checked before any claim
        total, refused = 0, False
        for rel in rels:
            problem, (added, removed), settled = T.claim(repo, rel, me, opts["source"])
            if problem:
                print(f"masons-mark claim: {problem}", file=sys.stderr)
                refused = True
                continue
            total += added + removed + settled
            print(dress(f"masons-mark: {rel}: {added} added and {removed} removed unattributed line(s) "
                        f"now belong to {L.session_label(me)}"))
        if refused:
            return 1
        if not total:
            print("masons-mark claim: nothing to claim (no unattributed or contested lines).",
                  file=sys.stderr)
            return 3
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
    if cmd in ("commit", "check"):
        opts: dict = {}          # these parse their own arguments, help included
    else:
        try:
            opts = parse(cmd, rest)
        except Usage as exc:
            print(f"masons-mark {cmd}: {exc}", file=sys.stderr)
            if cmd in COMMAND_HELP:
                print(_help(cmd).split("\n", 1)[0], file=sys.stderr)
            else:
                print(USAGE, end="", file=sys.stderr)
            return 2
        if opts.get("help"):
            print(_help(cmd), end="")
            return 0
    sys.stderr = Dressed(sys.stderr)
    with contextlib.suppress(AttributeError, ValueError):   # a name the terminal cannot show is no reason to fail
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        return _run(cmd, rest, opts)
    except Usage as exc:
        print(f"masons-mark {cmd}: {exc}", file=sys.stderr)
        return 2
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - a hot-path hook must fail open
        if cmd in HOOK_COMMANDS:
            print(f"masons-mark {cmd}: skipped after internal error "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
            return 0
        print(f"masons-mark {cmd}: internal error {type(exc).__name__}: {exc}", file=sys.stderr)
        return 6 if cmd == "commit" else 2
    finally:
        sys.stderr.close()
        sys.stderr = sys.stderr.stream
