-- Transaction rules defined in the dashboard (conditions → category label), and the rows each
-- rule changed with their previous label so a rule can be edited or removed cleanly.
-- storage/user_rules.py also creates these on first use and mirrors rules to user_rules.json.
CREATE TABLE IF NOT EXISTS user_rules (
    id            SERIAL PRIMARY KEY,
    name          TEXT NOT NULL,
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    position      INTEGER NOT NULL DEFAULT 0,
    conditions    JSONB NOT NULL,
    category      TEXT NOT NULL,
    sub_category  TEXT NOT NULL DEFAULT '',
    merchant_name TEXT,
    created_at    TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS user_rule_hits (
    table_name        TEXT NOT NULL CHECK (table_name IN ('expenses', 'credits')),
    source            TEXT NOT NULL,
    rule_id           INTEGER NOT NULL,
    prev_merchant     TEXT,
    prev_category     TEXT,
    prev_sub_category TEXT,
    applied_at        TIMESTAMP NOT NULL DEFAULT NOW(),
    PRIMARY KEY (table_name, source)
);
