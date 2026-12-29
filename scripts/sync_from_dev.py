"""Bring changes from your private dev repo into this public repo, on your terms.

    python scripts/sync_from_dev.py ../expense_assit_ai          # dev repo's main
    python scripts/sync_from_dev.py ../expense_assit_ai --ref v1.2

How it works
  * .dev-sync holds the dev commit this repo was last synced to.
  * The script fetches the dev repo's objects into this clone under refs/dev/* (local only:
    they are never pushed, so the public history stays separate).
  * It applies the dev diff from that commit to the new one with a 3-way merge, so changes
    made only here (setup, pairing, docs) are kept and real overlaps show as conflicts.
  * Nothing is committed or pushed. Review with `git status` / `git diff --cached`, fix any
    conflicts, run the smoke test, then commit and push yourself.

Only files tracked in the dev repo can come across, so anything git-ignored there
(.env, household.json, statements, loans.csv ...) never does. Paths listed in
EXCLUDE below are skipped too.
"""
import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MARKER = ROOT / ".dev-sync"

# Dev-only files that should not come into the public repo.
EXCLUDE = [
    ".claude/",
]


def git(*args, check=True, **kw):
    r = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True, **kw)
    if check and r.returncode != 0:
        sys.exit(f"git {' '.join(args)} failed:\n{r.stderr.strip()}")
    return r


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dev_repo", help="path (or URL) of your dev repo")
    ap.add_argument("--ref", default="main", help="dev branch, tag or commit to sync to (default: main)")
    args = ap.parse_args()

    if git("status", "--porcelain").stdout.strip():
        sys.exit("This repo has uncommitted changes. Commit or stash them first.")
    if not MARKER.exists():
        sys.exit(".dev-sync is missing; it should hold the last dev commit synced.")
    base = MARKER.read_text().strip()

    git("fetch", "--no-tags", args.dev_repo, f"+{args.ref}:refs/dev/sync")
    new = git("rev-parse", "refs/dev/sync").stdout.strip()
    if new == base:
        print(f"Already synced to {new[:7]}.")
        return
    if git("cat-file", "-e", f"{base}^{{commit}}", check=False).returncode != 0:
        sys.exit(f"Dev commit {base[:7]} from .dev-sync isn't in {args.dev_repo}; fetch its full history.")

    print(f"Dev changes {base[:7]}..{new[:7]}:")
    print(git("log", "--oneline", f"{base}..{new}").stdout)

    excludes = [f":(exclude){p}" for p in EXCLUDE]
    diff = git("diff", "--binary", base, new, "--", ".", *excludes).stdout
    if not diff.strip():
        print("No file changes to bring over.")
    else:
        r = subprocess.run(["git", "apply", "--3way", "--index", "--whitespace=nowarn"],
                           cwd=str(ROOT), input=diff, text=True, capture_output=True)
        print(r.stdout + r.stderr)
        if r.returncode != 0:
            print("Some files need a manual merge: look for <<<<<<< markers (git status shows them).")

    MARKER.write_text(new + "\n")
    git("add", str(MARKER))
    print(f"\n.dev-sync now points at {new[:7]}. Nothing is committed yet.")
    print("Next: review `git diff --cached`, resolve conflicts, run python app/smoke_test.py,")
    print(f"then: git commit -m \"Sync from dev {new[:7]}\" && git push")


if __name__ == "__main__":
    main()
