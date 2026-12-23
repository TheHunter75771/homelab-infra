"""Settings: /etc/homelab-movie-request/config.json (role movie_request renders it, root:movreq 0640).

Every key is required and no other key is accepted:
  seerr_url      Jellyseerr (or Seerr, same API): http on a loopback IP literal with an explicit port
  seerr_api_key  its API key (Settings > General): never logged, never on the command line, never in an error
  listen_host    loopback IP literal to serve on (tailscale serve proxies to it)
  listen_port    port to serve on (0: any free port, for tests)
  users          [{login, seerr_user_id, name}], 1 to 50: who may request, by Tailscale login

`login` is the person's Tailscale login exactly as `tailscale serve` sends it in Tailscale-User-Login (an email
address, or a name@github / name@passkey style login), compared without regard to case. `seerr_user_id` is the
number in that person's Jellyseerr profile address (/users/<id>); their requests are filed as that user, with
that user's permissions, auto-approve setting and quotas. `name` is only used in replies and the log.

Only the standard library here, so `movie-request --check-config` (the role's validate step) needs nothing else.
"""

from __future__ import annotations

import ipaddress
import json
import re
import urllib.parse
from dataclasses import dataclass, field

DEFAULT_PATH = "/etc/homelab-movie-request/config.json"
ENV_VAR = "MOVIE_REQUEST_CONFIG"

KEYS = ("seerr_url", "seerr_api_key", "listen_host", "listen_port", "users")
USER_KEYS = ("login", "seerr_user_id", "name")
# A Tailscale login: something@something, no spaces or control characters, at most 254 characters.
LOGIN_RE = re.compile(r"[^\s@\x00-\x1f\x7f]{1,128}@[^\s@\x00-\x1f\x7f]{1,125}")
# Jellyseerr's key is base64 text (server/lib/settings: Buffer.from(`${Date.now()}${randomUUID()}`)).
API_KEY_RE = re.compile(r"[A-Za-z0-9+/=_-]{16,256}")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]")
MAX_USERS = 50
MAX_NAME = 40
MAX_SEERR_ID = 9_999_999  # seven digits, as the role's preflight checks


class ConfigError(ValueError):
    """A bad setting. The message names the key, and never holds the API key."""


@dataclass(frozen=True)
class Person:
    login: str  # as configured; matched case-insensitively
    seerr_user_id: int
    name: str


@dataclass(frozen=True)
class Config:
    seerr_url: str
    seerr_api_key: str = field(repr=False)
    listen_host: str = "127.0.0.1"
    listen_port: int = 0
    users: tuple[Person, ...] = ()

    def person(self, login: str) -> Person | None:
        key = login.casefold()
        return next((p for p in self.users if p.login.casefold() == key), None)


def _int(raw, key: str, low: int, high: int) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool) or not low <= raw <= high:
        raise ConfigError(f"{key} must be an integer from {low} to {high}")
    return raw


def _loopback(raw, key: str) -> str:
    if not isinstance(raw, str):
        raise ConfigError(f"{key} must be a loopback IP address")
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        raise ConfigError(f"{key} must be an IP literal, not a name") from None
    if not ip.is_loopback:
        raise ConfigError(f"{key} must be a loopback address")
    return str(ip)


def _seerr_url(raw) -> str:
    if not isinstance(raw, str):
        raise ConfigError("seerr_url must be a string")
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme != "http" or parts.username or parts.password or parts.query or parts.fragment \
            or parts.path not in ("", "/") or not parts.hostname:
        raise ConfigError("seerr_url must be http://<loopback address>:<port>, with no path or credentials")
    _loopback(parts.hostname, "seerr_url's host")
    try:
        port = parts.port
    except ValueError:
        raise ConfigError("seerr_url has a bad port") from None
    if port is None:
        raise ConfigError("seerr_url needs an explicit port")
    return f"http://{parts.netloc}"


def _users(raw) -> tuple[Person, ...]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_USERS:
        raise ConfigError(f"users must be a list of 1 to {MAX_USERS} people")
    out: list[Person] = []
    for i, entry in enumerate(raw):
        where = f"users[{i}]"
        if not isinstance(entry, dict) or set(entry) != set(USER_KEYS):
            raise ConfigError(f"{where} must have exactly the keys {', '.join(USER_KEYS)}")
        login, name = entry["login"], entry["name"]
        if not isinstance(login, str) or len(login) > 254 or not LOGIN_RE.fullmatch(login):
            raise ConfigError(f"{where}.login must be a Tailscale login such as someone@example.com")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME or CONTROL_RE.search(name):
            raise ConfigError(f"{where}.name must be text of 1 to {MAX_NAME} characters")
        seerr_id = _int(entry["seerr_user_id"], f"{where}.seerr_user_id", 1, MAX_SEERR_ID)
        out.append(Person(login, seerr_id, name.strip()))
    if len({p.login.casefold() for p in out}) != len(out):
        raise ConfigError("users lists the same login twice")
    return tuple(out)


def validate(raw) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("the config must be a JSON object")
    missing = [k for k in KEYS if k not in raw]
    extra = sorted(set(raw) - set(KEYS))
    if missing or extra:
        raise ConfigError("config keys: " + "; ".join(
            part for part in (f"missing {', '.join(missing)}" if missing else "",
                              f"unknown {', '.join(extra)}" if extra else "") if part))
    key = raw["seerr_api_key"]
    if not isinstance(key, str) or not API_KEY_RE.fullmatch(key):
        raise ConfigError("seerr_api_key must be the Jellyseerr API key (Settings > General): 16 to 256 "
                          "characters of A-Z a-z 0-9 + / = _ -")
    return Config(
        seerr_url=_seerr_url(raw["seerr_url"]),
        seerr_api_key=key,
        listen_host=_loopback(raw["listen_host"], "listen_host"),
        listen_port=_int(raw["listen_port"], "listen_port", 0, 65535),
        users=_users(raw["users"]),
    )


def load(path: str) -> Config:
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise ConfigError(f"can't read {path}: {e.strerror}") from None
    try:
        raw = json.loads(text)
    except ValueError as e:
        # Only the position: the parser's message can quote the text around it (the API key).
        raise ConfigError(f"{path} isn't valid JSON (line {getattr(e, 'lineno', '?')})") from None
    return validate(raw)
