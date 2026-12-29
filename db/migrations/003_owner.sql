-- Who a transaction belongs to (account / card holder), for dashboard filtering.
-- New rows get it at ingest time (OWNER_NAMES / ACCOUNT_OWNERS from household.json, read by app/config.py).
-- Run: Get-Content db/migrations/003_owner.sql | docker exec -i expense_postgres psql -U expense_user -d expenses_db

ALTER TABLE expenses ADD COLUMN IF NOT EXISTS owner TEXT;
ALTER TABLE credits  ADD COLUMN IF NOT EXISTS owner TEXT;

CREATE INDEX IF NOT EXISTS idx_owner         ON expenses(owner);
CREATE INDEX IF NOT EXISTS idx_credits_owner ON credits(owner);

-- Backfill existing rows from your household.json account_owners, one line per bank, e.g.
--   UPDATE expenses SET owner = 'Alex' WHERE owner IS NULL AND bank_name = 'HDFC';
--   UPDATE credits  SET owner = 'Alex' WHERE owner IS NULL AND bank_name = 'HDFC';
-- (Rows imported after this migration get their owner at ingest time.)
