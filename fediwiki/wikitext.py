"""Wiki text: titles, [[links]], and turning Markdown into safe HTML.

Short links are always resolved from the page's home subwiki, so a copy of a page on another
server links to the same places as the original.
"""

from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Iterable, Iterator
from urllib.parse import quote

import nh3
from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_inline import StateInline
from mdit_py_plugins.footnote import footnote_plugin

from . import blocks, transclude, urls
from .config import settings
from .lang import tr

HOME = "Home"                       # every subwiki's front page
MAX_TITLE = 200
WIKI_NAME_RE = re.compile(r"[a-z0-9_.\-]{1,64}")
DOMAIN_RE = re.compile(r"[a-z0-9.\-]+(?::\d{1,5})?")


class TitleError(ValueError):
    pass


# ---- text ------------------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    """Text as an editor here saves it: \\n line endings, and one at the end."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").rstrip()
    return text + "\n" if text else ""


def digest(text: str) -> str:
    return "sha-256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def clean_line(text: str | None, limit: int) -> str:
    """One line of plain text."""
    text = "".join(" " if unicodedata.category(c)[0] == "C" else c for c in str(text or ""))
    return " ".join(text.split())[:limit]


def plain_text(markup: str | None, limit: int = 1000) -> str:
    """The words in some HTML from another server."""
    text = re.sub(r"<(?:br|/p|/div|/li)\b[^>]*>", " ", str(markup or ""), flags=re.I)
    return clean_line(html.unescape(nh3.clean(text, tags=set())), limit)


