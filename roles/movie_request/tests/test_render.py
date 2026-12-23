"""Render every template with the role defaults, the committed group_vars and placeholder host vars, and check
them against docs/CONTRACTS.md §19: the config is exactly what the app loads, the unit carries the contract's
directives and the dashboard's full hardening set, the guard file replaces only its own table and lets only root
reach the port, the serve handler and the tailnet policy agree with the role, and the tasks keep their promises
(no_log on every use of the API key, the listen address pinned, the code installed from the app's real tree).

    python3 -m unittest discover -s roles/movie_request/tests -v
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import request_render as rr

APP_KEYS = {"seerr_url", "seerr_api_key", "listen_host", "listen_port", "users"}


def app_config_module():
    """The app's own loader (module MR owns both the app and this role)."""
    if str(rr.APP) not in sys.path:
        sys.path.insert(0, str(rr.APP))
    from movie_request import config

    return config


class Rendered(unittest.TestCase):
    def setUp(self) -> None:
        rr.require_tools()
        self.vars = rr.load_vars()

    # --- defaults --------------------------------------------------------------------------------------
    def test_defaults(self) -> None:
        v = self.vars
        self.assertEqual((v["movie_request_listen_host"], v["movie_request_port"]), ("127.0.0.1", 5056))
        self.assertEqual(v["movie_request_user"], "movreq")
        self.assertEqual(v["movie_request_seerr_url"], "http://127.0.0.1:5055")
        self.assertEqual(v["movie_request_app_dir"], "/opt/homelab-movie-request")
        self.assertEqual(v["movie_request_config_file"], "/etc/homelab-movie-request/config.json")
        self.assertEqual(v["movie_request_guard_file"], "/etc/homelab-movie-request/guard.nft")
        self.assertEqual(v["movie_request_healthz_url"], "http://127.0.0.1:5056/healthz")
        self.assertEqual(v["movie_request_ip_allow"], ["localhost", "172.16.0.0/12"])
        self.assertEqual(v["movie_request_seerr_api_key"], rr.API_KEY, "group_vars map it from the vault")
        defaults = rr.yaml.safe_load((rr.ROLE / "defaults/main.yml").read_text())
        self.assertEqual(defaults["movie_request_users"], [], "the people are host_vars")
        self.assertEqual(defaults["movie_request_seerr_api_key"], "", "the key is in the vault")

    def test_the_ip_allow_follows_role_docker(self) -> None:
        with_docker = rr.load_vars(extra_files=(rr.REPO / "roles/docker/defaults/main.yml",))
        self.assertEqual(with_docker["movie_request_ip_allow"][1], with_docker["docker_address_pools_container"])

    def test_without_the_vault_entry_the_key_is_empty(self) -> None:
        v = rr.load_vars()
        del rr.HOST_VARS["vault_movie_request_seerr_api_key"]
        try:
            self.assertEqual(rr.load_vars()["movie_request_seerr_api_key"], "")
        finally:
            rr.HOST_VARS["vault_movie_request_seerr_api_key"] = v["movie_request_seerr_api_key"]

    # --- config ----------------------------------------------------------------------------------------
    def test_the_config_is_what_the_app_loads(self) -> None:
        raw = json.loads(rr.render("config.json.j2", self.vars))
        self.assertEqual(set(raw), APP_KEYS)
        self.assertEqual(raw["seerr_api_key"], rr.API_KEY)
        self.assertEqual((raw["seerr_url"], raw["listen_host"], raw["listen_port"]),
                         ("http://127.0.0.1:5055", "127.0.0.1", 5056))
        self.assertEqual(raw["users"], [
            {"login": "alice@example.com", "seerr_user_id": 1, "name": "Alice"},
            {"login": "bob@example.com", "seerr_user_id": 3, "name": "Bob"},
        ])
        cfg = app_config_module().validate(raw)
        self.assertEqual(cfg.person("BOB@example.com").seerr_user_id, 3)

    def test_the_example_config_has_the_same_keys(self) -> None:
        example = json.loads((rr.APP / "config.example.json").read_text())
        self.assertEqual(set(example), APP_KEYS)

    # --- unit ------------------------------------------------------------------------------------------
    def unit(self, overrides: dict | None = None) -> str:
        return rr.render("homelab-movie-request.service.j2", rr.load_vars(overrides) if overrides else self.vars)

    def test_the_service_unit(self) -> None:
        text = self.unit()
        d = rr.directives(text)
        expect = {
            "Type": ["exec"],
            "User": ["movreq"],
            "Group": ["movreq"],
            "ExecStart": [("/usr/bin/python3 -I -B /opt/homelab-movie-request/movie-request "
                           "--config /etc/homelab-movie-request/config.json")],
            "Restart": ["always"],
            "RestartSec": ["5s"],
            "RestartMode": ["direct"],
            "StartLimitIntervalSec": ["0"],
            "After": ["network.target homelab-movie-request-guard.service"],
            "Requires": ["homelab-movie-request-guard.service"],
            "IPAddressDeny": ["any"],
            "IPAddressAllow": ["localhost 172.16.0.0/12"],
            "MemoryMax": ["96M"],
            "MemoryDenyWriteExecute": ["yes"],
            "UMask": ["0077"],
            "WantedBy": ["multi-user.target"],
        }
        for key, value in expect.items():
            with self.subTest(directive=key):
                self.assertEqual(d.get(key), value)
        self.assertIn("\nStartLimitIntervalSec=0\n", rr.section(text, "Unit"))
        self.assertIn("\nRequires=homelab-movie-request-guard.service\n", rr.section(text, "Unit"))
        for key in ("ReadWritePaths", "OnFailure", "Environment", "EnvironmentFile", "StateDirectory"):
            self.assertNotIn(key, d)
        self.assertNotIn(rr.API_KEY, text)

    def test_never_ordered_on_docker_or_the_gate(self) -> None:
        d = rr.directives(self.unit())
        for key in ("After", "Before", "Requires", "Wants", "BindsTo", "Requisite", "PartOf"):
            for value in d.get(key, []):
                with self.subTest(directive=key):
                    self.assertNotRegex(value, r"docker|bootgate")

    def test_the_dashboards_full_hardening_set(self) -> None:
        dash = (rr.REPO / "roles/dashboard/templates/homelab-dashboard.service.j2").read_text()
        block = dash.split("# Hardening", 1)[1].split("[Install]", 1)[0]
        dash_dirs = rr.directives(block)
        self.assertGreater(len(dash_dirs), 20, "the dashboard's hardening block moved; update this test")
        mine = rr.directives(self.unit())
        for key, values in dash_dirs.items():
            if key == "ReadWritePaths":  # the dashboard's own data dirs; this service writes nothing
                continue
            with self.subTest(directive=key):
                self.assertEqual(mine.get(key), values)

    def test_the_same_sandbox_as_calendar_view(self) -> None:
        view = rr.directives((rr.REPO / "roles/calendar_view/templates/homelab-calendar-view.service.j2").read_text())
        mine = rr.directives(self.unit())
        differ = {"Description", "Documentation", "After", "Wants", "Requires", "User", "Group", "ExecStart",
                  "SyslogIdentifier", "MemoryMax", "TasksMax", "IPAddressAllow"}
        for key in sorted(set(view) | set(mine)):
            if key in differ:
                continue
            with self.subTest(directive=key):
                self.assertEqual(mine.get(key), view.get(key))

    # --- guard -----------------------------------------------------------------------------------------
    def guard(self, overrides: dict | None = None) -> str:
        return rr.render("guard.nft.j2", rr.load_vars(overrides) if overrides else self.vars)

    def test_the_guard_replaces_only_its_own_table(self) -> None:
        text = self.guard()
        rules = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual(rules, [
            "table inet movie_request_guard",
            "delete table inet movie_request_guard",
            "table inet movie_request_guard {",
            "chain output {",
            "type filter hook output priority filter; policy accept;",
            "ip daddr 127.0.0.1 tcp dport 5056 meta skuid != 0 counter reject with tcp reset",
            "}",
            "}",
        ])
        self.assertNotRegex(text, r"(?m)^\s*flush\b")

    def test_the_guard_follows_the_port(self) -> None:
        self.assertIn("tcp dport 5099 meta skuid != 0", self.guard({"movie_request_port": 5099}))

    @unittest.skipUnless(shutil.which("nft") and shutil.which("unshare"), "nft and unshare not installed")
    def test_the_guard_parses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guard.nft"
            path.write_text(self.guard())
            # A private user + network namespace: nft -c checks the file and changes nothing anywhere.
            probe = subprocess.run(["unshare", "-rn", "true"], capture_output=True, timeout=30)
            if probe.returncode != 0:
                self.skipTest("unprivileged namespaces aren't available here")
            done = subprocess.run(["unshare", "-rn", "nft", "-c", "-f", str(path)], capture_output=True, text=True,
                                  timeout=30)
            self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_guard_unit(self) -> None:
        text = rr.render("homelab-movie-request-guard.service.j2", self.vars)
        d = rr.directives(text)
        self.assertEqual(d["Type"], ["oneshot"])
        self.assertEqual(d["RemainAfterExit"], ["yes"])
        self.assertEqual(d["ExecStart"], ["/usr/sbin/nft -f /etc/homelab-movie-request/guard.nft"])
        self.assertEqual(d["ExecReload"], ["/usr/sbin/nft -f /etc/homelab-movie-request/guard.nft"])
        self.assertEqual(d["Before"], ["homelab-movie-request.service"])
        self.assertEqual(d["After"], ["nftables.service"])
        self.assertEqual(d["CapabilityBoundingSet"], ["CAP_NET_ADMIN"])
        mc = rr.directives((rr.REPO / "roles/mission_control/templates/mission-control-guard.service.j2").read_text())
        for key in ("NoNewPrivileges", "ProtectSystem", "ProtectHome", "PrivateTmp", "PrivateDevices",
                    "RestrictAddressFamilies", "SystemCallArchitectures", "WantedBy"):
            with self.subTest(directive=key):
                self.assertEqual(d.get(key), mc.get(key), "the same sandbox as Mission Control's guard unit")

    # --- exposure: tailscale serve and the tailnet policy ----------------------------------------------
    def test_the_serve_handler(self) -> None:
        serve = rr.yaml.safe_load((rr.REPO / "roles/tailscale_serve/defaults/main.yml").read_text())
        mine = [h for h in serve["tailscale_serve_handlers"] if h["port"] == 8448]
        self.assertEqual(mine, [{"port": 8448, "mount": "/", "backend": "http://127.0.0.1:5056"}])

    def test_the_policy_lets_household_and_nobody_tagged_in(self) -> None:
        text = (rr.REPO / "tailscale/policy.example.hujson").read_text()
        household = next(line for line in text.splitlines() if '"src": ["group:household"]' in line)
        self.assertIn('"tcp:8448"', household)
        for tag in ("tag:edge", "tag:kiosk"):
            block = text.split(f'"src": "{tag}"', 1)[1].split("}", 1)[0]
            with self.subTest(tag=tag):
                self.assertIn("tag:server:8448", block.split('"deny"', 1)[1])

    def test_site_runs_it_after_stacks_and_before_serve(self) -> None:
        roles = [r["role"] for r in rr.yaml.safe_load((rr.REPO / "playbooks/site.yml").read_text())[0]["roles"]]
        self.assertLess(roles.index("stacks"), roles.index("movie_request"))
        self.assertLess(roles.index("movie_request"), roles.index("tailscale_serve"))


