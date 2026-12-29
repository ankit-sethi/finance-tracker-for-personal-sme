"""
Split loan EMIs into principal and interest, tag disbursals, and keep a loans summary.

Borrowed money is not income and principal repaid is not spending — the spending happened
where the borrowed money was used (e.g. the house, under Investment). Only interest and
charges are a cost. For every loan in loans.csv this script:

  * finds its repayment rows in the bank data (repay / prepay / interest-only patterns,
    optional amount bounds) and its disbursals (credits),
  * works out each repayment's interest from the best source available:
      ledger        SBI loan-account entries in the e-statements (monthly interest charged)
      quarterly     Axis loan statements (cumulative interest paid at each quarter end)
      certificates  HDFC FY interest certificates; later years estimated from the
                    outstanding balance, re-anchored on prepayment letters
      flexi         interest-only ECS debits are interest, lump payments are principal
      estimate      rate x outstanding (amortisation from sanction, or the last known balance)
  * splits the row in two — principal (Transfer / Loan Principal, money moved) and interest
    (Loan / Interest, a cost) — whose amounts add up to the original EMI, so account totals
    are unchanged. Disbursals become Transfer / Loan Disbursal.

Re-runnable: earlier splits are merged back first. `manage_mappings.py apply` leaves
loan-linked rows (loan_id set) alone.

    python app/admin/split_loan_emis.py --dry-run
    python app/admin/split_loan_emis.py
"""
import sys
import os
import csv
import argparse
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text

from storage.db import get_db
from storage.models import Expense, Credit
from normalization.categorizer import find_mapping
from ingestion.loan_documents import (pdf_text, sbi_ledger, hdfc_certificate, hdfc_prepayment,
                                      axis_loan_statement, fy_of)

ROOT = Path(__file__).resolve().parents[2]
PRINCIPAL = ("Transfer", "Loan Principal")
INTEREST = ("Loan", "Interest")
DISBURSAL = ("Transfer", "Loan Disbursal")


# ── config ────────────────────────────────────────────────────────────────────
def load_loans(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(l for l in f if not l.startswith("#")))
    for r in rows:
        for k in ("repay_patterns", "prepay_patterns", "interest_only_patterns", "disbursal_patterns"):
            r[k] = [SimpleNamespace(raw_pattern=p.strip().lower(), clean_name="*")
                    for p in (r.get(k) or "").split("|") if p.strip()]
        for k in ("sanctioned", "rate_pct", "emi", "amount_min", "amount_max"):
            r[k] = float(r[k]) if (r.get(k) or "").strip() else None
        r["start_date"] = date.fromisoformat(r["start_date"]) if r.get("start_date") else None
        # A balance read off the lender's app / statement: wins over the documents when it is newer
        r["outstanding"] = float(r["outstanding"]) if (r.get("outstanding") or "").strip() else None
        r["outstanding_as_of"] = date.fromisoformat(r["outstanding_as_of"].strip()) if (r.get("outstanding_as_of") or "").strip() else None
    return rows


def _matches(name: str, patterns: list) -> bool:
    return bool(patterns) and find_mapping(name, patterns) is not None


# ── documents ─────────────────────────────────────────────────────────────────
def load_documents(docs: Path) -> dict:
    ledger, seen = defaultdict(list), set()
    for p in sorted((docs / "Bank" / "SBI").rglob("*Account statement.pdf")):
        for e in sbi_ledger(pdf_text(str(p))):
            key = (e["account"], e["date"], e["kind"], e["amount"])
            if key not in seen:
                seen.add(key)
                ledger[e["account"]].append(e)
    certs, prepays, axis = {}, {}, {}
    for p in sorted((docs / "Loan" / "HDFC home loan").rglob("*.pdf")):
        t = pdf_text(str(p))
        if (c := hdfc_certificate(t)):
            certs[c["from"]] = c
        if (pp := hdfc_prepayment(t)):
            prepays[pp["date"]] = pp
    for p in sorted((docs / "Loan" / "Axis Bank loan").rglob("*Loan statement*.pdf")):
        if (a := axis_loan_statement(pdf_text(str(p)))):
            axis[a["as_of"]] = a
    return {"ledger": ledger, "certs": certs, "prepays": dict(sorted(prepays.items())),
            "axis": dict(sorted(axis.items()))}


