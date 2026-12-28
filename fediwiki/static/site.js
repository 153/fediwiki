// Extras. Everything works without this script too.
"use strict";

// What this script says, in the language of the page: see base.html.
const words = JSON.parse(document.body.dataset.words || "{}");
const tr = (text) => words[text] || text;

// Theme and light or dark: change them without loading the page again, which could lose an edit.
function remember(form, name, value) {
  document.documentElement.dataset[name] = value;
  const body = new FormData();
  body.set("csrf", form.elements.csrf.value);
  body.set(name, value);
  fetch(form.action, { method: "POST", body, redirect: "manual", keepalive: true }).catch(() => {});
}
for (const form of document.querySelectorAll("form.theme")) {
  form.querySelector("button").hidden = true;
  form.querySelector("select").addEventListener("change", (e) => remember(form, "theme", e.target.value));
}
for (const form of document.querySelectorAll("form.mode")) {
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const device = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    // Going back to what the device uses means following the device again.
    remember(form, "mode", e.submitter.value === device ? "auto" : e.submitter.value);
    [...form.querySelectorAll("button")].find((b) => b.offsetParent)?.focus();
  });
}

// Close the menu when clicking elsewhere or pressing Escape.
for (const menu of document.querySelectorAll("details.menu")) {
  document.addEventListener("click", (e) => { if (!menu.contains(e.target)) menu.open = false; });
  menu.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { menu.open = false; menu.querySelector("summary").focus(); }
  });
}

// A picture in a page: a click shows it large, over the darkened page, and a click on that opens the picture's page.
// Anywhere else, or Escape, closes it. One from another site has no page here, so there a second click closes it too.
let lightbox = null;
function showLarge(img, link) {
  if (!lightbox) {
    lightbox = document.createElement("dialog");
    lightbox.className = "lightbox";
    lightbox.addEventListener("click", (e) => { if (!e.target.closest("a")) lightbox.close(); });
    addEventListener("pagehide", () => lightbox.close());          // or it's still open after going back
    document.body.append(lightbox);
  }
  const large = document.createElement("img"), close = document.createElement("button");
  large.src = link ? img.src.replace(/\?width=\d+$/, "?width=1600") : img.src;
  large.alt = img.alt;
  close.type = "button";
  close.textContent = "×";
  close.title = tr("Close");
  close.setAttribute("aria-label", close.title);
  let shown = large;
  if (link) {
    shown = document.createElement("a");
    shown.href = link.href;
    shown.target = link.target;                                     // a new tab, from the editor's preview
    shown.rel = "noopener";
    shown.title = tr("Open the picture's page");
    shown.append(large);
  }
  lightbox.replaceChildren(shown, close);
  const around = img.closest(".gallery li, .infobox .picture") || img.closest(".figure");
  const caption = around?.querySelector(".caption")?.textContent.trim();
  if (caption) {
    const p = document.createElement("p");
    p.textContent = caption;
    shown.after(p);
  }
  lightbox.setAttribute("aria-label", caption || img.alt);
  lightbox.showModal();
  if (link) shown.focus();
}
document.addEventListener("click", (e) => {
  if (e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
  const link = e.target.closest(".text .figure > a");
  const img = link ? link.querySelector("img") : e.target.closest(".text img.external");
  if (!img || (!link && img.closest("a"))) return;                  // a picture that's a link to somewhere else
  if (img.complete && !img.naturalWidth) return;                    // one that couldn't be loaded
  e.preventDefault();
  showLarge(img, link);
});

// Print the page, or save it as a PDF. Pictures further down may not have been loaded yet, so wait a moment for them.
const printer = document.querySelector("button.print");
if (printer) {
  printer.hidden = false;
  printer.addEventListener("click", async () => {
    printer.disabled = true;
    const pictures = [...document.querySelectorAll("article img")];
    for (const img of pictures) img.loading = "eager";
    const loaded = Promise.all(pictures.map((img) => img.complete || new Promise((done) => { img.onload = img.onerror = done; })));
    await Promise.race([loaded, new Promise((done) => setTimeout(done, 5000))]);
    printer.disabled = false;
    window.print();
  });
}

// The envelope and bell, on a page that stays open.
const signs = document.querySelectorAll("[data-count]");
if (signs.length) {
  let asked = Date.now();
  const look = async () => {
    if (document.hidden || Date.now() - asked < 55000) return;
    asked = Date.now();
    try {
      const now = await (await fetch("/alerts/count")).json();
      for (const sign of signs) {
        const kind = sign.dataset.count, count = now[kind], rings = sign.querySelector(".rings");
        const name = kind === "alerts" ? tr("Alerts") : tr("Messages"), about = kind === "alerts" ? now.about : tr("{n} new").replace("{n}", count);
        rings.hidden = !count;
        rings.textContent = count > 99 ? "99+" : count;
        sign.title = count ? `${name}: ${about}` : name;
        sign.setAttribute("aria-label", sign.title);
      }
    } catch { /* try again later */ }
  };
  setInterval(look, 60000);
  document.addEventListener("visibilitychange", look);
}

// An edit on its way to another server: reload once there's an answer.
const watched = document.querySelector("[data-watch]");
if (watched) {
  let wait = 1000;
  const look = async () => {
    try {
      const answer = await (await fetch(watched.dataset.watch)).json();
      const typed = [...document.querySelectorAll("textarea")].some((t) => t.value !== t.defaultValue);      // don't lose it
      if (!typed && answer.status && answer.status !== watched.dataset.status) { location.reload(); return; }
    } catch { /* try again */ }
    wait = Math.min(wait * 1.4, 30000);
    setTimeout(look, wait);
  };
  setTimeout(look, wait);
}

// Links to sections: forgive how the section's name is written, such as #Mastodon_(2016) or #mastodon-2016.
function findSection() {
  let name;
  try { name = decodeURIComponent(location.hash.slice(1)); } catch { return; }
  if (!name || document.getElementById(name)) return;
  const id = name.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "_").replace(/^_+|_+$/g, "");
  if (id && document.getElementById(id)) location.replace(`#${encodeURIComponent(id)}`);
}
findSection();
window.addEventListener("hashchange", findSection);

