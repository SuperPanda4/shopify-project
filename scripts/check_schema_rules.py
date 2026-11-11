"""Fast, deterministic guard checks for docs/rules.md (no AI, no DB).

Runs in CI before the AI reviewer, and locally:
    python scripts/check_schema_rules.py

Exit code 0 = all checks pass, 1 = at least one violation (printed as
GitHub Actions ::error annotations so they show inline on the PR).

Checks:
  1. Tenant FK   - every CREATE TABLE (except dim_merchants) has
                   merchant_id ... REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE.
  2. Idempotency - every INSERT INTO in etl/ and scripts/ has an ON CONFLICT
                   clause in the same SQL statement.
  3. Secrets     - no hardcoded tokens / keys / DB URLs with passwords in
                   tracked source files.
  4. Env files   - no .env / .env.* file is tracked by git at all.
"""
import re
import subprocess
import sys
from pathlib import Path

# Repo root = parent of scripts/
ROOT = Path(__file__).resolve().parent.parent

# Files that hold table DDL: the pre-launch schema plus every versioned
# migration (post-launch, new tables are created in sql/migrations/V*.sql).
# Views (sql/repeatable/) create no tables, so they are not listed.
# scripts/migrate.py is deliberately not listed: its schema_migrations table is
# runner bookkeeping, not tenant data (see the note in that file).
DDL_FILES = ["sql/tables.sql"] + sorted(
    p.relative_to(ROOT).as_posix() for p in (ROOT / "sql" / "migrations").glob("*.sql")
)

# Folders whose Python code writes to the DB.
WRITE_DIRS = ["etl", "scripts"]

# Tenant root table: the only table allowed to skip the FK to itself.
TENANT_TABLE = "dim_merchants"

# --- Regexes ---------------------------------------------------------------
# CREATE TABLE [IF NOT EXISTS] name ( ... ); captures name and body up to the
# closing ");" of the statement.
CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s*\((.*?)\)\s*;",
    re.IGNORECASE | re.DOTALL,
)
# merchant_id column with FK to dim_merchants and cascade delete.
TENANT_FK_RE = re.compile(
    r"merchant_id\b[^,]*REFERENCES\s+dim_merchants\s*\(\s*merchant_id\s*\)\s*ON\s+DELETE\s+CASCADE",
    re.IGNORECASE,
)
# INSERT INTO ... up to the end of that SQL statement: next ";" or the end of
# the Python string literal (triple quote) - whichever comes first.
INSERT_RE = re.compile(r"INSERT\s+INTO\b(.*?)(?:;|\"\"\"|''')", re.IGNORECASE | re.DOTALL)

# Secret patterns: (label, regex). Kept specific to avoid false positives.
SECRET_PATTERNS = [
    # group(1) = password, so obvious placeholders can be skipped below.
    ("Postgres URL with password", re.compile(r"postgres(?:ql)?://[^\s:/@'\"]+:([^\s@'\"]+)@")),
    ("Anthropic API key", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Meta access token", re.compile(r"\bEAA[A-Za-z0-9]{50,}")),
    ("Shopify access token", re.compile(r"\bshp(?:at|ca|pa|ss)_[a-fA-F0-9]{32}\b")),
    ("Google OAuth secret", re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{20,}")),
    # KEY = "literal" for names that look like secrets (env reads are fine).
    ("Hardcoded secret assignment", re.compile(
        r"(?i)\b\w*(?:token|secret|password|api_key)\w*\s*=\s*['\"][^'\"\s]{12,}['\"]")),
]
# Placeholder values used in docs and env templates; never real secrets.
PLACEHOLDERS = {"password", "pass", "pw", "secret", "changeme", "xxx", "***", "<password>", "${password}"}

# Text-based files to scan for secrets.
SECRET_SCAN_SUFFIXES = {".py", ".sql", ".yml", ".yaml", ".md", ".json", ".toml", ".cfg", ".ini", ".txt", ".example"}


def line_of(text: str, index: int) -> int:
    """1-based line number for a character offset."""
    return text.count("\n", 0, index) + 1


def tracked_files() -> list:
    """Files tracked by git (so .env and caches are never scanned)."""
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    return [ROOT / p for p in out.stdout.splitlines()]


def check_tenant_fk(errors: list) -> None:
    """Rule 2: every table except dim_merchants needs a cascading FK to it."""
    for rel in DDL_FILES:
        path = ROOT / rel
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for m in CREATE_TABLE_RE.finditer(text):
            table, body = m.group(1), m.group(2)
            if table.lower() == TENANT_TABLE:
                continue
            if not TENANT_FK_RE.search(body):
                errors.append((rel, line_of(text, m.start()),
                               f"table {table}: missing merchant_id REFERENCES dim_merchants(merchant_id) ON DELETE CASCADE"))


def check_upserts(errors: list) -> None:
    """Rule 1: every INSERT must be an idempotent upsert (ON CONFLICT)."""
    for d in WRITE_DIRS:
        for path in sorted((ROOT / d).rglob("*.py")):
            if path.name == Path(__file__).name:
                continue  # this file mentions INSERT INTO in docs/regex
            text = path.read_text(encoding="utf-8")
            for m in INSERT_RE.finditer(text):
                if not re.search(r"ON\s+CONFLICT", m.group(1), re.IGNORECASE):
                    rel = path.relative_to(ROOT).as_posix()
                    errors.append((rel, line_of(text, m.start()),
                                   "INSERT without ON CONFLICT (...) DO UPDATE (not idempotent)"))


def check_secrets(errors: list) -> None:
    """Rule 4: no hardcoded secrets in tracked files."""
    for path in tracked_files():
        if path.suffix.lower() not in SECRET_SCAN_SUFFIXES or path.name == Path(__file__).name:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        rel = path.relative_to(ROOT).as_posix()
        for label, rx in SECRET_PATTERNS:
            for m in rx.finditer(text):
                # Skip documented placeholders like user:password@host.
                if m.groups() and m.group(1).lower() in PLACEHOLDERS:
                    continue
                # Never echo the secret itself into CI logs.
                errors.append((rel, line_of(text, m.start()), f"possible {label} (value hidden)"))


def check_env_files(errors: list) -> None:
    """No env file of any kind may be tracked (.env, .env.example, .env.prod...)."""
    for path in tracked_files():
        if path.name == ".env" or path.name.startswith(".env."):
            errors.append((path.relative_to(ROOT).as_posix(), 1,
                           "env file is committed; remove it (git rm --cached) and git-ignore it"))


def main() -> int:
    errors: list = []
    check_tenant_fk(errors)
    check_upserts(errors)
    check_secrets(errors)
    check_env_files(errors)

    if not errors:
        print("check_schema_rules: all checks passed")
        return 0
    for rel, line, msg in errors:
        # GitHub Actions annotation format -> shows on the PR "Files changed" tab.
        print(f"::error file={rel},line={line}::{msg}")
    print(f"check_schema_rules: {len(errors)} violation(s)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
