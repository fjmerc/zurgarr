# Troubleshooting

Symptom-first. Find what you're seeing, follow the fix. If your symptom
isn't here, open a [GitHub issue](https://github.com/fjmerc/zurgarr/issues).

## Contents

- [DMM shows torrents at 0% with no seeds](#dmm-shows-torrents-at-0--with-no-seeds)
- [Uncached torrents pile up on my debrid account from the blackhole](#uncached-torrents-pile-up-on-my-debrid-account-from-the-blackhole)
- [Duplicate torrents in my debrid account](#duplicate-torrents-in-my-debrid-account)
- [Search results show `–` in the Cached column](#search-results-show---in-the-cached-column)
- [Sonarr/Radarr keeps re-grabbing the same failed torrent](#sonarrradarr-keeps-re-grabbing-the-same-failed-torrent)
- [Mount not available / empty `/data` directory](#mount-not-available--empty-data-directory)
- [Mount missing after a host reboot ("Skipping rclone setup" in logs)](#mount-missing-after-a-host-reboot-skipping-rclone-setup-in-logs)
- [Library shows only debrid content after a host reboot (local library appears empty)](#library-shows-only-debrid-content-after-a-host-reboot-local-library-appears-empty)
- [TorBox mount fails to authenticate / 401 Invalid credentials](#torbox-mount-fails-to-authenticate--401-invalid-credentials)
- [TorBox content that played fine last week is suddenly gone](#torbox-content-that-played-fine-last-week-is-suddenly-gone)
- [Docker Desktop: mount propagation error](#docker-desktop-mount-propagation-error)
- [Plex not seeing debrid content](#plex-not-seeing-debrid-content)
- [New shows/movies only appear in Plex after a manual scan](#new-showsmovies-only-appear-in-plex-after-a-manual-scan)
- [A TorBox grab is ready but takes a long time to reach Plex](#a-torbox-grab-is-ready-but-takes-a-long-time-to-reach-plex)
- [A new TorBox title's link points at `/mnt/debrid_torbox_fast`](#a-new-torbox-titles-link-points-at-mntdebrid_torbox_fast)
- [A requested title stays Wanted: "result(s) in neither English nor …"](#a-requested-title-stays-wanted-results-in-neither-english-nor-)
- [A strange title appears in the Library (a pack, a foreign name) and the film stays Wanted](#a-strange-title-appears-in-the-library-a-pack-a-foreign-name-and-the-film-stays-wanted)
- [Plex shows a title but Sonarr/Radarr still say it's missing](#plex-shows-a-title-but-sonarrradarr-still-say-its-missing)
- [A download for one show is stuck under a same-name show in Sonarr ("Not an upgrade")](#a-download-for-one-show-is-stuck-under-a-same-name-show-in-sonarr-not-an-upgrade)
- [Plex shows the same episode or movie two or more times](#plex-shows-the-same-episode-or-movie-two-or-more-times)
- [Duplicate tidy stopped: "a kept copy disappeared"](#duplicate-tidy-stopped-a-kept-copy-disappeared)
- [Duplicate clean-up: "Sonarr/Radarr may hold the wrong file"](#duplicate-clean-up-sonarrradarr-may-hold-the-wrong-file)
- [Plex shows episodes or movies as "unavailable" after a restart](#plex-shows-episodes-or-movies-as-unavailable-after-a-restart)
- [Plex shows a red trash can on a poster although the show plays](#plex-shows-a-red-trash-can-on-a-poster-although-the-show-plays)
- ["Remove cloud copy" on a movie deletes nothing: "only copy of this movie"](#remove-cloud-copy-on-a-movie-deletes-nothing-only-copy-of-this-movie)
- [Sonarr/Radarr requests fail with "Try again" (temporary failure in name resolution)](#sonarrradarr-requests-fail-with-try-again-temporary-failure-in-name-resolution)
- [Blackhole: symlinks created but broken](#blackhole-symlinks-created-but-broken)
- [Stuck ffprobe processes](#stuck-ffprobe-processes)
- [Dashboard buttons fail with "cross-origin request rejected" behind a reverse proxy](#dashboard-buttons-fail-with-cross-origin-request-rejected-behind-a-reverse-proxy)
- [I lost my config after a rebuild / restore from an old backup](#i-lost-my-config-after-a-rebuild--restore-from-an-old-backup)
- [A setting I changed in the Settings page won't save ("set in docker-compose")](#a-setting-i-changed-in-the-settings-page-wont-save-set-in-docker-compose)
- [Migrating from pd_zurg](#migrating-from-pd_zurg)

---

## DMM shows torrents at 0% with no seeds

Those are torrents your debrid provider accepted but can't actually
stream — uncached releases that will never download. Two paths can put
them in your account: the manual "Add" button in the Library search UI
and the Sonarr/Radarr blackhole watcher, plus the automated
`plex_debrid` flow if you use it.

**Fix, by provider:**

| Your setup | What to flip ON in Settings |
|---|---|
| **TorBox configured** (alone or alongside RD/AD) | `BLACKHOLE_REQUIRE_CACHED`. TorBox is the only provider with a working pre-add cache probe; for grabs routed to RD/AD the blackhole cross-checks TorBox's cache (re-routing to TorBox when it's cached there). Add `SEARCH_REQUIRE_CACHED` only if TorBox is your *only* debrid — the search gate has no cross-check, so it refuses every RD/AD add. |
| **Real-Debrid or AllDebrid, no TorBox** | Leave `BLACKHOLE_REQUIRE_CACHED` and `SEARCH_REQUIRE_CACHED` **OFF**. RD deprecated its cache probe (Nov 2024) and AD discontinued its own (May 2026), so with these on every blackhole drop is deferred forever ("cache status unknown") and every search Add is refused. |
| **Using plex_debrid** (any provider) | `PD_ENFORCE_CACHED_VERSIONS` — configures plex_debrid to reject uncached releases after they're probed post-add, so it works without a pre-add probe. |

After flipping the setting, hit Save & Apply in the UI. For
`PD_ENFORCE_CACHED_VERSIONS` a plex_debrid restart is needed — the UI
will prompt you.

Already-added uncached torrents have to be deleted manually from DMM /
the RD web UI — the gates only prevent new ones.

## Uncached torrents pile up on my debrid account from the blackhole

Related to the previous entry but more specific: when Sonarr/Radarr drop
a `.magnet` / `.torrent` into the blackhole and the hash never caches
on your debrid provider, Zurgarr times out waiting (5 min by default,
`BLACKHOLE_MOUNT_POLL_TIMEOUT`) and stops tracking it — but the
torrent **stays on your debrid account as a 0%/0-seed entry**. Over
time these accumulate.

Most visible on **Real-Debrid** because RD has no pre-add cache probe
(`BLACKHOLE_REQUIRE_CACHED` can't help you), and most visible on shows
with a `prefer-debrid` preference + `GAP_FILL_ENABLED=true` — gap-fill
finds missing episodes, Sonarr searches Torrentio, drops magnets,
~75% don't cache.

**Fix:** flip `BLACKHOLE_DELETE_UNCACHED_ON_TIMEOUT` to ON in the
Settings UI (Blackhole section). After the timeout, Zurgarr will
actively delete the still-uncached torrent from the debrid account
instead of abandoning it. Logs the deletion and emits a `failed`
history event with `reason=uncached_timeout` so you can audit what was
removed.

Default is OFF because it changes data state (deletes torrents) and
some users tolerate long cache waits. Turn it on explicitly once
you're sure you don't want the behaviour.

For the backlog already on your account, clean it out once from DMM or
the RD web UI — the gate only affects new drops from the blackhole.

## Duplicate torrents in my debrid account

Handled automatically as of v2.21. The `BLACKHOLE_DEBRID_DEDUP_ENABLED`
and `SEARCH_DEDUP_ENABLED` settings both default to **ON** — before any
add, Zurgarr checks whether the hash is already on your account and
skips if it is.

If you're still seeing duplicates:

- Confirm both settings are ON in the Settings UI (they should be unless
  you explicitly turned them off).
- Remember the existing duplicates won't clean themselves up — only new
  adds are gated. Clear the backlog from DMM / the RD web UI once.
- Torrents added **before** v2.21 won't be caught retroactively — the
  feature only filters new submissions.

## Search results show `–` in the Cached column

`–` means the cache status is **unknown**, and for most providers that's
permanent: only TorBox still exposes a working pre-add cache probe.
Real-Debrid deprecated its endpoint in Nov 2024 and AllDebrid
discontinued its endpoint in May 2026 — there is no way to know whether
a hash is cached on RD/AD before adding it.

- **TorBox key configured** (alone or alongside RD/AD): badges show
  `TB ✓` (cached on TorBox) or `✗` (confirmed not cached). A few `–`
  entries below the top results are normal — probing is capped to the
  best 25 releases per search to keep the modal fast.
- **RD or AD only**: every row shows `–`. This is expected, not a bug.

Note the badge is a *TorBox* verdict — a `TB ✓` release added to
Real-Debrid may still be uncached there.

## Sonarr/Radarr keeps re-grabbing the same failed torrent

The blocklist should prevent this. It auto-blocks torrents that hit
terminal debrid errors, disc-rip rejection, or uncached-timeout
(`BLOCKLIST_AUTO_ADD` defaults to **ON**).

- Check `http://your-host:8080/blocklist` — the offending hash should
  be there.
- If `BLOCKLIST_EXPIRY_DAYS` is non-zero, auto-added entries expire
  after that many days. Set it to `0` to keep them forever.
- Manual entries in `/blocklist` are never expired.

**Common case: dead-swarm release on an old show.** A UK BBC show or a
2006-era series whose only release matching your quality profile has 0
seeders never caches on debrid. The Activity feed will show a series of
`grabbed → failed (Timed out uncached)` pairs every ~6 hours for the
same release. The blocklist now catches this on first failure and the
next `.magnet` drop with the same info-hash is rejected before it ever
hits the debrid API (`blocklisted` event in the feed). If you want
Sonarr to mark the grab as failed in *its* history too (so it auto-
searches an alternative release on its next pass), do it manually from
Sonarr Activity → History → blue X — pd_zurg's blocklist doesn't
currently push grab-fail back to the arr.

If the re-grabs keep happening for different hashes of the same release
(quality variants), that's Sonarr/Radarr's normal retry behavior after
import failures — check your arr's Activity → Queue tab for stuck items.

## Mount not available / empty `/data` directory

- Ensure `/dev/fuse` is mapped and the container has `SYS_ADMIN`
  capability. Docker Compose:
  ```yaml
  devices:
    - /dev/fuse:/dev/fuse:rwm
  cap_add:
    - SYS_ADMIN
  security_opt:
    - apparmor:unconfined
    - no-new-privileges
  ```
- Check rclone logs: `docker logs zurgarr 2>&1 | grep rclone`
- Verify your debrid API key is valid and the account is active.

## Mount missing after a host reboot ("Skipping rclone setup" in logs)

Your host rebooted (or crashed and came back), the container started, but
one or more mounts under `/data` are missing and the logs show:

```
The Zurg WebDAV (...) URL ... is not accessible within the timeout period. Skipping rclone setup for ...
```

This happens when the container starts before the host's network/DNS is
ready, so the WebDAV readiness probe times out and that mount's setup is
skipped.

As long as `MOUNT_SELFHEAL_ENABLED` is not set to `false` (default `true`),
the mount liveness probe retries the skipped setup automatically — first
retry within ~70 seconds, then at most once per 10 minutes per mount —
and the mount comes up on its own once the endpoint is reachable. A
successful deferred start appears in the Activity feed as a `repair`
event ("Deferred rclone setup succeeded").

If self-heal is disabled, restart the container once the network is up.
If Plex runs on the host (not in a container), it may hold stale FUSE
handles from before the mount disappeared — restart Plex after the mount
returns if files still show as unavailable.

## Library shows only debrid content after a host reboot (local library appears empty)

The host rebooted, everything looks healthy, but the Library page shows
only debrid-sourced content — shows and movies you have as real local
files are missing, or a show with a full local run displays just one or
two debrid episodes. The log prints this every scan:

```
[library] Skipping debrid symlink creation — local library appears empty (network mount may not be ready)
```

and after a few scans you get a "Local Library Never Seen" warning
notification (if notifications are enabled).

This happens when the local library path
(`BLACKHOLE_LOCAL_LIBRARY_TV`/`_MOVIES`) is bind-mounted from a host
directory that is itself a network mount (NFS/SMB), and docker starts
the container before that share is mounted after boot. The bind then
captures the bare underlying directory — and bind mounts don't follow
later host remounts, so the container is stuck looking at an empty (or
stale) directory even though the host sees the share fine.

**Immediate fix:** restart the container once the host share is mounted.

**Durable fix:** add `:rslave` propagation to the local library binds
(and any other binds whose host source is a network mount, such as the
blackhole/completed dirs) so host-side remounts propagate into the
running container:

```yaml
    volumes:
      - /mnt/nas/media/tv:/local_media/tv:rslave
      - /mnt/nas/media/movies:/local_media/movies:rslave
```

You can confirm the stale state before restarting: compare
`stat -c %i /path/on/host` with
`docker exec <container> stat -c %i /local_media/tv` — different inode
numbers mean the container is bound to a different filesystem object
than the host is showing.

## TorBox mount fails to authenticate / 401 Invalid credentials

You set `TORBOX_API_KEY` and your container logs show
`401 Invalid credentials` or `Auth failed` against `webdav.torbox.app`,
and `/data/torbox/` stays empty.

The TorBox API key does **not** authenticate WebDAV. TorBox treats the
WebDAV endpoint as a separately authenticated service with its own
user + password. Setup:

1. Log in at https://torbox.app
2. Go to **Settings → Integrations → WebDAV**
3. Generate (or copy) the **WebDAV password** — this is a per-account
   credential distinct from your login password and the API key.
4. In your `.env`, set:
   ```
   TORBOX_WEBDAV_USER=your-account@email
   TORBOX_WEBDAV_PASS=the-webdav-password-from-step-3
   ```
5. While you're in TorBox's WebDAV settings, **disable WebDAV flatten**
   — the rclone mount expects the `Classic` (category-folder) layout.
6. `docker compose up -d` to apply.

Without `TORBOX_WEBDAV_USER` and `TORBOX_WEBDAV_PASS`, the WebDAV mount
is skipped (logged as a startup warning) but the API-key-only features
— cache probes, search-add, blackhole routing — continue to work.

## TorBox content that played fine last week is suddenly gone

A show or movie backed by TorBox stops playing, the file has vanished
from `/data/torbox/`, and its library symlink is broken — nothing in
the logs except the eventual symlink cleanup/repair.

TorBox deletes stored torrents when they reach their server-side
expiry date (visible per torrent as `expires_at` in their API — plans
differ on the window, and inactivity shortens it). Zurgarr's reactive
paths (`verify_symlinks`, the library scanner) only notice *after* the
deletion, when the target is already gone.

The **Debrid Quota & Expiry** cards on the System page show, per
provider, exactly which torrents fall inside the warning window
(default 7 days, `DEBRID_EXPIRY_WARN_DAYS`), and a
`debrid_expiry_warning` notification fires when new content enters the
window (subscribe via `NOTIFICATION_EVENTS`). When you get the warning:
play or re-download the listed items on TorBox to refresh their
activity, or accept that the arrs will re-acquire them after expiry.
The sweep runs every 6 h (`DEBRID_QUOTA_INTERVAL`) and can be
triggered manually from the System page ("Run sweep now" on the quota
card). Real-Debrid does not publish per-torrent expiry, so only account
expiry and storage totals can be shown for RD.

An expired torrent (and one TorBox marks "reported missing") stays in
your TorBox account list with nothing behind it. Zurgarr leaves it out
of the library, and Wanted recovery fetches the title from another
cached release. It won't add that same release again while the dead
copy is listed: the log says `... is only an expired copy in the TB
account` and moves on, and when every cached release is a dead copy it
warns `every TB-cached release is only an expired copy`. Delete those
torrents in TorBox's web UI to let it add a fresh copy. A Sonarr/Radarr
grab of a release whose only copy is dead is reported back as failed,
so the arr blocklists it and picks another one.

## Docker Desktop: mount propagation error

Docker Desktop doesn't support the `rshared` mount propagation rclone
needs. Options:

- Use a Linux VM, WSL2, or bare-metal Docker.
- The [upstream pd_zurg wiki](https://github.com/I-am-PUID-0/pd_zurg/wiki/Setup-Guides)
  has WSL2 setup instructions — most steps still apply.

## Plex not seeing debrid content

- The Plex library must point to the rclone mount shared from Zurgarr
  (the `./mnt:/data:shared` bind in `docker-compose.yml`).
- If your Plex container uses `depends_on: service_healthy`, make sure
  Zurgarr's healthcheck is passing first.
- Try `PLEX_REFRESH=true` with `PLEX_MOUNT_DIR` set to the mount path
  **as Plex sees it** (not the path inside the Zurgarr container).

## A requested title stays Wanted: "result(s) in neither English nor …"

Symptom: a title stays in Wanted although copies exist, and the log says
`Wanted recovery dropped N/M result(s) in neither English nor Korean` (or
`not in English`).

Cause: Wanted recovery only adds a copy in the title's quality-profile
language or the title's original language — never a dub into a third language
(a Russian copy of an English series, a German dub of a Korean film). Every
cached copy it found was such a dub. Untagged and MULTi copies count as the
original language.

Fix: nothing, if you don't want the dub — it looks again after 6 hours and
Sonarr/Radarr keep searching. To accept other languages for one title, give it
a profile whose language is "Any" in Radarr (or, in Sonarr, a profile without
a "Language: Not Original" custom format scored below the minimum).

## A strange title appears in the Library (a pack, a foreign name) and the film stays Wanted

Symptom: the Library page lists a cloud-only title you never asked for — a
collection, or a foreign name such as "Atividade Paranormal Dual Trilogia" —
while the film it was for stays Wanted; Activity may show "Rejected — not
what was wanted: 3 films in one download, not the single film wanted".

Cause: Wanted recovery added a cached copy whose name looked right but whose
contents weren't the film (a Portuguese trilogy of the first three films for
the single 2009 *Paranormal Activity*). zurgarr can't link a three-film pack
to one film, so it sat in the debrid account. It got picked because the
release year check ignored the film's second year (Radarr: 2009, premiered and
named 2007), which threw out almost every proper copy.

Fix: none needed now. Wanted recovery counts a film's second year (Radarr's
"secondary year"), skips packs (trilogy, "Pack", "2in1", "Series 1-4") and
sequels ("Title 2", "Title II", "Part Two") for a single film, and checks what
an add delivered: three numbered films of one series ("X 1", "X 2", "X 3"), or
the plain title beside "X 2", for one film — or episode files that all name an
episode and none of them the one wanted — are removed from the debrid account
when the add provably made them (one already in the account is kept) and never
added for that title again. If a verdict looks wrong, Retry the title on the
Stuck tab (Activity → Stuck) to undo it. Versions of one film, extras, and
file names that don't say which film or episode they are never count against
an add, and a rejected copy can still be added from the search page or for
another title. A leftover from before this change can be deleted from the
Library page (Remove) or from your debrid account directly.

## Plex shows a title but Sonarr/Radarr still say it's missing

Symptom: a movie or episode zurgarr linked plays in Plex, but Radarr/Sonarr
show it as missing, and their log says `Couldn't import file … Could not find
file '/mnt/debrid_torbox/…'` (or your debrid target path).

Cause: Sonarr/Radarr follow the link through their own host's view of the
debrid mount. When that is a separate rclone mount (another machine, its own
directory cache), it can list a new TorBox folder a little later than zurgarr
does — and zurgarr links a TorBox copy within a minute of TorBox listing it.
A rescan that lands in between finds a link to nothing and skips it.

What zurgarr does: after asking for the rescan it checks, 1, 2, 4 and 8
minutes later, whether Sonarr/Radarr now list the file, and asks again if not.
Every library scan also asks again (at most every 30 minutes per title; after
three tries, once a day, until they list it) for linked titles they still
don't list, as long as the link plays and they aren't downloading it. To nudge one yourself, use
Rescan in Sonarr/Radarr. If it keeps happening, check the arr host's own
debrid mount (`ls` the folder there).

## A TorBox grab is ready but takes a long time to reach Plex

Symptom: the log says `Torrent ready: … via torbox`, but five minutes later
`not on mount after 300s — confirmed ready on torbox, handing off to library
scanner`, and the title shows up in Plex much later (the Activity page says
"Ready on torbox, mount slow — handed to library scanner").

Cause: TorBox's WebDAV file listing can include a new torrent several
minutes after its API reports it ready, and the TorBox mount only re-reads
that listing every `TORBOX_RCLONE_DIR_CACHE_TIME` (2h) on its own.

What zurgarr does (TorBox grabs): while it waits for a grab it re-reads the listing every
30 seconds (at most one listing per 15 seconds across all grabs, so TorBox
doesn't rate-limit it). If the wait (`BLACKHOLE_MOUNT_POLL_TIMEOUT`) runs out,
it hands the title to the library scan as a safety net but keeps watching it
every 2 minutes for up to 2 hours, and runs the library scan the moment it
appears — which links it, tells Sonarr/Radarr and refreshes Plex. Before this,
such titles waited for the next hourly scan or longer. Copies zurgarr adds to
TorBox itself — Wanted recovery and the search page's Add button — are watched
the same way (they used to wait for the mount's 2-hour re-read); a restart
mid-watch leaves them to the scheduled scan. To nudge one yourself, run
`library_scan` from System → Tasks.

To skip the wait altogether, turn on `TORBOX_FAST_LANE` (see the next entry):
copies zurgarr adds are then linked within about a minute, before TorBox lists
them.

## A new TorBox title's link points at `/mnt/debrid_torbox_fast`

That's the TorBox fast lane (`TORBOX_FAST_LANE`), working as intended. A copy
zurgarr adds to TorBox is linked through zurgarr's own folder, built from the
TorBox API, because TorBox's WebDAV lists it 2–10 minutes later. Once TorBox
has listed the whole folder on two reads 30 minutes apart, zurgarr moves the
link to `/mnt/debrid_torbox` — same link path, same file, so Plex and
Sonarr/Radarr notice nothing — and the System → Tasks `fast_lane_switchback`
job says so.

If fast-lane titles don't play:

- **The Plex host and the Sonarr/Radarr host both need the fast-lane mount** at
  `BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX_FAST` (default
  `<BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX>_fast`). On the Plex host it's
  zurgarr's own mount (`/data/<TORBOX_MOUNT_NAME>_fast` in the container);
  the Sonarr/Radarr host mounts zurgarr's fast-lane WebDAV on
  `TORBOX_FAST_LANE_PORT` (default 9098) with rclone. That WebDAV needs a login:
  user `zurgarr`, with a password zurgarr generates once and keeps in
  `/config/fast_lane_auth.json` (the same obscured password is in the
  `[torbox_fast]` section of `/config/rclone.config`).
- **A title still in the fast lane after a day** gets a warning in Activity
  ("Still in the TorBox fast lane after a day"): TorBox's WebDAV doesn't list
  it under a name zurgarr can match (some unicode or special characters are
  renamed). It keeps playing from the fast lane. Check the TorBox mount for the
  folder under another name.
- A copy zurgarr can't get a TorBox download link for — TorBox errors, or
  zurgarr's limit of 10 download-link requests a minute — skips the fast lane
  and takes the normal path. So does every new copy while the fast mount is
  down (System → Tasks, `mount_liveness`, says "Fast lane: …").
- **Turning the fast lane off is safe:** titles still in it move to the TorBox
  mount as soon as TorBox lists them (the `fast_lane_switchback` task keeps
  running until the lane is empty), and link checks repoint any fast-lane link
  left behind at TorBox's copy.

## New shows/movies only appear in Plex after a manual scan

Symptom: content downloads fine and shows up in Sonarr/Radarr (and on
disk), but Plex doesn't show it until you manually scan the library.
It's intermittent — some titles appear on their own, others don't.

Cause: nothing was telling Plex to scan. Content the library scanner
symlinks into the arr's media folder is discovered by a Sonarr/Radarr
*disk rescan* (`RescanSeries`/`RescanMovie`), not an import — so the
arr's own "Update Library" Plex connection (which only fires on import)
never triggers for it. Zurg's `on_library_update` hook only covers
RealDebrid content, not the separate TorBox rclone mount. And Plex's own
"scan my library automatically" relies on filesystem change events that
don't propagate through rclone/FUSE mounts. So TorBox/scanner-delivered
titles land on disk with no scan trigger — while content Sonarr/Radarr
genuinely *imports* still refreshes Plex via the arr connection, which is
why it looks intermittent.

Fix: set `PLEX_REFRESH=true` (plus `PLEX_ADDRESS` and `PLEX_TOKEN`). The
library scanner then asks Plex to refresh the affected sections (show
sections when shows were symlinked, movie sections for movies) after it
creates the symlinks — once per scan cycle, only when something new was
added. Plex's scanner is incremental, so it only processes changed files.

Stopgap without this: enable Plex's "Scan my library periodically" on the
TV/Movie libraries so scanner-delivered content is picked up on a
schedule instead of never.

## Sonarr says `hasFile=false` right after a scan but imports correctly a minute later

Symptom: a fresh grab lands, the library scanner creates the symlink in
`/local_media/tv/<show>/Season XX/...` (or the Radarr equivalent), and
zurgarr's logs show `Triggered Sonarr rescan for <title>`. Sonarr's own
log shows `Scanning <show>` followed by `Completed scanning disk` with
zero imports. A few minutes later — or if you click "Refresh & Scan"
manually — Sonarr imports the file cleanly.

Cause: when the symlink target lives on an NFS share that Sonarr/Radarr
reads (typical when the arr container is on a different host from the
debrid mount), the arr-side kernel attribute cache hides the just-created
symlinks for ~30-60 seconds. The rescan walk runs *before* the cache
refreshes, sees nothing new, and completes successfully — Sonarr then
won't re-scan that show until the next library_scan cycle (default 1h)
re-triggers it.

Fix: set `LIBRARY_RESCAN_NFS_DELAY=30` (or whatever your NFS attribute-
cache TTL is — `actimeo=` on the mount, default usually 30-60s). The
library scanner will sleep that many seconds between symlink creation
and the arr rescan trigger, giving the cache time to invalidate.

Local-filesystem arr-side libraries don't need this (the file is visible
immediately) — keep the default `0`. Clamped to `[0, 300]` so a typo
can't stall the scan loop indefinitely.

## A download for one show is stuck under a same-name show in Sonarr ("Not an upgrade")

Symptom: Sonarr's Activity queue shows a blackhole download as import
blocked, filed under a different show with the same name — e.g. a
"Dark.Matter.S02E07…" release grabbed for *Dark Matter (2024)* sitting
under *Dark Matter (2015)* with "Not an upgrade for existing episode
file(s)". The episode stays missing and Sonarr keeps re-grabbing it.

Cause: Sonarr ties a Torrent Blackhole download to its grab by re-reading
the release name, and a name without a year matches the older show.

Fix: nothing to do — every 15 minutes zurgarr re-imports such a download
into the show Sonarr grabbed it for (Activity: "Import Redirected"), the
same for Radarr movies. It only acts when the grabbed show or movie has
the same name as the one the download was filed under and the files are
named for it, and never replaces an episode or movie that already has a
file (nor touches a show that uses scene numbering); those stay in the
queue for you to import or remove. When Sonarr/Radarr
already imported the download into the wrong show without complaint,
zurgarr can't undo it and shows a "Misfiled Import" warning instead —
delete that episode file in Sonarr and the right show's missing-episode
search picks it up again. Downloads zurgarr handled before upgrading to
this version, multi-season packs split into per-season folders, and imports
made while zurgarr was stopped aren't covered.

## Plex shows the same episode or movie two or more times

Symptom: an episode (or movie) in Plex has several versions — the same
thumbnail repeated, or "2 versions" — and the extra copies sit in the
show's folder under the raw release name, or in a second folder named
like the show without its year (`Ted Lasso` beside `Ted Lasso (2020)`).

Cause: before this version, zurgarr linked debrid content it thought was
missing by file name only. Sonarr/Radarr rename what they import, so
zurgarr added a second link beside the arr's copy, and made its own folder
when it couldn't match a title (or couldn't reach the arr).

Fix: zurgarr now links an episode or movie only when Sonarr/Radarr say it
has no file and the folder holds no copy, and never for a title the arr
doesn't have. To clear duplicates that already exist, set
`LIBRARY_DUPLICATE_TIDY=true`: every 6 hours it removes debrid links that
duplicate the copy the arr tracks (only symlinks at least 15 minutes old,
only when the kept copy plays, never while Plex can't be read) and removes
the leftover version in Plex; a removed link's subtitle file is moved aside,
not deleted. Every removal is written
to `/config/duplicate_tidy_manifest.tsv`; `scripts/dedup_library.py undo
--manifest <file>` puts them back. Copies in folders the arr doesn't own
are handled by the one-time `scripts/dedup_library.py` clean-up (preview
with `plan` first).

## Duplicate tidy stopped: "a kept copy disappeared"

Symptom: the log (and a `health_error` notification) says `Duplicate tidy
STOPPED: a kept copy disappeared`, and the `duplicate_tidy` task reports an
error on every run.

Cause: during a clean-up run (the scheduled tidy or
`scripts/dedup_library.py`), a copy it had kept — the one Sonarr/Radarr
track — stopped existing. That's never routine, so everything stops before
anything else is touched. An upgrade or rename by Sonarr/Radarr at that
moment also looks like this.

Fix: check the titles named in the log line — first Sonarr/Radarr's
history for an upgrade or rename; then a rescan of the series/movie shows
what's missing (the next library scan relinks a debrid copy when one
exists). Then delete `/config/duplicate_tidy_halted.json`; the tidy resumes
on its next run and finishes the Plex follow-ups it had saved.

## Duplicate clean-up: "Sonarr/Radarr may hold the wrong file"

Symptom: the log says `[dedup] Not removing N extra copies of '<title>' —
Radarr's file is from 1973, the film from 2025; Radarr may hold the wrong
file` (or `Sonarr's file for S05E08 holds S05E07`, or `… is named for
'<another show>'`), or a `scripts/dedup_library.py plan` lists
`arr-file-mismatch` rows. Typically the movie or episode plays the wrong
film or episode, or is missing from Plex.

Cause: the file Sonarr/Radarr has on record for that title looks like
another title — read from the release name its link points to (or its
season pack's folder), which a rename doesn't change. The duplicate
clean-up keeps the arr's file and removes the others, so it leaves this
title alone: one of the other copies may be the right one. The warning
shows once per title until zurgarr restarts; later runs log it at debug
level.

Fix: in Sonarr/Radarr, open the title and check its file. If it's the
wrong one: make sure the right copy is still in the folder (or will be
re-downloaded), delete the wrong file there (for a link this removes only
the link), rescan the series/movie so the arr picks up the right copy, and
turn monitoring back on — Radarr unmonitors a movie when its file is
deleted. Then rescan the folder in Plex. A title that is right as it is
(a release named with a year the movie database doesn't list, or under a
show name Sonarr doesn't list as an alternate title) can be left: only its
duplicates stay.

## Plex shows episodes or movies as "unavailable" after a restart

Symptom: after zurgarr restarts (or a debrid mount drops for a moment),
some episodes or movies in Plex show as unavailable, or an item lists an
unavailable version, although the file plays fine from the folder.

Cause: Plex scanned while the debrid mount was down — a restart briefly
unmounts it — and marked what it couldn't see. With Plex's "Empty trash
automatically after every scan" off, nothing is deleted, but the mark stays
until Plex rescans that folder, and its scanner skips folders it thinks
haven't changed.

Fix: with `PLEX_REFRESH=true`, zurgarr checks Plex 10 minutes after it
starts and every 3 hours after that. For each version Plex marks
unavailable whose file is back (a debrid link whose file is on a mount that
answers, or a real file), it bumps the folder's modified time and asks Plex
to rescan just that folder — up to 100 folders a run; Activity shows "Plex
rescan" for the versions that cleared. A folder that also holds a link to a
mount that isn't answering yet waits for a later run, a folder whose marks
didn't clear in two runs is retried after a day, and nothing runs while Plex's "Empty
trash automatically after every scan" is on (with it on, Plex deletes such
versions itself). Versions whose file is really gone are left for you to
remove (Plex: Settings → Troubleshooting → Empty Trash). To clear marks straight away,
run the `plex_unavailable_rescan` task from the System page.

## Plex shows a red trash can on a poster although the show plays

Symptom: a show or movie poster in Plex is dimmed with a red trash can,
yet every episode plays.

Cause: Sonarr or Radarr upgraded a file. They delete the old file when
they import the better one; Plex adds the new copy but keeps the old one
as a missing version, and with "Empty trash automatically after every scan"
off it stays until the trash is emptied. One such episode puts the trash
can on the whole show.

Fix: with `PLEX_REFRESH=true`, the Plex rescan task (10 minutes after
start, then every 3 hours) removes such a version once Plex has marked it
for at least a day, nothing is left at its path, and the same episode or
movie has another version in the same folder that plays — up to 200 a run;
Activity shows "Plex clean-up". It needs Plex's "Allow media deletion"
(Settings → Library) on and one Plex library per type (movies, shows);
otherwise the task result says why and nothing is removed. It also waits
while the duplicate tidy is stopped. A version whose link is still there
but whose debrid file is missing is a mount outage, not an upgrade, and is
rescanned instead (entry above). An item with no other playable version —
the file is really gone — is left alone: get it again in Sonarr/Radarr, or
remove it yourself (Plex: the library's ⋯ menu → Empty Trash). To clear
them straight away, run the `plex_unavailable_rescan` task from the
System page.

If the task result says the clean-up is stopped, a kept copy disappeared
right after an old version was removed — the alert and the log name the
Plex item. Check that title plays (and Sonarr/Radarr's history for it),
then delete `/config/plex_cleanup_halted.json` to resume.

## "Remove cloud copy" on a movie deletes nothing: "only copy of this movie"

Symptom: choosing "Prefer Local" (or removing the cloud copy) on a movie
says nothing was deleted because the cloud copy is the movie's only copy.

Cause: zurgarr didn't find a real local copy of that film. It deletes a
movie's debrid copy only when the movie's local folder holds a non-empty
video file that is not a link (a link into a debrid mount is the cloud copy
itself) and not an extra (a `-trailer`, `-sample`, … file), and the folder
names the same film — same title and, when known, same year. A local
*Dune (1984)* never vouches for *Dune (2021)*; with two same-named films
and no year, nothing is deleted.

Fix: get the local copy first — download it locally (Radarr), then try
again. If you saved "Prefer Local", the cloud copy is removed once the
local file is in place, when preferences are enforced (automatically with
`LIBRARY_PREFERENCE_AUTO_ENFORCE=true`, or by running the
`enforce_preferences` task). If the message names a debrid account that
couldn't be queried, try again once it answers. If you really mean to
delete the movie, remove it in Radarr.

## Sonarr/Radarr requests fail with "Try again" (temporary failure in name resolution)

Symptom: the log shows `[sonarr] Request failed for GET /api/v3/... <urlopen
error [Errno -3] Try again>` (or the same for Radarr) every so often, usually
during busy moments, and the request takes about 5 seconds to fail.

Cause: a DNS lookup was dropped somewhere between Docker's resolver, the
host's resolver and your DNS server. A LAN DNS server with a per-client rate
limit (AdGuard Home and Pi-hole have one) sees every container on the host as
a single client, so bursts of lookups go over the limit; very short TTLs on
local names (AdGuard rewrites default to 10 seconds) make it more frequent.

Fix: zurgarr retries such lookups automatically (once, a second later; the log
says "succeeded after a temporary failure" when that helped), so these are rare
and harmless. To stop them at the source, raise or turn off the
DNS server's rate limit for your Docker host's address (AdGuard Home: Settings
→ DNS settings → Rate limit) and optionally raise the minimum cache TTL.

## Blackhole: symlinks created but broken

The symlinks are absolute paths rooted at `BLACKHOLE_SYMLINK_TARGET_BASE`.
That path must resolve on every host reading the symlinks — Plex,
Sonarr, Radarr — not just inside the Zurgarr container.

- Set `BLACKHOLE_SYMLINK_TARGET_BASE` to the mount path used by your
  media-server hosts (e.g. `/mnt/debrid`).
- If hosts use different mount paths, create a symlink on each:
  `ln -s /actual/mount/path /mnt/debrid`
- Verify the rclone/WebDAV mount is accessible from the host running
  Plex/Sonarr/Radarr — try `ls /mnt/debrid/` from there.

See the [Blackhole Symlink Guide](BLACKHOLE_SYMLINK_GUIDE.md#troubleshooting)
for detailed diagnostics.

## Stuck ffprobe processes

Normal when Plex scans expired debrid links — the monitor handles it
automatically. If you see false positives during large library scans,
increase `FFPROBE_STUCK_TIMEOUT` (default 300s).

## Dashboard buttons fail with "cross-origin request rejected" behind a reverse proxy

State-changing requests (library refresh, delete, settings save, etc.)
verify the browser's `Origin` header against the request's `Host`
header (or `X-Forwarded-Host`, if your proxy sends it) — a CSRF guard
that blocks a malicious page from firing those endpoints using your
browser's saved credentials. If Zurgarr is served through a reverse
proxy or accessed by a hostname different from the one the container
sees on `Host` (e.g. `https://zurgarr.example.com` in front of
`http://192.168.1.8:8080`), the Origin won't match and the request is
rejected even though you're the legitimate operator.

A proxy that sets `proxy_set_header X-Forwarded-Host $host` (or
equivalent) is enough on its own — the guard accepts a match against
either header, so no further config is needed. Only set
`STATUS_UI_TRUSTED_ORIGINS` if your proxy does not forward the original
hostname at all: the public origin(s) the dashboard is actually
accessed from — `scheme://host[:port]`, comma-separated for more than
one (e.g. `https://zurgarr.example.com,https://zurgarr.lan`). The match
is case-insensitive, but use lowercase and omit default ports (`:443`
for `https`, `:80` for `http`) to match what browsers actually send in
the `Origin` header. Then reload config: Settings → **Save & Reload**,
or send the container a `SIGHUP`.

Direct IP:port access (no proxy, no hostname rewrite) needs no entry —
Origin and Host already match.

**If you're already locked out** (every POST/DELETE — including the
Settings-save button — 403s with "cross-origin request rejected"), the
Settings page can't save you out of it: the save action is itself a
blocked POST. Edit `STATUS_UI_TRUSTED_ORIGINS` directly in the `.env`
file on the host, then reload without going through the UI: `docker
kill -s HUP <container>` (the container picks up the new value via its
`SIGHUP` handler — no restart needed; Zurg/rclone settings are the
exception and need a container restart).

## I lost my config after a rebuild / restore from an old backup

Scheduled tar.gz archives land in `/config/backups/` (one every 24h by
default, keeping the last 7). Open the Settings page → **Backup &
Restore** → expand **Recent backups** to see them, then click
**Restore** on any entry. The current `.env`, `settings.json`,
`library_prefs.json`, and `blocklist.json` are snapshotted to
`/config/backups/pre-restore-<timestamp>/` before being overwritten, so
the restore itself is reversible — copy the snapshot files back if you
restored the wrong archive.

If the container isn't running, the archives are plain tar.gz files:
`tar -tzf /config/backups/zurgarr-backup-*.tar.gz` to inspect, `tar
-xzf ... -C /config/` to extract. The archive layout is flat (`env`,
`settings.json`, `library_prefs.json`, `blocklist.json`, `manifest.json`
— note `env` with no dot) so extract into `/config/` and rename `env` →
`.env` if restoring manually.

Disable scheduled backups by setting `CONFIG_BACKUP_INTERVAL=0`. Manual
download/restore in the Settings UI still works.

## A setting I changed in the Settings page won't save ("set in docker-compose")

The value is set on the container itself (in `docker-compose.yml` under
`environment:`, or with `docker run -e`). Container values always win, so the
Settings page refuses to change them rather than letting your edit silently
revert on the next restart. Remove the line from your compose file (or set it
there), then recreate the container: `docker compose up -d`.

## Migrating from pd_zurg

### Compose file

- Rename `container_name`, `image`, and the service key:
  `pd_zurg` → `zurgarr`. Zurgarr is built from source (see the README
  quickstart) — there is currently no prebuilt image to pull.

### Mount path

- The default rclone mount name changed from `pd_zurg` to `zurgarr`. If
  you set `RCLONE_MOUNT_NAME` explicitly, nothing changes. If you
  relied on the default, your mount path becomes `/data/zurgarr` —
  update `BLACKHOLE_RCLONE_MOUNT` and `PLEX_MOUNT_DIR` accordingly.

### Env vars (2.20.0 hard break)

Env var keys, Prometheus metric names, localStorage keys, on-disk
sidecar extensions, and the internal logger channel / log filename have
all completed their rename to the `zurgarr` / `ZURGARR` namespace as of
**2.20.0**.

Upgrading directly from pd_zurg (pre-2.19) requires user action before
first start:

- Rename any `PDZURG_LOG_*` entries in `.env` to `ZURGARR_LOG_*`.
- Rewrite Grafana / Alertmanager / recording-rule queries from
  `pd_zurg_*` to `zurgarr_*`.
- Update any external log shipper or tail pipeline keyed on the
  `PDZURG-YYYY-MM-DD.log` filename pattern to `ZURGARR-YYYY-MM-DD.log`.

The 2.19.0 release provided a dual-read / dual-emit deprecation window
for the env var and metric surfaces; 2.20.0 removed it. Users
upgrading from 2.19.x who already migrated during that window need no
further action.

Stale `/log/PDZURG-*.log` files from pre-2.20 aren't rotated or
auto-cleaned by `ZURGARR_LOG_COUNT` on the new filename — delete them
manually if disk footprint matters.

### Browser auth

Browser-saved Basic Auth credentials for `/settings` may need to be
re-saved (the auth realm changed from `pd_zurg` to `Zurgarr`).
