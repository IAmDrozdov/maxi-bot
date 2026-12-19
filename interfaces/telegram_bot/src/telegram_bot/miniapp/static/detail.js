// The item view: a nested screen over the list (ADR-021). It edits one item and reports every change back to the
// list that opened it; Telegram's main button closes the task, and the rest of the actions sit under «⋮».

import {
  AuthError,
  api,
  apiImageUrl,
  attempt,
  confirmAction,
  el,
  handleError,
  haptic,
  hideMainButton,
  isHalted,
  mainButton,
  pollDelay,
  resize,
  setBack,
  setText,
  slot,
  tg,
  toast,
} from "./core.js";
import {
  FROM_BOT,
  OTHER,
  enrichmentBadge,
  externalLink,
  fmtDate,
  fmtDue,
  fmtDuration,
  fmtSize,
  isHttp,
  itemTitle,
  originOf,
  reenrichToast,
  resultLine,
  resultMark,
  sectionLabel,
  toLocalInput,
} from "./cards.js";
import { closeMenu, openMenu } from "./nav.js";

// The item fields the top of the item view shows, above the Owner's note and below it; a half is rebuilt only when
// one of its fields changes.
const HEAD_FIELDS = [
  "kind", "url", "title", "text", "source", "author", "sender", "file_name", "file_size", "file_mime", "duration_s",
  "workflow", "thumb", "tg_message_id",
]; // prettier-ignore
const BODY_FIELDS = [
  "gist", "created_at", "status", "enrichment_status", "enrichment_error", "caption", "transcript",
]; // prettier-ignore
const keyOf = (item, fields) => JSON.stringify(fields.map((field) => item[field]));

