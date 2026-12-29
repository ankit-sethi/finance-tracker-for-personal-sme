"""
Build one exhaustive, de-duplicated list of every merchant with its category, for review.

For each unique merchant (as named on the statement, i.e. raw_merchant) the list shows its
current category and how it was set (your mapping / brand / keyword / rule / bank label /
built-in list). Merchants that are still uncategorised get two independent suggestions:

  * nearest neighbours — the merchant (name + a sample narration) is embedded with
    OpenAI text-embedding-3-small and compared, in PostgreSQL via pgvector, with all
    categorised merchants; the 5 most similar vote.
  * AI classifier — gpt-4.1-mini picks a category from the canonical taxonomy
    (normalization/taxonomy.py) with a confidence and a short reason.

Suggestions are written into the list, never applied directly. The output is import-ready:
every row is an exact-name pattern, and `manage_mappings.py import` only applies rows whose
category differs from `current_category` — so review, change or blank suggestions, then:

    python app/admin/build_merchant_review.py                 # writes merchant_categories_final.csv
    python app/admin/manage_mappings.py import merchant_categories_final.csv
    python app/admin/manage_mappings.py apply
    python app/admin/apply_category_rules.py

Embeddings are cached in the merchant_vectors table, so re-runs only embed new merchants.
"""
import sys
import os
import csv
import json
import argparse
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from openai import OpenAI
from sqlalchemy import text

from config import OPENAI_KEY, HOUSEHOLD
from storage.db import engine
from storage.repository import MappingRepository
from normalization.categorizer import find_mapping, fallback_category, KEEP_NAME
from normalization.taxonomy import CATEGORIES, canonical, is_canonical

ROOT = Path(__file__).resolve().parents[2]
USER_FILES = ("merchant_review.csv", "merchant_review_citi_card.csv")
EMBED_MODEL, CHAT_MODEL = "text-embedding-3-small", "gpt-4.1-mini"
KNN_K, KNN_MIN_SIM = 5, 0.55

FIELDS = ["raw_pattern", "match", "clean_name", "category", "sub_category", "priority", "current_category",
          "status", "source", "confidence", "ai_suggestion", "ai_confidence", "ai_reason",
          "knn_suggestion", "knn_similarity", "knn_neighbours",
          "txns", "debits", "credits", "total", "owners", "accounts", "last_date", "example"]

client = OpenAI(api_key=OPENAI_KEY)


