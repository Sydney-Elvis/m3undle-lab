"""M3Undle's SQLite-specific fresh-state implementation."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path

from agent import common as lab_common
from agent.database.plugin import DatabasePlugin


# The folder in the runtime directory that compose mounts as /data. Unset means "data".
DATA_FOLDER_ENV = "LAB_DATA_FOLDER"


def data_dir() -> Path:
    """Where the M3Undle that this command starts keeps its data."""
    return lab_common.runtime_dir() / (os.environ.get(DATA_FOLDER_ENV) or "data")


@contextlib.contextmanager
def separate_test_data() -> Iterator[None]:
    """Everything started in here uses test-data/, so suites never touch what ``lab up`` uses."""
    os.environ[DATA_FOLDER_ENV] = "test-data"
    # Created here, because Docker would create it as root.
    data_dir().mkdir(parents=True, exist_ok=True)
    try:
        yield
    finally:
        del os.environ[DATA_FOLDER_ENV]


class M3UndleDatabase(DatabasePlugin):
    """Delete only M3Undle's SQLite database files for ``recreate --fresh`` and test runs."""

    def reset(self) -> None:
        directory = data_dir()
        removed: list[str] = []
        for name in ("m3undle.db", "m3undle.db-shm", "m3undle.db-wal"):
            path = directory / name
            if path.exists():
                path.unlink()
                removed.append(name)
        print(
            f"Reset M3Undle database ({', '.join(removed) if removed else 'no existing database files'}).",
            flush=True,
        )

