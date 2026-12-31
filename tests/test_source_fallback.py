"""Lab suite for backup sources: a channel that plays when its own source does not start, or stops while watched.

Two provider simulators on one profile. Only the primary's channels are
published; the backup provider's are assigned to them. Which provider served a
viewer is read from the simulators, not guessed from the media.

Builds that cannot assign backups skip every case.
"""

from __future__ import annotations

import subprocess
import time
import urllib.request
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from agent.container import container_started_at, wait_for_restart, wait_up
from agent.suites import suite

from m3undle_lab import access, lineup
from m3undle_lab.api import HoldOpenStream, M3UndleClient
from m3undle_lab.commands import CONTAINER_NAME
from m3undle_lab.simulator import SimulatorInstance, start_reachable
from m3undle_lab.stream_scenarios import get_json, post_json, stream_status

SUITE = suite("source-fallback", group="core", order=165)

PORT_PRIMARY = 19033
PORT_BACKUP = 19034
_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "providers"
FIXTURE_PRIMARY = _FIXTURES / "provider-fallback-primary.json"
FIXTURE_BACKUP = _FIXTURES / "provider-fallback-backup.json"

ONE, TWO, EMPTY, CODEC = "Fallback One", "Fallback Two", "Fallback Empty", "Fallback Codec"
PRIMARY_CHANNEL = {ONE: "one", TWO: "two", EMPTY: "empty", CODEC: "codec"}
BACKUP_CHANNEL = {ONE: "one-backup", TWO: "two-backup", EMPTY: "empty-backup", CODEC: "codec-backup"}

# M3Undle allows 12 seconds in all. The margin is for a busy lab host.
START_BUDGET_SECONDS = 15.0
# 1316 bytes this often is just about the clip's own speed, as from a provider that sends no burst.
REAL_TIME_INTERVAL_MS = 11
# Longer than the 5 seconds one source gets, short enough not to hold up the next case.
HANG_MS = 9000
# Until the backup is opened: about 3 seconds of normal play, 8 until M3Undle gives up on a silent source, and a margin.
SWITCH_BUDGET_SECONDS = 14.0
# A channel that failed recently goes through FFmpeg, which reconnects by itself first. M3Undle waits 12 seconds then.
FFMPEG_SWITCH_BUDGET_SECONDS = 18.0
# More than M3Undle can still have buffered from the source that stopped. Much more would reach the end of the clip, which
# starts over, and M3Undle holds back what a viewer has already seen.
MEDIA_AFTER_SWITCH = 1_000_000


