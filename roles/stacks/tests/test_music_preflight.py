"""Ansible-level tests for role stacks' music preflight (tasks/preflight_music.yml, docs/CONTRACTS.md §16), offline.

Runs the real task file through music_preflight_play.yml on localhost, once per case, with fake vault values as
extra vars (the play maps them exactly as group_vars/media_servers/main.yml does). Checks that good settings pass,
that each kind of bad setting fails, and that no secret value ever reaches the output.

    python3 -m unittest discover -s roles/stacks/tests -v

Needs ansible-playbook (the repo's .venv, $ANSIBLE_PLAYBOOK or PATH). Without it the tests are skipped locally and
fail in CI ($CI set).
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
PLAY = os.path.join(HERE, "music_preflight_play.yml")

KEY = "0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f"          # fake
UI_PW = "uuuuuuuuiiiiiiiiuuuu"                    # fake
SCAN_PW = "sssscccsssscccssss"                # fake
LOGINS = {
    "noah": {"username": "user-aaaa", "password": "pwpw-one-one"},
    "partner": {"username": "user-bbbb", "password": "pwpw-two-two"},
}
TWO = [{"name": "noah", "port": 7288}, {"name": "partner", "port": 7289}]
WELL_FORMED = "Preflight | music stack settings are well formed"
SECRETS = "Preflight | Explo secrets are in the vault and well formed"
LOGIN = "Preflight | each Explo listener has a Navidrome login in the vault"
SECRET_VALUES = [KEY, UI_PW, SCAN_PW] + [v for login in LOGINS.values() for v in login.values()]


def _find_ansible():
    for cand in (os.environ.get("ANSIBLE_PLAYBOOK"), os.path.join(REPO, ".venv", "bin", "ansible-playbook"),
                 shutil.which("ansible-playbook")):
        if cand and os.access(cand, os.X_OK):
            return cand
    return None


ANSIBLE = _find_ansible()


@unittest.skipIf(ANSIBLE is None and not os.environ.get("CI"), "ansible-playbook not found")
class MusicPreflight(unittest.TestCase):
    def setUp(self):
        if ANSIBLE is None:
            self.fail("CI: ansible-playbook not found")

    def run_case(self, **extra):
        base = {"vault_lidarr_api_key": KEY, "vault_music_explo_ui_password": UI_PW}
        base.update(extra)
        with tempfile.TemporaryDirectory(prefix="stacks-music-") as tmp:
            path = os.path.join(tmp, "extra.json")
            with open(path, "w") as fh:
                json.dump(base, fh)
            # Own config: no inventory and no vault password file (CI has neither); fake values only.
            cfg = os.path.join(tmp, "ansible.cfg")
            with open(cfg, "w") as fh:
                fh.write("[defaults]\nretry_files_enabled = False\n")
            env = dict(os.environ, ANSIBLE_CONFIG=cfg, ANSIBLE_NOCOLOR="1", ANSIBLE_FORCE_COLOR="0",
                       ANSIBLE_LOCAL_TEMP=os.path.join(tmp, "ansible-local"),
                       ANSIBLE_STDOUT_CALLBACK="default", PYTHONDONTWRITEBYTECODE="1")
            env.pop("ANSIBLE_VAULT_PASSWORD_FILE", None)
            proc = subprocess.run(
                [ANSIBLE, "-i", "localhost,", "-c", "local", PLAY, "-e", "@" + path],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, cwd=tmp, env=env, timeout=300)
        out = proc.stdout + proc.stderr
        for value in SECRET_VALUES:
            self.assertNotIn(value, out, "a secret value reached the output")
        return proc.returncode, out

    def assert_passes(self, **extra):
        rc, out = self.run_case(**extra)
        self.assertEqual(rc, 0, out[-3000:])

    def assert_fails(self, why, check, **extra):
        """`check` names the preflight task that must be the one failing (not a template or load error)."""
        rc, out = self.run_case(**extra)
        self.assertNotEqual(rc, 0, "expected a failure: " + why)
        self.assertIn("failed=1", out, why)
        before = out.split("fatal:", 1)[0]
        failed_task = before.rsplit("TASK [", 1)[-1].split("]", 1)[0]
        self.assertEqual(failed_task, check, why)
        self.assertIn("Values are not printed", out, why + ": the assert's own message")

    # --- passes

    def test_defaults_pass_with_only_the_lidarr_key(self):
        # No listeners: the Navidrome logins and the scan password are not in the vault yet, and need not be.
        # Set explicitly: group_vars/media_servers/main.yml (loaded by the play) now lists the real listeners.
        self.assert_passes(music_explo_users=[])

    def test_two_listeners_with_logins_pass(self):
        self.assert_passes(music_explo_users=TWO, vault_music_navidrome_logins=LOGINS,
                           vault_music_explo_scan_password=SCAN_PW)

    # --- the Lidarr key

    def test_missing_lidarr_key_fails(self):
        self.assert_fails("no key", WELL_FORMED, vault_lidarr_api_key="")

    def test_malformed_lidarr_key_fails(self):
        self.assert_fails("upper case", WELL_FORMED, vault_lidarr_api_key=KEY.upper())
        self.assert_fails("too short", WELL_FORMED, vault_lidarr_api_key=KEY[:31])

    # --- the listener list

    def test_bad_listener_lists_fail(self):
        good = dict(vault_music_navidrome_logins=LOGINS, vault_music_explo_scan_password=SCAN_PW)
        cases = {
            "duplicate port": [{"name": "noah", "port": 7288}, {"name": "partner", "port": 7288}],
            "duplicate name": [{"name": "noah", "port": 7288}, {"name": "noah", "port": 7289}],
            "port of another app": [{"name": "noah", "port": 8686}],
            "port as a string": [{"name": "noah", "port": "7288"}],
            "privileged port": [{"name": "noah", "port": 80}],
            "no port": [{"name": "noah"}],
            "upper-case name": [{"name": "Noah", "port": 7288}],
            "name with a space": [{"name": "no ah", "port": 7288}],
        }
        for why, users in cases.items():
            with self.subTest(case=why):
                self.assert_fails(why, WELL_FORMED, music_explo_users=users, **good)

    def test_names_whose_keys_clash_with_shared_keys_fail(self):
        # `ui` would write EXPLO_UI_PASSWORD, `scan` EXPLO_SCAN_PASSWORD: the shared Explo secrets in media.env.j2.
        for name in ("ui", "scan"):
            with self.subTest(name=name):
                logins = {name: {"username": "user-aaaa", "password": "pwpw-one-one"}}
                self.assert_fails(name, WELL_FORMED, music_explo_users=[{"name": name, "port": 7288}],
                                  vault_music_navidrome_logins=logins, vault_music_explo_scan_password=SCAN_PW)

    def test_ports_of_other_roles_fail(self):
        # The dashboard (8085), Radicale (5232) and wol-relay (9999) listen on the host too.
        for port in (8085, 5232, 9999):
            with self.subTest(port=port):
                self.assert_fails(str(port), WELL_FORMED, music_explo_users=[{"name": "noah", "port": port}],
                                  vault_music_navidrome_logins=LOGINS, vault_music_explo_scan_password=SCAN_PW)

    def test_a_string_is_not_a_listener_list(self):
        self.assert_fails("string", WELL_FORMED, music_explo_users="noah")

    # --- Explo secrets

    def test_listener_without_a_login_fails(self):
        self.assert_fails("no login for partner", LOGIN, music_explo_users=TWO,
                          vault_music_navidrome_logins={"noah": LOGINS["noah"]}, vault_music_explo_scan_password=SCAN_PW)

    def test_listener_without_any_logins_fails(self):
        self.assert_fails("no logins at all", LOGIN, music_explo_users=TWO[:1], vault_music_explo_scan_password=SCAN_PW)

    def test_missing_scan_password_fails(self):
        self.assert_fails("no scan password", SECRETS, music_explo_users=TWO, vault_music_navidrome_logins=LOGINS)

    def test_quotes_or_whitespace_in_a_secret_fail(self):
        bad = {"noah": {"username": "user-aaaa", "password": "fake pw"}}
        self.assert_fails("space in a password", LOGIN, music_explo_users=TWO[:1], vault_music_navidrome_logins=bad,
                          vault_music_explo_scan_password=SCAN_PW)
        self.assert_fails("quote in the scan password", SECRETS, music_explo_users=TWO[:1],
                          vault_music_navidrome_logins=LOGINS, vault_music_explo_scan_password="fake'scan")


if __name__ == "__main__":
    unittest.main()
