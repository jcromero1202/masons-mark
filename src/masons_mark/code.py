"""What Python code can do to files, read from its syntax tree and never by running it.

Only modules and calls that are recognised count. Code that does anything else may write any file.
"""

from __future__ import annotations

import ast
import os
import warnings
from collections.abc import Iterable

READS, NAMED, ANYTHING = 0, 1, 2   # as in `masons_mark.shell`
MAX_NAMES = 200
MAX_STEPS = 5_000   # of working out what a name stands for

#: Modules that write no file, unless they are handed one that is open for writing.
MODULES = frozenset("""
 __future__ argparse ast base64 binascii bisect calendar collections collections.abc concurrent.futures configparser
 contextlib copy csv dataclasses datetime decimal difflib email enum errno fnmatch fractions functools glob hashlib
 heapq hmac html html.parser http.client importlib.metadata io ipaddress itertools json keyword locale math numbers os os.path pathlib
 platform pprint random re secrets shlex signal stat statistics string struct sys textwrap threading time
 tokenize tomllib traceback typing unicodedata urllib.error urllib.parse urllib.request uuid yaml zlib zoneinfo
""".split())
_ONLY = {   # of these modules nothing else
    "os": frozenset("""F_OK R_OK W_OK X_OK access cpu_count curdir devnull environ fspath get_terminal_size getcwd getenv getpid
                       getppid getuid linesep listdir lstat name path pathsep readlink scandir sep stat uname walk""".split()),
    "sys": frozenset("""argv byteorder executable exit flags getsizeof maxsize platform prefix stderr stdin stdout version
                        version_info""".split())}
_OS_WRITES = frozenset({"chmod", "remove", "rename", "replace", "truncate", "unlink", "utime"})
_PATH_WRITES = frozenset({"chmod", "rename", "touch", "unlink", "write_bytes", "write_text"})
_NO_NAMES = frozenset("breakpoint compile delattr eval exec getattr globals locals setattr vars".split())
_NO_ATTRIBUTES = frozenset("""FileIO FileType URLopener builtins codecs copy_into hardlink_to lchmod link_to move move_into open_code
                              os posix shutil subprocess symlink_to sys urlretrieve""".split())
_DUNDER = frozenset({"__doc__", "__file__", "__name__", "__version__"})
_HOW = frozenset({"mode", "encoding", "errors", "newline", "buffering"})


class _Unknown(Exception):
    pass


