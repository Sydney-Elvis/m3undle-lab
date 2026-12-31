"""Lab suite for playback logins: each TV or app gets its own profile, its own limit, and can be shut out alone.

Two provider simulators, each with a profile of its own. Builds without logins
per device skip every case.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from agent.suites import suite

from m3undle_lab import access, lineup
from m3undle_lab.api import HoldOpenStream, M3UndleClient
from m3undle_lab.simulator import start_reachable
from m3undle_lab.stream_scenarios import get_json, stream_status

SUITE = suite("logins", group="core", order=112)

PORT_A = 19035
PORT_B = 19036
_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "providers"
# Lab-only.
MAIN, KIDS, PASSWORD = "lab-main-tv", "lab-kids-tv", "Lab-Tv-1!"


class Lab:
    def __init__(self, client: M3UndleClient) -> None:
        self.client = client
        self.simulators: list[Any] = []
        self.logins: dict[str, dict[str, Any]] = {}

    def save(self, username: str, **changes: Any) -> int:
        """Replace a login's settings, keeping those not named."""
        login = self.logins[username]
        wanted = {key: login[key] for key in ("name", "username", "profileId", "enabled", "maxStreams")} | changes
        status, _ = self.client._request("PUT", f"/api/v1/logins/{login['loginId']}", body=wanted)
        self.logins[username] = login | {key: value for key, value in changes.items() if key != "password"}
        return status

    def read(self, username: str) -> dict[str, Any]:
        status, logins = self.client.get("/api/v1/logins")
        if status != 200:
            raise RuntimeError(f"Reading the logins returned {status}: {logins}")
        return next(login for login in logins if login["username"] == username)

    def get(self, path: str, username: str, password: str = PASSWORD, **query: str) -> tuple[int, bytes]:
        return self.client.download_bytes(f"{path}?{urlencode({'username': username, 'password': password} | query)}")

    def quiet(self) -> None:
        """End every stream, and wait until the providers have a connection free again."""
        self.client.reset_debug_state()
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and any(
            get_json(f"http://127.0.0.1:{simulator.port}/debug/state")[1]["active_streams"] for simulator in self.simulators
        ):
            time.sleep(0.2)
        for username in self.logins:
            _wait_streams(self, username, 0)

    def playlist(self, username: str) -> tuple[list[str], list[str]]:
        """The channel names a login gets, and the addresses to play them."""
        status, body = self.get("/m3u/m3undle.m3u", username)
        if status != 200:
            raise RuntimeError(f"The playlist for {username} returned {status}")
        text = body.decode("utf-8")
        return [entry.name for entry in lineup.parse_m3u(text)], [line for line in text.splitlines() if line.startswith("http")]


def _ready(ctx: Any, state: dict[str, Any], test_id: str) -> Lab | None:
    if state.get("ready"):
        return state["lab"]
    ctx.skip(test_id, state["reason"])
    return None


def _wait_streams(lab: Lab, username: str, count: int) -> int:
    deadline = time.monotonic() + 15.0
    while (streams := len(lab.read(username)["activeStreams"])) != count and time.monotonic() < deadline:
        time.sleep(0.5)
    return streams


