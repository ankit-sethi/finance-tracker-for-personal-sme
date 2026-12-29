import logging
from typing import Generic, Type, TypeVar
from sqlalchemy.dialects.postgresql import insert as pg_insert
from storage.db import SessionLocal, get_db
from storage.models import Expense, Credit, MerchantMapping, SmsStaging

logger = logging.getLogger(__name__)

T = TypeVar("T")


class BaseRepository(Generic[T]):

    def __init__(self, model: Type[T]):
        self._model = model

    def exists(self, source_id: str) -> bool:
        with get_db() as db:
            return db.query(self._model).filter(self._model.source == source_id).first() is not None

    def save(self, txn: dict):
        with get_db() as db:
            try:
                db.add(self._model(**txn))
                db.commit()
            except Exception as e:
                db.rollback()
                logger.error(f"[REPO] Failed to save {self._model.__name__}: {e}")
                raise


class ExpenseRepository(BaseRepository[Expense]):
    def __init__(self):
        super().__init__(Expense)


class CreditRepository(BaseRepository[Credit]):
    def __init__(self):
        super().__init__(Credit)


class MappingRepository:

    def get_all_sorted(self) -> list:
        with get_db() as db:
            return (
                db.query(MerchantMapping)
                .order_by(MerchantMapping.priority.desc(), MerchantMapping.id.asc())
                .all()
            )

    def get_by_pattern(self, raw_pattern: str):
        with get_db() as db:
            return db.query(MerchantMapping).filter(
                MerchantMapping.raw_pattern == raw_pattern.lower().strip()
            ).first()

    def upsert(self, raw_pattern: str, clean_name: str, category: str,
               sub_category: str = "", priority: int = 0):
        with get_db() as db:
            try:
                stmt = pg_insert(MerchantMapping).values(
                    raw_pattern=raw_pattern.lower().strip(),
                    clean_name=clean_name.strip(),
                    category=category.strip(),
                    sub_category=sub_category.strip(),
                    priority=priority,
                ).on_conflict_do_update(
                    index_elements=["raw_pattern"],
                    set_=dict(
                        clean_name=clean_name.strip(),
                        category=category.strip(),
                        sub_category=sub_category.strip(),
                        priority=priority,
                    )
                )
                db.execute(stmt)
                db.commit()
            except Exception as e:
                db.rollback()
                logger.error(f"[MAPPING REPO] upsert failed: {e}")
                raise

    def delete_by_pattern(self, raw_pattern: str) -> bool:
        with get_db() as db:
            try:
                row = db.query(MerchantMapping).filter(
                    MerchantMapping.raw_pattern == raw_pattern.lower().strip()
                ).first()
                if not row:
                    return False
                db.delete(row)
                db.commit()
                return True
            except Exception as e:
                db.rollback()
                logger.error(f"[MAPPING REPO] delete failed: {e}")
                raise


