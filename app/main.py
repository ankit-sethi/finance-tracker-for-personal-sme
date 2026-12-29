from logging_setup import setup_logging
from pipelines.expense_pipeline import run_pipeline
from pipelines.post_ingest import reclassify, print_summary

setup_logging("ingest")
run_pipeline()
print_summary(reclassify())   # new rows follow the money-in / money-out buckets
