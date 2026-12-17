"""MediaWiki's wiki text, turned into Fediwiki's. No database.

Finished pieces are put away under a mark, \\x02number\\x03, so that later steps leave them alone: first code and
formulas, then templates from the inside out, then footnotes, links and HTML. What's left is read line by line.
Nothing a page says is dropped because it isn't understood: it's kept as it was written, as code.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import quote

from .wikis import file_name
from .wikitext import TitleError, clean_title

log = logging.getLogger("fediwiki.mediawiki")
MAX_NESTED = 40                     # templates inside templates
MAX_COLUMNS, MAX_ROWS = 60, 3000    # in a table
PICTURES = {"jpg": "jpg", "jpeg": "jpg", "png": "png", "gif": "gif", "webp": "webp",
            "svg": "png", "tif": "png", "tiff": "png"}              # the last ones have to be changed to be added here
# What MediaWiki calls a picture's place in some other languages.
PLACES = {"links": "left", "rechts": "right", "zentriert": "center", "gauche": "left", "droite": "right", "centré": "center",
          "izquierda": "left", "derecha": "right", "centro": "center", "sinistra": "left", "destra": "right",
          "esquerda": "left", "direita": "right", "mini": "thumb", "miniatur": "thumb", "vignette": "thumb", "miniatura": "thumb",
          "miniaturadeimagen": "thumb", "min": "thumb", "frame": "thumb", "framed": "thumb", "thumbnail": "thumb"}

_MARK_RE = re.compile("\x02(\\d+)\x03")
_PIPE, _EQUALS, _STRIKE, _BREAK, _QUOTE, _UNQUOTE = "\x04", "\x05", "\x06", "\x07", "\x0e", "\x0f"


@dataclass
class Site:
    """What a page needs to know about the wiki it's from."""
    name: str = ""
    host: str = ""
    namespaces: dict[str, tuple[int, str]] = field(default_factory=dict)    # by lower-case name: number, usual name
    titles: dict[str, str] = field(default_factory=dict)                    # the titles they had, and have here
    templates: dict[str, tuple[str, bool]] = field(default_factory=dict)    # those that are imported, by lower-case name:
    #                                                                         name here, and if it needs lines of its own

    def namespace(self, title: str) -> tuple[int, str, str]:
        """(number, its usual name, the rest of the title). 0 for an ordinary page."""
        prefix, colon, rest = title.partition(":")
        found = self.namespaces.get(" ".join(prefix.replace("_", " ").split()).casefold()) if colon else None
        return (*found, rest.strip()) if found else (0, "", title)

    def usual(self, title: str) -> str:
        """As MediaWiki has it in its list of pages."""
        number, name, rest = self.namespace(" ".join(title.replace("_", " ").split()))
        rest = rest[:1].upper() + rest[1:]
        return f"{name}:{rest}" if number else rest

    def new_title(self, title: str) -> str | None:
        """What a page is called here, also one that isn't written yet."""
        usual = self.usual(title)
        return self.titles.get(usual) or fit_title(usual, self.namespace(usual)[0])


def fit_title(title: str, number: int = 0) -> str | None:
    """A title as near to this one as can be used here."""
    if number == 14:
        title = "Category:" + title.partition(":")[2]
    title = title.replace("\\", "-").lstrip("! ")
    title = "/".join(part for part in title.split("/") if part.strip() not in ("", ".", "..")) or title
    for attempt in (title, title[:200], re.sub(r"[\[\]|#<>{}]", "-", title)[:200], f"Page {title}"[:200]):
        try:
            return clean_title(attempt)
        except TitleError:
            continue
    return None


@dataclass
class Converted:
    text: str
    templates: set[str] = field(default_factory=set)        # kept as they were written
    pictures: dict[str, str] = field(default_factory=dict)  # name here: name there
    called: set[str] = field(default_factory=set)           # the imported templates it uses, by lower-case name
    complete: bool = True                                   # for a template: nothing in it was too complex


def shown_part(text: str) -> str:
    """What a template's page shows on others, without its documentation."""
    if only := re.findall(r"<onlyinclude>(.*?)</onlyinclude>", text, re.I | re.S):
        return "".join(only)
    text = re.sub(r"<noinclude>.*?(</noinclude>|\Z)", "", text, flags=re.I | re.S)
    return re.sub(r"</?includeonly\s*/?>|<noinclude\s*/>", "", text, flags=re.I)


def has_own(name: str) -> bool:
    """Whether a template's calls are turned into something else here, so that it isn't needed."""
    return bool(_NOTHING_RE.fullmatch(name) or name in _PAGES or name in _AS_IS or name in _DATES or name in _OWN
                or name.startswith("cite ") or re.match(r"infobox\b|.*\binfobox$", name))


def convert(text: str, title: str, site: Site, redirect: bool = False, template: bool = False) -> Converted:
    """`redirect`: the export says that this is one, in whatever language."""
    page = _Page(title, site, template)
    if template:
        text = shown_part(text)
    text = re.sub("[\x00-\x08\x0b-\x1f\x7f]", "", text.replace("\r\n", "\n"))
    m = re.match(r"\s*#(redirect|\w+)\s*:?\s*\[\[([^\[\]|\n]+)[^\[\]\n]*\]\]", text, re.I)
    if m and (redirect or m[1].lower() == "redirect"):
        target, _, section = m[2].lstrip(" :").partition("#")
        if new := site.new_title(target) if target.strip() else title:
            return Converted(f"#REDIRECT [[{new}{'#' + section.strip() if section.strip() else ''}]]\n")
    try:
        out = page.document(text)
    except Exception:                                       # one odd page shouldn't stop a whole import
        log.exception("couldn't convert %r", title)
        page.templates.add("(the whole page)")
        out = fence(text, "mediawiki")
    complete = not page.templates and not page.too_complex and bool(out.strip()) and all(blank in out for blank in page.blanks)
    return Converted(out.strip() + "\n" if out.strip() else "", page.templates, page.pictures, page.called, complete)


# ---- small things -----------------------------------------------------------------------------------


