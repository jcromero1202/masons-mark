# Wiring up agents

Mason's Mark has two halves, and they reach agents differently.

- **The git hooks** (`pre-commit`, `post-commit`, `post-rewrite`) run for every commit in
  the repository, whoever makes it: Claude Code, Codex, any other agent, a script, or
  you at a terminal. They need only to know who is committing (see
  [Session identity](#session-identity)).
- **The agent hook** (`masons-mark hook`) is what attributes lines as they are written, and what
  makes sessions take turns in the shell. It needs an agent that can run a command before and
  after each file edit and each shell command.

An agent with no edit hook still works. Its edits are recorded as unknown, which is
harmless in a file no other live session is editing. In a shared file the commit stops
until the agent runs `masons-mark claim <path>`.

## Session identity

Every entry point (the edit hook, the git hooks and the commit command) uses the first
non-empty value of:

1. `MASONS_MARK_SESSION`
2. the `session_id` in the agent's hook payload (edit hook only)
3. `CODEX_SESSION_ID`
4. `CLAUDE_CODE_SESSION_ID`

The edit hook and the commit command must arrive at the SAME value, or the session's
own lines look like someone else's. Two setups get that right:

- **The agent exports its id to the commands it runs, and puts the same id in its hook
  payload.** Claude Code does both (`CLAUDE_CODE_SESSION_ID`). Nothing to configure.
- **You start the agent with its own value.** Child processes, including the agent's
  hooks, inherit it, and it wins over the payload id everywhere:

  ```sh
  MASONS_MARK_SESSION="codex-$(python3 -c 'import uuid; print(uuid.uuid4())')" codex
  MASONS_MARK_SESSION="aider-$(python3 -c 'import uuid; print(uuid.uuid4())')" aider
  ```

Use a different value per running session, made of letters, digits and `._:@+-`. A
committer with no identity owns nothing: its plain commits pass the staged-line guard
(it may be a person at a terminal), and `masons-mark commit` refuses a file in which a
live session has uncommitted lines. Amending a published commit, and a commit that
would undo one `masons-mark commit` just made, are refused for everyone.

## Claude Code

Claude Code passes a JSON payload with `session_id`, `tool_name`, `tool_input` and
`hook_event_name` to its hooks, and exports `CLAUDE_CODE_SESSION_ID` to the commands it
runs. Merge [`examples/claude-code-settings.json`](../examples/claude-code-settings.json)
into `.claude/settings.json` (project) or `~/.claude/settings.json` (all projects).
`masons-mark install` prints the same snippet with the full path of the command it
installed, which is the safer choice when the agent's `PATH` may differ from yours.

- `PreToolUse` on `Edit|Write|MultiEdit` records whatever changed since the last
  observation as unknown, and marks this session's edit of the file as open.
- `PostToolUse` on `Edit|Write|MultiEdit` credits the new lines to the session. If
  another session's edit of the same file was open at the same time, both changes are
  marked uncertain instead, and neither session commits them without `--claim`. If the file also holds another live session's lines, the
  agent gets one note saying so (once per file and peer).
- `PostToolUse` on `Bash` scans the dirty files and records any shell change as unknown.
  It never credits a shell change to the session that ran the command, because two
  sessions' shell commands overlap in time and the change may belong to the other one.
- `PreToolUse` on `Bash` starts [turns](../README.md#taking-turns-in-the-shell). A command, or an
  edit, that names a file another open session has is refused. Without this event turns stay off.
- `PreToolUse` on `SendMessage`, with the command `masons-mark message-hook`, stops a message whose text or reader's name shows that it would [reach the wrong session](../README.md#who-else-is-here).
- `PostToolUseFailure`, `Stop` and `SessionEnd` tell turns that a call, a reply or a session is
  over. Without them a failed command counts as running until the session's transcript shows its
  result, and a closed session keeps its files until its process is gone.

The hook always exits 0. It prints nothing unless it has a note for the agent or refuses a call. A refusal is
this JSON on stdout, which Claude Code and Codex both read:

```json
{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                        "permissionDecisionReason": "masons-mark: nothing was run, ..."}}
```

It helps to tell the agent, in `CLAUDE.md` or similar, to commit with
`masons-mark commit -m "<message>" -- <paths>` and to prefer its edit tools over `sed`
in files another session is working on. Tell it also to run `masons-mark wait` in the background
when a file is taken, and never to write the file another way.

### Headless runs (`claude -p`)

A headless run cannot answer permission prompts, so set its identity and allow the
commands it needs before it starts. A literal, narrow setup:

```sh
cd your-repo
export MASONS_MARK_SESSION="nightly-docs-$(python3 -c 'import uuid; print(uuid.uuid4())')"   # unique per run
claude -p "Update the changelog. Commit with: masons-mark commit -m <message> -- <paths>" \
  --allowedTools "Edit,Write,MultiEdit,Bash(masons-mark commit *),Bash(masons-mark status),Bash(git status),Bash(git diff *)"
```

`MASONS_MARK_SESSION` is read first everywhere, by the edit hook and by the commit
command alike, so exporting it before launch makes both agree on who the run is, and
two runs started side by side stay apart. Give every run its own id: a run that
reuses an earlier run's id inherits that run's uncommitted lines as its own. Allow only the masons-mark commands the run
needs; avoid an unrestricted `Bash` permission. The same rules can live in
`permissions.allow` in `.claude/settings.json`, and the hooks from that file run in
headless mode too.

**When a command is denied.** Claude Code's allow rules do not match past a leading
variable assignment, other than a short list of known-safe variables
([permissions documentation](https://code.claude.com/docs/en/permissions)). So
`MASONS_MARK_ADOPT=3f2a masons-mark commit ...` does not match
`Bash(masons-mark commit *)` and is refused in a headless run. Allow that exact command,
assignment included, for the one run that is meant to take that work over. Do not export
`MASONS_MARK_ADOPT` for a whole run: every commit in it would then take that session's
lines, not only the one you meant. If
`masons-mark commit` refuses with "no session identity", `MASONS_MARK_SESSION` was not
exported in the shell that started `claude`.

## Codex

Recent Codex versions run hooks from a `hooks.json` file (`.codex/hooks.json` in the
project, or `~/.codex/hooks.json`) and ask you to trust a new hook before it runs (the
`/hooks` command). Merge [`examples/codex-hooks.json`](../examples/codex-hooks.json)
into that file. Codex edits files with its `apply_patch` tool and sends the patch text,
not a file path; `masons-mark hook` reads the file names from the patch headers. Check
your version's documentation if the hook does not fire; older versions sent hook events
for shell commands only. A version that does not know `permissionDecision` runs the command anyway;
the change is then found afterwards.

For the commit side, Codex's commands need the same identity as its hook payload. If
your Codex version does not export one to the commands it runs, start Codex with
`MASONS_MARK_SESSION` as shown above.

If your Codex cannot run hooks at all, its edits are recorded as unknown, and in a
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
send `"tool_name": "Bash"` with `"hook_event_name": "PostToolUse"`. For
[turns](../README.md#taking-turns-in-the-shell), send the shell command before it runs as well, with
`"hook_event_name": "PreToolUse"`, its text in `tool_input.command` and the same `tool_use_id` before and
after, and do not run a call the hook answers with `"permissionDecision": "deny"`. Send `Stop`
when the agent finishes a reply and `SessionEnd` when it closes. `file_path` may be
relative to `cwd`. Instead of `file_path`, `tool_input.command` may hold an
`apply_patch`-style patch (`*** Begin Patch` ... `*** Update File: <path>`). Tool names
other than `Edit`, `Write`, `MultiEdit`, `apply_patch` and `Bash` only mark the session
as live; they never attribute lines.

Start `masons-mark hook` from the agent's own process, or from one that lives as long as the session. A session keeps its turn while that process
exists; when a script that has already ended made the call, the session counts as closed and turns quietly do nothing for it.

If the agent cannot run hooks at all, have it run `masons-mark claim <path>` for the
files it changed before it commits. A claim hands over every unknown or uncertain line in the file,
so it is only accurate when no other session ran a script on the same file.

## What every agent should do at commit time

```sh
masons-mark status                            # optional: who else is here, and what is still running
masons-mark check --run "<tests>" -- <paths>  # optional: test exactly what the commit would contain
masons-mark commit -m "<message>" -- <paths>  # never git add -A, never --amend
git push                                      # a separate step
```

If the commit stops with exit 5, read the message. It may name a session that changed the file
through the shell: leave the file out, or wait for that session with `masons-mark wait <path>`.
Otherwise another session most often changed lines right next to yours. Its commit stops for the same reason, so waiting does not
help: agree which of you commits both changes, and that session runs the commit with
`MASONS_MARK_ADOPT=<the other's id prefix>`. If the message says lines are uncertain
and you know they are yours, re-run with `--claim <path>`.

## Removing it

```sh
masons-mark uninstall
```

removes the git hook shims (restoring any hook they replaced) and prints where the
ownership records are, in case you want to delete them. Remove the `masons-mark hook`
entries from `.claude/settings.json` and `.codex/hooks.json`, and the `masons-mark message-hook` entry from
`.claude/settings.json`, yourself.
