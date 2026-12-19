# Verifying a change without tests

The repo has no automated tests (ADR-001), so keep everything below in a scratch directory,
never in the repo. Climb this ladder until the change is covered, and report which rungs ran.

## 1. Static gate (always)

```bash
uv run pre-commit run --all-files   # ruff, format, check_layers; ty covers staged files only
uv run ty check                     # full type check; run it too
```

To confirm a new layer rule bites, plant a forbidden import (e.g. `import aiogram` under
`apps/`), check that `check_layers` fails, then remove it.

## 2. Smoke runs (real code paths, local)

```bash
uv run smoke <workflow> <path-or-url>            # preview + price are free; it asks before paying
uv run notes-smoke <url-or-text>                 # Capture + enrich one input on a throwaway database; --db PATH keeps one (it is written to); prints the Item
uv run notes-smoke http://169.254.169.254/       # the SSRF guard must refuse it
NOTES_CLASSIFIER_PROVIDER=fake uv run notes-smoke <url>   # offline classifier, no spend
```

The Mini App needs no bot token: `MINIAPP_INIT_SECRET` stands in for the derived key.

`uv run python tools/miniapp_local.py up` does all of the below in one step: throwaway DBs under
`.local/miniapp-local/` (seeded with 🧪 Items and Sections, or `--from-db-dir DIR` to copy
`notes.sqlite3` and `telegram_bot.sqlite3`; `up --demo` seeds the invented Russian data of the README pictures instead, and the default seed is unchanged), a random key per run (never the real `.env` values),
the server on `--port` (18083, 127.0.0.1 only) and the signed URL in `.local/miniapp_url.txt` (mode
600). That URL carries the test Owner's valid `initData`, so it is a credential for this run: open it, never
paste or print it. It expires after 24 h (`auth_date`); run `up` again then. The API takes it as
`Authorization: tma <initData>`. `down` stops the server and deletes the directory and the URL file.

```bash
T=$(mktemp -d); SECRET=$(python3 -c 'import hashlib,hmac;print(hmac.new(b"WebAppData",b"42:TEST",hashlib.sha256).hexdigest())')
OWNER_TELEGRAM_ID=100 TELEGRAM_DB_PATH=$T/b.sqlite3 NOTES_DB_PATH=$T/n.sqlite3 DIARY_DB_PATH=$T/d.sqlite3 MINIAPP_INIT_SECRET=$SECRET \
  uv run telegram-miniapp --port 18083
```

Sign test initData in a scratch script: `hash` is the hex HMAC-SHA256, keyed with `SECRET`, of the
sorted `key=value` lines (every field except `hash`, `signature` included); set `auth_date` to
now and `user` to `{"id":100,...}`. Then check `/api/usage`: no header → 401, the Owner → 200, another
user id → 403, a tampered `hash` → 401, an `auth_date` 25 h old → 401. To see the pages, open
`http://127.0.0.1:18083/#tgWebAppData=<url-encoded initData>&tgWebAppVersion=8.0&tgWebAppPlatform=web`
(`telegram-web-app.js` reads the hash; the app has no auth bypass). A plain browser has none of
Telegram's own controls, so press them from the console: `Telegram.WebView.receiveEvent("back_button_pressed", {})`
leaves a nested screen, `"main_button_pressed"` is «✓ Готово» on the Item view, and
`("popup_closed", { button_id: "ok" })` answers a confirm; `tgWebAppVersion=6.0` shows the shell's own
«← Назад». Use an isolated browser
context and device emulation for a phone viewport; do not resize the owner's window. A layout
change is not done until, at 320, 393 and 400 px (the last is Telegram for macOS), every Place, Mode and
nested screen has `scrollWidth == clientWidth`, every
form control computes to at least 16 px, and a `PerformanceObserver` on `layout-shift` reads 0
while a rail button, a chip or «✓» is tapped on a list that is already loaded. The page must not scroll
(the shell is fixed, ADR-021): at the same widths `document.scrollingElement.scrollHeight <= innerHeight` on
the notes list, the diary, both Dashboards, Расходы, the Item view and the Section form; the title row's
`top` does not change while the list column scrolls; the rail scrolls by itself when there are many Sections;
the list offset is back after the Item view and the Section form close; an edit-mode drag near the bottom
edge scrolls the list column; and a menu opened near the bottom edge stays inside the window. Simulate the
keyboard or a sheet with `Telegram.WebView.receiveEvent("viewport_changed", { height, is_state_stable: true,
is_expanded: true })`: the shell follows it.

