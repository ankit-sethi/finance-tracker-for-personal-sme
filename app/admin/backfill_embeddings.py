"""
Fill in embeddings for expenses/credits rows saved without one
(e.g. ingested with `pdf_pipeline --no-embed` while the OpenAI API was unavailable).

Usage:
    python app/admin/backfill_embeddings.py            # backfill all NULL embeddings
    python app/admin/backfill_embeddings.py --limit 50 # only the first 50 rows per table
"""
import sys
import os
import argparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from storage.db import get_db
from storage.models import Expense, Credit
from ai.embeddings import build_embedding_text, create_embedding


def backfill(model, limit: int | None) -> tuple[int, int]:
    done = failed = 0
    with get_db() as db:
        query = db.query(model).filter(model.embedding.is_(None)).order_by(model.txn_date)
        if limit:
            query = query.limit(limit)
        for row in query.all():
            txn = {
                "merchant":       row.merchant,
                "category":       row.category,
                "payment_method": row.payment_method,
                "raw_text":       row.raw_text,
            }
            try:
                row.embedding = create_embedding(build_embedding_text(txn))
                db.commit()
                done += 1
            except Exception as e:
                db.rollback()
                failed += 1
                print(f"  [ERR] {model.__name__} {row.id}: {e}")
                if "insufficient_quota" in str(e) or "credit_balance" in str(e):
                    print("  OpenAI credits exhausted — stopping.")
                    break
    return done, failed


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Backfill missing embeddings.")
    ap.add_argument("--limit", type=int, help="max rows per table")
    args = ap.parse_args()

    for model in (Expense, Credit):
        done, failed = backfill(model, args.limit)
        print(f"{model.__name__}: embedded {done}, failed {failed}")
