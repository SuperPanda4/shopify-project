"""Database migration runner: applies the schema in sql/ to a Postgres database.

This is the one tool that changes the database schema, both locally and from
CI/CD. Rules and examples are in docs/database-sop.md.

What it runs, in order
----------------------
1. Baseline (pre-launch only): sql/tables.sql.
   It runs only while sql/migrations/ has no V files. It is idempotent
   (CREATE ... IF NOT EXISTS), runs every time, and is not recorded.
2. Versioned migrations: sql/migrations/V<number>__<name>.sql.
   Each runs ONCE, in number order, and is recorded in schema_migrations
   with a checksum. Editing an applied V file is an error.
3. Repeatable scripts: sql/repeatable/R__<name>.sql (views, functions).
   These are re-run when their content changes. Pre-launch, they run on
   every run, because recreating tables (SOP section 4a) also drops the views.

File conventions
----------------
* The runner owns the transactions. Each file runs in its own transaction,
  together with the insert of its schema_migrations record, so the file
  and its record either both commit or both roll back. Files must
  therefore NOT contain BEGIN / COMMIT / ROLLBACK.
* A file whose first line is "-- migrate:no-transaction" runs outside a
  transaction, one statement at a time. Use this for CREATE / DROP INDEX
  CONCURRENTLY. Statements are split on ";" after "--" comments are
  stripped, so such files must not contain ";" or "--" inside strings, or
  ";" inside function bodies. If one fails part-way, the earlier
  statements stay applied and the file is not recorded, so the next run
  repeats it from the top. Make that safe: precede each CREATE INDEX
  CONCURRENTLY with DROP INDEX CONCURRENTLY IF EXISTS of the same name and
  do NOT use IF NOT EXISTS on the create. A failed concurrent build leaves
  an INVALID index, which IF NOT EXISTS would silently keep.
* Never write a top-level "END;" (Postgres treats it as COMMIT). It cannot
  be detected, because "END;" also closes PL/pgSQL blocks.

Safety
------
* It targets TEST_DATABASE_URL by default and never falls back to any
  other variable. To target another database, pass --db-env <VAR> AND
  --confirm-target. Production (PROD_DATABASE_URL) is only ever deployed
  this way BY HAND (docs/database-sop.md section 2); automation only
  targets the test DB.
* A Postgres advisory lock stops two runs (e.g. two CI jobs) from
  migrating the same database at the same time.
* A Neon pooled host ("...-pooler...") is automatically switched to its
  direct host (see to_direct_dsn), because the lock and no-transaction
  files need one stable server session. Callers that pass their own
  connection to run_migrations() should connect with to_direct_dsn(url).
* It never drops or truncates anything by itself. It runs only what is
  written in the sql/ files.

Usage
-----
    python scripts/migrate.py                    # apply pending to TEST_DATABASE_URL
    python scripts/migrate.py --dry-run          # only show what would run
    python scripts/migrate.py --db-env PROD_DATABASE_URL --confirm-target   # manual prod deploy
    python scripts/migrate.py --mark-applied-through 1   # launch day, see --help

Exit code 0 = success (or nothing to do), 1 = error (nothing half-recorded).
"""
import argparse
import hashlib
import os
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

import psycopg2
from psycopg2.extensions import make_dsn, parse_dsn
from dotenv import load_dotenv

# --- Paths -----------------------------------------------------------------
# Repo root = parent of scripts/. All sql/ paths are resolved from here, so the
# runner works from any current directory (local shell, CI, seed script).
ROOT = Path(__file__).resolve().parent.parent
SQL_DIR = ROOT / "sql"
BASELINE_FILE = SQL_DIR / "tables.sql"        # pre-launch schema (tables + indexes)
MIGRATIONS_DIR = SQL_DIR / "migrations"       # post-launch: V<n>__name.sql
REPEATABLE_DIR = SQL_DIR / "repeatable"       # views etc.: R__name.sql

