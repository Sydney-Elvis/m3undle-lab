"""Keep a lab run from destroying the setup that was there before it.

Suites delete every provider, create profiles, change settings and switch the
active profile. ``lab run`` therefore saves the database, runs the suites on an
empty one, and puts the saved one back afterwards. A save that is still here
when the next deploy starts means the last run was killed, or used ``--keep``;
it is restored then.

Everything here needs the container to be STOPPED; commands.py sees to that.
Stdlib only, so it can be unit-tested without Docker.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from .db_maintenance import DB_NAME

MANIFEST_NAME = "saved-state.json"


class SavedState:
    def __init__(self, runtime_dir: Path, data_dir: Path) -> None:
        self.path = runtime_dir / "saved-state"
        #: The save most recently restored, kept as a manual fallback.
        self.previous = runtime_dir / "saved-state.previous"
        self._partial = runtime_dir / "saved-state.partial"
        self.data_dir = data_dir

    @property
    def pending(self) -> bool:
        return self.path.is_dir()

    def save(self) -> None:
        """Copy the database. The save only appears under its final name once it is complete."""
        if self.pending:
            raise RuntimeError(f"{self.path} already holds an unrestored setup; refusing to overwrite it")
        shutil.rmtree(self._partial, ignore_errors=True)
        self._partial.mkdir(parents=True)
        os.chmod(self._partial, 0o700)  # the database holds credentials

        source = self.data_dir / DB_NAME
        has_database = source.is_file()
        if has_database:
            copy = self._partial / DB_NAME
            shutil.copyfile(source, copy)
            wal = source.with_name(DB_NAME + "-wal")
            if wal.is_file() and wal.stat().st_size > 0:
                # Not shut down cleanly: committed rows are still in the WAL.
                shutil.copyfile(wal, copy.with_name(DB_NAME + "-wal"))
            conn = sqlite3.connect(copy)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                check = conn.execute("PRAGMA quick_check").fetchone()[0]
            finally:
                conn.close()
            if check != "ok":
                raise RuntimeError(f"The lab database failed its integrity check, so it was not saved: {check}")
        manifest = {"saved_at": datetime.now(UTC).isoformat(), "has_database": has_database}
        (self._partial / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
        os.replace(self._partial, self.path)

    def restore(self) -> None:
        """Put the saved database back. A failure part-way leaves the save in place to retry."""
        manifest = json.loads((self.path / MANIFEST_NAME).read_text(encoding="utf-8"))
        target = self.data_dir / DB_NAME
        work = self.data_dir / (DB_NAME + ".lab-restore")
        if manifest["has_database"]:
            shutil.copyfile(self.path / DB_NAME, work)
            self._forget_missing_snapshots(work)
            # The container may run as another user; see db_maintenance.writable_database().
            os.chmod(work, 0o666)
        for suffix in ("-wal", "-shm"):
            target.with_name(DB_NAME + suffix).unlink(missing_ok=True)
        if manifest["has_database"]:
            os.replace(work, target)
        else:
            target.unlink(missing_ok=True)
        shutil.rmtree(self.previous, ignore_errors=True)
        os.replace(self.path, self.previous)

    def _exists_on_host(self, container_path: str) -> bool:
        """Files outside the /data bind mount went away with the old container."""
        prefix = "/data/"
        return container_path.startswith(prefix) and (self.data_dir / container_path[len(prefix):]).is_file()

    def _forget_missing_snapshots(self, database: Path) -> None:
        """Drop snapshot rows whose files a suite deleted (backup-restore empties the directory).

        With no snapshot on record M3Undle refreshes at startup; with a row that
        points nowhere it would consider itself current and serve no lineup.
        """
        conn = sqlite3.connect(database)
        try:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='snapshots'").fetchone():
                return
            missing = [
                (snapshot_id,)
                for snapshot_id, path in conn.execute("SELECT snapshot_id, channel_index_path FROM snapshots")
                if not self._exists_on_host(path)
            ]
            conn.executemany("DELETE FROM snapshots WHERE snapshot_id = ?", missing)
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        finally:
            conn.close()
