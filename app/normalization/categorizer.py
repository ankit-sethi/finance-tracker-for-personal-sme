import functools
import re

from normalization.taxonomy import canonical

CATEGORY_MAP = {
    "Amazon": ("Shopping", "Online Shopping"),
    "Flipkart": ("Shopping", "Online Shopping"),
    "Meesho": ("Shopping", "Online Shopping"),
    "Myntra": ("Shopping", "Fashion"),
    "Ajio": ("Shopping", "Fashion"),
    "Nykaa": ("Shopping", "Beauty"),
    "Swiggy": ("Food", "Food Delivery"),
    "Zomato": ("Food", "Food Delivery"),
    "Blinkit": ("Food", "Grocery Delivery"),
    "BigBasket": ("Food", "Grocery Delivery"),
    "Dunzo": ("Food", "Grocery Delivery"),
    "Uber Eats": ("Food", "Food Delivery"),
    "Uber": ("Transport", "Ride Hailing"),
    "Ola": ("Transport", "Ride Hailing"),
    "Rapido": ("Transport", "Ride Hailing"),
    "RedBus": ("Transport", "Bus"),
    "IRCTC": ("Transport", "Train"),
    "IndiGo": ("Transport", "Flight"),
    "Air India": ("Transport", "Flight"),
    "Netflix": ("Entertainment", "Streaming"),
    "Hotstar": ("Entertainment", "Streaming"),
    "Spotify": ("Entertainment", "Streaming"),
    "Apple Music": ("Entertainment", "Streaming"),
    "YouTube": ("Entertainment", "Streaming"),
    "BookMyShow": ("Entertainment", "Events"),
    "HDFC": ("Bills", "Bank"),
    "SBI": ("Bills", "Bank"),
    "Axis": ("Bills", "Bank"),
    "ICICI": ("Bills", "Bank"),
    "Kotak": ("Bills", "Bank"),
    "Airtel": ("Bills", "Telecom"),
    "Jio": ("Bills", "Telecom"),
    "Vi": ("Bills", "Telecom"),
    "BESCOM": ("Bills", "Electricity"),
    "Tata Power": ("Bills", "Electricity"),
    "PhonePe": ("Finance", "UPI"),
    "GPay": ("Finance", "UPI"),
    "Paytm": ("Finance", "Wallet"),
    "Apollo": ("Health", "Pharmacy"),
    "Practo": ("Health", "Consultation"),
    "1mg": ("Health", "Pharmacy"),
    "MakeMyTrip": ("Travel", "Booking"),
    "Goibibo": ("Travel", "Booking"),
}

# Precompute lowercased keys so normalize() doesn't do it on every call
_CATEGORY_MAP_LOWER = {k.lower(): v for k, v in CATEGORY_MAP.items()}


@functools.lru_cache(maxsize=None)
def _key_regex(key: str) -> re.Pattern:
    # Short keys matched as plain substrings hit unrelated names ("vi" in DEVI /
    # SERVICES, "ola" in KOLA). 1-2 chars: whole word only ("VI MOBILE");
    # 3-4 chars: must start a word, so "OLACABS" / "SBICARD" / "JIOMART" still match.
    k = re.escape(key)
    if len(key) <= 2:
        return re.compile(rf"(?<![a-z0-9]){k}(?![a-z0-9])")
    if len(key) <= 4:
        return re.compile(rf"(?<![a-z0-9]){k}")
    return re.compile(k)


_FALLBACK = [(_key_regex(k), v) for k, v in _CATEGORY_MAP_LOWER.items()]


def fallback_category(merchant: str | None) -> tuple[str, str] | None:
    """Built-in keyword category for merchants no DB mapping matches."""
    merchant_lower = (merchant or "").lower()
    for rx, value in _FALLBACK:
        if rx.search(merchant_lower):
            return value
    return None


@functools.lru_cache(maxsize=65536)
def _alnum(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s)


def _spaceless(pattern: str) -> bool:
    # Only patterns written without spaces (as one HDFC layout prints names) get the
    # normalised match: "googleindiadigital" → "Google India Digital". The reverse —
    # "hdfc bank" catching "@HDFCBANK" inside a UPI id — is what we must not do.
    p = pattern.lstrip("=")
    return " " not in p and len(_alnum(p)) >= 6


# clean_name value meaning "categorise but keep the merchant's own name" (keyword mappings)
KEEP_NAME = "*"


def find_mapping(merchant: str | None, mappings: list):
    """First mapping (caller sorts by priority DESC) whose raw_pattern matches the merchant.
    Patterns match as a case-insensitive substring; a leading '=' means exact match
    (for short or common names, e.g. '=vikas' must not also catch 'VIKAS SINGH').
    Spaceless patterns of 6+ letters/digits also match ignoring spaces and punctuation."""
    merchant_lower = (merchant or "").lower()
    # Banks print the same payee with and without spaces ("GOOGLEINDIADIGITAL" vs
    # "Google India Digital"), so spaceless patterns also match on letters+digits only
    merchant_norm = _alnum(merchant_lower)
    for m in mappings:
        pattern = m.raw_pattern.lower()
        if pattern.startswith("="):
            if merchant_lower == pattern[1:] or (_spaceless(pattern) and merchant_norm == _alnum(pattern)):
                return m
        elif _spaceless(pattern) and _alnum(pattern) in merchant_norm:
            return m
        elif len(pattern) <= 4 and m.clean_name != KEEP_NAME:
            # Short brand patterns must start a word ('ola' matches OLACABS, not
            # SOLANKI / CHOCOLATIER); keyword patterns ('*') stay plain substrings
            # because names run together (CHILLCRAFTCAFE, SHREETEA)
            if _key_regex(pattern).search(merchant_lower):
                return m
        elif pattern in merchant_lower:
            return m
    return None


class Categorizer:

    def normalize(self, txn: dict, db_mappings: list | None = None) -> dict:
        # Keep the parsed name: mappings may rename `merchant`, so they always
        # match against `raw_merchant` (see apply_mappings_to_db)
        txn.setdefault("raw_merchant", txn.get("merchant"))
        merchant_lower = (txn.get("raw_merchant") or "").lower()
        category, sub_category, clean_name = "Other", "", None
        matched = False

        # 1. DB mappings first (sorted by priority DESC by caller)
        m = find_mapping(merchant_lower, db_mappings) if db_mappings else None
        if m:
            category     = m.category
            sub_category = m.sub_category
            clean_name   = None if m.clean_name == KEEP_NAME else m.clean_name
            matched      = True

        # 2. Fall back to hardcoded map
        if not matched and (fb := fallback_category(merchant_lower)):
            category, sub_category = fb

        txn["category"], txn["sub_category"] = canonical(category, sub_category)
        if clean_name:
            txn["merchant"] = clean_name
        return txn
