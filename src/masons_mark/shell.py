"""What a shell command can do to the files of a repository, read from its text.

Turn-taking (``masons_mark.turns``) uses the answer for two things only: to stop a command
before it writes a file another session is writing, and to leave a command that cannot have
written a file out of the list of possible writers. Who wrote a file is decided from the
disk, never from this text. The default is "anything": a program it does not know, or text
that ``masons_mark.lexer`` cannot divide for certain, may write any file.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from glob import glob
from pathlib import Path

from . import lexer
from .lexer import LIVE, Command, hidden, shown

READS, NAMED, ANYTHING = 0, 1, 2   # only reads; writes files the text names; may write any file
MAX_SCRIPT_CHARS = 400_000

#: Programs that leave repository files alone, apart from a redirect, which is read separately.
READERS = frozenset("""
 [ [[ : ag awk base64 basename break bzcat cat cd cmp column comm continue curl cut date
 declare df diff dig dirname docker done du echo egrep esac exit export false fgrep fi file fold free
 gawk getent gh grep gzip head hostname id ip journalctl jq kill less local ls lsof masons-mark
 md5sum mkdir mktemp more mypy nl nproc od paste pgrep ping pkill podman popd printf ps psql pushd pwd pyflakes
 pyright pytest read readlink realpath return rev rg rmdir seq set sha1sum sha256sum shasum shift
 sleep sort source . ssh stat strings sw_vers systemctl tac tail test tmux top tr trap true tsc type
 ulimit umask uname uniq unset uptime wait wc which whoami yq zcat zgrep
""".split())
#: How some of them do write files after all.
READER_WRITES = {name: re.compile(how) for names, how in {
    "yq": r"\s(?:-\w*i|--inplace)", "tsc": r"^(?!.*--noEmit)", "gzip": r"^(?!.*\s-\w*[clt])",
    "gh": r"\s(?:checkout|clone|download|sync)\b", "docker podman": r"\s(?:run|exec|compose|cp|build|start)\b",
    "source .": r"^\S+\s(?!\S*(?:venv/bin/activate|\.env)$)", "trap": r"^\S+\s+[^-\s]", "diff": r"\s--output",
    "psql": r"\s(?:-\w*[oL]|--output|--log-file)|\\(?:o|g|copy|w)\b", "uniq": r"\s[^-\s]\S*\s+[^-\s]",
    "tmux": r"^\S+\s+(?!ls$|list-|capture-pane|display|has-session|show)"}.items() for name in names.split()}
_AWK_WRITES = re.compile(r"\s-\w*[if]|\bsystem\s*\(|inplace")
#: Python modules run with `python -m` that leave repository files alone.
READER_MODULES = frozenset({"pytest", "unittest", "json.tool", "py_compile", "pyflakes", "mypy", "site",
                            "masons_mark", "compileall"})
WRITERS = frozenset({"tee", "truncate", "rm", "cp", "mv", "touch", "ln", "install", "chmod"})
#: Writers whose last argument alone is the file they write, or the folder they write into.
COPIERS = frozenset({"cp", "mv", "ln", "install"})
_COPY_OPTION = re.compile(r"-[aCDdfHiLnPpRrsuvx]+|-m|--(?:archive|force|no-clobber|preserve\S*|recursive|symbolic|update|verbose|mode=\S+)")
#: Writers that change what a link points at, not the link.
THROUGH_LINKS = frozenset({"tee", "truncate", "touch", "cp", "install", "chmod"})
GIT_READERS = frozenset("""
 add archive blame branch bundle cat-file check-ignore commit config describe diff fetch for-each-ref
 grep hash-object log ls-files ls-remote ls-tree merge-base push read-tree reflog remote rev-list
 rev-parse shortlog show status tag worktree
""".split())
#: Words that only run what follows them.
KEYWORDS = frozenset({"{", "!", "if", "then", "elif", "else", "do", "while", "until", "time", "nice",
                      "timeout", "env", "command", "exec", "sudo", "nohup", "setsid", "stdbuf", "uv", "uvx",
                      "run", "npx", "poetry", "pipenv"})
TAKES_VALUE = frozenset({"--project", "--with", "--group", "--python", "--extra", "-u"})
_SKIP_WORD = re.compile(r"\w+=.*|-?\d+[smh]?|--?\w[\w-]*(?:=\S*)?|}", re.DOTALL)
_CLUSTER = {"curl": re.compile(r"-[0-9#aBfgGiIjkLlnNpqRsSvZ]*([oODcKJ])(.*)", re.DOTALL),
            "sort": re.compile(r"-[bdfghiMnRrVcCmsuz]*(o)(.*)", re.DOTALL)}
_CURL_WRITES = re.compile(r"--(?:remote-|dump-header|cookie-jar|trace|stderr|config|output-dir|etag-save|libcurl|hsts|alt-svc)")

#: A `sed` script that writes a file or runs a command, and a `perl` one that may.
_SED_WRITES = re.compile(r"(?:^|[\s;{}!$/\d])[wWe](?:\s|$)|[/|,#:@][gpiIm\d]*[we][gpiIm\d]*(?:\s|;|}|$)")
_PERL_WRITES = re.compile(r"\b(?:open|unlink|rename|system|exec|link|symlink|truncate|sysopen|require|do|eval|use|qx|utime)\b"
                          r"|`|[/|,#}]\w*e\w*\s*(?:;|}|$)")
_PATH_IN_CODE = re.compile(r"(?<=['\"])[\w.@+/-]{3,300}(?=['\"])")
#: A quoted name with a suffix that `_PATH_IN_CODE` does not take: one with a space, or put together.
_ODD_PATH = re.compile(r"""(['"])(?=[^'"\n]*[^'"\n\w.@+/-])[^'"\n]*\.\w{1,8}\1""")
_CODE_READ_OPEN = re.compile(r"(?<!\.)\bopen\((?:[^()\n,]|\([^()\n]*\))*(?:,\s*(?:mode=)?['\"]r[bt]?['\"]|,\s*(?:encoding|errors|newline)=[^,()\n]+)*\)"
                             r"|\.open\((?:\s*(?:mode=)?['\"]r[bt]?['\"])?(?:,?\s*(?:encoding|errors|newline)=[^,()\n]+)*\)")
_CODE_WRITES = re.compile(r"write_text|write_bytes|\.write\(|\.writelines\(|\.touch\(|\.unlink\(|\.rename\(|\.rmdir\(|\.chmod\("
                          r"|os\.(?:remove|replace|rename|unlink|truncate|chmod)|\bdump\(|\bopen\(")
_CODE_FINDS = re.compile(r"sys\.argv|\bglob\(|iterdir\(|\.walk\(|listdir\(|scandir\(|import_module\(|environ|\binput\(")
_CODE_RUNS = re.compile(r"subprocess|os\.system|os\.exec|os\.spawn|os\.popen|os\.(?:sym)?link|os\.open|Popen|runpy|shutil|\bexec\(|\beval\("
                        r"|__import__|symlink_to|hardlink_to|fileinput|sqlite3|ZipFile|extract(?:all)?\(|urlretrieve|savefig|\.save\("
                        r"|\.to_(?:csv|json|excel|parquet)\(|\.replace\((?:[^,()\n]|\([^()\n]*\))*\)")
_CODE_IMPORT = re.compile(r"^[ \t]*(?:from[ \t]+(\.*[\w.]*)[ \t]+import|import[ \t]+([\w., \t]+))|;[ \t]*(?:from|import)[ \t]+([\w.]+)", re.M)
_WHOLE_TREE = re.compile(r"(?:stash(?!\s+(?:list|show|drop|pop|apply|branch)\b)|reset\s+--(?:hard|merge|keep)"
                         r"|clean\s+-\w*f|checkout\s+(?:-f\s+)?(?:--\s+)?\.(?:\s|$)|restore\s+(?:-\S+\s+)*\.(?:\s|$))")
_ROOT = "@checkout@"   # stands for the repository's absolute path in code, whose own characters must not be read


@dataclass
class Reach:
    level: int
    names: set[str] = field(default_factory=set)   # repository-relative files or folders it writes
    hints: set[str] = field(default_factory=set)   # folders a script mentions: a possible writer, never a reason to refuse
    whole_tree: bool = False                       # `git stash`, `git reset --hard` and the like


def _full(path: str, cwd: str) -> str:
    """The absolute path. Folders are followed, the last component is not: a link is itself and
    not what it points at."""
    full = os.path.join(cwd, os.path.expanduser(path)).rstrip("/") or "/"
    head, tail = os.path.split(full)
    return os.path.realpath(full) if tail in ("", ".", "..") else os.path.join(os.path.realpath(head), tail)


def _within(full: str, root: str) -> str | None:
    real_root = os.path.realpath(root)
    if full == real_root or not full.startswith(real_root + os.sep):
        return None
    rel = os.path.relpath(full, real_root)
    return None if rel == ".git" or rel.startswith(".git" + os.sep) else rel


def relative(path: str, cwd: str, root: str) -> str | None:
    """`path` as a repository-relative name, or None when it lies outside the repository."""
    return _within(_full(path, cwd or root), root)


def covers(name: str, rel: str) -> bool:
    """Whether a name a command gives (a file or a folder) can stand for this file."""
    return rel == name or rel.startswith(name.rstrip("/") + "/")


def _settled(word: str, cwd: str) -> str:
    """`app/[slug]/page.tsx` without quotes means the file of that name when the pattern fits nothing."""
    if "[" in word and not re.search(r"[$*?`{]", word):
        name = os.path.join(cwd, os.path.expanduser(word))
        if not glob(shown(name)) and os.path.lexists(shown(name)):
            return lexer.without_globs(word)
    return word


def _start(commands: Sequence[Command], cwd: str) -> tuple[Command | None, str]:
    """The `cd` a command opens with, and the folder everything after it runs in."""
    for n, c in enumerate(commands):
        if c.outputs or c.before in ("|", "|&", "||"):
            break   # its files are written in the old folder; a pipe's `cd` moves nothing; `||` may not run it
        if c.top and c.words[:1] == ["cd"] and c.after in ("&&", ";", "\n", "||", ""):
            to = _settled(c.words[-1], cwd) if len(c.words) == 2 else "$"
            if next((d.after for d in commands[n:] if d.top and d.after not in ("&&", "||", "|", "|&")), "") == "&":
                break   # the whole line runs in the background, its `cd` as well
            folder = os.path.normpath(os.path.join(cwd, os.path.expanduser(shown(to))))
            return (c, folder) if to != "-" and not LIVE.search(to) and os.path.isdir(folder) else (None, cwd)
        if c.words[:1] != ["set"] and not (c.top and all(re.match(r"(?:\w+=|export$)", w) for w in c.words)):
            break
    return None, cwd


def start_dir(command: str, cwd: str) -> str:
    """Where a command that opens with `cd <folder> &&` does its work."""
    return _start(lexer.read(command) or (), cwd)[1]


class _Reader:
    def __init__(self, cwd: str, root: str, moves: bool) -> None:
        self.cwd, self.root = cwd, root
        self.moves = moves   # it changes folder midway, so a relative name is not where it seems to be
        self.level, self.names, self.hints, self.whole_tree = READS, set(), set(), False
        self.scripts: dict[str, str | None] = {}   # files this command writes itself, and then may run
        self.links: set[str] = set()               # names that this command may turn into links

    # ── names ────────────────────────────────────────────────────────────

    def lost(self, word: str) -> bool:
        return self.moves and not word.startswith(("/", "~"))

    def outside(self, word: str) -> bool:
        """An absolute path that is certainly not in the repository, variables and all."""
        fixed = shown(LIVE.split(word, maxsplit=1)[0])
        if not fixed.startswith("/") or ".." in word:
            return False
        head, tail = os.path.split(fixed)
        full, root = os.path.join(os.path.realpath(head), tail), os.path.realpath(self.root)
        if fixed == word:
            return _within(_full(fixed, "/"), self.root) is None
        return not root.startswith(full) and not full.startswith(root + os.sep)

    def write(self, words: Iterable[str], through: bool = False) -> None:
        """These files, or everything in these folders, are written."""
        for word in words:
            word = _settled(word, self.cwd)
            if LIVE.search(word) or self.lost(word):
                self.level = self.level if self.outside(word) else ANYTHING
                continue
            full, root = _full(shown(word), self.cwd), os.path.realpath(self.root)
            self.scripts[full] = None   # not read here, and it may run
            if any(covers(link, full) and (through or link != full) for link in self.links):
                self.level = ANYTHING
            for path in {full, os.path.realpath(full)} if through else {full}:
                if (root + os.sep).startswith(path.rstrip("/") + os.sep):
                    self.level = ANYTHING
                elif rel := _within(path, self.root):
                    self.names.add(rel)
                    self.level = max(self.level, NAMED)

    # ── code ─────────────────────────────────────────────────────────────

    def judge(self, text: str) -> int:
        """What Python text can do to files."""
        if len(text) > MAX_SCRIPT_CHARS or _CODE_RUNS.search(text) or self._imports_local(text):
            return ANYTHING
        if not _CODE_WRITES.search(_CODE_READ_OPEN.sub("", text)):
            return READS
        return ANYTHING if self.moves or _CODE_FINDS.search(text) or _ODD_PATH.search(text) else NAMED

    def _imports_local(self, text: str) -> bool:
        """Whether the code imports a module of this repository, which may do the writing."""
        for frm, plain, inline in _CODE_IMPORT.findall(text):
            for item in (frm or plain or inline).split(","):
                top = item.strip().split(" ")[0]
                if top.startswith("."):
                    return True
                top = top.split(".")[0]
                if not top or top in sys.stdlib_module_names:
                    continue
                for base in (self.cwd, self.root, os.path.join(self.root, "src")):
                    if os.path.isdir(os.path.join(base, top)) or os.path.isfile(os.path.join(base, top + ".py")):
                        return True
        return False

    def python_text(self, text: str, known: bool) -> None:
        """Python text that this command holds itself, with the paths it names."""
        level = self.judge(text) if known else ANYTHING
        if level == READS or len(text) > MAX_SCRIPT_CHARS:
            self.level = max(self.level, level)
            return
        if _CODE_WRITES.search(_CODE_READ_OPEN.sub("", text)) or re.search(r"\bexec\(\s*open", text):
            # Which of the paths in the text it writes cannot be known, so all of them count.
            for spelling in sorted({self.root, os.path.realpath(self.root)}, key=len, reverse=True):
                text = text.replace(spelling + "/", _ROOT + "/")
            paths, files = set(_PATH_IN_CODE.findall(text)), False
            for path in paths:
                real = path.replace(_ROOT, self.root)
                rel = None if self.lost(real) else relative(real, self.cwd, self.root)
                if rel and os.path.isdir(os.path.join(self.root, rel)):
                    self.hints.add(rel)
                elif rel and (Path(rel).suffix or "/" in path or os.path.isfile(os.path.join(self.root, rel))):
                    files = True
                    self.write([hidden(real)], through=True)
            if not files and not any(p.startswith("/") for p in paths):
                level = ANYTHING   # it writes and names no file: the path is put together while it runs
        self.level = max(self.level, level)

    def script(self, word: str) -> None:
        """A script it runs. Its arguments are not known to it, so one on disk that writes may write anything."""
        full = _full(shown(word), self.cwd)
        if LIVE.search(word) or self.lost(word):
            self.level = ANYTHING
        elif written := [k for k in self.scripts if covers(k, full)]:   # what is on disk now is not what will run
            text = self.scripts[full] if written == [full] else None
            self.python_text(text or "", text is not None)
        else:
            try:
                with open(full, encoding="utf-8") as handle:
                    text = handle.read(MAX_SCRIPT_CHARS + 1)
            except (OSError, ValueError):
                text = "exec("
            self.level = max(self.level, READS if full.endswith(".py") and self.judge(text) == READS else ANYTHING)

    # ── commands ─────────────────────────────────────────────────────────

    def command(self, c: Command, fed: Command | None) -> None:
        """One simple command. `fed`: the one whose output it reads."""
        words = _words(c.words)
        self.write(c.outputs, through=True)
        if c.documents and len(c.outputs) + len(words) == 2 and not c.appends and words[0] in ("cat", "tee"):
            to = _settled((c.outputs or words[1:])[0], self.cwd)
            if not (LIVE.search(to) or self.lost(to)) and len(c.documents) == 1:
                if words[0] == "tee":
                    self.write([to], through=True)
                text, known = c.documents[0]
                self.scripts[_full(shown(to), self.cwd)] = text if known else None
                return
        if not words or words[0] in ("for", "case", "select"):
            return
        if c.words[:1] == ["command"] and c.words[1:2] in (["-v"], ["-V"]):
            return
        self.program(words, c, fed)

    def program(self, words: list[str], c: Command, fed: Command | None) -> None:
        name, rest = words[0], words[1:]
        if LIVE.search(name) and name not in ("[", "[["):
            self.level = ANYTHING
            return
        if "/" in name:
            if not (self.outside(name) or re.search(r"venv/bin/[^/]+$|node_modules/\.bin/[^/]+$", name)):
                self.level = ANYTHING   # a script or a program of the repository
                return
            name = name.rsplit("/", 1)[-1]
        text = " ".join([name, *map(shown, rest)])
        plain = _arguments(rest)
        if name == "xargs":   # which files, only its input knows
            inner = _Reader(self.cwd, self.root, self.moves)
            if inside := _words(rest):
                inner.program(inside, Command(), None)
            self.level = max(self.level, ANYTHING if inner.level else READS)
        elif name == "tar":
            self.tar(rest)
        elif name in ("bash", "sh", "node") and rest[:1] in (["-n"], ["--check"]):
            pass
        elif name in ("bash", "sh", "zsh", "dash") and len(rest) > 1 and re.fullmatch(r"-[a-z]*c", rest[0]):
            self.shell_text(rest[1])
        elif name == "find":
            if re.search(r"-delete|-exec|-ok|-fprint|-fls", text):
                self.level = ANYTHING
        elif name in ("curl", "sort"):
            self.outputs_of(name, rest)
        elif name in ("awk", "gawk"):
            prints = any(re.search(r"print.*[>|]", part, re.DOTALL) for part in re.split(r"[;}]", text) if "print" in part)
            if prints or _AWK_WRITES.search(text):
                self.level = ANYTHING
        elif name == "mktemp":
            if not all(self.outside(w) for w in plain):
                self.level = ANYTHING
        elif name in READERS:
            if name in READER_WRITES and READER_WRITES[name].search(text):
                self.level = ANYTHING
        elif name == "git":
            self.git(rest)
        elif name == "ruff":
            if plain[:1] == ["format"] and "--check" not in rest or "--fix" in rest:
                self.write(w for w in plain[1:])
                self.level = ANYTHING
        elif name in ("cargo", "go") and plain[:1] and plain[0] in ("test", "build", "check", "vet", "clippy") \
                and "--fix" not in rest:
            pass
        elif name in ("sed", "gsed", "perl"):
            self.edit(name, rest)
        elif name in WRITERS and plain:
            if name in COPIERS:
                self.copy(name, rest, plain)
            else:
                self.write(plain[name == "chmod":], through=name in THROUGH_LINKS)
        elif re.fullmatch(r"python[\d.]*", name):
            self.python(rest, c, fed)
        else:
            self.level = ANYTHING

    def shell_text(self, word: str) -> None:
        if LIVE.search(re.sub(r"[*?\[{]", "", word)) or self.moves:
            self.level = ANYTHING
            return
        seen = reach(shown(word), self.cwd, self.root)
        self.level = max(self.level, seen.level)
        self.names |= seen.names
        self.hints |= seen.hints
        self.whole_tree = self.whole_tree or seen.whole_tree

    def tar(self, rest: list[str]) -> None:
        mode, into, archive = "", "", ""
        for n, word in enumerate(rest):
            after = "".join(rest[n + 1:n + 2])
            if word in ("-C", "--directory"):
                into = after
            elif m := re.fullmatch(r"--directory=(.+)|-C(.+)", word, re.DOTALL):
                into = m[1] or m[2]
            elif m := re.fullmatch(r"-?([a-zA-Z]+)", word) if not n or word.startswith("-") else None:
                mode += m[1]
                archive = after if word.endswith("f") else archive
            elif word.startswith("--") and not re.match(r"--(?:exclude|strip-components|transform)=", word):
                mode += "?"
        if re.fullmatch(r"[tvzjJf]*t[tvzjJf]*", mode) or (archive == "-" and re.fullmatch(r"[cvzjJf]*c[cvzjJf]*", mode)):
            return
        if not self.outside(into if re.fullmatch(r"[xvzjJfpk]*x[xvzjJfpk]*", mode) else
                            archive if re.fullmatch(r"[cvzjJfhp]*c[cvzjJfhp]*", mode) else ""):
            self.level = ANYTHING

    def outputs_of(self, name: str, rest: list[str]) -> None:
        to, given = [], iter(rest)
        for word in given:
            if m := _CLUSTER[name].fullmatch(word):
                if m[1] != "o":
                    self.level = ANYTHING
                else:
                    to.append(m[2] or next(given, "$"))
            elif word.startswith("--output"):
                if not re.match(r"--output(?:=|$)", word):
                    self.level = ANYTHING
                else:
                    to.append(word.partition("=")[2] or next(given, "$"))
            elif name == "curl" and _CURL_WRITES.match(word):
                self.level = ANYTHING
        self.write((w for w in to if w != "-"), through=True)

    def edit(self, name: str, rest: list[str]) -> None:
        """`sed` and `perl`: with `-i` they write the files after their script, which itself may write others."""
        scripts, files, given, unread, inside, backup = [], [], False, False, False, False
        words = iter(rest)
        for word in words:
            if m := re.fullmatch(r"-(?!M|\w*i)\w*([ef])|--(expression|file)", word):
                given, script = True, next(words, "$")
                scripts.append(script)
                unread = unread or "f" in (m[1], (m[2] or "")[:1])
            elif m := re.fullmatch(r"-(?!M|\w*i)\w*e(.+)|--expression=(.*)", word, re.DOTALL):
                given = True
                scripts.append(m[1] or m[2])
            elif word.startswith("--file"):
                given = unread = True
            elif re.fullmatch(r"-\w*i.*|--in-place.*", word, re.DOTALL):
                inside = True
                backup = backup or not re.fullmatch(r"-\w*i|--in-place", word)
            elif word and not (word.startswith("-") and word != "-"):
                files.append(word)
        if not given:
            scripts, files = files[:1], files[1:]
            unread = unread or name == "perl"   # a file with the script
            backup = backup or (inside and scripts[:1] != [] and scripts[0].startswith("."))
        risky = _PERL_WRITES if name == "perl" else _SED_WRITES
        if inside:
            self.write(files)
        if unread or backup or (inside and not files) or any("$" in s or "`" in s or risky.search(shown(s)) for s in scripts):
            self.level = ANYTHING

    def copy(self, name: str, rest: list[str], plain: list[str]) -> None:
        """Copying or moving into a folder writes that one file in it, not everything the folder holds."""
        if not all(_COPY_OPTION.fullmatch(w) for w in rest if w.startswith("-") and w not in ("-", "--")):
            self.level = ANYTHING
            return
        if name == "ln" and any("$" in w for w in plain[:-1]):
            self.level = ANYTHING   # an empty one is no argument, and then the last is not where it goes
        if name == "ln" and len(plain) == 1:
            plain = [*plain, "."]
        *sources, target = plain
        target = _settled(target, self.cwd)
        if LIVE.search(target) or self.lost(target) or not os.path.isdir(_full(shown(target), self.cwd)):
            written = [target]
        else:
            bases = [os.path.basename(_settled(s, self.cwd).rstrip("/")) for s in sources]
            written = [os.path.join(target, b) if b not in ("", ".", "..") else target for b in bases]
        self.write(written, through=name in THROUGH_LINKS)
        if name == "mv" or len(plain) < 2:
            self.write(sources)
        if name == "ln" or any(LIVE.search(s) or self.lost(s) or os.path.islink(_full(shown(s), self.cwd)) for s in sources):
            self.links |= {_full(shown(w), self.cwd) for w in written}

    def git(self, rest: list[str]) -> None:
        cwd, known = self.cwd, True
        while rest and rest[0].startswith("-"):
            if rest[0] == "-C" and len(rest) > 1:
                to = _settled(rest[1], cwd)
                if self.outside(to):
                    return   # another repository
                known = known and not (LIVE.search(to) or self.lost(to))
                cwd, rest = _full(shown(to), cwd), rest[2:]
            elif rest[0] in ("-c", "--git-dir", "--work-tree"):
                self.level = max(self.level, READS if rest[0] == "-c" else ANYTHING)
                rest = rest[2:]
            else:
                rest = rest[1:]
        if not rest or known and not (cwd == self.cwd or _full(cwd, "/") == os.path.realpath(self.root) or relative(cwd, "/", self.root)):
            return   # another repository
        verb, plain, text = rest[0], _arguments(rest[1:]), " ".join(map(shown, rest))
        if known and _WHOLE_TREE.match(text) and (cwd != self.cwd or relative(os.path.join(cwd, "x"), "/", self.root)):
            self.whole_tree = True
        if verb in GIT_READERS or (verb == "stash" and plain[:1] in (["list"], ["show"], ["drop"])):
            if "--output" in text or (verb in ("archive", "bundle", "read-tree") and re.search(r"\s(?:-\w*[ou]|create)", text)):
                self.level = ANYTHING
        elif not known:
            self.level = ANYTHING
        elif verb in ("mv", "rm") or (verb in ("restore", "checkout") and "--" in rest):
            names = _arguments(rest[rest.index("--"):]) if "--" in rest else plain
            before, self.cwd = self.cwd, cwd
            if verb == "mv" and len(names) > 1:
                self.copy("mv", [], names)
            else:
                self.write(names)
            self.cwd = before
        else:
            self.level = ANYTHING

    def python(self, rest: list[str], c: Command, fed: Command | None) -> None:
        if rest in (["--version"], ["-V"]):
            return
        words = iter(rest)
        for word in words:
            if word in ("-W", "-X"):
                next(words, "")
            elif m := re.fullmatch(r"-[bBdEhiIOPqsSuvx]*([cm])(.*)", word, re.DOTALL):
                given = m[2] or next(words, "$")
                if m[1] == "c":
                    self.python_text(shown(given), "$" not in given and "`" not in given)
                elif given not in READER_MODULES or (given == "json.tool" and len(_arguments(list(words))) > 1):
                    self.level = ANYTHING
                return
            elif word != "-" and not word.startswith("-"):
                self.script(word)
                return
        texts = c.documents or (fed.documents if fed and fed.words == ["cat"] else [])
        if len(texts) != 1:
            self.level = ANYTHING
        for text, known in texts:
            self.python_text(text, known)


def _arguments(words: list[str]) -> list[str]:
    """The words that are no options."""
    if "--" in words:
        at = words.index("--")
        return [*_arguments(words[:at]), *words[at + 1:]]
    return [w for w in words if w == "-" or not w.startswith("-")]


def _words(words: list[str]) -> list[str]:
    """The program and its arguments, without what merely runs it (`timeout 60 uv run python`)."""
    at = 0
    while at < len(words) and (words[at] in KEYWORDS or not words[at] or _SKIP_WORD.fullmatch(words[at])):
        at += 2 if words[at] in TAKES_VALUE else 1
    return words[at:]


def reach(command: str, cwd: str, root: str) -> Reach:
    """What `command`, run in `cwd`, can do to the repository at `root`."""
    commands = lexer.read(command)
    if commands is None:
        return Reach(ANYTHING)
    first, folder = _start(commands, cwd or root)
    moves = any(_words(c.words)[:1] in (["cd"], ["pushd"], ["popd"]) and c is not first for c in commands)
    reader = _Reader(folder, root, moves)
    before: Command | None = None
    for c in commands:
        reader.command(c, before if before and before.after == "|" and c.before == "|" else None)
        before = c
    return Reach(reader.level, reader.names, reader.hints, reader.whole_tree)
