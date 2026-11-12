"""Offline tests for scripts/migrate.py (the database migration runner).

The runner guards schema changes on the test and production databases. Most
of its safety comes from pure logic that needs no database, which is what is
tested here:

* File discovery: V files sorted by version, R files by name, bad names,
  duplicate versions, the "-- migrate:no-transaction" marker.
* Rejection of transaction control inside files (BEGIN/COMMIT and their long
  forms), while a PL/pgSQL "BEGIN" inside a function body is still allowed.
* Checksums: a CRLF checkout (Windows) and an LF checkout (Linux CI) agree.
* Planning: pre-launch vs post-launch plans, and the refusal of edited,
  missing or out-of-order V files.
* Statement splitting for no-transaction files.
* --mark-applied-through: never overwrites or accepts an edited checksum.
* Neon pooled host -> direct host conversion.
* The advisory lock: refuses when held elsewhere, always unlocks.
* The repo's real sql/ files pass the runner's own checks.

What it does not cover: the SQL actually running against Postgres. That is
checked by running the runner on the test DB (docs/database-sop.md §2).

No network, no database. Run:  python -m pytest tests -v
"""
import sys
from pathlib import Path

import psycopg2
import pytest
from psycopg2.extensions import parse_dsn

# scripts/ is not a package: put it on the path so `import migrate` works the
# same way scripts/seed_mock_data.py imports it.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import migrate  # noqa: E402


# ---------------------------------------------------------------- helpers
def write(directory: Path, name: str, text: str) -> Path:
    """Write a SQL file as raw bytes, so tests control the line endings
    exactly (write_text would translate "\\n" to "\\r\\n" on Windows)."""
    path = directory / name
    path.write_bytes(text.encode("utf-8"))
    return path


@pytest.fixture
def sql_dirs(tmp_path):
    """A temporary sql/migrations + sql/repeatable pair with three files:
    V001 (normal), V002 (no-transaction, CONCURRENTLY) and one R view."""
    mig, rep = tmp_path / "migrations", tmp_path / "repeatable"
    mig.mkdir()
    rep.mkdir()
    write(mig, "V001__baseline.sql", "CREATE TABLE a (id int);\n")
    write(mig, "V002__idx.sql",
          "-- migrate:no-transaction\n"
          "CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON a (id);\n"
          "-- a comment; with a semicolon\n"
          "DROP INDEX CONCURRENTLY IF EXISTS j;\n")
    write(rep, "R__v.sql", "CREATE VIEW v AS SELECT 1;\n")
    return mig, rep


def applied_map(*scripts):
    """schema_migrations as build_plan sees it: script_key -> checksum."""
    return {s.key: s.checksum for s in scripts}


# ------------------------------------------------------------- discovery
def test_versioned_files_sorted_by_version_with_keys(sql_dirs):
    mig, _ = sql_dirs
    write(mig, "V010__later.sql", "SELECT 1;\n")
    scripts = migrate.discover_versioned(mig)
    assert [s.key for s in scripts] == ["V001", "V002", "V010"]
    assert [s.version for s in scripts] == [1, 2, 10]


def test_no_transaction_marker_detected(sql_dirs):
    mig, _ = sql_dirs
    v001, v002 = migrate.discover_versioned(mig)
    assert not v001.no_transaction
    assert v002.no_transaction


def test_duplicate_version_rejected(sql_dirs):
    mig, _ = sql_dirs
    write(mig, "V2__same_version.sql", "SELECT 1;\n")  # V2 == V002
    with pytest.raises(migrate.MigrationError, match="duplicate version 2"):
        migrate.discover_versioned(mig)


@pytest.mark.parametrize("bad_name", ["v003_lowercase.sql", "V003_single_underscore.sql", "003__no_prefix.sql"])
def test_badly_named_v_file_rejected(sql_dirs, bad_name):
    mig, _ = sql_dirs
    write(mig, bad_name, "SELECT 1;\n")
    with pytest.raises(migrate.MigrationError, match="name must look like"):
        migrate.discover_versioned(mig)


def test_badly_named_r_file_rejected(sql_dirs):
    _, rep = sql_dirs
    write(rep, "view_without_prefix.sql", "SELECT 1;\n")
    with pytest.raises(migrate.MigrationError, match="name must look like"):
        migrate.discover_repeatable(rep)


