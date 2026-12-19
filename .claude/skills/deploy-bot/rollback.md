# Rolling back a deploy

A deploy that changes an image tags the one it replaced as `:previous` (the bot's, the Funnel's and
warp's) and notes which ones moved, so the fast rollback needs no rebuild. Run it from the commit you
go back to, because it also ships that tree:
```bash
./infrastructure/deploy.sh --rollback
```
It undoes the last deploy only: `previous` moves on every deploy that changes the image. To keep a
point across several deploys, tag it yourself (`docker tag maxi_bot:latest maxi_bot:rollback-<n>` on
the droplet) and delete the tag when it is no longer needed. The droplet has no git history, so going further back means redeploying older
code from your machine:
```bash
git stash            # or check out the last good commit
./infrastructure/deploy.sh
git stash pop
```
The sqlite volume (`/data/telegram_bot.sqlite3`, `/data/notes.sqlite3`) is untouched by
deploys; settings, usage history and notes survive. Before a schema-affecting change,
take a Backup (ADR-018; `infrastructure/README.md` "Backups"). Never copy the WAL files by hand:
```bash
SSH_KEY=~/.ssh/<key> uv run python infrastructure/backup.py run --force
```
