"""The parts of wiki text beyond plain Markdown: infoboxes, navboxes, galleries, coloured code and maths.

Infoboxes, navboxes and galleries are written as blocks of code with a name, so that software that doesn't know them
shows what was written and nothing is lost.
"""

from __future__ import annotations

import html
import re
from functools import lru_cache
from typing import Callable, Iterator
from urllib.parse import quote

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_core import StateCore
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token

from .lang import tr

# Both are ordinary dependencies, but a server that was updated without installing them should still start.
try:
    from latex2mathml.converter import convert as to_mathml
except ImportError:
    to_mathml = None
try:
    from pygments import lexers, token as kinds
except ImportError:
    lexers = None

BOXES = ("infobox", "navbox", "gallery")
MAX_ROWS = 300                      # in one of them


# ---- pictures --------------------------------------------------------------------------------------


def picture_options(text: str) -> tuple[str, int, str]:
    """(caption, width, place) from what follows a picture's name: "300px|right|A loaf". Width 0: as wide as it is."""
    width, place, caption = 0, "", []
    for part in text.split("|"):
        word = part.strip().lower()
        if m := re.fullmatch(r"(\d{1,4})(?:x\d{1,4})?px", word):
            width = max(20, min(int(m[1]), 1600))
        elif word in ("left", "right", "center", "centre"):
            place = word.replace("centre", "center")
        elif word in ("thumb", "thumbnail"):                  # as MediaWiki has it
            width, place = width or 250, place or "right"
        else:
            caption.append(part.strip())
    return "|".join(caption).strip("|"), width, place


# ---- infoboxes and galleries --------------------------------------------------------------------------

PICTURE_LINE_RE = re.compile(r"(\s*(?:file\s*:\s*)?)([^|\[\]\n]+?)(\s*(?:\|.*)?)", re.I)
BOX_PICTURE_RE = re.compile(r"(\s*image\s*:\s*(?:file\s*:\s*)?)([^|\[\]\n]+?)(\s*(?:\|.*)?)", re.I)
_FIELD_RE = re.compile(r"([^:\[\]]{1,80}):(?:\s+(.*))?")


def _picture(line: str, pattern: re.Pattern) -> dict | None:
    """A line like "loaf.jpg | A loaf"."""
    m = pattern.fullmatch(line.strip())
    if not m:
        return None
    caption, _, _ = picture_options(m[3].strip().removeprefix("|"))
    return {"name": m[2], "label": "", "alt": re.sub(r"\[\[(?:[^\[\]|]*\|)?([^\[\]]*)\]\]|[*`]", r"\1", caption), "caption": caption, "width": 0, "place": ""}


def _open(kind: str, tag: str, **attrs) -> Token:
    return Token(f"{kind}_open", tag, 1, attrs=attrs, block=True)


def _close(kind: str, tag: str) -> Token:
    return Token(f"{kind}_close", tag, -1, block=True)


def _words(text: str) -> Token:
    return Token("inline", "", 0, content=text.strip(), children=[], level=1)


def _infobox(text: str) -> list[Token]:
    title, rows = "", []

    def wide(tag: str, *inside: Token, cls: str = "") -> None:
        attrs = {"colspan": "2"} | ({"class": cls} if cls else {})
        rows.extend([_open("box_row", "tr"), _open("box_cell", tag, **attrs), *inside, _close("box_cell", tag),
                     _close("box_row", "tr")])
    for line in text.split("\n")[:MAX_ROWS]:
        if not line.strip():
            continue
        m = _FIELD_RE.fullmatch(line.strip())
        name, value = (m[1].strip(), (m[2] or "").strip()) if m else ("", line)
        if name.casefold() == "title" and value and not title:
            title = value
        elif name.casefold() == "image" and value and (picture := _picture(line, BOX_PICTURE_RE)):
            caption = [_open("box_caption", "span", **{"class": "caption"}), _words(picture["caption"]),
                       _close("box_caption", "span")] if picture["caption"] else []
            wide("td", Token("wikifile", "", 0, meta=picture | {"width": 300}), *caption, cls="picture")
        elif not m:
            wide("td", _words(value))
        elif not value:
            wide("th", _words(name), cls="part")
        else:
            rows += [_open("box_row", "tr"), _open("box_cell", "th"), _words(name), _close("box_cell", "th"),
                     _open("box_cell", "td"), _words(value), _close("box_cell", "td"), _close("box_row", "tr")]
    body, rows = rows, []
    if title:
        wide("th", _words(title), cls="title")
    return [_open("box", "table", **{"class": "infobox"}), _open("box_body", "tbody"), *rows, *body,
            _close("box_body", "tbody"), _close("box", "table")]


