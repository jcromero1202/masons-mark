"""The wait for another commit's lock, and an interrupted-commit marker that cannot be deleted."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from masons_mark import commit as C
from masons_mark import ledger as L

from conftest import A, as_session, edit, git, mm


def test_the_lock_wait_is_configurable(repo, monkeypatch, capsys):
    held = C._lock(repo)
    start = time.monotonic()
    edit(repo, A, "line 3\n", "line 3 by A\n")
    out = mm(repo, "commit", "-m", "x", "--", "f.txt", env={**as_session(A), "MASONS_MARK_LOCK_WAIT": "1"})
    assert out.returncode == 4 and time.monotonic() - start < 30
    assert "another session held the commit lock for 1 s" in out.stderr
    assert "MASONS_MARK_LOCK_WAIT to more seconds (at most 86400)" in out.stderr
    monkeypatch.setattr(C, "_lock", lambda _: None)
    monkeypatch.setenv("MASONS_MARK_SESSION", A)
    monkeypatch.setenv("MASONS_MARK_LOCK_WAIT", "86400")
    monkeypatch.chdir(repo)
    assert C.run(["-m", "x", "--", "f.txt"]) == 4 and "more seconds" not in capsys.readouterr().err
    held.close()
    for bad in ("", "0", "-5", "soon", "86401", "9" * 309, "9" * 5000):
        monkeypatch.setenv("MASONS_MARK_LOCK_WAIT", bad)
        assert C.lock_wait_secs() == 120


def test_a_marker_that_cannot_be_deleted_is_reported(repo, state, monkeypatch, capfd):
    monkeypatch.setenv("MASONS_MARK_SESSION", A)
    monkeypatch.chdir(repo)
    edit(repo, A, "line 3\n", "line 3 by A\n")
    real = Path.unlink

    def stuck(self, *a, **k):
        if self.parent.name == "inflight" and self.suffix == ".json":
            raise PermissionError(13, "Permission denied")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", stuck)
    assert C.run(["-m", "x", "--", "f.txt"]) == 0      # the commit stands
    assert "could not remove the interrupted-commit marker" in capfd.readouterr().err
    assert L.repair_inflight(repo) == 1
    err = capfd.readouterr().err
    assert "could not be deleted" in err and str(L._marker(repo)) in err
    edit(repo, A, "line 9\n", "line 9 by A\n")
    assert C.run(["-m", "y", "--", "f.txt"]) != 0      # and the next one stops, naming the file
    assert str(L._marker(repo)) in capfd.readouterr().err
    monkeypatch.setattr(Path, "unlink", real)
    assert L.repair_inflight(repo) == 0 and L._marker(repo) is None


STUCK = """
import sys
from pathlib import Path
from masons_mark import cli
real = Path.unlink
def stuck(self, *a, **k):
    if self.parent.name != "inflight":
        return real(self, *a, **k)
    sys.stdin.readline()          # the reader has closed stderr by now
    raise PermissionError(13, "Permission denied")
Path.unlink = stuck
sys.exit(cli.main(["commit", "-m", "x", "--", "f.txt"]))
"""


def test_a_closed_stderr_does_not_turn_a_landed_commit_into_a_failure(repo):
    """Release review: the new warning raised BrokenPipeError after the commit, and the
    process ended with exit 120, which reads as "retry" and could commit twice."""
    edit(repo, A, "line 3\n", "line 3 by A\n")
    run = subprocess.Popen([sys.executable, "-c", STUCK], cwd=repo, text=True,
                           env={**os.environ, **as_session(A)},
                           stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    while "committed" not in run.stderr.readline():
        pass
    run.stderr.close()
    run.stdin.write("go\n")
    run.stdin.close()
    assert run.wait(timeout=60) == 0
    assert git(repo, "log", "-1", "--format=%s").stdout.strip() == "x"
