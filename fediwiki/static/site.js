// Extras. Everything works without this script too.
"use strict";

// Colours: no need for the button.
for (const form of document.querySelectorAll("form.theme")) {
  form.querySelector("button").hidden = true;
  form.querySelector("select").addEventListener("change", () => form.submit());
}

// Close the menu when clicking elsewhere or pressing Escape.
for (const menu of document.querySelectorAll("details.menu")) {
  document.addEventListener("click", (e) => { if (!menu.contains(e.target)) menu.open = false; });
  menu.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { menu.open = false; menu.querySelector("summary").focus(); }
  });
}

// An edit on its way to another server: reload once there's an answer.
const watched = document.querySelector("[data-watch]");
if (watched) {
  let wait = 1000;
  const look = async () => {
    try {
      const answer = await (await fetch(watched.dataset.watch)).json();
      if (answer.status && answer.status !== watched.dataset.status) { location.reload(); return; }
    } catch { /* try again */ }
    wait = Math.min(wait * 1.4, 30000);
    setTimeout(look, wait);
  };
  setTimeout(look, wait);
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
    if (!document.execCommand("insertText", false, value)) text.setRangeText(value, start, end, "end");
  }

  tools.hidden = false;
  tools.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    const { selectionStart: s, selectionEnd: t, value } = text;
    if (b.dataset.wrap) {
      const open = b.dataset.wrap, close = b.dataset.end || open;
      insert(open + value.slice(s, t) + close, s, t);
      if (s === t) text.setSelectionRange(s + open.length, s + open.length);
    } else {
      const from = value.lastIndexOf("\n", s - 1) + 1;
      insert(value.slice(from, t).split("\n").map((line) => b.dataset.line + line).join("\n"), from, t);
    }
    if (b.dataset.end) suggest();
  });

  // A pasted page address becomes a wiki link.
  text.addEventListener("paste", (e) => {
    const pasted = e.clipboardData.getData("text/plain").trim();
    const m = pasted.match(/^https?:\/\/([^/\s]+)\/w\/([a-z0-9_.-]+)(?:@([^/\s]+))?\/([^?#\s]+)$/i);
    if (!m || text.selectionStart !== text.selectionEnd) return;
    const [, host, name, home, path] = m;
    let title;
    try { title = decodeURIComponent(path).replace(/_/g, " "); } catch { return; }
    if (/[[\]|#]/.test(title)) return;
    e.preventDefault();
    insert(`[[!${name}@${home || host}/${title}]]`, text.selectionStart, text.selectionEnd);
  });

  // Suggest titles while typing a [[link.
  let choices = [], chosen = 0, asked = 0;
  function typed() {
    if (text.selectionStart !== text.selectionEnd) return null;
    const before = text.value.slice(Math.max(0, text.selectionStart - 200), text.selectionStart);
    const m = before.match(/\[\[([^[\]|#\n]+)$/);
    return m && !/^(category|file):/i.test(m[1]) ? m[1] : null;
  }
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
    const closed = text.value.slice(at, at + 2) === "]]";
    insert(choices[i] + (closed ? "" : "]]"), at - word.length, at);
    if (closed) text.setSelectionRange(text.selectionStart + 2, text.selectionStart + 2);
    hide();
  }
  async function suggest() {
    const word = typed(), mine = ++asked;
    if (!word || !word.trim()) return hide();
    try {
      const query = new URLSearchParams({ q: word, wiki: form.dataset.wiki });
      const found = await (await fetch(`/api/titles?${query}`)).json();
      if (mine !== asked) return;
      choices = found;
      chosen = 0;
      draw();
    } catch { hide(); }
  }
  let timer;
  text.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(suggest, 120); });
  text.addEventListener("blur", hide);
  text.addEventListener("keydown", (e) => {
    if (list.hidden) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      chosen = (chosen + (e.key === "ArrowDown" ? 1 : choices.length - 1)) % choices.length;
      draw();
    } else if (e.key === "Enter" || e.key === "Tab") pick(chosen);
    else if (e.key === "Escape") hide();
    else return;
    e.preventDefault();
  });

  const button = form.querySelector(".preview-button");
  const preview = document.querySelector(".preview");
  button.hidden = false;
  button.addEventListener("click", async () => {
    const body = new FormData();
    body.set("csrf", form.elements.csrf.value);
    body.set("handle", form.dataset.wiki);
    body.set("source", text.value);
    const out = preview.querySelector(".text");
    try {
      const answer = await fetch("/preview", { method: "POST", body });
      if (!answer.ok) throw new Error();
      out.innerHTML = (await answer.json()).html;      // made safe by the server, the same way as a page
    } catch { out.textContent = "The preview couldn't be made. Your text is still above."; }
    preview.hidden = false;
    preview.scrollIntoView({ behavior: "smooth", block: "start" });
  });
}