_LINKS_RE = re.compile(r"(?:\s*\[\[[^\[\]\n]+\]\])+\s*")


def _items(value: str) -> list[str]:
    """A navbox's links, apart. Dots or bullets between them are taken out, as the list shows its own. Links with only
    spaces between them are apart too. Ones in links, templates and code stay."""
    items, depth, quoted, start = [], 0, False, 0
    for i, c in enumerate(value):
        if c == "`":
            quoted = not quoted
        elif not quoted and value.startswith(("[[", "{{"), i):
            depth += 1
        elif not quoted and depth and value.startswith(("]]", "}}"), i - 1) and value[i - 1:i + 1] in ("]]", "}}"):
            depth -= 1
        elif not quoted and not depth and c in "·•":
            items.append(value[start:i])
            start = i + 1
    items.append(value[start:])
    out = []
    for item in (i.strip() for i in items):
        if _LINKS_RE.fullmatch(item):
            out += re.findall(r"\[\[[^\[\]\n]+\]\]", item)
        elif item:
            out.append(item)
    return out


def _links(value: str) -> list[Token]:
    """Several in a row, with a dot between each."""
    items = _items(value)
    return _row(items) if len(items) > 1 else [_words(value)]


_BULLET_RE = re.compile(r"[*-](?:\s+(.*))?")


def _row(items: list[str]) -> list[Token]:
    out = [_open("navbox_list", "ul", **{"class": "hlist"})]
    for item in items:
        out += [_open("navbox_item", "li"), _words(item), _close("navbox_item", "li")]
    return out + [_close("navbox_list", "ul")]


def _navbox(text: str, template: str = "") -> list[Token]:
    """Links to related pages, across the end of a page. Its title folds it. `template` is the one it's from, which
    gets links to view and edit it, as in MediaWiki."""
    title, folded, rows = "", False, []
    lines = [line.strip() for line in text.split("\n")[:MAX_ROWS]]        # an empty one ends a list

    def bullets(at: int) -> list[str]:
        """The items of the bulleted lines from there on, each whole, with whatever follows its link."""
        found = []
        while at + len(found) < len(lines) and (b := _BULLET_RE.fullmatch(lines[at + len(found)])):
            found.append((b[1] or "").strip())
        return found
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line:
            continue
        if _BULLET_RE.fullmatch(line):                   # a list without a name goes across
            items = bullets(i - 1)
            i += len(items) - 1
            if any(items):
                rows += [_open("box_row", "tr"), _open("box_cell", "td", colspan="2"), *_row([x for x in items if x]),
                         _close("box_cell", "td"), _close("box_row", "tr")]
            continue
        m = _FIELD_RE.fullmatch(line)
        name, value = (m[1].strip(), (m[2] or "").strip()) if m else ("", line)
        if name.casefold() == "title" and value and not title:
            title = value
        elif name.casefold() == "folded" and value.casefold() in ("yes", "no"):
            folded = value.casefold() == "yes"
        elif m and not value and bullets(i) and not any(bullets(i)):  # its blanks were left empty
            i += len(bullets(i))
        elif m and (value or (items := [x for x in bullets(i) if x])):
            if not value:
                i += len(bullets(i))
            rows += [_open("box_row", "tr"), _open("box_cell", "th"), _words(name), _close("box_cell", "th"),
                     _open("box_cell", "td"), *(_links(value) if value else _row(items)), _close("box_cell", "td"), _close("box_row", "tr")]
        else:
            tag = "th" if m else "td"
            rows += [_open("box_row", "tr"), _open("box_cell", tag, **{"colspan": "2"} | ({"class": "part"} if m else {})),
                     *([_words(name)] if m else _links(value)), _close("box_cell", tag), _close("box_row", "tr")]
    table = [_open("box", "table"), _open("box_body", "tbody"), *rows, _close("box_body", "tbody"), _close("box", "table")] if rows else []
    tools = [Token("navbox_tools", "", 0, meta={"title": template})] if template else []
    if not title:
        return [_open("navbox", "section", **{"class": "navbox"}), *tools, *table, _close("navbox", "section")]
    return [_open("navbox", "details", **{"class": "navbox"} | ({} if folded else {"open": ""})), _open("navbox_title", "summary"),
            *tools, _words(title), _close("navbox_title", "summary"), *table, _close("navbox", "details")]


