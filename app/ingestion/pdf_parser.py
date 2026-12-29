import io
import re
import hashlib
import logging
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import pikepdf
import pdfplumber

from config import OWNER_NAMES
from parsing.parse_utils import MAX_AMOUNT, parse_amount, parse_date, clean_merchant_name

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# OneCard (Federal Bank) credit card statement
# Format (raw text): "DD Mon <Merchant> <Category> [TOKEN_XXX] <cashback> <amount>"
# Repayment rows:    "DD Mon <Description> Repayments <amount>"
# ---------------------------------------------------------------------------

_ONECARD_HEADER_RE = re.compile(
    r'(?:Federal Bank )?One Credit Card Statement\s*\('     # older statements omit "Federal Bank"
    r'[\d\w\s]+-\s*\d{1,2}\s+(\w+)\s+(\d{4})\)',
    re.IGNORECASE,
)

# Two trailing decimals: cashback (negative on a refund), then the transaction amount
_ONECARD_TXN_RE = re.compile(
    r'^(\d{2}\s+[A-Za-z]{3})\s+'
    r'(.+?)\s+'
    r'(-?[\d,]+\.\d{2})\s+'
    r'([\d,]+\.\d{2})\s*$',
)

# EMI instalment: "28 Mar EMI Principal = 3,351.80 EMI 3,457.98" or "28 Feb EMI 3,584.58"
# (newer statements: "01 Oct Instalment Processing Fee = 99.00 EMI 3,215.40", principal on the line above)
_ONECARD_EMI_RE = re.compile(
    r'^(\d{2}\s+[A-Za-z]{3})\s+(?:EMI Principal = ([\d,]+\.\d{2})\s+|[A-Za-z ]+ = [\d,]+\.\d{2}\s+)?'
    r'EMI\s+([\d,]+\.\d{2})\s*$',
)

# Late fees, interest: "05 Jul Fees & Charges 1,475.00"
_ONECARD_FEE_RE = re.compile(r'^(\d{2}\s+[A-Za-z]{3})\s+Fees & Charges\s+([\d,]+\.\d{2})\s*$', re.IGNORECASE)

# Repayment row — single trailing decimal, "Repayment" keyword present
_ONECARD_REPAYMENT_RE = re.compile(
    r'^(\d{2}\s+[A-Za-z]{3})\s+'
    r'(.+?Repayment\S*)\s+'
    r'([\d,]+\.\d{2})\s*$',
    re.IGNORECASE,
)

