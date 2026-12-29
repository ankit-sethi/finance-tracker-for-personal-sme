"""Money in / money out statement built from the flow buckets in normalization/taxonomy.py.

Every row of expenses + credits falls in exactly one bucket, so the statement always
reconciles to the account totals:  money in − money out = net change across the accounts
in the data. A negative net means the period was funded by savings or by money held in
accounts that aren't in the data (which then shows up in the netted transfer lines).
"""
from datetime import date, timedelta

from sqlalchemy import text

from normalization.taxonomy import FLOWS, NETTED_FLOWS, flow_case_sql, flow_label

ROWS_SQL = """
WITH txns AS (
    SELECT txn_date, amount, merchant, raw_merchant, category, sub_category, payment_method,
           bank_name, owner, 'debit' AS txn_type FROM expenses
    UNION ALL
    SELECT txn_date, amount, merchant, raw_merchant, category, sub_category, payment_method,
           bank_name, owner, 'credit' AS txn_type FROM credits
), flows AS (
    SELECT *, {case} AS flow FROM txns
)
"""
FLOWS_CTE = ROWS_SQL.format(case=flow_case_sql())

# A credit or transfer at least this big that isn't labelled is worth a look: it changes the net.
ATTENTION_MIN = 20000


def _as_list(v) -> list:
    return [v] if isinstance(v, str) else list(v or [])


def _where(start: date | None, end: date | None, owner=None, bank=None, account: str | None = None):
    """owner / bank: one value or a list. account: 'bank' | 'card' | None."""
    clauses, params = ["TRUE"], {}
    if start:
        clauses.append("txn_date >= :start"); params["start"] = start
    if end:
        clauses.append("txn_date < :end_excl"); params["end_excl"] = end + timedelta(days=1)
    if owners := _as_list(owner):
        clauses.append("owner = ANY(:owners)"); params["owners"] = owners
    if banks := _as_list(bank):
        clauses.append("bank_name = ANY(:banks)"); params["banks"] = banks
    if account == "card":
        clauses.append("payment_method = 'CREDIT CARD'")
    elif account == "bank":
        clauses.append("payment_method IS DISTINCT FROM 'CREDIT CARD'")
    return " AND ".join(clauses), params


def statement(totals: dict) -> dict:
    """{(flow, side): amount} → money-in / money-out lines, with transfers netted."""
    lines = []
    seen = set()
    for key, side, label, _ in FLOWS:
        if (key, side) in seen:
            continue
        seen.add((key, side))
        if key in NETTED_FLOWS:
            if side == "debit":
                continue
            net = totals.get((key, "credit"), 0.0) - totals.get((key, "debit"), 0.0)
            lines.append({"key": key, "direction": "in" if net >= 0 else "out",
                          "label": f"{label} (net)", "amount": round(abs(net), 2),
                          "gross_in": round(totals.get((key, "credit"), 0.0), 2),
                          "gross_out": round(totals.get((key, "debit"), 0.0), 2)})
        else:
            lines.append({"key": key, "direction": "in" if side == "credit" else "out",
                          "label": label, "amount": round(totals.get((key, side), 0.0), 2)})
    lines.sort(key=lambda l: l["direction"] != "in")      # stable: money in first
    money_in = sum(l["amount"] for l in lines if l["direction"] == "in")
    money_out = sum(l["amount"] for l in lines if l["direction"] == "out")
    return {"lines": lines, "money_in": round(money_in, 2), "money_out": round(money_out, 2),
            "net": round(money_in - money_out, 2)}


def cashflow(db, start=None, end=None, owner=None, bank=None, account=None, by_year: bool = False):
    """One statement for the filters, or {year: statement} when by_year."""
    where, params = _where(start, end, owner, bank, account)
    period = "EXTRACT(YEAR FROM txn_date)::int" if by_year else "0"
    rows = db.execute(text(FLOWS_CTE + f"""
        SELECT {period} AS period, flow, txn_type, SUM(amount) AS amount
        FROM flows WHERE {where} GROUP BY 1, 2, 3"""), params).all()
    per = {}
    for p, flow, side, amt in rows:
        per.setdefault(p, {})[(flow, side)] = float(amt or 0)
    if not by_year:
        return statement(per.get(0, {}))
    return {p: statement(t) for p, t in sorted(per.items())}