# --- no_log guard ---------------------------------------------------------------------------------------
SECRET_ROOTS = {"movie_request_seerr_api_key", "vault_movie_request_seerr_api_key"}
# Derived from the key, but a yes/no only: the preflight's assert reads it.
BOOL_ONLY = {"movie_request_api_key_ok"}
RAW_EXPRESSION_KEYS = {"when", "that", "until", "failed_when", "changed_when", "var"}


def role_tasks() -> list[tuple[str, dict]]:
    """Every task of the role (tasks/ and handlers/, blocks flattened) as (name, task)."""
    def walk(items):
        for task in items or []:
            yield task
            for key in ("block", "rescue", "always"):
                yield from walk(task.get(key))

    return [(t.get("name", "?"), t) for d in ("tasks", "handlers") for path in sorted((rr.ROLE / d).glob("*.yml"))
            for t in walk(rr.yaml.safe_load(path.read_text()))]


def expressions(value, key: str = "") -> list[str]:
    if isinstance(value, dict):
        return [e for k, v in value.items() for e in expressions(v, k)]
    if isinstance(value, list):
        return [e for v in value for e in expressions(v, key)]
    if not isinstance(value, str):
        return []
    if key in RAW_EXPRESSION_KEYS:
        return [value]
    return re.findall(r"\{\{.*?\}\}|\{%.*?%\}", value, re.DOTALL)