def _render_tools(renderer, tokens, idx, options, env) -> str:
    """V · T · E: the template's page, its talk page and its editor. Not in what's sent to other servers, which have their own."""
    from .wikitext import Target
    if env.get("absolute"):
        return ""
    title = tokens[idx].meta["title"]
    target = Target(env["name"], env["domain"], title)
    links = ((env["href"](target), tr("View this template"), tr("V")),
             (f"/wiki/{target.handle}/talk?title={quote(title)}", tr("Talk about this template"), tr("T")),
             (f"/wiki/{target.handle}/new?title={quote(title)}", tr("Edit this template"), tr("E")))
    return '<span class="navbox-tools">' + " · ".join(
        f'<a href="{html.escape(href)}" title="{html.escape(about)}">{html.escape(letter)}</a>' for href, about, letter in links) + "</span>"


def _gallery(text: str) -> list[Token]:
    out = [_open("gallery", "ul", **{"class": "gallery"})]
    for line in text.split("\n")[:MAX_ROWS]:
        if line.strip() and (picture := _picture(line, PICTURE_LINE_RE)):
            out += [_open("gallery_item", "li"), Token("wikifile", "", 0, meta=picture | {"width": 200})]
            if picture["caption"]:
                out += [_open("gallery_caption", "span", **{"class": "caption"}), _words(picture["caption"]),
                        _close("gallery_caption", "span")]
            out.append(_close("gallery_item", "li"))
    return [*out, _close("gallery", "ul")]


def _boxes(state: StateCore) -> None:
    """Runs before the text inside blocks is read, so links in an infobox are like any others."""
    out: list[Token] = []
    for token in state.tokens:
        name = token.info.strip().casefold() if token.type == "fence" else ""
        if name in BOXES:
            if name == "navbox":
                from .wikitext import is_template
                own = state.env.get("title", "") if is_template(state.env.get("title", "")) and not token.level else ""
                made = _navbox(token.content, (token.meta or {}).get("from_template") or own)
            else:
                made = {"infobox": _infobox, "gallery": _gallery}[name](token.content)
            for t in made:
                t.map = token.map
            out += made
        else:
            out.append(token)
    state.tokens = out


_FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})\s*(.*)")


def lines_with_kind(text: str) -> Iterator[tuple[str, str]]:
    """Each line of a page, and what it's part of: "" for ordinary text, "code", or one of BOXES."""
    mark, kind = "", ""
    for line in text.split("\n"):
        m = _FENCE_RE.fullmatch(line)
        if not mark and m and not (m[1][0] == "`" and "`" in m[2]):
            mark, name = m[1], m[2].strip().casefold()
            kind = name if name in BOXES else "code"
            yield line, "code"
        elif mark and m and m[1][0] == mark[0] and len(m[1]) >= len(mark) and not m[2].strip():
            mark = kind = ""
            yield line, "code"
        else:
            yield line, kind


