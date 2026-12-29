"""
Rule-based categorisation that merchant-pattern mappings can't express.
Run after `manage_mappings.py import` + `apply` (mappings first, rules last):

    python app/admin/apply_category_rules.py --dry-run   # show what would change
    python app/admin/apply_category_rules.py             # apply

Rules
  1. IMPS charges → Transfer / Bank Transfer
       Uncategorised rows whose statement line mentions IMPS and that are charges or
       verifications: "IMPSP2P<ref>" fee rows, or ₹1 penny drops. IMPS payments to people and
       businesses stay spending. Citi's "IMPS OUTWARD ORG UPI" is UPI and never counts;
       rows with an explicit mapping are left alone.
  2. One-time UPI payment to a person → Rapido (Transport / Ride Hailing)
       An HDFC or Axis bank-account person-to-person UPI debit on/after --ride-from,
       of at most --ride-max rupees, to a payee that appears
       only once in all transactions, whose name doesn't look like a business, and that
       is still uncategorised ('Other', the bogus 'Bills / Telecom' from the 'vi'
       keyword, or 'Transfer / UPI').
       Broader, account-specific versions are transaction rules defined in the dashboard
       (storage/user_rules.py), which run after these built-in rules.
  3. Interest depends on the account
       Bank account interest credits ('INTERESTPAIDTILL…')  → Income / Interest
       Credit-card interest / finance charges               → Bills / Finance Charges
  4. Bank-provided category (Axis card statements)
       Axis prints a merchant category (MCC-style: RESTAURANTS, FUEL, CLOTH STORES…) on
       every card line; still-uncategorised rows take the matching canonical category.
  5. Card bill paid for a month with no statement for that card → Card Spend / No Statement
       The payment is otherwise a transfer and the purchases behind it are missing, so it
       stands in for them until the statement is imported (then it reverts automatically).
  6. Credit tagged Bills / Bank by a bank-name keyword ("icici", "hdfc"…) that isn't a fee
     reversal → Transfer / Other: it's money from someone whose bank is named in the line.
  7. Bank debit of ≥ ₹1,000 whose exact amount arrives as a payment on a card statement within
     3 days → Transfer / Card Payment: a card bill paid through an app (CRED, CheQ, Google Pay
     "GOOGLEINDIADIGITAL"…) that the narration doesn't name. Runs before rule 5.
  8. Card line that starts with the merchant's bank or payment gateway ("AXIS BANK*SEIKO",
     "Paytm RELIANCERETAIL") and so matched a bank-fee / wallet keyword → re-matched on the part
     after the prefix; unknown merchants are left uncategorised for review.
"""
import sys
import os
import re
import argparse
from collections import defaultdict
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import func, or_, and_

from storage.db import get_db
from storage.models import Expense, Credit
from storage.repository import MappingRepository
from storage.overrides import apply_overrides
from storage import user_rules
import config
from normalization.categorizer import find_mapping

# Name fragments that mark a payee as a business rather than a person
_BUSINESS_RE = re.compile(
    r"enterprise|store|shop|mart(?!h)|trader|trading|hotel|house|cafe|restaurant|medical|medico|"
    r"pharma|chemist|drug|service|pvt|ltd|limited|llp|food|sweet|bakery|baker|kirana|general|"
    r"station|cent(re|er)|agenc|solution|technolog|india|payment|bank|gift|misal|tea|chai|juice|"
    r"fruit|vegetable|dairy|salon|studio|clinic|hospital|school|academy|petrol|fuel|garden|floor|"
    r"collection|fashion|mobile|electronic|hardware|kitchen|canteen|dhaba(?!n)|snack|corner|point|"
    r"zone|mall|market|world|gallery|hotele|bhandar|vastra|jewel|optic|motors|auto|book|parlou?r|"
    r"pizza|facilit|kulfi|softech|privat|airpor|paan|sandwich|speaks",
    re.IGNORECASE,
)

IMPS_CHARGE_MAX = 1.0                  # ₹1 IMPS rows are account-verification (penny drop) credits
RIDE_BANKS = ("HDFC", "AXIS")          # bank accounts the Rapido rule applies to
RIDE_FROM = date(2024, 1, 1)           # Rapido use started recently

_UNCATEGORISED = and_(Expense.loan_id.is_(None), or_(
    Expense.category == "Other",
    Expense.category.is_(None),
    and_(Expense.category == "Bills", Expense.sub_category == "Telecom"),
    and_(Expense.category == "Transfer", Expense.sub_category == "UPI"),
))


