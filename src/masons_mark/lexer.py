"""A shell command, divided as the shell divides it: simple commands, words, redirects, here-documents.

It reads the text once, from left to right, and it is strict: text it is not certain of raises
`Unread`, and the caller then counts the command as one that may write anything. In the words it
returns, `$`, `*`, `?`, `[`, `{`, a backtick and a leading `~` stand only where the shell
acts on them. Quoted ones are hidden; `shown` brings them back.
"""

from __future__ import annotations

import functools
import os
import re
from collections import Counter
from dataclasses import dataclass, field

MAX_COMMAND = 60_000   # characters outside here-documents
MAX_DEPTH = 20         # `$(...)` inside `$(...)`

_SIGNS = "*?[{~$`"
_HIDE = {ord(c): 0xE000 + i for i, c in enumerate(_SIGNS)}   # to characters that no file name has
_HIDE_GLOBS = {ord(c): _HIDE[ord(c)] for c in "*?[{~"}       # in double quotes, `$` and a backtick still work
_SHOW = {hidden: sign for sign, hidden in _HIDE.items()}
_HIDDEN = re.compile("[\ue000-\ue0ff]")
LIVE = re.compile(r"[$*?`\[{]")   # the shell turns these into something else

_PLAIN = re.compile(r"[^\s'\"\\$`|&;()<>#]+")
_IN_DOUBLE = re.compile(r'[^"\\$`]+')
_IN_DOCUMENT = re.compile(r"[^\\$`]+")
_BRACES = re.compile(r"\{(?:(\w+)|[^{}'\"`\\$]*(?:\$\w+[^{}'\"`\\$]*)*)\}")
_VARIABLE = re.compile(r"[A-Za-z_]\w*")
_ANSI = re.compile(r"'((?:\\.|[^'\\])*)'", re.DOTALL)
_TICKS = re.compile(r"`([^`\\]*)`")
_SUM = re.compile(r"\(\(([^()'\"`\\]*(?:\([^()'\"`\\]*\)[^()'\"`\\]*)*)\)\)")
_END_WORD = re.compile(r"[ \t]*(?:'([^'\n]+)'|\"([^\"\n$`\\]+)\"|(\\?)([\w.+-]+))(?=[\s;|&<>()]|$)")
_ASSIGN = re.compile(r"([A-Za-z_]\w*)(\[[^\]]*\])?(\+?)=(.*)", re.DOTALL)
#: Whatever may give a variable a value. One with two of these has no value that can be read.
_SETS = re.compile(r"(?<![\w${])(\w+)(?:\[[^\]\n]*\])?[ \t]*(?:\+\+|--|[-+*/%|&^]?=)|(?:\+\+|--)(\w+)"
                   r"|\b(?:for|select|read|unset|local|declare|typeset|readonly|mapfile|readarray|getopts|printf[ \t]+-v|let)\b([^;\n]*)")
_OPENS = frozenset({"if", "while", "until", "for", "select", "{"})
_LEADS = frozenset({"then", "do", "else", "elif", "!", "time", "{"})
_BEGINS = _OPENS | _LEADS


class Unread(Exception):
    """This text cannot be read for certain."""


@dataclass
class Command:
    words: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)     # where its redirects write
    appends: bool = False
    documents: list[tuple[str, bool]] = field(default_factory=list)   # what it is given to read, and whether that is all known
    before: str = ""   # the operator that ends the command before it
    after: str = ""    # and the one that ends this one
    top: bool = True   # not in a loop, a condition, a group or a `$(...)`


def shown(word: str) -> str:
    """A word with the signs that quotes hid."""
    return word.translate(_SHOW)


def hidden(word: str) -> str:
    """A real name, as a word in which nothing is left to the shell."""
    return word.translate(_HIDE)


def without_globs(word: str) -> str:
    return word.translate(_HIDE_GLOBS)


@functools.lru_cache(maxsize=8)
def read(text: str) -> tuple[Command, ...] | None:
    """The simple commands of `text`, those inside `$(...)` before the one around them, or None."""
    try:
        return tuple(_Lexer(text).all())
    except Unread:
        return None


