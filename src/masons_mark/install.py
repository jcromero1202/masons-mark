"""Write (or remove) the git hook shims and print the Claude Code settings snippet."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

MARKER = "# masons-mark hook shim"
HOOKS = ("pre-commit", "post-commit", "post-rewrite")
BACKUP_SUFFIX = ".masons-mark-backup"
MODIFIED_SUFFIX = ".masons-mark-modified"
LEGACY_SUFFIX = ".masons-mark-0.1.0"   # a 0.1.0 shim, kept byte for byte
DIGEST_PREFIX = "# masons-mark digest: sha256:"


def default_command() -> list[str]:
    """How a hook should call masons-mark: the console script, else this interpreter."""
    exe = shutil.which("masons-mark")
    if exe:
        return [str(Path(exe).resolve())]
    # Isolated mode (-I) ignores PYTHONPATH and the current directory, so name the
    # package location explicitly. If it later moves, the import fails and the shim
    # fails open, because no refusal token is printed.
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    code = (f"import sys; sys.path.insert(0, {pkg_parent!r}); "
            "from masons_mark.cli import main; sys.exit(main())")
    return [sys.executable, "-I", "-c", code]


def _runner(cmd: list[str]) -> str:
    first = shlex.quote(cmd[0])
    call = shlex.join(cmd)
    return (
        "mm() {\n"
        f"  if [ -x {first} ]; then {call} \"$@\"\n"
        "  elif command -v masons-mark >/dev/null 2>&1; then masons-mark \"$@\"\n"
        "  else return 0\n"
        "  fi\n"
        "}\n"
    )


def _pre_commit_body(call: str) -> str:
    # `|| rc=$?` keeps a failing call from ending a hook that runs under `set -e`.
    return (
        f"rc=0; out=$({call} guard-amend --parent-pid \"$PPID\") || rc=$?\n"
        "if [ \"$rc\" -eq 1 ] && [ \"$out\" = refuse ]; then exit 1; fi\n"
        f"rc=0; out=$({call} guard-staged) || rc=$?\n"
        "if [ \"$rc\" -eq 1 ] && [ \"$out\" = refuse ]; then exit 1; fi\n"
    )


def shim_text(name: str, cmd: list[str]) -> str:
    head = (
        "#!/bin/sh\n"
        f"{MARKER} ({name}). Written by `masons-mark install`; remove with\n"
        "# `masons-mark uninstall`.\n"
        "# Fail-open: a commit is blocked only on exit status 1 AND the token `refuse`\n"
        "# on stdout, so a crash, a missing install or an import error never blocks.\n"
    )
    if name == "pre-commit":
        body = _pre_commit_body("mm") + "exit 0\n"
    elif name == "post-commit":
        body = "mm settle --parent-pid \"$PPID\" >/dev/null 2>&1 || true\nexit 0\n"
    else:
        body = "mm settle-rewrite \"$1\" >/dev/null 2>&1 || true\nexit 0\n"
    return _with_digest(head + _runner(cmd) + body)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _with_digest(text: str) -> str:
    """Record the shim's own hash on its second line, so an edit to it can be noticed
    (final review, finding 8): the marker alone says only who wrote it first."""
    first, rest = text.split("\n", 1)
    return f"{first}\n{DIGEST_PREFIX}{_digest(text)}\n{rest}"


def _state(target: Path) -> str:
    """"absent", "ours" (exactly as masons-mark wrote it), "modified" (written by
    masons-mark, then edited), "legacy" (written by 0.1.0, which recorded no digest, so
    whether it was edited cannot be told) or "foreign"."""
    if not (target.exists() or target.is_symlink()):
        return "absent"
    if target.is_symlink() or not target.is_file():
        return "foreign"
    text = target.read_text(errors="replace")
    if MARKER not in text:
        return "foreign"
    lines = text.splitlines(True)
    if len(lines) > 1 and lines[1].startswith(DIGEST_PREFIX):
        recorded = lines[1][len(DIGEST_PREFIX):].strip()
        return "ours" if recorded == _digest(lines[0] + "".join(lines[2:])) else "modified"
    if any(ln.startswith(DIGEST_PREFIX) for ln in lines):
        return "modified"  # a current shim with lines added above its hash (third re-review)
    # Second re-review, finding 5: a 0.1.0 shim may carry an edit that re-renders
    # cleanly (a wrapper in place of the command), so none is judged: each is kept.
    return "legacy"


def _set_aside_legacy(target: Path, verb: str) -> bool:
    """Move a 0.1.0 shim to `<hook>.masons-mark-0.1.0`. False (and nothing moved) when
    that name is taken: an earlier copy is never overwritten."""
    kept = target.with_name(target.name + LEGACY_SUFFIX)
    if kept.exists() or kept.is_symlink():
        print(f"masons-mark {verb}: {target} was written by masons-mark 0.1.0 and {kept} "
              "already exists,\n  so it was left in place. Move that file away and retry.",
              file=sys.stderr)
        return False
    os.rename(target, kept)
    print(f"masons-mark {verb}: kept the hook masons-mark 0.1.0 wrote as {kept}. If you had "
          "added\n  anything to it, copy that into your hook.", file=sys.stderr)
    return True


def hook_lines(name: str) -> str:
    """The lines to add to an existing hook that masons-mark should leave in place.
    Each line ends in a successful status, so appending them never fails your hook."""
    if name == "pre-commit":
        return _pre_commit_body("masons-mark").rstrip("\n")
    if name == "post-commit":
        return 'masons-mark settle --parent-pid "$PPID" >/dev/null 2>&1 || true'
    return 'masons-mark settle-rewrite "$1" >/dev/null 2>&1 || true'


def claude_settings(cmd: list[str] | None = None) -> dict:
    def entry(name: str) -> list[dict]:
        command = f"masons-mark {name}" if cmd is None else shlex.join([*cmd, name])
        return [{"type": "command", "command": command, "timeout": 20}]
    hooks = {
        **{event: [{"matcher": "Edit|Write|MultiEdit|Bash", "hooks": entry("hook")}]
           for event in ("PreToolUse", "PostToolUse", "PostToolUseFailure")},
        **{event: [{"hooks": entry("hook")}] for event in ("Stop", "SessionEnd")},
    }
    hooks["PreToolUse"].append({"matcher": "SendMessage", "hooks": entry("message-hook")})
    return {"hooks": hooks}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          timeout=30)


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _hooks_dir(repo: Path) -> tuple[Path, Path, Path] | None:
    top = _git(repo, "rev-parse", "--show-toplevel").stdout.strip()
    if not top:
        return None
    top_path = Path(top)
    raw = _git(top_path, "rev-parse", "--git-path", "hooks").stdout.strip()
    hooks_dir = Path(raw) if os.path.isabs(raw) else top_path / raw
    common = Path(_git(top_path, "rev-parse", "--git-common-dir").stdout.strip())
    common = common if common.is_absolute() else top_path / common
    return top_path, hooks_dir, common


def _ours(target: Path) -> bool:
    return _state(target) == "ours"


def _write_atomic(target: Path, text: str) -> None:
    """Replace `target` without following a symlink at that name."""
    tmp = target.with_name(f".{target.name}.masons-mark.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o755)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, target)


def install(repo: Path, *, force: bool = False, cmd: list[str] | None = None) -> int:
    found = _hooks_dir(repo)
    if found is None:
        print("masons-mark install: not inside a git repository", file=sys.stderr)
        return 2
    top_path, hooks_dir, common = found
    if not (_inside(hooks_dir, top_path) or _inside(hooks_dir, common)) and not force:
        print(f"masons-mark install: the hooks directory is {hooks_dir} (from core.hooksPath),\n"
              "  which is outside this repository. Writing there would affect every repository\n"
              "  that uses it. Add these lines to the hooks there, or re-run with --force:",
              file=sys.stderr)
        for name in HOOKS:
            print(f"\n  # {name}\n  " + hook_lines(name).replace("\n", "\n  "), file=sys.stderr)
        return 1
    cmd = cmd or default_command()
    hooks_dir.mkdir(parents=True, exist_ok=True)
    refused, edited, blocked = [], [], False
    for name in HOOKS:
        target = hooks_dir / name
        state = _state(target)
        if state == "legacy" and not _set_aside_legacy(target, "install"):
            blocked = True
            continue
        if state == "modified":
            if not force:
                edited.append(name)
                continue
            kept = target.with_name(name + MODIFIED_SUFFIX)
            if kept.exists() or kept.is_symlink():
                print(f"masons-mark install: {kept} already exists; not overwriting it. "
                      "Move it away and retry.", file=sys.stderr)
                return 1
            os.rename(target, kept)
            print(f"masons-mark install: kept your edited {name} as {kept}; copy your "
                  "additions into the new hook.", file=sys.stderr)
        elif state == "foreign":
            if not force:
                refused.append(name)
                continue
            backup = target.with_name(name + BACKUP_SUFFIX)
            if backup.exists() or backup.is_symlink():
                print(f"masons-mark install: {backup} already exists; not overwriting it. "
                      f"Move it away and retry.", file=sys.stderr)
                return 1
            os.rename(target, backup)  # a symlink is kept as a symlink, never followed
            print(f"masons-mark install: kept your old {name} as {backup}", file=sys.stderr)
        _write_atomic(target, shim_text(name, cmd))
        print(f"masons-mark install: wrote {target}")
    for name in edited:
        print(f"masons-mark install: {hooks_dir / name} was written by masons-mark and then "
              "edited, so it was not replaced.\n  Re-run with --force to install the new hook "
              f"(your edited copy is kept as {name}{MODIFIED_SUFFIX}),\n  then copy your "
              "additions into it.", file=sys.stderr)
    if blocked and not (refused or edited):
        return 1
    if refused or edited:
        for name in refused:
            print(f"masons-mark install: {hooks_dir / name} exists and was not written by "
                  "masons-mark.\n  Add these lines to it, or re-run with --force (your hook is "
                  f"kept as {name}{BACKUP_SUFFIX}):\n    "
                  + hook_lines(name).replace("\n", "\n    "), file=sys.stderr)
        return 1
    print("\nFor Claude Code, merge this into .claude/settings.json (or ~/.claude/settings.json):")
    print(json.dumps(claude_settings(cmd), indent=2))
    return 0


def uninstall(repo: Path, *, force: bool = False) -> int:
    """Remove the shims masons-mark wrote, putting back any hook they replaced. Hooks
    masons-mark did not write are left alone, and a hooks directory outside this
    repository (a shared core.hooksPath) needs --force. Ownership records are kept;
    the command says where they are."""
    found = _hooks_dir(repo)
    if found is None:
        print("masons-mark uninstall: not inside a git repository", file=sys.stderr)
        return 2
    top_path, hooks_dir, common = found
    if not (_inside(hooks_dir, top_path) or _inside(hooks_dir, common)) and not force:
        print(f"masons-mark uninstall: the hooks directory is {hooks_dir} (from core.hooksPath),\n"
              "  which is outside this repository and may serve other repositories too.\n"
              "  Nothing was removed. Re-run with --force to remove the hooks there anyway.",
              file=sys.stderr)
        return 1
    left_edited = False
    for name in HOOKS:
        target = hooks_dir / name
        backup = target.with_name(name + BACKUP_SUFFIX)
        state = _state(target)
        if state == "legacy":
            if not _set_aside_legacy(target, "uninstall"):
                left_edited = True
            elif backup.exists() or backup.is_symlink():
                os.rename(backup, target)
                print(f"masons-mark uninstall: restored your earlier {name}")
        elif state == "modified":
            left_edited = True
            print(f"masons-mark uninstall: left {target} in place: it was edited after "
                  "masons-mark wrote it.\n  Remove the masons-mark lines from it yourself"
                  + (f"; your earlier hook is in {backup}." if backup.exists() else "."),
                  file=sys.stderr)
        elif _ours(target):
            target.unlink()
            if backup.exists() or backup.is_symlink():
                os.rename(backup, target)
                print(f"masons-mark uninstall: restored your earlier {name}")
            else:
                print(f"masons-mark uninstall: removed {target}")
        elif target.exists():
            print(f"masons-mark uninstall: left {target} alone (not written by masons-mark; "
                  "remove any masons-mark lines from it yourself)")
    override = os.environ.get("MASONS_MARK_STATE_DIR")
    state = (Path(override) if override else common) / "masons-mark"
    print(f"masons-mark uninstall: ownership records are kept in {state}; that directory "
          "holds nothing else, so delete it to remove them. Remove the `masons-mark hook` and `masons-mark message-hook` entries "
          "from your agent settings (for Claude Code, .claude/settings.json) as well.")
    return 1 if left_edited else 0