class SmsStagingRepository:

    def save(self, row: dict) -> tuple[SmsStaging, bool]:
        """
        Insert a parsed SMS row into sms_staging.
        Checks for:
          1. Duplicate staging (same source already staged) → skips silently.
          2. Duplicate in expenses/credits (same amount+bank+date ±1 day) → status='duplicate'.
        Returns (saved_row, was_new).
        """
        from datetime import timedelta
        with get_db() as db:
            # 1. Already staged?
            existing = db.query(SmsStaging).filter(SmsStaging.source == row["source"]).first()
            if existing:
                return existing, False

            # 2. Cross-channel dedup
            status      = "pending"
            duplicate_of = None
            if row.get("parsed_amount") and row.get("parsed_bank") and row.get("parsed_date"):
                date      = row["parsed_date"]
                match_exp = db.query(Expense.source).filter(
                    Expense.amount   == row["parsed_amount"],
                    Expense.bank_name.ilike(row["parsed_bank"]),
                    Expense.txn_date >= date - timedelta(days=1),
                    Expense.txn_date <= date + timedelta(days=1),
                ).first()
                if not match_exp:
                    match_exp = db.query(Credit.source).filter(
                        Credit.amount   == row["parsed_amount"],
                        Credit.bank_name.ilike(row["parsed_bank"]),
                        Credit.txn_date >= date - timedelta(days=1),
                        Credit.txn_date <= date + timedelta(days=1),
                    ).first()
                if match_exp:
                    status       = "duplicate"
                    duplicate_of = match_exp[0]

            obj = SmsStaging(
                raw_sms         = row["raw_sms"],
                sender          = row.get("sender"),
                received_at     = row.get("received_at"),
                parsed_amount   = row.get("parsed_amount"),
                parsed_merchant = row.get("parsed_merchant"),
                parsed_date     = row.get("parsed_date"),
                parsed_bank     = row.get("parsed_bank"),
                txn_type        = row.get("txn_type"),
                source          = row["source"],
                status          = status,
                duplicate_of    = duplicate_of,
            )
            db.add(obj)
            db.commit()
            db.refresh(obj)
            return obj, True

    def get_by_status(self, status: str, limit: int = 50, offset: int = 0) -> list:
        with get_db() as db:
            return (
                db.query(SmsStaging)
                .filter(SmsStaging.status == status)
                .order_by(SmsStaging.received_at.desc())
                .offset(offset).limit(limit)
                .all()
            )

    def count_by_status(self) -> dict:
        with get_db() as db:
            from sqlalchemy import func as sqlfunc
            rows = (
                db.query(SmsStaging.status, sqlfunc.count(SmsStaging.id))
                .group_by(SmsStaging.status)
                .all()
            )
            return {status: count for status, count in rows}

    def get_by_id(self, row_id: int) -> SmsStaging | None:
        with get_db() as db:
            return db.query(SmsStaging).filter(SmsStaging.id == row_id).first()

    def approve(self, row_id: int, db_mappings: list) -> dict | None:
        """
        Promote a staged SMS to expenses or credits.
        Returns the saved transaction dict or None if row not found / already processed.
        """
        from normalization.categorizer import Categorizer
        from ai.embeddings import build_embedding_text, create_embedding
        from datetime import datetime

        with get_db() as db:
            row = db.query(SmsStaging).filter(SmsStaging.id == row_id).first()
            if not row or row.status != "pending":
                return None

            txn = {
                "txn_date":       datetime.combine(row.parsed_date, datetime.min.time()) if row.parsed_date else row.received_at,
                "amount":         row.parsed_amount,
                "merchant":       row.parsed_merchant or "Unknown",
                "payment_method": "SMS",
                "bank_name":      row.parsed_bank or "",
                "source":         row.source,
                "raw_text":       row.raw_sms,
                "currency":       "INR",
            }
            txn = Categorizer().normalize(txn, db_mappings=db_mappings)
            emb_text = build_embedding_text(txn)
            txn["embedding"] = create_embedding(emb_text)

            if row.txn_type == "credit":
                saved = Credit(**txn)
                db.add(saved)
                db.flush()
                row.status    = "approved"
                row.credit_id = saved.id
            else:
                saved = Expense(**txn)
                db.add(saved)
                db.flush()
                row.status     = "approved"
                row.expense_id = saved.id

            db.commit()
            return txn

    def reject(self, row_id: int) -> bool:
        with get_db() as db:
            row = db.query(SmsStaging).filter(SmsStaging.id == row_id).first()
            if not row or row.status != "pending":
                return False
            row.status = "rejected"
            db.commit()
            return True


def apply_mappings_to_db(mappings: list, db) -> dict:
    """
    Bulk-apply merchant mappings to existing expenses and credits rows.
    Caller must pass mappings sorted by priority DESC.
    Returns {"total_expenses": N, "total_credits": M, "details": [...]}
    """
    # Each row gets the first matching mapping by priority — the same rule as
    # Categorizer at ingest. (Running one UPDATE per pattern let a later,
    # lower-priority pattern overwrite a higher one, e.g. 'swiggy' over
    # 'swiggy instamart'.) Rows that already match are left untouched.
    from normalization.categorizer import find_mapping, KEEP_NAME
    from normalization.taxonomy import canonical
    from storage.overrides import override_sources

    manual = override_sources(db)        # changed by hand in the dashboard — never re-mapped

    counts = {m.raw_pattern: {"expenses": 0, "credits": 0} for m in mappings}
    for model, key in ((Expense, "expenses"), (Credit, "credits")):
        # Loan-linked rows are owned by split_loan_emis.py (principal / interest split), and
        # "Card Spend" rows by apply_category_rules.py (card bill with no statement in the data)
        for row in db.query(model).filter(model.merchant.isnot(None), model.loan_id.is_(None),
                                          model.category.is_distinct_from("Card Spend")).all():
            if row.source in manual:
                continue
            raw = row.raw_merchant or row.merchant
            m = find_mapping(raw, mappings)
            if not m:
                continue
            name = raw if m.clean_name == KEEP_NAME else m.clean_name
            new = (name, *canonical(m.category, m.sub_category))
            if (row.merchant, row.category, row.sub_category) != new:
                row.merchant, row.category, row.sub_category = new
                counts[m.raw_pattern][key] += 1

    details = [{"pattern": p, **c} for p, c in counts.items()]
    return {
        "total_expenses": sum(d["expenses"] for d in details),
        "total_credits":  sum(d["credits"] for d in details),
        "details":        details,
    }