class Lab:
    """The running pair of providers and the channels published from the first."""

    def __init__(self, client: M3UndleClient) -> None:
        self.client = client
        self.simulators: dict[str, SimulatorInstance] = {}
        self.channel_ids: dict[str, str] = {}
        self.candidates: dict[str, dict[str, Any]] = {}
        self.backup_provider = ""

    def sim(self, which: str, path: str, body: Any = None) -> dict[str, Any]:
        url = f"http://127.0.0.1:{self.simulators[which].port}{path}"
        status, payload = get_json(url) if body is None else post_json(url, body)
        if status != 200 or not isinstance(payload, dict):
            raise RuntimeError(f"{which} simulator {path} returned {status}: {payload}")
        return payload

    def fail_with(self, which: str, channel: str, **override: Any) -> None:
        self.sim(which, f"/debug/channels/{channel}/override", override)

    def opened(self, which: str, channel: str) -> int:
        return int(self.sim(which, "/debug/state")["opened_by_channel"].get(channel, 0))

    def upstreams(self) -> int:
        return sum(int(self.sim(which, "/debug/state")["active_streams"]) for which in self.simulators)

    def close_streams(self) -> None:
        """End every session but keep cooldowns, and wait for the providers to see it."""
        self.client.post("/debug/streams/reset")
        if not _wait(lambda: self.upstreams() == 0, HANG_MS / 1000 + 10):
            raise RuntimeError(f"{self.upstreams()} provider connection(s) stayed open")

    def reset(self) -> None:
        self.close_streams()
        self.client.reset_debug_state()
        for which in self.simulators:
            self.sim(which, "/debug/reset", {})

    def url(self, name: str) -> str:
        return self.client.base_url + lineup.published(self.client)[name].url_path

    def sources_path(self, name: str) -> str:
        return f"/api/v1/profiles/{self.client.profile_id}/published-channels/{self.channel_ids[name]}/sources"

    def sources(self, name: str) -> list[str]:
        status, body = self.client.get(self.sources_path(name))
        if status != 200:
            raise RuntimeError(f"Reading sources of {name} returned {status}: {body}")
        return [str(source["providerChannelId"]) for source in body["sources"]]

    def assign(self, name: str, provider_channel_ids: list[str]) -> None:
        status, body = self.client._request(
            "PUT", self.sources_path(name), body={"providerChannelIds": provider_channel_ids},
        )
        if status != 200:
            raise RuntimeError(f"Assigning sources to {name} returned {status}: {body}")

    def backup_id(self, name: str) -> str:
        return str(self.candidates[f"{name} Backup"]["providerChannelId"])

    def forget_failures(self, name: str) -> None:
        """M3Undle sends a channel that failed recently through FFmpeg. This makes it start directly again."""
        path = f"/debug/stream-health/events/{self.client.provider_id}/{self.sources(name)[0]}"
        status, body = self.client.delete(path)
        if status not in (200, 204, 404):
            raise RuntimeError(f"Clearing the failures of {name} returned {status}: {body}")

    def make_flaky(self, name: str) -> None:
        """Let the primary fail often enough that M3Undle stops trusting the channel."""
        for _ in range(3):
            self.reset()
            self.fail_with("primary", PRIMARY_CHANNEL[name], failure_mode="http_error", failure_status_code=503)
            viewer, _ = _watch(self.url(name))
            viewer.stop()

    def relay_modes(self) -> set[str]:
        return {str(session.get("relayMode")) for session in self.client.get_active_sessions()}

    def set_primary_enabled(self, enabled: bool) -> None:
        status, body = self.client._request(
            "PATCH", f"/api/v1/providers/{self.client.provider_id}/enabled", body={"enabled": enabled},
        )
        if status not in (200, 204):
            raise RuntimeError(f"Setting enabled={enabled} returned {status}: {body}")

    def guide_titles(self, guide_id: str) -> set[str]:
        status, body = self.client.download_bytes("/xmltv/m3undle.xml")
        if status != 200:
            raise RuntimeError(f"Guide download returned {status}")
        try:
            guide = ElementTree.fromstring(body)
        except ElementTree.ParseError as exc:
            return {f"unreadable guide: {exc}; starts with {body[:60]!r}"}
        return {
            programme.findtext("title") or ""
            for programme in guide.iter("programme")
            if programme.get("channel") == guide_id
        }


def _wait(condition: Callable[[], bool], timeout_seconds: float) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)
    return True


def _watch(url: str) -> tuple[HoldOpenStream, float | None]:
    """Tune in and stay. Returns the seconds until media arrived, or None if it never did."""
    viewer = HoldOpenStream(url, hold_seconds=60.0, chunk_size=1316)
    started = time.monotonic()
    viewer.start()
    _wait(lambda: viewer.bytes_read > 0 or viewer.finished, START_BUDGET_SECONDS)
    return viewer, round(time.monotonic() - started, 1) if viewer.bytes_read > 0 else None


def _ready(ctx: Any, state: dict[str, Any], test_id: str, *required: str) -> bool:
    missing = [name for name in required if not state.get(name)]
    if state.get("ready") and not missing:
        return True
    reason = state.get("reason") if not state.get("ready") else f"Skipped: {', '.join(missing)} did not complete"
    ctx.skip(test_id, str(reason))
    return False