Signed-curl List checks (one `notes.domain.lists` List per request; seed with `miniapp_local.py up`):
- `GET /api/notes/items?section=<id>&status=todo` → that Section's todo Items, newest first, with `total`;
- `…/items?overdue=true` → every Section, todo only, earliest Due first, none of them done;
- `…/items?q=🧪` → both Statuses, at most 100;
- `…/items?ids=1,2` → exactly those Items as they are now (the Recheck).

Signed-curl diary checks (`/api/diary/*`, ADR-020; a fresh server, entries made by the checks):
- no header → 401, another user → 403;
- `POST /entries {day,text}` answers the Day with the text trimmed; `PATCH` and `DELETE` answer the Day;
  whitespace-only, 121 characters, `2026-9-30` or `2026-02-30` → 422; 120 characters → 201;
- `PUT /marks` `fire` → `dead` → `null` clears; an unknown Mark → 422; a Mark-only Day shows in the Week;
- `POST /entries/{id}/raise` ×3 → week, month, year; a fourth → 422; `lower` ×3 back to day, a fourth → 422;
  an Entry at year Level still sits in its Week's `summary`;
- the Week of 30.09.2026 starts Monday 28.09; an Entry of 30.09 at week Level is a candidate in
  `/month?year=2026&month=9` and nowhere in October; raised, it moves into September's `summary`;
  edited, its new text shows there; deleted, it leaves every Summary;
- `POST /entries?tz=<zone>` with no `day` lands on today in that zone, and `/week?tz=` opens that Week;
- `/dashboard?tz=`: today empty and the two Days before written, then a Mark-only Day → `streak` 2;
  today written → 3; on an empty Year `best_month` and `top_entry` are null; best Month ties go to
  more Entries, then the earlier Month; `top_entry` is null when nothing repeats, a tie goes to the
  most recent;
- `/suggestions?prefix=Тр` → matching texts in any case, most frequent first; no prefix → the top five;
  `POST /suggestions/dismiss {text}` (204, any case) → the text is gone from `/suggestions` with and without a
  prefix, the sixth moves into the top five, `/dashboard` and `/week` are unchanged; `…/restore` brings it back;
  an empty or over-long text is a 422.

On the screen (the 🧪 seed): a first launch reads «Заметки · записи ▾» with the Section rail and one
Section's rows; the place menu reaches both Modes of both Places and «⚙️ Расходы» in two clicks; a reload
reopens the Place, Mode and Section left and keeps the rail hidden if it was; a launch on the diary still
stores the zone; a Section bar and «просрочено» on the notes Dashboard open «записи» on that Section;
`/?item=<id>` opens that Item whatever is remembered, and `/?place=diary` opens «Дневник · записи»; a plain
launch after either still opens what was remembered. In a row, «⋮», a right click and a long press open
the same menu; «✓ Готово» there, or a swipe to the left, takes the row away at once, sends one `PATCH` and
offers «↩ Вернуть» for 4 s; «✓» on the rail shows the «Готово» list. The circle in a row does the same in one
click, the row folds up, a double click closes one Item only, and an undo during the fold leaves one row, not two.
«→ Перенести…» sends one `PATCH` with the whole new Filing, and the rail's counts follow both ways. Search lists an
Item once with its match marked («перевел» finds «перевёл»), and ↑ ↓ Enter work, also after coming back from an
Item. On the Item view the main button closes the Item and returns to the list; a Link's quote opens into a field
that keeps the focus and the typed text when a background answer lands. «Дневник · записи» opens on today's editor with five suggestion chips; «×» on a chip hides it, the next one moves up and the
toast's «↩ Вернуть» brings it back (a reload keeps it hidden);
tapping 🔥 twice sets and clears the Mark; «Неделя ›» opens the Week, where «+» moves an Entry into «Итоги
недели» and the Month chip opens the Month, whose «+» moves a candidate into its Summary; a Day on the diary
Dashboard opens its Week; the back button returns from «Расходы» to the Place and Mode left. With
`/api/diary/*` held back, a warm reload still paints the diary Dashboard, today's editor and the Week from
the snapshot.

