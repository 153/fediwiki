# Fediwiki

A wiki server that federates over ActivityPub. A server hosts many wikis, called subwikis, each with an
address like `!baking@example.org`. People on any other Fediwiki server can read, follow and edit them
with the account they already have.

- **Start a subwiki in a minute.** Any member can, and becomes its moderator.
- **Edit across servers.** Changes to different parts of a page are combined. Changes to the same lines
  come back to be sorted out, and nothing is lost.
- **Link to any page on the network:** `[[Bread]]`, or `[[!baking@example.org/Bread]]`.
- **Talk about each page** with people on every server, and watch pages to hear about changes and replies.
- **Write to people** in private, on other Fediwiki servers, Mastodon and most other Fediverse software.
- **Fork a page** when people disagree. The copy keeps its history and says where it came from, and changes can be
  compared and brought over in both directions.
- **Find subwikis** in a directory of those on every server yours knows.
- **Give a subwiki its own look:** a logo, a colour, a menu and CSS of your own, which it keeps wherever it's read.
- **More than text:** infoboxes, navboxes, templates, galleries, pictures in any size and from any server, coloured code, formulas, and categories inside categories.
- **Edit anonymously** if you'd rather. Other people and other servers see “Anonymous”; only the subwiki's moderators on your
  own server and your server's admins can see who it was.
- **Newcomers are reviewed** by default: each person's first few edits to a subwiki wait for a moderator.
- **Tools against spam:** accounts that an admin says yes to, word filters for a subwiki or the whole server, banned network
  addresses, and cleaning up everything someone did in one go.
- **Leave when you like.** Moderators can download a whole subwiki, with its history and credits, and
  restore it on another server.
- **Bring a wiki from MediaWiki,** with its history and authors. Wiki text is converted, and a page lists what's left to do by hand.
- **Follow from other Fediverse software.** Editing takes wiki software, though.

[DESIGN.md](DESIGN.md) explains the choices and what comes next. [PROTOCOL.md](PROTOCOL.md) describes how
servers exchange edits, for anyone who wants to write compatible software.

## Running it

It needs Python 3.11 or later.

```
python -m venv .venv
.venv/bin/pip install .          # on Windows: .venv\Scripts\pip install .
.venv/bin/python -m fediwiki serve
```

Open http://localhost:8000. The first person to sign up becomes the admin.

To let other servers connect, it needs a domain with HTTPS:

1. Copy `config.example.toml` to `config.toml`. Set `base_url` to your address, `secret` to a long random
   text, and `proxy_headers = true`. Choose the domain carefully: it can't be changed later.
2. Put a web server that does HTTPS in front, passing everything to port 8000. With Caddy, that's:

   ```
   wiki.example.com {
       reverse_proxy 127.0.0.1:8000
   }
   ```

Run one server process only. Everything is in one SQLite file, `fediwiki.db`. To back it up while the server
runs, use `sqlite3 fediwiki.db ".backup copy.db"`, and keep `config.toml` with it. Files people have sent to be imported wait
for an admin in `fediwiki.db.imports`.

Visitors without an account can open 60 pages a minute from one network, which slows down programs that copy whole wikis. Change
it with `guest_pages_per_minute`. This and banning network addresses need `proxy_headers = true` behind a web server. Without it,
everyone seems to come from the same address, and neither has any effect.

Other commands, each starting with `python -m fediwiki`:

| Command | What it does |
|---|---|
| `make-admin NAME` | Makes someone an admin |
| `reset-password NAME` | Gives someone a new password |
| `download WIKI FILE` | Saves a whole subwiki to a zip file |

## Working on it

```
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest
```

`tests/test_federation.py` starts three real servers and has them edit each other's pages.

The interface is in English in the code and templates. After changing wording, run `python -m fediwiki texts`, which brings the
files in `fediwiki/lang/` up to date, and translate what it says is missing. They're `.po` files, which Poedit and similar
editors open. To start a language, run `python -m fediwiki texts es`, and set its name and plural rule at the top of the new
file. It's shown as a draft until `X-Draft: yes` is removed.

| File in `fediwiki/` | What's in it |
|---|---|
| `wikitext.py`, `blocks.py`, `transclude.py`, `merge.py` | Wiki text, links, infoboxes, templates, formulas, merging and comparing. No database |
| `editing.py` | The one path every edit takes |
| `wikis.py`, `pages.py`, `accounts.py` | Subwikis, pages and people |
| `signups.py`, `spam.py`, `network.py`, `cleanup.py` | Who can sign up, the server's spam filter, network addresses, and cleaning up after someone |
| `forks.py`, `drafts.py` | Forks and other versions of a page, and saved drafts |
| `directory.py`, `adoption.py` | The directory of subwikis, and finding someone to run an abandoned one |
| `pictures.py` | Adding pictures to subwikis on other servers |
| `presence.py` | Who's editing a page right now |
| `comments.py`, `alerts.py`, `bell.py` | Talk pages, watching, alerts, and the bell that counts them |
| `messages.py` | Private messages, blocking and reports |
| `archive.py`, `imports.py` | Downloading and restoring, and imports that wait for an admin |
| `mediawiki.py`, `mwtext.py` | Reading MediaWiki's export files, and converting its wiki text (no database) |
| `ap/` | ActivityPub: `inbox.py` receives, `outbound.py` sends, `remote.py` fetches and keeps copies, `worker.py` delivers |
| `lang.py`, `phrases.py`, `lang/` | Translations: choosing the language, finding the sentences in the templates, and a file for each language |
| `web/`, `templates/`, `static/` | The site |

## Licence

The code is public domain, under the [Unlicense](LICENSE). Each subwiki's text has its own licence, CC BY-SA
4.0 unless its creator picks another. The font for SJIS art, Saitamaar, is by Keage: see
[its licence](fediwiki/static/saitamaar.txt).