@SUITE.setup
def setup(base_url: str) -> dict[str, Any]:
    state: dict[str, Any] = {"ready": False, "reason": "Source-fallback suite setup did not complete"}
    client = M3UndleClient(base_url)
    lab = state["lab"] = Lab(client)
    try:
        if not lineup.has_multi_source() or not lineup.has_backup_sources(client):
            state["reason"] = "This M3Undle build does not support backup sources"
            return {"state": state}

        for which, fixture, port in (
            ("primary", FIXTURE_PRIMARY, PORT_PRIMARY), ("backup", FIXTURE_BACKUP, PORT_BACKUP),
        ):
            lab.simulators[which] = start_reachable(fixture, port, suite=SUITE.name)

        # One stream at a time, so the capacity case needs only one other viewer.
        state["while_watching"] = access.starts_locked(base_url)
        stamp = int(time.time())
        if not client.setup(
            playlist_url=lab.simulators["primary"].playlist_url, provider_name=f"fallback-primary-{stamp}",
            max_concurrent_streams=1,
        ):
            state["reason"] = f"Provider setup failed: {client.last_setup_error}"
            return {"state": state}
        lineup.number_groups(client)
        lineup.build(client)

        backup = lab.simulators["backup"]
        status, body = client.post("/api/v1/providers/upsert", {
            "name": f"fallback-backup-{stamp}",
            "playlistUrl": backup.playlist_url,
            "xmltvUrl": f"{backup.public_host}/epg/guide.xml",
            "maxConcurrentStreams": 4,
            "associateToProfileIds": [client.profile_id],
        })
        if status not in (200, 201):
            raise RuntimeError(f"Adding the backup provider returned {status}: {body}")
        lab.backup_provider = str(body["provider"]["providerId"])
        lineup.refresh(client)

        profile = f"/api/v1/profiles/{client.profile_id}"
        status, channels = client.get(f"{profile}/published-channels")
        lab.channel_ids = {str(item["displayName"]): str(item["channelId"]) for item in channels}
        status, found = client.get(f"{profile}/source-candidates?q=fallback")
        lab.candidates = {str(item["displayName"]): item for item in found}
        state["original"] = lineup.published(client)
        if set(state["original"]) != set(PRIMARY_CHANNEL):
            raise RuntimeError(f"Only the primary's channels should be published: {sorted(state['original'])}")
        state["ready"] = True
    except Exception as exc:
        state["reason"] = f"Source-fallback suite setup failed: {exc}"
        # Reaching here means the build supports backups, so this is a fault and not a reason to skip.
        state["setup_failed"] = True
    if not state["ready"] and state.get("setup_failed"):
        teardown(state)
        raise RuntimeError(state["reason"])
    return {"state": state}


@SUITE.case("SRC-01")
def assigning_and_reordering_change_nothing_published(ctx: Any, state: dict[str, Any]) -> None:
    """URLs, numbers and guide IDs stay the same, and the order survives a refresh."""
    if not _ready(ctx, state, "SRC-01"):
        return
    lab: Lab = state["lab"]
    own = lab.sources(ONE)
    for name in PRIMARY_CHANNEL:
        lab.assign(name, [*lab.sources(name), lab.backup_id(name)])
    assigned = lineup.published(lab.client)

    swapped = [lab.backup_id(ONE), own[0]]
    lab.assign(ONE, swapped)
    lineup.refresh(lab.client)
    kept, reordered = lab.sources(ONE), lineup.published(lab.client)
    lab.assign(ONE, swapped[::-1])

    passed = len(own) == 1 and assigned == state["original"] == reordered and kept == swapped
    ctx.record("SRC-01", passed, f"own={own} order_after_refresh={kept} assigned={assigned} reordered={reordered}")
    state["assigned"] = True


@SUITE.case("SRC-02")
def healthy_primary_is_the_only_source_opened(ctx: Any, state: dict[str, Any]) -> None:
    if not _ready(ctx, state, "SRC-02", "assigned"):
        return
    lab: Lab = state["lab"]
    lab.reset()
    viewer, seconds = _watch(lab.url(ONE))
    primary, backup = lab.opened("primary", "one"), lab.opened("backup", "one-backup")
    viewer.stop()
    ctx.record("SRC-02", seconds is not None and primary == 1 and backup == 0,
               f"media_after={seconds}s primary_opened={primary} backup_opened={backup}")


@SUITE.case("SRC-03")
def primary_at_its_stream_limit(ctx: Any, state: dict[str, Any]) -> None:
    """A full provider is not a failed one: the backup plays, and the primary is used again once it has room.

    Runs before the failure cases. A channel that failed recently is remuxed, which starts
    more slowly and would blur what this case is about.
    """
    if not _ready(ctx, state, "SRC-03", "assigned"):
        return
    lab: Lab = state["lab"]
    lab.reset()
    other, other_seconds = _watch(lab.url(TWO))
    viewer, seconds = _watch(lab.url(ONE))
    while_full = (lab.opened("primary", "one"), lab.opened("backup", "one-backup"))
    viewer.stop()
    other.stop()

    lab.close_streams()
    again, again_seconds = _watch(lab.url(ONE))
    with_room = (lab.opened("primary", "one"), lab.opened("backup", "one-backup"))
    again.stop()

    passed = None not in (other_seconds, seconds, again_seconds) and while_full == (0, 1) and with_room == (1, 1)
    ctx.record("SRC-03", passed, f"(primary, backup) opened: while_full={while_full} with_room={with_room} "
                                 f"media_after={other_seconds}s/{seconds}s/{again_seconds}s")


