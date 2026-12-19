# ADR-021: The Mini App navigates by Place and Mode, and an Item is closed from the list

Status: Accepted (2026-10-10). Supersedes ADR-020 decision 4 (tabs, the toggle, opening on the Dashboard); amends ADR-016 (decision 5: what a launch opens) and ADR-019 (decision 3: the phone also keeps the navigation memory). Amended 2026-10-11: a rail button also shows the first ten characters of the Section's name under its mark; the rail is 64 px wide and 6 px from the list, which leaves the list 298 px of a 400 px page. Measured that day in headless Chrome at 400 × 644 on the demo data: 298 px still shows six «Работа» Items, 296 px shows five (decision 4). Amended 2026-10-11 again: the selected Section's name and count stand in the title row after the Place button — a caption with the rail, a button that opens the Sections without it — and no longer in a row of their own above the list, so the first Item is 28 px higher (32 px with the rail hidden); the name is cut with «…» when the row is short (the owner kept the Mode word rather than give its room to the name), and «✓» marks the «Готово» list there (decisions 1 and 4). Amended 2026-10-11 (decision 3: a second launch link). Amended 2026-10-18: the page itself no longer scrolls. The title row and the notes Section rail are pinned by a flex-column shell (`html`/`body` as tall as Telegram's viewport, `overflow: hidden`), not by `position: sticky`; only `main` (diary, Dashboards, Расходы) or, on «Заметки · записи», the list column and the rail, each by itself, scroll. This reverses the rejected «Pinning the rail» below and adds an iPhone check to the Consequences. Amended 2026-12-19: seven changes to the list, Search, the Item view and the notes Dashboard (last section).

## Context

Measured on 2026-10-10 in the owner's main client, Telegram for macOS (a 400 × 644 px page): the tab row and
the `[Дашборд | …]` toggle of ADR-020 took 106 px of every screen; the first Item of «Работа» sat 608 px
down the list (195 px when coming from the Dashboard), so none of its seven Items was fully visible; closing it
took three taps and a scroll; and the Item view began 156 px down. Every launch opened the notes Dashboard,
while the owner comes to pick a task in one Section and close it, or to write today's diary Entries. The app
remembered nothing between launches. The owner chose the design below from three navigation models, then
from four refinements of the third.

## Decision

1. **Two Places, each with two Modes, behind one title row.** The Places are «Заметки» and «Дневник»; a Mode
   is «записи» (the working view) or «дашборд». The only permanent navigation is a 48 px row: a button that
   names both («Заметки · записи ▾») and, to its right, the working view's own actions. The button opens a
   menu: one row per Place with a `[Записи | Дашборд]` segment, then «⚙️ Расходы». A tap on a Place's name
   opens it in the Mode it was left in, which the segment shows; a tap on a segment opens that Mode.
2. **A nested screen has no title row.** «Расходы», the Item view, the Section form and the diary's Week, Day,
   Month and Year are left with Telegram's back button. A client without one (Bot API below 6.1) gets a
   single «← Назад» button from the shell.
3. **The app remembers where the Owner was.** The last Place, each Place's Mode, the selected Section and
   whether the rail is shown are kept on the phone next to the snapshots (key `nav_v1`), and a 401 or 403
   wipes them too. A first launch opens «Заметки · записи». The «Готово» list, Search, an open Item, the
   diary's Week and the scroll position are not remembered. `/?item=<id>` opens that Item over the notes list
   whatever is remembered and leaves the memory alone. `/?place=diary` (the diary Nudge's «✍️ Записать», added
   2026-10-11) opens «Дневник · записи» the same way. The Owner's Zone is reported on every launch, since
   the notes Dashboard is no longer the first screen.
4. **The notes list is a Section rail and one Section.** The rail has a button per Section (its emoji, or the
   first two letters of its name), «⏰» above them while anything is Overdue, and below them «✓» (the
   «Готово» list: one Status for the whole list, «Сделать» again at the next launch) and «✏️» (Section edit
   mode, as before). «◧» in the title row hides the rail; the Section's header then opens the list of
   Sections. «🔍» puts the Search field in place of the title row.
5. **An Item is a row, not a card.** The title (underlined when it is a link, which a tap opens), up to two
   lines of where it came from and its gist, then its Due or the state of its Enrichment, and a 36 px
   Thumbnail. The Section chips and the Owner's annotation show only in the Item view.
6. **One set of actions on an Item, reached four ways.** «⋮» in the row, a right click and a long press open
   the same menu: «✓ Готово» (or «↩ Вернуть в «Сделать»»), «⏰ Напомнить», «🗂 Секции…», «💬 Открыть в чате»,
   «↻ Разобрать заново» after a failed Enrichment, «🗑 Удалить». Swipes are shortcuts to it: left shows «Ещё»
   and «Готово», further left closes the Item, right opens its Due. Nothing is reachable by a gesture or by
   hovering alone. Closing shows at once and offers «↩ Вернуть» for four seconds; both are real Status
   changes, never a delayed one, and deleting keeps its confirm (notes ADR-0010).
7. **The Item view** has a row «Задача» with «⋮» (show in the chat, enrich again, delete). «✓ Готово» is
   Telegram's main button; pressing it saves an unsaved annotation, returns to the list and offers the same
   «↩ Вернуть». The Sections collapse to the Item's own and «Изменить…».
8. **The diary's working view is today's Day editor.** The Week is a nested screen, opened by «Неделя ›» or
   by the line under the editor, so «+ Добавить запись» is gone. A Day on the diary Dashboard opens its Week
   in «записи». In the editor an Entry has «+» (raise) and «✏️»; deleting it is inside the edit.

## Considered and rejected

- **One row with a «Заметки | Дневник» switch and Section chips above a single list.** The chips grow with
  the Sections: twelve take two or three lines, twenty would take four.
- **A bar pinned to the bottom of the window.** It costs 56 px of a 644 px window on every screen, and
  pinning was that design's own main risk: a sticky row has already slid under Telegram's header on iOS.
- **A title menu listing all five destinations.** Two Places with a Mode segment say the same in two rows
  and show which Mode a Place will open in.
- **A Mode switch inside the title button.** One tap less to change Mode, but it takes the room the working
  view's own actions need.
- **Swipes as the only way to close an Item.** A gesture nobody can see; «⋮» stays and the swipe speeds it up.
- **Staying on the Item view after «✓ Готово».** The Owner closes a task and goes on to the next one.
- **Pinning the rail.** Left to scroll with a long Section until it is checked on an iPhone, where a sticky
  row once slid under Telegram's header. Reversed 2026-10-18 (owner: only the list scrolls): the rail and the
  title row stay put because the shell is a fixed-height flex column, which has no `sticky` to slide under the
  header; the rail scrolls by itself when the Sections outgrow the window.

## Consequences

- Any place is two taps away instead of one or two; in return every screen gains 58 px, six of seven «Работа»
  Items fit the window, and closing the first one is two taps or one swipe.
- Telegram's main button is used for the first time: it must be hidden on every way out of the Item view.
- The phone holds a few more bytes of the Owner's state (`nav_v1`); nothing new is stored on the server.
- Text in a row cannot be selected, and a long title is cut at about three lines instead of being clamped.
- Still to be checked on the owner's devices: a right swipe at the left edge on iOS, a two-finger trackpad
  swipe in Telegram for macOS, and a menu near the bottom edge on iOS.
- The shell is sized by `--tg-viewport-stable-height` (else `100dvh`), so it stays put when the keyboard opens.
  Still to be checked on an iPhone (2026-10-18): the title row does not clip under Telegram's header, and the
  keyboard over Search, the Section form or a diary field does not shift the shell. If it does, size it by
  `min(var(--tg-viewport-stable-height), 100dvh)`.
- An opened Item or Section form returns to the list at the offset it left, since `display: none` drops a
  scroller's `scrollTop` and the views save and restore it.

## Amendment 2026-12-19: closing in one click, and seeing more before a click

The Owner picked seven of eight proposals from a before-and-after prototype (2026-12-18). Places, Modes, the
navigation memory and the two Statuses stay as decided above.

1. **A circle on a todo row closes it** (extends decisions 5 and 6: a fifth way to «Готово», the first one with a
   single click). A stray click is answered by the same «↩ Вернуть»; a second click within 400 ms is ignored, because
   the next row folds up under the pointer. «Готово» and Search have no circles.
2. **«Выбрать секцию» comes before the heatmaps** on the notes Dashboard: ten Sections fit a 644 px window, not four.
3. **The Item view shows what is kept in the chat**: the name, the size or length, and the way to the message.
4. **Search lists an Item once**, todo first, with its Sections above the title and the match marked. This replaces
   the grouping by Section, where an Item in two Sections came up twice.
5. **A Link's Annotation stands under its title** as a quote; a tap opens the field (amends decision 7's layout).
6. **«→ Перенести…» in the row's menu** (extends decision 6) swaps the Section on screen for another in one change
   and keeps the rest; «🗂 Секции…» stays for editing the whole Filing.
7. **The rail counts Items** in the Status shown. The title row shrank to 17 px, so «Посмотреть» fits uncut.

Every change of height on these screens is animated over 350 ms, and not at all under `prefers-reduced-motion`.
Rejected by the Owner: today's spend and an interactive chart on «Расходы».

- The circle takes 30 px of a row's width, so a long title wraps one line sooner; six «Посмотреть» Items still fit.
- The page repeats the server's fold and the list of fields Search reads, only to show the match: a field added to
  `lists.SEARCH_COLUMNS` and not to `cards.js` is found but not explained.
- Not checked yet: the circle and the fold in Telegram for macOS and on an iPhone.
