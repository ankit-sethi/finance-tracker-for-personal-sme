"""
Canonical category taxonomy — one list for mappings, rules and the dashboard.

Structure follows Plaid's Personal Finance Categories (primary → detailed), with
names kept to the ones already used in this project. Free-form entries typed into
the review CSVs are normalised with `canonical()` at import time, so e.g.
"Rent / Deposit" and "Travel / Fuel" land on "Housing / Deposit" and
"Transport / Fuel".

Transfer and Investment are money moved, not spent: the dashboard leaves them out
of spend / income totals by default.
"""

CATEGORIES: dict[str, list[str]] = {
    "Income":        ["Salary", "Interest", "Dividend", "Insurance Payout", "PF Withdrawal", "Refund & Cashback", "Other"],
    "Transfer":      ["Self Transfer", "Card Payment", "Bank Transfer", "EMI Conversion", "EMI Principal",
                      "Trading Stocks", "Loan", "Home Loan", "Loan Principal", "Loan Disbursal", "Security Deposit", "UPI", "Cash Withdrawal", "Other"],
    "Investment":    ["Home Purchase", "SIP", "Stocks", "Deposit", "Other"],
    "Loan":          ["Interest", "EMI", "Charges", "Other"],
    "Housing":       ["Rent", "Brokerage", "Maintenance"],
    "Card Spend":    ["No Statement"],     # card bill paid for a month with no card statement in the data
    "Household":     ["House Help", "Repairs", "Moving", "Other"],
    "Bills":         ["Telecom", "Electricity", "Internet", "Gas", "Water", "Bank", "Finance Charges", "Fines", "Other"],
    "Insurance":     ["General", "Car", "Health", "Life"],
    "Food":          ["Dining", "Food Delivery", "Sweets & Bakery", "Alcohol"],
    "Shopping":      ["Groceries", "Online Shopping", "Fashion", "Beauty", "Baby & Kids", "Electronics",
                      "Home & Furniture", "Jewellery", "Gifts", "Books & Stationery", "Car", "Hobby", "General"],
    "Personal Care": ["Grooming", "Fitness"],
    "Health":        ["Medicine", "Doctor", "Hospital", "Tests"],
    "Transport":     ["Fuel", "Ride Hailing", "Train", "Bus", "Metro", "Toll", "Parking", "Vehicle"],
    "Travel":        ["Flights", "Hotels", "Booking", "Other"],
    "Entertainment": ["Streaming", "Events", "Movies"],
    "Subscription":  ["Apps & Services", "Learning", "AI"],
    "Education":     ["School", "Courses", "Career & Jobs"],
    "Wedding":       ["Photography", "Venue & Catering", "Attire", "Other"],
    "Donation":      ["Donation"],
    "Government":    ["Tax", "Fees"],
    "Finance":       ["Wallet", "UPI", "Other"],
    "Other":         [""],
}

# Categories that are money moved rather than spent / earned
NON_SPEND = ("Transfer", "Investment")

# (category, sub_category) as typed / previously used  →  canonical pair.
# A sub of None matches any sub-category of that category.
_REMAP: dict[tuple[str, str | None], tuple[str, str]] = {
    ("Rent", None):                    ("Housing", "Rent"),
    ("Rent", "Deposit"):               ("Transfer", "Security Deposit"),
    ("Housing", "Deposit"):            ("Transfer", "Security Deposit"),   # refundable: money parked, not spent
    ("Rent", "Brokerage"):             ("Housing", "Brokerage"),
    ("Travel", "Fuel"):                ("Transport", "Fuel"),
    ("Travel", ""):                    ("Travel", "Other"),
    ("Transport", "Flight"):           ("Travel", "Flights"),
    ("Food", "Restaurant"):            ("Food", "Dining"),
    ("Food", "Groceries"):             ("Shopping", "Groceries"),
    ("Food", "Grocery Delivery"):      ("Shopping", "Groceries"),
    ("Bills", "Loan EMI"):             ("Loan", "EMI"),
    ("Bills", "Loan Charges"):         ("Loan", "Charges"),
    ("Loan", "Loan"):                  ("Loan", "EMI"),
    ("Loan", ""):                      ("Loan", "Other"),
    ("Bills", "Insurance"):            ("Insurance", "General"),
    ("Insurance", "Car Insurance"):    ("Insurance", "Car"),
    ("Insurance", ""):                 ("Insurance", "General"),
    ("Bills", "CreditCard"):           ("Transfer", "Card Payment"),
    ("EMI", None):                     ("Transfer", "EMI Conversion"),
    ("Bills", "Subscription"):         ("Subscription", "Apps & Services"),
    ("Subscription", "Subscription"):  ("Subscription", "Apps & Services"),
    ("Subscription", ""):              ("Subscription", "Apps & Services"),
    ("Bills", "Traffic Ticket"):       ("Bills", "Fines"),
    ("Health", "Pharmacy"):            ("Health", "Medicine"),
    ("Health", "Consultation"):        ("Health", "Doctor"),
    ("Health", "Checkup Tests"):       ("Health", "Tests"),
    ("Shopping", "Grooming"):          ("Personal Care", "Grooming"),
    ("Shopping", "Food"):              ("Food", "Dining"),
    ("Shopping", "Other"):             ("Shopping", "General"),
    ("Shopping", "Others"):            ("Shopping", "General"),
    ("Shopping", ""):                  ("Shopping", "General"),
    ("Shopping", "Furniture"):         ("Shopping", "Home & Furniture"),
    ("Shopping", "Crockery"):          ("Shopping", "Home & Furniture"),
    ("Shopping", "Digital"):           ("Shopping", "Electronics"),
    ("Shopping", "Baby Products"):     ("Shopping", "Baby & Kids"),
    ("Shopping", "Kids"):              ("Shopping", "Baby & Kids"),
    ("Shopping", "Books"):             ("Shopping", "Books & Stationery"),
    ("Shopping", "Stationery"):        ("Shopping", "Books & Stationery"),
    ("Shopping", "Gift"):              ("Shopping", "Gifts"),
    ("Transfer", ""):                  ("Transfer", "Other"),
    ("Transfer", "Transfer Self"):     ("Transfer", "Self Transfer"),
    ("Finance", "Logistics"):          ("Shopping", "General"),
    ("Donation", ""):                  ("Donation", "Donation"),
    ("Investment", ""):                ("Investment", "Other"),
}