def _falls_back(ctx: Any, state: dict[str, Any], test_id: str, name: str, **override: Any) -> None:
    if not _ready(ctx, state, test_id, "assigned"):
        return
    lab: Lab = state["lab"]
    lab.reset()
    if override:
        lab.fail_with("primary", PRIMARY_CHANNEL[name], **override)
    viewer, seconds = _watch(lab.url(name))
    primary = lab.opened("primary", PRIMARY_CHANNEL[name])
    backup = lab.opened("backup", BACKUP_CHANNEL[name])
    viewer.stop()
    ctx.record(test_id, viewer.status == 200 and seconds is not None and primary >= 1 and backup == 1,
               f"status={viewer.status} media_after={seconds}s primary_opened={primary} backup_opened={backup}")


@SUITE.case("SRC-04")
def primary_returns_an_error(ctx: Any, state: dict[str, Any]) -> None:
    _falls_back(ctx, state, "SRC-04", ONE, failure_mode="http_error", failure_status_code=503)


@SUITE.case("SRC-05")
def primary_hangs(ctx: Any, state: dict[str, Any]) -> None:
    _falls_back(ctx, state, "SRC-05", ONE, startup_delay_ms=HANG_MS)


@SUITE.case("SRC-06")
def primary_drops_the_connection(ctx: Any, state: dict[str, Any]) -> None:
    _falls_back(ctx, state, "SRC-06", ONE, failure_mode="reset_before_headers")


@SUITE.case("SRC-07")
def primary_answers_without_media(ctx: Any, state: dict[str, Any]) -> None:
    _falls_back(ctx, state, "SRC-07", EMPTY)


@SUITE.case("SRC-08")
def two_viewers_share_one_backup_connection(ctx: Any, state: dict[str, Any]) -> None:
    if not _ready(ctx, state, "SRC-08", "assigned"):
        return
    lab: Lab = state["lab"]
    lab.reset()
    lab.fail_with("primary", "one", failure_mode="http_error", failure_status_code=503)
    url = lab.url(ONE)
    viewers = [HoldOpenStream(url, hold_seconds=60.0, chunk_size=1316) for _ in range(2)]
    for viewer in viewers:
        viewer.start()
    playing = _wait(lambda: all(viewer.bytes_read > 0 for viewer in viewers), START_BUDGET_SECONDS)

    # The primary is back, but whoever joins now joins what is already playing.
    lab.fail_with("primary", "one")
    lab.client.post("/debug/strikes/reset")
    tried_before = lab.opened("primary", "one")
    late, late_seconds = _watch(url)
    tried_after, backup = lab.opened("primary", "one"), lab.opened("backup", "one-backup")
    for viewer in (*viewers, late):
        viewer.stop()
    ctx.record("SRC-08", playing and late_seconds is not None and backup == 1 and tried_after == tried_before,
               f"playing={playing} late_viewer_after={late_seconds}s backup_opened={backup} "
               f"primary_opened={tried_before}->{tried_after}")


@SUITE.case("SRC-09")
def every_source_down(ctx: Any, state: dict[str, Any]) -> None:
    """The viewer gets a prompt 503 to retry, and nothing stays open."""
    if not _ready(ctx, state, "SRC-09", "assigned"):
        return
    lab: Lab = state["lab"]
    lab.reset()
    for which, channel in (("primary", "one"), ("backup", "one-backup")):
        lab.fail_with(which, channel, failure_mode="http_error", failure_status_code=503)
    started = time.monotonic()
    status, retry_after = stream_status(lab.url(ONE), read_timeout_seconds=30.0)
    seconds = round(time.monotonic() - started, 1)
    tried = (lab.opened("primary", "one"), lab.opened("backup", "one-backup"))
    closed = _wait(lambda: lab.upstreams() == 0, 5.0)
    sessions = len(lab.client.get_active_sessions())
    ctx.record("SRC-09",
               status == 503 and bool(retry_after) and seconds <= START_BUDGET_SECONDS and min(tried) >= 1
               and closed and sessions == 0,
               f"status={status} retry_after={retry_after!r} after={seconds}s tried={tried} closed={closed} sessions={sessions}")


