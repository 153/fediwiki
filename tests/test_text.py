import random
import re

import pytest

from fediwiki.merge import diff_rows, has_markers, merge3, merge_title
from fediwiki.wikitext import (TitleError, clean_title, find_section, normalize_text, parse_target, render,
                               with_definitions)


def html(source, **kw):
    return render(source, "baking", "a.net", **kw).html


def test_links_resolve_from_the_home_subwiki():
    assert parse_target("Bread", "baking", "a.net").path() == "/w/baking@a.net/Bread"
    assert parse_target("!cakes/Sponge cake", "baking", "a.net").path() == "/w/cakes@a.net/Sponge_cake"
    assert parse_target("!cakes@b.org/Sponge: a/b", "baking", "a.net").path() == "/w/cakes@b.org/Sponge:_a/b"
    assert parse_target("!cakes@b.org", "baking", "a.net").path() == "/w/cakes@b.org"
    assert parse_target("Bread", "baking", "testserver").path() == "/w/baking/Bread"
    assert parse_target("Bread#How to bake", "baking", "testserver").path() == "/w/baking/Bread#how_to_bake"
    assert parse_target("!no spaces/Bread", "baking", "a.net") is None


def test_link_markup():
    out = render("See [[Bread]], [[bread|this]] and `[[Not a link]]`.\n\n[[Category:Basics]]", "baking", "a.net")
    assert '>Bread</a>' in out.html and '>this</a>' in out.html
    assert "<code>[[Not a link]]</code>" in out.html
    assert [t.title for t in out.links] == ["Bread", "bread"]
    assert out.categories == ["Basics"]                             # it's in it, and links to it
    assert '<a class="wikilink" href="/wiki/baking@a.net/category/Basics">Category:Basics</a>' in out.html
    out = render("Not a [[category:first_draft]], a [[Category:Draft|*real* one]] or [[:Category:Old]].", "baking", "a.net")
    assert out.categories == ["first draft", "Draft"]
    assert ">Category:first draft</a>, a " in out.html and "<em>real</em> one</a>" in out.html and ">Category:Old</a>." in out.html


@pytest.mark.parametrize("source, struck", [
    ("~~[[Bread]]~~", '<s><a class="wikilink" href="/w/baking@a.net/Bread" title="Bread">Bread</a></s>'),
    ("~~[[Bread|this]]~~", '<s><a class="wikilink" href="/w/baking@a.net/Bread" title="Bread">this</a></s>'),
    ("~~[[!cakes/Sponge]]~~", '<s><a class="wikilink" href="/w/cakes@a.net/Sponge" title="Sponge · !cakes@a.net">Sponge</a></s>'),
    ("~~[[!cakes@b.org/Sponge]]~~", '<s><a class="wikilink elsewhere" href="/w/cakes@b.org/Sponge"'),
    ("~~[text](https://example.org)~~", '<s><a href="https://example.org" class="external" rel="nofollow noopener">text</a></s>'),
    ("~~https://example.org~~", '<s><a href="https://example.org" class="external" rel="nofollow noopener">https://example.org</a></s>'),
    ("~~https://example.org/a~b~~", '<s><a href="https://example.org/a~b" class="external" rel="nofollow noopener">https://example.org/a~b</a></s>'),
    ("[[Bread|~~old~~ new]]", '<a class="wikilink" href="/w/baking@a.net/Bread" title="Bread"><s>old</s> new</a>'),
    ("[[!cakes@b.org/Sponge|~~old~~]]", 'title="Sponge · !cakes@b.org"><s>old</s></a>'),
    ("[~~old~~](https://example.org)", '<a href="https://example.org" class="external" rel="nofollow noopener"><s>old</s></a>'),
    ("[[:Category:Bread|~~old~~]]", '<s>old</s></a>'),
])
def test_links_can_be_struck_through(source, struck):
    assert struck in html(source)


def test_link_text_is_markdown_but_not_links():
    out = render("# [[Bread|*Old* https://example.org {{T}}]]", "baking", "a.net", template=lambda title: "x")
    assert '"Bread"><em>Old</em> https://example.org {{T}}</a></h1>' in out.html
    assert out.toc == [(1, "old_https_example_org_t", "Old https://example.org {{T}}")]
    assert [t.title for t in out.links] == ["Bread"] and not out.templates
    assert '"Bread">a~~b</a>' in html("~~[[Bread|a~~b]]")        # its marks don't pair with ones outside it


