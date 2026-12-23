"""Shared by the tests: placeholder settings and a stand-in Seerr that speaks the few /api/v1 calls the app makes.

Placeholders only: example.com logins, a test-only API key, made-up titles and ids. The stand-in checks the key
and X-API-User the way Seerr's own middleware does (server/middleware/auth.ts): a wrong key means no user, a
missing X-API-User means user 1, an X-API-User that names no user means no user; and every route the app uses
is behind isAuthenticated(), which answers 403 {"status":403,"error":...} when there's no user.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from movie_request.config import validate

API_KEY = "fake-fake-fake-fake-fake"
ALICE = "alice@example.com"
BOB = "bob@example.com"

MOVIES = {
    603: {"id": 603, "mediaType": "movie", "title": "The Matrix", "releaseDate": "1999-03-30",
          "mediaInfo": {"status": 5}},
    604: {"id": 604, "mediaType": "movie", "title": "The Matrix Reloaded", "releaseDate": "2003-05-15"},
    605: {"id": 605, "mediaType": "movie", "title": "The Matrix Revolutions", "releaseDate": "2003-11-05",
          "mediaInfo": {"status": 3}},
    606: {"id": 606, "mediaType": "movie", "title": "Blocked Movie", "releaseDate": "2010-01-01",
          "mediaInfo": {"status": 6}},
    607: {"id": 607, "mediaType": "movie", "title": "Gone Movie", "releaseDate": "", "mediaInfo": {"status": 7}},
}


def raw_config(**overrides) -> dict:
    raw = {
        "seerr_url": "http://127.0.0.1:5055",
        "seerr_api_key": API_KEY,
        "listen_host": "127.0.0.1",
        "listen_port": 0,
        "users": [
            {"login": ALICE, "seerr_user_id": 2, "name": "Alice"},
            {"login": BOB, "seerr_user_id": 3, "name": "Bob"},
        ],
    }
    raw.update(overrides)
    return raw


def config(**overrides):
    return validate(raw_config(**overrides))


class FakeSeerr:
    """A real HTTP server on 127.0.0.1:<free port>. `users` are the Seerr user ids that exist; `calls` records
    (method, path, query dict, X-API-User or None, JSON body or None) for every call that passed the key check."""

    def __init__(self) -> None:
        self.users = {1, 2, 3}
        self.calls: list[tuple] = []
        self.search_results: list = [MOVIES[603], MOVIES[604], {"id": 99, "mediaType": "tv", "name": "A Show"},
                                     {"id": 77, "mediaType": "person", "name": "Someone"}, MOVIES[605]]
        self.request_status = 201
        self.request_body: dict = {"id": 1, "status": 2}
        self.movie_padding = 0  # bytes of filler added to every /movie/<id> reply (a title with a huge cast)
        self.status_override: int | None = None  # answer every call with this status and {"message": ...}
        self.override_body: dict = {"message": "nope"}
        self.redirect_to: str | None = None
        self.raw_headers: list[dict] = []
        self.raw_paths: list[str] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args):  # quiet
                pass

            def _send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _user(self):
                if self.headers.get("X-Api-Key") != API_KEY:
                    return None
                uid = self.headers.get("X-API-User")
                uid = int(uid) if uid else 1
                return uid if uid in fake.users else None

            def _handle(self, method):
                fake.raw_headers.append(dict(self.headers.items()))
                fake.raw_paths.append(self.path)
                if fake.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", fake.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                path, _, query = self.path.partition("?")
                body = None
                if method == "POST":
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"null")
                user = self._user()
                if user is None:
                    return self._send(403, {"status": 403, "error": "You do not have permission to access this endpoint"})
                fake.calls.append((method, path, {k: v[0] for k, v in urllib.parse.parse_qs(query).items()},
                                   self.headers.get("X-API-User"), body))
                if fake.status_override is not None:
                    return self._send(fake.status_override, fake.override_body)
                if method == "GET" and path == "/api/v1/auth/me":
                    return self._send(200, {"id": user})
                if method == "GET" and path == "/api/v1/search":
                    return self._send(200, {"page": 1, "totalPages": 1, "results": fake.search_results})
                if method == "GET" and path.startswith("/api/v1/movie/"):
                    movie = MOVIES.get(int(path.rsplit("/", 1)[1]))
                    if movie is None:
                        # Jellyseerr 2.7.3 routes/movie.ts: TMDB's 404 throws inside getMovie, and the route answers 500.
                        return self._send(500, {"message": "Unable to retrieve movie."})
                    if fake.movie_padding:
                        movie = {**movie, "credits": {"crew": "x" * fake.movie_padding}}
                    return self._send(200, movie)
                if method == "POST" and path == "/api/v1/request":
                    return self._send(fake.request_status, fake.request_body)
                return self._send(404, {"message": "not found"})

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
