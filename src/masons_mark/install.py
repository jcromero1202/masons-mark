"""Write the git hook shims and print the Claude Code settings snippet."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

MARKER = "# masons-mark hook shim"
HOOKS = ("pre-commit", "post-commit")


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


def shim_text(name: str, cmd: list[str]) -> str:
    head = (
        "#!/bin/sh\n"
        f"{MARKER} ({name}). Written by `masons-mark install`; safe to delete.\n"
        "# Fail-open: a commit is blocked only on exit status 1 AND the token `refuse`\n"
        "# on stdout, so a crash, a missing install or an import error never blocks.\n"
    )
    if name == "pre-commit":
        body = (
            "out=$(mm guard-amend --parent-pid \"$PPID\"); rc=$?\n"
            "[ \"$rc\" -eq 1 ] && [ \"$out\" = refuse ] && exit 1\n"
            "out=$(mm guard-staged); rc=$?\n"
            "[ \"$rc\" -eq 1 ] && [ \"$out\" = refuse ] && exit 1\n"
            "exit 0\n"
        )
    else:
        body = "mm settle >/dev/null 2>&1 || true\nexit 0\n"
    return head + _runner(cmd) + body


def hook_lines(name: str) -> str:
    """The lines to add to an existing hook that masons-mark should leave in place."""
    if name == "pre-commit":
        return ('out=$(masons-mark guard-amend --parent-pid "$PPID"); rc=$?; '
                '[ "$rc" -eq 1 ] && [ "$out" = refuse ] && exit 1\n'
                'out=$(masons-mark guard-staged); rc=$?; '
                '[ "$rc" -eq 1 ] && [ "$out" = refuse ] && exit 1')
    return "masons-mark settle >/dev/null 2>&1 || true"


def claude_settings(cmd: list[str] | None = None) -> dict:
    hook_cmd = "masons-mark hook" if cmd is None else shlex.join([*cmd, "hook"])
    entry = {"type": "command", "command": hook_cmd, "timeout": 10}
    return {
        "hooks": {
            "PreToolUse": [{"matcher": "Edit|Write|MultiEdit", "hooks": [entry]}],
            "PostToolUse": [{"matcher": "Edit|Write|MultiEdit|Bash", "hooks": [entry]}],
        }
    }


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          timeout=30)


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def install(repo: Path, *, force: bool = False, cmd: list[str] | None = None) -> int:
    top = _git(repo, "rev-parse", "--show-toplevel").stdout.strip()
    if not top:
        print("masons-mark install: not inside a git repository", file=sys.stderr)
        return 2
    top_path = Path(top)
    raw = _git(top_path, "rev-parse", "--git-path", "hooks").stdout.strip()
    hooks_dir = Path(raw) if os.path.isabs(raw) else top_path / raw
    common = Path(_git(top_path, "rev-parse", "--git-common-dir").stdout.strip())
    common = common if common.is_absolute() else top_path / common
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
    refused = []
    for name in HOOKS:
        target = hooks_dir / name
        if target.exists() and MARKER not in target.read_text(errors="replace"):
            if not force:
                refused.append(name)
                continue
            backup = target.with_name(name + ".masons-mark-backup")
            shutil.copy2(target, backup)
            print(f"masons-mark install: kept your old {name} as {backup}", file=sys.stderr)
        target.write_text(shim_text(name, cmd))
        target.chmod(0o755)
        print(f"masons-mark install: wrote {target}")
    if refused:
        for name in refused:
            print(f"masons-mark install: {hooks_dir / name} exists and was not written by "
                  "masons-mark.\n  Add these lines to it, or re-run with --force (your hook is "
                  f"kept as {name}.masons-mark-backup):\n    "
                  + hook_lines(name).replace("\n", "\n    "), file=sys.stderr)
        return 1
    print("\nFor Claude Code, merge this into .claude/settings.json (or ~/.claude/settings.json):")
    print(json.dumps(claude_settings(), indent=2))
    return 0