# ── interest models ───────────────────────────────────────────────────────────
def _month(d) -> str:
    return d.strftime("%Y-%m")


def _amortise(start_balance: float, start: date, rate: float, emi: float, until: date,
              anchors: dict | None = None) -> dict[str, tuple[float, float]]:
    """Month → (interest, opening balance) for a standard EMI loan; anchors {date: balance} reset it."""
    out, bal, d = {}, start_balance, date(start.year, start.month, 1)
    anchors = dict(sorted((anchors or {}).items()))
    while d <= until:
        for a_date, a_bal in anchors.items():
            if a_date.year == d.year and a_date.month == d.month:
                bal = a_bal
        interest = round(bal * rate / 1200, 2)
        out[_month(d)] = (interest, bal)
        bal = max(0.0, bal - max(0.0, emi - interest))
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return out


def interest_for(loan: dict, rows: list, docs: dict) -> dict:
    """Expense row id → (interest, method). Rows not in the dict are all principal."""
    out, method = {}, loan["method"]
    rate = loan["rate_pct"] or 0.0
    repay = [r for r in rows if r._kind == "repay"]
    for r in rows:
        if r._kind == "interest_only":
            out[r.id] = (float(r.amount), "interest-only")

    if method == "flexi":
        return out                                           # lumps are principal

    if method == "ledger":
        entries = sorted(docs["ledger"].get(loan["account_ref"], []), key=lambda e: e["date"])
        charged = defaultdict(float)
        for e in entries:
            if e["kind"] == "interest":
                charged[_month(e["date"])] += e["amount"]
        first = entries[0]["date"] if entries else None
        # before the ledger starts: amortise from sanction (fixed-EMI loans); after gaps: last balance
        pre = _amortise(loan["sanctioned"] or 0.0, loan["start_date"], rate, loan["emi"] or 0.0,
                        first or date.today()) if loan["start_date"] and loan["emi"] else {}
        by_month = defaultdict(list)
        for r in repay:
            by_month[_month(r.txn_date)].append(r)
        for m, rs in by_month.items():
            if m in charged:
                total, how = charged[m], "ledger"
            else:
                prior = [e for e in entries if _month(e["date"]) <= m]
                if prior:
                    total, how = prior[-1]["balance"] * rate / 1200, "estimate (last ledger balance)"
                elif m in pre:
                    total, how = pre[m][0], "estimate (amortisation)"
                else:
                    continue
            paid = sum(float(r.amount) for r in rs)
            for r in rs:
                out[r.id] = (round(min(float(r.amount), total * float(r.amount) / paid), 2), how)
        return out

    if method == "quarterly":
        anchors = docs["axis"]
        prev_date, prev_cum = loan["start_date"] - timedelta(days=1), 0.0
        windows = []
        for d, a in anchors.items():
            windows.append((prev_date, d, a["interest_paid"] - prev_cum))
            prev_date, prev_cum = d, a["interest_paid"]
        for lo, hi, interest in windows:
            rs = [r for r in repay if lo < r.txn_date.date() <= hi]
            paid = sum(float(r.amount) for r in rs)
            for r in rs:
                out[r.id] = (round(min(float(r.amount), interest * float(r.amount) / paid), 2), "statement (quarter)")
        if anchors:                                          # after the last statement: estimate
            last_d, last = list(anchors.items())[-1]
            bal = last["outstanding"] or 0.0
            for r in sorted((r for r in rows if r.txn_date.date() > last_d), key=lambda r: r.txn_date):
                if r._kind == "repay":
                    i = round(min(float(r.amount), bal * rate / 1200), 2)
                    out[r.id] = (i, "estimate (last statement balance)")
                    bal -= float(r.amount) - i
                elif r._kind == "prepay":
                    bal -= float(r.amount)
        return out

    if method == "certificates":
        certs, prepays = docs["certs"], docs["prepays"]
        # balance after the last certificate = sanctioned − principal repaid in all certified years
        last_cert = max(certs.values(), key=lambda c: c["to"]) if certs else None
        anchors = {pp["date"]: pp["outstanding_after"] for pp in prepays.values()}
        est = {}
        if last_cert and loan["emi"]:
            start_bal = (loan["sanctioned"] or 0.0) - sum(c["principal"] for c in certs.values())
            # rate: the last certificate's, then each prepayment letter's from its date
            est_rate = last_cert["rate"] or rate
            d = last_cert["to"] + timedelta(days=1)
            bal = start_bal
            while d <= date.today():
                for pp in prepays.values():
                    if (pp["date"].year, pp["date"].month) == (d.year, d.month):
                        bal, est_rate = pp["outstanding_after"], pp["rate"] or est_rate
                i = bal * est_rate / 1200
                est[_month(d)] = (i, bal)
                bal = max(0.0, bal - max(0.0, loan["emi"] - i))
                d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        for r in repay:
            fy_start, _ = fy_of(r.txn_date.date())
            if fy_start in certs:
                c = certs[fy_start]
                ratio, how = c["interest"] / (c["interest"] + c["principal"]), "interest certificate"
            elif _month(r.txn_date) in est:
                ratio, how = min(1.0, est[_month(r.txn_date)][0] / loan["emi"]), "estimate (balance-anchored)"
            else:
                continue
            out[r.id] = (round(float(r.amount) * ratio, 2), how)
        return out

    if method == "estimate" and loan["start_date"] and loan["emi"]:
        sched = _amortise(loan["sanctioned"] or 0.0, loan["start_date"], rate, loan["emi"], date.today())
        for r in repay:
            if _month(r.txn_date) in sched:
                out[r.id] = (round(min(float(r.amount), sched[_month(r.txn_date)][0]), 2), "estimate (amortisation)")
    return out