# --- Conventions -----------------------------------------------------------
V_FILE_RE = re.compile(r"^V(\d+)__([A-Za-z0-9_]+)\.sql$")
R_FILE_RE = re.compile(r"^R__([A-Za-z0-9_]+)\.sql$")
NO_TX_MARKER = "-- migrate:no-transaction"
# Top-level transaction control written as its own statement, including the
# long forms: "BEGIN;", "BEGIN TRANSACTION;", "BEGIN WORK;",
# "BEGIN ISOLATION LEVEL ...;", "START TRANSACTION;", "COMMIT WORK;",
# "COMMIT TRANSACTION;", "ROLLBACK;", "ABORT;" (alias of ROLLBACK), and
# "END TRANSACTION;" / "END WORK;" (aliases of COMMIT). A file containing one
# of these would end the runner's transaction early, before its
# schema_migrations record is written. A PL/pgSQL "BEGIN" on its own line has
# no ";" and is not matched, and PL/pgSQL's "END;", "END IF;", "END LOOP;"
# are not matched either: only END followed by TRANSACTION or WORK is.
# (A bare top-level "END;" also means COMMIT but can't be told apart from a
# PL/pgSQL block end, so it is left to the SOP checklist.)
TX_CONTROL_RE = re.compile(
    r"^\s*(BEGIN|START\s+TRANSACTION|COMMIT|ROLLBACK|ABORT|END\s+(?:TRANSACTION|WORK))\b[^;\n]*;",
    re.IGNORECASE | re.MULTILINE,
)

# Arbitrary fixed id for pg_try_advisory_lock: every runner uses the same one,
# so only one can hold it per database at a time.
ADVISORY_LOCK_ID = 7_270_001

DEFAULT_DB_ENV = "TEST_DATABASE_URL"

# Neon pooled host: "ep-<name>-pooler.<region>..." -> direct host "ep-<name>.<region>...".
# The pooler (PgBouncer, transaction mode) may send each transaction to a
# different server connection. That breaks session-level advisory locks: the
# unlock can land on another backend and the lock stays stuck. It also breaks
# no-transaction files. Migrations therefore always use the direct host.
NEON_POOLER_HOST_RE = re.compile(r"^(ep-[a-z0-9-]+?)-pooler\.", re.IGNORECASE)

# --- Bookkeeping table -----------------------------------------------------
# NOTE (rules.md section 2 exception): this table has no merchant_id. It holds
# no tenant data; it is the database's own record of which schema scripts
# ran, like Flyway's flyway_schema_history. It is created here and not in
# tables.sql, so the tenant-FK guard in check_schema_rules.py does not apply.
#   script_key  "V002" for versioned files, "R__view_daily_summary" for
#               repeatables. A V file is keyed by version, so fixing a typo in
#               its description does not make it look new.
#   checksum    sha256 of the file with line endings normalised to LF, so a
#               Windows checkout (CRLF) and the Linux CI (LF) agree.
SCHEMA_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    script_key  VARCHAR(255) PRIMARY KEY,
    kind        CHAR(1)      NOT NULL CHECK (kind IN ('V', 'R')),
    version     INT,
    filename    VARCHAR(255) NOT NULL,
    checksum    CHAR(64)     NOT NULL,
    applied_at  TIMESTAMPTZ  NOT NULL DEFAULT CURRENT_TIMESTAMP,
    applied_by  VARCHAR(255) NOT NULL DEFAULT CURRENT_USER
);
"""

# Upsert (rules.md section 1: idempotent writes). For a V file it inserts once.
# For an R file it overwrites the checksum each time the script is re-applied.
RECORD_SQL = """
INSERT INTO schema_migrations (script_key, kind, version, filename, checksum)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (script_key) DO UPDATE SET
    filename   = EXCLUDED.filename,
    checksum   = EXCLUDED.checksum,
    applied_at = CURRENT_TIMESTAMP,
    applied_by = CURRENT_USER;
"""


# Used only by --mark-applied-through. DO NOTHING (not DO UPDATE) so marking
# can never overwrite the checksum of a file that is already recorded. That
# would silently accept an edit and bypass the "applied V files are immutable"
# check. mark_applied_through() also refuses mismatches up front.
MARK_APPLIED_SQL = """
INSERT INTO schema_migrations (script_key, kind, version, filename, checksum)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (script_key) DO NOTHING;
"""


class MigrationError(Exception):
    """A problem that must stop the run (bad file, edited V file, SQL error)."""


@dataclass(frozen=True)
class Script:
    """One SQL file on disk, with everything needed to run and record it."""
    kind: str                 # "B" baseline, "V" versioned, "R" repeatable
    key: str                  # schema_migrations.script_key ("" for baseline)
    version: Optional[int]    # V files only
    path: Path
    sql: str                  # file text, line endings normalised to LF
    checksum: str             # sha256 hex of `sql`

    @property
    def no_transaction(self) -> bool:
        # The marker must be the first line, so it is easy to spot in review.
        return self.sql.lstrip().lower().startswith(NO_TX_MARKER)

    @property
    def label(self) -> str:
        # Repo-relative path for logs. Falls back to the full path for a file
        # outside the repo (e.g. tests using a temporary folder).
        try:
            return self.path.relative_to(ROOT).as_posix()
        except ValueError:
            return self.path.as_posix()


# ---------------------------------------------------------------------------
# Discovery: read and validate the sql/ files (no database needed)
# ---------------------------------------------------------------------------
def load_script(path: Path, kind: str, key: str, version: Optional[int] = None) -> Script:
    """Read a file, normalise line endings, compute its checksum and check that
    it doesn't contain its own transaction control."""
    sql = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    script = Script(kind, key, version, path, sql, hashlib.sha256(sql.encode("utf-8")).hexdigest())
    if TX_CONTROL_RE.search(sql):
        raise MigrationError(
            f"{script.label}: remove BEGIN/COMMIT/ROLLBACK - the runner wraps each file "
            f"in a transaction itself (or start the file with '{NO_TX_MARKER}')."
        )
    return script


