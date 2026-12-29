"""Task implementations for the centralized task scheduler.

Each function follows the convention: returns a dict with 'status',
optional 'message', and optional 'items' count for result tracking.
"""

import os
import re
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from utils.env import env_or_default, secret_or_env
from utils.logger import get_logger

logger = get_logger()

try:
    from utils import history as _history
except ImportError:
    _history = None

from utils.activity_format import fmt_duration_ms


# ---------------------------------------------------------------------------
# Default intervals (seconds)
# ---------------------------------------------------------------------------

_DEFAULTS = {
    'ROUTING_AUDIT_INTERVAL': 6 * 3600,       # 6 hours
    'QUEUE_CLEANUP_INTERVAL': 15 * 60,         # 15 minutes
    'LIBRARY_SCAN_INTERVAL': 3600,             # 1 hour
    'SYMLINK_VERIFY_INTERVAL': 6 * 3600,       # 6 hours
    'PREFERENCE_ENFORCE_INTERVAL': 6 * 3600,   # 6 hours
    'HOUSEKEEPING_INTERVAL': 24 * 3600,        # 24 hours
    'CONFIG_BACKUP_INTERVAL': 24 * 3600,       # 24 hours
    'MOUNT_LIVENESS_INTERVAL': 60,             # 1 minute
    # Debrid health reconciler (plan 38). 12h matches a healthy 5000-torrent
    # library producing ~5000 probes per sweep at the module's 60/min limit
    # (≈85 min) — well clear of 12h, leaving headroom for other RD traffic.
    # Power-user override via env var; not surfaced in the Settings UI.
    'DEBRID_HEALTH_INTERVAL': 12 * 3600,       # 12 hours
    # Debrid quota/expiry dashboard. Two API calls per provider per sweep
    # (account + torrent list) — cheap enough for 6h, and TorBox expiry
    # windows are multi-day so 6h leaves several warning sweeps before a
    # deletion actually lands. Power-user override via env var; not
    # surfaced in the Settings UI (DEBRID_HEALTH_INTERVAL precedent).
    'DEBRID_QUOTA_INTERVAL': 6 * 3600,         # 6 hours
}


def _get_interval(env_var):
    """Read interval from env, fall back to default. Value is in seconds."""
    val = os.environ.get(env_var)
    if val:
        try:
            seconds = int(val)
        except ValueError:
            logger.warning(f"[scheduler] Invalid {env_var}={val}, using default")
        else:
            # 0 or less would rerun the task on every scheduler tick; only the
            # backup interval uses 0 (to mean "off"), checked at its call site.
            if seconds > 0 or env_var == 'CONFIG_BACKUP_INTERVAL':
                return seconds
            logger.warning(f"[scheduler] {env_var}={val} must be above 0, using default")
    return _DEFAULTS.get(env_var, 3600)


# Zurg writes one logs/zurg-YYYY-MM-DD.log per day with no retention of its
# own; housekeeping prunes them.  Paths mirror the per-service config dirs
# in zurg/setup.py.
_ZURG_LOG_DIRS = ('/zurg/RD/logs', '/zurg/AD/logs')
_ZURG_LOG_RETENTION_DAYS = 14


# ---------------------------------------------------------------------------
# Task: Audit Download Routing (Priority 1)
# ---------------------------------------------------------------------------

def audit_download_routing():
    """Verify and fix download client/indexer tag routing in Sonarr and Radarr.

    Re-discovers routing tags, auto-tags untagged clients, fixes indexer
    routing, and tags usenet indexers to prevent debrid queue pollution.
    """
    from utils.arr_client import SonarrClient, RadarrClient

    services_checked = 0
    for ClientClass, name in [(SonarrClient, 'sonarr'), (RadarrClient, 'radarr')]:
        client = ClientClass()
        if not client.configured:
            continue
        try:
            client.audit_routing()
            services_checked += 1
            logger.info(f"[scheduler] Download routing audit complete for {name}")
        except Exception as e:
            logger.error(f"[scheduler] Routing audit failed for {name}: {e}")

    if services_checked == 0:
        return {'status': 'success', 'message': 'No arr services configured'}
    return {'status': 'success', 'message': f'Audited {services_checked} service(s)', 'items': services_checked}


# ---------------------------------------------------------------------------
# Task: Clean Stale Queue Items (Priority 1)
# ---------------------------------------------------------------------------

def _blackhole_folder_hashes(days=7):
    """Completed-folder name -> grab torrent hash for recent blackhole
    imports, from the ``blackhole_new_import`` history events.

    A TB-alt substitute is linked under the grabbed release's name but is a
    different torrent; its ``tb_cached_alt_grabbed`` event maps it back to
    the hash the arr grabbed.  A folder seen with two different grabs is
    left out — which one a queue item is can't be told.
    """
    if _history is None:
        return {}
    start = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec='seconds')
    events = _history.events_since(start)
    # Keyed by (substitute hash, drop name): one cached pack can stand in
    # for several grabs.  Both events are titled with the drop's name.
    grabbed_as = {}
    for ev in events:
        meta = ev.get('meta') or {}
        if (meta.get('cause') == 'tb_cached_alt_grabbed'
                and meta.get('info_hash') and meta.get('rejected_info_hash')):
            grabbed_as[(str(meta['info_hash']).upper(), ev.get('title'))] = \
                str(meta['rejected_info_hash']).upper()
    seen = {}
    for ev in events:
        meta = ev.get('meta') or {}
        if (meta.get('cause') == 'blackhole_new_import'
                and meta.get('folder') and meta.get('info_hash')):
            h = str(meta['info_hash']).upper()
            seen.setdefault(meta['folder'], set()).add(
                grabbed_as.get((h, ev.get('title')), h))
    return {folder: next(iter(hashes)) for folder, hashes in seen.items()
            if len(hashes) == 1}


# Per arr, the start (epoch) of the last misfiled-import check that got an
# answer; the next check reads imports from there, so a long sweep or an arr
# that didn't answer leaves no gap.
_last_misfiled_check = {}


def clean_stale_queue_items():
    """Remove downloadClientUnavailable queue items older than 2 minutes,
    and re-import (or report) blackhole downloads the arr filed under the
    wrong title."""
    from utils.arr_client import SonarrClient, RadarrClient, _GRAB_LOOKBACK

    clients = [(c, name) for c, name in ((SonarrClient(), 'sonarr'),
                                         (RadarrClient(), 'radarr'))
               if c.configured]
    folder_hashes = {}
    if clients:
        try:
            folder_hashes = _blackhole_folder_hashes()
        except Exception as e:
            logger.error(f"[scheduler] Could not read blackhole imports from history: {e}")
    now = time.time()

    total_removed = 0
    total_redirected = 0
    for client, name in clients:
        try:
            removed = client.clean_all_stale_queue_items(max_age_seconds=120)
            total_removed += removed
            if removed:
                logger.info(f"[scheduler] Cleaned {removed} stale queue items from {name}")
        except Exception as e:
            logger.error(f"[scheduler] Queue cleanup failed for {name}: {e}")
        try:
            total_redirected += len(client.redirect_misfiled_imports(folder_hashes))
        except Exception as e:
            logger.error(f"[scheduler] Misfiled-import redirect failed for {name}: {e}")
        last = _last_misfiled_check.get(name)
        since = (max(last - 60, now - _GRAB_LOOKBACK) if last is not None
                 else now - 2 * _get_interval('QUEUE_CLEANUP_INTERVAL'))
        try:
            if client.find_misfiled_imports(folder_hashes, since) is not None:
                _last_misfiled_check[name] = now
        except Exception as e:
            logger.error(f"[scheduler] Misfiled-import check failed for {name}: {e}")

    message = f'Removed {total_removed} stale items'
    if total_redirected:
        message += f', redirected {total_redirected} misfiled import(s)'
    return {'status': 'success', 'message': message, 'items': total_removed + total_redirected}


# ---------------------------------------------------------------------------
# Task: Library Scan (Priority 1)
# ---------------------------------------------------------------------------

def _publish_scan(scanner, data):
    """Put a finished scan's read in the UI cache — unless its effects changed
    things (the cache was invalidated so the next read shows them) or a
    refresh() published a newer read meanwhile."""
    with scanner._lock:
        if getattr(scanner, '_last_scan_changed', False):
            return
        if scanner._cache_time and scanner._cache_time > getattr(
                scanner, '_last_scan_read_started', float('-inf')):
            return
        scanner._cache = data
        scanner._cache_time = time.monotonic()


# Every check reads Radarr's/Sonarr's whole lists (their 120s cache has
# lapsed by then), so not more often than this.
_NEW_REQUEST_CHECK_INTERVAL = 300
_NEW_REQUEST_GRACE_S = 120       # the arr searches when a title is added; give it time
_NEW_REQUEST_WINDOW_S = 3600     # older titles are the hourly Wanted pass's
# (kind, arr id) -> epoch handled: a Wanted pass queued for it, or the arr
# grabbed it (the blackhole's turn).  In memory: after a restart, titles
# added in the last hour may be checked once more — harmless.
_new_request_seen = {}


def _new_requests_without_grab(kind, client, items, now):
    """Titles added to the arr in the last ``_NEW_REQUEST_WINDOW_S`` (past
    the grace for its own search) that are still wanted and that it grabbed
    nothing for.  None when its grab history can't be read."""
    from utils.library import _iso_epoch, _radarr_movie_out
    fresh = []
    for it in items or ():
        if not isinstance(it, dict) or not it.get('monitored'):
            continue
        if kind == 'movie':
            if it.get('hasFile') or not _radarr_movie_out(it):
                continue
        else:
            stats = it.get('statistics') or {}
            if stats.get('episodeFileCount') or not stats.get('episodeCount'):
                continue
        added = _iso_epoch(it.get('added'))
        if added is None or not (_NEW_REQUEST_GRACE_S <= now - added <= _NEW_REQUEST_WINDOW_S):
            continue
        if (kind, it.get('id')) in _new_request_seen:
            continue
        fresh.append((it, added))
    if not fresh:
        return []
    grabbed = client.recent_grab_ids(min(a for _, a in fresh))
    if grabbed is None:
        return None
    for it, _ in fresh:
        if it.get('id') in grabbed:      # the blackhole handles a turned-down grab
            _new_request_seen[(kind, it.get('id'))] = now
    fresh = [it for it, _ in fresh if it.get('id') not in grabbed]
    if not fresh:
        return []
    # Its own search may still be running (slow indexers, a busy queue) —
    # recovering now could add a copy just before it grabs one.
    searching = client.searching_ids()
    if searching is None:
        return None
    return [it for it in fresh if it.get('id') not in searching]


def new_request_check():
    """A title just added to Sonarr/Radarr (an Overseerr request, an import
    list, a manual add) whose own search grabbed nothing — every release
    rejected by the profile, or no results: run the library scan's Wanted
    recovery now instead of at its next hourly pass.  A title the arr did
    grab goes through the blackhole, which does the same when it turns the
    grab down.  Each title once."""
    from utils.library import (wanted_recovery_possible,
                               _get_radarr_movies_list, _get_sonarr_series_list)
    if not wanted_recovery_possible():
        return {'status': 'skipped', 'message': 'Wanted recovery is off or has no search '
                                                'source or debrid key'}
    from utils.arr_client import get_download_service
    now = time.time()
    for k in [k for k, t in _new_request_seen.items() if now - t > _NEW_REQUEST_WINDOW_S]:
        del _new_request_seen[k]
    found = []
    for kind, svc_name, fetch in (('movie', 'radarr', _get_radarr_movies_list),
                                  ('show', 'sonarr', _get_sonarr_series_list)):
        try:
            client, svc = get_download_service(kind)
            if not client or svc != svc_name:
                continue
            fresh = _new_requests_without_grab(kind, client, fetch(client), now)
        except Exception as e:
            logger.debug(f"[scheduler] new-request check for {svc_name}: {e}")
            continue
        for it in fresh or ():
            found.append((kind, it))
    if not found:
        return {'status': 'success', 'message': 'No new requests waiting'}
    from utils.blackhole import _request_wanted_scan
    if not _request_wanted_scan(
            None, reason='new request(s) Sonarr/Radarr grabbed nothing for'):
        # one is already queued, and may have read the arrs before these
        # titles — look again next run
        return {'status': 'success', 'message': 'A library scan is already queued'}
    for kind, it in found:
        _new_request_seen[(kind, it.get('id'))] = now
    titles = ', '.join(it.get('title') or '?' for _, it in found)
    logger.info(f"[scheduler] Sonarr/Radarr grabbed nothing for new request(s): {titles} — "
                f"running Wanted recovery now")
    return {'status': 'success',
            'message': f'Wanted recovery started for {len(found)} new request(s)'}


_FAST_LANE_SWITCHBACK_INTERVAL = 120


def fast_lane_switchback():
    """TorBox fast lane: move links to the TorBox mount for torrents TorBox's
    WebDAV now lists stably (utils/fast_lane_switchback.py)."""
    from utils.fast_lane_switchback import run_switchback
    done = run_switchback()
    if not any(done.values()):
        return {'status': 'success', 'message': 'Fast lane empty'}
    return {'status': 'success',
            'message': (f"{done['switched']} moved to the TorBox mount, {done['waiting']} waiting, "
                        f"{done['dropped']} left the account, {done['unmatched']} unmatched")}


def library_scan():
    """Scan debrid mount and local library, auto-create symlinks, trigger rescans."""
    from utils.library import get_scanner

    scanner = get_scanner()
    if scanner is None:
        return {'status': 'error', 'message': 'Library scanner not initialized'}

    data = scanner.scan()
    _publish_scan(scanner, data)

    movies = len(data.get('movies', []))
    shows = len(data.get('shows', []))
    duration_ms = data.get('scan_duration_ms', 0)

    dur_str = fmt_duration_ms(duration_ms) or '0ms'

    if _history:
        # Symlinks-created count isn't returned by scan() today; the scanner
        # logs per-title symlink_created events separately, so leave it 0
        # here rather than fabricate.
        _history.log_event('task_completed', 'Library Scan', source='scheduler',
                           detail=f'{movies} movies, {shows} shows ({dur_str})',
                           meta={'cause': 'task_library_scan',
                                 'movies': movies, 'shows': shows,
                                 'duration_ms': duration_ms})

    # Record a daily recovery snapshot (upsert-by-day) for the TB-viability
    # time series. Best-effort: snapshotting must never break the scan.
    try:
        from utils import recovery as _recovery
        _recovery.record_snapshot(data)
    except Exception as e:
        logger.debug(f"[scheduler] Recovery snapshot failed: {e}")

    return {
        'status': 'success',
        'message': f'{movies} movies, {shows} shows ({dur_str})',
        'items': movies + shows,
    }


# ---------------------------------------------------------------------------
# Task: Verify Symlinks (Priority 1)
# ---------------------------------------------------------------------------

MEDIA_EXTENSIONS = {'.mkv', '.mp4', '.avi', '.mov', '.wmv', '.flv', '.ts', '.m4v', '.webm'}

# Track recently re-triggered arr search IDs to prevent search storms.
# Shared by verify_symlinks (repair), library
# symlink cleanup, and debrid_health remediation — each of those runs in
# its own daemon thread off the task scheduler, so every read/write of
# _retrigger_history must hold _retrigger_history_lock. The lock is held
# only for the in-memory ops (membership check + insert + delete); arr
# API calls happen OUTSIDE the lock to avoid serialising network I/O
# across unrelated tasks.
# Key: ('sonarr', ep_id) or ('radarr', movie_id), Value: epoch time of last trigger.
_retrigger_history = {}
_retrigger_history_lock = threading.Lock()
_RETRIGGER_COOLDOWN = 7200  # 2 hours — don't re-trigger the same item within this window

# Single-episode release pattern (S##E## with NO trailing E/digit/-, so
# multi-ep releases like S01E04E05 or S01E04-05 don't match and fall
# back to season-wide search). Used by force_episodes path to restrict
# the search to the exact ep that was filter-blocked, instead of
# triggering an N-episode search storm for a 200-ep anime season when
# only one ep was actually affected.
_SINGLE_EP_RE = re.compile(r'[.\s]S\d{1,2}E(\d{1,4})(?![E\d-])', re.IGNORECASE)


