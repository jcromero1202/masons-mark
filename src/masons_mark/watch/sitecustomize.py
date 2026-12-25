"""The way in for `_masons_mark_watch`: Python imports a module of this name when it starts."""

import os
import sys

try:
    import _masons_mark_watch
    _masons_mark_watch.begin()
except Exception:
    pass
# and then the file of this name that would have run without this one
try:
    _here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p) != _here]
    del sys.modules["sitecustomize"]
    import sitecustomize  # noqa: F401
except ImportError:
    sys.modules["sitecustomize"] = sys.modules.get("sitecustomize") or type(sys)("sitecustomize")
