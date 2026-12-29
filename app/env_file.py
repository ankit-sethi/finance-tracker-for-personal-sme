"""Read and update single keys in the repo's .env file (standard library only).

Used by scripts/setup.py and by the Telegram bot when it pairs with its owner.
"""
import os
import re

ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")


def read_env(path: str = ENV_PATH) -> dict:
    vals = {}
    if not os.path.exists(path):
        return vals
    with open(path, encoding="utf-8") as f:
        for line in f:
            t = line.strip()
            if not t or t.startswith("#") or "=" not in t:
                continue
            k, v = t.split("=", 1)
            vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


def set_env_value(key: str, value: str, path: str = ENV_PATH) -> None:
    """Set KEY=value in .env, replacing an existing (or commented-out) line or appending one."""
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()

    pat = re.compile(rf"^\s*#?\s*{re.escape(key)}\s*=")
    out, done = [], False
    for line in lines:
        if not done and pat.match(line):
            out.append(f"{key}={value}")
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f"{key}={value}")

    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, path)
