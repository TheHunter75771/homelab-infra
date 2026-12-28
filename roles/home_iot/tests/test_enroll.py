"""scripts/home-iot-devices.py without Tuya, a network or a real vault password."""
import base64
import contextlib
import http.server
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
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
            self.assertEqual(sorted(d["driver"] for d in first["home_iot_devices"]), ["tapo", "tuya", "tuya"])
            self.assertGreaterEqual(len(first["home_iot_web_token"]), 24)
            self.assertEqual(run()["home_iot_web_token"], first["home_iot_web_token"])
            subprocess.run(["ansible-vault", "encrypt", "--output", str(Path(tmp) / "vault.yml"), "-"], check=True, env=env,
                           input='home_iot_web_token: "set-by-hand"\n', text=True, capture_output=True)
            self.assertNotIn("home_iot_web_token", run())  # a token in vault.yml is left in charge
            for secret in ("fake-key-one", "hidden-value", first["home_iot_web_token"]):
                self.assertNotIn(secret, shown.getvalue() + raw)
            self.assertIn("home_iot_devices", json.dumps(first))


HOMEKIT = {"device_id": "AA:BB:CC:DD:EE:01", "ip": "192.0.2.9", "port": 4321, "pairing": {"iOSDeviceLTSK": "fake-hap-key"},
           "parts": [{"name": "Outlet 1", "kind": "outlet", "on": "1.10"}, {"name": "Outlet 1", "kind": "outlet", "on": "1.13"},
                     {"name": "Night Light", "kind": "light", "on": "1.16", "brightness": "1.17"}]}


