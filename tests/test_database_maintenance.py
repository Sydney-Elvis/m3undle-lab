"""Lab suite for manual SQLite compaction (Settings -> Database).

Unit tests already cover the service and API in-process. This suite covers what
only a real container and real files can: the host-visible file really shrinks,
no WAL or safety checkpoint is left behind, live streams survive, published
output is unchanged, the exclusion guards hold over HTTP, and a stale
"Running" marker is reported as Interrupted after a restart.

Reclaimable space is created on the host while the container is stopped (the
data directory is bind-mounted), so no giant simulator fixture is needed.
Set LAB_DB_MAINT_SEED_MB to change the filler size (default 400).
"""

from __future__ import annotations

import os
import platform
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

from agent import common as lab_common
from agent.container import get_docker_gateway, wait_up
from agent.suites import suite

from m3undle_lab import db_maintenance as dbm
from m3undle_lab.api import HoldOpenStream, M3UndleClient
from m3undle_lab.commands import CONTAINER_NAME, HOST_OVERRIDE, SERVICE
from m3undle_lab.simulator import SimulatorInstance


SUITE = suite("database-maintenance", group="core", order=155)
SIM_PORT = 19028
SIM_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "providers" / "provider-a.json"
MAINT_PATH = "/api/v1/maintenance/database"
SEED_MB = int(os.environ.get("LAB_DB_MAINT_SEED_MB", "400"))
DELETE_FRACTION = 0.5
COMPACTION_TIMEOUT_SECONDS = 300.0
HEALTH_PATHS = ("/livez", "/health")


def _simulator_address() -> tuple[str, str | None]:
    if platform.system() == "Darwin":
        return "0.0.0.0", f"http://host.docker.internal:{SIM_PORT}"
    gateway = get_docker_gateway("m3undle-lab_media")
    if gateway:
        return "0.0.0.0", f"http://{gateway}:{SIM_PORT}"
    return "127.0.0.1", None


def _safe_target(base_url: str) -> str | None:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.port != 8080:
        return f"Refusing destructive database-maintenance test against non-lab target {base_url!r}"
    return None


def _stop_stack() -> None:
    lab_common.run(lab_common.compose_command("down", "--remove-orphans", extra_compose_files=[HOST_OVERRIDE]), check=False)


def _start_stack(base_url: str) -> bool:
    lab_common.compose_up_only(SERVICE, extra_compose_files=[HOST_OVERRIDE])
    return wait_up(base_url, CONTAINER_NAME, health_paths=HEALTH_PATHS)


def _restart_stack(base_url: str) -> bool:
    _stop_stack()
    return _start_stack(base_url)


def _identity(client: M3UndleClient) -> dict[str, list[tuple[Any, Any]]]:
    """Stable identity of configured providers and profiles (no volatile timestamps)."""
    return {
        "providers": sorted((p.get("providerId"), p.get("name")) for p in client.list_providers() if isinstance(p, dict)),
        "profiles": sorted((p.get("profileId"), p.get("name")) for p in client.list_profiles() if isinstance(p, dict)),
    }


def _ensure_published(client: M3UndleClient, profile_id: str) -> None:
    """A restart may not bring the in-memory snapshot back; rebuild if the M3U is gone."""
    status, _ = client.download_bytes("/m3u/m3undle.m3u", timeout=60.0)
    if status == 200:
        return
    client.build_snapshot()
    if not client.poll_build_completion(profile_id):
        raise RuntimeError("Snapshot build after restart did not complete")


def _storage(client: M3UndleClient) -> dict[str, Any]:
    status, body = client.get(MAINT_PATH)
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get("storage"), dict):
        raise RuntimeError(f"Maintenance GET returned {status}: {body}")
    return body


def _ready(ctx: Any, state: dict[str, Any], test_id: str) -> M3UndleClient | None:
    client = state.get("client")
    if state.get("ready") and isinstance(client, M3UndleClient):
        return client
    ctx.skip(test_id, str(state.get("reason") or "Database-maintenance suite setup did not complete"))
    return None


