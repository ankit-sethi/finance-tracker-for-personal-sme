"""One-command setup for a new copy of Finance Tracker.

    python scripts/setup.py                  # first install, or re-run any time (safe)
    python scripts/setup.py --pair-telegram  # pair the bot with a different Telegram account

What it does, in order (every step is skipped when already done):
  1. Checks Python and Docker.
  2. Creates .env from .env.example: random database passwords, asks for your OpenAI key
     and Telegram bot token. Existing values are kept.
  3. Copies household.example.json to household.json for you to edit.
  4. Optionally creates .venv and installs app/requirements.txt into it.
  5. Starts Postgres (docker compose) and waits for it.
  6. Applies every migration, the views and the read-only role (idempotent).
  7. Telegram: writes a one-time pairing code and prints a link. Whoever opens it first
     (you) becomes the only person the bot answers.
  8. Windows: asks whether to start the assistant at log-in and whether to back up the
     database every night (scheduled tasks for your user; both optional).

Standard library only, so it runs before anything is installed.
"""
import argparse
import os
import secrets
import shutil
import subprocess
import sys
import time
import json
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
from env_file import read_env, set_env_value  # noqa: E402  (stdlib-only module)

ENV = ROOT / ".env"
CONTAINER = "expense_postgres"
PLACEHOLDERS = {"", "change-me", "change-me-too", "sk-...", "your_bot_token", "your_password",
                "your-random-secret-key", "<your-db-password>"}


def say(msg=""):
    print(msg, flush=True)


def step(n, msg):
    say(f"\n[{n}/8] {msg}")


def fail(msg):
    say(f"\nERROR: {msg}")
    sys.exit(1)


def ask(prompt, default=""):
    try:
        v = input(f"  {prompt}{f' [{default}]' if default else ''}: ").strip()
    except EOFError:
        v = ""
    return v or default


def yes(prompt, default=False):
    d = "Y/n" if default else "y/N"
    v = ask(f"{prompt} ({d})").lower()
    return default if not v else v.startswith("y")


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def compose_cmd():
    if run(["docker", "compose", "version"]).returncode == 0:
        return ["docker", "compose"]
    if shutil.which("docker-compose"):
        return ["docker-compose"]
    fail("Docker Compose not found. Install Docker Desktop: https://docs.docker.com/get-docker/")


def is_placeholder(v):
    return (v or "").strip() in PLACEHOLDERS


# ── 1 ────────────────────────────────────────────────────────────────────────
def check_tools():
    step(1, "Checking Python and Docker")
    v = sys.version_info
    if v < (3, 11) or v >= (3, 15):
        fail(f"Python 3.11 to 3.14 is needed (this is {sys.version.split()[0]}). The pinned packages "
             "have no builds outside that range. Get 3.13 from https://www.python.org/downloads/ "
             "and run setup with it (on Windows: py -3.13 scripts/setup.py).")
    if not shutil.which("docker"):
        fail("Docker not found. Install Docker Desktop: https://docs.docker.com/get-docker/")
    if run(["docker", "info"]).returncode != 0:
        fail("Docker is installed but not running. Start Docker Desktop and run this again.")
    say("  OK")


# ── 2 ────────────────────────────────────────────────────────────────────────
def container_exists():
    r = run(["docker", "ps", "-a", "--filter", f"name=^{CONTAINER}$", "--format", "{{.Names}}"])
    return CONTAINER in r.stdout


