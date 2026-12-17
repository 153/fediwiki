"""Templates: pages called "Template:Bread", whose text is shown in other pages that say {{Bread}}.

A template's text is read by itself and its parts are put into the page, so nothing in it can break the page around
it. It can have blanks, {{{like this}}}, which {{Bread|like this=words}} fills in. That's all: no conditions, sums or
programs, so that anyone can read a template and change it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token

from .blocks import BOXES, lines_with_kind
from .lang import tr

MAX_DEPTH = 10                      # templates inside templates
MAX_USES = 500                      # in one page, counting those inside templates
MAX_FILLED = 500_000                # characters that templates can add to one page
MAX_CALL = 50_000                   # characters between {{ and }}

_BLANK_RE = re.compile(r"\{\{\{([^{}|\n]{1,80})(?:\|([^{}\n]*))?\}\}\}")
_CALL_RE = re.compile(r"\{\{([^{}|\[\]<>#\\]{1,250})(\||\}\})")
_NAME_RE = re.compile(r"\w[\w .\-]{0,79}")
_NOTE_RE = re.compile(r"\[\^([^\]\s]+)\]")
_END_RE = re.compile(r"\s*\{\{\s*end\s*\}\}\s*", re.I)
_PAGENAME_RE = re.compile(r"(?<!\{)\{\{\s*PAGENAME\s*\}\}(?!\})")


@dataclass(frozen=True)
class Call:
    title: str                      # of the template's page
    args: dict[str, str]


def pairs(text: str) -> dict[int, int]:
    """Where each {{ starts, and where it ends. Three braces are a blank, which has none of its own."""
    out: dict[int, int] = {}
    opened: list[tuple[int, int]] = []
    for m in re.finditer(r"\{{2,}|\}{2,}", text):
        at, left = m.start(), len(m[0])
        if m[0][0] == "{":
            if left == 3:
                opened.append((at, 3))
            else:
                opened += [(at + i, 2) for i in range(left % 2, left - 1, 2)]
            continue
        while opened and left >= opened[-1][1]:
            start, size = opened.pop()
            at, left = at + size, left - size
            if size == 2 and at - start <= MAX_CALL:
                out[start] = at
    return out


def _parts(text: str) -> list[str]:
    """Split at each | that isn't inside [[a link|like this]] or another template."""
    out, depth, start = [], 0, 0
    for m in re.finditer(r"\[\[|\]\]|\{\{|\}\}|\|", text):
        if m[0] in ("[[", "{{"):
            depth += 1
        elif m[0] != "|":
            depth = max(0, depth - 1)
        elif not depth:
            out.append(text[start:m.start()])
            start = m.end()
    return [*out, text[start:]]


def _key(name: str) -> str:
    return " ".join(name.replace("_", " ").split()).casefold()


def read(written: str) -> Call | None:
    """What "{{Stub|topic=bread}}" asks for. None if it can't be a template."""
    from .wikitext import TitleError, clean_title, is_template
    m = _CALL_RE.match(written)                              # first, as most of what isn't a template stops here
    name = m[1].strip() if m else ""
    if not name or name[0] in ":!" or (name.casefold() == "end" and m[2] != "|"):
        return None
    try:
        title = clean_title(name if is_template(name) else f"Template:{name}")
    except TitleError:
        return None
    args: dict[str, str] = {}
    n = 0
    for part in _parts(written[2:-2])[1:]:
        key, equals, value = part.partition("=")
        if equals and _NAME_RE.fullmatch(key.strip()):
            args[_key(key)] = value.strip()
        else:
            n += 1
            args[str(n)] = part.strip()
    return Call(title, args)


def body(source: str) -> str:
    """What other pages show: everything above a line with only {{end}}."""
    out = []
    for line, kind in lines_with_kind(source):
        if not kind and _END_RE.fullmatch(line):
            break
        out.append(line)
    return "\n".join(out)


def blanks(source: str) -> list[str]:
    """The names of a template's blanks, as it writes them."""
    found: dict[str, str] = {}
    for line, kind in lines_with_kind(body(source)):
        if kind != "code":
            for m in _BLANK_RE.finditer(line):
                found.setdefault(_key(m[1]), " ".join(m[1].split()))
    return list(found.values())


def fill(source: str, args: dict[str, str], page: str, n: int) -> str:
    """A template's text with its blanks filled in. In an infobox or navbox, a line that they leave without
    a value is left out."""
    out = []
    for line, kind in lines_with_kind(body(source)):
        if kind == "code":
            out.append(line)
            continue
        # Several paragraphs can only go where the blank has the line to itself.
        one, values = kind in BOXES or not _BLANK_RE.fullmatch(line.strip()), []

        def put(m: re.Match) -> str:
            value = args.get(_key(m[1])) or (m[2] or "").strip()
            values.append(value)
            return " ".join(value.split()) if one else value
        line = _NOTE_RE.sub(rf"[^t{n}-\1]", line)           # its footnotes aren't the page's
        line = _PAGENAME_RE.sub(lambda m: page, line)
        value_blank = _BLANK_RE.search(line.partition(":")[2])
        line = _BLANK_RE.sub(put, line)
        if kind in BOXES and values and (not any(values) or value_blank and re.fullmatch(r"[^:]*:\s*", line)):
            continue
        out.append(line)
    return "\n".join(out).strip("\n")


class Filler:
    """Fills in the templates of one page while it's read. `find` gives the text of a template, or None."""

    def __init__(self, find: Callable[[str], str | None], page: str, page_key: str):
        self.find, self.page = find, page
        self.stack = [page_key] if page_key.startswith("template:") else []
        self.used: dict[str, str] = {}                       # all it asked for, also inside templates and missing ones
        self.sources: dict[str, str | None] = {}
        self.filled: dict[tuple[str, str], str] = {}
        self.simple: dict[str, tuple[str | None, list[str]]] = {}
        self.uses = self.size = 0

    def get(self, call: Call, written: str) -> tuple[str | None, str]:
        """(its text, "") or (None, what's wrong)."""
        from .wikitext import title_key
        key = title_key(call.title)
        self.used.setdefault(key, call.title)
        if key in self.stack:
            return None, tr("A template can't show itself")
        if len(self.stack) >= MAX_DEPTH:
            return None, tr("There are too many templates inside each other here")
        if self.uses >= MAX_USES or self.size >= MAX_FILLED:
            return None, tr("The page uses too many templates to show this one")
        if key not in self.sources:
            self.sources[key] = self.find(call.title)
        source = self.sources[key]
        if source is None:
            return None, tr("There's no template with this name yet")
        if (key, written) not in self.filled:
            self.filled[key, written] = fill(source, call.args, self.page, len(self.filled) + 1)
        return self.filled[key, written], ""

    def line_of(self, md: MarkdownIt, text: str) -> tuple[str | None, list[str]]:
        """If the text is a single paragraph, which can also stand inside a line: what's in it, and its categories."""
        if text not in self.simple:
            env: dict = {"name": "page", "domain": "", "links": [], "categories": []}
            tokens: list[Token] = []
            md.block.parse(text, md, env, tokens)
            one = [t.type for t in tokens] == ["paragraph_open", "inline", "paragraph_close"]
            self.simple[text] = ("" if not tokens and not env.get("footnotes") else tokens[1].content if one else None), env["categories"]
        return self.simple[text]

    def inside(self, call: Call, text: str, work: Callable[[], None]) -> None:
        from .wikitext import title_key
        self.uses += 1
        self.size += len(text)
        self.stack.append(title_key(call.title))
        try:
            work()
        finally:
            self.stack.pop()


def _end_of(env: dict, text: str, start: int) -> int | None:
    known = env.setdefault("braces", {})
    if text not in known:
        known[text] = pairs(text)
    return known[text].get(start)


def _block(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """A template on lines of its own."""
    filler: Filler | None = state.env.get("filler")
    if filler is None and not state.env.get("skip_templates") or state.is_code_block(start):
        return False
    at = state.bMarks[start] + state.tShift[start]
    if not state.src.startswith("{{", at) or (stop := _end_of(state.env, state.src, at)) is None:
        return False
    last = start
    while last < end and state.eMarks[last] < stop:
        last += 1
    if last >= end or state.src[stop:state.eMarks[last]].strip() or (last > start and state.level):
        return False
    written = state.src[at:stop]
    if filler is None:                                       # only looking for the page's own sections
        state.line = last + 1
        return True
    if _END_RE.fullmatch(written) and filler.stack and len(filler.stack) == 1 and state.env["self"] == filler.stack[0]:
        if not silent:
            state.push("paragraph_open", "p", 1).attrSet("class", "template-end")
            token = state.push("inline", "", 0)
            token.content, token.children, token.map = tr("Pages that use this template don't show what's below."), [], [start, last + 1]
            state.push("paragraph_close", "p", -1)
            state.line = last + 1
        return True
    call = read(written)
    if call is None or _PAGENAME_RE.fullmatch(written):
        return False
    text, _ = filler.get(call, written)
    line = None if text is None else filler.line_of(state.md, text)[0]
    if text is None or (line is not None and not any(part.lstrip().startswith("{{") for part in text.split("\n"))):
        # It goes into a paragraph. If it was written on several lines, see that it stays in one.
        if silent or last == start:
            return False
        state.push("paragraph_open", "p", 1)
        token = state.push("inline", "", 0)
        token.content, token.children, token.map = " ".join(written.split()), [], [start, last + 1]
        state.push("paragraph_close", "p", -1)
        state.line = last + 1
        return True
    if silent:
        return True
    out: list[Token] = []
    filler.inside(call, text, lambda: state.md.block.parse(text, state.md, state.env, out))
    for token in out:
        token.level += state.level + 1                       # so its headings aren't taken for the page's own
        if token.type == "heading_open":
            token.meta["template"] = True
        elif token.type == "fence":                          # a navbox shows which template it's from
            token.meta.setdefault("from_template", call.title)
    state.tokens.extend(out)
    state.line = last + 1
    return True


def _inline(state: StateInline, silent: bool) -> bool:
    from .wikitext import add_category
    filler: Filler | None = state.env.get("filler")
    if filler is None or not state.src.startswith("{{", state.pos):
        return False
    stop = _end_of(state.env, state.src, state.pos)
    if stop is None or stop > state.posMax:
        return False
    written = state.src[state.pos:stop]
    if _PAGENAME_RE.fullmatch(written):
        if not silent:
            state.pending += filler.page
        state.pos = stop
        return True
    call = read(written)
    if call is None:
        return False
    if not silent:
        text, problem = filler.get(call, written)
        line, categories = (None, []) if text is None else filler.line_of(state.md, text)
        if line is None:
            token = state.push("template_link", "", 0)
            token.content = written
            token.meta = {"title": call.title, "missing": text is None and filler.sources.get(_title_key(call), "") is None,
                          "problem": problem or tr("This template has to be on a line of its own")}
        else:
            for name in categories:
                add_category(state.env, name)
            children: list[Token] = []
            filler.inside(call, line, lambda: state.md.inline.parse(line, state.md, state.env, children))
            # The marks let a heading keep the same address whatever the template says.
            state.push("template_open", "", 0).content = written
            state.tokens.extend(children)
            state.push("template_close", "", 0)
    state.pos = stop
    return True


def _title_key(call: Call) -> str:
    from .wikitext import title_key
    return title_key(call.title)


def add_to(md: MarkdownIt) -> None:
    md.block.ruler.before("table", "template", _block, {"alt": ["paragraph", "reference", "blockquote", "list"]})
    md.inline.ruler.before("escape", "template", _inline)
    for mark in ("template_open", "template_close"):
        md.add_render_rule(mark, lambda renderer, tokens, idx, options, env: "")
