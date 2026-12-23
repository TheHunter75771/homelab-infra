"""Settings (movie_request/config.py): every key required, nothing else accepted, loopback only, the API key
never in an error, and the people list checked. Standard library only."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from movie_request.config import ConfigError, load, validate

from .helpers import ALICE, API_KEY, raw_config

APP = Path(__file__).resolve().parent.parent


class Validate(unittest.TestCase):
    def bad(self, needle: str, **overrides) -> None:
        with self.assertRaises(ConfigError) as cm:
            validate(raw_config(**overrides))
        self.assertIn(needle, str(cm.exception))
        self.assertNotIn(API_KEY, str(cm.exception))

    def test_a_good_config(self) -> None:
        cfg = validate(raw_config())
        self.assertEqual((cfg.seerr_url, cfg.listen_host, cfg.listen_port), ("http://127.0.0.1:5055", "127.0.0.1", 0))
        self.assertEqual([(p.login, p.seerr_user_id, p.name) for p in cfg.users],
                         [(ALICE, 2, "Alice"), ("bob@example.com", 3, "Bob")])
        self.assertNotIn(API_KEY, repr(cfg))

    def test_the_example_file_is_valid(self) -> None:
        load(str(APP / "config.example.json"))

    def test_keys(self) -> None:
        raw = raw_config()
        del raw["users"]
        with self.assertRaises(ConfigError) as cm:
            validate(raw)
        self.assertIn("missing users", str(cm.exception))
        self.bad("unknown extra", extra=1)
        with self.assertRaises(ConfigError):
            validate([raw_config()])

    def test_seerr_url_is_loopback_http_with_a_port(self) -> None:
        for url in ("https://127.0.0.1:5055", "http://localhost:5055", "http://10.0.0.5:5055", "http://127.0.0.1",
                    "http://127.0.0.1:5055/api", "http://u:p@127.0.0.1:5055", "http://127.0.0.1:5055?x=1",
                    "http://127.0.0.1:99999", 5055):
            with self.subTest(url=url):
                self.bad("seerr_url", seerr_url=url)
        self.assertEqual(validate(raw_config(seerr_url="http://127.0.0.1:5055/")).seerr_url, "http://127.0.0.1:5055")
        self.assertEqual(validate(raw_config(seerr_url="http://[::1]:5055")).seerr_url, "http://[::1]:5055")

    def test_listen_host_is_a_loopback_literal(self) -> None:
        for host in ("0.0.0.0", "localhost", "100.64.0.1", "", None):
            with self.subTest(host=host):
                self.bad("listen_host", listen_host=host)
        for port in (-1, 65536, "5056", True, 1.5):
            with self.subTest(port=port):
                self.bad("listen_port", listen_port=port)

    def test_the_api_key(self) -> None:
        for key in ("", "short", "x" * 257, "has space in it ok?", "line\nbreak-0123456789", None, 12345):
            with self.subTest(key=repr(key)[:20]):
                with self.assertRaises(ConfigError) as cm:
                    validate(raw_config(seerr_api_key=key))
                self.assertIn("seerr_api_key", str(cm.exception))
                if isinstance(key, str) and key:
                    self.assertNotIn(key, str(cm.exception))

    def test_people(self) -> None:
        self.bad("users must be a list", users=[])
        self.bad("users must be a list", users={"a": 1})
        self.bad("users must be a list", users=[{"login": f"u{i}@example.com", "seerr_user_id": i + 1, "name": "U"}
                                                for i in range(51)])
        self.bad("exactly the keys", users=[{"login": ALICE, "seerr_user_id": 2}])
        self.bad("exactly the keys", users=[{"login": ALICE, "seerr_user_id": 2, "name": "A", "admin": True}])
        for login in ("alice", "alice@", "@example.com", "al ice@example.com", "a@b@c", "x\u0000@example.com",
                      "a" * 129 + "@example.com", 7):
            with self.subTest(login=login):
                self.bad(".login", users=[{"login": login, "seerr_user_id": 2, "name": "A"}])
        for uid in (0, -1, True, "2", 10_000_001):
            with self.subTest(uid=uid):
                self.bad("seerr_user_id", users=[{"login": ALICE, "seerr_user_id": uid, "name": "A"}])
        for name in ("", "   ", "x" * 41, "bad\u202ename", None):
            with self.subTest(name=name):
                self.bad(".name", users=[{"login": ALICE, "seerr_user_id": 2, "name": name}])
        self.bad("same login twice", users=[{"login": ALICE, "seerr_user_id": 2, "name": "A"},
                                            {"login": ALICE.upper(), "seerr_user_id": 3, "name": "B"}])

    def test_tailscale_login_styles(self) -> None:
        cfg = validate(raw_config(users=[{"login": "someone@github", "seerr_user_id": 4, "name": "GH"},
                                         {"login": "Casey.Example@Example.com", "seerr_user_id": 5, "name": " Casey "}]))
        self.assertEqual(cfg.person("SOMEONE@GITHUB").seerr_user_id, 4)
        self.assertEqual(cfg.person("casey.example@example.com").name, "Casey")
        self.assertIsNone(cfg.person("nobody@example.com"))


class Load(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "config.json")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, text: str) -> None:
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_bad_json_never_quotes_the_file(self) -> None:
        self.write('{"seerr_api_key": "' + API_KEY + '",,}')
        with self.assertRaises(ConfigError) as cm:
            load(self.path)
        self.assertIn("isn't valid JSON (line 1)", str(cm.exception))
        self.assertNotIn(API_KEY, str(cm.exception))

    def test_a_missing_file(self) -> None:
        with self.assertRaises(ConfigError) as cm:
            load(self.path)
        self.assertIn("can't read", str(cm.exception))

    def check_config(self, text: str) -> subprocess.CompletedProcess:
        self.write(text)
        return subprocess.run([sys.executable, "-I", "-B", str(APP / "movie-request"), "--check-config", self.path],
                              capture_output=True, text=True, timeout=30)

    def test_check_config_as_the_role_runs_it(self) -> None:
        good = self.check_config(json.dumps(raw_config()))
        self.assertEqual((good.returncode, good.stdout, good.stderr), (0, "", ""))
        bad = self.check_config(json.dumps(raw_config(listen_host="0.0.0.0")))
        self.assertEqual(bad.returncode, 2)
        self.assertIn("listen_host", bad.stderr)
        self.assertNotIn(API_KEY, bad.stderr + bad.stdout)


if __name__ == "__main__":
    unittest.main()
