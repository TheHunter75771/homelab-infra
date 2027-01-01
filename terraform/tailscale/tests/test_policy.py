"""Offline tests of the tailnet policy (stdlib only, no Tailscale account).

  python3 -m unittest discover -s terraform/tailscale/tests -v

Tailscale runs the policy's own "tests" section on its side at plan time. These run in CI, where there
is no credential, and also check what that section can't: that the grants are no wider than intended,
and that the ports agree with the roles that use them.
"""
import copy
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE.parent))
import policy as P  # noqa: E402

TEXT = P.POLICY.read_text()
POLICY = P.loads(TEXT)
HEARTBEAT_PORT = re.search(r"^heartbeat_tcp_port: (\d+)$", (REPO / "roles/heartbeat/defaults/main.yml").read_text(), re.M)[1]
SERVE_PORTS = set(re.findall(r"^  - \{ port: (\d+),", (REPO / "roles/tailscale_serve/defaults/main.yml").read_text(), re.M))


def heartbeat_problems(policy):
    """What is wrong with the edge -> server heartbeat rule in this policy, if anything."""
    bad = []
    got = P.reach(policy, "tag:edge")
    if got != {"tag:server": {f"tcp:{HEARTBEAT_PORT}"}}:
        bad.append(f"tag:edge must reach tag:server on tcp:{HEARTBEAT_PORT} and nothing else")
    tests = [t for t in policy["tests"] if t["src"] == "tag:edge"]
    if not any(f"tag:server:{HEARTBEAT_PORT}" in t.get("accept", []) for t in tests):
        bad.append("no policy test accepts the heartbeat port from tag:edge")
    return bad + P.failed_tests(policy)


class Heartbeat(unittest.TestCase):
    def test_rule_is_exact(self):
        self.assertEqual(heartbeat_problems(POLICY), [])

    def mutate(self, change):
        policy = copy.deepcopy(POLICY)
        grant = next(g for g in policy["grants"] if g["src"] == ["tag:edge"])
        change(policy, grant)
        self.assertNotEqual(heartbeat_problems(policy), [])

    def test_missing_rule_is_caught(self):
        self.mutate(lambda p, g: p["grants"].remove(g))

    def test_wrong_port_is_caught(self):
        self.mutate(lambda p, g: g.update(ip=["tcp:2222"]))

    def test_wider_ports_are_caught(self):
        self.mutate(lambda p, g: g.update(ip=["*"]))

    def test_wider_destination_is_caught(self):
        self.mutate(lambda p, g: g.update(dst=["tag:server", "tag:kiosk"]))

    def test_dropped_policy_test_is_caught(self):
        self.mutate(lambda p, g: p.update(tests=[t for t in p["tests"] if t["src"] != "tag:edge"]))


class Reach(unittest.TestCase):
    def test_own_tests_hold(self):
        self.assertEqual(P.failed_tests(POLICY), [])

    def test_only_admins_have_wildcards(self):
        for grant in POLICY["grants"]:
            if "*" in grant["dst"] + grant["ip"] and grant["dst"] != ["autogroup:self"]:
                self.assertEqual(grant["src"], ["group:admins"])
            self.assertNotIn("*", grant["src"])

    def test_household_never_reaches_controls(self):
        self.assertEqual(set(P.reach(POLICY, "group:household")), {"tag:server"})
        for port in ("22", "443", "8444", "9999"):
            self.assertFalse(P.allows(POLICY, "group:household", f"tag:server:{port}"), port)

    def test_kiosk_reaches_only_the_wall_view(self):
        self.assertEqual(P.reach(POLICY, "tag:kiosk"), {"tag:server": {"tcp:8446"}})

    def test_every_serve_port_is_tested(self):
        """A port added to `tailscale serve` must also be denied (or accepted) in both policy tests."""
        self.assertGreater(len(SERVE_PORTS), 4)
        for test in POLICY["tests"]:
            named = {t.rsplit(":", 1)[1] for t in test["accept"] + test["deny"]}
            self.assertEqual(SERVE_PORTS - named, set(), test["src"])


class PublicFile(unittest.TestCase):
    def test_no_identifiers(self):
        self.assertEqual(POLICY["groups"], {"group:admins": [], "group:household": []})
        self.assertNotRegex(TEXT, r"[\w.+-]+@[\w-]+\.\w+|\b\d{1,3}(\.\d{1,3}){3}\b|\.ts\.net")

    def test_dangerous_provider_flags_stay_unset(self):
        code = "\n".join(l for f in HERE.parent.glob("*.tf") for l in f.read_text().splitlines() if not l.strip().startswith("#"))
        self.assertNotRegex(code, r"overwrite_existing_content|reset_acl_on_destroy")


class Reader(unittest.TestCase):
    def test_hujson(self):
        self.assertEqual(P.loads('{"a": "x // no, */ y,]", /* c */ "b": [1, 2, // z\n], }'), {"a": "x // no, */ y,]", "b": [1, 2]})

    def test_unknown_forms_are_refused(self):
        for grant in ({"src": ["a"], "dst": ["b"], "ip": ["udp:53"]}, {"src": ["a"], "dst": ["b"], "ip": ["*"], "via": ["c"]}):
            with self.assertRaises(ValueError):
                P.reach({"grants": [grant]}, "a")

    def compare(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".hujson") as f:
            f.write(text)
            f.flush()
            return subprocess.run([sys.executable, str(HERE.parent / "policy.py"), "compare", f.name], capture_output=True, text=True)

    def test_compare_same_meaning(self):
        live = TEXT.replace('"group:admins": []', '"group:admins": ["secret-login@example.com"]').replace("// Everyone can", "// reworded: all can")
        run = self.compare(live)
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertNotIn("secret-login", run.stdout + run.stderr)

    def test_compare_names_the_place_not_the_value(self):
        live = TEXT.replace('"ip": ["tcp:22"]', '"ip": ["tcp:22", "tcp:65001"]')
        self.assertNotEqual(live, TEXT)
        run = self.compare(live)
        self.assertEqual((run.returncode, run.stdout), (1, "grants[4]: differs\n"))

    def test_compare_unreadable(self):
        self.assertEqual(self.compare("{ not json secret-login@example.com").returncode, 2)


if __name__ == "__main__":
    unittest.main()
