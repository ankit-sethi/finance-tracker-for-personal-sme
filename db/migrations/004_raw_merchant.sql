-- Original merchant name as parsed from the statement. Mappings rename `merchant`
-- (clean_name), so matching always uses raw_merchant — otherwise a renamed row can be
-- re-matched by a different mapping on the next `apply`.
-- Run: Get-Content db/migrations/004_raw_merchant.sql | docker exec -i expense_postgres psql -U expense_user -d expenses_db
-- Then backfill existing rows: python app/admin/backfill_raw_merchant.py

ALTER TABLE expenses ADD COLUMN IF NOT EXISTS raw_merchant TEXT;
ALTER TABLE credits  ADD COLUMN IF NOT EXISTS raw_merchant TEXT;
