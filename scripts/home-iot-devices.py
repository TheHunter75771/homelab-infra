#!/usr/bin/env python3
"""Put the room's bulbs and plug into the ai-box vault for role home_iot.

No cloud (docs/runbooks/home-iot.md, "Plug over HomeKit"): pair a HomeKit plug such as the Tapo P306 with the manager.
Run on the gaming tower, on the same network as the plug. Needs Node 22 and the Home-AI checkout beside this one:

    python3 scripts/home-iot-devices.py plug          # asks for the plug's address and its HomeKit setup code
    python3 scripts/home-iot-devices.py plug-remove   # the plug forgets the manager again

Add a bulb that runs our own software (Home-AI firmware/feit-bulb), or change its address:

    python3 scripts/home-iot-devices.py bulb path/to/secrets.yaml   # the file the bulb's software was built with

Give any saved device another name on the Devices page and for voice. Its id stays:

    python3 scripts/home-iot-devices.py rename "Room bulb 1" "Central Light 1"

With Tuya's cloud (stock Feit firmware), after pairing the bulbs in Smart Life and linking the Smart Life account to a
Tuya cloud project (same runbook, "Bulbs and plug"):

    python3 -m venv ~/.cache/tinytuya && ~/.cache/tinytuya/bin/pip install tinytuya==1.22.0
    ~/.cache/tinytuya/bin/python scripts/home-iot-devices.py

That asks for the Tuya project's ID and secret, reads each bulb's local key from Tuya's cloud, finds the bulbs on the
network, asks for the plug's address and the TP-Link login, and writes one encrypted file:
inventory/host_vars/ai-box/vault_devices.yml (git-ignored). Keys and passwords are never printed or stored
unencrypted. Run it again after re-pairing a bulb; it keeps the web sign-in token and a HomeKit plug.
"""
import base64
import getpass
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
VAULT = REPO / "inventory/host_vars/ai-box/vault_devices.yml"
HOME_AI = Path(os.environ.get("HOME_AI_DIR") or REPO.parent / "Home-AI")
VERSIONS = ("3.1", "3.2", "3.3", "3.4", "3.5")


def slug(name, taken):
    """Device id as the manager wants it: [a-z0-9-], unique."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:28] or "device"
    if len(base) < 3:
        base = f"dev-{base}"
    out, n = base, 2
    while out in taken:
        out, n = f"{base}-{n}", n + 1
    taken.add(out)
    return out


def schema_for(mapping):
    """bulb-v2 uses data points 20 and up, bulb-v1 uses 1 to 5, a plug has a switch and no brightness."""
    ids = {str(k) for k in (mapping or {})}
    if "20" in ids or not ids:
        return "bulb-v2"
    return "bulb-v1" if ids & {"2", "3", "5"} else "plug"


def valid_ip(text):
    try:
        return str(ipaddress.IPv4Address(text.strip()))
    except ValueError:
        return None


def ask_ip(prompt):
    while True:
        ip = valid_ip(input(prompt))
        if ip:
            return ip
        print("  That is not an IPv4 address.")


def tuya_entries(cloud_devices, found, taken, ask=ask_ip):
    """One manager entry per cloud device. `found` is the network scan, keyed by device id."""
    out = []
    for dev in cloud_devices:
        hit = found.get(dev["id"], {})
        ip = hit.get("ip") or ask(f"  {dev['name']} was not found by the scan. Its IP address (Smart Life, Device Information): ")
        version = str(hit.get("version") or "3.3")
        schema = schema_for(dev.get("mapping"))
        out.append({
            "id": slug(dev["name"], taken), "name": dev["name"], "driver": "tuya",
            "kind": "plug" if schema == "plug" else "bulb", "room": "room",
            "tuya": {"device_id": dev["id"], "local_key": dev["key"], "ip": ip,
                     "version": version if version in VERSIONS else "3.3", "schema": schema},
        })
    return out


def vault_command():
    """The checkout's own .venv first (as the other runbooks use it), then PATH."""
    local = REPO / ".venv/bin/ansible-vault"
    return str(local) if local.exists() else shutil.which("ansible-vault")


def vault(args, text=None):
    done = subprocess.run([vault_command(), *args], input=text, text=True, capture_output=True, cwd=REPO, check=False)
    if done.returncode != 0:
        sys.exit(f"ansible-vault failed: {done.stderr.strip()}")
    return done.stdout