def test_missing_directories_mean_no_files(tmp_path):
    assert migrate.discover_versioned(tmp_path / "nope") == []
    assert migrate.discover_repeatable(tmp_path / "nope") == []


# ------------------------------------------------ transaction control
@pytest.mark.parametrize("statement", [
    "BEGIN;",
    "begin;",
    "BEGIN TRANSACTION;",
    "BEGIN WORK;",
    "BEGIN ISOLATION LEVEL SERIALIZABLE;",
    "START TRANSACTION;",
    "COMMIT;",
    "COMMIT WORK;",
    "COMMIT TRANSACTION;",
    "ROLLBACK;",
    "ABORT;",              # Postgres alias for ROLLBACK
    "END TRANSACTION;",    # Postgres alias for COMMIT
    "END WORK;",           # Postgres alias for COMMIT
    "  COMMIT ;",
])
def test_transaction_control_in_file_rejected(tmp_path, statement):
    # The runner wraps each file + its schema_migrations record in ONE
    # transaction; an inner COMMIT would split them.
    path = write(tmp_path, "V001__x.sql", f"SELECT 1;\n{statement}\n")
    with pytest.raises(migrate.MigrationError, match="remove BEGIN/COMMIT"):
        migrate.load_script(path, "V", "V001", 1)


def test_plpgsql_begin_in_function_body_allowed(tmp_path):
    # A PL/pgSQL block's BEGIN has no ";" and END; closes the block: both legal.
    body = (
        "CREATE OR REPLACE FUNCTION f() RETURNS void AS $$\n"
        "BEGIN\n"
        "    PERFORM 1;\n"
        "END;\n"
        "$$ LANGUAGE plpgsql;\n"
    )
    path = write(tmp_path, "R__f.sql", body)
    assert migrate.load_script(path, "R", "R__f").sql == body


def test_plpgsql_end_if_and_end_loop_allowed(tmp_path):
    # The END TRANSACTION / END WORK check must not catch PL/pgSQL block ends.
    body = (
        "CREATE OR REPLACE FUNCTION g(n int) RETURNS int AS $$\n"
        "DECLARE total int := 0;\n"
        "BEGIN\n"
        "    FOR i IN 1..n LOOP\n"
        "        IF i % 2 = 0 THEN\n"
        "            total := total + i;\n"
        "        END IF;\n"
        "    END LOOP;\n"
        "    RETURN total;\n"
        "END;\n"
        "$$ LANGUAGE plpgsql;\n"
    )
    path = write(tmp_path, "R__g.sql", body)
    assert migrate.load_script(path, "R", "R__g").sql == body


def test_commented_out_begin_allowed(tmp_path):
    path = write(tmp_path, "V001__x.sql", "-- BEGIN; is not needed here\nSELECT 1;\n")
    migrate.load_script(path, "V", "V001", 1)  # does not raise


# ------------------------------------------------------------ checksums
def test_crlf_and_lf_files_have_the_same_checksum(tmp_path):
    a = write(tmp_path, "V001__a.sql", "CREATE TABLE a (id int);\r\nSELECT 1;\r\n")
    b = write(tmp_path, "V002__b.sql", "CREATE TABLE a (id int);\nSELECT 1;\n")
    assert migrate.load_script(a, "V", "V001", 1).checksum == migrate.load_script(b, "V", "V002", 2).checksum


def test_any_content_change_changes_the_checksum(tmp_path):
    a = write(tmp_path, "V001__a.sql", "SELECT 1;\n")
    b = write(tmp_path, "V002__b.sql", "SELECT 2;\n")
    assert migrate.load_script(a, "V", "V001", 1).checksum != migrate.load_script(b, "V", "V002", 2).checksum


# -------------------------------------------------------------- planning
def test_prelaunch_plan_runs_baseline_and_every_repeatable(tmp_path):
    rep = tmp_path / "repeatable"
    rep.mkdir()
    write(rep, "R__v.sql", "CREATE VIEW v AS SELECT 1;\n")
    baseline = migrate.load_script(write(tmp_path, "tables.sql", "CREATE TABLE t (id int);\n"), "B", "")
    repeatable = migrate.discover_repeatable(rep)

    # No V files = pre-launch. The R file runs even though it is recorded with
    # the same checksum, because recreating tables also drops their views.
    plan = migrate.build_plan([], repeatable, applied_map(*repeatable), baseline=baseline)
    assert plan.prelaunch
    assert [s.kind for s in plan.to_run] == ["B", "R"]


