"""What the Shortcut gets (movie_request/service.py and seerr.py), against a stand-in Seerr over real HTTP:
identity and the people list, X-API-User on every call made for a person, movies only, the numbered choices,
each Seerr status mapped to a fixed message, the per-person limits, and the client's no-proxy/no-redirect rules."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from movie_request import seerr as seerr_mod
from movie_request.seerr import Client, SeerrUnavailable
from movie_request.service import MAX_CHOICES, RateLimiter, RequestService, clean_text

from .helpers import ALICE, API_KEY, BOB, FakeSeerr, config


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeSeerr().__enter__()
        self.addCleanup(self.fake.__exit__)
        self.clock = Clock()
        self.cfg = config(seerr_url=self.fake.url)
        self.service = RequestService(self.cfg, Client(self.cfg.seerr_url, API_KEY, timeout=5), clock=self.clock)


class Identity(Base):
    def test_no_login_is_refused_without_calling_seerr(self) -> None:
        for login in (None, ""):
            for call in (lambda: self.service.whoami(login), lambda: self.service.search(login, "matrix"),
                         lambda: self.service.request(login, 604)):
                reply = call()
                self.assertEqual((reply.status, reply.body["ok"]), (403, False))
                self.assertIn("signed in to Tailscale as a person", reply.body["message"])
        self.assertEqual(self.fake.calls, [])

    def test_a_login_not_in_users_is_refused(self) -> None:
        reply = self.service.search("mallory@example.com", "matrix")
        self.assertEqual(reply.status, 403)
        self.assertIn("isn't set up for movie requests", reply.body["message"])
        self.assertEqual(self.fake.calls, [])

    def test_whoami(self) -> None:
        reply = self.service.whoami(ALICE.upper())
        self.assertEqual((reply.status, reply.body), (200, {"ok": True, "name": "Alice",
                                                            "message": "Hi Alice. You're set up to request movies."}))


class Search(Base):
    def test_movies_only_numbered_with_status(self) -> None:
        reply = self.service.search(ALICE, "the matrix")
        self.assertEqual(reply.status, 200)
        body = reply.body
        self.assertEqual((body["ok"], body["count"], body["message"]), (True, 3, "Pick a movie."))
        self.assertEqual(body["choices"], {"1. The Matrix (1999) · in Jellyfin": 603,
                                           "2. The Matrix Reloaded (2003)": 604,
                                           "3. The Matrix Revolutions (2003) · requested": 605})
        self.assertEqual(body["results"][1], {"tmdbId": 604, "title": "The Matrix Reloaded", "year": "2003",
                                              "status": "not requested", "label": "2. The Matrix Reloaded (2003)"})
        # As Alice (X-API-User 2), the query encoded with %20, page 1, English.
        self.assertEqual(self.fake.calls, [("GET", "/api/v1/search", {"query": "the matrix", "page": "1",
                                                                      "language": "en"}, "2", None)])
        self.assertEqual(self.fake.raw_paths, ["/api/v1/search?query=the%20matrix&page=1&language=en"])

    def test_reserved_characters_are_percent_encoded(self) -> None:
        q = "Don't Look Up! (2021) & 50/50 + *"
        self.service.search(BOB, q)
        method, path, query, user, _ = self.fake.calls[-1]
        self.assertEqual((query["query"], user), (q, "3"))
        self.assertIn("query=Don%27t%20Look%20Up%21%20%282021%29%20%26%2050%2F50%20%2B%20%2A&", self.fake.raw_paths[-1])

    def test_at_most_eight_and_bad_items_skipped(self) -> None:
        good = [{"id": 1000 + i, "mediaType": "movie", "title": f"Film {i}", "releaseDate": "2020-01-01"}
                for i in range(12)]
        self.fake.search_results = [{"id": "x", "mediaType": "movie", "title": "Bad id"},
                                    {"id": 5, "mediaType": "movie", "title": ""},
                                    {"id": True, "mediaType": "movie", "title": "Bool id"},
                                    "junk", *good]
        body = self.service.search(ALICE, "film").body
        self.assertEqual(body["count"], MAX_CHOICES)
        self.assertEqual(list(body["choices"])[0], "1. Film 0 (2020)")
        self.assertEqual(list(body["choices"])[-1], "8. Film 7 (2020)")

    def test_titles_are_cleaned(self) -> None:
        self.fake.search_results = [{"id": 1, "mediaType": "movie", "title": "Evil\u202e\u200bTitle\n\tHere " + "x" * 100,
                                     "releaseDate": None}]
        label = list(self.service.search(ALICE, "evil").body["choices"])[0]
        self.assertTrue(label.startswith("1. Evil Title Here xxx"))
        self.assertTrue(label.endswith("..."))
        self.assertNotRegex(label, "[\u202e\u200b\n\t]")
        self.assertEqual(clean_text(None, 10), "")

    def test_no_results(self) -> None:
        self.fake.search_results = [{"id": 9, "mediaType": "tv", "name": "Only a show"}]
        reply = self.service.search(ALICE, "zzz")
        self.assertEqual((reply.status, reply.body["count"], reply.body["choices"]), (200, 0, {}))
        self.assertEqual(reply.body["message"], 'No movies found for "zzz".')

    def test_bad_queries_never_reach_seerr(self) -> None:
        for q in ("", "   ", "\u200b", None, 5, "x" * 101):
            with self.subTest(q=repr(q)[:20]):
                self.assertEqual(self.service.search(ALICE, q).status, 400)
        self.assertEqual(self.fake.calls, [])

    def test_seerr_failures(self) -> None:
        self.fake.status_override = 500
        self.assertEqual(self.service.search(ALICE, "a").body["message"],
                         "The request service isn't answering right now. Try again in a few minutes.")
        self.fake.status_override = None
        self.fake.users = {1, 3}  # Alice's Seerr user is gone: Seerr's middleware answers 403
        reply = self.service.search(ALICE, "a")
        self.assertEqual((reply.status, reply.body["message"]),
                         (502, "The request service isn't set up right. Ask the server's owner to check it."))

    def test_the_search_limit(self) -> None:
        for _ in range(30):
            self.assertEqual(self.service.search(ALICE, "a").status, 200)
        limited = self.service.search(ALICE, "a")
        self.assertEqual(limited.status, 429)
        self.assertGreater(limited.retry_after, 0)
        self.assertEqual(self.service.search(BOB, "a").status, 200, "limits are per person")
        self.clock.now += 601
        self.assertEqual(self.service.search(ALICE, "a").status, 200)


class Request(Base):
    def test_requests_as_the_person_and_reports_approval(self) -> None:
        reply = self.service.request(ALICE, 604)
        self.assertEqual((reply.status, reply.body["ok"], reply.body["status"]), (201, True, "approved"))
        self.assertEqual(reply.body["message"], "Requested The Matrix Reloaded (2003). It's approved and will show "
                                                "up in Jellyfin once it downloads.")
        self.assertEqual(self.fake.calls, [
            ("GET", "/api/v1/movie/604", {"language": "en"}, "2", None),
            ("POST", "/api/v1/request", {}, "2", {"mediaType": "movie", "mediaId": 604, "is4k": False}),
        ])

    def test_pending_approval(self) -> None:
        self.fake.request_body = {"id": 2, "status": 1}
        reply = self.service.request(BOB, "607")
        self.assertEqual((reply.body["status"], reply.body["message"]),
                         ("pending", "Requested Gone Movie. It's waiting for approval."))
        self.assertEqual(self.fake.calls[-1][3], "3")

    def test_already_there_or_requested_or_blocked_never_posts(self) -> None:
        cases = {603: (200, True, "available", "The Matrix (1999) is already in Jellyfin."),
                 605: (200, True, "requested", "The Matrix Revolutions (2003) is already requested."),
                 606: (403, False, "blocked", "Blocked Movie (2010) is blocked on this server.")}
        for tmdb, (status, ok, state, message) in cases.items():
            with self.subTest(tmdb=tmdb):
                reply = self.service.request(ALICE, tmdb)
                self.assertEqual((reply.status, reply.body["ok"], reply.body["status"], reply.body["message"]),
                                 (status, ok, state, message))
        self.assertNotIn("POST", [c[0] for c in self.fake.calls])

    def test_unknown_movie_and_bad_ids(self) -> None:
        reply = self.service.request(ALICE, 999)
        self.assertEqual(reply.status, 502)
        self.assertIn("couldn't look that movie up", reply.body["message"])
        for bad in (0, -5, True, None, "60x", 1.5, "", 10**10, {"id": 1}):
            with self.subTest(bad=bad):
                self.assertEqual(self.service.request(ALICE, bad).status, 400)
        self.assertEqual(len(self.fake.calls), 1)

    def test_seerr_refusals_get_fixed_messages(self) -> None:
        cases = [
            (409, {"message": "Request for this media already exists."}, 200, "is already requested."),
            (403, {"message": "Movie Quota exceeded."}, 403, "You've reached your request limit"),
            (403, {"message": "This media is blocklisted."}, 403, "is blocked on this server."),
            (403, {"message": "You do not have permission to request movies."}, 403, "isn't allowed to request"),
            (403, {"status": 403, "error": "You do not have permission to access this endpoint"}, 502,
             "isn't set up right"),
            # Jellyseerr's CSRF Protection (csurf) refuses every POST without a token, API key or not: a setup
            # problem on the server, not the person's permissions.
            (403, {"message": "invalid csrf token"}, 502, "CSRF Protection"),
            (500, {"message": "SQLITE_BUSY: internal detail"}, 502, "isn't answering right now"),
        ]
        for code, body, status, needle in cases:
            with self.subTest(code=code, body=body):
                self.fake.request_status, self.fake.request_body = code, body
                reply = self.service.request(ALICE, 604)
                self.assertEqual(reply.status, status)
                self.assertIn(needle, reply.body["message"])
                self.assertNotIn("SQLITE", reply.body["message"])

    def test_the_request_limit(self) -> None:
        for _ in range(10):
            self.assertEqual(self.service.request(ALICE, 603).status, 200)
        self.assertEqual(self.service.request(ALICE, 603).status, 429)
        self.clock.now += 3601
        self.assertEqual(self.service.request(ALICE, 603).status, 200)

    def test_seerr_down(self) -> None:
        down = RequestService(self.cfg, Client("http://127.0.0.1:9", API_KEY, timeout=2), clock=self.clock)
        for reply in (down.search(ALICE, "a"), down.request(ALICE, 604)):
            self.assertEqual((reply.status, reply.body["ok"]), (502, False))
        self.assertEqual(down.health(), (False, "seerr unreachable (ConnectionRefusedError)"))


class Health(Base):
    def test_health_uses_the_key_without_a_person(self) -> None:
        self.assertEqual(self.service.health(), (True, "ok"))
        self.assertEqual(self.fake.calls, [("GET", "/api/v1/auth/me", {}, None, None)])

    def test_a_refused_key(self) -> None:
        bad = RequestService(self.cfg, Client(self.fake.url, "d3Jvbmcta2V5LTAxMjM0NTY3ODk=", timeout=5))
        self.assertEqual(bad.health(), (False, "seerr refused the api key"))


class ClientRules(Base):
    def test_never_through_a_proxy(self) -> None:
        env = {"http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9", "no_proxy": "", "NO_PROXY": ""}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(Client(self.fake.url, API_KEY, timeout=5).get("/api/v1/auth/me").status, 200)

    def test_never_follows_a_redirect(self) -> None:
        with FakeSeerr() as other:
            self.fake.redirect_to = other.url + "/api/v1/auth/me"
            resp = Client(self.fake.url, API_KEY, timeout=5).get("/api/v1/auth/me")
            self.assertEqual(resp.status, 302)
            self.assertEqual(other.raw_headers, [], "the key must never follow a redirect")

    def test_paths_and_repr(self) -> None:
        client = Client(self.fake.url, API_KEY)
        with self.assertRaises(ValueError):
            client.get("http://elsewhere/")
        self.assertNotIn(API_KEY, repr(client))

    def test_unavailable_names_only_the_error_type(self) -> None:
        with self.assertRaises(SeerrUnavailable) as cm:
            Client("http://127.0.0.1:9", API_KEY, timeout=2).get("/api/v1/auth/me")
        self.assertEqual(str(cm.exception), "ConnectionRefusedError")
        self.assertEqual(seerr_mod.MAX_BODY, 4 << 20)

    def test_a_reply_over_the_cap_is_not_parsed_and_is_logged(self) -> None:
        self.fake.movie_padding = seerr_mod.MAX_BODY
        client = Client(self.fake.url, API_KEY)
        with self.assertLogs("movie_request.seerr", "WARNING") as logs:
            resp = client.get("/api/v1/movie/603", user_id=2)
        self.assertEqual((resp.status, resp.data), (200, None))
        self.assertIn("over 4194304 bytes", logs.output[0])
        self.assertIn("/api/v1/movie/603", logs.output[0])
        self.fake.movie_padding = seerr_mod.MAX_BODY - 4096  # under the cap: read whole
        self.assertEqual(client.get("/api/v1/movie/603", user_id=2).data["id"], 603)


class Limiter(unittest.TestCase):
    def test_sliding_window(self) -> None:
        clock = Clock()
        limiter = RateLimiter(2, 60, clock=clock)
        self.assertIsNone(limiter.check("a"))
        clock.now += 30
        self.assertIsNone(limiter.check("a"))
        self.assertEqual(limiter.check("a"), 31)
        clock.now += 30
        self.assertIsNone(limiter.check("a"))


if __name__ == "__main__":
    unittest.main()
