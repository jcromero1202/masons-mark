#!/usr/bin/env bash
# Two agent sessions edit the same file in one working tree. Each commits only its own line.
#
# Runs in a throwaway repository under $TMPDIR and touches nothing else.
# Usage: examples/demo.sh          (uses `masons-mark` on PATH, or this checkout's src/)
set -euo pipefail

here="$(cd "$(dirname "$0")/.." && pwd)"
if command -v masons-mark >/dev/null 2>&1; then
  MM=(masons-mark)
else
  export PYTHONPATH="$here/src${PYTHONPATH:+:$PYTHONPATH}"
  MM=(python3 -m masons_mark)
fi

# A clean, reproducible git: none of your global settings, no inherited identity.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 MASONS_MARK_LABELS=0
unset MASONS_MARK_SESSION CODEX_SESSION_ID CLAUDE_CODE_SESSION_ID MASONS_MARK_STATE_DIR || true

work="$(mktemp -d "${TMPDIR:-/tmp}/masons-mark-demo.XXXXXX")"
trap 'rm -rf "$work"' EXIT
cd "$work"
say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

say "A fresh repository with one file, and the git hooks installed"
git init -q -b main
git config user.name "Demo" && git config user.email "demo@example.com"
printf 'def greet():\n    return "hello"\n\n\ndef farewell():\n    return "bye"\n' > app.py
git add app.py && git commit -q -m "initial app"
"${MM[@]}" install >/dev/null
echo "hooks: $(ls .git/hooks | grep -v sample | tr '\n' ' ')"

# What an agent's edit tool does, seen through its hooks: observe, change, observe.
agent_edit() {  # agent_edit <session> <old text> <new text>
  local session="$1" old="$2" new="$3" payload
  payload="{\"session_id\":\"$session\",\"tool_name\":\"Edit\",\"cwd\":\"$work\",\"tool_input\":{\"file_path\":\"$work/app.py\"}"
  echo "${payload},\"hook_event_name\":\"PreToolUse\"}" | "${MM[@]}" hook >/dev/null
  OLD="$old" NEW="$new" python3 -c '
import os, pathlib
p = pathlib.Path("app.py"); s = p.read_text()
assert s.count(os.environ["OLD"]) == 1
p.write_text(s.replace(os.environ["OLD"], os.environ["NEW"]))'
  echo "${payload},\"hook_event_name\":\"PostToolUse\"}" | "${MM[@]}" hook \
    | python3 -c 'import json,sys; d=sys.stdin.read(); print("  note to agent:", json.loads(d)["hookSpecificOutput"]["additionalContext"][:110] + "...") if d else None'
}

say "Session alpha edits greet(); session beta edits farewell() in the same file"
agent_edit alpha-session-1111 'return "hello"' 'return "hello, world"'
agent_edit beta-session-2222 'return "bye"' 'return "goodbye for now"'
git --no-pager diff --stat
MASONS_MARK_SESSION=alpha-session-1111 "${MM[@]}" status

say "Alpha tries a plain 'git add + git commit': the pre-commit guard refuses"
git add app.py
if MASONS_MARK_SESSION=alpha-session-1111 git commit -q -m "alpha: plain commit" 2>err.txt; then
  echo "UNEXPECTED: the plain commit went through"; exit 1
fi
sed 's/^/  /' err.txt && rm err.txt
git reset -q -- app.py

say "Alpha commits through the lane: only alpha's line goes in"
MASONS_MARK_SESSION=alpha-session-1111 "${MM[@]}" commit -m "Greet the whole world" -- app.py 2>&1 | sed 's/^/  /'
git --no-pager show --format='commit %h  %s' HEAD -- app.py | sed -n '1p;/^[-+][^-+]/p'
echo "still uncommitted in the working tree:"
git --no-pager diff -U0 -- app.py | grep '^[-+][^-+]' | sed 's/^/  /'

say "Beta commits its own line the same way"
MASONS_MARK_SESSION=beta-session-2222 "${MM[@]}" commit -m "Say goodbye properly" -- app.py 2>&1 | grep committed | sed 's/^/  /'
git --no-pager show --format='commit %h  %s' HEAD -- app.py | sed -n '1p;/^[-+][^-+]/p'

# A shell command, seen through the hook: ask, run, report. Prints the refusal instead of running it.
agent_shell() {  # agent_shell <session> <command>
  local session="$1" command="$2" payload answer
  payload="{\"session_id\":\"$session\",\"tool_name\":\"Bash\",\"cwd\":\"$work\",\"tool_input\":{\"command\":\"$command\"}"
  answer="$(echo "${payload},\"hook_event_name\":\"PreToolUse\"}" | "${MM[@]}" hook)"
  if [ -n "$answer" ]; then
    printf '%s' "$answer" | python3 -c 'import json,sys; print("  refused:", json.load(sys.stdin)["hookSpecificOutput"]["permissionDecisionReason"].split("\n")[1])'
    return 1
  fi
  bash -c "$command"
  echo "${payload},\"hook_event_name\":\"PostToolUse\"}" | "${MM[@]}" hook >/dev/null
}

say "Both sessions now change notes.txt through the shell: the second one has to wait its turn"
turns_ok=yes
agent_shell alpha-session-1111 'echo alpha >> notes.txt'
agent_shell beta-session-2222 'echo beta >> notes.txt' && turns_ok=no
MASONS_MARK_SESSION=alpha-session-1111 "${MM[@]}" commit -m "Alpha's note" -- notes.txt 2>&1 | grep committed | sed 's/^/  /'
agent_shell beta-session-2222 'echo beta >> notes.txt' || turns_ok=no
MASONS_MARK_SESSION=beta-session-2222 "${MM[@]}" commit -m "Beta's note" -- notes.txt 2>&1 | grep committed | sed 's/^/  /'
[ "$(cat notes.txt)" = "$(printf 'alpha\nbeta')" ] || turns_ok=no

say "Check: each commit carries exactly one session's line, and nothing is left over"
alpha_ok=$(git show HEAD~3 -- app.py | grep -c '^+.*hello, world' || true)
alpha_leak=$(git show HEAD~3 -- app.py | grep -c '^+.*goodbye' || true)
beta_ok=$(git show HEAD~2 -- app.py | grep -c '^+.*goodbye for now' || true)
beta_leak=$(git show HEAD~2 -- app.py | grep -c '^+.*hello' || true)
if [ "$alpha_ok" = 1 ] && [ "$alpha_leak" = 0 ] && [ "$beta_ok" = 1 ] && [ "$beta_leak" = 0 ] \
   && [ "$turns_ok" = yes ] && [ -z "$(git status --porcelain)" ]; then
  echo "PASS: two sessions, one file, two clean commits, and turns in the shell."
else
  echo "FAIL"; exit 1
fi
