#!/usr/bin/env python3
"""Tests for the music stack in templates/media-compose.yaml.j2 and templates/media.env.j2 (docs/CONTRACTS.md §16).

The real templates are rendered the way the template module does (trim_blocks), with the role's defaults and the
image pins from versions.yml, then parsed as YAML (merge keys resolved, as compose does). They prove:
  - lidarr and navidrome render with their memory limits, restart policy, watch label and healthcheck;
  - every new publish is on 127.0.0.1 only (the only non-loopback publish in the file stays Jellyfin's LAN port);
  - Navidrome's music mount is read-only (and its data mount is not), it runs as mediasvc:media;
  - no Explo service when music_explo_users is empty, one per listener otherwise, on distinct loopback ports;
  - no secret value is ever in compose.yaml: secrets are ${VAR:?} references, and every reference is defined
    in the rendered .env (so `docker compose config` resolves them);
  - adding listeners changes nothing but the Explo services.

  python3 -m unittest discover -s roles/stacks/tests -v    # needs PyYAML and Jinja2
"""
import pathlib
import re
import unittest

import jinja2
import yaml

ROLE = pathlib.Path(__file__).resolve().parents[1]
REPO = ROLE.parents[1]
DEFAULTS = ROLE / "defaults/main.yml"
COMPOSE = ROLE / "templates/media-compose.yaml.j2"
ENV = ROLE / "templates/media.env.j2"
VERSIONS = REPO / "inventory/group_vars/all/versions.yml"

EXISTING = ["jellyfin", "sonarr", "radarr", "prowlarr", "sabnzbd", "jellyseerr"]
MUSIC = ["lidarr", "navidrome"]
TWO_LISTENERS = [{"name": "noah", "port": 7288}, {"name": "partner", "port": 7289}]
LAN_IP = "192.0.2.10"   # documentation range, a stand-in for host_vars lan_ip

# Fake secrets, distinctive enough that any leak into compose.yaml is found by a plain substring search.
SECRETS = {
    "lidarr_api_key": "0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f",
    "music_explo_ui_password": "uiuiuiuiuiuiuiuiui",
    "music_explo_scan_password": "scanscanscanscan",
    "music_navidrome_logins": {
        "noah": {"username": "user-aaaa", "password": "pwpw-noah-noah"},
        "partner": {"username": "user-bbbb", "password": "pwpw-partner-partner"},
    },
}
SECRET_VALUES = [
    SECRETS["lidarr_api_key"], SECRETS["music_explo_ui_password"], SECRETS["music_explo_scan_password"],
    *[v for login in SECRETS["music_navidrome_logins"].values() for v in login.values()],
]
REF = re.compile(r"\$\{([A-Z0-9_]+):\?[^}]*\}")


def env():
    return jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True, keep_trailing_newline=True)


def variables(listeners):
    defaults = yaml.safe_load(DEFAULTS.read_text())
    images = yaml.safe_load(VERSIONS.read_text())["images"]
    return {
        **SECRETS,
        "ansible_managed": "Ansible managed",
        "stacks_host_pins": {"images": {key: images[key] for key in defaults["stacks_media_apps"]}},
        "stacks_mem_limits": defaults["stacks_mem_limits"],
        "stacks_public_network": defaults["stacks_public_network"],
        "stacks_explo_ui_user": defaults["stacks_explo_ui_user"],
        "stacks_explo_scan_user": defaults["stacks_explo_scan_user"],
        "stacks_lidarr_root_folder_name": defaults["stacks_lidarr_root_folder_name"],
        "music_explo_users": listeners,
        "mediasvc_uid": 1001,
        "media_gid": 1002,
        "timezone": "Etc/UTC",
        "media_mount": "/media",
        "homelab_data_dir": "/srv/homelab/data",
        "homelab_incomplete_dir": "/srv/homelab/downloads-incomplete",
        "stacks_render_gid": "993",
        "lan_ip": LAN_IP,
    }


def render(path, listeners):
    return env().from_string(path.read_text()).render(variables(listeners))


def parse_env(text):
    out = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        out[key] = value
    return out


