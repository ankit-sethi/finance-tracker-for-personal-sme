"""
Parsers for loan documents (not bank statements): the figures needed to split each EMI
into principal and interest.

  sbi_ledger(text)          SBI e-statement "DL/TL ACCOUNT" sections → per-entry ledger
  hdfc_certificate(text)    HDFC home-loan interest certificate → FY principal / interest
  hdfc_prepayment(text)     HDFC part-prepayment letter → outstanding after prepayment + rate
  axis_loan_statement(text) Axis loan statement → cumulative principal / interest paid
"""
import io
import re
from datetime import date, datetime

import pdfplumber
import pikepdf


def pdf_text(path: str, password: str | None = None) -> str:
    pdf = pikepdf.open(path, password=password or "")
    buf = io.BytesIO()
    pdf.save(buf)
    buf.seek(0)
    with pdfplumber.open(buf) as doc:
        return "\n".join((p.extract_text() or "") for p in doc.pages)


def _num(s: str) -> float:
    return float(s.replace(",", ""))


# ── SBI loan account sections inside the consolidated e-statement ──────────────
_SBI_ROW = re.compile(r"^(\d{2}-\d{2}-\d{2})\s+(.+?)\s+(-|0|[\d.]+)\s+(-|0|[\d.]+)\s+(-?[\d.]+)$")


def sbi_ledger(text: str) -> list[dict]:
    """Entries of every DL/TL (loan) section: account suffix, date, kind, amount, balance.
    In these sections a Credit reduces the loan (a payment) and a Debit is interest or a charge."""
    out, account, in_loan, expect_acct = [], None, False, False
    for line in (l.strip() for l in text.splitlines()):
        if re.match(r"^[A-Z/ ]+ACCOUNT$", line):
            in_loan, expect_acct = line == "DL/TL ACCOUNT", True
            continue
        if expect_acct and re.match(r"^X+\d{3,4}$", line):
            account, expect_acct = line[-4:], False
            continue
        if not in_loan or not account:
            continue
        m = _SBI_ROW.match(line)
        if not m:
            continue
        d, desc, cr, dr, bal = m.groups()
        when = datetime.strptime(d, "%d-%m-%y").date()
        credit = _num(cr) if cr not in ("-", "0") else 0.0
        debit = _num(dr) if dr not in ("-", "0") else 0.0
        if debit and "INTEREST" in desc.upper():
            kind, amount = "interest", debit
        elif debit:
            kind, amount = "charge", debit
        elif credit:
            kind, amount = "payment", credit
        else:
            continue
        out.append({"account": account, "date": when, "kind": kind, "amount": amount,
                    "balance": abs(_num(bal)), "desc": desc})
    return out


# ── HDFC home loan ─────────────────────────────────────────────────────────────
def hdfc_certificate(text: str) -> dict | None:
    m = re.search(r"Certificate for interest - (\d{2}/\d{2}/\d{4}) - (\d{2}/\d{2}/\d{4})", text)
    p = re.search(r"PRINCIPAL COMPONENT Rs\. ([\d,.]+)", text)
    i = re.search(r"INTEREST COMPONENT Rs\. ([\d,.]+)", text)
    if not (m and p and i):
        return None
    rate = re.search(r"@\s*([\d.]+)%", text)
    return {"from": datetime.strptime(m.group(1), "%d/%m/%Y").date(),
            "to": datetime.strptime(m.group(2), "%d/%m/%Y").date(),
            "principal": _num(p.group(1)), "interest": _num(i.group(1)),
            "rate": float(rate.group(1)) if rate else None}


def hdfc_prepayment(text: str) -> dict | None:
    """Only the letter that confirms the outstanding after prepayment counts."""
    m = re.search(r"principal prepayment of Rs\.?\s*([\d,]+)\s*as on (\d{2}-[A-Z]{3}-\d{4})\s*will be Rs\.?\s*([\d,]+)", text, re.S)
    if not m:
        return None
    rate = re.search(r"REVISED EMI \(Rs\.\)\s*:\s*[\d,.]+\s*@\s*([\d.]+)", text)
    return {"amount": _num(m.group(1)), "date": datetime.strptime(m.group(2).title(), "%d-%b-%Y").date(),
            "outstanding_after": _num(m.group(3)), "rate": float(rate.group(1)) if rate else None}


# ── Axis personal loan ─────────────────────────────────────────────────────────
def axis_loan_statement(text: str) -> dict | None:
    """Cumulative principal / interest paid since the loan started, as at the period end."""
    end = re.search(r"Loan Statement for the period \(From \S+ to (\d{2}-\d{2}-\d{4})\)", text)
    p = re.search(r"Principal Paid : INR ([\d,.]+)", text)
    i = re.search(r"Interest Paid : INR ([\d,.]+)", text)
    o = re.search(r"Outstanding Balance : INR ([\d,.]+)", text)
    if not (end and p and i):
        return None
    return {"as_of": datetime.strptime(end.group(1), "%d-%m-%Y").date(), "principal_paid": _num(p.group(1)),
            "interest_paid": _num(i.group(1)), "outstanding": _num(o.group(1)) if o else None}


def fy_of(d: date) -> tuple[date, date]:
    start = date(d.year if d.month >= 4 else d.year - 1, 4, 1)
    return start, date(start.year + 1, 3, 31)