def _hls_segments(manifest_url: str, *, beyond: set[str] = frozenset(), timeout_seconds: float = 40.0) -> tuple[list[str], str]:
    """Poll a generated HLS manifest, as a player does, until it lists a segment that is not in `beyond`."""
    error = ""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(manifest_url, timeout=30.0) as response:
                text = response.read().decode("utf-8", errors="replace")
            segments = [line for line in text.splitlines() if line.strip() and not line.startswith("#")]
            if set(segments) - beyond:
                return segments, error
            if "#EXT-X-ENDLIST" in text:
                return [], "the playlist ended"
        except OSError as exc:
            error = str(exc)
        time.sleep(1.0)
    return [], error


@SUITE.case("SRC-10")
def generated_hls_falls_back(ctx: Any, state: dict[str, Any]) -> None:
    if not _ready(ctx, state, "SRC-10", "assigned"):
        return
    lab: Lab = state["lab"]
    lab.reset()
    lab.fail_with("primary", "one", failure_mode="http_error", failure_status_code=503)
    key = lineup.published(lab.client)[ONE].url_path.split("/")[2]
    manifest_url = f"{lab.client.base_url}/hls/{key}/index.m3u8"

    segments, error = _hls_segments(manifest_url)
    first_byte = b""
    if segments:
        with urllib.request.urlopen(urljoin(manifest_url, segments[0]), timeout=15.0) as response:
            first_byte = response.read(1)
    primary, backup = lab.opened("primary", "one"), lab.opened("backup", "one-backup")
    ctx.record("SRC-10", first_byte == b"\x47" and primary >= 1 and backup == 1,
               f"segments={len(segments)} first_byte={first_byte!r} primary_opened={primary} backup_opened={backup} error={error}")


@SUITE.case("SRC-13")
def recovered_primary_sending_in_real_time(ctx: Any, state: dict[str, Any]) -> None:
    """After recent failures M3Undle remuxes a channel, and the slower start must not count as another failure."""
    if not _ready(ctx, state, "SRC-13", "assigned"):
        return
    lab: Lab = state["lab"]
    lab.make_flaky(TWO)
    lab.reset()
    lab.fail_with("primary", "two", chunk_interval_ms=REAL_TIME_INTERVAL_MS)
    viewer, seconds = _watch(lab.url(TWO))
    relays = [str(session.get("relayMode")) for session in lab.client.get_active_sessions()]
    primary, backup = lab.opened("primary", "two"), lab.opened("backup", "two-backup")
    viewer.stop()
    ctx.record("SRC-13", seconds is not None and primary == 1 and backup == 0 and relays == ["FfmpegCleanRemux"],
               f"media_after={seconds}s primary_opened={primary} backup_opened={backup} relays={relays}")


def _ready_while_watching(ctx: Any, state: dict[str, Any], test_id: str) -> bool:
    if state.get("ready") and not state["while_watching"]:
        ctx.skip(test_id, "This M3Undle build does not switch to a backup while a channel is being watched")
        return False
    return _ready(ctx, state, test_id, "assigned")


def _break_while_watching(
    lab: Lab, name: str, *, stops: dict[str, Any], afterwards: dict[str, Any], viewers: int = 1,
) -> list[HoldOpenStream]:
    """Tune in, and let the primary stop as `stops` says after about 3 seconds of media.

    `afterwards` is what the primary answers to every later connection.
    """
    lab.reset()
    channel = PRIMARY_CHANNEL[name]
    lab.fail_with("primary", channel, **stops)
    watching = [HoldOpenStream(lab.url(name), hold_seconds=150.0, chunk_size=1316, record=True) for _ in range(viewers)]
    for viewer in watching:
        viewer.start()
    if not _wait(lambda: all(viewer.bytes_read > 0 for viewer in watching), START_BUDGET_SECONDS):
        raise RuntimeError(f"{name} did not start playing from the primary")
    lab.fail_with("primary", channel, **afterwards)
    return watching


def _plays_on(viewers: list[HoldOpenStream], more_bytes: int = MEDIA_AFTER_SWITCH, timeout_seconds: float = 30.0) -> bool:
    """True when every viewer gets that much more on the connection it already has."""
    targets = [viewer.bytes_read + more_bytes for viewer in viewers]
    _wait(
        lambda: all(viewer.bytes_read >= target for viewer, target in zip(viewers, targets))
        or any(viewer.finished for viewer in viewers),
        timeout_seconds,
    )
    return all(viewer.bytes_read >= target for viewer, target in zip(viewers, targets))