def imps_rule(db) -> list:
    mappings = MappingRepository().get_all_sorted()
    changed = []
    for model in (Expense, Credit):
        rows = db.query(model).filter(
            model.raw_text.ilike("%IMPS%"),
            # Citibank labels every UPI payment "IMPS OUTWARD ORG [(ref)] UPI To …" — that's UPI
            model.raw_text.op("!~*")(r"IMPS (OUT|IN)WARD ORG.*UPI"),
            ~and_(model.category == "Transfer", model.sub_category.in_(["Self Transfer", "Card Payment", "Bank Transfer"])),
        ).all()
        for r in rows:
            raw = r.raw_merchant or r.merchant or ""
            if find_mapping(raw, mappings) or r.category not in ("Other", None):
                continue
            # Only charges: the "IMPSP2P<ref>…" fee rows, or ₹1 account verifications.
            # IMPS payments to people/businesses stay spending.
            if not (re.match(r"^\W*IMPSP2P", raw, re.IGNORECASE) or float(r.amount) <= IMPS_CHARGE_MAX):
                continue
            changed.append((model.__name__, r, r.category, r.sub_category))
            r.category, r.sub_category = "Transfer", "Bank Transfer"
    return changed


# Axis card category label → canonical (category, sub_category). Labels that carry no
# information (MISCELLANEOUS, SERVICES, TRANSPORT) are deliberately absent.
AXIS_CARD_CATEGORIES = {
    "RESTAURANTS":          ("Food", "Dining"),
    "FOOD PRODUCTS":        ("Shopping", "Groceries"),
    "CLOTH STORES":         ("Shopping", "Fashion"),
    "JEWELLERY":            ("Shopping", "Jewellery"),
    "DEPT STORES":          ("Shopping", "General"),
    "MISC STORE":           ("Shopping", "General"),
    "RETAIL STORES":        ("Shopping", "General"),
    "HOME FURNISHING":      ("Shopping", "Home & Furniture"),
    "BOOKS AND STATIONERY": ("Shopping", "Books & Stationery"),
    "FUEL":                 ("Transport", "Fuel"),
    "AUTO SERVICES":        ("Transport", "Vehicle"),
    "HOTELS":               ("Travel", "Hotels"),
    "AIRLINES":             ("Travel", "Flights"),
    "TRAVEL":               ("Travel", "Booking"),
    "MEDICAL":              ("Health", "Medicine"),
    "EDUCATION":            ("Education", "Courses"),
    "ENTERTAINMENT":        ("Entertainment", "Events"),
}
_AXIS_LABEL_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, AXIS_CARD_CATEGORIES), key=len, reverse=True))
                            + r")\s+[\d,]+\.\d{2}\s+(?:Dr|Cr)\s*$")


def axis_card_category_rule(db) -> list:
    changed = []
    for model in (Expense, Credit):
        rows = db.query(model).filter(model.bank_name == "AXIS", model.payment_method == "CREDIT CARD",
                                      model.category == "Other").all()
        for r in rows:
            m = _AXIS_LABEL_RE.search(r.raw_text or "")
            if m:
                changed.append((model.__name__, r, r.category, r.sub_category))
                r.category, r.sub_category = AXIS_CARD_CATEGORIES[m.group(1)]
    return changed


# Card bill payments from bank accounts → which card they pay (narration pattern, bank, owner),
# from household.json (card numbers are personal). CRED / CheQ payments don't say which card,
# so they stay transfers.
CARD_PAYMENTS = [(re.compile(p, re.I), bank, owner) for p, bank, owner in config.CARD_PAYMENTS]


# Card lines often name the merchant's bank or payment gateway first: "AXIS BANK*SEIKO",
# "KOTAKBANK*DADUS", "Paytm RELIANCERETAILLIM", "Razorpay*ZEPTO". The bank / wallet keyword then
# wins and a watch becomes a bank charge. Re-match on the part after the prefix.
GATEWAY_PREFIX = re.compile(r"^\s*(?:[A-Z]+\s?BANK\s?\*|PAYTM\s*\*?|RAZORPAY\s*\*?|PAYU\s*\*?|EASEBUZZ\s*\*?|CCAVENUE\s*\*?)\s*", re.I)
GATEWAY_CATEGORIES = {("Bills", "Bank"), ("Finance", "Wallet")}