def _prior_ok(ctx: Any, state: dict[str, Any], test_id: str, required: str) -> bool:
    if state.get(required):
        return True
    ctx.skip(test_id, f"Skipped because prerequisite {required} did not complete")
    return False


@SUITE.setup
def setup(base_url: str) -> dict[str, Any]:
    state: dict[str, Any] = {
        "ready": False,
        "reason": _safe_target(base_url) or "Database-maintenance suite setup did not complete",
        "client": None,
        "simulator": None,
        "stream": None,
        "data_dir": lab_common.runtime_data_dir(),
    }
    if _safe_target(base_url):
        return {"state": state}
    try:
        client = M3UndleClient(base_url)
        state["client"] = client
        capability, detail = dbm.maintenance_api_capability(*client.get(MAINT_PATH))
        if capability != "supported":
            state["reason"] = detail
            return {"state": state}
        bind, public_host = _simulator_address()
        simulator = SimulatorInstance(
            fixture=SIM_FIXTURE, port=SIM_PORT, bind=bind, public_host=public_host, suite="database-maintenance"
        )
        state["simulator"] = simulator
        simulator.start()
        if not simulator.wait_healthy():
            state["reason"] = "Provider simulator did not become healthy"
            return {"state": state}
        if not client.setup(playlist_url=simulator.playlist_url, provider_name=f"db-maintenance-{int(time.time())}"):
            state["reason"] = f"Provider setup failed: {client.last_setup_error}"
            return {"state": state}
        state["profile_id"] = str(client.profile_id or "")
        state["ready"] = bool(state["profile_id"])
        if not state["ready"]:
            state["reason"] = "Provider setup did not return a profile"
    except Exception as exc:
        state["reason"] = f"Database-maintenance suite setup failed: {exc}"
    return {"state": state}


@SUITE.case("DBM-01")
def dbm_01(ctx: Any, state: dict[str, Any]) -> None:
    """Stats shape is sane, and a database with nothing to reclaim is left alone."""
    client = _ready(ctx, state, "DBM-01")
    if client is None:
        return
    try:
        body = _storage(client)
        storage = body["storage"]
        required = (
            "fileBytes", "walBytes", "allocatedBytes", "occupiedBytes", "reusableBytes",
            "reusableFraction", "autoVacuumMode", "journalMode", "compactionSuggested",
        )
        missing = [key for key in required if key not in storage]
        sane = (
            not missing
            and storage["fileBytes"] > 0
            and storage["occupiedBytes"] + storage["reusableBytes"] == storage["allocatedBytes"]
            and 0.0 <= storage["reusableFraction"] <= 1.0
            and isinstance(storage["compactionSuggested"], bool)
            and "compaction" in body
            and body["compaction"].get("isRunning") is False
        )
        detail = f"missing={missing} storage={storage}"
        if sane and storage["reusableBytes"] < dbm.MIN_RECLAIMABLE_BYTES:
            status, response = client.post(f"{MAINT_PATH}/compact")
            sane = status == 200
            detail += f"; compact on a clean database returned {status}: {response}"
            sane = sane and not _storage(client)["compaction"]["isRunning"]
        elif sane:
            detail += "; earlier suites left reclaimable space, skipped the nothing-to-reclaim POST"
        ctx.record("DBM-01", sane, detail)
    except Exception as exc:
        ctx.fail("DBM-01", str(exc))


