# ADR-028: A security audit at 00:00 and 12:00 that prepares and deploys the fix

Status: Accepted (2026-12-19), amended 2026-12-27 (points 3 and 13). Replaces ADR-026 points 1, 3, 4
and 5 (the weekly scan). Extends ADR-017 (the deploy preflight, rollback) and ADR-018 (the Mac that
does the work).

## Context

The weekly scan (ADR-026) told the Owner about a fixable finding up to seven days late and left the
fix to the Owner. It matched one database, so a hole that only OSV, Ubuntu or GitHub knew stayed
unseen, and it did not look for compromised releases at all. On 2026-12-19 the Owner asked for a
check twice a day, a reaction within a day, fixes that install themselves, news in the bot's chat,
and a deploy that stays closed after a failed check. The Owner then chose: for the first week a
fix waits for a yes; messages go to the bot's chat; a security commit is also pushed; a compromised
package in production stops the bot at once.

## Decision

1. **Where it runs.** bb on the Owner's Mac starts `infrastructure/audit.py run` at 00:00 and 12:00
   (Warsaw) as a script automation. The Mac already holds the keys a fix needs, so no new machine
   gets them. A run missed in sleep starts on wake; bb may start it in a short dark wake, so the
   run holds the Mac awake while it lasts (`caffeinate`). The Backup's LaunchAgent keeps only the Backup.
2. **What it checks**, per project in its list: the live server, the lock files, the code (secrets
   in git history, dangerous Python calls) and the infrastructure files. The server check and the
   fixes exist for this repository only; other projects are read and reported.
3. **Facts decide, not a model.** Installed versions are compared with databases by each ecosystem's
   own version order: grype, OSV, Ubuntu's notices, GitHub's malware advisories, PyPI's quarantine,
   plus KEV and EPSS for attacks in the wild. A run that could not read a database is a failed run,
   and so is one whose database is too old to trust. A database that changes only with a new entry
   may stay quiet: Alpine, Go and KEV for 21 days, the other OSV files for five. At least one OSV
   file must have changed within two days, because OSV as a whole is never quiet that long.
4. **News cannot steer it.** News and changelogs are hostile text. A filter keeps what names an
   installed component, and a model without tools sorts that into a message for the Owner. Its
   answer can only become a message: the fixer reads databases and version numbers, never news.
   Every call carries two planted items, and a wrong answer on them fails the run. A sentence of the
   model that holds a link or a command is replaced by fixed words.
5. **Dangerous** means High or Critical, or in KEV, or EPSS from 0.1, or not yet rated in a part
   that faces the internet. The first good run of a day takes every dangerous finding. The later one
   takes only urgent ones: attacked, or in a part that faces the internet. The rest waits for the
   Sunday summary or stays silent.
6. **Only mechanical fixes**: rebuild the images (for OS packages, CPython and the Go standard
   library), raise a Go module, raise Tailscale, raise one Python package. Anything else is a
   message.
7. **Ten gates** stand before a deploy: the databases name the fixed version; one version changes;
   the major version stays; the release is a day old when its publisher signed it and three days old
   otherwise (a hole under attack does not wait), and the publisher is the same; the release is not
   withdrawn or malicious; the repository's checks and a new match are clean; the server holds
   exactly `main`; no job and no other deploy runs; the Mac is on power; one deploy a day unless
   urgent or approved.
8. **The fix** is made in a fresh clone of `main`, so nobody's unfinished work goes along. The new
   package is first imported in a macOS sandbox without network or keys. `deploy.sh` deploys the
   fix, then it is watched for ten minutes and scanned again on the server. Only then is it
   committed: fast-forward, or replayed when `main` moved meanwhile, or on a branch of its own when
   that conflicts. It is pushed when GitHub lacks nothing but this commit. A failure after the
   upload runs `deploy.sh --rollback` and leaves no commit. A rollback in full auto returns the
   audit to asking.
9. **Approval.** `fixMode` is `ask`: a prepared fix waits for the Owner's yes in bb's Automations
   tab, inside the run that found the hole. `auto` deploys without it and needs a DigitalOcean key
   that can change the firewall and nothing else. After a week the audit asks once whether to
   switch.
10. **A compromised release in production** needs two independent witnesses, at least one of which
    names the installed version and not the whole project. Then the containers that hold it stop,
    the volumes stay, the Owner gets a message with the keys to change, and deploys stay closed
    until `audit.py unfreeze`. One witness is a message.
11. **Failure is loud.** A failed run exits non-zero, and so does a run cut off by bb's timeout or by
    sleep (its reason says which), bb retries it twice, and the third failure
    sends one message. `deploy.sh` runs a new audit first when the last one failed or is older than
    26 hours, and stops when it fails. `SKIP_PREFLIGHT=1` is the emergency way past it, and a
    machine that never ran the audit deploys without it. A watchdog in the bot
    (`telegram_bot/audit_watchdog.py`) speaks when no good run was seen for 26 hours or a deploy
    hangs for an hour, because a sleeping Mac cannot speak.
12. **A green run proves itself.** The server returns a random code of this run and its own clock,
    and thirteen planted holes (old packages of every ecosystem, a secret, a dangerous call, an open
    port, false news) must be found. A missing proof fails the run. bb's Automations tab shows the
    proof first.

13. **The host takes `noble-updates` too**, not only `noble-security`: Ubuntu publishes a kernel fix to
    `-updates` first and to `-security` up to eight days later (Launchpad, 2026), and longer over the
    holidays. Only the running kernel counts as installed: apt keeps the previous one as a spare.

## Consequences

+ A published fix reaches production within a day, through the same checks as any other change.
+ Every run and every fix leaves a record that bb shows: what was checked, what was found, how it
  was fixed, and how the deploy went.
- It depends on the Mac being awake and online; the watchdog covers only the silence.
- The audit holds deploy rights on the Mac. The recipes are fixed code, the gates are read again
  right before the deploy, and the commit is one readable version line.
- The host also gets Ubuntu's ordinary bug fixes by itself, not only security ones.
- A release younger than a day waits, so a fix without known attacks can arrive a day after it is published.
- Each run opens the SSH gate for seconds and moves about 27 MB.
- A hole that no database lists is not found. News is the only early signal, and a person judges it.