def existing():
    """The current file's values. It is written as JSON, which is also YAML."""
    return json.loads(vault(["view", str(VAULT)])) if VAULT.exists() else {}


def token_in_main_vault():
    """True when vault.yml sets home_iot_web_token by hand. This file loads later and would override it."""
    main_vault = VAULT.with_name("vault.yml")
    return main_vault.exists() and re.search(r"^home_iot_web_token:", vault(["view", str(main_vault)]), re.M) is not None


def save(values):
    """Encrypt from stdin, so the plain text never touches the disk, then swap the file in."""
    cipher = vault(["encrypt", "--output", "-"], json.dumps(values, indent=2) + "\n")
    if not cipher.startswith("$ANSIBLE_VAULT;"):
        sys.exit("ansible-vault did not return an encrypted file; nothing was written.")
    tmp = VAULT.with_name(f".{VAULT.name}.new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(cipher)
    os.replace(tmp, VAULT)


def check_checkout():
    if not VAULT.parent.is_dir():
        sys.exit(f"{VAULT.parent} does not exist. Run this from the checkout that deploys ai-box.")
    if not vault_command():
        sys.exit("ansible-vault was not found. Activate the environment that has Ansible, then run this again.")


def pair_tool(args, text):
    """Home-AI's tools/homekit-pair.ts. Its messages go to the screen; its output holds keys and stays in memory."""
    done = subprocess.run(["node", "tools/homekit-pair.ts", *args], input=text, text=True, stdout=subprocess.PIPE,
                          cwd=HOME_AI / "iot-manager", check=False)
    if done.returncode != 0:
        sys.exit("Nothing was saved.")
    return done.stdout


def prepare_pair_tool():
    manager = HOME_AI / "iot-manager"
    if not (manager / "tools/homekit-pair.ts").exists():
        sys.exit(f"{manager} has no tools/homekit-pair.ts. Update the Home-AI checkout, or set HOME_AI_DIR.")
    if not shutil.which("node"):
        sys.exit("node was not found. Install Node 22.18 or newer, then run this again.")
    if not (manager / "node_modules/hap-controller").is_dir():
        print("Installing the manager's libraries (once)...")
        if subprocess.run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=manager, check=False,
                          stdout=subprocess.DEVNULL).returncode != 0:
            sys.exit("npm ci failed; nothing was changed.")


def split_homekit(values):
    """The saved devices as (HomeKit ones, all others)."""
    devices = values.get("home_iot_devices") or []
    return [d for d in devices if d["driver"] == "homekit"], [d for d in devices if d["driver"] != "homekit"]


def taken_ids(devices):
    return {d["id"] for d in devices} | {p["id"] for d in devices for p in d.get("homekit", {}).get("parts", [])}


def add_homekit_plug():
    check_checkout()
    prepare_pair_tool()
    old = existing()
    plugs, _ = split_homekit(old)
    own_token = not token_in_main_vault()
    vault(["encrypt", "--output", "-"], "check\n")  # a vault problem must show up before the plug is paired, not after

    print("Unplug the plug and plug it back in first: pairing closes 10 minutes after power-on.")
    name = input("  Plug name (Room plug): ").strip() or "Room plug"
    ip = ask_ip("  Plug IP address (Tapo app, plug settings, Device Info): ")
    if any(d["homekit"]["ip"] == ip for d in plugs):
        sys.exit("A plug at that address is already saved. Run this with plug-remove first to pair it again.")
    code = getpass.getpass("  HomeKit setup code (hidden, 8 digits): ")
    print("Pairing (up to a minute)...")
    homekit = json.loads(pair_tool(["pair", ip], code))

    try:
        taken = taken_ids(old.get("home_iot_devices") or [])
        entry = {"id": slug(name, taken), "name": name, "driver": "homekit", "room": "room", "homekit": homekit}
        for part in homekit["parts"]:
            part["id"] = slug(part["name"], taken)
        values = dict(old)
        values["home_iot_devices"] = [*(old.get("home_iot_devices") or []), entry]
        if own_token:
            values["home_iot_web_token"] = old.get("home_iot_web_token") or secrets.token_urlsafe(24)
        save(values)
    except BaseException:
        # Keys that were not saved would lock the plug to nobody.
        print("Could not save the pairing, so the plug is being released again.")
        pair_tool(["remove"], json.dumps(homekit))
        raise
    print(f"\nSaved {name}, encrypted, in {VAULT.name}. It has {len(homekit['parts'])} parts:")
    for part in homekit["parts"]:
        print(f"  {part['id']}: {part['name']} ({part['kind']}{', dimmable' if part.get('brightness') else ''})")
    print("Give it a fixed address in the router, then deploy playbooks/home-iot.yml.")


