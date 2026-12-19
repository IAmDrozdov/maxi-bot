# Notes — glossary

A single owner's "save for later" store: things captured from a phone through the maxi-bot
Telegram bot, filed into Sections automatically, looked through and corrected in the Mini App.
Kept apart from the repo-level `CONTEXT.md` because some words mean something else there
(**Source** most of all).

## Language

**Owner**:
The one person the bot answers and the Mini App serves.
_Avoid_: user, admin, account

**Item**:
One saved thing — a Link, a Note, a File, a Voice or a BotResult.
_Avoid_: entry, record, post, bookmark, запись

**Link**:
An Item whose content is the one URL in its Capture, optionally with the Owner's Annotation.
_Avoid_: bookmark, url item

**Note**:
An Item that is text with no URL, or with more than one; the text is kept whole.
_Avoid_: memo, message, text item

**File**:
An Item that is a photo, video or non-text document sent to the bot; Telegram keeps the bytes, notes keep the `file_id` and a preview image.
_Avoid_: attachment, upload

**Voice**:
An Item that is speech sent to the bot — a voice message or a round video message; Telegram keeps the bytes, notes keep the `file_id` and its Transcript.
_Avoid_: audio, recording, голосовуха

**BotResult**:
An Item that is something the bot made for the Owner — a document or audio a Workflow returned — put aside for later from the bot's own message; Telegram keeps the bytes, notes keep the `file_id` and that message. It has no Enrichment: what it is was known when it was made.
_Avoid_: document, deliverable, output, File (a File is sent to the bot, not made by it)

**Reminder**:
Any Item, of any kind, that has a Due; removing the Due makes it a plain Item again. Not a kind of its own.
_Avoid_: alarm, notification, task, напоминалка

**Due**:
The moment a Reminder is for; the bot sends the Reminder back to the Owner then, and the Owner can move it later. Stored in UTC, read in the Zone.
Enrichment's Due (`reminders.fill_from_filing`) fills an empty Due and never replaces one; one not after the Capture moment is a misread and dropped; one already passed is kept and sent at once, but not announced; the Notice carries a Due to announce only when the Item is todo and the Due is ahead. A re-sent Capture's own words (`reminders.request_due`) replace any Due and reopen the Item when the Due is ahead; otherwise, and on any failure after the Item is saved, nothing changes.
_Avoid_: deadline, remind time, trigger, срок

**Overdue**:
A Reminder whose Due has passed while its Status is still todo; read off the clock, never set, and not a Status value. A done Item is never Overdue.
_Avoid_: late, expired, missed

**Transcript**:
The text of what is said in a Voice, written by Enrichment and never edited by the Owner.
_Avoid_: text, caption, расшифровка

**Sender**:
Who a forwarded Capture came from — a person, a chat or a channel. Never the Author.
_Avoid_: author, from, forwarder

**Annotation**:
The Owner's own words sent alongside a Link, or a short text the Owner sent in the same second just before a share or forward, which then goes with that Capture instead of being one (ADR-025).
_Avoid_: note, comment, caption

