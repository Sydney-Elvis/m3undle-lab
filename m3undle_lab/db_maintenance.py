"""Helpers for the database-maintenance (SQLite compaction) lab suite.

Everything here is plain stdlib so it can be unit-tested without Docker. The
suite seeds reclaimable space *on the host* while the container is stopped:
the lab bind-mounts the data directory, and creating a big freelist through the
product API would need a huge simulator fixture.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

MIB = 1024 * 1024
DB_NAME = "m3undle.db"
MARKER_NAME = "database-compaction.json"
FILLER_TABLE = "lab_compaction_filler"
# Mirrors the product's "worth compacting at all" floor (DatabaseStorageStats.HasReclaimableSpace).
MIN_RECLAIMABLE_BYTES = MIB


def maintenance_api_capability(status: int, body: object) -> tuple[str, str]:
    """Classify GET /api/v1/maintenance/database so older images skip the suite."""
    if status == 404:
        return "unsupported", "Database maintenance API is not present in this M3Undle build"
    if status == 200 and isinstance(body, dict) and isinstance(body.get("storage"), dict):
        return "supported", "Database maintenance API is available"
    return "error", f"Database maintenance capability probe returned status={status} body={body}"


@contextlib.contextmanager
def writable_database(db_path: Path) -> Iterator[Path]:
    """Yield a path the current user can write, then swap it over ``db_path``.

    The container usually creates the database as root inside a bind mount, so
    the host user can read it but SQLite cannot write it ("attempt to write a
    readonly database"). The directory is ours, though, and replacing a file
    needs only directory write access. So: copy to a file we own, edit the
    copy, and rename it over the original. The replacement is made world
    writable so the container can still open it whatever user it runs as.

    The container MUST be stopped. Any leftover WAL must be empty (a clean
    shutdown leaves none); a non-empty WAL holds committed data and refusing
    beats silently discarding it.
    """
    if not db_path.is_file():
        raise FileNotFoundError(f"No database at {db_path}")
    for suffix in ("-wal", "-shm"):
        sidecar = db_path.with_name(db_path.name + suffix)
        if not sidecar.exists():
            continue
        if suffix == "-wal" and sidecar.stat().st_size > 0:
            raise RuntimeError(f"{sidecar} is not empty; the database was not shut down cleanly")
        sidecar.unlink()
    work = db_path.with_name(db_path.name + ".lab-edit")
    work.unlink(missing_ok=True)
    shutil.copyfile(db_path, work)
    try:
        yield work
        for suffix in ("-wal", "-shm", "-journal"):
            work.with_name(work.name + suffix).unlink(missing_ok=True)
        os.chmod(work, 0o666)
        os.replace(work, db_path)
    finally:
        work.unlink(missing_ok=True)


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Open read-only, falling back to immutable when a root-owned -shm blocks WAL reads.

    Immutable is only safe because callers read while the app is idle (no
    writer, WAL already truncated), which the suite asserts separately.
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    try:
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return conn
    except sqlite3.OperationalError:
        conn.close()
    return sqlite3.connect(f"file:{db_path}?immutable=1", uri=True, timeout=30)


def seed_reclaimable_database(db_path: Path, *, total_mb: int, delete_fraction: float = 0.6) -> dict[str, int]:
    """Add a filler table to an existing M3Undle database, then delete most of it.

    Pages freed by the delete go to SQLite's freelist, which is exactly the
    state compaction reclaims. The container MUST be stopped: this opens the
    database directly. Leaves the file checkpointed with no WAL behind.
    Returns the observed page statistics.
    """
    if not db_path.is_file():
        raise FileNotFoundError(f"No database at {db_path}")
    if not 0.0 < delete_fraction < 1.0:
        raise ValueError("delete_fraction must be between 0 and 1 (exclusive)")
    if total_mb < 2:
        raise ValueError("total_mb must be at least 2")

    chunk = 256 * 1024
    rows = max(2, (total_mb * MIB) // chunk)
    keep = max(1, int(rows * (1.0 - delete_fraction)))
    with writable_database(db_path) as work:
        conn = sqlite3.connect(work, timeout=30)
        try:
            conn.execute(f"CREATE TABLE IF NOT EXISTS {FILLER_TABLE} (id INTEGER PRIMARY KEY, payload BLOB NOT NULL)")
            conn.execute(f"DELETE FROM {FILLER_TABLE}")
            conn.commit()
            for start in range(0, rows, 32):
                batch = [(i, os.urandom(chunk)) for i in range(start, min(rows, start + 32))]
                conn.executemany(f"INSERT INTO {FILLER_TABLE} (id, payload) VALUES (?, ?)", batch)
                conn.commit()
            conn.execute(f"DELETE FROM {FILLER_TABLE} WHERE id >= ?", (keep,))
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            stats = storage_stats(conn)
        finally:
            conn.close()
    return stats


def storage_stats(conn: sqlite3.Connection) -> dict[str, int]:
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return {
        "pageSize": page_size,
        "pageCount": page_count,
        "freelistCount": freelist,
        "allocatedBytes": page_size * page_count,
        "reusableBytes": page_size * freelist,
    }


def host_storage_stats(db_path: Path) -> dict[str, int]:
    """Read page statistics from the host (container should be stopped or idle)."""
    conn = _connect_readonly(db_path)
    try:
        return storage_stats(conn)
    finally:
        conn.close()


def filler_row_count(db_path: Path) -> int:
    conn = _connect_readonly(db_path)
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {FILLER_TABLE}").fetchone()[0])
    finally:
        conn.close()


def integrity_ok(db_path: Path) -> bool:
    conn = _connect_readonly(db_path)
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def remove_filler_table(db_path: Path) -> None:
    """Drop the filler table and compact, so later suites see a normal database."""
    if not db_path.is_file():
        return
    with writable_database(db_path) as work:
        conn = sqlite3.connect(work, timeout=30)
        try:
            conn.execute(f"DROP TABLE IF EXISTS {FILLER_TABLE}")
            conn.commit()
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()


def wal_bytes(data_dir: Path) -> int:
    wal = data_dir / f"{DB_NAME}-wal"
    return wal.stat().st_size if wal.exists() else 0


def file_bytes(data_dir: Path) -> int:
    return (data_dir / DB_NAME).stat().st_size


def find_precompact_files(data_dir: Path) -> list[Path]:
    """Safety checkpoints the product leaves behind only when a run fails."""
    return sorted(data_dir.rglob("m3undle-precompact-*.db"))


def write_stale_running_marker(data_dir: Path) -> Path:
    """Simulate a process that died mid-compaction: a Running record, no live run."""
    marker = data_dir / MARKER_NAME
    staged = marker.with_name(marker.name + ".lab-edit")
    # Write-then-rename: a root-owned marker left by the container cannot be overwritten in place.
    staged.write_text(
        json.dumps(
            {
                "Outcome": "Running",
                "StartedUtc": "2026-01-01T00:00:00Z",
                "CompletedUtc": None,
                "BeforeFileBytes": 1048576,
                "AfterFileBytes": 0,
                "BeforeReusableBytes": 524288,
                "Message": None,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    os.chmod(staged, 0o666)
    os.replace(staged, marker)
    return marker


def remove_marker(data_dir: Path) -> None:
    marker = data_dir / MARKER_NAME
    if marker.exists():
        marker.unlink()


def parse_outcome(status_body: Any) -> str | None:
    """Pull compaction.lastResult.outcome out of a GET response, tolerating shape errors."""
    if not isinstance(status_body, dict):
        return None
    compaction = status_body.get("compaction")
    if not isinstance(compaction, dict):
        return None
    last = compaction.get("lastResult")
    if not isinstance(last, dict):
        return None
    outcome = last.get("outcome")
    return outcome if isinstance(outcome, str) else None
