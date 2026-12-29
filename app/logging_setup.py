"""Shared logging setup: console plus a dated file under LOG_DIR."""
import logging
import os
from datetime import datetime

from config import LOG_DIR


def setup_logging(name: str, level=logging.INFO) -> str:
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, f"{name}-{datetime.now():%Y-%m-%d}.log")
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.FileHandler(path, encoding="utf-8"), logging.StreamHandler()],
        force=True,
    )
    # Keep third-party chatter out of the log
    for noisy in ("httpx", "httpcore", "googleapiclient.discovery_cache", "telegram.ext"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return path