def outstanding_of(loan: dict, docs: dict, principal_after: dict, prepaid: list = (),
                   drawn_after: dict | None = None) -> tuple[float | None, date | None]:
    """Latest known principal outstanding (documents, or the balance given in loans.csv), plus
    money drawn and less principal repaid in the data since."""
    known, already = None, 0.0
    if loan["method"] == "ledger" and docs["ledger"].get(loan["account_ref"]):
        e = max(docs["ledger"][loan["account_ref"]], key=lambda e: e["date"])
        known = (e["balance"], e["date"])
    elif loan["method"] == "quarterly" and docs["axis"]:
        d, a = list(docs["axis"].items())[-1]
        known = (a["outstanding"], d)
    elif loan["method"] == "certificates" and docs["prepays"]:
        d, pp = list(docs["prepays"].items())[-1]
        known = (pp["outstanding_after"], d)
        # The letter's balance is *after* its prepayment, but the bank debit for it can land a few
        # days after the letter's date — don't subtract that one again.
        match = next((a for pd, a in prepaid if 0 <= (pd - d).days <= 31 and abs(a - pp["amount"]) <= 0.02 * pp["amount"]), None)
        already = match or 0.0
    if loan.get("outstanding") is not None and loan.get("outstanding_as_of") and             (not known or loan["outstanding_as_of"] >= known[1]):
        known, already = (loan["outstanding"], loan["outstanding_as_of"]), 0.0
    if not known:
        return None, None
    bal, as_of = known
    drawn_after = drawn_after or {}
    later = sum(v for d, v in principal_after.items() if d > as_of) - already
    drawn = sum(v for d, v in drawn_after.items() if d > as_of)
    return (round(max(0.0, bal + drawn - later), 2),
            max([as_of] + [d for d in list(principal_after) + list(drawn_after) if d > as_of]))


