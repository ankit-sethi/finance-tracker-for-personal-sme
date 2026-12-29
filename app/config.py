import json
import os
import socket
from urllib.parse import quote

from dotenv import load_dotenv

load_dotenv()


def _resolve_db_host(host: str) -> str:
    try:
        socket.getaddrinfo(host, None)
        return host
    except socket.gaierror:
        return "localhost"


def _db_url(user: str | None, password: str | None) -> str:
    return (
        f"postgresql+psycopg2://{quote(user or '', safe='')}:{quote(password or '', safe='')}"
        f"@{_db_host}:{os.getenv('DB_PORT', '5432')}/{os.getenv('DB_NAME')}"
    )


_db_host = _resolve_db_host(os.getenv('DB_HOST', 'localhost'))

DB_URL = _db_url(os.getenv('DB_USER'), os.getenv('DB_PASSWORD'))

# Read-only login used by the SQL agent (db/migrations/008_readonly_role.sql).
# If it isn't set, the agent falls back to DB_URL inside a READ ONLY transaction.
DB_READONLY_USER     = os.getenv("DB_READONLY_USER", "expense_reader")
DB_READONLY_PASSWORD = os.getenv("DB_READONLY_PASSWORD", "")
READONLY_DB_URL = _db_url(DB_READONLY_USER, DB_READONLY_PASSWORD) if DB_READONLY_PASSWORD else None

OPENAI_KEY     = os.getenv("OPENAI_API_KEY")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
SMS_API_KEY    = os.getenv("SMS_API_KEY", "")


def _parse_ids(raw: str) -> set[int]:
    ids = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


# Telegram user IDs allowed to use the bot, comma-separated. scripts/setup.py writes a
# one-time TELEGRAM_PAIRING_CODE; whoever sends "/start <code>" to the bot first is
# saved here and the code is cleared. Empty list + no code means the bot refuses everyone.
TELEGRAM_ALLOWED_IDS  = _parse_ids(os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", ""))
TELEGRAM_PAIRING_CODE = os.getenv("TELEGRAM_PAIRING_CODE", "").strip()

LOG_DIR = os.getenv("LOG_DIR", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs"))

# Who is who in this household lives in household.json (gitignored; copy household.example.json).
#   OWNER_NAMES     person → spellings printed on statements; the parser tags each row's `owner`
#                   with whichever appears first in the statement text
#   ACCOUNT_OWNERS  fallback owner per bank when no OWNER_NAMES spelling is found
#   CARD_PAYMENTS   bank narration pattern paying a card bill → (card's bank, owner)
#   HOUSEHOLD       a few words about the household for the LLM merchant-review prompt
_HOUSEHOLD_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "household.json")
try:
    with open(_HOUSEHOLD_FILE, encoding="utf-8") as _f:
        _household = json.load(_f)
except FileNotFoundError:
    _household = {}

OWNER_NAMES    = _household.get("owner_names", {})
ACCOUNT_OWNERS = _household.get("account_owners", {})
CARD_PAYMENTS  = [(c["pattern"], c["bank"], c["owner"]) for c in _household.get("card_payments", [])]
HOUSEHOLD      = _household.get("description", "a household in India")