class _Lexer:
    def __init__(self, text: str, parent: _Lexer | None = None) -> None:
        if _HIDDEN.search(text) or "\0" in text:
            raise Unread
        self.text, self.at, self.depth = text, 0, parent.depth + 1 if parent else 0
        self.found: list[Command] = parent.found if parent else []
        self.known: dict[str, str] = parent.known if parent else {}
        self.sets: Counter[str] = parent.sets if parent else Counter()
        self.waiting: list[tuple[Command, str, bool, bool]] = []   # here-documents whose text is still to come
        self.outer = 0      # and those of the commands around this `$(...)`
        self.in_documents = 0
        self.leads = False   # the next word says what runs
        if parent:
            return
        for name, other, rest in _SETS.findall(text):
            self.sets.update([name or other] if name or other else 2 * re.findall(r"(?<![\w$])\w+", rest))

    def all(self) -> list[Command]:
        self.commands("")
        return self.found

    def next(self, *wanted: str) -> str:
        """Take the first of these that comes next."""
        for item in wanted:
            if self.text.startswith(item, self.at):
                self.at += len(item)
                return item
        return ""

    def take(self, pattern: re.Pattern[str]) -> re.Match[str]:
        if not (m := pattern.match(self.text, self.at)):
            raise Unread
        self.at = m.end()
        return m

    # ── words ────────────────────────────────────────────────────────────

    def single(self) -> str:
        end = self.text.find("'", self.at)
        if end < 0:
            raise Unread
        body, self.at = self.text[self.at:end], end + 1
        return hidden(self.line_free(body))

    def line_free(self, body: str) -> str:
        if "\n" in body and (self.waiting or self.outer):
            raise Unread   # where the here-document starts then is not certain
        return body

    def quoted(self, plain: re.Pattern[str], end: str) -> str:
        """The rest of a double-quoted text, or of a here-document whose end word has no quotes."""
        out = []
        while True:
            if self.at >= len(self.text):
                if end:
                    raise Unread
                return "".join(out)
            if m := plain.match(self.text, self.at):
                self.at = m.end()
                out.append(self.line_free(m[0]).translate(_HIDE_GLOBS))
            elif end and self.next(end):
                return "".join(out)
            elif self.next("\\"):
                sign = self.text[self.at:self.at + 1]
                self.at += 1
                if sign != "\n":
                    out.append(hidden(sign) if sign and sign in "\\$`" + end else "\\" + hidden(sign))
            else:
                out.append(self.expansion(True))

    def expansion(self, quoted: bool) -> str:
        """What starts with `$` or a backtick: its text when that is known, else a live `$`."""
        if self.text.startswith("`", self.at):
            body = self.line_free(self.take(_TICKS)[1])
            if quoted and '"' in body:
                raise Unread
            self.inside(_Lexer(body, self))
            return "$"
        self.at += 1
        if self.text.startswith("((", self.at):
            self.sum()
            return "$"
        if self.next("("):
            if self.depth >= MAX_DEPTH:
                raise Unread
            waiting, self.waiting = self.waiting, []
            self.depth, self.outer = self.depth + 1, self.outer + len(waiting)
            self.commands(")")
            self.depth, self.outer, self.waiting = self.depth - 1, self.outer - len(waiting), waiting
            return "$"
        if self.text.startswith("{", self.at):
            return self.value(self.take(_BRACES)[1] or "", quoted)
        if not quoted and self.text.startswith("'", self.at):
            body = self.line_free(self.take(_ANSI)[1])
            return "$" if "\\" in body else hidden(body)
        if not quoted and self.text.startswith('"', self.at):
            return ""
        if m := _VARIABLE.match(self.text, self.at):
            self.at = m.end()
            # zsh reads `$name:t` and `$name[1]` as a part of the value.
            return "$" if re.compile(r":[A-Za-z]|\[").match(self.text, self.at) else self.value(m[0], quoted)
        if self.at < len(self.text) and self.text[self.at] in "0123456789@*#?$!-":
            self.at += 1
            return "$"
        return hidden("$")

    def sum(self, in_for: bool = False) -> None:
        """`((...))`, which computes. Two commands in brackets look like this as well."""
        body = self.take(_SUM)[1]
        bare = re.sub(r"\$\([^()]*\)", "0", body)
        if re.search(r"[\w)]\s+[\w(]", bare) or (";" in bare and not in_for):
            raise Unread
        if "$(" in body:
            _Lexer(self.line_free(body), self).quoted(_IN_DOCUMENT, "")

    def value(self, name: str, quoted: bool) -> str:
        text = self.known.get(name)
        if text is None:
            return "$"
        if quoted:
            return without_globs(text)
        # Without quotes bash looks for patterns in it and divides it into words, and zsh does neither.
        # Where it says what runs (`T="uv run pytest"; $T`), only bash finds something to run.
        if not text or "IFS" in self.sets or re.search(r"[*?\[]", shown(text)) or (text.split() != [text] and not self.leads):
            return "$"
        return "\0".join(text.split())

    def inside(self, lexer: _Lexer) -> None:
        if lexer.depth > MAX_DEPTH:
            raise Unread
        lexer.commands("")

    # ── commands ─────────────────────────────────────────────────────────

    def commands(self, closing: str) -> None:
        """Read commands up to the bracket that closes this `$(...)`, or to the end of the text."""
        now, word, expects = Command(), None, ""
        nested: list[str] = []      # open `(` and `case`
        pattern, blocks = False, 0
        in_list: set[str] = set()      # variables that this `&&` list sets: gone after it when it ends with `&`
        for_list: set[str] = set()     # and those that may have been left unset: known up to the end
        for_block: set[str] = set()    # of the list, or of this `if` or loop
        inner, testing = self.depth > 0, False

        def add(part: str) -> None:
            nonlocal word
            if word is None:
                word = []
            word.append(part)

        def end_word() -> None:
            nonlocal word, expects, testing
            if word is None:
                return
            text, word = "".join(word), None
            if not expects:
                now.words.append(text)
                if text == "[[" and all(w in _BEGINS for w in now.words[:-1]):
                    testing = True
                elif text == "]]":
                    testing = False
                if len(now.words) == 1 and text in ("fi", "done", "}", "esac", "else", "elif"):
                    self.forget(for_block)
            elif expects == "<<<":
                now.documents.append((shown(text) + "\n", "$" not in text))
            elif expects == ">" or (expects == ">&" and not re.fullmatch(r"\d*-?", text)):
                now.outputs.append(text)
            expects = ""

        def case_opens() -> bool:
            words = [w for w in now.words if w not in _LEADS]
            return words[:1] == ["case"]

        def end(operator: str) -> None:
            nonlocal now, pattern, blocks, testing
            end_word()
            if expects:
                raise Unread
            words, testing = now.words, False
            if operator == "\n" and not (words or now.outputs or now.documents):
                return   # an empty line; after `&&` the list goes on
            if case_opens():
                nested.append("case")
                pattern = True
            elif words[:1] == ["esac"]:
                if nested[-1:] != ["case"]:
                    raise Unread
                nested.pop()
                pattern = False
            elif pattern:
                now = Command(before=operator)
                return
            if words[:1] == ["function"]:
                raise Unread
            for w in words:   # `if`, `then`, `do {` ...
                if w in _OPENS:
                    blocks += 1
                elif w not in _LEADS:
                    break
            now.top = not inner and not nested and not blocks
            now.after = operator
            if words or now.outputs or now.documents:
                self.found.append(now)
            if next((w for w in words if w not in _BEGINS), "") in ("source", "."):
                self.known.clear()   # that file may set any of them
            self.assign(now, words, inner or "(" in nested, bool(blocks or nested), in_list, for_list, for_block)
            if operator not in ("&&", "||", "|", "|&"):
                self.forget(for_list)
                if operator == "&":
                    self.forget(in_list)
                in_list.clear()
            if words[:1] in (["fi"], ["done"], ["}"]):
                blocks -= 1
            if operator in (";;", ";&", ";;&"):
                self.forget(for_block)
            now = Command(before=operator)

        text, size = self.text, len(self.text)
        while self.at < size:
            if self.at - self.in_documents > MAX_COMMAND:
                raise Unread
            char = text[self.at]
            if m := _PLAIN.match(text, self.at):
                self.at = m.end()
                add(m[0])
            elif char in " \t":
                self.at += 1
                end_word()
            elif char == "'":
                self.at += 1
                add(self.single())
            elif char == '"':
                self.at += 1
                add(self.quoted(_IN_DOUBLE, '"'))
            elif char == "\\":
                self.at += 2
                if self.at > size:
                    raise Unread
                if text[self.at - 1] != "\n":
                    add(hidden(text[self.at - 1]))
            elif char in "$`":
                self.leads = word is None and not expects and all(w in _BEGINS for w in now.words)
                parts = self.expansion(False).split("\0")
                self.leads = False
                add(parts[0])
                for part in parts[1:]:
                    end_word()
                    add(part)
            elif char == "#":
                if word is not None:
                    self.at += 1
                    add("#")
                else:
                    stop = text.find("\n", self.at)
                    self.at = size if stop < 0 else stop
            elif char.isspace() and char != "\n":
                raise Unread   # a character that looks like a space and is none to the shell
            elif testing and char != "\n":   # in `[[ a > b ]]` these compare
                end_word()
                self.at += testing   # the word before it may have been the `]]`
            elif char == "\n":
                self.at += 1
                if self.outer:
                    raise Unread
                end("\n")
                self.read_documents()
            elif operator := self.next("&&", "||", ";;&", ";;", ";&", "|&", "|", ";"):
                end(operator)
                if operator.startswith(";") and len(operator) > 1:
                    if nested[-1:] != ["case"]:
                        raise Unread
                    pattern = True
            elif char == "&" and not text.startswith("&>", self.at):
                self.at += 1
                end("&")
            elif char == "(":
                if word is not None and re.fullmatch(r"\w+\+?=", "".join(word)):   # a list
                    self.at += 1
                    self.commands_in_list()
                    add("$")
                elif word is not None or (now.words and not all(w in _BEGINS for w in now.words)):
                    raise Unread   # a function, or a pattern of bash's own
                elif text.startswith("((", self.at):
                    self.sum(now.words[-1:] == ["for"])
                    now.words.append(":" if now.words[-1:] != ["for"] else "$")
                else:
                    self.at += 1
                    if not pattern:
                        if now.words:
                            end("(")
                        nested.append("(")
            elif char == ")":
                end_word()
                if now.words[:1] == ["esac"]:
                    end(")")
                if case_opens():
                    end(")")
                self.at += 1
                if nested[-1:] == ["case"]:
                    if not pattern:
                        raise Unread
                    now, pattern = Command(before=")"), False
                elif nested:
                    end(")")
                    nested.pop()
                elif closing:
                    end("")
                    if self.waiting or blocks:
                        raise Unread
                    return
                else:
                    raise Unread
            else:   # a redirect
                if word is not None and char != "&" and re.fullmatch(r"\d+", "".join(word)):
                    word = None   # the number of what is redirected
                end_word()
                if expects:
                    raise Unread
                sign = self.next("<<<", "<<-", "<<", "<&", "<>", "<", "&>>", "&>", ">>", ">|", ">&", ">")
                if self.text.startswith(("(", "!"), self.at):
                    raise Unread   # `<(...)`, and `>!` of zsh
                if sign in ("<<", "<<-"):
                    m = self.take(_END_WORD)
                    self.waiting.append((now, m[1] or m[2] or m[4], not m[4] or bool(m[3]), sign == "<<-"))
                else:
                    now.appends = now.appends or ">>" in sign
                    expects = sign if sign in ("<<<", ">&") else ">" if ">" in sign else "<"
        end("")
        if closing or nested or blocks or self.waiting:
            raise Unread

    def commands_in_list(self) -> None:
        """The words of `x=(a b)`. Only what runs inside them matters."""
        while not self.next(")"):
            char = self.text[self.at:self.at + 1]
            if self.next("'"):
                self.single()
            elif self.next('"'):
                self.quoted(_IN_DOUBLE, '"')
            elif char and char in "$`":
                self.expansion(False)
            elif char.isspace() and not self.waiting and not self.outer:
                self.at += 1
            else:
                self.take(_PLAIN)

    def read_documents(self) -> None:
        for command, word, literal, tabs in self.waiting:
            m = re.compile(("^\t*" if tabs else "^") + re.escape(word) + "$", re.M).search(self.text, self.at)
            if not m:
                raise Unread
            body = self.text[self.at:m.start()]
            self.in_documents += m.end() - self.at
            self.at = m.end() + 1
            if tabs:
                body = re.sub(r"^\t+", "", body, flags=re.M)
            if not literal:
                lexer = _Lexer(body, self)
                body = lexer.quoted(_IN_DOCUMENT, "")
            command.documents.append((shown(body), literal or "$" not in body))
        self.waiting = []

    # ── variables ────────────────────────────────────────────────────────

    def assign(self, now: Command, words: list[str], inner: bool, blocks: bool, in_list: set[str],
               for_list: set[str], for_block: set[str]) -> None:
        """Remember `name=value` for what comes after it, when this is all that ever sets the name."""
        while words and (words[0] in _LEADS or words[0] == "export"):
            words = words[1:]
        given = [_ASSIGN.fullmatch(w) for w in words]
        if not all(given) or inner or now.before in ("|", "|&") or now.after in ("|", "|&", "&"):
            return
        for m in given:
            if m[2] or m[3] or self.sets[m[1]] != 1 or "$" in m[4] or "`" in m[4]:
                continue
            self.known[m[1]] = hidden(os.path.expanduser(m[4])) if m[4].startswith("~") else m[4]
            in_list.add(m[1])
            if now.before in ("&&", "||"):
                for_list.add(m[1])
            if blocks:
                for_block.add(m[1])

    def forget(self, names: set[str]) -> None:
        for name in names:
            self.known.pop(name, None)
        names.clear()