# ── main ──────────────────────────────────────────────────────────────────────
def run_split(config: Path = ROOT / "loans.csv", docs_dir: Path = ROOT / "RawData" / "Unlocked",
              dry_run: bool = False, verbose: bool = True):
    """Re-derive every loan split from scratch (idempotent). Returns (merged, report)."""
    if not Path(config).exists():
        return 0, []
    loans = load_loans(Path(config))
    if verbose:
        print("reading loan documents …")
    docs = load_documents(Path(docs_dir))
    if verbose:
        print(f"  SBI ledger accounts: {{{', '.join(f'{k}: {len(v)} entries' for k, v in docs['ledger'].items())}}}; "
          f"HDFC certificates: {len(docs['certs'])}; prepayment letters: {len(docs['prepays'])}; Axis statements: {len(docs['axis'])}")

    with get_db() as db:
        # 1. merge earlier splits back and unlink
        merged = 0
        for child in db.query(Expense).filter(Expense.source.like("%#interest")).all():
            parent = db.query(Expense).filter(Expense.source == child.source[:-len("#interest")]).first()
            if parent:
                parent.amount = float(parent.amount) + float(child.amount)
            db.delete(child)
            merged += 1
        db.flush()
        for model in (Expense, Credit):
            for r in db.query(model).filter(model.loan_id.isnot(None)).all():
                r.loan_id, r.category, r.sub_category = None, "Other", ""   # re-derived below / by `apply`

        expenses = db.query(Expense).all()
        credits = db.query(Credit).all()
        report = []
        for loan in loans:
            rows = []
            for r in expenses:
                name = r.raw_merchant or r.merchant or ""
                amt = float(r.amount)
                if _matches(name, loan["interest_only_patterns"]):
                    r._kind = "interest_only"
                elif _matches(name, loan["prepay_patterns"]):
                    r._kind = "prepay"
                elif _matches(name, loan["repay_patterns"]) and \
                        (loan["amount_min"] is None or amt >= loan["amount_min"]) and \
                        (loan["amount_max"] is None or amt <= loan["amount_max"]):
                    r._kind = "repay"
                else:
                    continue
                if r.loan_id:          # already claimed by an earlier loan in the config
                    continue
                r.loan_id = loan["loan_id"]
                rows.append(r)
            disb = [c for c in credits if _matches(c.raw_merchant or c.merchant or "", loan["disbursal_patterns"])
                    and not c.loan_id]
            for c in disb:
                c.loan_id, (c.category, c.sub_category) = loan["loan_id"], DISBURSAL

            interest = interest_for(loan, rows, docs)
            paid = principal = int_total = 0.0
            methods, principal_by_date, prepaid = defaultdict(int), defaultdict(float), []
            for r in rows:
                amt = float(r.amount)
                i, how = interest.get(r.id, (0.0, "principal" if r._kind == "prepay" else ("principal (lump)" if loan["method"] == "flexi" else "unsplit")))
                i = max(0.0, min(amt, i))
                p = round(amt - i, 2)
                paid += amt; principal += p; int_total += i; methods[how] += 1
                principal_by_date[r.txn_date.date()] += p
                if r._kind == "prepay":
                    prepaid.append((r.txn_date.date(), p))
                if p <= 0:                                   # all interest: no split needed
                    r.category, r.sub_category = INTEREST
                    continue
                r.amount, (r.category, r.sub_category) = p, PRINCIPAL
                if i > 0:
                    db.add(Expense(
                        txn_date=r.txn_date, amount=i, currency=r.currency, merchant=r.merchant,
                        raw_merchant=r.raw_merchant, category=INTEREST[0], sub_category=INTEREST[1],
                        payment_method=r.payment_method, bank_name=r.bank_name, owner=r.owner,
                        source=f"{r.source}#interest", raw_text=r.raw_text, embedding=r.embedding,
                        loan_id=loan["loan_id"]))
            drawn_by_date = defaultdict(float)
            for c in disb:
                drawn_by_date[c.txn_date.date()] += float(c.amount)
            out, as_of = outstanding_of(loan, docs, principal_by_date, prepaid, drawn_by_date)
            if loan["outstanding"] is not None and as_of and as_of >= (loan["outstanding_as_of"] or as_of):
                methods["outstanding: from loans.csv balance"] = 1
            disbursed = sum(float(c.amount) for c in disb)
            if out is None and disbursed:            # no documents (Bajaj): disbursed − principal repaid
                out = round(max(0.0, disbursed - principal), 2)
                as_of = max(principal_by_date) if principal_by_date else None
                methods["outstanding: disbursed − repaid (est.)"] = 1
            report.append((loan, len(rows), len(disb), paid, principal, int_total,
                           sum(float(c.amount) for c in disb), dict(methods), out, as_of))

            if not dry_run:
                db.execute(text("""
                    INSERT INTO loans (loan_id, lender, product, owners, sanctioned, rate_pct, emi, start_date,
                                       split_method, outstanding, outstanding_as_of, status, notes, updated_at)
                    VALUES (:id, :lender, :product, :owners, :sanctioned, :rate, :emi, :start, :method,
                            :out, :as_of, :status, :notes, NOW())
                    ON CONFLICT (loan_id) DO UPDATE SET lender = EXCLUDED.lender, product = EXCLUDED.product,
                        owners = EXCLUDED.owners, sanctioned = EXCLUDED.sanctioned, rate_pct = EXCLUDED.rate_pct,
                        emi = EXCLUDED.emi, start_date = EXCLUDED.start_date, split_method = EXCLUDED.split_method,
                        outstanding = EXCLUDED.outstanding, outstanding_as_of = EXCLUDED.outstanding_as_of,
                        status = EXCLUDED.status, notes = EXCLUDED.notes, updated_at = NOW()"""),
                    {"id": loan["loan_id"], "lender": loan["lender"], "product": loan["product"], "owners": loan["owners"],
                     "sanctioned": loan["sanctioned"], "rate": loan["rate_pct"], "emi": loan["emi"],
                     "start": loan["start_date"], "method": loan["method"], "out": out, "as_of": as_of,
                     "status": "Closed" if out == 0 else "Active",
                     "notes": "; ".join(f"{k}: {v}" for k, v in sorted(methods.items()))})

        if not dry_run:
            db.execute(text("DELETE FROM loan_ledger"))
            for loan in loans:
                if loan["method"] == "ledger":
                    for e in docs["ledger"].get(loan["account_ref"], []):
                        db.execute(text("INSERT INTO loan_ledger (loan_id, entry_date, kind, amount, balance, source) "
                                        "VALUES (:l, :d, :k, :a, :b, 'SBI e-statement') ON CONFLICT DO NOTHING"),
                                   {"l": loan["loan_id"], "d": e["date"], "k": e["kind"], "a": e["amount"], "b": e["balance"]})
            db.commit()
        else:
            db.rollback()

    return merged, report


def main():
    sys.stdout.reconfigure(encoding="utf-8")     # split labels use "−"; the Windows console codepage can't print it
    ap = argparse.ArgumentParser(description="Split loan EMIs into principal + interest.")
    ap.add_argument("--config", default=str(ROOT / "loans.csv"))
    ap.add_argument("--docs", default=str(ROOT / "RawData" / "Unlocked"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    merged, report = run_split(Path(args.config), Path(args.docs), args.dry_run)

    print(f"\nmerged back {merged} earlier interest rows")
    print(f"{'loan':14} {'rows':>5} {'paid':>13} {'principal':>13} {'interest':>12} {'disbursed':>12} {'outstanding':>13}  split")
    for loan, n, nd, paid, p, i, dsb, methods, out, as_of in report:
        print(f"{loan['loan_id']:14} {n:5} {paid:13,.0f} {p:13,.0f} {i:12,.0f} {dsb:12,.0f} "
              f"{(f'{out:,.0f}' if out is not None else '—'):>13}  {methods}" + (f"  (as of {as_of})" if as_of else ""))
    print("\nDry run — nothing saved." if args.dry_run else "\nSaved.")


if __name__ == "__main__":
    main()
