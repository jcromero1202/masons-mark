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
- `git commit --amend` rewriting a commit that another session made, or a commit that
  is already on a remote.
- Attribution drift: a committed line's credit is retired, so it cannot be handed to the
  next identical line someone writes.

## What it does NOT protect against

- **Anyone who wants to get around it.** `git commit --no-verify` skips both guards.
  `MASONS_MARK_OFF=1`, `MASONS_MARK_ADOPT=any` and `MASONS_MARK_ALLOW_AMEND=1` are
  deliberate overrides. Deleting the hook files or the state directory removes it.
- **Forged identity.** A session's identity is an environment variable. Any process can
  set any value.
- **Unattributed edits.** Changes made by shell commands, formatters, scripts or editors
  without a hook are recorded as unknown until someone claims them. A claim is trusted.
- **Tampering with state.** Ownership records live in `<git common dir>/masons-mark/`
  (mode 0700). Anyone who can write there can change them.
- **Mistakes the split cannot see.** The split matches lines by text; see Known limits
  in the README.

## Data it stores

Line hashes (a truncated SHA-1 of each changed line, prefixed by `+` or `-`), path
hashes, session ids, commit ids and timestamps. It never stores file content or paths
in clear text. The state directory is inside `.git`, so it is never committed.

## Reporting a problem

Please report a vulnerability privately through the repository's security advisory
feature. Please keep it out of public issues. Include the version, your platform, and steps to
reproduce. You should get a reply within a week.
