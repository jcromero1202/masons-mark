# Contributing

Thanks for helping. A few things keep this project easy to work on:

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
