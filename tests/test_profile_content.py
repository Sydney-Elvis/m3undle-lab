"""Lab suite for what each profile publishes: its providers, movie and series categories, and shared groups.

A household with two profiles over two provider simulators, one of them Xtream
with movies and series. Each profile is read with a login of its own, as a TV
does. Builds without shared groups skip every case.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from agent.suites import suite

from m3undle_lab import access, lineup
from m3undle_lab.api import M3UndleClient
from m3undle_lab.simulator import start_reachable
from m3undle_lab.stream_scenarios import get_json

SUITE = suite("profile-content", group="core", order=142)

PORT_CATALOG = 19040
PORT_B = 19041
_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "providers"
FIXTURE_B = _FIXTURES / "provider-b.json"
PASSWORD = "Lab-Household-1!"  # lab-only
MOVIES = {"Lab Family Movies", "Lab Late Movies"}
SERIES = {"Lab Kids Series", "Lab Crime Series"}
SHARED = "Lab Shared Favourites"


class Lab:
    def __init__(self, client: M3UndleClient) -> None:
        self.client = client
        self.simulators: dict[str, Any] = {}
        self.profiles: dict[str, str] = {}
        self.providers: dict[str, str] = {}
        self.logins: list[str] = []
        self.shared_groups: list[str] = []

    def call(self, method: str, path: str, body: Any = None) -> Any:
        status, answer = self.client._request(method, f"/api/v1{path}", body=body)
        if status not in (200, 201, 202, 204):
            raise RuntimeError(f"{method} {path} returned {status}: {answer}")
        return answer

    def published(self, who: str) -> list[lineup.Entry]:
        status, body = self.client.download_bytes(f"/m3u/m3undle.m3u?{urlencode({'username': who, 'password': PASSWORD})}")
        if status != 200:
            raise RuntimeError(f"The playlist for {who} returned {status}")
        return lineup.parse_m3u(body.decode("utf-8"))

    def names(self, who: str) -> set[str]:
        return {entry.name for entry in self.published(who)}

    def groups(self, who: str) -> list[str]:
        """The groups in the order a player shows them."""
        return list(dict.fromkeys(entry.group for entry in self.published(who)))

    def xtream(self, who: str, action: str) -> list[dict[str, Any]]:
        query = urlencode({"username": who, "password": PASSWORD, "action": action})
        status, body = get_json(f"{self.client.base_url}/player_api.php?{query}")
        if status != 200 or not isinstance(body, list):
            raise RuntimeError(f"{action} for {who} returned {status}: {body}")
        return body

    def map_everything(self, who: str) -> None:
        self.client.include_all_groups(self.profiles[who])
        self.client.select_all_channels(self.profiles[who])


def _wait(condition: Callable[[], bool], timeout_seconds: float = 30.0) -> bool:
    """Changes to a profile are published in the background."""
    deadline = time.monotonic() + timeout_seconds
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True


def _ready(ctx: Any, state: dict[str, Any], test_id: str, *required: str) -> Lab | None:
    missing = [name for name in required if not state.get(name)]
    if state.get("ready") and not missing:
        return state["lab"]
    ctx.skip(test_id, str(state["reason"] if not state.get("ready") else f"Skipped: {', '.join(missing)} did not complete"))
    return None


@SUITE.setup
def setup(base_url: str) -> dict[str, Any]:
    client = M3UndleClient(base_url)
    lab = Lab(client)
    state: dict[str, Any] = {"ready": False, "reason": "", "lab": lab}
    if not access.starts_locked(base_url):
        state["reason"] = "This M3Undle build has no shared groups or categories per profile"
        return {"state": state}
    client.clear_existing_providers()
    for login in client.get("/api/v1/logins")[1]:
        client.delete(f"/api/v1/logins/{login['loginId']}")
    lab.simulators["catalog"] = start_reachable(_FIXTURES / "provider-catalog.json", PORT_CATALOG, suite=SUITE.name)
    lab.simulators["b"] = start_reachable(FIXTURE_B, PORT_B, suite=SUITE.name)

    stamp = int(time.time())
    catalog = client.create_xtream_provider(
        name=f"household-catalog-{stamp}", xtream_base_url=lab.simulators["catalog"].public_host,
        xtream_username="cataloguser", xtream_password="catalogpass", include_vod=True, include_series=True,
    )
    lab.providers["catalog"], lab.profiles["main"] = catalog["providerId"], catalog["associatedProfileIds"][0]
    second = client.upsert_provider(name=f"household-b-{stamp}", playlist_url=lab.simulators["b"].playlist_url)["provider"]
    lab.providers["b"] = second["providerId"]
    for provider in lab.providers.values():
        client.activate_provider(provider)
    lineup.refresh(client)

    guest = lab.call("POST", "/profiles", {"name": f"household-guest-{stamp}"})
    lab.profiles["guest"] = guest["profileId"]
    client._created_profile_ids.add(guest["profileId"])
    lab.call("PUT", f"/profiles/{guest['profileId']}/providers", {"providerIds": [lab.providers["catalog"]]})
    client.wait_snapshot_idle()
    client.activate_profile_for_setup(lab.profiles["main"])
    for who, profile in lab.profiles.items():
        lab.call("PATCH", f"/profiles/{profile}/enabled", {"enabled": True})
        lab.map_everything(who)
    client.profile_id = lab.profiles["main"]
    lineup.number_groups(client)
    lineup.build(client)

    for who, profile in lab.profiles.items():
        lab.logins.append(lab.call("POST", "/logins", {"username": who, "password": PASSWORD, "profileId": profile})["loginId"])
    lab.call("PUT", "/settings/endpoint-security", {"enabled": True})
    if not _wait(lambda: {"Catalog News", "Lab Late Movie"} <= lab.names("main") & lab.names("guest"), 60.0):
        raise RuntimeError(f"Both profiles should have the first provider: main={lab.names('main')} guest={lab.names('guest')}")
    state["ready"] = True
    return {"state": state}


@SUITE.case("CONTENT-01")
def choosing_providers_on_the_profile(ctx: Any, state: dict[str, Any]) -> None:
    """Another provider can be mapped from what M3Undle already has: its server is down for this case.

    Taking it off the profile removes its channels again.
    """
    if (lab := _ready(ctx, state, "CONTENT-01")) is None:
        return
    providers = f"/profiles/{lab.profiles['guest']}/providers"
    before, main = lab.names("guest"), lab.published("main")
    lab.simulators.pop("b").stop()
    lab.call("PUT", providers, {"providerIds": [lab.providers["catalog"], lab.providers["b"]]})
    lab.client.wait_snapshot_idle()
    lab.map_everything("guest")
    lineup.build(lab.client)
    added = _wait(lambda: any("(Provider B)" in name for name in lab.names("guest")))
    lab.client.wait_snapshot_idle()
    lab.call("PUT", providers, {"providerIds": [lab.providers["catalog"]]})
    removed = _wait(lambda: lab.names("guest") == before)
    lab.simulators["b"] = start_reachable(FIXTURE_B, PORT_B, suite=SUITE.name)
    ctx.record("CONTENT-01", added and removed and lab.published("main") == main,
               f"added={added} removed={removed} other_profile_unchanged={lab.published('main') == main}")


@SUITE.case("CONTENT-02")
def movie_and_series_categories(ctx: Any, state: dict[str, Any]) -> None:
    """All, some or none for one profile, in the playlist and in the Xtream API, without touching the other one."""
    if (lab := _ready(ctx, state, "CONTENT-02")) is None:
        return
    path = f"/profiles/{lab.profiles['guest']}/catalog-selection"
    categories = {item["name"]: item["providerGroupId"] for item in lab.call("GET", path)["categories"]}
    main = lab.published("main")
    everything = MOVIES | SERIES
    results = {}
    for name, body, expected in (
        ("picked", {"moviesMode": "picked", "seriesMode": "picked",
                    "providerGroupIds": [categories.get("Lab Family Movies"), categories.get("Lab Kids Series")]},
         {"Lab Family Movies", "Lab Kids Series"}),
        ("off", {"moviesMode": "off", "seriesMode": "off", "providerGroupIds": []}, set()),
        ("all", {"moviesMode": "all", "seriesMode": "all", "providerGroupIds": []}, everything),
    ):
        lab.call("PUT", path, body)
        in_playlist = _wait(lambda: set(lab.groups("guest")) & everything == expected)
        in_xtream = {item["category_name"] for action in ("get_vod_categories", "get_series_categories") for item in lab.xtream("guest", action)}
        titles = len(lab.xtream("guest", "get_vod_streams")) + len(lab.xtream("guest", "get_series"))
        results[name] = in_playlist and in_xtream == expected and titles == len(expected)
        if not results[name]:
            results[f"{name} got"] = (set(lab.groups("guest")) & everything, in_xtream, titles)
        lab.client.wait_snapshot_idle()
    ctx.record("CONTENT-02", set(categories) == everything and all(results.get(name) is True for name in ("picked", "off", "all"))
               and lab.published("main") == main, f"offered={sorted(categories)} {results}")


@SUITE.case("CONTENT-03")
def shared_group_in_two_profiles(ctx: Any, state: dict[str, Any]) -> None:
    """One group, two profiles. A channel whose provider a profile doesn't use is left out there."""
    if (lab := _ready(ctx, state, "CONTENT-03")) is None:
        return
    found = {item["displayName"]: item["providerChannelId"]
             for query in ("Catalog Sports", "Provider B") for item in lab.call("GET", f"/shared-groups/channel-search?{urlencode({'q': query})}")}
    other = next(name for name in found if "(Provider B)" in name)
    group = lab.call("POST", "/shared-groups", {"name": SHARED, "displayName": "Favourites"})["sharedGroupId"]
    lab.shared_groups.append(group)
    lab.call("POST", f"/shared-groups/{group}/channels", {"channelIds": [found["Catalog Sports One"], found[other]]})
    for who in lab.profiles:
        path = f"/profiles/{lab.profiles[who]}/groups"
        current = [{"displayName": item["displayName"], "sharedGroupId": item["sharedGroupId"]} for item in lab.call("GET", path)["groups"]]
        lab.call("PUT", path, {"groups": [{"displayName": "Favourites", "sharedGroupId": group}, *current]})
        lab.client.wait_snapshot_idle()

    def favourites(who: str) -> list[str]:
        return [entry.name for entry in lab.published(who) if entry.group == "Favourites"]

    shown = _wait(lambda: all(favourites(who) for who in lab.profiles))
    left_out = {who: favourites(who) for who in lab.profiles}
    use = {item["profileId"]: item["leftOutCount"] for shared in lab.call("GET", "/shared-groups") if shared["sharedGroupId"] == group
           for item in shared["profiles"]}
    ctx.record("CONTENT-03", shown and all(names == ["Catalog Sports One"] for names in left_out.values()) and set(use.values()) == {1},
               f"{left_out} left_out={list(use.values())}")
    state["shared"], state["other_id"] = group, found[other]


