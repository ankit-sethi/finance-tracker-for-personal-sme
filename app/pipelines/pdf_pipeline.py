import logging
from datetime import date
from pathlib import Path
from config import ACCOUNT_OWNERS
from ingestion.pdf_parser import PDFParser
from normalization.categorizer import Categorizer
from storage.repository import ExpenseRepository, CreditRepository, MappingRepository
from ai.embeddings import build_embedding_text, create_embedding

logger = logging.getLogger(__name__)


def find_password_sidecar(pdf_path: Path) -> Path | None:
    """Return the password sidecar for a PDF: 'x.pdf.password', or
    'x.pdf.password.txt' (Windows Notepad adds a hidden .txt)."""
    for suffix in (".pdf.password", ".pdf.password.txt"):
        sidecar = pdf_path.with_suffix(suffix)
        if sidecar.exists():
            return sidecar
    return None


def run_pdf_pipeline(pdf_path: str, password: str | None = None,
                     skip_between: tuple[date, date] | None = None,
                     embed: bool = True) -> dict:
    """skip_between: inclusive date range to leave out, e.g. the period a yearly
    statement shares with monthly statements that are already imported.
    embed=False saves rows with a NULL embedding; fill them in later with
    admin/backfill_embeddings.py."""
    parser      = PDFParser()
    norm        = Categorizer()
    exp_repo    = ExpenseRepository()
    cred_repo   = CreditRepository()
    db_mappings = MappingRepository().get_all_sorted()

    rows = parser.parse(pdf_path, password=password)
    excluded = 0
    if skip_between:
        start, end = skip_between
        kept = [r for r in rows if not (start <= r["txn_date"].date() <= end)]
        excluded = len(rows) - len(kept)
        rows = kept
        logger.info(f"[PDF PIPELINE] Excluded {excluded} rows dated {start}..{end}")
    if not rows:
        return {"saved_debits": 0, "saved_credits": 0, "skipped": 0, "failed": 0}

    saved_debits = saved_credits = skipped = failed = 0

    for row in rows:
        source   = row["source"]
        txn_type = row.pop("txn_type")
        repo     = exp_repo if txn_type == "debit" else cred_repo

        try:
            if repo.exists(source):
                logger.info(f"[PDF PIPELINE] Skipping duplicate {source}")
                skipped += 1
                continue

            normalized = norm.normalize(row, db_mappings=db_mappings)
            normalized["owner"] = normalized.get("owner") or ACCOUNT_OWNERS.get(normalized.get("bank_name"))
            normalized["embedding"] = create_embedding(build_embedding_text(normalized)) if embed else None
            repo.save(normalized)

            if txn_type == "debit":
                saved_debits += 1
                logger.info(f"[PDF PIPELINE] Saved debit: {normalized['merchant']} ₹{normalized['amount']}")
            else:
                saved_credits += 1
                logger.info(f"[PDF PIPELINE] Saved credit: {normalized['merchant']} ₹{normalized['amount']}")

        except Exception as e:
            logger.error(f"[PDF PIPELINE] Error processing row {source}: {e}")
            failed += 1

    summary = {"saved_debits": saved_debits, "saved_credits": saved_credits, "skipped": skipped, "failed": failed}
    if skip_between:
        summary["excluded_by_date"] = excluded
    logger.info(f"[PDF PIPELINE] Done — {summary}")
    return summary


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Ingest one PDF statement.")
    ap.add_argument("path")
    ap.add_argument("password", nargs="?", help="defaults to the .pdf.password sidecar, if any")
    ap.add_argument("--skip-between", nargs=2, metavar=("START", "END"), type=date.fromisoformat,
                    help="leave out rows dated START..END inclusive (YYYY-MM-DD)")
    ap.add_argument("--no-embed", action="store_true",
                    help="skip OpenAI embeddings (backfill later with admin/backfill_embeddings.py)")
    ap.add_argument("--no-reclassify", action="store_true",
                    help="skip re-deriving categories / loan splits afterwards (pipelines/post_ingest.py)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO)
    password = args.password
    if password is None and (sidecar := find_password_sidecar(Path(args.path))):
        password = sidecar.read_text().strip()
    print(run_pdf_pipeline(args.path, password=password,
                           skip_between=tuple(args.skip_between) if args.skip_between else None,
                           embed=not args.no_embed))
    if not args.no_reclassify:
        from pipelines.post_ingest import reclassify, print_summary
        print_summary(reclassify())
