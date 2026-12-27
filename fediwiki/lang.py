"""The languages of the interface.

English is in the code and the templates. Each other language is one file in the folder `lang`, in the format that
gettext and its editors use, such as Poedit. What a file lacks is shown in English. `python -m fediwiki texts` brings
the files up to date with the code. phrases.py finds the sentences in the templates.

`tr` uses the language of whoever the page is for. What's kept in the database or sent to other servers is in English, or
in the subwiki's language if it becomes part of a page. `say` translates such a text when it's shown.
"""

from __future__ import annotations

import ast
import gettext
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

FOLDER = Path(__file__).resolve().parent / "lang"
_now: ContextVar[str] = ContextVar("language", default="en")

# What a subwiki can be written in, by the names these languages have for themselves.
WRITTEN = {
    "ar": "العربية", "eu": "Euskara", "bn": "বাংলা", "bg": "Български", "ca": "Català", "zh": "中文", "hr": "Hrvatski", "cs": "Čeština",
    "da": "Dansk", "nl": "Nederlands", "en": "English", "eo": "Esperanto", "et": "Eesti", "fi": "Suomi", "fr": "Français",
    "gl": "Galego", "de": "Deutsch", "el": "Ελληνικά", "he": "עברית", "hi": "हिन्दी", "hu": "Magyar", "is": "Íslenska",
    "id": "Bahasa Indonesia", "ga": "Gaeilge", "it": "Italiano", "ja": "日本語", "ko": "한국어", "la": "Latina", "lv": "Latviešu",
    "lt": "Lietuvių", "ms": "Bahasa Melayu", "no": "Norsk", "fa": "فارسی", "pl": "Polski", "pt": "Português", "ro": "Română",
    "ru": "Русский", "sr": "Српски", "sk": "Slovenčina", "sl": "Slovenščina", "es": "Español", "sv": "Svenska", "ta": "தமிழ்",
    "th": "ไทย", "tr": "Türkçe", "uk": "Українська", "ur": "اردو", "vi": "Tiếng Việt", "cy": "Cymraeg",
}
RIGHT_TO_LEFT = ("ar", "he", "fa", "ur")


def written_in(code) -> str:
    """One of WRITTEN, from what another server or a file says. Empty if it's none of them."""
    code = code.lower().replace("_", "-").split("-")[0] if isinstance(code, str) else ""
    return {"nb": "no", "nn": "no"}.get(code, code) if {"nb": "no", "nn": "no"}.get(code, code) in WRITTEN else ""


@dataclass
class Catalog:
    code: str
    name: str = ""
    draft: bool = False                                              # nobody who speaks it has checked it yet
    texts: dict[str, list[str]] = field(default_factory=dict)        # English: what it is here, one for each plural form
    plural: Callable[[int], int] = lambda n: int(n != 1)


def read_file(text: str) -> tuple[dict[str, str], dict[str, list[str]], dict[str, str]]:
    """The headers, the texts, and the English plurals of those that have one, of a .po file."""
    texts: dict[str, list[str]] = {}
    plurals: dict[str, str] = {}
    for entry in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        parts: dict[str, str] = {}
        key = ""
        for line in entry.split("\n"):
            if line.startswith("#"):
                if line.startswith("#,") and "fuzzy" in line:        # its English has changed since
                    parts = {}
                    break
                continue
            if m := re.match(r'(msgid|msgid_plural|msgstr|msgstr\[\d\])\s+(".*")\s*$', line):
                key = m[1]
                parts[key] = ast.literal_eval(m[2])
            elif key and line.startswith('"'):
                parts[key] += ast.literal_eval(line.strip())
        if "msgid" in parts:
            texts[parts["msgid"]] = [parts[k] for k in sorted(parts) if k.startswith("msgstr")]
            if "msgid_plural" in parts:
                plurals[parts["msgid"]] = parts["msgid_plural"]
    headers = dict(line.split(": ", 1) for line in "".join(texts.pop("", [])).split("\n") if ": " in line)
    return headers, texts, plurals


@cache
def catalogs() -> dict[str, Catalog]:
    """By code, English first."""
    found = {"en": Catalog("en", "English")}
    for path in sorted(FOLDER.glob("*.po")):
        headers, texts, _ = read_file(path.read_text(encoding="utf-8"))
        rule = re.search(r"plural=([^;]+)", headers.get("Plural-Forms", ""))
        found[path.stem] = Catalog(path.stem, headers.get("X-Language-Name", path.stem), headers.get("X-Draft") == "yes",
                                   {k: v for k, v in texts.items() if all(v)},
                                   gettext.c2py(rule[1].strip()) if rule else Catalog.plural)
    return found


def current() -> str:
    return _now.get()


@contextmanager
def using(code: str) -> Iterator[None]:
    """For what's written in between. A language without a file is English."""
    token = _now.set(code if code in catalogs() else "en")
    try:
        yield
    finally:
        _now.reset(token)


def preferred(accept: str) -> str:
    """The best language for a browser's Accept-Language header."""
    wishes = []
    for i, part in enumerate(accept[:500].split(",")):
        code, _, weight = part.strip().partition(";")
        m = re.fullmatch(r"\s*q=([\d.]{1,5})\s*", weight)
        try:
            wishes.append((-float(m[1]) if m else -1.0, i, code.strip().lower().split("-")[0]))
        except ValueError:
            continue
    return next((code for weight, _, code in sorted(wishes) if weight < 0 and code in catalogs()), "en")


def _fill(text: str, values: dict) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: str(values[m[1]]) if m[1] in values else m[0], text) if values else text