def _prune_retrigger_history():
    """Remove expired entries from the retrigger cooldown dict."""
    now = time.time()
    with _retrigger_history_lock:
        stale = [k for k, v in _retrigger_history.items() if now - v > _RETRIGGER_COOLDOWN]
        for k in stale:
            del _retrigger_history[k]

# Local library mount health tracking
_local_library_baselines = {}   # {label: True} — had real files on previous check
_local_library_alerted = {}     # {label: True} — alert already sent for this incident


def _cleanup_empty_parents(deleted_path, stop_at):
    """Remove parent directories that contain no media files, up to *stop_at*.

    After a symlink is deleted, its parent dir (e.g. "Movie Name (2025)/")
    may still contain Radarr/Sonarr metadata (.nfo, .jpg) but no video files.
    If left behind, the library scanner misclassifies it as local content and
    blocks symlink recreation.  Walk upward, removing dirs that lack media
    files, until we hit the library root.
    """
    parent = os.path.dirname(deleted_path)
    while parent and parent != stop_at and parent.startswith(stop_at + '/'):
        try:
            has_media = False
            for entry in os.scandir(parent):
                if os.path.splitext(entry.name)[1].lower() in MEDIA_EXTENSIONS:
                    has_media = True
                    break
            if has_media:
                break
            shutil.rmtree(parent, ignore_errors=True)
            logger.debug(f"[scheduler] Cleaned up empty dir: {parent}")
            parent = os.path.dirname(parent)
        except OSError:
            break


def _flat_link_bases():
    """The link bases whose mounts have no category folders: TorBox's."""
    from utils.debrid_routing import TORBOX, TORBOX_FAST, symlink_target_base_for_debrid
    bases = set()
    for debrid in (TORBOX, TORBOX_FAST):
        base = (symlink_target_base_for_debrid(debrid) or '').strip()
        if base:
            bases |= {os.path.normpath(base), os.path.realpath(base)}
    return bases


def _extract_release_info(target, debrid_prefixes):
    """Extract release name, relative file path, and category from a symlink target.

    Two layouts are recognised:
    - Zurg (RD/AD): ``<base>/<category>/<release>/<rel_file>`` →
      returns ``('<release>', '<rel_file>', '<category>')``.
    - TorBox flat: ``<base>/<release>/<rel_file>`` →
      returns ``('<release>', '<rel_file>', '')`` (empty category).

    A target under TorBox's link base is flat whatever its depth: a pack can
    have folders of its own (``<release>/Season 03/<file>``).

    Returns ``(None, None, None)`` if the target can't be parsed.
    """
    remainder = None
    for prefix in debrid_prefixes:
        if target.startswith(prefix):
            remainder = target[len(prefix):]
            flat = prefix.rstrip('/') in _flat_link_bases()
            break
    if not remainder:
        return None, None, None

    parts = remainder.split('/')
    # Path traversal rejected up-front so neither layout branch has to
    # repeat the check.  An empty path component (``//`` in the target,
    # rare but possible) collapses into the wrong release slot too —
    # reject those.
    if any(seg in ('..', '') for seg in parts):
        return None, None, None

    if len(parts) >= 3 and not flat:
        # Zurg layout: <category>/<release>/<rel_file>
        return parts[1], '/'.join(parts[2:]), parts[0]
    if len(parts) >= 2:
        # TorBox flat layout: <release>/<rel_file>
        return parts[0], '/'.join(parts[1:]), ''
    return None, None, None


_SEASON_IN_FILE_RE = re.compile(
    r'(?<![a-z0-9])s(\d{1,2})[ ._-]?e\d|(?<!\d)(\d{1,2})x\d{2,3}(?!\d)', re.IGNORECASE)
_SEASON_RANGE_RE = re.compile(r'\s+(?:s|seasons?\s*)\d{1,2}\b.*$', re.IGNORECASE)
_SEASON_FOLDER_RE = re.compile(r'(?:season[ ._-]*|s)(\d{1,3})|(specials)', re.IGNORECASE)


def _season_of(path):
    """The season a file belongs to, from the folders it is in or else its
    name (``S03E01``, ``3x01``); None when neither says.  Specials are 0."""
    *folders, name = path.split('/')
    for folder in reversed(folders):
        m = _SEASON_FOLDER_RE.fullmatch(folder)
        if m:
            return int(m.group(1) or 0)
    m = _SEASON_IN_FILE_RE.search(name)
    return int(m.group(1) or m.group(2)) if m else None


def lost_season(link, owner, rel_file):
    """The season of a lost link: what the library says (its season folder
    or own name) before what the torrent's file says."""
    season = None
    if owner:
        season = _season_of(link.split('/' + owner[1] + '/', 1)[-1])
    if season is None and rel_file:
        season = _season_of(rel_file)
    return season


def _find_release_on_mount(release_name, rclone_mount):
    """Search the rclone mount for a release folder.

    Returns ``(full_path, category)`` or ``(None, None)``.

    Probes categorized Zurg dirs first (``shows/movies/anime`` then
    ``__all__`` fallback) and lastly the bare mount root — the latter
    serves TorBox's flat WebDAV mount layout, where releases live
    directly under the mount root with no category subdivision.
    """
    from utils.blackhole import MOUNT_CATEGORIES

    for category in MOUNT_CATEGORIES:
        path = os.path.join(rclone_mount, category, release_name)
        if os.path.isdir(path):
            return path, category
    path = os.path.join(rclone_mount, '__all__', release_name)
    if os.path.isdir(path):
        return path, '__all__'
    # Flat-layout fallback (TorBox).
    path = os.path.join(rclone_mount, release_name)
    if os.path.isdir(path):
        return path, ''
    return None, None


def library_owner(link, tv_root, movies_root):
    """``('show' | 'movie', folder)`` for a link in the local library — the
    title folder it sits in — else None."""
    for kind, root in (('show', tv_root), ('movie', movies_root)):
        if root and link.startswith(root.rstrip('/') + '/'):
            return kind, link[len(root.rstrip('/')) + 1:].split('/')[0]
    return None


def _in_folder(items, folder):
    """The arr item whose own folder is named *folder*, or None."""
    for item in items or ():
        if os.path.basename((item.get('path') or '').rstrip('/\\')) == folder:
            return item
    return None


def _attempt_arr_research(release_name, force_episodes=False, season=None, owner=None):
    """Trigger Sonarr/Radarr search for a lost release.

    Uses ``parse_release_name`` to identify the content, then looks it up in
    the arr library and triggers a search.  Respects the shared retrigger
    cooldown to prevent search storms.

    ``force_episodes`` skips the ``hasFile`` gate on the TV branch so the
    caller can queue a search even when Sonarr's last scan still believes
    the episode is present.  Used by ``debrid_health._remediate`` because
    the just-issued ``delete_torrent`` won't drop out of Zurg's WebDAV
    listing for ~15-30 s — Sonarr's view lags the truth, and we'd
    otherwise skip every episode in the affected release.  When the
    release name carries a single-ep pattern (``S##E##``), the search is
    further narrowed to that one episode so a single blocked ep on a
    200-ep anime season doesn't fan out to 200 search jobs; multi-ep
    and season-pack releases fall through to the season-wide scope.

    ``owner``: the lost link's ``library_owner``.  The title folder names the
    show or movie exactly; a release name often doesn't ("www.Site.org - Show
    S01E01", "Greys Anatomy", "Star Wars Andor") and the title lookup is
    exact.

    With an ``owner`` the lookup now succeeds far more often, so that search
    is kept narrow: only the lost file's season (none known: no search — the
    library scan's gap-fill covers the show), and no unaired or unmonitored
    episodes.  An unmonitored movie is searched only once Radarr no longer
    lists its file: Radarr can unmonitor a movie itself when the file goes
    (autoUnmonitorPreviouslyDownloadedMovies), so that one was just lost,
    while one that still has its file record was unmonitored by the user.

    ``season``: the lost file's season (``lost_season``).  Beats what the
    release name says: packs named ``S01-S04`` or ``Season 1-3`` read as a
    movie or as season 1.  With an ``owner`` the name's season is never used.

    On API failure the cooldown reservation is rolled back so the next
    sweep can retry instead of being silently muzzled for 2 h.

    Returns True if a search was actually triggered.
    """
    from utils.blackhole import parse_release_name
    from utils.arr_client import SonarrClient, RadarrClient, _airs_later

    name, named_season, is_tv = parse_release_name(release_name)
    if owner:
        is_tv = owner[0] == 'show'
    elif not name:
        return False
    if season is None:
        if not owner:
            season = named_season
    else:
        if not owner:
            is_tv = True
        # "Show S01-S04" comes back as "Show S01 S04"
        name = _SEASON_RANGE_RE.sub('', name or '') or name

    _prune_retrigger_history()
    now_epoch = time.time()

    if is_tv:
        client = SonarrClient()
        if not client.configured:
            return False
        series = _in_folder(client.get_all_series(), owner[1]) if owner else None
        if series:
            name = series.get('title') or name
        elif name:
            series = client.find_series_in_library(title=name)
        if not series:
            logger.debug(f"[scheduler] Repair: series '{name}' not found in Sonarr")
            return False

        if owner and season is None:
            return False
        episodes = client.get_episodes(series['id'])
        if not episodes:
            return False

        target_episode = None
        if force_episodes:
            ep_match = _SINGLE_EP_RE.search(release_name)
            if ep_match:
                target_episode = int(ep_match.group(1))

        target_eps = []
        with _retrigger_history_lock:
            for ep in episodes:
                if season is not None and ep.get('seasonNumber') != season:
                    continue
                if target_episode is not None and ep.get('episodeNumber') != target_episode:
                    continue
                if not force_episodes and ep.get('hasFile'):
                    continue
                if owner and (not ep.get('monitored') or _airs_later(ep)):
                    continue
                ep_id = ep.get('id')
                if not ep_id:
                    continue
                item_key = ('sonarr', ep_id)
                if item_key in _retrigger_history:
                    continue
                target_eps.append(ep_id)
                _retrigger_history[item_key] = now_epoch

        if not target_eps:
            return False

        try:
            client.search_episodes(target_eps, media_title=name,
                                   cause='symlink_repair_research')
        except Exception:
            with _retrigger_history_lock:
                for eid in target_eps:
                    _retrigger_history.pop(('sonarr', eid), None)
            raise

        s_label = f'S{season:02d}' if season is not None else 'all'
        ep_label = f'E{target_episode:02d}' if target_episode is not None else ''
        logger.info(
            f"[scheduler] Repair: triggered Sonarr search for '{name}' "
            f"{s_label}{ep_label} ({len(target_eps)} episodes)"
        )
        return True
    else:
        client = RadarrClient()
        if not client.configured:
            return False
        movie = _in_folder(client.get_all_movies(), owner[1]) if owner else None
        if movie:
            name = movie.get('title') or name
        elif name:
            movie = client.find_movie_in_library(title=name)
        if not movie:
            logger.debug(f"[scheduler] Repair: movie '{name}' not found in Radarr")
            return False
        if owner and not movie.get('monitored') and movie.get('hasFile'):
            return False

        item_key = ('radarr', movie['id'])
        with _retrigger_history_lock:
            if item_key in _retrigger_history:
                return False
            _retrigger_history[item_key] = now_epoch

        try:
            client.search_movie(movie['id'], media_title=name,
                                cause='symlink_repair_research')
        except Exception:
            with _retrigger_history_lock:
                _retrigger_history.pop(item_key, None)
            raise

        logger.info(f"[scheduler] Repair: triggered Radarr search for '{name}'")
        return True


# This many links removed in one pass is worth telling the user about.
MASS_REMOVAL_ALERT = 20


def report_mass_removal(source, cause):
    """Record and announce a pass that has removed ``MASS_REMOVAL_ALERT`` links.

    Called the moment the count is reached, not when the pass ends: the pass
    that removed 464 good links was cut off by a shutdown and never logged.
    """
    msg = (f'{MASS_REMOVAL_ALERT}+ library links removed in one pass — their files are '
           f'gone from the debrid mount. Check the debrid accounts if that is unexpected.')
    logger.warning(f"[{source}] {msg}")
    if _history:
        try:
            _history.log_event('cleanup', 'Many Links Removed', source=source, detail=msg,
                               meta={'cause': cause, 'deleted': MASS_REMOVAL_ALERT,
                                     'mass_removal': True})
        except Exception as e:
            logger.debug(f"[{source}] Failed to log mass removal: {e}")
    try:
        from utils.notifications import notify
        notify('health_error', 'Many Library Links Removed', msg, level='error')
    except Exception as e:
        logger.debug(f"[{source}] Mass-removal notification failed: {e}")


_DEFAULT_REMOVAL_LIMIT = 20
_HOLD_SEC = 24 * 3600       # held links still broken after this really are gone...
_HOLD_PASSES = 3            # ...if this many passes saw them broken
_held = {}      # source -> {torrent: (seconds broken, last checked or None, passes)}
_held_announced_at = None
_held_lock = threading.Lock()


def _removal_limit():
    """Dead torrents one pass may clean up after; 0 = no limit."""
    raw = (os.environ.get('SYMLINK_REMOVAL_LIMIT') or '').strip()
    try:
        return max(0, int(raw)) if raw else _DEFAULT_REMOVAL_LIMIT
    except ValueError:
        return _DEFAULT_REMOVAL_LIMIT


def _torrent_folder(target, prefixes):
    """The torrent's own folder in a link target."""
    release, rel_file, _cat = _extract_release_info(target, prefixes)
    return target[:-len(rel_file) - 1] if release else os.path.dirname(target)


def removable_links(source, links, prefixes, checked):
    """The *links* (tuples starting with link path, target) a pass may remove.

    All of them, unless more torrents than SYMLINK_REMOVAL_LIMIT broke
    recently.  Counted by torrent, not by link: one expired season pack breaks
    dozens of links and is routine, dozens of torrents gone at once usually
    means the debrid's listing is wrong — and then the links are fine.

    A held torrent stays held until it is back or its hold runs out
    (_HOLD_SEC and _HOLD_PASSES), also once few are left: a debrid can
    recover bit by bit.  A limit whose hold never ran out would lock up:
    links that really are dead stay over it for good and block every later
    cleanup.  In memory only, so a restart starts the wait again.

    The library scan and verify_symlinks each keep their own holds (they don't
    walk the same folders), but neither removes the few a debrid has left
    broken while the other still holds them: those start their own wait here.

    *checked*: the target prefixes whose mount answered this pass.  A torrent
    elsewhere wasn't looked at: it keeps its hold, and the time doesn't count.
    """
    global _held_announced_at
    limit = _removal_limit()
    now = time.monotonic()

    def torrent(link):
        return _torrent_folder(link[1], prefixes)

    with _held_lock:
        before = _held.pop(source, {})
        seen = {}
        for t in {torrent(link) for link in links}:
            age, last, passes = before.get(t, (0, None, 0))
            seen[t] = (age if last is None else age + now - last, now, passes + 1)
        unchecked = {t: (age, None, passes) for t, (age, _last, passes) in before.items()
                     if limit and t not in seen and not t.startswith(tuple(checked))}
        waiting = {t for t, (age, _last, passes) in seen.items()
                   if age < _HOLD_SEC or passes < _HOLD_PASSES}
        over = len(waiting) > limit
        if not limit:
            waiting = set()
        elif not over:
            # new ones are routine again; held ones aren't, whoever holds them
            waiting &= set(before).union(*_held.values())
        still = {**unchecked, **{t: seen[t] for t in waiting}}
        if still:
            _held[source] = still
        elif not _held:
            _held_announced_at = None
        if not waiting:
            return links
        announce = over and (_held_announced_at is None
                             or now - _held_announced_at >= _HOLD_SEC)
        if announce:
            _held_announced_at = now
    kept = [link for link in links if torrent(link) in waiting]
    msg = (f'{len(kept)} library links look broken at once, from {len(waiting)} torrents '
           f'(limit {limit}) — keeping them for now. If the debrid is having trouble they '
           f'work again by themselves; those still broken after about a day are removed. '
           f'To remove them sooner, set SYMLINK_REMOVAL_LIMIT to 0.')
    if over:
        logger.warning(f"[{source}] {msg}")
    if announce:
        for link in kept[:20]:
            logger.info(f"[{source}] Looks broken, kept: {link[0]} -> {link[1]}")
        if _history:
            try:
                _history.log_event('cleanup', 'Link Removal Held', source=source, detail=msg,
                                   meta={'cause': 'symlink_removal_held', 'links': len(kept),
                                         'torrents': len(waiting), 'limit': limit})
            except Exception as e:
                logger.debug(f"[{source}] Failed to log held removal: {e}")
        try:
            from utils.notifications import notify
            notify('health_error', 'Library Link Removal Held', msg, level='error')
        except Exception as e:
            logger.debug(f"[{source}] Held-removal notification failed: {e}")
    return [link for link in links if torrent(link) not in waiting]