def card_gateway_rule(db) -> list:
    mappings = MappingRepository().get_all_sorted()
    changed = []
    for r in db.query(Expense).filter(Expense.payment_method == "CREDIT CARD", Expense.loan_id.is_(None)).all():
        raw = r.raw_merchant or r.merchant or ""
        if (r.category, r.sub_category or "") not in GATEWAY_CATEGORIES or not GATEWAY_PREFIX.match(raw):
            continue
        rest = GATEWAY_PREFIX.sub("", raw).strip()
        m = find_mapping(rest, mappings) if rest else None
        target = (m.category, m.sub_category or "") if m and (m.category, m.sub_category or "") not in GATEWAY_CATEGORIES \
            else ("Other", "")                         # unknown merchant: leave it for review, not a bank fee
        changed.append(("Expense", r, r.category, r.sub_category))
        r.category, r.sub_category = target
    return changed


# Cards whose bill payments must be seen arriving on a statement in the data (rule 7) to count
# as covered: payments that don't arrive went to a card of the same bank that isn't in the data.
STRICT_MATCH = {"AMEX": True}

REPAY_MIN = 1000          # smaller exact matches can be coincidence
REPAY_DAYS = 3


def card_repayment_match_rule(db) -> tuple[list, set]:
    """A bank debit whose exact amount (to the paisa) arrives as a payment on a card statement
    within a few days is that card's bill — whatever app it went through (CRED, CheQ, Google
    Pay's GOOGLEINDIADIGITAL…), which the narration often doesn't say. Each card payment
    matches one debit. Returns (changed rows, ids of every matched debit)."""
    pays = defaultdict(list)                 # amount → [(date, credit id)]
    for c in db.query(Credit).filter(Credit.payment_method == "CREDIT CARD", Credit.category == "Transfer",
                                     Credit.sub_category == "Card Payment"):
        pays[round(float(c.amount), 2)].append((c.txn_date.date(), c.id))
    rows = db.query(Expense).filter(
        Expense.payment_method.is_distinct_from("CREDIT CARD"), Expense.loan_id.is_(None),
        Expense.amount >= REPAY_MIN,
        or_(Expense.category.notin_(["Transfer", "Investment"]), Expense.category.is_(None),
            and_(Expense.category == "Transfer", Expense.sub_category == "Card Payment"))
    ).order_by(Expense.txn_date).all()
    used, matched, changed = set(), set(), []
    for r in rows:
        d = r.txn_date.date()
        options = [(abs((pd - d).days), cid) for pd, cid in pays.get(round(float(r.amount), 2), [])
                   if cid not in used and abs((pd - d).days) <= REPAY_DAYS]
        if not options:
            continue
        used.add(min(options)[1])
        matched.add(r.id)
        if (r.category, r.sub_category) != ("Transfer", "Card Payment"):
            changed.append(("Expense", r, r.category, r.sub_category))
            r.category, r.sub_category = "Transfer", "Card Payment"
    return changed, matched


def card_without_statement_rule(db, matched: set = frozenset()) -> list:
    """A card bill paid for a month with no statement for that card in the data hides the
    spending it paid for (the payment is a transfer, the purchases are missing). Such
    payments count as spending — Card Spend / No Statement — until the statement is added."""
    covered = defaultdict(set)              # (bank, owner) → {(year, month)} with card rows
    for bank, owner, d in db.query(Expense.bank_name, Expense.owner, Expense.txn_date).filter(
            Expense.payment_method == "CREDIT CARD"):
        covered[(bank, owner)].add((d.year, d.month))
    for bank, owner, d in db.query(Credit.bank_name, Credit.owner, Credit.txn_date).filter(
            Credit.payment_method == "CREDIT CARD"):
        covered[(bank, owner)].add((d.year, d.month))

    changed = []
    rows = db.query(Expense).filter(
        Expense.payment_method.is_distinct_from("CREDIT CARD"), Expense.loan_id.is_(None),
        or_(and_(Expense.category == "Transfer", Expense.sub_category == "Card Payment"),
            and_(Expense.category == "Card Spend", Expense.sub_category == "No Statement"))).all()
    for r in rows:
        name = f"{r.raw_merchant or ''} {r.merchant or ''}"
        card = next(((b, o) for rx, b, o in CARD_PAYMENTS if rx.search(name)), None)
        if not card:
            continue
        d = r.txn_date
        prev = (d.year - 1, 12) if d.month == 1 else (d.year, d.month - 1)
        # A payment seen arriving on a card statement is covered, whichever card it was. One that
        # never arrives, in a month the card's statements are in the data, paid a card that isn't
        # (a second Amex card in 2025) — its purchases are missing just the same.
        in_data = (d.year, d.month) in covered[card] or prev in covered[card]
        has_statement = r.id in matched or (in_data and not STRICT_MATCH.get(card[0]))
        target = ("Transfer", "Card Payment") if has_statement else ("Card Spend", "No Statement")
        if (r.category, r.sub_category) != target:
            changed.append(("Expense", r, r.category, r.sub_category, f"{card[0]} card ({card[1]})"))
            r.category, r.sub_category = target
    return changed


