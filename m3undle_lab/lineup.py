"""Reading what M3Undle has published, for suites that compare lineups.

Also answers what the build under test supports, so suites can skip on older
versions instead of failing them. The multi-source work arrived in steps:

  has_multi_source     combined lineups and stored stream keys
  has_backup_sources   assigning backups, fallback at tune time, and rebuilding
                       the lineup when a provider is disabled or deleted
  has_provider_order   reordering a profile's providers, and taking a channel's
                       guide from its backup
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import tempfile
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agent import common as lab_common

from m3undle_lab.api import M3UndleClient

MULTI_SOURCE_MIGRATION = "AddPublishedChannelIdentity"
_ATTRIBUTE = re.compile(r'([\w-]+)="([^"]*)"')


@dataclass(frozen=True)
class Entry:
    name: str
    group: str
    number: str
    guide_id: str
    url_path: str


def parse_m3u(text: str) -> list[Entry]:
    entries: list[Entry] = []
    info: str | None = None
    for line in (raw.strip() for raw in text.splitlines()):
        if line.startswith("#EXTINF"):
            info = line
        elif info and line and not line.startswith("#"):
            attributes = dict(_ATTRIBUTE.findall(info))
            entries.append(Entry(
                name=_ATTRIBUTE.sub("", info).split(",", 1)[-1].strip(),
                group=attributes.get("group-title", ""),
                number=attributes.get("tvg-chno", ""),
                guide_id=attributes.get("tvg-id", ""),
                # The part of the URL a client keeps, without the host.
                url_path=urllib.parse.urlparse(line).path,
            ))
            info = None
    return entries


def published(client: M3UndleClient) -> dict[str, Entry]:
    """The published lineup by channel name."""
    status, body = client.download_bytes("/m3u/m3undle.m3u", timeout=60.0)
    if status != 200:
        raise RuntimeError(f"M3U download returned {status}")
    return {entry.name: entry for entry in parse_m3u(body.decode("utf-8", errors="replace"))}


def has_multi_source(data_dir: Path | None = None) -> bool:
    """True when the running build has applied the multi-source migration.

    Read from a copy of the database, so a live WAL is never opened in place.
    """
    source = (data_dir or lab_common.runtime_data_dir()) / "m3undle.db"
    with tempfile.TemporaryDirectory() as temp:
        for suffix in ("", "-wal"):
            path = source.with_name(source.name + suffix)
            if suffix == "" or path.exists():
                shutil.copyfile(path, Path(temp) / path.name)
        connection = sqlite3.connect(Path(temp) / source.name)
        try:
            row = connection.execute(
                "SELECT 1 FROM __EFMigrationsHistory WHERE MigrationId LIKE ?",
                (f"%{MULTI_SOURCE_MIGRATION}",),
            ).fetchone()
        finally:
            connection.close()
    return row is not None


def _supports(status: int, expected: int, what: str) -> bool:
    """Older builds have no such route. Anything else unexpected is a fault, not an old build."""
    if status == expected:
        return True
    if status in (404, 405):
        return False
    raise RuntimeError(f"Checking for {what} returned an unexpected {status}")


def has_backup_sources(client: M3UndleClient) -> bool:
    # An unknown profile has no published channels, so this needs no setup.
    status, _ = client.get("/api/v1/profiles/capability-check/published-channels")
    return _supports(status, 200, "backup sources")


def has_provider_order(client: M3UndleClient) -> bool:
    """Needs a profile with a provider: the empty order is then refused and changes nothing."""
    status, _ = client._request(
        "PUT", f"/api/v1/profiles/{client.profile_id}/provider-order", body={"providerIds": []},
    )
    return _supports(status, 400, "provider order")


def wait_published(
    client: M3UndleClient, accept: Callable[[dict[str, Entry]], bool], *, timeout_seconds: float = 60.0,
) -> tuple[bool, dict[str, Entry]]:
    """Wait for a lineup M3Undle publishes by itself. Returns whether it came, and the last one read."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        entries = published(client)
        if accept(entries):
            return True, entries
        if time.monotonic() >= deadline:
            return False, entries
        time.sleep(1.0)


def refresh(client: M3UndleClient) -> None:
    """Fetch every provider and wait for the run to end, whatever its outcome."""
    client.wait_snapshot_idle(timeout_seconds=180.0)
    previous = str(client.get_snapshot_status_info().get("startedUtc") or "")
    client.trigger_refresh()
    client.poll_snapshot_status(previous_started_utc=previous)
    client.wait_snapshot_idle(timeout_seconds=180.0)


def build(client: M3UndleClient) -> None:
    client.wait_snapshot_idle(timeout_seconds=180.0)
    client.build_snapshot()
    if not client.poll_build_completion(str(client.profile_id)):
        raise RuntimeError("Snapshot build did not complete")


def number_groups(client: M3UndleClient) -> None:
    """Give every group without one a number range, so published numbers can be compared.

    Groups are ranged by name, so two providers' groups of the same name compete for it.
    """
    status, filters = client.get(f"/api/v1/profiles/{client.profile_id}/group-filters")
    if status != 200 or not isinstance(filters, list):
        raise RuntimeError(f"get group-filters failed {status}: {filters}")
    names = sorted({str(f.get("providerGroupRawName")) for f in filters})
    for item in filters:
        if item.get("autoNumStart") is not None:
            continue
        start = 100 * (names.index(str(item.get("providerGroupRawName"))) + 1)
        status, body = client._request(
            "PATCH",
            f"/api/v1/profiles/{client.profile_id}/group-filters/{item['profileGroupFilterId']}",
            body={"autoNumStart": start, "autoNumEnd": start + 99},
        )
        if status != 200:
            raise RuntimeError(f"numbering a group failed {status}: {body}")
