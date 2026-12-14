"""Schema drift: every SQLAlchemy table and column must exist in TutoriaApi's schema.

TutoriaApi's EF migrations own the database (CLAUDE.md, "Database Changes"). The snapshot
schema/ef_schema.json is exported from them by tutoria-api/scripts/export_ef_schema.py; re-run
it after a TutoriaApi migration (it writes this repo and tutoria-worker). Python may map a
subset of a table's columns, never a column or table EF does not know about.

The same test file lives in tutoria-api and tutoria-worker.
"""
import importlib
import json
import pkgutil
from pathlib import Path

import pytest

import app.models
from app.models.base import Base

SCHEMA_FILE = Path(__file__).resolve().parent.parent / "schema" / "ef_schema.json"

# Tables that are not EF entities: TutoriaApi creates them with raw SQL in its migrations
# (migrationBuilder.Sql), so they are absent from the model snapshot. Their columns are
# checked against "raw_sql_tables", which the exporter rebuilds by replaying those
# migrations' CREATE/ALTER TABLE statements. Listing a table here is a deliberate decision.
RAW_SQL_TABLES = {
    # Question bank. AddLegacyAndPythonTables + MoveActivitiesToCourseScope (CourseId,
    # ModuleId nullable) + AddQuizIsActive. Python owns the rows; EF never mapped it.
    "Quizzes",
    # Legacy per-role user tables still read by Python auth (AddLegacyAndPythonTables).
    "SuperAdmins",
    "Professors",
    "Students",
    # UP Business game (AddLegacyAndPythonTables).
    "UpBusinessTeams",
    "UpBusinessReports",
    # Chat request log (AddUpdatedAtTriggers + AddLogsUserTypeAndFileName).
    "Logs",
}

# Known drift accepted on purpose: {table: {column: reason}}. Keep empty unless a mismatch
# cannot be fixed yet; the test also fails when an entry here stops being drift.
KNOWN_DRIFT: dict[str, dict[str, str]] = {}


def _load_all_models():
    for module in pkgutil.iter_modules(app.models.__path__):
        importlib.import_module(f"app.models.{module.name}")


@pytest.fixture(scope="module")
def ef_schema():
    return json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def python_tables():
    _load_all_models()
    return dict(Base.metadata.tables)


def _known_columns(ef_schema, table):
    if table in ef_schema["tables"]:
        return set(ef_schema["tables"][table]["columns"])
    if table in RAW_SQL_TABLES and table in ef_schema["raw_sql_tables"]:
        return set(ef_schema["raw_sql_tables"][table]["columns"])
    return None


def test_snapshot_file_is_present_and_generated(ef_schema):
    assert ef_schema["tables"], "schema/ef_schema.json has no tables"
    assert "export_ef_schema.py" in ef_schema["_comment"]


def test_raw_sql_allowlist_matches_the_snapshot(ef_schema):
    # An allowlisted table that became an EF entity (or was dropped) must leave the list.
    assert not RAW_SQL_TABLES & set(ef_schema["tables"]), "now EF entities: drop them from RAW_SQL_TABLES"
    missing = RAW_SQL_TABLES - set(ef_schema["raw_sql_tables"])
    assert not missing, f"raw-SQL tables not found in TutoriaApi migrations: {sorted(missing)}"


def test_every_python_table_exists_in_tutoria_api(ef_schema, python_tables):
    unknown = sorted(t for t in python_tables if _known_columns(ef_schema, t) is None)
    assert not unknown, (
        f"SQLAlchemy tables that TutoriaApi does not create: {unknown}. Add the EF entity + migration "
        "in TutoriaApi and re-export schema/ef_schema.json (scripts/export_ef_schema.py in tutoria-api)."
    )


def test_every_python_column_exists_in_tutoria_api(ef_schema, python_tables):
    drift = {}
    for name, table in python_tables.items():
        known = _known_columns(ef_schema, name)
        if known is None:
            continue
        extra = {c.name for c in table.columns} - known - set(KNOWN_DRIFT.get(name, {}))
        if extra:
            drift[name] = sorted(extra)
    assert not drift, (
        f"SQLAlchemy columns that TutoriaApi does not have: {drift}. Fix the model, or add the column "
        "with a TutoriaApi migration and re-export schema/ef_schema.json."
    )


def test_known_drift_is_still_drift(ef_schema, python_tables):
    stale = [
        f"{table}.{column}"
        for table, columns in KNOWN_DRIFT.items()
        for column in columns
        if table not in python_tables
        or column not in python_tables[table].c
        or column in (_known_columns(ef_schema, table) or set())
    ]
    assert not stale, f"KNOWN_DRIFT entries that are fixed now; remove them: {stale}"