def fence(code: str, language: str = "") -> str:
    code = code.strip("\n")
    ticks = "`" * max(3, 1 + max((len(run) for run in re.findall("`+", code)), default=0))
    return f"{ticks}{language}\n{code}\n{ticks}"


def code_span(code: str) -> str:
    code = " ".join(code.split())
    if not code:
        return ""
    ticks = "`" * (1 + max((len(run) for run in re.findall("`+", code)), default=0))
    space = " " if code[0] == "`" or code[-1] == "`" else ""
    return f"{ticks}{space}{code}{space}{ticks}"


def one_line(text: str) -> str:
    """For a table, a heading or a footnote, which can't have more."""
    if "\n" not in text:
        return text.strip()
    lines = [line for line in text.split("\n") if not re.fullmatch(r"\s*`{3,}\w*\s*", line)]
    return " ".join(line.strip().removesuffix("\\").strip() for line in lines if line.strip())


def escape(text: str) -> str:
    """Ordinary characters that mean something in Markdown but not in MediaWiki."""
    text = re.sub(r"([\\*`])", r"\\\1", text)
    text = re.sub(r"(?<![^\W_])_|_(?![^\W_])", r"\\_", text).replace("~~", r"\~~")
    text = re.sub(r"\[(?=\^)|\](?=[(:\[])", r"\\\g<0>", text)
    return text.replace("$", r"\$") if text.count("$") > 1 else text