def user_patterns() -> set[str]:
    pats = set()
    for fn in USER_FILES:
        path = ROOT / fn
        if not path.exists():
            continue
        with open(path, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(l for l in f if not l.startswith("#")):
                if (r.get("category") or "").strip():
                    p = r["raw_pattern"].strip().lower()
                    exact = (r.get("match") or "").strip().lower() == "exact" and not p.startswith("=")
                    pats.add(("=" + p) if exact else p)
    return pats


def merchants() -> list[dict]:
    sql = """
    WITH t AS (
        SELECT COALESCE(raw_merchant, merchant) AS m, merchant AS shown, category, sub_category, amount,
               'debit' AS k, bank_name, COALESCE(NULLIF(payment_method, ''), 'ACCOUNT') AS pm, owner, txn_date, raw_text
        FROM expenses
        UNION ALL
        SELECT COALESCE(raw_merchant, merchant), merchant, category, sub_category, amount,
               'credit', bank_name, COALESCE(NULLIF(payment_method, ''), 'ACCOUNT'), owner, txn_date, raw_text
        FROM credits
    )
    SELECT m,
           MODE() WITHIN GROUP (ORDER BY shown)                                   AS shown,
           MODE() WITHIN GROUP (ORDER BY category || '|' || COALESCE(sub_category, '')) AS cat,
           COUNT(*) AS txns, COUNT(*) FILTER (WHERE k = 'debit') AS debits, COUNT(*) FILTER (WHERE k = 'credit') AS credits,
           SUM(amount) AS total, STRING_AGG(DISTINCT owner, '; ') AS owners,
           STRING_AGG(DISTINCT bank_name || ' ' || pm, '; ') AS accounts, MAX(txn_date)::date AS last_date,
           MIN(raw_text) AS example
    FROM t WHERE m IS NOT NULL GROUP BY m ORDER BY SUM(amount) DESC
    """
    with engine.connect() as c:
        return [dict(r) for r in c.execute(text(sql)).mappings()]


def source_of(m: dict, maps: list, mine: set[str]) -> str:
    mapping = find_mapping(m["m"], maps)
    cat, _ = m["cat"].split("|", 1)
    if mapping:
        if mapping.raw_pattern in mine:
            return "your mapping"
        return "keyword" if mapping.clean_name == KEEP_NAME else "brand mapping"
    if cat == "Other":
        return "uncategorised"
    if fallback_category(m["m"]):
        return "built-in keyword"
    return "rule"          # IMPS / interest / Rapido / Axis card label (apply_category_rules.py)


def describe(m: dict) -> str:
    return f"{m['m']} | {(m['example'] or '')[:160]}"


# ── embeddings + nearest neighbours (pgvector) ────────────────────────────────
def ensure_vectors(rows: list[dict]) -> None:
    with engine.begin() as c:
        c.execute(text("CREATE TABLE IF NOT EXISTS merchant_vectors (merchant TEXT PRIMARY KEY, "
                       "description TEXT, embedding vector(1536))"))
        have = {r[0] for r in c.execute(text("SELECT merchant FROM merchant_vectors"))}
    todo = [r for r in rows if r["m"] not in have]
    print(f"embedding {len(todo)} new merchants ({len(have)} cached)")
    for i in range(0, len(todo), 256):
        batch = todo[i:i + 256]
        resp = client.embeddings.create(model=EMBED_MODEL, input=[describe(r) for r in batch])
        with engine.begin() as c:
            for r, d in zip(batch, resp.data):
                c.execute(text("INSERT INTO merchant_vectors (merchant, description, embedding) "
                               "VALUES (:m, :d, CAST(:v AS vector)) ON CONFLICT (merchant) DO NOTHING"),
                          {"m": r["m"], "d": describe(r), "v": json.dumps(d.embedding)})


def knn(queries: list[dict], labelled: dict[str, tuple[str, str]]) -> dict[str, tuple]:
    """merchant → (suggestion, best similarity, neighbour summary)."""
    out = {}
    with engine.connect() as c:
        c.execute(text("CREATE TEMP TABLE ref (merchant TEXT PRIMARY KEY)"))
        c.execute(text("INSERT INTO ref (merchant) SELECT unnest(CAST(:ms AS text[]))"), {"ms": list(labelled)})
        for q in queries:
            nbrs = c.execute(text("""
                SELECT v.merchant, 1 - (v.embedding <=> q.embedding) AS sim
                FROM merchant_vectors q
                JOIN merchant_vectors v ON v.merchant IN (SELECT merchant FROM ref)
                WHERE q.merchant = :m
                ORDER BY v.embedding <=> q.embedding LIMIT :k"""), {"m": q["m"], "k": KNN_K}).all()
            if not nbrs:
                continue
            votes = defaultdict(float)
            for name, sim in nbrs:
                votes[labelled[name]] += float(sim)
            (cat, sub), _ = max(votes.items(), key=lambda kv: kv[1])
            best = max(float(s) for _, s in nbrs)
            summary = "; ".join(f"{n[:22]} ({labelled[n][0]}/{labelled[n][1]}, {float(s):.2f})" for n, s in nbrs[:3])
            out[q["m"]] = ((cat, sub), best, summary)
    return out


# ── AI classifier ─────────────────────────────────────────────────────────────
TAXONOMY_TEXT = "\n".join(f"- {c}: {', '.join(s for s in subs if s) or '(none)'}" for c, subs in CATEGORIES.items())
SYSTEM = f"""You categorise Indian bank and credit-card transactions for a household ({HOUSEHOLD}).
Pick exactly one category and sub-category from this taxonomy:
{TAXONOMY_TEXT}

Rules:
- Use the merchant name and the sample statement narration. UPI ids (name@bank) and "UPI/P2A" are payments to a person;
  "UPI/P2M" / BharatPe / Paytm QR are small merchants.
- If it is clearly a named business, choose its category. Indian context: "kirana", "stores" = groceries; "chemist" = medicine.
- If it is a private person's name or an id with no business signal, answer category "Other", sub "" and say "person" in the
  reason — do NOT guess. Same for anything you cannot tell.
- confidence: "high" only when the name alone makes it unambiguous; "medium" when likely; "low" otherwise.
Reply with JSON: {{"items": [{{"id": <int>, "category": "...", "sub_category": "...", "confidence": "high|medium|low", "reason": "<= 12 words"}}]}}"""


def classify(rows: list[dict]) -> dict[str, tuple]:
    out = {}
    with engine.begin() as c:
        c.execute(text("ALTER TABLE merchant_vectors ADD COLUMN IF NOT EXISTS ai_category TEXT"))
        c.execute(text("ALTER TABLE merchant_vectors ADD COLUMN IF NOT EXISTS ai_sub_category TEXT"))
        c.execute(text("ALTER TABLE merchant_vectors ADD COLUMN IF NOT EXISTS ai_confidence TEXT"))
        c.execute(text("ALTER TABLE merchant_vectors ADD COLUMN IF NOT EXISTS ai_reason TEXT"))
        for m, cat, sub, conf, reason in c.execute(text(
                "SELECT merchant, ai_category, ai_sub_category, ai_confidence, ai_reason FROM merchant_vectors "
                "WHERE ai_category IS NOT NULL AND merchant = ANY(:ms)"), {"ms": [r["m"] for r in rows]}):
            out[m] = ((cat, sub or ""), conf, reason or "")
    rows = [r for r in rows if r["m"] not in out]
    print(f"classifying {len(rows)} merchants ({len(out)} cached)")
    for i in range(0, len(rows), 40):
        batch = rows[i:i + 40]
        items = [{"id": j, "merchant": r["m"], "narration": (r["example"] or "")[:160],
                  "direction": "money out" if r["debits"] >= r["credits"] else "money in",
                  "account": r["accounts"], "txns": r["txns"], "avg_amount": round(float(r["total"]) / r["txns"])}
                 for j, r in enumerate(batch)]
        resp = client.chat.completions.create(
            model=CHAT_MODEL, temperature=0, response_format={"type": "json_object"},
            messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": json.dumps(items, ensure_ascii=False)}])
        for it in json.loads(resp.choices[0].message.content).get("items", []):
            try:
                r = batch[int(it["id"])]
            except (KeyError, ValueError, IndexError):
                continue
            cat, sub = canonical(it.get("category"), it.get("sub_category"))
            if not is_canonical(cat, sub):
                continue
            out[r["m"]] = ((cat, sub), it.get("confidence", "low"), (it.get("reason") or "")[:80])
            with engine.begin() as c:
                c.execute(text("UPDATE merchant_vectors SET ai_category = :c, ai_sub_category = :s, ai_confidence = :f, "
                               "ai_reason = :r WHERE merchant = :m"),
                          {"c": cat, "s": sub, "f": out[r["m"]][1], "r": out[r["m"]][2], "m": r["m"]})
        print(f"  classified {min(i + 40, len(rows))}/{len(rows)}")
    return out


def combine(ai, nn) -> tuple[tuple[str, str] | None, str]:
    """Overall suggestion + confidence from the two methods."""
    ai_s, ai_c = (ai[0], ai[1]) if ai else (None, None)
    nn_s, nn_sim = (nn[0], nn[1]) if nn and nn[1] >= KNN_MIN_SIM else (None, 0.0)
    if ai_s and ai_s[0] != "Other":
        if nn_s and nn_s[0] == ai_s[0]:
            return ai_s, "high"
        return ai_s, {"high": "high" if not nn_s else "medium", "medium": "medium"}.get(ai_c, "low")
    # Neighbours alone only count when the classifier gave no answer at all — if it said
    # "Other" (a person / unclear), a look-alike name is not evidence (person names resemble
    # the Rapido drivers, so the vote would just say Ride Hailing)
    if not ai_s and nn_s and nn_sim >= 0.75 and nn_s[0] not in ("Other", "Transfer"):
        return nn_s, "medium"
    return None, "unresolved"


def main():
    ap = argparse.ArgumentParser(description="Build the final merchant → category review list.")
    ap.add_argument("--out", default=str(ROOT / "merchant_categories_final.csv"))
    ap.add_argument("--no-ai", action="store_true", help="skip the OpenAI suggestion steps")
    args = ap.parse_args()

    maps, mine = MappingRepository().get_all_sorted(), user_patterns()
    rows = merchants()
    for r in rows:
        r["source"] = source_of(r, maps, mine)
        r["cat_pair"] = tuple(r["cat"].split("|", 1))
    todo = [r for r in rows if r["source"] == "uncategorised"]
    print(f"{len(rows)} merchants; {len(todo)} uncategorised")

    ai, nn = {}, {}
    if not args.no_ai and todo:
        labelled = {r["m"]: r["cat_pair"] for r in rows
                    if r["source"] in ("your mapping", "brand mapping", "keyword", "rule") and r["cat_pair"][0] != "Other"}
        ensure_vectors(rows)
        nn = knn(todo, labelled)
        ai = classify(todo)

    stats = Counter()
    with open(args.out, "w", newline="", encoding="utf-8") as f:
        f.write("# Final merchant -> category list (one row per merchant as named on the statement).\n")
        f.write("# Review 'category'/'sub_category' (suggestions are pre-filled where confident), then run\n")
        f.write("#   python app/admin/manage_mappings.py import merchant_categories_final.csv  -> apply -> apply_category_rules.py\n")
        f.write("# Only rows whose category differs from current_category are imported. Blank a category to skip it.\n")
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        ordered = sorted(rows, key=lambda r: (r["source"] != "uncategorised", -float(r["total"])))
        for r in ordered:
            cur = " / ".join(x for x in r["cat_pair"] if x)
            row = {"raw_pattern": r["m"].lower(), "match": "exact", "clean_name": r["shown"] or r["m"],
                   "priority": 10, "current_category": cur, "source": r["source"],
                   "txns": r["txns"], "debits": r["debits"], "credits": r["credits"], "total": f"{float(r['total']):.2f}",
                   "owners": r["owners"], "accounts": r["accounts"], "last_date": r["last_date"],
                   "example": (r["example"] or "")[:140]}
            if r["source"] == "uncategorised":
                a, n = ai.get(r["m"]), nn.get(r["m"])
                sugg, conf = combine(a, n)
                if a:
                    row.update(ai_suggestion=" / ".join(x for x in a[0] if x), ai_confidence=a[1], ai_reason=a[2])
                if n:
                    row.update(knn_suggestion=" / ".join(x for x in n[0] if x), knn_similarity=f"{n[1]:.2f}", knn_neighbours=n[2])
                row["confidence"] = conf
                if sugg and conf in ("high", "medium"):
                    row.update(category=sugg[0], sub_category=sugg[1], status="suggested")
                else:
                    row.update(status="needs your call")
            else:
                row.update(category=r["cat_pair"][0], sub_category=r["cat_pair"][1], status="categorised")
            stats[(row["status"], row.get("confidence") or "")] += 1
            w.writerow(row)
    print(f"wrote {len(rows)} merchants to {args.out}")
    for k, v in sorted(stats.items()):
        print(f"  {k[0]:16} {k[1]:10} {v}")


if __name__ == "__main__":
    main()