@SUITE.case("CONTENT-04")
def changing_a_shared_channel(ctx: Any, state: dict[str, Any]) -> None:
    """A new name shows in both profiles, and the addresses TVs have saved stay the same."""
    if (lab := _ready(ctx, state, "CONTENT-04", "shared")) is None:
        return
    channel = next(item for item in lab.call("GET", f"/shared-groups/{state['shared']}/channels") if item["displayName"] == "Catalog Sports One")

    def address(who: str, name: str) -> str | None:
        return next((entry.url_path.split("/")[2] for entry in lab.published(who) if entry.group == "Favourites" and entry.name == name), None)

    before = {who: address(who, "Catalog Sports One") for who in lab.profiles}
    lab.call("PUT", f"/shared-groups/channels/{channel['sharedGroupChannelId']}", {"channelNumber": 7, "displayName": "Our Sports", "tvgId": None})
    # Numbers and names of a shared group reach the profiles when it is published.
    lab.call("POST", f"/shared-groups/{state['shared']}/publish")
    renamed = _wait(lambda: all(address(who, "Our Sports") for who in lab.profiles))
    after = {who: address(who, "Our Sports") for who in lab.profiles}
    numbers = {entry.number for who in lab.profiles for entry in lab.published(who) if entry.name == "Our Sports"}
    lab.client.wait_snapshot_idle()
    ctx.record("CONTENT-04", renamed and None not in before.values() and before == after and numbers == {"7"},
               f"renamed={renamed} addresses_kept={before == after} number={numbers}")


