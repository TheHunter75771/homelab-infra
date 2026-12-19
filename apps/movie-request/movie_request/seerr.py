"""A small Jellyseerr / Seerr API client (the two share /api/v1). Loopback only, no proxies, no redirects.

Every call carries the API key. A call made for a person also carries `X-API-User: <their Seerr user id>`,
so Seerr checks that user's own permissions, auto-approve setting and quotas. That header is Seerr's own
(server/middleware/auth.ts in both Jellyseerr and Seerr): with a valid key and no X-API-User, Seerr acts as
user 1, the admin. The service never makes a person's call without it; only the health check goes without.

- No proxy, whatever the environment says (ProxyHandler({})): the key must only ever go to loopback.
- Redirects are not followed: urllib would resend the key to wherever a 3xx pointed.
- Bodies are read up to 1 MiB; a network failure or timeout is SeerrUnavailable, naming only its type.
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

# /movie/<id> carries the whole cast and crew, every region's release dates and watch providers: a few hundred KB
# for a big title. Over this, the reply isn't parsed (and the warning says so, instead of a bare "answered 200").
MAX_BODY = 4 << 20
TIMEOUT = 10.0

log = logging.getLogger("movie_request.seerr")


class SeerrUnavailable(Exception):
    """Seerr didn't answer (refused, timed out, broke the connection). The message is the error's type only."""


@dataclass(frozen=True)
class Response:
    status: int
    data: object  # the decoded JSON body, or None when there was none or it wasn't JSON


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102 - urllib's signature
        return None  # urllib then raises HTTPError for the 3xx itself


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class Client:
    def __init__(self, base_url: str, api_key: str, timeout: float = TIMEOUT, opener=None) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.timeout = timeout
        self._opener = opener or _opener()

    def __repr__(self) -> str:  # never the key
        return f"Client({self.base_url!r})"

    def get(self, path: str, params: dict | None = None, user_id: int | None = None) -> Response:
        return self._call("GET", path, params, None, user_id)

    def post(self, path: str, body: dict, user_id: int | None = None) -> Response:
        return self._call("POST", path, None, body, user_id)

    def _call(self, method: str, path: str, params: dict | None, body: dict | None, user_id: int | None) -> Response:
        if not path.startswith("/api/v1/"):
            raise ValueError("Seerr paths start with /api/v1/")
        url = self.base_url + path
        if params:
            # quote, not quote_plus, and nothing left "safe": a title's ! ' ( ) * & + / all go percent-encoded.
            url += "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote, safe="")
        headers = {"Accept": "application/json", "X-Api-Key": self._api_key}
        if user_id is not None:
            headers["X-API-User"] = str(int(user_id))
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return Response(resp.status, _decode(_capped(resp.read(MAX_BODY + 1), path)))
        except urllib.error.HTTPError as e:
            try:
                raw = e.read(MAX_BODY + 1)
            except (OSError, http.client.HTTPException):
                raw = b""
            finally:
                e.close()
            return Response(e.code, _decode(_capped(raw, path)))
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", None)
            raise SeerrUnavailable(type(reason if isinstance(reason, BaseException) else e).__name__) from None


def _capped(raw: bytes, path: str) -> bytes:
    if len(raw) <= MAX_BODY:
        return raw
    # The path only (never the query or headers): it holds no key.
    log.warning("seerr's reply to %s was over %d bytes; not read", path, MAX_BODY)
    return b""


def _decode(raw: bytes):
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
