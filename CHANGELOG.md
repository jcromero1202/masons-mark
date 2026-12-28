# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.6.0] - 2026-12-28

Two commands that only look. Which change is refused, what a commit takes, the hooks and the records are as in 0.5.1, and the files that
decide it are unchanged. Install the new version; nothing else has to be done.

### Added

- `masons-mark preview` shows what `masons-mark commit` would take right now, who wrote each change, and what would stop it, without committing
  anything. With `--json` it gives the same to an editor or a script, with a fingerprint of what it saw, so that they can tell when the answer is old.
- `masons-mark doctor` checks the setup: git hooks that are missing or do nothing, agent settings that report only half of an edit or cannot be
  read, and files with lines of an edit whose start was lost. What cannot be seen from the repository is called "not known".

### Changed

- `masons-mark check` names the tree it tested when the command fails too, as it did when it passed.
- While `masons-mark check` works out what a commit would contain, git runs no hook of the repository. One for `post-index-change` also ran for its
  temporary index, in your shared folder.

## [0.5.1] - 2026-12-28

A fix. Install the new version; the git hooks and the agent settings stay as they are.

### Fixed

- When the start of an edit was not reported (the hook before it failed, or the settings send only the end), everything new in the file was
  credited to the session that made the edit, also what somebody else had written, and nothing said so. Now a commit of such lines says that they
  may be somebody else's, and in a file shared with a live session it asks for a `claim` first. For every other session nothing changes: the lines are
  still held back from their commits, and the records of who owns what are the same, so you can go back to 0.5.0 and return. An edit that waited long
  for an approval, or two edits of one session at once, are not mistaken for this. The limits are in the README.

## [0.5.0] - 2026-12-25

Check what you are about to commit. Which change is refused, what a commit takes, the hooks and the records are as in 0.4.0, and the files that
decide it are unchanged. There is nothing to install again.

### Added

- `masons-mark check --run '<command>' -- <paths>` runs a command on exactly what `masons-mark commit` would record for these paths: the last
  commit plus your own lines, in a clean copy outside the repository. It finds a test that passes only because of another session's
  uncommitted line, and a file you forgot to name. The command runs outside the commit lock, so nobody waits for it.
  - The copy gets its own version of an active virtual environment of Python, and of what `--with <path>` names (`.venv`, `node_modules`, `.env`). A package
    installed "editable" is the one of the copy, and an install during the check goes into the copy's virtual environment, not into yours.
  - The full path of the shared folder, in the command or in a variable, means the copy.
  - When Python opens a file of the shared folder all the same, the answer is `NOT CHECKED`. What it cannot see is listed in the README.
  - After a failure it names what may explain it: files you also changed and did not name, files with open lines of other sessions, and what git
    ignores and is not in the copy. It also says when a list of packages has uncommitted changes, because it uses what is installed now.

### Changed

- The README starts with what the tool does for you, and the installation has three steps, the lines to give to your agents, a way to see that it works, and
  what to do with lines you type yourself.

## [0.4.0] - 2026-12-25

What is running: `masons-mark status` answers "is that still running?" for every session. Which change is refused, what a commit takes, the hooks and
the records are as in 0.3.0, and the files that decide it are unchanged. There is nothing to install again.

### Added

- `masons-mark status` lists the shell commands that have not ended, at most ten for each open Claude Code session in the working tree: what each is
  for, for how long it has run, and whether it runs in the background or in a subagent. Of the session that asks, it lists those in the
  background and those of its subagents. The log does not say when a person gives permission, so a command that nothing was heard of yet is
  shown with that remark. A session about which this cannot be known is said to be `not known`. It is read from Claude Code's own logs
  when you ask, and nothing is stored.
  `MASONS_MARK_LABELS=0` leaves it out.

### Changed

- A refusal quotes about twice as many commands: one in the background is quoted, and no longer keeps others from being quoted, once Claude Code's
  log says that it ended. Logs of more than 32 MB, those of the longest sessions, are read too.

### Fixed

- A command that Claude Code moved to the background after it had begun counted as over, so a refusal could quote another command for a
  change that this one made.
- A log that grew past the size limit while it was read could be judged by its first part. Now nothing is quoted from it.

## [0.3.0] - 2026-12-25

Session awareness: messages say who the other session is and what it was doing, and sessions learn who else is here. Which change to a file is
refused, what a commit takes, the git hooks and the ownership and turn records are as in 0.2.0. Sessions on 0.2.0 and 0.3.0 can share
a working tree. There is nothing to install again, with one exception: the check of messages needs the new `PreToolUse`
entry for `SendMessage` from `examples/claude-code-settings.json`.

### Added

- A message names a Claude Code session as you see it in the session list, and quotes what it said the command was
  for that wrote the file: `session 3f2a9c1b ("Checkout redesign"). It said: "Add the VAT column to the totals"`.
  Both are read from Claude Code's own files after the decision is made, by a separate process that gets two
  seconds. Nothing of it is stored. `MASONS_MARK_LABELS=0` turns it off.