@SUITE.setup
def setup(base_url: str) -> dict[str, Any]:
    client = M3UndleClient(base_url)
    lab = Lab(client)
    state: dict[str, Any] = {"ready": False, "reason": "", "lab": lab}
    if not access.starts_locked(base_url):
        state["reason"] = "This M3Undle build has no logins per device"
        return {"state": state}
    for login in client.get("/api/v1/logins")[1]:
        client.delete(f"/api/v1/logins/{login['loginId']}")

    for fixture, port in (("provider-a.json", PORT_A), ("provider-b.json", PORT_B)):
        lab.simulators.append(start_reachable(_FIXTURES / fixture, port, suite=SUITE.name))
    stamp = int(time.time())
    if not client.setup(playlist_url=lab.simulators[0].playlist_url, provider_name=f"logins-a-{stamp}", max_concurrent_streams=5):
        raise RuntimeError(f"Provider setup failed: {client.last_setup_error}")
    main_profile = str(client.profile_id)

    provider = client.upsert_provider(
        name=f"logins-b-{stamp}", playlist_url=lab.simulators[1].playlist_url, max_concurrent_streams=5,
    )["provider"]
    kids_profile = str(provider["associatedProfileIds"][0])
    lineup.refresh(client)
    client.include_all_groups(kids_profile)
    client.select_all_channels(kids_profile)
    client._request("PATCH", f"/api/v1/profiles/{kids_profile}/enabled", body={"enabled": True})
    lineup.build(client)

    for username, profile in ((MAIN, main_profile), (KIDS, kids_profile)):
        status, body = client.post("/api/v1/logins", {"username": username, "password": PASSWORD, "profileId": profile})
        if status != 200:
            raise RuntimeError(f"Creating {username} returned {status}: {body}")
        lab.logins[username] = body
    status, body = client._request("PUT", access.ENDPOINT_SECURITY, body={"enabled": True})
    if status != 200:
        raise RuntimeError(f"Turning logins on returned {status}: {body}")
    state["ready"] = True
    return {"state": state}


@SUITE.case("LOGIN-01")
def each_login_gets_its_profile(ctx: Any, state: dict[str, Any]) -> None:
    """In the playlist and in the Xtream API, whichever profile is the active one."""
    if (lab := _ready(ctx, state, "LOGIN-01")) is None:
        return
    found = {}
    for username in (MAIN, KIDS):
        status, body = get_json(
            f"{lab.client.base_url}/player_api.php?"
            f"{urlencode({'username': username, 'password': PASSWORD, 'action': 'get_live_streams'})}")
        found[username] = (sorted(lab.playlist(username)[0]), sorted(x["name"] for x in body) if status == 200 else status)
    own = all(
        names and names == xtream and all(f"(Provider {provider})" in name for name in names)
        for (names, xtream), provider in ((found[MAIN], "A"), (found[KIDS], "B"))
    )
    ctx.record("LOGIN-01", own, f"{found}")


@SUITE.case("LOGIN-02")
def a_login_plays_only_its_own_channels(ctx: Any, state: dict[str, Any]) -> None:
    if (lab := _ready(ctx, state, "LOGIN-02")) is None:
        return
    lab.quiet()
    url = lab.playlist(MAIN)[1][0]
    path = urlparse(url).path
    own = stream_status(url)[0]
    others = stream_status(f"{lab.client.base_url}{path}?{urlencode({'username': KIDS, 'password': PASSWORD})}")[0]
    nobody = stream_status(f"{lab.client.base_url}{path}")[0]
    wrong = stream_status(f"{lab.client.base_url}{path}?{urlencode({'username': MAIN, 'password': 'wrong'})}")[0]
    ctx.record("LOGIN-02", own == 200 and others in (403, 404) and nobody == wrong == 401,
               f"own={own} other_profile={others} no_login={nobody} wrong_password={wrong}")


@SUITE.case("LOGIN-03")
def stream_limit(ctx: Any, state: dict[str, Any]) -> None:
    """The stream over the limit is refused, the first one plays on, and other logins are not affected."""
    if (lab := _ready(ctx, state, "LOGIN-03")) is None:
        return
    lab.quiet()
    saved = lab.save(MAIN, maxStreams=1)
    urls = lab.playlist(MAIN)[1]
    first = HoldOpenStream(urls[0], hold_seconds=60.0)
    first.start()
    opened = first.wait_header()
    streams = _wait_streams(lab, MAIN, 1)
    second, retry_after = stream_status(urls[1])
    other_login = stream_status(lab.playlist(KIDS)[1][0])[0]
    refusal = lab.read(MAIN)["lastRefusal"]
    before = first.bytes_read
    time.sleep(2.0)
    plays_on = not first.finished and first.bytes_read > before
    first.stop()
    freed = _wait_streams(lab, MAIN, 0) == 0
    after = stream_status(urls[1])[0]
    lab.save(MAIN, maxStreams=None)
    ctx.record("LOGIN-03",
               saved == 204 and opened == 200 and streams == 1 and second == 429 and bool(retry_after) and other_login == 200
               and refusal is not None and plays_on and freed and after == 200,
               f"first={opened} counted={streams} second={second} retry_after={retry_after!r} other_login={other_login} "
               f"refusal={refusal} first_plays_on={plays_on} after_stopping={after}")


