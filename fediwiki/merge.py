"""Three-way merging, and showing the differences between two texts."""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from markupsafe import Markup, escape

Change = tuple[int, int, list[str]]      # lines start..end of the base become these


def split_lines(text: str) -> list[str]:
    """Lines with their endings. Only \\n ends a line."""
    lines = text.split("\n")
    return [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])


def _changes(base: list[str], other: list[str]) -> list[Change]:
    ops = SequenceMatcher(None, base, other, autojunk=False).get_opcodes()
    return [(i1, i2, other[j1:j2]) for tag, i1, i2, j1, j2 in ops if tag != "equal"]


def _apply(base: list[str], start: int, end: int, changes: list[Change]) -> list[str]:
    out, at = [], start
    for s, e, lines in changes:
        out += base[at:s] + lines
        at = e
    return out + base[at:end]


@dataclass
class Conflict:
    base: list[str]
    current: list[str]
    yours: list[str]


@dataclass
class Merged:
    chunks: list[list[str] | Conflict]

    @property
    def clean(self) -> bool:
        return not any(isinstance(c, Conflict) for c in self.chunks)

    @property
    def text(self) -> str:
        assert self.clean
        return "".join("".join(c) for c in self.chunks)     # type: ignore[arg-type]

    def marked(self) -> str:
        """The text with both versions of each conflict, for someone to sort out."""
        def block(lines: list[str]) -> str:
            text = "".join(lines)
            return text if not text or text.endswith("\n") else text + "\n"
        out = []
        for c in self.chunks:
            if isinstance(c, Conflict):
                out.append(f"{MARK_CURRENT}\n{block(c.current)}{MARK_MIDDLE}\n{block(c.yours)}{MARK_YOURS}\n")
            else:
                out.append("".join(c))
        return "".join(out)


MARK_CURRENT = "<<<<<<< the page now"
MARK_MIDDLE = "======="
MARK_YOURS = ">>>>>>> your version"


def has_markers(text: str) -> bool:
    return any(line in (MARK_CURRENT, MARK_YOURS) for line in text.split("\n"))


def merge3(base: str, current: str, yours: str) -> Merged:
    """Combine two sets of changes to `base`. Changes to the same or neighbouring lines conflict,
    unless both sides made the same one."""
    b = split_lines(base)
    left, right = _changes(b, split_lines(current)), _changes(b, split_lines(yours))
    chunks: list[list[str] | Conflict] = []
    at = i = j = 0
    while i < len(left) or j < len(right):
        start = min(c[0] for c in [*left[i:i + 1], *right[j:j + 1]])
        end = start
        mine: list[Change] = []
        theirs: list[Change] = []
        grew = True
        while grew:      # take in every change that touches this region
            grew = False
            if i < len(left) and left[i][0] <= end and (theirs or not mine):
                mine.append(left[i])
                end, i, grew = max(end, left[i][1]), i + 1, True
            if j < len(right) and right[j][0] <= end and (mine or not theirs):
                theirs.append(right[j])
                end, j, grew = max(end, right[j][1]), j + 1, True
        chunks.append(b[at:start])
        a_lines, y_lines = _apply(b, start, end, mine), _apply(b, start, end, theirs)
        if not theirs or a_lines == y_lines:
            chunks.append(a_lines)
        elif not mine:
            chunks.append(y_lines)
        else:
            chunks.append(Conflict(b[start:end], a_lines, y_lines))
        at = end
    chunks.append(b[at:])
    return Merged([c for c in chunks if c])


def merge_title(base: str, current: str, yours: str) -> str | None:
    """The merged title, or None if both sides changed it differently."""
    if yours in (base, current):
        return current
    return yours if current == base else None


# ---- showing differences ------------------------------------------------------------------------


@dataclass
class Row:
    kind: str            # same, gone, new, gap
    old: int | None
    new: int | None
    html: Markup


_WORD_RE = re.compile(r"\s+|\w+|[^\w\s]")


def _words(old: str, new: str) -> tuple[Markup, Markup]:
    a, b = _WORD_RE.findall(old), _WORD_RE.findall(new)
    if len(a) * len(b) > 250_000:
        return escape(old), escape(new)
    left, right = [], []
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    if matcher.ratio() < 0.35:       # mostly rewritten: marking single words only adds noise
        return escape(old), escape(new)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        x, y = escape("".join(a[i1:i2])), escape("".join(b[j1:j2]))
        left.append(x if tag == "equal" or not x else Markup("<del>") + x + Markup("</del>"))
        right.append(y if tag == "equal" or not y else Markup("<ins>") + y + Markup("</ins>"))
    return Markup("").join(left), Markup("").join(right)


def diff_rows(old: str, new: str, context: int = 2) -> list[Row]:
    a, b = old.split("\n"), new.split("\n")
    if a and a[-1] == "":
        a.pop()
    if b and b[-1] == "":
        b.pop()
    rows: list[Row] = []
    groups = SequenceMatcher(None, a, b, autojunk=False).get_grouped_opcodes(context)
    for n, group in enumerate(groups):
        if n or group[0][1] > 0:
            rows.append(Row("gap", None, None, Markup("")))
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                rows += [Row("same", i1 + k + 1, j1 + k + 1, escape(a[i1 + k])) for k in range(i2 - i1)]
                continue
            gone, came = [escape(x) for x in a[i1:i2]], [escape(x) for x in b[j1:j2]]
            for k in range(min(len(gone), len(came))):
                gone[k], came[k] = _words(a[i1 + k], b[j1 + k])
            rows += [Row("gone", i1 + k + 1, None, x) for k, x in enumerate(gone)]
            rows += [Row("new", None, j1 + k + 1, x) for k, x in enumerate(came)]
    return rows
