import re

# Statements the SQL agent must never run. Matched as whole words, so column
# names such as updated_at or created_at don't trip the check.
FORBIDDEN = [
    "insert", "update", "delete", "merge", "drop", "alter", "truncate", "create",
    "grant", "revoke", "copy", "vacuum", "analyze", "call", "do", "execute",
    "prepare", "lock", "listen", "notify", "reset", "set", "comment", "refresh",
    "reindex", "cluster", "security", "pg_sleep", "pg_read_file", "pg_ls_dir",
    "lo_import", "lo_export", "dblink",
]
_FORBIDDEN_RE = re.compile(r"\b(" + "|".join(FORBIDDEN) + r")\b", re.IGNORECASE)


def _strip_comments_and_strings(sql: str) -> str:
    sql = re.sub(r"--[^\n]*", " ", sql)
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    # Drop quoted literals so a merchant name like 'Update Store' isn't flagged.
    sql = re.sub(r"'(?:[^']|'')*'", "''", sql)
    return sql


def validate_sql(query: str) -> bool:
    """Allow a single read-only SELECT (optionally starting with WITH)."""
    if not query:
        return False

    q = _strip_comments_and_strings(query).strip().rstrip(";").strip()
    if not q:
        return False

    # One statement only.
    if ";" in q:
        return False

    if not re.match(r"^(select|with)\b", q, re.IGNORECASE):
        return False

    if _FORBIDDEN_RE.search(q):
        return False

    return True