class HomekitPlug(unittest.TestCase):
    """The plug commands with a stand-in for Home-AI's pairing tool."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "vault_devices.yml"
        pw = Path(self.tmp.name) / "pw"
        pw.write_text("dummy\n")
        self.calls, self.shown, self.release_works = [], io.StringIO(), True
        for patcher in (mock.patch.dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(pw)),
                        mock.patch.object(enroll, "VAULT", self.path), mock.patch.object(enroll, "REPO", Path(self.tmp.name)),
                        mock.patch.object(enroll, "prepare_pair_tool", lambda: None),
                        mock.patch.object(enroll, "pair_tool", self.tool),
                        mock.patch.object(enroll.getpass, "getpass", lambda _="": "111-22-333")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tool(self, args, text):
        self.calls.append((args, text))
        return json.dumps(HOMEKIT) if args[0] == "pair" else "" if self.release_works else None

    def run_with(self, command, *answers):
        replies = iter(answers)
        with mock.patch("builtins.input", lambda _="": next(replies)), contextlib.redirect_stdout(self.shown):
            command()

    def test_pairing_is_saved_encrypted_kept_by_the_tuya_run_and_removable(self):
        bulb = {"id": "b", "name": "B", "driver": "esphome", "kind": "bulb", "room": "room", "esphome": {"ip": "192.0.2.40"}}
        enroll.save({"home_iot_devices": [bulb]})
        self.run_with(enroll.add_homekit_plug, "", "192.0.2.9")
        saved = enroll.existing()
        self.assertEqual(saved["home_iot_devices"].pop(0), bulb)
        self.assertEqual(self.calls, [(["pair", "192.0.2.9"], "111-22-333")])
        self.assertEqual([p["id"] for p in saved["home_iot_devices"][0]["homekit"]["parts"]],
                         ["outlet-1", "outlet-1-2", "night-light"])
        self.assertGreaterEqual(len(saved["home_iot_web_token"]), 24)
        for secret in ("fake-hap-key", "111-22-333", saved["home_iot_web_token"]):
            self.assertNotIn(secret, self.shown.getvalue() + self.path.read_text())
        with self.assertRaises(SystemExit):  # the same plug twice
            self.run_with(enroll.add_homekit_plug, "", "192.0.2.9")

        fake = types.SimpleNamespace(
            Cloud=lambda **_: types.SimpleNamespace(error=None, getdevices=lambda include_map: BULBS),
            deviceScan=lambda **_: {b["id"]: {"ip": "192.0.2.5", "version": "3.3"} for b in BULBS})
        with mock.patch.dict(sys.modules, tinytuya=fake):
            self.run_with(enroll.main, "", "access-id")
        self.assertEqual([d["driver"] for d in enroll.existing()["home_iot_devices"]], ["tuya", "tuya", "homekit", "esphome"])

        self.run_with(enroll.remove_homekit_plug, "y")
        self.assertEqual(self.calls[-1][0], ["remove"])
        left = enroll.existing()
        self.assertEqual([d["driver"] for d in left["home_iot_devices"]], ["tuya", "tuya", "esphome"])
        self.assertEqual(left["home_iot_web_token"], saved["home_iot_web_token"])

    def test_the_plug_is_released_when_the_keys_cannot_be_saved(self):
        def broken(_):
            raise OSError("disk full")
        with mock.patch.object(enroll, "save", broken), self.assertRaises(OSError):
            self.run_with(enroll.add_homekit_plug, "", "192.0.2.9")
        self.assertNotIn("Factory reset", self.shown.getvalue())
        self.release_works = False
        with mock.patch.object(enroll, "save", broken), self.assertRaises(OSError):
            self.run_with(enroll.add_homekit_plug, "", "192.0.2.9")
        self.assertIn("disk full", self.shown.getvalue())
        self.assertIn("Factory reset", self.shown.getvalue())
        del self.calls[2:]
        self.assertEqual([c[0][0] for c in self.calls], ["pair", "remove"])
        self.assertEqual(json.loads(self.calls[-1][1])["pairing"], HOMEKIT["pairing"])


    def test_a_plug_that_cannot_answer_can_be_taken_off_the_list(self):
        self.run_with(enroll.add_homekit_plug, "", "192.0.2.9")
        before = self.path.read_bytes()
        self.run_with(enroll.remove_homekit_plug, "n")
        self.assertEqual(len(self.calls), 1)
        self.release_works = False
        self.run_with(enroll.remove_homekit_plug, "y", "y")
        self.assertEqual(self.path.read_bytes(), before)
        self.run_with(enroll.remove_homekit_plug, "y", "FORGET")
        self.assertEqual(enroll.existing()["home_iot_devices"], [])
        self.assertEqual(self.path.with_name(".vault_devices.yml.bak").read_bytes(), before)

    def test_two_plugs_get_names_and_ids_of_their_own_and_one_can_be_removed(self):
        self.run_with(enroll.add_homekit_plug, "", "192.0.2.9")
        with self.assertRaises(SystemExit):
            self.run_with(enroll.add_homekit_plug, " room  PLUG", "192.0.2.10")
        self.assertEqual(len(self.calls), 1)
        self.run_with(enroll.add_homekit_plug, "Desk plug", "192.0.2.10")
        both = enroll.all_named(enroll.existing()["home_iot_devices"])
        self.assertEqual([d["name"] for d in both[2:]], ["Outlet 1", "Outlet 1 (2)", "Night Light", "Outlet 1 (3)", "Outlet 1 (4)", "Night Light (2)"])
        self.assertEqual(len({d["id"] for d in both}), 8)
        self.run_with(enroll.remove_homekit_plug, "n", "y")
        self.assertEqual([d["name"] for d in enroll.existing()["home_iot_devices"]], ["Room plug"])
        self.run_with(enroll.add_homekit_plug, "Desk plug", "192.0.2.10")
        self.run_with(enroll.remove_homekit_plug, "y", "y")
        self.assertEqual(enroll.existing()["home_iot_devices"], [])

    def test_a_vault_problem_shows_before_pairing_and_only_encrypted_text_is_written(self):
        real = enroll.vault

        def no_encrypt(args, text=None):
            return sys.exit("no password") if args[0] == "encrypt" else real(args, text)
        with mock.patch.object(enroll, "vault", no_encrypt), self.assertRaises(SystemExit):
            self.run_with(enroll.add_homekit_plug, "", "192.0.2.9")
        self.assertEqual(self.calls, [])
        with mock.patch.object(enroll, "vault", lambda *_: "plain"), self.assertRaises(SystemExit):
            enroll.save({"home_iot_devices": []})
        self.assertFalse(self.path.exists())

    def test_a_leftover_file_does_not_loosen_the_permissions(self):
        leftover = self.path.with_name(".vault_devices.yml.new")
        leftover.write_text("old")
        leftover.chmod(0o666)
        enroll.save({"home_iot_devices": []})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(leftover.exists())

    def test_a_second_run_is_refused_while_one_is_open(self):
        def second(_=""):
            with self.assertRaises(SystemExit) as stop:
                enroll.rename("a", "b")
            self.assertIn("another window", str(stop.exception))
            raise KeyboardInterrupt
        with mock.patch("builtins.input", second), contextlib.redirect_stdout(self.shown), self.assertRaises(KeyboardInterrupt):
            enroll.add_homekit_plug()
        self.run_with(enroll.add_homekit_plug, "", "192.0.2.9")  # the lock is gone again


class CtrlC(unittest.TestCase):
    def test_ctrl_c_while_pairing_still_saves_the_keys(self):
        """The real script and process group, with a slow stand-in for node that Ctrl-C would stop."""
        with tempfile.TemporaryDirectory() as tmp:
            top = Path(tmp)
            for folder in ("infra/scripts", "infra/inventory/host_vars/ai-box", "ha/iot-manager/tools",
                           "ha/iot-manager/node_modules/hap-controller", "bin"):
                (top / folder).mkdir(parents=True)
            shutil.copy(SCRIPT, top / "infra/scripts/enroll.py")
            (top / "ha/iot-manager/tools/homekit-pair.ts").touch()
            (top / "pw").write_text("dummy\n")
            (top / "keys").write_text(json.dumps(HOMEKIT))
            # Like Node, Python can set Ctrl-C back to its default although the parent ignores it.
            (top / "bin/node").write_text(f"#!{sys.executable}\nimport pathlib, signal, time\nsignal.signal(signal.SIGINT, signal.SIG_DFL)\n"
                                          f"top = pathlib.Path({tmp!r})\n(top / 'paired').touch()\ntime.sleep(1)\n"
                                          "print((top / 'keys').read_text())\n")
            (top / "bin/node").chmod(0o755)
            env = dict(os.environ, HOME_AI_DIR=str(top / "ha"), ANSIBLE_VAULT_PASSWORD_FILE=str(top / "pw"),
                       PATH=f"{top / 'bin'}:{os.environ['PATH']}")
            run = subprocess.Popen([sys.executable, str(top / "infra/scripts/enroll.py"), "plug"], env=env, text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
            run.stdin.write("\n192.0.2.9\n111-22-333\n")
            run.stdin.flush()
            end = time.monotonic() + 30
            while not (top / "paired").exists() and run.poll() is None and time.monotonic() < end:
                time.sleep(0.02)
            os.killpg(run.pid, signal.SIGINT)
            os.killpg(run.pid, signal.SIGHUP)
            shown, _ = run.communicate(timeout=30)
            self.assertEqual(run.returncode, 0, shown)
            with mock.patch.dict(os.environ, env), mock.patch.object(enroll, "REPO", top), \
                 mock.patch.object(enroll, "VAULT", top / "infra/inventory/host_vars/ai-box/vault_devices.yml"):
                self.assertEqual(enroll.existing()["home_iot_devices"][0]["homekit"]["pairing"], HOMEKIT["pairing"])


class OwnBulb(HomekitPlug):
    """The bulb command against a stand-in for the bulb's web page."""

    for inherited in [n for n in vars(HomekitPlug) if n.startswith("test_")]:
        locals()[inherited] = None

    def setUp(self):
        super().setUp()
        want = "Basic " + base64.b64encode(b"manager:fake-web-pass").decode()

        self.answer = answer = [b'{"id":"light-light","state":"ON"}']

        class Bulb(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                ok = self.headers["Authorization"] == want and self.path == "/light/Light"
                self.send_response(200 if ok else 401)
                self.end_headers()
                self.wfile.write(answer[0] if ok else b"")

            def log_message(self, *_):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Bulb)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        real = enroll.light_answers
        patcher = mock.patch.object(enroll, "light_answers", lambda _ip, pw: real("127.0.0.1", pw, server.server_port))
        patcher.start()
        self.addCleanup(patcher.stop)

    def secrets_file(self, value):
        path = Path(self.tmp.name) / "secrets.yaml"
        path.write_text(f'wifi_password: "home"\nbulb_web_password: "{value}"\n')
        return str(path)

    def test_a_bulb_is_added_updated_in_place_and_kept(self):
        good = self.secrets_file("fake-web-pass")
        self.run_with(enroll.add_homekit_plug, "", "192.0.2.9")
        token = enroll.existing()["home_iot_web_token"]
        self.run_with(lambda: enroll.add_bulb(good), "", "", "192.0.2.20")
        self.run_with(lambda: enroll.add_bulb(good), "", "", "192.0.2.21")  # the same bulb at a new address
        self.run_with(lambda: enroll.add_bulb(good), "Room bulb 2", "", "192.0.2.22")
        saved = enroll.existing()
        self.assertEqual(saved["home_iot_web_token"], token)
        self.assertEqual([(d["id"], d["driver"]) for d in saved["home_iot_devices"]],
                         [("room-plug", "homekit"), ("room-bulb-1", "esphome"), ("room-bulb-2", "esphome")])
        self.assertEqual(saved["home_iot_devices"][1]["esphome"], {"ip": "192.0.2.21", "host": "room-bulb-1", "password": "fake-web-pass"})
        with self.assertRaises(SystemExit):  # two bulbs at one address
            self.run_with(lambda: enroll.add_bulb(good), "Room bulb 3", "", "192.0.2.22")
        self.assertNotIn("fake-web-pass", self.shown.getvalue() + self.path.read_text())

    def test_rename_keeps_the_rest_and_a_later_bulb_run_finds_the_same_entry(self):
        good = self.secrets_file("fake-web-pass")
        self.run_with(enroll.add_homekit_plug, "", "192.0.2.9")
        self.run_with(lambda: enroll.add_bulb(good), "", "", "192.0.2.20")
        before = enroll.existing()
        self.run_with(lambda: enroll.rename("Room bulb 1", "Central Light 1"))
        after = enroll.existing()
        self.assertEqual(after["home_iot_devices"][1].pop("name"), "Central Light 1")
        self.assertEqual(before["home_iot_devices"][1].pop("name"), "Room bulb 1")
        self.assertEqual(after, before)
        for old, new in (("Room bulb 1", "X"), ("Central Light 1", "night light"), ("Central Light 1", " Night  Light "), ("Central Light 1", " ")):
            with self.assertRaises(SystemExit):  # gone, in use, in use, empty
                self.run_with(lambda: enroll.rename(old, new))
        for name, ip in (("Central Light 1", "192.0.2.21"), ("", "192.0.2.22")):  # by its new name, and by the default
            self.run_with(lambda: enroll.add_bulb(good), name, "", ip)
            saved = [d for d in enroll.existing()["home_iot_devices"] if d["driver"] == "esphome"]
            self.assertEqual([(d["id"], d["name"], d["esphome"]["host"], d["esphome"]["ip"]) for d in saved],
                             [("room-bulb-1", "Central Light 1", "room-bulb-1", ip)])
        self.run_with(lambda: enroll.rename("outlet-1-2", "Fan"))  # by id
        self.assertEqual(enroll.existing()["home_iot_devices"][0]["homekit"]["parts"][1]["name"], "Fan")

    def test_an_old_file_with_the_same_name_twice_can_be_repaired_by_id(self):
        twice = [{"id": "a-1", "name": "Lamp"}, {"id": "a-2", "name": "Lamp"}]
        with self.assertRaises(SystemExit) as stop:
            enroll.renamed(twice, "Lamp", "Desk")
        self.assertIn("a-1, a-2", str(stop.exception))
        self.assertEqual([d["name"] for d in enroll.renamed(twice, "a-2", "Desk")], ["Lamp", "Desk"])

    def test_a_wrong_answer_never_changes_another_device(self):
        good = self.secrets_file("fake-web-pass")
        self.run_with(lambda: enroll.add_bulb(good), "", "", "192.0.2.20")
        self.run_with(enroll.add_homekit_plug, "", "192.0.2.9")  # keeps the bulb
        self.run_with(lambda: enroll.add_bulb(good), "Room bulb 2", "", "192.0.2.21")
        before = self.path.read_bytes()
        for answers in (("Room bulb 2", "room-bulb-1", "192.0.2.21"),  # one bulb's name, another's ESPHome name
                        ("Room bulb 2", "desk", "192.0.2.30"),         # a new bulb with a used name
                        ("Night light", "", "192.0.2.30"),             # a plug part's name
                        ("Room plug", "", "192.0.2.30"),
                        ("Desk", "Not_a_host", "192.0.2.30")):
            with self.assertRaises(SystemExit):
                self.run_with(lambda: enroll.add_bulb(good), *answers)
        self.assertEqual(self.path.read_bytes(), before)
        self.run_with(lambda: enroll.add_bulb(good), "Outlet-1", "", "192.0.2.30")  # another name, but the same id
        self.assertEqual(enroll.existing()["home_iot_devices"][-1]["id"], "outlet-1-3")

    def test_a_wrong_esphome_name_can_be_corrected_at_the_same_address(self):
        good = self.secrets_file("fake-web-pass")
        self.run_with(lambda: enroll.add_bulb(good), "Lamp", "", "192.0.2.20")
        self.run_with(lambda: enroll.add_bulb(good), "Lamp", "room-bulb-1", "192.0.2.20")
        saved = enroll.existing()["home_iot_devices"]
        self.assertEqual([(d["id"], d["name"], d["esphome"]["host"]) for d in saved], [("lamp", "Lamp", "room-bulb-1")])

    def test_the_bulb_command_waits_for_no_other_run(self):
        good = self.secrets_file("fake-web-pass")

        def meanwhile(_=""):
            with self.assertRaises(SystemExit) as stop:
                enroll.rename("a", "b")
            self.assertIn("another window", str(stop.exception))
            raise KeyboardInterrupt
        with mock.patch("builtins.input", meanwhile), self.assertRaises(KeyboardInterrupt):
            enroll.add_bulb(good)

    def test_a_token_set_by_hand_later_is_left_in_charge(self):
        self.run_with(lambda: enroll.add_bulb(self.secrets_file("fake-web-pass")), "", "", "192.0.2.20")
        self.assertIn("home_iot_web_token", enroll.existing())
        with mock.patch.object(enroll, "token_in_main_vault", lambda: True):
            self.run_with(lambda: enroll.rename("Room bulb 1", "Lamp"))
        self.assertNotIn("home_iot_web_token", enroll.existing())

    def test_strange_answers_and_a_proxy_setting(self):
        with mock.patch.dict(os.environ, http_proxy="http://127.0.0.1:9", no_proxy=""):
            self.assertIsNone(enroll.light_answers("192.0.2.20", "fake-web-pass"))
        for odd in (b"7", b"[]", b"no"):
            self.answer[0] = odd
            self.assertIsInstance(enroll.light_answers("192.0.2.20", "fake-web-pass"), str)
        with mock.patch.object(enroll.urllib.request.OpenerDirector, "open", side_effect=enroll.http.client.BadStatusLine("x")):
            self.assertIsInstance(enroll.light_answers("192.0.2.20", "fake-web-pass"), str)

    def test_nothing_is_saved_when_the_bulb_refuses(self):
        with self.assertRaises(SystemExit) as stop:
            self.run_with(lambda: enroll.add_bulb(self.secrets_file("wrong")), "", "", "192.0.2.20")
        self.assertIn("refused the password", str(stop.exception))
        self.assertFalse(self.path.exists())

    def test_password_forms(self):
        for line in ('bulb_web_password: "a b#c"', "bulb_web_password: 'a b#c'  # note"):
            self.assertEqual(enroll.web_password(f"x: 1\n{line}\n"), "a b#c")
        self.assertEqual(enroll.web_password("bulb_web_password: abc # note"), "abc")
        self.assertEqual(enroll.web_password("bulb_web_password: abc#def\r\n"), "abc#def")
        self.assertIsNone(enroll.web_password('#bulb_web_password: "x"\nbulb_web_password: ""\n'))


if __name__ == "__main__":
    unittest.main()
