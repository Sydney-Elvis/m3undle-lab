"""Lab suite for a new installation: everything is locked until its owner sets it up.

Replaces the lab's database several times, always with an empty one. `lab run`
saves the database before the suites and restores it afterwards. Builds that
start without passwords skip every case.
"""

from __future__ import annotations

import re
import subprocess
from typing import Any

from agent.suites import suite

from m3undle_lab import access, stack
from m3undle_lab.commands import CONTAINER_NAME

SUITE = suite("first-run", group="core", order=105)

AUTH_ENABLED_ENV = "M3UNDLE_AUTH_ENABLED"
_ENVIRONMENT = (access.ADMIN_USER_ENV, access.ADMIN_PASSWORD_ENV, AUTH_ENABLED_ENV)
_SETUP_CODE = re.compile(r"with this setup code: ([A-Z0-9]{8})")
OWNER, OWNER_PASSWORD = "firstowner", "First-Owner-1!"

PRIVATE = (
    "/api/v1/providers", "/api/v1/profiles", "/api/v1/logins", "/api/v1/settings/endpoint-security",
    "/api/v1/backups", "/api/v1/snapshots/status", "/api/admin/diagnostics/streams", "/status/streams", "/debug/streams/strikes",
)
PLAYBACK = ("/m3u/m3undle.m3u", "/xmltv/m3undle.xml", "/player_api.php", "/hdhr/discover.json", "/hdhr/lineup.json", "/lineup.json")
HEALTH = ("/livez", "/health/ready", "/status")


def _setup_code() -> str | None:
    result = subprocess.run(["docker", "logs", CONTAINER_NAME], capture_output=True, text=True, timeout=30.0, check=False)
    codes = _SETUP_CODE.findall(result.stdout + result.stderr)
    return codes[-1] if codes else None


def _ready(ctx: Any, state: dict[str, Any], test_id: str, *required: str) -> bool:
    missing = [name for name in required if not state.get(name)]
    if state.get("ready") and not missing:
        return True
    ctx.skip(test_id, str(state["reason"] if not state.get("ready") else f"Skipped: {', '.join(missing)} did not complete"))
    return False


@SUITE.setup
def setup(base_url: str) -> dict[str, Any]:
    state: dict[str, Any] = {"ready": False, "reason": "", "base": base_url}
    if not access.starts_locked(base_url):
        state["reason"] = "This M3Undle build starts without passwords"
        return {"state": state}
    state["environment"] = stack.current_environment(*_ENVIRONMENT)
    # Empty, not removed: removing them would bring back the lab's own administrator.
    stack.restart(base_url, {access.ADMIN_USER_ENV: "", access.ADMIN_PASSWORD_ENV: "", AUTH_ENABLED_ENV: ""}, empty_database=True)
    state["ready"] = True
    return {"state": state}


@SUITE.case("FIRST-01")
def everything_is_locked(ctx: Any, state: dict[str, Any]) -> None:
    """Nobody gets in or plays anything, and health checks keep working."""
    if not _ready(ctx, state, "FIRST-01"):
        return
    visitor = access.Browser(state["base"])
    found = {path: visitor.open(path)[0] for path in ("/", "/settings", *PRIVATE, *PLAYBACK, *HEALTH)}
    wrong = {
        path: status for path, status in found.items()
        if status not in ((200, 503) if path in HEALTH else (302, 401) if path not in PLAYBACK else (401,))
    }
    ctx.record("FIRST-01", not wrong, f"wrong={wrong or 'none'} all={found}")


@SUITE.case("FIRST-02")
def setup_needs_the_code_from_the_log(ctx: Any, state: dict[str, Any]) -> None:
    if not _ready(ctx, state, "FIRST-02"):
        return
    owner = access.Browser(state["base"])
    _, leads_to = owner.submit("/Account/Login")
    code = _setup_code()
    if code is None:
        ctx.fail("FIRST-02", "The log has no setup code")
        return
    values = {"Username": OWNER, "Password": OWNER_PASSWORD, "Repeat": OWNER_PASSWORD}
    wrong_status, _ = owner.submit("/Account/Setup", Code="AAAAAAAA" if code != "AAAAAAAA" else "BBBBBBBB", **values)
    refused = not owner.signed_in()
    status, _ = owner.submit("/Account/Setup", Code=code, **values)
    signed_in = owner.signed_in()
    ctx.record("FIRST-02", "/Account/Setup" in leads_to and wrong_status == 200 and refused and status == 302 and signed_in,
               f"login_leads_to={leads_to!r} wrong_code={wrong_status} refused={refused} code={status} signed_in={signed_in}")
    if signed_in:
        state["owner"] = owner