def make_env():
    step(2, "Setting up .env")
    if not ENV.exists():
        shutil.copy(ROOT / ".env.example", ENV)
        say("  Created .env from .env.example")
    env = read_env(str(ENV))

    if is_placeholder(env.get("DB_PASSWORD")):
        if container_exists():
            say("  A database container already exists, so its password is already set.")
            pw = ask("Enter the password your existing database uses")
            if not pw:
                fail("Need the existing database password (it can't be changed by setup).")
        else:
            pw = secrets.token_urlsafe(24)
            say("  Generated a random database password")
        set_env_value("DB_PASSWORD", pw, str(ENV))

    if is_placeholder(env.get("DB_READONLY_PASSWORD")):
        set_env_value("DB_READONLY_PASSWORD", secrets.token_urlsafe(24), str(ENV))
        say("  Generated a random password for the read-only database user")

    if is_placeholder(env.get("OPENAI_API_KEY")):
        key = ask("OpenAI API key (for embeddings and plain-English questions; Enter to skip)")
        if key:
            set_env_value("OPENAI_API_KEY", key, str(ENV))

    if is_placeholder(env.get("TELEGRAM_BOT_TOKEN")):
        say("  Telegram bot: create one by messaging @BotFather on Telegram (/newbot); it gives you a token.")
        tok = ask("Telegram bot token (Enter to skip)")
        if tok:
            set_env_value("TELEGRAM_BOT_TOKEN", tok, str(ENV))

    if is_placeholder(read_env(str(ENV)).get("SMS_API_KEY")):
        set_env_value("SMS_API_KEY", secrets.token_urlsafe(24), str(ENV))
    say("  OK (.env is git-ignored; never commit it)")


# ── 3 ────────────────────────────────────────────────────────────────────────
def make_household():
    step(3, "Household file")
    dst = ROOT / "household.json"
    if dst.exists():
        say("  household.json already exists")
        return
    shutil.copy(ROOT / "household.example.json", dst)
    say("  Created household.json from the example. Edit it with the names printed on your")
    say("  statements and which bank or card belongs to whom; owner tags and card-bill matching use it.")


# ── 4 ────────────────────────────────────────────────────────────────────────
def venv_python():
    win = ROOT / ".venv" / "Scripts" / "python.exe"
    nix = ROOT / ".venv" / "bin" / "python"
    return win if win.exists() else nix if nix.exists() else None


def python_deps(skip):
    step(4, "Python packages")
    py = venv_python()
    if py:
        say(f"  Using existing virtual environment: {py.relative_to(ROOT)}")
    elif skip or not yes("Create .venv in this folder and install the app's packages into it?", True):
        say("  Skipped. Install yourself with: python -m pip install -r app/requirements.txt")
        return
    else:
        say("  Creating .venv ...")
        if subprocess.run([sys.executable, "-m", "venv", str(ROOT / ".venv")]).returncode != 0:
            fail("Could not create .venv")
        py = venv_python()
    if skip:
        return
    say("  Installing app/requirements.txt (a few minutes the first time) ...")
    r = subprocess.run([str(py), "-m", "pip", "install", "-r", str(ROOT / "app" / "requirements.txt")],
                       cwd=str(ROOT / "app"))
    if r.returncode != 0:
        fail("pip install failed; see the output above.")
    say("  OK")


# ── 5 ────────────────────────────────────────────────────────────────────────
def start_db():
    step(5, "Starting Postgres")
    r = subprocess.run(compose_cmd() + ["up", "-d"], cwd=str(ROOT))
    if r.returncode != 0:
        fail("docker compose up failed; see the output above.")
    env = read_env(str(ENV))
    user = env.get("DB_USER", "expense_user")
    for _ in range(90):
        # TCP check: on first start, db/initdb.sh runs on a socket-only server, so this only
        # succeeds once the schema is in place and the real server is up.
        if run(["docker", "exec", CONTAINER, "pg_isready", "-h", "127.0.0.1", "-U", user]).returncode == 0:
            say("  OK")
            return
        time.sleep(1)
    fail(f"Postgres did not become ready. Check: docker logs {CONTAINER}")


# ── 6 ────────────────────────────────────────────────────────────────────────
def psql(sql_file, user, db, extra=()):
    with open(sql_file, "rb") as f:
        r = subprocess.run(["docker", "exec", "-i", CONTAINER, "psql", "-q", "-v", "ON_ERROR_STOP=1", *extra,
                            "-U", user, "-d", db], input=f.read(), capture_output=True)
    if r.returncode != 0:
        fail(f"{sql_file.name} failed:\n{r.stderr.decode(errors='ignore')}")


def migrate():
    step(6, "Applying migrations and views")
    env = read_env(str(ENV))
    user, db = env.get("DB_USER", "expense_user"), env.get("DB_NAME", "expenses_db")
    for f in sorted((ROOT / "db" / "migrations").glob("0*.sql")):
        if f.name == "008_readonly_role.sql":
            continue
        psql(f, user, db)
    psql(ROOT / "db" / "views.sql", user, db)
    psql(ROOT / "db" / "migrations" / "008_readonly_role.sql", user, db,
         ("-v", f"ro_user={env.get('DB_READONLY_USER', 'expense_reader')}",
          "-v", f"ro_password={env.get('DB_READONLY_PASSWORD', '')}"))
    say("  OK")