def test_postlaunch_plan_runs_only_pending_v_and_changed_r(sql_dirs, tmp_path):
    mig, rep = sql_dirs
    versioned, repeatable = migrate.discover_versioned(mig), migrate.discover_repeatable(rep)
    baseline = migrate.load_script(write(tmp_path, "tables.sql", "SELECT 1;\n"), "B", "")

    # V001 and the R view applied; V002 pending. The baseline is ignored
    # because V files exist.
    plan = migrate.build_plan(versioned, repeatable, applied_map(versioned[0], *repeatable), baseline=baseline)
    assert not plan.prelaunch
    assert [s.key for s in plan.to_run] == ["V002"]


def test_postlaunch_plan_reruns_r_file_whose_content_changed(sql_dirs):
    mig, rep = sql_dirs
    versioned, repeatable = migrate.discover_versioned(mig), migrate.discover_repeatable(rep)
    applied = applied_map(*versioned)
    applied["R__v"] = "0" * 64  # recorded with an older checksum
    plan = migrate.build_plan(versioned, repeatable, applied)
    assert [s.key for s in plan.to_run] == ["R__v"]


def test_all_repeatables_flag_reruns_unchanged_r_files(sql_dirs):
    mig, rep = sql_dirs
    versioned, repeatable = migrate.discover_versioned(mig), migrate.discover_repeatable(rep)
    plan = migrate.build_plan(versioned, repeatable, applied_map(*versioned, *repeatable), all_repeatables=True)
    assert [s.key for s in plan.to_run] == ["R__v"]


def test_up_to_date_database_plans_nothing(sql_dirs):
    mig, rep = sql_dirs
    versioned, repeatable = migrate.discover_versioned(mig), migrate.discover_repeatable(rep)
    assert migrate.build_plan(versioned, repeatable, applied_map(*versioned, *repeatable)).to_run == []


def test_edited_applied_v_file_rejected(sql_dirs):
    mig, _ = sql_dirs
    versioned = migrate.discover_versioned(mig)
    with pytest.raises(migrate.MigrationError, match="edited after it was applied"):
        migrate.build_plan(versioned, [], {"V001": "0" * 64})


def test_applied_v_file_missing_from_disk_rejected(sql_dirs):
    mig, _ = sql_dirs
    versioned = migrate.discover_versioned(mig)
    with pytest.raises(migrate.MigrationError, match="file is missing"):
        migrate.build_plan(versioned, [], {"V009": "0" * 64})


def test_new_v_file_numbered_below_applied_one_rejected(sql_dirs):
    mig, _ = sql_dirs
    v001, v002 = migrate.discover_versioned(mig)
    # V002 applied, V001 still pending: it would run out of order.
    with pytest.raises(migrate.MigrationError, match="numbered below"):
        migrate.build_plan([v001, v002], [], applied_map(v002))


# ---------------------------------------------------- statement splitting
def test_split_statements_drops_comments_and_splits(sql_dirs):
    mig, _ = sql_dirs
    v002 = migrate.discover_versioned(mig)[1]
    assert migrate.split_statements(v002.sql) == [
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON a (id)",
        "DROP INDEX CONCURRENTLY IF EXISTS j",
    ]


# ------------------------------------------------- --mark-applied-through
def test_select_unrecorded_skips_same_and_refuses_edited(sql_dirs):
    mig, _ = sql_dirs
    v001, v002 = migrate.discover_versioned(mig)
    # Nothing recorded: both get marked.
    assert migrate.select_unrecorded([v001, v002], {}) == [v001, v002]
    # V001 already recorded with the same checksum: skipped, re-run is safe.
    assert migrate.select_unrecorded([v001, v002], applied_map(v001)) == [v002]
    # V001 recorded with a different checksum: refused, never overwritten.
    with pytest.raises(migrate.MigrationError, match="different checksum"):
        migrate.select_unrecorded([v001, v002], {"V001": "0" * 64})


def test_mark_applied_sql_never_overwrites():
    # The insert used for marking must not be an upsert that rewrites checksums.
    assert "DO NOTHING" in migrate.MARK_APPLIED_SQL
    assert "DO UPDATE" not in migrate.MARK_APPLIED_SQL