def test_missing_links_are_marked():
    out = html("[[Bread]] [[Cake]]", missing=lambda targets: {t for t in targets if t.title == "Cake"})
    assert out.count("wikilink new") == 1


def test_redirect():
    assert render("#REDIRECT [[Sourdough]]", "baking", "a.net").redirect.title == "Sourdough"
    assert render("Not a #REDIRECT [[Sourdough]]", "baking", "a.net").redirect is None


@pytest.mark.parametrize("source", [
    "<script>alert(1)</script>", "[x](javascript:alert(1))", "<img src=x onerror=alert(1)>",
    '[[Bread|"><script>alert(1)</script>]]', "[[File:x\"onerror=alert(1)|y]]", "![x](javascript:alert(1))",
    r"$\text{<script>alert(1)</script>}$", r"$\href{javascript:alert(1)}{x}$", "```infobox\nimage: x\" onerror=alert(1).jpg\n<b>: <script>\n```",
    "```gallery\nx\"onerror=alert(1).jpg | <script>x</script>\n```", "```python\n<script>alert(1)</script>\n```",
])
def test_nothing_dangerous_gets_through(source):
    import re
    out = html(source)
    tags = re.findall(r"<[^>]+>", out)
    assert not any("script" in t.split()[0] or re.search(r'\son\w+\s*=', re.sub(r'"[^"]*"', '""', t)) for t in tags)
    assert "href=\"javascript" not in out


def test_outside_pictures_are_shown():
    out = html("![a cat](https://example.com/cat.png)")
    assert '<img class="external" src="https://example.com/cat.png" alt="a cat" loading="lazy">' in out
    assert "<img" not in html("![a cat](cat.png)")


def test_headings_get_anchors():
    out = render("# One\n## Two\n## Two", "baking", "a.net")
    assert out.toc == [(1, "one", "One"), (2, "two", "Two"), (2, "two_2", "Two")]
    assert 'id="two_2"' in out.html


@pytest.mark.parametrize("bad", ["", "  ", "a[b", "a|b", "a#b", "!x", "a//b", "/a", "a/..", "..", "Category:", "Category:File:x", "File:", "File:a/b.jpg", "File:!x", "x" * 201])
def test_bad_titles(bad):
    with pytest.raises(TitleError):
        clean_title(bad)


def test_titles_are_tidied():
    assert clean_title("  Rye_bread  (dark) ") == "Rye bread (dark)"
    assert clean_title("file: my loaf.jpg") == clean_title("File:my_loaf.jpg") == "File:my_loaf.jpg"


def test_text_is_normalized():
    assert normalize_text("a\r\nb\rc\n\n\n") == "a\nb\nc\n"
    assert normalize_text(" \n ") == ""


# ---- merging ----

BASE = "one\ntwo\nthree\nfour\nfive\n"


def test_separate_changes_merge():
    m = merge3(BASE, BASE.replace("one", "ONE"), BASE.replace("five", "FIVE"))
    assert m.clean and m.text == "ONE\ntwo\nthree\nfour\nFIVE\n"


def test_one_sided_changes():
    changed = BASE.replace("two\n", "").replace("four", "four\nfour and a half")
    assert merge3(BASE, changed, BASE).text == changed
    assert merge3(BASE, BASE, changed).text == changed


def test_same_change_twice_is_no_conflict():
    changed = BASE.replace("three", "3")
    assert merge3(BASE, changed, changed).text == changed


def test_same_and_neighbouring_lines_conflict():
    assert not merge3(BASE, BASE.replace("two", "2"), BASE.replace("two", "II")).clean
    assert not merge3(BASE, BASE.replace("two", "2"), BASE.replace("three", "III")).clean
    assert merge3(BASE, BASE.replace("two", "2"), BASE.replace("four", "IV")).clean


def test_conflicts_are_marked():
    marked = merge3(BASE, BASE.replace("two", "2"), BASE.replace("two", "II")).marked()
    assert has_markers(marked) and "\n2\n=======\nII\n" in marked
    assert not has_markers("a\n=======\nb\n")


def test_insertions_at_the_same_place_conflict():
    assert not merge3("a\nb\n", "a\nx\nb\n", "a\ny\nb\n").clean


