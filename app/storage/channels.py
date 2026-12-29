"""
How a payment was made — shared by the dashboard and transaction rules.

Card = a card statement line, or a bank payment of a card bill whose statement isn't in the
data (Card Spend / No Statement stands in for those card purchases). Bank channels are read
from the statement narration. SQL fragments only (columns of `expenses` / `credits`).
"""

CARD_NAMES = {"AMEX": "Amex card", "AXIS": "Axis card", "CITI": "Citi card", "HDFC": "HDFC card", "ONECARD": "OneCard"}

ON_CARD = "(payment_method = 'CREDIT CARD' OR category = 'Card Spend')"
PAID_METHOD = f"CASE WHEN {ON_CARD} THEN 'Card' ELSE 'Bank' END"

# 'ach' must be a word (ACH, ACHD, "ACH D-") — a bare substring caught UPI payees like "SACHIN"
PAID_VIA = f"""CASE
    WHEN payment_method = 'CREDIT CARD' THEN
        CASE bank_name {' '.join(f"WHEN '{b}' THEN '{n}'" for b, n in CARD_NAMES.items())} ELSE bank_name || ' card' END
    WHEN category = 'Card Spend' THEN 'Card (no statement)'
    WHEN raw_text ~* 'e-?commerce purchase|\\mpos\\M|debit card|\\mvps\\M|rupay|\\mecom\\M' THEN 'Debit card'
    WHEN raw_text ~* '\\m(ach|achd|achc)\\M|\\mach [dc]-|nach|\\mecs\\M|autopay|\\msi[- ]|direct dr|standing instr|emi[_ ]|\\memi\\M|mandate|loan repayment|\\minst\\M' THEN 'Auto-debit'
    WHEN raw_text ~* '(^|[^a-z])upi|@[a-z]{{2,}}|\\mvpa\\M' THEN 'UPI'
    WHEN raw_text ~* 'neft|imps|rtgs|\\mtpt\\M|\\mift\\M|fund ?transfer|\\mtrf\\M|transfer to|\\mmmt\\M|billpay|bill ?pay' THEN 'Bank transfer'
    WHEN raw_text ~* 'atm|cash ?wdl|\\mnwd\\M|cash withdrawal' THEN 'Cash'
    WHEN raw_text ~* 'chq|cheque|\\mclg\\M|clearing' THEN 'Cheque'
    ELSE 'Other bank debit'
END"""

BANK_CHANNELS = ["UPI", "Auto-debit", "Bank transfer", "Debit card", "Cash", "Cheque", "Other bank debit"]
CHANNELS = [*CARD_NAMES.values(), "Card (no statement)", *BANK_CHANNELS]
