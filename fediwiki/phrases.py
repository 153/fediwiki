"""Finding the sentences in the templates, so that they can be in other languages without marks around each.

A template is split at everything that ends a sentence: tags such as <p> and <button>, and {% %}. What's in between is
one text, where {title} stands for {{ page.title }} and <a> for a link with all its attributes. The title, placeholder,
alt and aria-label of a tag are texts too. Templates have to be written so that a sentence isn't cut by an {% if %}.
Words inside {{ }} have to be in tr() or many() (see lang.py).
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from pathlib import Path

from jinja2 import FileSystemLoader

from . import lang

HERE = Path(__file__).resolve().parent
_VALUE = r'"(?:\{\{.*?\}\}|\{%.*?%\}|[^"])*"'
_PIECE_RE = re.compile(r"(?P<note>\{#.*?#\}|<!--.*?-->|<!\w[^>]*>)|(?P<rule>\{%.*?%\})|(?P<value>\{\{.*?\}\})"
                       r"|<(?P<close>/?)(?P<tag>[a-zA-Z]\w*)(?P<attrs>(?:\{\{.*?\}\}|\{%.*?%\}|" + _VALUE + r"|[^>\"])*)>", re.S)
_ATTR_RE = re.compile(r'\b(title|placeholder|alt|aria-label)="((?:\{\{.*?\}\}|\{%.*?%\}|[^"])*)"', re.S)
_SKIPPED = ("script", "style", "pre", "svg", "textarea")
_INLINE = ("a", "b", "strong", "em", "i", "q", "code", "span")
_APART_RE = re.compile(r'class="(?:mark|state|letter|hint|copy-hint|wide|button)\b')      # a label of its own, beside the text
_HELPERS = ("token", "icon")                                             # these put something other than words there
_IGNORED_RE = re.compile(r'with-side|fediwiki \{\w+\}|data-accent="\{\w+\}"|(https://)?example\.com|\[\[[^\]]*\]\]|I|```\w+|print\(.*\)|\$.*\$|#REDIRECT .*')      # nothing to translate
_LETTERS_RE = re.compile(r"[^\W\d_]{2}|\b[aI]\b")
_MARK_RE = re.compile(r"\{\w+\}|</?[a-z]+\d*>")


def _name(expression: str) -> str:
    """What to call the value of a {{ }}."""
    e = re.sub(r"\|.*", "", expression.strip()[2:-2], flags=re.S).strip()
    if m := re.match(r"(\w+)\((.*)\)$", e, re.S):
        e = "count" if m[1] == "many" else m[1] if m[1] != "tr" else "word"
    words = re.findall(r"[a-z_]\w*", re.sub(r"'[^']*'|\"[^\"]*\"", "", e)) if re.fullmatch(r"[\w.]+", e) else []
    return words[-1] if words else "value"


class _Text:
    """One text being put together: what translators see, and what each mark in it stands for."""

    def __init__(self):
        self.shown, self.source, self.marks = "", "", {}

    def mark(self, name: str, source: str, shape: str = "{%s}") -> str:
        n, key = 1, shape % name
        while key in self.marks:
            n += 1
            key = shape % f"{name}{n}"
        self.marks[key] = source
        return key

    def add(self, shown: str, source: str) -> None:
        self.shown += shown
        self.source += source


def _translated(text: str, marks: dict[str, str], find: Callable[[str], str | None]) -> str | None:
    """The text in the other language, with its marks filled in. None if there's none, or it has others than the English."""
    found = None if _IGNORED_RE.fullmatch(text) else find(text)
    if not found or set(_MARK_RE.findall(found)) - set(marks) or re.search(r"[{}<>]", _MARK_RE.sub("", found)):
        return None
    return _MARK_RE.sub(lambda m: marks[m[0]], found)