def test_merging_random_texts():
    rng = random.Random(4)

    def vary(lines):
        out = []
        for line in lines:
            roll = rng.random()
            if roll < .1:
                continue
            out.append(rng.choice("xyz") if roll < .2 else line)
            if roll > .92:
                out.append(rng.choice("uvw"))
        return out

    def text(lines):
        return "".join(f"{line}\n" for line in lines)
    clean = 0
    for _ in range(2000):
        base = [rng.choice("abcdef") for _ in range(rng.randint(0, 14))]
        a, b = text(vary(base)), text(vary(base))
        base = text(base)
        assert merge3(base, a, base).text == a
        assert merge3(base, base, b).text == b
        assert merge3(base, a, a).text == a
        one, two = merge3(base, a, b), merge3(base, b, a)
        assert one.clean == two.clean          # which side came first doesn't matter
        if one.clean:
            assert one.text == two.text
            clean += 1
    assert clean > 100


def test_titles_merge():
    assert merge_title("A", "A", "B") == "B"
    assert merge_title("A", "B", "A") == "B"
    assert merge_title("A", "B", "B") == "B"
    assert merge_title("A", "B", "C") is None


def test_diff_marks_words_and_escapes():
    rows = diff_rows("Bake for 30 minutes.\n", "Bake for 35 minutes <now>.\n")
    assert [r.kind for r in rows] == ["gone", "new"]
    assert "<del>30</del>" in rows[0].html
    assert "<ins>35</ins>" in rows[1].html and "&lt;" in rows[1].html


PAGE = """Intro.

## Flour

White.

### Rye

Dark.

## Water
Wet.
```
## Not a heading
```

> ## Quoted

## Flour

Again.
"""


def test_sections():
    flour = find_section(PAGE, "flour")
    assert flour.text == "## Flour\n\nWhite.\n\n### Rye\n\nDark." and flour.title == "Flour"
    assert find_section(PAGE, "rye").text == "### Rye\n\nDark."
    assert find_section(PAGE, "water").text.endswith("> ## Quoted")
    assert find_section(PAGE, "flour_2").text == "## Flour\n\nAgain."
    assert find_section(PAGE, "quoted") is None and find_section(PAGE, "not_a_heading") is None
    for anchor in ("flour", "rye", "water", "flour_2"):
        section = find_section(PAGE, anchor)
        assert section.replaced(section.text) == PAGE
        assert section.replaced(section.text + "\r\n\r\n") == PAGE
    assert find_section(PAGE, "rye").replaced("### Rye\n\nBrown.") == PAGE.replace("Dark", "Brown")
    assert find_section(PAGE, "rye").replaced(" ") == PAGE.replace("### Rye\n\nDark.\n\n", "")
    # With its heading taken away, a section doesn't run into its neighbours.
    tight = "One.\n## B\nC\n===\n"
    assert find_section(tight, "b").replaced("Two.") == "One.\n\nTwo.\n\nC\n===\n"


def test_section_ids_and_links():
    out = render("## A\n\n## A\n\n## A 2\n\n> ## Q", "w", "a.net", edit="/page/1/edit")
    ids = [i for _, i, _ in out.toc]
    assert len(set(ids)) == 4
    assert out.html.count('class="edit-section"') == 3 and 'href="/page/1/edit?section=a_2"' in out.html
    assert "<a" not in render("## A", "w", "a.net").html
    out = render("# Mastodon (2016)\n\n# Café au lait!", "w", "a.net", section_links=True)
    assert [i for _, i, _ in out.toc] == ["mastodon_2016", "café_au_lait"]
    assert re.search(r'<h1 id="mastodon_2016"><a [^>]*href="#mastodon_2016"[^>]*>#</a> Mastodon', out.html)
    assert parse_target("Microblogging#Mastodon (2016)", "w", "testserver").path() == "/w/w/Microblogging#mastodon_2016"


def test_section_preview_knows_the_rest_of_the_page():
    text = with_definitions("## A\n\nFact.[^1] [site]", "[^1]: A book\n[^2]: Other\n\n[site]: https://a.net/")
    out = render(text, "w", "a.net").html
    assert "A book" in out and "Other" not in out and 'href="https://a.net/"' in out
    assert "Mine" in render(with_definitions("Fact.[^1]\n\n[^1]: Mine", "[^1]: Theirs"), "w", "a.net").html


def test_contents_come_after_the_opening_text():
    out = render("Opening.[^1]\n\n# One\n\nText.[^2]\n\n## Two\n\n# Three\n\n[^1]: A\n[^2]: B", "w", "a.net")
    assert "Opening." in out.lead and "<h1" not in out.lead and out.body.startswith('<h1 id="one">')
    assert out.html == out.lead + out.body and out.html.count('class="footnote-item"') == 2
    assert [text for _, _, text in out.contents] == ["One", "Two", "Three"]
    assert render("# One\n\n# Two", "w", "a.net").contents == []
    assert render("# One\n\n# Two\n\n#### Tiny", "w", "a.net").contents == []      # too small to be listed
    assert render("# One", "w", "a.net").lead == "" and "Only" in render("Only text", "w", "a.net").html


