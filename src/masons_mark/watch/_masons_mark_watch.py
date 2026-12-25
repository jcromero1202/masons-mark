"""Runs at the start of every Python that a `masons-mark check` starts, and belongs to nothing else. It comes in through
`sitecustomize.py` beside it, or through a `.pth` file in the environment that the check made for itself.

The check runs a command in a clean copy. A package that was installed "editable" still points to the folder it
was installed from, the shared one, and the command would then test other people's unfinished work. So this
1. lets such a package point to the copy;
2. writes down each file of the shared folder that Python opens all the same. The check is then no check, and says so.

Any version of Python may read this file, and it must never be the reason that a command fails.
"""

import json
import os
import sys


def _watch(given):
    shared, copy, report = given["shared"], given["copy"], given["report"]
    # The Python that runs may be in the shared folder itself: its own files are not somebody's work.
    fine = [os.path.realpath(p) for p in (sys.prefix, sys.exec_prefix, sys.base_prefix)]
    fine = [p for p in fine if p.startswith(shared + os.sep)]
    folders, told = {}, set()

    def inside(path, folder):
        return path == folder or path.startswith(folder + os.sep)

    def in_shared(path):
        """Where this is in the shared folder, or None."""
        folder, name = os.path.split(os.path.abspath(path))
        if folder not in folders:
            folders[folder] = os.path.realpath(folder)
        real = os.path.join(folders[folder], name) if name else folders[folder]
        for one in (real, os.path.realpath(real)) if os.path.islink(real) else (real,):
            if inside(one, shared) and not any(inside(one, p) for p in fine):
                return one
        return None

    def moved(path):
        """The same place in the copy. What is not there stays as it is, and is written down when it is opened."""
        real = in_shared(path) if isinstance(path, str) and os.path.isabs(path) else None
        there = copy + real[len(shared):] if real else path
        return there if os.path.exists(there) else path

    def move(value):
        if isinstance(value, dict):
            return {k: move(v) for k, v in value.items()}
        return [move(v) for v in value] if isinstance(value, list) else moved(value)

    def move_all():
        sys.path[:] = [moved(p) for p in sys.path]
        for name, module in list(sys.modules.items()):      # the other way to install "editable": a table in a module
            if name.startswith("__editable__"):
                for table in ("MAPPING", "NAMESPACES"):
                    if isinstance(getattr(module, table, None), dict):
                        setattr(module, table, move(getattr(module, table)))

    def heard(event, args):
        if event not in ("open", "import"):
            return
        try:
            given = args[0 if event == "open" else 1]       # a compiled module is not opened, its import names the file
            path = in_shared(os.fsdecode(given)) if isinstance(given, (str, bytes)) else None
            if path and path not in told and len(told) < 20:
                told.add(path)
                out = os.open(report, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    os.write(out, (json.dumps(path) + "\n").encode())
                finally:
                    os.close(out)
        except Exception:
            pass

    move_all()
    sys.addaudithook(heard)
    return move_all


def begin():
    """Watch this process. A second call, after more packages were found, only lets those point to the copy too.
    The settings are in the environment, or beside this file when nobody passed them on."""
    try:
        if hasattr(sys, "_masons_mark_watch"):
            sys._masons_mark_watch()
            return
        given = os.environ.get("MASONS_MARK_CHECK")
        if not given:
            with open(os.path.splitext(os.path.abspath(__file__))[0] + ".json") as file:
                given = file.read()
        sys._masons_mark_watch = _watch(json.loads(given))
    except Exception:
        pass
