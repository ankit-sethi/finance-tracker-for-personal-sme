# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Project Does

A personal expense tracking AI system that ingests bank transaction emails from Gmail and PDF bank statements, parses/categorizes them using a priority-ordered merchant mapping table, stores them in PostgreSQL with vector embeddings, and exposes querying via FastAPI, a Telegram bot, and a CLI. Natural language queries are routed either to an LLM-generated SQL agent or a pgvector semantic search.

Supported PDF formats: HDFC Credit Card (current + pre-2025 monthly layouts, Year End Statement), Axis Bank Credit Card, HDFC savings account (3 layouts), SBI e-statement, Axis Bank savings, Citibank savings (word-position parser), Amex Credit Card, OneCard (Federal Bank). Every bank parser checks each row against the running balance.

## Commands

```bash
# Infrastructure
docker-compose up -d                                          # start PostgreSQL 16 + pgvector

# Running the app
python app/main.py                                            # run Gmail ingestion pipeline once (interactive sign-in if needed)
python app/run_daily.py                                       # scheduled ingestion: no browser, logs/ingest-*.log, exit 1 on failure
python app/smoke_test.py                                      # go-live checks (config, DB, read-only role, SQL guard, parser)
.\scripts\db_apply.ps1                                        # apply migrations + views to an existing DB (idempotent)
.\scripts\register_tasks.ps1                                  # register log-on, daily ingest and backup scheduled tasks
uvicorn app.main_nlp_interface:app --host 127.0.0.1 --port 8000  # start FastAPI query server (localhost only: dashboard has no login)
python app/telegram_bot.py                                    # start Telegram bot (polling)
python app/watcher.py                                         # watch inbox/ folder and auto-import dropped PDFs
python app/test_query_CLI.py                                  # interactive CLI query REPL

# Tests (run individually, no test runner configured)
python app/test_db.py
python app/test_embeddings.py
python app/test_ingestion.py
python app/test_pipeline.py

# Admin / DB
python app/admin/db_reset.py                                                          # truncate or drop expenses table
docker exec -i expense_postgres psql -U expense_user -d expenses_db < db/views.sql   # apply Power BI dashboard views
python app/admin/docker_reset.py                                                      # stop containers, remove volumes, recreate
Get-Content db/migrations/001_merchant_mappings.sql | docker exec -i expense_postgres psql -U expense_user -d expenses_db  # run migration

# Merchant mappings
python app/admin/manage_mappings.py quality        # data quality report
python app/admin/manage_mappings.py list           # list all mappings
python app/admin/manage_mappings.py import         # import from merchant_mappings.csv
python app/admin/manage_mappings.py apply          # bulk-apply mappings to existing DB rows
python app/admin/manage_mappings.py review         # interactive review of unknown/uncategorised rows
python app/admin/manage_mappings.py clean-existing # re-clean all existing merchant names
python app/admin/manage_mappings.py import merchant_review.csv  # import the (gitignored) personal review sheet
python app/admin/build_merchant_review.py         # final merchant -> category list (+ kNN/AI suggestions) -> merchant_categories_final.csv
python app/admin/apply_category_rules.py [--dry-run] [--ride-max 500]
python app/admin/split_loan_emis.py [--dry-run]    # split EMIs into principal + interest per loans.csv (run after apply + rules)
python app/pipelines/post_ingest.py                # apply → rules → loan split → apply → rules + reconcile (runs automatically after every import)
python app/admin/cashflow_report.py [--owner <name>] [--attention] [--create-view]   # money in / money out per year; rows needing a label; v_flows view
Get-Content db/migrations/005_loans.sql | docker exec -i expense_postgres psql -U expense_user -d expenses_db   # loans tables  # IMPS → Bank Transfer; one-time UPI payee → Rapido (run after apply)

# SMS staging
python app/admin/manage_sms.py stats              # count staged SMS rows by status
python app/admin/manage_sms.py review             # interactive approve/reject loop
python app/admin/manage_sms.py list [--status]    # list rows by status
python app/admin/manage_sms.py approve <id>       # approve a specific row
python app/admin/manage_sms.py reject <id>        # reject a specific row

# Owner column migration (who a row belongs to — see ACCOUNT_OWNERS in app/config.py)
Get-Content db/migrations/003_owner.sql | docker exec -i expense_postgres psql -U expense_user -d expenses_db

# raw_merchant migration + backfill (original parsed merchant name; mappings match on it)
Get-Content db/migrations/004_raw_merchant.sql | docker exec -i expense_postgres psql -U expense_user -d expenses_db
python app/admin/backfill_raw_merchant.py          # re-parse inbox/processed PDFs to fill raw_merchant

# SMS migration
Get-Content db/migrations/002_sms_staging.sql | docker exec -i expense_postgres psql -U expense_user -d expenses_db
```