@pytest.mark.parametrize("source, found, left", [
    ("Text.\n\nCategory: History\n", ["History"], "Text."),
    ("Text.\nCategory: History\ncategory:Art\n", ["History", "Art"], "Text."),       # straight after a paragraph,
    ("- one\n- two\nCategory: History", ["History"], "two"),                           # a list,
    ("> quote\nCategory: History", ["History"], "quote"),                              # a quotation,
    ("| a |\n|---|\n| b |\nCategory: History", ["History"], "b"),                      # a table
    ("Note[^1]\n\n[^1]: From here\nCategory: History", ["History"], "From here"),      # or a footnote
    ("Category: history\nCategory: History\ncategory:HISTORY", ["history"], ""),
    ("    Category: History", [], "Category: History"),
    ("- Category: History", [], "Category: History"),
    ("> Category: History", [], "Category: History"),
    ("The Category: History", [], "Category: History"),
    ("Category:", [], "Category:"),
    ("Category: see [[Bread]]", [], "Category: see"),
])
def test_category_lines(source, found, left):
    out = render(source, "baking", "a.net")
    assert out.categories == found and left in out.html
    assert not found or "Category" not in out.html


def test_no_category_lines_in_comments():
    out = render("Category: History", "baking", "a.net", category_lines=False)
    assert not out.categories and "Category: History" in out.html


def test_infobox():
    out = render("```infobox\ntitle: Bread\nimage: My loaf.jpg | A [[Loaf]]\nMade of: [[Flour]]\nHistory:\nA line\n```\n\nText.\n\nCategory: Food",
                 "w", "a.net", files="/f/")
    assert '<table class="infobox">' in out.html and 'src="/f/My_loaf.jpg?width=600"' in out.html and 'alt="A Loaf"' in out.html
    assert [t.title for t in out.links] == ["Loaf", "Flour"] and out.categories == ["Food"] and out.files == ["My_loaf.jpg"]
    assert out.html.count("<tr>") == 5
    assert "<table" not in html("```\ninfobox\ntitle: x\n```")


def test_gallery_and_sizes():
    out = render("```gallery\na.jpg | One\nFile:b c.png\n```\n\n[[File:d.jpg|300px|left|A caption]] [[File:e.jpg|An | odd one]]",
                 "w", "a.net", files="/f/")
    assert out.files == ["a.jpg", "b_c.png", "d.jpg", "e.jpg"] and out.html.count("<li>") == 2
    assert 'class="figure left"' in out.html and 'width="300"' in out.html and '"/f/d.jpg?width=600"' in out.html
    assert ">A caption<" in out.html and "300px" not in out.html
    assert 'href="/wiki/w@a.net/file/b_c.png"' in out.html          # to its page, and site.js shows it large first


def test_coloured_code():
    out = html("```python\ndef f(): return '<b>'\n```")
    assert '<span class="hl-key">def</span>' in out and "&lt;b&gt;" in out
    assert "<span" not in html("```no-such-language\ndef f()\n```") and "<span" not in html("```\ndef f()\n```")


def test_sjis_art():
    """Style.css goes by the class, and the art stays as it was typed."""
    art = "　∧＿∧\n（　´∀｀）＜ [[Hi]]"
    assert f'<pre><code class="language-sjis">{art}\n</code></pre>' in html(f"```sjis\n{art}\n```")
    assert 'class="language-aa"' in html(f"```aa\n{art}\n```")


def test_maths():
    out = html("So $x^2$, and\n\n$$\n\\frac{1}{2}\n$$\n\n- $$y$$")
    assert out.count("<math ") == 3 and out.count('display="block"') == 2 and "<mfrac>" in out
    for plain in ("It costs $5 and $10.", "From US$5 to US$10", "$HOME/$PATH", "\\$x$", "`$x$`", "$ x $", "$$\n\n$$"):
        assert "<math" not in html(plain), plain
    for broken in ("$\\frac{$", "$" + "{" * 2000 + "$", "$\\left($"):
        assert 'class="maths-wrong"' in html(broken)
    assert "999" not in html("$\\hspace{999em}x$").split("<annotation")[0]


