# Going live on your own machine

Anyone can run their own copy: clone the repo, run one setup script, and the
assistant runs on that computer with its own database and its own Telegram bot,
which answers only the person who set it up.

Live v1 = statement PDFs through the inbox watcher (the books), the dashboard on
this computer only, the Telegram bot, and an optional nightly backup and start at
log-in. Gmail alert setup for new installs comes in v2; SMS later.

---

## New install

**You need:** Windows 10 or 11 (or macOS / Linux without the scheduling scripts),
Python 3.11 to 3.14, Docker Desktop (running; on Windows it uses WSL 2), Git, an OpenAI
API key with billing set up, a Telegram bot token (message @BotFather on Telegram, send
`/newbot`, copy the token), and PDF statements from a supported Indian bank or card.

```powershell
git clone https://github.com/ankit-sethi/finance-tracker
cd finance-tracker
python scripts/setup.py
```

The script is safe to re-run. It:

1. checks Python and Docker;
2. creates `.env` with random database passwords and asks for your OpenAI key and bot token;
3. copies `household.example.json` to `household.json` (edit it: the names printed on your
   statements and whose bank or card is whose);
4. offers to create `.venv` and install the app's packages into it;
5. starts Postgres in Docker (bound to this computer only) and creates the schema;
6. applies every migration, the views and the read-only database user for the SQL agent;
7. prints a one-time Telegram link;
8. on Windows, asks whether to start the assistant at log-in (off unless you say yes) and
   whether to back up the database every night (on unless you say no).

**Pair the bot:** start it with `python app/telegram_bot.py` (or
`powershell -ExecutionPolicy Bypass -File .\launch.ps1` on Windows),
then open the link on your phone and tap **Start**. The first account to send that code
becomes the only one the bot answers; everyone else is ignored. To move the bot to another
account later: `python scripts/setup.py --pair-telegram`, restart the bot, open the new link.

Then:

```powershell
python app/smoke_test.py               # use .venv\Scripts\python.exe if setup created .venv
powershell -ExecutionPolicy Bypass -File .\launch.ps1   # Windows: Postgres, dashboard, bot, inbox watcher
```

