# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.1.1] - 2026-12-21

A fix release after an independent review of 0.1.0. Upgrading needs no migration: an
unedited 0.1.0 hook is recognised and replaced by `masons-mark install`, and an
interrupted-commit marker left by 0.1.0 is still honoured.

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
  refused, because nothing can tell whose copy is staged.
- Interrupted-commit recovery is per worktree, records the commit's parent and tree,
  and moves the index only when that commit is found in the branch's history. A later
  commit that undid the change is reported, not re-applied. An unreadable marker is
  kept and reported.
- When an error comes after HEAD moved, the commit command no longer claims a commit
  another session made: it proves the commit by parent and tree, or exits 7.
- `install` and `uninstall` no longer overwrite or delete a hook shim you edited. Each
  shim records its own hash; an edited one is kept (`<hook>.masons-mark-modified` with
  `--force`), and `uninstall` leaves it in place and exits 1.
- The pre-commit refusal counts additions and removals separately ("1 added and 1
  removed line(s)"), and a quiet session's contested replacement is reported the same
  way.

### Changed

- The commit command still commits text that both sessions wrote, taking only this
  session's count of it and printing the `CHECK` line, rather than refusing as the
  review proposed. Refusing would stop any two sessions that each add a blank line to
  one file. Plain commits are refused, as above. See Known limits in the README.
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