def drop_unanswering(source, broken, mount_of, healthy, mount_health):
    """*broken* without the links of mounts that no longer answer — those
    only look broken because their mount dropped during the pass.  Marks
    those mounts down in *mount_health*."""
    from utils.processes import is_shutting_down
    stopping = is_shutting_down()
    for m, was_up in mount_health.items():
        if was_up and (stopping or not healthy(m)):
            mount_health[m] = False
            logger.warning(f"[{source}] {m} stopped answering during the link check — "
                           f"keeping its links")
    return [b for b in broken if mount_health.get(mount_of(b))]


def _debrid_link_target(link):
    """Where *link* points, relative targets resolved; None when it isn't a
    link (any more)."""
    try:
        target = os.readlink(link)
    except OSError:
        return None
    if os.path.isabs(target):
        return target
    return os.path.realpath(os.path.join(os.path.dirname(link), target))


def verify_symlinks():
    """Walk completed dir and local library for debrid-pointing symlinks, remove broken ones."""
    from utils.env import completed_dir_from_env
    completed_dir = completed_dir_from_env()
    local_tv = os.environ.get('BLACKHOLE_LOCAL_LIBRARY_TV', '').strip()
    local_movies = os.environ.get('BLACKHOLE_LOCAL_LIBRARY_MOVIES', '').strip()
    rclone_mount = os.path.realpath(env_or_default('BLACKHOLE_RCLONE_MOUNT', '/data'))
    symlink_target = os.environ.get('BLACKHOLE_SYMLINK_TARGET_BASE', '').strip()

    # Per-debrid (symlink_target_base, rclone_mount) pairs so that a broken
    # symlink can be translated back to the right mount for existence-checks
    # and repair.  RD/AD symlinks point at BLACKHOLE_SYMLINK_TARGET_BASE and
    # resolve to BLACKHOLE_RCLONE_MOUNT; TB symlinks point at
    # BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX (or the derived ``<RD base>_torbox``
    # fallback) and resolve to the TB rclone mount.  Without this, every TB
    # symlink looks like an unrecognised target prefix → skipped from
    # verification entirely (latent before plan 39, now load-bearing).
    from utils.blackhole import MOUNT_CATEGORIES
    from utils.debrid_routing import (
        TORBOX, mount_for_debrid, symlink_target_base_for_debrid,
    )

    target_mount_pairs = []  # list of (symlink_target_real, mount_real)
    debrid_prefixes = [rclone_mount + '/']
    if symlink_target:
        rd_target_real = os.path.realpath(symlink_target) + '/'
        debrid_prefixes.append(rd_target_real)
        target_mount_pairs.append((rd_target_real, rclone_mount))

    # TorBox pair.  ``mount_for_debrid`` needs the parent of the per-debrid
    # mount-name suffix — same convention used by BlackholeWatcher._mount_for.
    tb_target = symlink_target_base_for_debrid(TORBOX)
    tb_mount_real = ''
    if tb_target:
        tb_target_real = os.path.realpath(tb_target) + '/'
        # Resolve TB mount path from RCLONE_MOUNT_NAME parent + TORBOX_MOUNT_NAME
        # (the running mounts' names — utils/boot_layout).
        from utils import boot_layout
        rclonemn = boot_layout.rclone_mount_name()
        base = rclone_mount.rstrip('/')
        if rclonemn and os.path.basename(base) == rclonemn:
            parent = os.path.dirname(base)
            if parent:
                base = parent
        tb_mount = mount_for_debrid(TORBOX, rclone_mount_base=base) or ''
        if tb_mount and os.path.isdir(tb_mount):
            tb_mount_real = os.path.realpath(tb_mount)
            debrid_prefixes.append(tb_target_real)
            debrid_prefixes.append(tb_mount_real + '/')
            target_mount_pairs.append((tb_target_real, tb_mount_real))

    from utils import fast_lane
    fast_pair = fast_lane.mount_pair()
    if fast_pair:
        target_mount_pairs.append(fast_pair)
    if fast_lane.fast_base():
        debrid_prefixes.append(fast_lane.fast_base() + '/')   # even with the lane off

    scan_dirs = []
    if os.path.isdir(completed_dir):
        scan_dirs.append(completed_dir)
    if local_tv and os.path.isdir(local_tv):
        scan_dirs.append(local_tv)
    if local_movies and os.path.isdir(local_movies):
        scan_dirs.append(local_movies)

    if not scan_dirs:
        return {'status': 'success', 'message': 'No directories to check'}

    # Guard: verify at least one configured rclone mount exists, is responsive,
    # and has content.  A missing or stalled FUSE mount makes os.path.exists
    # return False for everything, which would cause mass deletion of all
    # symlinks.  Zurg category stubs (movies/, shows/) can exist even when
    # all content is gone, so check that at least one category dir is
    # non-empty; the TB mount is flat (no categories) so we check that its
    # top-level listing is non-empty instead.  Either being healthy is
    # enough to proceed — the prefix→mount-pair routing below ensures we
    # only act on symlinks for mounts we can actually see.
    try:
        zurg_has_content = False
        if os.path.isdir(rclone_mount) and os.listdir(rclone_mount):
            zurg_has_content = any(
                os.path.isdir(os.path.join(rclone_mount, cat))
                and os.listdir(os.path.join(rclone_mount, cat))
                for cat in MOUNT_CATEGORIES
            )
        tb_has_content = False
        if tb_mount_real and os.path.isdir(tb_mount_real):
            tb_has_content = bool(os.listdir(tb_mount_real))
        if not (zurg_has_content or tb_has_content):
            logger.warning(
                f"[scheduler] No mount has content (zurg={rclone_mount!r}, "
                f"tb={tb_mount_real!r}) — aborting symlink verify to prevent mass deletion"
            )
            return {'status': 'error', 'message': 'Mounts empty, aborted'}
    except OSError as e:
        logger.error(f"[scheduler] Mount unresponsive — aborting symlink verify to prevent mass deletion: {e}")
        return {'status': 'error', 'message': f'Mount unresponsive, aborted: {e}'}

    # Per-mount health map.  The global guard above only confirms SOME mount is
    # alive; deletion must be gated per mount because RD and TB fail
    # independently (e.g. TB under a 429 read-throttle while RD is fine).
    # Without this, a healthy RD lets the guard pass and every TB symlink —
    # whose target the throttled TB mount can't serve — gets queued for
    # deletion, then re-created next scan (the symlink-thrash bug).
    mount_health = {rclone_mount: zurg_has_content}
    if tb_mount_real:
        mount_health[tb_mount_real] = tb_has_content
    if fast_pair:
        mount_health[fast_pair[1]] = fast_lane.mount_answers(fast_pair[1])

    from utils.library import _mount_has_content, _target_missing, link_target_gone

    def _healthy(mount):
        if fast_pair and mount == fast_pair[1]:
            return fast_lane.mount_still_up(fast_pair)
        return _mount_has_content(mount, flat=(mount == tb_mount_real))

    # Phase 1: Identify broken symlinks (don't delete yet)
    to_delete = []
    checked = 0
    repaired_stranded = 0     # fast-lane links repointed at TorBox's copy

    for scan_dir in scan_dirs:
        for root, dirs, files in os.walk(scan_dir):
            for fname in files:
                fpath = os.path.join(root, fname)
                target = _debrid_link_target(fpath)
                if target is None:
                    continue
                # Only check symlinks pointing to the debrid mount or symlink target
                if not any(target.startswith(p) or target.rstrip('/') == p.rstrip('/')
                           for p in debrid_prefixes):
                    continue

                stranded = fast_lane.repair_stranded(fpath, target)
                if stranded == 'repaired':
                    repaired_stranded += 1
                if stranded:
                    continue          # in the fast lane, or repointed at TorBox
                if (fast_lane.fast_base() and not fast_pair
                        and target.startswith(fast_lane.fast_base() + '/')):
                    continue          # lane off and no TorBox copy: can't judge it
                checked += 1
                # Translate the symlink target back to a local mount path
                # before checking existence.  Each (target_base, mount)
                # pair maps a host-visible Plex/arr path to the local
                # rclone-mount equivalent.  TB symlinks point at the TB
                # base and resolve to the TB mount; RD/AD symlinks point
                # at the RD base and resolve to the RD mount.  Without
                # the per-pair routing, a TB symlink translated against
                # the RD pair lands at /<RD-mount>/<TB-release> which
                # never exists → mass deletion.
                check_target, matched_mount = target, rclone_mount
                for tgt_real, mnt_real in target_mount_pairs:
                    if target.startswith(tgt_real):
                        check_target = mnt_real + '/' + target[len(tgt_real):]
                        matched_mount = mnt_real
                        break
                # Skip symlinks routed to a mount that isn't confirmed healthy:
                # a throttled/stalled mount fails os.path.exists() for every
                # target, so queuing them here would mass-delete valid links.
                if not mount_health.get(matched_mount, False):
                    continue
                if _target_missing(check_target):
                    to_delete.append((fpath, target, scan_dir, matched_mount, check_target))

    # Phase 2: Attempt repair, then delete confirmed broken symlinks.
    # Auto-search on deletion is enabled by either the legacy opt-in flag
    # or GAP_FILL_ENABLED (default true), since re-searching disappeared
    # content is part of the "available anywhere" reconcile story.
    from utils.library import gap_fill_enabled
    auto_search = (
        os.environ.get('SYMLINK_REPAIR_AUTO_SEARCH', 'false').lower() == 'true'
        or gap_fill_enabled()
    )
    repaired = 0
    searched = 0
    deleted = 0

    unrepaired = []
    for item in to_delete:
        fpath, target, scan_dir, matched_mount, check_target = item
        # Step 1: Try to re-find the release on the mount it came from.
        release_name, rel_file, old_cat = _extract_release_info(target, debrid_prefixes)
        if release_name and rel_file:
            new_path, new_cat = _find_release_on_mount(release_name, matched_mount)
            if new_path and os.path.exists(os.path.join(new_path, rel_file)):
                # Rebuild the symlink target on the same target base it
                # came from — preserves the RD-vs-TB split that Plex
                # libraries depend on.
                rebuild_base = None
                for tgt_real, mnt_real in target_mount_pairs:
                    if mnt_real == matched_mount:
                        rebuild_base = tgt_real.rstrip('/')
                        break
                if rebuild_base is None:
                    rebuild_base = matched_mount
                new_target = os.path.join(rebuild_base, new_cat, release_name, rel_file)
                try:
                    tmp_link = fpath + '.repair_tmp'
                    os.symlink(new_target, tmp_link)
                    if _debrid_link_target(fpath) != target:
                        os.remove(tmp_link)
                        continue        # replaced since the walk: not ours any more
                    os.rename(tmp_link, fpath)
                    repaired += 1
                    logger.info(
                        f"[scheduler] Repaired symlink: {fpath} "
                        f"({old_cat!r} -> {new_cat!r})"
                    )
                    continue
                except OSError as e:
                    try:
                        os.remove(fpath + '.repair_tmp')
                    except OSError:
                        pass
                    logger.warning(f"[scheduler] Failed to repair symlink {fpath}: {e}")
        unrepaired.append(item + (release_name, rel_file))

    unrepaired = drop_unanswering('scheduler', unrepaired, lambda i: i[3], _healthy,
                                  mount_health)
    checked_prefixes = [p for p, m in [*target_mount_pairs, (rclone_mount + '/', rclone_mount)]
                        if mount_health.get(m)]
    removable = removable_links('scheduler', unrepaired, debrid_prefixes, checked_prefixes)
    held, unrepaired = len(unrepaired) - len(removable), removable

    for fpath, target, scan_dir, matched_mount, check_target, release_name, rel_file in unrepaired:
        if not mount_health.get(matched_mount, False):
            continue          # its mount dropped during this pass
        # Step 2: Content truly gone — delete.  Asked again here: the mount may
        # have dropped since phase 1, which makes every target look missing.
        gone = link_target_gone(check_target, lambda: _healthy(matched_mount))
        if gone is None:
            mount_health[matched_mount] = False
            logger.warning(f"[scheduler] {matched_mount} stopped answering during the "
                           f"symlink check — keeping its links")
            continue
        # It may have been replaced (by a real file, even) or repointed since the walk.
        if not gone or _debrid_link_target(fpath) != target:
            continue
        try:
            os.remove(fpath)
            deleted += 1
            logger.info(f"[scheduler] Removed broken symlink: {fpath} -> {target}")
            if deleted == MASS_REMOVAL_ALERT:
                report_mass_removal('scheduler', 'task_verify_symlinks')
            if scan_dir in (local_tv, local_movies) and scan_dir:
                _cleanup_empty_parents(fpath, scan_dir)
        except OSError as e:
            logger.warning(f"[scheduler] Failed to remove broken symlink {fpath}: {e}")
            continue

        # Step 3: Optionally trigger arr re-search
        if auto_search and release_name:
            try:
                owner = library_owner(fpath, local_tv, local_movies)
                if _attempt_arr_research(release_name, owner=owner,
                                         season=lost_season(fpath, owner, rel_file)):
                    searched += 1
            except Exception as e:
                logger.warning(f"[scheduler] Repair re-search failed for '{release_name}': {e}")

    # Build result message
    repaired += repaired_stranded
    parts = [f'Checked {checked}']
    if repaired:
        parts.append(f'repaired {repaired}')
    if searched:
        parts.append(f're-searched {searched}')
    if deleted:
        parts.append(f'removed {deleted}')
    if held:
        parts.append(f'kept {held} that look broken (too many at once)')
    msg = ', '.join(parts)

    if repaired or searched or deleted:
        if _history:
            _history.log_event('repair' if repaired or searched else 'cleanup',
                               'Symlink Verify', source='scheduler', detail=msg,
                               meta={'cause': 'task_verify_symlinks',
                                     'repaired': repaired,
                                     'searched': searched,
                                     'deleted': deleted,
                                     'checked': checked})
        if repaired or searched:
            try:
                from utils.notifications import notify
                notify('symlink_repaired', 'Symlink Repair',
                       msg, level='info')
            except ImportError:
                pass

    return {'status': 'success', 'message': msg, 'items': repaired + searched + deleted}


# ---------------------------------------------------------------------------
# Task: Enforce Source Preferences (Priority 2)
# ---------------------------------------------------------------------------

_DUPLICATE_TIDY_MANIFEST = '/config/duplicate_tidy_manifest.tsv'
_DUPLICATE_TIDY_PENDING = '/config/duplicate_tidy_pending.json'
_DUPLICATE_TIDY_INTERVAL = 6 * 3600
# Written when a kept copy disappears during a run; the tidy then stays
# stopped until someone has looked and deleted the file.
_DUPLICATE_TIDY_HALT = '/config/duplicate_tidy_halted.json'
_tidy_halted = False   # also stopped when the halt file couldn't be written