// Tables in a page sort by a column when its heading is clicked: up, then down. Numbers sort as numbers, words in the
// page's language, and empty cells go last either way.
const order = new Intl.Collator(document.documentElement.lang || undefined, { numeric: true, sensitivity: "base" });
function asNumber(text) {
  const t = text.replace(/[\s,\u00a0\u2009\u202f]/g, "").replace("\u2212", "-").replace(/^[$€£¥]|%$/g, "");
  return /^[-+]?(\d+\.?\d*|\.\d+)$/.test(t) ? parseFloat(t) : NaN;
}
function sortBy(th) {
  const table = th.closest("table"), body = table.tBodies[0], column = th.cellIndex;
  const up = th.getAttribute("aria-sort") !== "ascending";
  for (const other of th.parentElement.cells) other.removeAttribute("aria-sort");
  th.setAttribute("aria-sort", up ? "ascending" : "descending");
  const rows = [...body.rows].map((row) => ({ row, text: (row.cells[column]?.textContent || "").trim() }));
  const numbers = rows.every((r) => !r.text || !isNaN(asNumber(r.text)));
  rows.sort((a, b) => {
    if (!a.text || !b.text) return !a.text - !b.text;
    const by = numbers ? asNumber(a.text) - asNumber(b.text) : order.compare(a.text, b.text);
    return up ? by : -by;
  });
  body.append(...rows.map((r) => r.row));
}
function makeSortable(root) {
  for (const th of root.querySelectorAll(".text table > thead > tr:only-child > th")) {
    if ((th.closest("table").tBodies[0]?.rows.length || 0) < 2) continue;
    th.tabIndex = 0;
    th.classList.add("sorts");
    th.addEventListener("click", (e) => { if (!e.target.closest("a")) sortBy(th); });
    th.addEventListener("keydown", (e) => {
      if (e.target === th && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); sortBy(th); }
    });
  }
}
makeSortable(document);

// The # beside a heading goes to the section and copies its address.
for (const link of document.querySelectorAll(".section-link")) {
  link.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(link.href); } catch { return; }    // it's in the address bar anyway
    link.classList.add("copied");
    setTimeout(() => link.classList.remove("copied"), 1500);
  });
}