// Shows `item` in `host` instead of `list` (`scrolls`: the list's scrollers, restored on close); `fresh` skips the first re-fetch; `focus`: "due" opens the reminder
// field, "sections" every Section's chip. hooks: sections (all, in order), changed(item), deleted(id),
// status(item, status, extra) (the main button: the list makes the change and offers the way back), closed(),
// visible() (false once the view is left). Returns { close }.
export function openDetail({ list, scrolls, host, item, fresh = false, focus = null, ...hooks }) {
  const state = {
    detail: item,
    open: true,
    rev: 0, // bumps when the Owner starts a change, so an older copy fetched in the background is dropped
    busy: false,
    draft: null, // unsaved text
    noteOpen: false, // a link's note shows its field, not the quote
    dueOpen: false, // «+» was tapped and no Due is saved yet
    sectionsOpen: focus === "sections", // every Section's chip shows, not only the item's own
    main: null, // the Status the main button was last set for
  };
  let pollTimer = 0;
  let pollStep = 0;
  const listScroll = scrolls.map((node) => node.scrollTop); // display:none drops a scroller's offset, so it is put back on close
  const parts = build();
  sync(item);
  list.hidden = true;
  host.hidden = false;
  setBack(close);
  host.scrollTop = 0;
  document.addEventListener("visibilitychange", onReturn);
  if (focus === "due") openDue();
  if (!fresh) freshen(); // a list copy can be minutes old

  function close() {
    if (!state.open) return;
    state.open = false;
    clearTimeout(pollTimer);
    document.removeEventListener("visibilitychange", onReturn);
    closeMenu();
    host.hidden = true;
    host.replaceChildren();
    list.hidden = false;
    setBack(null);
    hideMainButton();
    scrolls.forEach((node, i) => (node.scrollTop = listScroll[i]));
    hooks.closed();
  }

  // Quietly picks up anything newer than the copy on screen.
  async function freshen() {
    if (state.busy) return; // a reply sent before the change lands could undo it on screen
    const rev = state.rev;
    let fresh;
    try {
      fresh = await api(`/notes/items/${state.detail.id}`);
    } catch (error) {
      if (error instanceof AuthError) handleError(error); // anything else: the copy already on screen will do
      return;
    }
    if (!state.open || rev !== state.rev || state.busy) return;
    if (JSON.stringify(fresh) !== JSON.stringify(state.detail)) {
      state.detail = fresh;
      sync(fresh);
      hooks.changed(fresh);
    }
  }

  // Enrichment usually settles within seconds: while the item is still pending, check back quietly, less often each time.
  function schedulePoll() {
    clearTimeout(pollTimer);
    if (!state.open || !hooks.visible() || isHalted() || document.visibilityState !== "visible") return;
    if (state.detail.enrichment_status !== "pending") {
      pollStep = 0;
      return;
    }
    pollTimer = setTimeout(async () => {
      pollStep += 1;
      await freshen();
      schedulePoll();
    }, pollDelay(pollStep, [state.detail]));
  }

  function onReturn() {
    if (document.visibilityState === "visible") schedulePoll();
  }

  // One change at a time: a second tap would be built from state the first one is about to replace.
  async function act(fn) {
    if (state.busy) return undefined;
    state.busy = true;
    parts.box.classList.add("busy"); // the box, not the whole view: «⋮» stays tappable
    try {
      return await attempt(fn);
    } finally {
      state.busy = false;
      parts.box.classList.remove("busy");
    }
  }

  // `preview` is shown at once and dropped if the server says no; the server's item then replaces it.
  async function patch(body, preview = {}) {
    if (state.busy) return null;
    const before = state.detail;
    state.rev += 1;
    sync({ ...before, ...preview });
    const updated = await act(() => api(`/notes/items/${before.id}`, { method: "PATCH", body }));
    if (!updated) {
      if (state.open) sync(before);
      return null;
    }
    hooks.changed(updated);
    if (!state.open) return updated;
    state.detail = updated;
    if ("text" in body && parts.area.value === body.text) state.draft = null; // else typing went on meanwhile
    sync(updated);
    haptic("success");
    return updated;
  }

  function build() {
    const bar = el("div", "bar");
    const more = el("button", "icon-btn big", "⋮");
    more.setAttribute("aria-label", "Ещё");
    more.onclick = () => openMenu(more, menuItems(), { align: "right" });
    const right = el("div", "right");
    right.append(more);
    bar.append(el("h1", null, "Задача"), right);
    const box = el("article", "detail");
    const head = el("div", "stack");
    const body = el("div", "stack");

    // Collapsed, the row shows the item's own Sections and any chip opens the rest; open, a chip files and unfiles.
    const sectionRow = el("div", "chip-row");
    const sectionButtons = new Map();
    for (const section of hooks.sections) {
      // From the bot is a BotResult's own Section, and only its: it never leaves it and is never in Other.
      const result = state.detail.kind === "bot_result";
      if (section.slug === (result ? OTHER : FROM_BOT)) continue;
      const locked = section.slug === FROM_BOT;
      const chip = el("button", locked ? "chip filter locked" : "chip filter", sectionLabel(section));
      chip.style.setProperty("--chip", section.color);
      if (locked) chip.setAttribute("aria-disabled", "true");
      chip.onclick = () => {
        if (!state.sectionsOpen) showSections(true);
        else if (!locked) toggleSection(section.slug);
      };
      sectionButtons.set(section.slug, chip);
      sectionRow.append(chip);
    }
    const sectionsToggle = el("button", "chip filter link");
    sectionsToggle.onclick = () => showSections(!state.sectionsOpen);
    sectionRow.append(sectionsToggle);
    const footnote = el("div", "hint"); // the Sections a Main Section took the item from (notes ADR-0014)

    // Why a link was saved stands right under its title, as a quote that opens into the field. Every other item keeps
    // the open field at the bottom.
    const folds = state.detail.kind === "link";
    const noteTitle = el("h3");
    const field = el("div", "field");
    const area = el("textarea", "textarea");
    area.name = "text";
    area.rows = folds ? 3 : 4;
    area.maxLength = 4096;
    const save = el("button", "btn small", "Сохранить");
    area.oninput = () => {
      const unchanged = area.value === (state.detail.text || "");
      state.draft = unchanged ? null : area.value;
      save.disabled = unchanged;
    };
    const buttons = el("div", "chip-row");
    buttons.append(save);
    save.onclick = async () => {
      const saved = await patch({ text: area.value });
      if (saved && folds && state.open && state.draft == null) showNote(false);
    };
    field.append(area, buttons);
    const quote = el("button", "quote");
    quote.onclick = () => showNote(true);
    if (folds) {
      area.setAttribute("aria-label", "Моя пометка");
      const cancel = el("button", "btn small ghost", "Отмена");
      cancel.onclick = () => {
        state.draft = null;
        showNote(false);
      };
      buttons.append(cancel);
    }

    // One row of fixed height holds «+», or the input with «×»: opening it moves nothing.
    const dueRow = el("div", "due-row");
    const dueAdd = el("button", "btn small ghost", "+ Напомнить");
    dueAdd.onclick = openDue;
    const dueInput = el("input", "input due-input");
    dueInput.type = "datetime-local";
    dueInput.name = "due";
    dueInput.onchange = () => moveDue(dueInput.value);
    const dueClear = el("button", "btn small ghost", "×");
    dueClear.setAttribute("aria-label", "Убрать напоминание");
    dueClear.onclick = removeDue;
    dueRow.append(dueAdd, dueInput, dueClear);

    const above = folds ? [quote, field] : [];
    const below = folds ? [] : [noteTitle, field];
    box.append(head, ...above, body, el("h3", null, "Секции"), sectionRow, footnote, el("h3", null, "Напоминание"), dueRow, ...below);
    host.replaceChildren(bar, box);
    return {
      box, head, body, folds, quote, field, sectionButtons, sectionsToggle, footnote, noteTitle, area, save,
      dueAdd, dueInput, dueClear,
    }; // prettier-ignore
  }

  function menuItems() {
    const items = [];
    if (state.detail.tg_message_id) items.push({ icon: "💬", label: "Открыть в чате", run: showInChat });
    if (state.detail.enrichment_status !== "pending" && state.detail.kind !== "bot_result") {
      items.push({ icon: "↻", label: "Разобрать заново", run: reenrich });
    }
    if (items.length) items.push({ sep: true });
    items.push({ icon: "🗑", label: "Удалить", tone: "danger", run: deleteForever });
    return items;
  }

  // The main button closes the view: the list changes the Status and offers the way back. Text typed and not
  // saved goes along in the same request, and the view then waits for the answer: a refusal must not lose it.
  async function flip() {
    if (state.busy) return;
    const shown = state.detail;
    const next = shown.status === "todo" ? "done" : "todo";
    if (state.draft == null) {
      hooks.status(shown, next, {}); // before close(): the list then holds its refresh until the answer
      close();
      return;
    }
    const saved = await act(() => hooks.status(shown, next, { text: parts.area.value }));
    if (saved && state.open) close();
  }

  function showSections(open) {
    haptic("select");
    state.sectionsOpen = open;
    resize(parts.box, () => sync(state.detail));
  }

  function showNote(open) {
    haptic("select");
    state.noteOpen = open;
    resize(parts.box, () => sync(state.detail));
    (open ? parts.area : parts.quote).focus({ preventScroll: true });
  }

  async function toggleSection(slug) {
    if (state.busy) return;
    haptic("select");
    const next = new Set(state.detail.sections.map((section) => section.slug));
    const wasOn = next.delete(slug);
    if (!wasOn) next.add(slug);
    const lastOne = wasOn && !next.size && slug !== OTHER;
    const preview = { sections: hooks.sections.filter((section) => next.has(section.slug)) };
    const updated = await patch({ sections: [...next] }, preview);
    if (updated && lastOne) toast("Перенёс в «Остальное»");
  }

  function openDue() {
    if (state.busy) return;
    haptic("select");
    state.dueOpen = true;
    sync(state.detail);
    parts.dueInput.min = toLocalInput(new Date());
    parts.dueInput.focus();
    try {
      parts.dueInput.showPicker?.();
    } catch {
      // a browser without a picker still takes typing
    }
  }

  async function moveDue(value) {
    const when = value ? new Date(value) : null;
    if (!when || Number.isNaN(when.getTime())) {
      sync(state.detail);
      return;
    }
    if (when.getTime() <= Date.now()) {
      toast("Это время уже прошло");
      sync(state.detail);
      return;
    }
    const due = when.toISOString();
    const updated = await patch({ due }, { due_at: due });
    if (updated) toast("⏰ " + fmtDue(updated.due_at));
  }

  async function removeDue() {
    if (state.busy) return;
    haptic("select");
    state.dueOpen = false;
    if (state.detail.due_at) await patch({ due: null }, { due_at: null });
    else sync(state.detail);
  }

  async function reenrich() {
    if (state.busy) return;
    const id = state.detail.id;
    const queued = reenrichToast(state.detail);
    state.rev += 1;
    const updated = await act(() => api(`/notes/items/${id}/reenrich`, { method: "POST" }));
    if (!updated) return;
    hooks.changed(updated);
    if (!state.open) return;
    state.detail = updated;
    sync(updated);
    toast(queued);
  }

  async function deleteForever() {
    if (state.busy || !(await confirmAction("Удалить эту заметку навсегда?"))) return;
    const id = state.detail.id;
    state.rev += 1;
    const gone = await act(async () => {
      await api(`/notes/items/${id}`, { method: "DELETE" });
      return true;
    });
    if (!gone) return;
    toast("Удалено");
    hooks.deleted(id);
    close();
  }

  // The bot replies to the original message within a couple of seconds; the app gets out of the way, and text typed
  // and not saved would go with it.
  async function showInChat() {
    if (state.busy) return;
    if (state.draft != null && !(await confirmAction("Пометка не сохранена и пропадёт. Открыть чат?"))) return;
    const shown = await act(() => api(`/notes/items/${state.detail.id}/show`, { method: "POST" }));
    if (!shown) return;
    haptic("success");
    tg.close();
  }

  function headNodes(item) {
    const nodes = [];
    const title = itemTitle(item);
    nodes.push(item.kind === "link" && isHttp(item.url) ? externalLink(item, title) : el("h2", "title", title));
    const origin = originOf(item);
    if (origin) nodes.push(el("div", "origin", origin));
    const file = fileOf(item);
    if (file) nodes.push(item.tg_message_id ? fileButton(item, file) : el("div", "origin", `${file.mark} ${file.line}`));
    return nodes;
  }

  // What an item keeps in the chat: a File, a Voice or a BotResult; null for the rest.
  function fileOf(item) {
    const line = (...parts) => parts.filter(Boolean).join(" · ");
    if (item.kind === "file") return { mark: "📎", line: line(item.file_name || "Файл", fmtSize(item.file_size)) };
    if (item.kind === "voice") return { mark: "🎤", line: line("Голосовое", item.duration_s && fmtDuration(item.duration_s)) };
    if (item.kind === "bot_result") return { mark: resultMark(item), line: resultLine(item) };
    return null;
  }

  function fileButton(item, { mark, line }) {
    const button = el("button", "file");
    const icon = el("span", "icon", mark);
    const info = el("span", "info");
    info.append(el("span", "line", line), el("span", "go", "Открыть в чате"));
    button.append(icon, info, el("span", "arrow", "↗"));
    button.onclick = showInChat;
    if (item.thumb) {
      const img = el("img");
      img.alt = "";
      apiImageUrl(`/notes/items/${item.id}/thumb?v=${item.thumb}`).then((url) => {
        if (!url) return;
        img.src = url;
        icon.replaceChildren(img); // the mark stands in until then
      });
    }
    return button;
  }

  function bodyNodes(item) {
    const nodes = [];
    if (item.gist) nodes.push(el("div", "gist", item.gist));
    if (["pending", "failed"].includes(item.enrichment_status)) nodes.push(enrichmentBadge(item));
    if (item.transcript) {
      const details = el("details", "caption");
      details.open = true;
      details.append(el("summary", null, "Расшифровка"), el("p", null, item.transcript));
      nodes.push(details);
    }
    if (item.caption) {
      const details = el("details", "caption");
      details.append(el("summary", null, "Описание"), el("p", null, item.caption));
      nodes.push(details);
    }
    nodes.push(el("div", "hint", "Сохранено " + fmtDate(item.created_at) + (item.status === "done" ? " · ✓ готово" : "")));
    return nodes;
  }

  function quoteNodes(text) {
    const label = el("span", "label", text ? "Моя пометка" : "＋ Добавить пометку");
    if (!text) return [label];
    label.append(el("span", "edit", "Изменить"));
    return [label, el("span", "words", text)];
  }

  // Brings the view in line with `item`: only what differs is touched.
  function sync(item) {
    const { sectionButtons, sectionsToggle, footnote, noteTitle, area, save, dueAdd, dueInput, dueClear } = parts;
    slot(parts.head, keyOf(item, HEAD_FIELDS), () => headNodes(item));
    slot(parts.body, keyOf(item, BODY_FIELDS), () => bodyNodes(item));
    if (parts.folds) {
      slot(parts.quote, item.text || "", () => quoteNodes(item.text));
      parts.quote.hidden = state.noteOpen;
      parts.field.hidden = !state.noteOpen;
    }
    const current = new Set(item.sections.map((section) => section.slug));
    for (const [slug, button] of sectionButtons) {
      button.classList.toggle("on", current.has(slug));
      button.hidden = !state.sectionsOpen && !current.has(slug);
    }
    setText(sectionsToggle, state.sectionsOpen ? "Свернуть" : "Изменить…");
    const foot = (item.footnote ?? []).filter((section) => !current.has(section.slug));
    setText(footnote, foot.length ? `Ещё подходит: ${foot.map(sectionLabel).join(" · ")}` : "");
    footnote.hidden = !foot.length;
    setText(noteTitle, item.kind === "note" ? "Текст заметки" : "Моя пометка");
    const saved = item.text || "";
    if (state.draft == null && area.value !== saved) area.value = saved;
    save.disabled = area.value === saved;
    const dueShown = Boolean(item.due_at) || state.dueOpen;
    dueAdd.hidden = dueShown;
    dueInput.hidden = !dueShown;
    dueClear.hidden = !dueShown;
    if (document.activeElement !== dueInput) dueInput.value = item.due_at ? toLocalInput(item.due_at) : "";
    if (state.main !== item.status && state.open && !isHalted()) {
      state.main = item.status;
      mainButton(item.status === "todo" ? "✓ Готово" : "↩ Вернуть в «Сделать»", flip);
    }
    schedulePoll();
  }

  return { close };
}
