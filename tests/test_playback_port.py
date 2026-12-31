"""Lab suite for the playback-only port, the one meant to be reachable from outside.

It serves playlists, guides and streams and nothing else, and always asks for a
login, even while playback logins are off on the normal port.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse

from agent.suites import suite

from m3undle_lab import access, lineup, stack
from m3undle_lab.api import M3UndleClient
from m3undle_lab.simulator import start_reachable
from m3undle_lab.stream_scenarios import get_json, read_stream_bytes, stream_status

SUITE = suite("playback-port", group="core", order=114)

SIM_PORT = 19038
PLAYBACK_PORT = 18085
PORT_ENV = "M3UNDLE_PLAYBACK_PORT"
# What a reverse proxy such as Traefik adds. M3Undle trusts a proxy on its own host.
PUBLIC_HOST = "tv.example.test"
PROXY_HEADERS = {"X-Forwarded-For": "198.51.100.7", "X-Forwarded-Proto": "https", "X-Forwarded-Host": PUBLIC_HOST}
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "providers" / "provider-a.json"
USERNAME, PASSWORD = "lab-outside-tv", "Lab-Outside-1!"  # lab-only
LOGIN = urlencode({"username": USERNAME, "password": PASSWORD})

# One of everything that must stay inside.
PRIVATE = (
    "/", "/settings", "/Account/Login", "/Account/Setup", "/_framework/blazor.web.js", "/api/v1/providers", "/api/v1/logins",
    "/api/admin/diagnostics/streams", "/status", "/status/streams", "/health", "/health/ready", "/livez", "/metrics",
    "/debug/streams/strikes", "/openapi/v1.json", "/discover.json", "/hdhr/discover.json", "/hdhr/lineup.json", "/device.xml",
)


def _ready(ctx: Any, state: dict[str, Any], test_id: str) -> bool:
    if state.get("ready"):
        return True
    ctx.skip(test_id, state["reason"])
    return False


def _inside(state: dict[str, Any], url: str) -> str:
    """The same address on the playback port. The public name exists only in what M3Undle prints."""
    parsed = urlparse(url)
    return f"{state['port']}{parsed.path}" + (f"?{parsed.query}" if parsed.query else "")


@SUITE.setup
def setup(base_url: str) -> dict[str, Any]:
    state: dict[str, Any] = {"ready": False, "reason": "", "base": base_url}
    if not access.starts_locked(base_url):
        state["reason"] = "This M3Undle build has no playback-only port"
        return {"state": state}
    state["environment"] = stack.current_environment(PORT_ENV)
    stack.restart(base_url, {PORT_ENV: str(PLAYBACK_PORT)})
    state["port"] = f"http://{urlparse(base_url).hostname}:{PLAYBACK_PORT}"

    client = state["client"] = M3UndleClient(base_url)
    simulator = state["simulator"] = start_reachable(FIXTURE, SIM_PORT, suite=SUITE.name)
    if not client.setup(playlist_url=simulator.playlist_url, provider_name=f"playback-port-{int(time.time())}"):
        raise RuntimeError(f"Provider setup failed: {client.last_setup_error}")
    status, login = client.post("/api/v1/logins", {"username": USERNAME, "password": PASSWORD, "profileId": client.profile_id})
    if status != 200:
        raise RuntimeError(f"Creating the login returned {status}: {login}")
    state["login"] = login["loginId"]
    state["ready"] = True
    return {"state": state}


@SUITE.case("PORT-01")
def only_playback_is_reachable(ctx: Any, state: dict[str, Any]) -> None:
    """With and without the login, while the sign-in and the logins are off on the normal port."""
    if not _ready(ctx, state, "PORT-01"):
        return
    key = next(iter(lineup.published(state["client"]).values())).url_path.split("/")[2]
    outside = access.Browser(state["port"])
    paths = (*PRIVATE, f"/tune/{key}", f"/hdhr/tune/{key}")
    reachable = {
        path: status for path in paths for suffix in ("", f"?{LOGIN}") if (status := outside.open(path + suffix)[0]) != 404
    }
    ctx.record("PORT-01", not reachable, f"checked={len(paths)} reachable={reachable or 'none'}")


@SUITE.case("PORT-02")
def always_needs_a_login(ctx: Any, state: dict[str, Any]) -> None:
    if not _ready(ctx, state, "PORT-02"):
        return
    path = next(iter(lineup.published(state["client"]).values())).url_path
    outside, inside = access.Browser(state["port"]), access.Browser(state["base"])
    paths = ("/m3u/m3undle.m3u", "/xmltv/m3undle.xml", "/player_api.php", path)
    without = {name: outside.open(name)[0] for name in paths}
    wrong = {name: outside.open(f"{name}?username={USERNAME}&password=wrong")[0] for name in paths}
    normal_port = inside.open("/m3u/m3undle.m3u")[0]
    ctx.record("PORT-02", {*without.values(), *wrong.values()} == {401} and normal_port == 200,
               f"without={without} wrong_password={wrong} normal_port_without={normal_port}")


@SUITE.case("PORT-03")
def playlist_and_stream(ctx: Any, state: dict[str, Any]) -> None:
    """Behind a proxy the playlist holds the public address, and the streams in it play."""
    if not _ready(ctx, state, "PORT-03"):
        return
    state["client"].reset_debug_state()
    status, body, headers = access.Browser(state["port"]).open(f"/m3u/m3undle.m3u?{LOGIN}", headers=PROXY_HEADERS)
    urls = [line for line in body.decode("utf-8").splitlines() if line.startswith("http")]
    public = bool(urls) and all(url.startswith(f"https://{PUBLIC_HOST}/") for url in urls)
    media = read_stream_bytes(_inside(state, urls[0]), 188 * 100) if urls else b""
    no_store = headers.get("Cache-Control", "")
    ctx.record("PORT-03", status == 200 and public and media[:1] == b"\x47" and "no-store" in no_store,
               f"status={status} public_addresses={public} media={len(media)} bytes cache_control={no_store!r}")


@SUITE.case("PORT-04")
def xtream_api_and_stream(ctx: Any, state: dict[str, Any]) -> None:
    if not _ready(ctx, state, "PORT-04"):
        return
    state["client"].reset_debug_state()
    account = json.loads(access.Browser(state["port"]).open(f"/player_api.php?{LOGIN}", headers=PROXY_HEADERS)[1])
    _, streams = get_json(f"{state['port']}/player_api.php?{LOGIN}&action=get_live_streams")
    server = account.get("server_info", {})
    stream_id = streams[0]["stream_id"] if isinstance(streams, list) and streams else None
    url = f"{state['port']}/live/{USERNAME}/{PASSWORD}/{stream_id}.ts"
    media = read_stream_bytes(url, 188 * 100)
    wrong = stream_status(url.replace(PASSWORD, "wrong"))[0]
    ctx.record("PORT-04", (server.get("url"), server.get("server_protocol")) == (PUBLIC_HOST, "https") and media[:1] == b"\x47" and wrong == 401,
               f"server_info={server} media={len(media)} bytes wrong_password={wrong}")


@SUITE.case("PORT-05")
def generated_hls(ctx: Any, state: dict[str, Any]) -> None:
    """Generated HLS reads the channel through M3Undle's own address, which this port does not serve."""
    if not _ready(ctx, state, "PORT-05"):
        return
    state["client"].reset_debug_state()
    key = next(iter(lineup.published(state["client"]).values())).url_path.split("/")[2]
    outside = access.Browser(state["port"])
    path = f"/hls/{key}/index.m3u8?{LOGIN}"
    segments: list[str] = []
    status = 0
    deadline = time.monotonic() + 45.0
    while not segments and time.monotonic() < deadline:
        status, body, headers = outside.open(path)
        if status in (301, 302, 307):
            path = _inside(state, urljoin(state["port"], headers["Location"])).removeprefix(state["port"])
            continue
        if status == 200:
            segments = [line for line in body.decode("utf-8").splitlines() if line and not line.startswith("#")]
        if not segments:
            time.sleep(1.0)
    media = b""
    if segments:
        media = read_stream_bytes(_inside(state, urljoin(state["port"] + path, segments[0])), 188 * 10)
    ctx.record("PORT-05", media[:1] == b"\x47", f"status={status} segments={len(segments)} media={len(media)} bytes")


@SUITE.teardown
def teardown(state: dict[str, Any]) -> None:
    if "login" in state:
        state["client"].delete(f"/api/v1/logins/{state['login']}")
    if "simulator" in state:
        state["simulator"].stop()
    if "environment" in state:
        stack.restart(state["base"], state["environment"])
