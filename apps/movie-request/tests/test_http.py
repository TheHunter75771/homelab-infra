"""The HTTP surface (movie_request/server.py), end to end against a stand-in Seerr: the exact route table, the
web-page and marker guards on every /api/ call, the identity header, POST body rules, 405 with Allow (OPTIONS
included, and no CORS header anywhere), the security headers on every response, and error bodies that never
echo the request."""

from __future__ import annotations

import http.client
import json
import threading
import unittest

from movie_request.seerr import Client
from movie_request.server import RequestServer
from movie_request.service import RequestService

from .helpers import ALICE, API_KEY, FakeSeerr, config

CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
SHORTCUT = {"X-Movie-Request": "1", "Tailscale-User-Login": ALICE}
CANARY = "canary-request-text-must-never-be-echoed"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeSeerr().__enter__()
        self.addCleanup(self.fake.__exit__)
        cfg = config(seerr_url=self.fake.url)
        self.server = RequestServer(("127.0.0.1", 0), RequestService(cfg, Client(cfg.seerr_url, API_KEY, timeout=5)))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method: str, path: str, headers: dict | None = None, body: bytes | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest(method, path, skip_accept_encoding=True)
            for k, v in (headers or {}).items():
                for value in (v if isinstance(v, list) else [v]):
                    conn.putheader(k, value)
            if body is not None:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict((k.lower(), v) for k, v in resp.getheaders()), raw
        finally:
            conn.close()

    def json_call(self, method, path, headers=None, body=None):
        status, headers_out, raw = self.call(method, path, headers, body)
        self.assertEqual(headers_out["content-type"], "application/json; charset=utf-8")
        return status, headers_out, json.loads(raw) if raw else None

    def assert_secure(self, headers: dict) -> None:
        self.assertEqual(headers["content-security-policy"], CSP)
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(headers["referrer-policy"], "no-referrer")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertFalse([k for k in headers if k.startswith("access-control-")], "never any CORS header")

    def post_json(self, obj, headers=None):
        hdrs = {"Content-Type": "application/json", **SHORTCUT, **(headers or {})}
        return self.json_call("POST", "/api/request", hdrs, json.dumps(obj).encode())


class Routes(Base):
    def test_the_shortcut_flow(self) -> None:
        status, headers, body = self.json_call("GET", "/api/whoami", SHORTCUT)
        self.assertEqual((status, body["name"]), (200, "Alice"))
        self.assert_secure(headers)
        status, headers, body = self.json_call("GET", "/api/search?q=the%20matrix", SHORTCUT)
        self.assertEqual((status, body["count"]), (200, 3))
        self.assertEqual(body["choices"]["2. The Matrix Reloaded (2003)"], 604)
        status, headers, body = self.post_json({"tmdbId": 604})
        self.assertEqual((status, body["ok"], body["status"]), (201, True, "approved"))
        self.assert_secure(headers)
        self.assertEqual([c[3] for c in self.fake.calls], ["2", "2", "2"], "every call made as Alice")

    def test_plus_and_percent_forms_of_the_query(self) -> None:
        for q in ("the+matrix", "the%20matrix"):
            self.json_call("GET", f"/api/search?q={q}", SHORTCUT)
            self.assertEqual(self.fake.calls[-1][2]["query"], "the matrix")

    def test_healthz(self) -> None:
        status, headers, body = self.json_call("GET", "/healthz")
        self.assertEqual((status, body), (200, {"ok": True, "message": "ok"}))
        self.assert_secure(headers)
        self.fake.status_override = 500
        status, _, body = self.json_call("GET", "/healthz")
        self.assertEqual((status, body["ok"]), (503, False))

    def test_head(self) -> None:
        status, headers, raw = self.call("HEAD", "/healthz")
        self.assertEqual((status, raw), (200, b""))
        self.assert_secure(headers)

    def test_everything_else_is_404(self) -> None:
        for path in ("/", "/api", "/api/", "/api/search/", "//api/whoami", "/api/../healthz", "/api/%73earch?q=a",
                     "/healthz/", "/api/v1/search?query=a", "/config.json"):
            with self.subTest(path=path):
                status, headers, body = self.json_call("GET", path, SHORTCUT)
                self.assertEqual((status, body), (404, {"ok": False, "message": "404 Not Found"}))
                self.assert_secure(headers)
        self.assertEqual(self.fake.calls, [])


class Methods(Base):
    def test_405_with_allow(self) -> None:
        cases = [("POST", "/api/search", "GET, HEAD"), ("DELETE", "/api/whoami", "GET, HEAD"),
                 ("OPTIONS", "/api/request", "POST"), ("GET", "/api/request", "POST"), ("PUT", "/api/request", "POST"),
                 ("POST", "/healthz", "GET, HEAD"), ("OPTIONS", "/healthz", "GET, HEAD")]
        for method, path, allow in cases:
            with self.subTest(method=method, path=path):
                status, headers, body = self.json_call(method, path, {**SHORTCUT, "Origin": "https://evil.example",
                                                                      "Access-Control-Request-Method": "POST"})
                self.assertEqual((status, headers["allow"]), (405, allow))
                self.assert_secure(headers)
        self.assertEqual(self.fake.calls, [])