# Plex "unavailable" rescan: first run 10 min after start (a restart's mount
# blip is when marks appear), then every 3h; a bounded number of folders,
# file-check time and wait per run — whatever is left is picked up next time.
# The hold list lives in memory: a restart (when new marks appear) retries all.
_PLEX_RESCAN_INTERVAL = 3 * 3600
_PLEX_RESCAN_MAX_FOLDERS = 100
_PLEX_RESCAN_WAIT = 300
_PLEX_RESCAN_BUDGET = 600        # seconds of file checks per run, per media type
_PLEX_RESCAN_HOLD = 24 * 3600    # a folder whose marks didn't clear twice waits this long
_PLEX_RESCAN_STRIKES = 2         # runs in a row a folder may fail to clear before it waits
_PLEX_PRUNE_MAX = 200            # superseded Plex versions removed per run
_PLEX_PRUNE_INTERVAL = 600       # how often superseded versions are looked for
_PLEX_PRUNE_SETTLE = 600         # marked this long, when Sonarr/Radarr confirm the replacement
_PLEX_PRUNE_MIN_AGE = 24 * 3600  # marked this long, when they can't
_PLEX_PRUNE_FRESH = 3600         # until marked this long an item is looked at every run
_PLEX_PRUNE_HOLD = 3600          # then one that couldn't be cleaned waits this long
_PLEX_PRUNE_OLD_HOLD = 3 * 3600  # ... and this long once marked for _PLEX_PRUNE_MIN_AGE
_PLEX_PRUNE_BUDGET = 480         # seconds per run, per media type (less than the interval)
_PLEX_PRUNE_HALT = '/config/plex_cleanup_halted.json'
_plex_prune_halted = False       # also stopped when the halt file couldn't be written
_plex_prune_held = {}            # rating key -> (monotonic time to look again, its newest mark)
_plex_prune_lock = threading.Lock()   # two tasks run the clean-up; one at a time
_plex_prune_said = set()         # standing conditions already logged, so they're said once
_plex_rescan_held = {}           # (section, rel_dir) -> [runs it didn't clear, held until]
_plex_rescan_cursor = {}         # media type -> folder key the last run's budget stopped at
_DUPLICATE_TIDY_MAX_RETRIES = 5


def _load_tidy_pending():
    import json
    try:
        with open(_DUPLICATE_TIDY_PENDING) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_tidy_pending(pending):
    import json
    from utils.file_utils import atomic_write
    try:
        with atomic_write(_DUPLICATE_TIDY_PENDING) as f:
            json.dump(pending, f)
    except OSError as e:
        logger.warning("[dedup] Could not save pending Plex follow-ups: %s", e)


def _retry_list(items, result):
    """Items to try again next run (bounded), from a reconcile result."""
    keep = []
    retry = {it['rating_key']: it for it in result.get('retry', [])}
    for it in items:
        if it['rating_key'] not in retry:
            continue
        it = dict(it, attempts=it.get('attempts', 0) + 1)
        if it['attempts'] >= _DUPLICATE_TIDY_MAX_RETRIES:
            logger.warning("[dedup] Giving up on Plex follow-up for item %s after %d tries",
                           it['rating_key'], it['attempts'])
            continue
        keep.append(it)
    return keep


def _tidy_plex_warnings(result):
    for bucket in ('stranded', 'date_failed', 'deletion_disabled', 'timeout', 'failed'):
        if result.get(bucket):
            logger.warning("[dedup] Plex %s after duplicate removal: %s",
                           bucket.replace('_', ' '), ', '.join(result[bucket]))
    if result.get('keep_lost'):
        halt_duplicate_tidy(result['keep_lost'])
        raise _TidyHalted()


class _TidyHalted(Exception):
    """A kept copy disappeared: the tidy stops and stays stopped."""


def halt_duplicate_tidy(rating_keys):
    """Stop the duplicate tidy until someone has looked: a kept copy
    disappeared during a Plex follow-up (tidy or scripts/dedup_library.py)."""
    global _tidy_halted
    import json
    from utils.file_utils import atomic_write
    _tidy_halted = True
    try:
        with atomic_write(_DUPLICATE_TIDY_HALT) as f:
            json.dump({'reason': 'kept copy disappeared during the Plex follow-up',
                       'plex_items': list(rating_keys),
                       'at': time.strftime('%Y-%m-%dT%H:%M:%S')}, f)
    except OSError as e:
        logger.error("[dedup] Could not write %s (the tidy stays stopped until a "
                     "restart): %s", _DUPLICATE_TIDY_HALT, e)
    logger.error("[dedup] Duplicate tidy STOPPED: a kept copy disappeared (Plex items %s) — "
                 "check Sonarr/Radarr history for an upgrade or rename of those titles, "
                 "then delete %s to resume", ', '.join(rating_keys), _DUPLICATE_TIDY_HALT)
    try:
        from utils.notifications import notify
        notify('health_error', 'Duplicate tidy stopped',
               f'A kept copy disappeared (Plex items {", ".join(rating_keys)}). '
               f'Check those titles, then delete {_DUPLICATE_TIDY_HALT}.', level='error')
    except Exception as e:
        logger.debug("[dedup] halt notification failed: %s", e)


def library_duplicate_tidy():
    """Remove debrid links that duplicate a copy Sonarr/Radarr track.

    Opt-in (``LIBRARY_DUPLICATE_TIDY=true``, read on every run).  A link
    zurgarr made while the arr had no file becomes a duplicate Plex version
    once the arr imports its own release; the arr never touches files it
    doesn't track.  Every removal is written to an undo manifest first, and
    Plex is reconciled per item (``library_dedup.reconcile_plex``).

    With Plex configured, nothing is removed unless Plex can be read first
    and recognises the library (its snapshot maps at least one removed or
    kept path) — otherwise the removed copies would linger in Plex as
    unavailable versions.  Plex follow-ups that time out or fail are kept
    in ``/config/duplicate_tidy_pending.json`` and retried next run.
    """
    if os.environ.get('LIBRARY_DUPLICATE_TIDY', 'false').lower() != 'true':
        return {'status': 'disabled', 'message': 'LIBRARY_DUPLICATE_TIDY is off'}
    if _tidy_halted or os.path.exists(_DUPLICATE_TIDY_HALT):
        return {'status': 'error', 'message': 'Stopped after a kept copy disappeared — check, '
                                              f'then delete {_DUPLICATE_TIDY_HALT}'}
    from utils import library_dedup
    from utils.arr_client import get_download_service
    from utils.plex_versions import PlexLibrary

    # Only mounts that answer: a stalled FUSE mount would hang the
    # existence checks; links on it are then neither removed nor kept.
    pairs = _readable_mount_pairs(library_dedup)
    if not pairs:
        logger.warning("[dedup] Duplicate tidy skipped — no debrid mount is readable")
        return {'status': 'skipped', 'message': 'No debrid mount readable'}

    plex = PlexLibrary.from_env()
    pending = _load_tidy_pending() if plex else {}
    total = 0
    try:
        for kind, media_type, env_key, planner in (
                ('tv', 'show', 'BLACKHOLE_LOCAL_LIBRARY_TV', 'plan_arr_tv'),
                ('movie', 'movie', 'BLACKHOLE_LOCAL_LIBRARY_MOVIES', 'plan_arr_movies')):
            root = os.environ.get(env_key, '').strip()
            if not root or not os.path.isdir(root):
                continue
            retry = []
            if plex and pending.get(kind):
                result = library_dedup.reconcile_items(plex, kind, pending[kind], root,
                                                       touch=True)
                retry = _retry_list(pending[kind], result)
                _tidy_plex_warnings(result)
            client, svc = get_download_service(media_type)
            if client and svc in ('sonarr', 'radarr'):
                total += _tidy_kind(library_dedup, plex, kind, root, client, svc, planner,
                                    pairs, retry)
            if plex:
                pending[kind] = retry
    except _TidyHalted:
        # This run's Plex follow-ups (its links are already gone) are kept
        # for after the halt is cleared.
        if plex:
            pending[kind] = retry
            _save_tidy_pending(pending)
        return {'status': 'error', 'message': 'Stopped: a kept copy disappeared — see the log, '
                                              f'then delete {_DUPLICATE_TIDY_HALT}'}
    if plex:
        _save_tidy_pending(pending)
    return {'status': 'success', 'message': f'Removed {total} duplicate link(s)'}


def _readable_mount_pairs(library_dedup):
    """``target_mount_pairs()`` limited to mounts that list within 15s."""
    pairs = []
    for prefix, mount in library_dedup.target_mount_pairs():
        try:
            if _listdir_with_timeout(mount, 15):
                pairs.append((prefix, mount))
        except (OSError, TimeoutError):
            continue
    return pairs


def _tidy_kind(library_dedup, plex, kind, root, client, svc, planner, pairs, retry):
    """Plan, remove and reconcile one kind; returns how many were removed.
    Items Plex couldn't finish are appended to *retry*."""
    try:
        removals, protected = getattr(library_dedup, planner)(client, root, pairs)
    except Exception as e:
        logger.warning("[dedup] Duplicate tidy skipped %s — %s unavailable: %s", kind, svc, e)
        return 0
    if not removals:
        return 0
    snapshot = {}
    if plex:
        rels = {library_dedup.rel_to_root(p, root)
                for r in removals for p in (r.path, r.keep) if p}
        try:
            snapshot = library_dedup.snapshot_plex(plex, kind, rels)
        except Exception as e:
            logger.warning("[dedup] Duplicate tidy skipped %s — Plex unavailable: %s", kind, e)
            return 0
        if not snapshot and not getattr(snapshot, 'ambiguous', ()):
            logger.warning("[dedup] Duplicate tidy skipped %s — Plex knows none of the %d "
                           "affected paths (is the Plex library rooted elsewhere?)",
                           kind, len(rels))
            return 0
        for _kind, title in sorted(library_dedup.unreconcilable(snapshot, removals, root)):
            logger.warning("[dedup] Not removing %r duplicates — Plex holds the file in more "
                           "than one library section", title)
        skip = library_dedup.unreconcilable(snapshot, removals, root)
        removals = [r for r in removals if (r.kind, r.title) not in skip]
        split = library_dedup.split_titles(snapshot, removals, root)
        for _kind, title in sorted(split):
            logger.warning("[dedup] Not removing %r duplicates — the kept copy is a separate "
                           "Plex item (%s)", title, _split_hint(kind))
        removals = [r for r in removals if (r.kind, r.title) not in split]
    done = library_dedup.apply_removals(removals, _DUPLICATE_TIDY_MANIFEST, root, protected,
                                        pairs=pairs)
    _log_duplicate_removals(done, kind)
    if plex and done:
        items = library_dedup.plex_items(done, snapshot, root)
        result = library_dedup.reconcile_items(plex, kind, items, root, touch=True)
        retry += _retry_list(items, result)
        _tidy_plex_warnings(result)
    return len(done)


def _split_hint(kind):
    if kind == 'movie':
        return 'use scripts/dedup_library.py radarr-rename, or merge the two items in Plex'
    return ('check that episode in Plex — usually a multi-episode file or a wrong match; '
            'merge the two items there if they are the same show')


def _log_duplicate_removals(done, kind):
    """One history event per title for the links (not sidecars) removed."""
    from utils import history
    by_title = {}
    for r in done:
        if r.rule != 'sidecar' and r.target:
            by_title.setdefault(r.title, []).append(r)
    for title, rs in by_title.items():
        history.log_event('duplicate_removed', title, source='library', meta={
            'cause': history.CAUSE_DUPLICATE_LINK_REMOVED,
            'file': os.path.basename(rs[0].path),
            'keep_file': os.path.basename(rs[0].keep) if rs[0].keep else '',
            'count': len(rs),
            'media_type': 'show' if kind == 'tv' else 'movie',
        })


def plex_unavailable_rescan():
    """Clear Plex "unavailable" marks left by a debrid-mount outage.

    When Plex scans while a debrid mount is down (a container restart
    briefly unmounts TorBox), it marks those versions unavailable.  With
    auto-empty-trash off nothing is deleted, but the marks stay until Plex
    rescans the folder — and its scanner skips folders it thinks are
    unchanged.  For every marked version whose files play again (links whose
    debrid files are back on a readable mount, or real files), touch its
    folder and ask Plex for a partial scan of it.  Versions whose file is
    really gone are left alone: removing those is the user's call.

    A partial scan covers the whole folder, so a folder is only scanned when
    every link in it points at a mount that answers — else a sibling on a
    mount still down would be marked in turn — and never at all while Plex
    empties its trash after every scan (a missed file would be deleted).
    Only Plex's own recount decides what was cleared; a folder whose marks
    stay ``_PLEX_RESCAN_STRIKES`` runs in a row waits ``_PLEX_RESCAN_HOLD``
    so it can't take every run's slots (one miss may just be Plex not having
    started the scan yet).

    First, versions an upgrade left behind are removed (see
    ``_prune_superseded_versions``): their file was replaced, so no rescan
    can bring them back and they would keep the trash can on the poster.
    ``plex_upgrade_cleanup`` does that part every few minutes too.

    Gated by ``PLEX_REFRESH`` (read on every run) plus a Plex address and
    token.
    """
    if str(os.environ.get('PLEX_REFRESH', '')).lower() != 'true':
        return {'status': 'disabled', 'message': 'PLEX_REFRESH is off'}
    from utils import library_dedup
    from utils.plex_versions import PlexError, PlexLibrary

    plex = PlexLibrary.from_env()
    if plex is None:
        return {'status': 'skipped', 'message': 'Plex address/token not set'}
    pairs = _readable_mount_pairs(library_dedup)
    if not pairs:
        return {'status': 'skipped', 'message': 'No debrid mount readable'}
    try:
        if plex.auto_empty_trash():
            logger.info("[plex] Unavailable-version rescan skipped — Plex empties its trash "
                        "after every scan, so a rescan could delete versions")
            return {'status': 'skipped', 'message': "Plex's empty-trash-after-every-scan is on"}
        marked = _marked_parts(plex)
        pruned = _prune_superseded_versions(plex, marked, pairs, library_dedup)
    except PlexError as e:
        logger.warning("[plex] Unavailable-version rescan skipped — Plex request failed: %s", e)
        return {'status': 'skipped', 'message': f'Plex request failed: {e}'}
    gone = pruned['removed_ids']
    marked = {mt: (root, [p for p in parts if (p.rating_key, p.media_id) not in gone])
              for mt, (root, parts) in marked.items()}
    out = _rescan_marked(plex, marked, pairs, library_dedup)
    if pruned['removed']:
        out['message'] += (f"; removed {pruned['removed']} superseded version(s) whose file "
                           f"was replaced")
    if pruned['deletion_disabled']:
        out['message'] += ("; superseded versions kept — Plex's \"Allow media deletion\" "
                           "is off")
    if pruned['blocked']:
        out['message'] += f"; superseded-version clean-up skipped — {pruned['blocked']}"
    out['message'] += _prune_problems(pruned)
    return out


def _prune_problems(pruned):
    """What a clean-up couldn't do, for the task message ('' when nothing)."""
    text = ''
    if pruned['failed']:
        text += f"; Plex refused to remove {pruned['failed']} old version(s)"
    for media_type in pruned['unknown']:
        text += f"; can't tell which Plex {media_type} library holds the local library"
    return text


def plex_upgrade_cleanup():
    """Clear the red trash can an upgrade leaves on a Plex poster.

    The frequent half of ``plex_unavailable_rescan``: only
    ``_prune_superseded_versions``, on the entries Plex lists as trashed (a
    quick request, unlike the rescan's walk through the whole library).
    Same gates as the rescan.
    """
    if str(os.environ.get('PLEX_REFRESH', '')).lower() != 'true':
        return {'status': 'disabled', 'message': 'PLEX_REFRESH is off'}
    from utils import library_dedup
    from utils.plex_versions import PlexError, PlexLibrary

    plex = PlexLibrary.from_env()
    if plex is None:
        return {'status': 'skipped', 'message': 'Plex address/token not set'}
    try:
        marked = _marked_parts(plex, trashed_only=True)
        if not any(parts for _root, parts in marked.values()):
            return {'status': 'success', 'message': 'No old versions to remove'}
        if plex.auto_empty_trash():
            return {'status': 'skipped', 'message': "Plex's empty-trash-after-every-scan is on"}
        pairs = _readable_mount_pairs(library_dedup)
        if not pairs:
            return {'status': 'skipped', 'message': 'No debrid mount readable'}
        pruned = _prune_superseded_versions(plex, marked, pairs, library_dedup)
    except PlexError as e:
        logger.info("[plex] Upgrade clean-up skipped — Plex request failed: %s", e)
        return {'status': 'skipped', 'message': f'Plex request failed: {e}'}
    if pruned['blocked']:
        return {'status': 'skipped', 'message': f"Clean-up skipped — {pruned['blocked']}",
                'items': pruned['removed']}
    if pruned['deletion_disabled']:
        return {'status': 'skipped', 'message': "Old versions kept — Plex's \"Allow media "
                                                "deletion\" is off"}
    if not pruned['removed']:
        return {'status': 'success',
                'message': 'No old versions removed' + _prune_problems(pruned)}
    return {'status': 'success', 'items': pruned['removed'],
            'message': f"Removed {pruned['removed']} old version(s) whose file was replaced"
                       + _prune_problems(pruned)}


