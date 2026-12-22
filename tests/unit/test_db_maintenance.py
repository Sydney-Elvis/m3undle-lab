"""Unit tests for the database-maintenance lab helpers (no Docker needed)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from m3undle_lab import db_maintenance as dbm


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE Providers (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO Providers (name) VALUES ('keep-me')")
    conn.commit()
    conn.close()


@pytest.mark.parametrize(
    "status, body, expected",
    [
        (404, "", "unsupported"),
        (200, {"storage": {}, "compaction": {}}, "supported"),
        (200, [], "error"),
        (200, {"compaction": {}}, "error"),
        (500, "boom", "error"),
        (401, {}, "error"),
    ],
)
def test_capability_classification(status, body, expected):
    assert dbm.maintenance_api_capability(status, body)[0] == expected


def test_seed_creates_a_large_freelist_and_keeps_existing_data(tmp_path):
    db = tmp_path / dbm.DB_NAME
    _make_db(db)

    stats = dbm.seed_reclaimable_database(db, total_mb=4, delete_fraction=0.75)

    assert stats["reusableBytes"] >= 2 * dbm.MIB
    assert stats["reusableBytes"] < stats["allocatedBytes"]
    assert dbm.file_bytes(tmp_path) >= stats["allocatedBytes"]
    assert dbm.wal_bytes(tmp_path) == 0
    assert dbm.integrity_ok(db)
    assert dbm.filler_row_count(db) > 0
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT name FROM Providers").fetchone()[0] == "keep-me"
    finally:
        conn.close()


def test_seed_is_repeatable(tmp_path):
    db = tmp_path / dbm.DB_NAME
    _make_db(db)
    dbm.seed_reclaimable_database(db, total_mb=2)
    first_rows = dbm.filler_row_count(db)
    dbm.seed_reclaimable_database(db, total_mb=2)
    assert dbm.filler_row_count(db) == first_rows


@pytest.mark.parametrize("fraction", [0.0, 1.0, -0.1, 1.5])
def test_seed_rejects_a_delete_fraction_that_cannot_make_a_freelist(tmp_path, fraction):
    db = tmp_path / dbm.DB_NAME
    _make_db(db)
    with pytest.raises(ValueError):
        dbm.seed_reclaimable_database(db, total_mb=4, delete_fraction=fraction)


def test_seed_refuses_a_missing_database(tmp_path):
    with pytest.raises(FileNotFoundError):
        dbm.seed_reclaimable_database(tmp_path / "nope.db", total_mb=4)


def test_remove_filler_table_returns_the_file_to_its_normal_size(tmp_path):
    db = tmp_path / dbm.DB_NAME
    _make_db(db)
    dbm.seed_reclaimable_database(db, total_mb=4)
    big = dbm.file_bytes(tmp_path)

    dbm.remove_filler_table(db)

    assert dbm.file_bytes(tmp_path) < big // 4
    assert dbm.host_storage_stats(db)["freelistCount"] == 0
    assert dbm.integrity_ok(db)


def test_remove_filler_table_ignores_a_missing_database(tmp_path):
    dbm.remove_filler_table(tmp_path / "nope.db")


def test_find_precompact_files_searches_nested_folders(tmp_path):
    (tmp_path / "backups").mkdir()
    keep = tmp_path / "backups" / "m3undle-precompact-20260101-abcd.db"
    keep.write_bytes(b"x")
    (tmp_path / "backups" / "ordinary.m3undle-backup").write_bytes(b"x")
    assert dbm.find_precompact_files(tmp_path) == [keep]
    assert dbm.find_precompact_files(tmp_path / "missing") == []


def test_stale_marker_is_valid_json_with_the_running_outcome(tmp_path):
    marker = dbm.write_stale_running_marker(tmp_path)
    assert json.loads(marker.read_text())["Outcome"] == "Running"
    dbm.remove_marker(tmp_path)
    assert not marker.exists()
    dbm.remove_marker(tmp_path)  # idempotent


def test_wal_bytes_reports_zero_when_there_is_no_wal(tmp_path):
    assert dbm.wal_bytes(tmp_path) == 0
    (tmp_path / f"{dbm.DB_NAME}-wal").write_bytes(b"1234")
    assert dbm.wal_bytes(tmp_path) == 4


@pytest.mark.parametrize(
    "body, expected",
    [
        ({"compaction": {"lastResult": {"outcome": "Succeeded"}}}, "Succeeded"),
        ({"compaction": {"lastResult": None}}, None),
        ({"compaction": None}, None),
        ({}, None),
        ("not a dict", None),
        ({"compaction": {"lastResult": {"outcome": 3}}}, None),
    ],
)
def test_parse_outcome_tolerates_odd_shapes(body, expected):
    assert dbm.parse_outcome(body) == expected


def test_seed_works_when_the_database_file_is_not_writable_by_us(tmp_path):
    """Container-created (root-owned) databases are read-only to the host user."""
    db = tmp_path / dbm.DB_NAME
    _make_db(db)
    db.chmod(0o444)

    stats = dbm.seed_reclaimable_database(db, total_mb=4, delete_fraction=0.75)

    assert stats["reusableBytes"] >= 2 * dbm.MIB
    assert (db.stat().st_mode & 0o666) == 0o666  # container can still write it
    assert not list(tmp_path.glob("*.lab-edit*"))
    assert dbm.integrity_ok(db)


def test_remove_filler_table_works_on_a_read_only_database(tmp_path):
    db = tmp_path / dbm.DB_NAME
    _make_db(db)
    dbm.seed_reclaimable_database(db, total_mb=4)
    db.chmod(0o444)

    dbm.remove_filler_table(db)

    assert db.stat().st_size < 1 * dbm.MIB
    assert not list(tmp_path.glob("*.lab-edit*"))


def test_a_failed_edit_leaves_the_original_untouched(tmp_path):
    db = tmp_path / dbm.DB_NAME
    _make_db(db)
    original = db.read_bytes()

    with pytest.raises(RuntimeError):
        with dbm.writable_database(db):
            raise RuntimeError("boom")

    assert db.read_bytes() == original
    assert not list(tmp_path.glob("*.lab-edit*"))


def test_a_non_empty_wal_is_refused_rather_than_discarded(tmp_path):
    db = tmp_path / dbm.DB_NAME
    _make_db(db)
    (tmp_path / f"{dbm.DB_NAME}-wal").write_bytes(b"committed-data")

    with pytest.raises(RuntimeError, match="not shut down cleanly"):
        dbm.seed_reclaimable_database(db, total_mb=4)

    assert (tmp_path / f"{dbm.DB_NAME}-wal").exists()
