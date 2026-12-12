"""Tests for the DuckDB analytics store (telemetry/duckdb_store.py)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

from telemetry import duckdb_store as store


def _write(path: Path, rows: list[dict], mode: str = "w") -> None:
    with path.open(mode) as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def _row(ts: str, kwh: float, **extra) -> dict:
    return {
        "captured_at": ts,
        "live_status": {"is_on": True, "power_w": 100.0, "today_kwh": kwh, "month_kwh": kwh},
        **extra,
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(
        store, "SOURCES", (store.Source("tapo_telemetry", ("old/tapo.jsonl", "tapo.jsonl")),)
    )
    (data / "old").mkdir()
    _write(data / "old" / "tapo.jsonl", [_row("2026-01-01T00:00:00+00:00", 1.0)])
    _write(data / "tapo.jsonl", [_row("2026-01-02T00:00:00+00:00", 2.0)])
    return data, tmp_path / "test.duckdb"


def _count(db: Path) -> int:
    con = duckdb.connect(str(db), read_only=True)
    try:
        return con.execute("SELECT count(*) FROM tapo").fetchone()[0]
    finally:
        con.close()


def test_first_sync_builds_tables_and_views(env):
    data, db = env
    assert store.sync(db, data) == "rebuilt"
    assert _count(db) == 2


def test_appended_lines_load_incrementally(env):
    data, db = env
    store.sync(db, data)
    _write(data / "tapo.jsonl", [_row("2026-01-03T00:00:00+00:00", 3.0)], mode="a")
    assert store.sync(db, data) == "incremental"
    assert _count(db) == 3
    assert store.sync(db, data) == "incremental"  # nothing new: no duplicates
    assert _count(db) == 3


def test_partial_last_line_is_not_loaded_until_complete(env):
    data, db = env
    store.sync(db, data)
    line = json.dumps(_row("2026-01-03T00:00:00+00:00", 3.0))
    with (data / "tapo.jsonl").open("a") as handle:
        handle.write(line[:20])
    store.sync(db, data)
    assert _count(db) == 2
    with (data / "tapo.jsonl").open("a") as handle:
        handle.write(line[20:] + "\n")
    store.sync(db, data)
    assert _count(db) == 3


def test_new_field_triggers_rebuild(env):
    data, db = env
    store.sync(db, data)
    _write(data / "tapo.jsonl", [_row("2026-01-03T00:00:00+00:00", 3.0, new_field=1)], mode="a")
    assert store.sync(db, data) == "rebuilt"
    con = duckdb.connect(str(db), read_only=True)
    assert con.execute("SELECT count(new_field) FROM tapo_telemetry").fetchone()[0] == 1
    con.close()


def test_truncated_file_triggers_rebuild(env):
    data, db = env
    store.sync(db, data)
    _write(data / "tapo.jsonl", [])
    assert store.sync(db, data) == "rebuilt"
    assert _count(db) == 1


def test_sync_is_skipped_while_another_process_reads(env):
    data, db = env
    store.sync(db, data)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import duckdb,sys; c=duckdb.connect(sys.argv[1], read_only=True); "
            "print('ready', flush=True); sys.stdin.read()",
            str(db),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "ready"
        assert store.sync(db, data) == "busy"
    finally:
        holder.communicate("")