# ---- coloured code ----------------------------------------------------------------------------------------

MAX_COLOURED = 50_000               # characters in one block


def _colours() -> list[tuple[object, str]]:
    return [(kinds.Generic.Deleted, "gone"), (kinds.Generic.Inserted, "came"), (kinds.Generic.Heading, "name"),
            (kinds.Comment, "note"), (kinds.Keyword, "key"), (kinds.Operator.Word, "key"),
            (kinds.String, "string"), (kinds.Number, "number"), (kinds.Name.Function, "name"),
            (kinds.Name.Class, "name"), (kinds.Name.Tag, "key"), (kinds.Name.Attribute, "name"),
            (kinds.Name.Decorator, "name"), (kinds.Name.Builtin, "name")]


@lru_cache(maxsize=500)
def coloured(code: str, language: str) -> str:
    """The code as HTML with its parts marked, or "" if the language isn't known."""
    if lexers is None or len(code) > MAX_COLOURED:
        return ""
    try:
        lexer = lexers.get_lexer_by_name(language.casefold(), stripnl=False, ensurenl=False)
    except Exception:
        return ""
    out, last, held = [], "", []

    def put() -> None:
        text = html.escape("".join(held))
        out.append(f'<span class="hl-{last}">{text}</span>' if last else text)
        held.clear()
    groups = _colours()
    for kind, text in lexer.get_tokens(code):
        cls = next((name for group, name in groups if kind in group), "")
        if cls != last and held:
            put()
        last = cls
        held.append(text)
    if held:
        put()
    return "".join(out)


def _highlight(code: str, language: str, attrs: str) -> str:
    return coloured(code, language) if language else ""


# ---- maths ---------------------------------------------------------------------------------------------------

MAX_MATHS = 5000                    # characters in one formula
MATHS_TAGS = {"math", "semantics", "annotation", "mrow", "mi", "mo", "mn", "mtext", "mspace", "mfrac", "msqrt", "mroot",
              "msub", "msup", "msubsup", "munder", "mover", "munderover", "mtable", "mtr", "mtd", "mstyle", "mpadded",
              "mphantom", "menclose", "mmultiscripts", "mprescripts", "none"}
MATHS_ATTRS = {"math": {"display"}, "annotation": {"encoding"}, "mi": {"mathvariant"}, "mspace": {"width"},
               "mo": {"stretchy", "fence", "form", "lspace", "rspace", "minsize", "maxsize"}, "mover": {"accent"},
               "munder": {"accentunder"}, "mfrac": {"linethickness"}, "mtd": {"columnalign"},
               "mstyle": {"displaystyle", "scriptlevel"}, "mtable": {"displaystyle"}, "menclose": {"notation"}}
_LENGTH_RE = re.compile(r"-?[0-4]?(\.\d+)?(em|ex)?")
_ALIGNED_RE = re.compile(r"\\(begin|end)\{(?:aligned|gathered|align)\}")


def maths_attribute(tag: str, name: str, value: str) -> str | None:
    """Nothing in a formula may be so large that it covers the page."""
    if tag != "img" and name in ("width", "lspace", "rspace", "minsize", "maxsize", "linethickness") and not _LENGTH_RE.fullmatch(value):
        return None
    return value


@lru_cache(maxsize=2000)
def maths(tex: str, display: bool) -> str:
    """LaTeX as MathML, which browsers draw by themselves. What can't be read is shown as it was written."""
    tex = tex.strip()
    shown = html.escape(tex)
    try:
        if to_mathml is None or len(tex) > MAX_MATHS:
            raise ValueError
        out = to_mathml(_ALIGNED_RE.sub(r"\\\1{align*}", tex))
        inner = re.fullmatch(r"<math[^>]*>(.*)</math>", out, re.S)[1]
    except Exception:                                       # it raises many kinds, for text that isn't quite LaTeX
        return f'<code class="maths-wrong" title="This formula can\'t be read">{shown}</code>'
    return (f'<math display="{"block" if display else "inline"}"><semantics>{inner}'
            f'<annotation encoding="application/x-tex">{shown}</annotation></semantics></math>')