# Bank-name keyword mappings ("icici", "hdfc", "sbi" → Bills / Bank) are meant for fees. On a
# credit, the bank name is usually just the payer's bank ("…ICICI BANK LIMITED", "@okicici"),
# so unless it reads like a fee reversal the credit is money from someone: an (unlabelled) transfer.
FEE_WORDS = re.compile(r"fee|charge|gst|revers|refund|interest|cashback|\bdiv", re.I)


def bank_keyword_credit_rule(db) -> list:
    changed = []
    for r in db.query(Credit).filter(Credit.category == "Bills", Credit.sub_category == "Bank",
                                     Credit.loan_id.is_(None)).all():
        if FEE_WORDS.search(f"{r.raw_merchant or ''} {r.merchant or ''}"):
            continue
        changed.append(("Credit", r, r.category, r.sub_category))
        r.category, r.sub_category = "Transfer", "Other"
    return changed


def interest_rule(db) -> list:
    changed = []
    for model in (Expense, Credit):
        name = func.coalesce(model.raw_merchant, model.merchant)
        rows = db.query(model).filter(or_(name.ilike("%interest%"), name.ilike("%finance charge%"))).all()
        for r in rows:
            target = ("Bills", "Finance Charges") if r.payment_method == "CREDIT CARD" else ("Income", "Interest")
            if (r.category, r.sub_category) != target:
                changed.append((model.__name__, r, r.category, r.sub_category))
                r.category, r.sub_category = target
    return changed


def rapido_rule(db, ride_max: float, ride_from: date) -> tuple[list, list]:
    # Payee frequency across both tables, by the name on the statement
    # (matched rows are renamed, e.g. to 'Rapido', so `merchant` can't be used)
    counts = {}
    for model in (Expense, Credit):
        name = func.coalesce(model.raw_merchant, model.merchant)
        for merchant, n in db.query(name, func.count()).group_by(name):
            counts[merchant] = counts.get(merchant, 0) + n

    rows = db.query(Expense).filter(
        _UNCATEGORISED,
        Expense.payment_method.is_distinct_from("CREDIT CARD"),
        Expense.bank_name.in_(RIDE_BANKS),
        Expense.txn_date >= ride_from,
        # person-to-person UPI: HDFC "UPI-<NAME>-…", Axis "UPI/P2A/…" (P2M = merchant)
        or_(Expense.raw_text.ilike("%UPI-%"), Expense.raw_text.ilike("%UPI/P2A/%")),
        Expense.amount <= ride_max,
    ).all()

    changed, skipped_business = [], []
    for r in rows:
        raw = r.raw_merchant or r.merchant or ""
        if counts.get(raw, 0) != 1:
            continue
        if _BUSINESS_RE.search(raw) or re.search(r"\d|@", raw):
            skipped_business.append(r)
            continue
        changed.append(("Expense", r, r.category, r.sub_category, raw))
        r.merchant, r.category, r.sub_category = "Rapido", "Transport", "Ride Hailing"
    return changed, skipped_business


def run_rules(db, ride_max: float = 500.0, ride_from: date = RIDE_FROM) -> dict:
    """Apply every rule in this file to the open session (caller commits). Returns the changes."""
    imps = imps_rule(db)
    interest = interest_rule(db)
    axis_cat = axis_card_category_rule(db)
    gateway = card_gateway_rule(db)
    repay, matched = card_repayment_match_rule(db)
    no_stmt = card_without_statement_rule(db, matched)
    bank_credit = bank_keyword_credit_rule(db)
    rides, business = rapido_rule(db, ride_max, ride_from)
    db.flush()
    custom = user_rules.apply_all(db)    # rules defined in the dashboard, after the built-in ones
    apply_overrides(db)                  # changes made by hand in the dashboard always win
    return {"imps": imps, "interest": interest, "axis_cat": axis_cat, "no_stmt": no_stmt,
            "repay": repay, "gateway": gateway, "bank_credit": bank_credit, "rides": rides, "business": business, "custom": custom}


