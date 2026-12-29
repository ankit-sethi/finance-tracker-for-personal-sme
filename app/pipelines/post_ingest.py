"""
After any import: re-derive every category and loan split so new rows follow the
money-in / money-out framework, then check the books still reconcile.

    apply mappings → rules (IMPS, interest, card labels, card bills without a statement,
    Rapido, then the dashboard's transaction rules) → loan EMI split → apply mappings → rules

Every step is idempotent, so this is safe to run after each file or batch. Called by the
PDF pipeline CLI, the inbox watcher, POST /ingest and POST /upload; run it by hand with
    python app/pipelines/post_ingest.py
"""
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from storage.db import get_db
from storage.repository import MappingRepository, apply_mappings_to_db
from storage import cashflow as cf
from storage.overrides import load_csv
from storage import user_rules
from admin.apply_category_rules import run_rules
from admin.split_loan_emis import run_split

log = logging.getLogger(__name__)


def _apply_and_rules():
    mappings = MappingRepository().get_all_sorted()
    with get_db() as db:
        applied = apply_mappings_to_db(mappings, db)
        rules = run_rules(db)
        db.commit()
    return applied, rules


def reclassify(verbose: bool = False) -> dict:
    with get_db() as db:                 # restore dashboard overrides + transaction rules after a rebuild
        load_csv(db)
        user_rules.load_json(db)
        db.commit()
    applied, _ = _apply_and_rules()
    _, loans = run_split(verbose=verbose)
    applied2, rules = _apply_and_rules()
    with get_db() as db:
        rec = cf.reconcile(db)
        attention = cf.needs_attention(db)
    ok = rec["unbucketed"] == 0 and abs(rec["debits"] - rec["debits_bucketed"]) < 0.01 \
        and abs(rec["credits"] - rec["credits_bucketed"]) < 0.01
    summary = {
        "reconciled": ok,
        "mapped_rows": applied["total_expenses"] + applied["total_credits"]
                       + applied2["total_expenses"] + applied2["total_credits"],
        "loans_split": len(loans),
        "needs_attention": [{**r, "amount": float(r["amount"]), "date": str(r["date"])} for r in attention],
    }
    if not ok:
        log.error("cash-flow buckets do not reconcile to account totals: %s", rec)
    return summary


def print_summary(s: dict):
    print(f"\nreclassified: {s['mapped_rows']} rows re-mapped, {s['loans_split']} loans split, "
          f"books {'reconcile' if s['reconciled'] else 'DO NOT reconcile'}")
    att = s["needs_attention"]
    if att:
        by = {}
        for r in att:
            n, amt = by.get(r["reason"], (0, 0.0))
            by[r["reason"]] = (n + 1, amt + r["amount"])
        print("needs attention (≥ ₹{:,.0f}): ".format(cf.ATTENTION_MIN) +
              "; ".join(f"{k} {n} (₹{amt:,.0f})" for k, (n, amt) in by.items()) +
              " — see python app/admin/cashflow_report.py --attention")


if __name__ == "__main__":
    print_summary(reclassify(verbose=True))