def uses(task: dict, names: set[str]) -> bool:
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, sorted(names))) + r")\b")
    return any(pattern.search(e) for e in expressions(task))


def template_uses_secret(task: dict) -> bool:
    args = task.get("ansible.builtin.template") or {}
    src = args.get("src")
    return bool(src) and any(name in (rr.TEMPLATES / src).read_text() for name in SECRET_ROOTS)


def tasks_touching_secrets(tasks):
    secret = set(SECRET_ROOTS)
    while True:
        derived = set(secret)
        for _, task in tasks:
            if uses(task, secret) or template_uses_secret(task):
                derived |= {task["register"]} if "register" in task else set()
                derived |= set(task.get("vars") or {})
                facts = task.get("ansible.builtin.set_fact") or task.get("set_fact") or {}
                derived |= {k for k in facts if k != "cacheable"} - BOOL_ONLY
        if derived == secret:
            return [(name, task) for name, task in tasks
                    if uses(task, secret) or template_uses_secret(task) or set(task.get("vars") or {}) & secret]
        secret = derived


def no_log_violations(tasks) -> list[str]:
    return [name for name, task in tasks_touching_secrets(tasks) if task.get("no_log") is not True]


class Static(unittest.TestCase):
    """The tasks (PyYAML only)."""

    def setUp(self) -> None:
        if rr.yaml is None:
            rr.require_tools()

    def test_every_task_that_touches_the_key_has_no_log(self) -> None:
        tasks = role_tasks()
        self.assertEqual(no_log_violations(tasks), [])
        touching = sorted(name for name, _ in tasks_touching_secrets(tasks))
        self.assertEqual(touching, ["Config | settings (root:movreq 0640, with the Jellyseerr API key)",
                                    "Preflight | the Jellyseerr API key looks right (value never printed)"],
                         "review this list if it changed")

    def test_the_no_log_guard_catches_every_form(self) -> None:
        planted = [
            ("plain", {"name": "plain", "ansible.builtin.debug": {"msg": "{{ movie_request_seerr_api_key }}"}}),
            ("in a condition", {"name": "in a condition", "ansible.builtin.debug": {"msg": "x"},
                                "when": "movie_request_seerr_api_key | length > 3"}),
            ("derive", {"name": "derive", "no_log": True,
                        "ansible.builtin.set_fact": {"key_copy": "{{ movie_request_seerr_api_key }}"}}),
            ("intermediate", {"name": "intermediate", "ansible.builtin.debug": {"msg": "{{ key_copy }}"}}),
            ("a template", {"name": "a template", "ansible.builtin.template": {"src": "config.json.j2", "dest": "/x"}}),
            ("a mention", {"name": "a mention", "ansible.builtin.fail": {"msg": "Set the key in the vault"}}),
        ]
        self.assertEqual(no_log_violations(planted), ["plain", "in a condition", "intermediate", "a template"])

    def test_the_derived_yes_no_is_a_yes_no(self) -> None:
        for name, task in role_tasks():
            facts = task.get("ansible.builtin.set_fact") or {}
            for var in BOOL_ONLY & set(facts):
                with self.subTest(var):
                    self.assertIs(task.get("no_log"), True)
                    self.assertRegex(facts[var].strip(), r"is match\('\^\[A-Za-z0-9\+/=_-\]\{16,256\}\$'\) \}\}$")

    def test_the_preflight_pins_the_listen_address(self) -> None:
        first = rr.load_tasks("preflight.yml")[0]["ansible.builtin.assert"]
        self.assertIn("movie_request_listen_host == '127.0.0.1'", first["that"])
        self.assertIn("must be exactly 127.0.0.1", first["fail_msg"])

    def test_the_main_import_order(self) -> None:
        names = [t["ansible.builtin.import_tasks"] for t in rr.load_tasks("main.yml")]
        self.assertEqual(names, ["preflight.yml", "user.yml", "install.yml", "config.yml", "guard.yml", "service.yml"])

    def test_the_installed_tree_is_the_apps(self) -> None:
        defaults = rr.yaml.safe_load((rr.ROLE / "defaults/main.yml").read_text())
        launcher = rr.APP / defaults["movie_request_launcher"]
        self.assertTrue(launcher.is_file() and launcher.stat().st_mode & 0o111, "the launcher is executable")
        self.assertTrue((rr.APP / defaults["movie_request_package"] / "__main__.py").is_file())

    def test_the_config_task(self) -> None:
        task = next(t for t in rr.load_tasks("config.yml") if "ansible.builtin.template" in t)
        args = task["ansible.builtin.template"]
        self.assertIs(task["no_log"], True)
        self.assertEqual((args["owner"], args["group"], args["mode"]),
                         ("{{ movie_request_root_owner }}", "{{ movie_request_user }}", "0640"))
        self.assertEqual(args["validate"], "{{ movie_request_python }} -I -B {{ movie_request_app_dir }}/"
                                           "{{ movie_request_launcher }} --check-config %s")

    def test_the_guard_file_is_validated(self) -> None:
        task = next(t for t in rr.load_tasks("guard.yml")
                    if t.get("ansible.builtin.template", {}).get("src") == "guard.nft.j2")
        self.assertEqual(task["ansible.builtin.template"]["validate"], "{{ movie_request_nft }} -c -f %s")

    def test_tailscale_is_checked_before_the_guard_is_written(self) -> None:
        """Before 1.98, tailscaled's LocalAPI dial connected to loopback as root for any local user (§19.4)."""
        tasks = rr.load_tasks("guard.yml")
        modules = [next(k for k in t if k.startswith("ansible.builtin.")) for t in tasks]
        self.assertEqual(modules[:3], ["ansible.builtin.command", "ansible.builtin.assert", "ansible.builtin.template"])
        self.assertEqual(tasks[0]["ansible.builtin.command"]["argv"], ["tailscale", "version"])
        self.assertIs(tasks[0]["check_mode"], False)
        that = " ".join(tasks[1]["ansible.builtin.assert"]["that"])
        self.assertIn("is version(movie_request_tailscale_min, '>=')", that)
        defaults = rr.yaml.safe_load((rr.ROLE / "defaults/main.yml").read_text())
        self.assertEqual(defaults["movie_request_tailscale_min"], "1.98.0")

    def test_the_health_check(self) -> None:
        tasks = rr.load_tasks("service.yml")
        probe = next(t for t in tasks if "ansible.builtin.uri" in t)
        self.assertEqual(probe["ansible.builtin.uri"]["url"], "{{ movie_request_healthz_url }}")
        self.assertEqual((probe["until"], probe["retries"], probe["when"]),
                         ("movie_request_healthz.status == 200", 10, "not ansible_check_mode"))
        check = tasks[tasks.index(probe) + 1]
        self.assertIn("!= 'seerr refused the api key'", " ".join(check["ansible.builtin.assert"]["that"]))

    def test_handler_names_are_unique_in_the_repo(self) -> None:
        mine = {h["name"] for h in rr.yaml.safe_load((rr.ROLE / "handlers/main.yml").read_text())}
        for path in sorted((rr.REPO / "roles").glob("*/handlers/main.yml")):
            if path.parent.parent == rr.ROLE:
                continue
            others = {h.get("name") for h in rr.yaml.safe_load(path.read_text()) or []}
            with self.subTest(role=path.parent.parent.name):
                self.assertEqual(mine & others, set())


if __name__ == "__main__":
    unittest.main()