- After a command or an edit, a session is told once which other sessions opened or closed in the working tree, and in which
  files a closed one left uncommitted lines.
- A message from one Claude Code session to another is stopped when it would reach the wrong one: the name belongs to several
  open sessions, Claude Code made it up, or the text is about another session's id or commit. The reason says how to
  send it anyway. `MASONS_MARK_NOTES=0` turns this and the notes off; `MASONS_MARK_LABELS=0` turns the check off too.
- `MASONS_MARK_COMMAND` sets how messages call this tool, for example `uv run masons-mark` when it is not on the PATH.
  An agent runs the command it reads, so it should be one that works.

### Fixed

- A home folder that does not answer could make the hook lose a refusal, because a session's label was looked up while
  the turn record was locked. The words of a message are now looked up after the decision, without that lock. One case is left: see
  Known limits in the README.
- The pre-commit guards give their answer before their reasons, so a full or closed stderr cannot keep a refusal back.
- Commands in messages can be pasted for a file whose name starts with a dash.

## [0.2.0] - 2026-12-24

Two sessions no longer change one file through the shell at the same time. The git hooks and the
ownership records are unchanged. **The agent settings changed:** merge
`examples/claude-code-settings.json` or `examples/codex-hooks.json` again. Until a session with the
new settings works in a tree, this release behaves there as 0.1.2.

### Added

- Turns for shell edits. The first open session to change a file through the shell has it until the
  change is committed. Another session's command or edit-tool call that names the file is refused
  before it runs, with the ways to go on. A change a command hid is found afterwards. See
  "Taking turns in the shell" in the README.
- `masons-mark wait <path>` returns when it is your turn.
- `masons-mark claim --from <id-prefix> <path>` takes over what a named session changed.
- `MASONS_MARK_TURNS=0` turns all of this off.

### Changed

- `commit` exits 5, and the pre-commit guard refuses, when a file holds a shell change of another
  open session, or one that it may have made. 0.1.2 committed such lines as yours unless
  the other session also had edit-tool lines in the file.
- `claim` exits 1 for a file that another open session changed through the shell. The claim is
  recorded as in 0.1.2, but that session keeps its turn until it commits, closes or you use `--from`.
- `status` also lists the files with a turn and who waits for them.
- The hook answers a tool call it refuses with Claude Code's and Codex's `permissionDecision:
  "deny"`. Its timeout in the example settings is 20 seconds.

### Known limits

- Turns work from the text of a command and from what changed on disk, so there are cases they miss
  and cases where they refuse too much. Both are listed in the README. In the cases they miss,
  0.2.0 does what 0.1.2 did.

## [0.1.2] - 2026-12-23

A small fix release. The hooks, their settings and the ownership records are unchanged, so
there is nothing to install again.

### Added

- `MASONS_MARK_LOCK_WAIT` sets how long `commit` and `repair` wait for another commit, from
  1 second to a day. The default stays 120 seconds. Commit hooks run under that lock, so slow
  hooks made a waiting commit give up.

### Fixed

- An interrupted-commit marker the file system will not delete is reported: by `commit` as a
  warning after a commit that landed, and by `repair` with exit 1 and the file's name. Until it
  is deleted, `commit` refuses. 0.1.1 said nothing.

### Known limits

- Now documented, and the same in 0.1.1: another session's shell edits can go out with your
  commit when no other live session has edit-tool lines in the file; a write no hook sees,
  made to the same file during your edit-tool call, is credited to you unless another session's
  edit of it was open too; a commit hook that stages files
  can add a peer's lines.
- A line staged and then removed from the working file can still lend its credit to a peer's
  identical line (see the README).

## [0.1.1] - 2026-12-21

A fix release after an independent review of 0.1.0 and four rounds of re-review.
Upgrading needs no migration in most repositories. `masons-mark install` replaces each
hook 0.1.0 wrote and keeps the old one byte for byte as `<hook>.masons-mark-0.1.0`:
0.1.0 recorded no hash, so whether you edited it cannot be told, and any addition of
yours should be copied into the new hook. An interrupted-commit marker left by 0.1.0 is honoured when the repository has no linked
worktrees. With linked worktrees such a marker cannot be placed, because 0.1.0 did not
record its worktree: it is kept, commits refuse, and the message names the file to
delete once `git status` shows the index matches HEAD.

### Fixed

- `--help` and `-h` print each command's own usage and change nothing. In 0.1.0,
  `settle --help` recorded the caller as the owner of HEAD and `repair --help` ran
  recovery. Unknown options and wrong arguments exit 2 before anything is read.
- `settle-rewrite` checks that every line on stdin is a pair of commit ids, and
  `claim` checks every path before claiming any (a file inside the repository, not
  `.git`, not a directory, not ignored, existing or a tracked deletion).