def _decode_problems(media: bytes) -> list[str]:
    """What a player would trip over: timestamps that jump back, or more damage than the one frame cut off at the switch."""
    whole_packets = bytes(media[: len(media) // 188 * 188])
    result = subprocess.run(
        ["docker", "exec", "-i", CONTAINER_NAME, "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "mpegts",
         "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"],
        input=whole_packets, capture_output=True, timeout=60, check=False,
    )
    lines = result.stderr.decode("utf-8", errors="replace").strip().splitlines()
    jumps = [line for line in lines if "dts" in line.lower() or "timestamp" in line.lower()]
    return jumps or (lines if len(lines) > 3 or result.returncode else [])


def _switches(
    ctx: Any, state: dict[str, Any], test_id: str, *, stops: dict[str, Any], afterwards: dict[str, Any], relay: str = "Direct",
) -> None:
    if not _ready_while_watching(ctx, state, test_id):
        return
    lab: Lab = state["lab"]
    if relay == "Direct":
        lab.forget_failures(ONE)
        budget = SWITCH_BUDGET_SECONDS
    else:
        lab.make_flaky(ONE)
        budget = FFMPEG_SWITCH_BUDGET_SECONDS
    viewers = _break_while_watching(lab, ONE, stops=stops, afterwards=afterwards)
    relays = lab.relay_modes()
    started = time.monotonic()
    switched = _wait(lambda: lab.opened("backup", "one-backup") > 0, budget)
    seconds = round(time.monotonic() - started, 1)
    playing = switched and _plays_on(viewers)
    backup = lab.opened("backup", "one-backup")
    viewers[0].stop()
    problems = _decode_problems(viewers[0].recording or b"")
    ctx.record(test_id, playing and backup == 1 and not problems and relays == {relay},
               f"switched_after={seconds}s (with about 3s of normal play) playing={playing} backup_opened={backup} "
               f"viewer={viewers[0].finish_reason} relay={relays} decode_problems={problems[:3] or 'none'}")


@SUITE.case("SRC-14")
def primary_ends_while_watching(ctx: Any, state: dict[str, Any]) -> None:
    """The connection closes and the provider then answers 503. The viewer keeps the same connection."""
    _switches(ctx, state, "SRC-14", stops={"failure_mode": "close_after_chunks"},
              afterwards={"failure_mode": "http_error", "failure_status_code": 503})


@SUITE.case("SRC-15")
def primary_goes_silent_while_watching(ctx: Any, state: dict[str, Any]) -> None:
    """The connection stays open without sending anything, and so does the next one."""
    _switches(ctx, state, "SRC-15", stops={"failure_mode": "stall_after_chunks", "stall_seconds": 15},
              afterwards={"startup_delay_ms": HANG_MS})


@SUITE.case("SRC-16")
def primary_unreachable_while_watching(ctx: Any, state: dict[str, Any]) -> None:
    """Every later connection is reset, as when the provider's server goes down."""
    _switches(ctx, state, "SRC-16", stops={"failure_mode": "close_after_chunks"},
              afterwards={"failure_mode": "reset_before_headers"})


@SUITE.case("SRC-21")
def flaky_primary_ends_while_watching(ctx: Any, state: dict[str, Any]) -> None:
    """A channel that failed before goes through FFmpeg, which first tries to reconnect by itself."""
    _switches(ctx, state, "SRC-21", stops={"failure_mode": "close_after_chunks"},
              afterwards={"failure_mode": "http_error", "failure_status_code": 503}, relay="FfmpegCleanRemux")


@SUITE.case("SRC-17")
def two_viewers_switch_together_and_stay(ctx: Any, state: dict[str, Any]) -> None:
    """Both continue on one backup connection, and nobody is moved back when the primary recovers."""
    if not _ready_while_watching(ctx, state, "SRC-17"):
        return
    lab: Lab = state["lab"]
    lab.forget_failures(ONE)
    viewers = _break_while_watching(lab, ONE, viewers=2, stops={"failure_mode": "close_after_chunks"},
                                    afterwards={"failure_mode": "http_error", "failure_status_code": 503})
    _wait(lambda: lab.opened("backup", "one-backup") > 0, SWITCH_BUDGET_SECONDS)
    playing = _plays_on(viewers)
    lab.fail_with("primary", "one")
    tried_before = lab.opened("primary", "one")
    time.sleep(4.0)
    stayed = _plays_on(viewers, more_bytes=300_000)
    tried_after, backup = lab.opened("primary", "one"), lab.opened("backup", "one-backup")
    for viewer in viewers:
        viewer.stop()
    ctx.record("SRC-17", playing and stayed and backup == 1 and tried_after == tried_before,
               f"playing={playing} still_playing={stayed} backup_opened={backup} primary_opened={tried_before}->{tried_after}")


@SUITE.case("SRC-18")
def every_source_down_while_watching(ctx: Any, state: dict[str, Any]) -> None:
    """The viewer is kept, and plays on once a source works again."""
    if not _ready_while_watching(ctx, state, "SRC-18"):
        return
    lab: Lab = state["lab"]
    down = {"failure_mode": "http_error", "failure_status_code": 503}
    lab.forget_failures(ONE)
    viewers = _break_while_watching(lab, ONE, stops={"failure_mode": "close_after_chunks"}, afterwards=down)
    lab.fail_with("backup", "one-backup", **down)
    tried = _wait(lambda: lab.opened("backup", "one-backup") > 0, SWITCH_BUDGET_SECONDS)
    time.sleep(12.0)
    kept = not viewers[0].finished
    lab.fail_with("backup", "one-backup")
    playing = _plays_on(viewers, timeout_seconds=45.0)
    viewers[0].stop()
    ctx.record("SRC-18", tried and kept and playing,
               f"backup_tried={tried} connection_kept={kept} plays_again={playing} viewer={viewers[0].finish_reason} "
               f"opened={(lab.opened('primary', 'one'), lab.opened('backup', 'one-backup'))}")


@SUITE.case("SRC-19")
def generated_hls_switches_while_watching(ctx: Any, state: dict[str, Any]) -> None:
    if not _ready_while_watching(ctx, state, "SRC-19"):
        return
    lab: Lab = state["lab"]
    lab.forget_failures(ONE)
    lab.reset()
    lab.fail_with("primary", "one", failure_mode="close_after_chunks")
    key = lineup.published(lab.client)[ONE].url_path.split("/")[2]
    manifest_url = f"{lab.client.base_url}/hls/{key}/index.m3u8"
    seen: set[str] = set(_hls_segments(manifest_url)[0])
    lab.fail_with("primary", "one", failure_mode="http_error", failure_status_code=503)

    deadline = time.monotonic() + SWITCH_BUDGET_SECONDS
    while lab.opened("backup", "one-backup") == 0 and time.monotonic() < deadline:
        seen |= set(_hls_segments(manifest_url, timeout_seconds=2.0)[0])
    # The segment that was being written when the primary stopped can still appear, so wait for a few.
    newer: set[str] = set()
    error = ""
    while seen and len(newer) < 3 and time.monotonic() < deadline + 40.0:
        segments, error = _hls_segments(manifest_url, beyond=seen | newer, timeout_seconds=15.0)
        if not segments:
            break
        newer |= set(segments) - seen
    first_byte = b""
    if newer and segments:
        with urllib.request.urlopen(urljoin(manifest_url, segments[-1]), timeout=15.0) as response:
            first_byte = response.read(1)
    primary, backup = lab.opened("primary", "one"), lab.opened("backup", "one-backup")
    ctx.record("SRC-19", bool(seen) and len(newer) >= 3 and first_byte == b"\x47" and backup == 1,
               f"segments_before={len(seen)} segments_after={len(newer)} first_byte={first_byte!r} "
               f"primary_opened={primary} backup_opened={backup} error={error}")


@SUITE.case("SRC-20")
def backup_with_other_codecs(ctx: Any, state: dict[str, Any]) -> None:
    """A player can't change codecs mid-stream: its stream ends, and the reconnect gets the backup."""
    if not _ready_while_watching(ctx, state, "SRC-20"):
        return
    lab: Lab = state["lab"]
    lab.forget_failures(CODEC)
    viewer = _break_while_watching(lab, CODEC, stops={"failure_mode": "close_after_chunks"},
                                   afterwards={"failure_mode": "http_error", "failure_status_code": 503})[0]
    ended = _wait(lambda: viewer.finished, SWITCH_BUDGET_SECONDS)
    again, seconds = _watch(lab.url(CODEC))
    backup = lab.opened("backup", "codec-backup")
    again.stop()
    viewer.stop()
    ctx.record("SRC-20", ended and seconds is not None and backup >= 1,
               f"ended={ended} ({viewer.finish_reason}) reconnect_media_after={seconds}s backup_opened={backup}")


def _keeps_playing_from_backup(lab: Lab, original: dict[str, lineup.Entry]) -> tuple[bool, str]:
    """Every channel has a backup, so the whole lineup should outlive its provider."""
    same, entries = lineup.wait_published(lab.client, lambda current: current == original)
    lab.reset()
    # The URL a client saved while the primary was still there.
    viewer, seconds = _watch(lab.client.base_url + original[ONE].url_path)
    backup = lab.opened("backup", "one-backup")
    viewer.stop()

    guide = lineup.has_provider_order(lab.client)
    titles = lab.guide_titles(original[ONE].guide_id) if guide else set()
    guide_ok = not guide or titles == {f"{ONE} Backup Programme"}
    return (
        same and seconds is not None and backup == 1 and guide_ok,
        f"same_lineup={same} saved_url_media_after={seconds}s backup_opened={backup} "
        f"guide={sorted(titles)} guide_required={guide} lineup={entries if not same else '(unchanged)'}",
    )


@SUITE.case("SRC-11")
def primary_provider_disabled(ctx: Any, state: dict[str, Any]) -> None:
    """Channels with a backup keep their place, URL and number, and take the backup's guide."""
    if not _ready(ctx, state, "SRC-11", "assigned"):
        return
    lab: Lab = state["lab"]
    # A channel without a backup leaves, which also shows that the change was published.
    lab.assign(TWO, lab.sources(TWO)[:1])
    lab.set_primary_enabled(False)
    try:
        remaining = {name: entry for name, entry in state["original"].items() if name != TWO}
        passed, detail = _keeps_playing_from_backup(lab, remaining)
    finally:
        lab.set_primary_enabled(True)
    restored, _ = lineup.wait_published(lab.client, lambda current: current == state["original"])
    lab.client.wait_snapshot_idle(timeout_seconds=60.0)
    lab.assign(TWO, [*lab.sources(TWO), lab.backup_id(TWO)])
    ctx.record("SRC-11", passed and restored, f"{detail} restored={restored}")


@SUITE.case("SRC-12")
def primary_provider_deleted_then_restarted(ctx: Any, state: dict[str, Any]) -> None:
    """Runs last: deleting the primary keeps the channels, and a restart keeps the source order."""
    if not _ready(ctx, state, "SRC-12", "assigned"):
        return
    lab: Lab = state["lab"]
    lab.assign(ONE, [*lab.sources(ONE), lab.backup_id(TWO)])
    if not lab.client.delete_provider_with_retry(str(lab.client.provider_id)):
        raise RuntimeError("The primary provider could not be deleted")
    lab.client.wait_snapshot_idle(timeout_seconds=60.0)
    passed, detail = _keeps_playing_from_backup(lab, state["original"])

    order = [lab.backup_id(TWO), lab.backup_id(ONE)]
    lab.assign(ONE, order)
    started_at = container_started_at(CONTAINER_NAME)
    subprocess.run(["docker", "restart", CONTAINER_NAME], capture_output=True, timeout=45.0, check=True)
    if not wait_for_restart(CONTAINER_NAME, started_at, timeout=60.0) or not wait_up(
        lab.client.base_url, CONTAINER_NAME, health_paths=("/livez", "/health"), timeout=90.0,
    ):
        raise RuntimeError("M3Undle did not come back after the restart")

    kept, same = lab.sources(ONE) == order, lineup.published(lab.client) == state["original"]
    lab.reset()
    viewer, seconds = _watch(lab.url(ONE))
    first_choice = lab.opened("backup", "two-backup")
    viewer.stop()
    ctx.record("SRC-12", passed and kept and same and seconds is not None and first_choice == 1,
               f"deleted: {detail}; restarted: order_kept={kept} same_lineup={same} "
               f"media_after={seconds}s first_choice_opened={first_choice}")


@SUITE.teardown
def teardown(state: dict[str, Any]) -> None:
    for simulator in state["lab"].simulators.values():
        try:
            simulator.stop()
        except Exception:
            pass