@SUITE.case("FIRST-03")
def setup_works_once(ctx: Any, state: dict[str, Any]) -> None:
    if not _ready(ctx, state, "FIRST-03", "owner"):
        return
    other = access.Browser(state["base"])
    status, _, headers = other.open("/Account/Setup")
    location = headers.get("Location", "")
    wrong_password = access.Browser(state["base"]).sign_in(OWNER, "not-the-password")
    owner = access.Browser(state["base"]).sign_in(OWNER, OWNER_PASSWORD)
    ctx.record("FIRST-03", status == 302 and "/Account/Login" in location and not wrong_password and owner,
               f"setup_again={status} {location!r} wrong_password_signs_in={wrong_password} owner_signs_in={owner}")


@SUITE.case("FIRST-04")
def opening_up_must_be_confirmed(ctx: Any, state: dict[str, Any]) -> None:
    """Neither lock comes off by accident, and both come off when that is what the owner wants."""
    if not _ready(ctx, state, "FIRST-04", "owner"):
        return
    owner, visitor = state["owner"], access.Browser(state["base"])
    results = []
    for path, off, confirmation, open_path in (
        (access.ENDPOINT_SECURITY, {"enabled": False}, "confirmWithoutLogins", "/player_api.php"),
        (access.UI_ACCESS, {"signInRequired": False}, "confirmWithoutSignIn", "/api/v1/providers"),
    ):
        unconfirmed = owner.api("PUT", path, off)[0]
        still_locked = visitor.api("GET", open_path)[0]
        confirmed = owner.api("PUT", path, off | {confirmation: True})[0]
        opened = visitor.api("GET", open_path)[0]
        results.append((unconfirmed, still_locked, confirmed, opened != 401))
    # Playback can't be locked again before there is a login to play with.
    no_login = owner.api("PUT", access.ENDPOINT_SECURITY, {"enabled": True})[0]
    ctx.record("FIRST-04", results == [(400, 401, 200, True)] * 2 and no_login == 400,
               f"(unconfirmed, visitor, confirmed, open)={results} logins_on_without_a_login={no_login}")


@SUITE.case("FIRST-05")
def the_choice_survives_a_restart(ctx: Any, state: dict[str, Any]) -> None:
    """And M3UNDLE_AUTH_ENABLED=true still wins over it."""
    if not _ready(ctx, state, "FIRST-05", "owner"):
        return
    base = state["base"]
    stack.restart(base)
    kept_open = access.Browser(base).signed_in()
    stack.restart(base, {AUTH_ENABLED_ENV: "true"})
    visitor = access.Browser(base).api("GET", access.UI_ACCESS)[0]
    owner = access.Browser(base)
    owner.sign_in(OWNER, OWNER_PASSWORD)
    status, settings = owner.api("GET", access.UI_ACCESS)
    turn_off = owner.api("PUT", access.UI_ACCESS, {"signInRequired": False, "confirmWithoutSignIn": True})[0]
    ctx.record("FIRST-05", kept_open and visitor == 401 and status == 200 and settings["forcedByEnvironment"] and turn_off == 400,
               f"kept_open={kept_open} forced: visitor={visitor} settings={settings} turn_off={turn_off}")


@SUITE.case("FIRST-06")
def administrator_from_the_environment(ctx: Any, state: dict[str, Any]) -> None:
    """The variables create the account, no code is needed, and M3UNDLE_AUTH_ENABLED=false opens nothing."""
    if not _ready(ctx, state, "FIRST-06"):
        return
    base = state["base"]
    stack.restart(base, {
        access.ADMIN_USER_ENV: OWNER, access.ADMIN_PASSWORD_ENV: OWNER_PASSWORD, AUTH_ENABLED_ENV: "false",
    }, empty_database=True)
    visitor = access.Browser(base).api("GET", access.UI_ACCESS)[0]
    code = _setup_code()
    signed_in = access.Browser(base).sign_in(OWNER, OWNER_PASSWORD)
    ctx.record("FIRST-06", visitor == 401 and code is None and signed_in,
               f"visitor={visitor} setup_code_logged={code is not None} signed_in={signed_in}")


@SUITE.teardown
def teardown(state: dict[str, Any]) -> None:
    if "environment" in state:
        stack.restart(state["base"], state["environment"], empty_database=True)
        access.open_access(state["base"])