- The commit command refuses while the index holds unresolved conflict entries; 0.1.0
  could commit a conflict stage as content.
- `claim` no longer takes lines a known live session wrote in a file that was then
  moved; that takes `MASONS_MARK_ADOPT`.
- Identical lines from two sessions no longer change owners silently. When one copy is
  removed, the remaining copies become uncertain instead of going to the oldest owner,
  and a plain `git commit` staging text that both this session and a live one wrote is
  refused, because nothing can tell whose copy is staged. One case remains, deferred to
  0.1.2: a line staged and then removed from the working file (see Known limit below).
- Interrupted-commit recovery is per worktree, records the commit's parent and tree,
  and moves the index only when that commit is found in the branch's history, and then
  only for the paths that commit changed (a later commit's paths, and other staging, are
  left alone). A root commit is found too. A later commit that undid the change is
  reported, not re-applied. Recovery waits while an affected path is in conflict
  rather than resolve the conflict. A damaged or incomplete marker (one missing its
  paths, its tree or its worktree) keeps protecting: plain commits and recovery refuse
  and name the file to check and delete.
- Once `git commit` has run, a moved HEAD is never retried. If git ended abnormally
  (killed, for example) or failed while HEAD moved, the command exits 7 and keeps the
  marker; `masons-mark repair` finishes the index when the commit is provably its own
  (recorded parent and tree). Evidence that cannot be read (HEAD, for example) also
  exits 7. If the tree to commit cannot be read, nothing is committed. A pre-commit hook
  that rewrites or adds files (a formatter, a generator) still commits normally; the
  command reports its own commit's id even when another commit lands right after it,
  and moves the index for every path of its own commit, including files a hook added,
  never for a commit that landed after it. When a hook changed what was committed AND
  another commit landed at once, the command cannot identify its commit: it exits 7, and
  plain commits refuse, naming the marker to delete after checking. An unexpected exception
  while removing the marker after a finished commit is a warning and does not change the
  exit; a file-system error deleting the marker file is still swallowed silently, as in
  0.1.0 (a Known limit, planned for 0.1.2).
- Identical lines with an unknown or quiet owner no longer let a live session's copy be
  staged on another owner's credit: a shrinking count with mixed owners, unknown
  included, leaves its copies uncertain, and any allowed credit beside a live
  session's copy of the same text makes that text uncertain in a plain commit.
- `claim` refuses an ignored file (0.1.0's check could not tell) and exits 3 when there
  was nothing to claim.
- A file replaced by a directory of the same name is no longer reported as a conflict,
  and the commit command commits it.
- `install` and `uninstall` no longer overwrite or delete a hook shim 0.1.1 wrote and you
  then edited. Each shim records its own hash; an edited one (including lines added
  above or below the hash, as long as the hash line itself is there) is kept (`<hook>.masons-mark-modified` with `--force`), and `uninstall`
  leaves it in place and exits 1. A 0.1.0 shim, or a shim whose hash line was removed or
  replaced, cannot be judged and is kept byte for byte as `<hook>.masons-mark-0.1.0`.
- The pre-commit refusal counts additions and removals separately ("1 added and 1
  removed line(s)"), names the lines a staged deletion would discard apart from both
  (each line once, however many sessions may have written it), and reports a quiet
  session's contested replacement the same way.

### Changed

- The commit command still commits text that both sessions wrote, taking only this
  session's count of it and printing the `CHECK` line, rather than refusing as the
  review proposed. Refusing would stop any two sessions that each add a blank line to
  one file. Plain commits are refused, as above. See Known limits in the README.
- Known limit, deferred to 0.1.2: a line staged and then removed from the working file
  can still lend its credit to a peer's identical new line (see the README). Fixing it
  needs separate staged and working-file counts in the record.
- Documentation: a literal headless `claude -p` setup, per-command help, exit code 7,
  and the stricter `claim`.

## [0.1.0] - 2026-12-19

### Added

- Line-level ownership ledger: each uncommitted line is attributed to the session whose
  edit made it appear, stored as hashes in `<git common dir>/masons-mark/`.
- `masons-mark commit`: commits the named paths from a private index under a lock,
  splits files shared with another live session so only your lines are committed, and
  moves the shared index to the new HEAD afterwards. Refuses `-A`, `-a`, `.`, an empty
  path list, `--amend` and `--push`.
- Git hooks: `guard-staged` and `guard-amend` for `pre-commit`, `settle` for
  `post-commit`. A refusal is exit 1 plus a `refuse` token; anything else fails open.
- `masons-mark hook` for Claude Code `PreToolUse` and `PostToolUse` payloads, `status`,
  `claim` and `install`.
- `CHECK` and `NOTE` messages after a commit when an identical line may have been
  swapped in a split, or when a pre-staged path was committed as staged.
- Example Claude Code settings, a runnable demo, and documentation for other agents.