def judge(text: str, folders: Iterable[str] = ()) -> tuple[int, set[str]]:
    """What this code can do, and the names of the files it writes. A module in `folders` may be the one imported."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            code = _Code(ast.parse(text), tuple(folders))
        return (NAMED if code.targets else READS), code.targets
    except (_Unknown, SyntaxError, ValueError, RecursionError, MemoryError):
        return ANYTHING, set()


class _Code:
    def __init__(self, tree: ast.AST, folders: tuple[str, ...]) -> None:
        self.folders, self.targets = folders, set()
        self.modules: dict[str, str] = {}                      # the name in this code, and the module it stands for
        self.paths: set[str] = set()                           # names for `pathlib.Path`
        self.given: dict[str, list[ast.expr | None]] = {}      # every value a name can have; None: not known
        self.busy: set[str] = set()
        self.steps = 0
        nodes = list(ast.walk(tree))
        for node in nodes:
            self.binds(node)
        self.fine: set[int] = set()                            # nodes that the call around them has settled
        for node in nodes:
            if isinstance(node, ast.Call):
                self.call(node)
        for node in nodes:
            if isinstance(node, ast.Attribute):
                self.attribute(node)
        for node in nodes:
            if isinstance(node, ast.Name) and id(node) not in self.fine:   # `os` too, unless its use was settled above
                name = node.id
                if name in _NO_NAMES or name == "open" or self.modules.get(name) in _ONLY \
                        or (name.startswith("__") and name not in _DUNDER):
                    raise _Unknown

    # ── what the names stand for ─────────────────────────────────────────

    def module(self, name: str) -> None:
        top = name.split(".")[0]
        if name not in MODULES or any(os.path.exists(os.path.join(f, top + ".py")) or os.path.exists(os.path.join(f, top, "__init__.py"))
                                      for f in self.folders):
            raise _Unknown

    def binds(self, node: ast.AST) -> None:
        def give(name: str, value: ast.expr | None) -> None:
            self.given.setdefault(name, []).append(value)

        if isinstance(node, ast.Import):
            for a in node.names:
                self.module(a.name)
                name = a.asname or a.name.split(".")[0]
                self.modules[name] = a.name if a.asname else name
                give(name, None)
        elif isinstance(node, ast.ImportFrom):
            self.module("" if node.level else node.module or "")
            for a in node.names:
                if a.name in _NO_ATTRIBUTES or a.name in ("*", "open") or a.name not in _ONLY.get(node.module or "", {a.name}):
                    raise _Unknown
                if (node.module, a.name) == ("pathlib", "Path"):
                    self.paths.add(a.asname or a.name)
                else:
                    give(a.asname or a.name, None)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    give(target.id, node.value)
                    target.ctx = ast.Load()   # settled
        elif isinstance(node, (ast.For, ast.comprehension)):
            if isinstance(node.target, ast.Name) and isinstance(node.iter, (ast.Tuple, ast.List)):
                for item in node.iter.elts:
                    give(node.target.id, item)
                node.target.ctx = ast.Load()
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            give(node.id, None)
        elif isinstance(node, ast.arg):
            give(node.arg, None)
        elif name := getattr(node, "name", None) or getattr(node, "rest", None):   # a function, `except ... as`, `case`
            if isinstance(name, str) and not isinstance(node, ast.alias):
                give(name, None)

    def values(self, node: ast.expr | None) -> set[str]:
        """Every text this expression can be."""
        found: set[str] = set()
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise _Unknown
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found = {node.value}
        elif isinstance(node, ast.Name) and node.id in self.given and node.id not in self.busy:
            self.busy.add(node.id)
            found = set().union(*(self.values(v) for v in self.given[node.id]))
            self.busy.discard(node.id)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Add)):
            left, right = self.values(node.left), self.values(node.right)
            if len(left) * len(right) <= MAX_NAMES:
                found = {os.path.join(a, b) if isinstance(node.op, ast.Div) else a + b for a in left for b in right}
        elif isinstance(node, ast.JoinedStr):
            found = {""}
            for part in node.values:
                if isinstance(part, ast.FormattedValue) and (part.format_spec or part.conversion != -1):
                    raise _Unknown
                more = self.values(part.value if isinstance(part, ast.FormattedValue) else part)
                if len(found) * len(more) > MAX_NAMES:
                    raise _Unknown
                found = {a + b for a in found for b in more}
        elif isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords and self.is_path(node.func):
            found = self.values(node.args[0])
        if not found or len(found) > MAX_NAMES or max(map(len, found)) > 4096:
            raise _Unknown
        return found

    def is_path(self, func: ast.expr) -> bool:
        if isinstance(func, ast.Name):
            return (func.id in self.paths or func.id == "str") and func.id not in self.given
        return isinstance(func, ast.Attribute) and func.attr == "Path" and self.base(func) == "pathlib"

    def base(self, node: ast.Attribute) -> str | None:
        return self.modules.get(node.value.id) if isinstance(node.value, ast.Name) else None

    # ── what it does ─────────────────────────────────────────────────────

    def call(self, node: ast.Call) -> None:
        func, args = node.func, node.args
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if name not in {"open", "copy", *_OS_WRITES, *_PATH_WRITES}:
            return
        module = self.base(func) if isinstance(func, ast.Attribute) else None
        whole = not any(isinstance(a, ast.Starred) for a in args) and all(k.arg for k in node.keywords)
        if name == "open":
            on_path = isinstance(func, ast.Attribute) and not module
            options = {k.arg: k.value for k in node.keywords}
            how = args[0 if on_path else 1:]
            modes = [m.value if isinstance(m, ast.Constant) else None for m in [*how[:1], *(v for k, v in options.items() if k == "mode")]]
            if not whole or not options.keys() <= _HOW or not (on_path or args) or not all(isinstance(m, str) for m in modes):
                raise _Unknown
            if any(set(m) - set("rbtU") for m in modes):
                self.targets |= self.values(func.value if on_path else args[0])
        elif not isinstance(func, ast.Attribute):
            return   # a function of its own with such a name
        elif name == "copy":
            if args or node.keywords:
                raise _Unknown
        elif module == "os" and name in _OS_WRITES:
            two = name in ("rename", "replace")
            if not whole or node.keywords or len(args) < 1 + two:
                raise _Unknown
            for arg in args[:1 + two]:
                self.targets |= self.values(arg)
        elif name == "replace" and whole and len(args) != 1 and all(k.arg not in ("target",) for k in node.keywords):
            pass   # of a text or a date
        elif name in _PATH_WRITES or name == "replace":
            if not whole or (name in ("rename", "replace") and (node.keywords or len(args) != 1)):
                raise _Unknown
            for path in [func.value, *(args if name in ("rename", "replace") else [])]:
                self.targets |= self.values(path)
        elif name not in ("remove", "truncate"):   # those of a list, or of a file that is open for writing
            raise _Unknown
        self.fine.add(id(func))
        if module:
            self.fine.add(id(func.value))

    def attribute(self, node: ast.Attribute) -> None:
        if id(node) in self.fine:
            return
        module, name = self.base(node), node.attr
        if module in _ONLY and name in _ONLY[module]:
            self.fine.add(id(node.value))
        elif name in _NO_ATTRIBUTES or name in ("open", "copy", "replace") or name in _PATH_WRITES \
                or (name.startswith("__") and name not in _DUNDER):
            raise _Unknown