def remove_homekit_plug():
    check_checkout()
    prepare_pair_tool()
    old = existing()
    plugs, others = split_homekit(old)
    if not plugs:
        sys.exit("No HomeKit plug is saved.")
    for plug in list(plugs):
        if input(f"Release {plug['name']} from the manager? [y/N] ").strip().lower() not in ("y", "yes"):
            continue
        pair_tool(["remove"], json.dumps(plug["homekit"]))
        plugs.remove(plug)
        save({**old, "home_iot_devices": [*others, *plugs]})
        print(f"{plug['name']} is free to pair again. Deploy playbooks/home-iot.yml so the manager drops it too.")


def web_password(text):
    """The bulb's web password from ESPHome's secrets.yaml, without needing a YAML library."""
    hit = re.search(r"""^bulb_web_password:[ \t]*(?:"([^"\\]+)"|'([^']+)'|([^\s"'#]+))[ \t]*(?:#.*)?$""", text, re.M)
    return next(g for g in hit.groups() if g) if hit else None


def light_answers(ip, password, port=80):
    """None when the bulb accepts the password and shows its light, otherwise what went wrong."""
    login = base64.b64encode(f"manager:{password}".encode()).decode()
    ask = urllib.request.Request(f"http://{ip}:{port}/light/Light", headers={"Authorization": f"Basic {login}"})
    try:
        # No proxy: the bulb is on this network, and its password must stay here.
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(ask, timeout=5) as res:
            return None if "state" in json.load(res) else "it answered, but not like our light"
    except urllib.error.HTTPError as err:
        return "it refused the password" if err.code == 401 else f"it answered HTTP {err.code}"
    except (OSError, ValueError) as err:
        return str(getattr(err, "reason", err))


def with_bulb(devices, name, host, ip, password):
    """The device list with this bulb added, or updated in place when a saved bulb has the same name or ESPHome name."""
    if any(d["driver"] == "esphome" and d["esphome"]["ip"] == ip and d["name"] != name
           and d["esphome"].get("host") != host for d in devices):
        sys.exit("Another bulb is saved with that address. Check the address.")
    settings = {"ip": ip, "host": host, "password": password}
    for i, d in enumerate(devices):
        if d["driver"] == "esphome" and (d["name"] == name or d["esphome"].get("host") == host):
            return [*devices[:i], {**d, "name": name, "esphome": {**d["esphome"], **settings}}, *devices[i + 1:]]
    return [*devices, {"id": slug(name, taken_ids(devices)), "name": name, "driver": "esphome", "kind": "bulb",
                       "room": "room", "esphome": settings}]


def add_bulb(secrets_file):
    check_checkout()
    path = Path(secrets_file).expanduser()
    password = web_password(path.read_text(encoding="utf-8")) if path.is_file() else None
    if not password:
        sys.exit(f"No bulb_web_password in {path}.")
    old = existing()
    own_token = not token_in_main_vault()
    name = input("  Bulb name (Room bulb 1): ").strip() or "Room bulb 1"
    host = input(f"  Name it was built with ({slug(name, set())}): ").strip() or slug(name, set())
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", host):
        sys.exit("That is not an ESPHome name, such as room-bulb-1.")
    ip = ask_ip("  Bulb IP address: ")
    problem = light_answers(ip, password)
    if problem:
        sys.exit(f"The bulb did not answer as expected: {problem}. Nothing was saved.")
    values = {**old, "home_iot_devices": with_bulb(old.get("home_iot_devices") or [], name, host, ip, password)}
    if own_token:
        values["home_iot_web_token"] = old.get("home_iot_web_token") or secrets.token_urlsafe(24)
    save(values)
    print(f"Saved {name}, encrypted, in {VAULT.name}. Deploy playbooks/home-iot.yml to load it.")


