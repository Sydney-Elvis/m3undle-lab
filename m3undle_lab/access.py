"""Signing in to M3Undle, and opening it up for suites that are not about passwords.

M3Undle asks for a sign-in in the web UI and API, and for a login on playback.
Both start switched on. Compose creates the lab's administrator on an empty
database, and `open_access()` then turns both off, so a suite can call the API
and play without credentials. Suites about passwords turn them on themselves.

Builds that predate this start open. They have no /api/v1/settings/ui-access,
which is how `starts_locked()` tells them apart.
"""

from __future__ import annotations

import html
import http.cookiejar
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from agent import common as lab_common

from m3undle_lab.api import M3UndleClient

ADMIN_USER_ENV = "M3UNDLE_ADMIN_USER"
ADMIN_PASSWORD_ENV = "M3UNDLE_ADMIN_PASSWORD"
# The same lab-only defaults as docker-config/docker-compose.yaml.
DEFAULT_ADMIN_USER = "labadmin"
DEFAULT_ADMIN_PASSWORD = "Lab-AuthGate-1!"

UI_ACCESS = "/api/v1/settings/ui-access"
ENDPOINT_SECURITY = "/api/v1/settings/endpoint-security"
_HIDDEN_INPUT = re.compile(r'<input type="hidden" name="([^"]+)" value="([^"]*)"')


def admin_login() -> tuple[str, str]:
    return (
        lab_common.resolve_setting(ADMIN_USER_ENV) or DEFAULT_ADMIN_USER,
        lab_common.resolve_setting(ADMIN_PASSWORD_ENV) or DEFAULT_ADMIN_PASSWORD,
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class Browser:
    """Keeps cookies and never follows a redirect, so a suite sees what M3Undle answered."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), _NoRedirect,
        )

    def open(
        self, path: str, *, method: str = "GET", data: bytes | None = None, headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, bytes, Any]:
        request = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers or {}, method=method)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return response.status, response.read(), response.headers
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read(), error.headers

    def api(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        data = None if body is None else json.dumps(body).encode()
        headers = {"Accept": "application/json"} | ({"Content-Type": "application/json"} if data else {})
        status, raw, _ = self.open(path, method=method, data=data, headers=headers)
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, raw.decode("utf-8", errors="replace")

    def submit(self, page: str, **values: str) -> tuple[int, str]:
        """Fill in one of the account pages. Returns the status and where it redirects."""
        status, body, headers = self.open(page)
        if status != 200:
            return status, headers.get("Location", "")
        fields = {name: html.unescape(value) for name, value in _HIDDEN_INPUT.findall(body.decode("utf-8"))}
        fields |= {f"Input.{name}": value for name, value in values.items()}
        status, _, headers = self.open(
            page, method="POST", data=urllib.parse.urlencode(fields).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        return status, headers.get("Location", "")

    def signed_in(self) -> bool:
        return self.api("GET", UI_ACCESS)[0] == 200

    def sign_in(self, username: str, password: str) -> bool:
        self.submit("/Account/Login", Email=username, Password=password)
        return self.signed_in()


def starts_locked(base_url: str) -> bool:
    """False on builds from before passwords were required by default."""
    status, _ = Browser(base_url).api("GET", UI_ACCESS)
    if status not in (200, 401, 404):
        raise RuntimeError(f"Reading the sign-in setting returned an unexpected {status}")
    return status != 404


def administrator(base_url: str) -> Browser:
    """A browser that can use the API, signed in when M3Undle asks for it."""
    browser = Browser(base_url)
    if browser.api("GET", UI_ACCESS)[0] != 401:
        return browser
    username, password = admin_login()
    if browser.sign_in(username, password):
        return browser
    raise SystemExit(
        f"Could not sign in to M3Undle as '{username}'. This lab database has another administrator. Set "
        f"{ADMIN_USER_ENV} and {ADMIN_PASSWORD_ENV} in lab.env to that account, or start empty with --fresh."
    )


def open_access(base_url: str) -> None:
    """Let anyone who can reach the lab use the API and play. Does nothing on builds that start open."""
    if not starts_locked(base_url):
        return
    admin = administrator(base_url)
    for path, body in (
        (ENDPOINT_SECURITY, {"enabled": False, "confirmWithoutLogins": True}),
        (UI_ACCESS, {"signInRequired": False, "confirmWithoutSignIn": True}),
    ):
        status, response = admin.api("PUT", path, body)
        if status != 200:
            raise RuntimeError(f"Opening the lab through {path} returned {status}: {response}")


def require_login(client: M3UndleClient, username: str, password: str) -> bool:
    """Ask for a login on playback, and make this the only one."""
    status, logins = client.get("/api/v1/logins")
    if status == 200:
        # With several logins this older call can't tell which one it is about.
        for login in logins[1:]:
            client.delete(f"/api/v1/logins/{login['loginId']}")
    status, _ = client._request(
        "PUT", ENDPOINT_SECURITY, body={"enabled": True, "username": username, "password": password},
    )
    return status in (200, 204)


def allow_without_login(client: M3UndleClient) -> bool:
    status, _ = client._request("PUT", ENDPOINT_SECURITY, body={"enabled": False, "confirmWithoutLogins": True})
    return status in (200, 204)
