# Runbook: first run of the media apps (clean start)

After the first successful `playbooks/site.yml`, every app is running with **empty** settings.
Nothing was restored. Role `stacks` wrote a few presets before the first start (URL bases, "login
required" for the *arr apps, SABnzbd folders and host check, the Jellyfin base URL, known proxy and
LAN networks). This runbook covers the rest, in order, about 30–45 minutes. The *arr logins
(sections 3–5) come first: until you create them, those apps are open to anyone who can reach them.
The public tunnel is **off** on a clean start: `site.yml` holds it back while Jellyfin's startup
wizard is unfinished (anyone who reaches an unfinished wizard can create the admin) and says so in its
output. Section 1 step 8 is a second `site.yml` run, which starts the tunnel. Until then the dashboard
shows "cloudflared is down" (a banner only, no push). That's expected: don't start the edge stack by
hand.

**Where:** a device on the tailnet. All admin URLs use the server's tailnet name over HTTPS
(`tailscale serve`). Below, `<ts>` is the value of `tailnet_fqdn` from `inventory/host_vars/`
(the full name, e.g. `<host>.<tailnet>.ts.net`). The short name and plain IPs will not work.
Three ports, three browser origins (ADR 0015): the dashboard alone on the default port 443, the
path-based apps on **8444**, Jellyseerr on **8443**. Keep the ports when bookmarking.

| App | URL |
|---|---|
| Jellyfin | `https://<ts>:8444/watch` |
| SABnzbd | `https://<ts>:8444/sabnzbd` |
| Sonarr | `https://<ts>:8444/sonarr` |
| Radarr | `https://<ts>:8444/radarr` |
| Prowlarr | `https://<ts>:8444/prowlarr` |
| Jellyseerr | `https://<ts>:8443` |
| Lidarr (music, section 10) | `https://<ts>:8444/lidarr` |
| Navidrome (music, section 10) | `https://<ts>:8447` |
| Dashboard (status, alerts) | `https://<ts>/` |

Inside Docker the apps reach each other by container name: `jellyfin:8096`, `sonarr:8989`,
`radarr:7878`, `prowlarr:9696`, `sabnzbd:8080`. Use those names (not `<ts>`) wherever one app asks
for another's address. The URL base still applies, e.g. `/sonarr`.

Paths inside the containers: the media drive is `/data` (`/data/tv`, `/data/movies`,
`/data/downloads/complete`). SABnzbd's scratch space is `/incomplete-downloads` (on the NVMe).

---

## 1. Jellyfin: `https://<ts>:8444/watch`

1. Startup wizard → language → **create the admin user** with a strong password. Jellyfin is not
   public yet: the tunnel stays off until the wizard is done and `site.yml` runs again (step 8). From
   then on it is on the internet through the tunnel.
2. **Add Media Library** twice:
   - Content type **Shows**, folder **`/data/tv`**.
   - Content type **Movies**, folder **`/data/movies`**.
   Set metadata language/country, leave the rest at defaults.