def discover_versioned(directory: Path = MIGRATIONS_DIR) -> List[Script]:
    """All V files sorted by version. Any other *.sql file in the folder is an
    error, so a typo like 'v002_x.sql' cannot be silently skipped."""
    if not directory.is_dir():
        return []
    scripts: Dict[int, Script] = {}
    for path in sorted(directory.glob("*.sql")):
        m = V_FILE_RE.match(path.name)
        if not m:
            raise MigrationError(f"{path.name}: name must look like V001__short_description.sql")
        version = int(m.group(1))
        if version in scripts:
            raise MigrationError(
                f"duplicate version {version}: {scripts[version].path.name} and {path.name}"
            )
        scripts[version] = load_script(path, "V", f"V{version:03d}", version)
    return [scripts[v] for v in sorted(scripts)]


def discover_repeatable(directory: Path = REPEATABLE_DIR) -> List[Script]:
    """All R files sorted by name. If one view depends on another, name them so
    the dependency sorts first (e.g. R__01_base_view.sql, R__02_summary.sql)."""
    if not directory.is_dir():
        return []
    scripts = []
    for path in sorted(directory.glob("*.sql")):
        m = R_FILE_RE.match(path.name)
        if not m:
            raise MigrationError(f"{path.name}: name must look like R__short_description.sql")
        scripts.append(load_script(path, "R", path.stem))
    return scripts


def split_statements(sql: str) -> List[str]:
    """Split a no-transaction file into single statements.

    Deliberately simple: it drops "--" comments and splits on ";". That is
    enough for CREATE/DROP INDEX CONCURRENTLY files (see the module docstring
    for the limits).
    """
    without_comments = re.sub(r"--[^\n]*", "", sql)
    return [s.strip() for s in without_comments.split(";") if s.strip()]


# ---------------------------------------------------------------------------
# Planning: compare files on disk with what the database has recorded
# ---------------------------------------------------------------------------
@dataclass
class Plan:
    prelaunch: bool           # True while sql/migrations/ has no V files
    to_run: List[Script]      # in execution order


def build_plan(
    versioned: List[Script],
    repeatable: List[Script],
    applied: Dict[str, str],
    all_repeatables: bool = False,
    baseline: Optional[Script] = None,
) -> Plan:
    """Decide what to run. `applied` maps script_key -> recorded checksum.

    Raises MigrationError for states that need a human: an applied V file was
    edited or deleted, or a new V file is numbered below one already applied
    (it would run out of order on some databases and in order on others).
    """
    on_disk = {s.key: s for s in versioned}

    for key, checksum in applied.items():
        if not key.startswith("V"):
            continue
        if key not in on_disk:
            raise MigrationError(f"{key} is recorded as applied but its file is missing from sql/migrations/")
        if on_disk[key].checksum != checksum:
            raise MigrationError(
                f"{on_disk[key].label} was edited after it was applied. Applied V files are "
                f"immutable - revert the edit and put the change in a new V file."
            )

    pending_v = [s for s in versioned if s.key not in applied]
    applied_versions = [s.version for s in versioned if s.key in applied]
    if pending_v and applied_versions and pending_v[0].version < max(applied_versions):
        raise MigrationError(
            f"{pending_v[0].label} is numbered below the latest applied version "
            f"V{max(applied_versions):03d}. Give it a higher number."
        )

    prelaunch = not versioned
    to_run: List[Script] = []
    if prelaunch and baseline is not None:
        to_run.append(baseline)
    to_run.extend(pending_v)

    # Pre-launch tables may have been dropped and recreated (SOP section 4a),
    # which also drops their views, so re-run every R file. After launch, run
    # only the R files that are new or changed (or all, if asked).
    for s in repeatable:
        if prelaunch or all_repeatables or applied.get(s.key) != s.checksum:
            to_run.append(s)
    return Plan(prelaunch, to_run)


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------
def fetch_applied(conn) -> Dict[str, str]:
    with conn.cursor() as cur:
        # A fresh database (or a --dry-run before the first real run) has no
        # bookkeeping table yet, which means nothing has been applied.
        cur.execute("SELECT to_regclass('schema_migrations') IS NOT NULL")
        if not cur.fetchone()[0]:
            return {}
        cur.execute("SELECT script_key, checksum FROM schema_migrations")
        return dict(cur.fetchall())


