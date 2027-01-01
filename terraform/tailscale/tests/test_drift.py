"""drift-check.sh end to end: real tofu and the real provider against a fake Tailscale API on loopback.

  python3 terraform/tailscale/tests/test_drift.py -v      (needs `tofu init` to have run in this module)

It proves three things without a Tailscale account: a matching live policy plans as import-only, any
difference fails the check, and planning never writes the policy (the fake API records every write).
"""
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
REPO = MODULE.parents[1]
ADMIN, MEMBER = "sentinel-admin@example.com", "sentinel-member@example.com"


class Api(http.server.BaseHTTPRequestHandler):
    def reply(self, code, body=b"", kind="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("ETag", '"live"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0].endswith("/acl"):
            return self.reply(200, self.server.policy.encode(), "application/hujson")
        self.reply(404, b'{"message":"not found"}')

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path.endswith("/oauth/token"):
            return self.reply(200, json.dumps({"access_token": "fake", "token_type": "Bearer", "expires_in": 3600}).encode())
        if self.path.endswith("/acl/validate"):
            self.server.validated += 1
            return self.reply(200)
        self.server.writes.append(self.path)
        self.reply(200, b"{}")

    do_PUT = do_PATCH = do_DELETE = do_POST

    def log_message(self, *args):
        pass


def live_policy():
    text = (REPO / "tailscale/policy.example.hujson").read_text()
    return text.replace('"group:admins": []', f'"group:admins": ["{ADMIN}"]').replace(
        '"group:household": []', f'"group:household": ["{MEMBER}"]')


class Drift(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        # A copy, so a developer's own tfvars and state are never used.
        module = self.tmp / "terraform/tailscale"
        shutil.copytree(MODULE, module, ignore=shutil.ignore_patterns("*.tfvars", "*.tfstate*", "*.tfplan"))
        shutil.copytree(REPO / "tailscale", self.tmp / "tailscale")
        (module / "terraform.tfvars").write_text(f'admin_logins = ["{ADMIN}"]\nhousehold_logins = ["{MEMBER}"]\n')
        self.module = module
        self.api = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Api)
        self.api.policy, self.api.writes, self.api.validated = live_policy(), [], 0
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)

    def check(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TAILSCALE_", "TF_VAR_")) and k != "ALLOW_DESTROY"}
        env.update(TAILSCALE_BASE_URL=f"http://127.0.0.1:{self.api.server_port}", TAILSCALE_API_KEY="tskey-api-fake",
                   TF_VAR_state_passphrase="x" * 40, NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
        run = subprocess.run([self.module / "drift-check.sh"], env=env, capture_output=True, text=True, timeout=120)
        self.assertNotIn("sentinel-", run.stdout + run.stderr)
        self.assertEqual(self.api.writes, [], "planning wrote to the API")
        return run

    def test_match_is_import_only(self):
        run = self.check()
        self.assertEqual(run.stdout, "Plan: 1 to import, 0 to add, 0 to change, 0 to destroy.\n", run.stderr)
        self.assertEqual(run.returncode, 0)
        self.assertGreater(self.api.validated, 0, "the plan never asked the API to run the policy tests")

    def test_layout_only_difference_is_no_drift(self):
        self.api.policy = self.api.policy.replace("\t", "    ")
        self.assertEqual(self.check().returncode, 0)

    def test_wider_live_heartbeat_is_drift(self):
        self.api.policy = self.api.policy.replace('"ip": ["tcp:22"]', '"ip": ["*"]')
        run = self.check()
        self.assertEqual((run.returncode, run.stdout), (1, "Plan: 1 to import, 0 to add, 1 to change, 0 to destroy.\n"))

    def test_extra_live_login_is_drift(self):
        self.api.policy = self.api.policy.replace(f'"{MEMBER}"', f'"{MEMBER}", "sentinel-extra@example.com"')
        self.assertEqual(self.check().returncode, 1)

    def test_comment_only_difference_is_reported(self):
        """The provider compares comments too, so the check is strict; `policy.py compare` tells them apart."""
        self.api.policy = self.api.policy.replace("// Everyone can", "// reworded: all can")
        self.assertEqual(self.check().returncode, 1)


if __name__ == "__main__":
    unittest.main()
