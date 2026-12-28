# Mason's Mark

[![CI](https://github.com/jcromero1202/masons-mark/actions/workflows/ci.yml/badge.svg)](https://github.com/jcromero1202/masons-mark/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-informational)](LICENSE)

**Let several AI coding agents work in one git checkout. Each one commits only its own work.**

Claude Code is fixing a test while Codex refactors the same file. Git sees one pile of changes, so
whoever commits first can ship the other's half-finished lines.

<p align="center"><a href="https://cdn.jsdelivr.net/gh/jcromero1202/masons-mark@2b3124d474c225594739fba64c8f31bdbec94e15/docs/masons-mark.mp4"><img src="docs/masons-mark.gif" width="860" alt="A short animation in two parts. File edits: Claude Code and Codex change the same file, a plain git commit that would take both is refused, and each then commits only its own line. Shell commands: Claude Code changes a file with sed, Codex's sed on the same file is stopped before it runs, and after Claude Code commits, Codex is told it is its turn."></a></p>

It does four things:

- **Keeps edits apart.** Every line is recorded with the session that wrote it. Two agents can change one
  file, and each commits only its own lines.
- **Lets shell commands take turns.** Nothing shows who wrote the lines of a `sed`, a formatter or a script. So the first
  session to change a file that way has it until it commits, and the next is told when it can go.
- **Checks what you are about to commit.** Your tests pass in the shared folder, but is that because of a line that another agent has
  not committed? `masons-mark check` runs them on exactly what your commit would contain.
- **Says who else is here.** A refusal names the session that has the file and what it was doing. `masons-mark status` lists who works
  here, in which files, and which commands are still running.

It knows who wrote a line because each agent reports its edits and commands as it makes them, through the hooks that Claude Code and Codex have
for that. A commit that would carry another agent's work is refused, with whose it is and what to do next. It is all
Python's standard library and git hooks: no server and no network. One worktree per agent is the other good answer; [when to use which](#the-problem).

**[Try the demo](#60-second-demo)** · [Install](#install) · [How it works](#how-it-works) · [How it is tested](#how-it-is-tested) · [Full video, 42 seconds](https://cdn.jsdelivr.net/gh/jcromero1202/masons-mark@2b3124d474c225594739fba64c8f31bdbec94e15/docs/masons-mark.mp4)

> In daily use on one busy shared repository. It cannot see everything, so read the [known limits](#known-limits) before you
> rely on it. macOS and Linux; no Windows yet.

## 60-second demo

```sh
git clone https://github.com/jcromero1202/masons-mark && cd masons-mark
examples/demo.sh
```

The script creates a throwaway repository and plays two sessions in it, through the real hooks. They
edit the same file, a plain commit is refused, and each commits only its own line. Then both reach for
one file in the shell, and the second one has to wait. At last a test passes in the shared folder and fails on what the commit would
contain. It ends with `PASS` or `FAIL`. Abridged output:

```
== Alpha tries a plain 'git add + git commit': the pre-commit guard refuses
  masons-mark: this commit would ship another live session's uncommitted lines:
    app.py: 1 added and 1 removed line(s) staged here are not yours: 1 added and 1 removed line(s) from session beta-session-2222 (active 12 s ago)

== Alpha commits with 'masons-mark commit': only alpha's line goes in
  masons-mark: app.py: split. Committing your lines only; leaving 1 added and 1 removed line(s) from session beta-session-2222 (active 12 s ago) in the working tree.
commit e04d542  Greet the whole world
-    return "hello"
+    return "hello, world"
still uncommitted in the working tree:
  -    return "bye"
  +    return "goodbye for now"

== Both sessions now change notes.txt through the shell: the second one has to wait its turn
  refused: notes.txt is being changed by session alpha-session-1111.
  masons-mark: committed bb4ebc5 on main.
  masons-mark: committed 332737d on main.

== Alpha uses a function that beta has not committed yet. The test passes in the shared folder
  passed here

== Alpha checks what its commit would contain: there it fails, so alpha waits for beta
  NameError: name 'shout' is not defined
  masons-mark check: FAILED (exit 1) on what this commit would contain, tree 8d1f0a6c3b2e. Nothing was committed.
  masons-mark: committed 91c0f5e on main.
  PASSED on what this commit would contain
  masons-mark: committed c2d7a18 on main.

PASS: two sessions, one file, clean commits, turns in the shell, and a check that told the truth.
```

## Install

You need Python 3.10 or later, git, and `pipx` or `uv`. Three steps, about five minutes.

**1. The tool**

```sh
pipx install git+https://github.com/jcromero1202/masons-mark@v0.6.0
# or: uv tool install git+https://github.com/jcromero1202/masons-mark@v0.6.0
```

**2. The git hooks**, once per repository

```sh
cd your-repo
masons-mark install
```

It never overwrites a hook you already have: it prints the lines to add to it instead ([details](#hook-files)).

**3. Your agents.** They have to say what they change, before and after each edit and command.

- **Claude Code:** `masons-mark install` has just printed what to merge into `.claude/settings.json`. That text has the full path of the tool on this
  computer. To commit the settings for a whole team, use [`examples/claude-code-settings.json`](examples/claude-code-settings.json), which
  needs `masons-mark` on everybody's `PATH`. Then start new sessions.
- **Codex:** merge [`examples/codex-hooks.json`](examples/codex-hooks.json) into `.codex/hooks.json`.
- **Others, and headless runs (`claude -p`):** see [docs/agents.md](docs/agents.md).

Then tell them how to commit. Put this in the file they read first (`CLAUDE.md`, `AGENTS.md`):

```
Several agents work in this folder at once. Commit with `masons-mark commit -m "..." -- <the paths you changed>`.
When it refuses, do what the message says. Never use `git add -A`, `git stash` or `--no-verify` here.
```

**Does it work?** Ask an agent to change a file, do not commit, and run `masons-mark status` in another terminal. It shows the session and
the file. If it says that no other session is live, step 3 is not in place yet. Then ask the agent to commit: its last lines should say
`masons-mark: committed`.

**You, at the keyboard.** Nobody reports what you type yourself. In a file that an agent also changes, your lines belong to nobody, and go along when
that agent commits it. (With lines of two agents in the file, that commit is refused until somebody claims yours.) A plain `git commit` of yours is not
refused for whose lines are in it: it is your repository. (Two checks that protect commits apply to you too: see "No identity, no split" in the [limits](#known-limits).) To be one of the
sessions, with your lines kept apart like theirs, say who you are and claim what you typed:

```sh
export MASONS_MARK_SESSION=me                       # once in your terminal
masons-mark claim src/parser.py                     # after typing: "the lines here that nobody reported are mine"
masons-mark commit -m "Fix a typo" -- src/parser.py
```

Later: [upgrading](#upgrading-and-removing) and [removing it](#upgrading-and-removing).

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

<p align="center"><img src="docs/hero.svg" width="860" alt="Top, file edits: Claude Code and Codex edit the same file. Each new line carries the mark of the session that wrote it, each commit carries only its own session's line, and a plain git commit that would take both is refused. Bottom, shell commands: the agents take turns. Claude Code has the file until it commits; Codex's command is stopped before it runs, Codex does other work, and is told when it is its turn."></p>

Medieval stonemasons cut a small personal mark into each stone they shaped. This does the same for lines.

1. **Recording.** A hook runs before and after each edit-tool call. It records the
   change the call made on disk (the HEAD-to-working-tree diff before and after) and
   credits the new lines to that session. Lines are stored as hashes, never as text.
2. **Ownership lasts while a line is uncommitted.** When a commit carries a line, its
   credit is retired. There is no expiry clock to tune.
3. **Committing.** `masons-mark commit -m "..." -- <paths>` builds the commit in a
   private index. In a file that another live session also has uncommitted lines in,
   only your lines are staged; theirs stay in the working tree.
4. **Refusing when unsure.** If your change and another session's change replace the
   same or adjacent lines, a line-by-line split cannot know what your version of the
   file is. The commit stops and says so, rather than writing a file neither of you
   wrote. The same goes for a binary file, a missing final newline, or a file someone
   staged by hand. A line whose author cannot be known while another live session may
   have written it (two edits at the same moment, an edit still in progress, a damaged
   record) is marked uncertain. An uncertain line is not committed until someone claims
   it, or until every session that may have written it has gone quiet (then it is
   adopted with a printed note, like any quiet session's line).
5. **Guarding.** A git `pre-commit` hook refuses a plain commit whose staged lines
   belong to another live session, and refuses `--amend` when HEAD is not your own
   unpushed commit.

### Taking turns in the shell

A hook can see which lines an edit tool wrote. It cannot see that for `sed`, a formatter or a
script, so two sessions that change one file through the shell cannot be told apart afterwards.
They take turns instead: **first come, first served, one file at a time.**

- The first open session to change a file through the shell has it until the change is committed.
  Another session's command, or edit-tool call, that names the file is refused before it runs.
  A command that Mason's Mark can tell only reads the file goes ahead, and other files stay free.
- The refusal says who has the file and what to do: work on something else and run
  `masons-mark wait <file>` in the background, which ends when it is your turn. Or ask that session
  to commit, or to run `masons-mark claim <file>`. After a claim both can change the file with
  the edit tool, and their lines are kept apart as usual.
- Two sessions that use only the edit tool on a file share it, as before. They never wait.
- A command can hide what it writes (`python3 build.py`). The disk is compared after every command,
  so the change is still found. If only one session's running commands could have made it, that
  session has the file. If two could have, each is told at its commit at the latest, and the one whose
  command just ended often at once. While both are open, neither can commit the file until one of them has looked
  at the diff and claimed it.
- A session's commit, through `masons-mark commit` or plain `git commit`, is refused while it holds a file
  that another open session changed, or may have changed, through the shell.

A session is "open" until it ends, its agent's process is gone, or it has made no tool call for
6 hours. Turns only add refusals, and only when they can name another open session. A file whose
writer is not known is treated exactly as before. They need the hook settings of this release
(see [Install](#install)), and start in a working tree with the first session that has them. From then
on a commit by any session there is checked, also one that still runs with the settings of 0.1.x. `MASONS_MARK_TURNS=0` turns
them off.

This is what the second agent reads instead of running its command:

```
masons-mark: nothing was run, and nothing was changed.
app.py is being changed by Claude Code session 3f2a9c1b ("Checkout redesign"). It said: "Add the VAT column to the totals"
First come, first served. Choose one:
  - Do other work, and be told when it is your turn. Run this in the BACKGROUND; it ends then:
      masons-mark wait app.py
  - Need the file now? Ask that session to commit it, or to run `masons-mark claim app.py`:
    then both of you can change it with the edit tool.
  - Is that session gone for good? Take its change over: masons-mark claim --from 3f2a9c1b app.py
Do not write the file another way: the change is found afterwards, and it stops both commits.
```

The name and the quoted words are Claude Code's own: the name you see in its session list, and the description
the agent gave the command that wrote the file. They are looked up when the message is written, after the
decision, and nothing of them is stored. A command is quoted when it is over and was the only tool call of that session, subagents
included, at the time the file was last changed. While another call is known to run in the background, nothing is
quoted. That is strong evidence and no proof, so take the quote as a hint: the file can have been written by a
process that an earlier command left running (`nohup`, `&`) or by another program, and `cp -p` gives a file an old time. Codex sessions are shown by their id.
`MASONS_MARK_LABELS=0` leaves all of this out.

And when the first one has committed:

```
Your turn: app.py. Read it again first, it may have changed. Kept for you for 5 minutes.
```

### Quiet sessions and failures

A session is "live" for 6 hours after its last tool call. Lines of a session that has
gone quiet are adopted by whoever commits them, with a printed note.

The hooks fail open. If Mason's Mark crashes or is missing, a plain `git commit` goes
through as if it were not installed; only a positive finding of another live session's
lines, or of its turn, blocks it. The `masons-mark commit` command is the opposite: when it cannot
establish whose lines are whose, it commits nothing and tells you why.

## Daily use

```sh
masons-mark status                          # who else is working here, in which files, and what is still running
masons-mark check --run "pytest -q" -- src/parser.py tests/test_parser.py    # test what the next line would commit
masons-mark preview                         # what a commit would take now, and who wrote each change
masons-mark commit -m "Fix the parser" -- src/parser.py tests/test_parser.py
masons-mark commit -F msg.txt -- src/       # a directory covers the files under it
masons-mark claim src/parser.py             # "the unattributed lines here are mine"
masons-mark wait src/parser.py              # returns when it is your turn (run it in the background)
masons-mark doctor                          # are the hooks in place?
masons-mark repair                          # finish a commit that was interrupted
masons-mark <command> --help               # each command's own usage; changes nothing
```

The commit command refuses `-A`, `-a`, `.`, pathspec magic such as `:/` or
`:(exclude)`, an empty path list, `--amend` and `--push`. Paths are literal and relative
to the current directory (or to `--repo`, as with `git -C`). Name the paths you changed.
Push as a separate step.

Exit codes: `0` committed, `2` usage error or a merge/rebase in progress, `3` nothing to
stage or a git step failed, `4` the commit failed or a hook refused it (its output is
shown verbatim), `5` a shared file cannot be split safely, or another open session changed
it through the shell (the message says why and what to do), `6` ownership could not be established, `7` HEAD moved and the command
cannot say its commit finished normally: `git commit` was killed or failed while HEAD
moved, or an error came after HEAD moved. Do not retry blindly (the same lines could be
committed twice): check `git log -3 --stat`, then run `masons-mark repair`, which
finishes the index when the commit is provably this command's and explains otherwise.
On any other non-zero exit this command made no commit. A commit that finished but whose
index update did not still exits `0`, with a warning that names `masons-mark repair`. Failing to
delete its interrupted-commit marker afterwards is also a warning that leaves the exit
unchanged; `masons-mark repair` then deletes it, or names the file for you to delete. When this command
cannot identify its own commit (exit 7), plain commits refuse, naming the marker to delete
once you have checked `git log` and staged what the index should hold.

Every other command exits `2` on a usage error (an unknown option, a missing or extra
argument) before it reads or writes anything. `claim` checks every path first: each
must be a file inside the repository (existing, or a tracked deletion) and not ignored;
a directory, a `.git` path or a misspelt name stops it with `2` and nothing is claimed.
A claim that found no unattributed or uncertain lines exits `3`. A claim of a file that another
open session changed through the shell is recorded for the lines it finds but exits `1`, because that session keeps its turn.
`masons-mark claim --from <its id prefix> <path>` takes its change over.

`masons-mark wait` exits `0` when you can go ahead (its text says whether the edit tool or
the shell), `3` when waiting would not end and you have to act yourself, and `4` when the other
session still has the file after an hour (`--timeout <seconds>` changes that) or has stopped
working without committing. `--alone` waits until the shell can be used.

`masons-mark status` prints one line per other session, and what is running, for people to read:

```
Other sessions in this working tree (working = tool call in the last 15 min; live until 6 h quiet):
- Claude Code session 3f2a9c1b ("Checkout redesign"): working, last tool call 2 min ago; open lines in 2 file(s): src/app.py, tests/test_app.py
File turns (one session at a time changes a file through the shell):
- src/app.py: changed through the shell by Claude Code session 3f2a9c1b ("Checkout redesign"). It said: "Add the VAT column to the totals"
Commands that have not ended (this does not say whether they get anywhere):
- you: "Run the browser tests", for 12 min, in the background
- Claude Code session 3f2a9c1b ("Checkout redesign"): "Rebuild the search index", for 2 h 5 min, in the background
```

or `No other session is live or owns uncommitted lines in this working tree.` The turns are listed only when there are any. The format
may change between releases; do not parse it.

The last part helps to answer "is that still running, and is it still needed?" It lists the shell commands that Claude Code's own log shows as begun and not ended, with the
description the agent gave them, for every open session in the working tree and its subagents, ten for each session at most. Of the session that
asks, it lists the commands in the background and those of its subagents. The log does not say when somebody gives permission, so a command that
nothing was heard of yet is shown with "(or it still waits for permission)". It decides nothing and stores nothing. `not known` means that the log
or the record of the session could not be read in full, that nothing says whether it works in this working tree or in another one of the repository, or
that it is no Claude Code session. A process that an ended command left running (`nohup`, `&`) and a `Monitor` are not listed, and the
command of a subagent that was broken off can stay in the list until the session closes. `MASONS_MARK_LABELS=0` leaves this part out.

### Check what you are about to commit

In a shared folder, green tests can depend on a line that another agent has not committed, and red ones can be somebody else's fault. Both also
happen when you forget to name a file. So ask about the commit itself:

```
$ masons-mark check --run "python -m pytest -q" -- src/parser.py
masons-mark check: 1 file(s) on top of 4be1c02a, in a clean copy: python -m pytest -q
E   ImportError: cannot import name 'tokens' from 'lexer'
masons-mark check: FAILED (exit 1) on what this commit would contain, tree 8d1f0a6c3b2e. Nothing was committed.
```

It builds the tree that `masons-mark commit` would record for these paths, with your lines only, puts it in a clean copy outside the
repository, runs the command there, and deletes the copy. Others can commit while it runs. In the copy the change is staged on top of the last
commit, so a command that looks at `git diff --cached` works too.

- **What git ignores is not in the copy, unless you name it:** `--with .venv`, `--with node_modules` or `--with .env`. The copy gets its own, and a Python
  environment that you name is active in it, so this is a complete line:

  ```sh
  masons-mark check --with .venv --run "python -m pytest -q" -- src/parser.py tests/test_parser.py
  ```

  A virtual environment that is already active in your shell comes along by itself. It takes about a second for a large one, because its files are linked.
  Any other folder that you name is copied in full.
- **Your own package is the one of the copy.** One installed with `pip install -e .`, or a workspace package in `node_modules`, normally leads back to the shared
  folder, where the tests would meet everybody's lines. And with a virtual environment, what the command installs goes into the copy's and not into yours.
- **The full path of the shared folder means the copy,** in the command and in the variables it gets. So `/home/me/shop/.venv/bin/pytest` works too.
- **It says when it cannot answer.** If Python opens a file of the shared folder all the same, the result is `NOT CHECKED` with the names of the files.
- The command starts in the top folder of the copy, wherever you are. It runs through `bash`, and a pipe fails when any part of it does, so `pytest | tail -1`
  cannot hide a failure. When it fails in front of `| head` or `| grep -q`, which can stop early, there is no answer. (Where there is no `bash`, `sh` runs it and
  only the last part counts; it then says so.)
- `--timeout <seconds>` stops a command that hangs. What the command started ends with it, unless it left the process group on purpose (`setsid`).

Exit codes: `0` the command succeeded, `1` it failed, `2` usage error, `3` not checked and the text says why, `5` this commit would be refused. When you stop it, `130`
(Ctrl-C), `143` or `129`.

What it cannot see:

- **Which packages are installed.** The environment comes along as it is now, also with a package that another session installed for work that is not committed.
  When a list such as `pyproject.toml` or `package.json` has uncommitted changes, it says so. To test with what the commit asks for, let the command install first:
  `--run "uv sync && uv run pytest -q"`.
- **A script or program that goes to the shared folder by its full path.** `check` is a clean copy, not a sandbox. Python is watched for this, other programs are not, and
  neither is a Python that starts with `-S`, or without the variables of the check (`-I`, `-E`, `env -i`) outside an environment of the copy. In Python itself it does not
  see a file that is opened relative to an open folder above the shared one.
- **A Python that is no virtual environment, or one that you did not name and that is not active:** the system's, Conda's, a tool of `uv tool install`. It is used as it is,
  and what the command installs there stays there.
- **A change inside an installed file.** Files of an environment and of `node_modules` are the same files on disk as yours. Installers replace them, which is safe; a
  command that writes *into* an existing one changes yours too. (Scripts, settings and package records are real copies.)
- **Commit hooks, submodules and Git LFS.** The commit hooks do not run, so a hook that changes the commit is not part of the check. Submodules are empty in the copy.
  Files that Git LFS or another filter fetches need that filter's own settings.

### See what a commit would take

```sh
masons-mark preview                       # for people
masons-mark preview --json                # for an editor or a script
```

It shows each uncommitted change, who wrote it as far as that was reported, and whether `commit` would take it if you named all your files; when
the commit would be refused, why. It commits nothing and leaves the records, the index and your files as they are. Outside an agent,
name the session with `--session <id>` (`masons-mark status` lists them; the short form that it shows is enough while only one begins with it); `--leave-out <path>` looks at the commit without that file. Exit codes: `0` it would go through, `3` nothing to
commit, `5` it would be refused, `4` no answer, for instance during a merge, or with more than 300 changed files, or more than 200 MiB of them, counting the last commit's version, a staged one that differs from it, and the one in the folder.

In the JSON, `verdict` is `recorded` only when every change in the commit was reported as this session's own, the git hooks are in place and no agent's settings are seen to
report half of its edits. Otherwise a commit that would go through is `uncertain`, and `doubts` says why; without such a commit `verdict` repeats `state`. A changed file mode is an edit of its own, with `mode` and no lines; no edit tool reports one. An agent without a Mason's Mark hook that it can see is no doubt, since it may not be in use here: `agents` names it.
It is about who wrote the lines, not about whether they work: that is what `check` is for. Two things it leaves out: other commit hooks of the repository, which
can still refuse or change the real commit, and filters such as Git LFS, which git runs as usual when it reads your files.

### Is it set up right?

`masons-mark doctor` looks whether the git hooks are there and can run, whether the settings of Claude Code and Codex report the start and the end
of edits, for each tool that edits files, and whether a file holds lines of an edit whose start was lost. It exits `1` when it finds a problem. It knows the command as
`masons-mark install` prints it, and a few plain ways to start it. Anything else, such as a hook script of your own that calls Mason's Mark, it calls "not known", never fine. It reads the settings files; it does not run the hooks, and an agent may ignore a settings file for a reason of its own.

### Who else is here

Sessions come and go, and the others should know. After a command or an edit, a session is told once which other sessions
opened or closed in the working tree since its last call, and in which files a closed one left uncommitted lines:

```
Claude Code session 3f2a9c1b ("Checkout redesign") closed. It left uncommitted lines in app.py.
```

Claude Code sessions can also write to each other by name. A message is stopped before it is sent, with the reason, when several
open sessions have that name, when Claude Code made the name up (it looks like an id and is none), or when the text is about
another session's id or commit. To send it anyway, the agent puts the reader's session id in the message, or with a name that several have,
the `[ref]` that Claude Code lists behind it. This needs the `PreToolUse` entry for `SendMessage`, as in `examples/claude-code-settings.json`. `MASONS_MARK_NOTES=0` turns the notes and this check off; the check
needs the names, so `MASONS_MARK_LABELS=0` turns it off too.

### Hook files

`install` writes `.git/hooks/pre-commit`, `post-commit` and `post-rewrite`. A hook it did not write stays as it is, unless you use
`--force`, which keeps your old hook as `<name>.masons-mark-backup`.
Each shim records its own hash, so a shim you have edited (a local check appended,
say) is not overwritten by a reinstall either: `--force` keeps it as
`<name>.masons-mark-modified`. Copy your additions into the new shim. This needs the
shim's hash line: a shim whose hash line was removed or replaced reads like a hook written
by 0.1.0, which has no hash, so it is never judged: `install` and `uninstall` keep it as
`<name>.masons-mark-0.1.0` and leave it in place if that name is taken.
It also refuses to write into a `core.hooksPath` directory outside the repository,
because that would change every repository using it.

### Upgrading and removing

To upgrade, install the new tag. From 0.3.0 or later there is nothing else to do. From an older release, merge the agent settings again:
without them shell edits get no turns (0.1.x) and messages between sessions are not checked (0.2.0). The git hooks stay as they are.

To remove it: `masons-mark uninstall` deletes the hook shims it wrote and puts back any
hook they replaced. A shim you edited stays in place, named, and the command exits 1. A
hook written by 0.1.0 (or a shim without its hash line) cannot be judged: it is moved,
byte for byte, to `<hook>.masons-mark-0.1.0` instead, unless that name is taken. Do this in every repository first; then
`pipx uninstall masons-mark` or `uv tool uninstall masons-mark` removes the tool. If the hooks live in a directory outside the repository (a shared
`core.hooksPath`), it changes nothing unless you add `--force`. Then delete the `masons-mark hook` and `masons-mark message-hook` entries from your agent settings
and the lines about it from `CLAUDE.md` or `AGENTS.md`. If you want the records gone too, delete the directory `uninstall` names and `.git/masons-mark-commit.lock`.

## Configuration

All settings are environment variables.

| Variable | Effect |
|---|---|
| `MASONS_MARK_SESSION` | This session's identity. Checked first everywhere, then the agent's hook-payload `session_id`, then `CODEX_SESSION_ID`, then `CLAUDE_CODE_SESSION_ID`. |
| `MASONS_MARK_STATE_DIR` | Where ownership records live. Default `<git common dir>/masons-mark/` (per repository, mode 0700, never committed). When set, records go in a `masons-mark/` directory inside it; the directory you name is never modified. |
| `MASONS_MARK_ADOPT` | Comma-separated session-id prefixes (or `any`) whose lines you take over on purpose. |
| `MASONS_MARK_CLAIM` | Comma-separated paths whose unattributed lines are yours, for one commit. |
| `MASONS_MARK_ENFORCE` | `0` makes the staged-line guard report without blocking. |
| `MASONS_MARK_TURNS` | `0` turns off turns for shell edits: no command is refused and no commit is stopped for one. |
| `MASONS_MARK_ALLOW_AMEND` | `1` skips the amend guard for one command. |
| `MASONS_MARK_LIVE_TTL` | Seconds a session stays live after its last tool call. Default 21600 (6 h). |
| `MASONS_MARK_LOCK_WAIT` | Seconds `commit` and `repair` wait for another commit to finish, from 1 to 86400; any other value means the default, 120. Your commit hooks run under that lock, so raise it if they are slow. |
| `MASONS_MARK_NOTES` | `0` leaves out the notes about sessions that opened or closed, and the check of messages between sessions. |
| `MASONS_MARK_LABELS` | `0` shows a session by its id only: not which agent it is, its name or what it said. |
| `MASONS_MARK_COMMAND` | How to call this tool here, for example `uv run masons-mark`. Messages that tell an agent to run a command then print that. Default `masons-mark`. |
| `MASONS_MARK_OFF` | `1` turns everything off: no recording, no guards, whole-file commits. |

## Known limits

These are the cases where Mason's Mark can be wrong or silent. Each one prints a note
where it can.

- **A peer's shell edits can still go out with your commit in some cases.** The ownership record
  has no author for a change made through the shell. When no other live session has edit-tool lines in a
  file, your commit of that file takes every such line in it. (A path that is already staged is
  committed as staged, see below.) [Turns](#taking-turns-in-the-shell) refuse that commit when the writer is an open
  session and is known. They cannot when turns are off or not wired up for one of the
  sessions, when the change was made by a program no hook sees, when its session has ended, or in
  the cases below.
- **`check` is a clean copy, not a sandbox.** What it cannot see is listed [with the command](#check-what-you-are-about-to-commit).
- **Turns read a command's text to stop it, and that is a heuristic.** A command that hides which
  file it writes is not stopped; the change is found afterwards. And a name counts for more than
  a possibility: if your command names a file while another session's command writes the
  same file without naming it, the change is taken for yours. A command left running in the
  background (a server, a watcher) is a known writer only of files its command names. It is found by its command line, so
  another program of yours with the same one, started later, counts as that command.
- **A commit ends the record of its lines, also when it is undone.** After `git reset --soft`, or when `git rm --cached` is committed and the file
  stays in the folder, those lines are uncommitted again and nobody's. If a shell command of another session then changes the same file, or was
  already running, `commit` can take them as that session's without a word, and `preview` says so too. Commit them again first.
- **A file that exists only in the index has no turn.** If a session writes a file through the shell, stages it
  and then removes or restores the working copy, nothing on disk shows the change any more. Another session's
  plain `git commit` can take the staged copy along, as in 0.1.2.
- **Turns can refuse too much.** Changing one line of a file through the shell keeps every other
  session out of the whole file until it is committed or claimed. `git stash`, `git reset --hard` and
  other commands that change the whole tree are refused while another open session has uncommitted
  work a turn or the ownership record knows of. And when two commands that could each write anything
  overlap in time, a file changed in that time needs a claim.
- **A change that another session brings back needs a claim.** When session A changes a file through the
  shell, stashes it, and session B runs `git stash pop`, nothing on disk says whether B also changed it. The
  file is then in doubt for both until one of them claims it.
- **Some programs are taken at their word.** Ordinary calls of `pytest`, `mypy`, `git commit` and the like count
  as commands that change no file. A test, a plugin, a commit hook or an alias that does change one is not seen as the
  writer, and the change can be taken for that of another command that ran at the same time.
- **Turns that cannot save their record step aside.** When the disk is full, or another process holds the record for
  more than 8 seconds, a message says that turn-taking was skipped, and the command or commit is judged by the
  ownership record alone.
- **A home folder that hangs can still cost a refusal, in one case.** While another session's command is running, the hook
  looks in that session's transcript for the end of it. If the folder does not answer for several seconds, for example on a
  network disk, the hook can run into its time limit. The words in a message do not depend on that folder: they get
  two seconds, once the decision is made. What is not known by then is left out, so one name can be there and another not.
- **Without `ps`, or in another container,** nobody can see that an agent has died. Its turn then
  lasts until 6 hours after its last tool call, or until someone uses `claim --from`. Turns
  belong to one working tree; a linked worktree has its own.
- **An unseen write during your edit is credited to you.** What changed in a file between
  the hook before your edit-tool call and the hook after it is yours. If a process no hook
  sees (a formatter in another terminal, a peer's script) writes the same file in that time,
  its lines are credited to you too. If another session's edit of the file was open at the same
  moment, the lines are marked uncertain instead (see below).
- **An edit whose start was not reported has no certain author.** The hook before an edit tells your lines from what was
  there already. When it did not run (it failed, or your settings send only the end of a call), your commit of a file that
  you have to yourself takes these lines as before, and says so (for the file as a whole, also when you commit a part of it). In a file you share with a live session it asks for a
  `claim`. To other sessions these lines are yours, as always. An agent that sends no `tool_use_id` can hide a lost start: an earlier
  edit that was refused or failed left a start behind, and that is then taken for this one. An edit that was open while you upgraded from 0.5.0 can do the same, once per session and file. The other way round, a claim
  can be asked without need after more than 100 edits of one file that began and never ended, or for edits that were open during that upgrade.
- **A commit hook that stages files can add a peer's lines.** The commit command checks
  ownership and then runs your commit hooks. A hook that runs `git add` on a file
  (a formatter, say) stages the whole working file, including lines another live session
  has in it. Prefer hooks that check and do not stage.
- **A staged line can lend its credit to a peer's identical line.** If you stage a line,
  then remove it from the working file while keeping it staged, and a live peer adds
  the same text elsewhere, the record holds one credit for both copies, and it is
  yours. A plain commit can then stage the peer's copy. The record counts staged and
  working copies together.
- **Adjacent changes stop the commit.** When your change and another live session's
  change replace the same or neighbouring lines, `git diff` shows them as one block and
  nothing records which new line replaced which old one. The commit refuses (exit 5),
  and so does the other session's, so waiting does not help. Agree which session
  commits both changes; that one takes over the other's lines with
  `MASONS_MARK_ADOPT=<their id prefix>`. Or one of you undoes its change for a moment,
  the other commits, and the change goes back in.
- **Edits at the same moment have no author.** If two sessions' edit-tool calls on one
  file overlap in time, both changes are marked uncertain. Neither session can commit
  them until one claims them on purpose (`--claim <path>`). A line that appears while
  another session's edit of the file is still open is uncertain too, until that
  session's edit hook finishes and credits it.
- **The split matches lines by text.** If both you and another live session added an
  identical line (a blank line, a lone `}`), the split cannot tell which occurrence is
  yours and may commit theirs in place of yours. The commit command commits your count
  of that line and prints a `CHECK` line; look at `git show HEAD:<file>` before you push.
  A plain `git commit` is stricter: its index may hold their copy and nothing can tell,
  so the pre-commit hook refuses it. And when one of you removes such a line again, the
  remaining copies can no longer be told apart at all: they become uncertain, and
  neither session can commit them until one of you commits, goes quiet, or takes the
  other's lines with `MASONS_MARK_ADOPT`. This costs refusals on files where two
  sessions add and remove repeated lines at once; it never commits a line as the wrong
  session's without a `CHECK`, except in the staged-line case above.
- **A path that is already staged is committed as staged.** After `git mv`, `git add -p`
  or any edit made after staging, the commit takes the staged version and leaves your
  later edits in the working tree. It prints a `NOTE` when the working tree still
  differs. Run `git add <path>` first if the whole file is yours. In a file shared with
  a live session, a partial staging stops the commit instead, because the split would
  ignore it.
- **Shell edits have no author in the ownership record.** A change made by `sed`, a formatter or a script is
  recorded as unknown, whoever's turn it was. In a file where another live session has
  edit-tool lines the commit stops (exit 5) until you claim it. `claim` hands over every
  unknown or uncertain line in the file, including one another session wrote. When turns
  know that this session is still open, `claim` says so and exits 1, and the lines are
  yours in the record all the same. It never
  takes a line a known live session wrote, even after that session moved the file. That
  needs `MASONS_MARK_ADOPT`.
- **New, binary, deleted and symlinked files cannot be split.** If one is shared with a live
  session, the commit stops and says so.
- **Moving a file another session is editing.** Ownership belongs to a path. When a file
  is deleted, moved or renamed, its record keeps the uncommitted lines other live
  sessions had in it, so committing the deletion (and so the move) is refused until
  they have committed or gone quiet; moving the file back restores them. The lines at
  the new path are not tracked as theirs: committing only the new path, or a copy made
  with `cp`, carries them as the committer's. Check `masons-mark status` before moving
  a file someone else is working in.
- **A commit git did not finish is not settled.** When `git commit` is killed after it
  moved HEAD but before its post-commit hook ran (exit `7`), that commit's lines keep
  their credits until the file is next observed; `repair` moves the index but does not
  settle the commit, because settling twice would take credits from lines still open.
- **`--no-verify` skips both guards.** This is a coordination aid between cooperating
  agents. It does not stop anyone who wants to get around it. See [SECURITY.md](SECURITY.md).
- **A session id identifies a session, not a subagent.** Subagents that share their
  parent's id share its ownership.
- **Liveness is a time window.** A session that pauses for longer than the window loses
  its claim, and its lines are adopted (with a note) by the next committer.
- **Amend detection reads the parent `git` process's arguments** through `/proc` or
  `ps`. Where neither is available, the amend guard does nothing. `ps` (macOS) joins
  arguments with spaces, so there a commit message containing ` --amend` can be misread.
- **"Already pushed" means "on a remote-tracking branch".** A commit pushed by URL,
  without updating `origin/...` locally, is not seen as published by the amend guard.
- **The moment around a commit.** After a commit, the shared index is moved to the new
  HEAD while holding git's own `index.lock`, so a `git add` at that instant fails with
  "index.lock exists" and has to be repeated; it is never silently lost. Until the index
  has moved, the pre-commit hook refuses a plain commit that would undo the commit just
  made. If the update is interrupted, `masons-mark repair` (or the next `masons-mark
  commit`) finishes it. If the command is killed while it holds `index.lock`, the lock
  stays behind exactly as it would after a crashed git command: git then refuses to
  stage, and the remedy is git's own (check no git command is running, then delete
  `.git/index.lock`). Without the pre-commit hook none of this is checked: a plain
  commit by someone else in the moment before yours is not refused, and the command
  then warns that your commit may revert it and says how to check.
- **No identity, no split.** A command run without a session identity owns nothing. Its
  plain commits pass the staged-line guard (it might be you at a terminal), but
  `masons-mark commit` refuses a file in which a live session has uncommitted lines.
  Two checks apply to everyone: amending a commit that is already on a remote-tracking
  branch is refused, and so is a commit that would undo one `masons-mark commit` just
  made.
- **The edit hook and the shell must agree on who you are.** The edit hook takes the
  session id from its payload; the commit command, run from the agent's shell, takes it
  from the environment. If they differ (for example an agent started from inside
  another agent's shell, which inherits the outer id), the hook says so once and names
  the `MASONS_MARK_SESSION` value to set. Until then the commit command does not count
  those edits as yours and refuses rather than mis-commit.
- **Session ids are letters, digits and `._:@+-`.** Any other value (one containing a
  comma or a space, or starting with `!` or `?`, which the records use themselves)
  counts as no identity.
- **Binary files are keyed by their raw bytes.** A binary file under a git clean filter
  (LFS, for example) can lose its staged owner after its working copy is restored.
- **POSIX only.** It uses `fcntl` file locks; Windows is not supported.
- **Commits made before installation have no recorded owner,** so amending one from an
  identified session is refused. Make a follow-up commit, or set
  `MASONS_MARK_ALLOW_AMEND=1` for that command.

## How it is tested

A tool that decides what goes into your commits has to earn that.

- More than 1,000 tests run on Linux and macOS, on Python 3.10 to 3.13, against real throwaway git repositories.
- The part that reads shell commands was compared with the real thing: thousands of random commands
  ran in actual bash. That turned up mistakes, and after they were fixed no command wrote a file that
  Mason's Mark had said it would not.
- Random histories of several sessions are played through a new release and the one before it, to
  see that both refuse the same and record the same. For `check`, they also compare the tree it tested with the one the commit then made.
- About 300 faults are put into the code on purpose, one at a time, to see that the tests notice.
- Somebody who had never seen the tool followed this page from the top. For 0.5.0 that was an AI agent on an empty machine; it found two ways to get a
  wrong answer from `check`, both fixed before the release.
- The code is written with an AI agent and reviewed by a model from another vendor. That reviewer
  blocked 0.2.0 four times. Everything that held it back was fixed or taken out before release.

## Development

```sh
uv run --with pytest --with ruff ruff check .
uv run --with pytest pytest
```

Tests build throwaway repositories in a temporary directory and use no network. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