// Fediverse addresses: a click copies them.
const said = document.createElement("div");
said.className = "said";
said.setAttribute("role", "status");
document.body.append(said);
for (const address of document.querySelectorAll(".copy")) {
  const copy = async () => {
    try { await navigator.clipboard.writeText(address.textContent.trim()); }
    catch { getSelection().selectAllChildren(address); return; }                 // ready to copy by hand
    address.classList.add("copied");
    said.textContent = tr("Address copied");
    setTimeout(() => { address.classList.remove("copied"); said.textContent = ""; }, 1500);
  };
  address.setAttribute("role", "button");
  address.tabIndex = 0;
  address.title = tr("Click to copy");
  address.addEventListener("click", () => { if (getSelection().isCollapsed) copy(); });   // not after selecting a part of it
  address.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); copy(); }
  });
}

const editor = document.querySelector("form.editor");
if (editor) setUpEditor(editor);

function setUpEditor(form) {
  const text = form.querySelector("#source");
  const list = form.querySelector(".suggest");
  const tools = form.querySelector(".tools");
  const began = new FormData(form);
  let saving = false;
  form.addEventListener("submit", () => { saving = true; });
  window.addEventListener("beforeunload", (e) => {
    const now = new FormData(form);
    if (!saving && ["title", "source", "summary"].some((k) => now.get(k) !== began.get(k))) e.preventDefault();
  });

  // Put text in as if it were typed, so that undo still works.
  function insert(value, start, end) {
    text.focus();
    text.setSelectionRange(start, end);
    if (start === end && !value) return;
    const done = value ? document.execCommand("insertText", false, value) : document.execCommand("delete");
    if (!done) text.setRangeText(value, start, end, "end");
    text.setSelectionRange(start + value.length, start + value.length);    // not always where the browser leaves it
  }

  // ---- the toolbar

  // Put marks around the selection, or take them off if they're there.
  function wrap(open, close) {
    const { selectionStart: s, selectionEnd: t, value } = text;
    const chosen = value.slice(s, t), [o, c] = [open.length, close.length];
    // "*" is also half of "**": only count it when it stands alone, or there are three.
    const alone = open !== "*" || !/(^|[^*])\*\*$/.test(value.slice(0, s));
    if (alone && value.slice(s - o, s) === open && value.slice(t, t + c) === close) {
      insert(chosen, s - o, t + c);
      text.setSelectionRange(s - o, t - o);
    } else {
      insert(open + chosen + close, s, t);
      text.setSelectionRange(s + o, t + o);
    }
  }
  // Change each chosen line as a whole.
  function eachLine(change) {
    const { selectionStart: s, selectionEnd: t, value } = text;
    const from = s ? value.lastIndexOf("\n", s - 1) + 1 : 0;
    let to = value.indexOf("\n", Math.max(from, t > s && value[t - 1] === "\n" ? t - 1 : t));
    if (to < 0) to = value.length;
    const lines = value.slice(from, to).split("\n"), out = change(lines).join("\n");
    insert(out, from, to);
    if (lines.length > 1) text.setSelectionRange(from, from + out.length);
  }
  const MARK = /^(#{1,6} |[-*+] |\d+[.)] |> )/;
  function prefix(mark) {
    const is = (line) => mark === "1. " ? /^\d+[.)] /.test(line) : line.startsWith(mark);
    eachLine((lines) => {
      const full = lines.filter((line) => line.trim());
      if (full.length && full.every(is)) return lines.map((line) => line.replace(MARK, ""));
      let n = 0;
      return lines.map((line) => !line.trim() && lines.length > 1 ? line
        : (mark === "1. " ? `${++n}. ` : mark) + line.replace(MARK, ""));
    });
  }
  // Put something on lines of its own. The part between "\u0001" marks is selected, to type over.
  function block(what) {
    const { selectionEnd: at, value } = text, before = value.slice(0, at), after = value.slice(at);
    const lead = !before || before.endsWith("\n\n") ? "" : before.endsWith("\n") ? "\n" : "\n\n";
    const tail = after.startsWith("\n\n") ? "" : after.startsWith("\n") ? "\n" : "\n\n";
    const parts = what.split("\u0001");
    insert(lead + parts.join("") + tail, at, at);
    const start = at + lead.length + parts[0].length;
    if (parts.length > 1) text.setSelectionRange(start, start + parts[1].length);
  }
  // Put the chosen lines in a block of code, or start one. `kind` is what follows the ```.
  function fence(kind) {
    if (text.selectionStart === text.selectionEnd) block(`\`\`\`${kind}\n\u0001Text\u0001\n\`\`\``);
    else eachLine((lines) => ["```" + kind, ...lines, "```"]);
  }
  const taken = (form.dataset.notes || "").split(" ");       // footnotes in the rest of the page, when editing a section
  const actions = {
    web() {
      const { selectionStart: s, selectionEnd: t, value } = text, chosen = value.slice(s, t);
      if (/^https?:\/\/\S+$/.test(chosen)) {
        insert(`[words](${chosen})`, s, t);
        text.setSelectionRange(s + 1, s + 6);
      } else {
        insert(`[${chosen || tr("words")}]()`, s, t);
        const end = text.selectionEnd - 1;
        text.setSelectionRange(end, end);
      }
    },
    category() {
      const end = text.value.trimEnd().length;
      const lead = !end ? "" : /^(\[\[category:[^\]]*\]\]|category:.*)$/i.test(text.value.slice(0, end).split("\n").pop()) ? "\n" : "\n\n";
      insert(`${lead}Category: \n`, end, text.value.length);
      text.setSelectionRange(end + lead.length + 10, end + lead.length + 10);
      text.scrollTop = text.scrollHeight;
    },
    footnote() {
      const at = text.selectionEnd;
      let n = 1;
      while (text.value.includes(`[^${n}]`) || taken.includes(String(n))) n++;
      const end = text.value.trimEnd().length;
      const lead = /\n\[\^[^\]]+\]: [^\n]*$/.test(text.value.slice(0, end)) ? "\n" : "\n\n";
      const spot = Math.min(at, end), note = `${lead}[^${n}]: `, told = tr("Where it's from");
      insert(`${note}${told}\n`, end, text.value.length);
      insert(`[^${n}]`, spot, spot);
      const start = end + `[^${n}]`.length + note.length;
      text.setSelectionRange(start, start + told.length);
      text.scrollTop = text.scrollHeight;
    },
    table() { block("| \u0001Heading\u0001 | Heading |\n|---|---|\n| Text | Text |\n| Text | Text |"); },
    block() { fence(""); },
    sjis() { fence("sjis"); },
    rule() { block("---"); },
    gallery() { block(`\`\`\`gallery\n\u0001picture.jpg\u0001 | ${tr("What it shows")}\nanother.jpg | ${tr("What it shows")}\n\`\`\``); },
    // At the end of the page, but before its categories.
    navbox() {
      const lines = text.value.trimEnd().split("\n");
      let n = lines.length;
      while (n && /^(category:.*|\s*)$/i.test(lines[n - 1])) n--;
      const at = lines.slice(0, n).join("\n").length, after = text.value.slice(at).trim();
      const start = `${at ? "\n\n" : ""}\`\`\`navbox\ntitle: `, name = tr("Title");
      insert(`${start}${name}\n${tr("Name of a group")}: [[${tr("First page")}]] · [[${tr("Second page")}]]\n\`\`\`\n${after ? `\n${after}\n` : ""}`, at, text.value.length);
      text.setSelectionRange(at + start.length, at + start.length + name.length);
      text.scrollTop = text.scrollHeight;
    },
    // At the top of the page, where the text goes around it.
    infobox() {
      const title = form.elements.title.value.trim() || tr("Title");
      const start = `\`\`\`infobox\ntitle: ${title}\n`, fact = tr("Name of a fact");
      insert(`${start}${fact}: ${tr("What it is")}\n\`\`\`\n\n`, 0, 0);
      text.setSelectionRange(start.length, start.length + fact.length);
      text.scrollTop = 0;
    },
  };
  tools.hidden = false;
  tools.addEventListener("mousedown", (e) => { if (e.target.closest("button")) e.preventDefault(); });   // keep the selection
  tools.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (b) press(b);
  });
  function press(b) {
    const d = b.dataset;
    if (d.wrap) wrap(d.wrap, d.end || d.wrap);
    else if (d.heading) prefix("#".repeat(Number(d.heading)) + " ");
    else if (d.line) prefix(d.line);
    else if (d.char) insert(d.char, text.selectionStart, text.selectionEnd);
    else actions[d.do]();
    const menu = b.closest("details");
    if (menu) menu.open = false;
    if (d.end || d.do === "category") suggest();
  }
  text.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey) {
      const b = tools.querySelector(`[data-key="${CSS.escape(e.key.toLowerCase())}"]`);
      if (b) { e.preventDefault(); press(b); }
    } else if (e.key === "Enter" && !e.shiftKey && !e.isComposing && list.hidden && text.selectionStart === text.selectionEnd) {
      // Carry a list on. Enter on an empty item ends it.
      const at = text.selectionStart, from = text.value.lastIndexOf("\n", at - 1) + 1;
      const m = text.value.slice(from, at).match(/^(\s*)([-*+]|(\d+)([.)])|>)( +)(.*)$/);
      if (!m) return;
      e.preventDefault();
      if (!m[6].trim()) insert("\n", from, at);     // without an empty line, what follows would join the last item
      else insert(`\n${m[1]}${m[3] ? Number(m[3]) + 1 + m[4] : m[2]}${m[5]}`, at, at);
    }
  });

  // A pasted page address becomes a wiki link.
  text.addEventListener("paste", (e) => {
    const pasted = e.clipboardData.getData("text/plain").trim();
    const m = pasted.match(/^https?:\/\/([^/\s]+)\/w\/([a-z0-9_.-]+)(?:@([^/\s]+))?\/([^?#\s]+)$/i);
    if (!m || text.selectionStart !== text.selectionEnd) return;
    if (text.value.slice(0, text.selectionStart).endsWith("](")) return;    // the address of a [link](…) stays an address
    const [, host, name, home, path] = m;
    let title;
    try { title = decodeURIComponent(path).replace(/_/g, " "); } catch { return; }
    if (/[[\]|#]/.test(title)) return;
    e.preventDefault();
    insert(`[[!${name}@${home || host}/${title}]]`, text.selectionStart, text.selectionEnd);
  });

  // Suggest titles while typing a [[link, and categories on a "Category:" line.
  let choices = [], chosen = 0, asked = 0;
  function typed() {
    if (text.selectionStart !== text.selectionEnd) return null;
    const before = text.value.slice(Math.max(0, text.selectionStart - 200), text.selectionStart);
    const m = before.match(/\[\[([^[\]|#\n]+)$/) || before.match(/(?<!\{)\{\{([^{}|#:\n]+)$/) || (inCategory() && before.match(/([^\n]*)$/));
    return m ? m[1] : null;
  }
  const inTemplate = () => /(?<!\{)\{\{[^{}|#:[\]\n]+$/.test(text.value.slice(Math.max(0, text.selectionStart - 200), text.selectionStart));
  const inCategory = () => /(^|\n)category:[^[\]|#\n]*$/i.test(text.value.slice(0, text.selectionStart));
  function hide() { list.hidden = true; choices = []; }
  // Where the cursor is inside the text box: lay the same text out in a hidden copy, and measure that.
  function place() {
    const copy = document.createElement("div"), mark = document.createElement("span"), style = getComputedStyle(text);
    for (const p of ["font", "letterSpacing", "lineHeight", "padding", "border", "boxSizing", "tabSize", "textIndent"]) {
      copy.style[p] = style[p];
    }
    Object.assign(copy.style, { position: "absolute", visibility: "hidden", top: "0", left: "0", whiteSpace: "pre-wrap",
      overflowWrap: "break-word", width: `${text.clientWidth + 2}px` });
    copy.append(text.value.slice(0, text.selectionStart), mark);
    mark.textContent = "\u200b";
    text.parentNode.append(copy);
    const top = mark.offsetTop - text.scrollTop + mark.offsetHeight + 4;
    const left = Math.min(mark.offsetLeft, text.clientWidth - list.offsetWidth - 8);
    copy.remove();
    list.style.top = `${top}px`;
    list.style.left = `${Math.max(left, 4)}px`;
  }
  function draw() {
    list.replaceChildren(...choices.map((title, i) => {
      const li = document.createElement("li");
      li.textContent = title;
      li.setAttribute("role", "option");
      li.setAttribute("aria-selected", String(i === chosen));
      li.addEventListener("mousedown", (e) => { e.preventDefault(); pick(i); });
      return li;
    }));
    list.hidden = !choices.length;
    if (choices.length) place();
  }
  function pick(i) {
    const word = typed();
    if (word === null) return hide();
    const at = text.selectionStart;
    if (inCategory()) {
      insert(choices[Math.max(i, 0)].replace(/^Category:/, "Category: "), at - word.length, at);
      return hide();
    }
    const end = inTemplate() ? "}}" : "]]", closed = text.value.slice(at, at + 2) === end;
    insert(choices[i] + (closed ? "" : end), at - word.length, at);
    if (closed) text.setSelectionRange(text.selectionStart + 2, text.selectionStart + 2);
    hide();
  }
  async function suggest() {
    const word = typed(), mine = ++asked;
    if (!word || !word.trim()) return hide();
    try {
      const template = inTemplate();
      const query = new URLSearchParams({ q: (template ? "Template:" : "") + word, wiki: form.dataset.wiki });
      let found = await (await fetch(`/api/titles?${query}`)).json();
      if (mine !== asked) return;
      if (template) found = found.filter((t) => t.startsWith("Template:")).map((t) => t.slice(9));
      // On a "Category:" line, Enter has to be able to leave a new name as it is.
      choices = inCategory() && found.length === 1 && found[0].slice(9) === word.slice(9).trim() ? [] : found;
      chosen = inCategory() ? -1 : 0;
      draw();
    } catch { hide(); }
  }
  let timer;
  text.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(suggest, 120); });
  text.addEventListener("blur", hide);
  text.addEventListener("keydown", (e) => {
    if (list.hidden) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      chosen = e.key === "ArrowDown" ? (chosen + 1) % choices.length : (Math.max(chosen, 0) || choices.length) - 1;
      draw();
    } else if (e.key === "Tab" || (e.key === "Enter" && chosen >= 0)) pick(chosen);
    else if (e.key === "Enter") { hide(); return; }
    else if (e.key === "Escape") hide();
    else return;
    e.preventDefault();
  });

  // ---- drafts: keep the text on the server once typing stops for a moment

  const said = form.querySelector(".draft-note"), button = form.querySelector("[formaction='/drafts']");
  let kept = null, keeping = null, sending = false, soon;
  const written = () => ["title", "source", "summary"].map((n) => form.elements[n].value).concat(form.elements.anonymous?.checked).join("\0");
  async function send() {
    const now = written();
    try {
      const answer = await fetch("/drafts", { method: "POST", body: new FormData(form), headers: { Accept: "application/json" } });
      if (!answer.ok || answer.redirected) throw new Error();
      form.elements.draft.value = (await answer.json()).draft;
      kept = now;
      said.textContent = tr("Draft saved");
    } catch { said.textContent = tr("Draft not saved"); }
    keeping = null;
    if (kept === now && written() !== now) keepSoon();
  }
  function keepSoon() {
    clearTimeout(soon);
    soon = setTimeout(() => { if (!keeping && !sending && written() !== kept) keeping = send(); }, 4000);
  }
  if (button) {
    kept = written();
    form.addEventListener("input", (e) => { if (e.target.name) { said.textContent = ""; keepSoon(); } });
    // A draft that's on its way has to arrive first, or it would be left behind once the page is saved.
    form.addEventListener("submit", (e) => {
      clearTimeout(soon);
      sending = true;
      if (keeping) { e.preventDefault(); const by = e.submitter; keeping.then(() => form.requestSubmit(by)); }
    });
    window.addEventListener("pageshow", () => { sending = false; });
  }

  // ---- who else is editing

  const also = document.querySelector(".also-editing");
  if (also) {
    const address = `/page/${form.elements.page.value}/editing`;
    let typed = false;
    const tell = (key, value) => {
      const body = new FormData();
      body.set("csrf", form.elements.csrf.value);
      if (value) body.set(key, "1");
      if (form.elements.anonymous?.checked) body.set("anonymous", "1");      // then nobody is told
      return body;
    };
    form.addEventListener("input", (e) => {
      typed = true;
      if (e.target.name === "anonymous" && e.target.checked) navigator.sendBeacon(address, tell("leave", true));
    });
    setInterval(async () => {
      if (document.hidden) return;
      const body = tell("typed", typed);
      typed = false;
      try {
        const answer = await fetch(address, { method: "POST", body });
        if (!answer.ok || answer.redirected) return;
        const { others } = await answer.json();
        also.querySelector("strong").textContent = others;
        also.hidden = !others;
      } catch { /* it's only a courtesy */ }
    }, 30000);
    window.addEventListener("pagehide", () => navigator.sendBeacon(address, tell("leave", true)));
    window.addEventListener("pageshow", (e) => { if (e.persisted) typed = true; });
  }

  // ---- the preview

  const panes = form.querySelector(".panes"), preview = form.querySelector(".preview"), sheet = form.querySelector(".sheet");
  const out = sheet.querySelector(".text"), note = form.querySelector(".preview-note");
  const options = form.querySelector(".preview-options"), choice = options.querySelector("select");
  const live = options.querySelector(".live"), show = options.querySelector(".show");
  let shown = null, asking = null, pause = 300, later;
  const recall = (key) => { try { return localStorage.getItem(key); } catch { return null; } };
  const remember = (key, value) => { try { localStorage.setItem(key, value); } catch { /* only for this time, then */ } };

  // Without the live preview there's none until it's asked for, and then it stays as it was.
  function arrange(open) {
    panes.classList.remove("beside", "above", "below", "off");
    panes.classList.add(open ? choice.value : "off");
    preview.hidden = !open;
    choice.closest("label").hidden = !open;
    show.hidden = live.checked;
    show.textContent = open ? tr("Update preview") : tr("Show preview");
  }
  async function showPreview() {
    if (preview.hidden || text.value === shown) return;
    if (asking) asking.abort();
    const mine = asking = new AbortController(), source = text.value, body = new FormData(), began = performance.now();
    body.set("csrf", form.elements.csrf.value);
    body.set("handle", form.dataset.wiki);
    body.set("title", form.elements.title.value);
    body.set("source", source);
    if (form.elements.section) {
      body.set("section", form.elements.section.value);
      body.set("base", form.elements.base.value);
    }
    try {
      const answer = await fetch("/preview", { method: "POST", body, signal: mine.signal });
      if (!answer.ok || answer.redirected) throw new Error();
      const { html, categories } = await answer.json();
      out.innerHTML = html;                       // made safe by the server, the same way as a page
      makeSortable(out);
      sheet.querySelector(".preview-categories").textContent = categories.length ? `Categories: ${categories.join(", ")}` : "";
      shown = source;
      note.textContent = "";
      follow();
    } catch (e) {
      if (e.name === "AbortError") return;
      note.textContent = tr("This couldn't be updated. Your text is safe here, but copy it before leaving the page.");
    }
    pause = Math.min(Math.max(300, 2 * (performance.now() - began)), 3000);       // slower for very long pages
  }
  // Keep the same part of the page in view on both sides.
  function follow() {
    const room = text.scrollHeight - text.clientHeight;
    if (room > 0) sheet.scrollTop = text.scrollTop / room * (sheet.scrollHeight - sheet.clientHeight);
  }
  text.addEventListener("scroll", follow);
  text.addEventListener("input", () => { clearTimeout(later); if (live.checked) later = setTimeout(showPreview, pause); });
  // Following a link in the preview shouldn't lose the edit.
  out.addEventListener("click", (e) => {
    const a = e.target.closest("a[href]");
    if (a && !a.getAttribute("href").startsWith("#")) { a.target = "_blank"; a.rel = "noopener"; }
  });
  live.addEventListener("change", () => {
    remember("live-preview", live.checked ? "yes" : "no");
    clearTimeout(later);
    arrange(live.checked);
    showPreview();
  });
  choice.addEventListener("change", () => { remember("preview-place", choice.value); arrange(true); });
  show.addEventListener("click", () => { arrange(true); showPreview(); });
  const spot = recall("preview-place");
  choice.value = ["beside", "above", "below"].includes(spot) ? spot : matchMedia("(min-width: 60.01rem)").matches ? "beside" : "below";
  live.checked = recall("live-preview") !== "no";
  options.hidden = false;
  arrange(live.checked);
  showPreview();
}
