-- Loans: borrowed money is not income and principal repaid is not spending; only
-- interest and charges are a cost. split_loan_emis.py fills these tables from the loan
-- documents and splits each EMI row into principal + interest.
-- Run: Get-Content db/migrations/005_loans.sql | docker exec -i expense_postgres psql -U expense_user -d expenses_db

CREATE TABLE IF NOT EXISTS loans (
    loan_id            TEXT PRIMARY KEY,
    lender             TEXT NOT NULL,
    product            TEXT,
    owners             TEXT,
    sanctioned         NUMERIC(14,2),
    rate_pct           NUMERIC(6,3),
    emi                NUMERIC(12,2),
    start_date         DATE,
    split_method       TEXT,              -- ledger | schedule | certificates | flexi | estimate
    outstanding        NUMERIC(14,2),     -- latest known principal outstanding
    outstanding_as_of  DATE,
    status             TEXT,
    notes              TEXT,
    updated_at         TIMESTAMP DEFAULT NOW()
);

-- Interest / payment / balance entries taken from loan documents (not bank statements)
CREATE TABLE IF NOT EXISTS loan_ledger (
    id        SERIAL PRIMARY KEY,
    loan_id   TEXT REFERENCES loans(loan_id) ON DELETE CASCADE,
    entry_date DATE NOT NULL,
    kind      TEXT NOT NULL,              -- interest | payment | principal | disbursal | charge | balance
    amount    NUMERIC(14,2),
    balance   NUMERIC(14,2),
    source    TEXT,
    UNIQUE (loan_id, entry_date, kind, amount, source)
);

ALTER TABLE expenses ADD COLUMN IF NOT EXISTS loan_id TEXT;
ALTER TABLE credits  ADD COLUMN IF NOT EXISTS loan_id TEXT;
CREATE INDEX IF NOT EXISTS idx_expenses_loan ON expenses(loan_id);
CREATE INDEX IF NOT EXISTS idx_credits_loan  ON credits(loan_id);