def block_text(markup: str | None) -> str:
    """The words in some HTML, with its line breaks."""
    text = re.sub(r"\s+", " ", str(markup or ""))
    text = re.sub(r"<br\b[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"</(?:p|div|li|blockquote|h\d)>", "\n\n", text, flags=re.I)
    text = html.unescape(nh3.clean(text, tags=set()))
    text = "".join(c for c in text if c == "\n" or unicodedata.category(c) not in ("Cc", "Cs"))
    lines = "\n".join(line.strip() for line in text.split("\n"))
    return normalize_text(re.sub(r"\n{3,}", "\n\n", lines).strip())


def clean_lines(text: str | None, limit: int | None = None) -> str:
    """Plain text of several lines, without anything invisible in it."""
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(c for c in text if c == "\n" or unicodedata.category(c) not in ("Cc", "Cs"))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", text)).strip()[:limit].rstrip()


_ADDRESS_RE = re.compile(r"https?://[^\s<>\"]+")


def lines_html(text: str) -> str:
    """Plain text as HTML: its paragraphs and line breaks, with web addresses as links."""
    def linked(line: str) -> str:
        out, at = "", 0
        for m in _ADDRESS_RE.finditer(line):
            url = m[0].rstrip(".,;:!?'*")
            while url.endswith(")") and url.count(")") > url.count("("):
                url = url[:-1].rstrip(".,;:!?'*")
            shown = html.escape(url)
            out += html.escape(line[at:m.start()]) + f'<a href="{shown}" rel="nofollow noopener">{shown}</a>'
            at = m.start() + len(url)
        return out + html.escape(line[at:])
    return "".join(f"<p>{'<br>'.join(linked(line) for line in part.split(chr(10)))}</p>"
                   for part in re.split(r"\n{2,}", text) if part.strip())


# ---- titles ----------------------------------------------------------------------------------


def clean_title(title: str | None) -> str:
    """A title in its usual form. Raises TitleError if it can't be one."""
    raw = unicodedata.normalize("NFC", str(title or ""))
    if any(unicodedata.category(c) in ("Cc", "Cs", "Co", "Cn") for c in raw if c not in "\t\r\n"):
        raise TitleError(tr("A title can't contain control characters."))
    title = " ".join(raw.replace("_", " ").split())
    if not title:
        raise TitleError(tr("A page needs a title."))
    if len(title) > MAX_TITLE:
        raise TitleError(tr("A title can be at most {n} characters.", n=MAX_TITLE))
    if bad := re.search(r"[\[\]|#<>{}\\]", title):
        raise TitleError(tr("A title can't contain “{sign}”.", sign=bad.group()))
    if title.startswith("!"):
        raise TitleError(tr("A title can't start with “!”, which marks another subwiki."))
    if any(part.strip() in ("", ".", "..") for part in title.split("/")):
        raise TitleError(tr("A title can't start or end with “/”, or have an empty part between two."))
    if is_picture(title):                   # the page about a picture
        name = picture_of(title)
        if not name or name[0] in ":!" or "/" in name:
            raise TitleError(tr("That can't be the name of a picture."))
        title = f"File:{name}"
    if is_category(title):                  # the page about a category
        name = category_of(title)
        if not name or name.startswith("!") or re.match(r"(category|file):", name, re.I):
            raise TitleError(tr("That can't be the name of a category."))
        title = f"Category:{name}"
    if is_template(title):
        name = template_of(title)
        if not name or name[0] in ":!" or re.match(r"(category|file|template):", name, re.I):
            raise TitleError(tr("That can't be the name of a template."))
        title = f"Template:{name}"
    return title


def is_picture(title: str) -> bool:
    """Whether this is the title of a page about a picture."""
    return title[:5].casefold() == "file:"


def picture_of(title: str) -> str:
    """The picture's name, as files are named: without spaces."""
    return title[5:].strip().replace(" ", "_")


def is_template(title: str) -> bool:
    """Whether this is the title of a template: see transclude.py."""
    return title[:9].casefold() == "template:"


def template_of(title: str) -> str:
    return title[9:].strip()


def is_category(title: str) -> bool:
    """Whether this is the title of a page about a category."""
    return title[:9].casefold() == "category:"


def category_of(title: str) -> str:
    return title[9:].strip()


def title_key(title: str) -> str:
    """Titles that differ only in capitals or underscores are the same page."""
    key = " ".join(unicodedata.normalize("NFC", title).replace("_", " ").split()).casefold()
    if is_picture(key):                     # as in the links of pages that show it
        return f"file:{picture_of(key)}"
    if is_template(key):
        return f"template:{template_of(key)}"
    return f"category:{category_of(key)}" if is_category(key) else key


def file_key(name: str) -> str:
    return name.strip().replace(" ", "_").lower()


# ---- links -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """Where a [[link]] points. `title` None means the subwiki itself."""
    name: str
    domain: str
    title: str | None
    section: str = ""

    @property
    def wiki(self) -> str:
        return f"{self.name}@{self.domain}"

    @property
    def key(self) -> str:
        return title_key(self.title or HOME)

    @property
    def local(self) -> bool:
        return self.domain == settings.domain

    @property
    def handle(self) -> str:
        return self.name if self.local else self.wiki

    def path(self) -> str:
        path = urls.page_path(self.handle, self.title) if self.title else urls.wiki_path(self.handle)
        return path + (f"#{slug(self.section)}" if self.section else "")


def parse_wiki_address(text: str, domain: str | None = None) -> tuple[str, str] | None:
    """(name, domain) from "!name@server" or "!name" (on `domain`, or this server)."""
    name, _, server = text.strip().removeprefix("!").partition("@")
    name, server = name.strip().lower(), (server.strip() or domain or settings.domain).lower()
    if WIKI_NAME_RE.fullmatch(name) and DOMAIN_RE.fullmatch(server):
        return name, server
    return None


def parse_target(text: str, name: str, domain: str) -> Target | None:
    """What [[text]] points at, in a page of the subwiki `name`@`domain`. None if it isn't a link."""
    text = text.strip()
    if text.startswith("!"):
        address, _, rest = text.partition("/")
        address, _, section = address.partition("#")
        parsed = parse_wiki_address(address, domain)
        if parsed is None:
            return None
        name, domain = parsed
        if not rest:
            return Target(name, domain, None, section.strip())
        text = rest
    title, _, section = text.partition("#")
    if not title.strip():
        return None
    try:
        return Target(name, domain, clean_title(title), section.strip())
    except TitleError:
        return None


def slug(text: str) -> str:
    """A section's id, for links to it: "Mastodon (2016)" is #mastodon_2016."""
    return re.sub(r"[\W_]+", "_", text.casefold()).strip("_") or "section"


# ---- rendering -------------------------------------------------------------------------------


@dataclass
class Rendered:
    lead: str = ""                  # what comes before the first section
    body: str = ""                  # the sections
    toc: list[tuple[int, str, str]] = field(default_factory=list)   # level, id, text
    links: list[Target] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)          # names of the pictures it shows
    mentions: list = field(default_factory=list)            # the people it names, as `people` gave them
    templates: list[str] = field(default_factory=list)      # titles of those it uses, also inside others and missing ones
    redirect: Target | None = None

    @property
    def html(self) -> str:
        return self.lead + self.body

    @property
    def contents(self) -> list[tuple[int, str, str]]:
        """The table of contents: none for a page with only a section or two."""
        shown = [entry for entry in self.toc if entry[0] <= 3]
        return shown if len(shown) >= 3 else []


