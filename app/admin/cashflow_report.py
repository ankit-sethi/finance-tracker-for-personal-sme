"""
Money in / money out, year by year — the net impact on what you hold.

    python app/admin/cashflow_report.py                     # both of you, every year
    python app/admin/cashflow_report.py --owner <name>      # one person (as in household.json)
    python app/admin/cashflow_report.py --attention         # + big rows whose bucket is a guess
    python app/admin/cashflow_report.py --create-view       # (re)create v_flows for Power BI

Buckets come from FLOWS in normalization/taxonomy.py; see storage/cashflow.py.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sqlalchemy import text

from storage.db import get_db
from storage import cashflow as cf

L = lambda v: f"{v / 1e5:,.1f}L"          # rupees → lakh


def print_years(years: dict):
    keys = [l["key"] for l in next(iter(years.values()))["lines"]] if years else []
    short = {"income": "income", "refunds_other": "refunds", "borrowed": "borrowed", "deposit_back": "dep back",
             "redeemed": "redeemed", "own_accounts": "own accts", "family_others": "family",
             "spend": "spend", "invested": "invested", "principal": "principal", "deposit_paid": "dep paid",
             "cash": "cash"}
    print(f"{'year':>5} " + " ".join(f"{short.get(k, k):>10}" for k in keys) + f" {'in':>10} {'out':>10} {'NET':>10}")
    for y, st in years.items():
        by = {l["key"]: (l["amount"] if l["direction"] == "in" else -l["amount"]) for l in st["lines"]}
        print(f"{y:>5} " + " ".join(f"{L(by[k]):>10}" for k in keys) +
              f" {L(st['money_in']):>10} {L(st['money_out']):>10} {L(st['net']):>10}")
    print("(money out shown negative; own accts / family are net transfers — + means money came in "
          "from accounts not in the data)")


def main():
    ap = argparse.ArgumentParser(description="Year-by-year money in / money out.")
    ap.add_argument("--owner", help="one person, as named in household.json")
    ap.add_argument("--attention", action="store_true", help="list big rows whose bucket is a guess")
    ap.add_argument("--min", type=float, default=cf.ATTENTION_MIN, help="threshold for --attention")
    ap.add_argument("--create-view", action="store_true", help="(re)create the v_flows view")
    args = ap.parse_args()

    with get_db() as db:
        if args.create_view:
            db.execute(text(cf.FLOW_VIEW_SQL)); db.commit()
            print("v_flows created.")
        rec = cf.reconcile(db, args.owner)
        ok = rec["unbucketed"] == 0 and abs(rec["debits"] - rec["debits_bucketed"]) < 0.01 \
            and abs(rec["credits"] - rec["credits_bucketed"]) < 0.01
        print(f"reconciliation: debits ₹{rec['debits']:,.2f}  credits ₹{rec['credits']:,.2f}  "
              f"unbucketed rows {rec['unbucketed']}  → {'OK' if ok else 'MISMATCH'}\n")
        print_years(cf.cashflow(db, owner=args.owner, by_year=True))
        total = cf.cashflow(db, owner=args.owner)
        print(f"\nall years: in {L(total['money_in'])}  out {L(total['money_out'])}  net {L(total['net'])}")
        if args.attention:
            rows = cf.needs_attention(db, owner=args.owner, min_amount=args.min)
            print(f"\nneeds attention (≥ ₹{args.min:,.0f}): {len(rows)} rows, ₹{sum(float(r['amount']) for r in rows):,.0f}")
            for r in rows:
                print(f"  {r['date']} {r['owner']:6} {r['bank_name']:7} {'in ' if r['txn_type'] == 'credit' else 'out'} "
                      f"₹{float(r['amount']):>11,.0f}  {r['reason']:22} {(r['payee'] or '')[:44]}")
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
