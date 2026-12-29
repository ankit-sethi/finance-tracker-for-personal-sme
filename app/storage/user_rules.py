"""
Transaction rules defined in the dashboard: "transactions that look like this get that label".

A rule is a set of conditions (all must hold) and a label:
    txn_type        debit | credit
    owners, banks   any of (empty = all)
    paid_via        any of the payment channels in storage/channels.py (UPI, Auto-debit, Amex card, …)
    amount_min      at least ₹ ;  amount_max  less than ₹
    date_from/to    inclusive
    contains        any of these words in the merchant or narration ;  excludes  none of them
    only_unlabelled only rows nothing else has labelled (Other / blank, or the generic Transfer / UPI
                    and Bills / Telecom labels) — on by default, so mappings and built-in rules win
  → category / sub_category, and optionally a new merchant name.

Rules run in order (position, then id) after the built-in rules and before dashboard overrides,
so a one-transaction change made by hand always wins. Loan-linked rows and card stand-ins are
never touched.

Every row a rule changes is recorded in user_rule_hits with its previous label, so editing,
pausing or deleting a rule puts those rows back exactly — no full reclassify needed.

Rules live in the user_rules table and are mirrored to user_rules.json (gitignored; see
user_rules.example.json). The JSON file is the configuration: reclassify() syncs the table to it,
so rules can also be written by hand.
"""
import json
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import text

from storage.channels import PAID_VIA, CHANNELS

ROOT = Path(__file__).resolve().parents[2]
RULES_JSON = ROOT / "user_rules.json"
TABLES = {"debit": "expenses", "credit": "credits"}

UNLABELLED = ("(category IS NULL OR category IN ('Other', '') "
              "OR (category = 'Transfer' AND sub_category = 'UPI') "
              "OR (category = 'Bills' AND sub_category = 'Telecom'))")

_DDL = [
    """CREATE TABLE IF NOT EXISTS user_rules (
        id            SERIAL PRIMARY KEY,
        name          TEXT NOT NULL,
        enabled       BOOLEAN NOT NULL DEFAULT TRUE,
        position      INTEGER NOT NULL DEFAULT 0,
        conditions    JSONB NOT NULL,
        category      TEXT NOT NULL,
        sub_category  TEXT NOT NULL DEFAULT '',
        merchant_name TEXT,
        created_at    TIMESTAMP NOT NULL DEFAULT NOW(),
        updated_at    TIMESTAMP NOT NULL DEFAULT NOW())""",
    """CREATE TABLE IF NOT EXISTS user_rule_hits (
        table_name        TEXT NOT NULL CHECK (table_name IN ('expenses', 'credits')),
        source            TEXT NOT NULL,
        rule_id           INTEGER NOT NULL,
        prev_merchant     TEXT,
        prev_category     TEXT,
        prev_sub_category TEXT,
        applied_at        TIMESTAMP NOT NULL DEFAULT NOW(),
        PRIMARY KEY (table_name, source))""",
]
_FIELDS = ["id", "name", "enabled", "position", "conditions", "category", "sub_category", "merchant_name"]
_NARROWING = ("owners", "banks", "paid_via", "amount_min", "amount_max", "date_from", "date_to", "contains")


def ensure(db):
    for ddl in _DDL:
        db.execute(text(ddl))


# ── conditions → SQL ──────────────────────────────────────────────────────────
def _like(word: str) -> str:
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def validate(cond: dict) -> list[str]:
    """Problems with a rule's conditions (empty list = fine)."""
    errs = []
    if cond.get("txn_type", "debit") not in TABLES:
        errs.append("Type must be debit or credit.")
    bad = [c for c in cond.get("paid_via") or [] if c not in CHANNELS]
    if bad:
        errs.append(f"Unknown payment channel: {', '.join(bad)}.")
    lo, hi = cond.get("amount_min"), cond.get("amount_max")
    if lo is not None and hi is not None and float(lo) >= float(hi):
        errs.append("'At least' must be below 'less than'.")
    if not any(cond.get(k) not in (None, "", []) for k in _NARROWING):
        errs.append("Add at least one condition (person, bank, channel, amount, date or text) — "
                    "a rule with none would label every transaction.")
    return errs