def tr(text: str, /, **values) -> str:
    """In the reader's language, with {name} replaced by the value of that name."""
    found = catalogs()[_now.get()].texts.get(text)
    return _fill(found[0] if found else text, values)


def tr_in(code: str, text: str, /, **values) -> str:
    """In the language of a subwiki, for what becomes part of it."""
    with using(code):
        return tr(text, **values)


def many(one: str, more: str, n: int, /, **values) -> str:
    """Like `tr`, for a text that depends on a number, which is {n} in it."""
    catalog = catalogs()[_now.get()]
    found = catalog.texts.get(one)
    text = (found[min(catalog.plural(n), len(found) - 1)] if found else one if n == 1 else more)
    return _fill(text, {"n": n} | values)


# Texts with something filled in that are kept in English.
KEPT = (
    "Every edit from {server} waits for a moderator here.",
    "Every comment from {server} waits for a moderator here.",
    "Only approved editors' changes go live at once here.",
    "A moderator looks at people's first few edits here.",
    "A moderator looks at people's first few comments here.",
    "The subwiki's spam filter stopped this edit.",
    "The subwiki's spam filter stopped this comment.",
    "Templates show in many pages, so a moderator looks at each new one.",
    "Anonymous edits from other servers always wait for a moderator here, who can't see who made them.",
    "This subwiki doesn't take anonymous edits.",
    "It adds {n} web links.",
    "It adds “{words}”.",
    "The subwiki's server didn't take the edit ({error}).",
    "The subwiki's server didn't take the picture ({error}).",
    "The subwiki's server didn't take the comment ({error}).",
    "The subwiki's server hasn't answered for a week.",
    "You can add pictures once your first edits here have been approved.",
    "It doesn't say who made the picture, and why it can be shared.",
    "The picture it would replace isn't here any more.",
    "Only the person who added a picture, or someone with a role in this subwiki, can replace it.",
    "{person} doesn't take messages from you, or their server doesn't.",
    "Someone else runs it now.",
    "The file is missing from this server.",
    # Why something on another server couldn't be opened. The technical reasons stay in English.
    "{server} couldn't be reached", "{server} is blocked here", "{server} is too slow", "can't find {address}", "that isn't a subwiki",
    "{address} is a person, not a subwiki", "{address} is a group on other software, not a subwiki",
    "{address} isn't a subwiki this server can use", "that's a subwiki, not a person", "there's nobody by that name on this server",
    "an address looks like name@example.com", "it was down a moment ago", "too many people are opening this at once",
    "the subwiki's server has no talk pages",
    # The moderation log, after the name of whoever did it.
    "made a password reset link", "gave an abandoned subwiki a new moderator", "imported this subwiki from MediaWiki",
    "restored this subwiki from a download", "approved a comment", "turned down a comment", "removed a comment",
    "approved an edit", "turned down an edit", "unlocked a page", "locked a page", "locked a page for a day",
    "locked a page for a week", "locked a page for a month", "locked a page for three months", "locked a page for a year",
    "hid a version", "stopped hiding a version", "renamed a page", "removed an old address", "deleted a page",
    "restored a page", "listed a fork", "took a fork off the list", "approved an import", "turned down an import",
    "let someone sign up", "turned down a new account", "turned down new accounts", "changed who can sign up",
    "changed the server's spam filter", "banned a network address", "unbanned a network address", "cleaned up after",
    "This server's spam filter stopped it.",
    "suspended an account", "lifted a suspension", "made an admin", "removed an admin", "unblocked a server",
    "blocked a server", "changed who can rename pages", "changed who can comment", "changed who can edit",
    "allowed anonymous edits", "stopped anonymous edits",
    "changed how the subwiki looks", "deleted a subwiki", "restored a subwiki", "changed the spam filter",
    "lifted the rule for", "started reviewing every edit from", "banned everyone from", "made a moderator",
    "made a trusted editor", "made an approved editor", "removed as moderator", "removed as trusted editor",
    "removed as approved editor", "banned until someone changes it", "banned for a day", "banned for a week",
    "banned for a month", "banned for three months", "banned for a year", "banned", "unbanned", "deleted a picture", "replaced a picture",
    "put back an older version of a picture", "deleted an older version of a picture",
    "changed a picture's credit",
    # A picture's page, refused here or by another server.
    "A page about a picture keeps its title, and other pages can't become one.", "There's no picture with this name.",
)


@cache
def _kept() -> list[tuple[re.Pattern, str]]:
    return [(re.compile("".join(f"(?P<{p[1:-1]}>.+)" if p.startswith("{") else re.escape(p)
                                for p in re.split(r"(\{\w+\})", text)), re.S), text) for text in KEPT if "{" in text]


def say(text: str | None) -> str:
    """A text that was kept in English, or that another server sent. One we don't know stays as it is."""
    if not text or _now.get() == "en":
        return text or ""
    if text in catalogs()[_now.get()].texts:
        return tr(text)
    for pattern, known in _kept():
        if m := pattern.fullmatch(text):
            return tr(known, **m.groupdict())
    return text


def joined(parts: list[str]) -> str:
    """“a, b and c”."""
    return tr("{first} and {last}", first=", ".join(parts[:-1]), last=parts[-1]) if len(parts) > 1 else "".join(parts)


def decimal(n: float, digits: int | None = None) -> str:
    """A number with the language's decimal point."""
    return (f"{n:g}" if digits is None else f"{n:.{digits}f}").replace(".", tr("."))


class Table(dict):
    """Wording by key, in the reader's language."""

    def __getitem__(self, key):
        return say(super().__getitem__(key))

    def get(self, key, default=None):
        return self[key] if key in self else default

    def items(self):
        return [(key, self[key]) for key in self]

    def values(self):
        return [self[key] for key in self]