def _rescan_marked(plex, marked, pairs, library_dedup):
    """The rescan half of ``plex_unavailable_rescan``: partial-scan the
    folders whose marked versions play again, then let Plex's recount say
    what cleared."""
    from utils.plex_versions import PlexError, touch_dir
    folders, unfinished = _rescan_candidates(marked, pairs, library_dedup)
    if not folders:
        if unfinished:
            return {'status': 'success', 'message': 'No folder qualified before the file-check '
                                                    'time ran out — continuing next run'}
        return {'status': 'success', 'message': 'No unavailable Plex versions to rescan'}

    scanned, sections = [], []
    for folder in folders:
        try:
            touch_dir(folder.local_dir)   # else Plex skips the folder as unchanged
        except OSError as e:
            logger.info("[plex] Could not touch %r: %s", folder.local_dir, e)
        try:
            plex.scan_path(folder.section, folder.rel_dir)
        except PlexError as e:
            logger.warning("[plex] Rescan of %r failed: %s", folder.rel_dir, e)
            continue
        scanned.append(folder)
        if folder.section not in sections:
            sections.append(folder.section)
    if not scanned:
        return {'status': 'skipped', 'message': 'Plex refused every rescan'}

    versions = sum(len(f.versions) for f in scanned)
    still = None
    try:
        if all(plex.wait_idle(s, timeout=_PLEX_RESCAN_WAIT) for s in sections):
            media_types = {f.media_type for f in scanned}
            still = {(p.section, p.media_id)
                     for mt in sorted(media_types) for p in plex.unavailable_parts(mt)}
    except PlexError as e:
        logger.info("[plex] Could not recount unavailable versions: %s", e)
    if still is None:
        msg = (f'Rescan requested for {len(scanned)} folder(s) holding {versions} unavailable '
               f'version(s); Plex is still busy — checked again next run')
        logger.info("[plex] %s", msg)
        return {'status': 'success', 'message': msg}

    cleared = []
    now = time.monotonic()
    for folder in scanned:
        key = (folder.section, folder.rel_dir)
        done = [m for m in folder.versions if (folder.section, m) not in still]
        if done:
            cleared.append((folder, len(done)))
        if len(done) < len(folder.versions):
            entry = _plex_rescan_held.setdefault(key, [0, 0])
            entry[0] += 1
            if entry[0] >= _PLEX_RESCAN_STRIKES:
                entry[1] = now + _PLEX_RESCAN_HOLD
        else:
            _plex_rescan_held.pop(key, None)
    _log_plex_rescans(cleared)
    n_cleared = sum(n for _f, n in cleared)
    msg = (f'Rescanned {len(scanned)} folder(s) holding {versions} unavailable version(s): '
           f'cleared {n_cleared} of {versions}')
    logger.info("[plex] %s", msg)
    return {'status': 'success', 'message': msg}


def _version_file_gone(root, rel_path):
    """True only when the version's library path provably holds nothing —
    not even a dangling link (a link whose debrid file is missing is a mount
    outage the rescan handles, never a replaced file).  Any error other than
    "not there" (a stale share, a permission or I/O error) is not "gone"."""
    path = _library_file(root, rel_path)
    if path is None:
        return False
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _path_present(root, rel_path):
    """True when something is at the library path (the tripwire's check)."""
    path = _library_file(root, rel_path)
    if path is None:
        return False
    try:
        os.lstat(path)
        return True
    except OSError:
        return False


def _plex_prune_blocked():
    """Why the superseded-version clean-up must not run, or None."""
    if _plex_prune_halted or os.path.exists(_PLEX_PRUNE_HALT):
        return f'stopped after a kept version disappeared — check, then delete {_PLEX_PRUNE_HALT}'
    if _tidy_halted or os.path.exists(_DUPLICATE_TIDY_HALT):
        return 'the duplicate tidy is stopped'
    return None


def _halt_plex_prune(rating_key, lost):
    """A playing version's file vanished right after a removal: stop the
    clean-up until someone has looked (mirrors ``halt_duplicate_tidy``)."""
    global _plex_prune_halted
    import json
    from utils.file_utils import atomic_write
    _plex_prune_halted = True
    try:
        with atomic_write(_PLEX_PRUNE_HALT) as f:
            json.dump({'reason': 'kept version disappeared after removing a superseded one',
                       'plex_item': rating_key, 'paths': list(lost),
                       'at': time.strftime('%Y-%m-%dT%H:%M:%S')}, f)
    except OSError as e:
        logger.error("[plex] Could not write %s (the clean-up stays stopped until a "
                     "restart): %s", _PLEX_PRUNE_HALT, e)
    logger.error("[plex] Superseded-version clean-up STOPPED: after removing an old version of "
                 "Plex item %s, its kept copy %s disappeared — check that title, then delete "
                 "%s to resume", rating_key, ', '.join(lost), _PLEX_PRUNE_HALT)
    try:
        from utils.notifications import notify
        notify('health_error', 'Plex clean-up stopped',
               f'A kept copy disappeared after removing an old Plex version (item '
               f'{rating_key}). Check that title, then delete {_PLEX_PRUNE_HALT}.',
               level='error')
    except Exception as e:
        logger.debug("[plex] halt notification failed: %s", e)


def _tidy_pending_rating_keys():
    """Plex items the duplicate tidy still has a follow-up for — left to it."""
    keys = set()
    for items in _load_tidy_pending().values():
        for it in items if isinstance(items, list) else ():
            if isinstance(it, dict) and it.get('rating_key') is not None:
                keys.add(str(it['rating_key']))
    return keys


def _players(status, marked_ids, root, pairs, library_dedup):
    """The item's versions, other than the marked ones, that Plex sees and
    zurgarr can play."""
    return [m for m in status
            if m.media_id not in marked_ids and m.exists and m.rel_paths
            and all(_plays_now(_library_file(root, r), pairs, library_dedup)
                    for r in m.rel_paths)]


def _same_folder(version, gone_rels):
    """True when *version* has a file in the missing version's folder."""
    return bool({os.path.dirname(r) for r in version.rel_paths}
                & {os.path.dirname(r) for r in gone_rels})


class _ArrFiles:
    """The files Sonarr/Radarr track now, as paths relative to the library
    root.  Each list is asked for at most once per clean-up run, a failed
    one included — a new run asks again."""

    def __init__(self, library_dedup):
        self._dedup = library_dedup
        self._entries = {}   # media type -> (client, series/movie list) or None
        self._files = {}     # (media type, folder) -> {rel paths} or None
        self._failures = 0

    def confirm(self, media_type, keep_rels, gone_rels):
        """True when the arr tracks every path in *keep_rels* and none in
        *gone_rels*: its own word that one replaced the other.  False when
        it says otherwise, doesn't answer, or has no single entry for the
        folder."""
        folders = {r.split('/')[0] for r in list(keep_rels) + list(gone_rels)}
        if len(folders) != 1 or not keep_rels:
            return False
        tracked = self._tracked(media_type, folders.pop())
        return (tracked is not None and set(keep_rels) <= tracked
                and not set(gone_rels) & tracked)

    def _tracked(self, media_type, folder):
        key = (media_type, folder)
        if key not in self._files:
            try:
                self._files[key] = self._ask(media_type, folder)
            except Exception as e:
                logger.info("[plex] Could not confirm the current file in %r — %s", folder, e)
                self._files[key] = None
                self._failures += 1
                if self._failures >= 3:   # not one odd title: stop waiting on it this run
                    self._entries[media_type] = None
        return self._files[key]

    def _ask(self, media_type, folder):
        if media_type not in self._entries:
            self._entries[media_type] = None   # a failure below isn't asked again
            from utils.arr_client import get_download_service
            client, svc = get_download_service(media_type)
            if not client or svc not in ('sonarr', 'radarr'):
                return None
            entries = (client.get_all_series(strict=True) if media_type == 'show'
                       else client.get_all_movies(strict=True))
            self._entries[media_type] = (client, entries or [])
        if self._entries[media_type] is None:
            return None
        client, entries = self._entries[media_type]
        own = [e for e in entries if self._dedup.arr_folder_name(e.get('path')) == folder]
        if len(own) != 1:
            return None
        if media_type == 'show':
            paths = [f.get('path') for f in
                     client.get_episode_files(own[0]['id'], strict=True) or []]
            return {self._dedup._local_path(p, own[0]['path'], folder)
                    for p in paths if p} - {None}
        return {self._dedup.radarr_tracked(own[0], folder)} - {None}


def _library_section(plex, media_type, root):
    """Key of the Plex library holding the local library *root*, or None
    when that can't be told.  With several libraries of a type it is the
    only one whose files are nearly all found under *root* (a side library,
    or a 4K one with other files, isn't)."""
    sections = plex.sections(media_type)
    if len(sections) == 1:
        return sections[0][0]
    found = []
    for key, roots in sections:
        rels = plex.sample_paths(key, media_type)
        here = sum(1 for r in rels if _path_present(root, r))
        # Of a library with several folders only one may be this one's.
        if rels and here >= (0.9 if len(roots) == 1 else 0.1) * len(rels):
            found.append(key if len(roots) == 1 else None)   # several folders: can't be used
    return found[0] if len(found) == 1 else None


def _prune_result():
    return {'removed': 0, 'removed_ids': set(), 'deletion_disabled': False, 'blocked': None,
            'failed': 0, 'unknown': []}


def _say_once(key, message, *args):
    """Log a standing condition the first time only: the clean-up runs every
    few minutes."""
    if key not in _plex_prune_said:
        _plex_prune_said.add(key)
        logger.info(message, *args)


def _prune_superseded_versions(plex, marked, pairs, library_dedup):
    """``_prune_versions``, unless the other task is already at it."""
    if not _plex_prune_lock.acquire(blocking=False):
        return dict(_prune_result(), blocked='another clean-up is still running')
    try:
        return _prune_versions(plex, marked, pairs, library_dedup)
    finally:
        _plex_prune_lock.release()


def _prune_versions(plex, marked, pairs, library_dedup):
    """Remove Plex versions an upgrade left behind.

    When Sonarr/Radarr import a better copy they delete the old file; Plex
    adds the new version but keeps the old one marked unavailable (the red
    trash can on the poster), since auto-empty-trash is off.  A marked
    version is removed — that one version, never a library-wide trash
    empty — only when, fail closed on each:

    - the clean-up isn't stopped and the duplicate tidy isn't either, and
      the tidy has no follow-up pending for the item;
    - it is in the Plex library that holds the local library's files
      (``_library_section``);
    - Plex marked it at least ``_PLEX_PRUNE_SETTLE`` ago and Sonarr/Radarr
      confirm the swap (``_ArrFiles.confirm``: the version that plays is the
      file they track now, the missing one isn't), or, without their word,
      at least ``_PLEX_PRUNE_MIN_AGE`` ago;
    - nothing is at any of its paths, not even a dangling link (an error
      reading the path is not "nothing");
    - another version of the item is seen by Plex and plays for zurgarr, in
      the same folder unless Sonarr/Radarr confirm it (an upgrade may move
      the file, e.g. out of its season folder);
    - a second Plex read just before the delete still shows it missing,
      naming exactly those paths, and that other version still there;
    - Plex allows media deletion.

    After each removal the kept version's paths are checked; if one is gone
    the clean-up stops (``_PLEX_PRUNE_HALT``) and says so.  An item
    that couldn't be cleaned is looked at again every run while its newest
    mark is under ``_PLEX_PRUNE_FRESH`` old (Plex may not have added the
    replacement yet), then after ``_PLEX_PRUNE_HOLD``, then
    ``_PLEX_PRUNE_OLD_HOLD``; a newer mark ends the wait.  At most ``_PLEX_PRUNE_MAX`` versions per run.  *marked*
    comes from ``_marked_parts``.  Returns ``{'removed': n, 'removed_ids':
    {(rating key, media id)}, 'deletion_disabled': bool, 'blocked': reason
    or None, 'failed': removals Plex refused, 'unknown': [media types whose
    Plex library couldn't be told]}``; a failed Plex read or delete only skips that item.
    """
    from utils.plex_versions import PlexError
    out = _prune_result()
    removed = []   # (title, media_type)
    try:
        out['blocked'] = _plex_prune_blocked()
        if out['blocked'] or not marked:
            return out
        pending = _tidy_pending_rating_keys()
        now, mono = time.time(), time.monotonic()
        for key, (until, _mark) in list(_plex_prune_held.items()):
            if until <= mono:
                del _plex_prune_held[key]
        allowed = None
        arr = _ArrFiles(library_dedup)
        for media_type, (root, parts) in marked.items():
            if not parts:
                continue
            try:
                section = _library_section(plex, media_type, root)
            except PlexError as e:
                logger.info("[plex] Superseded versions not checked for %s — Plex request "
                            "failed: %s", media_type, e)
                continue
            if section is None:
                out['unknown'].append(media_type)
                _say_once(media_type, "[plex] Superseded versions not checked for %s — can't "
                          "tell which of Plex's %s libraries holds this one's files",
                          media_type, media_type)
                continue
            _plex_prune_said.discard(media_type)
            by_item = {}   # rating key -> {media id: {rel paths}}
            age = {}       # media id -> seconds since its last part was marked
            newest = {}    # rating key -> its newest mark
            for part in parts:
                if part.section != section:
                    continue
                (by_item.setdefault(part.rating_key, {})
                 .setdefault(part.media_id, set()).add(part.rel_path))
                since = now - part.deleted_at if part.deleted_at else -1   # no time: never
                age[part.media_id] = min(age.get(part.media_id, since), since)
                if since >= _PLEX_PRUNE_SETTLE:
                    newest[part.rating_key] = max(newest.get(part.rating_key, 0),
                                                  part.deleted_at)
            deadline = time.monotonic() + _PLEX_PRUNE_BUDGET
            # Newest first: after a time-out the recent upgrades aren't the ones left over.
            for rk in sorted(by_item, key=lambda k: (-newest.get(k, 0), k)):
                item_marked = by_item[rk]
                if out['removed'] >= _PLEX_PRUNE_MAX:
                    break
                if rk in pending or (rk in _plex_prune_held
                                     and newest.get(rk, 0) <= _plex_prune_held[rk][1]):
                    continue
                gone = {m: rels for m, rels in item_marked.items()
                        if age[m] >= _PLEX_PRUNE_SETTLE
                        and all(_version_file_gone(root, r) for r in rels)}
                if not gone:
                    continue
                if _out_of_time(deadline):
                    logger.info("[plex] Superseded-version check for %s ran out of time — "
                                "the rest is checked next run", media_type)
                    break
                if allowed is None:
                    try:
                        allowed = plex.media_deletion_allowed()
                    except PlexError as e:   # keep everything this run; the rescan still runs
                        logger.info("[plex] Superseded versions kept this run — could not "
                                    "read Plex's media-deletion setting: %s", e)
                        return out
                if not allowed:
                    out['deletion_disabled'] = True
                    _say_once('deletion', "[plex] Superseded versions kept — Plex's \"Allow "
                              "media deletion\" is off")
                    return out
                _plex_prune_said.discard('deletion')
                marked_for = now - newest[rk]
                if marked_for >= _PLEX_PRUNE_FRESH:   # moot when the removal below succeeds
                    _plex_prune_held[rk] = (mono + (
                        _PLEX_PRUNE_HOLD if marked_for < _PLEX_PRUNE_MIN_AGE
                        else _PLEX_PRUNE_OLD_HOLD), newest[rk])
                try:
                    status = plex.media_status(rk)
                except PlexError as e:
                    logger.info("[plex] Could not read item %s: %s", rk, e)
                    continue
                players = _players(status, item_marked, root, pairs, library_dedup)
                for mid, rels in sorted(gone.items()):
                    if out['removed'] >= _PLEX_PRUNE_MAX:
                        break
                    keep = None
                    if age[mid] >= _PLEX_PRUNE_MIN_AGE:
                        keep = next((m for m in players if _same_folder(m, rels)), None)
                    if keep is None:
                        keep = next((m for m in players
                                     if arr.confirm(media_type, m.rel_paths, rels)), None)
                    if keep is None:
                        continue
                    try:   # re-read right before deleting: Plex may have moved on
                        latest = {m.media_id: m for m in plex.media_status(rk)}
                    except PlexError as e:
                        logger.info("[plex] Could not re-read item %s: %s", rk, e)
                        break
                    now_m, now_keep = latest.get(mid), latest.get(keep.media_id)
                    if (now_m is None or now_m.exists or set(now_m.rel_paths) != rels
                            or now_keep is None or not now_keep.exists
                            or set(now_keep.rel_paths) != set(keep.rel_paths)
                            or not all(_version_file_gone(root, r) for r in rels)):
                        continue
                    try:
                        plex.delete_media(rk, mid)
                    except PlexError as e:
                        out['failed'] += 1
                        logger.warning("[plex] Could not remove superseded version %s of item "
                                       "%s: %s", mid, rk, e)
                        continue
                    out['removed'] += 1
                    out['removed_ids'].add((rk, mid))
                    rel = sorted(rels)[0]
                    logger.info("[plex] Removed superseded version %r — %r plays in its place",
                                rel, sorted(keep.rel_paths)[0])
                    removed.append((rel.split('/')[0], media_type))
                    lost = [r for r in keep.rel_paths if not _path_present(root, r)]
                    if lost:
                        _halt_plex_prune(rk, lost)
                        out['blocked'] = _plex_prune_blocked()
                        return out
        return out
    finally:
        _log_plex_cleanup(removed)


