# Fediwiki edit protocol

Status: draft, version 1, 2026-12-17. The server in this repository implements it. See
[DESIGN.md](DESIGN.md) for the reasons behind it. It's meant to become a Fediverse Enhancement Proposal (FEP) once two servers have
run it.

This describes how someone on one server proposes a change to a wiki page on another, and how the page's
home server answers. "MUST", "SHOULD" and "MAY" have their RFC 2119 meanings.

## 1. Overview

The examples use two servers. `a.net` is home to the subwiki `!baking@a.net`. Bob's account is on
`b.org`. The page is Bread, at revision 12.

```
 b.org (Bob)                                a.net (!baking)
     |                                          |
     |  Offer(Edit, based on revision 12)       |
     |----------------------------------------->|  check, then merge, hold or refuse
     |                                          |
     |  Accept            edit is live          |
     |  TentativeAccept   held for review       |
     |  Reject            refused, with reason  |
     |<-----------------------------------------|
     |                                          |
     |                                          |  Announce(Update(page)) to all followers
```

A held edit gets a second answer later: `Accept` or `Reject`.

The main rules:

- **Only the home server changes a page.** Everyone else proposes.
- **An edit is live only once the home server has sent `Accept`.** Until then the author's server shows it
  as pending.
- **An edit carries the full new text**, plus the revision it was based on. It's never a diff.
- **Only an `Offer` of an `Edit` can propose a change.** A `Create`, `Update` or reply from an ordinary
  account, such as one on Mastodon, never changes a page.

The activity types are all standard ActivityStreams ones. Only the `Edit` and `Revision` objects and a
few properties are new.

## 2. Names

New terms live in the namespace `https://fediwiki.net/ns#`. Every message uses this context, which the
later examples leave out:

```json
{
  "@context": [
    "https://www.w3.org/ns/activitystreams",
    "https://w3id.org/security/v1",
    {
      "fw": "https://fediwiki.net/ns#",
      "lemmy": "https://join-lemmy.org/ns#",
      "postingRestrictedToMods": "lemmy:postingRestrictedToMods",
      "commentsEnabled": "https://joinpeertube.org/ns#commentsEnabled",
      "license": {"@id": "https://schema.org/license", "@type": "@id"},
      "Edit": "fw:Edit",
      "Revision": "fw:Revision",
      "wikiProtocol": "fw:wikiProtocol",
      "editPolicy": "fw:editPolicy",
      "renamePolicy": "fw:renamePolicy",
      "maxSourceBytes": "fw:maxSourceBytes",
      "maxPictureBytes": "fw:maxPictureBytes",
      "pages": {"@id": "fw:pages", "@type": "@id"},
      "files": {"@id": "fw:files", "@type": "@id"},
      "page": {"@id": "fw:page", "@type": "@id"},
      "protected": "fw:protected",
      "templates": {"@id": "fw:templates", "@container": "@list"},
      "revisions": {"@id": "fw:revisions", "@type": "@id"},
      "currentRevision": {"@id": "fw:currentRevision", "@type": "@id"},
      "baseRevision": {"@id": "fw:baseRevision", "@type": "@id"},
      "previousRevision": {"@id": "fw:previousRevision", "@type": "@id"},
      "restoredFrom": {"@id": "fw:restoredFrom", "@type": "@id"},
      "revertTo": {"@id": "fw:revertTo", "@type": "@id"},
      "replaces": {"@id": "fw:replaces", "@type": "@id"},
      "edit": {"@id": "fw:edit", "@type": "@id"},
      "acceptedBy": {"@id": "fw:acceptedBy", "@type": "@id"},
      "revisionNumber": "fw:revisionNumber",
      "merged": "fw:merged",
      "sourceDigest": "fw:sourceDigest",
      "reason": "fw:reason",
      "wikiComment": "fw:wikiComment",
      "commentPolicy": "fw:commentPolicy",
      "anonymousEdits": "fw:anonymousEdits",
      "anonymous": "fw:anonymous",
      "accent": "fw:accent",
      "menu": "fw:menu",
      "css": "fw:css",
      "hidden": "fw:hidden",
      "minor": "fw:minor",
      "forkedFrom": {"@id": "fw:forkedFrom", "@type": "@id"},
      "forkedRevision": {"@id": "fw:forkedRevision", "@type": "@id"},
      "forks": {"@id": "fw:forks", "@type": "@id"},
      "wikiAddress": "fw:wikiAddress",
      "credit": "fw:credit",
      "uploader": "fw:uploader",
      "pictureDigest": "fw:pictureDigest",
      "oldTitles": "fw:oldTitles",
      "directory": {"@id": "fw:directory", "@type": "@id"},
      "pageCount": "fw:pageCount",
      "contentLanguage": "fw:contentLanguage",
      "movedTo": {"@id": "as:movedTo", "@type": "@id"},
      "alsoKnownAs": {"@id": "as:alsoKnownAs", "@type": "@id"}
    }
  ]
}
```

## 3. Objects

### Subwiki

A `Group` actor, as in FEP-1b12, with:

```json
{
  "id": "https://a.net/w/baking",
  "type": "Group",
  "preferredUsername": "baking",
  "name": "Baking",
  "inbox": "https://a.net/ap/w/baking/inbox",
  "outbox": "https://a.net/ap/w/baking/outbox",
  "followers": "https://a.net/ap/w/baking/followers",
  "endpoints": {"sharedInbox": "https://a.net/inbox"},
  "publicKey": {
    "id": "https://a.net/w/baking#main-key",
    "owner": "https://a.net/w/baking",
    "publicKeyPem": "-----BEGIN PUBLIC KEY-----..."
  },
  "postingRestrictedToMods": true,
  "wikiProtocol": 1,
  "editPolicy": "reviewNewcomers",
  "renamePolicy": "editors",
  "license": "https://creativecommons.org/licenses/by-sa/4.0/",
  "maxSourceBytes": 500000,
  "maxPictureBytes": 5000000,
  "pages": "https://a.net/ap/w/baking/pages",
  "files": "https://a.net/files/baking/",
  "commentPolicy": "wikis",
  "anonymousEdits": true,
  "accent": "teal",
  "menu": {"content": "### Start here\n- [[Bread]]\n", "mediaType": "text/markdown"},
  "css": "h1 { font-style: italic }\n",
  "icon": {"type": "Image", "mediaType": "image/png", "url": "https://a.net/logo/baking.png?v=5f0c"},
  "directory": "https://a.net/ap/directory"
}
```

