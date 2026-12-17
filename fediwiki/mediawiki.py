"""Reading the XML file that MediaWiki's "Export pages" and dumpBackup.php make.

An Export looks like an archive.Download to the code that restores one. The file is read piece by piece, three
times at most: to check it and settle what the pages are called here, for an admin to look inside, and to import it.
"""

from __future__ import annotations

import gzip
import re
import zlib
from collections import Counter, deque
from typing import IO, Iterator
from urllib.parse import parse_qs, quote, unquote, urlsplit
from xml.parsers import expat

from .ap import parse_time
from .config import settings
from .errors import ServiceError
from .lang import tr
from .mwtext import LEFT_OUT, Site, code_span, convert, fence, fit_title, has_own
from .wikitext import HOME, clean_line, digest, is_template, normalize_text, title_key

MAX_TEMPLATE, MAX_TEMPLATES = 50_000, 5000          # characters in one that's looked at, and how many
MAX_PAGE = 100_000_000              # characters in one page with its history, which is read in one go
# Names that every MediaWiki knows, whatever its language.
NAMESPACES = {-2: "Media", -1: "Special", 1: "Talk", 2: "User", 3: "User talk", 4: "Project", 5: "Project talk", 6: "File",
              7: "File talk", 8: "MediaWiki", 9: "MediaWiki talk", 10: "Template", 11: "Template talk", 12: "Help",
              13: "Help talk", 14: "Category", 15: "Category talk"}
LEFT = ("talk pages", "other pages", "pages without their text", "redirects that aren't needed here", "pages whose titles can't be used")
KINDS = {2: "pages about its users", 6: "pages about pictures", 8: "pages of its interface", 10: "templates", 828: "templates"}


def _bad(what: str) -> ServiceError:
    return ServiceError(tr("This isn't a MediaWiki export that can be imported: {what}.", what=what))


class _Reader:
    """Turns the XML into pages: dictionaries, finished ones waiting in `pages`."""
    WANTED = {("siteinfo", "sitename"), ("siteinfo", "base"), ("namespaces", "namespace"), ("page", "title"), ("page", "ns"),
              ("revision", "id"), ("revision", "timestamp"), ("revision", "comment"), ("revision", "text"), ("revision", "model"),
              ("contributor", "username"), ("contributor", "ip")}

    def __init__(self) -> None:
        self.site: dict[str, str] = {}
        self.namespaces: list[tuple[str, str]] = []
        self.pages: deque[dict] = deque()
        self.page: dict | None = None
        self.path: list[str] = []
        self.words: list[str] | None = None
        self.size = 0
        self.key = ""
        self.parser = p = expat.ParserCreate()
        p.buffer_text = True
        p.StartElementHandler, p.EndElementHandler, p.CharacterDataHandler = self._start, self._end, self._text
        p.StartDoctypeDeclHandler = self._doctype

    def _doctype(self, *_) -> None:
        raise _bad(tr("it has a DOCTYPE, which MediaWiki never writes"))       # and with it entities that grow without end

    def _start(self, tag: str, attrs: dict) -> None:
        if not self.path and tag != "mediawiki":
            raise _bad(tr("it doesn't start as one"))
        if not self.path:
            self.site["language"] = attrs.get("xml:lang", "")
        if len(self.path) > 20:
            raise _bad(tr("it's damaged"))
        parent = self.path[-1] if self.path else ""
        self.path.append(tag)
        if tag == "page" and parent == "mediawiki":
            self.page, self.size = {"title": "", "ns": "0", "redirect": False, "revisions": []}, 0
        elif self.page is not None and parent == "page":
            if tag == "redirect":
                self.page["redirect"] = True
            elif tag == "revision":
                self.page["revisions"].append({"minor": False, "text": None, "who": ""})
        elif self.page is not None and parent == "revision":
            revision = self.page["revisions"][-1]
            if tag == "minor":
                revision["minor"] = True
            elif tag == "text" and ("deleted" in attrs or attrs.get("bytes", "0") != "0" and "location" in attrs):
                revision["gone"] = True
        if (parent, tag) in self.WANTED:
            self.words, self.key = [], attrs.get("key", "")

    def _text(self, text: str) -> None:
        if self.words is not None:
            self.size += len(text)
            if self.size > MAX_PAGE:
                raise _bad(tr("one of its pages is too large"))
            self.words.append(text)

    def _end(self, tag: str) -> None:
        self.path.pop()
        parent = self.path[-1] if self.path else ""
        if tag == "page" and parent == "mediawiki":
            self.pages.append(self.page)
            self.page = None
        if self.words is None or (parent, tag) not in self.WANTED:
            return
        text, self.words = "".join(self.words), None
        if parent == "siteinfo":
            self.site[tag] = text.strip()
        elif parent == "namespaces":
            self.namespaces.append((self.key, text.strip()))
        elif self.page is None:
            return
        elif parent == "page":
            self.page[tag] = text.strip()
        elif "revision" in self.path and self.page["revisions"]:           # not the history of a picture
            revision = self.page["revisions"][-1]
            if parent == "contributor":
                revision["who"], revision["ip"] = text.strip(), tag == "ip"
            else:
                revision[tag] = text