def where(cond: dict, table: str, rule_id: int | None, skip_others: bool = True) -> tuple[str, dict]:
    """WHERE clause selecting the rows a rule applies to in `table` (columns unqualified)."""
    p = {"tbl": table, "rid": rule_id or -1}
    w = ["loan_id IS NULL", "category IS DISTINCT FROM 'Card Spend'",
         "source NOT IN (SELECT source FROM category_overrides WHERE table_name = :tbl)"]
    if skip_others:      # first rule wins: rows another rule already labelled are left to it
        w.append("source NOT IN (SELECT source FROM user_rule_hits WHERE table_name = :tbl AND rule_id <> :rid)")
    if cond.get("owners"):
        w.append("owner = ANY(:owners)"); p["owners"] = list(cond["owners"])
    if cond.get("banks"):
        w.append("bank_name = ANY(:banks)"); p["banks"] = list(cond["banks"])
    if cond.get("paid_via"):
        w.append(f"({PAID_VIA}) = ANY(:paid_via)"); p["paid_via"] = list(cond["paid_via"])
    if cond.get("amount_min") is not None:
        w.append("amount >= :amin"); p["amin"] = float(cond["amount_min"])
    if cond.get("amount_max") is not None:
        w.append("amount < :amax"); p["amax"] = float(cond["amount_max"])
    if cond.get("date_from"):
        w.append("txn_date >= :dfrom"); p["dfrom"] = date.fromisoformat(str(cond["date_from"]))
    if cond.get("date_to"):
        w.append("txn_date < :dto"); p["dto"] = date.fromisoformat(str(cond["date_to"])) + timedelta(days=1)
    hay = "(COALESCE(raw_merchant, '') || ' ' || COALESCE(merchant, '') || ' ' || COALESCE(raw_text, ''))"
    words = [x.strip() for x in cond.get("contains") or [] if x.strip()]
    if words:
        w.append("(" + " OR ".join(f"{hay} ILIKE :c{i}" for i in range(len(words))) + ")")
        p.update({f"c{i}": _like(x) for i, x in enumerate(words)})
    for i, x in enumerate(x.strip() for x in cond.get("excludes") or [] if x.strip()):
        w.append(f"{hay} NOT ILIKE :x{i}"); p[f"x{i}"] = _like(x)
    if cond.get("only_unlabelled", True):
        # rows this rule labelled earlier are no longer "unlabelled" but still belong to it
        w.append(f"({UNLABELLED} OR source IN (SELECT source FROM user_rule_hits WHERE table_name = :tbl AND rule_id = :rid))")
    return " AND ".join(w), p


# ── preview / apply / revert ──────────────────────────────────────────────────
def preview(db, rule: dict, limit: int = 15) -> dict:
    ensure(db)
    cond = rule["conditions"]
    table = TABLES[cond.get("txn_type", "debit")]
    w, p = where(cond, table, rule.get("id"))
    p.update(c=rule["category"], sc=rule.get("sub_category") or "")
    agg = db.execute(text(f"""
        SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total,
               COUNT(*) FILTER (WHERE (COALESCE(category, ''), COALESCE(sub_category, '')) <> (:c, :sc)) AS changes
        FROM {table} WHERE {w}"""), p).mappings().one()
    rows = db.execute(text(f"""
        SELECT txn_date::date AS txn_date, amount, COALESCE(raw_merchant, merchant) AS merchant, owner, bank_name,
               ({PAID_VIA}) AS paid_via, category, sub_category
        FROM {table} WHERE {w} ORDER BY txn_date DESC LIMIT {int(limit)}"""), p).mappings().all()
    # Rows the conditions match but that the rule leaves alone: already labelled, or another rule's
    w2, p2 = where({**cond, "only_unlabelled": False}, table, rule.get("id"), skip_others=False)
    p2["rid"] = rule.get("id") or -1
    other = db.execute(text(f"""
        SELECT COUNT(*) AS n,
               COUNT(*) FILTER (WHERE source IN (SELECT source FROM user_rule_hits WHERE table_name = :tbl AND rule_id <> :rid)) AS by_rules
        FROM {table} WHERE {w2}"""), p2).mappings().one()
    return {"count": agg["n"], "total": float(agg["total"]), "changes": agg["changes"],
            "left_alone": other["n"] - agg["n"], "other_rules": other["by_rules"],
            "samples": [{**r, "amount": float(r["amount"]), "txn_date": r["txn_date"].isoformat()} for r in rows]}