def canonical(category: str | None, sub_category: str | None) -> tuple[str, str]:
    """Map a (category, sub_category) pair onto the canonical taxonomy."""
    cat, sub = (category or "").strip(), (sub_category or "").strip()
    if not cat:
        return "Other", ""
    return _REMAP.get((cat, sub)) or _REMAP.get((cat, None)) or (cat, sub)


def is_canonical(category: str, sub_category: str) -> bool:
    return category in CATEGORIES and (sub_category or "") in CATEGORIES[category] + ([""] if category == "Other" else [])


# ── Money in / money out ────────────────────────────────────────────────────
# Every transaction lands in exactly one flow bucket (first match wins, per side). Spend and
# Income are the dashboard KPIs; the rest is money moved: borrowing and repaying principal,
# investing, deposits, and transfers. Transfers between accounts — your own, your partner's, and
# card bill payments — appear on both sides whenever both accounts are in the data, so they
# are reported net: what's left is money from (or to) accounts that aren't in the data.
# (key, side, label, SQL condition on category / sub_category)
_OWN = "('Self Transfer', 'Card Payment', 'EMI Conversion', 'EMI Principal', 'Bank Transfer')"
FLOWS = [
    ("income",          "credit", "Income",                       "category = 'Income'"),
    ("borrowed",        "credit", "Borrowed (loan disbursals)",   "sub_category = 'Loan Disbursal'"),
    ("deposit_back",    "credit", "Deposits received back",       "sub_category = 'Security Deposit'"),
    ("redeemed",        "credit", "Investments redeemed",         "category = 'Investment' OR sub_category = 'Trading Stocks'"),
    ("own_accounts",    "credit", "Own & household accounts",     f"category = 'Transfer' AND sub_category IN {_OWN}"),
    ("family_others",   "credit", "Family & others",              "category = 'Transfer'"),
    ("refunds_other",   "credit", "Refunds & other credits",      "TRUE"),
    ("principal",       "debit",  "Loan principal repaid",        "sub_category IN ('Loan Principal', 'Home Loan')"),
    ("deposit_paid",    "debit",  "Deposits paid",                "sub_category = 'Security Deposit'"),
    ("invested",        "debit",  "Investments (incl. property)", "category = 'Investment' OR sub_category = 'Trading Stocks'"),
    ("cash",            "debit",  "Cash withdrawn",               "sub_category = 'Cash Withdrawal'"),
    ("own_accounts",    "debit",  "Own & household accounts",     f"category = 'Transfer' AND sub_category IN {_OWN}"),
    ("family_others",   "debit",  "Family & others",              "category = 'Transfer'"),
    ("spend",           "debit",  "Spending (incl. loan interest)", "TRUE"),
]
NETTED_FLOWS = ("own_accounts", "family_others")     # shown as one net line each


def flow_case_sql(side_col: str = "txn_type") -> str:
    """SQL CASE giving each row's flow key; `side_col` holds 'debit' / 'credit'."""
    whens = "\n".join(f"    WHEN {side_col} = '{side}' AND ({cond}) THEN '{key}'" for key, side, _, cond in FLOWS)
    return f"CASE\n{whens}\nEND"


def flow_label(key: str, side: str) -> str:
    return next(label for k, s, label, _ in FLOWS if k == key and s == side)
