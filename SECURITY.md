# Security

## What Mason's Mark is

Mason's Mark is a coordination and provenance aid for cooperating agents that share one
git working tree. It is not a security boundary. It assumes every session in the tree is
trying to do the right thing and helps them avoid shipping or rewriting each other's
work by accident.

## What it protects against

- A session committing another live session's uncommitted lines by accident, through a
  plain `git add` + `git commit`.
- Another session's staged files riding along in a commit (the commit command builds
  each commit in a private index).
- Two open sessions changing one file through the shell at the same time, when the agent sends its
  shell calls to the hook and the command shows which file it writes (see "Taking turns in the
  shell" in the README).
- `git commit --amend` rewriting a commit that another session made, or a commit that
  is already on a remote-tracking branch (a push by URL that updates no local
  `origin/...` ref is not seen).
- A commit that silently reverts a commit made a moment earlier (the commit command
  refuses when HEAD moves under it).
- A wrong file being committed when two sessions' changes cannot be told apart (the
  commit command refuses rather than guessing).
- Attribution drift: a committed line's credit is retired, so it cannot be handed to the
  next identical line someone writes.

## What it does NOT protect against

- **Anyone who wants to get around it.** `git commit --no-verify` skips both guards.
  `MASONS_MARK_OFF=1`, `MASONS_MARK_TURNS=0`, `MASONS_MARK_ADOPT=any`, `masons-mark claim --from` and `MASONS_MARK_ALLOW_AMEND=1` are
  deliberate overrides. Deleting the hook files or the state directory removes it.
- **Forged identity.** A session's identity is an environment variable. Any process can
  set any value.
- **Unattributed edits.** Changes made by shell commands, formatters, scripts or editors
  without a hook are recorded as unknown until someone claims them. A claim is trusted.
- **Tampering with state.** Ownership records live in `<git common dir>/masons-mark/`
  (mode 0700), or in a `masons-mark/` directory inside `$MASONS_MARK_STATE_DIR`. Anyone
  who can write there can change them. A state directory that is a symlink or belongs
  to another user is refused. A damaged record makes its lines uncertain: nobody
  commits them, in a file a live session shares, until someone claims them.
- **Unidentified committers.** A plain `git commit` with no session identity passes the
  staged-line guard, because it may be a person at a terminal. Amending published
  history and undoing a commit that `masons-mark commit` just made are refused for
  everyone. The commit command refuses an unidentified caller in a file a live session
  is editing.
- **Mistakes the split cannot see.** The split matches lines by text; see Known limits
  in the README.

## Data it stores

Line hashes (a truncated SHA-1 of each changed line, prefixed by `+` or `-`), path
hashes, session ids, commit ids, a hash of the id of an edit that has not ended, and timestamps. A symlink in the working tree is hashed
by its target name and never read through; an agent's edit made through a symlink to a
file inside the repository is recorded against that file, because that is the file the
edit changed. File content is never stored. Paths are stored as hashes, with one
exception: while `masons-mark commit` is finishing a commit, a file in `inflight/` lists the
committed paths in clear text, and it stays until the commit's index update is
complete (`masons-mark repair` completes an interrupted one).

Turns keep one more file per working tree, in `turns/`. It holds, in clear text, the names of the
files with uncommitted changes, a SHA-1 of each such file's content, session ids, process
numbers with their start times, the machine's name, and the path of the agent's transcript. While a
command runs it also holds the words of that command that look like file names. It never
holds the rest of the command or a file's content. To find out whether a call that sent no closing event is
over, the hook looks in that session's own transcript for the call's id; to see what a command left
running, it reads the process list with `ps`. Neither is stored.

To word a message, a separate process reads the names of your Claude Code sessions (`~/.claude/sessions`), looks for the
transcript of a session it mentions (`~/.claude/projects`, `~/.codex/sessions`), and reads the logs of the Claude Code session
that wrote the file and of its subagents, unless one is larger than 512 MB. The session's name and the description of one command are then shown to the
other session, and nothing of it is stored. They are somebody else's words: they are cut to one line, without control
characters, and stand between quotes. `MASONS_MARK_LABELS=0` stops all of this.

`masons-mark status` lets the same process read the logs of the open sessions in the working tree, up to 512 MB each, to
list the commands that have not ended with their descriptions. It finds those sessions by the folder and the process number that
Claude Code wrote down for each, and by the process list. Asking where the sessions work and reading their logs take six seconds each at most. It prints the commands and stores nothing.

`masons-mark check` runs the command you give it, with your rights and your environment, in a copy of the committable files in the folder for temporary
files (mode 0700), or in `~/.cache/masons-mark` when only that one is on the disk of the repository. The copy is a place to test, not a sandbox: the command can
reach everything that you can. A Python environment, or what `--with` names (a `.env` too), is in the copy as well. An environment and `node_modules` are made of hard links, so a
command that writes into an existing file of one, and does not replace it, changes yours. The hook that watches shell commands takes `masons-mark check` for a command that only reads, so it does not see
what the command writes by full path in the shared folder; the next observation finds such a change and records its writer as unknown. To know which lines are
yours it copies the records described above to a folder of its own there (mode 0700) and deletes that before the command starts. The copy is deleted at the end, also after
a stop; it stays when the process is killed with `SIGKILL`. While the command runs, a list of the files of the shared folder that Python
opened is kept beside the copy, and is deleted with it.

For the notes about other sessions, `turns/` also holds one small file per session with the ids of the sessions it was told
about. To check a message between sessions, the hook reads its text and its reader's name, and compares them with session ids, session
names and commit ids. The text is not stored.

The default state
directory is inside `.git`, so it is never committed.

## Reporting a problem

Please report a vulnerability privately through the repository's security advisory
feature. Please keep it out of public issues. Include the version, your platform, and steps to
reproduce. You should get a reply within a week.