## Architecture

Data flows in two directions: **ingestion** and **query**.

**Ingestion path:**
```
Gmail API → ingestion/gmail_client.py
          → parsing/transaction_parser.py   (regex: amount, merchant, date; requires score ≥ 2)
          → normalization/categorizer.py    (keyword dict → category)
          → ai/embeddings.py                (OpenAI text-embedding-3-small, 1536-dim)
          → storage/repository.py           (saves Expense row + vector to PostgreSQL)
```
Orchestrated by `pipelines/expense_pipeline.py`, triggered via `app/main.py`.

**Query path** — each interface routes differently:
```
CLI (test_query_CLI.py) → ai/query_router.py
                        ├─ numeric keywords → ai/sql_agent.py     (GPT-4.1-mini: NL → SQL)
                        │                   → ai/sql_validator.py  (blocks non-SELECT statements)
                        └─ other           → ai/semantic_search.py (pgvector cosine similarity)

FastAPI GET /query      → ai/sql_agent.py directly (validator applied; no semantic search branch)
Telegram text messages  → ai/sql_agent.py (validator + read-only role); keyword total as fallback
```

**FastAPI endpoints (`app/main_nlp_interface.py`):**
- `GET /query?q=...` — NL → SQL query
- `GET /dashboard` — browser Chart.js dashboard (`app/templates/dashboard.html`): 4 pages (Income / Expenses / Net & cash flow / Transactions) sharing one filter bar (dates, merchant, and multi-select type, account, bank, person, category; include transfers); filters live in the URL query string, multi-values comma-separated (`bank=HDFC,SBI`). Net page has a Sankey (chartjs-chart-sankey) of money in → uses
- `GET /dashboard/api/meta|summary|transactions|loans|cashflow|cashflow/yearly|income|net|rules` — filtered JSON behind the dashboard (`app/dashboard_api.py`); `income` = earned income by source (Income category) + investment proceeds; `net` = cash-flow statement + income by source + spend by category + monthly

**Money in / money out:** every row falls in exactly one flow bucket (`FLOWS` in `normalization/taxonomy.py`): income, borrowed, deposits back, redeemed, refunds & other credits; spending (incl. loan interest and `Card Spend / No Statement`), invested, principal, deposits paid, cash. Transfers between accounts (own & household / family & others) are reported net. `storage/cashflow.py` builds the statement and `reconcile()` checks buckets sum to the table totals. Income KPI = `Income` category only. Every import path (PDF CLI, watcher, `/ingest`, `/upload`, Gmail `main.py`, SMS approve) runs `pipelines/post_ingest.reclassify()`.
- `GET /dashboard/data` — JSON from the 4 Power BI views
- `POST /ingest` — scan `inbox/` and ingest all PDFs; per-file status/error report
- `POST /upload` — multipart PDF upload from the dashboard (optional `password` form field); same per-file report

## Key Files

| File | Role |
|------|------|
| `app/config.py` | All env vars (`DB_*`, `OPENAI_API_KEY`, `TELEGRAM_BOT_TOKEN`) |
| `db/init.sql` | PostgreSQL schema — `expenses` + `credits` tables with pgvector index |
| `db/views.sql` | Pre-aggregated views for Power BI dashboard |
| `db/migrations/001_merchant_mappings.sql` | `merchant_mappings` table + auto-update trigger |
| `merchant_mappings.csv` | Seed file for merchant mappings — edit here, then run `import` |
| `app/admin/manage_mappings.py` | CLI for data quality, mapping management, review workflow |
| `app/parsing/parse_utils.py` | Shared `clean_merchant_name()`, `clean_vpa()`, `parse_amount()`, `parse_date()` |
| `docker-compose.yml` | PostgreSQL 16 with pgvector, volume, credentials |
| `credentials.json` | Gmail OAuth2 client secrets (not committed, user-provided) |
| `.env` | Runtime secrets (not committed) |