def _run(pieces: list[tuple[str, str, str]], find) -> str:
    """Pieces between two ends of a sentence: (kind, source, name), where a kind is text, value, open or close."""
    source = "".join(s for _, s, _ in pieces)
    if not any(k == "text" and _LETTERS_RE.search(s) for k, s, _ in pieces):
        return source
    # Tags whose other half is elsewhere end the text too.
    pairs: dict[int, int] = {}
    waiting: list[int] = []
    for i, (kind, _, name) in enumerate(pieces):
        if kind == "open":
            waiting.append(i)
        elif kind == "close" and waiting and pieces[waiting[-1]][2] == name:
            pairs[waiting.pop()] = i
    paired = set(pairs) | set(pairs.values())
    for i, (kind, s, _) in enumerate(pieces):
        if kind in ("open", "close") and i not in paired:
            return _run(pieces[:i], find) + s + _run(pieces[i + 1:], find)
    # White space, and tags around all of it, aren't part of it.
    if pieces[0][0] == "text" and not pieces[0][1].strip():
        return pieces[0][1] + _run(pieces[1:], find)
    if pieces[-1][0] == "text" and not pieces[-1][1].strip():
        return _run(pieces[:-1], find) + pieces[-1][1]
    if pairs.get(0) == len(pieces) - 1:
        return pieces[0][1] + _run(pieces[1:-1], find) + pieces[-1][1]
    text = _Text()
    i = 0
    while i < len(pieces):
        kind, s, name = pieces[i]
        if kind == "open":
            end = pairs[i]
            inside = pieces[i + 1:end]
            whole = "".join(x for _, x, _ in pieces[i:end + 1])
            if not any(k == "text" and _LETTERS_RE.search(x) for k, x, _ in inside):     # only a value, perhaps with a sign
                inner = next((n for k, _, n in inside if k == "value"), "value")
                text.add(text.mark(inner, whole), whole)
                i = end + 1
                continue
            key = text.mark(name, s, "<%s>")
            text.marks["</" + key[1:]] = pieces[end][1]
            pieces[end] = ("shut", pieces[end][1], "</" + key[1:])
            text.add(key, s)
        elif kind == "shut":
            text.add(name, s)
        elif kind == "value":
            text.add(text.mark(name, s), s)
        else:
            text.add(re.sub(r"\s+", " ", s), s)
        i += 1
    shown = text.shown.strip()
    other = _translated(shown, text.marks, find)
    if other is None:
        return source
    before = re.match(r"\s*", source)[0]
    after = re.search(r"\s*$", source)[0]
    return before + other + after


def _attribute(value: str, find) -> str:
    """Like `_run`, for what's in title="" and so on."""
    out, pieces = "", []
    for part in re.split(r"(\{\{.*?\}\}|\{%.*?%\})", value, flags=re.S):
        if part.startswith("{%"):
            out += _run(pieces, find) + part
            pieces = []
        elif part:
            pieces.append(("value", part, _name(part)) if part.startswith("{{") else ("text", part, ""))
    return out + (_run(pieces, find) if pieces else "")


def translated(source: str, find: Callable[[str], str | None]) -> str:
    """A template with each text replaced by what `find` gives for it."""
    out: list[str] = []
    pieces: list[tuple[str, str, str]] = []
    skipping = ""

    def end(s: str = "") -> None:
        if pieces:
            out.append(_run(pieces, find))
            pieces.clear()
        out.append(s)

    def words(s: str, following: str = "") -> None:
        # Links and labels beside each other, with nothing between them, are texts of their own.
        if not s.strip() and pieces and re.match(r"<(a|span)\b", following):
            end(s)
            return
        for i, part in enumerate(re.split(r"( · )", s)):
            if i % 2:
                end(part)
            elif part:
                pieces.append(("text", part, ""))
    at = 0
    apart = 0
    for m in _PIECE_RE.finditer(source):
        before = source[at:m.start()]
        at = m.end()
        if skipping:
            out.append(before)
        elif before:
            words(before, m[0])
        whole, tag = m[0], (m["tag"] or "").lower()
        if tag:
            whole = _ATTR_RE.sub(lambda a: f'{a[1]}="{_attribute(a[2], find)}"', whole)
        if skipping:
            out.append(whole)
            if m["close"] and tag == skipping:
                skipping = ""
        elif tag in _SKIPPED and not m["close"]:
            end(whole)
            skipping = tag
        elif m["value"] and _name(m[0]) not in _HELPERS:
            pieces.append(("value", whole, _name(whole)))
        elif tag in _INLINE and not (tag in ("span", "a", "b", "i") and (_APART_RE.search(m["attrs"]) or (m["close"] and apart))):
            pieces.append(("close" if m["close"] else "open", whole, tag))
        else:
            end(whole)
            apart = int(bool(tag in _INLINE and not m["close"]))
    if at < len(source):
        words(source[at:]) if not skipping else out.append(source[at:])
    end()
    return "".join(out)


class Loader(FileSystemLoader):
    """Templates in one language. They're translated once, when they're first used."""

    def __init__(self, folder: Path, code: str):
        super().__init__(folder)
        self.code = code

    def get_source(self, environment, template):
        source, path, fresh = super().get_source(environment, template)
        texts = lang.catalogs()[self.code].texts
        if texts:
            source = translated(source, lambda text: (texts.get(text) or [None])[0])
        return source, path, fresh


# ---- keeping the files up to date ------------------------------------------------------------------