def record(cur, script: Script) -> None:
    """Write the schema_migrations row for a V or R file (not the baseline)."""
    if script.kind in ("V", "R"):
        cur.execute(RECORD_SQL, (script.key, script.kind, script.version,
                                 script.path.name, script.checksum))


def apply_script(conn, script: Script) -> None:
    """Run one file plus its schema_migrations record."""
    if script.no_transaction:
        # Autocommit: each statement commits on its own (required for
        # CONCURRENTLY). The record is written only after every statement
        # succeeded, so a failed file is retried on the next run.
        conn.autocommit = True
        with conn.cursor() as cur:
            for statement in split_statements(script.sql):
                cur.execute(statement)
            record(cur, script)
        return

    # Normal file: the file and its record commit together or not at all.
    conn.autocommit = False
    try:
        with conn.cursor() as cur:
            cur.execute(script.sql)
            record(cur, script)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.autocommit = True


@contextmanager
def advisory_lock(conn):
    """Hold the runner's database-wide advisory lock for the `with` block.

    Every command that writes schema_migrations takes it, so two runs (two CI
    jobs, or a seed and a manual run) can never interleave on one database.
    Session-level lock, so the connection must be direct, not pooled.
    """
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (ADVISORY_LOCK_ID,))
        if not cur.fetchone()[0]:
            raise MigrationError("another migration run holds the lock on this database; try again later")
    try:
        yield
    finally:
        _release_lock(conn)


def _release_lock(conn) -> None:
    """Release the advisory lock without ever hiding the original error.

    If the connection dropped mid-run, there is nothing to unlock: Postgres
    releases session-level advisory locks automatically when the session
    ends. Any error while unlocking is therefore swallowed, so the caller
    sees the real failure (e.g. the MigrationError) instead of this one.
    """
    if conn.closed:
        return
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_ID,))
    except psycopg2.Error:
        pass


def run_migrations(
    conn,
    dry_run: bool = False,
    all_repeatables: bool = False,
    log=print,
) -> int:
    """Apply everything pending on an open connection. Returns how many files
    ran (or would run, with dry_run). Also used by scripts/seed_mock_data.py."""
    # Read and validate every file BEFORE touching the database.
    versioned = discover_versioned()
    repeatable = discover_repeatable()
    baseline = load_script(BASELINE_FILE, "B", "") if BASELINE_FILE.exists() else None

    with advisory_lock(conn):
        if not dry_run:
            # A dry run must change nothing, not even create this table.
            with conn.cursor() as cur:
                cur.execute(SCHEMA_MIGRATIONS_DDL)
        plan = build_plan(versioned, repeatable, fetch_applied(conn), all_repeatables, baseline)

        phase = "pre-launch (tables.sql baseline)" if plan.prelaunch else "post-launch (versioned)"
        log(f"Mode: {phase}")
        if not plan.to_run:
            log("Nothing to apply - database is up to date.")
            return 0
        for script in plan.to_run:
            tag = " [no-transaction]" if script.no_transaction else ""
            if dry_run:
                log(f"  would apply  {script.label}{tag}")
                continue
            log(f"  applying     {script.label}{tag}")
            try:
                apply_script(conn, script)
            except psycopg2.Error as exc:
                # Stop at the first failure. Earlier files stay applied and
                # recorded, so the next run continues from this file.
                raise MigrationError(f"{script.label} failed: {exc}".strip()) from exc
        log(f"{'Would apply' if dry_run else 'Applied'} {len(plan.to_run)} file(s).")
        return len(plan.to_run)


def mark_applied_through(conn, version: int, log=print) -> int:
    """Launch-day helper: record V files up to `version` as applied WITHOUT
    running them, for databases whose tables already exist (built from
    tables.sql before launch). Returns how many rows were recorded."""
    scripts = [s for s in discover_versioned() if s.version <= version]
    if not scripts:
        raise MigrationError(f"no V files with version <= {version} in sql/migrations/")
    with advisory_lock(conn):
        to_record = select_unrecorded(scripts, fetch_applied(conn))
        if not to_record:
            log("Nothing to mark - all of these are already recorded.")
            return 0
        conn.autocommit = False
        try:
            with conn.cursor() as cur:
                cur.execute(SCHEMA_MIGRATIONS_DDL)
                for s in to_record:
                    cur.execute(MARK_APPLIED_SQL, (s.key, s.kind, s.version, s.path.name, s.checksum))
                    log(f"  marked applied  {s.label}")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True
    return len(to_record)


