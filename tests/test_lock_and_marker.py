"""The wait for another commit's lock, and an interrupted-commit marker that cannot be deleted."""

from __future__ import annotations

import time
from pathlib import Path

from masons_mark import commit as C
from masons_mark import ledger as L

from conftest import A, as_session, edit, mm


def test_the_lock_wait_is_configurable(repo, monkeypatch):
    held = C._lock(repo)
    start = time.monotonic()
    edit(repo, A, "line 3\n", "line 3 by A\n")
    out = mm(repo, "commit", "-m", "x", "--", "f.txt", env={**as_session(A), "MASONS_MARK_LOCK_WAIT": "1"})
    assert out.returncode == 4 and time.monotonic() - start < 30
    assert "another session held the commit lock for 1 s" in out.stderr
    held.close()
    for bad in ("", "0", "-5", "soon", "86401", "9" * 309, "9" * 5000):
        monkeypatch.setenv("MASONS_MARK_LOCK_WAIT", bad)
        assert C.lock_wait_secs() == 120


def test_a_marker_that_cannot_be_deleted_is_reported(repo, state, monkeypatch, capsys):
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
    assert "could not remove the interrupted-commit marker" in capsys.readouterr().err
    assert L.repair_inflight(repo) == 1
    err = capsys.readouterr().err
    assert "could not be deleted" in err and str(L._marker(repo)) in err
    edit(repo, A, "line 9\n", "line 9 by A\n")
    assert C.run(["-m", "y", "--", "f.txt"]) != 0      # and the next one stops, naming the file
    assert str(L._marker(repo)) in capsys.readouterr().err
    monkeypatch.setattr(Path, "unlink", real)
    assert L.repair_inflight(repo) == 0 and L._marker(repo) is None