def _log_plex_cleanup(removed):
    """One history event per title for the superseded versions removed."""
    if not removed:
        return
    from utils import history
    counts = {}
    for title, media_type in removed:
        counts[(title, media_type)] = counts.get((title, media_type), 0) + 1
    for (title, media_type), count in counts.items():
        history.log_event('plex_cleanup', title, source='plex', meta={
            'cause': history.CAUSE_PLEX_SUPERSEDED_REMOVED,
            'count': count,
            'media_type': media_type,
        })


class _RescanFolder:
    """One folder to rescan: Plex section, folder relative to its root, the
    local folder, and the media ids of the marked versions in it whose
    files play."""

    __slots__ = ('section', 'rel_dir', 'local_dir', 'media_type', 'versions')

    def __init__(self, section, rel_dir, local_dir, media_type, versions):
        self.section, self.rel_dir, self.local_dir = section, rel_dir, local_dir
        self.media_type, self.versions = media_type, versions


def _marked_parts(plex, trashed_only=False):
    """``{media type: (library root, parts Plex marked unavailable)}`` for
    each local library folder that answers — listed once per run and shared
    by the clean-up and the rescan (*trashed_only*: Plex does the filtering).
    Raises ``PlexError`` when Plex can't be listed."""
    out = {}
    for media_type, env_key in (('show', 'BLACKHOLE_LOCAL_LIBRARY_TV'),
                                ('movie', 'BLACKHOLE_LOCAL_LIBRARY_MOVIES')):
        root = os.environ.get(env_key, '').strip()
        if not root:
            continue
        try:   # a stale network share would hang (or fool) every check after
            if not _listdir_with_timeout(root, 15):
                continue
        except (OSError, TimeoutError) as e:
            logger.info("[plex] Not checking %s for unavailable versions — it isn't readable: %s",
                        root, e)
            continue
        out[media_type] = (root, plex.unavailable_parts(media_type, trashed_only=trashed_only))
    return out


def _rescan_candidates(marked, pairs, library_dedup):
    """``(folders worth a rescan, unfinished)`` from *marked* (see
    ``_marked_parts``): at most ``_PLEX_RESCAN_MAX_FOLDERS`` folders, found
    within ``_PLEX_RESCAN_BUDGET`` seconds of file checks per media type.
    *unfinished* says a limit stopped the search; the next run resumes
    where it stopped."""
    now = time.monotonic()
    for key, (_strikes, until) in list(_plex_rescan_held.items()):
        if until and until <= now:
            del _plex_rescan_held[key]
    out, unfinished = [], False
    for media_type, (root, parts) in marked.items():
        by_folder = {}   # (section, rel_dir) -> {media id: [rel paths]}
        for part in parts:
            rel_dir = os.path.dirname(part.rel_path)
            if not rel_dir:   # loose in the section root: a rescan would cover the whole section
                continue
            (by_folder.setdefault((part.section, rel_dir), {})
             .setdefault(part.media_id, []).append(part.rel_path))
        keys = sorted(by_folder)
        cursor = _plex_rescan_cursor.pop(media_type, None)
        if cursor is not None:   # resume where the last run stopped, then wrap round
            keys = [k for k in keys if k >= cursor] + [k for k in keys if k < cursor]
        deadline = time.monotonic() + _PLEX_RESCAN_BUDGET
        for key in keys:
            if len(out) >= _PLEX_RESCAN_MAX_FOLDERS:
                _plex_rescan_cursor[media_type] = key
                logger.info("[plex] More folders with unavailable versions are left for the "
                            "next run")
                return out, True
            if _out_of_time(deadline):
                _plex_rescan_cursor[media_type] = key
                logger.info("[plex] File checks for %s ran out of time — the rest is checked "
                            "next run", media_type)
                unfinished = True
                break
            if _plex_rescan_held.get(key, (0, 0))[1] > now:
                continue
            local_dir = _library_file(root, key[1])
            if not local_dir:
                continue
            playing = [m for m, rels in by_folder[key].items()
                       if all(_plays_now(_library_file(root, r), pairs, library_dedup)
                              for r in rels)]
            if playing and _links_all_reachable(local_dir, pairs, library_dedup):
                out.append(_RescanFolder(key[0], key[1], local_dir, media_type, playing))
    return out, unfinished


def _out_of_time(deadline):
    return time.monotonic() > deadline


def _library_file(root, rel_path):
    """*rel_path* under the local library *root*, or None when it isn't a
    path inside it (Plex reports files outside its section roots as-is)."""
    if not rel_path or os.path.isabs(rel_path):
        return None
    root = os.path.normpath(root)
    path = os.path.normpath(os.path.join(root, rel_path))
    return path if path.startswith(root.rstrip(os.sep) + os.sep) else None


def _plays_now(path, pairs, library_dedup):
    """True when the version's file is there: a link whose debrid file is on
    a readable mount, or a real file.  A link to an unknown place is not."""
    if not path:
        return False
    if os.path.islink(path):
        return library_dedup.link_resolves(path, pairs) is True
    return os.path.isfile(path)


def _links_all_reachable(local_dir, pairs, library_dedup):
    """True when every link in the folder (and below) points at a readable
    debrid mount — what Plex sees after the rescan is then what zurgarr sees."""
    def _raise(e):
        raise e
    try:   # a subfolder that can't be read can't be vouched for
        for dirpath, dirnames, filenames in os.walk(local_dir, onerror=_raise):
            for name in dirnames + filenames:
                path = os.path.join(dirpath, name)
                if os.path.islink(path) and \
                        library_dedup.resolve_link_target(path, pairs) is None:
                    return False
    except OSError:
        return False
    return True


def _log_plex_rescans(cleared):
    """One history event per title (top-level folder) for the versions the
    rescan cleared."""
    from utils import history
    by_title = {}
    for folder, count in cleared:
        title = folder.rel_dir.split('/')[0]
        entry = by_title.setdefault(title, [folder.media_type, 0])
        entry[1] += count
    for title, (media_type, count) in by_title.items():
        history.log_event('plex_rescan', title, source='plex', meta={
            'cause': history.CAUSE_PLEX_UNAVAILABLE_RESCAN,
            'count': count,
            'media_type': media_type,
        })


def enforce_source_preferences():
    """Enforce prefer-debrid/prefer-local preferences across the library."""
    from utils.library import get_scanner

    scanner = get_scanner()
    if scanner is None:
        return {'status': 'error', 'message': 'Library scanner not initialized'}

    # Run a scan with forced preference enforcement (no env var mutation)
    data = scanner.scan(force_enforce=True)
    _publish_scan(scanner, data)

    movies = len(data.get('movies', []))
    shows = len(data.get('shows', []))
    return {
        'status': 'success',
        'message': f'Enforced preferences across {movies} movies, {shows} shows',
        'items': movies + shows,
    }


# ---------------------------------------------------------------------------
# Task: Housekeeping (Priority 2)
# ---------------------------------------------------------------------------

def housekeeping():
    """Clean stale state: pending badges, old retry metadata, empty dirs."""
    cleaned = 0

    # 1. Clean stale pending state
    # Normal entries (to-debrid, to-local, to-local-fallback): 7 days
    # debrid-unavailable entries: 30 days (persist until user acts or expires)
    try:
        from utils.library_prefs import get_all_pending, clear_pending
        pending = get_all_pending()
        stale_titles = []
        for title, data in pending.items():
            created = data.get('created')
            if not created:
                continue
            try:
                created_dt = datetime.fromisoformat(created)
                age_days = (datetime.now(timezone.utc) - created_dt.replace(
                    tzinfo=timezone.utc if created_dt.tzinfo is None else created_dt.tzinfo
                )).days
                max_age = 30 if data.get('direction') == 'debrid-unavailable' else 7
                if age_days > max_age:
                    stale_titles.append(title)
            except (ValueError, TypeError):
                pass
        for title in stale_titles:
            clear_pending(title)
            cleaned += 1
            logger.info(f"[scheduler] Cleared stale pending state for '{title}'")
    except Exception as e:
        logger.error(f"[scheduler] Error cleaning pending state: {e}")

    # 2. Clean empty directories in completed folder
    # Under labeled mode, the tree is completed_dir/<label>/<release>/... so
    # we walk bottom-up and re-check emptiness at each level (os.walk's
    # `dirs` list goes stale once we remove children). The top-level
    # completed_dir and its label dirs are never removed — the label dir is
    # the arr's blackhole Watch Folder, and the arr fails while it's missing.
    from utils.env import completed_dir_from_env
    from utils.blackhole import _is_valid_label
    completed_dir = completed_dir_from_env()
    try:
        if os.path.isdir(completed_dir):
            for root, _dirs, _files in os.walk(completed_dir, topdown=False):
                if root == completed_dir:
                    continue
                if (os.path.dirname(root) == completed_dir
                        and _is_valid_label(os.path.basename(root))):
                    continue
                try:
                    if not os.listdir(root):
                        os.rmdir(root)
                        cleaned += 1
                        logger.debug(f"[scheduler] Removed empty directory: {root}")
                except OSError:
                    pass
    except Exception as e:
        logger.error(f"[scheduler] Error cleaning empty dirs: {e}")

    # 3. Clean old blackhole retry payloads + metadata in failed/.  The
    # failed/ tree holds the original .torrent/.magnet payloads alongside
    # their .meta sidecars.  ``BlackholeWatcher._retry_failed`` DOES poll
    # this tree and will retry items up to ``MAX_RETRIES`` (3) with the
    # ``RETRY_SCHEDULE`` backoff ([5m, 15m, 1h]); once retries >=
    # MAX_RETRIES or alt_exhausted=True it skips the file on every pass
    # and nothing else touches it.  Parked drops (provider/arr outage)
    # are the exception: they retry uncounted on ``PARK_SCHEDULE`` (≤1h)
    # for as long as the outage lasts, keeping the arr-drop mtime — so a
    # payload whose sidecar says it's still retrying is kept regardless
    # of its age.  A payload that's terminal (or hasn't been retried) for
    # 7 days is safely abandoned.  Without this sweep the payload class
    # would accumulate indefinitely while only the .meta sidecars ever
    # got cleaned.  Supports both flat (watch_dir/failed/<file>) and labeled
    # (watch_dir/failed/<label>/<file>) layouts via the recursive walk.
    # Non-retry file types are preserved so a misplaced file can be
    # inspected manually.
    now = time.time()
    from utils.env import watch_dir_from_env
    watch_dir = watch_dir_from_env()
    try:
        from utils.blackhole import RetryMeta
        failed_root = os.path.join(watch_dir, 'failed')
        if os.path.isdir(failed_root):
            # followlinks=False (default, but explicit for defensive clarity):
            # a symlinked subdir under failed/ must not let the sweep escape
            # the tree.  Symlinked files inside failed/ are still listed under
            # *files* and their os.remove() unlinks the link rather than the
            # target, so there's no escape that way either.
            for root, _dirs, files in os.walk(failed_root, followlinks=False):
                for fname in files:
                    if not (fname.endswith('.meta')
                            or fname.endswith('.magnet')
                            or fname.endswith('.torrent')):
                        continue
                    fpath = os.path.join(root, fname)
                    try:
                        age_days = (now - os.path.getmtime(fpath)) / 86400
                        if (age_days > 7 and not fname.endswith('.meta')
                                and RetryMeta.still_retrying(fpath, 7 * 86400)):
                            continue
                        if age_days > 7:
                            os.remove(fpath)
                            cleaned += 1
                            # INFO rather than DEBUG so operators auditing
                            # "what did housekeeping delete?" don't need to
                            # flip log levels — destructive actions deserve
                            # visible logging by default.
                            logger.info(f"[scheduler] Removed stale failed/ item: {fpath}")
                    except OSError:
                        pass
    except Exception as e:
        logger.error(f"[scheduler] Error cleaning failed/ items: {e}")

    # 4. Rotate history log
    try:
        if _history:
            _history.rotate()
    except Exception as e:
        logger.error(f"[scheduler] Error rotating history: {e}")

    # 4b. Prune old Zurg daily logs.  Zurg rotates by date but never deletes,
    # and a single noisy day can produce a multi-GB file that then sits on
    # disk forever (2026-07-14 disk audit: one 8 GB file plus 200+ files
    # going back years).  mtime-based, so the file zurg is still writing is
    # never touched; non-log files in the dir are ignored.
    for logs_dir in _ZURG_LOG_DIRS:
        try:
            if not os.path.isdir(logs_dir):
                continue
            for fname in os.listdir(logs_dir):
                if not (fname.startswith('zurg-') and fname.endswith('.log')):
                    continue
                fpath = os.path.join(logs_dir, fname)
                if not os.path.isfile(fpath):
                    continue
                try:
                    age_days = (now - os.path.getmtime(fpath)) / 86400
                    if age_days > _ZURG_LOG_RETENTION_DAYS:
                        os.remove(fpath)
                        cleaned += 1
                        logger.info(f"[scheduler] Removed old zurg log: {fpath}")
                except OSError:
                    pass
        except Exception as e:
            logger.error(f"[scheduler] Error pruning zurg logs in {logs_dir}: {e}")

    # 5. Expire old auto-added blocklist entries
    try:
        from utils import blocklist as _blocklist_mod
        expired = _blocklist_mod.expire()
        if expired:
            cleaned += expired
    except Exception as e:
        logger.error(f"[scheduler] Error expiring blocklist entries: {e}")

    if cleaned and _history:
        _history.log_event('task_completed', 'Housekeeping', source='scheduler',
                           detail=f'Cleaned {cleaned} item(s)',
                           meta={'cause': 'task_housekeeping',
                                 'cleaned': cleaned})

    return {'status': 'success', 'message': f'Cleaned {cleaned} items', 'items': cleaned}


# ---------------------------------------------------------------------------
# Task: Config Backup (Priority 3)
# ---------------------------------------------------------------------------

