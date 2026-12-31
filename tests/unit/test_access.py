import json
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from m3undle_lab import access


class FakeM3Undle:
    """Answers the few addresses the lab signs in and opens up with."""

    def __init__(self, *, old_build: bool = False, password: str = access.DEFAULT_ADMIN_PASSWORD) -> None:
        self.saved: dict[str, dict[str, object]] = {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self, status: int, body: str = "", **headers: str) -> None:
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name.replace("_", "-"), value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

            def read(self) -> str:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()

            def do_GET(self) -> None:
                if self.path == "/Account/Login":
                    self.answer(200, '<input type="hidden" name="token" value="a&amp;b" />')
                elif old_build:
                    self.answer(404)
                else:
                    self.answer(200 if "session=yes" in self.headers.get("Cookie", "") else 401, "{}")

            def do_POST(self) -> None:
                form = dict(urllib.parse.parse_qsl(self.read()))
                correct = form == {"token": "a&b", "Input.Email": access.DEFAULT_ADMIN_USER, "Input.Password": password}
                self.answer(302 if correct else 200, **({"Set_Cookie": "session=yes; Path=/", "Location": "/"} if correct else {}))

            def do_PUT(self) -> None:
                fake.saved[self.path] = json.loads(self.read())
                self.answer(200, "{}")

            def log_message(self, *args: object) -> None:
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def __enter__(self) -> "FakeM3Undle":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()


@mock.patch.object(access.lab_common, "resolve_setting", return_value=None)
class AccessTests(unittest.TestCase):
    def test_open_access_signs_in_and_confirms_both_switches(self, _: mock.Mock) -> None:
        with FakeM3Undle() as m3undle:
            access.open_access(m3undle.url)
        self.assertEqual({
            access.ENDPOINT_SECURITY: {"enabled": False, "confirmWithoutLogins": True},
            access.UI_ACCESS: {"signInRequired": False, "confirmWithoutSignIn": True},
        }, m3undle.saved)

    def test_a_build_that_starts_open_is_left_alone(self, _: mock.Mock) -> None:
        with FakeM3Undle(old_build=True) as m3undle:
            access.open_access(m3undle.url)
        self.assertEqual({}, m3undle.saved)

    def test_another_administrator_is_explained(self, _: mock.Mock) -> None:
        with FakeM3Undle(password="something-else") as m3undle, self.assertRaisesRegex(SystemExit, "M3UNDLE_ADMIN_USER"):
            access.open_access(m3undle.url)
        self.assertEqual({}, m3undle.saved)


if __name__ == "__main__":
    unittest.main()
