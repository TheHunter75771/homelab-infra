# movie-request

A small HTTP service that lets a phone Shortcut search for a movie and request it in Jellyseerr (or Seerr,
same API) without logging in. docs/CONTRACTS.md §19. Python stdlib only.

It runs on loopback behind `tailscale serve`. Serve stamps the caller's Tailscale login on each request
(`Tailscale-User-Login`). The service maps that login to a Jellyseerr user and makes every Jellyseerr call as
that user (`X-Api-Key` plus `X-API-User`), so Jellyseerr's own permissions, auto-approve and quotas apply.
Role `movie_request` deploys it.

```
movie-request [--config PATH]        serve (default /etc/homelab-movie-request/config.json, or $MOVIE_REQUEST_CONFIG)
movie-request --check-config PATH    validate a settings file: exit 0, or 2 with a one-line reason
```

## Settings
JSON with exactly these keys (`config.example.json` has placeholders):

| Key | Rule |
|---|---|
| `seerr_url` | `http://` on a loopback address with an explicit port, e.g. `http://127.0.0.1:5055` |
| `seerr_api_key` | 16 to 256 characters of `A-Z a-z 0-9 + / = _ -` |
| `listen_host`, `listen_port` | a loopback address, and a port from 0 to 65535 (0: any free port, for tests; the role's preflight requires 1024 or above) |
| `users` | 1 to 50 `{login, seerr_user_id, name}`: unique logins (case doesn't matter), Jellyseerr ids 1 to 9,999,999, names of 1 to 40 characters |

Errors name the key, never the value. A JSON syntax error names only the line.

## API
Every `/api/` call needs the header `X-Movie-Request: 1`. A call carrying `Origin`, or a cross-site
`Sec-Fetch-Site`, is refused, so a web page can't make a browser call it. Replies are
`{"ok": bool, "message": "..."}` plus the fields below. `message` is always one of the service's own sentences,
never Jellyseerr's text.

| Call | Reply |
|---|---|
| `GET /healthz` | 200 `ok`, or 503 with why. No identity needed |
| `GET /api/whoami` | 200 with `name`, or 403 |
| `GET /api/search?q=<title>` | 200 with `count`, `choices` (label to TMDB id, at most 8, numbered so they stay in order) and `results` |
| `POST /api/request` `{"tmdbId": 603}` | 201 requested (`status` `approved` or `pending`), 200 already in Jellyfin or already requested, 403 blocked, quota or not allowed, 502 if Jellyseerr can't look the movie up (Jellyseerr answers 500 for an id TMDB doesn't know) |

Other answers:
- 429 with `Retry-After`: over 30 searches per 10 minutes, or 10 requests per hour, per person.
- 502: Jellyseerr is down or refused the call. That includes Jellyseerr's CSRF Protection, which refuses every POST without a CSRF token; it gets its own sentence naming the setting.
- 400, 405, 411, 413 or 415: a malformed call.

## Tests
```
python3 -m unittest discover -s apps/movie-request/tests -t apps/movie-request -v
```
- **Fake Jellyseerr:** `tests/helpers.py` starts a real HTTP server that copies Jellyseerr's auth rules. A
  valid key with no `X-API-User` acts as user 1. An unknown user id gets 403 `{"error": ...}`.
- **Coverage:** every request path is tested against it, and so is the HTTP surface (marker header, browser
  refusal, body limits, methods, headers).
- **Proxies:** the client ignores proxy environment variables and never follows redirects. The tests pass
  with proxy variables set.
