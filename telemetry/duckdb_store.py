"""DuckDB analytics store built from the JSONL telemetry archives.

The monitor keeps appending to the JSONL files in ``data/`` (they stay the
source of truth). This module copies them into a single DuckDB database,
``data/sigen.duckdb``, so analysis can use fast SQL instead of re-parsing
JSON in every script.

Syncing is incremental: for each JSONL file the byte offset already loaded is
remembered, and only complete new lines after it are read. A full rebuild
happens when the database is missing, when a file shrank (rotated or
truncated), when an incremental load fails (e.g. a new field the table does
not have), or when the last full build is older than ``FULL_REBUILD_AFTER``
so new fields are picked up.

Only one process may open a DuckDB file for writing, which is why the monitor
does not write here directly. Concurrent syncs (cron and a manual query) are
serialised with a lock file; if someone holds the database open, the sync is
skipped and the next one catches up.
"""

from __future__ import annotations

import fcntl
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DEFAULT_DB_PATH = DATA_DIR / "sigen.duckdb"
FULL_REBUILD_AFTER = timedelta(days=1)


@dataclass(frozen=True)
class Source:
    """A JSONL archive loaded into one table."""

    table: str
    files: tuple[str, ...]  # relative to the data dir, oldest first


SOURCES: tuple[Source, ...] = (
    Source(
        "inverter_telemetry",
        ("imported-local-2026-04-18/inverter_telemetry.jsonl", "inverter_telemetry.jsonl"),
    ),
    Source(
        "mode_change_events",
        ("imported-local-2026-04-18/mode_change_events.jsonl", "mode_change_events.jsonl"),
    ),
    Source(
        "forecast_comparisons",
        ("imported-local-2026-04-18/forecast_comparisons.jsonl", "forecast_comparisons.jsonl"),
    ),
    Source("forecast_solar_readings", ("forecast_solar_readings.jsonl",)),
    Source("solcast_readings", ("solcast_readings.jsonl",)),
    Source("zappi_telemetry", ("zappi_telemetry.jsonl",)),
    Source("tapo_telemetry", ("tapo_telemetry.jsonl",)),
)

# Tidy views over the raw (nested) tables. Timestamps are TIMESTAMPTZ; set
# ``SET TimeZone='Europe/Dublin'`` (query.py does) to see local times.
VIEWS: dict[str, str] = {
    "inverter": """
        SELECT captured_at::TIMESTAMPTZ AS ts,
               operational_mode AS mode,
               energy_flow.batterySoc AS soc,
               energy_flow.pvPower AS pv_kw,
               energy_flow.loadPower AS load_kw,
               energy_flow.batteryPower AS battery_kw,
               energy_flow.buySellPower AS grid_kw,
               derived.extracted_metrics.grid_import_kw AS import_kw,
               derived.extracted_metrics.grid_export_kw AS export_kw,
               energy_flow.pvDayNrg AS pv_day_kwh,
               derived.likely_clipping AS likely_clipping
        FROM inverter_telemetry""",
    "mode_changes": """
        SELECT captured_at::TIMESTAMPTZ AS ts, period, current_mode,
               requested_mode_label AS requested_mode, success, simulated,
               reason, error
        FROM mode_change_events""",
    "zappi": """
        SELECT captured_at::TIMESTAMPTZ AS ts,
               live_status.status_text AS status,
               live_status.mode_text AS mode,
               live_status.is_charging AS is_charging,
               live_status.charge_power_w AS charge_w,
               live_status.diverted_power_w AS diverted_w,
               live_status.session_energy_kwh AS session_kwh
        FROM zappi_telemetry""",
    "tapo": """
        SELECT captured_at::TIMESTAMPTZ AS ts,
               live_status.is_on AS is_on,
               live_status.power_w AS power_w,
               live_status.today_kwh AS today_kwh,
               live_status.month_kwh AS month_kwh
        FROM tapo_telemetry""",
    "daily_solar": """
        SELECT ts::DATE AS day, max(pv_day_kwh) AS pv_kwh
        FROM inverter GROUP BY 1""",
}

_READ_OPTS = "format='newline_delimited', union_by_name=true, ignore_errors=true"


def _sql_str(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _table_exists(con: duckdb.DuckDBPyConnection, name: str) -> bool:
    return bool(
        con.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = ?", [name]
        ).fetchone()[0]
    )


def _create_views(con: duckdb.DuckDBPyConnection) -> None:
    for name, query in VIEWS.items():
        try:
            con.execute(f"CREATE OR REPLACE VIEW {name} AS {query}")
        except duckdb.Error:
            # A source table may be missing or lack a column on a fresh install.
            con.execute(f"DROP VIEW IF EXISTS {name}")


def _complete_size(path: Path) -> int:
    """Byte length of the file up to and including its last newline."""
    size = path.stat().st_size
    if size == 0:
        return 0
    with path.open("rb") as handle:
        pos = size
        while pos > 0:
            step = min(65536, pos)
            pos -= step
            handle.seek(pos)
            chunk = handle.read(step)
            idx = chunk.rfind(b"\n")
            if idx != -1:
                return pos + idx + 1
    return 0