- `wikiProtocol` says which version of this protocol the subwiki accepts. A server MUST NOT send an
  `Offer` to a Group without it, or with a version it doesn't know.
- `editPolicy` is `open`, `reviewNewcomers` or `approvedEditors`. It's a hint, so the editor can say
  "your edit will be reviewed". The home server's answer is what counts.
- `contentLanguage`, if there, is the language the subwiki is written in, such as `de`: a code from ISO 639-1.
- `renamePolicy` says who can give a page another title: `editors` (everyone who can edit), `trusted` (people with a
  role in the subwiki) or `moderators`. It's a hint too. An edit by someone else that changes the title is refused
  (`not-permitted`), so their editor SHOULD leave the title alone.
- `maxPictureBytes` is there if people on other servers can add pictures (section 18), and is the largest size it takes.
- `license` is the licence every edit is made under. It never changes.
- `pages` is an `OrderedCollection` of the subwiki's pages. Its items are short: `id`, `type`, `name`,
  `url`, `revisionNumber` and `updated`. With `?title=` added, it answers with the full page that has that
  title or used to have it, or with 404.
- `files` is where its pictures are. `[[File:loaf.jpg]]` in a page is `files` followed by `loaf.jpg`. It's also
  an `OrderedCollection` of them, as `Image` objects with `name`, `url`, `mediaType`, `credit` (who made it
  and its licence, in the uploader's words) and `uploader` (their name). `?width=600` after a picture's address asks for a copy at least that many pixels
  wide. A server may send the whole picture instead. A picture can be replaced by another with the same name, so
  receivers SHOULD ask again now and then.
- `directory` lists the server's subwikis (section 16). `movedTo` is there if the subwiki has moved (section 17).
- `anonymousEdits` is `true` if the subwiki takes anonymous edits (section 20). Without it, servers MUST NOT send any.
- `commentPolicy` says who may comment on talk pages (section 14). A subwiki without it has none.
- `accent`, `menu` and `icon` are how the subwiki looks: the colour of its links, a menu in wiki text, and
  its logo. All are optional. `accent` is `red`, `orange`, `gold`, `green`, `teal`, `blue`, `violet`, `pink`
  or `grey`. It's a name and not a colour code, so that each server can pick a shade its readers can read.
  Receivers MUST ignore names they don't know.
- `css` is an optional stylesheet for the subwiki's pages, at most 20,000 bytes. Class names differ between servers,
  so it's a hint. Receivers MUST NOT use one that can load anything from an address (`url()`, `src()`, `image()`,
  `image-set()`, `@import`, or any of them written with backslashes), since that could give away what's on a reader's page.
- A server's other addresses are its own business. Only these properties say where things are.

### Page

```json
{
  "id": "https://a.net/page/42",
  "type": "Article",
  "name": "Bread",
  "attributedTo": "https://a.net/u/wikibot",
  "audience": "https://a.net/w/baking",
  "to": ["https://a.net/w/baking", "https://www.w3.org/ns/activitystreams#Public"],
  "cc": ["https://a.net/ap/w/baking/followers"],
  "url": "https://a.net/w/baking/Bread",
  "content": "<p>Bread is baked dough.</p>\n<p>Bake for 30 minutes.</p>\n",
  "mediaType": "text/html",
  "source": {
    "content": "Bread is baked dough.\n\nBake for 30 minutes.\n",
    "mediaType": "text/markdown"
  },
  "license": "https://creativecommons.org/licenses/by-sa/4.0/",
  "currentRevision": {
    "id": "https://a.net/rev/1012",
    "type": "Revision",
    "page": "https://a.net/page/42",
    "audience": "https://a.net/w/baking",
    "revisionNumber": 12,
    "previousRevision": "https://a.net/rev/1011",
    "attributedTo": "https://a.net/u/carol",
    "acceptedBy": "https://a.net/w/baking",
    "edit": "https://a.net/edit/31b7",
    "merged": false,
    "name": "Bread",
    "sourceDigest": "sha-256:5282706a42f07dc9c7f0618719bd0967bb952ece0431b90ceb1e0fb019621ca8",
    "summary": "Shorter",
    "license": "https://creativecommons.org/licenses/by-sa/4.0/",
    "published": "2026-12-10T18:30:00Z"
  },
  "revisionNumber": 12,
  "revisions": "https://a.net/page/42/revisions",
  "protected": false,
  "replies": "https://a.net/page/42/comments",
  "forks": "https://a.net/page/42/forks",
  "commentsEnabled": false,
  "published": "2026-11-02T09:00:00Z",
  "updated": "2026-12-10T18:30:00Z"
}
```

- `id` never changes, whatever happens to the title. `url` follows the title.
- `nameMap`, if the subwiki says what language it's written in, has the title again under that language's code. Mastodon and
  other software may take a post's language from it.
- `attributedTo` is a bot account (a `Service`) on the home server, because a page has many authors, who are
  credited in its revisions. It isn't the subwiki, because some Fediverse software drops posts that aren't
  by an account. `audience` is what says which subwiki a page belongs to, and receivers MUST go by that.
- `currentRevision` is the current `Revision`, without its `source`, which is the page's. It MAY be just its
  `id`.
- `replies` is an `OrderedCollection` of the comments on its talk page (section 14). `commentsEnabled` is
  `true` only where replies from other software are shown there.
- `forks`, and in a fork `forkedFrom` and `forkedRevision`, are explained in section 15.
- `oldTitles` has the titles the page used to have that still lead to it. A moderator can remove one, so servers with
  copies MUST drop those that are no longer listed.
