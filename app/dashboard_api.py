"""
JSON API behind the dashboard (Income / Expenses / Net & cash flow / Transactions).

Every endpoint accepts the same filters, applied to the union of expenses (debits)
and credits. Multi-value filters take a comma-separated list (bank=HDFC,SBI):
    start, end         inclusive dates (YYYY-MM-DD)
    merchant           case-insensitive substring
    txn_type           debit | credit (both = no filter)
    account            bank | card (both = no filter)
    bank               bank_name, e.g. HDFC
    owner              a person from household.json (comma-separated for several)
    category           e.g. Food (uncategorised rows are 'Other')
    include_transfers  default false — 'Transfer' and 'Investment' rows (card bill
                       payments, self transfers, SIPs, property) are money moved, not
                       spent, and are excluded so they aren't counted as spend/income
"""
from datetime import date, timedelta

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import text

from storage.db import get_db
from storage import cashflow as cf
from storage import overrides
from storage import channels, user_rules
from storage.models import Expense, Credit
from normalization.taxonomy import NON_SPEND, CATEGORIES, is_canonical

router = APIRouter(prefix="/dashboard/api")

_TXNS = """
WITH txns AS (
    SELECT id, txn_date, amount, merchant, raw_merchant, category, sub_category, payment_method,
           bank_name, owner, raw_text, source, loan_id, 'debit' AS txn_type FROM expenses
    UNION ALL
    SELECT id, txn_date, amount, merchant, raw_merchant, category, sub_category, payment_method,
           bank_name, owner, raw_text, source, loan_id, 'credit' AS txn_type FROM credits
)
"""
_ACCOUNT = "CASE WHEN payment_method = 'CREDIT CARD' THEN 'Credit card' ELSE 'Bank account' END"

# How a payment was made — shared with transaction rules (storage/channels.py)
_ON_CARD, _PAID_METHOD, _PAID_VIA = channels.ON_CARD, channels.PAID_METHOD, channels.PAID_VIA

_SORT_COLUMNS = {"txn_date", "amount", "merchant", "category", "bank_name", "owner", "txn_type"}