# ── 7 ────────────────────────────────────────────────────────────────────────
def bot_username(token):
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=10) as r:
            data = json.load(r)
        return data["result"]["username"] if data.get("ok") else None
    except Exception:
        return None


def pair_telegram(force=False):
    step(7, "Telegram bot")
    env = read_env(str(ENV))
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    if is_placeholder(token):
        say("  No bot token in .env yet; skipped. Add TELEGRAM_BOT_TOKEN and run setup again.")
        return
    if env.get("TELEGRAM_ALLOWED_CHAT_IDS") and not force:
        say(f"  Already paired with Telegram ID {env['TELEGRAM_ALLOWED_CHAT_IDS']}.")
        say("  To pair a different account: python scripts/setup.py --pair-telegram")
        return

    code = secrets.token_urlsafe(16)
    set_env_value("TELEGRAM_ALLOWED_CHAT_IDS", "", str(ENV))
    set_env_value("TELEGRAM_PAIRING_CODE", code, str(ENV))
    name = bot_username(token)
    say("  Start (or restart) the bot so it reads the new code:  python app/telegram_bot.py")
    if name:
        say(f"  Then open this link on the phone with your Telegram and tap Start:")
        say(f"      https://t.me/{name}?start={code}")
    else:
        say(f"  Then send this message to your bot:  /start {code}")
    say("  The first account to send the code becomes the only one the bot answers.")
    say("  Don't share the link; it works once.")


# ── 8 ────────────────────────────────────────────────────────────────────────
def schedule(skip):
    step(8, "Start at log-in and nightly backup")
    if os.name != "nt":
        say("  Windows only for now. On macOS / Linux, see GO_LIVE.md for running it yourself.")
        return
    if skip:
        say("  Skipped. Run .\\scripts\\register_tasks.ps1 any time.")
        return
    startup = yes("Start the assistant (database, dashboard, bot, inbox watcher) every time you log in?", False)
    backup = yes("Back up the database every night at 23:30 (keeps the last 14)?", True)
    if not startup and not backup:
        say("  No scheduled tasks. Start it when you need it with: powershell -ExecutionPolicy Bypass -File .\\launch.ps1")
        return
    args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
            str(ROOT / "scripts" / "register_tasks.ps1")]
    if not startup:
        args.append("-SkipStartup")
    if not backup:
        args.append("-SkipBackup")
    if subprocess.run(args, cwd=str(ROOT)).returncode != 0:
        say("  Could not register the tasks; run .\\scripts\\register_tasks.ps1 yourself to see why.")
        return
    if startup:
        say("  Set Docker Desktop to start at log-in too (Docker Desktop > Settings > General).")
    say("  Change this later with .\\scripts\\register_tasks.ps1 (-SkipStartup / -SkipBackup / -Remove).")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pair-telegram", action="store_true", help="re-pair the bot with another Telegram account")
    ap.add_argument("--skip-deps", action="store_true", help="don't create .venv or install packages")
    ap.add_argument("--skip-schedule", action="store_true", help="don't ask about start at log-in / nightly backup")
    args = ap.parse_args()

    say("Finance Tracker setup")
    if args.pair_telegram:
        pair_telegram(force=True)
        return
    check_tools()
    make_env()
    make_household()
    python_deps(args.skip_deps)
    start_db()
    migrate()
    pair_telegram()
    schedule(args.skip_schedule)

    py = venv_python()
    pyname = str(py.relative_to(ROOT)) if py else "python"
    say("\nDone. Next:")
    say(f"  - Check everything:      {pyname} app/smoke_test.py")
    say("  - Import statements:     drop PDFs into inbox/ while the watcher runs (see GO_LIVE.md)")
    if os.name == "nt":
        say("  - Start it now:          powershell -ExecutionPolicy Bypass -File .\\launch.ps1")
    else:
        say("  - Run it:                see GO_LIVE.md")


if __name__ == "__main__":
    main()
