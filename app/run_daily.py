"""Daily Gmail ingestion, meant for Windows Task Scheduler (scripts/register_tasks.ps1).

Runs the Gmail pipeline once without opening a browser, writes
logs/ingest-YYYY-MM-DD.log, and exits with code 1 on failure so Task Scheduler
shows the run as failed.
"""
import logging
import sys

from logging_setup import setup_logging


def main() -> int:
    log_path = setup_logging("ingest")
    logger = logging.getLogger("run_daily")
    logger.info(f"[DAILY] Starting Gmail ingestion (log: {log_path})")

    try:
        from pipelines.expense_pipeline import run_pipeline
        from pipelines.post_ingest import reclassify
        summary = run_pipeline(interactive=False)
        if summary.get("saved_debits") or summary.get("saved_credits"):
            r = reclassify()
            summary["reclassify"] = {"reconciled": r["reconciled"], "needs_attention": len(r["needs_attention"])}
            if not r["reconciled"]:
                logger.error("[DAILY] Books do not reconcile after ingestion; see admin/cashflow_report.py --attention")
    except Exception as e:
        logger.exception(f"[DAILY] Ingestion failed: {e}")
        return 1

    logger.info(f"[DAILY] Finished: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