- `templates`, if there, lists the templates that the page uses, also those inside other templates (section 4). Each is
  an `Article` with its `id`, `name`, and the `id` of its `currentRevision`. A server with a copy of the page fetches
  those it doesn't have in that version. Receivers MUST check that each is the same subwiki's.
- `protected` is `true` if only moderators may edit the page. Like `editPolicy`, it's a hint.
- `source` is the page's real text. Servers SHOULD render it themselves, and MUST sanitise `content` if
  they show that instead.
- `revisions` is an `OrderedCollection` of `Revision` objects, newest first. They MAY leave out `source`,
  which is always there at a revision's own address. (FEP-bad1's `history` lists
  activities rather than versions, so it isn't used here.)

### Edit

What someone proposes. It lives on its author's server.

| Property | Required | Meaning |
|---|---|---|
| `id` | Yes | Unique, on the author's server. Also identifies the edit when it's resent |
| `type` | Yes | `Edit` |
| `attributedTo` | Yes | The author |
| `audience` | Yes | The subwiki |
| `page` | For existing pages | The page. Left out to propose a new one |
| `baseRevision` | For existing pages | The revision the author started from |
| `name` | Yes | The title. A different title from the base revision's is a rename |
| `source` | Yes | The full new text, as `text/markdown` |
| `sourceDigest` | Yes | Digest of that text (section 4) |
| `summary` | No | The author's plain-text note on what changed |
| `license` | Yes | The licence the author was shown and agreed to |
| `minor` | No | `true` if the author says it's only a small change, like a spelling mistake. Not for a new page |
| `revertTo` | No | The older revision this edit restores |
| `replaces` | No | The author's earlier refused edit that this one corrects |
| `published` | Yes | When it was made |

### Revision

What the home server accepted. It lives on the home server and never changes, except that a moderator can hide
what it says.

| Property | Meaning |
|---|---|
| `id`, `type` | `type` is `Revision` |
| `page`, `audience` | The page and the subwiki |
| `revisionNumber` | 1 for the first, then one more each time |
| `previousRevision` | The one before. Left out for revision 1 |
| `attributedTo` | Who wrote the edit |
| `acceptedBy` | The moderator who approved it, or the subwiki if it was accepted automatically |
| `edit` | The `id` of the author's `Edit` |
| `merged` | `true` if the home server combined the edit with others' changes |
| `name`, `source`, `sourceDigest`, `summary`, `license` | The resulting title and text, and the edit's summary and licence |
| `minor` | `true` if the edit had it |
| `restoredFrom` | If the subwiki was restored from a download, or the page is a fork: the original revision's `id`. Its credits are this server's word for it |
| `hidden` | `true` if a moderator hid what it says. `source` and `summary` are then left out, and `name` is the page's title now |
| `published` | When it was accepted |

## 4. Text and digests

- Text is UTF-8 with `\n` line endings. The author's server converts `\r\n` and `\r` before computing the
  digest. No other normalisation is done.
- It's Markdown as [CommonMark](https://spec.commonmark.org/) describes it, with tables, `~~strikethrough~~`, footnotes and
  what's below. HTML in it is shown as text. A single line ending inside a paragraph SHOULD be shown as a line break.
- `sourceDigest` is `sha-256:` and the lowercase hex SHA-256 of the text's bytes.
- A receiver MUST compute the digest itself, and refuse an edit with a wrong one (`invalid`).
- Wiki links stay in the text as written. `[[Bread]]` and `[[!baking/Bread]]` are resolved from the
  page's home server, wherever the page is read.
- A page titled `Category:Bread` is the text about that category. The categories it's in are the ones this category is
  inside. It keeps its title, and no other page can take one like it: an edit that tries is refused (`not-permitted`).
- A page titled `File:loaf.jpg` is the text about that picture, and its talk page is where people talk about it. It keeps
  its title, and no other page can take one like it (`not-permitted`). Spaces in the name are underscores. A new one is
  refused if the subwiki has no such picture. Its `Category:` lines put the picture in those categories. Its text can be empty, if someone started its talk page before anyone described it.
- A page titled `Template:Bread` is a template: other pages of the same subwiki show its text where they say `{{Bread}}`
  or `{{Bread|topic=baking|230}}`.
  - Its blanks are written `{{{topic}}}`, `{{{1}}}`, or with a default `{{{topic|words}}}`. `{{PAGENAME}}` is the title
    of the page that shows it. A line with only `{{end}}` ends what other pages show.
  - In an `infobox` or `navbox`, a line that empty blanks leave without a value is left out.
  - A template can use others. Servers MUST limit how deep and how many, and MUST stop at one that shows itself.
  - A template's `Category:` lines count for the pages that show it.
  - The `content` of a page has its templates filled in, for software that isn't a wiki. The `source` doesn't.
  - An `Article` that's a template isn't addressed to the public, as it's nothing to read by itself.
  - A page can't become a template, or stop being one (`not-permitted`).
- Blocks of code named `infobox`, `navbox` and `gallery`, and formulas between dollar signs, are ordinary text to the protocol. A server
  that doesn't know them shows them as they were written.

## 5. Proposing an edit

Bob changes the first line. b.org sends this to the subwiki's inbox, signed with Bob's key:

```json
{
  "id": "https://b.org/activities/offer/7f3a",
  "type": "Offer",
  "actor": "https://b.org/u/bob",
  "to": ["https://a.net/w/baking"],
  "target": "https://a.net/w/baking",
  "published": "2026-12-16T10:00:00Z",
  "object": {
    "id": "https://b.org/edit/7f3a",
    "type": "Edit",
    "attributedTo": "https://b.org/u/bob",
    "audience": "https://a.net/w/baking",
    "page": "https://a.net/page/42",
    "baseRevision": "https://a.net/rev/1012",
    "name": "Bread",
    "source": {
      "content": "Bread is baked dough made from flour and water.\n\nBake for 30 minutes.\n",
      "mediaType": "text/markdown"
    },
    "sourceDigest": "sha-256:a37452a6a86b5249b8f99cef52004c885252cb53276eab3683e1882e117f9e13",
    "summary": "Say what dough is made of",
    "license": "https://creativecommons.org/licenses/by-sa/4.0/",
    "published": "2026-12-16T10:00:00Z"
  }
}
```

