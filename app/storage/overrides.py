"""
Category changes made by hand in the dashboard.

Two kinds:
  * one transaction  → a row in category_overrides, keyed by the row's `source` (stable across
                       re-imports of the same statement). `apply` skips overridden rows and
                       apply_overrides() re-asserts them after the rules, so nothing undoes them.
  * a whole merchant → an exact merchant mapping (`=raw name`, priority 30) — future imports
                       follow it too.

Both are mirrored to gitignored CSVs in the project root (category_overrides.csv,
personal_mappings.csv) so they survive a database rebuild; post_ingest.reclassify() reloads
category_overrides.csv first.
"""
import csv
from pathlib import Path

from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[2]
OVERRIDES_CSV = ROOT / "category_overrides.csv"
PERSONAL_MAPPINGS_CSV = ROOT / "personal_mappings.csv"
MERCHANT_PRIORITY = 30          # above brand (10–20) and personal (25) mappings
TABLES = ("expenses", "credits")
_FIELDS = ["source", "table_name", "category", "sub_category", "note"]

_DDL = """
CREATE TABLE IF NOT EXISTS category_overrides (
    source       TEXT PRIMARY KEY,
    table_name   TEXT NOT NULL CHECK (table_name IN ('expenses', 'credits')),
    category     TEXT NOT NULL,
    sub_category TEXT NOT NULL DEFAULT '',
    note         TEXT,
    updated_at   TIMESTAMP NOT NULL DEFAULT NOW()
)"""


def ensure(db):
    db.execute(text(_DDL))


def override_sources(db) -> set:
    ensure(db)
    return set(db.execute(text("SELECT source FROM category_overrides")).scalars())


def apply_overrides(db) -> int:
    """Re-assert every override (loan-linked rows excepted — the loan split owns them)."""
    ensure(db)
    n = 0
    for table in TABLES:
        n += db.execute(text(f"""
            UPDATE {table} t SET category = o.category, sub_category = o.sub_category
            FROM category_overrides o
            WHERE o.table_name = '{table}' AND t.source = o.source AND t.loan_id IS NULL
              AND (t.category, COALESCE(t.sub_category, '')) IS DISTINCT FROM (o.category, o.sub_category)""")).rowcount
    return n


def _upsert(db, source, table, category, sub_category, note):
    db.execute(text("""
        INSERT INTO category_overrides (source, table_name, category, sub_category, note, updated_at)
        VALUES (:s, :t, :c, :sc, :n, NOW())
        ON CONFLICT (source) DO UPDATE SET table_name = EXCLUDED.table_name, category = EXCLUDED.category,
            sub_category = EXCLUDED.sub_category, note = EXCLUDED.note, updated_at = NOW()"""),
        {"s": source, "t": table, "c": category, "sc": sub_category or "", "n": note})


def save_override(db, source: str, table: str, category: str, sub_category: str, note: str = ""):
    ensure(db)
    _upsert(db, source, table, category, sub_category, note)
    export_csv(db)


def delete_override(db, source: str):
    ensure(db)
    db.execute(text("DELETE FROM category_overrides WHERE source = :s"), {"s": source})
    export_csv(db)


def export_csv(db):
    rows = db.execute(text(f"SELECT {', '.join(_FIELDS)} FROM category_overrides ORDER BY updated_at")).mappings().all()
    with open(OVERRIDES_CSV, "w", newline="", encoding="utf-8") as f:
        f.write("# Category changes made in the dashboard (one transaction each). Reloaded on every import.\n")
        w = csv.DictWriter(f, fieldnames=_FIELDS)
        w.writeheader()
        w.writerows(dict(r) for r in rows)


def load_csv(db) -> int:
    """Restore overrides from the CSV mirror (e.g. after a database rebuild)."""
    ensure(db)
    if not OVERRIDES_CSV.exists():
        return 0
    lines = [l for l in OVERRIDES_CSV.read_text(encoding="utf-8").splitlines() if not l.startswith("#")]
    n = 0
    for r in csv.DictReader(lines):
        if r.get("source") and r.get("table_name") in TABLES and r.get("category"):
            _upsert(db, r["source"], r["table_name"], r["category"], r.get("sub_category") or "", r.get("note"))
            n += 1
    return n


def save_merchant_mapping(raw_merchant: str, clean_name: str, category: str, sub_category: str):
    """Exact mapping for one merchant name, in the DB and in personal_mappings.csv."""
    from storage.repository import MappingRepository
    pattern = raw_merchant.lower().strip()
    MappingRepository().upsert("=" + pattern, clean_name, category, sub_category, MERCHANT_PRIORITY)

    header = ["raw_pattern", "match", "clean_name", "category", "sub_category", "priority"]
    comments, rows = [], []
    if PERSONAL_MAPPINGS_CSV.exists():
        lines = PERSONAL_MAPPINGS_CSV.read_text(encoding="utf-8-sig").splitlines()
        comments = [l for l in lines if l.startswith("#")]
        rows = [r for r in csv.DictReader([l for l in lines if not l.startswith("#")])]
    rows = [r for r in rows if not (r.get("raw_pattern", "").lower() == pattern and r.get("match") == "exact")]
    rows.append({"raw_pattern": pattern, "match": "exact", "clean_name": clean_name,
                 "category": category, "sub_category": sub_category, "priority": MERCHANT_PRIORITY})
    with open(PERSONAL_MAPPINGS_CSV, "w", newline="", encoding="utf-8") as f:
        for c in comments or ["# Personal mappings (excluded from git). Dashboard 'all from this merchant' changes land here too."]:
            f.write(c + "\n")
        w = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