def _in_code(source: str, found: dict[str, str | None]) -> None:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and (name := getattr(node.func, "id", "")) in ("tr", "tr_in", "many"):
            words = []
            for arg in node.args[1:2] if name == "tr_in" else node.args[:2 if name == "many" else 1]:
                options = [arg.body, arg.orelse] if isinstance(arg, ast.IfExp) else [arg]
                words += [o.value for o in options if isinstance(o, ast.Constant) and isinstance(o.value, str)]
            if name == "many" and len(words) == 2:
                found[words[0]] = words[1]
            elif name != "many":
                found.update(dict.fromkeys(words))


def texts() -> dict[str, tuple[str | None, str]]:
    """Everything to translate: the English, its plural if it has one, and the file it's in."""
    from . import cleanup, comments, directory, editing, mediawiki, messages, pictures, signups, wikis
    from .web import deps
    all_: dict[str, tuple[str | None, str]] = {}

    def keep(found: dict[str, str | None], place: str) -> None:
        for text, plural in found.items():
            if text and (text not in all_ or (plural and not all_[text][0])):
                all_[text] = plural, place
    for path in sorted((HERE / "templates").glob("*.html")):
        source, found = path.read_text(encoding="utf-8"), {}

        def note(text: str) -> None:
            found[text] = None
        translated(source, note)
        for value in re.findall(r"\{\{(.*?)\}\}|\{%(.*?)%\}", source, re.S):
            inside = "".join(value)
            for call in re.finditer(r"\b(tr|many)\(", inside):
                quoted = r"""\s*('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")"""
                if m := re.match(quoted + (r"\s*," + quoted if call[1] == "many" else "()"), inside[call.end():]):
                    found[ast.literal_eval(m[1])] = ast.literal_eval(m[2]) if m[2] else None
        keep(found, path.name)
    for path in sorted(HERE.rglob("*.py")):
        if path.name not in ("lang.py", "phrases.py"):
            found = {}
            _in_code(path.read_text(encoding="utf-8"), found)
            keep(found, path.relative_to(HERE).as_posix())
    script = (HERE / "static" / "site.js").read_text(encoding="utf-8")
    keep(dict.fromkeys(ast.literal_eval(s) for s in re.findall(r'\btr\(("(?:[^"\\]|\\.)*")\)', script)), "site.js")
    for table in (editing.REASONS, comments.REASONS, pictures.REASONS, wikis.POLICIES, wikis.RENAMERS, wikis.RENAME_REFUSED,
                  wikis.ACCENTS, wikis.ROLES, wikis.SERVER_RULES, wikis.DURATIONS, comments.POLICIES, messages.POLICIES,
                  directory.ORDERS, deps.THEMES, signups.MODES, cleanup.SINCE):
        keep(dict.fromkeys(table.values()), "choices and reasons")
    keep(dict.fromkeys([*mediawiki.KINDS.values(), *mediawiki.LEFT]), "what an import leaves out")
    keep(dict.fromkeys(lang.KEPT), "kept")
    keep({"{first} and {last}": None, ".": None}, "lists, and the decimal point in numbers")
    keep(dict.fromkeys(deps.MONTHS), "months")
    return all_


def script_texts() -> list[str]:
    script = (HERE / "static" / "site.js").read_text(encoding="utf-8")
    return [ast.literal_eval(s) for s in re.findall(r'\btr\(("(?:[^"\\]|\\.)*")\)', script)]


def _quoted(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def update(path: Path) -> tuple[int, int]:
    """Add what's new to a language's file, and take out what's gone. How many texts there are, and how many it lacks."""
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    headers, known, _ = lang.read_file(old)
    headers = {"Content-Type": "text/plain; charset=UTF-8", "Content-Transfer-Encoding": "8bit", "Language": path.stem,
               "X-Language-Name": lang.WRITTEN.get(path.stem, path.stem), "X-Draft": "yes",
               "Plural-Forms": "nplurals=2; plural=(n != 1);"} | headers
    count = int((re.search(r"nplurals=(\d)", headers["Plural-Forms"]) or ["", "2"])[1])
    lines = [line for line in old.split("\n\n")[0].split("\n") if line.startswith("#")]
    lines += ['msgid ""', 'msgstr ""', *(_quoted(f"{k}: {v}\n") for k, v in headers.items())]
    all_, lacking, place = texts(), 0, ""
    for text, (plural, where) in all_.items():
        have = known.get(text, [])
        lines += ["", *([f"# ---- {where}"] if where != place else []), f"msgid {_quoted(text)}"]
        place = where
        if plural:
            have = (have + [""] * count)[:count]
            lines += [f"msgid_plural {_quoted(plural)}", *(f"msgstr[{i}] {_quoted(t)}" for i, t in enumerate(have))]
        else:
            have = (have or [""])[:1]
            lines.append(f"msgstr {_quoted(have[0])}")
        lacking += not all(have)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return len(all_), lacking
