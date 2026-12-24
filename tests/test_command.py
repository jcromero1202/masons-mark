"""The command that a message tells somebody to run."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from masons_mark import cli
from test_turns import Shared

from conftest import A, B, as_session, mm

CHANGE = "perl -pi -e 's/^line 3$/line 3 by A/' f.txt"
OTHER = "perl -pi -e 's/^line 9$/line 9 by B/' f.txt"


@pytest.fixture()
def tree(repo):
    return Shared(repo)


def test_messages_name_the_command_that_works_here(tree):
    tree.bash(A, CHANGE)
    env = {**as_session(B), "MASONS_MARK_COMMAND": "uv run  masons-mark"}
    given = {"session_id": B, "cwd": str(tree.path), "hook_event_name": "PreToolUse", "tool_name": "Bash",
             "tool_input": {"command": OTHER}, "tool_use_id": "k"}
    refused = json.loads(mm(tree.path, "hook", env=env, stdin=json.dumps(given)).stdout)["hookSpecificOutput"]
    assert refused["permissionDecision"] == "deny"
    text = refused["permissionDecisionReason"]
    assert "\n      uv run masons-mark wait f.txt\n" in text and "uv run masons-mark claim --from aaaaaaaa f.txt" in text
    commit = mm(tree.path, "commit", "-m", "x", "--", "f.txt", env=env)
    assert commit.returncode == 5 and "after all: uv run masons-mark claim <path>" in commit.stderr


def test_no_message_tells_somebody_to_run_a_fixed_command():
    """Only the package's name in front of its own messages, help texts and descriptions stay fixed."""
    told = re.compile(r"(?:run|Run|yours|over|BACKGROUND[^`]*|with|edits)[:\s\\n\"f]*`?masons-mark (?:claim|wait|repair|commit)\b")
    for name in ("ledger.py", "commit.py", "turns.py"):
        source = (Path(cli.__file__).parent / name).read_text()
        source = re.sub(r'""".*?"""', "", source, flags=re.S)
        assert "{L.COMMAND}" in source or "{COMMAND}" in source
        assert not told.search(source), (name, told.search(source))