def add_category(env: dict, name: str) -> None:
    name = clean_line(name.replace("_", " "), MAX_TITLE)
    if name and title_key(name) not in {title_key(c) for c in env["categories"]}:
        env["categories"].append(name)


_CATEGORY_RE = re.compile(r"category:[ \t]*([^\[\]|#<>{}]+)", re.I)


def _category_line(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """A line with only "Category: History" puts the page in that category. In lists and quotes it's just text."""
    if not state.env.get("category_lines", True) or state.is_code_block(start):
        return False
    line = state.src[state.bMarks[start] + state.tShift[start]:state.eMarks[start]].strip()
    m = _CATEGORY_RE.fullmatch(line)
    if not m or not m[1].strip():
        return False
    if silent:                                  # it ends the paragraph or list before it
        return True
    if state.level:
        return False
    add_category(state.env, m[1])
    state.line = start + 1
    return True


def _wikilink(state: StateInline, silent: bool) -> bool:
    m = _WIKILINK_RE.match(state.src, state.pos, state.posMax)
    if not m:
        return False
    env = state.env
    inner, _, label = m.group(1).partition("|")
    inner, label = inner.strip(), label.strip()
    kind, _, rest = inner.partition(":")
    if m1 := re.fullmatch(r"(:?)\s*category:\s*([^#]+)", inner, re.I):
        # A link to it. Without the colon it also puts the page in it, as in MediaWiki, but there it wouldn't show.
        name = clean_line(m1[2].replace("_", " "), MAX_TITLE)
        if not name:
            return False
        if not silent:
            if not m1[1]:
                add_category(env, name)
            token = state.push("categorylink", "", 0)
            token.meta = {"name": name, "label": label or f"Category:{name}"}
            if label:
                _with_label(state, token, label)
    elif kind.casefold() == "file" and rest.strip():
        if not silent:
            token = state.push("wikifile", "", 0)
            caption, width, place = blocks.picture_options(label)
            token.meta = {"name": rest.strip(), "label": caption, "alt": caption, "width": width, "place": place}
    else:
        if m1 := re.fullmatch(r":\s*(file:.+)", inner, re.I):              # a link to its page, as in MediaWiki
            inner = m1[1]
        target = parse_target(inner, env["name"], env["domain"])
        if target is None:
            return False
        if not silent:
            token = state.push("wikilink", "", 0)
            token.meta = {"target": target, "label": label or (target.title if inner.startswith("!") else inner.removeprefix("#")) or inner}
            if label:
                _with_label(state, token, label)
            env["links"].append(target)
    state.pos = m.end()
    return True


_MENTION_RE = re.compile(r"@([a-z0-9_]+(?:[.-][a-z0-9_]+)*)(?:@([a-z0-9-]+(?:\.[a-z0-9-]+)*(?::\d+)?))?", re.I)


def _mention(state: StateInline, silent: bool) -> bool:
    """@ann or @ann@example.org, in a comment. Only someone we know becomes a link, so that other uses of @ stay as they are."""
    people = state.env.get("people")
    if people is None or state.linkLevel > 0 or state.src[state.pos] != "@" \
            or (state.pos and re.match(r"[\w@/.]", state.src[state.pos - 1]) and state.src[state.pos - 1] != "_"):
        return False
    m = _MENTION_RE.match(state.src, state.pos, state.posMax)
    if not m:
        return False
    name, domain, end = m[1], m[2] or "", m.end()
    person = people(name, domain)
    if person is None and not domain and name.endswith("_"):         # the end of _emphasis_
        name = name.rstrip("_")
        person, end = people(name, "") if name else None, m.start() + 1 + len(name)
    if person is None:
        return False
    if not silent:
        token = state.push("mention", "", 0)
        token.meta = {"person": person, "label": state.src[state.pos:end]}
        if person not in state.env["mentions"]:
            state.env["mentions"].append(person)
    state.pos = end
    return True


def _render_mention(renderer, tokens, idx, options, env) -> str:
    person, label = tokens[idx].meta["person"], tokens[idx].meta["label"]
    href = (person.url or person.ap_id) if env["absolute"] else f"/u/{person.handle}"
    return f'<a class="mention" href="{html.escape(href)}" title="@{html.escape(person.username)}@{html.escape(person.domain)}">{html.escape(label)}</a>'


def _with_label(state: StateInline, token, label: str) -> None:
    """A link's own text can be struck through or emphasised. Addresses in it aren't links, and templates there are just
    what's written: they're only filled in the page's own text."""
    env = {key: value for key, value in state.env.items() if key not in ("filler", "people")}
    env.update(links=[], categories=[])
    parsed: list = []
    state.md.inline.parse(label, state.md, env, parsed)
    token.children = [t for t in parsed if t.type not in ("link_open", "link_close")]
    token.meta["label"] = "".join(t.content for t in token.children if t.type in ("text", "code_inline", "maths")) or label


def _label_html(renderer, token, options, env) -> str:
    return renderer.renderInline(token.children, options, env) if token.children else html.escape(token.meta["label"])


_SCHEME_RE = re.compile(r"(?:^|[^a-z0-9.+-])([a-z][a-z0-9.+-]*)$", re.I)


def _linkify(state: StateInline, silent: bool) -> bool:
    """A web address in the text is a link: markdown-it's rule, but as on GitHub a "~" at its end isn't part of it, so
    ~~https://example.org~~ is struck through."""
    if state.linkLevel > 0 or not state.src.startswith("://", state.pos, state.posMax) or not (m := _SCHEME_RE.search(state.pending)):
        return False
    scheme = m[1]
    if not (found := state.md.linkify.match_at_start(state.src[state.pos - len(scheme):])):
        return False
    url = found.url.rstrip("*~")
    full = state.md.normalizeLink(url)
    if len(url) <= len(scheme) + 3 or not state.md.validateLink(full):
        return False
    if not silent:
        state.pending = state.pending[:-len(scheme)]
        token = state.push("link_open", "a", 1)
        token.attrs, token.markup, token.info = {"href": full}, "linkify", "auto"
        state.push("text", "", 0).content = state.md.normalizeLinkText(url)
        token = state.push("link_close", "a", -1)
        token.markup, token.info = "linkify", "auto"
    state.pos += len(url) - len(scheme)
    return True


_WIKILINK_RE = re.compile(r"\[\[([^\[\]\n]{1,500})\]\]")
_REDIRECT_RE = re.compile(r"\s*#redirect\s*\[\[([^\[\]\n|]{1,500})(?:\|[^\[\]\n]*)?\]\]", re.I)


def _render_wikilink(renderer, tokens, idx, options, env) -> str:
    target, label = tokens[idx].meta["target"], tokens[idx].meta["label"]
    if env.get("self") == target.key and not target.section and target.wiki == f"{env['name']}@{env['domain']}":
        return f'<strong class="here">{_label_html(renderer, tokens[idx], options, env)}</strong>'   # the page itself, in a navbox for example
    href, missing = env["href"](target), target in env["missing"]
    cls = "wikilink" + (" new" if missing else "")
    title = target.title or target.name
    if target.wiki != f"{env['name']}@{env['domain']}":
        title += f" · !{target.wiki}"
        if target.domain != env["domain"]:
            cls += " elsewhere"
    if missing:
        title = tr("{title} (not written yet)", title=title)
    return f'<a class="{cls}" href="{html.escape(href)}" title="{html.escape(title)}">{_label_html(renderer, tokens[idx], options, env)}</a>'


def _render_categorylink(renderer, tokens, idx, options, env) -> str:
    meta = tokens[idx].meta
    return f'<a class="wikilink" href="{html.escape(env["category"](meta["name"]))}">{_label_html(renderer, tokens[idx], options, env)}</a>'


def _render_templatelink(renderer, tokens, idx, options, env) -> str:
    """One that can't be shown."""
    meta = tokens[idx].meta
    href = env["href"](Target(env["name"], env["domain"], meta["title"]))
    return (f'<a class="wikilink {"new" if meta["missing"] else "template-problem"}" href="{html.escape(href)}" '
            f'title="{html.escape(meta["problem"])}">{{{{{html.escape(template_of(meta["title"]))}}}}}</a>')


def _render_file(renderer, tokens, idx, options, env) -> str:
    """It links to the picture's page. With the script, a click shows it large first: see site.js."""
    meta = tokens[idx].meta
    env["shown_files"].append(meta["name"].replace(" ", "_"))
    src = html.escape(env["files"] + quote(meta["name"].replace(" ", "_")))
    label, width = html.escape(meta["label"]), meta["width"]
    caption = f'<span class="caption">{label}</span>' if label else ""
    size = f' width="{width}"' if width else ""
    # Screens with small dots need twice as many. The server sends the nearest size it makes.
    return (f'<span class="figure{" " + meta["place"] if meta["place"] else ""}"><a href="{html.escape(env["picture"](meta["name"]))}">'
            f'<img src="{src}?width={width * 2 or 1600}" alt="{html.escape(meta["alt"] or meta["name"])}"{size} '
            f'loading="lazy"></a>{caption}</span>')


def _render_image(renderer, tokens, idx, options, env) -> str:
    """A picture from another site is shown from there. The pages' Referrer-Policy keeps it from learning which page shows
    it, but not that someone looked. One without a web address can't be fetched, so it stays a link."""
    token = tokens[idx]
    src = str(token.attrs.get("src", ""))
    alt = html.escape(token.content or src)
    if src.startswith(("http://", "https://")):
        return f'<img class="external" src="{html.escape(src)}" alt="{alt}" loading="lazy">'
    return f'<a class="external" rel="nofollow noopener" href="{html.escape(src)}">{alt}</a>'


def _render_link_open(renderer, tokens, idx, options, env) -> str:
    token = tokens[idx]
    if str(token.attrs.get("href", "")).startswith(("http://", "https://", "//")):
        token.attrSet("class", "external")
        token.attrSet("rel", "nofollow noopener")
    return renderer.renderToken(tokens, idx, options, env)


def _render_heading_open(renderer, tokens, idx, options, env) -> str:
    link = ""
    if anchor := tokens[idx].meta.get("link"):
        link = f'<a class="section-link" href="#{quote(anchor)}" title="{html.escape(tr("Link to this section"))}">#</a> '
    return renderer.renderToken(tokens, idx, options, env) + link


def _render_heading_close(renderer, tokens, idx, options, env) -> str:
    link = ""
    if anchor := tokens[idx].meta.get("edit"):
        link = (f' <a class="edit-section" href="{html.escape(env["edit"])}?section={quote(anchor)}" '
                f'title="{html.escape(tr("Edit this section"))}">{html.escape(tr("Edit"))}</a>')
    return f"{link}</{tokens[idx].tag}>\n"


def _render_softbreak(renderer, tokens, idx, options, env) -> str:
    """A new line in the text is one on the page, which CommonMark leaves to each program. Not beside a picture, which is a
    block of its own, or where there'd be nothing on the line, as with a template that says nothing."""
    def beside(step: int) -> str:
        i = idx + step
        while 0 <= i < len(tokens) and (tokens[i].type in ("template_open", "template_close")
                                        or (tokens[i].type == "text" and not tokens[i].content.strip())):
            i += step
        return tokens[i].type if 0 <= i < len(tokens) else ""
    before, after = beside(-1), beside(1)
    return "\n" if before in ("", "wikifile") or after in ("", "wikifile", "softbreak", "hardbreak") else "<br>\n"


def _parser() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False, "linkify": True}).enable(["table", "strikethrough", "linkify"])
    md.use(footnote_plugin)
    md.linkify.set({"fuzzy_link": False, "fuzzy_email": False, "fuzzy_ip": False})
    md.inline.ruler.at("linkify", _linkify)
    md.inline.ruler.before("link", "wikilink", _wikilink)
    md.inline.ruler.before("link", "mention", _mention)
    md.block.ruler.before("heading", "category", _category_line, {"alt": ["paragraph", "reference", "blockquote", "list"]})
    blocks.add_to(md)
    transclude.add_to(md)
    md.add_render_rule("template_link", _render_templatelink)
    md.add_render_rule("wikilink", _render_wikilink)
    md.add_render_rule("categorylink", _render_categorylink)
    md.add_render_rule("wikifile", _render_file)
    md.add_render_rule("mention", _render_mention)
    md.add_render_rule("image", _render_image)
    md.add_render_rule("softbreak", _render_softbreak)
    md.add_render_rule("link_open", _render_link_open)
    md.add_render_rule("heading_open", _render_heading_open)
    md.add_render_rule("heading_close", _render_heading_close)
    return md


