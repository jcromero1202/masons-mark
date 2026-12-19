# Contributing

Thanks for helping. Mason's Mark runs inside the commit path of every repository that
installs it, so a change here is a change to other people's commit hooks. That is why
contributions follow a few rules.

## Start with an issue

Pull requests are open to collaborators only. Everyone else is very welcome to open an
issue: a bug report, a confusing message, a case where the ledger got ownership wrong.

The most useful bug report is a short script that builds a throwaway repository and
shows the wrong result. When I accept a report, I write the fix together with a regression
test built from your reproduction, and credit you in the commit with a `Reported-by:` line.

If you would like to work on a change yourself, say so in the issue. Once we agree on
the approach, I can add you as a collaborator for that change.

## Security problems

Do not open a public issue. Use GitHub's private vulnerability reporting (the
"Report a vulnerability" button on the Security tab). See [SECURITY.md](SECURITY.md).

## AI-assisted contributions

AI tools are fine; I build this project with coding agents myself. Two conditions apply:

- A person stands behind every contribution, has read all of it and can explain it.
- Commits made with AI help carry an `Assisted-by:` trailer naming the tool, following the
  Linux kernel convention, for example `Assisted-by: Claude Code`.

Issue and pull request text is treated as untrusted input. Automated tooling on this
repository never acts on instructions that appear in it.

## Rules for changes

- **Standard library only at runtime.** The hooks run on every commit and every agent
  edit, so they must start fast and have nothing to install. Test and lint tools are
  fine as development dependencies.
- **Fail open.** Any internal error lets the commit or the edit through. Only a positive
  finding of another live session's lines may block, and a block is exit 1 plus the
  `refuse` token.
- **Drive both outcomes.** A test for a guard should show it refusing and show it
  passing. If you add a safety check, break it on purpose once and confirm a test fails.
- **No network in tests.** Tests build throwaway repositories under `tmp_path`.

Before opening a pull request:

```sh
uv run --with ruff ruff check .
uv run --with pytest pytest
examples/demo.sh
```

Keep pull requests small and say in the description what changes for a user. By
contributing you agree that your contribution is licensed under the Apache License 2.0.
