# Movie requests from a phone, and watching together

Three things that come up together:
1. **Requesting a movie without logging in to Jellyseerr.** An iPhone Shortcut and the movie-request relay
   (CONTRACTS §19).
2. **Watching the same movie at the same time on two devices.** Jellyfin's built-in SyncPlay. Nothing to
   install on the server.
3. **Jellyseerr logging you out when you open it.** Checks to find out why.

`<node>` below is the media server's full tailnet name, as the Tailscale admin console shows it (it ends in
`.ts.net`). Don't commit it anywhere: it's an identifier.

## 1. Movie requests

### How it works
- **The Shortcut:** it asks for a title, shows the matches, and sends the one you pick to
  `https://<node>:8449`. It holds no password or key.
- **The relay:** it reads who you are from Tailscale (serve adds your Tailscale login to every request) and
  files the request in Jellyseerr as *your* Jellyseerr user. Your request permissions, auto-approve setting
  and quota apply, just as if you'd used the website.
- **Who can use it:** only logins listed in `movie_request_users` (host_vars). Anyone else on the tailnet gets
  "isn't set up for movie requests yet". Tagged devices (the server itself, the wall screen) can't use it.

### One-time setup (owner)
1. **API key.** Copy Jellyseerr's key (Jellyseerr > Settings > General > API Key). Add it to the vault:
   ```
   .venv/bin/ansible-vault edit inventory/group_vars/media_servers/vault.yml
   # vault_movie_request_seerr_api_key: <the key>
   ```
2. **Who may request.** For each person, find two things:
   - Their Tailscale login: the admin console > Users.
   - Their Jellyseerr user number: Jellyseerr > Users > the person. It's the number at the end of the
     address, `/users/<number>`.

   Add them to `inventory/host_vars/<the media server>.yml` (git-ignored):
   ```yaml
   movie_request_users:
     - { login: you@example.com, seerr_user_id: 1, name: You }
     - { login: partner@example.com, seerr_user_id: 2, name: Partner }
   ```
3. **Jellyseerr permissions.** Jellyseerr > Users > each person > Permissions: **Request** on. Turn on
   **Auto-Approve** for anyone whose requests shouldn't wait for you. Leave **Settings > Network > Enable CSRF
   Protection** off: with it on, Jellyseerr refuses every request the relay sends (searches still work).
4. **Deploy the relay** (it touches nothing else):
   ```
   .venv/bin/ansible-playbook playbooks/movie-request.yml --check --diff
   .venv/bin/ansible-playbook playbooks/movie-request.yml
   ```
   The play ends with a health check. A refused key stops it with the fix. "Jellyseerr wasn't reachable" is
   only a warning: the relay answers "try again" until Jellyseerr is up.
5. **Publish it on 8449.** Use the live safe-apply serve role, with the **full** handler list plus
   `{ port: 8449, mount: /, backend: "http://127.0.0.1:5056" }`, the same way 8447 was added (CONTRACTS §16.1).
   Don't run `site.yml` or `calendar.yml` from this branch for it: the committed serve role resets every serve
   port when anything differs.

   The first deploy (2026-12-20) used one command on the server instead, which adds only this handler:
   ```
   sudo tailscale serve status > ~/serve-before.txt
   sudo tailscale serve --bg --https=8449 http://127.0.0.1:5056
   sudo tailscale serve status    # every handler from before, plus 8449
   ```
   To undo it: `sudo tailscale serve --https=8449 off`. Don't use 8448: the video-call spike holds it.
6. **Let the household in.** Tailscale admin console > Access controls: add `"tcp:8449"` to the
   `group:household` grant (see `tailscale/policy.example.hujson`). Admins already reach every port.

### Build the Shortcut (once, then share it)
On an iPhone with Tailscale connected, open Shortcuts and tap **+**. Add these actions in order:

1. **Ask for Input.** Type: Text. Prompt: `Which movie?`
2. **URL Encode.** Mode: Encode. Input: *Provided Input*.
3. **Get Contents of URL.**
   - URL: `https://<node>:8449/api/search?q=` followed by the *URL Encoded Text* variable.
   - Method: GET.
   - Headers: add `X-Movie-Request` with the value `1`.
