// Item rows and the small formatters the rows and the item view share.

import { apiImageUrl, el, openUrl, parseTs } from "./core.js";

export const OTHER = "other";
export const FROM_BOT = "from_bot"; // holds BotResults and nothing else (notes ADR-0013)
export const OVERDUE = "__overdue"; // the slug of the «Просрочено» row, which is not a Section

export const isHttp = (url) => /^https?:\/\//i.test(url || "");
export const itemTitle = (item) =>
  item.title || item.url || item.file_name || item.text || (item.kind === "voice" ? "🎤 Голосовое" : "Без названия");
export const originOf = (item) =>
  [item.source, item.author, item.sender && "↪️ " + item.sender].filter(Boolean).join(" · ");

export function fmtDuration(seconds) {
  const s = Math.max(0, Math.round(seconds || 0));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

// A BotResult (notes ADR-0013): 🔊 for audio, 📄 otherwise, and one line naming the Workflow that made it and
// how long or how big it is. A Workflow id this page does not know shows as it is.
const WORKFLOWS = { doc_translator: "перевод", pdf_tts: "аудио", yt_dub: "озвучка" };
const isAudio = (item) => (item.file_mime || "").startsWith("audio/");
export const fmtSize = (bytes) =>
  bytes == null
    ? ""
    : bytes < 1048576
      ? `${Math.max(1, Math.round(bytes / 1024))} КБ`
      : `${(bytes / 1048576).toLocaleString("ru-RU", { maximumFractionDigits: 1 })} МБ`;
export const resultMark = (item) => (isAudio(item) ? "🔊" : "📄");
export const resultLine = (item) =>
  [WORKFLOWS[item.workflow] || item.workflow, isAudio(item) && item.duration_s ? fmtDuration(item.duration_s) : fmtSize(item.file_size)]
    .filter(Boolean)
    .join(" · ");

export function fmtDate(ts) {
  const date = parseTs(ts);
  return date ? date.toLocaleDateString("ru-RU", { day: "numeric", month: "short", year: "numeric" }) : "—";
}

// A Due in the Owner's zone, as the chat prints it: «пт, 10 окт, 19:00».
export function fmtDue(ts) {
  const date = parseTs(ts);
  if (!date) return "—";
  const day = date.toLocaleDateString("ru-RU", { weekday: "short", day: "numeric", month: "short" }).replace(".", "");
  return `${day}, ${date.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" })}`;
}

const pad = (n) => String(n).padStart(2, "0");

// A moment as the value a datetime-local input takes, in the Owner's zone.
export function toLocalInput(when) {
  const d = typeof when === "string" ? parseTs(when) : when;
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export const sectionLabel = (section) => `${section.emoji} ${section.name}`.trim();

export function externalLink(item, title) {
  const link = el("a", "title", title);
  link.href = item.url;
  link.onclick = (event) => {
    event.preventDefault();
    event.stopPropagation();
    openUrl(item.url);
  };
  return link;
}

export function enrichmentBadge(item) {
  if (item.enrichment_status === "pending") return el("div", "badge run", "⏳ разбираю");
  const why = item.enrichment_error ? ": " + item.enrichment_error : "";
  return el("div", "badge err", "⚠️ не разобрано" + why);
}

const TITLE_CHARS = 120; // a row's title has no line clamp (the text flows round «⋮»), so a long one is cut
const FALLBACK_CHARS = 81; // a URL, a file name or a note's whole text standing in for a title

const clip = (text, n) => (text.length > n ? text.slice(0, n).trimEnd() + "…" : text);

// A row's second line: where the Item came from, then the bot's gist; a text note shows the Owner's own words.
function subOf(item, title) {
  if (item.kind === "bot_result") return resultLine(item);
  const lead = [
    originOf(item),
    item.kind === "file" && item.file_name && item.file_name !== title && "📎 " + item.file_name,
    item.kind === "voice" && "🎤 " + fmtDuration(item.duration_s),
  ];
  const own = item.kind === "note" && item.text !== title && item.text;
  const body = own || item.gist;
  return [lead.filter(Boolean).join(" · "), body !== title && body].filter(Boolean).join(" — ");
}

// What the toast says after «Разобрать заново»: the Classifier files an Item again only from Other alone (ADR-0010).
export function reenrichToast(item) {
  const slugs = item.sections.map((section) => section.slug);
  const refiles = !slugs.length || (slugs.length === 1 && slugs[0] === OTHER);
  return refiles ? "Поставил в очередь" : "Поставил в очередь. Секции оставлю как есть";
}

// A part of a swipe panel: an icon over a word.
function panelPart(tag, icon, label, cls) {
  const node = el(tag, cls);
  node.append(el("span", null, icon), label);
  return node;
}

function panelButton(act, icon, label, cls) {
  const button = panelPart("button", icon, label, cls);
  button.dataset.act = act;
  return button;
}

// --- Search: why an Item was found ---

// The server's case fold (notes db.fold), one character for one, so a place in the folded text is a place in the text.
const foldChar = (char) => {
  const low = char.toLowerCase().replace("ё", "е");
  return low.length === char.length ? low : char;
};
const fold = (text) => Array.from(text, foldChar).join("");

// Wraps every match of the folded `needle` in node's text in <mark>; false if there is none.
function highlight(node, needle) {
  const text = node.textContent;
  const folded = fold(text);
  const parts = [];
  let from = 0;
  for (let at = folded.indexOf(needle); at >= 0; at = folded.indexOf(needle, from)) {
    parts.push(text.slice(from, at), el("mark", null, text.slice(at, at + needle.length)));
    from = at + needle.length;
  }
  if (!parts.length) return false;
  node.replaceChildren(...parts, text.slice(from));
  return true;
}

const SUB_SEEN = 70; // a match this far into the second line is surely on screen: the line shows two rows of text
const BEFORE = 26; // what a fragment shows around its match
const AFTER = 70;
// The fields Search reads (notes domain/lists.py), with the word that says where a fragment comes from.
const FOUND_IN = [
  ["title", ""], ["text", "Пометка · "], ["gist", ""], ["transcript", "Голос · "], ["caption", "Описание · "],
  ["file_name", "📎 "], ["author", ""], ["sender", "↪️ "], ["source", ""],
]; // prettier-ignore

// The part of a field round its match, { label, text }, or null.
function fragment(item, needle) {
  for (const [field, label] of FOUND_IN) {
    const text = (item[field] || "").replace(/\s+/g, " ").trim();
    const at = fold(text).indexOf(needle);
    if (at < 0) continue;
    const space = text.indexOf(" ", at - BEFORE);
    const start = at <= BEFORE ? 0 : space >= 0 && space < at ? space + 1 : at; // whole words, else at the match
    const full = at + needle.length;
    const end = full + AFTER >= text.length ? text.length : Math.max(full, text.lastIndexOf(" ", full + AFTER));
    return {
      label: field === "text" && item.kind === "note" ? "" : label,
      text: (start ? "…" : "") + text.slice(start, end).trimEnd() + (end < text.length ? "…" : ""),
    };
  }
  return null;
}

// A found row names its Sections above the title and shows the match: in the title, else in the second line, else in
// a fragment that takes the second line's place.
function explainMatch(node, title, sub, item, query) {
  const needle = fold(query);
  title.before(el("div", "found-in", item.sections.map((section) => section.name).join(" · ")));
  if (highlight(title, needle)) return;
  const seen = sub ? fold(sub.textContent).indexOf(needle) : -1;
  if (seen >= 0 && seen + needle.length <= SUB_SEEN) {
    highlight(sub, needle);
    return;
  }
  const part = fragment(item, needle);
  if (!part) return;
  const line = sub ?? el("div", "sub");
  const quote = el("span", null, part.text);
  highlight(quote, needle); // not the label: «пом» is not a match in «Пометка»
  line.replaceChildren(part.label, quote);
  if (!sub) title.after(line);
}

// One Item in a list: `.row-wrap[data-id]` holding the two swipe panels and the row. rowactions.js gives it its
// taps, menu and swipes. `query`: the Search text it was found by. Search shows both Statuses, so a done Item says so,
// and only a list of one Status has the circle that closes the task.
export function row(item, { query = null } = {}) {
  const wrap = el("div", "row-wrap");
  wrap.dataset.id = String(item.id);
  const left = el("div", "acts acts-l");
  left.append(panelPart("div", "⏰", "Напомнить")); // a label: letting the row go over it opens the Due
  const right = el("div", "acts acts-r");
  const todo = item.status === "todo";
  right.append(panelButton("more", "⋯", "Ещё", "gray"), panelButton("done", todo ? "✓" : "↩", todo ? "Готово" : "Вернуть", "ok"));

  const node = el("article", "row");
  if (todo && query == null) {
    const tick = el("button", "tick");
    tick.dataset.act = "tick";
    tick.title = "Готово";
    tick.setAttribute("aria-label", "Готово: " + itemTitle(item));
    node.classList.add("task");
    node.append(tick);
  }
  const more = el("button", "more", "⋮");
  more.dataset.act = "more";
  more.setAttribute("aria-label", "Действия");
  node.append(more);
  if (item.thumb) {
    // the etag in the URL lets the webview keep the picture across launches (notes ADR-0012)
    const img = el("img", "thumb");
    img.alt = "";
    img.draggable = false;
    node.append(img);
    apiImageUrl(`/notes/items/${item.id}/thumb?v=${item.thumb}`).then((url) => {
      if (url) img.src = url;
      else img.remove();
    });
  }

  const full = itemTitle(item);
  const clipped = clip(full, item.title ? TITLE_CHARS : FALLBACK_CHARS);
  const text = item.kind === "bot_result" ? `${resultMark(item)} ${clipped}` : clipped;
  const isLink = item.kind === "link" && isHttp(item.url);
  const title = isLink ? externalLink(item, text) : el("div", "title", text);
  if (isLink) title.draggable = false; // a mouse swipe that starts on the title must not drag the link away
  node.append(title);
  const subText = subOf(item, full);
  const sub = subText ? el("div", "sub", subText) : null;
  if (sub) node.append(sub);
  if (query != null) explainMatch(node, title, sub, item, query);

  const meta = el("div", "meta");
  const mark = (text, cls) => {
    if (meta.childNodes.length) meta.append(" · ");
    meta.append(el("span", cls, text));
  };
  if (query != null && !todo) mark("✓ готово", "ok");
  if (item.due_at) mark(`⏰ ${item.overdue ? "просрочено · " : ""}${fmtDue(item.due_at)}`, item.overdue ? "late" : null);
  if (item.enrichment_status === "pending") mark("⏳ разбираю");
  else if (item.enrichment_status === "failed") mark("⚠️ не разобрано", "late");
  for (const section of item.footnote ?? []) mark(sectionLabel(section)); // what a Main Section took it from (notes ADR-0014)
  if (meta.childNodes.length) node.append(meta);

  wrap.append(left, right, node);
  return wrap;
}
