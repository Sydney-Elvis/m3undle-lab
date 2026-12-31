"""Lab suite for who may use the HDHomeRun tuner.

Many HDHomeRun apps can't send a login, so its login can be switched off by
itself. The allowed networks then decide who gets in. Requests are made to the
host's own network address, because loopback is always allowed.
"""

from __future__ import annotations

import socket
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from agent.suites import suite

from m3undle_lab import access
from m3undle_lab.api import M3UndleClient
from m3undle_lab.simulator import start_reachable
from m3undle_lab.stream_scenarios import get_json, stream_status

SUITE = suite("hdhr-access", group="core", order=126)

SIM_PORT = 19039
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "providers" / "provider-a.json"
USERNAME, PASSWORD = "lab-hdhr-tv", "Lab-Hdhr-1!"  # lab-only
LOGIN = urlencode({"username": USERNAME, "password": PASSWORD})
HDHR = "/api/v1/settings/hdhr"


def _ready(ctx: Any, state: dict[str, Any], test_id: str) -> bool:
    if state.get("ready"):
        return True
    ctx.skip(test_id, state["reason"])
    return False


def _host_address() -> str:
    """This host's own address on its network. Connecting a UDP socket picks it without sending anything."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))
        return str(probe.getsockname()[0])


def _set(state: dict[str, Any], **changes: Any) -> int:
    return state["client"]._request("PUT", HDHR, body=state["settings"] | changes)[0]


def _answers(state: dict[str, Any], query: str = "") -> dict[str, int | None]:
    """What a TV gets, from discovery to a playing channel."""
    state["client"].reset_debug_state()
    suffix = f"?{query}" if query else ""
    base = state["address"]
    found = {path: get_json(f"{base}{path}{suffix}")[0]
             for path in ("/hdhr/discover.json", "/hdhr/lineup.json", "/lineup.json", "/device.xml")}
    found["tuning"] = stream_status(f"{base}{state['tune']}{suffix}")[0]
    found["tuning by number"] = stream_status(f"{base}/auto/v{state['number']}{suffix}")[0]
    return found


@SUITE.setup
def setup(base_url: str) -> dict[str, Any]:
    state: dict[str, Any] = {"ready": False, "reason": ""}
    if not access.starts_locked(base_url):
        state["reason"] = "This M3Undle build has no separate HDHomeRun login switch"
        return {"state": state}
    client = state["client"] = M3UndleClient(base_url)
    state["address"] = f"http://{_host_address()}:{urlparse(base_url).port}"
    simulator = state["simulator"] = start_reachable(FIXTURE, SIM_PORT, suite=SUITE.name)
    if not client.setup(playlist_url=simulator.playlist_url, provider_name=f"hdhr-access-{int(time.time())}"):
        raise RuntimeError(f"Provider setup failed: {client.last_setup_error}")
    status, lineup = get_json(f"{state['address']}/hdhr/lineup.json")
    if status != 200 or not lineup:
        raise RuntimeError(f"The lineup returned {status}: {lineup}")
    state["tune"], state["number"] = urlparse(lineup[0]["URL"]).path, lineup[0]["GuideNumber"]

    before = client.get(HDHR)[1]
    state["settings"] = {name: before[name] for name in (
        "enabled", "tunerCountOverride", "friendlyName", "advertisedBaseUrl", "discoveryEnabled", "ssdpEnabled",
        "siliconDustDiscoveryEnabled", "allowedNetworks", "passwordRequired")}
    if not access.require_login(client, USERNAME, PASSWORD):
        raise RuntimeError("Playback logins could not be turned on")
    # Docker can rewrite the address on the way, so ask M3Undle which one it sees.
    get_json(f"{state['address']}/m3u/m3undle.m3u?{LOGIN}")
    state["own_address"] = client.get("/api/v1/logins")[1][0]["lastAddress"]
    state["ready"] = True
    return {"state": state}


@SUITE.case("HDHR-ACC-01")
def needs_the_login_by_default(ctx: Any, state: dict[str, Any]) -> None:
    if not _ready(ctx, state, "HDHR-ACC-01"):
        return
    without, login = _answers(state), _answers(state, LOGIN)
    ctx.record("HDHR-ACC-01", state["settings"]["passwordRequired"] and set(without.values()) == {401} and set(login.values()) == {200},
               f"without={without} with_login={login}")


@SUITE.case("HDHR-ACC-02")
def switching_the_login_off_needs_networks(ctx: Any, state: dict[str, Any]) -> None:
    """Neither an empty list nor one that allows everyone is accepted, and nothing changes."""
    if not _ready(ctx, state, "HDHR-ACC-02"):
        return
    refused = {networks: _set(state, passwordRequired=False, allowedNetworks=networks) for networks in ("", "0.0.0.0/0", "::/0", "nonsense")}
    after = _answers(state)
    ctx.record("HDHR-ACC-02", set(refused.values()) == {400} and set(after.values()) == {401}, f"refused={refused} after={after}")


@SUITE.case("HDHR-ACC-03")
def allowed_network_without_a_login(ctx: Any, state: dict[str, Any]) -> None:
    """It works for HDHomeRun, and everything else still asks for the login."""
    if not _ready(ctx, state, "HDHR-ACC-03"):
        return
    saved = _set(state, passwordRequired=False, allowedNetworks=f"{state['own_address']}/32")
    inside = _answers(state)
    playlist = get_json(f"{state['address']}/m3u/m3undle.m3u")[0]
    ctx.record("HDHR-ACC-03", saved == 200 and set(inside.values()) == {200} and playlist == 401,
               f"saved={saved} from={state['own_address']} hdhomerun={inside} playlist={playlist}")


@SUITE.case("HDHR-ACC-04")
def other_networks_are_refused(ctx: Any, state: dict[str, Any]) -> None:
    """Tuning included, and with or without the HDHomeRun login."""
    if not _ready(ctx, state, "HDHR-ACC-04"):
        return
    _set(state, passwordRequired=False, allowedNetworks="192.0.2.0/24")
    no_login_needed = _answers(state)
    _set(state, passwordRequired=True, allowedNetworks="192.0.2.0/24")
    login = _answers(state, LOGIN)
    ctx.record("HDHR-ACC-04", {*no_login_needed.values(), *login.values()} == {403}, f"login_off={no_login_needed} login_on={login}")


@SUITE.teardown
def teardown(state: dict[str, Any]) -> None:
    if "settings" in state:
        _set(state)
        access.allow_without_login(state["client"])
    if "simulator" in state:
        state["simulator"].stop()