4. **Get Dictionary Value.** *Value* for `choices` in *Contents of URL*. Rename the result `Choices`.
5. **Get Dictionary Value.** *All Keys* in `Choices`.
6. **Count.** Items in *Keys*.
7. **If** *Count* is `0`:
   - **Get Dictionary Value**: *Value* for `message` in *Contents of URL*.
   - **Show Result**: *Dictionary Value*.
   - **Stop This Shortcut**.

   End If. Every reply that has no movies to pick from stops here and shows its sentence: "No movies found",
   and also every refusal ("isn't set up for movie requests yet", "a lot of searches", "isn't answering").
8. **Choose from List.** List: *Keys*. Prompt: `Pick a movie`. The labels are numbered (`1. Title (Year)`), and
   they end in `· in Jellyfin`, `· requested` or `· blocked` when that applies.
9. **Get Dictionary Value.** *Value* for *Chosen Item* in `Choices`. This is the movie's id.
10. **Get Contents of URL.**
    - URL: `https://<node>:8449/api/request`
    - Method: POST.
    - Headers: `X-Movie-Request` = `1`.
    - Request Body: JSON. Add one field: key `tmdbId`, type Number, value the *Dictionary Value* from step 9.
11. **Get Dictionary Value.** *Value* for `message` in *Contents of URL*.
12. **Show Notification** (or **Show Result**): *Dictionary Value*.

Name it something like "Request a movie". Then use Share > Copy iCloud Link to send it to everyone in the
household. It holds the server's address and nothing secret.

Every answer is a plain sentence, for example:
- "Requested The Matrix (1999). It's waiting for approval."
- "The Matrix (1999) is already in Jellyfin."

Steps 5, 8 and 9 look the id up by label, rather than passing the dictionary straight into Choose from List.
That behaves the same on every iOS version. Step 7 checks the number of choices rather than `count`, because
only a successful search has `count`; an error has `message` alone.

**Quick test (optional):** make a second Shortcut:
1. **Get Contents of URL**: `https://<node>:8449/api/whoami`, with the header `X-Movie-Request: 1`.
2. **Get Dictionary Value**: *Value* for `message`.
3. **Show Result**.

It should answer "Hi <name>. You're set up to request movies." Safari can't do this test: the relay refuses
calls without the header, and refuses calls from web pages on purpose.

### When the Shortcut answers something else
| Answer | What to do |
|---|---|
| "Could not connect to the server" (from iOS) | Tailscale isn't connected on the phone, or 8449 isn't in the household grant, or the 8449 handler isn't published (setup step 5) |
| "This only works from a phone, tablet or computer signed in to Tailscale as a person..." | The device is tagged, or the call didn't come through serve |
| "Your Tailscale login isn't set up for movie requests yet." | Add the login to `movie_request_users` and re-run `playbooks/movie-request.yml` |
| "The Shortcut is missing its X-Movie-Request header." | Check the header in both Get Contents of URL actions |
| "Your Jellyseerr account isn't allowed to request movies." | Jellyseerr > Users > the person > Permissions > Request |
| "You've reached your request limit for now." | Jellyseerr's quota for that user (Users > the person > Settings) |
| "That's a lot of searches / requests..." | The relay's own limit: 30 searches per 10 minutes, 10 requests per hour, per person. Wait |
| "Jellyseerr's CSRF Protection setting blocks requests from the Shortcut..." | Jellyseerr > Settings > Network > Enable CSRF Protection: off |
| "Jellyseerr couldn't look that movie up..." | TMDB didn't answer for that movie. Search again; if every movie does this, check Jellyseerr's logs |
| "The request service isn't set up right." | The API key changed (re-copy it into the vault and re-run the playbook), or a `seerr_user_id` names a user that doesn't exist |
| "The request service isn't answering right now." | Jellyseerr is down. `journalctl -u homelab-movie-request` says what the relay saw |

To change the key, see `rotate-a-secret.md`. The phones need nothing new.

## 2. Watching together (SyncPlay)

SyncPlay is built into Jellyfin, and it's already allowed for every account (SyncPlay access: "Allow user to
create and join groups" is Jellyfin's default, and this repo doesn't change it). One person creates a group,
the others join it, and play, pause and seek then happen for everyone. A device that falls behind skips
ahead or waits.

**How:**
1. Everyone opens the same Jellyfin and signs in with their own account. Use the LAN or the `watch.` public
   address away from home: both work.