def test_category_titles():
    from fediwiki.wikitext import title_key
    assert clean_title("category: Bread") == "Category:Bread"
    assert title_key("Category: Bread") == title_key("category:bread") == "category:bread"


def test_changing_pictures_leaves_code_alone():
    from fediwiki.blocks import change_pictures
    text = "[[File:a.jpg|x]]\n```\n[[File:a.jpg]]\n```\n```gallery\na.jpg | a.jpg\n```\n```infobox\nimage: a.jpg\nName: a.jpg\n```"
    assert change_pictures(text, lambda name: "b.jpg") == \
        "[[File:b.jpg|x]]\n```\n[[File:a.jpg]]\n```\n```gallery\nb.jpg | a.jpg\n```\n```infobox\nimage: b.jpg\nName: a.jpg\n```"


# ---- templates and navboxes ------------------------------------------------------------------------

TEMPLATES = {
    "Template:Bread": "```navbox\ntitle: Bread\nBasics: [[Flour]] · [[Rye]]\nMore: {{{more}}}\n{{{other|Other}}}: {{{1}}}\n```\nCategory: Breads\n\n{{end}}\nHow to use it.",
    "Template:Stub": "*About {{{topic|something}}}.*[^1]\n\n[^1]: A note", "Template:Deg": "{{{1}}} °C", "Template:Loop": "x {{Loop}}",
    "Template:Wrap": "{{Deg|{{{1}}}}} now", "Template:Open": "```\nnever closed", "Template:Part": "## Extra\n\nIts text", "Template:Name": "On [[{{PAGENAME}}]]",
    "Template:Two": "{{Two a}}{{Two a}}", "Template:Two a": "{{Two b}}{{Two b}}", "Template:Two b": "{{Deg|1}}" * 200,
}


def filled(source, title="Rye", **more):
    return render(source, "w", "a.net", title=title, template=TEMPLATES.get, **more)


def test_navbox():
    html = filled("```navbox\ntitle: Bread\nfolded: yes\nAll of them\nBasics: [[Flour]] · [[Rye]]\nOld:\n```").html
    assert '<details class="navbox">' in html and "<summary>Bread</summary>" in html and "<th>Basics</th>" in html
    assert '<strong class="here">Rye</strong>' in html and 'title="Flour"' in html              # where you are isn't a link
    assert '<td colspan="2">All of them</td>' in html and '<th colspan="2" class="part">Old</th>' in html
    assert '<details class="navbox" open' in filled("```navbox\ntitle: A\nB: c\n```").html
    assert '<section class="navbox">' in filled("```navbox\nB: c\n```").html


def test_templates():
    out = filled("Before\n{{bread|more=[[Oat|oats]]}}\nafter".replace("bread", "Bread"))
    assert out.categories == ["Breads"] and out.templates == ["Template:Bread"] and "How to use it" not in out.html
    assert "<p>Before</p>" in out.html and "<p>after</p>" in out.html and ">oats</a>" in out.html
    assert "<th>More</th>" not in filled("{{Bread}}").html and "Other" not in filled("{{Bread}}").html      # left without a value
    assert "<p>It's 230 °C, <strong>5 °C now</strong>.</p>" in filled("It's {{Deg|230}}, **{{Wrap|5}}**.").html
    out = filled("{{Stub\n| topic = [[Flour]] and *more*\n\n# not a heading\n}}\n\nMine.[^1]\n\n[^1]: My own")
    assert "A note" in out.html and "My own" in out.html and not out.toc and "{{" not in out.html
    assert "About something." in filled("{{Stub|topic=}}").html
    assert 'class="here">Rye<' in filled("{{Name}}").html
    # One mistake doesn't break the rest.
    assert filled("{{Open}}\n\n*after*").html.endswith("<p><em>after</em></p>\n")
    assert "A template can't show itself" in filled("{{Loop}}").html and "line of its own" in filled("see {{Bread}} here").html
    assert 'wikilink new"' in filled("{{Nothing|x}}").html and "Template:Nothing" in filled("{{Nothing}}").html
    for text in ("`{{Deg|1}}`", "```\n{{Deg|1}}\n```", "{{#if:x|y}}", "{{{Deg}}}", "{{<b>}}"):
        assert "°C" not in filled(text).html and not filled(text).templates
    assert "{{Deg|1}}" in render("{{Deg|1}}", "w", "a.net").html                                # a comment, for example
    assert "&lt;script" in filled("{{Deg|<script>}}").html
    out = filled(TEMPLATES["Template:Bread"], title="Template:Bread")                          # by itself it shows its blanks
    assert "{{{more}}}" in out.html and "template-end" in out.html and "How to use it" in out.html