@SUITE.case("LOGIN-04")
def default_limit(ctx: Any, state: dict[str, Any]) -> None:
    """It applies to logins without a limit of their own; 0 on a login means unlimited."""
    if (lab := _ready(ctx, state, "LOGIN-04")) is None:
        return
    lab.quiet()
    lab.client._request("PUT", access.ENDPOINT_SECURITY, body={"enabled": True, "defaultMaxStreams": 1})
    urls = lab.playlist(MAIN)[1]
    limit = lab.read(MAIN)["streamLimit"]
    first = HoldOpenStream(urls[0], hold_seconds=60.0)
    first.start()
    opened = first.wait_header()
    _wait_streams(lab, MAIN, 1)
    over_default = stream_status(urls[1])[0]
    lab.save(MAIN, maxStreams=0)
    unlimited = stream_status(urls[1])[0]
    first.stop()
    lab.save(MAIN, maxStreams=None)
    lab.client._request("PUT", access.ENDPOINT_SECURITY, body={"enabled": True, "defaultMaxStreams": 0})
    ctx.record("LOGIN-04", limit == 1 and opened == 200 and over_default == 429 and unlimited == 200,
               f"limit={limit} first={opened} ({first.finish_reason}) over_default={over_default} own_unlimited={unlimited}")


@SUITE.case("LOGIN-05")
def shutting_one_login_out(ctx: Any, state: dict[str, Any]) -> None:
    """Disabling a login or changing its password works at once and only for that login."""
    if (lab := _ready(ctx, state, "LOGIN-05")) is None:
        return

    def answers() -> tuple[int, int]:
        return lab.get("/m3u/m3undle.m3u", KIDS)[0], lab.get("/m3u/m3undle.m3u", MAIN)[0]

    lab.save(KIDS, enabled=False)
    disabled = answers()
    lab.save(KIDS, enabled=True)
    enabled = answers()
    lab.save(KIDS, password="Lab-Tv-2!")
    old, new = lab.get("/m3u/m3undle.m3u", KIDS)[0], lab.get("/m3u/m3undle.m3u", KIDS, "Lab-Tv-2!")[0]
    lab.save(KIDS, password=PASSWORD)
    ctx.record("LOGIN-05", disabled == (401, 200) and enabled == (200, 200) and old == 401 and new == 200,
               f"(this, other) disabled={disabled} enabled={enabled} old_password={old} new_password={new}")


@SUITE.case("LOGIN-06")
def who_is_watching(ctx: Any, state: dict[str, Any]) -> None:
    """The list shows the stream and where the login was last used, and never a password."""
    if (lab := _ready(ctx, state, "LOGIN-06")) is None:
        return
    lab.quiet()
    names, urls = lab.playlist(MAIN)
    viewer = HoldOpenStream(urls[0], hold_seconds=60.0)
    viewer.start()
    viewer.wait_header()
    streams = _wait_streams(lab, MAIN, 1)
    login = lab.read(MAIN)
    viewer.stop()
    text = str(lab.client.get("/api/v1/logins")[1])
    ctx.record("LOGIN-06",
               streams == 1 and names[0] in str(login["activeStreams"]) and bool(login["lastEndpoint"]) and bool(login["lastAddress"])
               and bool(login["lastUsedUtc"]) and PASSWORD not in text and "asswordHash" not in text,
               f"streams={login['activeStreams']} endpoint={login['lastEndpoint']!r} address={login['lastAddress']!r}")


@SUITE.teardown
def teardown(state: dict[str, Any]) -> None:
    lab: Lab = state["lab"]
    if lab.simulators:
        access.allow_without_login(lab.client)
    for login in lab.logins.values():
        lab.client.delete(f"/api/v1/logins/{login['loginId']}")
    for simulator in lab.simulators:
        simulator.stop()