def full_rebuild(db_path: Path = DEFAULT_DB_PATH, data_dir: Path = DATA_DIR) -> None:
    """Rebuild the whole database from the JSONL files (atomic replace)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(suffix=".duckdb", dir=db_path.parent)
    os.close(fd)
    os.unlink(tmp_name)  # DuckDB must create the file itself
    tmp_path = Path(tmp_name)
    try:
        con = duckdb.connect(str(tmp_path))
        con.execute(
            "CREATE TABLE _sync (file VARCHAR PRIMARY KEY, offset_bytes BIGINT)"
        )
        con.execute("CREATE TABLE _meta (key VARCHAR PRIMARY KEY, value VARCHAR)")
        for source in SOURCES:
            present = [(f, data_dir / f) for f in source.files if (data_dir / f).exists()]
            # Snapshot sizes first so lines appended mid-build are picked up next sync.
            sizes = {f: _complete_size(p) for f, p in present}
            present = [(f, p) for f, p in present if sizes[f] > 0]
            if not present:
                continue
            file_list = "[" + ", ".join(_sql_str(p) for _, p in present) + "]"
            con.execute(
                f"CREATE TABLE {source.table} AS "
                f"SELECT * FROM read_json_auto({file_list}, {_READ_OPTS}, sample_size=-1)"
            )
            for rel, _ in present:
                con.execute("INSERT INTO _sync VALUES (?, ?)", [rel, sizes[rel]])
        con.execute(
            "INSERT INTO _meta VALUES ('last_full_build', ?)",
            [datetime.now(timezone.utc).isoformat()],
        )
        _create_views(con)
        con.close()
        os.replace(tmp_path, db_path)
        wal = Path(str(db_path) + ".wal")
        if wal.exists():
            wal.unlink()
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _needs_full_rebuild(con: duckdb.DuckDBPyConnection) -> bool:
    if not _table_exists(con, "_meta") or not _table_exists(con, "_sync"):
        return True
    row = con.execute("SELECT value FROM _meta WHERE key = 'last_full_build'").fetchone()
    if row is None:
        return True
    last = datetime.fromisoformat(row[0])
    return datetime.now(timezone.utc) - last > FULL_REBUILD_AFTER


def _incremental_sync(con: duckdb.DuckDBPyConnection, data_dir: Path) -> bool:
    """Append new lines to each table. Returns False if a full rebuild is needed."""
    offsets = dict(con.execute("SELECT file, offset_bytes FROM _sync").fetchall())
    for source in SOURCES:
        for rel in source.files:
            path = data_dir / rel
            if not path.exists():
                continue
            done = offsets.get(rel)
            end = _complete_size(path)
            if done is None:
                if end == 0:
                    continue
                return False  # a file appeared that was never loaded
            if end < done:
                return False  # file shrank: rotated or truncated
            if end == done:
                continue
            with path.open("rb") as handle:
                handle.seek(done)
                chunk = handle.read(end - done)
            fd, tmp_name = tempfile.mkstemp(suffix=".jsonl")
            try:
                with os.fdopen(fd, "wb") as tmp:
                    tmp.write(chunk)
                con.execute(
                    f"INSERT INTO {source.table} BY NAME "
                    f"SELECT * FROM read_json_auto({_sql_str(tmp_name)}, {_READ_OPTS})"
                )
            except duckdb.Error:
                return False  # schema drift (new field/type): rebuild
            finally:
                os.unlink(tmp_name)
            con.execute("UPDATE _sync SET offset_bytes = ? WHERE file = ?", [end, rel])
    return True


def sync(
    db_path: Path = DEFAULT_DB_PATH, data_dir: Path = DATA_DIR, *, rebuild: bool = False
) -> str:
    """Bring the database up to date with the JSONL files.

    Returns "rebuilt", "incremental", or "busy" (another process has the
    database open, so nothing was changed).
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{db_path}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _sync_locked(db_path, data_dir, rebuild)


def _sync_locked(db_path: Path, data_dir: Path, rebuild: bool) -> str:
    if rebuild or not db_path.exists():
        full_rebuild(db_path, data_dir)
        return "rebuilt"
    try:
        con = duckdb.connect(str(db_path))
    except duckdb.IOException:
        return "busy"
    try:
        if _needs_full_rebuild(con):
            ok = False
        else:
            con.execute("BEGIN TRANSACTION")
            ok = _incremental_sync(con, data_dir)
            con.execute("COMMIT" if ok else "ROLLBACK")
    finally:
        con.close()
    if not ok:
        full_rebuild(db_path, data_dir)
        return "rebuilt"
    return "incremental"


def connect(
    db_path: Path = DEFAULT_DB_PATH, data_dir: Path = DATA_DIR, *, refresh: bool = True
) -> duckdb.DuckDBPyConnection:
    """Sync (unless refresh=False) and return a read-only connection."""
    if refresh or not db_path.exists():
        sync(db_path, data_dir)
    for attempt in range(60):
        try:
            con = duckdb.connect(str(db_path), read_only=True)
            break
        except duckdb.IOException:  # a sync is writing; wait for it
            if attempt == 59:
                raise
            time.sleep(0.5)
    con.execute("SET TimeZone = 'Europe/Dublin'")
    return con