3. **Remote access**: **Allow remote connections** = **on**. This is the server-wide switch, and it
   stays on: public clients come through the tunnel and are remote to Jellyfin. Tailnet and home-LAN
   clients count as LAN through the preset LAN networks (step 6). The host's own calls to Jellyfin
   (the tunnel's wizard check in `site.yml`, the dashboard) arrive from the excluded `hl-public`
   gateway and count as remote too, so with the switch off Jellyfin answers them with 503. To take
   the public site offline, take the edge stack down instead:
   `sudo docker compose -f /srv/homelab/stacks/edge/compose.yaml down` (the next `site.yml` run
   starts it again).
4. Finish the wizard, then sign in.
5. **Dashboard → Playback → Transcoding**:
   - Hardware acceleration **Intel QuickSync (QSV)**, QSV device **`/dev/dri/renderD128`**.
   - Hardware decoding: tick **H264, HEVC, HEVC 10bit, VP9** (the iGPU has no AV1 decode, so leave it off).
   - **Enable hardware encoding** on. Leave *low-power encoding* off. Save.
6. **Dashboard → Networking**: check **Base URL** = `/watch`, **Known proxies** = `172.30.10.0/24` and
   **LAN networks** =
   `10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10, fc00::/7, fe80::/10, !172.30.10.0/24`
   (all preset; don't change them). The last entry is an exclusion: the tunnel's own network never
   counts as LAN, even for a request that reaches Jellyfin without the visitor's address.
   - **An entry missing?** The presets are written only into a new `network.xml`, so a Jellyfin
     config that predates them doesn't have them. Enter the full list above and **Save** before
     step 7: step 7 applies at once (every request is checked again), and without `100.64.0.0/10` it
     cuts the admin off over Tailscale straight away.
   - **Never remove** `100.64.0.0/10` (the tailnet: the admin would be locked out over Tailscale) or
     `!172.30.10.0/24` (a tunnel request without the visitor's address would count as LAN).
   - **Locked out over Tailscale?** Sign in from the home LAN at `http://<lan_ip>:8096/watch` and fix
     **LAN networks** there.
7. **Dashboard → Users →** the admin user → untick **Allow remote connections to this server** →
   **Save**. The admin then works from the home LAN and the tailnet only; Jellyfin refuses its logins
   through the public `watch.` subdomain. Accounts for friends and family keep the box ticked.
8. **Start the tunnel**: run `playbooks/site.yml` again from the workstation. The wizard is done now,
   so this run starts `cloudflared` (the earlier runs said the tunnel was held back). Check it from a
   device off the tailnet ([cloudflare.md](cloudflare.md) section 4).
9. TVs on the home network add the server as **`http://<lan_ip>:8096/watch`** (`lan_ip` from host_vars).
   Auto-discovery is not available (the container is not on host networking).

## 2. SABnzbd: `https://<ts>:8444/sabnzbd`

1. The quick-start wizard opens (no news server yet): language → enter your **Usenet server**
   (host, port 563, **SSL on**, username, password, connections up to your plan's limit) → **Test
   server** → Next.
2. Folders are preset. Confirm on the last page or in **Config → Folders**:
   **Temporary Download Folder** `/incomplete-downloads`, **Completed Download Folder**
   `/data/downloads/complete`.
3. **Config → General → Security**: set a **Username and Password** (required: the UI is reachable
   from the whole tailnet). Save, then copy the **API Key** from the same page for Sonarr/Radarr.
4. **Config → Categories**: make sure categories **`tv`** and **`movies`** exist, with
   **Folder/Path** `tv` and `movies` (relative, so they land in `/data/downloads/complete/tv|movies`;
   both folders are pre-created). Save each row.
   **Never an absolute path** like `/data/tv`: SABnzbd would drop raw downloads straight into the library.
5. Leave **Config → Sorting** off. Sonarr/Radarr do the renaming.

> "Access denied - Hostname verification failed" means you used a name other than `<ts>` (the port
> doesn't matter: SABnzbd strips it before checking).
> Use the full tailnet name (this goes away once a username/password is set).
> In **rehearsal** SABnzbd starts **paused** on purpose (`start_paused`, kept in step with `rehearsal`
> by Ansible). Don't resume it during a drill.

## 3. Sonarr: `https://<ts>:8444/sonarr`

1. First visit: the Sonarr UI loads behind an **Authentication Required** box that has no close
   button ("To prevent remote access without authentication, Sonarr now requires authentication to
   be enabled…"). Fill it in:
   - **Authentication Method**: **Forms (Login Page)**
   - **Authentication Required**: **Enabled** (preset; don't pick *Disabled for Local Addresses*:
     every request through `tailscale serve` or Docker looks local)
   - **Username**, **Password**, **Password Confirmation**: your new login
   → **Save**. Sonarr reloads to its login page; sign in with what you just set.

   > **Do this right after the first deploy, for Sonarr, Radarr and Prowlarr.** Until the box is
   > saved, the app has no login at all: anyone who can reach it (any tailnet device the ACL allows,
   > any container on the media network) can use the UI and read its API key.
   >
   > **Plain login page instead of the box, and no login works?** (log: `Auth-Failure … username
   > 'admin'`): an older version of the preset set the method to Forms before any user existed.
   > Remove that line with the app stopped, then start it and fill in the box above:
   > `sudo docker compose -f /srv/homelab/stacks/media/compose.yaml stop sonarr` →
   > `sudo sed -i '/<AuthenticationMethod>/d' /srv/homelab/data/sonarr/config.xml` →
   > `sudo docker compose -f /srv/homelab/stacks/media/compose.yaml start sonarr`
   > (same for `radarr` / `prowlarr` with their own `config.xml`).
2. **Settings → Media Management** (click *Show Advanced*):
   - **Root Folders → Add Root Folder** → `/data/tv`.
   - **Use Hardlinks instead of Copy** = on (default, harmless). It only matters for torrents that keep
     seeding; with SABnzbd, Sonarr **moves** the finished file, an instant rename on the same drive.
   - **Unmonitor Deleted Episodes** = **on** (deleting a file won't trigger a re-download).
   - Rename Episodes: on if you want tidy names (optional).
3. **Settings → Download Clients → + → SABnzbd**: Host **`sabnzbd`**, Port **`8080`**, URL Base
   **`/sabnzbd`**, API Key (from SABnzbd), Username/Password (from SABnzbd), Category **`tv`**,
   SSL off → **Test** → Save. No remote path mapping is needed: both containers see the same `/data`.
4. **Settings → Connect → + → Emby / Jellyfin**, so new imports show up in Jellyfin without a manual
   library scan. First create a Jellyfin API key: Jellyfin **Dashboard → API Keys → +**, app name
   e.g. `sonarr-radarr` (one key for both apps). Then, in Sonarr's dialog (click **Show Advanced**:
   *URL Base* is an advanced field):
   - **Host** `jellyfin`, **Port** `8096`, **Use SSL** off, **URL Base** `/watch`
   - **API Key**: the Jellyfin key
   - **Send Notifications** off (its help text: "Not supported on Jellyfin"), **Update Library** ✓
   - **Notification Triggers**: On File Import, On File Upgrade, On Rename, On Episode File Delete,
     On Series Delete (the events that refresh the library)
   → **Test** → Save.
5. **Settings → Profiles**: keep one quality profile you actually want (e.g. *HD-1080p*) and set its
   **Upgrade Until**. Delete or ignore the 4K ones unless the drive is sized for them.
6. **Settings → General → Security**: copy the **API Key** (for Prowlarr and Jellyseerr).

## 4. Radarr: `https://<ts>:8444/radarr`

Same as Sonarr, with these differences:
- First visit shows the same **Authentication Required** box: Forms (Login Page), Enabled, a
  username and password → Save, then sign in.
- Root folder **`/data/movies`**; **Unmonitor Deleted Movies** = on.
- Download client SABnzbd with Category **`movies`** (Host `sabnzbd`, Port `8080`, URL Base `/sabnzbd`).
- **Settings → Connect → + → Emby / Jellyfin** exactly as in Sonarr step 4 (same Jellyfin API key,
  Show Advanced for URL Base `/watch`, Update Library ✓). Triggers: On File Import, On File Upgrade,
  On Rename, On Movie Delete, On Movie File Delete.
- Copy the API key from **Settings → General**.

## 5. Prowlarr: `https://<ts>:8444/prowlarr`

1. First visit shows the same **Authentication Required** box as Sonarr (no close button):
   **Authentication Method** Forms (Login Page), **Authentication Required** Enabled, **Username**,
   **Password**, **Password Confirmation** → **Save**, then sign in on the login page.
2. **Indexers → Add Indexer** → your Usenet indexer(s) (Newznab) → API key → **Test** → Save.
3. **Settings → Apps → + → Sonarr**:
   - Prowlarr Server **`http://prowlarr:9696/prowlarr`**
   - Sonarr Server **`http://sonarr:8989/sonarr`**
   - API Key: Sonarr's. Sync Level **Full Sync** → Test → Save.
4. **Settings → Apps → + → Radarr**: Prowlarr Server `http://prowlarr:9696/prowlarr`, Radarr Server
   **`http://radarr:7878/radarr`**, Radarr's API key → Test → Save.
5. **Indexers** → **Sync App Indexers**. In Sonarr/Radarr, **Settings → Indexers** now lists them
   (marked *(Prowlarr)*). Don't add indexers in Sonarr/Radarr by hand.

## 6. Monitoring on a clean library (read before adding anything)

The library is empty and nothing knows what you "already have". The defaults will happily search for
every episode of every show you add. Start narrow and widen on purpose:

- **Adding a series** (Sonarr → *Add New*):
  - **Monitor**: *Future Episodes* for shows you follow as they air. *Pilot Episode* or
    *First Season* to sample a show. Avoid *All Episodes* for long-running shows.
  - **Untick "Start search for missing episodes"** until you have run one successful test grab
    (section 8). Then use *Search Monitored* per series deliberately.
- **Adding a movie** (Radarr): Monitor *Movie Only*, Minimum Availability **Released**. Untick
  "Start search" until the test grab works.
- **No import lists and no bulk adds** for the first week. Watch disk use in **System → Status**
  (Sonarr/Radarr) and the free space on `/data`.
- **Deleting something in Jellyfin** removes the file. The *Unmonitor Deleted* settings keep the
  *arr apps from fetching it again.
- **Jellyseerr requests** (next section) search immediately for whatever is requested. Keep
  auto-approve off so requests wait for you.

## 7. Jellyseerr: `https://<ts>:8443`

1. Setup → **Use your Jellyfin account**:
   - Jellyfin URL: hostname **`jellyfin`**, port **`8096`**, SSL off, URL base **`/watch`**.
   - Email, then the Jellyfin **admin** username/password → Sign in.
2. **Jellyfin libraries** → Sync → enable the **Shows** and **Movies** libraries → Start scan → Continue.
3. **Services → Add Radarr Server**: Default ✓, name, Hostname **`radarr`**, Port **`7878`**, SSL
   off, API key, URL Base **`/radarr`** → **Test**, then pick the quality profile, root folder
   **`/data/movies`**, Minimum Availability *Released* → Add.
4. **Add Sonarr Server**: Default ✓, Hostname **`sonarr`**, Port **`8989`**, API key, URL Base
   **`/sonarr`** → Test → quality profile, root folder **`/data/tv`**, **Season Folders** ✓ → Add.
   Finish setup.
5. **Settings → General**: **Application URL** `https://<ts>:8443`. Optional: **Settings →
   Jellyfin → External URL** `https://<public_watch_host>/watch` (the `watch.` subdomain plus
   Jellyfin's base URL, ADR 0016), so "Play on Jellyfin" links work off the tailnet.
6. **Settings → Users → Default Permissions**: *Request* only, **no Auto-Approve** (see section 6).

## 8. Smoke test

1. Sonarr: add one small, recent show with *Pilot Episode*, then **Search** it.
2. SABnzbd shows it downloading into `/incomplete-downloads`, then completing into
   `/data/downloads/complete/tv`.
3. Sonarr **moves** it into the library (Usenet: no hardlink, so the link count is 1; on the same
   drive the move is an instant rename). Check all three:
   - the file is in `/data/tv/<Show>/Season N/` (on the server: `ls /media/tv/<Show>/Season*/`);
   - `/data/downloads/complete/tv/` has nothing left for that job (Sonarr removed it from SABnzbd's
     history and deleted its folder);
   - Sonarr **History** has an import entry (`downloadFolderImported`; the download icon, tooltip
     "Episode downloaded successfully and picked up from download client") seconds after SABnzbd
     completed.
4. Jellyfin shows the episode within a minute (the Connect entry from Sonarr step 4 triggers the
   scan; without it: *Dashboard → Libraries → Scan*). Play it from a phone off the tailnet via
   `https://<public_watch_host>/watch` (in a browser the bare `https://<public_watch_host>` redirects
   there; the Jellyfin app needs the `/watch` suffix), signed in as a **non-admin** user (add one
   under **Dashboard → Users** if there is none yet): the admin is refused there (section 1 step 7).
   Then check *Dashboard → Activity* for "(HW)" transcoding when forcing a lower quality.
5. Sonarr/Radarr **System → Status** shows no health warnings (download client, root folder, indexers).

## 9. Phone alerts (dashboard): `https://<ts>/`

On each phone (on the tailnet): open the dashboard, go to **Alerts**, tap **Subscribe this device**,
set a label, then send a test. On iPhone, first use **Share → Add to Home Screen**, open it from the
home screen, and then subscribe (iOS only allows Web Push for home-screen apps). For rehearsal
drills, subscribe one device with the label **`test`**.

## 10. Music: Lidarr, Navidrome and Explo (CONTRACTS §16)

Lidarr finds and downloads albums. Navidrome streams them to phones. Explo follows an Apple Music
playlist and asks Lidarr for the albums that are missing. Do the steps in this order. Inside Docker,
the music library is `/data/music` for Lidarr and `/music` (read-only) for Navidrome.

### 10.1 Navidrome admin: `https://<ts>:8447`

1. Open `https://<ts>:8447` right after the deploy. The first visitor becomes the admin.
2. Create your admin user with a strong password. Save it in the password manager.
3. Only after this step, add the household grant for 8447 (10.6). Until then only admin devices
   can reach this port.

### 10.2 Lidarr login: `https://<ts>:8444/lidarr`

1. The **Authentication Required** box opens, as in Sonarr (section 3 step 1).
2. Set **Forms (Login Page)**, **Enabled**, a username and a password. **Save**, then sign in.
3. The API key in **Settings → General** comes from the vault (`vault_lidarr_api_key`). Don't press
   *Reset*: the container's environment sets it on every start.

### 10.3 SABnzbd: a `music` category

1. Open **Config → Categories** in SABnzbd.
2. Add a category named **`music`** with **Folder/Path** `music` (relative). The folder
   `/data/downloads/complete/music` already exists.
3. Leave **Sorting** off. Leave the old `audio` category as it is.

### 10.4 Lidarr settings

1. **Settings → Profiles → Quality Profiles → +**: name it **`Lossless + MP3-320`**.
   - Tick **FLAC** (and FLAC 24bit), **MP3-320** and **MP3-VBR-V0**. Untick everything else.
   - Also tick **Unknown** and drag it to the bottom. Many releases don't name their format, so
     Lidarr calls them Unknown; without this, most unlabeled FLAC albums are refused.
   - Drag FLAC to the top. Set **Upgrade Until** to FLAC (upgrades on, so an Unknown or MP3 copy is
     replaced when FLAC turns up). Save.
   - **Settings → Quality**: clear the **maximum size** (drag the slider to the end, "unlimited") for
     **Unknown**, **MP3-320**, **MP3-VBR-V0**, **AAC-320** and **AAC-VBR**. The default caps (~350)
     refuse albums with bonus files and every unlabeled FLAC. (2026-12-02: these two gaps blocked
     ~89 of 300 playlist songs.) Track matching on import still keeps wrong releases out.
2. **Settings → Profiles → Metadata Profiles → +**: name it **`All releases`**.
   - **Primary types** and **Secondary types**: tick all. **Release statuses**: Official only.
   - The owner wants every song, and many playlist songs exist only on singles or compilations.
     This rule only controls what Lidarr can see. It downloads only monitored albums, and new
     artists are added unmonitored (step 3), so a whole catalog is never fetched by surprise.
3. **Settings → Media Management → Root Folders → Add Root Folder**:
   - **Name** `Music` (exactly this: Explo finds the root folder by its name).
   - **Path** `/data/music`.
   - **Default quality profile** `Lossless + MP3-320`, **default metadata profile** `All releases`,
     **monitor** None for new artists and new albums.
4. **Settings → Download Clients → + → SABnzbd**: Host **`sabnzbd`**, Port **`8080`**, URL Base
   **`/sabnzbd`**, SABnzbd's API key, username and password, Category **`music`** → **Test** → Save.
5. **Settings → General**: copy the **API Key** for Prowlarr.
6. **Settings → Media Management**: turn on **Rename Tracks** (keep the standard formats). Without it Lidarr
   files every track loose in the artist folder instead of `<Artist>/<Album> (<Year>)/`.

### 10.5 Prowlarr: add Lidarr

1. **Settings → Apps → + → Lidarr**.
2. Prowlarr Server **`http://prowlarr:9696/prowlarr`**, Lidarr Server **`http://lidarr:8686/lidarr`**,
   Lidarr's API key. Sync Level **Full Sync**. Sync categories: Audio (3000, 3010, 3040) → Test → Save.
3. **Indexers → Sync App Indexers**. Lidarr's **Settings → Indexers** now lists them.

### 10.6 Accounts and the household grant

1. In Navidrome, open **Settings → Users** and add two users:
   - the partner's account (a normal user);
   - **`explo-scan`**, an **admin**. Explo uses it only to start library scans.
2. Give Claude both new passwords and your own Navidrome login for the vault
   (`vault_music_navidrome_logins`, `vault_music_explo_scan_password`). Passwords must not contain
   quotes or spaces (the play refuses them).
3. In the Tailscale admin console, add the household grant for `tcp:8447` (CONTRACTS §16.5).

### 10.7 Start Explo

1. Claude adds the listeners to `music_explo_users` (`noah` on 7288, `partner` on 7289) and runs
   `site.yml` again. The run starts one Explo container per listener.
2. Open Explo's web UI through an SSH tunnel. Explo has no tailnet port:
   `ssh -L 7288:127.0.0.1:7288 <admin_user>@<ts>`, then open `http://localhost:7288`
   (use 7289 for the partner's Explo).
3. Sign in as **`explo`** with the password in the vault (`vault_music_explo_ui_password`).
4. Add the public Apple Music playlist link as a custom playlist. Set the refresh interval to
   **1 day**. Give each playlist a distinct name.
5. Set the schedule to **daily 04:30**. Save.
6. Restart that Explo container, so cron reads the new schedule:
   `sudo docker restart explo-noah` (or `explo-partner`).
7. Optional: press **Run** in Explo's UI for a first run now.

### 10.8 Smoke test

1. In Lidarr, add one album you know, then search for it.
2. SABnzbd downloads it into the `music` category. Lidarr moves it to `/media/music/<Artist>/<Album>`.
3. Navidrome shows it within the hour (or at once: `sudo docker kill --signal=USR1 navidrome` starts
   a scan).
4. After the first Explo run, the playlist appears in that listener's Navidrome account.
5. On a phone on the tailnet, a Subsonic app logs in to `https://<ts>:8447` with the Navidrome
   username and password, then plays and downloads a song.

> Explo 1.2.0 makes its playlists again on every run. A phone app that keeps a playlist offline may
> lose that setting. Build "Car -" playlists by hand in Navidrome; copy songs into them from Explo's
> playlists.