The `Offer` is addressed only to the subwiki. A proposed text isn't public unless it's accepted.

**A new page** is the same with no `page` or `baseRevision`. If the title is taken, the answer is
`title-taken`.

**A revert** is an ordinary edit with the older revision's text, the current revision as `baseRevision`,
and `revertTo`. It adds a revision and never removes one.

### What the home server does

In this order:

1. Verify the sender (section 9). On failure, answer with an HTTP error and nothing else.
2. If this `Edit` has been seen before, send the same answer again and stop (section 8).
3. Check that the message is complete, the digest matches and the size is allowed.
4. Check that the licence matches the subwiki's, and that Bob may edit this page.
5. If the edit needs review, store it and answer `TentativeAccept`. Stop.
6. Apply it (below).

Local edits MUST go through the same steps from 3 on.

### Applying an edit

Edits to one page are applied strictly one at a time.

1. If `baseRevision` is the current revision, the edit becomes the new revision as it is.
2. Otherwise, do a three-way merge by line, of the base, the current revision and the edit:
   - If the two sides changed separate parts, the result is the new revision, with `merged: true`.
   - If they changed the same or neighbouring lines differently, answer `conflict`.
   - The title is merged the same way, as a single line.
3. If the result is the same as the current revision, make no new revision, and answer `Accept` with the
   current one.

Only the home server merges, so servers needn't use identical merge code.

## 6. Answers

Each is sent by the subwiki to the author's inbox, signed with the subwiki's key. `object` is the `Offer`'s
`id`.

### Accepted

`result` holds the new revision in full. Here Carol had meanwhile changed the baking time in revision 13,
so the edit was merged:

```json
{
  "id": "https://a.net/activities/accept/91c2",
  "type": "Accept",
  "actor": "https://a.net/w/baking",
  "to": ["https://b.org/u/bob"],
  "object": "https://b.org/activities/offer/7f3a",
  "result": {
    "id": "https://a.net/rev/1014",
    "type": "Revision",
    "page": "https://a.net/page/42",
    "audience": "https://a.net/w/baking",
    "revisionNumber": 14,
    "previousRevision": "https://a.net/rev/1013",
    "attributedTo": "https://b.org/u/bob",
    "acceptedBy": "https://a.net/w/baking",
    "edit": "https://b.org/edit/7f3a",
    "merged": true,
    "name": "Bread",
    "source": {
      "content": "Bread is baked dough made from flour and water.\n\nBake for 35 minutes.\n",
      "mediaType": "text/markdown"
    },
    "sourceDigest": "sha-256:8a172df3c1ffdbc2452f9d1bb12271822371822dd85c9ac45593d173d13815bf",
    "summary": "Say what dough is made of",
    "license": "https://creativecommons.org/licenses/by-sa/4.0/",
    "published": "2026-12-16T10:00:02Z"
  }
}
```

After this, b.org MUST make the `Edit` publicly fetchable at its `id`, so others can check who wrote it
(section 9).

### Held

```json
{
  "id": "https://a.net/activities/hold/91c3",
  "type": "TentativeAccept",
  "actor": "https://a.net/w/baking",
  "to": ["https://b.org/u/bob"],
  "object": "https://b.org/activities/offer/7f3a",
  "summary": "Your first edits here are reviewed by a moderator."
}
```

Later a moderator decides:

- **Approve:** the home server checks again that Bob may edit, applies the edit to the page *as it is
  now*, and sends `Accept`, with the moderator as `acceptedBy`. If the page has changed too much, the
  answer is `Reject` with `conflict`.
- **Reject:** the home server sends `Reject` with `rejected-by-moderator`, and the moderator's note in
  `summary` if there is one.

Bob can withdraw a held edit. b.org sends the subwiki an `Undo` of the `Offer`, and the home server drops
the edit. An `Undo` of an edit already accepted has no effect; that takes a revert.

### Refused

```json
{
  "id": "https://a.net/activities/reject/91c4",
  "type": "Reject",
  "actor": "https://a.net/w/baking",
  "to": ["https://b.org/u/bob"],
  "object": "https://b.org/activities/offer/7f3a",
  "reason": "conflict",
  "summary": "Someone else changed the same lines.",
  "currentRevision": {
    "id": "https://a.net/rev/1013",
    "type": "Revision",
    "page": "https://a.net/page/42",
    "audience": "https://a.net/w/baking",
    "revisionNumber": 13,
    "previousRevision": "https://a.net/rev/1012",
    "attributedTo": "https://a.net/u/carol",
    "acceptedBy": "https://a.net/w/baking",
    "edit": "https://a.net/edit/55d0",
    "merged": false,
    "name": "Bread",
    "source": {
      "content": "Bread is dough that has been baked.\n\nBake for 30 minutes.\n",
      "mediaType": "text/markdown"
    },
    "sourceDigest": "sha-256:89e82946bb85c306763de3d68a0263420765a60289432adc964ad04513a0505c",
    "summary": "Reword",
    "license": "https://creativecommons.org/licenses/by-sa/4.0/",
    "published": "2026-12-16T09:58:00Z"
  }
}
```

`reason` is for software and `summary` is for people. A server that doesn't know a reason treats it as a
plain refusal and shows `summary`.

