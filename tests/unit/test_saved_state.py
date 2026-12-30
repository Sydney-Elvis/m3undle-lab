import contextlib
import shutil
import sqlite3

import pytest

from m3undle_lab.saved_state import SavedState


@pytest.fixture
def state(tmp_path):
    (tmp_path / "data").mkdir()
    return SavedState(tmp_path, tmp_path / "data")


def _execute(path, *statements):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        for statement in statements:
            conn.execute(statement)
        conn.commit()


def _names(path, table="profiles"):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return [row[0] for row in conn.execute(f"SELECT * FROM {table}")]


def _database(state):
    path = state.data_dir / "m3undle.db"
    _execute(path, "CREATE TABLE profiles (name TEXT)", "INSERT INTO profiles VALUES ('mine')")
    return path


def test_restore_undoes_the_run_and_ignores_its_wal(state):
    database = _database(state)
    state.save()
    _execute(database, "DELETE FROM profiles", "INSERT INTO profiles VALUES ('hls-test-1')")
    database.with_name("m3undle.db-wal").write_bytes(b"left by a killed container")
    state.restore()
    assert not database.with_name("m3undle.db-wal").exists()
    assert _names(database) == ["mine"]
    assert not state.pending
    assert _names(state.previous / "m3undle.db") == ["mine"]


def test_save_includes_rows_still_in_the_wal(state):
    database = _database(state)
    live = sqlite3.connect(database)
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("INSERT INTO profiles VALUES ('recent')")
    live.commit()
    state.save()
    live.close()
    assert _names(state.path / "m3undle.db") == ["mine", "recent"]


def test_an_unrestored_save_is_never_overwritten(state):
    _database(state)
    state.save()
    with pytest.raises(RuntimeError, match="refusing"):
        state.save()


def test_corrupt_database_is_not_saved(state):
    (state.data_dir / "m3undle.db").write_bytes(b"not a database" * 100)
    with pytest.raises(sqlite3.DatabaseError):
        state.save()
    assert not state.pending


def test_restoring_an_empty_lab_removes_the_test_database(state):
    state.save()
    database = _database(state)
    state.restore()
    assert not database.exists()


def test_failed_restore_keeps_the_save(state, monkeypatch):
    _database(state)
    state.save()
    monkeypatch.setattr(shutil, "copyfile", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        state.restore()
    assert state.pending


def test_snapshots_without_files_are_forgotten(state):
    database = _database(state)
    _execute(
        database,
        "CREATE TABLE snapshots (snapshot_id TEXT, channel_index_path TEXT)",
        "INSERT INTO snapshots VALUES ('kept', '/data/snapshots/m3undle/kept/index'),"
        " ('gone', '/data/snapshots/m3undle/gone/index'), ('outside', '/app/snapshots/m3undle/outside/index')",
    )
    kept = state.data_dir / "snapshots" / "m3undle" / "kept"
    kept.mkdir(parents=True)
    (kept / "index").touch()
    state.save()
    state.restore()
    assert _names(database, "snapshots") == ["kept"]