_md = _parser()

_TAGS = {"a", "p", "br", "hr", "strong", "em", "s", "code", "pre", "blockquote", "ul", "ol", "li", "h1", "h2",
         "h3", "h4", "h5", "h6", "span", "details", "summary", "sup", "sub", "table", "thead", "tbody", "tr", "th", "td", "img", "section"} | blocks.MATHS_TAGS
_ATTRS = {"*": {"id", "class"}, "a": {"href", "title", "rel"}, "img": {"src", "alt", "title", "loading", "width"},
          "ol": {"start"}, "details": {"open"}, "th": {"colspan"}, "td": {"colspan"}, **blocks.MATHS_ATTRS}


def _inline_text(token, written: bool = False) -> str:
    """`written`: with templates as the page writes them, not what they say."""
    parts, skip = [], 0
    for t in token.children or []:
        if written and t.type in ("template_open", "template_close"):
            if t.type == "template_open" and not skip:
                parts.append(t.content)
            skip += 1 if t.type == "template_open" else -1
        elif skip:
            continue
        elif t.type == "template_link":
            parts.append(t.content if written else f"{{{{{template_of(t.meta['title'])}}}}}")
        elif t.type in ("text", "code_inline", "maths"):
            parts.append(t.content)
        elif t.type in ("wikilink", "categorylink", "mention"):
            parts.append(t.meta["label"])
        elif t.type in ("softbreak", "hardbreak"):
            parts.append(" ")
    return "".join(parts).strip()