The build hash is computed at startup, so restart the server after editing a static file
(ADR-019). To see the request waterfall the way the phone does, turn on the MCP's "Fast 3G" (about
560 ms a request, near Funnel's cost). Read `performance.getEntriesByType('resource')`: a warm reload
should show every `/static/<build>/` file with `deliveryType: "cache"`, and the first paint before
the API answers (the snapshot). `curl -sI .../static/<build>/app.js` should say `immutable`, and
`/` should say `no-cache` with an ETag.

**Security audit** (`infrastructure/audit.py`, `infrastructure/security/`): a dry run reads production and every
database for real, in a throwaway state folder. It sends nothing, fixes nothing and writes nothing
to the droplet. Expect exit 0 and the text that bb shows, with five ✓ under «Прогон настоящий»:

```bash
SSH_KEY=~/.ssh/<key> uv run python infrastructure/audit.py run --dry-run
```

## 3. Offline bot harness (routing, cards, callbacks, no token)

Drive the real `Dispatcher` with synthetic updates and a recording session. This covers "who
handles what", button layouts, races and the silence a stranger gets. Anything the bot sends
comes back as a recorded Bot API call.

```python
import os, tempfile; T = tempfile.mkdtemp()
os.environ.update(OWNER_TELEGRAM_ID="100", TELEGRAM_DB_PATH=f"{T}/b.sqlite3",
                  NOTES_DB_PATH=f"{T}/n.sqlite3", OPENAI_API_KEY="sk-test")
# ↑ before importing anything from shared/telegram_bot: Settings is read at import

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message
from telegram_bot import db
from telegram_bot.access import AccessMiddleware
from telegram_bot import notes_runtime
from telegram_bot.cards import CardBook, DropOfferMiddleware
from telegram_bot.pairing import Pairing, PairingMiddleware
from telegram_bot.handlers import setup_routers
from telegram_bot.worker import JobQueue

class Rec(BaseSession):
    def __init__(self): super().__init__(); self.calls = []; self.mid = 1000
    async def close(self): pass
    async def stream_content(self, *a, **k): yield b""
    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, SendMessage):
            self.mid += 1
            return Message(message_id=self.mid, date=0, text=method.text,
                           chat=Chat(id=int(method.chat_id), type="private"),
                           reply_markup=method.reply_markup).as_(bot)  # .as_(bot) or edits fail
        return True

db.init_db()
bot = Bot(token="42:TEST", session=(tg := Rec()))
dp = Dispatcher(); dp["queue"] = JobQueue()
dp["notes"] = notes_runtime.build_runtime()  # or NotesRuntime(db=..., http=fake, classifier=FakeClassifier())
dp["cards"] = CardBook(intake=Stub())        # Stub: the Intake port below
dp["pairing"] = Pairing()
dp.update.outer_middleware(AccessMiddleware())
dp.message.outer_middleware(PairingMiddleware())     # as in __main__.py: first, then DropOffer
dp.message.outer_middleware(DropOfferMiddleware())
setup_routers(dp)
# await dp.feed_update(bot, Update(update_id=1, message=Message(..., from_user=User(id=100,...))))
# 100 is the Owner; any other id is a stranger
```

Voice-offer staleness compares message ids: feed Owner `message_id`s that keep rising past the Rec's
bot ids (`mid = tg.mid + 1`, then set `tg.mid = mid`), so they order correctly against each other and
against the status id of a card opened from a button; out of order, an offer is silently stale.
For a burst (two Owner messages before any bot reply), reserve both ids first (`tg.mid += 2`).
An Owner's short text with no link waits 1.5 s in `PairingMiddleware` (ADR-025): feed a text and the
message it annotates as two `asyncio.create_task(dp.feed_update(...))` started in order, as polling does,
with Telegram `date`s at most 1 s apart; awaiting each feed in turn keeps them two Items.

- **Network:** stub it at the `Intake` seam. `dp["cards"] = CardBook(intake=Stub())` where
  `Stub.scrape` returns a `ScrapedArticle` and `Stub.preview` a `Preview`; YouTube links then work
  offline. Give the notes runtime a fake `http`.
- **Callbacks:** feed `CallbackQuery(data=JobCB(action="save").pack(), message=<the card>)`.
- **Races:** start the message feed as a task, tap while the (stubbed) scrape sleeps, then
  assert on the final edit.
