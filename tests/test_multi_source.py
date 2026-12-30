"""Lab suite for combined lineups and stored stream keys.

Two provider simulators on one profile. Builds older than the multi-source
schema skip every case, and cases for behaviour added later skip on builds
without it. Backup sources are covered by the source-fallback suite.
"""

from __future__ import annotations

import time
import urllib.request
from pathlib import Path
from typing import Any

from agent.suites import suite

from m3undle_lab import lineup
from m3undle_lab.api import M3UndleClient
from m3undle_lab.simulator import start_reachable

SUITE = suite("multi-source", group="core", order=160)

PORT_A = 19030
PORT_B = 19031
PORT_A_MOVED = 19032
_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "providers"
FIXTURE_A = _FIXTURES / "provider-a.json"
FIXTURE_B = _FIXTURES / "provider-b.json"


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

        state["simulators"]["a"] = start_reachable(FIXTURE_A, PORT_A, suite=SUITE.name)
        state["simulators"]["b"] = start_reachable(FIXTURE_B, PORT_B, suite=SUITE.name)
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
        state["simulators"]["moved"] = start_reachable(FIXTURE_A, PORT_A_MOVED, suite=SUITE.name)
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
            state["simulators"]["b"] = start_reachable(FIXTURE_B, PORT_B, suite=SUITE.name)


@SUITE.case("MSR-05")
def provider_order_moves_numbers_but_not_streams(ctx: Any, state: dict[str, Any]) -> None:
    """Putting the second provider first renumbers after a build, and undoing it restores the lineup."""
    if not _ready(ctx, state, "MSR-05", "combined"):
        return
    client: M3UndleClient = state["client"]
    combined: dict[str, lineup.Entry] = state["combined"]
    if not lineup.has_provider_order(client):
        ctx.skip("MSR-05", "This M3Undle build cannot reorder a profile's providers")
        return

    path = f"/api/v1/profiles/{client.profile_id}/provider-order"
    order = [str(client.provider_id), state["provider_b"]]
    try:
        status, body = client._request("PUT", path, body={"providerIds": order[::-1]})
        if status != 204:
            raise RuntimeError(f"Reordering returned {status}: {body}")
        saved_only = lineup.published(client)
        lineup.build(client)
        swapped = lineup.published(client)
    finally:
        client._request("PUT", path, body={"providerIds": order})
        lineup.build(client)
    restored = lineup.published(client)

    def identity(entries: dict[str, lineup.Entry]) -> dict[str, tuple[str, str]]:
        return {name: (entry.url_path, entry.guide_id) for name, entry in entries.items()}

    def lowest(entries: dict[str, lineup.Entry]) -> int:
        return min(int(entry.number) for entry in entries.values())

    passed = (
        saved_only == combined
        and identity(swapped) == identity(combined)
        and lowest(_from(combined, "A")) < lowest(_from(combined, "B"))
        and lowest(_from(swapped, "B")) < lowest(_from(swapped, "A"))
        and restored == combined
    )
    ctx.record("MSR-05", passed, f"saved_only={saved_only == combined} swapped={swapped} restored={restored == combined}")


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
        # Builds that can assign backups also publish this change without being asked to.
        must_rebuild = lineup.has_backup_sources(client)
        rebuilt_itself, _ = lineup.wait_published(
            client, lambda entries: entries == first, timeout_seconds=60.0 if must_rebuild else 0.0,
        )
        lineup.build(client)
        disabled = lineup.published(client)

        client._request("PATCH", path, body={"enabled": True}, ok_statuses=(200, 204))
        lineup.build(client)
        enabled = lineup.published(client)

        deleted_ok = client.delete_provider_with_retry(state["provider_b"])
        lineup.build(client)
        deleted = lineup.published(client)

        passed = (
            disabled == first and enabled == combined and deleted_ok and deleted == first
            and (rebuilt_itself or not must_rebuild)
        )
        ctx.record(
            "MSR-04", passed,
            f"published_without_build={rebuilt_itself} required={must_rebuild} disabled={disabled} enabled={enabled} deleted={deleted}",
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
