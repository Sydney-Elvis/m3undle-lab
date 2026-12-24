"""Lab suite for combined lineups and stored stream keys.

Two provider simulators on one profile. Builds older than the multi-source
schema skip every case. Playback fallback is not covered: it needs a way to
assign a backup, which M3Undle does not offer yet.
"""

from __future__ import annotations

import platform
import time
import urllib.request
from pathlib import Path
from typing import Any

from agent.container import get_docker_gateway
from agent.suites import suite

from m3undle_lab import lineup
from m3undle_lab.api import M3UndleClient
from m3undle_lab.simulator import SimulatorInstance

SUITE = suite("multi-source", group="core", order=160)

PORT_A = 19030
PORT_B = 19031
PORT_A_MOVED = 19032
_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "providers"
FIXTURE_A = _FIXTURES / "provider-a.json"
FIXTURE_B = _FIXTURES / "provider-b.json"


def _simulator(fixture: Path, port: int) -> SimulatorInstance:
    if platform.system() == "Darwin":
        bind, host = "0.0.0.0", f"http://host.docker.internal:{port}"
    else:
        gateway = get_docker_gateway("m3undle-lab_media")
        bind, host = ("0.0.0.0", f"http://{gateway}:{port}") if gateway else ("127.0.0.1", None)
    simulator = SimulatorInstance(fixture=fixture, port=port, bind=bind, public_host=host, suite="multi-source")
    simulator.start()
    if not simulator.wait_healthy():
        simulator.stop()
        raise RuntimeError(f"Provider simulator on port {port} did not become healthy")
    return simulator


def _ready(ctx: Any, state: dict[str, Any], test_id: str, *required: str) -> bool:
    missing = [name for name in required if not state.get(name)]
    if state.get("ready") and not missing:
        return True
    reason = state.get("reason") if not state.get("ready") else f"Skipped: {', '.join(missing)} did not complete"
    ctx.skip(test_id, str(reason))
    return False


def _from(entries: dict[str, lineup.Entry], provider: str) -> dict[str, lineup.Entry]:
    return {name: entry for name, entry in entries.items() if f"(Provider {provider})" in name}


def _reads_media(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=15.0) as response:
            return response.status == 200 and len(response.read(188)) > 0
    except OSError:
        return False


@SUITE.setup
def setup(base_url: str) -> dict[str, Any]:
    state: dict[str, Any] = {"ready": False, "reason": "Multi-source suite setup did not complete", "simulators": {}}
    try:
        if not lineup.has_multi_source():
            state["reason"] = "This M3Undle build does not support multiple sources"
            return {"state": state}

        state["simulators"]["a"] = _simulator(FIXTURE_A, PORT_A)
        state["simulators"]["b"] = _simulator(FIXTURE_B, PORT_B)
        client = M3UndleClient(base_url)
        state["client"] = client
        state["name_a"] = f"multi-a-{int(time.time())}"
        state["name_b"] = f"multi-b-{int(time.time())}"
        if not client.setup(playlist_url=state["simulators"]["a"].playlist_url, provider_name=state["name_a"]):
            state["reason"] = f"Provider setup failed: {client.last_setup_error}"
            return {"state": state}
        lineup.number_groups(client)
        lineup.build(client)
        state["ready"] = True
    except Exception as exc:
        state["reason"] = f"Multi-source suite setup failed: {exc}"
    return {"state": state}


@SUITE.case("MSR-01")
def address_change_keeps_stream_urls(ctx: Any, state: dict[str, Any]) -> None:
    """A provider moving to a new address leaves published keys and numbers alone."""
    if not _ready(ctx, state, "MSR-01"):
        return
    client: M3UndleClient = state["client"]
    try:
        before = lineup.published(client)
        state["simulators"]["moved"] = _simulator(FIXTURE_A, PORT_A_MOVED)
        client.upsert_provider(name=state["name_a"], playlist_url=state["simulators"]["moved"].playlist_url)
        lineup.refresh(client)
        # Only the new address answers from here on, so media proves the move was published.
        state["simulators"].pop("a").stop()
        after = lineup.published(client)
        url = client.get_stream_urls()[0]
        numbered = bool(before) and all(entry.number for entry in before.values())
        passed = numbered and before == after and _reads_media(url)
        ctx.record("MSR-01", passed, f"before={before} after={after}")
        state["moved"] = True
    except Exception as exc:
        ctx.fail("MSR-01", str(exc))


