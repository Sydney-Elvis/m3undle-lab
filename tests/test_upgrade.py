"""Lab suite for upgrading from the last published release to the build under test.

A release that starts open is set up with a lineup, an HDHomeRun tuner and a
playback login, and is then replaced on the same database. What TVs have saved
must keep working, and the passwords that are now required must be on.

Pulls the older image, so it skips without a connection to the registry. Set
M3UNDLE_LAB_UPGRADE_FROM to test another starting version.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from agent import common as lab_common
from agent.suites import suite

from m3undle_lab import access, lineup, stack
from m3undle_lab.api import M3UndleClient
from m3undle_lab.commands import DEFAULT_GHCR_IMAGE
from m3undle_lab.simulator import start_reachable
from m3undle_lab.stream_scenarios import get_json, read_stream_bytes

SUITE = suite("upgrade", group="core", order=200)

SIM_PORT = 19042
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "providers" / "provider-a.json"
IMAGE_ENV = "M3UNDLE_IMAGE"
FROM_VERSION = lab_common.resolve_setting("M3UNDLE_LAB_UPGRADE_FROM", default="v1.1.1")
USERNAME, PASSWORD = "lab-old-tv", "Lab-Old-1!"  # lab-only
LOGIN = urlencode({"username": USERNAME, "password": PASSWORD})


def _ready(ctx: Any, state: dict[str, Any], test_id: str) -> bool:
    if state.get("ready"):
        return True
    ctx.skip(test_id, state["reason"])
    return False


def _playlist(base: str) -> dict[str, lineup.Entry]:
    status, body = M3UndleClient(base).download_bytes(f"/m3u/m3undle.m3u?{LOGIN}")
    return {entry.name: entry for entry in lineup.parse_m3u(body.decode("utf-8"))} if status == 200 else {}


@SUITE.setup
def setup(base_url: str) -> dict[str, Any]:
    state: dict[str, Any] = {"ready": False, "reason": "", "base": base_url}
    if not access.starts_locked(base_url):
        state["reason"] = "The build under test does not require passwords, so there is nothing to upgrade to"
        return {"state": state}
    old_image = f"{lab_common.resolve_setting('M3UNDLE_GHCR_IMAGE', default=DEFAULT_GHCR_IMAGE)}:{FROM_VERSION}"
    present = subprocess.run(["docker", "image", "inspect", old_image], capture_output=True, check=False).returncode == 0
    if not present and subprocess.run(["docker", "pull", "-q", old_image], capture_output=True, check=False).returncode:
        state["reason"] = f"{old_image} could not be pulled"
        return {"state": state}

    state["environment"] = stack.current_environment(IMAGE_ENV)
    stack.restart(base_url, {IMAGE_ENV: old_image}, empty_database=True)
    if access.starts_locked(base_url):
        raise RuntimeError(f"{FROM_VERSION} already requires passwords. Set M3UNDLE_LAB_UPGRADE_FROM to an older release.")
    client = M3UndleClient(base_url)
    simulator = state["simulator"] = start_reachable(FIXTURE, SIM_PORT, suite=SUITE.name)
    if not client.setup(playlist_url=simulator.playlist_url, provider_name=f"upgrade-{int(time.time())}"):
        raise RuntimeError(f"Provider setup failed on {FROM_VERSION}: {client.last_setup_error}")
    lineup.number_groups(client)
    lineup.build(client)
    status, _ = client._request("PUT", access.ENDPOINT_SECURITY, body={"enabled": True, "username": USERNAME, "password": PASSWORD})
    if status != 200:
        raise RuntimeError(f"Creating the old login returned {status}")
    state["before"] = _playlist(base_url)
    state["providers"] = [item["name"] for item in client.list_providers()]
    # Playback without a login, as most homes have it. The login stays in the database.
    client._request("PUT", access.ENDPOINT_SECURITY, body={"enabled": False})
    if not state["before"]:
        raise RuntimeError(f"{FROM_VERSION} published nothing")

    stack.restart(base_url, state["environment"])
    state["ready"] = True
    return {"state": state}


@SUITE.case("UPGRADE-01")
def everything_asks_for_a_password(ctx: Any, state: dict[str, Any]) -> None:
    """An installation that ran open is locked after the upgrade."""
    if not _ready(ctx, state, "UPGRADE-01"):
        return
    visitor = access.Browser(state["base"])
    found = {path: visitor.open(path)[0] for path in ("/", "/api/v1/providers", "/m3u/m3undle.m3u", "/player_api.php", "/hdhr/lineup.json")}
    ctx.record("UPGRADE-01", found == dict.fromkeys(found, 401) | {"/": 302}, f"from={FROM_VERSION} {found}")


@SUITE.case("UPGRADE-02")
def lineup_and_saved_addresses_survive(ctx: Any, state: dict[str, Any]) -> None:
    """With the old login: the same channels, numbers and addresses, and they play."""
    if not _ready(ctx, state, "UPGRADE-02"):
        return
    base, before = state["base"], state["before"]
    after = _playlist(base)
    path = next(iter(before.values())).url_path
    media = read_stream_bytes(f"{base}{path}?{LOGIN}", 188 * 100)
    tuner = get_json(f"{base}/hdhr/lineup.json?{LOGIN}")[1]
    hdhr = {item["GuideName"] for item in tuner} if isinstance(tuner, list) else tuner
    ctx.record("UPGRADE-02", after == before and media[:1] == b"\x47" and hdhr == set(before),
               f"channels={len(before)} same={after == before} media={len(media)} bytes hdhomerun={hdhr}")


@SUITE.case("UPGRADE-03")
def administrator_signs_in_and_refreshes(ctx: Any, state: dict[str, Any]) -> None:
    """The configuration is there, and a refresh on the new version changes nothing published."""
    if not _ready(ctx, state, "UPGRADE-03"):
        return
    admin = access.administrator(state["base"])
    providers = [item["name"] for item in admin.api("GET", "/api/v1/providers")[1]]
    access.open_access(state["base"])
    client = M3UndleClient(state["base"])
    lineup.refresh(client)
    access.require_login(client, USERNAME, PASSWORD)
    after = _playlist(state["base"])
    ctx.record("UPGRADE-03", providers == state["providers"] and after == state["before"],
               f"providers_kept={providers == state['providers']} lineup_after_refresh_same={after == state['before']}")


@SUITE.teardown
def teardown(state: dict[str, Any]) -> None:
    if "simulator" in state:
        state["simulator"].stop()
    if "environment" in state:
        stack.restart(state["base"], state["environment"], empty_database=True)
        access.open_access(state["base"])