def print_report(res: dict):
    imps, interest, axis_cat, no_stmt = res["imps"], res["interest"], res["axis_cat"], res["no_stmt"]
    rides, business = res["rides"], res["business"]

    print(f"IMPS → Transfer / Bank Transfer: {len(imps)} rows")
    for table, r, cat, sub in imps:
        print(f"  {table:7} {r.txn_date:%Y-%m-%d} ₹{r.amount:>10}  {r.merchant[:40]:40} (was {cat} / {sub or '—'})")

    print(f"\nBank debit = a card payment received (same amount, ≤{REPAY_DAYS} days) → Transfer / Card Payment: {len(res['repay'])} rows")
    for _, r, cat, sub in res["repay"]:
        print(f"  {r.txn_date:%Y-%m-%d} {r.owner or '':6} ₹{r.amount:>10}  {(r.raw_merchant or r.merchant or '')[:36]:36} (was {cat} / {sub or '—'})")

    print(f"\nCard line with a bank / gateway prefix → re-matched on the merchant: {len(res['gateway'])} rows")
    for _, r, cat, sub in res["gateway"][:20]:
        print(f"  {r.txn_date:%Y-%m-%d} ₹{r.amount:>10}  {(r.raw_merchant or r.merchant or '')[:36]:36} {cat}/{sub or '—'} → {r.category}/{r.sub_category or '—'}")

    print(f"\nCard bill paid with no card statement for that month: {len(no_stmt)} rows changed")
    by_card = defaultdict(lambda: [0, 0.0])
    for _, r, cat, sub, card in no_stmt:
        if r.category == "Card Spend":
            by_card[card][0] += 1
            by_card[card][1] += float(r.amount)
    for card, (n, amt) in sorted(by_card.items()):
        print(f"  {card:22} {n:4} payments  ₹{amt:,.0f} now counted as spending")

    print(f"\nBank-name keyword on a credit → Transfer / Other: {len(res['bank_credit'])} rows")
    for table, r, cat, sub in res["bank_credit"]:
        print(f"  {r.txn_date:%Y-%m-%d} ₹{r.amount:>10}  {(r.raw_merchant or r.merchant)[:48]}")

    print(f"\nAxis card category label: {len(axis_cat)} rows")
    for table, r, cat, sub in axis_cat[:15]:
        print(f"  {table:7} {r.txn_date:%Y-%m-%d} ₹{r.amount:>10}  {r.merchant[:34]:34} → {r.category} / {r.sub_category}")

    print(f"\nInterest by account: {len(interest)} rows")
    for table, r, cat, sub in interest:
        print(f"  {table:7} {r.txn_date:%Y-%m-%d} ₹{r.amount:>10}  {r.merchant[:40]:40} → {r.category} / {r.sub_category} (was {cat} / {sub or '—'})")

    total = sum(float(r.amount) for _, r, *_ in rides)
    print(f"\nSmall UPI payment → Rapido: {len(rides)} rows, ₹{total:,.2f}")
    for _, r, cat, sub, name in sorted(rides, key=lambda c: -float(c[1].amount))[:15]:
        print(f"  {r.txn_date:%Y-%m-%d} ₹{r.amount:>8}  {name[:40]:40} (was {cat} / {sub or '—'})")
    if len(rides) > 15:
        print(f"  … {len(rides) - 15} more")

    if res.get("custom"):
        print("\nTransaction rules (dashboard):")
        for name, n in res["custom"].items():
            print(f"  {name}: {n} rows")
    print(f"\nSkipped as business names (left as they are): {len(business)}")
    for r in business[:15]:
        print(f"  {r.txn_date:%Y-%m-%d} ₹{r.amount:>8}  {r.merchant[:40]}")
    if len(business) > 15:
        print(f"  … {len(business) - 15} more")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Apply rule-based categorisation.")
    ap.add_argument("--dry-run", action="store_true", help="show changes without saving")
    ap.add_argument("--ride-max", type=float, default=500.0, help="max amount for a Rapido ride (default 500)")
    ap.add_argument("--ride-from", type=date.fromisoformat, default=RIDE_FROM,
                    help=f"only payments on/after this date (default {RIDE_FROM}; Rapido use is recent)")
    args = ap.parse_args()

    with get_db() as db:
        res = run_rules(db, args.ride_max, args.ride_from)
        print_report(res)

        if args.dry_run:
            db.rollback()
            print("\nDry run — nothing saved.")
        else:
            db.commit()
            print("\nSaved.")