def apply_rule(db, rule: dict) -> int:
    """Label every row the rule matches; record first-time hits with their previous label."""
    cond = rule["conditions"]
    table = TABLES[cond.get("txn_type", "debit")]
    w, p = where(cond, table, rule["id"])
    db.execute(text(f"""
        INSERT INTO user_rule_hits (table_name, source, rule_id, prev_merchant, prev_category, prev_sub_category)
        SELECT :tbl, source, :rid, merchant, category, COALESCE(sub_category, '') FROM {table} WHERE {w}
        ON CONFLICT (table_name, source) DO NOTHING"""), p)
    return db.execute(text(f"""
        UPDATE {table} t SET category = :c, sub_category = :sc, merchant = COALESCE(:mn, t.merchant)
        FROM user_rule_hits h
        WHERE h.table_name = :tbl AND h.rule_id = :rid AND t.source = h.source
          AND (t.category, COALESCE(t.sub_category, ''), t.merchant) IS DISTINCT FROM (:c, :sc, COALESCE(:mn, t.merchant))"""),
        {"tbl": table, "rid": rule["id"], "c": rule["category"], "sc": rule.get("sub_category") or "",
         "mn": rule.get("merchant_name") or None}).rowcount


def revert(db, rule: dict) -> int:
    """Put back the previous label of every row this rule changed (unless something else has
    relabelled it since), and forget the hits."""
    ensure(db)
    n = 0
    for table in TABLES.values():
        n += db.execute(text(f"""
            UPDATE {table} t SET merchant = h.prev_merchant, category = h.prev_category, sub_category = h.prev_sub_category
            FROM user_rule_hits h
            WHERE h.table_name = :tbl AND h.rule_id = :rid AND t.source = h.source
              AND t.category = :c AND COALESCE(t.sub_category, '') = :sc"""),
            {"tbl": table, "rid": rule["id"], "c": rule["category"], "sc": rule.get("sub_category") or ""}).rowcount
    db.execute(text("DELETE FROM user_rule_hits WHERE rule_id = :rid"), {"rid": rule["id"]})
    return n


def prune(db):
    """Forget hits whose row is gone or was relabelled by something else (a mapping, a loan
    split, an override) — the rule no longer owns those rows."""
    for table in TABLES.values():
        db.execute(text(f"""
            DELETE FROM user_rule_hits h WHERE h.table_name = '{table}' AND NOT EXISTS (
                SELECT 1 FROM {table} t JOIN user_rules r ON r.id = h.rule_id
                WHERE t.source = h.source AND t.loan_id IS NULL
                  AND t.category = r.category AND COALESCE(t.sub_category, '') = r.sub_category)"""))


def apply_all(db) -> dict:
    """Run every enabled rule in order. Returns {rule name: rows labelled by it}."""
    ensure(db)
    prune(db)
    out = {}
    for r in list_rules(db):
        if r["enabled"]:
            apply_rule(db, r)
            out[r["name"]] = db.execute(text("SELECT COUNT(*) FROM user_rule_hits WHERE rule_id = :r"), {"r": r["id"]}).scalar()
    return out


# ── storage ───────────────────────────────────────────────────────────────────
def list_rules(db, with_stats: bool = False) -> list[dict]:
    ensure(db)
    rows = [dict(r) for r in db.execute(text(f"SELECT {', '.join(_FIELDS)} FROM user_rules ORDER BY position, id")).mappings()]
    if with_stats:
        stats = {r.rule_id: (r.n, float(r.total or 0)) for r in db.execute(text("""
            SELECT h.rule_id, COUNT(*) AS n, SUM(COALESCE(e.amount, c.amount)) AS total FROM user_rule_hits h
            LEFT JOIN expenses e ON h.table_name = 'expenses' AND e.source = h.source
            LEFT JOIN credits  c ON h.table_name = 'credits'  AND c.source = h.source
            GROUP BY 1"""))}
        for r in rows:
            r["hits"], r["total"] = stats.get(r["id"], (0, 0.0))
    return rows


def get_rule(db, rule_id: int) -> dict | None:
    return next((r for r in list_rules(db) if r["id"] == rule_id), None)


def save_rule(db, rule: dict) -> dict:
    """Insert (no id) or update a rule; re-labels the rows it covers. Returns the stored rule."""
    ensure(db)
    vals = {"name": rule["name"].strip() or "Untitled rule", "enabled": bool(rule.get("enabled", True)),
            "cond": json.dumps(rule["conditions"], default=str), "c": rule["category"],
            "sc": rule.get("sub_category") or "", "mn": (rule.get("merchant_name") or "").strip() or None}
    if rule.get("id"):
        old = get_rule(db, rule["id"])
        if old is None:
            raise KeyError(rule["id"])
        revert(db, old)                                   # back to how rows were before this rule
        db.execute(text("""UPDATE user_rules SET name = :name, enabled = :enabled, conditions = CAST(:cond AS JSONB),
                           category = :c, sub_category = :sc, merchant_name = :mn, updated_at = NOW() WHERE id = :id"""),
                   {**vals, "id": rule["id"]})
        rid = rule["id"]
    else:
        rid = db.execute(text("""INSERT INTO user_rules (name, enabled, position, conditions, category, sub_category, merchant_name)
                                 VALUES (:name, :enabled, (SELECT COALESCE(MAX(position), 0) + 1 FROM user_rules),
                                         CAST(:cond AS JSONB), :c, :sc, :mn) RETURNING id"""), vals).scalar()
    _relabel(db)
    export_json(db)
    return get_rule(db, rid)