@SUITE.case("CONTENT-05")
def group_order(ctx: Any, state: dict[str, Any]) -> None:
    """The order chosen for one profile is what players show, and a refresh keeps it."""
    if (lab := _ready(ctx, state, "CONTENT-05")) is None:
        return
    path = f"/profiles/{lab.profiles['guest']}/groups"
    main = lab.groups("main")
    wanted = lab.call("GET", path)["groups"][::-1]
    lab.call("PUT", path, {"groups": wanted})
    expected = [item["displayName"] for item in wanted]

    def shown() -> tuple[list[str], list[str]]:
        return ([name for name in lab.groups("guest") if name in expected],
                [item["category_name"] for item in lab.xtream("guest", "get_live_categories")])

    ordered = _wait(lambda: shown() == (expected, expected))
    lineup.refresh(lab.client)
    kept = shown() == (expected, expected)
    ctx.record("CONTENT-05", len(expected) > 1 and ordered and kept and lab.groups("main") == main,
               f"expected={expected} (playlist, xtream)={shown()} ordered={ordered} after_refresh={kept}")


@SUITE.case("CONTENT-06")
def save_as_shared_group(ctx: Any, state: dict[str, Any]) -> None:
    """Turning a profile's own group into a shared one changes nothing for its viewers."""
    if (lab := _ready(ctx, state, "CONTENT-06")) is None:
        return
    before = lab.published("main")
    lab.client.wait_snapshot_idle()
    group = lab.call("POST", f"/profiles/{lab.profiles['main']}/groups/save-as-shared",
                     {"groupName": "Catalog-News", "name": f"{SHARED} News", "replace": True})
    lab.shared_groups.append(group)
    in_use = _wait(lambda: any(item["sharedGroupId"] == group for item in lab.call("GET", f"/profiles/{lab.profiles['main']}/groups")["groups"]))
    lineup.refresh(lab.client)
    after = lab.published("main")
    ctx.record("CONTENT-06", in_use and bool(before) and after == before, f"in_use={in_use} same={after == before} before={before} after={after}"
               if after != before else f"in_use={in_use} entries={len(before)} unchanged")


@SUITE.teardown
def teardown(state: dict[str, Any]) -> None:
    lab: Lab = state["lab"]
    if not lab.simulators:
        return
    access.allow_without_login(lab.client)
    for login in lab.logins:
        lab.client.delete(f"/api/v1/logins/{login}")
    for group in lab.shared_groups:
        lab.client.delete(f"/api/v1/shared-groups/{group}?evenIfUsed=true")
    lab.client.clear_existing_providers()
    for simulator in lab.simulators.values():
        simulator.stop()