def select_unrecorded(scripts: List[Script], applied: Dict[str, str]) -> List[Script]:
    """Which of `scripts` --mark-applied-through should record.

    Already recorded with the same checksum: skipped (re-running is safe).
    Already recorded with a DIFFERENT checksum: refused. The file was edited
    after it was applied, and marking it would silently accept the edit.
    """
    to_record = []
    for s in scripts:
        recorded = applied.get(s.key)
        if recorded is None:
            to_record.append(s)
        elif recorded != s.checksum:
            raise MigrationError(
                f"{s.label} is already recorded with a different checksum (the file was "
                f"edited after it was applied). Revert the edit; do not re-mark it."
            )
    return to_record


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def to_direct_dsn(dsn: str) -> str:
    """Return `dsn` with a Neon pooled host swapped for its direct host.

    Any other connection string is returned unchanged. Everything else (user,
    password, dbname, sslmode, ...) is kept. That way the same env var or
    GitHub secret works for both the ETL (pooled is fine) and migrations
    (which need direct).

    A malformed connection string raises MigrationError with a generic
    message. libpq's own parse error can quote the broken fragment, which
    may contain the password, and must never reach a terminal or CI log.
    """
    try:
        parts = parse_dsn(dsn)
    except psycopg2.Error:
        # "from None" drops the original exception (and its message) from
        # the traceback as well.
        raise MigrationError(
            "the connection string could not be parsed (value hidden); check the env var"
        ) from None
    host = parts.get("host", "")
    direct = NEON_POOLER_HOST_RE.sub(r"\1.", host)
    if direct == host:
        return dsn
    parts["host"] = direct
    return make_dsn(**parts)


def describe_target(dsn: str) -> str:
    """host/dbname for logs - never the user or password."""
    try:
        parts = parse_dsn(dsn)
        return f"{parts.get('host', 'localhost')}/{parts.get('dbname', '?')}"
    except psycopg2.ProgrammingError:
        return "<unparseable connection string>"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Apply sql/ schema files to a Postgres database.")
    parser.add_argument("--db-env", default=DEFAULT_DB_ENV,
                        help=f"env var holding the connection string (default {DEFAULT_DB_ENV})")
    parser.add_argument("--confirm-target", action="store_true",
                        help="required when --db-env is not TEST_DATABASE_URL")
    parser.add_argument("--dry-run", action="store_true", help="show what would run, change nothing")
    parser.add_argument("--all-repeatables", action="store_true",
                        help="re-run every R file even if unchanged (e.g. after restoring a backup)")
    parser.add_argument("--mark-applied-through", type=int, metavar="N",
                        help="launch day only: record V001..VN as applied without running them")
    args = parser.parse_args(argv)

    load_dotenv()
    if args.db_env != DEFAULT_DB_ENV and not args.confirm_target:
        print(f"ERROR: --db-env {args.db_env} is not the test database; add --confirm-target "
              f"if you really mean it.", file=sys.stderr)
        return 1
    dsn = os.getenv(args.db_env)
    if not dsn:
        print(f"ERROR: {args.db_env} is not set (see README 'Environment Variables').", file=sys.stderr)
        return 1

    try:
        direct = to_direct_dsn(dsn)  # also validates the string, hiding its value
    except MigrationError as exc:
        print(f"ERROR: {args.db_env}: {exc}", file=sys.stderr)
        return 1
    if direct != dsn:
        print("Using the direct (non-pooled) Neon host for migrations.")
    dsn = direct
    target = describe_target(dsn)
    print(f"Target: {target} (from {args.db_env})")
    try:
        conn = psycopg2.connect(dsn)
    except psycopg2.Error as exc:
        # libpq connect errors name host/user/reason, never the password.
        print(f"ERROR: could not connect to {target}: {str(exc).strip()}", file=sys.stderr)
        return 1
    try:
        if args.mark_applied_through is not None:
            if args.dry_run:
                print("ERROR: --mark-applied-through cannot be combined with --dry-run.", file=sys.stderr)
                return 1
            mark_applied_through(conn, args.mark_applied_through)
        else:
            run_migrations(conn, dry_run=args.dry_run, all_repeatables=args.all_repeatables)
    except MigrationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except psycopg2.Error as exc:
        # E.g. the connection dropped mid-run: a clean message, no traceback.
        print(f"ERROR: database error on {target}: {str(exc).strip()}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