| Reason | Meaning |
|---|---|
| `conflict` | Others changed the same lines. MUST include `currentRevision` in full |
| `not-permitted` | The author isn't allowed to edit here |
| `banned` | The author is banned from this subwiki or server |
| `protected` | The page is protected |
| `rejected-by-moderator` | A moderator turned down a held edit |
| `license-mismatch` | The subwiki's licence isn't the one the author agreed to |
| `title-taken` | Another page has this title |
| `page-deleted` | The page is gone |
| `unknown-base` | `baseRevision` isn't a revision of this page |
| `too-large` | The text is over `maxSourceBytes` |
| `rate-limited` | Too many edits in a short time |
| `expired` | The edit was made too long ago (section 8) |
| `invalid` | The message is malformed, or the digest is wrong |

A `Reject` is final for that `Edit`. The author's server MUST keep the text so nothing is lost. To try
again, it sends a new `Offer` of a new `Edit`, with `replaces` naming the old one. After a conflict, the
new `baseRevision` is the `currentRevision` from the refusal.

## 7. Telling followers

For each new revision, the subwiki sends its followers an `Announce` of an `Update` of the page. The
subwiki is the actor of the `Announce`, and the page's `attributedTo` is the actor of the `Update`:

```json
{
  "id": "https://a.net/activities/announce/91c5",
  "type": "Announce",
  "actor": "https://a.net/w/baking",
  "to": ["https://www.w3.org/ns/activitystreams#Public"],
  "cc": ["https://a.net/ap/w/baking/followers"],
  "object": {
    "id": "https://a.net/activities/update/91c5",
    "type": "Update",
    "actor": "https://a.net/u/wikibot",
    "to": ["https://www.w3.org/ns/activitystreams#Public"],
    "cc": ["https://a.net/ap/w/baking/followers"],
    "audience": "https://a.net/w/baking",
    "object": {
      "id": "https://a.net/page/42",
      "type": "Article",
      "name": "Bread",
      "attributedTo": "https://a.net/u/wikibot",
      "audience": "https://a.net/w/baking",
      "to": ["https://www.w3.org/ns/activitystreams#Public"],
      "cc": ["https://a.net/ap/w/baking/followers"],
      "url": "https://a.net/w/baking/Bread",
      "content": "<p>Bread is baked dough made from flour and water.</p>\n<p>Bake for 35 minutes.</p>\n",
      "mediaType": "text/html",
      "source": {
        "content": "Bread is baked dough made from flour and water.\n\nBake for 35 minutes.\n",
        "mediaType": "text/markdown"
      },
      "license": "https://creativecommons.org/licenses/by-sa/4.0/",
      "currentRevision": {
        "id": "https://a.net/rev/1014",
        "type": "Revision",
        "page": "https://a.net/page/42",
        "audience": "https://a.net/w/baking",
        "revisionNumber": 14,
        "previousRevision": "https://a.net/rev/1013",
        "attributedTo": "https://b.org/u/bob",
        "acceptedBy": "https://a.net/w/baking",
        "edit": "https://b.org/edit/7f3a",
        "merged": true,
        "name": "Bread",
        "sourceDigest": "sha-256:8a172df3c1ffdbc2452f9d1bb12271822371822dd85c9ac45593d173d13815bf",
        "summary": "Say what dough is made of",
        "license": "https://creativecommons.org/licenses/by-sa/4.0/",
        "published": "2026-12-16T10:00:02Z"
      },
      "revisionNumber": 14,
      "revisions": "https://a.net/page/42/revisions",
      "protected": false,
      "replies": "https://a.net/page/42/comments",
      "forks": "https://a.net/page/42/forks",
      "commentsEnabled": false,
      "published": "2026-11-02T09:00:00Z",
      "updated": "2026-12-16T10:00:02Z"
    }
  }
}
```

- A new page is an `Announce` of a `Create` instead. The subwiki also sends a plain `Announce` of its `id`,
  for software that only understands that form. Fediwiki servers ignore it.
- Protecting a page is an `Update` with the same `revisionNumber`. A rename is an `Update` with a new `name`.
- A deleted page is an `Announce` of a `Delete` of its `id`. Servers that keep copies MUST stop showing it.
  If it's brought back, that's an `Update`.
- When a moderator hides a revision, the subwiki announces a `Delete` of the revision's `id`, and also sends it
  to its author's server. Servers with copies MUST erase its text and summary, and keep the rest. The author's
  server MUST stop serving the `Edit` it came from. If it's shown again, that's an `Update` of the whole
  `Revision`. The current revision can't be hidden. For both, the subwiki is the inner actor.
- A change to the subwiki itself is an `Announce` of an `Update` of the `Group`, and its end an `Announce`
  of a `Delete` of it. For both, the subwiki is the inner actor too.
- Held and refused edits are never announced.
- Messages can arrive late or out of order. A receiver MUST ignore a page whose `revisionNumber` is lower
  than the one it has, and SHOULD fetch `revisions` if it finds a gap.

## 8. Retries and duplicates

Messages can be lost or delivered twice, so repeating one must be harmless.

**The author's server**
- Retries delivery with growing delays if the home server is unreachable or answers with HTTP 429 or a 5xx
  error.
- If delivery worked but no answer has come after an hour, sends the *same* `Offer` again, with the same
  `id`s, and then less and less often.
- Gives up after 7 days without an answer, tells the author, and keeps the text.

**The home server**
- Identifies an edit by its `Edit`'s `id`, and sends the same answer whenever it comes again. A repeated
  `Offer` never makes a second revision.
- Keeps the first version if the same `id` comes back with different contents.
- Remembers accepted edits for good, held ones until they're decided, and refused or withdrawn ones for at
  least 60 days after that.
- Refuses with `expired` an edit it hasn't seen before whose `published` date is over 30 days old. An edit
  it has forgotten therefore can't be replayed.

A late answer still counts, even after the author's server has given up.

## 9. Security

**Who sent it.** Requests carry HTTP Signatures, as elsewhere on the Fediverse. The receiver MUST check that:

- for an `Offer` or its `Undo`, the signer, the `actor` and the `Edit`'s `attributedTo` are the same
  person, and the `id`s of the `Offer` and the `Edit` are on that person's server;
