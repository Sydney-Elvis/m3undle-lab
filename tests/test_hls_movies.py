"""Lab suite for movies a provider supplies as HLS, played from the address in the M3U.

M3Undle passes the playlists and segments through its own addresses. Only
addresses it handed out work, so the proxy can't be used to reach other servers.
"""

from __future__ import annotations

import base64
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from agent.suites import suite

from m3undle_lab import access, lineup
from m3undle_lab.api import M3UndleClient
from m3undle_lab.hls_provider import HlsMovieProvider

SUITE = suite("hls-movies", group="core", order=131)
PORT = 19037


def _get(url: str) -> tuple[int, bytes, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "VLC/3.0.20"})
    try:
        with urllib.request.urlopen(request, timeout=20.0) as response:
            return response.status, response.read(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as error:
        return error.code, error.read(), error.headers.get("Content-Type", "")


def _addresses(playlist: bytes) -> list[str]:
    return [line for line in playlist.decode("utf-8").splitlines() if line and not line.startswith("#")]


def _ready(ctx: Any, state: dict[str, Any], test_id: str, *required: str) -> bool:
    missing = [name for name in required if not state.get(name)]
    if state.get("ready") and not missing:
        return True
    ctx.skip(test_id, str(state["reason"] if not state.get("ready") else f"Skipped: {', '.join(missing)} did not complete"))
    return False


@SUITE.setup
def setup(base_url: str) -> dict[str, Any]:
    state: dict[str, Any] = {"ready": False, "reason": ""}
    if not access.starts_locked(base_url):
        state["reason"] = "This M3Undle build does not play HLS movies from the M3U address"
        return {"state": state}
    provider = state["provider"] = HlsMovieProvider(PORT)
    client = state["client"] = M3UndleClient(base_url)
    client.clear_existing_providers()
    status, body = client.post("/api/v1/providers", {
        "name": f"hls-movies-{int(time.time())}", "playlistUrl": provider.playlist_url,
        "includeVod": True, "includeSeries": True, "maxConcurrentStreams": 2,
    })
    if status not in (200, 201):
        raise RuntimeError(f"Adding the provider returned {status}: {body}")
    client._track_created_profiles(body)
    client.provider_id = body["providerId"]
    client.activate_provider(client.provider_id)
    lineup.refresh(client)
    client.profile_id = client.resolve_provider_profile_id(client.provider_id, body["name"])
    client.activate_profile_for_setup(str(client.profile_id))
    client.include_all_groups(str(client.profile_id))
    client.select_all_channels(str(client.profile_id))
    lineup.build(client)
    entry = lineup.published(client).get(provider.MOVIE)
    if entry is None:
        raise RuntimeError(f"The movie was not published: {sorted(lineup.published(client))}")
    state["url"] = client.base_url + entry.url_path
    state["ready"] = True
    return {"state": state}


@SUITE.case("HLSM-01")
def movie_plays_from_the_m3u_address(ctx: Any, state: dict[str, Any]) -> None:
    """Through both playlist levels to every segment, byte for byte."""
    if not _ready(ctx, state, "HLSM-01"):
        return
    provider: HlsMovieProvider = state["provider"]
    status, main, content_type = _get(state["url"])
    variant = _addresses(main)
    media_status, media, _ = _get(variant[0]) if variant else (0, b"", "")
    segments = _addresses(media)
    same = [_get(url)[1] == provider.segment(index) for index, url in enumerate(segments)]
    ours = all(url.startswith(state["client"].base_url + "/") for url in variant + segments)
    ctx.record("HLSM-01",
               status == media_status == 200 and "mpegurl" in content_type.lower() and b"#EXT-X-ENDLIST" in media
               and same == [True] * provider.SEGMENTS and ours,
               f"main={status} {content_type!r} media={media_status} segments_identical={same} own_addresses={ours}")
    state["segments"], state["playlists"] = segments, main + media


@SUITE.case("HLSM-02")
def proxy_only_opens_addresses_it_handed_out(ctx: Any, state: dict[str, Any]) -> None:
    if not _ready(ctx, state, "HLSM-02", "segments"):
        return
    provider: HlsMovieProvider = state["provider"]
    segment = urlparse(state["segments"][0])
    issued = {name: values[0] for name, values in parse_qs(segment.query).items()}
    other = base64.urlsafe_b64encode(f"{provider.address}/other-secret".encode()).decode().rstrip("=")
    proxy = f"{segment.scheme}://{segment.netloc}{segment.path}"
    answers = {
        "unsigned": _get(f"{proxy}?{urlencode({'u': other})}")[0],
        "someone_elses_signature": _get(f"{proxy}?{urlencode({'u': other, 's': issued.get('s', '')})}")[0],
        "issued": _get(state["segments"][0])[0],
    }
    reached = any("other-secret" in path for path in provider.requests)
    ctx.record("HLSM-02", answers == {"unsigned": 403, "someone_elses_signature": 403, "issued": 200} and not reached,
               f"{answers} provider_reached={reached}")


@SUITE.case("HLSM-03")
def provider_login_is_not_readable_in_the_playlists(ctx: Any, state: dict[str, Any]) -> None:
    if not _ready(ctx, state, "HLSM-03", "playlists"):
        return
    ctx.record("HLSM-03", HlsMovieProvider.SECRET.split("/")[1].encode() not in state["playlists"],
               f"playlists={len(state['playlists'])} bytes")


@SUITE.teardown
def teardown(state: dict[str, Any]) -> None:
    if "client" in state:
        state["client"].clear_existing_providers()
    if "provider" in state:
        state["provider"].stop()