2. One person taps the **SyncPlay** button (the group icon at the top), then **New group**.
3. The others tap the same button and pick the group under **Join a group**.
4. Anyone starts the movie. It starts on every device in the group.
5. When you're done: **SyncPlay** > **Leave group**.

**Which apps can do it.** Checked in each app's source on 2026-12-19. The button only appears in apps that
have SyncPlay.

| Device | App | SyncPlay |
|---|---|---|
| Laptop or computer | Jellyfin in a web browser | Yes |
| Laptop or computer | Jellyfin Desktop | Yes |
| iPhone, iPad | **Jellyfin Mobile** (the official app) | Yes |
| iPhone, iPad, Apple TV | Swiftfin | **No** |
| Android phone or tablet | Jellyfin (official) | Yes |
| Samsung TV (Tizen) | Jellyfin for Tizen | Yes |
| LG TV (webOS) | Jellyfin for webOS | Yes |
| Android TV, Google TV, Fire TV | Jellyfin for Android TV | **No** |
| Roku | Jellyfin for Roku | **No** |

If your TV's app can't do it, use a laptop on HDMI running Jellyfin Desktop or a browser.

Tips:
- Pick the same version of the movie on both ends. Transcoding on one device is fine, but slow Wi-Fi makes
  the group pause for it.
- Subtitles and audio tracks are per device.

## 3. Jellyseerr logs you out when you open it

Find the cause before changing anything. Each step rules something out.

**Facts from Jellyseerr's source (2.7.3) to read the results against:**
- The login is a cookie named `connect.sid`, kept for 30 days from login.
- The session is stored in Jellyseerr's database and signed with a value from its `settings.json`.
- With **Settings > Network > Enable CSRF Protection** on, the cookie is `SameSite=Strict`. Otherwise it's
  `Lax`.

1. **Write down exactly how you open it.** Is it a home-screen icon or a Safari tab? What address does the
   address bar show? `https://<node>:8443`, a short name, and the `100.x` address are three different sites
   to the browser, so each needs its own login.
2. **Try Safari only.** Sign in in a Safari tab at the full `https://<node>:8443` address, close Safari
   completely, and open the same address again.
   - Still signed in: the icon is the problem. A home-screen icon keeps its own cookies, separate from
     Safari.
   - Signed out: go on to step 3.
3. **Does a reload fix it?** If you open it, it shows the login page, and a reload shows you signed in, it's
   the `Strict` cookie: the browser doesn't send it when you arrive from a link on another site. Check whether
   CSRF Protection is on.
4. **Is it every device at once?** Sign in on a laptop and on the phone. Ask the owner to run
   `sudo docker restart jellyseerr`, then reload both.
   - Both signed out: sessions aren't surviving a restart. The settings or database aren't persisting, or
     `settings.json` is being replaced.
   - Still signed in: the server is fine. It's per device.
5. **The phone's settings.** Safari settings: Block All Cookies off. Not a Private tab.
6. **On a computer, look at the cookie.** Open the browser's developer tools, then Storage (or Application) >
   Cookies > `https://<node>:8443`. After you sign in, `connect.sid` should be there with an expiry about 30
   days out.
   - Missing: the browser is rejecting it.
   - Its value changes when you open another app on the same server name: that app is overwriting it.
     Cookies are shared across ports on one name.

**What the result points to:**
| Result | Fix |
|---|---|
| Step 2: only the icon logs out | Delete the icon. Sign in in Safari at the full address, then Share > Add to Home Screen from that same tab. Or keep a Safari bookmark |
| Step 1: different addresses | Always use the full `https://<node>:8443` address |
| Step 3: a reload fixes it | Turn off Settings > Network > Enable CSRF Protection. Jellyseerr is tailnet-only behind serve, its own help text says not to enable it unless you understand it, and it also blocks the Shortcut's requests |
| Step 4: a restart logs everyone out | Check that Jellyseerr's config folder is a persistent volume and that `settings.json` keeps the same `clientId` across restarts (compare it before and after; don't paste it anywhere) |
| Step 6: another app overwrites the cookie | Note which app, and bring it back here: it's a repo change |

The Shortcut doesn't depend on any of this: it never uses the Jellyseerr login.