- for an answer, the signer and the `actor` are the subwiki that this `Offer` was sent to;
- for an `Announce`, the signer and the outer `actor` are the subwiki, and the page and its revision are on
  the subwiki's server and name it as their `audience`.

Nothing is accepted on the strength of a name or address written inside a message.

**Who wrote it.** A third server, c.org, only has a.net's word that Bob wrote revision 14. To check, it
fetches the `Edit` from b.org and confirms that it names Bob, the same subwiki and the same page (a new
page's `Edit` names none). If `merged` is false, the digests must match too. If `merged` is true, the text
legitimately differs, so c.org can only confirm that Bob made that edit. A failed check SHOULD be shown as
"author not confirmed". Signing the `Edit` itself (FEP-8b32) would avoid the fetch, and may come in a later
version.

**What's in it.** Text from other servers is untrusted. Servers MUST sanitise what they render, limit
message sizes, and refuse to fetch private network addresses.

**What it reveals.** A proposed edit is seen by both servers' admins and the subwiki's moderators.

## 10. Versions

`wikiProtocol` is a whole number. It goes up only for changes that would make an older server do the wrong
thing. New optional properties and refusal reasons don't raise it. Receivers MUST ignore properties they
don't know.

## 11. Not covered yet

- Moderating from another server. In version 1, moderators act on the subwiki's home server.
- How a subwiki is moved to another server. Section 17 only says how others are told.

## 12. Still to test or settle

1. **Other software.** Crediting pages to a bot follows from reading Fedibbs's code. Following a subwiki
   from real Fedibbs, Lemmy and Mastodon servers hasn't been tried yet.
2. **Merge strictness.** Treating neighbouring lines as a conflict is cautious. It could frustrate people
   on pages with long lists or tables.
3. **Paragraphs as single lines.** Markdown paragraphs are often one long line, so two people changing
   different sentences in it would conflict. A word-level merge could come later without changing this
   protocol.
4. **The namespace address.** `https://fediwiki.net/ns#` can't change once servers use it.

## 13. Test cases

`tests/test_federation.py` runs these between two real servers.

1. An edit on the current revision is accepted unchanged.
2. An edit on an older revision, with separate changes, is merged.
3. An edit to the same lines is refused as a conflict, then fixed, resent and accepted.
4. A newcomer's edit is held, then approved.
5. A newcomer's edit is held, then rejected with a note.
6. A held edit conflicts by the time it's approved.
7. A held edit is withdrawn.
8. The same `Offer` sent three times makes one revision and gets the same answer each time.
9. The home server is down when the edit is sent, then comes back.
10. The answer is lost, and resending the `Offer` recovers it.
11. A new page whose title is taken is refused.
12. A banned editor is refused.
13. A revert adds a new revision with the old text.
14. An `Offer` signed by someone other than the author is ignored.
15. An `Accept` from any other subwiki is ignored.
16. An `Update` or reply from a Mastodon-style account changes no page.
17. Announcements that arrive out of order leave the newest revision showing.
18. A wrong digest is refused.
19. A comment from another server is shown there and on every server that follows the subwiki, and so is a
    reply to it.
20. A newcomer's comment is held, then approved or turned down.
21. A comment sent twice is shown once. One whose author is wrong, or which is signed by someone else, isn't
    shown.
22. A comment removed by its author, or by a moderator, goes everywhere.
23. A public reply from other software is shown only where the subwiki allows it. A private one never is.
24. A page is forked on another server with its text, pictures, credits and history. A hidden revision's text
    isn't copied.
25. The original's moderator lists the fork, and every server then shows it. An `Offer` of a fork on someone
    else's server is ignored.
26. A hidden revision's text goes from every server that has it, and comes back if it's shown again.
27. Servers show each other's directories.
28. A `Move` is followed only if the new subwiki names the old one.
29. An edit marked `minor` is marked so in its revision, on every server. A category's text can be read and edited from
    another server.
30. A page shows its pictures in the size it asks for, on every server. When one is replaced, others show the new one.
31. An old title that a moderator removes stops leading to the page on every server. Someone who may not rename a page
    can't do it from another server either.
32. Someone adds a picture from another server, also while the subwiki's server is down. A name that's in use, a picture
    replaced by someone else, and a newcomer's picture are refused.
33. An offered picture is refused if it's on another server than its author, if it isn't what its digest says, or if it
    can't be read. Nothing is fetched from an address on another server.
34. A private message and its answer arrive, also after the other server was down. Nobody else can fetch them. One to
    someone who has blocked the sender is refused, and the sender sees that it wasn't delivered.
35. Private posts from other software arrive as messages, and can be changed or taken back by their author only. Posts to
    everyone or to followers don't. People can refuse messages from those they haven't written to.
36. A changed name or description goes to the servers of people someone has written with.

## 14. Talk pages

Each page has a talk page, with topics and replies to them. A comment takes the same path as an edit: its
author's server sends it to the subwiki, whose answer decides.

```json
{
  "id": "https://b.org/activities/create/c81d",
  "type": "Create",
  "actor": "https://b.org/u/bob",
  "to": ["https://a.net/w/baking", "https://www.w3.org/ns/activitystreams#Public"],
  "cc": ["https://a.net/ap/w/baking/followers"],
  "audience": "https://a.net/w/baking",
  "object": {
    "id": "https://b.org/comment/c81d",
    "type": "Note",
    "wikiComment": true,
    "attributedTo": "https://b.org/u/bob",
    "audience": "https://a.net/w/baking",
    "page": "https://a.net/page/42",
    "inReplyTo": "https://a.net/page/42",
    "to": ["https://a.net/w/baking", "https://www.w3.org/ns/activitystreams#Public"],
    "cc": ["https://a.net/ap/w/baking/followers"],
    "name": "How long to bake?",
    "content": "<p>35 minutes seems long.</p>\n",
    "mediaType": "text/html",
    "source": {"content": "35 minutes seems long.\n", "mediaType": "text/markdown"},
    "license": "https://creativecommons.org/licenses/by-sa/4.0/",
    "published": "2026-12-17T10:00:00Z"
  }
}
```

- A topic has a `name`, and its `inReplyTo` is the page. A reply has no `name`, and its `inReplyTo` is the
  topic. There are no replies to replies.
- `wikiComment` is `true` on comments made with wiki software.
- The home server answers with `Accept`, `TentativeAccept` or `Reject`, as for an edit (section 6). Their
  `object` is the `id` of the `Create`. Reasons for refusing are the ones in section 6 that fit, and
  `topic-gone`: the topic has been removed.
- `commentPolicy` is `wikis` if only comments like this one are taken, or `anyone` if replies from other
  software are too.
- Repeating, resending, giving up and `expired` work as in section 8, and so do the checks on who sent it, in
  section 9.

**Telling followers.** Each comment that's shown is sent as an `Announce` of its `Create`. The page's
`replies` has every comment now shown, in full and oldest first. Servers with copies SHOULD read it when
someone opens the talk page and nothing has kept it up to date, and then drop what's no longer in it.

**Removing one.** Its author's server sends the subwiki a `Delete` of the comment's `id`. A moderator can
also remove it. Either way the subwiki sends an `Announce` of a `Delete`, with the comment's author as its inner `actor`
(Lemmy needs a person there) or, for a reply from other software, the subwiki. It goes to the author's server too, and
servers with copies MUST stop showing it. Replies to a removed topic stay. Comments can't be changed, only
removed.

**Replies from other software.** Where the policy is `anyone`, a `Create` of a `Note` without `wikiComment`
is taken if its `inReplyTo` is a page or comment of the subwiki. It MUST be addressed to the public, so that
nothing said in private is published, and its `id` MUST be on its author's server. It's shown as plain text.
One that replies to a reply is put in the same topic. In the `replies` and in announcements, it has
`"wikiComment": false`. It gets no answer, because the other software wouldn't expect one. If its author's
account is deleted, the subwiki removes it.

Mastodon and others ignore activities inside an `Announce`. So when a comment in a topic with such replies is shown, its
author's server SHOULD also send the `Create` itself to the people who wrote them. They're added to the `Note`'s
`cc`, and to its `tag` as a `Mention` each. If the comment is removed, the same people are sent a `Delete`.

**Mentions.** `@ann@a.net` in a comment's text means that person, and `@ann` the one of that name on the server of the
comment's author, wherever it's read. The `Note` SHOULD name them in its `cc` and `tag`, as above. The subwiki's server SHOULD
also send the `Announce` to their servers, even if those don't follow the subwiki. A server that gets one that mentions
someone of its own, about a page it has no copy of, MAY fetch the page. It tells the person once the comment is shown. How many
people one comment can alert is up to each server; Fediwiki stops at 10.

**Who wrote it.** Servers with copies check a comment as they do a revision: they fetch it from its author's
server and confirm the author, what it replies to, and, for comments made with wiki software, the text.

## 15. Forks

Anyone can copy a page into another subwiki, where it goes its own way. The copy is an ordinary page there, with
its own `id` and revisions. In this example Bob forks Bread into `!pizza@b.org`. The fork has two more properties:

```json
{
  "forkedFrom": {
    "id": "https://a.net/page/42",
    "type": "Article",
    "name": "Bread",
    "wikiAddress": "!baking@a.net",
    "revisionNumber": 14
  },
  "forkedRevision": "https://a.net/rev/1014"
}
```

- They MUST stay for as long as the fork exists, and servers MUST show where a fork came from.
- The licence has to allow it. A fork into a subwiki with another licence MUST be refused, unless the original's
  licence lets its text be shared under that one.
- The fork SHOULD take the original's revisions along. Each copy gets a new `id`, keeps its author, date and
  summary, and has `restoredFrom`. The fork itself is the next revision.
- Links to a subwiki by its short name, such as `[[!baking/Yeast]]`, are given their full address in the copy,
  since they'd mean something else there.

**Telling the original.** The forker's server sends the original's subwiki an `Offer` of the fork:

```json
{
  "id": "https://b.org/activities/offer/f0c2",
  "type": "Offer",
  "actor": "https://b.org/u/bob",
  "to": ["https://a.net/w/baking"],
  "target": "https://a.net/w/baking",
  "object": {
    "id": "https://b.org/page/7",
    "type": "Article",
    "name": "Bread",
    "audience": "https://b.org/w/pizza",
    "wikiAddress": "!pizza@b.org",
    "forkedFrom": {"id": "https://a.net/page/42"}
  }
}
```

The fork MUST be on the same server as the person offering it. There's no answer. The subwiki decides whether to
list it, and SHOULD let a moderator look first if it would hold that person's edits. A page's `forks` is an
`OrderedCollection` of those it lists, each with `id`, `type`, `name` and `wikiAddress`.

## 16. Directory

A server's `directory` is an `OrderedCollection` of the subwikis it wants found. Each is short:

```json
{
  "id": "https://a.net/w/baking",
  "type": "Group",
  "preferredUsername": "baking",
  "name": "Baking",
  "summary": "Bread and cakes",
  "url": "https://a.net/w/baking",
  "pageCount": 112,
  "updated": "2026-12-16T10:00:02Z"
}
```

It leaves out subwikis whose moderators don't want them listed, and SHOULD leave out those with nothing in them
yet. Receivers MUST ignore items that aren't on the directory's own server. Once a day is often enough to ask.

## 17. Moving

When a subwiki has moved, the old one says so to its followers:

```json
{
  "id": "https://a.net/activities/move/91d0",
  "type": "Move",
  "actor": "https://a.net/w/baking",
  "object": "https://a.net/w/baking",
  "target": "https://c.org/w/baking",
  "to": ["https://a.net/ap/w/baking/followers"]
}
```

- The old subwiki's `Group` then has `movedTo`, with the new one's `id`. The new one's has `alsoKnownAs`, with the
  old one's.
- A receiver MUST fetch the new `Group` and do nothing unless its `alsoKnownAs` names the old one. Otherwise
  a subwiki could send its followers to one that never agreed.
- It then SHOULD make its people who follow the old one follow the new one, and MUST stop sending edits to the
  old one. It SHOULD keep showing the pages it has, with a link to the new place.
- How the pages themselves get to the new server isn't settled yet. Fediwiki understands this message but
  doesn't send it.

## 18. Adding pictures

Someone can add a picture to a subwiki on another server if the subwiki has `maxPictureBytes`. Their server keeps the
picture and sends the subwiki an `Offer` of it:

```json
{
  "id": "https://b.org/activities/offer/p51c",
  "type": "Offer",
  "actor": "https://b.org/u/bob",
  "to": ["https://a.net/w/baking"],
  "target": "https://a.net/w/baking",
  "object": {
    "id": "https://b.org/picture/p51c",
    "type": "Image",
    "attributedTo": "https://b.org/u/bob",
    "audience": "https://a.net/w/baking",
    "name": "rolls.jpg",
    "url": "https://b.org/picture/p51c",
    "mediaType": "image/jpeg",
    "pictureDigest": "sha-256:5f70bf18a086007016e948b04aed3b82103a36bea41755b6cddfaf10ace3c6ef",
    "credit": "Bob, CC BY-SA 4.0",
    "published": "2026-12-17T10:00:00Z"
  }
}
```

- `id` and `url` MUST be on the author's server. `url` is where the subwiki's server fetches the picture. It only has to
  work until there's an answer, and SHOULD be hard to guess.
- `pictureDigest` is `sha-256:` and the lowercase hex SHA-256 of the file. The receiver MUST check it.
- `credit` says who made the picture and why it can be shared. It's required.
- `replaces` is there if the picture takes the place of another: that one's address (`files` followed by its name).
  If `pictureDigest` is that of the picture it replaces, only the credit changes. The same people may do that.
- The home server applies the same rules as to its own people, before it fetches anything. It SHOULD save the
  picture again without the details hidden in it, whatever the author's server did.
- The answer is an `Accept`, whose `result` is the `Image` as the subwiki now lists it, or a `Reject` with a `reason`.
  Both have the `id` of the `Offer` as their `object`. The name in the `result` can differ from the one that was offered.
- The reasons are `not-permitted`, `banned`, `rate-limited`, `expired` and `invalid`, as in section 6, and two more:
  `name-taken`, and `unavailable`, if the picture couldn't be fetched.
- Repeating, resending and giving up work as in section 8, and the checks on who sent it as in section 9.
- Followers aren't told. A picture is news once a page shows it.

## 19. People's pages and private messages

Neither needs anything new: both work with Mastodon and other software.

**Descriptions.** A person's `summary` is what they say about themselves, as HTML. When they change it or their name,
their server sends an `Update` of the person to the servers of the people they've written with and of the subwikis they
follow. A receiver MUST check that the person signed it.

**Messages.** A private message is a `Create` of a `Note`, sent to the other person's own inbox:

```json
{
  "id": "https://b.org/activities/create/m7aa",
  "type": "Create",
  "actor": "https://b.org/u/bob",
  "to": ["https://a.net/u/ann"],
  "object": {
    "id": "https://b.org/message/m7aa",
    "type": "Note",
    "attributedTo": "https://b.org/u/bob",
    "to": ["https://a.net/u/ann"],
    "tag": [{"type": "Mention", "href": "https://a.net/u/ann", "name": "@ann@a.net"}],
    "inReplyTo": "https://a.net/message/k20d",
    "content": "<p><a href=\"https://a.net/u/ann\" class=\"u-url mention\">@ann</a> Thanks!</p>",
    "mediaType": "text/html",
    "source": {"content": "Thanks!", "mediaType": "text/plain"},
    "published": "2026-12-17T10:00:00Z"
  }
}
```

- A `Note` is a message if it names someone here in `to` or `cc`, and isn't addressed to the public or to a collection
  of followers. `wikiComment` MUST NOT be `true`. Other posts MUST NOT be shown as messages, nor messages as comments.
- The `Note` MUST be on its author's server, and signed by its author.
- `source` as `text/plain` is what was written. Without it, the receiver takes the words from `content` and leaves out
  the names at its start.
- `inReplyTo` is the message before it, if there is one. It lets other software show them together.
- A message's `id` MUST NOT give away what it says. Fediwiki answers with 404, or asks people to log in.
- Lemmy takes a message only as a `ChatMessage`, and answers a `Note` with 400. The sender SHOULD then send it again with
  that `type`, the same `id`, and `source` as `text/markdown`. Receivers MUST accept both types.
- A receiver that won't take a message answers the request with 403. It doesn't say whether the sender is blocked.
- Its author can change a message with an `Update` of the `Note`, or take it back with a `Delete`. Receivers SHOULD
  mark one that was changed.
- Messages aren't encrypted. Servers SHOULD say so where people write them, and SHOULD delete their own copy of
  the delivery once it has arrived.

## 20. Anonymous edits

Someone can edit without their name being told to other servers. Each server has one account for all such edits: a
`Service` with `"anonymous": true`, such as `https://b.org/u/anonymous`. It's an ordinary actor with a key and an inbox.

- An anonymous edit is proposed and answered as in sections 5 and 6, with this account as the `actor`, the signer and the
  `attributedTo`. Its revision is credited to the account, and section 9's check of who wrote it works as for anyone else.
- The author's server MUST NOT give away who it was. Everything it sends or serves about the edit names the shared account,
  and it MUST leave out `replaces` if the older edit was made under a name.
- It MUST keep a record of who made each one, so that its admins can act on a complaint, and SHOULD limit how many one person
  can send, as the home server can't tell them apart.
- A home server that takes them MUST hold every edit from such an account for a moderator (`TentativeAccept`), whatever the
  `editPolicy`, and however many it has accepted before: someone it has banned may be behind it. It can ban the account,
  which bans every anonymous editor on that server.
- If the subwiki doesn't take them, the answer is `not-permitted`.
