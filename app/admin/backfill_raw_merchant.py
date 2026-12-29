"""
Fill expenses/credits.raw_merchant (the merchant name as parsed from the statement)
for rows ingested before that column existed, by re-parsing the archived PDFs and
matching rows on their deterministic `source` id. Rows with no match get their
current merchant as a best effort.

Usage:
    python app/admin/backfill_raw_merchant.py                    # PDFs in inbox/processed
    python app/admin/backfill_raw_merchant.py --dir some/folder
"""
import sys
import os
import argparse
import logging
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from storage.db import get_db
from storage.models import Expense, Credit
from ingestion.pdf_parser import PDFParser
from pipelines.pdf_pipeline import find_password_sidecar

DEFAULT_DIR = Path(__file__).resolve().parents[2] / "inbox" / "processed"


def parsed_names(folder: Path) -> dict[str, str]:
    """source id -> parsed merchant, for every PDF in folder."""
    sidecar_passwords = [p.read_text().strip() for p in folder.glob("*.password*")]
    names = {}
    for pdf in sorted(folder.glob("*.pdf")):
        own = find_password_sidecar(pdf)
        candidates = [own.read_text().strip()] if own else [None] + sidecar_passwords
        for pw in candidates:
            try:
                rows = PDFParser().parse(str(pdf), password=pw)
                break
            except ValueError:
                continue
        else:
            print(f"  [SKIP] {pdf.name}: no working password")
            continue
        for r in rows:
            names[r["source"]] = r["merchant"]
        print(f"  {pdf.name}: {len(rows)} rows")
    return names


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Backfill raw_merchant from archived PDFs.")
    ap.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    args = ap.parse_args()
    logging.disable(logging.WARNING)

    names = parsed_names(args.dir)
    with get_db() as db:
        for model in (Expense, Credit):
            matched = fallback = 0
            for row in db.query(model).filter(model.raw_merchant.is_(None)):
                if row.source in names:
                    row.raw_merchant = names[row.source]; matched += 1
                else:
                    row.raw_merchant = row.merchant; fallback += 1
            print(f"{model.__name__}: {matched} from PDFs, {fallback} kept current merchant")
        db.commit()