class Guards(Base):
    def test_web_pages_are_refused(self) -> None:
        for extra in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
                      {"Sec-Fetch-Site": "same-site"}):
            for method, path, body in (("GET", "/api/search?q=a", None), ("GET", "/api/whoami", None),
                                       ("POST", "/api/request", b'{"tmdbId":604}')):
                with self.subTest(extra=extra, path=path):
                    hdrs = {**SHORTCUT, **extra, "Content-Type": "application/json"}
                    status, headers, out = self.json_call(method, path, hdrs, body)
                    self.assertEqual((status, out["message"]),
                                     (403, "This is for the movie request Shortcut, not a web page."))
        self.assertEqual(self.fake.calls, [])
        status, _, _ = self.json_call("GET", "/api/whoami", {**SHORTCUT, "Sec-Fetch-Site": "none"})
        self.assertEqual(status, 200)

    def test_the_marker_header(self) -> None:
        for marker in (None, "0", "true", ["1", "1"]):
            hdrs = {"Tailscale-User-Login": ALICE}
            if marker is not None:
                hdrs["X-Movie-Request"] = marker
            with self.subTest(marker=marker):
                status, _, body = self.json_call("GET", "/api/whoami", hdrs)
                self.assertEqual(status, 403)
                self.assertIn("X-Movie-Request", body["message"])

    def test_identity(self) -> None:
        for login in (None, "", "   ", [ALICE, ALICE], [ALICE, "bob@example.com"]):
            hdrs = {"X-Movie-Request": "1"}
            if login is not None:
                hdrs["Tailscale-User-Login"] = login
            with self.subTest(login=login):
                status, _, body = self.json_call("GET", "/api/whoami", hdrs)
                self.assertEqual(status, 403)
                self.assertIn("signed in to Tailscale as a person", body["message"])
        status, _, body = self.json_call("GET", "/api/whoami", {"X-Movie-Request": "1",
                                                                "tailscale-user-login": "ALICE@example.com"})
        self.assertEqual((status, body["name"]), (200, "Alice"))


class Bodies(Base):
    def test_post_body_rules(self) -> None:
        cases = [
            ({"Content-Type": "text/plain"}, b'{"tmdbId":604}', 415),
            ({"Content-Type": "application/x-www-form-urlencoded"}, b"tmdbId=604", 415),
            ({"Content-Type": "application/json"}, b'{"tmdbId":604,"userId":1}', 400),
            ({"Content-Type": "application/json"}, b'{"tmdbid":604}', 400),
            ({"Content-Type": "application/json"}, b"[604]", 400),
            ({"Content-Type": "application/json"}, b"not json", 400),
            ({"Content-Type": "application/json"}, b"\xff\xfe", 400),
            ({"Content-Type": "application/json"}, b'{"tmdbId":"' + b"9" * 1100 + b'"}', 413),
        ]
        for hdrs, body, status in cases:
            with self.subTest(body=body[:30]):
                got, headers, out = self.json_call("POST", "/api/request", {**SHORTCUT, **hdrs}, body)
                self.assertEqual(got, status)
                self.assertFalse(out["ok"])
                self.assert_secure(headers)
        self.assertEqual(self.fake.calls, [])

    def test_length_is_required(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("POST", "/api/request")
            for k, v in {**SHORTCUT, "Content-Type": "application/json", "Transfer-Encoding": "chunked"}.items():
                conn.putheader(k, v)
            conn.endheaders()
            conn.send(b"e\r\n{\"tmdbId\":604}\r\n0\r\n\r\n")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 411)
        finally:
            conn.close()
        self.assertEqual(self.fake.calls, [])

    def test_a_charset_on_the_content_type_is_fine(self) -> None:
        status, _, body = self.post_json({"tmdbId": 603}, {"Content-Type": "application/json; charset=utf-8"})
        self.assertEqual((status, body["status"]), (200, "available"))

    def test_errors_never_echo_the_request(self) -> None:
        for method, path, hdrs, body in (
                ("GET", f"/{CANARY}", SHORTCUT, None),
                ("GET", f"/api/search?q={CANARY}&q=2", SHORTCUT, None),
                ("POST", "/api/request", {**SHORTCUT, "Content-Type": "application/json"}, json.dumps({CANARY: 1}).encode()),
                ("POST", "/api/request", {**SHORTCUT, "Content-Type": "application/json"},
                 json.dumps({"tmdbId": CANARY}).encode())):
            with self.subTest(path=path):
                _, _, raw = self.call(method, path, hdrs, body)
                self.assertNotIn(CANARY.encode(), raw)

    def test_http_09_and_garbage(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.connect()
            conn.sock.sendall(b"GET /healthz\r\n")
            data = conn.sock.recv(4096)
        finally:
            conn.close()
        self.assertTrue(data.startswith(b"HTTP/1.0 400"), data[:40])


if __name__ == "__main__":
    unittest.main()