# --------------------------------------------------- pooled -> direct host
def test_neon_pooler_host_switched_to_direct():
    url = "postgresql://u:pw@ep-snowy-rain-abc123-pooler.c-5.eu-central-1.aws.neon.tech/neondb?sslmode=require"
    parts = parse_dsn(migrate.to_direct_dsn(url))
    assert parts["host"] == "ep-snowy-rain-abc123.c-5.eu-central-1.aws.neon.tech"
    # Everything else is kept.
    assert (parts["user"], parts["password"], parts["dbname"], parts["sslmode"]) == ("u", "pw", "neondb", "require")


@pytest.mark.parametrize("url", [
    "postgresql://u:pw@localhost:5432/x",
    "postgresql://u:pw@ep-snowy-rain-abc123.c-5.eu-central-1.aws.neon.tech/neondb",  # already direct
])
def test_non_pooled_url_unchanged(url):
    assert migrate.to_direct_dsn(url) == url


# ----------------------------------------------------------- advisory lock
class FakeCursor:
    """Minimal psycopg2 cursor stand-in that records executed SQL."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if "advisory_unlock" in sql and self.conn.unlock_fails:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        self.conn.executed.append(sql)

    def fetchone(self):
        return (self.conn.lock_free,)


class FakeConn:
    """Connection stand-in: `lock_free` decides what pg_try_advisory_lock returns."""

    def __init__(self, lock_free, closed=0, unlock_fails=False):
        self.lock_free = lock_free
        self.closed = closed            # psycopg2: 0 = open, non-zero = closed
        self.unlock_fails = unlock_fails  # simulate a connection lost mid-run
        self.autocommit = False
        self.executed = []

    def cursor(self):
        return FakeCursor(self)


def test_advisory_lock_refuses_when_held_elsewhere():
    conn = FakeConn(lock_free=False)
    with pytest.raises(migrate.MigrationError, match="holds the lock"):
        with migrate.advisory_lock(conn):
            pytest.fail("the body must not run without the lock")
    # Never acquired, so never released.
    assert not any("advisory_unlock" in s for s in conn.executed)


def test_advisory_lock_released_even_when_body_fails():
    conn = FakeConn(lock_free=True)
    with pytest.raises(RuntimeError):
        with migrate.advisory_lock(conn):
            raise RuntimeError("migration failed")
    assert "advisory_unlock" in conn.executed[-1]


def test_failed_unlock_does_not_hide_the_original_error():
    # Connection lost mid-run: the unlock fails too, but the caller must
    # still see the real MigrationError, not the OperationalError.
    conn = FakeConn(lock_free=True, unlock_fails=True)
    with pytest.raises(migrate.MigrationError, match="V002 failed"):
        with migrate.advisory_lock(conn):
            raise migrate.MigrationError("V002 failed")


def test_no_unlock_attempt_on_closed_connection():
    conn = FakeConn(lock_free=True)
    with migrate.advisory_lock(conn):
        conn.closed = 2  # psycopg2 marks a broken connection as closed
    assert not any("advisory_unlock" in s for s in conn.executed)


# ------------------------------------------- secrets never reach the logs
@pytest.mark.parametrize("bad", [
    "host=ep-x-pooler.neon.tech password=FakePw999 dbname",  # missing "="
    "host=ep-x-pooler.neon.tech password='FakePw999",       # unterminated quote
])
def test_malformed_connection_string_error_hides_the_value(bad):
    with pytest.raises(migrate.MigrationError) as info:
        migrate.to_direct_dsn(bad)
    assert "FakePw999" not in str(info.value)
    assert info.value.__suppress_context__  # original libpq message dropped


def test_main_reports_malformed_url_as_one_clean_line(monkeypatch, capsys):
    monkeypatch.setattr(migrate, "load_dotenv", lambda: None)  # ignore the real .env
    monkeypatch.setenv("TEST_DATABASE_URL", "host=h password=FakePw999 dbname")
    assert migrate.main([]) == 1
    err = capsys.readouterr().err
    assert err.startswith("ERROR: TEST_DATABASE_URL:")
    assert "FakePw999" not in err


# -------------------------------------------------- the repo's real files
def test_repo_sql_files_pass_the_runners_checks():
    # Fails CI if anyone adds BEGIN/COMMIT, a bad file name or a duplicate
    # version to the real sql/ folders.
    migrate.discover_versioned()
    migrate.discover_repeatable()
    migrate.load_script(migrate.BASELINE_FILE, "B", "")
