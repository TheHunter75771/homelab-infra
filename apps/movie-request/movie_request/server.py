"""HTTP for the Shortcut (CONTRACTS §19.2). It listens on loopback only; tailscale serve publishes it on 8449
and stamps the caller's Tailscale login in `Tailscale-User-Login` (serve strips any copy the client sent).

Routes (an exact match of the request path as sent; everything else is 404):
  GET  /healthz       Seerr answers and takes the key: 200 "ok", else 503 and a short reason. No identity needed.
  GET  /api/whoami    who serve says you are, and whether you're set up
  GET  /api/search?q= up to 8 movies, as `choices` {"1. Title (Year)": tmdbId} and `results`
  POST /api/request   {"tmdbId": 603}: request that movie as you

Every /api/ call must:
- come from no web page: a request with an `Origin` header, or a `Sec-Fetch-Site` other than none/same-origin,
  is refused. Who you are comes from the network (your tailnet login), not from a cookie, so without this any
  page you visit could make your browser request movies as you;
- carry `X-Movie-Request: 1`. A browser can't add a custom header cross-origin without a CORS preflight, and
  this server never answers one (OPTIONS is 405, and no response has an Access-Control-* header);
- carry exactly one `Tailscale-User-Login`. Without one (a tagged device, or a direct loopback call) it's 403.
POST bodies: `Content-Type: application/json`, a Content-Length of at most 1 KiB, exactly {"tmdbId": <id>}.

Every response, errors included, is JSON with `ok` and `message` and carries the security headers below.
Error bodies never echo the request.
"""

from __future__ import annotations

import json
import logging
import socket
import socketserver
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("movie_request.http")

IDENTITY_HEADER = "Tailscale-User-Login"
MARKER_HEADER = "X-Movie-Request"
SECURITY_HEADERS = (
    ("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
)
GET_ROUTES = ("/healthz", "/api/whoami", "/api/search")
POST_ROUTES = ("/api/request",)
MAX_BODY = 1024

MSG_BROWSER = "This is for the movie request Shortcut, not a web page."
MSG_MARKER = "The Shortcut is missing its X-Movie-Request header. Check its setup against the runbook."


class Handler(BaseHTTPRequestHandler):
    server_version = "movie-request"
    sys_version = ""
    timeout = 10  # seconds per socket operation (StreamRequestHandler applies it)

    # --- plumbing ---------------------------------------------------------------------------------------
    def end_headers(self) -> None:
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        super().end_headers()

    def _json(self, status: int, body: dict, extra=()) -> None:
        data = (json.dumps(body, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _fail(self, status: int, message: str, extra=()) -> None:
        self._json(status, {"ok": False, "message": message}, extra)

    def send_error(self, code, message=None, explain=None) -> None:
        """Also used by http.server itself (400, 414, 431, 501): a fixed JSON body with the security headers."""
        self.close_connection = True
        self._fail(code, f"{code} {HTTPStatus(code).phrase}")

    def parse_request(self) -> bool:
        ok = super().parse_request()
        # The request target exactly as sent: http.server rewrites a leading "//" to "/" in self.path.
        words = self.requestline.split()
        self.target = words[1] if len(words) >= 2 else ""
        if ok and self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
            self.send_error(HTTPStatus.BAD_REQUEST)
            return False
        return ok

    def __getattr__(self, name: str):
        # http.server answers 501 for a method with no do_<METHOD>: every other method is 405 instead.
        if name.startswith("do_"):
            return self._not_allowed
        raise AttributeError(name)

    def _not_allowed(self) -> None:
        path = self.target.split("?", 1)[0]
        allow = "POST" if path in POST_ROUTES else "GET, HEAD"
        self.close_connection = True
        self._fail(HTTPStatus.METHOD_NOT_ALLOWED, "405 Method Not Allowed", (("Allow", allow),))

    def log_message(self, format, *args) -> None:
        # The request line holds the search text: debug only.
        log.debug("%s %s", self.client_address[0], format % args)

    # --- guards -----------------------------------------------------------------------------------------
    def _identity(self) -> str | None:
        values = self.headers.get_all(IDENTITY_HEADER) or []
        if len(values) != 1 or not values[0].strip():
            return None
        return values[0].strip()

    def _api_guard(self) -> bool:
        """The checks every /api/ call passes first. Answers and returns False when one fails."""
        site = self.headers.get("Sec-Fetch-Site")
        if self.headers.get("Origin") is not None or (site is not None and site not in ("none", "same-origin")):
            self._fail(HTTPStatus.FORBIDDEN, MSG_BROWSER)
            return False
        if (self.headers.get_all(MARKER_HEADER) or []) != ["1"]:
            self._fail(HTTPStatus.FORBIDDEN, MSG_MARKER)
            return False
        return True

    def _reply(self, reply) -> None:
        extra = (("Retry-After", str(reply.retry_after)),) if reply.retry_after else ()
        self._json(reply.status, reply.body, extra)

    # --- routes -----------------------------------------------------------------------------------------
    def do_GET(self) -> None:
        path, _, query = self.target.partition("?")
        if path not in GET_ROUTES:
            if path in POST_ROUTES:
                return self._not_allowed()
            return self.send_error(HTTPStatus.NOT_FOUND)
        if path == "/healthz":
            ok, why = self.server.service.health()
            return self._json(200 if ok else 503, {"ok": ok, "message": why})
        if not self._api_guard():
            return None
        service = self.server.service
        if path == "/api/whoami":
            return self._reply(service.whoami(self._identity()))
        try:
            params = urllib.parse.parse_qs(query, keep_blank_values=True, strict_parsing=False, max_num_fields=8)
        except ValueError:
            return self._fail(HTTPStatus.BAD_REQUEST, "That search couldn't be read.")
        values = params.get("q", [])
        if len(values) != 1:
            return self._fail(HTTPStatus.BAD_REQUEST, "Type part of a movie title to search for.")
        return self._reply(service.search(self._identity(), values[0]))

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        path = self.target.split("?", 1)[0]
        if path not in POST_ROUTES:
            if path in GET_ROUTES:
                return self._not_allowed()
            return self.send_error(HTTPStatus.NOT_FOUND)
        if not self._api_guard():
            return None
        # Read nothing until the size is known, and never more than it says.
        self.close_connection = True
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return self._fail(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Send the request as JSON.")
        if self.headers.get("Transfer-Encoding") is not None:
            return self._fail(HTTPStatus.LENGTH_REQUIRED, "Send a Content-Length, not a chunked body.")
        length = self.headers.get("Content-Length")
        if length is None or not length.isdigit():
            return self._fail(HTTPStatus.LENGTH_REQUIRED, "Send a Content-Length.")
        if int(length) > MAX_BODY:
            return self._fail(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "That request is too big.")
        try:
            body = json.loads(self.rfile.read(int(length)).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, OSError):
            return self._fail(HTTPStatus.BAD_REQUEST, "That request isn't valid JSON.")
        if not isinstance(body, dict) or set(body) != {"tmdbId"}:
            return self._fail(HTTPStatus.BAD_REQUEST, 'Send exactly {"tmdbId": <the movie\'s number>}.')
        return self._reply(self.server.service.request(self._identity(), body["tmdbId"]))


class RequestServer(ThreadingHTTPServer):
    """At most `max_handlers` connections at once; more are closed on accept."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], service, max_handlers: int = 16):
        self.address_family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        self.service = service
        self._slots = threading.BoundedSemaphore(max_handlers)
        super().__init__(address, Handler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind does a reverse DNS lookup (getfqdn) of the listen address: not needed.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            log.debug("busy: dropping a connection")
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()