def _headings(tokens) -> Iterator[tuple[int, str, str]]:
    """(index of the token, id, text) of each heading. No two ids in a page are the same. A template's headings
    come last, so that the page's own keep their ids whatever it says."""
    used: set[str] = set()
    found: dict[int, tuple[str, str]] = {}
    heads = [i for i, token in enumerate(tokens) if token.type == "heading_open"]
    for i in sorted(heads, key=lambda i: bool(tokens[i].meta.get("template"))):
        anchor = first = slug(_inline_text(tokens[i + 1], written=True))
        n = 1
        while anchor in used:
            n += 1
            anchor = f"{first}_{n}"
        used.add(anchor)
        found[i] = anchor, _inline_text(tokens[i + 1])
    for i in heads:
        yield (i, *found[i])


def render(source: str, name: str, domain: str, *, files: str = "", edit: str = "", section_links: bool = False,
           missing: Callable[[Iterable[Target]], set[Target]] | None = None, absolute: bool = False,
           category_lines: bool = True, title: str = "", template: Callable[[str], str | None] | None = None,
           people: Callable[[str, str], object | None] | None = None) -> Rendered:
    """Render a page of the subwiki `name`@`domain`.

    `missing` picks out the links whose pages don't exist. `absolute` writes full addresses, for
    readers on other servers. `edit` is the address of the page's edit form, for a link at each section.
    `section_links` adds a link to each section, for copying. Without `category_lines`, "Category: History" is
    ordinary text, as it should be in a comment. `title` is the page's own, and `template` gives the text of the
    template with a title, or None. Without it, {{Bread}} is ordinary text.
    `people` gives the User that @name or @name@server means, or None. Without it, those are ordinary text too.
    """
    out = Rendered()

    def href(target: Target) -> str:
        return (urls.base() if absolute else "") + target.path()

    handle = name if domain == settings.domain else f"{name}@{domain}"

    def category(title: str) -> str:
        return (urls.base() if absolute else "") + urls.category_path(handle, title)

    def picture(file: str) -> str:
        return (urls.base() if absolute else "") + urls.picture_path(handle, file.replace(" ", "_"))

    env: dict = {"absolute": absolute, "title": title, "category": category, "picture": picture, "category_lines": category_lines, "name": name, "domain": domain, "files": files, "links": out.links,
                 "categories": out.categories, "href": href, "missing": set(), "edit": edit,
                 "shown_files": out.files, "people": people, "mentions": out.mentions, "self": title_key(title) if title else ""}
    if template is not None:
        env["filler"] = transclude.Filler(template, title, env["self"])
    if m := _REDIRECT_RE.match(source):
        out.redirect = parse_target(m.group(1), name, domain)
        if out.redirect:
            out.links.append(out.redirect)
    tokens = _md.parse(source, env)
    if template is not None:
        out.templates += env["filler"].used.values()
    for i, anchor, text in _headings(tokens):
        tokens[i].attrSet("id", anchor)
        out.toc.append((int(tokens[i].tag[1]), anchor, text))
        if section_links:
            tokens[i].meta["link"] = anchor
        if edit and tokens[i].level == 0:
            tokens[i + 2].meta["edit"] = anchor
    if missing is not None and out.links:
        env["missing"] = missing(set(out.links))
    first = next((i for i, t in enumerate(tokens) if t.type == "heading_open" and t.level == 0), 0)
    out.lead, out.body = (
        nh3.clean(_md.renderer.render(part, _md.options, env), tags=_TAGS, attributes=_ATTRS,
                  attribute_filter=blocks.maths_attribute, url_schemes={"http", "https", "mailto"}, link_rel=None)
        for part in (tokens[:first], tokens[first:]))
    return out