**Capture**:
Sending the bot a message that becomes exactly one Item. In code: `notes.capture.capture` takes a *Text* (the Owner's words and the links hidden behind them) or an *Attachment* (a photo, video, document, voice or round video as Telegram describes it) with an *Origin* (the chat and message to acknowledge on, and the Sender), and answers with the Item, its Acknowledgement, its Due line and whether Enrichment starts.
Putting a BotResult aside with the button under the bot's own message is a Capture too; the Item is that message.
_Avoid_: save, ingest, submit, forward

**Acknowledgement**:
The bot's single reaction on the Owner's Capture message, saying whether to wait, nothing to do, or take a look; the bot leaves no message of its own, except the Due line a Notice asks for and, for a long text, the transient voice offer (ADR-024).
Three states: *wait* (✍, Enrichment running), *saved* (in notes, a duplicate included: shown as the emoji of the Item's first Section, 👌 if none), *look* (👎: Capture failed, or Enrichment ended failed). In code `notes.capture.Acknowledgement`; the emoji are the bot's rendering (`notes_ui.reaction_of`).
A BotResult's Acknowledgement goes on the bot's own message, and the button that Captured it goes away.
_Avoid_: confirmation, receipt, card, reply, ack (in prose)

**Section**:
A category the Owner files Items under; an Item is in one or more. Its emoji is one of the Bot API's reaction emoji, distinct per Section, because it is also the *saved* reaction in the chat.
_Avoid_: tag, folder, category, label, list, cluster

**Other**:
The built-in Section that cannot be deleted and holds every Item that would otherwise have no Section.
_Avoid_: misc, uncategorised, inbox, unsorted

**From the bot**:
The built-in Section («От бота») that cannot be deleted and holds every BotResult and nothing else. A BotResult never leaves it, though the Owner may file it under other Sections as well; the Classifier never files into it.
_Avoid_: documents, results, saved, inbox

**Main Section**:
A Section the Owner marked «Главная». When the Classifier picks it, the Item goes only into it; the other picks become the Item's Footnote (ADR-0014). When the Owner's own words name another Section as a topic or project, that Section takes the Item instead, and the Main Section is left out of both (ADR-0015). Other and From the bot are never Main.
_Avoid_: priority section, primary, pinned, exclusive

**Footnote**:
The Sections the Classifier also picked for an Item that a Main Section, or a Section the Owner named instead of it, took. The Item's row and card show them, but the Item is not in them. Only the Classifier writes a Footnote, and it never names a Section the Item is in.
_Avoid_: also, secondary sections, extra tags, сноска (in code)

**Filing**:
The set of Sections an Item is in; assigned by the Classifier at Capture, changed by the Owner afterwards. A Footnote is not part of it.
_Avoid_: tagging, categorisation, classification result, pre-clustering

**Classifier**:
The swappable LLM-backed component that produces an Item's Filing and Gist, and its Due when the Item's text asks to be reminded.
_Avoid_: AI, model, LLM (in domain talk)

**Enrichment**:
What is fetched and derived for an Item after Capture: title, Source, Author, caption, thumbnail, a Voice's Transcript, Gist.
_Avoid_: scraping, processing, decoding, metadata

**Thumbnail**:
The small square picture an Item's row shows, cut during Enrichment from a Link's cover or a File's preview and kept with the Item; never loaded from the Link's site.
_Avoid_: cover, preview, image, обложка

**Gist**:
The one-or-two-sentence Russian summary of an Item written by the Classifier.
_Avoid_: summary, description, суть, TL;DR

**Author**:
The person or channel who made a Link's content; not who sent it (that is the Sender).
_Avoid_: creator, owner, sender

**Source**:
The platform or site a Link came from (YouTube, Instagram, TikTok, a domain).
_Avoid_: provider, origin, site

**Status**:
Whether the Owner has taken an Item up yet: todo, or done once they have — a series they started watching is done. There is no in-progress value.
_Avoid_: state, stage, progress, viewed, started, archived, open, closed

**Dashboard**:
One of the two Modes of the notes Place (the other lists Items), infographics only: how many Items are todo and how many of them are Overdue, how many were Captured and done each day, and how the todo Items spread over Sections; tapping a Section there, or the Overdue count, opens it in the other Mode.
_Avoid_: overview, home, stats, обзор

**Search**:
Finding Items in the Mini App by the words in their text fields, across every Section and both Statuses; each Item comes up once.
_Avoid_: filter, find, lookup

**Zone**:
The Owner's IANA time zone, remembered from the Mini App's `tz`; UTC until the app first opens. Every Due is stored in UTC and read in the Zone, and the Dashboard's days are the Zone's.
_Avoid_: timezone, tz (in prose), offset, locale

**Notice**:
What the domain tells the interface when Enrichment lands or a Due is decided: the Item as stored, and the Due to name to the Owner when the Item just became a Reminder whose Due is still ahead.
_Avoid_: event, callback payload, result, flag

**List**:
A named reading of Items the Mini App shows, with its own scope, order and count: a Section on one Status (`InSection`), «Просрочено» (`Overdue`), Search, or a Recheck of given Items as they are now. A Section is not a List; a List is what a Section shows on one Status.
_Avoid_: filter, query, view, feed, группа

**Browse**:
Reading Sections and Items from inside the bot.
_Avoid_: view, list, search