def _multi(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


class Filters:
    def __init__(
        self,
        start: date | None = None,
        end: date | None = None,
        merchant: str | None = None,
        txn_type: str | None = Query(None, pattern="^(debit|credit)(,(debit|credit))?$"),
        account: str | None = Query(None, pattern="^(bank|card)(,(bank|card))?$"),
        bank: str | None = None,
        owner: str | None = None,
        category: str | None = None,
        include_transfers: bool = False,
    ):
        self.start, self.end, self.merchant = start, end, (merchant or "").strip()
        # Selecting both values of a two-value filter is the same as no filter
        types, accounts = set(_multi(txn_type)), set(_multi(account))
        self.txn_type = types.pop() if len(types) == 1 else None
        self.account = accounts.pop() if len(accounts) == 1 else None
        self.banks, self.owners, self.categories = _multi(bank), _multi(owner), _multi(category)
        self.include_transfers = include_transfers

    def scope(self) -> tuple[list, dict]:
        """Who / where / when: dates, merchant, account type, bank, person."""
        clauses, params = ["TRUE"], {}
        if self.start:
            clauses.append("txn_date >= :start"); params["start"] = self.start
        if self.end:
            clauses.append("txn_date < :end_excl"); params["end_excl"] = self.end + timedelta(days=1)
        if self.merchant:
            escaped = self.merchant.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("merchant ILIKE :merchant"); params["merchant"] = f"%{escaped}%"
        if self.account == "card":                   # paid with a card (incl. no-statement stand-ins)
            clauses.append(_ON_CARD)
        elif self.account == "bank":
            clauses.append(f"NOT COALESCE({_ON_CARD}, FALSE)")
        if self.banks:
            clauses.append("bank_name = ANY(:banks)"); params["banks"] = self.banks
        if self.owners:
            clauses.append("owner = ANY(:owners)"); params["owners"] = self.owners
        return clauses, params

    def where(self, side: str | None = None) -> tuple[str, dict]:
        """SQL WHERE clause + bound params. `side` forces debit/credit for breakdowns."""
        clauses, params = self.scope()
        txn_type = side or self.txn_type
        if txn_type:
            clauses.append("txn_type = :txn_type"); params["txn_type"] = txn_type
        if self.categories:
            clauses.append("COALESCE(category, 'Other') = ANY(:categories)"); params["categories"] = self.categories
        # Picking Transfer / Investment itself implies including them
        if not self.include_transfers and not any(c in NON_SPEND for c in self.categories):
            clauses.append("COALESCE(category, 'Other') NOT IN ('Transfer', 'Investment')")
        return " AND ".join(clauses), params

    @property
    def breakdown_side(self) -> str:
        # Category / merchant breakdowns sum one side only — mixing debits and
        # credits in one total would be meaningless.
        return "credit" if self.txn_type == "credit" else "debit"


def _num(v):
    return float(v) if v is not None else 0.0


_NUMERIC = ("total", "spend", "income", "other_in", "amount", "avg", "proceeds")


def _rows(db, sql: str, params: dict) -> list[dict]:
    out = []
    for r in db.execute(text(_TXNS + sql), params).mappings().all():
        out.append({k: (v.isoformat() if hasattr(v, "isoformat") else _num(v) if k in _NUMERIC else v)
                    for k, v in r.items()})
    return out


@router.get("/meta")
def meta():
    """Filter options: date bounds, owners, banks, categories."""
    with get_db() as db:
        r = db.execute(text(_TXNS + "SELECT MIN(txn_date)::date AS lo, MAX(txn_date)::date AS hi FROM txns")).one()
        owners = db.execute(text(_TXNS + "SELECT DISTINCT owner FROM txns WHERE owner IS NOT NULL ORDER BY 1")).scalars().all()
        banks = db.execute(text(_TXNS + "SELECT DISTINCT bank_name FROM txns WHERE bank_name IS NOT NULL ORDER BY 1")).scalars().all()
        categories = db.execute(text(_TXNS + "SELECT DISTINCT COALESCE(category, 'Other') FROM txns ORDER BY 1")).scalars().all()
    return {
        "min_date": r.lo.isoformat() if r.lo else None,
        "max_date": r.hi.isoformat() if r.hi else None,
        "owners": owners,
        "banks": banks,
        "categories": categories,
    }


# Top-merchants table: column → SQL expression (whitelist — never interpolate user input)
_MERCHANT_SORTS = {"merchant": "merchant", "category": "category", "count": "count",
                   "avg": "avg", "total": "total", "last_date": "last_date"}
# Factories, not shared objects: FastAPI ties a Query() to the first parameter name it serves,
# so one object reused as `direction` and `merchant_dir` would only ever read `?direction=`.
def _MerchantSort(): return Query("total", pattern="^(merchant|category|count|avg|total|last_date)$")
def _SortDir(): return Query("desc", pattern="^(asc|desc)$")


def _top_merchants(db, where: str, params: dict, sort: str = "total", direction: str = "desc", limit: int = 50):
    """The top `limit` merchants by the chosen column — sorting happens before the cut, so
    'Txns' gives the most frequent merchants, not the top 50 by total re-ordered."""
    order = f"{_MERCHANT_SORTS.get(sort, 'total')} {'ASC' if direction == 'asc' else 'DESC'} NULLS LAST, total DESC"
    return _rows(db, f"""
        SELECT * FROM (
            SELECT merchant, MODE() WITHIN GROUP (ORDER BY category) AS category,
                   SUM(amount) AS total, COUNT(*) AS count, AVG(amount) AS avg,
                   MAX(txn_date)::date AS last_date
            FROM txns WHERE {where} AND merchant IS NOT NULL GROUP BY 1
        ) m ORDER BY {order} LIMIT {int(limit)}""", params)


@router.get("/merchants")
def merchants(f: Filters = Depends(), sort: str = _MerchantSort(), direction: str = _SortDir()):
    """Top merchants table only, sorted by any column (Expenses page)."""
    where, params = f.where(side=f.breakdown_side)
    with get_db() as db:
        return {"merchants": _top_merchants(db, where, params, sort, direction)}


@router.get("/summary")
def summary(f: Filters = Depends(), merchant_sort: str = _MerchantSort(), merchant_dir: str = _SortDir()):
    """KPIs and chart series for the Expenses page."""
    where, params = f.where()
    side = f.breakdown_side
    b_where, b_params = f.where(side=side)

    # Income = the Income category only (salary, interest, dividends…). Other credits that are
    # not transfers — refunds, cashback, unlabelled — are reported separately, never as income.
    agg = """SUM(amount) FILTER (WHERE txn_type = 'debit')  AS spend,
             SUM(amount) FILTER (WHERE txn_type = 'credit' AND category = 'Income') AS income,
             SUM(amount) FILTER (WHERE txn_type = 'credit' AND COALESCE(category, 'Other') <> 'Income') AS other_in"""
    with get_db() as db:
        k = db.execute(text(_TXNS + f"""
            SELECT {agg},
                   COUNT(*) FILTER (WHERE txn_type = 'debit')  AS spend_count,
                   COUNT(*) FILTER (WHERE txn_type = 'credit' AND category = 'Income') AS income_count,
                   COUNT(DISTINCT DATE_TRUNC('month', txn_date)) AS months
            FROM txns WHERE {where}"""), params).mappings().one()

        monthly = _rows(db, f"""
            SELECT DATE_TRUNC('month', txn_date)::date AS month, {agg}
            FROM txns WHERE {where} GROUP BY 1 ORDER BY 1""", params)
        by_owner = _rows(db, f"""
            SELECT COALESCE(owner, 'Unassigned') AS owner, {agg}
            FROM txns WHERE {where} GROUP BY 1 ORDER BY 1""", params)
        by_account = _rows(db, f"""
            SELECT bank_name || ' · ' || {_ACCOUNT} AS account, {agg}
            FROM txns WHERE {where} GROUP BY 1 ORDER BY 2 DESC NULLS LAST""", params)

        categories = _rows(db, f"""
            SELECT COALESCE(category, 'Other') AS category, SUM(amount) AS total, COUNT(*) AS count
            FROM txns WHERE {b_where} GROUP BY 1 ORDER BY 2 DESC""", b_params)
        sub_categories = _rows(db, f"""
            SELECT COALESCE(category, 'Other') AS category, NULLIF(sub_category, '') AS sub_category,
                   SUM(amount) AS total, COUNT(*) AS count
            FROM txns WHERE {b_where} GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 40""", b_params)
        merchants = _top_merchants(db, b_where, b_params, merchant_sort, merchant_dir)
        category_monthly = _rows(db, f"""
            SELECT DATE_TRUNC('month', txn_date)::date AS month,
                   COALESCE(category, 'Other') AS category, SUM(amount) AS total
            FROM txns WHERE {b_where} GROUP BY 1, 2 ORDER BY 1""", b_params)

        # How the spending was paid: each card, and each kind of bank payment (debits only)
        d_where, d_params = f.where(side="debit")
        paid_via = _rows(db, f"""
            SELECT {_PAID_METHOD} AS method, {_PAID_VIA} AS via, SUM(amount) AS total, COUNT(*) AS count
            FROM txns WHERE {d_where} GROUP BY 1, 2 ORDER BY 3 DESC""", d_params)
        paid_monthly = _rows(db, f"""
            SELECT DATE_TRUNC('month', txn_date)::date AS month, {_PAID_METHOD} AS method, SUM(amount) AS total
            FROM txns WHERE {d_where} GROUP BY 1, 2 ORDER BY 1""", d_params)

    spend, income = _num(k["spend"]), _num(k["income"])
    return {
        "kpis": {
            "spend": spend, "spend_count": k["spend_count"],
            "income": income, "income_count": k["income_count"], "other_in": _num(k["other_in"]),
            "net": income - spend,
            "avg_monthly_spend": spend / k["months"] if k["months"] else 0.0,
        },
        "monthly": monthly,
        "by_owner": by_owner,
        "by_account": by_account,
        "breakdown_side": side,
        "categories": categories,
        "sub_categories": sub_categories,
        "merchants": merchants,
        "category_monthly": category_monthly,
        "paid_via": paid_via,
        "paid_monthly": paid_monthly,
    }


@router.get("/transactions")
def transactions(
    f: Filters = Depends(),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    sort: str = "txn_date",
    direction: str = Query("desc", pattern="^(asc|desc)$"),
):
    """One page of individual transactions plus totals for the whole filtered set."""
    where, params = f.where()
    sort_col = sort if sort in _SORT_COLUMNS else "txn_date"   # whitelist — never interpolate user input
    order = f"{sort_col} {direction.upper()} NULLS LAST, txn_date DESC, id"

    with get_db() as db:
        t = db.execute(text(_TXNS + f"""
            SELECT COUNT(*) AS n,
                   SUM(amount) FILTER (WHERE txn_type = 'debit')  AS debits,
                   SUM(amount) FILTER (WHERE txn_type = 'credit') AS credits
            FROM txns WHERE {where}"""), params).mappings().one()
        rows = _rows(db, f"""
            SELECT id::text AS id, txn_date::date AS txn_date, txn_type, amount, merchant, category, sub_category,
                   bank_name, {_ACCOUNT} AS account, {_PAID_VIA} AS paid_via, owner, raw_text,
                   loan_id IS NOT NULL AS locked
            FROM txns WHERE {where}
            ORDER BY {order} LIMIT :limit OFFSET :offset""",
            {**params, "limit": page_size, "offset": (page - 1) * page_size})

    return {
        "total": t["n"],
        "total_debits": _num(t["debits"]),
        "total_credits": _num(t["credits"]),
        "page": page,
        "page_size": page_size,
        "rows": rows,
    }


@router.get("/loans")
def loans(f: Filters = Depends()):
    """Per loan: borrowed, principal repaid, interest paid (within the date / person filters),
    latest outstanding, rate, EMI and how the EMIs were split (split_loan_emis.py)."""
    clauses, params = ["loan_id IS NOT NULL"], {}
    if f.start:
        clauses.append("txn_date >= :start"); params["start"] = f.start
    if f.end:
        clauses.append("txn_date < :end_excl"); params["end_excl"] = f.end + timedelta(days=1)
    if f.owners:
        clauses.append("owner = ANY(:owners)"); params["owners"] = f.owners
    where = " AND ".join(clauses)
    with get_db() as db:
        rows = db.execute(text(_TXNS + f"""
            SELECT loan_id,
                   SUM(amount) FILTER (WHERE txn_type = 'debit' AND sub_category = 'Loan Principal') AS principal,
                   SUM(amount) FILTER (WHERE txn_type = 'debit' AND category = 'Loan')               AS interest,
                   SUM(amount) FILTER (WHERE txn_type = 'credit' AND sub_category = 'Loan Disbursal') AS disbursed,
                   COUNT(*) FILTER (WHERE txn_type = 'debit' AND sub_category = 'Loan Principal')    AS payments,
                   MIN(txn_date)::date AS first, MAX(txn_date)::date AS last
            FROM txns WHERE {where} GROUP BY loan_id"""), params).mappings().all()
        meta = {r["loan_id"]: r for r in db.execute(text("SELECT * FROM loans ORDER BY loan_id")).mappings()}
    by_id = {r["loan_id"]: r for r in rows}
    out = []
    for lid, m in meta.items():
        a = by_id.get(lid, {})
        if f.owners and not any(o in (m["owners"] or "") for o in f.owners):
            continue
        principal, interest = _num(a.get("principal")), _num(a.get("interest"))
        out.append({
            "loan_id": lid, "lender": m["lender"], "product": m["product"], "owners": m["owners"],
            "borrowed": _num(m["sanctioned"]) or _num(a.get("disbursed")),
            "disbursed": _num(a.get("disbursed")),
            "principal_repaid": principal, "interest_paid": interest, "emis_paid": principal + interest,
            "payments": a.get("payments") or 0,
            "outstanding": _num(m["outstanding"]) if m["outstanding"] is not None else None,
            "outstanding_as_of": m["outstanding_as_of"].isoformat() if m["outstanding_as_of"] else None,
            "rate_pct": _num(m["rate_pct"]) if m["rate_pct"] is not None else None,
            "emi": _num(m["emi"]) if m["emi"] is not None else None,
            "split": m["notes"] or m["split_method"], "status": m["status"],
            "first": a["first"].isoformat() if a.get("first") else None,
            "last": a["last"].isoformat() if a.get("last") else None,
        })
    return {
        "loans": out,
        "totals": {k: round(sum(l[k] for l in out), 2) for k in ("principal_repaid", "interest_paid", "emis_paid")},
    }


@router.get("/cashflow")
def cashflow(f: Filters = Depends()):
    """Money in / money out for the date, person, bank and account filters (storage/cashflow.py)."""
    with get_db() as db:
        return cf.cashflow(db, f.start, f.end, f.owners, f.banks, f.account)


@router.get("/cashflow/yearly")
def cashflow_yearly(f: Filters = Depends()):
    """The same statement per calendar year."""
    with get_db() as db:
        return {"years": [{"year": y, **st} for y, st in
                          cf.cashflow(db, f.start, f.end, f.owners, f.banks, f.account, by_year=True).items()]}


# ── Income page ──────────────────────────────────────────────────────────────
# Where money came from. Earned income (salary, interest, dividends, PF, insurance
# maturity…) is the Income category; investment proceeds (stock sales, property refunds)
# are money coming back out of an investment and are shown alongside, never as income.
_SOURCE = """CASE
    WHEN category = 'Income' THEN COALESCE(NULLIF(sub_category, ''), 'Other')
    WHEN sub_category = 'Trading Stocks' OR (category = 'Investment' AND sub_category = 'Stocks') THEN 'Stock sales'
    WHEN category = 'Investment' AND sub_category = 'Home Purchase' THEN 'Property refunds'
    WHEN category = 'Investment' THEN 'Other investment proceeds'
END"""
_SOURCE_LABELS = {"Dividend": "Dividends", "Insurance Payout": "Insurance payout / maturity",
                  "Refund & Cashback": "Cashback", "Other": "Other income"}
_INCOME_ROWS = f"""
, income AS (
    SELECT id, txn_date, amount, merchant, raw_merchant, category, sub_category, payment_method,
           bank_name, owner, raw_text, loan_id, txn_type, {_SOURCE} AS source,
           CASE WHEN category = 'Income' THEN 'earned' ELSE 'proceeds' END AS kind
    FROM txns
    WHERE txn_type = 'credit'
      AND (category IN ('Income', 'Investment') OR sub_category = 'Trading Stocks')
)
"""


def _PayerSort(): return Query("total", pattern="^(merchant|source|count|total|first_date|last_date)$")
def _CreditSort(): return Query("txn_date", pattern="^(txn_date|merchant|source|account|owner|amount)$")
_CREDIT_SORTS = {"txn_date": "txn_date", "merchant": "LOWER(merchant)", "source": "source",
                 "account": "bank_name", "owner": "owner", "amount": "amount"}


def _order(col: str, direction: str, tiebreak: str) -> str:
    return f"{col} {'ASC' if direction == 'asc' else 'DESC'} NULLS LAST, {tiebreak}"


@router.get("/income")
def income(f: Filters = Depends(), payer_sort: str = _PayerSort(), payer_dir: str = _SortDir(),
           credit_sort: str = _CreditSort(), credit_dir: str = _SortDir()):
    """Income by source, year, month, payer, person and account, plus the latest credits.
    The type / category / include-transfers filters don't apply here. The payer and credit
    tables are sorted before the cut, so "lowest first" means the smallest of all, not of the top 25."""
    clauses, params = f.scope()
    where = " AND ".join(clauses)
    payer_col = "LOWER(merchant)" if payer_sort == "merchant" else payer_sort

    def q(sql):
        rows = _rows(db, _INCOME_ROWS + sql, params)
        for r in rows:
            if "source" in r:
                r["source"] = _SOURCE_LABELS.get(r["source"], r["source"])
        return rows

    with get_db() as db:
        k = db.execute(text(_TXNS + _INCOME_ROWS + f"""
            SELECT SUM(amount) FILTER (WHERE kind = 'earned')   AS earned,
                   SUM(amount) FILTER (WHERE kind = 'proceeds') AS proceeds,
                   COUNT(*) FILTER (WHERE kind = 'earned')      AS earned_count,
                   COUNT(DISTINCT DATE_TRUNC('month', txn_date)) FILTER (WHERE kind = 'earned') AS months
            FROM income WHERE {where}"""), params).mappings().one()
        by_source = q(f"""
            SELECT source, kind, SUM(amount) AS total, COUNT(*) AS count, MAX(txn_date)::date AS last_date
            FROM income WHERE {where} GROUP BY 1, 2 ORDER BY 3 DESC""")
        by_year = q(f"""
            SELECT EXTRACT(YEAR FROM txn_date)::int AS year, source, kind, SUM(amount) AS total
            FROM income WHERE {where} GROUP BY 1, 2, 3 ORDER BY 1""")
        by_month = q(f"""
            SELECT DATE_TRUNC('month', txn_date)::date AS month, source, kind, SUM(amount) AS total
            FROM income WHERE {where} GROUP BY 1, 2, 3 ORDER BY 1""")
        payers = q(f"""
            SELECT merchant, MODE() WITHIN GROUP (ORDER BY source) AS source, SUM(amount) AS total,
                   COUNT(*) AS count, MIN(txn_date)::date AS first_date, MAX(txn_date)::date AS last_date
            FROM income WHERE {where} GROUP BY 1
            ORDER BY {_order(payer_col, payer_dir, "total DESC")} LIMIT 50""")
        by_owner = q(f"""
            SELECT COALESCE(owner, 'Unassigned') AS owner,
                   SUM(amount) FILTER (WHERE kind = 'earned') AS total,
                   SUM(amount) FILTER (WHERE kind = 'proceeds') AS proceeds
            FROM income WHERE {where} GROUP BY 1 ORDER BY 2 DESC NULLS LAST""")
        by_account = q(f"""
            SELECT bank_name || ' · ' || {_ACCOUNT} AS account, SUM(amount) AS total
            FROM income WHERE {where} GROUP BY 1 ORDER BY 2 DESC""")
        latest = q(f"""
            SELECT txn_date::date AS txn_date, merchant, source, kind, amount, bank_name,
                   {_ACCOUNT} AS account, owner, raw_text
            FROM income WHERE {where}
            ORDER BY {_order(_CREDIT_SORTS[credit_sort], credit_dir, "txn_date DESC, amount DESC")} LIMIT 200""")
    earned = _num(k["earned"])
    return {
        "kpis": {"earned": earned, "proceeds": _num(k["proceeds"]), "earned_count": k["earned_count"],
                 "months": k["months"], "avg_monthly": earned / k["months"] if k["months"] else 0.0},
        "by_source": by_source, "by_year": by_year, "by_month": by_month, "payers": payers,
        "by_owner": by_owner, "by_account": by_account, "latest": latest,
    }


# ── Net page ─────────────────────────────────────────────────────────────────
@router.get("/net")
def net(f: Filters = Depends()):
    """Cash-flow statement, what's inside its income and spending lines (for the Sankey),
    and income / spending / net by month."""
    with get_db() as db:
        return cf.breakdown(db, f.start, f.end, f.owners, f.banks, f.account)


# ── Recategorise ─────────────────────────────────────────────────────────────
@router.get("/taxonomy")
def taxonomy():
    """The canonical categories and their sub-categories (normalization/taxonomy.py)."""
    return {"categories": CATEGORIES}


def _row(db, txn_type: str, txn_id: str):
    model = Expense if txn_type == "debit" else Credit
    row = db.get(model, txn_id)
    if row is None:
        raise HTTPException(404, "Transaction not found — it may have been re-imported; refresh the page.")
    return model, row


@router.get("/recategorise/preview")
def recategorise_preview(id: str, txn_type: Literal["debit", "credit"]):
    """What the edit dialog needs: the row, whether it's locked, and how many rows share its merchant."""
    with get_db() as db:
        model, row = _row(db, txn_type, id)
        raw = (row.raw_merchant or row.merchant or "")
        same = sum(db.execute(text(f"""SELECT COUNT(*) FROM {t}
                                      WHERE LOWER(COALESCE(raw_merchant, merchant)) = :raw AND loan_id IS NULL"""),
                              {"raw": raw.lower()}).scalar() for t in overrides.TABLES)
        has_override = row.source in overrides.override_sources(db)
        table = "expenses" if model is Expense else "credits"
        paid_via = db.execute(text(f"SELECT {_PAID_VIA} FROM {table} WHERE source = :s"), {"s": row.source}).scalar()
        user_rules.ensure(db)
        rule = db.execute(text("""SELECT r.id, r.name FROM user_rule_hits h JOIN user_rules r ON r.id = h.rule_id
                                  WHERE h.table_name = :t AND h.source = :s"""), {"t": table, "s": row.source}).first()
        return {"id": id, "txn_type": txn_type, "merchant": row.merchant, "raw_merchant": raw,
                "category": row.category, "sub_category": row.sub_category or "",
                "amount": float(row.amount), "txn_date": row.txn_date.date().isoformat(),
                "owner": row.owner, "bank_name": row.bank_name, "paid_via": paid_via,
                "rule": {"id": rule.id, "name": rule.name} if rule else None,
                "locked": row.loan_id is not None, "same_merchant_count": same, "has_override": has_override}


class Recategorise(BaseModel):
    id: str
    txn_type: Literal["debit", "credit"]
    category: str
    sub_category: str = ""
    scope: Literal["one", "merchant", "reset"] = "one"


@router.post("/recategorise")
def recategorise(req: Recategorise):
    """Change one transaction's category, or every transaction from its merchant (now and in
    future imports). See storage/overrides.py for how the change survives re-runs."""
    if req.scope != "reset" and not is_canonical(req.category, req.sub_category):
        raise HTTPException(422, f"'{req.category} / {req.sub_category}' isn't one of the available categories.")
    with get_db() as db:
        model, row = _row(db, req.txn_type, req.id)
        if row.loan_id is not None:
            raise HTTPException(409, "This is a loan EMI row — its principal / interest split is recalculated "
                                     "from the loan documents (split_loan_emis.py), so it can't be changed here.")
        table = "expenses" if model is Expense else "credits"
        if req.scope == "reset":
            # Back to automatic: drop the override, then let mappings + rules decide again
            from storage.repository import MappingRepository, apply_mappings_to_db
            from admin.apply_category_rules import run_rules
            overrides.delete_override(db, row.source)
            row.category, row.sub_category = "Other", ""      # rules only label uncategorised rows
            apply_mappings_to_db(MappingRepository().get_all_sorted(), db)
            run_rules(db)
            db.commit()
            db.refresh(row)
            return {"changed": 1, "scope": "reset", "category": row.category, "sub_category": row.sub_category}
        if req.scope == "one":
            overrides.save_override(db, row.source, table, req.category, req.sub_category,
                                    note=f"{row.merchant} {row.txn_date:%Y-%m-%d} {row.amount}")
            row.category, row.sub_category = req.category, req.sub_category
            db.commit()
            return {"changed": 1, "scope": "one"}

        # Whole merchant: exact mapping, then re-apply mappings + rules so every row follows it
        from storage.repository import MappingRepository, apply_mappings_to_db
        from admin.apply_category_rules import run_rules
        raw = row.raw_merchant or row.merchant or ""
        overrides.save_merchant_mapping(raw, row.merchant or raw, req.category, req.sub_category)
        apply_mappings_to_db(MappingRepository().get_all_sorted(), db)
        run_rules(db)
        db.commit()
        changed = sum(db.execute(text(f"""SELECT COUNT(*) FROM {t} WHERE LOWER(COALESCE(raw_merchant, merchant)) = :raw
                                         AND category = :c AND COALESCE(sub_category, '') = :sc"""),
                                 {"raw": raw.lower(), "c": req.category, "sc": req.sub_category}).scalar()
                      for t in overrides.TABLES)
        return {"changed": changed, "scope": "merchant", "merchant": row.merchant}


# ── Transaction rules ────────────────────────────────────────────────────────
class RuleConditions(BaseModel):
    txn_type: Literal["debit", "credit"] = "debit"
    owners: list[str] = []
    banks: list[str] = []
    paid_via: list[str] = []
    amount_min: float | None = None
    amount_max: float | None = None
    date_from: date | None = None
    date_to: date | None = None
    contains: list[str] = []
    excludes: list[str] = []
    only_unlabelled: bool = True


class RuleIn(BaseModel):
    name: str
    enabled: bool = True
    conditions: RuleConditions
    category: str
    sub_category: str = ""
    merchant_name: str | None = None


def _rule_dict(rule: RuleIn, rule_id: int | None = None) -> dict:
    if not is_canonical(rule.category, rule.sub_category):
        raise HTTPException(422, f"'{rule.category} / {rule.sub_category}' isn't one of the available categories.")
    cond = rule.conditions.model_dump(mode="json")
    errs = user_rules.validate(cond)
    if errs:
        raise HTTPException(422, " ".join(errs))
    return {**rule.model_dump(mode="json"), "conditions": cond, "id": rule_id}


def _jsonable(r: dict) -> dict:
    return {**r, "conditions": dict(r["conditions"])}


@router.get("/rules")
def rules_list():
    """Transaction rules with how many rows each one labels, plus the payment channels to pick from."""
    with get_db() as db:
        rules = user_rules.list_rules(db, with_stats=True)
        db.commit()
    return {"rules": [_jsonable(r) for r in rules], "channels": channels.CHANNELS}


@router.post("/rules/preview")
def rules_preview(rule: RuleIn, id: int | None = None):
    """What a rule would match, without saving it."""
    r = _rule_dict(rule, id)
    with get_db() as db:
        out = user_rules.preview(db, r)
        db.rollback()
    return out


@router.post("/rules")
def rules_create(rule: RuleIn):
    with get_db() as db:
        saved = user_rules.save_rule(db, _rule_dict(rule))
        db.commit()
        saved = next(r for r in user_rules.list_rules(db, with_stats=True) if r["id"] == saved["id"])
    return _jsonable(saved)


@router.put("/rules/{rule_id}")
def rules_update(rule_id: int, rule: RuleIn):
    with get_db() as db:
        try:
            user_rules.save_rule(db, _rule_dict(rule, rule_id))
        except KeyError:
            raise HTTPException(404, "No such rule.")
        db.commit()
        saved = next(r for r in user_rules.list_rules(db, with_stats=True) if r["id"] == rule_id)
    return _jsonable(saved)


class RuleToggle(BaseModel):
    enabled: bool


@router.post("/rules/{rule_id}/enabled")
def rules_toggle(rule_id: int, body: RuleToggle):
    with get_db() as db:
        try:
            user_rules.set_enabled(db, rule_id, body.enabled)
        except KeyError:
            raise HTTPException(404, "No such rule.")
        db.commit()
        saved = next(r for r in user_rules.list_rules(db, with_stats=True) if r["id"] == rule_id)
    return _jsonable(saved)


@router.delete("/rules/{rule_id}")
def rules_delete(rule_id: int):
    """Delete a rule; the rows it labelled go back to their previous label."""
    with get_db() as db:
        try:
            restored = user_rules.delete_rule(db, rule_id)
        except KeyError:
            raise HTTPException(404, "No such rule.")
        db.commit()
    return {"deleted": rule_id, "restored": restored}