# Strip OneCard category labels appended after the merchant name
_ONECARD_CATEGORY_RE = re.compile(
    r'\s+(?:Groceries|Entertainment|Food\s*&?\s*Dining|Travel|Shopping|'
    r'Utilities|Fuel|Apparel|Electronics|Health|Education|Other|Repayments?)'
    r'(?:\s+TOKEN_\w+)?$',
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# HDFC savings account statement (text-based; tables collapse into one cell)
# First line: "DD/MM/YY <Narration> <Ref> DD/MM/YY <Amount> <ClosingBalance>"
# Narration wraps onto following lines. Debit/credit is not labelled — it is
# inferred from the change in closing balance vs the previous row.
# ---------------------------------------------------------------------------

_HDFC_ACCT_HEADER_RE = re.compile(r'Withdrawal\s*Amt\.?\s+Deposit\s*Amt\.?\s+Closing\s*Balance', re.IGNORECASE)
_HDFC_ACCT_TXN_RE = re.compile(
    r'^(\d{2}/\d{2}/\d{2})\s+'          # txn date
    r'(.*?)\s+'                          # narration (+ ref no)
    r'\d{2}/\d{2}/\d{2}\s+'              # value date
    r'([\d,]+\.\d{2})\s+'                # amount
    r'(-?[\d,]+\.\d{2})$'                # closing balance
)
# Statement summary: "Opening DrCount CrCount Debits Credits Closing"
_HDFC_ACCT_SUMMARY_RE = re.compile(
    r'^(-?[\d,]+\.\d{2})\s+\d+\s+\d+\s+[\d,]+\.\d{2}\s+[\d,]+\.\d{2}\s+-?[\d,]+\.\d{2}$',
    re.MULTILINE,
)
# Narration prefixes where the payee is the Nth "-" segment
_HDFC_ACCT_PAYEE_SEGMENT = {"UPI": 1, "NEFTDR": 2, "NEFTCR": 2, "RTGSDR": 2, "RTGSCR": 2, "IMPS": 2}

# ---------------------------------------------------------------------------
# HDFC credit card Year End Statement (text-based, may cover several cards)
# Format: "DD-Mon-YYYY <DESCRIPTION> C <Amount> DR|CR <CardNumber>"
# ---------------------------------------------------------------------------

_HDFC_CC_YEAR_TXN_RE = re.compile(
    r'^(\d{2}-[A-Za-z]{3}-\d{4})\s+(.+?)\s+C\s+([\d,]+\.\d{2})\s+(DR|CR)\b'
)

# ---------------------------------------------------------------------------
# HDFC credit card monthly statement, layout used until mid-2025 (Regalia,
# MoneyBack…): "DD/MM/YYYY [HH:MM:SS] <DESCRIPTION> <Amount>[Cr]"
# Account Summary line: "<Opening> <Payment/Credits> <Purchase/Debits> <Finance> <Total>"
# ---------------------------------------------------------------------------

_HDFC_CC_LEGACY_TXN_RE = re.compile(
    r'^(?:null\s+)?(\d{2}/\d{2}/\d{4})(?:\s+\d{2}:\d{2}:\d{2})?\s+(.+?)\s+([\d,]+\.\d{2})\s*(Cr)?\s*$'
)
_HDFC_CC_LEGACY_SUMMARY_RE = re.compile(
    r'Balance\s+Credits\s+Debits\s+Charges\s*\n\s*(-?[\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})'
)

# ---------------------------------------------------------------------------
# HDFC credit card monthly statement, current layout (from mid-2025):
#   "DD/MM/YYYY| HH:MM <DESCRIPTION> [± reward pts] [+] C <Amount> l"
# A '+' right before 'C' marks a credit. Long descriptions are printed on the
# line above the date (and the end of a "(Ref# …)" on the line below).
# ---------------------------------------------------------------------------

_HDFC_CC_CURRENT_TXN_RE = re.compile(
    r'^(\d{2}/\d{2}/\d{4})\|\s*\d{2}:\d{2}\s*(.*?)\s*(?:[+-]\s*\d+\s+)?(\+\s*)?C\s*([\d,]+\.\d{2})(?:\s+l)?\s*$'
)
_DATE_START_RE = re.compile(r'^\d{2}/\d{2}/\d{4}')

# ---------------------------------------------------------------------------
# SBI consolidated e-statement ("TRANSACTION DETAILS" per account)
# Row: "DD-MM-YY <Description> <Ref> <Credit> <Debit> <Balance>"  ('-' or '0' = empty)
# Only SAVING / CURRENT account sections are read — loan (DL/TL) sections mirror
# the EMI debits already present on the savings account.
# ---------------------------------------------------------------------------

_SBI_TXN_RE = re.compile(r'^(\d{2}-\d{2}-\d{2})\s+(.+?)\s+(-|0|[\d.]+)\s+(-|0|[\d.]+)\s+(-?[\d.]+)$')
_SBI_OPENING_RE = re.compile(r'(?:Opening|O\w*p\w*ening)\s*\w*B\w*a\w*l\w*ance on \d{2}-\d{2}-\d{2}:\s*(-?[\d.]+)')
_SBI_CLOSING_RE = re.compile(r'Closing Balance on \d{2}-\d{2}-\d{2}:\s*(-?[\d.]+)')
_SBI_SECTION_RE = re.compile(r'^(SAVING ACCOUNT|CURRENT ACCOUNT|DL/TL ACCOUNT|[A-Z/ ]+ACCOUNT)$')
# Page header/footer lines that must not be glued onto a wrapped description
_SBI_NOISE_RE = re.compile(r'^(Welcome |Customer |As on |Balance|Summary |Transaction|Accounts|Visithttps|Date Transaction|\*All dates|Contents of this)')

# ---------------------------------------------------------------------------
# Axis Bank savings statement: "DD-MM-YYYY <Details> <Amount> <Balance>" between
# "Opening Balance X" and "Closing Balance Y". Only one amount column survives text
# extraction, so debit/credit comes from the balance movement.
# ---------------------------------------------------------------------------

_AXIS_ACCT_TXN_RE = re.compile(r'^(\d{2}-\d{2}-\d{4})\s+(.+?)\s+([\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})$')

# ---------------------------------------------------------------------------
# Citibank credit card statement: "DD/MM <Reference no> <Details> <Amount>[CR]".
# No year on rows — taken from "Statement Period: 23 June 2023 to 23 July 2023".
# ---------------------------------------------------------------------------

_CITI_CC_TXN_RE = re.compile(r'^(\d{2})/(\d{2})\s+(?:\d{6,}\s+)?(.+?)\s+([\d,]+\.\d{2})(CR)?$')
_CITI_CC_PERIOD_RE = re.compile(r'Statement Period:\s*\d{1,2} \w+ (\d{4}) to \d{1,2} (\w+) (\d{4})')

# ---------------------------------------------------------------------------
# Axis Bank credit card statement
# Format: "DD/MM/YYYY <MERCHANT>,<CITY> <CATEGORY> <Amount> Dr|Cr"
# Summary: "<Prev> Dr <Payments> <Credits> <Purchase> <Cash Adv> <Other Debits> <Total> Dr"
# ---------------------------------------------------------------------------

_AXIS_CC_TXN_RE = re.compile(r'^(\d{2}/\d{2}/\d{4})\s+(.+?)\s+([\d,]+\.\d{2})\s+(Dr|Cr)\s*$')
_AXIS_CC_SUMMARY_RE = re.compile(
    r'([\d,]+\.\d{2})\s+(?:Dr|Cr)\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+'
    r'([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+(?:Dr|Cr)'
)

_MONTH_ABBR = {
    'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4,
    'may': 5, 'jun': 6, 'jul': 7, 'aug': 8,
    'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12,
}

# PII patterns to redact from raw_text before storage
_PII_PATTERNS = [
    (re.compile(r'\b[A-Z0-9]{4,6}[\*Xx]+\d{4}\b'), "[REDACTED_CARD]"),
    (re.compile(r'\b\d{12,19}\b'), "[REDACTED_ACCT]"),
    (re.compile(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}'), "[REDACTED_EMAIL]"),
    (re.compile(r'\b\d{6}\b'), "[REDACTED_PIN]"),
    (re.compile(r'Ref#\s*\d+'), "Ref#[REDACTED]"),
]

# Standard multi-column bank account statement formats
BANK_SIGNATURES = {
    "axis": {"withdrawal amt", "deposit amt"},
    "hdfc": {"debit amt", "credit amt", "narration"},
    "sbi":  {"txn date", "debit", "credit", "ref no"},
}

COLUMN_MAP = {
    "axis": {"date": 0, "description": 1, "debit": 4, "credit": 5},
    "hdfc": {"date": 0, "description": 1, "debit": 3, "credit": 4},
    "sbi":  {"date": 0, "description": 2, "debit": 4, "credit": 5},
}

# HDFC credit card: each row is a single merged cell
# Format: "DD/MM/YYYY| HH:MM <DESCRIPTION> [+] C <AMOUNT> l"
# "+" prefix = credit (payment received), no "+" = debit (purchase)
_HDFC_CC_KEYWORDS = {"date & time", "transaction", "description", "amount"}
_HDFC_CC_ROW = re.compile(
    r'(\d{2}/\d{2}/\d{4})\|\s*\d{2}:\d{2}\s+'   # date + time
    r'(.+?)\s+'                                    # description
    r'(\+)?\s*[A-Z]\s+'                           # optional credit indicator
    r'([0-9,]+(?:\.[0-9]{2})?)\s',                # amount
    re.DOTALL
)


# ---------------------------------------------------------------------------
# Amex credit card statement (text-based, no tables)
# Format: "February 13   AMAZON   Mumbai   640.00"
# ---------------------------------------------------------------------------

_AMEX_TXN_RE = re.compile(
    r'^(January|February|March|April|May|June|July|August|'
    r'September|October|November|December)\s*(\d{1,2})\s+'
    r'(.+)\s+'
    r'([0-9,]+\.[0-9]{2})\s*$',
    re.IGNORECASE,
)

_AMEX_MONTH_MAP = {
    'january': 1, 'february': 2, 'march': 3, 'april': 4,
    'may': 5,     'june': 6,     'july': 7,  'august': 8,
    'september': 9, 'october': 10, 'november': 11, 'december': 12,
}



def _redact_pii(text: str) -> str:
    for pattern, replacement in _PII_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _row_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _num(s: str) -> float:
    """Signed amount incl. zero (parse_amount returns None for 0)."""
    return float(s.replace(",", ""))


def _bank_payee(desc: str) -> str:
    """Payee from slash-style bank narrations (SBI, Axis, Citi):
      UPI/P2A/<ref>/<NAME>/…   UPI/DR/<ref>/<NAME>/…   IMPS/P2A/<ref>/<NAME>/…
      IMPS/<ref>/<bank>-<acct>-<NAME>/…   NEFT TRANSFER FROM <NAME>(<BANK>)
      ECS PAYMENT TO <ref> (<NAME>)"""
    d = " ".join(desc.split())
    d = re.sub(r"^INB\s+", "", d)
    # Citibank: "IMPS OUTWARD ORG UPI To <vpa>,REF NO …" / "IMPS INWARD ORG UPI From <vpa>"
    if (m := re.match(r"(?i)IMPS (?:OUT|IN)WARD ORG UPI (?:To|From)\s+([^,\s]+)", d)):
        return m.group(1)[:60]
    # Citibank NEFT/RTGS inward: "… UTR <ref> [TRF] FROM <NAME> [/…]"
    if (m := re.match(r"(?i)(?:NEFT|RTGS) INWARD .*?\bFROM\s+([^/]+?)\s*(?:/|$)", d)):
        return m.group(1).strip()[:60]
    # Citibank RTGS outward: "RTGS TO UTR#<ref> -<NAME>"
    if (m := re.match(r"(?i)RTGS TO UTR#\S*?\s*-\s*(.+)$", d)):
        return m.group(1).strip()[:60]
    # Axis: "IMPS [TRANSFER] FROM/TO ID: <NAME> (…"
    if (m := re.match(r"(?i)(?:IMPS|NEFT|RTGS)(?: TRANSFER)? (?:FROM|TO) ID:\s*([^(]+)", d)):
        return m.group(1).strip()[:60]
    parts = d.split("/")
    if parts[0].strip().upper() in ("UPI", "IMPS", "NEFT", "RTGS") and len(parts) > 2:
        if parts[1].strip().upper() in ("P2A", "P2M", "DR", "CR", "MB", "IB") and len(parts) > 3:
            name = parts[3]
        else:
            name = parts[2].split("-")[-1]
        name = name.strip()
        if name:
            return name[:60]
    if (m := re.match(r"(?i)NEFT TRANSFER (?:FROM|TO) (.+?)\s*\(", d)):
        return m.group(1).strip()[:60]
    if (m := re.match(r"(?i)ECS PAYMENT TO \S+\s*\((.+?)\)?$", d)):
        return m.group(1).strip()[:60]
    return d[:80] or "Unknown"


# Citibank page furniture that must not be glued onto a transaction's description:
# page numbers, the column header, the holder's name (household.json) and the bank footer
_CITI_FOOTER_RE = re.compile(
    r"^(Page \d+ of|Date Transaction|Your Citibank"
    + "".join("|" + re.escape(n) for names in OWNER_NAMES.values() for n in names)
    + "".join("|" + re.escape(p.upper()) for p in OWNER_NAMES) + ")")


def detect_owner(text: str | None) -> str | None:
    """Account holder named on a statement: whichever OWNER_NAMES spelling appears
    first. The holder is printed in the header, before any transfer narration that
    mentions another family member."""
    lower = (text or "").lower()
    best = None
    for owner, spellings in OWNER_NAMES.items():
        for name in spellings:
            i = lower.find(name.lower())
            if i != -1 and (best is None or i < best[0]):
                best = (i, owner)
    return best[1] if best else None


def _is_hdfc_cc(header_cell: str) -> bool:
    text = str(header_cell).lower()
    return all(kw in text for kw in _HDFC_CC_KEYWORDS)


class PDFParser:

    def parse(self, pdf_path: str, password: str | None = None) -> list[dict]:
        rows = self._parse_rows(pdf_path, password)
        # Tag the account holder named on the statement (see OWNER_NAMES)
        owner = detect_owner(self._last_text)
        if owner:
            for r in rows:
                r["owner"] = owner
        return rows

    def _parse_rows(self, pdf_path: str, password: str | None) -> list[dict]:
        pdf_bytes = self._decrypt(pdf_path, password)
        filename  = Path(pdf_path).stem

        # Check text-based formats first (Amex, OneCard)
        full_text = self._last_text = self._extract_full_text(pdf_bytes)
        if self._is_amex(full_text):
            logger.info("[PDF] Detected format: AMEX Credit Card")
            return self._parse_amex(full_text, filename)

        if self._is_onecard(full_text):
            logger.info("[PDF] Detected format: OneCard (Federal Bank)")
            return self._parse_onecard(full_text, filename)

        if self._is_hdfc_cc_year_end(full_text):
            logger.info("[PDF] Detected format: HDFC Credit Card Year End Statement")
            return self._parse_hdfc_cc_year_end(full_text, filename)

        if self._is_hdfc_cc_current(full_text):
            logger.info("[PDF] Detected format: HDFC Credit Card")
            return self._parse_hdfc_cc_current(full_text, filename)

        if self._is_hdfc_cc_legacy(full_text):
            logger.info("[PDF] Detected format: HDFC Credit Card (legacy layout)")
            return self._parse_hdfc_cc_legacy(full_text, filename)

        if self._is_axis_cc(full_text):
            logger.info("[PDF] Detected format: Axis Bank Credit Card")
            return self._parse_axis_cc(full_text, filename)

        if self._is_hdfc_account_2018(full_text):
            logger.info("[PDF] Detected format: HDFC Savings Account (2018 layout)")
            return self._parse_hdfc_account_2018(pdf_bytes, full_text, filename)

        if self._is_hdfc_account_2025(full_text):
            logger.info("[PDF] Detected format: HDFC Savings Account (2025 layout)")
            return self._parse_hdfc_account_2025(full_text, filename)

        if self._is_citi_cc(full_text):
            logger.info("[PDF] Detected format: Citibank Credit Card")
            return self._parse_citi_cc(full_text, filename)

        if self._is_citi_account(full_text):
            logger.info("[PDF] Detected format: Citibank Savings Account")
            return self._parse_citi_account(pdf_bytes, filename)

        if self._is_axis_account(full_text):
            logger.info("[PDF] Detected format: Axis Bank Savings Account")
            return self._parse_axis_account(full_text, filename)

        if self._is_sbi_estatement(full_text):
            logger.info("[PDF] Detected format: SBI e-statement")
            return self._parse_sbi_estatement(full_text, filename)

        if self._is_hdfc_account(full_text):
            logger.info("[PDF] Detected format: HDFC Savings Account")
            return self._parse_hdfc_account(full_text, filename)

        tables = self._extract_tables(pdf_bytes)

        if not tables:
            logger.warning(f"[PDF] No tables found in {pdf_path}")
            return []

        # Check for HDFC credit card format first (single-cell rows)
        for table in tables:
            if table and table[0] and _is_hdfc_cc(table[0][0]):
                logger.info("[PDF] Detected format: HDFC Credit Card")
                return self._parse_hdfc_cc(tables, filename)

        # Fall back to standard multi-column formats
        bank, col, start_idx = "unknown", None, -1
        for i, table in enumerate(tables):
            if not table or not table[0]:
                continue
            normalized = {str(h).lower().strip() for h in table[0] if h}
            for b, keywords in BANK_SIGNATURES.items():
                if keywords.issubset(normalized):
                    bank, col, start_idx = b, COLUMN_MAP[b], i
                    break
            if col:
                break

        if not col:
            logger.error(f"[PDF] Unrecognised bank format — first table header: {tables[0][0] if tables else '?'}")
            return []

        logger.info(f"[PDF] Detected bank: {bank.upper()}")
        rows = []
        for table in tables[start_idx:]:
            for raw_row in table[1:]:
                try:
                    row = self._extract_standard_row(raw_row, col, bank, filename)
                    if row:
                        rows.append(row)
                except Exception as e:
                    logger.debug(f"[PDF] Skipping row: {e}")

        logger.info(f"[PDF] Extracted {len(rows)} transactions")
        return rows

    # ------------------------------------------------------------------ #
    #  HDFC Credit Card parser                                            #
    # ------------------------------------------------------------------ #

    def _parse_hdfc_cc(self, tables: list, filename: str) -> list[dict]:
        rows = []
        for table in tables:
            if not table or not table[0] or not _is_hdfc_cc(table[0][0]):
                continue
            for raw_row in table[1:]:
                cell = str(raw_row[0] or "").strip()
                if not cell:
                    continue
                match = _HDFC_CC_ROW.search(cell)
                if not match:
                    continue
                date_str, desc, plus_sign, amt_str = match.groups()
                txn_date = parse_date(date_str)
                amount   = parse_amount(amt_str)
                if not txn_date or not amount:
                    continue

                txn_type = "credit" if plus_sign else "debit"

                rows.append({
                    "txn_date":       txn_date,
                    "amount":         amount,
                    "merchant":       clean_merchant_name(desc) or desc.strip()[:50],
                    "payment_method": "CREDIT CARD",
                    "bank_name":      "HDFC",
                    "source":         f"pdf:{filename}:{_row_hash(cell)}",
                    "raw_text":       _redact_pii(cell),
                    "txn_type":       txn_type,
                })

        logger.info(f"[PDF] HDFC CC: extracted {len(rows)} transactions")
        return rows

    # ------------------------------------------------------------------ #
    #  Standard multi-column parser (Axis / HDFC account / SBI)          #
    # ------------------------------------------------------------------ #

    def _extract_standard_row(self, raw_row: list, col: dict, bank: str, filename: str) -> dict | None:
        def cell(key):
            idx = col.get(key, -1)
            return raw_row[idx] if 0 <= idx < len(raw_row) else None

        txn_date = parse_date(cell("date"))
        if not txn_date:
            return None

        debit  = parse_amount(cell("debit"))
        credit = parse_amount(cell("credit"))

        if debit and credit:
            txn_type = "debit" if debit >= credit else "credit"
            amount   = debit if txn_type == "debit" else credit
        elif debit:
            txn_type, amount = "debit", debit
        elif credit:
            txn_type, amount = "credit", credit
        else:
            return None

        raw_text = " | ".join(str(c) for c in raw_row if c)
        return {
            "txn_date":       txn_date,
            "amount":         amount,
            "merchant":       clean_merchant_name(str(cell("description") or "")) or "Unknown",
            "payment_method": "",
            "bank_name":      bank.upper(),
            "source":         f"pdf:{filename}:{_row_hash(raw_text)}",
            "raw_text":       _redact_pii(raw_text),
            "txn_type":       txn_type,
        }

    # ------------------------------------------------------------------ #
    #  Amex credit card parser (text-based)                              #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _is_amex(text: str) -> bool:
        lower = text.lower()
        return "american express" in lower and "membership number" in lower

    @staticmethod
    def _amex_statement_year(text: str) -> int:
        """Extract year from the statement date header (DD/MM/YYYY)."""
        m = re.search(r'\b\d{2}/\d{2}/(\d{4})\b', text)
        return int(m.group(1)) if m else datetime.now().year

    def _parse_amex(self, full_text: str, filename: str) -> list[dict]:
        """Every statement line, so the rows add up to the summary box (New Debits / New Credits):
          * charges                → debits; a line followed by "CR" (refund, reversal) → credit
          * PAYMENT RECEIVED       → credit (card payment)
          * Installment Plan Transactions: principal → "Amex EMI Principal" (a transfer — the
            purchase was counted when it was made); finance charges + GST → "Amex EMI Interest & GST"
          * a CR line equal to a New Installment Plan → "Amex EMI Conversion" (purchase moved to EMI)
          * INSTALLMENT PLAN ACCELERATED (EMI closed early) → "Amex EMI Principal"
          * Summary of New Installment Plans Created / Existing Plans Foreclosed → information only
        Identical lines are separate transactions (three ₹3,162.54 MakeMyTrip charges)."""
        year = self._amex_statement_year(full_text)
        stmt_end_month = self._amex_statement_year_month(full_text)
        lines = [l.strip() for l in full_text.splitlines()]
        rows, seen = [], defaultdict(int)
        section = "charges"

        # New plans first: their amounts identify the matching conversion credits
        new_plans, in_plans = [], False
        for l in lines:
            if re.match(r'(?i)summary of new installment plans', l):
                in_plans = True
            elif in_plans and re.match(r'(?i)total of new installment plans', l):
                in_plans = False
            elif in_plans and (m := _AMEX_TXN_RE.match(l)):
                new_plans.append(parse_amount(m.group(4)))

        for i, line in enumerate(lines):
            low = line.lower()
            if low.startswith("installment plan transactions"):
                section = "installments"; continue
            if low.startswith("summary of new installment plans") or low.startswith("existing installment plans foreclosed"):
                section = "new_plans"; continue          # summaries of lines posted elsewhere
            if low.startswith("other account transactions"):
                section = "other"; continue
            if re.match(r'(?i)total of ', line):
                section = "charges"; continue
            if section == "new_plans" or re.match(r'(?i)new (domestic|overseas) transactions|total overseas', line):
                continue

            m = _AMEX_TXN_RE.match(line)
            if not m:
                continue
            month_str, day_str, desc, amt_str = m.groups()
            amount = parse_amount(amt_str)
            month = _AMEX_MONTH_MAP.get(month_str.lower())
            if not amount or not month:
                continue
            txn_year = year - 1 if stmt_end_month and month > stmt_end_month else year
            try:
                txn_date = datetime(txn_year, month, int(day_str))
            except ValueError:
                continue

            # Strip a trailing foreign-currency amount and PDF tilde artifacts from the description
            desc = re.sub(r'\s+\d+\.\d+\s*$', '', desc).strip()
            desc = re.sub(r'~+', ' ', desc).strip()
            is_cr = (i + 1 < len(lines) and lines[i + 1] == "CR")
            is_credit = is_cr or bool(re.search(r'PAYMENT RECEIVED', desc, re.IGNORECASE))

            merchant = None
            if re.search(r'INSTALLMENT PLAN ACCELERATED', desc, re.I):
                merchant = "Amex EMI Principal"               # rest of an EMI closed early
            elif section == "installments":
                merchant = ("Amex EMI Principal" if re.search(r'INSTALLMENT PRINCIPAL', desc, re.I)
                            else "Amex EMI Interest & GST" if re.search(r'FINANCE CHARGES|GST', desc, re.I) else None)
            elif re.search(r'FINANCE CHARGES|GST/IGST', desc, re.I):
                merchant = "Amex Finance Charges"            # revolving interest, or its reversal (CR)
            elif is_cr and any(abs(amount - a) < 0.01 for a in new_plans):
                merchant = "Amex EMI Conversion"
                new_plans.remove(next(a for a in new_plans if abs(amount - a) < 0.01))
            merchant = merchant or clean_merchant_name(desc) or desc[:50]

            raw_line = f"{month_str} {day_str} | {desc} | {amt_str}" + (" | CR" if is_cr else "")
            seen[raw_line] += 1
            key = raw_line if seen[raw_line] == 1 else f"{raw_line}#{seen[raw_line]}"
            rows.append({
                "txn_date":       txn_date,
                "amount":         amount,
                "merchant":       merchant,
                "payment_method": "CREDIT CARD",
                "bank_name":      "AMEX",
                "source":         f"pdf:{filename}:{_row_hash(key)}",
                "raw_text":       _redact_pii(raw_line),
                "txn_type":       "credit" if is_credit else "debit",
            })

        logger.info(f"[PDF] AMEX: extracted {len(rows)} transactions")
        return rows

    @staticmethod
    def _amex_statement_year_month(text: str) -> int | None:
        """Extract the statement end month number for year-boundary handling."""
        m = re.search(r'to\s+(January|February|March|April|May|June|July|August|'
                      r'September|October|November|December)', text, re.IGNORECASE)
        if m:
            return _AMEX_MONTH_MAP.get(m.group(1).lower())
        return None

    # ------------------------------------------------------------------ #
    #  OneCard (Federal Bank) credit card parser                         #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _is_onecard(text: str) -> bool:
        t = text.lower()
        return "federal bank one credit card" in t or ("one credit card statement (" in t and "getonecard" in t)

    @staticmethod
    def _onecard_statement_end(text: str) -> tuple[int, int]:
        """Return (end_month_num, end_year) from the statement header."""
        m = _ONECARD_HEADER_RE.search(text)
        if m:
            month_num = _MONTH_ABBR.get(m.group(1)[:3].lower(), 0)
            return month_num, int(m.group(2))
        return datetime.now().month, datetime.now().year

    @staticmethod
    def _onecard_date(date_str: str, end_month: int, end_year: int) -> datetime | None:
        parts = date_str.strip().split()
        if len(parts) != 2:
            return None
        month_num = _MONTH_ABBR.get(parts[1][:3].lower())
        if not month_num:
            return None
        year = end_year - 1 if month_num > end_month else end_year
        try:
            return datetime(year, month_num, int(parts[0]))
        except ValueError:
            return None

    def _parse_onecard(self, full_text: str, filename: str) -> list[dict]:
        end_month, end_year = self._onecard_statement_end(full_text)
        rows = []
        seen = defaultdict(int)          # identical lines are separate transactions (two ₹499 refunds)
        lines = [l.strip() for l in full_text.splitlines()]

        def source_for(line):
            seen[line] += 1
            return f"pdf:{filename}:{_row_hash(line if seen[line] == 1 else f'{line}#{seen[line]}')}"

        for i, line in enumerate(lines):
            if not line or not re.match(r'^\d{2}\s+[A-Za-z]{3}\s', line):
                continue

            m = _ONECARD_FEE_RE.match(line)
            if m:
                txn_date = self._onecard_date(m.group(1), end_month, end_year)
                if txn_date:
                    rows.append({
                        "txn_date": txn_date, "amount": parse_amount(m.group(2)), "merchant": "OneCard Fees & Charges",
                        "payment_method": "CREDIT CARD", "bank_name": "ONECARD", "source": source_for(line),
                        "raw_text": _redact_pii(line), "txn_type": "debit",
                    })
                continue

            # EMI instalment: "28 Mar EMI Principal = 3,351.80 EMI 3,457.98", or "28 Feb EMI 3,584.58"
            # with "EMI Principal = …" on the line above. The purchase was counted in full when
            # it was made, so only interest + GST (instalment − principal) is new spending.
            m = _ONECARD_EMI_RE.match(line)
            if m:
                date_str, principal, total = m.group(1), m.group(2), m.group(3)
                if principal is None:
                    above = next((re.search(r'EMI Principal = ([\d,]+\.\d{2})', l) for l in lines[max(0, i - 2):i]
                                  if 'EMI Principal' in l), None)
                    principal = above.group(1) if above else None
                txn_date = self._onecard_date(date_str, end_month, end_year)
                charges = round(parse_amount(total) - parse_amount(principal), 2) if principal else 0
                if txn_date and charges > 0:
                    rows.append({
                        "txn_date": txn_date, "amount": charges, "merchant": "OneCard EMI Interest & GST",
                        "payment_method": "CREDIT CARD", "bank_name": "ONECARD", "source": source_for(line),
                        "raw_text": _redact_pii(line), "txn_type": "debit",
                    })
                continue

            # Repayment row (single trailing number)
            m = _ONECARD_REPAYMENT_RE.match(line)
            if m:
                date_str, _, amt_str = m.group(1), m.group(2), m.group(3)
                amount = parse_amount(amt_str)
                txn_date = self._onecard_date(date_str, end_month, end_year)
                if not amount or not txn_date:
                    continue
                source = source_for(line)
                rows.append({
                    "txn_date":       txn_date,
                    "amount":         amount,
                    "merchant":       "OneCard Payment",
                    "payment_method": "CREDIT CARD",
                    "bank_name":      "ONECARD",
                    "source":         source,
                    "raw_text":       _redact_pii(line),
                    "txn_type":       "credit",
                })
                continue

            # Regular transaction (cashback, amount). A negative cashback is the cashback being
            # taken back: the line is a refund. A line followed by "EMI Principal = <same amount>"
            # converts an earlier purchase to EMIs — not new spending.
            m = _ONECARD_TXN_RE.match(line)
            if m:
                date_str, raw_desc, cashback, amt_str = m.group(1), m.group(2), m.group(3), m.group(4)
                amount = parse_amount(amt_str)
                txn_date = self._onecard_date(date_str, end_month, end_year)
                if not amount or not txn_date:
                    continue
                nxt = lines[i + 1] if i + 1 < len(lines) else ""
                conv = re.match(r'EMI Principal = ([\d,]+\.\d{2})', nxt)
                if conv and parse_amount(conv.group(1)) == amount:
                    continue
                is_refund = cashback.startswith("-")

                # Strip appended category / TOKEN label before cleaning
                desc = _ONECARD_CATEGORY_RE.sub('', raw_desc).strip()
                # Also strip bare TOKEN_* if still present
                desc = re.sub(r'\s+TOKEN_\w+$', '', desc, flags=re.IGNORECASE).strip()
                merchant = clean_merchant_name(desc) or desc[:50]

                rows.append({
                    "txn_date":       txn_date,
                    "amount":         amount,
                    "merchant":       merchant,
                    "payment_method": "CREDIT CARD",
                    "bank_name":      "ONECARD",
                    "source":         source_for(line),
                    "raw_text":       _redact_pii(line),
                    "txn_type":       "credit" if is_refund else "debit",
                })

        logger.info(f"[PDF] ONECARD: extracted {len(rows)} transactions")
        return rows

    # ------------------------------------------------------------------ #
    #  HDFC credit card Year End Statement parser (text-based)            #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _is_hdfc_cc_year_end(text: str) -> bool:
        lower = text.lower()
        return "year end statement" in lower and "hdfc bank credit cards" in lower

    def _parse_hdfc_cc_year_end(self, full_text: str, filename: str) -> list[dict]:
        rows = []
        # Identical lines are genuine repeat purchases, so the hash includes
        # an occurrence counter instead of de-duplicating them.
        occurrences: dict[str, int] = {}

        for line in full_text.splitlines():
            line = line.strip()
            m = _HDFC_CC_YEAR_TXN_RE.match(line)
            if not m:
                continue
            date_str, desc, amt_str, dr_cr = m.groups()
            try:
                txn_date = datetime.strptime(date_str, "%d-%b-%Y")
            except ValueError:
                continue
            amount = parse_amount(amt_str)
            if not amount:
                continue

            n = occurrences.get(line, 0)
            occurrences[line] = n + 1
            rows.append({
                "txn_date":       txn_date,
                "amount":         amount,
                "merchant":       clean_merchant_name(desc) or desc.strip()[:50],
                "payment_method": "CREDIT CARD",
                "bank_name":      "HDFC",
                "source":         f"pdf:{filename}:{_row_hash(f'{line}#{n}')}",
                "raw_text":       _redact_pii(line),
                "txn_type":       "credit" if dr_cr == "CR" else "debit",
            })

        logger.info(f"[PDF] HDFC CC Year End: extracted {len(rows)} transactions")
        return rows

    # ------------------------------------------------------------------ #
    #  HDFC credit card monthly statement — legacy layout (text-based)    #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _is_hdfc_cc_legacy(text: str) -> bool:
        return "statement for hdfc bank credit card" in text.lower()

    def _parse_hdfc_cc_legacy(self, full_text: str, filename: str) -> list[dict]:
        rows, occurrences = [], {}
        for line in full_text.splitlines():
            line = line.strip()
            m = _HDFC_CC_LEGACY_TXN_RE.match(line)
            if not m:
                continue
            date_str, desc, amt_str, cr = m.groups()
            txn_date, amount = parse_date(date_str), parse_amount(amt_str)
            if not txn_date or not amount:
                continue
            n = occurrences.get(line, 0)
            occurrences[line] = n + 1
            rows.append({
                "txn_date":       txn_date,
                "amount":         amount,
                "merchant":       clean_merchant_name(desc) or desc.strip()[:50],
                "payment_method": "CREDIT CARD",
                "bank_name":      "HDFC",
                "source":         f"pdf:{filename}:{_row_hash(f'{line}#{n}')}",
                "raw_text":       _redact_pii(line),
                "txn_type":       "credit" if cr else "debit",
            })
        logger.info(f"[PDF] HDFC CC (legacy): extracted {len(rows)} transactions")
        return rows

    # ------------------------------------------------------------------ #
    #  HDFC credit card monthly statement — current layout (text-based)   #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _is_hdfc_cc_current(text: str) -> bool:
        return "hdfc bank credit cards" in text.lower() and "DATE & TIME TRANSACTION DESCRIPTION" in text

    def _parse_hdfc_cc_current(self, full_text: str, filename: str) -> list[dict]:
        lines = [l.strip().replace("(cid:1)", " ") for l in full_text.splitlines()]
        rows, occurrences = [], {}
        for i, line in enumerate(lines):
            m = _HDFC_CC_CURRENT_TXN_RE.match(line)
            if not m:
                continue
            date_str, desc, plus, amt_str = m.groups()
            if not desc:
                # Description printed around the date line
                before = lines[i - 1] if i > 0 and not _DATE_START_RE.match(lines[i - 1]) else ""
                after = lines[i + 1] if i + 1 < len(lines) and lines[i + 1].endswith(")") and len(lines[i + 1]) < 40 else ""
                desc = f"{before}{after}".strip()
            txn_date, amount = parse_date(date_str), parse_amount(amt_str)
            if not txn_date or not amount:
                continue
            key = f"{line}|{desc}"
            n = occurrences.get(key, 0)
            occurrences[key] = n + 1
            rows.append({
                "txn_date":       txn_date,
                "amount":         amount,
                "merchant":       clean_merchant_name(desc) or desc[:50] or "HDFC Card Charge",
                "payment_method": "CREDIT CARD",
                "bank_name":      "HDFC",
                "source":         f"pdf:{filename}:{_row_hash(f'{key}#{n}')}",
                "raw_text":       _redact_pii(f"{date_str} {desc} {amt_str}{' Cr' if plus else ''}"),
                "txn_type":       "credit" if plus else "debit",
            })
        logger.info(f"[PDF] HDFC CC: extracted {len(rows)} transactions")
        return rows

    # ------------------------------------------------------------------ #
    #  Citibank credit card parser (text-based)                           #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _is_citi_cc(text: str) -> bool:
        return "Statement for Citibank Card Number" in text

    def _parse_citi_cc(self, full_text: str, filename: str) -> list[dict]:
        m = _CITI_CC_PERIOD_RE.search(full_text)
        if not m:
            logger.error("[PDF] Citi CC: statement period not found")
            return []
        end_month = datetime.strptime(m.group(2)[:3], "%b").month
        end_year = int(m.group(3))
        rows, occurrences, in_detail = [], {}, False
        for line in (l.strip() for l in full_text.splitlines()):
            if line.startswith("Detailed Statement"):
                in_detail = True
                continue
            if not in_detail:
                continue
            t = _CITI_CC_TXN_RE.match(line)
            if not t:
                continue
            day, month, desc, amt_str, cr = t.groups()
            year = end_year - 1 if int(month) > end_month else end_year   # Dec rows on a Jan statement
            try:
                txn_date = datetime(year, int(month), int(day))
            except ValueError:
                continue
            amount = parse_amount(amt_str)
            if not amount:
                continue
            n = occurrences.get(line, 0)
            occurrences[line] = n + 1
            rows.append({
                "txn_date":       txn_date,
                "amount":         amount,
                "merchant":       clean_merchant_name(desc) or desc[:50],
                "payment_method": "CREDIT CARD",
                "bank_name":      "CITI",
                "source":         f"pdf:{filename}:{_row_hash(f'{line}#{n}')}",
                "raw_text":       _redact_pii(line),
                "txn_type":       "credit" if cr else "debit",
            })
        logger.info(f"[PDF] Citi CC: extracted {len(rows)} transactions")
        return rows

    # ------------------------------------------------------------------ #
    #  Axis Bank credit card parser (text-based)                          #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _is_axis_cc(text: str) -> bool:
        lower = text.lower()
        return "axis bank" in lower and "credit card" in lower and "payment summary" in lower

    def _parse_axis_cc(self, full_text: str, filename: str) -> list[dict]:
        rows, occurrences = [], {}
        for line in full_text.splitlines():
            line = line.strip()
            m = _AXIS_CC_TXN_RE.match(line)
            if not m:
                continue
            date_str, desc, amt_str, dr_cr = m.groups()
            txn_date, amount = parse_date(date_str), parse_amount(amt_str)
            if not txn_date or not amount:
                continue
            # "MERCHANT,CITY CATEGORY" — the merchant is the part before the first comma
            name = desc.split(",", 1)[0] if "," in desc else desc
            n = occurrences.get(line, 0)
            occurrences[line] = n + 1
            rows.append({
                "txn_date":       txn_date,
                "amount":         amount,
                "merchant":       clean_merchant_name(name) or name.strip()[:50],
                "payment_method": "CREDIT CARD",
                "bank_name":      "AXIS",
                "source":         f"pdf:{filename}:{_row_hash(f'{line}#{n}')}",
                "raw_text":       _redact_pii(line),
                "txn_type":       "credit" if dr_cr == "Cr" else "debit",
            })
        logger.info(f"[PDF] Axis CC: extracted {len(rows)} transactions")
        return rows

    # ------------------------------------------------------------------ #
    #  SBI consolidated e-statement parser (text-based)                   #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _is_sbi_estatement(text: str) -> bool:
        return "sbi.co.in" in text.lower() and "TRANSACTION OVERVIEW" in text

    def _parse_sbi_estatement(self, full_text: str, filename: str) -> list[dict]:
        rows, section, balance, current, gluing = [], None, None, None, False
        mismatches, pending = 0, []
        for line in (l.strip() for l in full_text.splitlines()):
            if not line:
                continue
            if _SBI_SECTION_RE.match(line):
                section = line
                continue
            if (m := _SBI_OPENING_RE.search(line)):
                balance = _num(m.group(1)) if section in ("SAVING ACCOUNT", "CURRENT ACCOUNT") else None
                gluing = False
                continue
            if _SBI_CLOSING_RE.search(line) or _SBI_NOISE_RE.match(line):
                if pending and current is not None:
                    current["_desc"] += "".join(pending)
                pending, gluing = [], False
                continue
            m = _SBI_TXN_RE.match(line)
            if m and balance is not None:
                date_str, desc, cr_str, dr_str, bal_str = m.groups()
                closing = float(bal_str)
                delta = round(closing - balance, 2)
                credit = parse_amount(cr_str) if cr_str not in ("-", "0") else None
                debit = parse_amount(dr_str) if dr_str not in ("-", "0") else None
                # Use the filled column if the balance moves the same way (within ₹1 —
                # SBI's running balance occasionally drifts by a paisa)
                if credit and not debit and abs(delta - credit) < 1:
                    txn_type, amount = "credit", credit
                elif debit and not credit and abs(delta + debit) < 1:
                    txn_type, amount = "debit", debit
                else:
                    mismatches += 1
                    logger.warning(f"[PDF] SBI: balance mismatch, skipping: {_redact_pii(line)}")
                    balance = closing
                    continue
                balance = closing
                # The trailing token before the amounts is the ref/cheque no. ('-' when none)
                desc = desc.rsplit(" ", 1)[0] if desc.endswith(" -") or re.search(r"\s\d{6,}$", desc) else desc
                # Lines since the previous row: SBI sometimes prints a row's description
                # *above* its date line (the date line then shows only '-'). Otherwise
                # they are the previous row's wrapped description.
                if desc.strip(" -") == "" and pending:
                    desc = "".join(pending)
                elif pending and current is not None:
                    current["_desc"] += "".join(pending)
                    current["raw_text"] += " | " + " | ".join(pending)
                pending = []
                current = {
                    "txn_date":       parse_date(date_str),
                    "amount":         amount,
                    "_desc":          desc,
                    "payment_method": "",
                    "bank_name":      "SBI",
                    "source":         f"pdf:{filename}:{_row_hash(line)}",
                    "raw_text":       line,
                    "txn_type":       txn_type,
                }
                rows.append(current)
                gluing = True
            elif gluing and current is not None and not _DATE_START_RE.match(line):
                pending.append(line)              # owner decided at the next date line

        if pending and current is not None:
            current["_desc"] += "".join(pending)
        for r in rows:
            desc = r.pop("_desc")
            r["merchant"] = _bank_payee(desc)
            r["raw_text"] = _redact_pii(r["raw_text"])
        logger.info(f"[PDF] SBI: extracted {len(rows)} transactions ({mismatches} balance mismatches)")
        return rows

    # ------------------------------------------------------------------ #
    #  Citibank savings account parser (word positions)                   #
    # ------------------------------------------------------------------ #
    # Text extraction loses which column an amount was in, and Citi prints the
    # running balance only on the last transaction of each day, so amounts are
    # classified by their x-position under the Withdrawals / Deposits / Balance
    # headers. Every printed balance is checked against the running total.

    @staticmethod
    def _is_citi_account(text: str) -> bool:
        return "Citibank" in text and ("Savings Account Details for Account Number" in text
                                       or "Summary of Transactions on Savings Account" in text)

    def _parse_citi_account(self, pdf_bytes: bytes, filename: str) -> list[dict]:
        date_re = re.compile(r"^(\d{2}[A-Z][a-z]{2}\d{2}|\d{2}/\d{2}/\d{4})$")
        amt_re = re.compile(r"^\d[\d,]*\.\d{2}$")
        rows, balance, current, in_section, mismatches = [], None, None, False, 0
        prev_cols = {}

        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages:
                words = page.extract_words(keep_blank_chars=False, use_text_flow=False)
                # A page without its own column header (e.g. one overflow line) keeps the
                # previous page's column positions
                cols = dict(prev_cols)
                for w in words:
                    if w["text"] == "Withdrawals": cols["wd"] = w["x1"]
                    elif w["text"] == "Deposits": cols["dep"] = w["x1"]
                    elif w["text"].startswith("Balance") and w["x0"] > 400: cols["bal"] = w["x1"]
                prev_cols = cols
                lines = {}
                for w in words:
                    lines.setdefault(round(w["top"] / 3), []).append(w)
                for key in sorted(lines):
                    ws = sorted(lines[key], key=lambda w: w["x0"])
                    text = " ".join(w["text"] for w in ws)
                    if (m := re.search(r"Opening Balance:\s*(-?[\d,]+\.\d{2})", text)):
                        balance, in_section, current = _num(m.group(1)), True, None
                        continue
                    if re.match(r"(?i)^closing balance", text):
                        in_section, current = False, None
                        continue
                    if not in_section or balance is None or len(cols) < 3:
                        continue
                    if date_re.match(ws[0]["text"]):
                        amounts = [w for w in ws[1:] if amt_re.match(w["text"]) and w["x0"] > cols["wd"] - 120]
                        desc = " ".join(w["text"] for w in ws[1:] if w not in amounts)
                        wd = dep = printed = None
                        for a in amounts:
                            col = min(("wd", "dep", "bal"), key=lambda c: abs(cols[c] - a["x1"]))
                            val = _num(a["text"])
                            if col == "wd": wd = val
                            elif col == "dep": dep = val
                            else: printed = val
                        if bool(wd) == bool(dep):
                            mismatches += 1
                            logger.warning(f"[PDF] Citi: no single amount column, skipping: {_redact_pii(text)}")
                            current = None
                            continue
                        balance = round(balance + (dep or 0) - (wd or 0), 2)
                        if printed is not None and abs(printed - balance) >= 0.01:
                            mismatches += 1
                            logger.warning(f"[PDF] Citi: running balance {balance} != printed {printed}: {_redact_pii(text)}")
                            balance = printed
                        raw = text
                        current = {
                            "txn_date":       parse_date(ws[0]["text"]) or datetime.strptime(ws[0]["text"], "%d%b%y"),
                            "amount":         dep or wd,
                            "_desc":          desc,
                            "payment_method": "",
                            "bank_name":      "CITI",
                            "source":         f"pdf:{filename}:{_row_hash(raw)}",
                            "raw_text":       raw,
                            "txn_type":       "credit" if dep else "debit",
                        }
                        rows.append(current)
                    elif current is not None and not _CITI_FOOTER_RE.match(text):
                        current["_desc"] += " " + text
                        current["raw_text"] += " | " + text
                current = None                     # never glue across pages

        occurrences = {}
        for r in rows:
            k = r["source"]; n = occurrences.get(k, 0); occurrences[k] = n + 1
            if n:
                r["source"] = f"{k}#{n}"           # identical lines on one day are separate txns
            r["merchant"] = _bank_payee(r.pop("_desc"))
            r["raw_text"] = _redact_pii(r["raw_text"])
        logger.info(f"[PDF] Citi account: extracted {len(rows)} transactions ({mismatches} problems)")
        return rows

    # ------------------------------------------------------------------ #
    #  Axis Bank savings account parser (text-based)                      #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _is_axis_account(text: str) -> bool:
        t = text.replace("(cid:9)", " ")
        return "Statement for Account No." in t and "Axis eDGE Reward Points" in t and "Citibank" not in t

    def _parse_axis_account(self, full_text: str, filename: str) -> list[dict]:
        rows, balance, current, mismatches = [], None, None, 0
        for line in (l.strip().replace("(cid:9)", " ") for l in full_text.splitlines()):
            if (m := re.match(r"^Opening Balance\s+(-?[\d,]+\.\d{2})$", line)):
                balance, current = _num(m.group(1)), None
                continue
            if re.match(r"^Closing Balance\s", line):
                balance = current = None
                continue
            if balance is None:
                continue
            m = _AXIS_ACCT_TXN_RE.match(line)
            if m:
                date_str, desc, amt_str, bal_str = m.groups()
                amount, closing = parse_amount(amt_str), _num(bal_str)
                # An overdrawn balance is printed without its minus sign
                if amount and abs(abs(closing - balance) - amount) >= 0.01 and abs(abs(-closing - balance) - amount) < 0.01:
                    closing = -closing
                delta = round(closing - balance, 2)
                balance = closing
                if not amount or abs(abs(delta) - amount) >= 0.01:
                    mismatches += 1
                    logger.warning(f"[PDF] Axis account: balance mismatch, skipping: {_redact_pii(line)}")
                    current = None
                    continue
                current = {
                    "txn_date":       parse_date(date_str),
                    "amount":         amount,
                    "_desc":          desc,
                    "payment_method": "",
                    "bank_name":      "AXIS",
                    "source":         f"pdf:{filename}:{_row_hash(line)}",
                    "raw_text":       line,
                    "txn_type":       "credit" if delta > 0 else "debit",
                }
                rows.append(current)
            elif re.match(r"^(Page \d+ of \d+|Statement for Account No\.)", line):
                current = None            # page break: stop gluing continuation lines
            elif current is not None and not _DATE_START_RE.match(line):
                current["_desc"] += line
                current["raw_text"] += " | " + line
        for r in rows:
            r["merchant"] = _bank_payee(r.pop("_desc"))
            r["raw_text"] = _redact_pii(r["raw_text"])
        logger.info(f"[PDF] Axis account: extracted {len(rows)} transactions ({mismatches} balance mismatches)")
        return rows

    # ------------------------------------------------------------------ #
    #  HDFC savings account parser (text-based)                          #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _is_hdfc_account(text: str) -> bool:
        return "HDFCBANK" in text.upper().replace(" ", "") and bool(_HDFC_ACCT_HEADER_RE.search(text))

    @staticmethod
    def _hdfc_account_payee(narration: str) -> str:
        parts = narration.split("-")
        seg = _HDFC_ACCT_PAYEE_SEGMENT.get(parts[0].upper())
        # UPI AutoPay mandates: "UPI-AUTOPAY-SPOTIFYINDIALLP-…" — the merchant follows AUTOPAY
        if seg is not None and len(parts) > seg + 1 and parts[seg].strip().upper() == "AUTOPAY" and parts[seg + 1].strip():
            seg += 1
        payee = parts[seg] if seg is not None and len(parts) > seg else narration
        return clean_merchant_name(payee) or payee.strip()[:50] or "Unknown"

    @classmethod
    def _hdfc_spaced_payee(cls, narration: str) -> str:
        """Payee for HDFC narrations printed with spaces ('IB BILLPAY DR-…', 'ACH D- …',
        'NEFT Cr-…'), normalised to the spaceless form of the other HDFC layout so the
        same mappings apply (IBBILLPAYDR-…, ACHD-HDFCBANKLTD, …AUTOPAYSI…)."""
        narration = re.sub(r"\s*(Value Dt|Ref)\b.*$", "", narration.strip())
        if (m := re.match(r"POS \S+ (.+?)(?: POS DEBIT)?$", narration)):
            return clean_merchant_name(m.group(1)) or m.group(1)[:50]
        parts = narration.split("-")
        head = parts[0].upper().replace(" ", "")
        if head in ("ACHC", "ACHD") and len(parts) > 1:
            return f"{head}-{parts[1].strip().replace(' ', '')}"
        if head in _HDFC_ACCT_PAYEE_SEGMENT:
            seg = _HDFC_ACCT_PAYEE_SEGMENT[head]
            if len(parts) > seg + 1 and not parts[seg].strip():
                # Blank beneficiary name ("IMPS-ref--CITI-acct-RENT"): use bank + remark
                return f"{head} {parts[seg + 1].strip()}: {parts[-1].replace(' ', '').strip()}"[:60]
            return cls._hdfc_account_payee("-".join([head] + parts[1:]))
        return narration.replace(" ", "")[:60] or "Unknown"

    def _hdfc_rows_with_balance(self, txns: list, opening: float, filename: str, label: str) -> list[dict]:
        """txns: (date_str, narration, withdrawal, deposit, closing, raw). Type comes from
        the filled column, checked against the running balance."""
        rows, balance = [], opening
        for date_str, narration, wd, dep, closing, raw in txns:
            delta = round(closing - balance, 2)
            if dep and not wd and abs(delta - dep) < 1:
                txn_type, amount = "credit", dep
            elif wd and not dep and abs(delta + wd) < 1:
                txn_type, amount = "debit", wd
            else:
                logger.warning(f"[PDF] {label}: balance mismatch, skipping: {_redact_pii(raw)}")
                balance = closing
                continue
            balance = closing
            rows.append({
                "txn_date":       parse_date(date_str),
                "amount":         amount,
                "merchant":       self._hdfc_spaced_payee(narration),
                "payment_method": "",
                "bank_name":      "HDFC",
                "source":         f"pdf:{filename}:{_row_hash(raw)}",
                "raw_text":       _redact_pii(raw),
                "txn_type":       txn_type,
            })
        logger.info(f"[PDF] {label}: extracted {len(rows)} transactions")
        return rows

    # HDFC savings statement, 2018–19 layout — the table extracts cleanly
    @staticmethod
    def _is_hdfc_account_2018(text: str) -> bool:
        return "HDFC BANK" in text.upper() and "Withdrawal Amount Deposit Amount Closing Balance" in text

    def _parse_hdfc_account_2018(self, pdf_bytes: bytes, full_text: str, filename: str) -> list[dict]:
        m = re.search(r"Opening Balance Dr Count Cr Count Debits Credits Closing Balance\s*\n\s*(-?[\d,]+\.\d{2})", full_text)
        if not m:
            logger.error("[PDF] HDFC account (2018): statement summary not found")
            return []
        txns = []
        for table in self._extract_tables(pdf_bytes):
            for r in table:
                if len(r) < 7 or not parse_date(r[0]) or not re.match(r"^\d{2}/\d{2}/\d{4}$", str(r[0]).strip()):
                    continue
                narration = " ".join(str(r[1] or "").split())
                raw = " | ".join(" ".join(str(c or "").split()) for c in r)
                txns.append((r[0].strip(), narration, parse_amount(r[4]) or 0, parse_amount(r[5]) or 0,
                             _num(str(r[6])), raw))
        return self._hdfc_rows_with_balance(txns, _num(m.group(1)), filename, "HDFC account (2018)")

    # HDFC savings statement, 2025– layout — text: date line + continuation lines below
    @staticmethod
    def _is_hdfc_account_2025(text: str) -> bool:
        return "Txn Date Narration Withdrawals Deposits Closing Balance" in text

    def _parse_hdfc_account_2025(self, full_text: str, filename: str) -> list[dict]:
        m = re.search(r"Opening Balance Debit Amount Credit Amount Closing Balance\s*\n\s*(-?[\d,]+\.\d{2})", full_text)
        if not m:
            logger.error("[PDF] HDFC account (2025): statement summary not found")
            return []
        line_re = re.compile(r"^(\d{2}/\d{2}/\d{4})\s+(.+?)\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})$")
        txns, gluing = [], False
        for line in (l.strip() for l in full_text.splitlines()):
            if (t := line_re.match(line)):
                date_str, narr, wd, dep, bal = t.groups()
                txns.append([date_str, narr, parse_amount(wd) or 0, parse_amount(dep) or 0, _num(bal), line])
                gluing = True
            elif re.match(r"^(Page \d+ of \d+|SUMMARY)$", line):
                gluing = False
            elif gluing and txns and line:
                txns[-1][1] += " " + line
                txns[-1][5] += " | " + line
        return self._hdfc_rows_with_balance([tuple(t) for t in txns], _num(m.group(1)), filename, "HDFC account (2025)")

    def _parse_hdfc_account(self, full_text: str, filename: str) -> list[dict]:
        summary = _HDFC_ACCT_SUMMARY_RE.search(full_text)
        balance = parse_amount(summary.group(1)) if summary else None
        if balance is None:
            logger.error("[PDF] HDFC account: statement summary (opening balance) not found")
            return []

        txns, current, in_page_break = [], None, False
        for line in full_text.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.upper().startswith("STATEMENTSUMMARY"):
                break
            # Page footer + next page header: from bank name to the
            # "From : ... To : ... Statement of account" line
            if line.upper().replace(" ", "") == "HDFCBANKLIMITED":
                in_page_break = True
                continue
            if "STATEMENTOFACCOUNT" in line.upper().replace(" ", ""):
                in_page_break = False
                continue
            if _HDFC_ACCT_HEADER_RE.search(line):
                continue
            if in_page_break:
                continue

            m = _HDFC_ACCT_TXN_RE.match(line)
            if m:
                current = {"line": line, "match": m, "extra": []}
                txns.append(current)
            elif current:
                current["extra"].append(line)  # wrapped narration

        rows = []
        for t in txns:
            date_str, narr_ref, amt_str, close_str = t["match"].groups()
            amount, closing = parse_amount(amt_str), parse_amount(close_str)
            txn_date = parse_date(date_str)
            if not amount or closing is None or not txn_date:
                continue

            delta = round(closing - balance, 2)
            balance = closing
            if delta == -amount:
                txn_type = "debit"
            elif delta == amount:
                txn_type = "credit"
            else:
                logger.warning(f"[PDF] HDFC account: balance mismatch, skipping: {_redact_pii(t['line'])}")
                continue

            # Drop the trailing ref no. from the first line, then re-join the wrap
            narration = narr_ref.rsplit(" ", 1)[0] if " " in narr_ref else narr_ref
            narration = narration + "".join(t["extra"])
            raw_text  = " | ".join([t["line"], *t["extra"]])
            rows.append({
                "txn_date":       txn_date,
                "amount":         amount,
                "merchant":       self._hdfc_account_payee(narration),
                "payment_method": "",
                "bank_name":      "HDFC",
                "source":         f"pdf:{filename}:{_row_hash(t['line'])}",
                "raw_text":       _redact_pii(raw_text),
                "txn_type":       txn_type,
            })

        logger.info(f"[PDF] HDFC account: extracted {len(rows)} transactions")
        return rows

    def _extract_full_text(self, pdf_bytes: bytes) -> str:
        """Extract all text from all pages as a single string."""
        pages = []
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages:
                text = page.extract_text() or ""
                if text.strip():
                    pages.append(text)
        return "\n".join(pages)

    # ------------------------------------------------------------------ #

    def _decrypt(self, path: str, password: str | None) -> bytes:
        try:
            pdf = pikepdf.open(path, password=password or "")
        except pikepdf.PasswordError:
            raise ValueError(f"Wrong or missing password for {Path(path).name}")
        buf = io.BytesIO()
        pdf.save(buf)
        buf.seek(0)
        return buf.read()

    def _extract_tables(self, pdf_bytes: bytes) -> list:
        all_tables = []
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages:
                tables = page.extract_tables()
                if tables:
                    all_tables.extend(tables)
        return all_tables