def delete_rule(db, rule_id: int) -> int:
    old = get_rule(db, rule_id)
    if old is None:
        raise KeyError(rule_id)
    n = revert(db, old)
    db.execute(text("DELETE FROM user_rules WHERE id = :id"), {"id": rule_id})
    _relabel(db)                                          # a later rule may now cover those rows
    export_json(db)
    return n


def set_enabled(db, rule_id: int, enabled: bool) -> dict:
    old = get_rule(db, rule_id)
    if old is None:
        raise KeyError(rule_id)
    if not enabled:
        revert(db, old)
    db.execute(text("UPDATE user_rules SET enabled = :e, updated_at = NOW() WHERE id = :id"), {"e": enabled, "id": rule_id})
    _relabel(db)
    export_json(db)
    return get_rule(db, rule_id)


def _relabel(db):
    from storage.overrides import apply_overrides
    apply_all(db)
    apply_overrides(db)


# ── JSON mirror (the configuration file) ──────────────────────────────────────
def export_json(db):
    rules = [{k: (r[k] if k != "conditions" else dict(r[k])) for k in _FIELDS} for r in list_rules(db)]
    RULES_JSON.write_text(json.dumps({"_comment": "Transaction rules — edited from the dashboard (Rules button) "
                                                  "or by hand; see app/storage/user_rules.py.",
                                      "rules": rules}, indent=2, default=str) + "\n", encoding="utf-8")


def load_json(db) -> int:
    """Make the table match user_rules.json (restores rules after a rebuild; picks up hand edits).
    Rules missing from the file are reverted and removed. No file = nothing to do."""
    ensure(db)
    if not RULES_JSON.exists():
        return 0
    rules = json.loads(RULES_JSON.read_text(encoding="utf-8")).get("rules", [])
    ids = [int(r["id"]) for r in rules if r.get("id") is not None]
    for old in list_rules(db):
        if old["id"] not in ids:
            revert(db, old)
            db.execute(text("DELETE FROM user_rules WHERE id = :id"), {"id": old["id"]})
    for pos, r in enumerate(rules, 1):
        vals = {"name": r.get("name") or "Untitled rule", "enabled": bool(r.get("enabled", True)),
                "pos": r.get("position") or pos, "cond": json.dumps(r.get("conditions") or {}),
                "c": r["category"], "sc": r.get("sub_category") or "", "mn": r.get("merchant_name") or None}
        if r.get("id") is None:
            db.execute(text("""INSERT INTO user_rules (name, enabled, position, conditions, category, sub_category, merchant_name)
                               VALUES (:name, :enabled, :pos, CAST(:cond AS JSONB), :c, :sc, :mn)"""), vals)
            continue
        old = get_rule(db, int(r["id"]))
        changed = old and (json.dumps(dict(old["conditions"]), sort_keys=True, default=str) != json.dumps(r.get("conditions") or {}, sort_keys=True, default=str)
                           or (old["category"], old["sub_category"], old["merchant_name"]) != (vals["c"], vals["sc"], vals["mn"])
                           or old["enabled"] != vals["enabled"])
        if changed:
            revert(db, old)
        db.execute(text("""INSERT INTO user_rules (id, name, enabled, position, conditions, category, sub_category, merchant_name)
                           VALUES (:id, :name, :enabled, :pos, CAST(:cond AS JSONB), :c, :sc, :mn)
                           ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, enabled = EXCLUDED.enabled,
                               position = EXCLUDED.position, conditions = EXCLUDED.conditions, category = EXCLUDED.category,
                               sub_category = EXCLUDED.sub_category, merchant_name = EXCLUDED.merchant_name"""),
                   {**vals, "id": int(r["id"])})
    db.execute(text("SELECT setval(pg_get_serial_sequence('user_rules', 'id'), GREATEST((SELECT COALESCE(MAX(id), 0) FROM user_rules), 1))"))
    if any(r.get("id") is None for r in rules):
        export_json(db)                                    # write the new ids back
    return len(rules)
