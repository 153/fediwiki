# Fediwiki design

Status: 2026-12-17. Stages 1 to 4 are built, and part of stage 5 (section 12). Section 14 lists where they differ from
this document.

Fediwiki is a wiki server that federates over ActivityPub, as [Fedibbs](https://fedibbs.net) is a
forum server that does. A server hosts many **subwikis**. Anyone on the network can read them and,
where a subwiki allows it, edit them with the account they already have on their own Fediwiki server.
The flagship server will be [fediwiki.net](https://fediwiki.net).

> Start a wiki in a minute. Anyone on the network can read it and contribute. If you ever dislike
> your host, take it with you.

Each section below is marked **Decided** (agreed) or **Proposed** (a working default, open to change).

## 1. Principles (Decided)

1. **ActivityPub is central.** Federation is in the first version, not added later.
2. **Starting a subwiki is as easy as starting a subforum on Fedibbs.**
3. **Linking and forking are separate tools.** A link says "read theirs"; a fork says "here's ours".
   Forking is always a person's deliberate choice.
4. **Wikis are edited with wiki software.** People on other Fediverse software can follow
   subwikis, but what they can contribute from there is limited and never includes editing.

Also proposed: communities can leave. The host doesn't own a community's content, and Fediwiki should
be pleasant to use even on a server with no others around.

## 2. Terms

| Term | Meaning |
|---|---|
| **Server** | One Fediwiki installation, at one domain |
| **Subwiki** | One wiki on a server, with its own pages, moderators and rules |
| **Page** | One article in a subwiki |
| **Revision** | One accepted version of a page |
| **Home server** | The server a subwiki lives on. It decides which edits are accepted, and in what order |
| **Copy** | Another server's readable copy of a page. Not a fork |
| **Fork** | A new, independent page started from a revision of another |

We avoid "namespace": in MediaWiki that means a division inside one wiki (`Talk:`, `User:`).

## 3. Subwikis and addresses

**Decided**

- A server hosts many subwikis, each addressed as `!name@server`, like a Fedibbs subforum.
- Any member can create one. It exists at once, and its creator becomes its moderator.

**Proposed**

- Servers never merge subwikis. `!baking@a.net` and `!baking@b.org` are unrelated.
- People follow subwikis, not servers.
- Users and subwikis share one pool of names, because WebFinger ignores the `@` or `!` in front. Names
  can't be changed, and a deleted one is never reused. Fedibbs does the same.
- Subwikis are flat. Any grouping is for display only.
- A server may choose a main subwiki to show on its front page.
- There is a daily limit on new subwikis per member. Admins can require approval; it's off by default.
- Each subwiki has a front page, logo, accent colour and sidebar menu. They show on every server it's read from.
  The colour is one of nine, each with a light and a dark shade that can be read in every theme. Readers who chose
  high contrast keep it.
- A subwiki's moderators can add CSS of their own, which travels with it too. It can't load anything, so it can't tell
  other servers about readers. It's left out for readers who chose high contrast, and on the subwiki's settings page, so
  that CSS that hides everything can be taken out again.
- If a subwiki's moderators have been away for 60 days, an active editor can ask an admin to take over.
- Empty subwikis are left out of the directory.

## 4. Pages and links

**Decided:** there is one general way to link to any page on the network.

**Proposed syntax**

| Written in a page | Means |
|---|---|
| `[[Bread]]` | Bread, in this subwiki |
| `[[!baking/Bread]]` | Bread, in another subwiki on this page's home server |
| `[[!baking@b.org/Bread]]` | Bread, in a subwiki on another server |
| `[[!baking@b.org/Bread\|their guide]]` | The same, with custom text |

The first `/` after the subwiki separates it from the title, so titles can contain `/` and `:`.

**Proposed rules**

- Short links resolve from the page's **home server**, not the reader's. A copy must link to the same
  places as the original.
- Each page has a permanent ID. Titles are labels, so a rename leaves a redirect and breaks nothing.
  Links remember the target's ID as well as its title.
- A link opens the page on the reader's own server, fetching a copy if needed. If the home server is
  down, the last copy is shown with its date.
- Typing `[[` suggests known pages. A pasted page address becomes a wiki link.
- Pages are written in Markdown with wiki links, categories (a line such as `Category: History`) and redirects.
  Infoboxes, navboxes and galleries are blocks with a name and one fact, group or picture on each line, so anyone can
  read and change them, and software that doesn't know them shows the text.
- **Templates** are pages whose text others show: `{{Bread}}` shows `Template:Bread`. They have blanks to fill in, and
  nothing else: no conditions, sums or programs, which make MediaWiki's hard to read. A template's text is read by
  itself, so a mistake in it can't break the rest of a page. Moderators start them and they're locked, because one
  bad edit would show on every page that uses it.
- A category can have a text of its own, on a page called `Category:History`. A category line in that text puts the category
  inside another.
- Formulas are written in LaTeX and sent to the browser as MathML. Code is coloured on the server. Neither needs a script.
- SJIS art goes in a block of code called `sjis` (or `aa`), which is shown in Saitamaar, a free font the server
  sends for pages with such art. It has the widths of MS PGothic, which the art is drawn for.
- Web addresses are `/w/baking/Bread` for local pages and `/w/baking@b.org/Bread` for copies.
- Copies name the home page as canonical, so they don't compete with it in search engines. Forks are
  listed as pages of their own.

## 5. Editing across servers (Proposed)

The exact messages are in [PROTOCOL.md](PROTOCOL.md).

When Bob, on b.org, edits `!baking@a.net/Bread`:

1. b.org sends a.net the full new text, an edit summary and the revision Bob started from.
2. a.net checks whether Bob may edit, then answers:

| Result | When | What Bob sees |
|---|---|---|
| **Accepted** | Nobody else changed the page | His edit is live |
| **Merged** | Others changed different parts | His edit is live, marked as merged |
| **Conflict** | Others changed the same lines | Both versions, to fix and resend |
| **Held** | His edit needs review | "Waiting for approval" |
| **Refused** | He is banned, or the page is protected | The reason |

3. a.net announces the new revision to the subwiki's followers.

Rules:

- b.org shows the edit as pending until a.net confirms it. If a.net is down, b.org keeps it and retries.
- The full text is sent, not a diff. A diff only applies if both servers hold identical text.
- Each revision records its author and who accepted it. A merged revision says so.
- Resending the same edit must not create a second revision.
- Local edits go through the same steps, so there is one editing path to test.

## 6. Forks

**Decided:** when people disagree, they can manually fork a page from another server's subwiki.

**Built in stage 3**

- A page from any server can be forked into a subwiki on your own server where your edits aren't held for review.
- The fork takes the text, images and history or, if the history isn't available, at least the list of
  contributors. Talk pages stay behind.
- It permanently shows the page and revision it came from.
- It is independent. People can compare it with the original, pull in changes by hand, or offer changes
  back as a normal edit.
- It keeps the original's licence. If the destination's licence isn't compatible, forking is refused
  with an explanation.
- In a fork, `[[Bread]]` means the fork's own Bread; if there is none, the original's is offered.
  `[[!baking/Bread]]` is expanded to its full address when forked.
- The original's moderators control the "Other versions" list on their own server. Forks by people whose
  edits there wouldn't need review are listed at once, newcomers' wait for approval, and moderators can hide any of them.
  Other servers show the forks they know about, under their own moderation.
- Forking a whole subwiki comes later (stage 6). Page forks must be stored so that it's possible.

## 7. ActivityPub (Proposed)

| Wiki concept | ActivityPub |
|---|---|
| Subwiki | `Group` actor |
| Editor | `Person` actor |
| Page | `Article`, belonging to the Group |
| Proposed edit | `Offer` of an `Edit`, from the editor to the Group. The answer is `Accept`, `TentativeAccept` (held) or `Reject` |
| Accepted edit | `Update` of the page, which the Group sends on with `Announce` |
| Talk page comment | `Note` in reply to the page, marked as a wiki comment |
| Fork | A new `Article` that references the original |

- Distribution follows [FEP-1b12](https://codeberg.org/fediverse/fep/src/branch/main/fep/1b12/fep-1b12.md),
  the Group model Fedibbs and Lemmy use.
- We found no FEP for proposing edits to a shared page. [PROTOCOL.md](PROTOCOL.md) is our draft, to be published so other wiki
  software can work with Fediwiki. [FEP-bad1](https://codeberg.org/fediverse/fep/src/branch/main/fep/bad1/fep-bad1.md)
  (object history) and [FEP-b2b8](https://codeberg.org/fediverse/fep/src/branch/main/fep/b2b8/fep-b2b8.md)
  (long-form text) are drafts to check first.
- Not every edit should reach Mastodon-style followers' timelines. They get new pages and, perhaps,
  digests. Fediwiki servers get every revision.

### Other software

**Decided**

- People on any ActivityPub software can follow subwikis.
- What they can contribute from there is limited, and **never includes editing pages**. Editing takes
  Fediwiki or another client built for wikis.
- Replies from other software to talk pages are **off by default**. A subwiki's moderators can turn them on.
- Nothing is added to Fedibbs for Fediwiki.

**Proposed limits**

| Action | Fediwiki and other wiki clients | Mastodon, Lemmy, Fedibbs and the rest |
|---|---|---|
| Follow, read, like, share, report | Yes | Yes |
| Exchange private messages with people here | Yes | Yes, with whoever takes them |
| Comment on a talk page | Yes | Only if the subwiki turns on outside replies (off by default) |
| Create, edit, rename, revert or fork pages | Where the subwiki allows it | Never |
| Approve edits or moderate | If given the role | Never |

- The line is drawn by protocol, not by software name, which is easy to fake. Page changes count only in
  Fediwiki's published edit format. An ordinary post, reply or `Update` can never change a page. Any wiki
  client that implements the format is welcome.
- With outside replies on, a reply becomes a talk page comment, under the same newcomer review and bans as
  any other. With them off, replies are ignored.
- Fedibbs already accepts any `Group` as a forum and any `Article` as a thread. Subwikis are therefore
  sent with `postingRestrictedToMods: true`, so nobody is offered a "new thread" button, and pages with
  `commentsEnabled: false` while outside replies are off. Fedibbs reads both. Lemmy reads the first. Mastodon
  has neither idea.

### Talk pages

- Each page has one, with topics and replies to them. Comments use the same wiki text as pages.
- A comment travels like an edit: the subwiki's server shows it, holds it or refuses it. Newcomers' first few
  comments wait for a moderator where their edits would. Comments and edits both count towards being known.
- Talk stays open on a locked page, since that's where to ask for a change to it.
- Comments can be removed by their author or a moderator, but not changed. Removing one erases its text and
  keeps its place, for the sake of the replies.
- A comment can mention people, as `@ann` or `@ann@example.org`, which rings their bell. It works between Fediwiki servers. People
  on other software aren't told, and neither is anyone who has blocked the writer.
- Replies from other software are only taken if they were addressed to the public.

### Messages

- People can write to each other in private, on Fediwiki servers and from Mastodon and other software. It's one person to
  one person, and plain text.
- Each person chooses who can write to them: anyone, people on their server, or only those they've written to first. They can
  also block someone.
- Messages aren't encrypted, and the site says so. Admins can't read them on the site. When someone reports a
  conversation, they see its last ten messages.
- Each person has their own copy. Deleting an account deletes its messages on both sides.
- At the top of each page, an envelope counts unread messages. A bell counts alerts about watched pages, edits to review and, for
  admins, reports and other requests. Looking at the alerts quiets the bell, even if edits are still waiting.
- There are limits on how fast someone can write, and on how many new people they can write to in a day.

## 8. Moderation, licence and deletion

**Decided:** new subwikis review newcomers by default. A newcomer's first few edits to a subwiki are held
until a moderator approves or rejects them. This is in stage 1.

**Proposed**

- Moderators, edit rights, bans and licence belong to each subwiki. Server admins stand above them.
- Each subwiki chooses who can edit: **open**, **review newcomers** (the first few edits are held) or
  **approved editors only**. Review applies to local and remote people alike.
- Trusted editors can approve held edits too, so queues don't depend on moderators alone. On a locked page only
  moderators can.
- Bans and locks can have an end.
- Moderators can hide what an old version says, for private details or abuse. Who wrote it and when stays, and
  other servers are told to erase their copies.
- Moderators can list words and web addresses that make an edit wait for them, and limit the links a newcomer can add.
- Each server has a directory of its subwikis and those on the servers it knows. A subwiki can stay out of it.
- Moderators and server admins can lock (protect) pages, so that only they can edit them. A new subwiki's
  front page starts locked.
- Each section of a page has its own edit link, which opens only that section and those inside it. It's sent as an
  edit of the whole page, so other servers need to know nothing about sections.
- Each section has an address made from its heading: “Mastodon (2016)” is `#mastodon_2016`. A # beside the heading copies it.
- The editor shows a live preview beside, above or below the text. People can turn it off and ask for a preview
  instead. Pages are still written as text, with a toolbar for everything the format can do.
- When none of a subwiki's moderators has been on the server for 90 days, members can offer to run it, and a server admin
  decides. The old moderators keep their role, and hear about each offer.
- Each subwiki chooses who can rename pages: everyone who can edit, people with a role, or moderators only.
- Moderators can remove a page's old addresses, which frees them for other pages.
- People can add pictures from any Fediwiki server, under the same rules as on the subwiki's own.
- Pictures can be replaced by whoever added them and by people with a role. What they were before is kept.
  The same people can change a picture's credit and licence. The log says what it was.
- Clicking a picture in a page shows it large over the darkened page, and clicking that opens the picture's own page. Without
  the script, the first click goes there.
- Each picture can have a description and a talk page. They're a page titled “File:” and its name, so they work like any
  other: a category line in the description puts the picture in that category, which shows it there. A talk page started before there's a description makes an empty one.
- Moderators can revert edits, and block or always hold a whole server.
- Each subwiki has one content licence, CC BY-SA 4.0 by default, shown before editing and sent with
  every page.
- When an account is deleted, its contributions stay and its name becomes "deleted user".
- New subwikis stay out of search engines until they have real content.
- Uploads have size limits, and there is a takedown process from day one.

Anything federated can be copied. A deletion asks other servers to remove their copies but can't force them.

## 9. Leaving a server (Proposed)

- **Stage 1:** moderators can download a whole subwiki (pages, history, images and credits) and restore it
  on another server. A server admin has to approve each import, because a file can claim anything, including who
  wrote what. Nothing in it is opened until an admin looks inside.
- **Stage 6:** automatic moves. The new server imports the subwiki, the old one marks it as moved, and
  followers and links switch over. This needs the old server's cooperation. If it's gone or hostile, the
  community restores from a download or other servers' copies, and followers choose the new address
  themselves.

## 10. Code

**Decided:** the code is public domain under the [Unlicense](https://unlicense.org), like Fedibbs. Code from
AGPL projects, such as Ibis, Lemmy and Mastodon, can't be copied in. This is separate from the licence of
wiki content (section 8).

**Proposed**

- Its own repository, with Fedibbs's stack: Python, FastAPI, SQLAlchemy, SQLite and Jinja templates.
- Start from copies of Fedibbs's HTTP signatures, delivery queue, safe fetching, accounts, themes and
  moderation basics. Don't make a shared library yet: Fedibbs's federation code is tied to its forum
  models.
- One server process, as Fedibbs has. The network grows through many modest servers.
- Page and edit formats carry a version from the start.

## 11. Audience and prior art (Proposed)

In order:

1. Fediverse communities that have nowhere to keep lasting knowledge. Their editors join a Fediwiki server.
2. New small wikis: games, hobbies, local groups, open-source projects.
3. Established wikis leaving a wiki farm. They depend on complex templates and search ranking.

**Ibis** is the closest prior art: one wiki per server, with edits sent as diffs to the article's home server.
Its GitHub repository is archived (last push October 2026); we don't know why. It's AGPL, so
its code can't be copied into a project under a permissive licence.

**Wiki farms** (Fandom, Wikidot, Miraheze) show that instant creation, shared accounts and a distinct
look for each wiki work, and that communities suffer when the host controls their address and content.

## 12. Roadmap (Proposed)

### Stage 1: a small wiki that federates from the start (built)

- Create and follow subwikis; read and edit pages from another server, with history and conflicts
- Links across servers
- Basic moderation, with a review queue for newcomers' edits and page locking
- Download a subwiki and restore it, with an admin's approval
- Also built: editing single sections, live preview, themes, and a layout for phones

### Stage 2: talk, and a look of their own (built)

1. Talk pages, shared between Fediwiki servers. Replies from other software stay off by default
2. Watching single pages, with alerts on the site for changes and replies
3. Password reset links made by an admin, so that no email is needed
4. Atom feeds of a subwiki's changes and of a page's history
5. A logo, accent colour and sidebar menu for each subwiki

### Stage 3: forks, trust and being found (built)

1. Page forks, comparing them with the original, and the "Other versions" list
2. Trusted editors approve held edits
3. Better moderation: hide a single revision, bans and locks that expire, hold every edit from one server,
   and simple spam filters
4. The directory of subwikis
5. Saved drafts
6. The message that says a subwiki has moved, added to PROTOCOL.md and understood by servers that receive it. Moving
   itself comes in stage 6, when more servers will know the message

### Stage 4: tools for growing wikis (built)

1. Infoboxes
2. Adopting abandoned subwikis
3. Organizing: categories inside categories, text on category pages, and a list of pages nothing links to
4. Pictures: replace one and keep its old versions, resize, and galleries
5. Editing: "minor edit" marks, and a warning when someone else is editing the page
6. Coloured code and maths

### Tried with real servers (December 2026)

Fedibbs and Pleroma, tested by hand. Mastodon 5.0.2 and Lemmy 0.19.22, in a closed test network: following, new pages, edits,
finding a page by its address, replies and answers, removing them, and private messages both ways. What we learned:

- Mastodon shows a page as its title and a link. Later edits don't show there.
- Mastodon only shows an answer from Fediwiki to the people it answers. So comments go to them directly, besides the usual way.
- Mastodon keeps the first private message from a stranger under "Filtered notifications".
- Lemmy shows the whole page and keeps it up to date, but `[[links]]` appear there as they're written.
- Lemmy can lose the first subscription between two servers that have never met. Unsubscribing and trying again helps.
- If a moderator removes a comment that came from Lemmy, it goes from the talk page but stays in Lemmy.

### Stage 5: bringing people in

1. MediaWiki import, with history and credits. Simple infoboxes, navboxes and templates are converted. Others are kept as text and listed
   for someone to fix. As with other imports, a server admin approves it (built)
2. Adding pictures to a subwiki from another server (built)
3. An API for bots: keys that people can take back, limits, and a mark that lets recent changes hide their edits
4. Small things for moderators: remove a page's old addresses, and choose who can rename pages (built)
5. Descriptions on people's pages, and private messages (built)
6. A bell for what's new or waiting, and an envelope for messages (built)
7. Translating the interface. The language follows the browser, or is chosen at the bottom of each page, and goes with the account.
   Each subwiki also says what language it's written in. German, French and Indonesian are built, as drafts until someone who speaks
   them has checked them. Spanish and Japanese come next. Wiki markup stays the same in every language

8. Tools against spam (built)
   - An admin can have each new account wait for a yes, or take none for a while, without restarting the server
   - A spam filter for the whole server. It refuses rather than holds, and applies to everyone but admins, because spammers start
     subwikis of their own, where they'd be the moderator
   - Banned network addresses, and a limit on the pages that visitors can open in a minute, both as in Fedibbs
   - Cleaning up after someone: their changes are undone, pages only they wrote are deleted, and their comments and waiting edits
     go. A page that someone else has worked on since is listed for a person to look at
   - Anonymous edits stay accountable: a subwiki's moderators on the same server and the server's admins see who made them. Other
     servers only see one shared account, so its edits always wait for a moderator there. A subwiki can refuse them
   - Passwords that are guessed first aren't taken, and people can log out everywhere else. Two-step login may come later

### Stage 6: freedom to move

1. Automatic moves between servers, using the message from stage 3
2. Forks of whole subwikis. Until then, a moderator can download one and import it under another address

### Not decided

Email, a visual editor, translating pages, files other than
pictures, and plugins.

### Left out on purpose

Templates with conditions and programs, as MediaWiki has. Live co-editing and private subwikis aren't in the first version. Editing from other
software, such as Mastodon, never will be.

**Stage 1 is done when** two real servers pass an automated test in which a user on one follows a subwiki
on the other, edits a page, has that edit held and approved, hits and resolves a conflict, and is
reverted by a moderator, and when a subwiki downloaded from one server restores on the other with its history and credits.

**Before stage 6,** we want one real community using Fediwiki weekly, and a second server run by someone
else. Moving between servers can't be tried out properly without them.

## 13. Open questions

1. Who is the first community? Its needs should shape the next stages.
2. Does the automatic move need to come before stage 6?
3. How do subwikis show up in Lemmy and Mastodon? Pages are credited to a bot account, `@wikibot`, because
   Fedibbs drops posts not credited to an account. Following from a real Fedibbs server works: pages, new
   pages and edits all arrive. Pleroma, Mastodon and Lemmy work too (section 12).
4. How is "deleted user" reconciled with CC BY-SA's credit requirement? Needs proper checking.

## 14. What the code does differently

| This document | The code |
|---|---|
| Links remember the target's ID (section 4) | Links are stored as written. Renamed pages keep their old titles as aliases, so links still work unless a moderator removes the old title |
| Admins can require approval of new subwikis (3) | The setting is "any member" or "admins only" |
| Each subwiki has a front page (3) | It's an ordinary page called Home, which can't be renamed or deleted |
| Alerts about watched pages | At once for subwikis here, and for others that someone here follows. Otherwise the server looks about every half hour |
| A missing page's links are marked | Only for subwikis on the reader's own server. For others, the server can't tell |
| People on other servers get roles (8) | They can be approved editors or be banned. A moderator or trusted editor needs an account on the subwiki's server |
| "Approved editors only" (8) | Other people's edits are held for review, not refused |
| Forks into another server's subwiki (6) | Only into one on your own server. Elsewhere you can propose a new page as usual |
| Bringing changes between forks (6) | The text only. New pictures have to be added by hand |
| Text of old versions in a fork (6) | Copied from the original's server over the next minutes if this server didn't have it |
| Likes and reports from elsewhere (7) | Ignored |
| MediaWiki import (12) | Pictures and talk pages don't come along. The page “Import notes” lists the missing pictures and the templates that were too complex, which are left as text. The file doesn't name the text's licence, so whoever imports it says, and the admin checks |
| Templates (4) | Only from the same subwiki. An old version of a page shows today's templates. Mastodon and Lemmy get a page with its templates filled in, but not again when only a template changes |
| Authors of imported text (8) | Credited as people of the old wiki, with a link to their page there. They can't claim those versions with an account here |
| Pictures in messages (7) | Can't be sent. Those from other software are shown as links |
| Pictures | People can add them once they're past review. A newcomer's picture is refused, not held |
| Warning that someone else is editing (12) | Only about people on the same server. Edits from elsewhere are combined as usual |
| Offering to run an abandoned subwiki (8) | Takes an account on the subwiki's own server |
| Talking about a picture nobody has described | Only from the subwiki's own server. From others, someone has to describe it first |
| A replaced picture | Other servers show it from its home, so they show the new one within about ten minutes. Forks keep the one they copied |
| Digests for Mastodon-style followers (7) | They get a plain boost of each new page, and no edits |

The database also keeps every text in full, not as differences. That's simple and safe, and pages are small,
but a very busy subwiki may want it compressed one day.