def reconcile(db, owner=None) -> dict:
    """Bucket totals must equal the raw table totals (catches a row falling through the CASE)."""
    where, params = _where(None, None, owner, None)
    r = db.execute(text(FLOWS_CTE + f"""
        SELECT SUM(amount) FILTER (WHERE txn_type = 'debit')                      AS debits,
               SUM(amount) FILTER (WHERE txn_type = 'credit')                     AS credits,
               SUM(amount) FILTER (WHERE txn_type = 'debit'  AND flow IS NOT NULL) AS debits_bucketed,
               SUM(amount) FILTER (WHERE txn_type = 'credit' AND flow IS NOT NULL) AS credits_bucketed,
               COUNT(*) FILTER (WHERE flow IS NULL)                               AS unbucketed
        FROM flows WHERE {where}"""), params).mappings().one()
    return {k: (float(v) if v is not None and k != "unbucketed" else v) for k, v in r.items()}


def needs_attention(db, start=None, end=None, owner=None, min_amount: float = ATTENTION_MIN) -> list:
    """Big rows whose bucket is a guess: any big credit counted as a refund / other credit,
    unlabelled spending, generic transfers (family & others), and card bills standing in
    for a missing statement."""
    where, params = _where(start, end, owner, None)
    params["min"] = min_amount
    return [dict(r) for r in db.execute(text(FLOWS_CTE + f"""
        SELECT txn_date::date AS date, owner, bank_name, txn_type, flow, category, sub_category,
               amount, COALESCE(raw_merchant, merchant) AS payee,
               CASE WHEN category = 'Card Spend' THEN 'card statement missing'
                    WHEN flow = 'refunds_other' AND COALESCE(category, 'Other') = 'Other' THEN 'unlabelled credit'
                    WHEN flow = 'refunds_other' THEN 'large credit as refund'
                    WHEN flow = 'spend' AND COALESCE(category, 'Other') = 'Other' THEN 'unlabelled spending'
                    WHEN flow = 'family_others' AND sub_category IN ('Other', 'UPI') THEN 'unlabelled transfer'
               END AS reason
        FROM flows WHERE {where} AND amount >= :min
          AND (category = 'Card Spend'
               OR flow = 'refunds_other'
               OR (flow = 'spend' AND COALESCE(category, 'Other') = 'Other')
               OR (flow = 'family_others' AND sub_category IN ('Other', 'UPI')))
        ORDER BY amount DESC"""), params).mappings()]


def breakdown(db, start=None, end=None, owner=None, bank=None, account=None) -> dict:
    """The statement plus what's inside its two biggest lines — income by source and spending
    by category — and income / spending by month: everything the Sankey and net charts need."""
    where, params = _where(start, end, owner, bank, account)
    st = cashflow(db, start, end, owner, bank, account)
    income = db.execute(text(FLOWS_CTE + f"""
        SELECT COALESCE(NULLIF(sub_category, ''), 'Other') AS source, SUM(amount) AS total
        FROM flows WHERE {where} AND flow = 'income' GROUP BY 1 ORDER BY 2 DESC"""), params).all()
    spend = db.execute(text(FLOWS_CTE + f"""
        SELECT COALESCE(category, 'Other') AS category, SUM(amount) AS total
        FROM flows WHERE {where} AND flow = 'spend' GROUP BY 1 ORDER BY 2 DESC"""), params).all()
    monthly = db.execute(text(FLOWS_CTE + f"""
        SELECT DATE_TRUNC('month', txn_date)::date AS month,
               SUM(amount) FILTER (WHERE flow = 'income') AS income,
               SUM(amount) FILTER (WHERE flow = 'spend')  AS spend
        FROM flows WHERE {where} GROUP BY 1 ORDER BY 1"""), params).all()
    return {
        **st,
        "income_by_source": [{"source": s, "total": float(t)} for s, t in income],
        "spend_by_category": [{"category": c, "total": float(t)} for c, t in spend],
        "monthly": [{"month": m.isoformat(), "income": float(i or 0), "spend": float(s or 0),
                     "net": float(i or 0) - float(s or 0)} for m, i, s in monthly],
    }


FLOW_VIEW_SQL = f"""
CREATE OR REPLACE VIEW v_flows AS
{ROWS_SQL.format(case=flow_case_sql())}
SELECT txn_date, EXTRACT(YEAR FROM txn_date)::int AS year, owner, bank_name,
       CASE WHEN payment_method = 'CREDIT CARD' THEN 'Credit card' ELSE 'Bank account' END AS account,
       txn_type, flow, category, sub_category, COALESCE(raw_merchant, merchant) AS payee,
       CASE WHEN txn_type = 'credit' THEN amount ELSE -amount END AS signed_amount, amount
FROM flows;
"""


def labels() -> dict:
    return {(k, s): flow_label(k, s) for k, s, *_ in FLOWS}
