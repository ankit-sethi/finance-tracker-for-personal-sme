-- Category changes made by hand in the dashboard (one transaction each), keyed by the row's source.
-- storage/overrides.py also creates this on first use and mirrors it to category_overrides.csv.
CREATE TABLE IF NOT EXISTS category_overrides (
    source       TEXT PRIMARY KEY,
    table_name   TEXT NOT NULL CHECK (table_name IN ('expenses', 'credits')),
    category     TEXT NOT NULL,
    sub_category TEXT NOT NULL DEFAULT '',
    note         TEXT,
    updated_at   TIMESTAMP NOT NULL DEFAULT NOW()
);