## Environment Variables Required

```
DB_USER, DB_PASSWORD, DB_HOST, DB_PORT, DB_NAME
DB_READONLY_USER, DB_READONLY_PASSWORD   # SELECT-only login used by the SQL agent
OPENAI_API_KEY
TELEGRAM_BOT_TOKEN
TELEGRAM_ALLOWED_CHAT_IDS                # comma-separated Telegram user IDs; empty = refuse everyone
```
`docker-compose.yml` reads the same `.env`. Never write a real password in a tracked file.
Gmail auth also requires `credentials.json` (OAuth2) and will generate `token.json` on first run.

## Data Model

```python
Expense(
    id: UUID,
    txn_date: TIMESTAMP,
    amount: NUMERIC(12,2),
    currency: VARCHAR,       # default 'INR'
    merchant: TEXT,
    category: TEXT,
    payment_method: TEXT,
    bank_name: TEXT,
    source: TEXT,
    raw_text: TEXT,
    embedding: Vector(1536), # pgvector
    created_at: TIMESTAMP
)
```

## Query Routing Logic

Keywords that trigger **SQL Agent**: `how much`, `total`, `sum`, `spent`, `count`, `average`, `monthly`, `last month`, `this year`.
Everything else goes to **semantic search** via embedding similarity.

SQL safety: `ai/sql_validator.py` allows only `SELECT` — blocks `DELETE`, `DROP`, `INSERT`, `UPDATE`, `ALTER`, `TRUNCATE`.

## Changelog