@SUITE.case("DBM-02")
def dbm_02(ctx: Any, base_url: str, state: dict[str, Any]) -> None:
    """Seed a freelist on the host (container stopped); the app starts and reports it."""
    client = _ready(ctx, state, "DBM-02")
    if client is None:
        return
    data_dir: Path = state["data_dir"]
    db_path = data_dir / dbm.DB_NAME
    try:
        _stop_stack()
        state["stack_stopped"] = True
        try:
            seeded = dbm.seed_reclaimable_database(db_path, total_mb=SEED_MB, delete_fraction=DELETE_FRACTION)
        except Exception as seed_exc:
            # Never leave the stack down: later cases and later suites need it.
            _start_stack(base_url)
            state["stack_stopped"] = False
            raise RuntimeError(f"Seeding the database from the host failed: {seed_exc}") from seed_exc
        state["seeded"] = seeded
        started = _start_stack(base_url)
        state["stack_stopped"] = False
        if not started:
            raise RuntimeError("M3Undle did not become healthy after the database was seeded")
        _ensure_published(client, state["profile_id"])
        storage = _storage(client)["storage"]
        expected_reusable = seeded["reusableBytes"]
        ok = (
            storage["reusableBytes"] >= expected_reusable * 0.9
            and storage["reusableFraction"] >= 0.3
            and storage["fileBytes"] >= seeded["allocatedBytes"]
        )
        ctx.record(
            "DBM-02",
            ok,
            f"seeded reusable={seeded['reusableBytes']} allocated={seeded['allocatedBytes']}; "
            f"API reusable={storage['reusableBytes']} file={storage['fileBytes']} fraction={storage['reusableFraction']:.2f}",
        )
        state["seed_ok"] = ok
    except Exception as exc:
        ctx.fail("DBM-02", str(exc))


@SUITE.case("DBM-03")
def dbm_03(ctx: Any, state: dict[str, Any]) -> None:
    """Compact while a stream is attached; capture what is observable mid-run."""
    client = _ready(ctx, state, "DBM-03")
    if client is None or not _prior_ok(ctx, state, "DBM-03", "seed_ok"):
        return
    data_dir: Path = state["data_dir"]
    db_path = data_dir / dbm.DB_NAME
    stream: HoldOpenStream | None = None
    try:
        before_status, before_m3u = client.download_bytes("/m3u/m3undle.m3u", timeout=60.0)
        if before_status != 200:
            raise RuntimeError(f"Published M3U returned {before_status} before compaction")
        state["m3u_before"] = before_m3u
        state["identity_before"] = _identity(client)
        state["host_before_bytes"] = dbm.file_bytes(data_dir)
        state["filler_rows_before"] = dbm.filler_row_count(db_path)

        urls = client.get_stream_urls()
        if urls:
            stream = HoldOpenStream(urls[0], hold_seconds=COMPACTION_TIMEOUT_SECONDS)
            stream.start()
            state["stream"] = stream
            state["stream_status"] = stream.wait_header(timeout_seconds=30.0)
            time.sleep(1.0)  # let it reach steady state
        bytes_at_start = stream.bytes_read if stream else 0

        status, started = client.post(f"{MAINT_PATH}/compact")
        if status != 202:
            raise RuntimeError(f"POST compact returned {status}: {started}")

        probes: dict[str, Any] = {}
        observed_running = False
        deadline = time.monotonic() + COMPACTION_TIMEOUT_SECONDS
        final: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            body = _storage(client)
            if body["compaction"].get("isRunning"):
                if not observed_running:
                    observed_running = True
                    probes["phase"] = body["compaction"].get("phase")
                    probes["bytes_at_running"] = stream.bytes_read if stream else 0
                    probes["second_post"] = client.post(f"{MAINT_PATH}/compact")
                    probes["provider_delete"] = client.delete_provider(str(uuid.uuid4()))
                    probes["backup_create"] = client.post("/api/v1/backups", timeout=30.0)
                    probes["still_running"] = _storage(client)["compaction"].get("isRunning")
            else:
                final = body
                break
            time.sleep(0.05)
        if final is None:
            raise RuntimeError("Compaction did not finish before the timeout")

        state["observed_running"] = observed_running
        state["probes"] = probes
        state["final"] = final
        state["bytes_at_start"] = bytes_at_start
        state["bytes_at_end"] = stream.bytes_read if stream else 0
        outcome = dbm.parse_outcome(final)
        last = final["compaction"]["lastResult"] or {}
        ctx.record(
            "DBM-03",
            outcome == "Succeeded",
            f"outcome={outcome} duration={last.get('durationSeconds')} before={last.get('beforeFileBytes')} "
            f"after={last.get('afterFileBytes')} message={last.get('message')}",
        )
        state["compacted"] = outcome == "Succeeded"
    except Exception as exc:
        ctx.fail("DBM-03", str(exc))


