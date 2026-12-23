#!/usr/bin/env python3
"""Put the Feit bulbs and the Tapo plug into the ai-box vault for role home_iot.

Run on the gaming tower, on the same network as the devices, after pairing the bulbs in Smart Life and linking
the Smart Life account to a Tuya cloud project (docs/runbooks/home-iot.md, "Bulbs and plug"):

    python3 -m venv ~/.cache/tinytuya && ~/.cache/tinytuya/bin/pip install tinytuya==1.22.0
    ~/.cache/tinytuya/bin/python scripts/home-iot-devices.py

It asks for the Tuya project's ID and secret, reads each bulb's local key from Tuya's cloud, finds the bulbs on the
network, asks for the plug's address and the TP-Link login, and writes one encrypted file:
inventory/host_vars/ai-box/vault_devices.yml (git-ignored). Keys and passwords are never printed or stored
unencrypted. Run it again after re-pairing a bulb; it keeps the web sign-in token.
"""
import getpass
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
VAULT = REPO / "inventory/host_vars/ai-box/vault_devices.yml"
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


def main():
    import tinytuya

    if not VAULT.parent.is_dir():
        sys.exit(f"{VAULT.parent} does not exist. Run this from the checkout that deploys ai-box.")
    if not vault_command():
        sys.exit("ansible-vault was not found. Activate the environment that has Ansible, then run this again.")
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
    taken = set()
    entries = tuya_entries(devices, found, taken)

    values = {}
    if own_token:
        values["home_iot_web_token"] = old.get("home_iot_web_token") or secrets.token_urlsafe(24)
    if input("Add the Tapo plug too? [Y/n] ").strip().lower() not in ("n", "no"):
        name = input("  Plug name (Room plug): ").strip() or "Room plug"
        ip = ask_ip("  Plug IP address (Tapo app, plug settings, Device Info): ")
        entries.append({"id": slug(name, taken), "name": name, "driver": "tapo", "kind": "plug", "room": "room",
                        "tapo": {"ip": ip}})
        values["home_iot_tapo_email"] = input("  TP-Link account email: ").strip()
        values["home_iot_tapo_password"] = getpass.getpass("  TP-Link password (hidden): ")
    values["home_iot_devices"] = entries

    save(values)
    print(f"\nSaved {len(entries)} devices, encrypted, in {VAULT.relative_to(REPO)}:")
    for e in entries:
        print(f"  {e['id']}: {e['name']} ({e['kind']})")
    print("Give each one a fixed address in the router. To see the sign-in token for the web page:")
    print(f"  ansible-vault view {(VAULT if own_token else VAULT.with_name('vault.yml')).relative_to(REPO)} | grep web_token")


if __name__ == "__main__":
    main()
