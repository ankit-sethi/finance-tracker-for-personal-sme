import re
from datetime import datetime

from openai import OpenAI
from sqlalchemy import create_engine, text

from config import OPENAI_KEY, READONLY_DB_URL
from ai.sql_validator import validate_sql
from storage.db import engine as _owner_engine

client = OpenAI(api_key=OPENAI_KEY)

# The agent runs model-written SQL, so it connects as the read-only role when one
# is configured. Every query also runs inside a READ ONLY transaction.
_engine = create_engine(READONLY_DB_URL, pool_size=2, max_overflow=2) if READONLY_DB_URL else _owner_engine

MAX_ROWS = 200

SCHEMA = """
Table: expenses   -- money going out (debits): card spends, UPI payments, bills
  txn_date       TIMESTAMP
  amount         NUMERIC   -- always positive, in INR
  currency       VARCHAR
  merchant       TEXT
  category       TEXT      -- e.g. Food, Shopping, Transport, Bills, Loan, Transfer, Investment, Other
  sub_category   TEXT
  payment_method TEXT      -- e.g. UPI, CREDIT CARD, NEFT, SMS
  bank_name      TEXT      -- e.g. HDFC, SBI, AXIS, AMEX, ONECARD, CITI
  owner          TEXT      -- account or card holder
  loan_id        TEXT      -- set on loan EMI rows (see loans)

Table: credits    -- money coming in: salary, refunds, cashback, transfers received
  txn_date       TIMESTAMP
  amount         NUMERIC   -- always positive, in INR
  currency       VARCHAR
  merchant       TEXT      -- who paid, e.g. employer name or refunding merchant
  category       TEXT
  sub_category   TEXT
  payment_method TEXT
  bank_name      TEXT
  owner          TEXT
  loan_id        TEXT

Table: loans      -- one row per loan
  loan_id TEXT, lender TEXT, product TEXT, sanctioned NUMERIC, rate_pct NUMERIC, emi NUMERIC,
  start_date DATE, outstanding NUMERIC, outstanding_as_of DATE, status TEXT

Views (already exclude Transfer and Investment; income = Income category):
  v_monthly_spend(month, total_spent, txn_count)
  v_category_spend(row_id, category, total_spent, txn_count)
  v_top_merchants(merchant, total_spent, txn_count, avg_amount)
  v_monthly_income_vs_expense(month, expenses, income, net)
"""


def generate_sql(user_query: str):

    today = datetime.now().strftime("%Y-%m-%d")

    prompt = f"""
You are an elite PostgreSQL generator for a personal expense database.

TODAY: {today}

{SCHEMA}

RULES:
- ONLY generate one SELECT query (a WITH ... SELECT is fine)
- NEVER modify data
- Spending, purchases, payments and bills come from expenses
- Income, salary and money received come from credits
- category 'Transfer' (card bill payments, self transfers, loan principal) and 'Investment' (SIPs, property)
  are money moved, not spending: add WHERE COALESCE(category, 'Other') NOT IN ('Transfer', 'Investment')
  unless the user asks about them
- income means credits with category = 'Income' (refunds and other credits are not income)
- Net, savings or income vs spend questions use both tables (or v_monthly_income_vs_expense)
- Use SUM(amount) for totals; amounts are already positive
- Match merchant and category text with ILIKE '%...%'
- Always apply date filters if user implies time
- When listing rows, ORDER BY txn_date DESC and LIMIT 50 unless asked otherwise
- Never select raw_text or embedding
- Return ONLY SQL. No explanation.
"""

    response = client.chat.completions.create(
        model="gpt-4.1-mini",
        messages=[
            {"role": "system", "content": prompt},
            {"role": "user", "content": user_query}
        ],
        temperature=0
    )

    return clean_sql(response.choices[0].message.content.strip())


def clean_sql(query: str) -> str:
    # removes ```sql ... ``` or ``` ... ``` wrappers
    query = re.sub(r"```(?:sql)?", "", query)
    return query.strip().rstrip(";").strip()


def run_sql(sql):
    sql = clean_sql(sql)

    if not validate_sql(sql):
        raise ValueError("Unsafe or invalid query generated")

    with _engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout = '10s'"))
        result = conn.execute(text(sql))
        rows = result.fetchmany(MAX_ROWS)
        conn.rollback()
        return rows


def ask(question):

    sql = generate_sql(question)
    rows = run_sql(sql)

    return {
        "sql": sql,
        "result": rows
    }