@SUITE.case("DBM-04")
def dbm_04(ctx: Any, state: dict[str, Any]) -> None:
    """The host-visible file shrank; no WAL, no leftover safety checkpoint; data intact."""
    if _ready(ctx, state, "DBM-04") is None or not _prior_ok(ctx, state, "DBM-04", "compacted"):
        return
    data_dir: Path = state["data_dir"]
    db_path = data_dir / dbm.DB_NAME
    try:
        before = int(state["host_before_bytes"])
        after = dbm.file_bytes(data_dir)
        # Half the filler was deleted, so the rebuilt file should be near half the size.
        shrank = after <= before * 0.65
        wal = dbm.wal_bytes(data_dir)
        leftovers = dbm.find_precompact_files(data_dir)
        stats = dbm.host_storage_stats(db_path)
        rows_after = dbm.filler_row_count(db_path)
        last = state["final"]["compaction"]["lastResult"] or {}
        api_agrees = abs(int(last.get("afterFileBytes", -1)) - after) <= max(after * 0.02, 1 << 20)
        ok = (
            shrank
            and wal == 0
            and not leftovers
            and stats["freelistCount"] == 0
            and rows_after == state["filler_rows_before"]
            and dbm.integrity_ok(db_path)
            and api_agrees
            and int(last.get("reclaimedBytes", 0)) > 0
        )
        ctx.record(
            "DBM-04",
            ok,
            f"host file {before} -> {after} (shrank={shrank}) wal={wal} leftovers={[p.name for p in leftovers]} "
            f"freelist={stats['freelistCount']} rows {state['filler_rows_before']} -> {rows_after} "
            f"api_after={last.get('afterFileBytes')} reclaimed={last.get('reclaimedBytes')}",
        )
    except Exception as exc:
        ctx.fail("DBM-04", str(exc))


@SUITE.case("DBM-05")
def dbm_05(ctx: Any, state: dict[str, Any]) -> None:
    """While it runs: a second compaction, provider delete, and backup are all refused with 409."""
    if _ready(ctx, state, "DBM-05") is None or not _prior_ok(ctx, state, "DBM-05", "compacted"):
        return
    if not state.get("observed_running"):
        ctx.skip("DBM-05", f"Compaction finished before it could be observed running; raise LAB_DB_MAINT_SEED_MB (now {SEED_MB})")
        return
    probes = state["probes"]
    second_status, second_body = probes["second_post"]
    delete_status, delete_body = probes["provider_delete"]
    backup_status, backup_body = probes["backup_create"]
    ok = (
        second_status == 409
        and delete_status == 409
        and "compaction" in str(delete_body).lower()
        and backup_status == 409
        and "database-compaction" in str(backup_body)
        and probes.get("still_running") is True
    )
    ctx.record(
        "DBM-05",
        ok,
        f"phase={probes.get('phase')} second_post={second_status} provider_delete={delete_status} "
        f"backup={backup_status}:{backup_body}",
    )


@SUITE.case("DBM-06")
def dbm_06(ctx: Any, state: dict[str, Any]) -> None:
    """A stream attached before the run keeps delivering bytes while the database is rebuilt."""
    if _ready(ctx, state, "DBM-06") is None or not _prior_ok(ctx, state, "DBM-06", "compacted"):
        return
    stream = state.get("stream")
    if not isinstance(stream, HoldOpenStream):
        ctx.skip("DBM-06", "No stream URL was available in the published M3U")
        return
    if not state.get("observed_running"):
        ctx.skip("DBM-06", f"Compaction finished before it could be observed running; raise LAB_DB_MAINT_SEED_MB (now {SEED_MB})")
        return
    if state.get("stream_status") != 200:
        ctx.skip("DBM-06", f"Stream did not open before compaction (status={state.get('stream_status')})")
        return
    during = stream.bytes_read - int(state["probes"]["bytes_at_running"])
    ended_badly = stream.finished and stream.finish_reason not in {"timeout", "stopped"}
    ok = not ended_badly and stream.error is None and state["bytes_at_end"] > state["probes"]["bytes_at_running"]
    ctx.record(
        "DBM-06",
        ok,
        f"bytes at start={state['bytes_at_start']} at run start={state['probes']['bytes_at_running']} "
        f"at end={state['bytes_at_end']} now={stream.bytes_read} (+{during}) "
        f"finished={stream.finished} reason={stream.finish_reason} error={stream.error}",
    )


