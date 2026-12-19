# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.1.0] - Unreleased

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