def test_templates_and_sections():
    source = "{{Stub\n| topic =\n# x\n}}\n\n{{Part}}\n\n## {{Deg|5}}\n\na\n\n## Extra\n\nb\n\n## End\n\nc\n"
    out = filled(source, edit="/e")
    assert [(a, t) for _, a, t in out.toc] == [("extra_2", "Extra"), ("deg_5", "5 °C"), ("extra", "Extra"), ("end", "End")]
    assert re.findall(r"section=(\w+)", out.html) == ["deg_5", "extra", "end"]                  # not the template's
    assert find_section(source, "extra").text == "## Extra\n\nb" and find_section(source, "deg_5").text.endswith("\n\na")


def test_templates_have_limits():
    import time
    assert len(filled("{{Two}}").html) < 1_000_000 and "too many templates" in filled("{{Two}}").html
    began = time.monotonic()
    for text in ("{{" * 100_000, "{{a|" * 50_000 + "}}" * 50_000, "{{{" * 50_000 + "}}}" * 50_000, "{{Deg|1}} " * 20_000):
        filled(text)
    assert time.monotonic() - began < 20


def test_template_titles():
    assert clean_title("template: Bread_rolls") == "Template:Bread rolls"
    for bad in ("Template:", "Template:Category:X", "Template:!x"):
        with pytest.raises(TitleError):
            clean_title(bad)


def test_line_breaks():
    """Enter starts a new line, but not beside a picture or a line with only categories."""
    assert "one<br>\ntwo" in html("one\ntwo") and "one<br>\ntwo" in html("one  \ntwo") and "<br>" not in html("one\n\ntwo")
    assert html("**one\ntwo**\nthree").count("<br>") == 2 and "<br>" in html("- one\n  two")
    for text in ("[[File:a.jpg|right|A]]\nText", "Text\n[[File:a.jpg|A]]", "Text\nCategory: A\nCategory: B", "```\none\ntwo\n```"):
        assert "<br>" not in html(text), text


def test_navbox_links_in_a_row():
    """Like MediaWiki's: a list across the box, with a dot between each, whether they were written with dots or spaces."""
    for row in ("[[Flour]] [[Rye]] [[Wheat|Spelt · wheat]]", "[[Flour]] · [[Rye]] • [[Wheat|Spelt · wheat]]"):
        shown = html(f"```navbox\ntitle: Bread\nBasics: {row}\n```")
        assert shown.count("<li>") == 3 and '<ul class="hlist">' in shown and "Spelt · wheat</a></li>" in shown
    assert "<li>" not in html("```navbox\nBasics: [[Flour]] and [[Rye]]\nOne: [[Flour]]\n```")
    assert html("```navbox\n[[Flour]] [[Rye]]\n```").count("<li>") == 2


def test_navbox_view_and_edit_links():
    """A navbox from a template links to the template and its editor, but not in what other servers are sent."""
    shown = filled("Text\n\n{{Bread}}").html
    assert '/Template:Bread" title="View this template">V</a>' in shown and '/new?title=Template%3ABread" title="Edit this template">E</a>' in shown
    assert '/talk?title=Template%3ABread" title="Talk about this template">T</a>' in shown
    assert "navbox-tools" not in filled("{{Bread}}", absolute=True).html
    assert "navbox-tools" not in html("```navbox\ntitle: A\nB: [[C]]\n```")


def test_navbox_groups_as_lists():
    """A group can be a list, so words can follow a link. Without one, a name is a heading, and the links on a line split."""
    shown = html("```navbox\nPhilosophers:\n* [[Plato]] (Athens)\n- [[Seneca]]\nMore: [[A]] [[B]]\nAncient\nPart:\n"
                 "Gone:\n*\n* \n\n* [[C]] (across)\n* [[D]]\n```")
    assert "<th>Philosophers</th>" in shown and "Plato</a> (Athens)</li>" in shown and "Seneca</a></li>" in shown
    assert '<th colspan="2" class="part">Part</th>' in shown and "Gone" not in shown
    assert shown.count("<li>") == 2 + 2 + 2 and '<td colspan="2">\n<ul class="hlist">' in shown and "C</a> (across)</li>" in shown
    two = html("```navbox\nA:\n* [[X]]\n\n* [[Y]]\n```")
    assert two.count("<tr>") == 2