@SUITE.case("DBM-07")
def dbm_07(ctx: Any, state: dict[str, Any]) -> None:
    """Published output and configured state are unchanged by compaction."""
    client = _ready(ctx, state, "DBM-07")
    if client is None or not _prior_ok(ctx, state, "DBM-07", "compacted"):
        return
    try:
        stream = state.get("stream")
        if isinstance(stream, HoldOpenStream):
            stream.stop()
        status, m3u_after = client.download_bytes("/m3u/m3undle.m3u", timeout=60.0)
        identity_after = _identity(client)
        same_m3u = status == 200 and m3u_after == state["m3u_before"]
        same_identity = identity_after == state["identity_before"] and bool(identity_after["providers"])
        ctx.record(
            "DBM-07",
            same_m3u and same_identity,
            f"m3u status={status} identical={same_m3u} ({len(state['m3u_before'])} -> {len(m3u_after)} bytes) "
            f"identity unchanged={same_identity}",
        )
    except Exception as exc:
        ctx.fail("DBM-07", str(exc))


@SUITE.case("DBM-08")
def dbm_08(ctx: Any, base_url: str, state: dict[str, Any]) -> None:
    """After a restart the app is healthy, the result persisted, and a second compaction is a no-op."""
    client = _ready(ctx, state, "DBM-08")
    if client is None or not _prior_ok(ctx, state, "DBM-08", "compacted"):
        return
    try:
        if not _restart_stack(base_url):
            raise RuntimeError("M3Undle did not become healthy after the restart")
        body = _storage(client)
        outcome = dbm.parse_outcome(body)
        identity_ok = _identity(client) == state["identity_before"]
        status, response = client.post(f"{MAINT_PATH}/compact")
        ctx.record(
            "DBM-08",
            outcome == "Succeeded" and identity_ok and status == 200 and not body["compaction"]["isRunning"],
            f"persisted outcome={outcome} identity unchanged={identity_ok} "
            f"re-compact status={status} reusable={body['storage']['reusableBytes']} response={response}",
        )
    except Exception as exc:
        ctx.fail("DBM-08", str(exc))


@SUITE.case("DBM-09")
def dbm_09(ctx: Any, base_url: str, state: dict[str, Any]) -> None:
    """A run that died mid-way (stale Running marker) is reported as Interrupted, never Succeeded."""
    client = _ready(ctx, state, "DBM-09")
    if client is None:
        return
    data_dir: Path = state["data_dir"]
    try:
        _stop_stack()
        dbm.write_stale_running_marker(data_dir)
        if not _start_stack(base_url):
            raise RuntimeError("M3Undle did not become healthy with a stale compaction marker")
        body = _storage(client)
        outcome = dbm.parse_outcome(body)
        ctx.record(
            "DBM-09",
            outcome == "Interrupted" and not body["compaction"]["isRunning"],
            f"outcome={outcome} message={(body['compaction'].get('lastResult') or {}).get('message')}",
        )
    except Exception as exc:
        ctx.fail("DBM-09", str(exc))


@SUITE.teardown
def teardown(base_url: str, state: dict[str, Any]) -> None:
    stream = state.get("stream")
    if isinstance(stream, HoldOpenStream):
        try:
            stream.stop()
        except Exception:
            pass
    simulator = state.get("simulator")
    if isinstance(simulator, SimulatorInstance):
        try:
            simulator.stop()
        except Exception:
            pass
    # Leave a normal-sized database and no stale marker for the suites that follow.
    if state.get("stack_stopped"):
        try:
            _start_stack(base_url)
        except Exception:
            pass
    if state.get("seeded") or (state.get("data_dir") and (Path(state["data_dir"]) / dbm.MARKER_NAME).exists()):
        try:
            data_dir = Path(state["data_dir"])
            _stop_stack()
            dbm.remove_filler_table(data_dir / dbm.DB_NAME)
            dbm.remove_marker(data_dir)
            _start_stack(base_url)
        except Exception:
            pass