# "$5 and $10" isn't a formula: no space inside the dollar signs, and nothing that could be a word after the second.
_INLINE_RE = re.compile(r"\$(?![\s$])((?:\\.|[^\\$])*?(?:\\.|[^\\$\s]))\$(?![\w$])", re.S)
_DOUBLE_RE = re.compile(r"\$\$(?!\$)((?:\\.|[^\\$])+?)\$\$(?!\$)", re.S)


def _maths_inline(state: StateInline, silent: bool) -> bool:
    if state.src[state.pos] != "$":
        return False
    before = state.src[state.pos - 1] if state.pos else ""
    m = _DOUBLE_RE.match(state.src, state.pos, state.posMax) or _INLINE_RE.match(state.src, state.pos, state.posMax)
    if not m or before == "$" or before.isalnum() or not m[1].strip():
        return False
    if not silent:
        token = state.push("maths", "", 0)
        token.content, token.meta = m[1], {"display": m[0].startswith("$$")}
    state.pos = m.end()
    return True


def _maths_block(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    if state.is_code_block(start):
        return False

    def line(n: int) -> str:
        return state.src[state.bMarks[n] + state.tShift[n]:state.eMarks[n]].rstrip()
    first = line(start)
    if not first.startswith("$$"):
        return False
    parts, last = [first[2:]], start
    if len(first) > 4 and first.endswith("$$"):
        parts = [first[2:-2]]
    else:
        for last in range(start + 1, end):
            text = line(last)
            if not text or state.sCount[last] < state.blkIndent:
                return False
            if text.endswith("$$"):
                parts.append(text[:-2])
                break
            parts.append(text)
        else:
            return False
    tex = "\n".join(parts)
    if not tex.strip() or "$$" in tex:
        return False
    if silent:
        return True
    token = state.push("maths_block", "", 0)
    token.content, token.map = tex, [start, last + 1]
    state.line = last + 1
    return True


def _render_maths(renderer, tokens, idx, options, env) -> str:
    return maths(tokens[idx].content, tokens[idx].meta["display"])


def _render_maths_block(renderer, tokens, idx, options, env) -> str:
    return f'<p class="maths">{maths(tokens[idx].content, True)}</p>\n'


def add_to(md: MarkdownIt) -> None:
    md.options["highlight"] = _highlight
    md.core.ruler.after("block", "boxes", _boxes)
    md.inline.ruler.before("escape", "maths", _maths_inline)
    md.block.ruler.before("fence", "maths_block", _maths_block, {"alt": ["paragraph", "blockquote", "list"]})
    md.add_render_rule("maths", _render_maths)
    md.add_render_rule("navbox_tools", _render_tools)
    md.add_render_rule("maths_block", _render_maths_block)


# ---- changing text -----------------------------------------------------------------------------------------------

_FILE_LINK_RE = re.compile(r"(\[\[\s*file:\s*)([^\[\]|\n]+?)(\s*(?:\|[^\[\]\n]*)?\]\])", re.I)


def change_text(text: str, change: Callable[[str], str]) -> str:
    """Apply `change` to the lines that aren't code."""
    return "\n".join(line if kind == "code" else change(line) for line, kind in lines_with_kind(text))


def change_pictures(text: str, change: Callable[[str], str]) -> str:
    """Apply `change` to the name of each picture a page shows."""
    def put(m: re.Match) -> str:
        return m[1] + change(m[2].strip()) + m[3]

    out = []
    for line, kind in lines_with_kind(text):
        if kind == "gallery" and (m := PICTURE_LINE_RE.fullmatch(line)) or kind == "infobox" and (m := BOX_PICTURE_RE.fullmatch(line)):
            line = put(m)
        elif kind != "code":
            line = _FILE_LINK_RE.sub(put, line)
        out.append(line)
    return "\n".join(out)
