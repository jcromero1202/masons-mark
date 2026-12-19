# Mason's Mark

Medieval stonemasons cut a small personal mark into each stone they shaped. Many hands
built one cathedral, and every stone still said whose work it was.

Mason's Mark does the same for AI coding agents that share one git working tree. Every
uncommitted line is attributed to the session that wrote it, and each session commits
only its own lines. If an agent tries a plain `git commit` that would carry another
session's unfinished work, or amends a commit some other session made, the commit is
refused.

It is a small Python tool (standard library only, Python 3.10 or newer) plus two git
hook shims.

> Status: 0.1.0, unreleased. The design has run daily on a busy shared repository, but
> this standalone package is new. Read [Known limits](#known-limits) before you rely on it.

## The problem

You run two agents at once in the same checkout: say Claude Code fixing a test while
Codex refactors a module. Sooner or later they touch the same file. Then one of three
things happens:

- One agent runs `git add file && git commit` and ships the other agent's half-finished
  lines under its own message.
- One agent runs `git add -A` and sweeps up everything, including files that were
  staged by the other agent for a different commit.
- One agent runs `git commit --amend` a few seconds after the other agent committed, and
  rewrites the wrong commit.

The usual answer is one git worktree per agent. That works well when you can use it. You
sometimes can't: the agents need to see each other's changes immediately, a running
service or dev server reads from one fixed directory, the build is expensive to
duplicate, or you simply want to watch one tree. Mason's Mark is for that case.

## How it works

1. **Recording.** A hook runs before and after each edit-tool call. It records the
   change the call made on disk (the HEAD-to-working-tree diff before and after) and
   credits the new lines to that session. Lines are stored as hashes, never as text.
2. **Ownership lasts while a line is uncommitted.** When a commit carries a line, its
   credit is retired. There is no expiry clock to tune.
3. **Committing.** `masons-mark commit -m "..." -- <paths>` builds the commit in a
   private index. In a file that another live session also has uncommitted lines in,
   only your lines are staged; theirs stay in the working tree.
4. **Guarding.** A git `pre-commit` hook refuses a plain commit whose staged lines
   belong to another live session, and refuses `--amend` when HEAD is not your own
   unpushed commit.

A session is "live" for 6 hours after its last tool call. Lines of a session that has
gone quiet are adopted by whoever commits them, with a printed note.

Everything fails open. If Mason's Mark crashes, is missing, or does not know who you
are, your commit goes through as if it were not installed. Only a positive finding of
another live session's lines blocks.

## 60-second demo

```sh
git clone https://github.com/jcromero1202/masons-mark && cd masons-mark
examples/demo.sh
```

The script creates a throwaway repository, simulates two sessions editing the same file
through the hook, shows the guard refusing a plain commit, then shows each session
committing only its own line. It ends with `PASS` or `FAIL`. Abridged output:

```
== Alpha tries a plain 'git add + git commit': the pre-commit guard refuses
  masons-mark: this commit would ship another live session's uncommitted lines:
    app.py: 2 staged line(s) are not yours: 2 line(s) from session beta-session-2222 (active 0 min ago)

== Alpha commits through the lane: only alpha's line goes in
  masons-mark: app.py: split. Committing your lines only; leaving 2 line(s) from session beta-session-2222 (active 0 min ago) in the working tree.
commit e04d542  Greet the whole world
-    return "hello"
+    return "hello, world"
still uncommitted in the working tree:
  -    return "bye"
  +    return "goodbye for now"

PASS: two sessions, one file, two clean commits.
```

## Install

```sh
pipx install git+https://github.com/jcromero1202/masons-mark
# or: uv tool install git+https://github.com/jcromero1202/masons-mark
cd your-repo
masons-mark install
```

`install` writes `.git/hooks/pre-commit` and `.git/hooks/post-commit`. It will not
overwrite a hook it did not write; it prints the two lines to add to your existing hook
instead (or use `--force`, which keeps your old hook as `<name>.masons-mark-backup`).
It also refuses to write into a `core.hooksPath` directory outside the repository,
because that would change every repository using it.

Then wire up your agent. For Claude Code, merge
[`examples/claude-code-settings.json`](examples/claude-code-settings.json) into
`.claude/settings.json`. For Codex and other agents, see [docs/agents.md](docs/agents.md).

## Daily use

```sh
masons-mark status                          # who else is working here, and in which files
masons-mark commit -m "Fix the parser" -- src/parser.py tests/test_parser.py
masons-mark commit -F msg.txt -- src/       # a directory covers the files under it
masons-mark claim src/parser.py             # "the unattributed lines here are mine"
```

The commit command refuses `-A`, `-a`, `.`, an empty path list, `--amend` and `--push`.
Name the paths you changed. Push as a separate step.

Exit codes: `0` committed, `2` usage error, `3` nothing to stage, `4` the commit failed
or a hook refused it (its output is shown verbatim), `5` a shared file cannot be split
safely (the message says why and what to do).

## Configuration

All settings are environment variables.

| Variable | Effect |
|---|---|
| `MASONS_MARK_SESSION` | This session's identity. Checked first, then `CODEX_SESSION_ID`, then `CLAUDE_CODE_SESSION_ID`. |
| `MASONS_MARK_STATE_DIR` | Where ownership records live. Default `<git common dir>/masons-mark/` (per repository, mode 0700, never committed). |
| `MASONS_MARK_ADOPT` | Comma-separated session-id prefixes (or `any`) whose lines you take over on purpose. |
| `MASONS_MARK_CLAIM` | Comma-separated paths whose unattributed lines are yours, for one commit. |
| `MASONS_MARK_ENFORCE` | `0` makes the staged-line guard report without blocking. |
| `MASONS_MARK_ALLOW_AMEND` | `1` skips the amend guard for one command. |
| `MASONS_MARK_LIVE_TTL` | Seconds a session stays live after its last tool call. Default 21600 (6 h). |
| `MASONS_MARK_LABELS` | `0` turns off the lookup that labels a session as Claude Code or Codex. |
| `MASONS_MARK_OFF` | `1` turns everything off: no recording, no guards, whole-file commits. |

## Known limits

These are the cases where Mason's Mark can be wrong or silent. Each one prints a note
where it can.

- **The split matches lines by text.** If both you and another live session added an
  identical line (a blank line, a lone `}`), the split cannot tell which occurrence is
  yours and may commit theirs in place of yours. The commit command prints a `CHECK`
  line when this can happen. Look at `git show HEAD:<file>` before you push.
- **A path that is already staged is committed as staged.** After `git mv`, `git add -p`
  or any edit made after staging, the commit takes the staged version and leaves your
  later edits in the working tree. It prints a `NOTE` when the working tree still
  differs. Run `git add <path>` first if the whole file is yours.
- **Shell edits have no author.** A change made by `sed`, a formatter or a script is
  recorded as unknown. In a file nobody else is editing that does not matter. In a
  shared file the commit stops (exit 5) until you claim it. `claim` hands over every
  unknown line in the file, including one another session's script wrote.
- **New, binary and deleted files cannot be split.** If one is shared with a live
  session, the commit stops and says so.
- **`--no-verify` skips both guards.** This is a coordination aid between cooperating
  agents. It does not stop anyone who wants to get around it. See [SECURITY.md](SECURITY.md).
- **A session id identifies a session, not a subagent.** Subagents that share their
  parent's id share its ownership.
- **Liveness is a time window.** A session that pauses for longer than the window loses
  its claim, and its lines are adopted (with a note) by the next committer.
- **Amend detection reads the parent `git` process's arguments** through `/proc` or
  `ps`. Where neither is available, the amend guard does nothing.
- **POSIX only.** It uses `fcntl` file locks; Windows is not supported.
- **Commits made before installation have no recorded owner,** so amending one from an
  identified session is refused. Make a follow-up commit, or set
  `MASONS_MARK_ALLOW_AMEND=1` for that command.

## Development

```sh
uv run --with pytest --with ruff ruff check .
uv run --with pytest pytest
```

Tests build throwaway repositories in a temporary directory and use no network. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