_backup_ran = False     # config_backup has run since this start


def config_backup():
    """Write a tar.gz backup archive to /config/backups/ and prune old ones.

    Archive bundles .env, settings.json, library_prefs.json, blocklist.json
    with a manifest for restore.  Retention is controlled by
    ``CONFIG_BACKUP_RETENTION`` (default 7).  Pruning only touches files
    matching the archive filename pattern — pre-restore snapshot dirs
    under the same /config/backups/ are left alone.
    """
    from utils import backup as _backup

    backup_dir = os.environ.get('CONFIG_BACKUP_DIR', _backup.DEFAULT_BACKUP_DIR)
    try:
        keep = max(1, int(os.environ.get('CONFIG_BACKUP_RETENTION', '7')))
    except ValueError:
        keep = 7

    # The first run comes 5 minutes after every start.  Without the check a
    # day of restarts pushed all older backups out.  Later runs (the schedule,
    # Run now) always make one.
    global _backup_ran
    first, _backup_ran = not _backup_ran, True
    try:
        newest = max((os.path.getmtime(os.path.join(backup_dir, b['name']))
                      for b in _backup.list_backups(backup_dir)), default=None)
    except OSError:
        newest = None
    if first and newest is not None and 0 <= time.time() - newest < _get_interval('CONFIG_BACKUP_INTERVAL') / 2:
        return {'status': 'success', 'message': 'Last backup is recent — none made', 'items': 0}

    try:
        archive = _backup.create_backup_file(
            config_dir=_backup.DEFAULT_CONFIG_DIR, backup_dir=backup_dir
        )
    except Exception as e:
        logger.error(f"[scheduler] Config backup failed: {e}")
        return {'status': 'error', 'message': str(e)}

    pruned = 0
    try:
        pruned = _backup.prune_old_backups(backup_dir, keep=keep)
    except Exception as e:
        logger.warning(f"[scheduler] Error pruning old backups: {e}")

    size = archive.stat().st_size if archive.exists() else 0
    msg = f'Wrote {archive.name} ({size} bytes)'
    if pruned:
        msg += f', pruned {pruned}'
    return {'status': 'success', 'message': msg, 'items': 1}


# ---------------------------------------------------------------------------
# Task: Mount Liveness Probe (Priority 3)
# ---------------------------------------------------------------------------

def _has_real_media_files(path, sample_limit=10):
    """Quick-sample a library directory for real (non-symlink) media files.

    Checks up to *sample_limit* top-level subdirectories for at least one
    non-symlink media file.  Descends into Season subdirectories for TV
    libraries (Show/Season XX/episode.mkv).  Returns True as soon as one
    is found.
    """
    checked = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if checked >= sample_limit:
                    break
                checked += 1
                try:
                    with os.scandir(entry.path) as sub:
                        for f in sub:
                            ext = os.path.splitext(f.name)[1].lower()
                            if ext in MEDIA_EXTENSIONS and f.is_file(follow_symlinks=False):
                                return True
                            # Descend into Season subdirs for TV libraries
                            if f.is_dir(follow_symlinks=False):
                                try:
                                    with os.scandir(f.path) as deep:
                                        for g in deep:
                                            if (os.path.splitext(g.name)[1].lower() in MEDIA_EXTENSIONS
                                                    and g.is_file(follow_symlinks=False)):
                                                return True
                                except OSError:
                                    pass
                except OSError:
                    continue
    except OSError:
        pass
    return False


def _check_local_library_health():
    """Quick check that local library paths still have real (non-symlink) files.

    When a network mount (NFS/SMB) drops silently, the bind-mounted path
    inside the container still exists but only contains debrid symlinks
    that Zurgarr created locally.  Detecting the absence of real files
    catches this early and sends a notification.
    """
    local_movies = os.environ.get('BLACKHOLE_LOCAL_LIBRARY_MOVIES', '').strip()
    local_tv = os.environ.get('BLACKHOLE_LOCAL_LIBRARY_TV', '').strip()

    for label, path in [('movies', local_movies), ('tv', local_tv)]:
        if not path or not os.path.isdir(path):
            continue
        has_real = _has_real_media_files(path)
        prev = _local_library_baselines.get(label)

        if prev is True and not has_real and not _local_library_alerted.get(label):
            logger.error(
                f"[scheduler] Local {label} library has no real files — "
                f"network mount may have dropped: {path}"
            )
            try:
                from utils.notifications import notify
                notify('health_error', f'Local Library Down: {label}',
                       f'Local {label} library at {path} has no real media files. '
                       f'A network mount may have dropped.',
                       level='error')
            except Exception as exc:
                logger.debug(f"[scheduler] Failed to send mount-drop notification: {exc}")
            _local_library_alerted[label] = True
        elif has_real:
            if _local_library_alerted.get(label):
                logger.info(f"[scheduler] Local {label} library recovered: {path}")
            _local_library_baselines[label] = True
            _local_library_alerted[label] = False


# Mount-probe thresholds.  Surfaced as module constants so the test
# suite can monkeypatch them and so a future operator can tune via
# code review rather than spelunking through magic numbers.
_SLOW_MOUNT_THRESHOLD_SEC = 5      # listdir slower than this → log WARN
_LISTDIR_TIMEOUT_SEC = 15          # hard cap on listdir before we give up
                                    # (a wedged FUSE that responds-but-slow
                                    # would otherwise hang the scheduler
                                    # thread forever; this is the only
                                    # tier of defense)


def _rclone_mount_registered(mount_name):
    """Whether rclone set up *mount_name* (its RC URL is registered)."""
    try:
        from rclone.rclone import _rc_urls
        return mount_name in _rc_urls
    except Exception:
        return False


def _listdir_with_timeout(path, timeout):
    """``os.listdir(path)`` with a wall-clock timeout.

    A wedged FUSE driver (rclone busy with vfs-refresh, blocked on a
    debrid 5xx, or genuinely stuck) doesn't raise — it just never
    returns.  ``signal.alarm`` only works from the main thread, and the
    scheduler runs in a worker, so we use a daemon thread with a
    bounded join.  On timeout the worker is *leaked* (no portable way
    to cancel a blocking syscall in another thread) but the caller is
    no longer wedged, and the daemon flag keeps the leak from
    preventing interpreter shutdown.

    Returns the listing on success.  Raises ``TimeoutError`` on
    timeout — the caller maps that to ``'error'``.  Raises the
    underlying ``OSError`` if the worker raised.
    """
    import threading
    result = {}

    def _run():
        try:
            result['entries'] = os.listdir(path)
        except BaseException as exc:  # noqa: BLE001 - propagate to caller
            result['exc'] = exc

    t = threading.Thread(target=_run, name=f'mount-probe-{os.path.basename(path)}', daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f'listdir({path!r}) did not return within {timeout}s')
    if 'exc' in result:
        raise result['exc']
    return result['entries']


def _probe_mount(mount_path, tolerate_timeout=False):
    """Probe a single FUSE mount.

    Returns ``(status, message, items)`` where status is one of
    ``'success'`` / ``'error'`` / ``'absent'``.  ``'absent'`` signals
    the path is not a mount at all (caller decides whether that's a
    real error or just "this mount isn't configured").  Distinguishing
    error vs absent matters for the dual-mount summary: a missing TB
    mount on a single-debrid install shouldn't degrade RD-only health.

    A wedged-but-not-erroring FUSE (rclone hung mid-operation) is
    bounded to ``_LISTDIR_TIMEOUT_SEC`` so one stuck mount can't block
    the entire scheduler thread (which also runs verify_symlinks,
    library_scan, debrid_health sweeps, etc).

    ``tolerate_timeout`` softens *only* the timeout case to a slow-but-
    alive ``'success'`` (used for TorBox, whose tight rate limit makes a
    full FUSE walk routinely 429-throttle past the deadline — a slow
    walk there is expected, not a dead mount).  A genuinely dead mount
    still raises ENOTCONN, which is handled as ``'error'`` regardless.
    """
    if not os.path.isdir(mount_path):
        return 'absent', f'Mount path does not exist: {mount_path}', 0
    if not os.path.ismount(mount_path):
        return 'absent', f'Not a mount point: {mount_path}', 0
    try:
        start = time.time()
        entries = _listdir_with_timeout(mount_path, _LISTDIR_TIMEOUT_SEC)
        elapsed = time.time() - start
        if elapsed > _SLOW_MOUNT_THRESHOLD_SEC:
            logger.warning(f"[scheduler] Mount {mount_path} is slow: listdir took {elapsed:.1f}s")
            return 'success', f'Mount responsive but slow ({elapsed:.1f}s)', len(entries)
        return 'success', f'{len(entries)} entries, {elapsed:.2f}s', len(entries)
    except TimeoutError as e:
        if tolerate_timeout:
            # A rate-limited mount (TorBox 429-throttling the FUSE walk)
            # is alive, just slow — reporting 'error' would flap the
            # System page red on every TB walk.  Only the *timeout* case
            # is softened; a dead mount raises ENOTCONN (handled below).
            logger.warning(f"[scheduler] Mount {mount_path} slow/rate-limited "
                           f"(no listing within {_LISTDIR_TIMEOUT_SEC}s): {e}")
            return 'success', f'Mount responsive but rate-limited ({e})', 0
        logger.error(f"[scheduler] Mount {mount_path} hung past {_LISTDIR_TIMEOUT_SEC}s: {e}")
        return 'error', f'Mount hung: {e}', 0
    except Exception as e:  # noqa: BLE001 — FUSE bindings raise non-OSError too
        # Half-stuck FUSE (mount table entry persists, rclone process
        # died) returns ENOTCONN here — the canonical failure mode this
        # probe needs to surface to operators.  Widened beyond OSError
        # because libfuse bindings can surface decode/parse errors on
        # corrupted dentry blocks too.
        logger.error(f"[scheduler] Mount {mount_path} is unresponsive: {e}")
        return 'error', f'Mount unresponsive: {e}', 0


# Consecutive-unresponsive counts and last-heal stamps per mount path.
# Module-level (not task-local) because each probe run is a fresh call —
# the streak has to survive between scheduler ticks.
_MOUNT_SELFHEAL_FAILS = 2        # consecutive unresponsive probes before healing
_MOUNT_SELFHEAL_COOLDOWN = 600   # min seconds between heal attempts per mount
_mount_unresponsive_counts = {}
_mount_last_selfheal = {}


def _selfheal_enabled():
    return str(os.environ.get('MOUNT_SELFHEAL_ENABLED', 'true')).lower() == 'true'


def _zurg_mount_registered():
    """Whether a Zurg-backed rclone mount is running in this container
    (it only starts at boot, so a runtime ZURG_ENABLED flip doesn't change it).
    The TorBox mount is told apart by the flag rclone.setup sets on its
    handler (a name check would misfire on a renamed mount, or a Zurg mount
    that happens to be called "torbox")."""
    from utils.processes import _process_registry, _registry_lock
    with _registry_lock:
        return any(e['process_name'].lower() == 'rclone'
                   and getattr(e.get('handler'), 'no_dependencies', False) is not True
                   for e in _process_registry)


def _mount_liveness_wanted():
    """Register the liveness task when there's a mount to watch or a local
    library to health-check (that alert lives in the same task)."""
    local = (env_or_default('BLACKHOLE_LOCAL_LIBRARY_TV', '') or
             env_or_default('BLACKHOLE_LOCAL_LIBRARY_MOVIES', ''))
    return _rclone_mount_expected() or bool(local)


def _maybe_selfheal_mount(mount_path, status, message):
    """Auto-recover a dead FUSE mount (the ENOTCONN corpse).

    The canonical failure: rclone was SIGKILLed (container recreate) and
    left a stale mount-table entry; the supervisor's rclone restarts then
    crashloop on "directory already mounted" until an operator manually
    lazy-unmounts.  Detection has existed in this probe for a while — this
    closes the detection→remediation gap: after ``_MOUNT_SELFHEAL_FAILS``
    consecutive unresponsive probes, lazy-unmount the corpse (reusing the
    startup ladder in ``rclone.rclone._force_clear_stale_mount``) and
    restart the owning rclone process.

    Deliberately narrow: heals ONLY the 'Mount unresponsive' signature
    (dead FUSE daemon).  'Mount hung' (alive-but-slow rclone) and 'absent'
    are left alone — killing a live rclone mid-operation risks worse.
    Never unmounts unless the matching rclone process is registered, so
    there is always something to remount with.

    Returns True when a heal was attempted and the rclone restart
    succeeded.
    """
    if status != 'error' or 'unresponsive' not in (message or ''):
        _mount_unresponsive_counts.pop(mount_path, None)
        return False
    count = _mount_unresponsive_counts.get(mount_path, 0) + 1
    _mount_unresponsive_counts[mount_path] = count
    if not _selfheal_enabled() or count < _MOUNT_SELFHEAL_FAILS:
        return False
    now = time.monotonic()
    last = _mount_last_selfheal.get(mount_path)
    if last is not None and now - last < _MOUNT_SELFHEAL_COOLDOWN:
        return False

    from utils.processes import restart_service, service_registered
    mn = os.path.basename(mount_path.rstrip('/'))
    if not service_registered('rclone', key_type=mn):
        # Deliberately NOT latching the cooldown: nothing was attempted, so
        # the moment an rclone registers (startup ordering) the very next
        # probe may heal.  Throttle the log via the streak count instead.
        if count == _MOUNT_SELFHEAL_FAILS or count % 10 == 0:
            logger.error(
                f"[scheduler] Mount {mount_path} is dead but no rclone "
                f"process is registered for '{mn}' — cannot self-heal, "
                f"operator attention needed")
        return False

    _mount_last_selfheal[mount_path] = now
    logger.warning(
        f"[scheduler] Mount {mount_path} unresponsive for {count} "
        f"consecutive probes — self-healing: lazy-unmount + rclone "
        f"restart ({mn})")
    try:
        from rclone.rclone import _force_clear_stale_mount
        _force_clear_stale_mount(mount_path, logger)
    except Exception as e:
        logger.error(f"[scheduler] Self-heal unmount of {mount_path} "
                     f"failed: {e}")
    restarted = False
    try:
        restarted = restart_service('rclone', key_type=mn)
    except Exception as e:
        logger.error(f"[scheduler] Self-heal rclone restart for '{mn}' "
                     f"failed: {e}")
    if restarted:
        logger.info(f"[scheduler] Self-heal complete — rclone ({mn}) "
                    f"restarted for {mount_path}")
        _mount_unresponsive_counts.pop(mount_path, None)
    else:
        logger.error(f"[scheduler] Self-heal could not restart rclone "
                     f"({mn}) — mount {mount_path} remains dead")
    if _history:
        try:
            _history.log_event(
                'repair' if restarted else 'failed',
                f'Mount {mount_path}',
                source='scheduler',
                meta={'cause': _history.CAUSE_MOUNT_SELFHEAL,
                      'mount': mount_path,
                      'restarted': restarted})
        except Exception:
            pass
    return restarted


