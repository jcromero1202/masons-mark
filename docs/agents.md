# Wiring up agents

Mason's Mark has two halves, and they reach agents differently.

- **The git hooks** (`pre-commit`, `post-commit`) run for every commit in the repository,
  whoever makes it: Claude Code, Codex, any other agent, a script, or you at a terminal.
  They need only to know who is committing (see [Session identity](#session-identity)).
- **The edit hook** (`masons-mark hook`) is what attributes lines as they are written.
  It needs an agent that can run a command before and after each file edit.

An agent with no edit hook still works. Its edits are recorded as unknown, which is
harmless in a file no other live session is editing. In a shared file the commit stops
until the agent runs `masons-mark claim <path>`.

## Session identity

Mason's Mark reads the first non-empty variable of:

1. `MASONS_MARK_SESSION`
2. `CODEX_SESSION_ID`
3. `CLAUDE_CODE_SESSION_ID`

For any agent, the simplest setup is to start it with its own value. Child processes
inherit it, so every commit and every `masons-mark` call the agent makes carries it:

```sh
MASONS_MARK_SESSION="aider-$(date +%s)" aider
MASONS_MARK_SESSION="codex-$(date +%s)" codex
```

Use a different value per running session. A committer with no identity owns nothing,
so the guards let its commits through and the commit command stages whole files.

## Claude Code

Claude Code passes a JSON payload with `session_id`, `tool_name`, `tool_input` and
`hook_event_name` to its hooks, and exports `CLAUDE_CODE_SESSION_ID` to the commands it
runs. Merge [`examples/claude-code-settings.json`](../examples/claude-code-settings.json)
into `.claude/settings.json` (project) or `~/.claude/settings.json` (all projects):

- `PreToolUse` on `Edit|Write|MultiEdit` records whatever changed since the last
  observation as unknown, so the next step credits only this call's change.
- `PostToolUse` on `Edit|Write|MultiEdit` credits the new lines to the session. If the
  file also holds another live session's lines, the agent gets one note saying so
  (once per file and peer).
- `PostToolUse` on `Bash` scans the dirty files and records any shell change as unknown.
  It never credits a shell change to the session that ran the command, because two
  sessions' shell commands overlap in time and the change may belong to the other one.

The hook always exits 0 and prints nothing unless it has a note for the agent.

It helps to tell the agent, in `CLAUDE.md` or similar, to commit with
`masons-mark commit -m "<message>" -- <paths>` and to prefer its edit tools over `sed`
in files another session is working on.

## Codex

The git hooks cover Codex commits as long as Codex's commands see a session identity.
Mason's Mark reads `CODEX_SESSION_ID` when it is set. If your Codex version does not
export one to the commands it runs, start Codex with `MASONS_MARK_SESSION` as shown
above.

For edit attribution, Codex needs a hook that runs before and after its patch tool and
passes a payload in the shape below. If your Codex setup can do that, point it at
`masons-mark hook`. If it cannot, Codex's edits are recorded as unknown, and in a
shared file Codex should run `masons-mark claim <path>` before committing.

## Any other agent

Call `masons-mark hook` with a JSON payload on stdin, once before and once after each
file edit:

```json
{
  "session_id": "my-agent-1",
  "hook_event_name": "PreToolUse",
  "tool_name": "Edit",
  "cwd": "/path/to/repo",
  "tool_input": {"file_path": "src/app.py"}
}
```

Then the same payload with `"hook_event_name": "PostToolUse"`. After a shell command,
send `"tool_name": "Bash"` with `"hook_event_name": "PostToolUse"`. `file_path` may be
relative to `cwd`. Tool names other than `Edit`, `Write`, `MultiEdit` and `Bash` only
mark the session as live; they never attribute lines.

If the agent cannot run hooks at all, have it run `masons-mark claim <path>` for the
files it changed before it commits. A claim hands over every unknown line in the file,
so it is only accurate when no other session ran a script on the same file.

## What every agent should do at commit time

```sh
masons-mark status                            # optional: who else is here
masons-mark commit -m "<message>" -- <paths>  # never git add -A, never --amend
git push                                      # a separate step
```