_LINE_START_RE = re.compile(r"^(?=[>+](?:\s|$)|>|-\s|-{2,}\s*$|=+\s*$|#{1,6}(?:\s|$))", re.M)
_UP = str.maketrans("0123456789+-=()ni−", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ⁻")
_DOWN = str.maketrans("0123456789+-=()−", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎₋")


def _raised(text: str, up: bool) -> str:
    text = text.strip()
    if re.fullmatch(r"[0-9+\-=()−ni]+" if up else r"[0-9+\-=()−]+", text):
        return text.translate(_UP if up else _DOWN)
    if not text or _MARK_RE.search(text) or (up and re.fullmatch(r"st|nd|rd|th|e|er|re|[oa]", text)):
        return text
    return ("^" if up else "_") + (text if re.fullmatch(r"\w+", text) else f"({text})")


def emphasis(line: str) -> str:
    """''Italic'' and '''bold''' as Markdown has them, with no space just inside the marks."""
    parts = re.split(r"('{2,})", line)
    if len(parts) == 1:
        return line
    for i in range(1, len(parts), 2):
        n = len(parts[i])
        if n == 4 or n > 5:                                  # the first ones are just apostrophes
            parts[i - 1] += "'" * (1 if n == 4 else n - 5)
            parts[i] = "'" * (3 if n == 4 else 5)
    bold = [i for i in range(1, len(parts), 2) if len(parts[i]) in (3, 5)]
    italic = [i for i in range(1, len(parts), 2) if len(parts[i]) in (2, 5)]
    if len(bold) % 2 and len(italic) % 2 and (threes := [i for i in bold if len(parts[i]) == 3]):
        # As in l'''homme'': one of them is an apostrophe and then italics.
        i = min(threes, key=lambda i: (not re.search(r"(^|\s)\S$", parts[i - 1]), not parts[i - 1][-1:].strip()))
        parts[i - 1], parts[i] = parts[i - 1] + "'", "''"
    out, is_open, want = "", [], set()
    for i, part in enumerate(parts):
        if i % 2:
            want ^= {2: {"*"}, 3: {"**"}, 5: {"*", "**"}}[len(part)]
            continue
        core = part.strip()
        if not core:
            out += part
            continue
        keep = 0
        while keep < len(is_open) and is_open[keep] in want:
            keep += 1
        for mark in reversed(is_open[keep:]):                # put before any space that's there already
            end = len(out.rstrip())
            out = out[:end] + mark + out[end:]
        del is_open[keep:]
        lead = part[:len(part) - len(part.lstrip())]
        out += lead
        for mark in ("**", "*"):
            if mark in want and mark not in is_open:
                is_open.append(mark)
                out += mark
        out += part[len(lead):]
    for mark in reversed(is_open):
        end = len(out.rstrip())
        out = out[:end] + mark + out[end:]
    return out


def _paired(text: str, tags: str, put: Callable[[re.Match, str], str]) -> str:
    """Change each <tag>…</tag>. An opening tag belongs with the next closing one, unless another opens first."""
    out, at, start = [], 0, None
    for m in re.finditer(rf"<(/?)({tags})\b([^<>]*)>", text, re.I):
        if not m[1]:
            start = None if m[3].endswith("/") else m
        elif start is not None and start[2].lower() == m[2].lower():
            out += [text[at:start.start()], put(start, text[start.end():m.start()])]
            at, start = m.end(), None
    return "".join([*out, text[at:]])


def _attributes(text: str) -> dict[str, str]:
    return {k.lower(): (a or b or c) for k, a, b, c in
            re.findall(r"([\w:-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'>]+))", text)}


def _split(text: str) -> list[str]:
    """A template's parts. A | inside [[a link|like this]] doesn't count."""
    out, depth, start = [], 0, 0
    for m in re.finditer(r"\[\[|\]\]|\|", text):
        if m[0] == "[[":
            depth += 1
        elif m[0] == "]]":
            depth = max(0, depth - 1)
        elif not depth:
            out.append(text[start:m.start()])
            start = m.end()
    return [*out, text[start:]]


# ---- templates that are in wide use, and say something by themselves --------------------------------------

_NOTHING_RE = re.compile(r"(defaultsort|defaultcategorysort|defaultsortkey|displaytitle)\s*:.*|reflist|references|notelist|refbegin|refend|clear|"
                         r"clear ?(left|right)|clr|-|toc|toc ?(limit|left|right)|compact toc|short description|use \w+ (dates|english)|"
                         r"italic title|lowercase( title)?|lead too short", re.I | re.S)
_PAGES = {"main": "Main page", "main article": "Main page", "main articles": "Main pages", "see also": "See also",
          "further": "More in", "further information": "More in", "details": "More in"}
_AS_IS = {"nowrap", "nobr", "small", "smaller", "big", "larger", "center", "strong", "em", "bold", "italic", "plainlist", "flatlist",
          "nobold", "noitalic"}
_DATES = {"birth date", "birth date and age", "death date", "death date and age", "start date", "start date and age", "end date",
          "film date", "dob", "bda"}
_OWN = {"!", "=", "lang", "transl", "transliteration", "quote", "blockquote", "cquote", "quotation", "convert", "cvt", "citation needed", "cn",
        "fact", "ubl", "unbulleted list", "hlist", "flat list", "url", "official website", "official", "citation", "navbox", "sitename",
        "pagename"}
_NO_ROW_RE = re.compile(r"(.*[ _])?(size|width|upright|alt|style|class|color|colour|bgcolor)|.*(size|style|color|colour)", re.I)
_PICTURE_KEYS = {"image", "image1", "image name", "img", "photo", "picture", "logo", "cover"}
_CAPTION_KEYS = {"caption", "image caption", "caption1", "photo caption", "logo caption"}


class _Page:
    def __init__(self, title: str, site: Site, template: bool = False):
        self.title, self.site, self.template = title, site, template
        self.blanks: list[str] = []                          # of a template
        self.too_complex = False
        self.called: set[str] = set()
        self.pieces: list[str] = []
        self.written: list[str] = []                         # the same pieces as they were in MediaWiki
        self.blocks: set[str] = set()                        # marks of those that need lines of their own
        self.formulas: dict[str, str] = {}
        self.notes: list[str] = []                           # footnotes
        self.named: dict[str, int] = {}
        self.categories: list[str] = []
        self.templates: set[str] = set()
        self.pictures: dict[str, str] = {}

    # ---- putting pieces away -------------------------------------------------------------------

    def keep(self, text: str, written: str | None = None) -> str:
        self.pieces.append(text)
        self.written.append(text if written is None else written)
        return f"\x02{len(self.pieces) - 1}\x03"

    def block(self, text: str, written: str | None = None) -> str:
        mark = self.keep(text, written)
        self.blocks.add(mark)
        return f"\n\n{mark}\n\n"

    def _back(self, text: str, pieces: list[str]) -> str:
        for _ in range(MAX_NESTED * 2):
            if "\x02" not in text:
                break
            text = _MARK_RE.sub(lambda m: pieces[int(m[1])], text)
        return text

    def restored(self, text: str) -> str:
        return self._back(text, self.pieces)

    def as_written(self, text: str) -> str:
        return self._back(text, self.written).replace(_PIPE, "{{!}}").replace(_EQUALS, "{{=}}")

    def as_code(self, name: str, text: str) -> str:
        """Something that isn't understood."""
        self.templates.add(name[:100])
        text = self.as_written(text)
        return self.block(fence(text, "mediawiki"), text) if "\n" in text.strip() else self.keep(code_span(text), text)

    # ---- the steps ---------------------------------------------------------------------------------

    def document(self, text: str) -> str:
        text = re.sub(r"^[ \t]*<!--(?:(?!-->).)*-->[ \t]*\n", "", text, flags=re.M | re.S)
        text = _RAW_RE.sub(self._raw, text)
        text = self._templates(text)
        text = re.sub(r"__[A-Z]{3,}__", "", text.replace(_PIPE, "|").replace(_EQUALS, "="))
        out = self._blocks(self._marks(text).split("\n"))
        for n, note in enumerate(self.notes, 1):
            out.append(f"[^{n}]: {note or 'The source is missing.'}" if n == 1 else f"\x00[^{n}]: {note or 'The source is missing.'}")
        out += [f"Category: {name}" if i == 0 else f"\x00Category: {name}" for i, name in enumerate(self.categories)]
        return "\n\n".join(out).replace("\n\n\x00", "\n")

    def _marks(self, text: str) -> str:
        """Everything inside lines: footnotes, HTML, links."""
        text = _paired(text, "references", lambda m, inside: self._footnotes(inside) and "")
        text = re.sub(r"<references\b[^<>]*/?>", "", text, flags=re.I)
        return self._urls(self._links(self._html(self._footnotes(text))))

    def inline(self, text: str, line_break: str = " ") -> str:
        """Finished text from a piece that hasn't been through the steps after templates."""
        return self.finish(self._marks(text.replace(_PIPE, "|").replace(_EQUALS, "=")), line_break)

    def finish(self, text: str, line_break: str = " ") -> str:
        """Marked text as Markdown."""
        parts = re.split("(\x02\\d+\x03)", text)
        text = "".join(part if i % 2 else escape(part) for i, part in enumerate(parts))
        text = "\n".join(emphasis(line) for line in text.split("\n"))
        text = _LINE_START_RE.sub(r"\\", text)
        text = re.sub(r"^(\d{1,9})([.)])(?=\s)", r"\1\\\2", text, flags=re.M)
        text = re.sub(r"^category:", "Category&#58;", text, flags=re.M | re.I)
        return self.restored(text).replace(_STRIKE, "~~").replace(_QUOTE, "").replace(_UNQUOTE, "").replace(_BREAK, line_break)

    def plain(self, text: str) -> str:
        """Words only, for the text of a link."""
        text = re.sub(r"\[\[(?:[^\[\]|]*\|)?([^\[\]]*)\]\]", r"\1", self.restored(text))
        text = re.sub(r"\[(?:https?:)?//\S+\s*([^\]]*)\]", r"\1", text)
        text = re.sub(r"<[^<>]*>|'{2,}|[`" + _STRIKE + _QUOTE + _UNQUOTE + "]", "", text.replace(_BREAK, " "))
        text = " ".join(html.unescape(text).split()).replace("[", "(").replace("]", ")")
        return re.sub("[\x00-\x1f]", "", text)

    # ---- code, formulas and galleries ----------------------------------------------------------------------

    def _raw(self, m: re.Match) -> str:
        if not m[1]:
            return ""                                          # a comment
        tag, options, inside = m[1].lower(), m[2] or "", m[3] or ""
        if tag == "nowiki":
            return self.keep(" ".join(escape(html.unescape(inside)).split("\n")), m[0])       # also an empty one, which keeps marks apart
        if tag == "pre":
            return self.block(fence(html.unescape(re.sub(r"</?nowiki\s*/?>", "", inside))), m[0])
        if tag in ("syntaxhighlight", "source"):
            if re.search(r"\binline\b", options):
                return self.keep(code_span(inside), m[0])
            language = re.sub(r"[^\w+#-]", "", _attributes(options).get("lang", ""))
            return self.block(fence(inside, language), m[0])
        if tag == "math":
            tex = " ".join(inside.split())
            if not tex or "$" in tex:
                return self.keep(code_span(tex), m[0])
            if _attributes(options).get("display") == "block":
                return self.block(f"$$\n{tex}\n$$", m[0])
            mark = self.keep(f"${tex}$", m[0])
            self.formulas[mark] = tex
            return mark
        if tag == "gallery":
            return self._gallery(inside, m[0])
        return self.as_code(f"<{tag}>", m[0])

    def _gallery(self, inside: str, written: str) -> str:
        rows = []
        for line in inside.split("\n"):
            name, _, rest = line.strip().partition("|")
            number, _, bare = self.site.namespace(name)
            if not name.strip():
                continue
            name = self._picture_name(bare if number == 6 else name)
            caption = [p for p in _split(rest) if not re.match(r"\s*(alt|link|lang|page)\s*=", p)]
            caption = self.plain("|".join(caption)).strip()
            rows.append(name + (f" | {caption}" if caption else ""))
        return self.block(fence("\n".join(rows), "gallery"), written) if rows else ""

    def _picture_name(self, name: str) -> str:
        """What it'll be called here once someone adds it."""
        there = " ".join(html.unescape(name).replace("_", " ").split())
        stem, dot, ext = there.rpartition(".")
        here = re.sub(r"[^\w.\-]+", "_", there).strip("._") or "picture"
        if dot and ext.lower() in PICTURES and re.search(r"[^\W_]", stem):
            here = file_name(there, PICTURES[ext.lower()])
        self.pictures[here] = there[:1].upper() + there[1:]
        return here

    # ---- templates ---------------------------------------------------------------------------------------------

    def _templates(self, text: str) -> str:
        n = 1
        while n:
            text, n = _BLANK_RE.subn(self._blank if self.template else lambda m: m[2] or "", text)
        for _ in range(MAX_NESTED):
            text, n = _TEMPLATE_RE.subn(lambda m: self._template(m[1]), text)
            if not n:
                break
        return text

    def _blank(self, m: re.Match) -> str:
        name, default = " ".join(m[1].split()), one_line(self.inline(m[2] or ""))
        if not name or len(name) > 80 or re.search(r"[{}|\n\x02]", name + default):
            self.too_complex = True
            return ""
        self.blanks.append(f"{{{{{{{name}{'|' + default if default else ''}}}}}}}")
        return self.keep(self.blanks[-1])

    def _call(self, low: str, numbered: list[str], named: dict[str, str], written: str) -> str:
        """One whose template is imported too."""
        name, alone = self.site.templates[low]
        parts = [name]
        values = {str(n): v for n, v in enumerate(numbered, 1)} | named
        for key, value in values.items():
            value = self.inline(value) if value else ""
            if "```" in value or not re.fullmatch(r"\w[\w .\-]{0,79}", key):
                return self.as_code(name, written)
            value = one_line(value)
            parts.append(value if key.isdigit() and "=" not in value else f"{key}={value}")
        self.called.add(low)
        call = "{{" + "|".join(parts) + "}}"
        return self.block(call, written) if alone else self.keep(call, written)

    def _template(self, content: str) -> str:
        parts = _split(content)
        name = " ".join(self.as_written(parts[0]).replace("_", " ").split())
        low = re.sub(r"^(template|msg|subst)\s*:\s*", "", name.lower())
        numbered, named = [], {}
        for part in parts[1:]:
            key, equals, value = part.partition("=")
            if equals and "[[" not in key and "\x02" not in key and "<" not in key and "//" not in key:
                if key.strip().isdigit():
                    numbered += [""] * (min(int(key), 50) - len(numbered))
                    if 0 < int(key) <= 50:
                        numbered[int(key) - 1] = value.strip()
                else:
                    named[key.strip().lower()] = value.strip()
            else:
                numbered.append(part.strip())
        first = numbered[0] if numbered else ""
        if low == "!":
            return _PIPE
        if low == "=":
            return _EQUALS
        if low in ("pagename", "fullpagename", "subjectpagename", "subpagename", "basepagename"):
            return self.keep("{{PAGENAME}}") if self.template else self.title
        if low == "sitename":
            return self.site.name
        if _NOTHING_RE.fullmatch(low) or not low:
            return ""
        if low in _PAGES and first:
            links = ", ".join(p if "[[" in p else f"[[{p.lstrip(':')}]]" for p in numbered if p)
            return f"\n\n''{_PAGES[low]}: {links}''\n\n"
        if low in _AS_IS and first and len(numbered) == 1:
            return f"\n{first}\n" if first.startswith("*") else first
        if low in ("lang", "transl", "transliteration") and len(numbered) >= 2:
            return numbered[-1]
        if low in ("quote", "blockquote", "cquote", "quotation") and (said := first or named.get("text", "")):
            who = " ".join(p for p in (*numbered[1:], named.get("author", ""), named.get("source", "")) if p)
            return f"<blockquote>{said}{f'<br>— {who}' if who else ''}</blockquote>"
        if low in ("convert", "cvt") and len(numbered) >= 2 and re.fullmatch(r"[\d.,/\s−-]+", first) and re.fullmatch(r"[a-zA-Z°/0-9]{1,12}", numbered[1]):
            return f"{first}&nbsp;{numbered[1]}"
        if low in _DATES and (numbers := [p for p in numbered if p.isdigit()][:3]):
            return "-".join(n if i == 0 else n.zfill(2) for i, n in enumerate(numbers))
        if low in ("citation needed", "cn", "fact"):
            return "[citation needed]"
        if low in ("ubl", "unbulleted list", "hlist", "flat list") and numbered:
            return ", ".join(p for p in numbered if p)
        if low in ("url", "official website", "official") and first:
            url = first if "//" in first else f"https://{first}"
            return f"[{url} {numbered[1] if len(numbered) > 1 else 'Official website' if low != 'url' else re.sub('^(https?:)?//', '', first)}]"
        if (low.startswith("cite ") or low == "citation") and (named.get("title") or named.get("url")):
            return self._citation(named)
        if re.match(r"infobox\b|.*\binfobox$", low) and named and not any(numbered):
            return self._infobox(named, "{{" + content + "}}")
        if low == "navbox" and (box := self._navbox(named, "{{" + content + "}}")):
            return box
        if low in self.site.templates:
            return self._call(low, numbered, named, "{{" + content + "}}")
        return self.as_code(name.partition(":")[0] if name.startswith("#") else name, "{{" + content + "}}")

    def _citation(self, about: dict[str, str]) -> str:
        def get(*keys: str) -> str:
            return next((about[k] for k in keys if about.get(k)), "")
        who = ", ".join(p for p in (get("last", "last1", "author", "author1", "authors"), get("first", "first1")) if p)
        title, url = get("title"), get("url", "archive-url", "archiveurl")
        if title and url and "[" not in title and "\x02" not in url:
            title = f"[{url} {title}]"
        work = get("work", "website", "newspaper", "journal", "magazine", "publisher")
        rest = [title or url, f"''{work}''" if work and "'" not in work else work, get("date", "year"),
                f"p. {get('page')}" if get("page") else f"pp. {get('pages')}" if get("pages") else "",
                f"ISBN {get('isbn')}" if get("isbn") else ""]
        return ". ".join(p.rstrip(".") for p in (who, *rest) if p) + "."

    def _navbox(self, about: dict[str, str], written: str) -> str:
        def links(value: str) -> str:
            lines = [re.sub(r"^[*#:;]+\s*", "", line.strip()) for line in value.split("\n")]
            return one_line(self.inline(" · ".join(line for line in lines if line), " "))

        def group(name: str, value: str) -> str:
            """A list stays one, so what follows each link stays with it. Else the links go on one line."""
            items = [one_line(self.inline(re.sub(r"^[*#]+\s*", "", line.strip()), " ")) for line in value.split("\n")
                     if re.match(r"\s*[*#]", line)]
            items = [item for item in items if item.strip()]
            if len(items) > 1 and not any(re.match(r"\s*[^*#\s]", line) for line in value.split("\n")):
                return "\n".join(([f"{name}:"] if name else [""]) + [f"* {item}" for item in items])
            return f"{name}: {links(value)}" if name else links(value)
        rows = [f"title: {links(about['title'])}"] if about.get("title") else []
        if about.get("above"):
            rows.append(group("", about["above"]))
        for n in range(1, 51):
            name, value = about.get(f"group{n}", ""), about.get(f"list{n}", "")
            if value:
                rows.append(group(re.sub(r"[:\[\]]", "", self.plain(name)).strip()[:80], value))
        if about.get("below"):
            rows.append(group("", about["below"]))
        text = "\n".join(rows)
        # One inside another can't be shown.
        return "" if not rows or "```" in text or "navbox" in text.lower() and "{{" in text else self.block(fence(text, "navbox"), self.as_written(written))

    def _infobox(self, about: dict[str, str], written: str) -> str:
        title, picture, caption, rows = "", "", "", []
        for key, value in about.items():
            key = " ".join(key.replace("_", " ").split())
            if not value.strip() or _NO_ROW_RE.fullmatch(key):
                continue
            if key in _PICTURE_KEYS or re.fullmatch(r"[^\[\]|<>\x02\n/]+\.(jpe?g|png|gif|svg|webp)", value, re.I):
                m = re.search(r"\[\[\s*[^\[\]|:]+:\s*([^\[\]|]+)", value) or re.fullmatch(r"\s*(?:\w+:)?([^\[\]|<>\x02]+\.\w{3,4})\s*", value)
                if m:
                    name = self._picture_name(m[1])
                    rows += [f"image: {name}"] if picture else []
                    picture = picture or name
                    continue
            if key in _CAPTION_KEYS:
                caption = self.plain(value)
                continue
            lines = [re.sub(r"^[*#:;]+\s*", "", line.strip()) for line in value.split("\n")]
            value = one_line(self.inline(", ".join(line for line in lines if line), ", ")).replace("```", "`")
            if key in ("name", "title") and not title:
                title = value
            elif value and (key := re.sub(r"[:\[\]]", "", {"image": "picture", "title": "other title", "name": "other name"}.get(key, key)).strip()):
                rows.append(f"{key[:1].upper()}{key[1:80]}: {value}")
        head = [f"title: {title or self.title}"] + ([f"image: {picture}" + (f" | {caption}" if caption else "")] if picture else [])
        return self.block(fence("\n".join(head + rows), "infobox"), self.as_written(written))

    # ---- footnotes ------------------------------------------------------------------------------------------------

    def _footnotes(self, text: str) -> str:
        text = re.sub(r"<ref\b([^<>]*)/>", r"<ref\1></ref>", text, flags=re.I)
        return _paired(text, "ref", self._footnote)

    def _footnote(self, m: re.Match, inside: str) -> str:
        name = (_attributes(m[3] + " ").get("name") or "").strip()
        inside = inside.strip()
        if not name and not inside:
            return ""
        n = self.named.get(name) if name else None
        if n is None:
            self.notes.append("")
            n = len(self.notes)
            if name:
                self.named[name] = n
        if inside and not self.notes[n - 1]:
            self.notes[n - 1] = one_line(self.inline(inside))
        return self.keep(f"[^{n}]", "")

    # ---- HTML -------------------------------------------------------------------------------------------------------

    def _html(self, text: str) -> str:
        if "<" not in text:
            return text
        def pair(tags: str, put: Callable[[str], str]) -> None:
            nonlocal text
            text = _paired(text, tags, lambda m, inside: put(inside))
        pair("includeonly", lambda s: "")
        pair("table", lambda s: self.as_code("<table>", f"<table>{s}</table>"))
        pair("poem", lambda s: s.strip("\n").replace("\n", "<br>"))
        pair("code|tt|kbd|samp", lambda s: self.keep(code_span(self.plain(s) if "\x02" in s or "'''" in s else html.unescape(re.sub(r"<[^<>]*>", "", s))), s))
        pair("sup", lambda s: _raised(s, True))
        pair("sub", lambda s: _raised(s, False))
        pair("s|del|strike", lambda s: f"{_STRIKE}{s.strip()}{_STRIKE}" if s.strip() and "\n\n" not in s else s)
        for level in range(1, 7):
            pair(f"h{level}", lambda s: f"\n{'=' * level}{' '.join(s.split())}{'=' * level}\n")
        for tags, put in (("b|strong", "'''"), ("i|em|cite|var|dfn", "''"), ("blockquote", None), ("li", "\n* "), ("dt", "\n;"), ("dd", "\n:"),
                          ("ul|ol|dl", "\n"), ("p|div|center|figure", "\n\n"), ("hr", "\n----\n"), ("br", _BREAK),
                          ("u|span|small|big|font|ins|abbr|bdi|bdo|mark|ruby|rb|rp|rt|noinclude|onlyinclude|wbr|time|data|q|translate|tvar|languages|templatestyles|nowiki|section", "")):
            def put_tag(m: re.Match, tags=tags, put=put) -> str:
                closing = m[0].startswith("</")
                if put is None:
                    return f"\n{_UNQUOTE if closing else _QUOTE}\n"
                return "\n" if closing and tags in ("li", "dt", "dd") else put
            text = re.sub(rf"</?(?:{tags})\b[^<>]*>", put_tag, text, flags=re.I)
        text = re.sub(rf"{_BREAK}[ \t]*\n(?=\S)", _BREAK, text)
        for m in re.finditer(r"</([a-z][\w-]{1,30})\s*>", text, re.I):
            self.templates.add(f"<{m[1].lower()}>")                  # an extension's; it stays as text
        return text

    # ---- links ---------------------------------------------------------------------------------------------------------

    def _links(self, text: str) -> str:
        ends, waiting = {}, []
        for m in re.finditer(r"\[\[|\]\]", text):
            if m[0] == "[[":
                waiting.append(m.start())
            elif waiting:
                ends[waiting.pop()] = m.start()
        out, at = [], 0
        for start in sorted(ends):
            if start < at:
                continue                                          # inside a picture's caption
            end = ends[start]
            inner = text[start + 2:end]
            number = self.site.namespace(inner.partition("|")[0].strip())[0]
            if number not in (6, -2) and ("[[" in inner or "\n" in inner.partition("|")[0]):
                continue                                          # the links inside it are looked at by themselves
            after = end + 2
            trail = m[0] if (m := re.compile(r"[^\W\d_]+").match(text, after)) and number not in (6, 14) else ""
            put = self._link(inner, trail, text[start:after])
            if put is None:
                continue
            out += [text[at:start], put]
            at = after + len(trail)
        return "".join([*out, text[at:]])

    def _link(self, inner: str, trail: str, written: str) -> str | None:
        target, bar, label = inner.partition("|")
        target = " ".join(html.unescape(self.restored(target)).replace("_", " ").split())
        colon, target = target.startswith(":"), target.lstrip(": ")
        words = self.plain(label if label.strip() else target) + trail
        if not target:
            return None
        number, _, rest = self.site.namespace(target)
        if number == 6 and not colon:
            return self.keep(self._picture(rest, label), written)
        if number == 14:
            name = self.site.new_title(target)
            if name is None:
                return escape(words)
            if colon:
                return self.keep(f"[[:{name}{f'|{words}' if words != name else ''}]]", written)
            if (name := name.removeprefix("Category:")) not in self.categories:
                self.categories.append(name)
            return ""
        page, _, section = target.partition("#")
        if number in LEFT_OUT or number % 2 or number < 0:
            return self.keep(escape(words), written)                # a page that isn't imported
        if page.strip() and self.site.usual(page) not in self.site.titles and (url := self._elsewhere(page, colon)) is not None:
            return self.keep(f"[{escape(words)}]({url})" if url else "" if not colon and not bar else escape(words), written)
        if page.startswith("/"):
            new = fit_title(f"{self.title}{page.rstrip('/')}")
        else:
            new = self.site.new_title(page) if page.strip() else self.title
        if new is None or len(section) > 200:
            return self.keep(escape(words), written)
        section = re.sub(r"[\[\]|]", "", section).strip()
        whole = new + (f"#{section}" if section else "")
        return self.keep(f"[[{whole}]]" if words in ("", new) and not section else f"[[{whole}|{words.replace('|', '-')}]]", written)

    def _elsewhere(self, page: str, colon: bool) -> str | None:
        """The address of a link like [[w:Bread]] or [[fr:Pain]]. "" if it leads to the same page in another language,
        or None if it's no link to another wiki."""
        prefix, sep, rest = page.partition(":")
        prefix = prefix.strip().lower()
        if not sep or not rest.strip():
            return None
        path = quote(rest.strip().replace(" ", "_"), safe="/:,!~*-._@")
        if prefix in _WIKIS:
            return f"https://{_WIKIS[prefix]}/wiki/{path}"
        if prefix in _LANGUAGES:
            family = self.site.host.partition(".")[2]
            return f"https://{prefix}.{family}/wiki/{path}" if colon and family in _FAMILIES else ""
        return None

    def _picture(self, name: str, options: str) -> str:
        shown, caption = [], ""
        for option in _split(options) if options else []:
            word = option.strip().lower()
            word = PLACES.get(word, word)
            if word in ("thumb", "left", "right", "center") or re.fullmatch(r"\d{1,4}(x\d{1,4})?px", word):
                shown.append(word)
            elif not re.fullmatch(r"(none|frameless|rahmenlos|hochkant|border|baseline|middle|top|bottom|sub|super|text-top|text-bottom|x\d+px|upright.*"
                                  r"|(alt|link|page|lang|class|start|end)\s*=.*)", word, re.S):
                caption = self.plain(self._html(self._footnotes_out(option)))
        return "[[" + "|".join([f"File:{self._picture_name(name)}", *dict.fromkeys(shown), *([caption] if caption else [])]) + "]]"

    def _footnotes_out(self, text: str) -> str:
        """A caption can't have any."""
        return re.sub("\x02(\\d+)\x03", lambda m: "" if self.pieces[int(m[1])].startswith("[^") else m[0], text)

    def _urls(self, text: str) -> str:
        def labelled(m: re.Match) -> str:
            url = "https:" + m[1] if m[1].startswith("//") else m[1]
            url = url.replace("(", "%28").replace(")", "%29").replace("*", "%2A")
            if not m[2] or not m[2].strip():
                return self.keep(f"<{url}>", m[0])
            return self.keep(f"[{self.finish(m[2].strip())}]({url})", m[0])

        def bare(m: re.Match) -> str:
            url = m[0].rstrip(".,;:!?'")
            while url.endswith(")") and url.count(")") > url.count("("):
                url = url[:-1].rstrip(".,;:!?'")
            return self.keep(f"<{url}>" if re.search(r"[*_~$\\]", url) else url, url) + m[0][len(url):]
        text = _LABELLED_RE.sub(labelled, text)
        return re.sub("https?://[^\\s\\[\\]<>\"|\x00-\x1f]+", bare, text)

    # ---- lines ------------------------------------------------------------------------------------------------------------

    def _blocks(self, lines: list[str], depth: int = 0) -> list[str]:
        out: list[str] = []
        said: list[str] = []

        def flush() -> None:
            if not said:
                return
            text = "\n".join(said).strip()
            said.clear()
            if text in self.formulas:
                out.append(f"$$\n{self.formulas[text]}\n$$")
            elif text and (done := self.finish(text, "\\\n").strip()):
                out.append(_joined(re.sub(r"(\\\n)+\s*$|\\$", "", done)))
        i = 0
        while i < len(lines):
            line = lines[i]
            bare = line.strip()
            i += 1
            if not bare or bare == _UNQUOTE:
                flush()
            elif bare == _QUOTE:
                flush()
                inside, level = [], 1
                while i < len(lines) and level:
                    level += {_QUOTE: 1, _UNQUOTE: -1}.get(lines[i].strip(), 0)
                    if level:
                        inside.append(lines[i])
                    i += 1
                if depth < 10:
                    quoted = "\n\n".join(self._blocks(inside, depth + 1))
                    out += ["\n".join(f"> {q}".rstrip() for q in quoted.split("\n"))] if quoted else []
                else:
                    said += inside
            elif bare in self.blocks:
                flush()
                out.append(self.restored(bare))
            elif re.match(r"[\s:*#]*\{\|", line):
                flush()
                rows, level = [line], 1
                while i < len(lines) and level:
                    start = lines[i].lstrip()
                    level += start.startswith("{|") - (start.startswith("|}"))
                    rows.append(lines[i])
                    i += 1
                out += self._table(rows)
                if rows[-1].lstrip().startswith("|}") and (rest := rows[-1].lstrip()[2:].strip()):
                    said.append(rest)
            elif m := re.fullmatch(r"(={1,6})([^\n]+?)\1\s*", line):
                flush()
                if words := one_line(self.finish(m[2].strip())):
                    out.append(f"{'#' * len(m[1])} {words}")
            elif m := re.match(r"-{4,}", line):
                flush()
                out.append("---")
                if rest := line[m.end():].strip():
                    said.append(rest)
            elif line[0] in "*#:;":
                flush()
                group = [line]
                while i < len(lines) and lines[i][:1] in ("*", "#", ":", ";") and not re.match(r"[:*#]*\s*\{\|", lines[i]):
                    group.append(lines[i])
                    i += 1
                out += self._lists(group)
            elif line[0] == " " and not said:
                group = [line]
                while i < len(lines) and lines[i][:1] == " " and lines[i].strip() and lines[i].strip() not in self.blocks:
                    group.append(lines[i])
                    i += 1
                if len(group) > 1:
                    code = self.as_written("\n".join(g[1:] for g in group)).replace(_BREAK, "\n")
                    code = re.sub(r"</?nowiki\s*/?>", "", code)
                    out.append(fence(html.unescape(re.sub(r"'{2,}|[\x00-\x09\x0b-\x1f]", "", code))))
                else:
                    said.append(bare)
            else:
                said.append(bare)
        flush()
        return out

    def _lists(self, lines: list[str]) -> list[str]:
        out: list[str] = []
        items: list[str] = []
        levels: list[tuple[str, int, int]] = []                   # kind, number, width of the mark and its space

        def flush() -> None:
            if items:
                out.append("\n".join(items))
            items.clear()
            levels.clear()
        for line in lines:
            prefix = re.match(r"[*#:;]+", line)[0]
            text = line[len(prefix):].strip()
            kinds = [c for c in prefix if c in "*#"]
            if not kinds:                                            # only set in from the side, or a term
                flush()
                term = text
                if prefix[-1] == ";":
                    term, _, text = text.partition(":") if ":" in re.sub(r"\x02\d+\x03", "", text) else (text, "", "")
                    if words := one_line(self.finish(term.strip())):
                        out.append(f"**{words.strip('*')}**")
                out += self._blocks([text.strip()]) if text.strip() and text.strip()[0] not in "*#:;" else [self.finish(text)] if text.strip() else []
                continue
            kinds = kinds[:len(levels) + 1] if len(kinds) > len(levels) + 1 else kinds
            same = 0
            while same < min(len(kinds), len(levels)) and levels[same][0] == kinds[same]:
                same += 1
            if prefix[-1] == ":" and items and same:                   # more of the item before
                indent = " " * sum(width for _, _, width in levels[:same])
                items[-1] += f"\\\n{indent}{self.finish(text, f'{chr(92)}{chr(10)}{indent}')}"
                continue
            if not text:
                continue
            if same == len(kinds):                                     # another item of a list that's open
                kind, number, _ = levels[same - 1]
                del levels[same - 1:]
                levels.append((kind, number + 1, len(str(number + 1)) + 2 if kind == "#" else 2))
            else:
                del levels[same:]
                levels += [(kind, 1, 3 if kind == "#" else 2) for kind in kinds[same:same + 1]]
            indent = " " * sum(width for _, _, width in levels[:-1])
            kind, number, width = levels[-1]
            inner = indent + " " * width
            items.append(f"{indent}{'-' if kind == '*' else f'{number}.'} {self.finish(text, f'{chr(92)}{chr(10)}{inner}')}")
        flush()
        return out

    def _table(self, lines: list[str]) -> list[str]:
        if any(re.match(r"\s*\{\|", line) for line in lines[1:]):
            return [self.restored(self.as_code("a table inside a table", "\n".join(lines)).strip())]
        rows: list[list[list]] = [[]]                                  # cells: [text, is a heading, columns, rows]
        caption, cell = "", None
        for line in lines[1:]:
            start = line.strip()
            if start.startswith("|}"):
                break
            if start.startswith("|-"):
                rows.append([])
                cell = None
            elif start.startswith("|+"):
                caption = self._cell(start[2:])[0]
                cell = None
            elif start[:1] in ("|", "!"):
                heading = start[0] == "!"
                for part in re.split(r"\|\||!!" if heading else r"\|\|", start[1:]):
                    cell = [*self._cell(part), heading]
                    rows[-1].append(cell)
            elif cell is not None:
                cell[0] += "\n" + line
        grid: list[list[tuple[str, bool]]] = []
        below: dict[int, int] = {}                                     # columns taken by cells from rows above, and for how long
        for row in [r for r in rows if r][:MAX_ROWS]:
            made: list[tuple[str, bool]] = []

            def taken() -> None:
                while below.get(len(made), 0) and len(made) < MAX_COLUMNS:
                    below[len(made)] -= 1
                    made.append(("", False))
            for text, columns, down, heading in row:
                taken()
                for n in range(columns):
                    if len(made) < MAX_COLUMNS:
                        if down > 1:
                            below[len(made)] = down - 1
                        made.append((self._cell_text(text) if n == 0 else "", heading))
            taken()
            grid.append(made)
        if not grid:
            return [self.finish(f"'''{caption.strip()}'''")] if caption.strip() else []
        columns = max(len(row) for row in grid)
        has_head = all(heading or not text for text, heading in grid[0]) and any(text for text, _ in grid[0])
        head = [text for text, _ in grid.pop(0)] if has_head else []

        def put(cells: list[str]) -> str:
            return "| " + " | ".join(cells + [""] * (columns - len(cells))) + " |"
        out = [put(head), "|" + "---|" * columns]
        out += [put([f"**{text.strip('*')}**" if heading and text else text for text, heading in row]) for row in grid]
        title = [f"**{one_line(self.finish(caption)).strip('*')}**"] if caption.strip() else []
        return [*title, "\n".join(out)]

    def _cell(self, text: str) -> tuple[str, int, int]:
        """(text, columns, rows) of a cell like 'colspan="2" | Bread'."""
        before, bar, after = text.partition("|")
        if not bar or "\x02" in before or (before.strip() and "=" not in before):
            return text, 1, 1
        options = _attributes(before)

        def count(key: str) -> int:
            return max(1, min(int(options[key]), MAX_COLUMNS)) if options.get(key, "").isdecimal() else 1
        return after, count("colspan"), count("rowspan")

    def _cell_text(self, text: str) -> str:
        lines = [line.strip() for line in text.split("\n") if line.strip() and line.strip() not in (_QUOTE, _UNQUOTE)]
        listed = any(line[0] in "*#" for line in lines)
        text = (" • " if listed else " ").join(re.sub(r"^[*#:;]+\s*", "", line) for line in lines)
        return one_line(self.finish(text)).replace("|", r"\|")


# Namespaces that aren't imported, besides every kind of talk page.
LEFT_OUT = {-2, -1, 2, 6, 8, 10, 500, 502, 828, 2300, 2302, 2600}
_FAMILIES = {"wikipedia.org", "wiktionary.org", "wikibooks.org", "wikivoyage.org", "wikiquote.org", "wikisource.org", "wikinews.org", "wikiversity.org"}
_WIKIS = {"w": "en.wikipedia.org", "wikipedia": "en.wikipedia.org", "wikt": "en.wiktionary.org", "wiktionary": "en.wiktionary.org",
          "commons": "commons.wikimedia.org", "mw": "www.mediawiki.org", "mediawikiwiki": "www.mediawiki.org",
          "wikidata": "www.wikidata.org", "meta": "meta.wikimedia.org", "metawikipedia": "meta.wikimedia.org"}
_LANGUAGES = set("ar bg ca cs da de el en eo es et eu fa fi fr gl he hi hr hu id it ja ka ko la lt lv ms nl nn no pl pt ro ru "
                 "simple sk sl sr sv th tr uk vi zh".split())
_RAW_RE = re.compile(r"<!--.*?(?:-->|\Z)|<(nowiki|pre|syntaxhighlight|source|math|gallery|score|timeline|templatedata|graph|mapframe)\b"
                     r"([^<>]*?)(?:/>|>(.*?)(?:</\1\s*>|\Z))", re.I | re.S)
_BLANK_RE = re.compile(r"\{\{\{([^{}|]*)(?:\|([^{}]*))?\}\}\}")
_TEMPLATE_RE = re.compile(r"\{\{((?:[^{}]|\{(?!\{)|\}(?!\}))*)\}\}")
_ALONE_RE = re.compile(r"\s*(\{\{.*\}\}|\[\[(File|Category):.*\]\]|[$`>|#].*)?\s*", re.I)


def _joined(text: str) -> str:
    """A paragraph's lines as one, because MediaWiki doesn't show where they end. Those that have to be alone stay so."""
    if "```" in text or "$$" in text:
        return text
    lines = text.split("\n")
    out = lines[:1]
    for line in lines[1:]:
        if out[-1].endswith("\\") or _ALONE_RE.fullmatch(out[-1]) or _ALONE_RE.fullmatch(line):
            out.append(line)
        else:
            out[-1] = f"{out[-1].rstrip()} {line.lstrip()}"
    return "\n".join(out)


_LABELLED_RE = re.compile("\\[((?:https?:)?//[^\\s\\[\\]<>\"\x00-\x1f]+|mailto:[^\\s\\[\\]<>\"\x00-\x1f]+)(?:[ \t]+([^\\]\n]*))?\\]", re.I)