class MusicCompose(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.defaults = yaml.safe_load(DEFAULTS.read_text())
        cls.images = yaml.safe_load(VERSIONS.read_text())["images"]
        cls.text0 = render(COMPOSE, [])
        cls.text2 = render(COMPOSE, TWO_LISTENERS)
        cls.doc0 = yaml.safe_load(cls.text0)
        cls.doc2 = yaml.safe_load(cls.text2)

    def svc(self, name, doc=None):
        return (doc or self.doc2)["services"][name]

    # --- which services

    def test_no_explo_without_listeners(self):
        self.assertEqual(list(self.doc0["services"]), EXISTING + MUSIC)
        self.assertEqual(self.defaults["music_explo_users"], [], "listeners must be opt-in (empty by default)")

    def test_one_explo_per_listener(self):
        self.assertEqual(list(self.doc2["services"]), EXISTING + MUSIC + ["explo-noah", "explo-partner"])

    def test_listeners_change_only_the_explo_services(self):
        for name in EXISTING + MUSIC:
            with self.subTest(service=name):
                self.assertEqual(self.doc0["services"][name], self.doc2["services"][name])
        self.assertEqual(self.doc0["networks"], self.doc2["networks"])

    def test_rendered_cleanly(self):
        for text in (self.text0, self.text2):
            self.assertNotIn("{{", text)
            self.assertNotIn("{%", text)
            self.assertNotIn("\n\n\n", text)

    # --- common rules for the new services

    def new_services(self):
        return {n: s for n, s in self.doc2["services"].items() if n not in EXISTING}

    def test_new_services_follow_the_stack_rules(self):
        limits = self.defaults["stacks_mem_limits"]
        for name, svc in self.new_services().items():
            with self.subTest(service=name):
                key = "explo" if name.startswith("explo-") else name
                self.assertEqual(svc["mem_limit"], limits[key])
                self.assertEqual(svc["restart"], "unless-stopped")
                self.assertEqual(svc["labels"], {"homelab.watch": "true"})
                self.assertEqual(svc["security_opt"], ["no-new-privileges:true"])
                self.assertEqual(svc["container_name"], name)
                self.assertIn("test", svc["healthcheck"])
                self.assertNotIn("network_mode", svc)
                self.assertNotIn("networks", svc, "the music apps join only the media project's own network")

    def test_images_are_the_pinned_ones(self):
        expect = {"lidarr": "lidarr", "navidrome": "navidrome", "explo-noah": "explo", "explo-partner": "explo"}
        for name, key in expect.items():
            with self.subTest(service=name):
                self.assertEqual(self.svc(name)["image"], self.images[key])
                self.assertRegex(self.images[key], r"^[a-z0-9./-]+:[A-Za-z0-9_.-]+@sha256:[0-9a-f]{64}$")

    def test_new_memory_limits(self):
        limits = self.defaults["stacks_mem_limits"]
        self.assertEqual((limits["lidarr"], limits["navidrome"], limits["explo"]), ("1g", "512m", "256m"))

    # --- publishes

    def test_new_publishes_are_loopback_only(self):
        expect = {
            "lidarr": ["127.0.0.1:8686:8686"],
            "navidrome": ["127.0.0.1:4533:4533"],
            "explo-noah": ["127.0.0.1:7288:7288"],
            "explo-partner": ["127.0.0.1:7289:7288"],
        }
        for name, ports in expect.items():
            with self.subTest(service=name):
                self.assertEqual(self.svc(name)["ports"], ports)

    def test_only_jellyfin_publishes_beyond_loopback(self):
        for name, svc in self.doc2["services"].items():
            for port in svc.get("ports", []):
                with self.subTest(service=name, port=port):
                    if port.startswith("127.0.0.1:"):
                        continue
                    self.assertEqual((name, port), ("jellyfin", f"{LAN_IP}:8096:8096"))

    def test_explo_host_ports_are_distinct(self):
        ports = [self.svc(f"explo-{u['name']}")["ports"][0].split(":")[1] for u in TWO_LISTENERS]
        self.assertEqual(ports, ["7288", "7289"])

    # --- mounts and users

    def test_navidrome_music_mount_is_read_only(self):
        vols = self.svc("navidrome")["volumes"]
        music = [v for v in vols if isinstance(v, dict) and v["target"] == "/music"]
        self.assertEqual(len(music), 1)
        self.assertEqual(music[0]["source"], "/media/music")
        self.assertIs(music[0]["read_only"], True)
        self.assertEqual(music[0]["bind"]["propagation"], "rslave")
        self.assertIn("/srv/homelab/data/navidrome:/data", vols)   # short syntax: read-write
        self.assertNotIn("/media:", " ".join(v for v in vols if isinstance(v, str)), "never the whole drive")

    def test_lidarr_sees_the_drive_read_write(self):
        vols = self.svc("lidarr")["volumes"]
        self.assertIn("/srv/homelab/data/lidarr:/config", vols)
        media = [v for v in vols if isinstance(v, dict)]
        self.assertEqual(media, [{"type": "bind", "source": "/media", "target": "/data", "bind": {"propagation": "rslave"}}])

    def test_explo_mounts_its_own_settings_and_config_only(self):
        for u in TWO_LISTENERS:
            with self.subTest(listener=u["name"]):
                base = f"/srv/homelab/data/explo-{u['name']}"
                self.assertEqual(self.svc(f"explo-{u['name']}")["volumes"],
                                 [f"{base}/.env:/opt/explo/.env", f"{base}/config:/opt/explo/config"])

    def test_who_runs_as_whom(self):
        nd = self.svc("navidrome")
        self.assertEqual(nd["user"], "1001:1002")
        self.assertNotIn("PUID", nd["environment"])
        lidarr = self.svc("lidarr")["environment"]
        self.assertEqual((lidarr["PUID"], lidarr["PGID"]), ("1001", "1002"))
        self.assertNotIn("user", self.svc("lidarr"))
        for u in TWO_LISTENERS:
            explo = self.svc(f"explo-{u['name']}")
            self.assertNotIn("user", explo, "Explo starts as root (cron) and drops to PUID/PGID itself")
            self.assertEqual((explo["environment"]["PUID"], explo["environment"]["PGID"]), ("1001", "1002"))

    # --- environment

    def test_lidarr_environment(self):
        e = self.svc("lidarr")["environment"]
        self.assertEqual(e["LIDARR__SERVER__URLBASE"], "/lidarr")
        self.assertRegex(e["LIDARR__AUTH__APIKEY"], r"^\$\{LIDARR_API_KEY:\?[^}]*\}$")
        self.assertEqual(e["UMASK"], "002")

    def test_lidarr_health_path_uses_the_url_base(self):
        self.assertIn("http://localhost:8686/lidarr/ping", self.svc("lidarr")["healthcheck"]["test"])

    def test_navidrome_environment(self):
        e = self.svc("navidrome")["environment"]
        self.assertEqual(e, {
            "TZ": "Etc/UTC", "ND_MUSICFOLDER": "/music", "ND_DATAFOLDER": "/data", "ND_SCANNER_SCHEDULE": "@every 1h",
            "ND_AUTOIMPORTPLAYLISTS": "true", "ND_ENABLESHARING": "false", "ND_ENABLEEXTERNALSERVICES": "false",
            "ND_LOGLEVEL": "info", "ND_BASEURL": "",
        })
        self.assertNotIn("ND_SCANSCHEDULE", e, "the old name is ignored by Navidrome 0.65")

    def test_explo_environment(self):
        for u in TWO_LISTENERS:
            with self.subTest(listener=u["name"]):
                e = self.svc(f"explo-{u['name']}")["environment"]
                prefix = "EXPLO_" + u["name"].upper()
                self.assertEqual(e["WEB_UI"], "true")
                self.assertEqual(e["EXPLO_SYSTEM"], "subsonic")
                self.assertEqual(e["SYSTEM_URL"], "http://navidrome:4533")
                self.assertEqual(e["DOWNLOAD_SERVICES"], "lidarr")
                self.assertEqual(e["LIDARR_URL"], "http://lidarr:8686/lidarr")
                self.assertEqual(e["LIDARR_ROOT_FOLDER"], "Music")
                self.assertEqual(e["LIDARR_MIGRATE_DOWNLOADS"], "false")
                # queued grabs must not be cancelled as "stalled" (2026-12-02: 38 of 82 were)
                self.assertGreaterEqual(int(e["LIDARR_STALL_DURATION"]), 120)
                self.assertGreater(int(e["LIDARR_MONITOR_MAX_DURATION"]), int(e["LIDARR_STALL_DURATION"]))
                self.assertGreaterEqual(int(e["LIDARR_MONITOR_INTERVAL"]), 2)
                self.assertEqual(e["ADMIN_SYSTEM_USERNAME"], "explo-scan")
                self.assertEqual(e["UI_USERNAME"], "explo")
                self.assertEqual(REF.fullmatch(e["SYSTEM_USERNAME"]).group(1), prefix + "_USERNAME")
                self.assertEqual(REF.fullmatch(e["SYSTEM_PASSWORD"]).group(1), prefix + "_PASSWORD")
                self.assertEqual(REF.fullmatch(e["ADMIN_SYSTEM_PASSWORD"]).group(1), "EXPLO_SCAN_PASSWORD")
                self.assertEqual(REF.fullmatch(e["UI_PASSWORD"]).group(1), "EXPLO_UI_PASSWORD")
                self.assertEqual(REF.fullmatch(e["LIDARR_API_KEY"]).group(1), "LIDARR_API_KEY")
                self.assertNotIn("CRON_SCHEDULE", e, "schedules belong to Explo's UI (its .env), not to compose")

    def test_explo_health_checks_web_and_cron(self):
        test = self.svc("explo-noah")["healthcheck"]["test"]
        self.assertEqual(test[0], "CMD-SHELL")
        self.assertIn("http://127.0.0.1:7288/api/ui/setup-status", test[1])
        self.assertIn("pgrep -x crond", test[1])

    # --- secrets

    def test_no_secret_values_in_compose(self):
        for text in (self.text0, self.text2):
            for value in SECRET_VALUES:
                self.assertNotIn(value, text)

    def test_every_secret_reference_is_defined_in_the_env_file(self):
        for listeners, text in (([], self.text0), (TWO_LISTENERS, self.text2)):
            with self.subTest(listeners=len(listeners)):
                defined = parse_env(render(ENV, listeners))
                self.assertEqual(set(REF.findall(text)), set(defined),
                                 "compose references exactly the keys the .env defines")
                # Every ${ in compose is a :? reference (an unset one would silently become empty).
                self.assertEqual(text.count("${"), len(REF.findall(text)))


class MediaEnvFile(unittest.TestCase):
    def test_without_listeners_only_the_lidarr_key(self):
        self.assertEqual(parse_env(render(ENV, [])), {"LIDARR_API_KEY": "'" + SECRETS["lidarr_api_key"] + "'"})

    def test_with_listeners(self):
        got = parse_env(render(ENV, TWO_LISTENERS))
        logins = SECRETS["music_navidrome_logins"]
        self.assertEqual(got, {
            "LIDARR_API_KEY": "'%s'" % SECRETS["lidarr_api_key"],
            "EXPLO_UI_PASSWORD": "'%s'" % SECRETS["music_explo_ui_password"],
            "EXPLO_SCAN_PASSWORD": "'%s'" % SECRETS["music_explo_scan_password"],
            "EXPLO_NOAH_USERNAME": "'%s'" % logins["noah"]["username"],
            "EXPLO_NOAH_PASSWORD": "'%s'" % logins["noah"]["password"],
            "EXPLO_PARTNER_USERNAME": "'%s'" % logins["partner"]["username"],
            "EXPLO_PARTNER_PASSWORD": "'%s'" % logins["partner"]["password"],
        })

    def test_dash_in_a_listener_name_becomes_underscore(self):
        listeners = [{"name": "guest-one", "port": 7290}]
        logins = {"guest-one": {"username": "u", "password": "p"}}
        text = env().from_string(ENV.read_text()).render({**variables(listeners), "music_navidrome_logins": logins})
        self.assertIn("EXPLO_GUEST_ONE_USERNAME='u'", text)
        compose = yaml.safe_load(render(COMPOSE, listeners))
        self.assertIn("explo-guest-one", compose["services"])
        self.assertIn("EXPLO_GUEST_ONE_PASSWORD", compose["services"]["explo-guest-one"]["environment"]["SYSTEM_PASSWORD"])


class ArrPreset(unittest.TestCase):
    """presets/arr-config.xml.j2: Lidarr's copy carries the vault API key; the other *arr presets are unchanged."""
    TEMPLATE = ROLE / "templates/presets/arr-config.xml.j2"

    def render(self, **v):
        return env().from_string(self.TEMPLATE.read_text()).render(v)

    def test_lidarr_preset_has_the_api_key(self):
        import xml.etree.ElementTree as ET
        root = ET.fromstring(self.render(item="lidarr", stacks_arr_api_key=SECRETS["lidarr_api_key"]))
        self.assertEqual(root.findtext("UrlBase"), "/lidarr")
        self.assertEqual(root.findtext("AuthenticationRequired"), "Enabled")
        self.assertEqual(root.findtext("ApiKey"), SECRETS["lidarr_api_key"])
        self.assertIsNone(root.find("AuthenticationMethod"))

    def test_other_presets_have_no_api_key(self):
        text = self.render(item="sonarr")
        self.assertNotIn("ApiKey", text)
        self.assertEqual(text, "<Config>\n  <UrlBase>/sonarr</UrlBase>\n  <AuthenticationRequired>Enabled</AuthenticationRequired>\n"
                               "  <LaunchBrowser>False</LaunchBrowser>\n  <AnalyticsEnabled>False</AnalyticsEnabled>\n</Config>\n")


class MusicDefaults(unittest.TestCase):
    def setUp(self):
        self.d = yaml.safe_load(DEFAULTS.read_text())

    def test_music_folders_on_the_drive(self):
        self.assertIn("music", self.d["stacks_media_dirs"])
        self.assertIn("downloads/complete/music", self.d["stacks_media_dirs"])
        # Same file system as the library: Lidarr moves finished downloads by rename, not copy.
        self.assertLess(self.d["stacks_media_dirs"].index("downloads/complete"),
                        self.d["stacks_media_dirs"].index("downloads/complete/music"))

    def test_app_dirs_for_lidarr_and_navidrome(self):
        dirs = {d["name"]: d for d in self.d["stacks_app_dirs"]}
        for name in ("lidarr", "navidrome", "navidrome/playlists-export"):
            with self.subTest(name=name):
                self.assertEqual((dirs[name]["owner"], dirs[name]["group"]), ("{{ mediasvc_uid }}", "{{ media_gid }}"))
        names = [d["name"] for d in self.d["stacks_app_dirs"]]
        self.assertLess(names.index("navidrome"), names.index("navidrome/playlists-export"))

    def test_host_pins_cover_the_music_images(self):
        for key in ("lidarr", "navidrome", "explo"):
            self.assertIn(key, self.d["stacks_media_apps"])

    def test_shared_env_keys_match_the_env_template(self):
        # Every key media.env.j2 writes that is not a listener's own EXPLO_<NAME>_USERNAME/_PASSWORD.
        keys = set(parse_env(render(ENV, TWO_LISTENERS)))
        own = {"EXPLO_%s_%s" % (u["name"].upper(), k) for u in TWO_LISTENERS for k in ("USERNAME", "PASSWORD")}
        self.assertEqual(keys - own, set(self.d["stacks_media_env_shared_keys"]))

    def test_reserved_ports_cover_the_other_host_services(self):
        for port in (8085, 5232, 9999):
            self.assertIn(port, self.d["stacks_host_reserved_ports"])

    def test_published_ports_list_matches_the_compose_file(self):
        doc = yaml.safe_load(render(COMPOSE, []))
        published = sorted({int(p.split(":")[-2]) for s in doc["services"].values() for p in s.get("ports", [])})
        self.assertEqual(published, sorted(self.d["stacks_media_published_ports"]))


if __name__ == "__main__":
    unittest.main()