def mount_liveness_probe():
    """Verify rclone FUSE mounts (RD/AD + TB) and local library mounts are healthy.

    Probes the primary mount (``BLACKHOLE_RCLONE_MOUNT``) and the TB
    mount when configured.  Either being dead degrades the overall
    status — neither mount being silently dead is the failure mode this
    probe was added to catch.  Plan 39 dual-debrid: pre-fix this only
    probed the RD mount, so a dead TB mount left the System page green
    while every TB grab silently timed out at 300s.
    """
    rclone_mount = env_or_default('BLACKHOLE_RCLONE_MOUNT', '/data')

    # Deferred-start retry: a WebDAV endpoint unreachable during startup
    # (host crash-reboot → container up before network/DNS) makes setup()
    # skip that mount permanently — _maybe_selfheal_mount can't help
    # because no rclone process was ever registered.  Piggyback on this
    # probe's cadence to retry the skipped setup until it succeeds.
    if _selfheal_enabled():
        try:
            from rclone.rclone import retry_pending_mounts
            started = retry_pending_mounts()
        except Exception as e:
            logger.error(f"[scheduler] Deferred rclone mount retry failed: {e}")
            started = []
        for mn in started:
            mount_path = f"/data/{mn}"
            logger.info(f"[scheduler] Deferred rclone setup succeeded — "
                        f"mount '{mn}' is now starting")
            if _history:
                try:
                    _history.log_event(
                        'repair',
                        f'Mount {mount_path}',
                        source='scheduler',
                        meta={'cause': _history.CAUSE_MOUNT_DEFERRED_START,
                              'mount': mount_path})
                except Exception:
                    pass

    # Primary (RD/AD) — always checked.  This is the load-bearing mount;
    # an absent or unresponsive primary is always an error.
    if _rclone_mount_expected() or _zurg_mount_registered():
        primary_status, primary_msg, primary_items = _probe_mount(rclone_mount)
        if primary_status == 'absent':
            # Primary missing is a real error (existing behavior).
            primary_status = 'error'
        _maybe_selfheal_mount(rclone_mount, primary_status, primary_msg)
    else:
        # Zurg off / no RD-AD key: no primary mount is expected.
        primary_status, primary_msg, primary_items = 'success', 'No Zurg mount expected (Zurg is off, or no Real-Debrid/AllDebrid key)', 0

    # Optional TB mount.  Gated on the same three env vars
    # ``rclone/rclone.py::_torbox_mount_configured`` checks, so we don't
    # waste a probe on TB-unconfigured installs.  ``mount_for_debrid(TORBOX)``
    # always synthesises a path even without credentials (it falls back
    # to ``/data/torbox``), so a pure-discovery probe would falsely
    # report 'absent' on every RD-only install — which would be a
    # constant 'not a mount point' / 'path does not exist' message in
    # the System UI for users who never enabled TB.  Worse, if a future
    # change made ``BLACKHOLE_RCLONE_MOUNT`` point to ``/data/torbox``
    # (an unusual but valid config), the bare-discovery code would
    # probe the same mount twice.  Env-gate keeps the probe scoped.
    from utils import boot_layout
    tb_configured = boot_layout.torbox_mount_started()   # set up at start, not now
    tb_mount_path = None
    tb_status, tb_msg, tb_items = None, None, 0
    if tb_configured:
        try:
            from utils.debrid_routing import TORBOX, mount_for_debrid
            # ``mount_for_debrid`` needs the parent of the per-debrid mount-name
            # suffix — same convention as BlackholeWatcher._mount_for and
            # verify_symlinks.
            rclonemn = boot_layout.rclone_mount_name()
            base = rclone_mount.rstrip('/')
            if rclonemn and os.path.basename(base) == rclonemn:
                parent = os.path.dirname(base)
                if parent:
                    base = parent
            tb_mount_path = mount_for_debrid(TORBOX, rclone_mount_base=base)
        except Exception as e:
            logger.debug(f"[scheduler] TB mount discovery failed: {e}")

    if tb_mount_path:
        tb_status, tb_msg, tb_items = _probe_mount(tb_mount_path, tolerate_timeout=True)
        _maybe_selfheal_mount(tb_mount_path, tb_status, tb_msg)

    # The TorBox fast lane's mount: probed and self-healed like the others;
    # while it isn't healthy the lane takes no new torrents (grabs then look
    # on the TorBox mount, as without the lane).
    fast_status, fast_msg = None, None
    from utils.debrid_routing import TORBOX_FAST, fast_lane_enabled
    if tb_mount_path and fast_lane_enabled():
        from utils import fast_lane
        from utils.debrid_routing import mount_for_debrid as _mount_for
        fast_path = _mount_for(TORBOX_FAST, rclone_mount_base=os.path.dirname(
            os.path.normpath(tb_mount_path)))
        if fast_path:
            fast_status, fast_msg, _items = _probe_mount(fast_path, tolerate_timeout=True)
            _maybe_selfheal_mount(fast_path, fast_status, fast_msg)
            if fast_status != 'success':
                fast_lane.set_live(False)
            elif _rclone_mount_registered(os.path.basename(fast_path)):
                fast_lane.set_live(True)

    # Combine.  TB 'absent' means TB not configured — don't degrade.
    # TB 'error' means TB configured but dead — degrade to error.
    if primary_status == 'error':
        overall = 'error'
        message = f'RD: {primary_msg}'
        if tb_status:
            message += f' | TB ({tb_mount_path}): {tb_msg}'
    elif tb_status == 'error':
        overall = 'error'
        message = f'TB ({tb_mount_path}): {tb_msg} | RD: {primary_msg}'
    elif fast_status == 'error':
        overall = 'error'
        message = f'Fast lane: {fast_msg} | RD: {primary_msg}'
    else:
        overall = 'success'
        message = primary_msg
        if tb_status == 'success':
            message += f' | TB: {tb_msg}'

    result = {
        'status': overall,
        'message': message,
        'items': primary_items,
    }
    if tb_status is not None:
        result['tb_items'] = tb_items
        result['tb_mount'] = tb_mount_path
        result['tb_status'] = tb_status

    # Check local library paths for real files (detects NFS/SMB mount drops).
    # Runs after the rclone check so a stale NFS mount doesn't block
    # rclone health reporting.
    _check_local_library_health()

    return result


# ---------------------------------------------------------------------------
# Task: Notification Digest (Daily summary)
# ---------------------------------------------------------------------------

def notification_digest():
    """Send a daily summary notification of the last 24 hours of events."""
    if not _history:
        return {'status': 'skipped', 'message': 'History module not available'}

    now = datetime.now(timezone.utc)
    start_iso = (now - timedelta(hours=24)).isoformat(timespec='seconds')

    result = _history.query(start=start_iso, limit=200)
    events = result.get('events', [])
    if not events:
        return {'status': 'success', 'message': 'No events today, digest skipped'}

    # Tally by event type
    counts = {}
    for ev in events:
        t = ev.get('type', 'unknown')
        counts[t] = counts.get(t, 0) + 1

    # Build human-readable summary
    labels = {
        'grabbed': 'torrents grabbed',
        'cached': 'cached on debrid',
        'symlink_created': 'symlinks created',
        'symlink_failed': 'symlink failures',
        'failed': 'failures',
        'debrid_unavailable': 'marked unavailable',
        'local_fallback_triggered': 'local fallback downloads',
        'blocklist_added': 'blocklisted',
        'cleanup': 'cleanups',
        'source_switch': 'source switches',
        'search': 'searches triggered',
        'rescan': 'rescans triggered',
    }

    parts = []
    for event_type, count in sorted(counts.items(), key=lambda x: -x[1]):
        label = labels.get(event_type, event_type.replace('_', ' '))
        parts.append(f'{count} {label}')

    body = 'Today: ' + ', '.join(parts)

    try:
        from utils.notifications import notify
        notify('daily_digest', 'Zurgarr Daily Summary', body)
    except Exception as e:
        logger.error(f"[scheduler] Digest notification failed: {e}")
        return {'status': 'error', 'message': str(e)}

    return {'status': 'success', 'message': body, 'items': len(events)}


def _compute_digest_delay():
    """Compute seconds until next NOTIFICATION_DIGEST_TIME (local wall clock)."""
    time_str = os.environ.get('NOTIFICATION_DIGEST_TIME', '08:00').strip()
    try:
        parts = time_str.split(':')
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"out of range: {hour}:{minute}")
    except (ValueError, IndexError):
        logger.warning(f"[scheduler] Invalid NOTIFICATION_DIGEST_TIME='{time_str}', using 08:00")
        hour, minute = 8, 0

    now = datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def _rclone_mount_expected():
    """Whether main.py started (or is still retrying) a Zurg rclone mount:
    Zurg on at boot, with a debrid instance (RD/AD), and a mount name.  Fixed
    at container start — a runtime ZURG_ENABLED change doesn't start or stop
    mounts (see utils/boot_layout)."""
    from utils import boot_layout
    started = boot_layout.BOOT_LAYOUT
    return bool(started.zurg and started.instances and boot_layout.BOOT_RCLONE_MOUNT_NAME)


def register_all():
    """Register all scheduled tasks with the central scheduler.

    Called from main.py after all services are initialized.
    Tasks that depend on optional features check their own prerequisites
    and skip registration if not applicable.
    """
    from utils.task_scheduler import scheduler

    # Priority 1 — High
    blackhole_enabled = os.environ.get('BLACKHOLE_ENABLED', 'false').lower() == 'true'

    # Audit Download Routing — only if Sonarr or Radarr is configured
    sonarr_url = os.environ.get('SONARR_URL', '')
    radarr_url = os.environ.get('RADARR_URL', '')
    if blackhole_enabled and (sonarr_url or radarr_url):
        scheduler.register(
            'audit_download_routing',
            audit_download_routing,
            interval_seconds=_get_interval('ROUTING_AUDIT_INTERVAL'),
            description='Verify download client/indexer tag routing in Sonarr/Radarr',
            initial_delay=300,  # 5 min after startup (let arrs settle)
        )

        scheduler.register(
            'clean_stale_queue',
            clean_stale_queue_items,
            interval_seconds=_get_interval('QUEUE_CLEANUP_INTERVAL'),
            description='Remove stale downloadClientUnavailable queue items; fix misfiled blackhole imports',
            initial_delay=120,  # 2 min after startup
        )

    # Library Scan — only if status UI is enabled (scanner depends on it)
    status_ui = os.environ.get('STATUS_UI_ENABLED', 'false').lower() == 'true'
    if status_ui:
        scheduler.register(
            'library_scan',
            library_scan,
            interval_seconds=_get_interval('LIBRARY_SCAN_INTERVAL'),
            description='Scan debrid mount and local library, auto-create symlinks',
            initial_delay=120,  # 2 min
        )

        scheduler.register(
            'new_request_check',
            new_request_check,
            interval_seconds=_NEW_REQUEST_CHECK_INTERVAL,
            description='Run Wanted recovery for new requests Sonarr/Radarr grabbed nothing for',
            initial_delay=180,
        )

    # TorBox fast lane — move links to the TorBox mount once it lists them
    from utils.debrid_routing import fast_lane_enabled
    from utils import fast_lane_registry
    if fast_lane_enabled() or fast_lane_registry.entries():   # drains with the lane off
        scheduler.register(
            'fast_lane_switchback',
            fast_lane_switchback,
            interval_seconds=_FAST_LANE_SWITCHBACK_INTERVAL,
            description='Move TorBox fast lane links to the TorBox mount once TorBox lists them',
            initial_delay=60,
        )

    # Verify Symlinks — only if blackhole symlinks are enabled
    symlinks_enabled = os.environ.get('BLACKHOLE_SYMLINK_ENABLED', 'false').lower() == 'true'
    if symlinks_enabled:
        scheduler.register(
            'verify_symlinks',
            verify_symlinks,
            interval_seconds=_get_interval('SYMLINK_VERIFY_INTERVAL'),
            description='Check debrid symlinks and remove broken ones',
            initial_delay=600,  # 10 min
        )

        # Duplicate-link tidy — registered whenever symlinks are enabled;
        # the LIBRARY_DUPLICATE_TIDY gate is read on every run so a SIGHUP
        # reload switches it on/off without a restart.
        scheduler.register(
            'duplicate_tidy',
            library_duplicate_tidy,
            interval_seconds=_DUPLICATE_TIDY_INTERVAL,
            description='Remove duplicate debrid links Sonarr/Radarr have replaced '
                        '(LIBRARY_DUPLICATE_TIDY)',
            initial_delay=1800,  # 30 min
        )

    # Plex "unavailable" rescan — always registered; PLEX_REFRESH and the
    # Plex address/token are checked on every run.
    scheduler.register(
        'plex_unavailable_rescan',
        plex_unavailable_rescan,
        interval_seconds=_PLEX_RESCAN_INTERVAL,
        description='Rescan folders Plex marked unavailable while a debrid mount was down',
        initial_delay=600,  # 10 min
    )
    scheduler.register(
        'plex_upgrade_cleanup',
        plex_upgrade_cleanup,
        interval_seconds=_PLEX_PRUNE_INTERVAL,
        description='Remove old versions Plex keeps after an upgrade (the trash can on posters)',
        initial_delay=900,  # 15 min
    )

    # Priority 2 — Medium

    # Enforce Source Preferences — only if preferences exist
    if status_ui:
        scheduler.register(
            'enforce_preferences',
            enforce_source_preferences,
            interval_seconds=_get_interval('PREFERENCE_ENFORCE_INTERVAL'),
            description='Enforce prefer-debrid/prefer-local source preferences',
            initial_delay=_get_interval('PREFERENCE_ENFORCE_INTERVAL'),
            enabled=os.environ.get('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'false').lower() == 'true',
        )

    # Housekeeping — always enabled
    scheduler.register(
        'housekeeping',
        housekeeping,
        interval_seconds=_get_interval('HOUSEKEEPING_INTERVAL'),
        description='Clean stale pending state, empty dirs, old metadata',
        initial_delay=3600,  # 1 hour after startup
    )

    # Priority 3 — Nice to Have

    # CONFIG_BACKUP_INTERVAL=0 disables scheduled backups (manual
    # backup/restore via the Settings UI still work).  Any other value is
    # seconds; empty falls back to the _DEFAULTS entry (24h).
    backup_interval = _get_interval('CONFIG_BACKUP_INTERVAL')
    if backup_interval > 0:
        scheduler.register(
            'config_backup',
            config_backup,
            interval_seconds=backup_interval,
            description='Archive .env, settings.json, library_prefs.json, blocklist.json to /config/backups/',
            initial_delay=300,  # 5 min after startup
        )
    else:
        logger.info('[scheduler] Scheduled config backups disabled (CONFIG_BACKUP_INTERVAL=0)')

    # Mount liveness — register if rclone is configured (mount may not exist yet at startup)
    if _mount_liveness_wanted():
        scheduler.register(
            'mount_liveness',
            mount_liveness_probe,
            interval_seconds=_get_interval('MOUNT_LIVENESS_INTERVAL'),
            description='Verify rclone FUSE mount is responsive',
            initial_delay=60,
        )

    # Debrid Health Reconciler (plan 38) — register whenever any RD
    # credential is present in the environment, so the task surfaces
    # in the scheduler UI even when DEBRID_HEALTH_ENABLED is OFF.
    # The sweep itself is a no-op when disabled; this preserves the
    # user's ability to manually trigger from the System page without
    # restarting the container after toggling the env var ON.
    rd_configured = bool(secret_or_env('RD_API_KEY'))
    if rd_configured:
        from utils.debrid_health import run_sweep as _debrid_health_run
        scheduler.register(
            'debrid_health_reconcile',
            _debrid_health_run,
            interval_seconds=_get_interval('DEBRID_HEALTH_INTERVAL'),
            description='Probe RD torrents for May 2026 keyword-filter blocks (infringing_file / error 35)',
            initial_delay=900,  # 15 min after startup
        )

    # Debrid Quota / Expiry Dashboard — register whenever any debrid
    # provider is configured, so the task surfaces in the scheduler UI
    # even when DEBRID_QUOTA_ENABLED is OFF (same rationale as the
    # health reconciler: manual trigger works without a restart after
    # toggling the env var ON). The sweep no-ops when disabled.
    from utils.debrid_client import has_configured_debrid
    if has_configured_debrid():
        from utils.debrid_quota import run_sweep as _debrid_quota_run
        scheduler.register(
            'debrid_quota_poll',
            _debrid_quota_run,
            interval_seconds=_get_interval('DEBRID_QUOTA_INTERVAL'),
            description='Poll debrid providers for account expiry and storage usage',
            initial_delay=300,  # 5 min after startup
        )

    # Notification Digest — daily summary if enabled
    digest_enabled = os.environ.get('NOTIFICATION_DIGEST_ENABLED', 'false').lower() == 'true'
    if digest_enabled and os.environ.get('NOTIFICATION_URL'):
        scheduler.register(
            'notification_digest',
            notification_digest,
            interval_seconds=24 * 3600,  # once per day
            description='Send daily summary of pipeline events',
            initial_delay=_compute_digest_delay(),
        )

    logger.info(f"[scheduler] Registered {len(scheduler.get_status())} total tasks")