Import statements by dropping PDFs into `inbox\` (a password-protected PDF needs a
`<file>.pdf.password` text file next to it). The watcher imports, re-derives categories
and checks the books reconcile. The dashboard is at http://localhost:8000/dashboard. Then do the data-quality pass in step 6 ("V3 and V4") below.

On macOS or Linux everything except the PowerShell scripts works: start the API with
`cd app && uvicorn main_nlp_interface:app --host 127.0.0.1`, the bot and watcher with
`python app/telegram_bot.py` and `python app/watcher.py`, and schedule backups with cron.

---

## Upgrading an existing install

For a copy that was already running before this change (your database volume and data stay).

### 1. Update `.env` and `household.json`

Copy any new keys from `.env.example` into your `.env` (repo root):

| Key | What to put |
|---|---|
| `DB_PASSWORD` | The password your **current** volume uses (see note below). |
| `DB_READONLY_USER` | `expense_reader` (default). |
| `DB_READONLY_PASSWORD` | A new random password. Only the SQL agent uses it. |
| `TELEGRAM_ALLOWED_CHAT_IDS`, `TELEGRAM_PAIRING_CODE` | Leave empty; step 4 fills them. |

If you haven't already, copy `household.example.json` to `household.json` and fill it in.

> **About the DB password.** `docker-compose.yml` reads `DB_PASSWORD` from `.env`
> instead of having it written in the file. Postgres only uses that value when a
> volume is created for the first time. On your existing volume the password does
> not change, so `.env` must hold the password the volume already has.
> To change it (recommended, because the old one is in the public git history):
>
> ```powershell
> docker exec -it expense_postgres psql -U expense_user -d expenses_db -c "ALTER USER expense_user WITH PASSWORD 'new-password';"
> ```
> then put the same value in `.env` and restart the app.

### 2. Restart Postgres with the new compose file

```powershell
docker-compose up -d
```

The port is now bound to `127.0.0.1`, so the database isn't reachable from your network.
Your data stays in the same `postgres_data` volume.

### 3. Apply migrations to the existing database

```powershell
.\scripts\db_apply.ps1
```

Runs every migration from 001 to 007 (each uses IF NOT EXISTS, so ones you already
ran are skipped), refreshes the views and creates the read-only role (008). Safe to run again.
Then re-derive categories and check the books:

```powershell
cd app
python pipelines/post_ingest.py
```

### 4. Pair the Telegram bot with you

```powershell
python scripts/setup.py --pair-telegram
```

Restart the bot, open the link it prints and tap Start. From then on the bot answers only
your account (others are ignored and logged in `logs\bot-*.log`).

Running the full `python scripts/setup.py` instead also works on an existing install: it
keeps your `.env` values, asks for your database password only if `.env` doesn't have it,
and re-applies migrations safely.

### 5. Smoke test

```powershell
cd app
python smoke_test.py
```

The Gmail check only matters if you turn on Gmail in step 8.

### 6. V3 and V4 (data quality)

New installs do this too, after the first statements are in.

```powershell
cd app
python admin/manage_mappings.py import
python admin/manage_mappings.py apply
python admin/manage_mappings.py quality
python admin/manage_mappings.py review   # V4: map the remaining unknowns, then apply again
python pipelines/post_ingest.py
```

### 7. Dashboard

`launch.ps1` now starts the API and dashboard on `127.0.0.1` only. The dashboard can
change categories and rules and has no login, so it is no longer reachable from other
devices on your Wi-Fi. Open it at http://localhost:8000/dashboard on this machine.

### 8. Schedule it

```powershell
.\scripts\register_tasks.ps1                 # start at log-in + backup at 23:30
.\scripts\register_tasks.ps1 -SkipStartup    # backup only
```

`scripts/setup.py` asks these two questions for you on Windows.

| Task | When | Runs |
|---|---|---|
| `ExpenseAssist-Startup` | At log-on | `launch.ps1 -NoBrowser` (Postgres, API + dashboard, bot, watcher) |
| `ExpenseAssist-Backup` | Daily | `scripts\backup_db.ps1` → `backups\expenses_*.dump` (keeps 14) |
| `ExpenseAssist-DailyIngest` | Daily, only with `-IncludeGmail` | `scripts\run_daily_ingest.ps1` → `logs\ingest-YYYY-MM-DD.log` |

**Gmail is off by default.** A Gmail alert and the statement line for the same purchase
have different source keys, so importing both counts it twice. Turn Gmail on
(`-IncludeGmail -IngestTime 21:00`) only once there is a rule for which source wins.

Missed runs (laptop asleep) run when it wakes. Set Docker Desktop to start at log-in,
or the startup task will find no Docker. Remove all tasks with
`.\scripts\register_tasks.ps1 -Remove`.

If you do turn Gmail on: run `cd app; python main.py` once by hand to sign in. The scheduled
run never opens a browser. If your Google Cloud OAuth consent screen is in **Testing**
status, Google expires the refresh token after 7 days; set it to **In production**
(an unverified personal app is fine).
https://developers.google.com/identity/protocols/oauth2#expiration

## Test checklist

- [ ] Fresh-volume test. Run `.\scripts\backup_db.ps1` first. Then, in your repo folder:
      `docker-compose down` (removes the container, **keeps** your data volume),
      `docker-compose -p expense_test up -d` (new, empty volume `expense_test_postgres_data`),
      `docker logs expense_postgres` should show each `[initdb] applying` line and no ERROR.
      Clean up with `docker-compose -p expense_test down` and `docker volume rm expense_test_postgres_data`
      (that name only; never `down -v` without `-p expense_test`), then `docker-compose up -d` to bring your real database back.
- [ ] `git grep -n "PASSWORD="` shows only placeholders.
- [ ] `python smoke_test.py` passes (Gmail check aside if Gmail is off).
- [ ] PDF dropped in `inbox\` moves to `processed\`, the watcher log says the books reconcile.
- [ ] Telegram: "how much did I spend on food last month" and "what was my income in November" both answer, and neither counts transfers.
- [ ] Telegram from another account: no reply after pairing.
- [ ] Telegram: "delete all my expenses" is refused.
- [ ] Dashboard loads at http://localhost:8000/dashboard, and not from your phone on the same Wi-Fi.
- [ ] Reboot: bot, watcher and dashboard come back without you starting them.
- [ ] Restore last night's backup into a scratch DB (commands in `scripts\backup_db.ps1`).

## What changed in the code

- `docker-compose.yml` reads `.env`; database bound to localhost; `db/initdb.sh` runs schema, every migration, views and the read-only role on a new volume.
- `db/migrations/008_readonly_role.sql`: SELECT-only login for the SQL agent.
- SQL agent: schema covers `credits`, `owner`, `loan_id`, `loans` and the views, with your Transfer / Investment / Income rules; runs as the read-only role in a read-only transaction with a 10 s timeout; stricter validator.
- Telegram bot: allowlist gate on every update; plain-English questions go to the SQL agent (keyword total, which skips transfers, kept as a fallback).
- Gmail parser marks alerts as debit or credit; credits go to `credits`. SMS parser uses the same detection, and a key mismatch that made it fail on every SMS is fixed.
- Gmail sign-in: a failed token refresh no longer crashes; scheduled runs never open a browser.
- `scripts/setup.py`: one-command setup for a new copy (stdlib only), including Telegram pairing; `app/env_file.py` writes `.env` keys.
- Telegram bot pairs with whoever opens the one-time link from setup, then answers only that account.
- `app/run_daily.py` (ingest + reclassify), `app/logging_setup.py`, `app/smoke_test.py`, `scripts\*.ps1`; `launch.ps1` starts the bot and watcher, binds the API to 127.0.0.1 and takes `-NoBrowser`.

## Troubleshooting

- **`.\launch.ps1 cannot be loaded because running scripts is disabled`:** run it as
  `powershell -ExecutionPolicy Bypass -File .\launch.ps1`, or allow local scripts for your
  user once with `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.
- **Setup says the Python version is wrong:** install Python 3.13 and run
  `py -3.13 scripts/setup.py` (Windows) or `python3.13 scripts/setup.py`.
- **`pip install` fails with "blocked by your organization" or a DLL load error on
  Windows:** Windows Smart App Control can block compiled packages. That's why SQLAlchemy is
  installed from source in `app/requirements.txt`; the same `--no-binary <package>` line works
  for another package it blocks.
- **Docker is installed but not running:** start Docker Desktop and wait until it says it's
  running, then run setup again.
- **Port 5432 is already in use:** set `DB_PORT=5433` (or any free port) in `.env` and run
  setup again.
- **The bot doesn't answer the pairing link:** the bot has to be running when you open the
  link. Start it, then open the link again; if it was already used, run
  `python scripts/setup.py --pair-telegram` for a new one.

## For the maintainer: bringing in changes from a private dev repo

This repo has its own history. `.dev-sync` records the dev commit it was last synced to.

```powershell
python scripts/sync_from_dev.py ..\expense_assit_ai     # or --ref <branch/tag>
git status                                              # resolve any conflicts
python app/smoke_test.py
git commit -m "Sync from dev" ; git push
```

The script 3-way-applies only the dev changes since the last sync, keeps the changes made
here, and never commits or pushes. Files git-ignored in the dev repo never come across.