@SUITE.case("MSR-02")
def second_provider_joins_the_lineup(ctx: Any, state: dict[str, Any]) -> None:
    """Both providers publish on one profile and the first one's channels do not move."""
    if not _ready(ctx, state, "MSR-02", "moved"):
        return
    client: M3UndleClient = state["client"]
    try:
        alone = lineup.published(client)
        status, body = client.post("/api/v1/providers/upsert", {
            "name": state["name_b"],
            "playlistUrl": state["simulators"]["b"].playlist_url,
            "maxConcurrentStreams": 2,
            "associateToProfileIds": [client.profile_id],
        })
        if status not in (200, 201):
            raise RuntimeError(f"Adding the second provider returned {status}: {body}")
        state["provider_b"] = body["provider"]["providerId"]
        lineup.refresh(client)
        client.include_all_groups(str(client.profile_id))
        client.select_all_channels(str(client.profile_id))
        lineup.number_groups(client)
        lineup.build(client)

        combined = lineup.published(client)
        first, second = _from(combined, "A"), _from(combined, "B")
        urls = [entry.url_path for entry in combined.values()]
        numbers = [entry.number for entry in combined.values()]
        passed = (
            first == alone
            and len(second) == len(alone)
            and len(urls) == len(set(urls))
            and len(numbers) == len(set(numbers))
        )
        ctx.record("MSR-02", passed, f"alone={alone} combined={combined}")
        if passed:
            state["combined"] = combined
    except Exception as exc:
        ctx.fail("MSR-02", str(exc))


@SUITE.case("MSR-03")
def failed_refresh_keeps_that_providers_channels(ctx: Any, state: dict[str, Any]) -> None:
    """One provider being unreachable removes nothing from the lineup."""
    if not _ready(ctx, state, "MSR-03", "combined"):
        return
    client: M3UndleClient = state["client"]
    try:
        state["simulators"].pop("b").stop()
        lineup.refresh(client)
        after = lineup.published(client)
        ctx.record("MSR-03", after == state["combined"], f"after={after}")
    except Exception as exc:
        ctx.fail("MSR-03", str(exc))
    finally:
        if "b" not in state["simulators"]:
            state["simulators"]["b"] = _simulator(FIXTURE_B, PORT_B)


@SUITE.case("MSR-04")
def disable_and_delete_remove_only_that_provider(ctx: Any, state: dict[str, Any]) -> None:
    """Disabling, re-enabling and deleting the second provider never moves the first."""
    if not _ready(ctx, state, "MSR-04", "combined"):
        return
    client: M3UndleClient = state["client"]
    combined: dict[str, lineup.Entry] = state["combined"]
    first = _from(combined, "A")
    try:
        path = f"/api/v1/providers/{state['provider_b']}/enabled"
        client._request("PATCH", path, body={"enabled": False}, ok_statuses=(200, 204))
        client.wait_snapshot_idle(timeout_seconds=60.0)
        # Recorded, not asserted: whether the change publishes without being asked to.
        rebuilt_itself = lineup.published(client) == first
        lineup.build(client)
        disabled = lineup.published(client)

        client._request("PATCH", path, body={"enabled": True}, ok_statuses=(200, 204))
        lineup.build(client)
        enabled = lineup.published(client)

        deleted_ok = client.delete_provider_with_retry(state["provider_b"])
        lineup.build(client)
        deleted = lineup.published(client)

        passed = disabled == first and enabled == combined and deleted_ok and deleted == first
        ctx.record(
            "MSR-04", passed,
            f"published_without_build={rebuilt_itself} disabled={disabled} enabled={enabled} deleted={deleted}",
        )
    except Exception as exc:
        ctx.fail("MSR-04", str(exc))


@SUITE.teardown
def teardown(state: dict[str, Any]) -> None:
    for simulator in state.get("simulators", {}).values():
        try:
            simulator.stop()
        except Exception:
            pass