def renamed(devices, old, new):
    """The device list with one name changed. A HomeKit plug's parts have names of their own."""
    named = [*devices, *(p for d in devices for p in d.get("homekit", {}).get("parts", []))]
    hits = [d for d in named if d["name"] == old]
    if len(hits) != 1:
        sys.exit(f'{len(hits)} devices are named "{old}"; it must be exactly one. Nothing was changed.')
    if not new.strip() or any(d["name"].lower() == new.lower() for d in named if d is not hits[0]):
        sys.exit(f'"{new}" is empty or already in use. Nothing was changed.')
    hits[0]["name"] = new
    return devices


def rename(old, new):
    check_checkout()
    values = existing()
    save({**values, "home_iot_devices": renamed(values.get("home_iot_devices") or [], old, new)})
    print(f"{old} is now {new}. Deploy playbooks/home-iot.yml to show it.")


def main():
    import tinytuya

    check_checkout()
    old = existing()
    own_token = not token_in_main_vault()

    print("Tuya cloud project (iot.tuya.com, your project, Overview):")
    region = input("  Data center [us = Western America, us-e = Eastern America] (us): ").strip() or "us"
    cloud = tinytuya.Cloud(apiRegion=region, apiKey=input("  Access ID: ").strip(),
                           apiSecret=getpass.getpass("  Access Secret (hidden): ").strip())
    if cloud.error:
        sys.exit(f"Tuya refused the login: {cloud.error.get('Payload') or cloud.error.get('Error')}")
    devices = cloud.getdevices(include_map=True)
    if not isinstance(devices, list) or not devices:
        sys.exit("Tuya returned no devices. Check that the Smart Life account is linked to this project, that the "
                 "data center is right, and that IoT Core is subscribed under Service API.")
    if any(not d.get("key") for d in devices):
        sys.exit("Tuya returned a device without its local key. Check the IoT Core subscription, then run this again.")
    print(f"  Found {len(devices)}: {', '.join(d['name'] for d in devices)}")

    print("Looking for them on this network (about 20 seconds)...")
    found = tinytuya.deviceScan(verbose=False, poll=False, byID=True) or {}
    plugs, others = split_homekit(old)
    kept = [*plugs, *(d for d in others if d["driver"] == "esphome")]
    taken = taken_ids(kept)
    entries = tuya_entries(devices, found, taken)

    values = {}
    if own_token:
        values["home_iot_web_token"] = old.get("home_iot_web_token") or secrets.token_urlsafe(24)
    if not plugs and input("Add a Tapo plug with its TP-Link login? [Y/n] ").strip().lower() not in ("n", "no"):
        name = input("  Plug name (Room plug): ").strip() or "Room plug"
        ip = ask_ip("  Plug IP address (Tapo app, plug settings, Device Info): ")
        entries.append({"id": slug(name, taken), "name": name, "driver": "tapo", "kind": "plug", "room": "room",
                        "tapo": {"ip": ip}})
        values["home_iot_tapo_email"] = input("  TP-Link account email: ").strip()
        values["home_iot_tapo_password"] = getpass.getpass("  TP-Link password (hidden): ")
    values["home_iot_devices"] = [*entries, *kept]

    save(values)
    print(f"\nSaved {len(entries)} devices, encrypted, in {VAULT.relative_to(REPO)}:")
    for e in entries:
        print(f"  {e['id']}: {e['name']} ({e['kind']})")
    print("Give each one a fixed address in the router. To see the sign-in token for the web page:")
    print(f"  ansible-vault view {(VAULT if own_token else VAULT.with_name('vault.yml')).relative_to(REPO)} | grep web_token")


COMMANDS = {(): main, ("plug",): add_homekit_plug, ("plug-remove",): remove_homekit_plug}

if __name__ == "__main__":
    if sys.argv[1:2] == ["bulb"] and len(sys.argv) == 3:
        add_bulb(sys.argv[2])
    elif sys.argv[1:2] == ["rename"] and len(sys.argv) == 4:
        rename(sys.argv[2], sys.argv[3])
    elif tuple(sys.argv[1:]) in COMMANDS:
        COMMANDS[tuple(sys.argv[1:])]()
    else:
        sys.exit("usage: home-iot-devices.py [plug | plug-remove | bulb SECRETS_FILE | rename OLD NEW]")
