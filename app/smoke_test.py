"""Go-live smoke test. Run from app/ on your machine:  python smoke_test.py

Checks config, household.json, the database (tables, views, read-only role), the SQL guard and
the parser. Makes no OpenAI or Gmail calls and writes nothing to the database.
Exits 1 if any check fails.
"""
import sys

from sqlalchemy import create_engine, text

results = []


def check(name, fn):
    try:
        detail = fn() or ""
        results.append((True, name, detail))
    except Exception as e:
        results.append((False, name, f"{type(e).__name__}: {e}"))


def cfg():
    import config
    missing = [k for k, v in {
        "DB_USER": config.os.getenv("DB_USER"),
        "DB_PASSWORD": config.os.getenv("DB_PASSWORD"),
        "DB_NAME": config.os.getenv("DB_NAME"),
        "OPENAI_API_KEY": config.OPENAI_KEY,
        "TELEGRAM_BOT_TOKEN": config.TELEGRAM_TOKEN,
    }.items() if not v]
    if missing:
        raise RuntimeError("missing in .env: " + ", ".join(missing))
    if not config.TELEGRAM_ALLOWED_IDS:
        if config.TELEGRAM_PAIRING_CODE:
            raise RuntimeError("bot not paired yet: start it and open the link scripts/setup.py printed")
        raise RuntimeError("bot not paired: run python scripts/setup.py --pair-telegram")
    return f"bot paired with {len(config.TELEGRAM_ALLOWED_IDS)} Telegram account(s)"


def db_objects():
    from storage.db import engine
    need = ["expenses", "credits", "merchant_mappings", "sms_staging", "loans", "loan_ledger",
            "category_overrides", "user_rules",
            "v_monthly_spend", "v_category_spend", "v_top_merchants", "v_monthly_income_vs_expense"]
    with engine.connect() as c:
        have = {r[0] for r in c.execute(text(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='public' "
            "UNION SELECT table_name FROM information_schema.views WHERE table_schema='public'"))}
        counts = {t: c.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar() for t in ("expenses", "credits") if t in have}
    missing = [n for n in need if n not in have]
    if missing:
        raise RuntimeError("missing: " + ", ".join(missing) + " (run scripts\\db_apply.ps1)")
    return f"expenses={counts.get('expenses')}, credits={counts.get('credits')}"


def readonly_role():
    import config
    if not config.READONLY_DB_URL:
        raise RuntimeError("DB_READONLY_PASSWORD not set; the agent falls back to the main user in a read-only transaction")
    eng = create_engine(config.READONLY_DB_URL)
    with eng.connect() as c:
        c.execute(text("SELECT COUNT(*) FROM expenses")).scalar()
        try:
            c.execute(text("INSERT INTO expenses (txn_date, amount) VALUES (now(), 0)"))
            c.rollback()
            raise RuntimeError("read-only role was able to INSERT")
        except RuntimeError:
            raise
        except Exception:
            c.rollback()
    return "can read, cannot write"


def sql_guard():
    from ai.sql_validator import validate_sql
    good = ["SELECT SUM(amount) FROM expenses", "WITH m AS (SELECT 1) SELECT * FROM m",
            "SELECT merchant, updated_at FROM merchant_mappings WHERE clean_name ILIKE '%update%'"]
    bad = ["DELETE FROM expenses", "SELECT 1; DROP TABLE expenses", "UPDATE expenses SET amount=0",
           "WITH x AS (DELETE FROM expenses RETURNING *) SELECT * FROM x", "SELECT pg_sleep(60)"]
    wrong = [q for q in good if not validate_sql(q)] + [q for q in bad if validate_sql(q)]
    if wrong:
        raise RuntimeError("validator wrong on: " + " | ".join(wrong))
    return f"{len(good)} allowed, {len(bad)} blocked"


def parser():
    from parsing.transaction_parser import TransactionParser
    p = TransactionParser()
    debit = p.parse({"raw_text": "Rs.450.00 has been debited from account **1234 to VPA swiggy@icici on 12-12-26", "timestamp": 0})
    credit = p.parse({"raw_text": "Rs.50,000.00 is successfully credited to your account **1234 by NEFT from ACME on 01-12-26", "timestamp": 0})
    if not debit or debit["txn_type"] != "debit":
        raise RuntimeError(f"debit alert read as {debit and debit['txn_type']}")
    if not credit or credit["txn_type"] != "credit":
        raise RuntimeError(f"credit alert read as {credit and credit['txn_type']}")
    return "debit and credit alerts detected"


def household():
    import config
    if not config.OWNER_NAMES and not config.ACCOUNT_OWNERS:
        raise RuntimeError("household.json missing or empty: copy household.example.json and fill it in")
    return f"{len(config.OWNER_NAMES)} owner(s), {len(config.CARD_PAYMENTS)} card-payment pattern(s)"


def gmail_token():
    import os
    from ingestion import gmail_auth
    if not os.path.exists(gmail_auth._CREDENTIALS_PATH):
        raise RuntimeError("credentials.json missing in app/")
    if not os.path.exists(gmail_auth._TOKEN_PATH):
        raise RuntimeError("token.pkl missing: run `python main.py` once to sign in")
    return "credentials.json and token.pkl present"


for name, fn in [("Config (.env)", cfg), ("Database tables and views", db_objects),
                 ("Read-only DB role", readonly_role), ("SQL safety check", sql_guard),
                 ("Credit/debit detection", parser), ("Household file", household),
                 ("Gmail sign-in files", gmail_token)]:
    check(name, fn)

for ok, name, detail in results:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")

sys.exit(0 if all(ok for ok, *_ in results) else 1)
