"""Every theme can be read, in light and dark."""

import re
from pathlib import Path

import pytest

import fediwiki
from fediwiki.web.deps import THEMES

CSS = (Path(fediwiki.__file__).parent / "static" / "style.css").read_text(encoding="utf-8")


def colours(theme, mode):
    """The first rule is the default theme, which the others change."""
    found = {}
    for selector in (":root", f":root[data-theme={theme}]"):
        block = re.search(rf"^{re.escape(selector)} {{(.*?)^}}", CSS, re.S | re.M)
        if block is None:
            assert theme == next(iter(THEMES)), f"{theme} isn't in style.css"
            continue
        for name, *pair in re.findall(r"--([a-z-]+): light-dark\((#\w{6}), (#\w{6})\)", block[1]):
            found[name] = pair[mode]
    return found


def accents():
    """Each subwiki colour, with its [light, dark] pairs."""
    from fediwiki.wikis import ACCENTS
    for name in filter(None, ACCENTS):
        block = re.search(rf"^:root\[data-accent={name}\]:not\(\[data-theme=contrast\]\).*?{{(.*?)^}}", CSS, re.S | re.M)
        assert block, f"{name} isn't in style.css"
        yield name, {n: pair for n, *pair in re.findall(r"--([a-z-]+): light-dark\((#\w{6}), (#\w{6})\)", block[1])}


def contrast(a, b):
    def light(colour):
        parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in parts]
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    high, low = sorted((light(a), light(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize("mode", [0, 1], ids=["light", "dark"])
@pytest.mark.parametrize("theme", THEMES)
def test_contrast(theme, mode):
    c = colours(theme, mode)
    pairs = [(text, on) for text in ("ink", "faint", "link", "wikilink", "outlink") for on in ("page", "sheet", "wash")]
    pairs += [(text, on) for text in ("missing", "danger") for on in ("page", "sheet")]
    pairs += [(f"hl-{part}", "wash") for part in ("key", "string", "number", "name")]
    pairs += [("link-ink", "link"), ("ink", "warn"), ("gone-ink", "gone"), ("came-ink", "came")]
    low = {f"{a} on {b}": round(contrast(c[a], c[b]), 2) for a, b in pairs if contrast(c[a], c[b]) < 4.5}
    assert not low


@pytest.mark.parametrize("mode", [0, 1], ids=["light", "dark"])
@pytest.mark.parametrize("theme", THEMES)
def test_accent_contrast(theme, mode):
    c = colours(theme, mode)
    for name, accent in accents():
        link = accent["link"][mode]
        assert min(contrast(link, c[on]) for on in ("page", "sheet", "wash")) >= 4.5, (name, theme)
        assert contrast(link, accent["link-ink"][mode]) >= 4.5, name


def test_choosing(make_client):
    from conftest import csrf_of
    c = make_client()

    def page():
        return re.search(r"<html[^>]*>", c.get("/about").text)[0]

    def choose(**data):
        assert c.post("/theme", data={"csrf": csrf_of(c.get("/about").text), "back": "/about", **data}).status_code == 303
    assert 'data-theme="moss" data-mode="auto"' in page()
    choose(theme="ocean")
    choose(mode="dark")
    assert 'data-theme="ocean" data-mode="dark"' in page()
    choose(theme="nonsense", mode="nonsense")
    assert 'data-theme="ocean" data-mode="dark"' in page()
    c.cookies.clear()
    c.cookies.set("theme", "dark")                          # chosen before there were themes
    assert 'data-theme="moss" data-mode="dark"' in page()