class Export:
    """Checked from start to end before anything from it is used. `quick`: only convert the latest text of each page."""

    def __init__(self, data: IO[bytes], license: str, quick: bool = False):
        self.data, self.license, self.quick = data, license, quick
        self.files: list = []
        self.logo = b""
        self.left_out: Counter[str] = Counter()
        self.templates: dict[str, list[str]] = {}            # kept as they were written: name, pages
        self.pictures: dict[str, tuple[str, str]] = {}       # name here: name there, a page that shows it
        self.renamed: list[tuple[str, str]] = []
        self.names: list[str | None] = []                    # of each page in the file, in order. None: not imported
        self._settle()
        self.wiki = {"name": self.site.name, "address": self.site.host, "menu": "", "contentLanguage": self.language}

    # ---- reading ---------------------------------------------------------------------------------

    def _pages(self, reader: _Reader) -> Iterator[dict]:
        self.data.seek(0)
        packed = self.data.read(2) == b"\x1f\x8b"
        self.data.seek(0)
        source = gzip.GzipFile(fileobj=self.data, mode="rb") if packed else self.data
        budget = settings.restore_max_mb * 5_000_000           # unpacked; keeps "zip bombs" out
        try:
            while chunk := source.read(1 << 18):
                budget -= len(chunk)
                if budget < 0:
                    raise _bad(tr("it's too large unpacked"))
                reader.parser.Parse(chunk, False)
                while reader.pages:
                    yield reader.pages.popleft()
            reader.parser.Parse(b"", True)
            while reader.pages:
                yield reader.pages.popleft()
        except expat.ExpatError as e:
            raise _bad(tr("its XML is damaged or incomplete at line {lineno}", lineno=e.lineno)) from None
        except (OSError, EOFError, zlib.error, LookupError, ValueError):
            raise _bad(tr("the file is damaged")) from None

    def _history(self, page: dict) -> list[dict]:
        """Its versions, oldest first. None if there's no text to import."""
        rows = page["revisions"]
        for r in rows:
            r["at"] = parse_time(r.get("timestamp", "").strip())
            if r["at"] is None:
                raise _bad(tr("a version of {value} has no date", value=clean_line(page['title'], 100) or tr('a page')))
            if r.get("gone"):
                r["text"] = None
        rows.sort(key=lambda r: r["at"])
        return rows if rows and rows[-1]["text"] is not None else []

    def _settle(self) -> None:
        """What the wiki is, and what each page is called here."""
        reader = _Reader()
        found: list[tuple[str, int, bool]] = []
        templates: dict[int, tuple[str, str]] = {}           # place in the file: title, text
        for page in self._pages(reader):
            try:
                number = int(page["ns"])
            except ValueError:
                raise _bad(tr("a page has no proper namespace")) from None
            title = " ".join(page["title"].replace("_", " ").split())
            if not title:
                raise _bad(tr("a page has no title"))
            usable = False
            if number % 2 or number < 0:
                self.left_out["talk pages"] += 1
            elif number == 10 and len(templates) < MAX_TEMPLATES and (rows := self._history(page)) and len(rows[-1]["text"]) <= MAX_TEMPLATE:
                templates[len(found)] = title, rows[-1]["text"]
            elif number in LEFT_OUT:
                self.left_out[KINDS.get(number, "other pages")] += 1
            elif not self._history(page):
                self.left_out["pages without their text"] += 1
            else:
                usable = True
            found.append((title if usable else "", number, page["redirect"]))
        namespaces = {name.casefold(): (n, name) for n, name in NAMESPACES.items()} | {"image": (6, "File")}
        own = {}
        for key, name in reader.namespaces:
            if name and re.fullmatch(r"-?\d{1,6}", key) and key != "0":
                own[int(key)] = name
        namespaces = {name: (n, own.get(n, usual)) for name, (n, usual) in namespaces.items()}
        namespaces |= {name.casefold(): (n, name) for n, name in own.items()}
        self.site = Site(clean_line(reader.site.get("sitename", ""), 100), "", namespaces)
        self.language = reader.site.get("language", "")
        front = self._addresses(reader.site.get("base", ""))
        if not any(title for title, _, _ in found):
            raise _bad(tr("it has no pages with their text"))

        # MediaWiki tells "Rye bread" from "Rye Bread"; here they're the same page. Real pages choose before redirects.
        taken: dict[str, str] = {}
        self.names = [None] * len(found)
        order = sorted(range(len(found)), key=lambda i: (found[i][0] != front, found[i][2], i))
        for i in order:
            title, number, redirect = found[i]
            if not title or title in self.site.titles:
                continue
            new = HOME if title == front else fit_title(title, number)
            if new is None or (redirect and title_key(new) in taken):
                self.left_out["redirects that aren't needed here" if redirect else "pages whose titles can't be used"] += 1
                if new:
                    self.site.titles[title] = taken[title_key(new)]
                continue
            first, n = new, 1
            while title_key(new) in taken:
                n += 1
                new = f"{first[:190]} ({n})"
            taken[title_key(new)] = self.names[i] = self.site.titles[title] = new
            if title_key(new) != title_key(title) and number != 14:
                self.renamed.append((title, new))
        self._choose_templates(templates, taken)

    def _choose_templates(self, texts: dict[int, tuple[str, str]], taken: dict[str, str]) -> None:
        """Import the templates that are simple enough to work here, and only use others that are."""
        known, moved = self.site.templates, {}
        rows: dict[str, tuple[int, str, str]] = {}           # by lower-case name
        for i, (title, text) in texts.items():
            name = title.partition(":")[2].strip()
            low = name.lower()
            new = fit_title(f"Template:{name}")
            if m := re.match(r"\s*#\w+\s*:?\s*\[\[([^\[\]|#\n]+)", text):
                moved[low] = self.site.namespace(m[1].strip())[2].replace("_", " ").strip().lower()
            elif new and is_template(new) and not has_own(low) and low not in rows and title_key(new) not in taken:
                rows[low] = i, new, text
        for low, (_, new, _) in rows.items():
            known[low] = new.partition(":")[2], False
        known |= {low: known[to] for low, to in moved.items() if to in known and low not in known}
        done = {low: convert(text, new, self.site, template=True) for low, (_, new, text) in rows.items()}
        good = {low for low, d in done.items() if d.complete}
        while bad := {low for low in good if any(moved.get(c, c) not in good for c in done[low].called)}:
            good -= bad
        for low in list(known):
            at = moved.get(low, low)
            if at not in good:
                del known[low]
                continue
            known[low] = known[low][0], "\n" in done[at].text.strip()
        while more := [low for low, (_, alone) in known.items()
                       if not alone and any(known[c][1] for c in done[moved.get(low, low)].called)]:
            known |= {low: (known[low][0], True) for low in more}
        for low in good:
            i, new, _ = rows[low]
            taken[title_key(new)] = self.names[i] = new
            self.site.titles[texts[i][0]] = new
        if left := len(texts) - len(good) - len(moved):
            self.left_out[KINDS[10]] += left

    def _addresses(self, base: str) -> str:
        """Note where the wiki is. Returns the title of its front page, from that page's address."""
        self.article = self.page = ""
        try:
            parts = urlsplit(base)
            host = parts.netloc.lower()
        except ValueError:
            return ""
        if parts.scheme not in ("http", "https") or not re.fullmatch(r"[a-z0-9.-]+(:\d+)?", host):
            return ""
        self.site.host = host
        path, _, last = parts.path.rpartition("/")
        root = f"{parts.scheme}://{host}"
        if last.endswith(".php") or "title" in parse_qs(parts.query):
            self.article = root + quote(parts.path, safe="/%:") + "?title="
            last = parse_qs(parts.query).get("title", [""])[0]
        else:
            self.article = root + quote(path, safe="/%:") + "/"
        return self.site.usual(unquote(last))

    def there(self, title: str) -> str:
        """The address of a page on the wiki it's from."""
        return self.article + quote(title.replace(" ", "_"), safe="/:") if self.article else ""

    # ---- pages -------------------------------------------------------------------------------------------

    def each_page(self) -> Iterator[tuple[dict, list[dict]]]:
        self.templates, self.pictures = {}, {}
        for i, page in enumerate(self._pages(_Reader())):
            new = self.names[i]
            if new is None:
                continue
            title = " ".join(page["title"].replace("_", " ").split())
            history = self._history(page)
            rows = []
            for n, r in enumerate(history, 1):
                latest = n == len(history)
                hidden = r["text"] is None
                source = None if hidden else "" if self.quick and not latest else self._text(r, title, new, page["redirect"], latest)
                who = clean_line(r["who"], 64) or "unknown"
                # Says where they are known by this name. It can't be mistaken for the id of someone in the fediverse.
                there = self.there(("Special:Contributions/" if r.get("ip") else "User:") + who)
                rows.append({"id": self.there(f"Special:PermanentLink/{r['id'].strip()}" if r.get("id", "").strip().isdecimal() else title)
                             or f"mediawiki:{digest(title)[7:23]}", "revisionNumber": n, "name": new, "source": source,
                             "sourceDigest": digest(source or ""), "hidden": hidden, "summary": "" if hidden else clean_line(r.get("comment", ""), 300),
                             "attributedTo": {"id": there or f"mediawiki:{self.site.name}:{who}", "name": who}, "minor": r["minor"],
                             "license": self.license, "published": r["timestamp"].strip()})
            yield ({"title": new, "protected": new == HOME or is_template(new), "formerTitles": [title] if title_key(title) != title_key(new) else [],
                    "comments": [], "fork": {}}, rows)

    def _text(self, r: dict, title: str, new: str, redirect: bool, latest: bool) -> str:
        if (model := r.get("model", "wikitext").strip()) not in ("wikitext", ""):
            return normalize_text(fence(r["text"], re.sub(r"\W", "", model)[:20]))
        done = convert(r["text"], new, self.site, redirect and latest, is_template(new))
        if latest:
            for name in done.templates:
                self.templates.setdefault(clean_line(name, 100), []).append(new)
            for here, there in done.pictures.items():
                self.pictures.setdefault(here, (there, new))
        return normalize_text(done.text)

    def notes(self, limit: int) -> str:
        """What's left for someone to do, as a page of at most `limit` bytes. Empty if there's nothing."""
        out = []
        if self.pictures:
            out += ["## Pictures to add", "", "The file has no pictures. Add each one under Pictures, from a file with the name given here, and the pages show it. SVG pictures have to be made into PNG first.", ""]
            for here, (there, page) in sorted(self.pictures.items()):
                url = self.there(f"File:{there}")
                out.append(f"- {code_span(here)}, for [[{page}]]" + (f" ([the original]({url.replace('(', '%28').replace(')', '%29')}))" if url else ""))
            out.append("")
        if self.templates:
            out += ["## Templates to replace", "", "Simple templates came along. These were too complex, so they are in the pages as they were written. Replace each with ordinary text, or write a simpler template with the same name.", ""]
            for name, pages in sorted(self.templates.items(), key=lambda x: (-len(x[1]), x[0])):
                more = f" and {len(pages) - 20} more" if len(pages) > 20 else ""
                out.append(f"- {code_span(name)}: " + ", ".join(f"[[{p}]]" for p in pages[:20]) + more)
            out.append("")
        if not out:
            return ""
        start = ["What the import couldn't do by itself. Take away what's done, and this page when it's empty.", ""]
        kept, size = [], sum(len(line.encode()) + 1 for line in start) + 100
        for line in out:
            size += len(line.encode()) + 1
            if size > limit:
                kept += ["", "There's more, but it doesn't fit on a page."]
                break
            kept.append(line)
        return "\n".join(start + kept).rstrip() + "\n"