### 2026-12-28
- Transaction rules (`storage/user_rules.py`, `007_user_rules.sql`): conditions (person, bank, payment channel, amount ≥ / <, dates, words in / not in, only-unlabelled) → category / sub-category / merchant name; run after built-in rules, before overrides; first rule wins; `user_rule_hits` keeps each row's previous label so pause / edit / delete restore exactly; mirrored to gitignored `user_rules.json` (the config — reclassify syncs the table to it; `user_rules.example.json` ships). Dashboard: header "Rules" button, Transactions "＋ New rule" (starts from current filters), ✎ dialog "Make a rule…" and "Labelled by rule"; live preview. API: `GET/POST /dashboard/api/rules`, `POST /rules/preview`, `PUT/DELETE /rules/{id}`, `POST /rules/{id}/enabled`. The per-account ride rule (`RIDE_ANY_PAYEE`) moved out of code into a user rule
- `storage/channels.py`: payment-channel SQL shared by dashboard and rules; "ach" must be a whole word (UPI payees like SACHIN were read as auto-debits)
- HDFC savings: UPI AutoPay narrations ("UPI-AUTOPAY-SPOTIFYINDIALLP-…") take the merchant after AUTOPAY (`_hdfc_account_payee`); existing rows backfilled; Apple AutoPay mappings; Rapido rule skips AutoPay; `manage_mappings.py` prints UTF-8 (the Windows console counted every "→" line as an import error)
- Rapido rule: `RIDE_ANY_PAYEE` accounts (one household member's bank) — every uncategorised UPI debit under ₹500 is a ride, repeat and business-looking payees included; UPI AutoPay excluded; dashboard overrides still win
- Loans: optional `outstanding` / `outstanding_as_of` columns in `loans.csv` — a balance from the lender's app or statement; later draws added, later principal subtracted (`outstanding_of`); dashboard shows the limit as Borrowed with "drawn in total" when re-draws exceed it
- Income page: Top payers (now top 50) and By date tables sort by any column, server-side before the cut (`payer_sort/payer_dir`, `credit_sort/credit_dir` on `/dashboard/api/income`); fixed the income query clashing with the new `source` column (HTTP 500); sort `Query()` params are now factories — a shared `Query` object binds to the first parameter name it serves, so `merchant_dir` was silently ignored
- Card vs bank: `_PAID_VIA` in `dashboard_api.py` (each card, card with no statement, UPI / auto-debit / bank transfer / debit card / cash / cheque from narrations); Account filter is now "Paid with" (card includes Card Spend stand-ins); Expenses page: Paid-by-card KPI, How you paid, Card vs bank by month; Transactions show how each row was paid
- Amex parser rewritten: dates without a space ("November17"), "CR" refunds, payments, EMI principal / interest+GST / conversion credits / accelerated plans, info-only plan summaries skipped, identical lines kept; every statement reconciles to its summary box (New Debits / New Credits)
- Rule 7: bank debit whose exact amount arrives as a card payment within 3 days → Transfer / Card Payment (CRED, CheQ, Google Pay bill payments)
- Rule 8: card line starting with a bank / gateway prefix (AXIS BANK*, Paytm, Razorpay*, PayU*) re-matched on the merchant part
- Rule 5: Amex payments that never arrive on a statement in the data count as Card Spend / No Statement (`STRICT_MATCH`)
- Dashboard: sortable Top merchants (`/dashboard/api/merchants`); recategorise dialog; HDFC home-loan prepayments (`hdfcltd`) linked to the loan

### 2026-12-27
- Recategorise from the dashboard (Transactions ✎): one transaction → `category_overrides` table (`006_category_overrides.sql`, mirrored to gitignored `category_overrides.csv`; `apply` skips them, `run_rules()` re-asserts them, reclassify reloads the CSV); whole merchant → exact mapping priority 30 + `personal_mappings.csv`; loan rows locked (`storage/overrides.py`, `POST /dashboard/api/recategorise`)
- Dashboard: Income / Expenses / Net & cash flow pages; multi-select filters; Sankey of money in → uses; `/dashboard/api/income` and `/net`
- OneCard parser: older "One Credit Card Statement" header; refunds (negative cashback) → credits; EMI conversion lines skipped; EMI interest + GST and Fees & Charges rows → Bills / Finance Charges; identical same-day lines kept; all statements reconcile to the summary box
- Money in / money out framework: `FLOWS` buckets (taxonomy), `storage/cashflow.py`, `/dashboard/api/cashflow` + `/cashflow/yearly`, dashboard Cash flow card + year table, `admin/cashflow_report.py`, `v_flows` view; `pipelines/post_ingest.py` reclassifies after every import
- Income = `Income` category only; `Transfer / Security Deposit` (refundable deposits are money moved); `Card Spend / No Statement` (rule 5: card bill paid for a month with no card statement); rule 6: bank-name keyword on a credit → `Transfer / Other`
- `apply_category_rules.run_rules()` and `split_loan_emis.run_split()` callable as functions; `apply` leaves `Card Spend` rows to rule 5
- `personal_mappings.csv` (gitignored) for own-account numbers
- Loans: `loans.csv` (gitignored config) + `005_loans.sql` (`loans`, `loan_ledger`, `loan_id` on rows); `admin/split_loan_emis.py` splits each EMI into Transfer/Loan Principal + Loan/Interest (sum unchanged) from SBI loan ledgers, Axis statement cumulative interest, HDFC certificates/prepayment anchors, Bajaj flexi interest-only debits; disbursals → Transfer/Loan Disbursal; `apply` skips loan-linked rows; dashboard Overview shows EMIs paid + Loans table (`/dashboard/api/loans`)
- `normalization/taxonomy.py` — canonical categories (Plaid PFC-based); `canonical()` normalises free-form entries at import, ingest and apply; Transfer + Investment are excluded from spend/income (dashboard, views, SQL agent, Telegram)
- Matching: spaceless patterns also match spaced merchant names (letters+digits only), e.g. `googleindiadigital` -> "Google India Digital"
- Rule 4: Axis card MCC-style labels (RESTAURANTS, FUEL, …) categorise still-uncategorised Axis card rows
- ~170 Indian brand/keyword mappings; `admin/build_merchant_review.py` builds one row per merchant with source + pgvector nearest-neighbour and gpt-4.1-mini suggestions (cached in `merchant_vectors`); importer skips rows equal to `current_category`
- Bank parsers: SBI consolidated e-statement (savings sections only; loan sections skipped), HDFC savings 2018 (table) and 2025 (text) layouts, Axis savings (sign-less overdrawn balances handled), Citibank savings (amounts classified by column x-position; balance printed once a day); shared `_bank_payee()` for UPI/IMPS/NEFT/RTGS narrations
- Rules: IMPS rule now only tags `IMPSP2P…` fee rows and ₹1 verifications; Rapido rule limited to HDFC/Axis person-to-person UPI from 2024-01-01 (`--ride-from`)
- Mappings: bank-side card payments, SBI/Axis/Bajaj loan EMIs, salary/PF credits, brokerage transfers

### 2026-12-26
- Parsers: HDFC CC legacy layout (2018–mid 2025, Regalia/MoneyBack), HDFC CC current layout (text-based, replaces table parsing), Axis Bank credit card; all validated against statement totals
- Owner detection: `detect_owner()` tags rows with the holder named first on the statement (`OWNER_NAMES` in config); `ACCOUNT_OWNERS` is the fallback
- Card EMI mappings: conversion credit + principal instalments → Transfer; EMI interest/fees/GST → Bills / Finance Charges
- `raw_merchant` column (`004_raw_merchant.sql`): mappings and rules match the statement's original name, so renaming via `clean_name` can't cause re-matching by another mapping
- Mapping semantics: `clean_name` `*` keeps the merchant's name (keyword mappings); short brand patterns (≤4 chars) must start a word; built-in fallback map uses whole-word (≤2) / word-start (3–4) matching; review CSV `match` column `exact` → `=pattern`
- Keyword + dividend mappings in `merchant_mappings.csv` (negative priority, below brands and personal mappings); interest rule by account in `apply_category_rules.py`
- Mappings: `=pattern` matches the exact merchant name only; `apply` now uses the same first-match-by-priority logic as ingest (`find_mapping()` in `categorizer.py`) instead of one UPDATE per pattern
- `admin/apply_category_rules.py` — IMPS → Transfer / Bank Transfer (explicit mappings win); one-time UPI debits ≤ ₹500 to person-named payees → Rapido / Transport / Ride Hailing
- Dashboard rebuilt as 3 pages with shared filters; `app/dashboard_api.py`; `owner` column (`003_owner.sql`, `ACCOUNT_OWNERS` in config)
- `pdf_parser.py` — text-based parsers for HDFC savings account statements (debit/credit from closing-balance delta) and HDFC credit card Year End Statements (multi-card, keeps repeated identical txns)
- `Transfer` category — card bill payments and household self transfers tagged via `merchant_mappings.csv`; excluded from `db/views.sql`, SQL agent totals and Telegram totals
- `pdf_pipeline.py` — `find_password_sidecar()` accepts `.pdf.password` and `.pdf.password.txt`; CLI gains `--skip-between START END` and `--no-embed`
- `admin/backfill_embeddings.py` — fill NULL embeddings after a `--no-embed` import
- `config.py` — DB URL pins `postgresql+psycopg2://` (SQLAlchemy 2.1 defaults to psycopg v3)
- `merchant_mappings.csv` — fixed quoted comment lines that made `import` read the wrong header and import nothing

### 2026-04-05
- Amex Credit Card PDF parser (`pdf_parser.py`) — plain-text format, year-boundary handling, skip finance/GST lines
- Merchant mapping system — `merchant_mappings` table, `MappingRepository`, `apply_mappings_to_db()`, `merchant_mappings.csv`
- `parsing/parse_utils.py` — shared `clean_merchant_name()` (13-step) and `clean_vpa()` utilities
- Data quality CLI (`admin/manage_mappings.py`): `quality`, `review`, `import`, `apply`, `clean-existing`
- Telegram commands: `/quality`, `/review`, `/listmaps`, `/applymap`, `/addmap`
- `storage/db.py` — `get_db()` context manager; all repository methods migrated away from manual `try/finally`
- `normalization/categorizer.py` — `matched` flag replaces `category == "Other"` sentinel
- `admin/manage_mappings.py` — `_NOISE` and `TABLE_MODELS` as module-level constants; filter logic de-duplicated

### 2026-04-04
- `app/watcher.py` — watchdog inbox hot-folder; processed → `inbox/processed/`, failed → `inbox/failed/`
- `db/views.sql` — 4 Power BI views: `v_monthly_spend`, `v_category_spend`, `v_top_merchants`, `v_monthly_income_vs_expense`