# ---- sections ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Section:
    """Part of a page: a heading and everything up to the next one of its level or above."""
    anchor: str                     # the heading's id
    title: str
    before: str                     # the page's text before it,
    text: str                       # its own, without the empty lines at its end,
    gap: str                        # those empty lines,
    after: str                      # and the text after it

    @property
    def rest(self) -> str:
        return self.before + "\n" + self.after

    def replaced(self, text: str) -> str:
        """The whole page with this section's text changed. With none, the section goes."""
        text = normalize_text(text).rstrip("\n")
        if not text.strip():
            return self.before + self.after
        before, gap = self.before, self.gap
        if before and not before.endswith("\n\n") and not text.startswith("#"):
            before += "\n"                      # or it would run on from the paragraph before
        if self.after and gap.count("\n") < 2 and not self.after.startswith("#"):
            gap = "\n\n"
        return before + text + (gap or "\n") + self.after


def find_section(source: str, anchor: str) -> Section | None:
    """Headings inside quotes and lists don't start sections."""
    env = {"name": "page", "domain": settings.domain, "links": [], "categories": [], "skip_templates": True}
    tokens = _md.parse(source, env)
    heads = sorted((tokens[i].map[0], int(tokens[i].tag[1]), name, text) for i, name, text in _headings(tokens)
                   if tokens[i].level == 0 and tokens[i].map)
    for n, (start, level, name, text) in enumerate(heads):
        if name == anchor:
            lines = re.findall(r"[^\r\n]*(?:\r\n?|\n)|[^\r\n]+", source)       # as the parser counts them
            end = next((line for line, other, *_ in heads[n + 1:] if other <= level), len(lines))
            whole = "".join(lines[start:end])
            own = whole.rstrip()
            return Section(anchor, text, "".join(lines[:start]), own, whole[len(own):], "".join(lines[end:]))
    return None


_DEFINITION_RE = re.compile(r"^ {0,3}\[([^\[\]\n]+)\]:[ \t]*\S.*(?:\n(?! {0,3}\[|[ \t]*$).+)*", re.M)


def with_definitions(text: str, rest: str) -> str:
    """A section's text with the footnotes and link addresses it may use from the rest of its page."""
    own = {m[1].casefold() for m in _DEFINITION_RE.finditer(text)}
    found = [m[0] for m in _DEFINITION_RE.finditer(rest) if m[1].casefold() not in own]
    return "\n\n".join(found + [text])


def footnote_names(text: str) -> list[str]:
    return sorted(set(re.findall(r"\[\^([^\]\s]+)\]", text)))
