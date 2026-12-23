"""scripts/home-iot-devices.py without Tuya, a network or a real vault password."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/home-iot-devices.py"
spec = importlib.util.spec_from_file_location("enroll", SCRIPT)
enroll = importlib.util.module_from_spec(spec)
spec.loader.exec_module(enroll)

BULBS = [
    {"name": "Desk Lamp", "id": "id1", "key": "fake-key-one", "mapping": {"20": {}, "22": {}}},
    {"name": "Desk lamp", "id": "id2", "key": "fake-key-two", "mapping": {"1": {}, "3": {}}},
]


class Entries(unittest.TestCase):
    def test_ids_are_unique_and_the_scan_fills_address_and_version(self):
        got = enroll.tuya_entries(BULBS, {"id1": {"ip": "192.0.2.5", "version": "3.5"}}, set(), ask=lambda _: "192.0.2.6")
        self.assertEqual([e["id"] for e in got], ["desk-lamp", "desk-lamp-2"])
        self.assertEqual(got[0]["tuya"], {"device_id": "id1", "local_key": "fake-key-one", "ip": "192.0.2.5",
                                          "version": "3.5", "schema": "bulb-v2"})
        self.assertEqual((got[1]["tuya"]["ip"], got[1]["tuya"]["version"], got[1]["tuya"]["schema"]),
                         ("192.0.2.6", "3.3", "bulb-v1"))

    def test_schema(self):
        self.assertEqual(enroll.schema_for({"1": {}, "9": {}}), "plug")
        self.assertEqual(enroll.schema_for(None), "bulb-v2")

    def test_addresses(self):
        self.assertIsNone(enroll.valid_ip("bulb.local"))
        self.assertEqual(enroll.valid_ip(" 192.0.2.7 "), "192.0.2.7")


class WholeRun(unittest.TestCase):
    def test_file_is_encrypted_secrets_are_not_printed_and_a_rerun_keeps_the_token(self):
        fake = types.SimpleNamespace(
            Cloud=lambda **_: types.SimpleNamespace(error=None, getdevices=lambda include_map: BULBS),
            deviceScan=lambda **_: {b["id"]: {"ip": "192.0.2.5", "version": "3.3"} for b in BULBS})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "vault_devices.yml"
            pw = Path(tmp) / "pw"
            pw.write_text("dummy\n")
            shown = io.StringIO()

            def run():
                answers = iter(["", "access-id", "y", "", "192.0.2.9", "me@example.invalid"])
                with mock.patch.dict(sys.modules, tinytuya=fake), \
                     mock.patch.dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(pw)), \
                     mock.patch.object(enroll, "VAULT", path), mock.patch.object(enroll, "REPO", Path(tmp)), \
                     mock.patch("builtins.input", lambda _="": next(answers)), \
                     mock.patch.object(enroll.getpass, "getpass", lambda _="": "hidden-value"), \
                     contextlib.redirect_stdout(shown):
                    enroll.main()
                    return enroll.existing()

            env = dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(pw))

            first = run()
            raw = path.read_text()
            self.assertTrue(raw.startswith("$ANSIBLE_VAULT;"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["pw", "vault_devices.yml"])
            self.assertEqual(len(first["home_iot_devices"]), 3)
            self.assertGreaterEqual(len(first["home_iot_web_token"]), 24)
            self.assertEqual(run()["home_iot_web_token"], first["home_iot_web_token"])
            subprocess.run(["ansible-vault", "encrypt", "--output", str(Path(tmp) / "vault.yml"), "-"], check=True, env=env,
                           input='home_iot_web_token: "set-by-hand"\n', text=True, capture_output=True)
            self.assertNotIn("home_iot_web_token", run())  # a token in vault.yml is left in charge
            for secret in ("fake-key-one", "hidden-value", first["home_iot_web_token"]):
                self.assertNotIn(secret, shown.getvalue() + raw)
            self.assertIn("home_iot_devices", json.dumps(first))


if __name__ == "__main__":
    unittest.main()
