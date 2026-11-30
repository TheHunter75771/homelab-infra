# Proposal: CONTRACTS §11.8 Account requests (Builder D, 2026-11-30)

Proposed text for the Lead to merge into `docs/CONTRACTS.md` after §11.7. It describes the dashboard side as built
on branch `account-requests`. The request site (a Cloudflare Worker) and its pickup page live in another repo; this
repo names them only as "the request site" and uses placeholder hosts.

---

### 11.8 Account requests (Lead contract v1 C1/C3, 2026-11-30)

Friends ask for a streaming account on the request site. The dashboard pulls the requests (no open port at home),
pushes a notification for each new one, and the owner approves or denies it on the **Requests** screen. Approving
creates the Jellyfin user locally and sends its password to the friend's private pickup link, sealed so only that
link can open it.

#### 11.8.1 Settings (module D)
- `settings.json` gains `integrations.requestsUrl` (an `https://` origin, no credentials, path, query or fragment)
  and `integrations.requestsToken` (the site's admin token, 8–256 printable characters). Both are stored like the
  Jellyfin key: the file stays 0600, the token is never returned (GET shows `integrations.requests:
  {configured, last4, url}`), and it is registered with the redactor, so it never reaches a log line.
- **No built-in address.** This repo is public, so the site's real host name is entered in Settings. The feature is
  off (`state: off`, no calls) until both fields are set.
- **Tailnet only:** a PUT whose `integrations` touches `requestsUrl` or `requestsToken` is 403 for `remote`, so
  nobody outside the tailnet can point the bearer token at another host. **A new address clears the stored token**
  (it must be entered again; a token in the same PUT is that re-entry).
- The sign-in address sent inside the ticket is derived: `https://watch.<site host>/watch`, with a leading `www.`
  dropped from the host first. Settings shows it under the address field, so a wrong host is visible.

#### 11.8.2 Poller
- Every 60 s: `GET <requestsUrl>/api/admin/requests` with `Authorization: Bearer <token>`. Timeout 10 s, body cap
  1 MiB, no redirects. Failures back off (120 s, 240 s, … capped at 15 min) and reset on success or on a settings
  change. A failure never stops the process. The last good list is kept.
- States: `off | pending | ok | error | unauthorized` (401/403: "The request site refused the token. Check it in
  Settings.").
- Every field from the site is untrusted. Rows with an unknown `state` or an id outside `^[A-Za-z0-9_-]{16,64}$`
  are dropped. Text loses control, zero-width and bidi-override characters and is capped: name 60 (empty →
  "Someone"), contact 100, username must pass the username rule (else `null`). `pubKey` must be a raw 65-byte
  uncompressed P-256 point (else `null`, and approving says why). `pickedUp` is the pickup time or null. The web
  renders every field as text only.
- **Store** `<state_dir>/requests/` (0700; every file 0600, atomic writes): `state.json` (the last list, the ids
  already pushed, the last good poll), `jobs/<id>.json` (step log), `jobs/<id>.password` (see 11.8.3).
- **Push:** a pending id seen for the first time is marked "pushed" in `state.json` **before** the push is sent,
  then one push: title "New account request", body "<name> wants a streaming account.", tag
  `account-request-<id>`, url `/#requests`. **At most 3 such pushes per poll;** more new ids in one poll get one
  summary push ("1 new account request" / "N new account requests", tag `account-requests`). At most 200 rows
  are kept per poll: every pending row first, then the newest answered rows. The pushed-ids list keeps at most 1000
  entries; over that the oldest go first, but never an id the site still lists. So a restart never pushes it again (at most once). It is not a drill, so
  rehearsal mode doesn't change it. The service worker treats `#requests` as `#/requests` when it reuses a window.
- When the site lists a request as approved while a local job still waits for its POST answer (the answer was
  lost), the job is marked done and its password file deleted. A password file of any answered request is deleted.

#### 11.8.3 Approve (idempotent job)
Steps, recorded per request id: `username-checked → user-created(userId) → policy-set →
jellyseerr-imported | jellyseerr-failed (only when "can request titles") → sealed → posted`. One job runs at a time
(409 `busy`). A retry resumes after the last finished step, also after a restart.
1. **username-checked:** `^[a-z0-9._-]{2,32}$` after trim + lowercase; free in `GET /Users` (case-insensitive).
   The options are resolved here (11.8.4). A 20-character password from the alphabet
   `ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789` (`crypto.randomInt`, shown in groups of 4 with `-`) is
   written to `jobs/<id>.password` (0600) **before** the user exists.
2. **user-created:** the ids of every Jellyfin user right before the POST are saved in the job
   (`existingUserIds`) with `creating: true`, then `POST /Users/New {Name, Password}`. Only a definite refusal
   (400, 401, 403, 404, 409, 422) clears `creating`: nothing was made, and the name is checked again next time.
   Everything else is unclear and keeps `creating`: any 5xx (Jellyfin makes the user and can then fail setting
   its password; a proxy answers 502/504), 408, no answer, or a 2xx without a usable id. **An unclear create is
   settled in the same run:** the job lists `/Users` again (3 tries over about 5 s).
   - A same-name user whose id is **not** in `existingUserIds`, that never signed in and is not an administrator,
     is ours: it is adopted at once (its password set to the stored one with `POST /Users/{id}/Password`, its id in
     the step log as `user-created {userId, adopted: true, when: "same-run"}`), and the job goes on.
   - Jellyfin answers and there is no such user: nothing was made; `creating` is cleared and the error returned
     (any other user with that name: 409 `username-taken`).
   - Jellyfin can't be reached at all: `creating` stays, `uncertainAt` records the time, and the error is 502
     `jellyfin-uncertain`: "Jellyfin was unreachable during creation; check Users for "<name>" before retrying."
     The job view carries `uncertain: {at, message}` and the Requests screen shows it. A later retry adopts only
     under the same rule (not in the snapshot, never signed in, not an admin), refuses any other same-name user
     (409), and creates the user when there is none. Never a second user. **Never a second user.** Once a user exists (or
   `creating` is set) the username and options are fixed: a retry with another name gets 409 `username-locked`, and
   a retry body may be `{}`.
3. **policy-set:** `GET /Users/{id}`, then `POST /Users/{id}/Policy` with that user's **current** policy and only
   these fields changed: `IsAdministrator=false`, `EnableRemoteControlOfOtherUsers=false`,
   `EnableContentDeletion=false`, `EnableContentDeletionFromFolders=[]`, `EnableAllFolders`, `EnabledFolders`,
   `RemoteClientBitrateLimit` (0 = no cap), `MaxActiveSessions`, `EnableContentDownloading`.
4. **Jellyseerr** (only with "can request titles"): `POST /api/v1/user/import-from-jellyfin
   {jellyfinUserIds:[id]}` with the Jellyseerr key from Settings. A failure (or no key) is recorded as
   `jellyseerr-failed` with the reason, shown in the UI, and the job **continues**: the Jellyfin user is never
   rolled back.
5. **sealed:** per C1 (11.8.5) with `{username, password, server}`. The access line is built here, e.g.
   "Movies and Shows · up to 1080p · up to 2 screens · can request titles" (the last part only when the Jellyseerr
   login was made). It always passes the Worker's rules: control, zero-width, bidi and line-separator characters
   and `<` `>` are removed (library names included), spaces collapsed, 1–200 characters. If the password file is missing, a new password is set on the
   user first.
6. **posted:** `POST <requestsUrl>/api/admin/requests/<id>/approve {sealed, access}`. A 409 whose body (or, without
   one, the site's list) says `approved`/`picked_up` counts as success (an earlier POST went through); any other
   state is 409 `answered`, and the message says the Jellyfin user was made. On success the password file is
   deleted, the ciphertext dropped from the job, and the local row marked approved.

Errors come back as `{error, code, job}`: the message names the service and where the job stopped, and ends with
"Retry picks up from there." when a retry will help. Codes: `username-invalid`, `invalid`, `username-taken`,
`username-locked`, `answered`, `busy`, `off`, `jellyfin-key`, `bad-key`, `jellyfin-unreachable`, `jellyfin-error`, `jellyfin-uncertain`,
`jellyfin-unauthorized`, `worker-unreachable`, `worker-error`, `worker-unauthorized`.

#### 11.8.4 Presets
| | Libraries | Max quality | Screens | Downloads | Can request |
|---|---|---|---|---|---|
| Family | all (`EnableAllFolders`) | no cap | 4 | on | on |
| Friend | named Movies and Shows (case-insensitive; also Movie/Film(s), TV Shows/TV/Series) | 1080p = 20 000 000 | 2 | off | on |
| Custom | `libraries[]` (Jellyfin ids from `/Library/VirtualFolders`) or `allLibraries: true` | `maxBitrate` null or 500 000–1 000 000 000 (UI: no cap, 1080p, 720p = 8 000 000) | 1–10 | as sent | as sent |

Family and Friend are fixed by the server (client fields are ignored). Friend with no matching library is a 400.
`allLibraries` is an addition to C3's body: it is the form's "All libraries, and new ones automatically".

#### 11.8.5 Sealing (C1, unchanged)
Node `crypto.webcrypto`: ephemeral P-256 key pair; ECDH with the friend's raw public key, 256 bits; HKDF-SHA-256
(salt 32 zero bytes, info UTF-8 `homebknet-ticket-v1`) → AES-256-GCM key; 12-byte random IV; additional data = the
UTF-8 request id. `sealed = {v:1, epk, iv, ct}`, all base64url without padding (`epk` the raw 65-byte ephemeral
key, `ct` ciphertext plus the 16-byte tag). A test opens it with WebCrypto the way the pickup page does (JWK private
key, same HKDF/AES-GCM/AAD), and checks that another id or key can't.

#### 11.8.6 Deny
`{note?}`: text, control characters removed, at most 200 characters (400 beyond). `POST .../deny` with `{note}` or
`{}`. A 409 whose body says `denied` counts as success (a lost answer); any other state is 409 `answered`. If an
earlier approval already made the Jellyfin user, the deny still goes through and returns a `warning` naming that
user; its password file is deleted.

#### 11.8.7 HTTP API (module D)
| Method | Path | |
|---|---|---|
| GET | `/api/requests` | the list, pending first (newest first), then answered (latest answer first); each row with `canAnswer` and its `job` view (`status: started\|running\|failed\|done`, `steps`, `error`, `jellyseerr`, `access`, `username`, `userCreated`); never `pubKey`, the password or the ciphertext |
| GET | `/api/requests/libraries` | `{libraries:[{id,name,type}]}` (cached 60 s) |
| GET | `/api/requests/username?name=` | `{username, valid, available: bool\|null, message}` (users cached 5 s) |
| POST | `/api/requests/:id/approve` | 11.8.3; **tailnet-only** (403 remote) |
| POST | `/api/requests/:id/deny` | 11.8.6; **tailnet-only** (403 remote) |

The two GET helpers are additions to C3, needed for the library checkboxes and the live username check. Every
existing guard applies (X-Homelab on writes, Sec-Fetch-Site on all `/api/*`, the 8 KB body cap, JSON only).
**Summary addition:** `requests: {enabled, state, message, since, pending, answered, lock}`: counts and the
poller's state only. Names and contacts stay out of the summary, which the service worker keeps for the offline
screen. `lock` is "Only available on the tailnet" for remote.

#### 11.8.8 Web (module G)
- **Requests** screen at `#/requests` (a push opens `/#requests`), `#/requests/<id>` for one request. Desktop: the
  sidebar entry "Requests" with a pending-count badge, list and detail side by side. Phone: under **More** (with the
  badge, also on the More tab), list then detail with a back button; the header shows the requester's name.
- List: pending first with "wants “<username>”" or "no username given" and a "Waiting" chip; then "Answered" with
  "Approved · picked up", "Approved · not picked up yet" or "Denied". Every status is a word plus an icon.
- Detail: name, sent time, contact; username field with a debounced live check ("Available in Jellyfin" / "Taken in
  Jellyfin" / the rule); Access level Family / Friend / Custom (radio group) filling the fields, and editing a field
  switches to Custom; library checkboxes plus "All libraries, and new ones automatically"; max quality (No cap,
  1080p, 720p); screens at once (1–10); Downloads and Can request titles switches. "Approve and create account",
  "Deny with a note" (note field with a 200-character count). Progress while approving; a stopped approval shows
  the server's message, the finished steps and "Retry approval" (the name is then locked).
- Settings: an "Account requests" card with the site address and the admin token (write-only, "set · ends abcd").
- 44 px targets on touch, visible keyboard focus, reduced motion respected; all request text rendered as text.
- Tests: unit tests for the presets, form reducer, approve body, blockers, labels, routes and store; DOM tests of
  the screen on phone and desktop against the fake API (approve, Custom body, stop and retry, deny with a note,
  HTML-looking names and contacts stay text, remote locks); the smoke test renders `#/requests` in every scenario.

#### 11.8.9 Ownership
| Module | Owns in 11.8 |
|---|---|
| D server | `src/requests/` (`seal.js`, `policy.js`, `clients.js`, `store.js`, `service.js`), the settings fields, the routes, the summary part, `test/requests.test.js`, `test/helpers/requests.js` |
| G web | `js/requests.js`, `js/screens/requests.js`, the nav/More entries and badge, the Settings card, the service worker's `#requests` mapping, `test/requests.test.mjs` |
| H host | nothing new: the store lives under the existing `state_dir`, and the server only makes outbound HTTPS calls |
| Lead | this section; the request site (another repo) |
