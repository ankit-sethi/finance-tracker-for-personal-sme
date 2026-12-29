import logging
from ingestion.gmail_client import GmailClient
from parsing.transaction_parser import TransactionParser
from normalization.categorizer import Categorizer
from storage.repository import ExpenseRepository, CreditRepository, MappingRepository
from ai.embeddings import build_embedding_text, create_embedding

logger = logging.getLogger(__name__)


def run_pipeline(interactive: bool = True):
    gmail = GmailClient(interactive=interactive)
    parser = TransactionParser()
    norm = Categorizer()
    exp_repo = ExpenseRepository()
    cred_repo = CreditRepository()
    db_mappings = MappingRepository().get_all_sorted()

    messages = gmail.fetch_messages()
    saved_debits, saved_credits, skipped, failed = 0, 0, 0, 0

    for raw in messages:
        message_id = raw.get("message_id", "")

        try:
            if exp_repo.exists(message_id) or cred_repo.exists(message_id):
                logger.info(f"[PIPELINE] Skipping duplicate message {message_id}")
                skipped += 1
                continue

            parsed = parser.parse(raw)
            if not parsed:
                logger.info(f"[PIPELINE] Failed to parse message {message_id}")
                failed += 1
                continue

            txn_type = parsed.pop("txn_type", "debit")
            normalized = norm.normalize(parsed, db_mappings=db_mappings)

            emb_text = build_embedding_text(normalized)
            normalized["embedding"] = create_embedding(emb_text)

            if txn_type == "credit":
                cred_repo.save(normalized)
                saved_credits += 1
                logger.info(f"[PIPELINE] Saved credit: {normalized['merchant']} {normalized['amount']}")
            else:
                exp_repo.save(normalized)
                saved_debits += 1
                logger.info(f"[PIPELINE] Saved: {normalized['merchant']} {normalized['amount']}")

        except Exception as e:
            logger.error(f"[PIPELINE] Error processing message {message_id}: {e}")
            failed += 1

    summary = {
        "fetched": len(messages),
        "saved_debits": saved_debits,
        "saved_credits": saved_credits,
        "skipped": skipped,
        "failed": failed,
    }
    logger.info(f"[PIPELINE] Done — {summary}")
    return summary