- **Worth asserting on every bot change:**
  - a stranger gets nothing: a message, a command, a button press and `/start <anything>` from
    another id record no call and add no database row, and neither does anything sent in a group;
  - the Owner's commands still reach their routers;
  - a single website link's card has 💾; an agent document's card and a command's link card have none;
  - a text of `BOT_POST_VOICE_MIN_WORDS` words gets a reaction and one offer reply (`[🔊 …] [✖️]`); ✖️
    and the Owner's next message delete it, Run keeps it as the job status, and a link or document card
    open at the time keeps its Run (the offer has its own slot); in a burst (a link or document, then a
    long text, before any bot reply) the long text still gets its offer. A file ending `.html` is a document card;
  - `routing.route(Incoming(...))` is a plain-value check, no Dispatcher needed: one assertion per
    `Kind`, with no sender to pass, including a captioned audio (`media="other"`) → `ignore`.
- **Reminders (notes ADR-0011):** the fake Classifier reads «напомни 2026-10-10 19:00» from a Note,
  an Annotation, a caption or a Transcript, so every kind of Capture can be made a Reminder offline;
  `NotesRuntime.remind_once(bot, now)` takes the clock, so a harness drives the reminder pass and
  asserts on the recorded replies; `reminders.claim_due(db, now=...)` and a stub `notify(notice)`
  check the claim and the Due line without a bot. `notes-smoke --now "YYYY-MM-DD HH:MM" --zone <IANA>` runs the real
  Classifier on a phrasing and prints the Due.
- **Nudge (ADR-020, amended):** `DiaryRuntime.nudge_once(bot, now)` takes the clock (an aware moment), so a
  harness over throwaway diary and notes stores drives the pass at any hour and asserts on the recorded
  message and its web_app button; set a non-UTC Zone first with `clock.remember_zone(notes_db, …)`.
  `domain.claim_nudge(db, day)` and `domain.nudge_day(local_now)` check the claim and the window without a bot.

## 4. Production, after `deploy.sh` (free)

```bash
./infrastructure/droplet.sh status 10m   # containers Up, healthz ok, 0 errors since the deploy (tracebacks, ERROR, notes disabled)
G=./infrastructure/ssh-gate.sh   # SSH is closed by default; the gate opens it for one command (ADR-017)
C="docker compose -f /opt/maxi_bot/src/infrastructure/docker/docker-compose.yml"
$G ssh "$C exec -T bot notes-smoke https://youtu.be/dQw4w9WgXcQ"
```

- **Agents:** preview and estimate every agent inside the new image. This is free and exercises
  parsing, pricing and the YouTube route through `warp`. `smoke` prints both and `echo n` refuses
  the paid prompt (so `smoke` itself exits 1); one gated call covers the three workflows and prints
  each one's `Total` line, or its `preview failed`/`estimate failed` reason:
  `$G ssh "$C exec -T bot sh -c 'echo Hello > /tmp/s.txt; for a in doc_translator:/tmp/s.txt pdf_tts:/tmp/s.txt yt_dub:https://youtu.be/dQw4w9WgXcQ; do printf %s: \${a%%:*}; echo n | smoke \${a%%:*} \${a#*:} 2>&1 | grep -E Total\|failed || echo no estimate; done'"`
- **Mini App:** on the droplet (outside your tailnet, so it is the public path), `curl -fsS
  $BOT_MINIAPP_URL/healthz` must answer and `/api/usage` without a header must be 401.
  `docker stats --no-stream` should sit inside the memory caps. The bot gives Items without a Thumbnail one at
  every start (`notes: thumbnail backfill {'made': …}` in its log). `$C exec -T bot notes-thumbs`
  runs the same pass by hand.
- **Rollback point:** `./infrastructure/deploy.sh --rollback` puts back the images the last deploy
  replaced (`infrastructure/README.md` "Deploy"). Tag a manual `maxi_bot:rollback-<n>` only to keep a point across more than one deploy, and take a
  Backup before a schema change (`SSH_KEY=… uv run python infrastructure/backup.py run --force`,
  ADR-018).

## 5. Telegram Web (the real chat), then the owner

Only production polls the bot token, so the real chat is the only place to exercise the menu
button, cards and `web_app` buttons. Every change the owner sees in Telegram ends here, run by the
`live-test` skill (`.claude/skills/live-test/`): a script the owner approves first, then a run in
the owner's logged-in Telegram Web through the `chrome-devtools` MCP. The skill's `telegram-web.md`
holds the guardrails and mechanics; which Chrome profile and which chat URL are machine facts in
`CLAUDE.local.md` (gitignored, because this repo is public). The agent runs every case itself;
voice and round-video messages come from the skill's `send_media.py`.
