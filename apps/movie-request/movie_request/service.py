"""What the Shortcut can do: who am I, find a movie, request it. Movies only (CONTRACTS §19.2).

Every reply is a JSON object with `ok` (true/false) and `message` (one plain sentence the Shortcut shows as is),
plus the fields of that call. Seerr's own error text is never passed through: each failure maps to a fixed
message, and the log gets the Seerr status code.

Per-person limits, in memory (they reset on restart): 30 searches per 10 minutes, 10 requests per hour. Seerr's
own per-user request quotas still apply on top.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass

from .config import Config, Person
from .seerr import Client, SeerrUnavailable

log = logging.getLogger("movie_request.service")

SEARCH_LIMIT = (30, 600)  # (calls, seconds) per person
REQUEST_LIMIT = (10, 3600)
MAX_CHOICES = 8  # one digit, so the numbered labels sort in order even if a client sorts them as text
MAX_QUERY = 100
MAX_TITLE = 80
LANGUAGE = "en"

# Seerr's MediaStatus and MediaRequestStatus (server/constants/media.ts, same in Jellyseerr and Seerr).
UNKNOWN, PENDING, PROCESSING, PARTIALLY_AVAILABLE, AVAILABLE, BLOCKLISTED, DELETED = range(1, 8)
REQUEST_PENDING, REQUEST_APPROVED = 1, 2

STATUS_NAME = {PENDING: "requested", PROCESSING: "requested", PARTIALLY_AVAILABLE: "available",
               AVAILABLE: "available", BLOCKLISTED: "blocked"}
LABEL_SUFFIX = {"available": " · in Jellyfin", "requested": " · requested", "blocked": " · blocked"}

UNSAFE_TEXT = re.compile(r"[\x00-\x1f\x7f-\x9f\u00ad\u061c\u180e\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]")

MSG_NO_IDENTITY = ("This only works from a phone, tablet or computer signed in to Tailscale as a person "
                   "(not a shared or tagged device).")
MSG_NOT_SET_UP = "Your Tailscale login isn't set up for movie requests yet. Ask the server's owner to add it."
MSG_DOWN = "The request service isn't answering right now. Try again in a few minutes."
MSG_SEERR_SETUP = "The request service isn't set up right. Ask the server's owner to check it."
MSG_LOOKUP = ("Jellyseerr couldn't look that movie up. Search again and pick from the list, or try again in a few "
              "minutes.")
MSG_SEERR_CSRF = ("Jellyseerr's CSRF Protection setting blocks requests from the Shortcut. Ask the server's "
                  "owner to turn it off (Jellyseerr > Settings > Network).")


@dataclass(frozen=True)
class Reply:
    status: int
    body: dict
    retry_after: int | None = None


def _reply(code: int, ok: bool, message: str, **fields) -> Reply:
    return Reply(code, {"ok": ok, "message": message, **fields})


def clean_text(value, limit: int) -> str:
    """Display text from Seerr (a title): no control, zero-width or bidi characters, single spaces, capped."""
    text = " ".join(UNSAFE_TEXT.sub(" ", value if isinstance(value, str) else "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def year_of(release_date) -> str:
    return release_date[:4] if isinstance(release_date, str) and re.match(r"\d{4}", release_date) else ""


def titled(title: str, year: str) -> str:
    return f"{title} ({year})" if year else title


def media_status(item: dict) -> str:
    info = item.get("mediaInfo") if isinstance(item, dict) else None
    status = info.get("status") if isinstance(info, dict) else None
    return STATUS_NAME.get(status, "not requested")


class RateLimiter:
    """Sliding window per key: at most `limit` hits in `window` seconds."""

    def __init__(self, limit: int, window: float, clock=time.monotonic) -> None:
        self.limit, self.window, self.clock = limit, window, clock
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> int | None:
        """Record a hit and return None, or return the seconds to wait (nothing recorded)."""
        now = self.clock()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return max(1, int(self.window - (now - hits[0])) + 1)
            hits.append(now)
            return None


class RequestService:
    def __init__(self, cfg: Config, client: Client, clock=time.monotonic) -> None:
        self.cfg = cfg
        self.client = client
        self.searches = RateLimiter(*SEARCH_LIMIT, clock=clock)
        self.requests = RateLimiter(*REQUEST_LIMIT, clock=clock)

    # --- identity --------------------------------------------------------------------------------------
    def identify(self, login: str | None) -> tuple[Person | None, Reply | None]:
        if not login:
            return None, _reply(403, False, MSG_NO_IDENTITY)
        person = self.cfg.person(login)
        if person is None:
            log.info("refused: a Tailscale login that isn't in users")
            return None, _reply(403, False, MSG_NOT_SET_UP)
        return person, None

    def whoami(self, login: str | None) -> Reply:
        person, refusal = self.identify(login)
        if refusal:
            return refusal
        return _reply(200, True, f"Hi {person.name}. You're set up to request movies.", name=person.name)

    # --- health ----------------------------------------------------------------------------------------
    def health(self) -> tuple[bool, str]:
        """Seerr answers and takes the key (GET /api/v1/auth/me as the key's own user)."""
        try:
            resp = self.client.get("/api/v1/auth/me")
        except SeerrUnavailable as e:
            return False, f"seerr unreachable ({e})"
        if resp.status == 200:
            return True, "ok"
        if resp.status in (401, 403):
            return False, "seerr refused the api key"
        return False, f"seerr answered {resp.status}"

    # --- search ----------------------------------------------------------------------------------------
    def search(self, login: str | None, query) -> Reply:
        person, refusal = self.identify(login)
        if refusal:
            return refusal
        q = " ".join(UNSAFE_TEXT.sub(" ", query).split()) if isinstance(query, str) else ""
        if not q:
            return _reply(400, False, "Type part of a movie title to search for.")
        if len(q) > MAX_QUERY:
            return _reply(400, False, f"That's too long to search for (at most {MAX_QUERY} characters).")
        wait = self.searches.check(person.login.casefold())
        if wait:
            return Reply(429, {"ok": False, "message": "That's a lot of searches. Try again in a few minutes."}, wait)
        try:
            resp = self.client.get("/api/v1/search", {"query": q, "page": 1, "language": LANGUAGE},
                                   user_id=person.seerr_user_id)
        except SeerrUnavailable as e:
            log.warning("search: seerr unreachable (%s)", e)
            return _reply(502, False, MSG_DOWN)
        if resp.status != 200 or not isinstance(resp.data, dict):
            log.warning("search: seerr answered %s for %s", resp.status, person.name)
            return self._seerr_failure(resp.status)
        results = []
        for item in resp.data.get("results") or []:
            if not isinstance(item, dict) or item.get("mediaType") != "movie":
                continue
            tmdb_id = item.get("id")
            title = clean_text(item.get("title"), MAX_TITLE)
            if not isinstance(tmdb_id, int) or isinstance(tmdb_id, bool) or tmdb_id <= 0 or not title:
                continue
            year = year_of(item.get("releaseDate"))
            status = media_status(item)
            results.append({"tmdbId": tmdb_id, "title": title, "year": year, "status": status})
            if len(results) == MAX_CHOICES:
                break
        for i, r in enumerate(results, 1):
            r["label"] = f"{i}. {titled(r['title'], r['year'])}{LABEL_SUFFIX.get(r['status'], '')}"
        choices = {r["label"]: r["tmdbId"] for r in results}
        if not results:
            return _reply(200, True, f'No movies found for "{clean_text(q, 60)}".', count=0, choices={}, results=[])
        return _reply(200, True, "Pick a movie.", count=len(results), choices=choices, results=results)

    # --- request ---------------------------------------------------------------------------------------
    def request(self, login: str | None, tmdb_id) -> Reply:
        person, refusal = self.identify(login)
        if refusal:
            return refusal
        if isinstance(tmdb_id, str) and re.fullmatch(r"[0-9]{1,10}", tmdb_id):
            tmdb_id = int(tmdb_id)
        if not isinstance(tmdb_id, int) or isinstance(tmdb_id, bool) or not 0 < tmdb_id < 10**10:
            return _reply(400, False, "Pick a movie from the search first.")
        wait = self.requests.check(person.login.casefold())
        if wait:
            return Reply(429, {"ok": False, "message": "That's a lot of requests for one hour. Try again later."}, wait)
        try:
            movie = self.client.get(f"/api/v1/movie/{tmdb_id}", {"language": LANGUAGE}, user_id=person.seerr_user_id)
            if movie.status == 404:
                return _reply(404, False, "That movie wasn't found. Search again and pick from the list.")
            lookup_failed = isinstance(movie.data, dict) and movie.data.get("message") == "Unable to retrieve movie."
            if movie.status == 500 and lookup_failed:
                # Jellyseerr 2.7.3 routes/movie.ts: TMDB didn't return the movie (an id it doesn't know, or TMDB
                # itself down). Not the person's fault, and not Jellyseerr being down.
                log.warning("request: seerr couldn't retrieve tmdb %d for %s", tmdb_id, person.name)
                return _reply(502, False, MSG_LOOKUP)
            if movie.status != 200 or not isinstance(movie.data, dict):
                log.warning("request: seerr answered %s looking up tmdb %d for %s", movie.status, tmdb_id, person.name)
                return self._seerr_failure(movie.status)
            name = titled(clean_text(movie.data.get("title"), MAX_TITLE) or "That movie",
                          year_of(movie.data.get("releaseDate")))
            status = media_status(movie.data)
            if status == "available":
                return _reply(200, True, f"{name} is already in Jellyfin.", title=name, status="available")
            if status == "requested":
                return _reply(200, True, f"{name} is already requested.", title=name, status="requested")
            if status == "blocked":
                return _reply(403, False, f"{name} is blocked on this server.", title=name, status="blocked")
            # is4k false, as Jellyseerr's own web page sends it: its duplicate check filters on request.is4k.
            resp = self.client.post("/api/v1/request", {"mediaType": "movie", "mediaId": tmdb_id, "is4k": False},
                                    user_id=person.seerr_user_id)
        except SeerrUnavailable as e:
            log.warning("request: seerr unreachable (%s)", e)
            return _reply(502, False, MSG_DOWN)
        if resp.status in (200, 201, 202):
            approved = isinstance(resp.data, dict) and resp.data.get("status") == REQUEST_APPROVED
            log.info("request: %s asked for tmdb %d (%s)", person.name, tmdb_id, "approved" if approved else "pending")
            if approved:
                return _reply(201, True, f"Requested {name}. It's approved and will show up in Jellyfin once it "
                                         "downloads.", title=name, status="approved")
            return _reply(201, True, f"Requested {name}. It's waiting for approval.", title=name, status="pending")
        log.warning("request: seerr answered %s for tmdb %d from %s", resp.status, tmdb_id, person.name)
        if resp.status == 409:
            return _reply(200, True, f"{name} is already requested.", title=name, status="requested")
        if resp.status == 403:
            data = resp.data if isinstance(resp.data, dict) else {}
            if "error" in data and "message" not in data:
                # Seerr's auth middleware (isAuthenticated): no user for the call. A refused key, or a
                # seerr_user_id that names no Seerr user. The route's own refusals carry `message` instead.
                return self._seerr_failure(403)
            text = data.get("message", "")
            text = text.lower() if isinstance(text, str) else ""
            if "csrf" in text:
                # Settings > Network > Enable CSRF Protection: csurf refuses every POST without a token, API key
                # or not ("invalid csrf token"). Searches (GET) still work, so only a request shows it.
                log.warning("request: seerr's CSRF protection refused the request; turn it off for this relay")
                return _reply(502, False, MSG_SEERR_CSRF)
            if "quota" in text:
                return _reply(403, False, "You've reached your request limit for now. Try again later.")
            if "blocklist" in text or "blacklist" in text:
                return _reply(403, False, f"{name} is blocked on this server.")
            return _reply(403, False, "Your Jellyseerr account isn't allowed to request movies. Ask the server's "
                                      "owner to allow it.")
        return self._seerr_failure(resp.status)

    @staticmethod
    def _seerr_failure(status: int) -> Reply:
        # 401/403 here: Seerr has no user for the call. The key was refused, or seerr_user_id names no Seerr
        # user (routes/index.ts puts every route this service uses behind isAuthenticated(), which answers 403).
        if status in (401, 403):
            return _reply(502, False, MSG_SEERR_SETUP)
        return _reply(502, False, MSG_DOWN)
