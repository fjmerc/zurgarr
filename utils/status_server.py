"""Lightweight status web UI and JSON API.

Provides an at-a-glance dashboard showing service connectivity, process health,
mount status, system resources (cgroup-aware), and recent events. Uses Python's
built-in http.server — no framework dependencies.
"""

import base64
import collections
import glob as glob_mod
import gzip as gzip_mod
import hashlib
import hmac
import http.server
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlparse, parse_qs, unquote as url_unquote
from utils.env import secret_or_env
from utils.api_metrics import api_metrics as _api_metrics
from utils.logger import get_logger
from version import VERSION, build_commit

logger = get_logger()

# Validates the SxxEyy tag shape posted by /api/search/add — keeps malformed
# free text out of history.jsonl and the per-show Activity sidebar.
_EPISODE_TAG_RE = re.compile(r'^S\d{1,4}E\d{1,4}$')

# 40-char hex info hash — validated at the endpoint (rejected, NOT truncated:
# slicing a longer hex-looking string to 40 chars could silently add a
# different, valid torrent).
_INFO_HASH_RE = re.compile(r'^[a-fA-F0-9]{40}$')


# ---------------------------------------------------------------------------
# Gzip compression cache (content hash → compressed bytes)
# ---------------------------------------------------------------------------

_gzip_cache = {}
_gzip_cache_lock = threading.Lock()
_GZIP_CACHE_MAX = 10
_GZIP_MIN_SIZE = 256  # Don't bother compressing tiny responses


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _read_cgroup_file(path):
    """Read a cgroup v2 file, return contents or None."""
    try:
        with open(path, 'r') as f:
            return f.read().strip()
    except (FileNotFoundError, PermissionError):
        return None


def _get_secret_or_env(secret_name, env_name=None):
    """Read from Docker secret file, fall back to environment variable."""
    # Callers always pass secret_name == env_name.lower(); one implementation.
    return secret_or_env(env_name or secret_name.upper())


def get_system_stats():
    """Get system stats, preferring cgroup values when in a container."""
    stats = {}

    mem_current = _read_cgroup_file('/sys/fs/cgroup/memory.current')
    mem_max = _read_cgroup_file('/sys/fs/cgroup/memory.max')

    if mem_current:
        stats['memory_used_bytes'] = int(mem_current)
        if mem_max and mem_max != 'max':
            stats['memory_limit_bytes'] = int(mem_max)
            stats['memory_percent'] = round(int(mem_current) / int(mem_max) * 100, 1)
    else:
        try:
            import psutil
            mem = psutil.virtual_memory()
            stats['memory_used_bytes'] = mem.used
            stats['memory_limit_bytes'] = mem.total
            stats['memory_percent'] = mem.percent
        except ImportError:
            pass

    cpu_stat = _read_cgroup_file('/sys/fs/cgroup/cpu.stat')
    if cpu_stat:
        for line in cpu_stat.split('\n'):
            if line.startswith('usage_usec'):
                stats['cpu_usage_usec'] = int(line.split()[1])
                break
    else:
        try:
            import psutil
            stats['cpu_percent'] = psutil.cpu_percent(interval=0)
        except ImportError:
            pass

    # Disk space (/config volume, fallback to /)
    try:
        disk_path = '/config' if os.path.isdir('/config') else '/'
        st = os.statvfs(disk_path)
        disk_total = st.f_frsize * st.f_blocks
        disk_free = st.f_frsize * st.f_bavail
        disk_used = max(0, disk_total - disk_free)
        if disk_total > 0:
            stats['disk_used_bytes'] = disk_used
            stats['disk_total_bytes'] = disk_total
            stats['disk_percent'] = round(disk_used / disk_total * 100, 1)
    except OSError:
        pass

    # Open file descriptors
    try:
        # Subtract 1: listdir() opens its own FD to /proc/self/fd
        stats['fd_open'] = max(0, len(os.listdir('/proc/self/fd')) - 1)
    except OSError:
        pass
    try:
        with open('/proc/self/limits', 'r') as f:
            for line in f:
                if line.startswith('Max open files'):
                    # fields: Max, open, files, soft_limit, hard_limit, units
                    stats['fd_max'] = int(line.split()[3])
                    break
    except (OSError, ValueError, IndexError):
        pass

    # Network I/O (cumulative bytes, all interfaces except lo)
    try:
        with open('/proc/net/dev', 'r') as f:
            rx_total = 0
            tx_total = 0
            for line in f:
                line = line.strip()
                if ':' not in line:
                    continue
                iface, data = line.split(':', 1)
                if iface.strip() == 'lo':
                    continue
                fields = data.split()
                rx_total += int(fields[0])
                tx_total += int(fields[8])
            if rx_total or tx_total:
                stats['net_rx_bytes'] = rx_total
                stats['net_tx_bytes'] = tx_total
    except (OSError, ValueError, IndexError):
        pass

    return stats


# ---------------------------------------------------------------------------
# Mount health history
# ---------------------------------------------------------------------------

class MountHistory:
    """Tracks mount status changes over time for timeline display."""

    def __init__(self, max_entries=500):
        self._history = {}  # path -> deque of {timestamp, mounted, accessible}
        self._max_entries = max_entries
        self._lock = threading.Lock()

    def record(self, path, mounted, accessible):
        """Record mount state, but only if it changed from last recorded state."""
        with self._lock:
            if path not in self._history:
                self._history[path] = collections.deque(maxlen=self._max_entries)

            entries = self._history[path]
            if entries:
                last = entries[-1]
                if last['mounted'] == mounted and last['accessible'] == accessible:
                    return  # No change

            entries.append({
                'timestamp': datetime.now().isoformat(timespec='seconds'),
                'mounted': mounted,
                'accessible': accessible,
            })

    def to_dict(self):
        with self._lock:
            return {
                path: list(entries)
                for path, entries in self._history.items()
            }


mount_history = MountHistory()


# ---------------------------------------------------------------------------
# Log reader
# ---------------------------------------------------------------------------

def read_log_lines(lines=100, level=None, log_dir='./log'):
    """Read last N lines from the most recent log file, optionally filtered by level."""
    try:
        log_files = glob_mod.glob(os.path.join(log_dir, 'ZURGARR-*.log'))
        if not log_files:
            return []
        # Pick the file most recently written, NOT the lexicographically
        # greatest name.  CustomRotatingFileHandler keeps the *active* file as
        # ``ZURGARR-<date>.log`` and renames rolled-over content to
        # ``ZURGARR-<date>_1.log`` (``_2``, ...).  Since ``_`` (0x5F) sorts
        # after ``.`` (0x2E), a plain ``max()`` would return the frozen ``_1``
        # backup and the Logs tab would show stale entries that stop at the
        # last rollover.  mtime always identifies the file still being written.
        log_file = max(log_files, key=os.path.getmtime)

        with open(log_file, 'rb') as f:
            f.seek(0, 2)
            file_size = f.tell()
            if file_size == 0:
                return []

            # Read from end in blocks
            block_size = 8192
            blocks = []
            remaining = file_size
            while remaining > 0:
                read_size = min(block_size, remaining)
                remaining -= read_size
                f.seek(remaining)
                blocks.insert(0, f.read(read_size))

        all_text = b''.join(blocks).decode('utf-8', errors='replace')
        all_lines = all_text.splitlines()

        if level:
            level_upper = level.upper()
            all_lines = [l for l in all_lines if level_upper in l]

        return all_lines[-lines:]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Config viewer
# ---------------------------------------------------------------------------

_SENSITIVE_PATTERNS = {'KEY', 'TOKEN', 'PASS', 'SECRET', 'AUTH'}
_CONFIG_PREFIXES = (
    'ZURG', 'RD_', 'AD_', 'RCLONE', 'PD_', 'PLEX',
    'JF_', 'SEERR', 'BLACKHOLE', 'NOTIFICATION',
    'STATUS_UI', 'FFPROBE', 'DUPLICATE', 'NFS',
    'AUTO_UPDATE', 'CLEANUP', 'TORBOX',
    'MDBLIST', 'SHOW_MENU', 'GITHUB', 'SKIP_VALIDATION',
    'TZ', 'SONARR_', 'RADARR_', 'TMDB_',
    'ROUTING_AUDIT', 'QUEUE_CLEANUP', 'LIBRARY_SCAN',
    'SYMLINK_VERIFY', 'PREFERENCE_ENFORCE', 'HOUSEKEEPING',
    'CONFIG_BACKUP', 'MOUNT_LIVENESS', 'HISTORY_',
)
# Keys whose value embeds a credential the name-pattern check can't catch
# (e.g. Apprise URLs like discord://token@id). Always masked.
_EMBEDDED_CREDENTIAL_KEYS = {'NOTIFICATION_URL'}
# User-chosen passwords: no characters shown (a short one would be mostly given away)
_FULL_MASK_PATTERNS = ('PASS', 'SECRET', 'AUTH')
# zurgarr uses these at once; only Zurg's Plex hook / the TorBox mount wait for a restart
_PARTLY_LIVE_KEYS = frozenset({'PLEX_REFRESH', 'PLEX_ADDRESS', 'PLEX_TOKEN',
                               'PLEX_MOUNT_DIR', 'TORBOX_API_KEY'})


def get_sanitized_config():
    """Return current Zurgarr config with sensitive values masked.

    The key set is the union of the authoritative settings schema
    (``settings_api._ALL_KEYS``) and any live env var matching a config
    prefix, so schema keys are shown even when unset and non-schema knobs
    (e.g. ZURG_INSTANCES_CONFIG) still appear.  A key a Docker secret sets
    says so (its value never reaches the environment), and a start-up-only
    setting changed since the container started is marked as not running yet.
    """
    from utils import config_reload, config_resolve
    from utils.settings_api import _ALL_KEYS, _SECRET_KEYS

    resolved = config_resolve.current()
    try:
        pending = set(config_reload.restart_pending())
    except Exception:
        logger.debug('restart_pending failed', exc_info=True)
        pending = set()

    # a cleared start-up setting still runs, so it stays listed
    keys = set(_ALL_KEYS) | pending
    for key in os.environ:
        if any(key.startswith(p) for p in _CONFIG_PREFIXES):
            keys.add(key)

    config = {}
    for key in sorted(keys):
        r = resolved.get(key)
        if r is not None and r.source == 'secret':
            config[key] = '(set via Docker secret)'
            if key in pending:
                config[key] += _pending_note(key)
            continue
        value = os.environ.get(key, '')
        sensitive = (
            any(s in key.upper() for s in _SENSITIVE_PATTERNS)
            or key in _SECRET_KEYS
            or key in _EMBEDDED_CREDENTIAL_KEYS
        )
        if sensitive:
            if value and len(value) > 12 and not any(p in key.upper() for p in _FULL_MASK_PATTERNS):
                config[key] = value[:4] + '****' + value[-4:]
            elif value:
                config[key] = '****'
            else:
                config[key] = '(not set)'
        else:
            config[key] = value if value else '(not set)'
        if key in pending:
            if config[key] == '(not set)':
                config[key] = ('(not set; Zurg/rclone keep the old value until a restart)'
                               if key in _PARTLY_LIVE_KEYS
                               else '(not set; the old value runs until a restart)')
            else:
                config[key] += _pending_note(key)

    return config


def _pending_note(key):
    if key in _PARTLY_LIVE_KEYS:
        return ' (Zurg/rclone use it after a restart)'
    return ' (takes effect after a restart)'


# ---------------------------------------------------------------------------
# Service health checks (cached)
# ---------------------------------------------------------------------------

_service_cache = []
_service_cache_time = 0
_SERVICE_CACHE_TTL = 60  # seconds


def _search_enabled():
    """True when ANY interactive-search source is configured.

    Gates the Library UI's Search buttons.  Torrentio and Prowlarr are
    independent sources — a Prowlarr-only setup must get the search UI,
    not just a green Status tile.
    """
    if (os.environ.get('TORRENTIO_URL') or '').strip():
        return True
    try:
        from utils.prowlarr import is_prowlarr_configured
        return is_prowlarr_configured()
    except Exception:
        return False


def _check_service(name, svc_type, url, headers=None, ok_codes=(200,)):
    """Check a single service. Returns a status dict."""
    import requests as req
    svc = {'name': name, 'type': svc_type, 'status': 'error'}
    try:
        r = req.get(url, headers=headers or {}, timeout=5)
        if r.status_code in ok_codes:
            svc['status'] = 'ok'
            return svc, r
        else:
            svc['detail'] = f'HTTP {r.status_code}'
            return svc, None
    except Exception as e:
        svc['detail'] = type(e).__name__
        return svc, None


def _zurg_running_config(path):
    """(port, username, password) from a Zurg instance's config.yml — what
    the running Zurg uses; Nones where unset or unreadable."""
    try:
        from ruamel.yaml import YAML
        with open(path) as f:
            data = YAML(typ='safe').load(f) or {}
    except Exception:
        return None, None, None
    if not isinstance(data, dict):
        return None, None, None

    def val(key):
        v = data.get(key)
        return None if v is None or v == '' else str(v)
    return val('port'), val('username'), val('password')


def check_services():
    """Check connectivity to all configured external services. Cached."""
    global _service_cache, _service_cache_time
    now = time.time()
    if now - _service_cache_time < _SERVICE_CACHE_TTL and _service_cache:
        return _service_cache

    services = []

    # Real-Debrid
    rd_key = _get_secret_or_env('rd_api_key', 'RD_API_KEY')
    if rd_key:
        svc, resp = _check_service(
            'Real-Debrid', 'debrid',
            'https://api.real-debrid.com/rest/1.0/user',
            headers={'Authorization': f'Bearer {rd_key}'})
        if resp:
            try:
                data = resp.json()
                svc['username'] = data.get('username', '')
                svc['premium'] = data.get('type') == 'premium'
                exp_str = data.get('expiration', '')
                if exp_str:
                    svc['expiration'] = exp_str
                    try:
                        exp = datetime.fromisoformat(exp_str.replace('Z', '+00:00'))
                        days = (exp - datetime.now(timezone.utc)).days
                        svc['days_remaining'] = days
                    except (ValueError, TypeError):
                        pass
            except (ValueError, KeyError):
                pass
        svc['url'] = 'https://real-debrid.com'
        services.append(svc)

    # AllDebrid
    ad_key = _get_secret_or_env('ad_api_key', 'AD_API_KEY')
    if ad_key:
        svc, resp = _check_service(
            'AllDebrid', 'debrid',
            f'https://api.alldebrid.com/v4/user?agent=zurgarr&apikey={ad_key}')
        if resp:
            try:
                data = resp.json()
                if data.get('status') == 'success' and data.get('data', {}).get('user'):
                    svc['username'] = data['data']['user'].get('username', '')
                    svc['premium'] = data['data']['user'].get('isPremium', False)
            except (ValueError, KeyError):
                pass
        svc['url'] = 'https://alldebrid.com'
        services.append(svc)

    # TorBox
    tb_key = _get_secret_or_env('torbox_api_key', 'TORBOX_API_KEY')
    if tb_key:
        svc, resp = _check_service(
            'TorBox', 'debrid',
            'https://api.torbox.app/v1/api/user/me',
            headers={'Authorization': f'Bearer {tb_key}'})
        if resp:
            try:
                data = resp.json().get('data') or {}
                svc['username'] = data.get('email', '')
                plan = data.get('plan', 0)
                svc['premium'] = plan > 0
                exp_str = data.get('expiration_date', '')
                if exp_str:
                    svc['expiration'] = exp_str
                    try:
                        exp = datetime.fromisoformat(exp_str.replace('Z', '+00:00'))
                        days = (exp - datetime.now(timezone.utc)).days
                        svc['days_remaining'] = days
                    except (ValueError, TypeError):
                        pass
            except (ValueError, KeyError):
                pass
        svc['url'] = 'https://torbox.app'
        services.append(svc)

    # Plex
    plex_addr = secret_or_env('PLEX_ADDRESS')
    plex_token = secret_or_env('PLEX_TOKEN')
    if plex_addr and plex_token:
        svc, resp = _check_service(
            'Plex', 'media_server',
            f'{plex_addr}/identity',
            headers={'X-Plex-Token': plex_token, 'Accept': 'application/json'})
        svc['url'] = plex_addr
        services.append(svc)

    # Jellyfin
    jf_addr = secret_or_env('JF_ADDRESS')
    jf_key = secret_or_env('JF_API_KEY')
    if jf_addr and jf_key:
        svc, resp = _check_service(
            'Jellyfin', 'media_server',
            f'{jf_addr}/System/Info',
            headers={'X-Emby-Token': jf_key})
        svc['url'] = jf_addr
        services.append(svc)

    # Overseerr / Jellyseerr
    seerr_addr = secret_or_env('SEERR_ADDRESS')
    seerr_key = secret_or_env('SEERR_API_KEY')
    if seerr_addr and seerr_key:
        # /api/v1/request requires a valid key (401 on a dead one) —
        # the original public /status ping showed false green forever.
        svc, resp = _check_service(
            'Overseerr', 'automation',
            f'{seerr_addr}/api/v1/request?take=1',
            headers={'X-Api-Key': seerr_key})
        svc['url'] = seerr_addr
        services.append(svc)

    # Prowlarr (search source).  /api/v1/health requires a valid key, so
    # a dead key shows red here — same authed-probe rule as the Seerr
    # tile above (which historically pinged the public /status).
    prowlarr_url = (os.environ.get('PROWLARR_URL') or '').rstrip('/')
    prowlarr_key = _get_secret_or_env('prowlarr_api_key', 'PROWLARR_API_KEY')
    if prowlarr_url and prowlarr_key:
        svc, resp = _check_service(
            'Prowlarr', 'automation',
            f'{prowlarr_url}/api/v1/health',
            headers={'X-Api-Key': prowlarr_key})
        svc['url'] = prowlarr_url
        services.append(svc)

    # Zurg WebDAV
    # (the instances started at boot — a runtime change doesn't start/stop them)
    from utils import boot_layout
    zurg_on, zurg_instances = boot_layout.BOOT_LAYOUT.zurg, boot_layout.BOOT_LAYOUT.instances
    if zurg_on:
        for key_type, env_suffix in [('RD', 'RealDebrid'), ('AD', 'AllDebrid')]:
            # Port and login Zurg is running with (its config.yml) — a change
            # in Settings may not have been applied to it yet.
            port, zurg_user, zurg_pass = _zurg_running_config(f'/zurg/{key_type}/config.yml')
            port = port or os.environ.get(f'ZURG_PORT_{env_suffix}')
            if port and key_type in zurg_instances:
                headers = {}
                if zurg_user and zurg_pass:
                    import base64 as b64
                    creds = b64.b64encode(f'{zurg_user}:{zurg_pass}'.encode()).decode()
                    headers['Authorization'] = f'Basic {creds}'
                svc, resp = _check_service(
                    f'Zurg WebDAV ({key_type})', 'storage',
                    f'http://localhost:{port}/dav/',
                    headers=headers, ok_codes=(200, 207, 301))
                services.append(svc)

    # FlareSolverr
    flare_url = os.environ.get('FLARESOLVERR_URL')
    if flare_url:
        base_url = flare_url.rsplit('/v1', 1)[0] if '/v1' in flare_url else flare_url
        svc, resp = _check_service('FlareSolverr', 'proxy', base_url)
        services.append(svc)

    _service_cache = services
    _service_cache_time = now
    return services


# ---------------------------------------------------------------------------
# Recent Events feed — merges in-memory lifecycle events (process crashes,
# config reloads, scheduler errors, dashboard startup) with the user-facing
# history activity log (media grabbed, symlinks created, mounts repaired,
# searches failed) so the Status page shows what actually happened rather
# than a stream of routine scheduler heartbeats.
# ---------------------------------------------------------------------------

# History event `type` -> Recent Events severity.  Anything unlisted is info.
#
# Failures in the blackhole workflow (failed / blocklisted / uncached
# torrents, symlink failures) are routine, high-volume outcomes — the arr
# simply searches for another release — so they surface as *warnings*:
# visible in the feed, but they never flip the Status card's events-health
# indicator to amber.  That amber state stays reserved for genuine system
# errors (process crashes, config-reload failures, scheduler errors), which
# arrive as in-memory error-level events and are the only ones counted in
# ``error_count`` — so the card health and the error count stay in agreement.
_ACTIVITY_WARN_TYPES = frozenset({
    'failed', 'symlink_failed', 'blocklisted', 'blocklist_added',
    'switched_source', 'duplicate', 'debrid_unavailable', 'uncached_rejected',
    'debrid_add_failed', 'release_incomplete', 'cleanup', 'debrid_expiry',
    'import_misfiled', 'fast_lane_unmatched', 'fast_lane_dropped',
})
# Routine periodic summaries — kept off the feed so they don't reintroduce
# the heartbeat noise we just removed from the scheduler side.  They remain
# on the Activity page and the scheduler card.
_ACTIVITY_SKIP_TYPES = frozenset({'task_completed', 'fast_lane_switched'})


def _to_local_naive_iso(ts_str):
    """Normalize an ISO timestamp to naive-local 'YYYY-MM-DDTHH:MM:SS'.

    In-memory events store naive-local time; history events store UTC-aware
    time.  Rendering both as naive-local gives the WebUI a clean local clock
    time and lets the merged feed sort consistently regardless of source.
    """
    if not ts_str:
        return None
    try:
        dt = datetime.fromisoformat(ts_str)
    except (ValueError, TypeError):
        return ts_str
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.isoformat(timespec='seconds')


def _activity_event_to_display(e):
    """Map a history-log event to the Recent Events display shape.

    Returns a ``{timestamp, component, message, level}`` dict, or ``None``
    for events that are routine noise or can't be rendered.
    """
    etype = e.get('type', '') or ''
    if etype in _ACTIVITY_SKIP_TYPES:
        return None

    # A history event with no parseable timestamp can't be placed in a
    # time-ordered feed (and would break the client-side render, which
    # splits on the timestamp) — drop it rather than emit a null ts.
    ts = _to_local_naive_iso(e.get('ts'))
    if not ts:
        return None

    meta = e.get('meta') if isinstance(e.get('meta'), dict) else {}
    component = (meta.get('arr_service') or e.get('source') or 'activity')

    # History events are never 'error' severity — see _ACTIVITY_WARN_TYPES.
    level = 'warning' if etype in _ACTIVITY_WARN_TYPES else 'info'

    try:
        from utils.activity_format import format_event
        short = (format_event(e) or {}).get('short') or ''
    except Exception:
        short = ''
    short = short.strip()

    title = (e.get('media_title') or e.get('title') or '').strip()
    ep = e.get('episode')
    label = f"{title} {ep}".strip() if ep else title

    if label and short:
        message = f"{label} — {short}"
    elif label:
        message = f"{label} — {etype.replace('_', ' ')}".strip(' —')
    elif short:
        message = short
    else:
        message = etype.replace('_', ' ')
    if not message:
        return None

    return {
        'timestamp': ts,
        'component': component,
        'message': message,
        'level': level,
    }


# history.query() reads and parses the entire history JSONL, so we cache the
# mapped activity events for a few seconds — the status page polls every ~10s
# per connected browser and we only need the newest handful.  In-memory
# lifecycle events are always merged fresh on top so a crash surfaces at once.
_activity_cache = []
_activity_cache_time = 0.0
_ACTIVITY_CACHE_TTL = 5  # seconds


def _recent_activity_events(limit=15):
    """Return the newest history activity events in display shape (cached)."""
    global _activity_cache, _activity_cache_time
    now = time.time()
    if now - _activity_cache_time < _ACTIVITY_CACHE_TTL and _activity_cache:
        return _activity_cache
    out = []
    try:
        from utils import history
        # Fetch a wider raw window than the display cap: _activity_event_to_display
        # drops routine task_completed summaries (and any timestamp-less rows),
        # so querying exactly ``limit`` raw events could yield fewer than ``limit``
        # displayable ones even when more relevant events exist just past the cut.
        for e in history.query(limit=limit * 4).get('events', []):
            disp = _activity_event_to_display(e)
            if disp is not None:
                out.append(disp)
            if len(out) >= limit:
                break
    except Exception as exc:
        logger.debug("History unavailable for Recent Events: %s", exc)
        return _activity_cache  # serve last-good rather than dropping activity
    _activity_cache = out
    _activity_cache_time = now
    return out


def _merge_recent_events(inmem_events, limit=15):
    """Merge in-memory lifecycle events with the history activity log.

    ``inmem_events`` already carry the ``{timestamp, component, message,
    level}`` display shape; the (cached) history events are mapped in and
    both are sorted newest-first.  Never raises — a missing/broken history
    log just yields the in-memory events.
    """
    merged = []
    for ev in inmem_events:
        merged.append({
            'timestamp': _to_local_naive_iso(ev.get('timestamp')),
            'component': ev.get('component', ''),
            'message': ev.get('message', ''),
            'level': ev.get('level', 'info'),
        })
    merged.extend(_recent_activity_events(limit))

    # Newest first; events with no parseable timestamp sort last.
    merged.sort(key=lambda x: x.get('timestamp') or '', reverse=True)

    # Guarantee genuine system errors (process crashes, config-reload
    # failures, scheduler errors) survive the cap — a burst of routine
    # activity must never crowd a real error off the feed.  Keep all errors
    # (newest first), then fill the remaining slots with the newest of the
    # rest, and re-sort the kept set by time for display.
    errors = [m for m in merged if m.get('level') == 'error']
    if len(errors) >= limit:
        kept = errors[:limit]
    else:
        others = [m for m in merged if m.get('level') != 'error']
        kept = errors + others[:limit - len(errors)]
    kept.sort(key=lambda x: x.get('timestamp') or '', reverse=True)
    return kept


# ---------------------------------------------------------------------------
# Status data singleton
# ---------------------------------------------------------------------------

def _setup_check_payload(fresh=False):
    try:
        from utils.setup_check import get_setup_check
        # server_now lets the page compute "checked Ns ago" without clock skew
        return dict(get_setup_check(fresh=fresh), server_now=time.time())
    except Exception:
        logger.exception('[setup_check] Setup check unavailable')
        # Never an empty list — the card would read "Setup OK".
        return {'findings': [{'id': 'setup-check-failed', 'level': 'warn', 'key': None, 'label': None,
                              'message': "The setup check couldn't run — check the container log for details.",
                              'fix': None}],
                'dismissed': 0, 'auth_configured': False, 'server_now': time.time()}


class StatusData:
    """Singleton collecting status from all components."""

    def __init__(self):
        self.start_time = time.time()
        self.version = VERSION
        self.build = build_commit()
        self.recent_events = collections.deque(maxlen=100)
        self.error_count = 0
        self._lock = threading.Lock()

    def add_event(self, component, message, level='info'):
        with self._lock:
            self.recent_events.appendleft({
                'timestamp': datetime.now().isoformat(timespec='seconds'),
                'component': component,
                'message': message,
                'level': level,
            })
            if level == 'error':
                self.error_count += 1
        # Increment metrics counter
        try:
            from utils.metrics import metrics
            metrics.inc('events', {'level': level})
        except Exception:
            pass

    def to_dict(self):
        from utils.processes import _process_registry, _registry_lock

        processes = []
        with _registry_lock:
            for entry in _process_registry:
                if isinstance(entry, dict):
                    handler = entry['handler']
                    name = entry['process_name']
                    key_type = entry['key_type']
                else:
                    handler, name, key_type = entry
                desc = f"{name} w/ {key_type}" if key_type else name
                running = handler.process is not None and handler.process.poll() is None
                proc_info = {
                    'name': desc,
                    'pid': handler.process.pid if handler.process else None,
                    'running': running,
                }
                if hasattr(handler, '_restart_count'):
                    proc_info['restart_count'] = handler._restart_count
                processes.append(proc_info)

        mounts = []
        seen_paths = set()

        def _probe(path, role):
            """Stat *path* and append a mount row tagged with *role*.

            Bind-mounted host paths (blackhole, local library) usually don't
            show up as ``mountpoint``s inside the container — we still report
            ``accessible`` so users can spot a misconfigured volume.
            """
            if not path or path in seen_paths:
                return
            seen_paths.add(path)
            try:
                exists = os.path.exists(path)
                mounted = os.path.ismount(path) if exists else False
                accessible = os.access(path, os.R_OK) if exists else False
            except OSError:
                exists, mounted, accessible = False, False, False
            mounts.append({
                'path': path,
                'role': role,
                'mounted': mounted,
                'accessible': accessible,
                'exists': exists,
            })
            mount_history.record(path, mounted, accessible)

        # Debrid mounts exposed by rclone under /data. Filter to actual
        # mountpoints — stray host directories under /data (e.g. a bare
        # parent dir whose children are mounted separately) would otherwise
        # surface as permanently-red "Not mounted" Debrid rows.
        try:
            if os.path.exists('/data'):
                for entry_name in sorted(os.listdir('/data')):
                    path = os.path.join('/data', entry_name)
                    try:
                        if os.path.ismount(path):
                            _probe(path, 'Debrid')
                    except OSError:
                        pass
        except OSError:
            pass

        # Blackhole + local library paths from env (bind mounts from the host)
        if os.environ.get('BLACKHOLE_ENABLED', '').lower() == 'true':
            from utils.env import completed_dir_from_env, watch_dir_from_env
            _probe(watch_dir_from_env(), 'Blackhole')
            _probe(completed_dir_from_env(), 'Blackhole')
        _probe(os.environ.get('BLACKHOLE_LOCAL_LIBRARY_MOVIES'), 'Local Library')
        _probe(os.environ.get('BLACKHOLE_LOCAL_LIBRARY_TV'), 'Local Library')

        with self._lock:
            events = list(self.recent_events)
            error_count = self.error_count

        # Provider API health metrics
        provider_health = _api_metrics.get_metrics()

        # Library composition (counts/sizes by source) — uses cached scan
        # data only, never triggers a scan on the status poll path.
        library_stats = None
        try:
            from utils.library import get_scanner
            scanner = get_scanner()
            if scanner is not None:
                library_stats = scanner.get_cached_stats()
        except Exception as e:
            logger.debug("Library stats unavailable for /api/status: %s", e)
            library_stats = None

        return {
            'version': self.version,
            'build': self.build,
            'uptime_seconds': int(time.time() - self.start_time),
            'processes': processes,
            'mounts': mounts,
            'services': check_services(),
            'system': get_system_stats(),
            'recent_events': _merge_recent_events(events),
            'error_count': error_count,
            'provider_health': provider_health,
            'library': library_stats,
            'setup_check': _setup_check_payload(),
        }


# Module-level singleton
status_data = StatusData()


# ---------------------------------------------------------------------------
# Settings setup guide (shown when auth is not configured)
# ---------------------------------------------------------------------------

_SETTINGS_SETUP_HTML = '''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Zurgarr Settings - Setup</title>
<style>
:root{--bg:#0d1117;--card:#161b22;--border:#30363d;--text:#c9d1d9;--text2:#8b949e;--blue:#58a6ff;--green:#3fb950}
[data-theme="light"]{--bg:#f6f8fa;--card:#ffffff;--border:#d0d7de;--text:#1f2328;--text2:#656d76;--blue:#0969da;--green:#1a7f37}
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);padding:20px;max-width:700px;margin:40px auto}
a{color:var(--blue);text-decoration:none}
h1{color:var(--blue);font-size:1.5em;margin-bottom:8px}
.subtitle{color:var(--text2);font-size:.9em;margin-bottom:32px}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:24px;margin-bottom:20px}
.card h2{font-size:1em;font-weight:600;margin-bottom:16px;color:var(--text)}
.step{display:flex;gap:14px;margin-bottom:20px}
.step-num{background:var(--blue-solid);color:#fff;width:28px;height:28px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:.85em;font-weight:700;flex-shrink:0}
.step-content{flex:1}
.step-content p{font-size:.9em;line-height:1.6;color:var(--text2)}
.step-content p strong{color:var(--text)}
code{background:var(--bg);border:1px solid var(--border);border-radius:6px;padding:2px 8px;font-size:.85em;color:var(--green);font-family:monospace}
pre{background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:14px 16px;font-size:.82em;color:var(--green);font-family:monospace;overflow-x:auto;margin:10px 0;line-height:1.6}
.note{font-size:.8em;color:var(--text2);margin-top:20px;padding-top:16px;border-top:1px solid var(--border)}
</style>
</head>
<body>
<h1>Zurgarr Settings Editor</h1>
<p class="subtitle">Configure everything from your browser — no SSH or file editing needed.</p>

<div class="card">
  <h2>Quick Setup</h2>
  <div class="step">
    <div class="step-num">1</div>
    <div class="step-content">
      <p>Add <strong>one line</strong> to your <code>docker-compose.yml</code> environment section:</p>
      <pre>- STATUS_UI_AUTH=admin:yourpassword</pre>
      <p>Replace <code>yourpassword</code> with a password of your choice.</p>
    </div>
  </div>
  <div class="step">
    <div class="step-num">2</div>
    <div class="step-content">
      <p>Restart the container:</p>
      <pre>docker compose up -d</pre>
    </div>
  </div>
  <div class="step">
    <div class="step-num">3</div>
    <div class="step-content">
      <p>Reload this page. You'll be prompted to log in, then the full settings editor will be available.</p>
    </div>
  </div>
</div>

<div class="note">
  The settings editor lets you configure all Zurgarr environment variables and plex_debrid settings through the browser, with live validation and reload — no container restart needed for most changes.
  <br><br>
  <a href="/status">&larr; Back to Dashboard</a>
</div>
<script>(function(){try{var t=localStorage.getItem('zurgarr_theme');if(t)document.documentElement.setAttribute('data-theme',t);}catch(e){}})()</script>
</body>
</html>'''


# ---------------------------------------------------------------------------
# HTML Dashboard
# ---------------------------------------------------------------------------

_DASHBOARD_HTML = '''<!DOCTYPE html>
<html lang="en">
<head>
__BASE_HEAD__
</head>
<body>
__NAV_HTML__
<main class="main-content">
<h1 class="sr-only">Status</h1>
<div id="sr-status" class="sr-only" aria-live="polite"></div>
<div class="meta">Uptime: <span id="uptime"></span> <span class="freshness"><span class="pulse-dot" id="fetch-dot"></span><span id="freshness-text"></span></span> <span class="setup-ok" id="setup-ok"></span></div>
<div class="meta" id="error-line" style="display:none;color:var(--red)">Errors: <span id="errors">0</span></div>
<div id="banner" aria-live="polite"></div>
<div class="grid full" id="setup-check-wrap" hidden>
  <div class="card">
    <h2 id="sc-title" tabindex="-1">Setup check</h2>
    <div id="setup-check"></div>
  </div>
</div>
<div class="grid full">
  <div class="card">
    <h2>Services</h2>
    <div class="svc-grid" id="services"></div>
  </div>
</div>
<div class="grid">
  <div class="card">
    <h2>Processes</h2>
    <table><thead><tr><th scope="col">Name</th><th scope="col" style="text-align:center">PID</th><th scope="col" style="text-align:center">Restarts</th><th scope="col" style="text-align:center">Status</th><th scope="col" id="actions-hdr"></th></tr></thead>
    <tbody id="procs"></tbody></table>
  </div>
  <div class="card">
    <h2>Mounts</h2>
    <table><thead><tr><th scope="col">Role</th><th scope="col">Path</th><th scope="col" style="text-align:center">Status</th></tr></thead>
    <tbody id="mounts"></tbody></table>
    <div class="mount-timeline" id="mount-timeline"></div>
  </div>
</div>
<div class="grid">
  <div class="card">
    <h2>System</h2>
    <div class="usage-list">
      <div class="usage-item">
        <div class="usage-head"><span class="usage-label" id="mem-label">Memory Used</span><span class="usage-val" id="mem-used">-</span></div>
        <div class="usage-track" id="mem-track" role="progressbar" aria-labelledby="mem-label" aria-valuemin="0" aria-valuemax="100"><span class="usage-fill" id="mem-fill"></span></div>
      </div>
      <div class="usage-item">
        <div class="usage-head"><span class="usage-label" id="cpu-label">CPU</span><span class="usage-val" id="cpu-used">-</span></div>
        <div class="usage-track" id="cpu-track" role="progressbar" aria-labelledby="cpu-label" aria-valuemin="0" aria-valuemax="100"><span class="usage-fill" id="cpu-fill"></span></div>
      </div>
      <div class="usage-item">
        <div class="usage-head"><span class="usage-label" id="disk-label">Disk</span><span class="usage-val" id="disk-used">-</span></div>
        <div class="usage-track" id="disk-track" role="progressbar" aria-labelledby="disk-label" aria-valuemin="0" aria-valuemax="100"><span class="usage-fill" id="disk-fill"></span></div>
      </div>
    </div>
    <div class="info-row" id="sys-info-row">
      <div class="info-item"><span class="info-value" id="sys-uptime">-</span><span class="info-label">Uptime</span></div>
      <div class="info-item"><span class="info-value" id="sys-fds">-</span><span class="info-label">Open FDs</span></div>
      <div class="info-item"><span class="info-value" id="sys-net">-</span><span class="info-label">Network I/O</span></div>
    </div>
  </div>
  <div class="card">
    <h2>Recent Events</h2>
    <div class="events" id="events"></div>
  </div>
</div>
<div class="grid full" id="lib-card-wrap" style="display:none">
  <div class="card">
    <h2>Library Composition</h2>
    <div class="lib-headline">
      <div class="lib-headline-main">
        <div class="lib-headline-value" id="lib-total-size">—</div>
        <div class="lib-headline-label">Total Size</div>
      </div>
      <div class="lib-headline-meta" id="lib-headline-meta"></div>
    </div>
    <div class="lib-filter" id="lib-filter" role="group" aria-label="Source filter">
      <button class="lib-filter-btn" data-flt="all" aria-pressed="true">All</button>
      <button class="lib-filter-btn" data-flt="local" aria-pressed="false">Local</button>
      <button class="lib-filter-btn" data-flt="debrid" aria-pressed="false">Cloud</button>
    </div>
    <div class="lib-filter-empty" id="lib-filter-empty" hidden>
      <span>No items match this filter.</span>
      <button class="btn btn-ghost btn-sm" id="lib-filter-clear">Show all</button>
    </div>
    <div class="lib-cats">
      <div class="lib-cat">
        <div class="lib-cat-head"><span class="lib-cat-title">Movies</span><span class="lib-cat-meta" id="lib-mov-meta"></span></div>
        <div class="lib-bar" id="lib-mov-bar"></div>
      </div>
      <div class="lib-cat" id="lib-show-cat">
        <div class="lib-cat-head lib-shows-head" id="lib-shows-head" role="button" tabindex="0" aria-expanded="false" aria-controls="lib-eps-wrap"><span class="lib-cat-title"><span class="lib-chevron" aria-hidden="true">&#9656;</span>Shows</span><span class="lib-cat-meta" id="lib-show-meta"></span></div>
        <div class="lib-bar" id="lib-show-bar"></div>
        <div class="lib-cat lib-cat-nested" id="lib-eps-wrap">
          <div class="lib-cat-head"><span class="lib-cat-title lib-eps-title">Episodes</span><span class="lib-cat-meta" id="lib-eps-meta"></span></div>
          <div class="lib-bar lib-bar-eps" id="lib-eps-bar"></div>
        </div>
      </div>
    </div>
    <div class="lib-legend">
      <span><span class="lib-swatch local"></span>Local</span>
      <span><span class="lib-swatch both"></span>Both</span>
      <span><span class="lib-swatch debrid"></span>Cloud</span>
    </div>
    <div class="lib-foot" id="lib-foot"></div>
  </div>
</div>
<button data-kb="refresh" onclick="update()" class="sr-only" tabindex="-1" aria-hidden="true">Refresh</button>
<div class="footer"><span id="conn-status" role="alert"></span><label for="refresh-interval">Refresh: </label><select id="refresh-interval" onchange="setRefreshInterval(this.value)" style="background:var(--bg);color:var(--text2);border:1px solid var(--border);border-radius:3px;font-size:1em;padding:1px 4px"><option value="5">5s</option><option value="10" selected>10s</option><option value="30">30s</option><option value="0">Paused</option></select></div>
<script>
__THEME_TOGGLE_JS__

var _failCount=0;
var _statusTimer,_mtTimer;
var _refreshSec=10;
var _prevNet=null;
function dot(ok){return '<span class="dot '+(ok?'green':'red')+'"></span>'+(ok?'Running':'Stopped');}
function mdot(ok,yes,no){return '<span class="dot '+(ok?'green':'red')+'"></span>'+(ok?(yes||'Yes'):(no||'No'));}
function sdot(s){return '<span class="dot '+(s==='ok'?'green':'red')+'"></span><span class="sr-only">'+(s==='ok'?'Connected':'Down')+'</span>';}

const _providerKeyMap={'Real-Debrid':'realdebrid','AllDebrid':'alldebrid','TorBox':'torbox'};
let _providerHealth={};
var _svcOpen={};  // service name -> true when its metrics disclosure is expanded (survives poll rebuilds)
function renderServices(svcs){
  if(!svcs||!svcs.length)return '<div style="color:var(--text2);padding:8px">No services configured</div>';
  let h='';
  svcs.forEach(s=>{
    const pk=_providerKeyMap[s.name];
    const ph=pk?_providerHealth[pk]:null;
    h+='<div class="svc-item">'+sdot(s.status)+'<div class="svc-info"><div class="svc-name">'+(s.url?'<a href="'+esc(s.url)+'" target="_blank" rel="noopener noreferrer">'+esc(s.name)+'</a>':esc(s.name))+'</div>';
    if(s.status==='ok'){
      let det='Connected';
      if(s.username)det=esc(s.username);
      h+='<div class="svc-detail">'+det+'</div>';
    }else{
      h+='<div class="svc-detail" style="color:var(--red)">'+(s.detail?esc(s.detail):'Unreachable')+'</div>';
    }
    // Routine health metrics (call volume, latency, rate-limit) are noise on a
    // healthy provider, so they collapse behind a per-tile disclosure. Open
    // state is keyed by service name in _svcOpen and re-applied after each poll
    // rebuild (see update()). The actionable last-error stays visible below.
    if(ph&&ph.calls_today>0){
      let mh='<span>API: '+esc(ph.calls_today)+(ph.errors_today?' ('+esc(ph.errors_today)+' err)':'')+'</span>';
      mh+='<span>Avg: '+esc((ph.avg_response_ms/1000).toFixed(1))+'s</span>';
      if(ph.rate_limit_remaining!=null&&ph.rate_limit_limit!=null&&ph.rate_limit_limit>0){
        const pct=Math.round((ph.rate_limit_remaining/ph.rate_limit_limit)*100);
        const used=100-pct;
        const cls=used>80?'red':used>50?'yellow':'green';
        mh+='<span>RL: <span class="rl-bar"><span class="rl-fill '+cls+'" style="width:'+used+'%"></span></span> '+esc(ph.rate_limit_remaining)+'/'+esc(ph.rate_limit_limit)+'</span>';
      }
      h+='<details class="svc-more"'+(_svcOpen[s.name]?' open':'')+'><summary>Metrics</summary><div class="svc-health">'+mh+'</div></details>';
    }
    if(ph&&ph.last_error){
      const errTxt='Last error: '+esc(ph.last_error)+(ph.last_error_time?' ('+esc(ph.last_error_time)+')':'');
      h+='<div class="svc-health svc-err"><span title="'+errTxt.replace(/"/g,'&quot;')+'">'+errTxt+'</span></div>';
    }
    h+='</div>';
    if(s.days_remaining!==undefined&&s.days_remaining!==null){
      let cls='premium';
      let label=s.days_remaining+'d';
      if(s.days_remaining<=3){cls='crit';label=s.days_remaining+'d!';}
      else if(s.days_remaining<=7){cls='warn';label=s.days_remaining+'d';}
      h+='<span class="svc-badge '+cls+'">'+label+'</span>';
    }else if(s.premium===true){
      h+='<span class="svc-badge premium">Premium</span>';
    }else if(s.premium===false){
      h+='<span class="svc-badge crit">Free</span>';
    }
    h+='</div>';
  });
  return h;
}

var _lastFetchTime=0;
function updateBar(id,pct){var f=document.getElementById(id);if(!f)return;var p=Math.max(0,Math.min(pct,100));f.style.width=p+'%';var col=pct>85?'var(--red)':pct>60?'var(--yellow)':'var(--green)';f.style.background=col;var base=id.replace('-fill','');var v=document.getElementById(base+'-used');if(v)v.style.color=col;var t=document.getElementById(base+'-track');if(t)t.setAttribute('aria-valuenow',Math.round(p));}

// Persisted across refreshes (the card re-renders every 10s on /api/status
// poll). Read from localStorage, fall back to defaults.  'all' filter shows
// everything; 'local' keeps items present locally (local + both); 'debrid'
// keeps items reachable via debrid (debrid + both).  'both' appears in both
// filtered views since those items genuinely are both.
var _libFilter=(function(){try{var v=localStorage.getItem('libFilter');return (v==='local'||v==='debrid')?v:'all'}catch(e){return 'all'}})();
var _libEpsExpanded=(function(){try{return localStorage.getItem('libEpsExpanded')==='1'}catch(e){return false}})();
var _libWired=false;
var _lastLib=null;  // latest payload so click handlers re-render with fresh data, not the stale `lib` captured at wiring time.
function _libFilterCounts(by,sizeBy){
  // Strip the source bucket excluded by the active filter so totals + bar
  // segments + tooltips all agree.  'all' returns inputs unchanged.
  by=by||{};sizeBy=sizeBy||{};
  if(_libFilter==='all')return {by:by,sizeBy:sizeBy};
  var keep=_libFilter==='local'?['local','both']:['debrid','both'];
  var nb={},ns={};
  keep.forEach(function(k){if(by[k])nb[k]=by[k];if(sizeBy[k])ns[k]=sizeBy[k];});
  return {by:nb,sizeBy:ns};
}
function _libSumCount(by){return (by.local||0)+(by.both||0)+(by.debrid||0);}
function _libSumSize(sizeBy){return (sizeBy.local||0)+(sizeBy.both||0)+(sizeBy.debrid||0);}

function renderLibrary(lib){
  var wrap=document.getElementById('lib-card-wrap');if(!wrap)return;
  if(!lib||!lib.totals||!lib.totals.items){wrap.style.display='none';return;}
  wrap.style.display='';
  _lastLib=lib;
  var movies=lib.movies||{total:0,by_source:{},size_by_source:{}};
  var shows=lib.shows||{total:0,by_source:{},size_by_source:{},episodes:{total:0,by_source:{},size_by_source:{}}};
  var eps=shows.episodes||{total:0,by_source:{},size_by_source:{}};

  // Apply the source filter once per category; downstream code treats the
  // filtered counts as the truth.
  var fMov=_libFilterCounts(movies.by_source,movies.size_by_source);
  var fShow=_libFilterCounts(shows.by_source,shows.size_by_source);
  var fEps=_libFilterCounts(eps.by_source,eps.size_by_source);
  var movTot=_libSumCount(fMov.by),movSize=_libSumSize(fMov.sizeBy);
  var showTot=_libSumCount(fShow.by),showSize=_libSumSize(fShow.sizeBy);
  var epsTot=_libSumCount(fEps.by),epsSize=_libSumSize(fEps.sizeBy);
  var totalSize=movSize+showSize;

  // Headline (filtered)
  document.getElementById('lib-total-size').textContent=fmtBytes(totalSize);
  var metaParts=[];
  metaParts.push(movTot.toLocaleString()+' movies');
  metaParts.push(showTot.toLocaleString()+' shows');
  if(epsTot)metaParts.push(epsTot.toLocaleString()+' episodes');
  document.getElementById('lib-headline-meta').textContent=metaParts.join(' · ');

  // Source labels for tooltips
  var SRC_LABELS={local:'Local',debrid:'Cloud',both:'Both'};

  // Build a stacked bar: order local → both → debrid for visual consistency.
  // Labels render inline when the segment is wide enough; tooltip carries
  // the full breakdown for slivers.
  function buildBar(by,sizeBy){
    var tot=(by.local||0)+(by.both||0)+(by.debrid||0);
    if(!tot)return '<div class="lib-bar-empty"></div>';
    var order=['local','both','debrid'];
    var h='';
    order.forEach(function(k){
      var c=by[k]||0;if(!c)return;
      var s=(sizeBy&&sizeBy[k])||0;
      var pct=c/tot*100;
      var label='';
      if(pct>=22&&s)label=c.toLocaleString()+' ('+fmtBytes(s)+')';
      else if(pct>=10)label=c.toLocaleString();
      var tip=SRC_LABELS[k]+' — '+c.toLocaleString()+(s?' ('+fmtBytes(s)+')':'')+' · '+pct.toFixed(1)+'%';
      h+='<div class="lib-bar-seg '+k+'" style="width:'+pct.toFixed(2)+'%" title="'+esc(tip)+'">';
      if(label)h+='<span class="lib-bar-label">'+esc(label)+'</span>';
      h+='</div>';
    });
    return h;
  }

  function setBar(prefix,total,sizeBytes,by,sizeBy){
    var meta=total?(total.toLocaleString()+' ('+fmtBytes(sizeBytes||0)+')'):'—';
    document.getElementById(prefix+'-meta').textContent=meta;
    document.getElementById(prefix+'-bar').innerHTML=buildBar(by||{},sizeBy||{});
  }

  setBar('lib-mov',movTot,movSize,fMov.by,fMov.sizeBy);
  setBar('lib-show',showTot,showSize,fShow.by,fShow.sizeBy);

  // Episodes: hide outright when no shows in this filter; otherwise honor
  // the user's expand/collapse choice on the Shows row.  When epsTot===0
  // we also strip the disclosure affordance so the Shows row doesn't
  // advertise an expand control that has nothing to reveal (chevron,
  // ARIA, cursor and click behavior are all gated on data-has-eps).
  var epsWrap=document.getElementById('lib-eps-wrap');
  var showsHead=document.getElementById('lib-shows-head');
  if(epsTot){
    epsWrap.hidden=!_libEpsExpanded;
    setBar('lib-eps',epsTot,epsSize,fEps.by,fEps.sizeBy);
    if(showsHead){
      showsHead.setAttribute('data-has-eps','true');
      showsHead.setAttribute('aria-expanded',_libEpsExpanded?'true':'false');
      showsHead.setAttribute('tabindex','0');
    }
  }else{
    epsWrap.hidden=true;
    if(showsHead){
      showsHead.setAttribute('data-has-eps','false');
      showsHead.removeAttribute('aria-expanded');
      showsHead.setAttribute('tabindex','-1');
    }
  }

  // Reflect active filter in the segmented control
  var fbtns=document.querySelectorAll('#lib-filter .lib-filter-btn');
  fbtns.forEach(function(b){var on=b.getAttribute('data-flt')===_libFilter;b.classList.toggle('active',on);b.setAttribute('aria-pressed',on?'true':'false');});

  // Empty-state when an active filter excludes everything — the Total Size
  // and per-category bars all read zero with no explanation otherwise.
  var emptyEl=document.getElementById('lib-filter-empty');
  if(emptyEl){
    var allZero=_libFilter!=='all'&&movTot===0&&showTot===0&&epsTot===0;
    emptyEl.hidden=!allZero;
  }

  // One-time wiring: filter clicks + Shows disclosure toggle.  Guarded so
  // the 10s status poll doesn't restack handlers.
  if(!_libWired){
    fbtns.forEach(function(b){b.addEventListener('click',function(){
      var v=b.getAttribute('data-flt');
      if(v!=='all'&&v!=='local'&&v!=='debrid')return;
      _libFilter=v;
      try{localStorage.setItem('libFilter',v);}catch(e){}
      if(_lastLib)renderLibrary(_lastLib);
    });});
    if(showsHead){
      var toggleEps=function(){
        // No-op when there's nothing to reveal — keeps the affordance
        // honest under filters that produce zero episodes.
        if(showsHead.getAttribute('data-has-eps')!=='true')return;
        _libEpsExpanded=!_libEpsExpanded;
        try{localStorage.setItem('libEpsExpanded',_libEpsExpanded?'1':'0');}catch(e){}
        if(_lastLib)renderLibrary(_lastLib);
      };
      showsHead.addEventListener('click',toggleEps);
      showsHead.addEventListener('keydown',function(e){
        if(e.key==='Enter'||e.key===' '){e.preventDefault();toggleEps();}
      });
    }
    var clearBtn=document.getElementById('lib-filter-clear');
    if(clearBtn){
      clearBtn.addEventListener('click',function(){
        _libFilter='all';
        try{localStorage.setItem('libFilter','all');}catch(e){}
        if(_lastLib)renderLibrary(_lastLib);
      });
    }
    _libWired=true;
  }

  document.getElementById('lib-foot').textContent=lib.last_scan?('Last scan: '+timeAgo(lib.last_scan)):'';
}
function setCardHealth(h2Text,cls){var heads=document.querySelectorAll('.card h2');for(var i=0;i<heads.length;i++){if(heads[i].textContent.trim().startsWith(h2Text)){var c=heads[i].parentElement;c.classList.remove('card-ok','card-warn','card-crit');if(cls)c.classList.add(cls);break;}}}
var _lastOverall=null;
function updateCardStates(d){
  var sH='ok',pH='ok',mH='ok',yH='ok',eH='ok',overall='ok';
  if(d.services){d.services.forEach(function(s){if(s.status!=='ok')sH='crit';if(s.days_remaining!=null){if(s.days_remaining<=3)sH='crit';else if(s.days_remaining<=7&&sH==='ok')sH='warn';}});for(var pk in _providerHealth){var ph=_providerHealth[pk];if(ph.rate_limit_remaining!=null&&ph.rate_limit_limit!=null&&ph.rate_limit_limit>0){var u=Math.round(((ph.rate_limit_limit-ph.rate_limit_remaining)/ph.rate_limit_limit)*100);if(u>=80&&sH==='ok')sH='warn';}}}
  d.processes.forEach(function(p){if(!p.running)pH='crit';});
  d.mounts.forEach(function(m){
    if(m.exists===false)mH='crit';
    else if(m.role==='Debrid'&&!m.mounted)mH='crit';
    else if(!m.accessible)mH='crit';
  });
  if(d.system.memory_percent!=null){if(d.system.memory_percent>85)yH='crit';else if(d.system.memory_percent>60)yH='warn';}
  if(d.system.cpu_percent!=null){if(d.system.cpu_percent>85)yH='crit';else if(d.system.cpu_percent>60&&yH==='ok')yH='warn';}
  if(d.system.disk_percent!=null){if(d.system.disk_percent>85)yH='crit';else if(d.system.disk_percent>60&&yH==='ok')yH='warn';}
  if(d.system.fd_open!=null&&d.system.fd_max!=null){var fdPct=d.system.fd_open/d.system.fd_max*100;if(fdPct>85)yH='crit';else if(fdPct>60&&yH==='ok')yH='warn';}
  if(d.recent_events)d.recent_events.forEach(function(v){if(v.level==='error')eH='warn';});
  setCardHealth('Services','card-'+sH);setCardHealth('Processes','card-'+pH);setCardHealth('Mounts','card-'+mH);setCardHealth('System','card-'+yH);setCardHealth('Recent Events','card-'+eH);
  if(sH==='crit'||pH==='crit'||mH==='crit'||yH==='crit')overall='crit';else if(sH==='warn'||pH==='warn'||mH==='warn'||yH==='warn')overall='warn';
  if(typeof updateFavicon==='function')updateFavicon(overall);
  // Announce overall-health transitions to the polite live region so screen
  // readers hear state changes without re-reading on every 10s poll.
  if(overall!==_lastOverall){
    var el=document.getElementById('sr-status');
    if(el)el.textContent=overall==='crit'?'System status: critical. One or more services need attention.':overall==='warn'?'System status: warning.':'System status: all healthy.';
    _lastOverall=overall;
  }
}

// Stacked banner alerts. Every active fault renders as its own row so a
// second live fault can't hide behind the first. Dismiss suppresses the
// current set until the underlying state (keys+levels) actually changes.
var _lastAlerts=[];
var _bannerDismissedSig=null;
var _bannerRenderedSig=null;
function _bannerSig(a){return a.map(function(x){return x.key+':'+x.level;}).join('|');}
// href guard: only http(s), and percent-encode chars that could break out of
// the double-quoted attribute. esc() wouldn't block a javascript: scheme.
function _safeUrl(u){u=String(u==null?'':u);if(!/^https?:\\/\\//i.test(u))return '';return u.replace(/["'<>\\\\]/g,function(c){return '%'+c.charCodeAt(0).toString(16).toUpperCase();});}
function renderBanners(alerts){
  var el=document.getElementById('banner');if(!el)return;
  alerts=alerts.slice().sort(function(a,b){var d=(a.level==='crit'?0:1)-(b.level==='crit'?0:1);return d||(a.key<b.key?-1:a.key>b.key?1:0);});
  _lastAlerts=alerts;
  var sig=_bannerSig(alerts);
  if(!alerts.length){el.innerHTML='';_bannerDismissedSig=null;_bannerRenderedSig=null;return;}
  if(_bannerDismissedSig===sig){el.innerHTML='';_bannerRenderedSig=null;return;}
  // Identical content already on screen — skip the innerHTML rewrite so the
  // aria-live region doesn't re-announce the same alerts on every poll.
  if(_bannerRenderedSig===sig)return;
  var shown=alerts.slice(0,3),extra=alerts.length-shown.length,h='';
  shown.forEach(function(a){
    var u=_safeUrl(a.url);
    h+='<div class="banner '+a.level+'"><span class="banner-msg">'+a.msg+
      (u?' <a href="'+u+'" target="_blank" rel="noopener noreferrer">Open</a>':'')+
      '</span><button class="banner-close" aria-label="Dismiss alerts" onclick="dismissBanners()">&times;</button></div>';
  });
  if(extra>0)h+='<div class="banner-more">+'+extra+' more alert'+(extra!==1?'s':'')+'</div>';
  el.innerHTML=h;
  _bannerRenderedSig=sig;
}
function dismissBanners(){_bannerDismissedSig=_bannerSig(_lastAlerts);_bannerRenderedSig=null;var el=document.getElementById('banner');if(el)el.innerHTML='';}

var _scRenderedSig=null,_scAnnounced=null,_scCheckedAt=null,_scSkew=0,_scLatest=0;
function _scTickChecked(){
  var t=document.getElementById('sc-checked');if(!t||!_scCheckedAt)return;
  // Age on the server's clock (browser clock minus the measured skew).
  var s=Math.max(0,Math.round(Date.now()/1000-_scSkew-_scCheckedAt));
  t.textContent='checked '+(s<5?'just now':(s<60?s+'s ago':Math.round(s/60)+'m ago'));
}
setInterval(_scTickChecked,5000);
function recheckSetup(){
  fetch('/api/setup-check?fresh=1').then(function(r){if(!r.ok)throw new Error('http');return r.json();})
    .then(function(sc){
      // Your own Recheck is the newest result: always show it.
      var before=_scRenderedSig;renderSetupCheck(sc,true);
      // Rebuilt? put focus back on the Recheck button the user pressed.
      if(_scRenderedSig!==before){var b=document.querySelector('[data-recheck]');if(b)b.focus();}
      if(window.showToast)showToast('Setup checked','success');})
    .catch(function(){if(window.showToast)showToast('Could not run the setup check','error');});
}
function renderSetupCheck(sc,force){
  var wrap=document.getElementById('setup-check-wrap'),el=document.getElementById('setup-check'),okEl=document.getElementById('setup-ok');
  if(!wrap||!el)return;
  if(!sc){wrap.hidden=true;if(okEl)okEl.textContent='';_scRenderedSig=null;return;}
  // An in-flight /api/status poll can land after a fresh Recheck: never
  // replace a newer result with an older one (unless it is more than a
  // minute older: the server clock was set back, take the new reality).
  if(!force&&sc.checked_at&&sc.checked_at<_scLatest&&_scLatest-sc.checked_at<=60)return false;
  if(sc.checked_at)_scLatest=sc.checked_at;
  if(sc.server_now)_scSkew=Date.now()/1000-sc.server_now;
  var f=sc.findings||[],d=sc.dismissed||0,auth=!!sc.auth_configured;
  _scCheckedAt=sc.checked_at||null;_scTickChecked();
  // Rebuild only when something changed: a rebuild on every poll would
  // throw away keyboard focus inside the card.
  var sig=JSON.stringify([f.map(function(x){return [x.id,x.level,x.key,x.label,x.message,x.fix];}),d,auth]);
  if(sig===_scRenderedSig)return;
  _scRenderedSig=sig;
  var tips=d?d+' tip'+(d!==1?'s':'')+' dismissed':'';
  var problems=f.filter(function(x){return x.level==='error';}).length,warns=f.filter(function(x){return x.level==='warn';}).length;
  var say='Setup check: '+problems+' problem'+(problems!==1?'s':'')+', '+warns+' warning'+(warns!==1?'s':'');
  if(_scAnnounced!==null&&_scAnnounced!==say){var sr=document.getElementById('sr-status');if(sr)sr.textContent=say;}
  _scAnnounced=say;
  if(!f.length){
    // Nothing to act on: no card, just a quiet note in the meta line.
    wrap.hidden=true;
    if(okEl)okEl.innerHTML=esc('Setup OK'+(tips?' · '+tips:''))+' · <span id="sc-checked"></span> <button type="button" class="link-btn" data-recheck>Recheck</button>';
    _scTickChecked();
    return;
  }
  if(okEl)okEl.textContent='';
  wrap.hidden=false;
  var label={error:'Problem',warn:'Warning',recommend:'Tip'},h='<ul class="sc-list" aria-labelledby="sc-title">';
  f.forEach(function(x){
    var name=x.label||x.key;
    h+='<li class="sc-item"><span class="sc-level '+esc(x.level)+'">'+esc(label[x.level]||x.level)+'</span><div class="sc-body"><div>'+esc(x.message)+'</div>'+
      (x.fix?'<div class="sc-fix">'+esc(x.fix)+'</div>':'')+'<div class="sc-actions">'+
      (x.key?'<a href="/settings#'+encodeURIComponent(x.key)+'">Open &ldquo;'+esc(name)+'&rdquo;</a>':'')+
      (x.level==='recommend'&&auth?'<button type="button" data-dismiss="'+esc(x.id)+'">Dismiss tip</button>':'')+
      '</div></div></li>';
  });
  h+='</ul><div class="sc-footer">'+(tips?tips+' · ':'')+'<span id="sc-checked"></span> <button type="button" class="link-btn" data-recheck>Recheck now</button></div>';
  el.innerHTML=h;
  _scTickChecked();
  var worst=f[0].level;
  // Tips alone aren't a health state — no coloured border for them.
  setCardHealth('Setup check',worst==='error'?'card-crit':(worst==='warn'?'card-warn':''));
}
function dismissFinding(id){
  var fail=function(msg){if(window.showToast)showToast(msg||'Could not dismiss the tip','error');};
  fetch('/api/setup-check/dismiss',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})})
    .then(function(r){
      if(r.ok){
        if(window.showToast)showToast('Tip dismissed','success');
        var t=document.getElementById('sc-title');if(t)t.focus();
        _scRenderedSig=null;update();return;
      }
      return r.json().then(function(j){fail(j&&j.error);},function(){fail();});
    }).catch(function(){fail();});
}
// One delegated listener: ids travel in data-dismiss, never inside an
// inline onclick string (and _DASHBOARD_HTML is a non-raw Python string,
// so backslash-escaped JS would be mangled).
document.addEventListener('click',function(e){
  var b=e.target&&e.target.closest?e.target.closest('[data-dismiss]'):null;
  if(b)dismissFinding(b.getAttribute('data-dismiss'));
  var rc=e.target&&e.target.closest?e.target.closest('[data-recheck]'):null;
  if(rc)recheckSetup();
});
function update(){
  var _fd=document.getElementById('fetch-dot');if(_fd)_fd.className='pulse-dot fetching';
  fetch('/api/status').then(r=>r.json()).then(d=>{
    var hm=document.getElementById('header-meta');if(hm)hm.textContent='v'+d.version+(d.build?' ('+d.build+')':'');
    document.getElementById('uptime').textContent=fmt(d.uptime_seconds);
    document.getElementById('errors').textContent=d.error_count;
    document.getElementById('error-line').style.display=d.error_count>0?'block':'none';

    // Store provider health for renderServices
    _providerHealth=d.provider_health||{};

    // Collect EVERY active alert (expiry per service + rate-limit per
    // provider) so a second live fault can't hide behind the first.
    var alerts=[];
    if(d.services)d.services.forEach(function(s){
      if(s.days_remaining!=null&&s.days_remaining<=7){
        var msg=s.days_remaining<=0?
          esc(s.name)+' premium has EXPIRED. Your setup will not work until renewed.':
          esc(s.name)+' premium expires in '+s.days_remaining+' day'+(s.days_remaining!==1?'s':'')+'. Renew to avoid service interruption.';
        alerts.push({key:'exp:'+s.name,level:s.days_remaining<=3?'crit':'warn',msg:msg,url:s.url||''});
      }
    });
    for(var pk in _providerHealth){
      var ph=_providerHealth[pk];
      if(ph.rate_limit_remaining!=null&&ph.rate_limit_limit!=null&&ph.rate_limit_limit>0){
        var usedPct=Math.round(((ph.rate_limit_limit-ph.rate_limit_remaining)/ph.rate_limit_limit)*100);
        if(usedPct>=80){
          var nm=Object.entries(_providerKeyMap).find(function(e){return e[1]===pk;});
          var label=nm?nm[0]:pk;
          alerts.push({key:'rl:'+pk,level:usedPct>=95?'crit':'warn',msg:esc(label)+' API rate limit at '+usedPct+'% — automated searches may be throttled.',url:''});
        }
      }
    }
    renderBanners(alerts);
    renderSetupCheck(d.setup_check);

    // Services
    document.getElementById('services').innerHTML=renderServices(d.services);
    // Each .svc-item maps 1:1 to d.services in order; correlate by index so the
    // service name never has to be embedded in an attribute (no injection), and
    // persist toggle state into _svcOpen so the disclosure survives the rebuild.
    (function(){var items=document.querySelectorAll('#services .svc-item');items.forEach(function(item,i){var det=item.querySelector('.svc-more');if(!det||!d.services[i])return;var name=d.services[i].name;det.addEventListener('toggle',function(){_svcOpen[name]=det.open;});});})();

    // Processes (with optional restart buttons when auth is configured)
    let p='';const hasAuth=window._hasAuth;
    d.processes.forEach(x=>{
      const svcName=x.name.split(' w/ ')[0].toLowerCase();
      const restartBtn=hasAuth?'<td><button class="btn btn-ghost btn-sm" onclick="restartSvc(this,\\x27'+esc(svcName)+'\\x27)" title="Restart">Restart</button></td>':'<td></td>';
      p+='<tr><td>'+esc(x.name)+'</td><td>'+(x.pid||'-')+'</td><td>'+(x.restart_count||0)+'</td><td>'+dot(x.running)+'</td>'+restartBtn+'</tr>';
    });
    document.getElementById('procs').innerHTML=p||'<tr><td colspan="5" style="color:var(--text2)">No processes</td></tr>';
    document.getElementById('actions-hdr').textContent=hasAuth?'Actions':'';

    // Mounts — group by role, show a single status signal per row
    let m='';
    const roleOrder=['Debrid','Blackhole','Local Library'];
    const byRole={};
    d.mounts.forEach(x=>{const r=x.role||'Other';(byRole[r]=byRole[r]||[]).push(x);});
    roleOrder.concat(Object.keys(byRole).filter(r=>!roleOrder.includes(r))).forEach(role=>{
      const rows=byRole[role];if(!rows)return;
      rows.forEach((x,i)=>{
        // Status: green if accessible, yellow if exists-but-not-accessible,
        // red if missing entirely. Debrid mounts additionally need ismount=true.
        let ok,label;
        if(x.exists===false){ok=false;label='Missing';}
        else if(x.role==='Debrid'&&!x.mounted){ok=false;label='Not mounted';}
        else if(!x.accessible){ok=false;label='Not accessible';}
        else{ok=true;label='OK';}
        const roleCell=i===0?'<th scope="row" rowspan="'+rows.length+'" style="text-align:left;font-weight:400;vertical-align:top;color:var(--text2);font-size:.85em">'+esc(role)+'</th>':'';
        m+='<tr>'+roleCell+'<td style="font-family:monospace;font-size:.88em;word-break:break-all">'+esc(x.path)+'</td><td>'+mdot(ok,label,label)+'</td></tr>';
      });
    });
    document.getElementById('mounts').innerHTML=m||'<tr><td colspan="3" style="color:var(--text2)">No mounts</td></tr>';

    // System — Memory
    if(d.system.memory_used_bytes!==undefined){
      if(d.system.memory_percent!==undefined&&d.system.memory_limit_bytes!==undefined){
        document.getElementById('mem-used').textContent=fmtBytes(d.system.memory_used_bytes)+' / '+fmtBytes(d.system.memory_limit_bytes);
        document.getElementById('mem-label').textContent='Memory ('+d.system.memory_percent+'%)';
      }else{
        document.getElementById('mem-used').textContent=fmtBytes(d.system.memory_used_bytes);
        document.getElementById('mem-label').textContent='Memory Used (no limit)';
      }
    }
    updateBar('mem-fill',d.system.memory_percent||0);
    // System — CPU
    var _cpuTrack=document.getElementById('cpu-track');
    var _cpuItem=_cpuTrack?_cpuTrack.parentElement:null;
    if(d.system.cpu_percent!==undefined){
      document.getElementById('cpu-used').textContent=d.system.cpu_percent.toFixed(1)+'%';
      document.getElementById('cpu-label').textContent='CPU';
      if(_cpuTrack)_cpuTrack.style.display='';
      if(_cpuItem)_cpuItem.classList.remove('no-track');
      updateBar('cpu-fill',d.system.cpu_percent);
    }else if(d.system.cpu_usage_usec!==undefined){
      document.getElementById('cpu-used').textContent=(d.system.cpu_usage_usec/1000000).toFixed(1)+'s';
      document.getElementById('cpu-label').textContent='CPU Time';
      if(_cpuTrack)_cpuTrack.style.display='none';  // cumulative counter, not a 0-100 ratio
      if(_cpuItem)_cpuItem.classList.add('no-track');  // collapse the head's reserved track margin
    }
    // System — Disk
    if(d.system.disk_used_bytes!==undefined&&d.system.disk_total_bytes!==undefined){
      document.getElementById('disk-used').textContent=fmtBytes(d.system.disk_used_bytes)+' / '+fmtBytes(d.system.disk_total_bytes);
      document.getElementById('disk-label').textContent='Disk ('+(d.system.disk_percent||0)+'%)';
      updateBar('disk-fill',d.system.disk_percent||0);
    }
    // System — Uptime
    if(d.uptime_seconds!==undefined){
      document.getElementById('sys-uptime').textContent=fmt(d.uptime_seconds);
    }
    // System — Open FDs
    if(d.system.fd_open!==undefined){
      var fdText=d.system.fd_open.toLocaleString();
      if(d.system.fd_max)fdText+=' / '+d.system.fd_max.toLocaleString();
      document.getElementById('sys-fds').textContent=fdText;
    }
    // System — Network I/O (show rate between polls)
    if(d.system.net_rx_bytes!==undefined){
      var now=Date.now()/1000;
      var rx=d.system.net_rx_bytes||0,tx=d.system.net_tx_bytes||0;
      if(_prevNet){
        var dt=now-_prevNet.t;
        if(dt>0){
          var rxRate=Math.max(0,(rx-_prevNet.rx)/dt);
          var txRate=Math.max(0,(tx-_prevNet.tx)/dt);
          document.getElementById('sys-net').textContent='\u2193 '+fmtBytes(rxRate)+'/s \u2191 '+fmtBytes(txRate)+'/s';
        }
      }
      _prevNet={rx:rx,tx:tx,t:now};
    }

    // Events (with relative time on hover)
    const validLevels=new Set(['info','warning','error']);
    let e='';d.recent_events.forEach(x=>{
      const lvl=validLevels.has(x.level)?x.level:'info';
      const ts=x.timestamp||'';
      const t=ts.split('T')[1]||ts;
      const ago=timeAgo(ts);
      e+='<div class="event '+lvl+'"><span class="time" title="'+esc(ago)+'">'+esc(t)+'</span><span class="comp">'+esc(x.component)+'</span><span class="msg">'+esc(x.message)+'</span></div>';
    });
    if(!e){
      e='<div style="color:var(--text2);padding:8px 0">No events yet</div>';
    }else if(d.recent_events.length&&d.recent_events.length<=3){
      const newest=d.recent_events[0];
      if(newest){
        try{
          const evtTime=new Date(newest.timestamp);
          const ageMin=Math.floor((Date.now()-evtTime.getTime())/60000);
          if(ageMin>30){
            e+='<div style="color:var(--text3);padding:6px 0;font-size:.75em;border-top:1px solid var(--border2);margin-top:4px">No issues for '+fmt(ageMin*60)+' \u2014 all systems running normally</div>';
          }
        }catch(ex){}
      }
    }
    document.getElementById('events').innerHTML=e;

    // Library composition
    renderLibrary(d.library);

    _failCount=0;
    document.getElementById('conn-status').textContent='';
    _lastFetchTime=Date.now();
    if(_fd){_fd.className='pulse-dot';document.getElementById('freshness-text').textContent='Updated just now';}
    updateCardStates(d);
  }).catch(()=>{
    _failCount++;
    if(_failCount>=3){document.getElementById('conn-status').textContent='Connection lost \u2014 retrying... ';if(_fd)_fd.className='pulse-dot lost';}
  });
}
// Restart service
async function restartSvc(btn,name){
  if(!await showConfirm('Restart '+name+'?','This will restart the '+name+' process.'))return;
  btn.disabled=true;btn.textContent='...';
  fetch('/api/restart/'+name,{method:'POST'}).then(r=>r.json()).then(d=>{
    btn.textContent=d.status==='restarting'?'OK':'Err';
    setTimeout(()=>{btn.disabled=false;btn.textContent='Restart';},5000);
  }).catch(()=>{btn.disabled=false;btn.textContent='Restart';});
}

// Mount history timeline — only shown when state changes have occurred
function updateMountHistory(){
  fetch('/api/mount-history').then(r=>r.json()).then(hist=>{
    const el=document.getElementById('mount-timeline');
    if(!Object.keys(hist).length){el.innerHTML='';return;}
    // Check if any mount has more than 2 entries (actual state changes)
    let hasChanges=false;
    Object.keys(hist).forEach(path=>{if(hist[path].length>2)hasChanges=true;});
    if(!hasChanges){el.innerHTML='';return;}
    // Show timeline for mounts with state changes
    let h='<div style="font-size:.75em;color:var(--text2);margin-top:8px;padding-top:8px;border-top:1px solid var(--border2)">Mount History</div>';
    Object.keys(hist).forEach(path=>{
      const entries=hist[path];
      if(entries.length<=2)return;
      const shortPath=path.split('/').pop()||path;
      h+='<div class="mt-row"><span class="mt-path" title="'+esc(path)+'">'+esc(shortPath)+'</span><div class="mt-blocks">';
      const show=entries.slice(-60);
      show.forEach(e=>{
        let cls='ok';
        if(!e.mounted)cls='down';
        else if(!e.accessible)cls='partial';
        h+='<div class="mt-block '+cls+'" title="'+esc(e.timestamp)+' - '+(e.mounted?'mounted':'unmounted')+', '+(e.accessible?'accessible':'inaccessible')+'"></div>';
      });
      h+='</div></div>';
    });
    h+='<div style="font-size:.7em;color:var(--text3);margin-top:4px;display:flex;gap:10px;align-items:center"><span class="dot green"></span>Healthy <span class="dot yellow"></span>Degraded <span class="dot red"></span>Down</div>';
    el.innerHTML=h;
  }).catch(()=>{});
}

// Configurable refresh
function setRefreshInterval(sec){
  _refreshSec=parseInt(sec)||0;
  try{localStorage.setItem('zurgarr_refresh',String(_refreshSec));}catch(e){}
  if(_statusTimer)clearInterval(_statusTimer);
  if(_mtTimer)clearInterval(_mtTimer);
  if(_refreshSec>0){
    _statusTimer=setInterval(update,_refreshSec*1000);
    _mtTimer=setInterval(updateMountHistory,Math.max(_refreshSec*3,30)*1000);
  }
}
update();
var _savedRefresh=(function(){try{var v=localStorage.getItem('zurgarr_refresh');if(v==='0'||v==='5'||v==='10'||v==='30')return parseInt(v);}catch(e){}return 10;})();
(function(){var sel=document.getElementById('refresh-interval');if(sel)sel.value=String(_savedRefresh);})();
setRefreshInterval(_savedRefresh);
setTimeout(updateMountHistory,1000);
setInterval(function(){if(!_lastFetchTime)return;var s=Math.floor((Date.now()-_lastFetchTime)/1000);var el=document.getElementById('freshness-text');if(!el)return;if(s<5)el.textContent='Updated just now';else if(s<60)el.textContent='Updated '+s+'s ago';else el.textContent='Updated '+Math.floor(s/60)+'m ago';},1000);
__WANTED_BADGE_JS__
</script>
</main>
</body>
</html>'''

_DASHBOARD_EXTRA_CSS = """
#setup-check-wrap[hidden]{display:none}
.setup-ok{margin-left:10px;color:var(--text2)}
.sc-list{list-style:none;margin:0;padding:0}
.sc-item{display:flex;gap:10px;align-items:flex-start;padding:8px 0;border-top:1px solid var(--border2)}
.sc-item:first-child{border-top:0}
.sc-level{font-size:.75em;font-weight:700;text-transform:uppercase;letter-spacing:.04em;border:1px solid currentColor;border-radius:3px;padding:1px 6px;margin-top:2px;white-space:nowrap}
.sc-level.error{color:var(--red)}.sc-level.warn{color:var(--yellow)}.sc-level.recommend{color:var(--teal)}
.sc-body{flex:1;font-size:.88em}
.sc-fix{color:var(--text2);margin-top:2px}
.sc-actions{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
.sc-actions a,.sc-actions button{display:inline-flex;align-items:center;min-height:28px;padding:4px 10px;border:1px solid var(--border);border-radius:6px;background:none;color:var(--blue);font:inherit;font-size:.92em;cursor:pointer;text-decoration:none}
.sc-actions a:hover,.sc-actions button:hover{border-color:var(--blue)}
.sc-footer{font-size:.8em;color:var(--text2);padding-top:6px;border-top:1px solid var(--border2)}
#sc-title:focus{outline:none}
.link-btn{background:none;border:0;padding:2px 4px;color:var(--blue);font:inherit;text-decoration:underline;cursor:pointer;min-height:24px}
/* Library source colors. Single value per theme: darkened enough that the
   white in-bar labels clear WCAG AA (4.5:1) in both light and dark. */
:root{--lib-local:#9333ea;--lib-cloud:#0e7490}
.main-content{max-width:1600px}
#banner:not(:empty){margin-bottom:16px}
#banner .banner{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;margin-bottom:8px}
#banner .banner:last-child{margin-bottom:0}
.banner-msg{flex:1;min-width:0}
#banner .banner a{color:inherit;text-decoration:underline;font-weight:600}
.banner-close{flex:none;background:none;border:none;color:inherit;cursor:pointer;font-size:1.2em;line-height:1;padding:0 2px;opacity:.7}
.banner-close:hover{opacity:1}
.banner-close:focus-visible{outline:2px solid currentColor;outline-offset:2px}
.banner-more{font-size:.8em;color:var(--text2);padding:2px 4px}
.meta{color:var(--text2);font-size:.85em;margin-bottom:20px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:16px}
.grid.full{grid-template-columns:1fr}
@media(max-width:768px){.grid{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:16px;opacity:0;animation:fadeIn .3s ease forwards}
@keyframes fadeIn{to{opacity:1}}
.card h2{font-size:.8em;color:var(--text2);margin-bottom:12px;text-transform:uppercase;letter-spacing:.08em;font-weight:600}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--border2);font-size:.85em}
th{color:var(--text2);font-weight:500;font-size:.75em;text-transform:uppercase;letter-spacing:.05em}
#procs td:nth-child(2),#procs td:nth-child(3){text-align:center}
#procs td:nth-child(4){white-space:nowrap;text-align:center}
#mounts td:last-child{text-align:center;white-space:nowrap}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;vertical-align:middle}
.dot.green{background:var(--green)}.dot.red{background:var(--red);border-radius:2px}.dot.yellow{background:transparent;border:2px solid var(--yellow);width:8px;height:8px}
.svc-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:10px}
.svc-item{display:flex;align-items:flex-start;padding:10px 12px;background:var(--bg);border-radius:6px;border:1px solid var(--border2)}
.svc-item>.dot{margin-top:5px}
.svc-more{margin-top:5px}
.svc-more>summary{font-size:.72em;color:var(--text2);cursor:pointer;list-style:none;display:inline-flex;align-items:center;gap:4px;user-select:none;width:fit-content}
.svc-more>summary::-webkit-details-marker{display:none}
.svc-more>summary::before{content:'\\25B8';transition:transform var(--motion-fast)}
.svc-more[open]>summary::before{transform:rotate(90deg)}
.svc-more>summary:hover{color:var(--text)}
.svc-more>summary:focus-visible{outline:2px solid var(--blue);outline-offset:2px;border-radius:2px}
.svc-more .svc-health{margin-top:5px}
.svc-health.svc-err{color:var(--red);margin-top:4px}
/* Upstream errors (e.g. HTTPSConnectionPool traces) are long unbroken strings; the
   metric chips' nowrap must not apply or they spill across neighbouring cards. */
.svc-health.svc-err span{white-space:normal;overflow-wrap:anywhere;min-width:0;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
@media(pointer:coarse){.svc-more>summary{min-height:32px}}
.svc-item .svc-info{flex:1;min-width:0;margin-left:8px}
.svc-item .svc-name{font-size:.85em;font-weight:500;color:var(--text);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.svc-name a{color:inherit;text-decoration:none}.svc-name a:hover{color:var(--blue)}
.svc-item .svc-detail{font-size:.75em;color:var(--text2);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.svc-item .svc-badge{font-size:.7em;padding:2px 6px;border-radius:4px;font-weight:500;margin-left:8px}
.svc-item .svc-badge.premium{background:#3fb9501a;color:var(--green)}
.svc-item .svc-badge.warn{background:#d299221a;color:var(--yellow)}
.svc-item .svc-badge.crit{background:#f851491a;color:var(--red)}
.svc-health{font-size:.72em;color:var(--text3);margin-top:3px;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.svc-health span{white-space:nowrap}
.rl-bar{display:inline-block;width:40px;height:6px;background:var(--border);border-radius:3px;vertical-align:middle;overflow:hidden;position:relative}
.rl-fill{height:100%;border-radius:3px;transition:width .3s}
.rl-fill.green{background:var(--green)}.rl-fill.yellow{background:var(--yellow)}.rl-fill.red{background:var(--red)}
.events{max-height:280px;overflow-y:auto}
.event{padding:5px 0;border-bottom:1px solid var(--border2);font-size:.8em;display:flex;gap:8px}
.event .time{color:var(--text3);min-width:55px;font-family:monospace;font-size:.85em}
.event .comp{color:var(--blue);font-weight:500;min-width:70px}
.event.error .msg{color:var(--red)}.event.warning .msg{color:var(--yellow)}
/* Utilization meters: one horizontal-bar idiom for the three comparable
   scalars (mem/cpu/disk), sharing the "proportion" grammar with the rl/lib
   bars instead of three donut gauges. */
.usage-list{display:flex;flex-direction:column;gap:14px;margin-bottom:4px}
.usage-head{display:flex;justify-content:space-between;align-items:baseline;gap:10px;margin-bottom:5px}
.usage-item.no-track .usage-head{margin-bottom:0}
.usage-label{font-size:.8em;color:var(--text2);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.usage-val{font-size:.95em;font-weight:600;color:var(--text);font-variant-numeric:tabular-nums;flex:none}
.usage-track{height:8px;background:var(--border);border-radius:4px;overflow:hidden}
.usage-fill{display:block;height:100%;width:0;border-radius:4px;background:var(--green);transition:width var(--motion-slow) ease,background var(--motion-normal)}
@media(prefers-reduced-motion:reduce){.usage-fill{transition:none}}
.mount-timeline{margin-top:8px}
.mt-row{display:flex;align-items:center;gap:8px;margin-bottom:4px;font-size:.8em}
.mt-path{color:var(--text2);min-width:120px;overflow:hidden;text-overflow:ellipsis}
.mt-blocks{display:flex;gap:1px;flex:1}
.mt-block{height:16px;min-width:3px;flex:1;border-radius:2px}
.mt-block.ok{background:var(--green)}.mt-block.down{background:var(--red)}.mt-block.partial{background:var(--yellow)}
.mt-block:hover{opacity:.8}
.footer{display:flex;justify-content:flex-end;align-items:center;gap:8px}
#conn-status{color:var(--red);font-weight:500}
[data-theme="light"] .svc-item{background:var(--card);border-color:var(--border)}
.freshness{margin-left:12px;font-size:.9em;color:var(--text3);display:inline-flex;align-items:center;gap:4px}
.pulse-dot{display:inline-block;width:6px;height:6px;border-radius:50%;background:var(--green);flex-shrink:0}
.pulse-dot.fetching{background:var(--blue);animation:pulse-fetch 1s ease-in-out infinite}
@keyframes pulse-fetch{0%,100%{opacity:1}50%{opacity:.3}}
.pulse-dot.lost{background:var(--red)}
.card-ok{box-shadow:inset 3px 0 0 var(--green)}
.card-warn{box-shadow:inset 3px 0 0 var(--yellow)}
.card-crit{box-shadow:inset 3px 0 0 var(--red)}
.info-row{display:flex;gap:24px;justify-content:center;margin-top:24px;padding-top:16px;border-top:1px solid var(--border2)}
.info-item{text-align:center;flex:1;min-width:0}
.info-value{display:block;font-size:1em;font-weight:600;color:var(--text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.info-label{display:block;font-size:.7em;color:var(--text3);margin-top:2px;letter-spacing:.05em}
@media(max-width:600px){.info-row{flex-wrap:wrap;gap:12px}.info-item{flex:none;width:calc(50% - 6px)}}
.lib-headline{display:flex;align-items:flex-end;justify-content:space-between;gap:24px;padding:0 0 18px 0;border-bottom:1px solid var(--border2);margin-bottom:18px;flex-wrap:wrap}
.lib-headline-main{display:flex;flex-direction:column;min-width:0}
.lib-headline-value{font-size:2.4em;font-weight:700;color:var(--text);line-height:1.05;font-variant-numeric:tabular-nums}
.lib-headline-label{font-size:.7em;color:var(--text3);text-transform:uppercase;letter-spacing:.08em;margin-top:4px}
.lib-headline-meta{font-size:.85em;color:var(--text2);text-align:right;line-height:1.7;font-variant-numeric:tabular-nums}
@media(max-width:600px){.lib-headline-meta{text-align:left;width:100%}}
.lib-cats{display:flex;flex-direction:column;gap:14px}
.lib-cat-head{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:6px;gap:12px;flex-wrap:wrap}
.lib-cat-title{font-size:.92em;font-weight:600;color:var(--text);display:inline-flex;align-items:center;gap:6px}
.lib-cat-title.lib-eps-title{font-weight:500;color:var(--text2);font-size:.82em}
.lib-cat-meta{font-size:.78em;color:var(--text2);font-variant-numeric:tabular-nums}
.lib-shows-head{cursor:pointer;user-select:none;border-radius:4px;padding:2px 6px;margin:0 -6px 6px;transition:background var(--motion-fast)}
.lib-shows-head:hover{background:var(--border2)}
.lib-shows-head:focus-visible{outline:2px solid var(--blue);outline-offset:2px}
.lib-shows-head[data-has-eps="false"]{cursor:default}
.lib-shows-head[data-has-eps="false"]:hover{background:transparent}
.lib-shows-head[data-has-eps="false"] .lib-chevron{visibility:hidden}
.lib-chevron{display:inline-block;font-size:.7em;color:var(--text3);transition:transform var(--motion-fast);transform:rotate(0deg);width:.8em;text-align:center}
.lib-shows-head[aria-expanded="true"] .lib-chevron{transform:rotate(90deg)}
.lib-filter-empty{display:flex;align-items:center;justify-content:center;gap:10px;padding:16px;background:var(--card-alt,var(--border2));border-radius:6px;margin-bottom:14px;font-size:.85em;color:var(--text2)}
.lib-filter-empty[hidden]{display:none}
.lib-cat-nested{margin-top:10px;padding-left:14px;border-left:2px solid var(--border2)}
.lib-cat-nested[hidden]{display:none}
.lib-filter{display:flex;gap:0;margin-bottom:14px;justify-content:flex-end}
.lib-filter-btn{background:var(--bg);color:var(--text2);border:1px solid var(--border);padding:4px 12px;font-size:.78em;cursor:pointer;font-family:inherit;transition:background var(--motion-fast),color var(--motion-fast)}
.lib-filter-btn:first-child{border-radius:4px 0 0 4px}
.lib-filter-btn:last-child{border-radius:0 4px 4px 0;border-left:none}
.lib-filter-btn:not(:first-child):not(:last-child){border-left:none}
.lib-filter-btn:hover{color:var(--text);background:var(--border2)}
.lib-filter-btn.active{background:var(--blue-solid);color:#fff;border-color:var(--blue-solid)}
.lib-filter-btn:focus-visible{outline:2px solid var(--blue);outline-offset:2px;z-index:1;position:relative}
@media(pointer:coarse){.lib-filter-btn{min-height:36px}}
.lib-bar{display:flex;height:26px;border-radius:5px;overflow:hidden;background:var(--border);position:relative}
.lib-bar.lib-bar-eps{height:18px}
.lib-bar-empty{flex:1;background:repeating-linear-gradient(45deg,var(--border) 0 6px,transparent 6px 12px)}
.lib-bar-seg{height:100%;display:flex;align-items:center;justify-content:center;overflow:hidden;transition:width .4s ease;min-width:0;cursor:default}
.lib-bar-label{font-size:.72em;font-weight:600;color:#fff;white-space:nowrap;text-shadow:0 1px 2px rgba(0,0,0,.45);padding:0 6px;font-variant-numeric:tabular-nums;letter-spacing:.01em}
.lib-bar-seg.local{background:var(--lib-local)}
.lib-bar-seg.debrid{background:var(--lib-cloud)}
.lib-bar-seg.both{background:repeating-linear-gradient(45deg,var(--lib-local) 0 8px,var(--lib-cloud) 8px 16px)}
.lib-legend{display:flex;gap:18px;margin-top:14px;padding-top:12px;border-top:1px solid var(--border2);font-size:.75em;color:var(--text2);justify-content:center;flex-wrap:wrap}
.lib-legend>span{display:inline-flex;align-items:center;gap:6px}
.lib-swatch{display:inline-block;width:12px;height:12px;border-radius:3px;vertical-align:middle}
.lib-swatch.local{background:var(--lib-local)}
.lib-swatch.debrid{background:var(--lib-cloud)}
.lib-swatch.both{background:repeating-linear-gradient(45deg,var(--lib-local) 0 4px,var(--lib-cloud) 4px 8px)}
.lib-foot{margin-top:10px;font-size:.7em;color:var(--text3);text-align:right}
"""


def get_dashboard_html():
    """Return the complete dashboard HTML page with shared CSS and nav."""
    from utils.ui_common import (get_base_head, get_nav_html, THEME_TOGGLE_JS,
                                 WANTED_BADGE_JS, KEYBOARD_JS, TOAST_JS)
    html = _DASHBOARD_HTML
    html = html.replace('__BASE_HEAD__', get_base_head('Zurgarr Status', _DASHBOARD_EXTRA_CSS))
    html = html.replace('__NAV_HTML__', get_nav_html('status'))
    html = html.replace('__THEME_TOGGLE_JS__', THEME_TOGGLE_JS + KEYBOARD_JS + TOAST_JS)
    html = html.replace('__WANTED_BADGE_JS__', WANTED_BADGE_JS)
    return html


def _movie_kept_reason(problem):
    """A kept movie torrent's reason: why no real local copy vouches for it."""
    return f'only copy of this movie — {problem}'
_SHOW_NOT_INDEXED_REASON = 'not a show in the last library scan — refused (fail closed)'


def _emit_source_switch(title, from_src, to_src, count, media_type, detail):
    """History + notification for a user-triggered source change. Mirrors
    the scheduled enforce_source_preferences emissions (library.py) so
    manual UI actions are equally observable. Never raises."""
    try:
        from utils import history as _hist
        _hist.log_event('switched_source', title, source='library',
                        detail=detail,
                        meta={'cause': 'preference_source_switch',
                              'from': from_src, 'to': to_src,
                              'count': count, 'media_type': media_type,
                              'trigger': 'user'})
    except Exception:
        pass
    try:
        from utils.notifications import notify
        notify('library_refresh', f"Source switch: {title}", detail)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------

class StatusHandler(http.server.BaseHTTPRequestHandler):
    status_data_ref = None
    auth_credentials = None
    trusted_origins = frozenset()

    def handle_one_request(self):
        """Wrap ``BaseHTTPRequestHandler.handle_one_request`` so client
        disconnects (BrokenPipeError, ConnectionResetError) during the
        response body write don't escape to socketserver's default
        ``handle_error`` — which spams a multi-line Traceback per
        disconnect into stderr/zurgarr's logs.

        Common cause: polling clients (traefik health checks, watchtower,
        a browser tab the user closed mid-fetch) close the socket before
        the response finishes streaming.  Nothing wrong on the server
        side; just noise.  Log at DEBUG so the cause is still
        recoverable if an operator wants it.
        """
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError) as e:
            logger.debug(
                f"[status] client {self.client_address} disconnected mid-response: {e}"
            )
        # Other exceptions propagate to the default handler — those are
        # real bugs we want to see.

    def do_GET(self):
        # Prometheus metrics endpoint — served before auth check
        # (scrapers don't support basic auth easily)
        if self.path == '/metrics':
            try:
                from utils.metrics import metrics
                body = metrics.format_metrics().encode()
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain; version=0.0.4; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception:
                self.send_response(500)
                self.end_headers()
            return

        # Auth probe — returns 403 on auth wall, 200 otherwise. Bypasses the
        # normal 401 middleware so the frontend can distinguish "you hit an
        # auth wall" from "everything is fine" without a basic-auth challenge.
        if self.path == '/api/auth/check':
            if not self._is_authenticated():
                self._send_json_response(403, json.dumps({'error': 'auth required'}))
                return
            self._send_json_response(200, json.dumps({'ok': True}))
            return

        if not self._is_authenticated():
            self._send_auth_required()
            return

        if self.path == '/api/status':
            data = json.dumps(self.status_data_ref.to_dict())
            self._send_json_response(200, data)
        elif urlparse(self.path).path == '/api/setup-check':
            # "Recheck now" — ?fresh=1 bypasses the 15s cache.
            fresh = parse_qs(urlparse(self.path).query).get('fresh', [''])[0] == '1'
            self._send_json_response(200, json.dumps(_setup_check_payload(fresh=fresh)))
        elif self.path.startswith('/api/logs'):
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            try:
                lines = int(params.get('lines', ['100'])[0])
            except (ValueError, TypeError):
                lines = 100
            lines = max(1, min(lines, 1000))
            level = params.get('level', [None])[0]
            log_lines = read_log_lines(lines=lines, level=level)
            self._send_json_response(200, json.dumps(log_lines))
        elif self.path == '/api/config':
            data = json.dumps(get_sanitized_config())
            self._send_json_response(200, data)
        elif self.path == '/api/mount-history':
            data = json.dumps(mount_history.to_dict())
            self._send_json_response(200, data)
        elif self.path == '/api/tasks':
            from utils.task_scheduler import scheduler
            data = json.dumps(scheduler.get_status())
            self._send_json_response(200, data)
        elif self.path == '/api/debrid_health/summary':
            try:
                from utils.debrid_health import get_summary
                self._send_json_response(200, json.dumps(get_summary()))
            except Exception as e:
                self._send_json_response(500, json.dumps({'error': str(e)}))
        elif self.path == '/api/debrid_quota/summary':
            try:
                from utils.debrid_quota import get_summary as quota_summary
                self._send_json_response(200, json.dumps(quota_summary()))
            except Exception as e:
                self._send_json_response(500, json.dumps({'error': str(e)}))
        elif self.path.startswith('/api/recovery'):
            try:
                from utils import recovery
                params = parse_qs(urlparse(self.path).query)
                try:
                    limit = int(params.get('limit', ['0'])[0])
                except ValueError:
                    limit = 0
                snapshots = recovery.load_snapshots(limit=limit or None)
                self._send_json_response(200, json.dumps({
                    'latest': snapshots[-1] if snapshots else None,
                    'snapshots': snapshots,
                }))
            except Exception as e:
                self._send_json_response(500, json.dumps({'error': str(e)}))
        elif self.path == '/settings':
            # Settings editor — requires auth
            if not self.auth_credentials:
                self._send_html_response(_SETTINGS_SETUP_HTML.encode())
                return
            from utils.settings_api import get_env_schema, get_plex_debrid_schema
            from utils.settings_page import get_settings_html
            self._send_html_response(get_settings_html(get_env_schema(), get_plex_debrid_schema()).encode())
        elif self.path == '/api/settings/env':
            # Read current env values — requires auth to be configured
            if not self.auth_credentials:
                self._send_json_response(403, json.dumps({
                    'error': 'Settings API requires STATUS_UI_AUTH to be configured'
                }))
                return
            from utils.settings_api import read_env_values
            data = json.dumps(read_env_values())
            self._send_json_response(200, data)
        elif self.path == '/api/settings/env/sources':
            if not self.auth_credentials:
                self._send_json_response(403, json.dumps({
                    'error': 'Settings API requires STATUS_UI_AUTH to be configured'
                }))
                return
            from utils.settings_api import get_env_sources
            self._send_json_response(200, json.dumps(get_env_sources()))
        elif self.path == '/api/settings/plex-debrid':
            # Read plex_debrid settings — requires auth to be configured
            if not self.auth_credentials:
                self._send_json_response(403, json.dumps({
                    'error': 'Settings API requires STATUS_UI_AUTH to be configured'
                }))
                return
            from utils.settings_api import read_plex_debrid_values
            data = json.dumps(read_plex_debrid_values())
            self._send_json_response(200, data)
        elif self.path == '/api/settings/export/env':
            if not self.auth_credentials:
                self._send_json_response(403, json.dumps({
                    'error': 'Settings API requires STATUS_UI_AUTH to be configured'
                }))
                return
            from utils.settings_api import export_env
            content = export_env().encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Content-Disposition', 'attachment; filename=".env"')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        elif self.path == '/api/settings/export/plex-debrid':
            if not self.auth_credentials:
                self._send_json_response(403, json.dumps({
                    'error': 'Settings API requires STATUS_UI_AUTH to be configured'
                }))
                return
            from utils.settings_api import export_plex_debrid
            content = export_plex_debrid().encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Disposition', 'attachment; filename="settings.json"')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        elif self.path == '/api/settings/backup':
            # Build a fresh config backup archive in memory and stream it.
            if not self.auth_credentials:
                self._send_json_response(403, json.dumps({
                    'error': 'Settings API requires STATUS_UI_AUTH to be configured'
                }))
                return
            try:
                from utils import backup as _backup
                filename, content = _backup.create_backup_blob()
            except Exception as e:
                logger.exception("[backup] create_backup_blob failed")
                self._send_json_response(500, json.dumps({'error': str(e)}))
                return
            self.send_response(200)
            self.send_header('Content-Type', 'application/gzip')
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        elif self.path == '/api/settings/backups':
            if not self.auth_credentials:
                self._send_json_response(403, json.dumps({
                    'error': 'Settings API requires STATUS_UI_AUTH to be configured'
                }))
                return
            try:
                from utils import backup as _backup
                backup_dir = os.environ.get('CONFIG_BACKUP_DIR', _backup.DEFAULT_BACKUP_DIR)
                self._send_json_response(200, json.dumps({
                    'backups': _backup.list_backups(backup_dir),
                    'snapshots': _backup.list_snapshots(backup_dir),
                    'backup_dir': backup_dir,
                }))
            except Exception as e:
                logger.exception("[backup] list_backups failed")
                self._send_json_response(500, json.dumps({'error': str(e)}))
        elif self.path.startswith('/api/settings/backup/'):
            # Download a specific saved backup by filename.
            if not self.auth_credentials:
                self._send_json_response(403, json.dumps({
                    'error': 'Settings API requires STATUS_UI_AUTH to be configured'
                }))
                return
            # Strip query string defensively — a future regex loosening
            # must not let ``?foo=bar`` slip into the filename.
            bare_path = urlparse(self.path).path
            filename = url_unquote(bare_path[len('/api/settings/backup/'):])
            try:
                from utils import backup as _backup
                backup_dir = os.environ.get('CONFIG_BACKUP_DIR', _backup.DEFAULT_BACKUP_DIR)
                try:
                    candidate = _backup.resolve_backup_path(filename, backup_dir=backup_dir)
                except _backup.RestoreError as e:
                    # Regex failure vs. missing file both map to 404/400
                    # appropriately — missing-file message is explicit.
                    status = 404 if 'not found' in str(e).lower() else 400
                    self._send_json_response(status, json.dumps({'error': str(e)}))
                    return
                with open(candidate, 'rb') as f:
                    content = f.read()
            except Exception as e:
                logger.exception("[backup] download saved backup failed")
                self._send_json_response(500, json.dumps({'error': str(e)}))
                return
            self.send_response(200)
            self.send_header('Content-Type', 'application/gzip')
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        elif self.path == '/library' or self.path.startswith('/library?'):
            from utils.library_page import get_library_html
            nav_page = 'wanted' if 'filter=missing' in self.path else 'library'
            self._send_html_response(get_library_html(nav_page).encode())
        elif self.path == '/api/library':
            from utils.library import get_scanner
            scanner = get_scanner()
            if scanner is None:
                self._send_json_response(503, json.dumps({
                    'error': 'Library scanner not initialized'
                }))
            else:
                from utils.arr_client import get_configured_services
                from utils.library_prefs import get_all_pending, get_all_preferences
                result = dict(scanner.get_data())
                result['scanning'] = scanner.is_scanning()
                result['download_services'] = get_configured_services()
                result['pending'] = get_all_pending()
                result['preferences'] = get_all_preferences()
                result['search_enabled'] = _search_enabled()
                data = json.dumps(result)
                self._send_json_response(200, data)
        elif self.path.startswith('/api/library/metadata'):
            qs = parse_qs(urlparse(self.path).query)
            title = qs.get('title', [''])[0]
            year = qs.get('year', [None])[0]
            media_type = qs.get('type', [''])[0]
            if not title:
                self._send_json_response(400, json.dumps({'error': 'title required'}))
            elif media_type not in ('show', 'movie'):
                # Reject missing / malformed type so the TMDB cache never
                # gets poisoned with show data under movie-style keys (or
                # vice versa).  The JS sometimes serialises an undefined
                # ``item.type`` as the literal string ``"undefined"`` —
                # don't paper over that by defaulting silently.
                self._send_json_response(400, json.dumps({
                    'error': 'type must be "show" or "movie"',
                    'got': media_type or '(missing)',
                }))
            else:
                try:
                    year_int = int(year) if year else None
                except (ValueError, TypeError):
                    year_int = None
                from utils.tmdb import get_show_info, get_movie_info
                if media_type == 'movie':
                    result = get_movie_info(title, year_int)
                else:
                    result = get_show_info(title, year_int)
                if result is None:
                    self._send_json_response(200, json.dumps(None))
                else:
                    self._send_json_response(200, json.dumps(result))
        elif (self.path == '/api/blackhole/compromises' or
              self.path.startswith('/api/blackhole/compromises?')):
            # Recent quality-compromise grabs — plan 33 observability.
            # Surface the structured fields (preferred/grabbed tier, reason,
            # strategy, dwell, hit counts) so the dashboard can answer
            # "why did Zurgarr grab 1080p when 2160p was in the profile?"
            # without re-parsing the detail body.
            from utils import history as history_mod
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            try:
                limit = max(1, min(int(params.get('limit', ['50'])[0]), 200))
            except (ValueError, TypeError):
                limit = 50
            result = history_mod.query(type='compromise_grabbed', limit=limit)
            compromises = []
            for ev in result.get('events') or []:
                # Guard against corrupt JSONL rows or future writers that
                # stash a non-dict under ``meta`` — ``.get()`` on a string
                # would 500 the whole endpoint otherwise.
                raw_meta = ev.get('meta')
                meta = raw_meta if isinstance(raw_meta, dict) else {}
                dwell_seconds = meta.get('dwell_seconds')
                try:
                    dwell_days = (int(dwell_seconds) // 86400) if dwell_seconds is not None else None
                except (TypeError, ValueError):
                    dwell_days = None
                compromises.append({
                    'title': ev.get('title'),
                    'media_title': ev.get('media_title'),
                    'episode': ev.get('episode'),
                    'preferred_tier': meta.get('preferred_tier'),
                    'grabbed_tier': meta.get('grabbed_tier'),
                    'reason': meta.get('reason'),
                    'strategy': meta.get('strategy'),
                    'compromised_at': ev.get('ts'),
                    'dwell_days': dwell_days,
                    'cached_alts_at_preferred': meta.get('cached_alts_at_preferred'),
                    'uncached_alts_at_preferred': meta.get('uncached_alts_at_preferred'),
                })
            self._send_json_response(200, json.dumps({'compromises': compromises}))
        elif self.path.startswith('/api/history/show/'):
            # Strip query string before extracting title
            parsed = urlparse(self.path)
            title = url_unquote(parsed.path[len('/api/history/show/'):])
            if not title:
                self._send_json_response(400, json.dumps({'error': 'title required'}))
            else:
                from utils import history as history_mod
                params = parse_qs(parsed.query)
                try:
                    limit = max(1, min(int(params.get('limit', ['20'])[0]), 200))
                except (ValueError, TypeError):
                    limit = 20
                events = history_mod.query_by_show(title, limit=limit)
                self._send_json_response(200, json.dumps(events))
        elif self.path.startswith('/api/history'):
            from utils import history as history_mod
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            try:
                page = max(1, int(params.get('page', ['1'])[0]))
            except (ValueError, TypeError):
                page = 1
            try:
                limit = max(1, min(int(params.get('limit', ['50'])[0]), 200))
            except (ValueError, TypeError):
                limit = 50
            result = history_mod.query(
                type=params.get('type', [None])[0],
                title=params.get('title', [None])[0],
                start=params.get('start', [None])[0],
                end=params.get('end', [None])[0],
                page=page,
                limit=limit,
            )
            self._send_json_response(200, json.dumps(result))
        elif self.path == '/api/blocklist':
            from utils import blocklist as blocklist_mod
            self._send_json_response(200, json.dumps(blocklist_mod.get_all()))
        elif self.path == '/api/stuck' or self.path.startswith('/api/stuck?'):
            # No cache-bypass param: on auth-less installs this GET is open
            # (like /api/history) and a cold collect walks 30 days of
            # history, so the 60s cache is the DoS guard.  The mutating
            # endpoints invalidate the cache, so post-action reloads are
            # still fresh.
            try:
                from utils import stuck
                self._send_json_response(200, json.dumps(stuck.collect()))
            except Exception as e:
                logger.exception("[stuck] collect failed")
                self._send_json_response(500, json.dumps({'error': str(e)}))
        elif self.path == '/activity' or self.path.startswith('/activity?'):
            from utils.activity_page import get_activity_html
            self._send_html_response(get_activity_html().encode())
        elif self.path == '/system':
            from utils.system_page import get_system_html
            self._send_html_response(get_system_html().encode())
        elif self.path in ('/', '/status'):
            self._send_html_response(get_dashboard_html().encode())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if not self._origin_allowed():
            self._reject_cross_origin()
            return

        # POST endpoints always require auth
        if not self.auth_credentials:
            self._send_json_response(403, json.dumps({
                'error': 'This endpoint requires STATUS_UI_AUTH to be configured'
            }))
            return

        if not self._check_auth():
            return

        # Library refresh — now requires auth since scan triggers preference enforcement
        if self.path == '/api/library/refresh':
            from utils.library import get_scanner
            scanner = get_scanner()
            if scanner is None:
                self._send_json_response(503, json.dumps({
                    'error': 'Library scanner not initialized'
                }))
            else:
                scanner.refresh()
                self._send_json_response(200, json.dumps({'status': 'scanning'}))
            return

        if self.path == '/api/library/preference':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                title = values.get('title', '').strip()
                preference = values.get('preference', '').strip()
                if not title or not preference:
                    self._send_json_response(400, json.dumps({'error': 'title and preference required'}))
                    return
                from utils.library_prefs import set_preference
                result = set_preference(title, preference)
                if preference == 'none':
                    # Clearing the preference revokes the transition driver —
                    # cancel any in-flight pending so the scanner stops
                    # searching for a move the user no longer wants.
                    try:
                        from utils.library_prefs import clear_pending_with_aliases
                        result['pending_cleared'] = clear_pending_with_aliases(title)
                    except Exception as e:
                        logger.warning(f"[preference] Pending cleanup failed for '{title}': {e}")
                self._send_json_response(200, json.dumps(result))
            except ValueError as e:
                self._send_json_response(400, json.dumps({'error': str(e)}))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[preference] Unexpected error")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
            return

        if self.path == '/api/library/pending':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                title = values.get('title', '').strip()
                episodes = values.get('episodes', [])
                direction = values.get('direction', 'to-debrid')
                action = values.get('action', 'set')
                if not title:
                    self._send_json_response(400, json.dumps({'error': 'title required'}))
                    return
                from utils.library import normalize_title
                from utils.library_prefs import set_pending, clear_pending
                norm = normalize_title(title)
                if action == 'clear':
                    clear_pending(norm, episodes if episodes else None)
                else:
                    set_pending(norm, episodes, direction)
                self._send_json_response(200, json.dumps({'status': 'ok'}))
            except ValueError as e:
                self._send_json_response(400, json.dumps({'error': str(e)}))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[pending] Unexpected error")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
            return

        if self.path == '/api/library/download':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                title = values.get('title', '').strip()
                media_type = values.get('type', 'show').strip()
                tmdb_id = values.get('tmdb_id')
                if tmdb_id is not None:
                    try:
                        tmdb_id = int(tmdb_id)
                    except (ValueError, TypeError):
                        tmdb_id = None

                if not title:
                    self._send_json_response(400, json.dumps({'error': 'title required'}))
                    return
                if media_type not in ('show', 'movie'):
                    self._send_json_response(400, json.dumps({'error': 'type must be "show" or "movie"'}))
                    return

                from utils.arr_client import get_download_service
                client, service_name = get_download_service(media_type)
                if values.get('missing') is True and media_type == 'show' and service_name != 'sonarr':
                    # The Stuck tab's show Retry: only Sonarr can search a
                    # show's missing episodes.  Not an error — the retry state
                    # is already cleared and the next scan picks it up.
                    self._send_json_response(200, json.dumps({
                        'status': 'nothing', 'service': service_name,
                        'message': 'Sonarr is not set up, so no search was started; the next scan will retry'}))
                    return
                if client is None:
                    self._send_json_response(400, json.dumps({
                        'error': 'No download service configured. Add Sonarr/Radarr or Overseerr in Settings.'
                    }))
                    return

                # Determine download routing from source preference
                prefer_debrid = values.get('prefer_debrid')
                if prefer_debrid is None and service_name in ('sonarr', 'radarr'):
                    from utils.library_prefs import get_all_preferences
                    from utils.library import normalize_title, get_scanner
                    prefs = get_all_preferences()
                    nk = normalize_title(title)
                    pref = prefs.get(nk)
                    if not pref:
                        # Pref may have been saved under the parsed-folder
                        # norm before a canonical-title rename — consult
                        # scanner aliases so the user's choice still applies.
                        _sc = get_scanner()
                        if _sc:
                            for alias in _sc.aliases_for(nk):
                                pref = prefs.get(alias)
                                if pref:
                                    break
                    pref = pref or 'none'
                    if pref == 'prefer-debrid':
                        prefer_debrid = True
                    elif pref == 'prefer-local':
                        prefer_debrid = False

                if service_name == 'sonarr' and values.get('missing') is True:
                    # The Stuck tab's Retry for a show: no season/episode list,
                    # search whatever Sonarr still misses of it.
                    result = client.search_missing_episodes(title, tmdb_id, prefer_debrid=prefer_debrid)

                elif service_name == 'sonarr':
                    season = values.get('season')
                    episodes = values.get('episodes', [])
                    if not isinstance(episodes, list):
                        self._send_json_response(400, json.dumps({
                            'error': 'episodes must be a list'
                        }))
                        return
                    if season is None or not episodes:
                        self._send_json_response(400, json.dumps({
                            'error': 'season and episodes required for Sonarr'
                        }))
                        return
                    try:
                        season = int(season)
                        episodes = [int(e) for e in episodes]
                    except (ValueError, TypeError):
                        self._send_json_response(400, json.dumps({
                            'error': 'season and episodes must be integers'
                        }))
                        return
                    result = client.ensure_and_search(title, tmdb_id, season, episodes, prefer_debrid=prefer_debrid,
                                                      cause='user_triggered_search')

                elif service_name == 'radarr':
                    result = client.ensure_and_search(title, tmdb_id, prefer_debrid=prefer_debrid,
                                                      cause='user_triggered_search')

                elif service_name == 'overseerr':
                    if media_type == 'show':
                        season = values.get('season')
                        if season is None:
                            self._send_json_response(400, json.dumps({
                                'error': 'season required for Overseerr TV requests'
                            }))
                            return
                        try:
                            seasons = [int(season)]
                        except (ValueError, TypeError):
                            self._send_json_response(400, json.dumps({
                                'error': 'season must be an integer'
                            }))
                            return
                        result = client.ensure_and_request_tv(title, tmdb_id, seasons)
                    else:
                        result = client.ensure_and_request_movie(title, tmdb_id)
                else:
                    result = {'status': 'error', 'message': f'Unknown service: {service_name}'}

                status_code = 200 if result.get('status') != 'error' else 400
                self._send_json_response(status_code, json.dumps(result))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[download] Unexpected error")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
            return

        if self.path == '/api/library/download-local-fallback':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                title = values.get('title', '').strip()
                media_type = values.get('type', 'show').strip()
                tmdb_id = values.get('tmdb_id')
                if tmdb_id is not None:
                    try:
                        tmdb_id = int(tmdb_id)
                    except (ValueError, TypeError):
                        tmdb_id = None

                if not title:
                    self._send_json_response(400, json.dumps({'error': 'title required'}))
                    return
                if media_type not in ('show', 'movie'):
                    self._send_json_response(400, json.dumps({'error': 'type must be "show" or "movie"'}))
                    return

                from utils.arr_client import get_download_service
                client, service_name = get_download_service(media_type)
                if client is None:
                    self._send_json_response(400, json.dumps({
                        'error': 'No download service configured.'
                    }))
                    return

                from utils.library import normalize_title
                from utils.library_prefs import set_pending
                norm = normalize_title(title)

                fallback_triggered = False
                season = None
                if service_name == 'sonarr':
                    season = values.get('season')
                    episodes = values.get('episodes', [])
                    if not isinstance(episodes, list):
                        self._send_json_response(400, json.dumps({'error': 'episodes must be a list'}))
                        return
                    if season is None or not episodes:
                        self._send_json_response(400, json.dumps({'error': 'season and episodes required'}))
                        return
                    try:
                        season = int(season)
                        episodes = [int(e) for e in episodes]
                    except (ValueError, TypeError):
                        self._send_json_response(400, json.dumps({'error': 'season and episodes must be integers'}))
                        return
                    result = client.ensure_and_search(title, tmdb_id, season, episodes, prefer_debrid=False,
                                                      cause='user_triggered_search')
                    if result.get('status') in ('sent', 'pending'):
                        pending_eps = [{'season': season, 'episode': e} for e in episodes]
                        set_pending(norm, pending_eps, 'to-local-fallback')
                        fallback_triggered = True
                elif service_name == 'radarr':
                    result = client.ensure_and_search(title, tmdb_id, prefer_debrid=False,
                                                      cause='user_triggered_search')
                    if result.get('status') in ('sent', 'pending'):
                        set_pending(norm, [{'season': 0, 'episode': 0}], 'to-local-fallback')
                        fallback_triggered = True
                else:
                    result = {'status': 'error', 'message': f'Local fallback requires Sonarr/Radarr, got {service_name}'}

                if fallback_triggered:
                    try:
                        from utils.notifications import notify
                        ep_detail = f' S{season:02d}' if service_name == 'sonarr' else ''
                        notify('local_fallback_triggered',
                               f'Local Fallback: {title}{ep_detail}',
                               f'Downloading locally as debrid fallback via {service_name}')
                    except Exception:
                        pass
                    try:
                        from utils import history as _hist
                        episode_str = f'S{season:02d}' if service_name == 'sonarr' else None
                        _hist.log_event('local_fallback_triggered', title,
                                        episode=episode_str, source='library',
                                        detail=f'Local fallback download via {service_name}',
                                        meta={'cause': 'local_fallback_grab',
                                              'arr_service': service_name})
                    except Exception:
                        pass

                status_code = 200 if result.get('status') != 'error' else 400
                self._send_json_response(status_code, json.dumps(result))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[download-local-fallback] Unexpected error")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
            return

        if self.path == '/api/library/remove-local':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                title = values.get('title', '').strip()
                media_type = values.get('type', 'show').strip()
                tmdb_id = values.get('tmdb_id')
                if tmdb_id is not None:
                    try:
                        tmdb_id = int(tmdb_id)
                    except (ValueError, TypeError):
                        tmdb_id = None
                episodes = values.get('episodes', [])
                if not title:
                    self._send_json_response(400, json.dumps({'error': 'title required'}))
                    return

                # Try Sonarr/Radarr first (preferred — updates their database)
                from utils.arr_client import get_download_service, SonarrClient, RadarrClient
                client, service_name = get_download_service(media_type)

                if media_type != 'movie':
                    from utils.library import get_scanner
                    scanner = get_scanner()
                    try:
                        wanted = ((int(values['season']), {int(e) for e in episodes})
                                  if episodes and values.get('season') is not None else (None, None))
                    except (ValueError, TypeError):
                        wanted = (None, None)       # refused below, or every episode
                    if scanner and scanner.cloud_copy_unchecked(title, *wanted) is True:
                        self._send_json_response(400, json.dumps({
                            'error': 'Not removed: the cloud copy\'s episode numbers could not be '
                                     'checked against Sonarr, so the local file may be the only '
                                     'copy of this episode.'
                        }))
                        return

                if service_name == 'sonarr' and episodes:
                    season = values.get('season')
                    if season is None:
                        self._send_json_response(400, json.dumps({
                            'error': 'season is required for Sonarr episode removal'
                        }))
                        return
                    try:
                        season = int(season)
                        ep_nums = [int(e) for e in episodes] if isinstance(episodes, list) else []
                    except (ValueError, TypeError):
                        self._send_json_response(400, json.dumps({
                            'error': 'season and episodes must be integers'
                        }))
                        return
                    if not ep_nums:
                        self._send_json_response(400, json.dumps({
                            'error': 'episodes list is empty'
                        }))
                        return
                    result = client.remove_episodes(title, tmdb_id, season, ep_nums)
                    if result.get('status') != 'error':
                        from utils.library import get_scanner, normalize_title
                        from utils.library_prefs import clear_pending
                        cleared = [{'season': season, 'episode': e} for e in ep_nums]
                        clear_pending(normalize_title(title), cleared)
                        scanner = get_scanner()
                        if scanner:
                            scanner.refresh()
                        _emit_source_switch(
                            title, 'local', 'debrid', len(ep_nums), 'show',
                            f"Removed {len(ep_nums)} local episode(s) via Sonarr — now debrid-only")
                    status_code = 200 if result.get('status') != 'error' else 400
                    self._send_json_response(status_code, json.dumps(result))
                    return

                if service_name == 'radarr' and media_type == 'movie':
                    result = client.remove_movie(title, tmdb_id)
                    if result.get('status') != 'error':
                        from utils.library import get_scanner
                        scanner = get_scanner()
                        if scanner:
                            scanner.refresh()
                        _emit_source_switch(
                            title, 'local', 'debrid', 1, 'movie',
                            "Removed local movie via Radarr — now debrid-only")
                    status_code = 200 if result.get('status') != 'error' else 400
                    self._send_json_response(status_code, json.dumps(result))
                    return

                # Movie removal requires Radarr — no fallback
                if media_type == 'movie':
                    self._send_json_response(400, json.dumps({
                        'error': 'Movie removal requires Radarr. Configure Radarr in Settings.'
                    }))
                    return

                # Fallback: direct file deletion for TV (requires writable mount)
                if not episodes:
                    self._send_json_response(400, json.dumps({'error': 'episodes required'}))
                    return
                from utils.library import get_scanner, normalize_title
                scanner = get_scanner()
                if scanner is None:
                    self._send_json_response(503, json.dumps({'error': 'Scanner not initialized'}))
                    return
                if not scanner._local_tv_path:
                    self._send_json_response(400, json.dumps({
                        'error': 'No writable local library and no Sonarr/Radarr configured'
                    }))
                    return

                norm = normalize_title(title)
                resolved = []
                for ep in episodes:
                    try:
                        s, e = int(ep.get('season', 0)), int(ep.get('episode', 0))
                    except (ValueError, TypeError):
                        self._send_json_response(400, json.dumps({
                            'error': 'season and episode must be integers'
                        }))
                        return
                    local_path = scanner.get_local_episode_path(norm, s, e)
                    if local_path:
                        resolved.append({'path': local_path})
                if not resolved:
                    self._send_json_response(404, json.dumps({'error': 'No local episodes found'}))
                    return

                from utils.library_prefs import remove_local_episodes, clear_pending
                result = remove_local_episodes(resolved, scanner._local_tv_path)
                if result.get('removed', 0) > 0:
                    cleared = [{'season': int(ep.get('season', 0)), 'episode': int(ep.get('episode', 0))} for ep in episodes]
                    clear_pending(norm, cleared)
                    _emit_source_switch(
                        title, 'local', 'debrid', result.get('removed', 0), 'show',
                        f"Deleted {result.get('removed', 0)} local file(s) — now debrid-only")
                scanner.refresh()
                self._send_json_response(200, json.dumps(result))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[remove] Unexpected error")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
            return

        if self.path == '/api/library/switch-to-debrid':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                title = values.get('title', '').strip()
                if not title:
                    self._send_json_response(400, json.dumps({'error': 'title required'}))
                    return

                from utils.library import get_scanner, normalize_title
                scanner = get_scanner()
                if scanner is None:
                    self._send_json_response(503, json.dumps({'error': 'Scanner not initialized'}))
                    return

                rclone_mount = os.environ.get('BLACKHOLE_RCLONE_MOUNT', '').strip()
                symlink_base = os.environ.get('BLACKHOLE_SYMLINK_TARGET_BASE', '').strip()
                local_tv = scanner._local_tv_path

                if not rclone_mount or not symlink_base:
                    self._send_json_response(400, json.dumps({
                        'error': 'BLACKHOLE_RCLONE_MOUNT and BLACKHOLE_SYMLINK_TARGET_BASE must be configured'
                    }))
                    return
                if not local_tv:
                    self._send_json_response(400, json.dumps({
                        'error': 'No local TV library configured (BLACKHOLE_LOCAL_LIBRARY_TV)'
                    }))
                    return

                norm = normalize_title(title)
                season_eps = values.get('episodes', [])

                # Build the list of episodes to switch
                to_switch = []
                not_on_debrid = 0
                with scanner._path_lock:
                    # Reboot-family items are indexed under a year-qualified
                    # norm ("icarly (2007)").  Derive it from a trailing
                    # (YYYY) in the display title; failing that, fall back
                    # to a UNIQUE qualified sibling in the indexes.  Two or
                    # more siblings stay ambiguous → fail-safe no-match.
                    lookup_norms = [norm]
                    m = re.search(r'\((\d{4})\)\s*$', title)
                    if m:
                        lookup_norms.insert(0, f'{norm} ({m.group(1)})')
                    else:
                        qual_re = re.compile(
                            re.escape(norm) + r' \(\d{4}\)$')
                        quals = {
                            k[0]
                            for idx in (scanner._local_path_index,
                                        scanner._path_index)
                            for k in idx
                            if qual_re.match(k[0])
                        }
                        if len(quals) == 1:
                            lookup_norms.append(quals.pop())
                    for ep in season_eps:
                        try:
                            s = int(ep.get('season', 0))
                            e = int(ep.get('episode', 0))
                        except (ValueError, TypeError):
                            continue
                        local_p = debrid_p = None
                        for cn in lookup_norms:
                            lp = scanner._local_path_index.get((cn, s, e))
                            dp = scanner._path_index.get((cn, s, e))
                            if lp or dp:
                                local_p, debrid_p = lp, dp
                                break
                        if local_p and debrid_p:
                            to_switch.append({
                                'local_path': local_p,
                                'debrid_path': debrid_p,
                                'season': s,
                                'episode': e,
                            })
                        elif local_p and not debrid_p:
                            not_on_debrid += 1

                if not to_switch and not_on_debrid == 0:
                    self._send_json_response(400, json.dumps({
                        'error': f'No matching episodes found for {title}'
                    }))
                    return

                if not to_switch and not_on_debrid > 0:
                    self._send_json_response(200, json.dumps({
                        'status': 'none_available',
                        'message': f'{not_on_debrid} episode(s) have no cloud copy available',
                        'switched': 0,
                        'not_on_debrid': not_on_debrid,
                    }))
                    return

                from utils.library_prefs import replace_local_with_symlinks, clear_pending
                result = replace_local_with_symlinks(to_switch, local_tv, rclone_mount, symlink_base)
                if not_on_debrid > 0:
                    result['not_on_debrid'] = not_on_debrid
                    result['message'] = (
                        f"Switched {result['switched']} episode(s) to cloud. "
                        f"{not_on_debrid} episode(s) kept local (no cloud copy)."
                    )
                else:
                    result['message'] = f"Switched {result['switched']} episode(s) to cloud."

                if result.get('switched', 0) > 0:
                    cleared_eps = [
                        {'season': e['season'], 'episode': e['episode']}
                        for e in to_switch if os.path.islink(e['local_path'])
                    ]
                    if cleared_eps:
                        clear_pending(norm, cleared_eps)
                    _emit_source_switch(
                        title, 'local', 'debrid', result.get('switched', 0), 'show',
                        f"Switched {result.get('switched', 0)} episode(s) to debrid symlinks")

                scanner.refresh()
                status_code = 200 if result.get('switched', 0) > 0 else 400
                self._send_json_response(status_code, json.dumps(result))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[switch-to-debrid] Unexpected error")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
            return

        if self.path == '/api/library/remove-debrid':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                title = values.get('title', '').strip()
                if not title:
                    self._send_json_response(400, json.dumps({'error': 'title required'}))
                    return

                from utils.debrid_client import (
                    find_torrents_by_title_multi, has_configured_debrid,
                )
                from utils.library import normalize_title
                if not has_configured_debrid():
                    self._send_json_response(400, json.dumps({
                        'error': 'No debrid provider configured (RD_API_KEY, AD_API_KEY, or TORBOX_API_KEY required)'
                    }))
                    return

                norm = normalize_title(title)
                year = values.get('year')
                if year is not None:
                    try:
                        year = int(year)
                    except (ValueError, TypeError):
                        year = None

                # Expand aliases so canonical titles surfaced in the UI still
                # match torrents stored under the original parsed-folder name
                # (multi-language releases bundling two titles).
                from utils.library import get_scanner
                _sc = get_scanner()
                accept_norms = {norm} | (_sc.aliases_for(norm) if _sc else set())

                # Query EVERY configured provider — not just the priority one —
                # so items living on a secondary account (e.g. TorBox in an
                # RD+TB setup) are still removable. Each match carries its own
                # 'service'; per-provider errors are surfaced but don't abort.
                matches, errors = find_torrents_by_title_multi(accept_norms, target_year=year)

                # Scope show deletions: never offer torrents that (may) back
                # episodes with no local copy (audit finding #2).
                media_type = str(values.get('type', '')).strip()
                kept = []
                if media_type == 'show':
                    if _sc is None:
                        self._send_json_response(503, json.dumps({
                            'error': 'Library scanner not initialized — cannot '
                                     'verify which torrents are safe to delete'
                        }))
                        return
                    from utils.debrid_client import filter_safe_torrent_deletes
                    if not _sc.show_in_index(norm):
                        kept = [dict(m, kept_reason=_SHOW_NOT_INDEXED_REASON) for m in matches]
                        matches = []
                    else:
                        unsafe = _sc.debrid_only_episodes(norm)
                        matches, kept = filter_safe_torrent_deletes(matches, unsafe)
                        if matches:
                            matches, uncovered = _sc.split_uncovered_releases(norm, matches)
                            kept += uncovered
                elif media_type == 'movie':
                    # Movie parity: never offer the only copy of a movie
                    # that has no local file yet.
                    if _sc is None:
                        self._send_json_response(503, json.dumps({
                            'error': 'Library scanner not initialized — cannot '
                                     'verify which torrents are safe to delete'
                        }))
                        return
                    problem = _sc.movie_local_copy_problem(norm, year)
                    if problem:
                        kept = [dict(m, kept_reason=_movie_kept_reason(problem))
                                for m in matches]
                        matches = []
                    else:
                        matches, kept = _sc.split_film_releases(matches)

                self._send_json_response(200, json.dumps({
                    'status': 'found',
                    'title': title,
                    'normalized_title': norm,
                    'torrents': matches,
                    'kept': kept,
                    'count': len(matches),
                    'errors': errors,
                }))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[remove-debrid] Unexpected error")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
            return

        if self.path == '/api/library/remove-debrid/confirm':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                items = values.get('items', [])
                if not isinstance(items, list) or not items:
                    self._send_json_response(400, json.dumps({'error': 'items list required'}))
                    return
                from utils.debrid_client import (
                    delete_torrents_multi, MAX_BATCH_DELETE,
                    _SERVICE_CLASSES, _SAFE_ID,
                )
                if len(items) > MAX_BATCH_DELETE:
                    self._send_json_response(400, json.dumps({
                        'error': f'Maximum {MAX_BATCH_DELETE} torrents per request'
                    }))
                    return

                # Each item names the provider its torrent lives on, so the
                # delete is routed to that account (not the priority fallback).
                norm_items = []
                for it in items:
                    if not isinstance(it, dict):
                        self._send_json_response(400, json.dumps({'error': 'each item must be an object'}))
                        return
                    tid = it.get('id')
                    svc = it.get('service')
                    if not isinstance(tid, (str, int)) or not _SAFE_ID.match(str(tid)):
                        self._send_json_response(400, json.dumps({'error': 'invalid torrent id'}))
                        return
                    if svc not in _SERVICE_CLASSES:
                        self._send_json_response(400, json.dumps({'error': f'unknown service: {svc}'}))
                        return
                    norm_items.append({'id': str(tid), 'service': svc})

                title = values.get('title', '').strip()
                media_type = str(values.get('type', '')).strip()
                if media_type not in ('show', 'movie'):
                    self._send_json_response(400, json.dumps({
                        'error': "type ('show' or 'movie') is required"
                    }))
                    return

                skipped = []
                # Re-derive safety server-side for shows AND movies — the item
                # list is client-supplied and stale by at least one round
                # trip.  Fail closed on every gap (audit finding #2).
                if not title:
                    self._send_json_response(400, json.dumps({
                        'error': f'title is required for {media_type} deletions'
                    }))
                    return
                from utils.library import get_scanner, normalize_title
                from utils.debrid_client import (
                    find_torrents_by_title_multi, filter_safe_torrent_deletes,
                )
                _sc = get_scanner()
                if _sc is None:
                    self._send_json_response(503, json.dumps({
                        'error': 'Library scanner not initialized — cannot '
                                 'verify which torrents are safe to delete'
                    }))
                    return
                year = values.get('year')
                if year is not None:
                    try:
                        year = int(year)
                    except (ValueError, TypeError):
                        year = None
                norm = normalize_title(title)
                accept_norms = {norm} | _sc.aliases_for(norm)
                fresh, fresh_errs = find_torrents_by_title_multi(
                    accept_norms, target_year=year)
                if media_type == 'show' and not _sc.show_in_index(norm):
                    # Not a show the last scan knows — nothing to vouch for.
                    deletable = []
                    kept = [dict(m, kept_reason=_SHOW_NOT_INDEXED_REASON) for m in fresh]
                elif media_type == 'show':
                    unsafe = _sc.debrid_only_episodes(norm)
                    deletable, kept = filter_safe_torrent_deletes(fresh, unsafe)
                    if deletable:
                        deletable, uncovered = _sc.split_uncovered_releases(norm, deletable)
                        kept += uncovered
                else:
                    problem = _sc.movie_local_copy_problem(norm, year)
                    if problem is None:
                        deletable, kept = _sc.split_film_releases(fresh)
                    else:
                        # A movie is one file: with no real local copy of it,
                        # every matching torrent may be its only copy.
                        deletable = []
                        kept = [dict(m, kept_reason=_movie_kept_reason(problem))
                                for m in fresh]
                allowed = {(m['service'], str(m['id'])) for m in deletable}
                kept_by_key = {(m['service'], str(m['id'])): m for m in kept}
                verified = []
                for it in norm_items:
                    key = (it['service'], it['id'])
                    if key in allowed:
                        verified.append(it)
                    elif key in kept_by_key:
                        skipped.append({'id': it['id'], 'service': it['service'],
                                        'reason': kept_by_key[key]['kept_reason']})
                    elif it['service'] in fresh_errs:
                        # A transient provider outage during the fresh
                        # re-listing must not be conflated with "this id
                        # doesn't exist" — both refuse the delete (fail
                        # closed), but the reason should point at the
                        # outage so a retry is the obvious next step.
                        skipped.append({'id': it['id'], 'service': it['service'],
                                        'reason': f'provider {it["service"]} could not '
                                                  'be queried — refused (fail closed)'})
                    else:
                        skipped.append({'id': it['id'], 'service': it['service'],
                                        'reason': 'not found in a fresh provider '
                                                  'listing — refused (fail closed)'})
                norm_items = verified
                if not norm_items:
                    if fresh_errs and not kept:
                        message = ('No torrents deleted — ' + ', '.join(sorted(fresh_errs))
                                   + ' could not be queried; try again once it answers.')
                    elif not kept:
                        message = ('No torrents deleted — none of them is in a fresh '
                                   'listing for this title.')
                    elif media_type == 'movie':
                        message = ('No torrents deleted for this movie: '
                                   + kept[0]['kept_reason'] + '.')
                    else:
                        message = ('No torrents deleted — each may hold the only copy of '
                                   'something: ' + kept[0]['kept_reason'] + '.')
                    self._send_json_response(200, json.dumps({
                        'status': 'skipped', 'deleted': 0, 'skipped': skipped,
                        'message': message,
                    }))
                    return
                deleted, failed = delete_torrents_multi(norm_items)

                if deleted > 0:
                    _emit_source_switch(
                        title or 'Debrid torrents', 'debrid', 'local', deleted,
                        media_type or 'show',
                        f"Removed {deleted} debrid torrent(s) via Library UI")

                # Trigger library refresh — Zurg auto-detects torrent deletion
                # within its check_for_changes_every_secs cycle (typically 10s),
                # then rclone mount updates after RCLONE_DIR_CACHE_TIME expires.
                # Isolated from the delete result: a refresh failure must never
                # turn an already-completed deletion into a 500 the user reads
                # as failure (and then re-attempts).
                try:
                    from utils.library import get_scanner
                    scanner = get_scanner()
                    if scanner:
                        scanner.refresh()
                except Exception:
                    logger.warning(
                        "[remove-debrid/confirm] library refresh after delete failed",
                        exc_info=True)

                if deleted > 0 and failed:
                    status = 'partial'
                elif deleted > 0:
                    status = 'removed'
                else:
                    status = 'error'

                result = {
                    'status': status,
                    'deleted': deleted,
                    'message': f'Removed {deleted} torrent(s)',
                }
                if title:
                    result['title'] = title
                if failed:
                    result['failed'] = failed
                    result['message'] += f' ({len(failed)} failed)'
                if skipped:
                    result['skipped'] = skipped
                    result['message'] += f' ({len(skipped)} kept — may hold an only copy)'

                status_code = 200 if deleted > 0 else 400
                self._send_json_response(status_code, json.dumps(result))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[remove-debrid/confirm] Unexpected error")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
            return

        if self.path == '/api/library/delete':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                title = values.get('title', '').strip()
                media_type = values.get('type', '').strip()
                if not title or media_type not in ('movie', 'show'):
                    self._send_json_response(400, json.dumps({'error': 'title and type (movie/show) required'}))
                    return
                tmdb_id = values.get('tmdb_id')
                if tmdb_id is not None:
                    try:
                        tmdb_id = int(tmdb_id)
                    except (ValueError, TypeError):
                        tmdb_id = None

                from utils.arr_client import get_download_service
                client, service_name = get_download_service(media_type)
                if client is None or service_name not in ('sonarr', 'radarr'):
                    self._send_json_response(400, json.dumps({
                        'error': f'Delete requires {"Sonarr" if media_type == "show" else "Radarr"} — configure it in Settings'
                    }))
                    return

                if media_type == 'show' and service_name == 'sonarr':
                    result = client.delete_series(title, tmdb_id=tmdb_id)
                elif media_type == 'movie' and service_name == 'radarr':
                    result = client.delete_movie(title, tmdb_id=tmdb_id)
                else:
                    self._send_json_response(400, json.dumps({
                        'error': f'Cannot delete {media_type} via {service_name}'
                    }))
                    return

                if result.get('status') == 'deleted':
                    # --- Cleanup Zurgarr artifacts for the deleted title ---
                    from utils.library import normalize_title, remove_title_symlinks
                    norm = normalize_title(title)
                    cleanup = {}

                    # Parse optional year for year-aware matching
                    year = values.get('year')
                    if year is not None:
                        try:
                            year = int(year)
                        except (ValueError, TypeError):
                            year = None

                    # 1. Remove debrid torrents (opt-out via delete_debrid=false)
                    delete_debrid = values.get('delete_debrid', True)
                    if str(delete_debrid).lower() in ('true', '1', 'yes'):
                        try:
                            from utils.debrid_client import get_debrid_client
                            from utils.library import get_scanner
                            dclient, dservice = get_debrid_client()
                            if dclient:
                                _sc = get_scanner()
                                accept_norms = {norm} | (_sc.aliases_for(norm) if _sc else set())
                                matches = dclient.find_torrents_by_title(accept_norms, target_year=year)
                                if media_type == 'movie':
                                    from utils.debrid_client import split_film_packs
                                    matches, packs = (
                                        _sc.split_film_releases(matches, dservice, strict=False)
                                        if _sc else split_film_packs(matches))
                                    if packs:
                                        cleanup['debrid_packs_kept'] = len(packs)
                                        logger.info(f"[delete] Kept {len(packs)} pack(s) of several "
                                                    f"films that match '{title}'")
                                deleted_count = 0
                                for m in matches:
                                    if dclient.delete_torrent(str(m['id'])):
                                        deleted_count += 1
                                if deleted_count:
                                    cleanup['debrid_torrents_removed'] = deleted_count
                                    logger.info(f"[delete] Removed {deleted_count} debrid torrent(s) for '{title}'")
                        except Exception as e:
                            logger.warning(f"[delete] Debrid cleanup failed for '{title}': {e}")
                            cleanup['debrid_error'] = str(e)

                    # 2. Remove local library symlinks
                    try:
                        removed_dirs = remove_title_symlinks(title, media_type, year=year)
                        if removed_dirs:
                            cleanup['symlinks_removed'] = len(removed_dirs)
                    except Exception as e:
                        logger.warning(f"[delete] Symlink cleanup failed for '{title}': {e}")

                    # 3. Clean up preferences and pending state.  Sweep
                    # aliases too — entries saved under the parsed-folder
                    # norm before a canonical-title rename would otherwise
                    # linger and resurface as ghost prefs/pending state.
                    try:
                        from utils.library_prefs import remove_preference, clear_pending
                        from utils.library import get_scanner
                        _sc = get_scanner()
                        norms_to_purge = {norm} | (_sc.aliases_for(norm) if _sc else set())
                        for n in norms_to_purge:
                            remove_preference(n)
                            clear_pending(n)
                    except Exception as e:
                        logger.warning(f"[delete] Prefs/pending cleanup failed for '{title}': {e}")

                    # 4. Remove TMDB cache entries (canonical + parsed aliases)
                    try:
                        from utils.tmdb import remove_cached_entry
                        for n in norms_to_purge:
                            remove_cached_entry(n, media_type, year=year)
                    except Exception as e:
                        logger.warning(f"[delete] TMDB cache cleanup failed for '{title}': {e}")

                    # 5. Refresh library scanner (after all cleanup)
                    try:
                        from utils.library import get_scanner
                        scanner = get_scanner()
                        if scanner:
                            scanner.refresh()
                    except Exception as e:
                        logger.warning(f"[delete] Scanner refresh failed: {e}")

                    try:
                        from utils import history as _hist
                        _hist.log_event('arr_deleted', title, source='library',
                                        detail=f'Deleted from {service_name}',
                                        meta={'cause': 'arr_deleted_user',
                                              'arr_service': service_name,
                                              'reason': 'user_request'})
                    except Exception:
                        pass
                    try:
                        from utils.notifications import notify
                        notify('arr_deleted', f'Deleted: {title}',
                               f'{title} deleted from {service_name.capitalize()} '
                               f'via Library UI (files, debrid torrents, and '
                               f'symlinks cleaned up)',
                               level='warning')
                    except Exception:
                        pass
                    if cleanup:
                        result['cleanup'] = cleanup
                    self._send_json_response(200, json.dumps(result))
                else:
                    self._send_json_response(400, json.dumps(result))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[delete] Unexpected error")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
            return

        if self.path == '/api/settings/env':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 1_000_000:  # 1MB max
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return

                from utils.settings_api import write_env_values
                result = write_env_values(values)
                self._send_json_response(200, json.dumps(result))

                if result.get('status') == 'saved':
                    self.status_data_ref.add_event(
                        'settings', 'Environment settings saved via web UI'
                    )
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception as e:
                self._send_json_response(500, json.dumps({'error': str(e)}))
            return

        if self.path == '/api/settings/validate':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 1_000_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return

                from utils.settings_api import validate_env_values
                result = validate_env_values(values)
                self._send_json_response(200, json.dumps(result))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception as e:
                self._send_json_response(500, json.dumps({'error': str(e)}))
            return

        if self.path == '/api/settings/plex-debrid':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 5_000_000:  # 5MB max (settings.json can be large)
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return

                from utils.settings_api import write_plex_debrid_values
                result = write_plex_debrid_values(values)
                self._send_json_response(200, json.dumps(result))

                if result.get('status') == 'saved':
                    self.status_data_ref.add_event(
                        'settings', 'plex_debrid settings saved via web UI'
                    )
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception as e:
                self._send_json_response(500, json.dumps({'error': str(e)}))
            return

        if self.path == '/api/settings/restore':
            # Restore from an uploaded backup archive (raw application/gzip body).
            try:
                from utils import backup as _backup
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length <= 0:
                    self._send_json_response(400, json.dumps({'error': 'Empty request body'}))
                    return
                if content_length > _backup.MAX_ARCHIVE_BYTES:
                    self._send_json_response(413, json.dumps({
                        'error': f'Archive exceeds size cap ({content_length} > {_backup.MAX_ARCHIVE_BYTES})'
                    }))
                    return
                # Content-Type check: reject obviously-wrong uploads up front
                # rather than relying on the tar/gz parser to fail mid-stream.
                # Accept application/gzip (what the UI sends) and the common
                # generic octet-stream; tolerate absent header for curl users.
                ctype = (self.headers.get('Content-Type') or '').lower().split(';')[0].strip()
                if ctype and ctype not in ('application/gzip', 'application/x-gzip',
                                            'application/octet-stream'):
                    self._send_json_response(415, json.dumps({
                        'error': f'Unsupported Content-Type: {ctype!r}. '
                                 'Expected application/gzip.'
                    }))
                    return
                body = self.rfile.read(content_length)
                try:
                    result = _backup.restore_from_blob(body)
                except _backup.RestoreError as e:
                    self._send_json_response(400, json.dumps({
                        'status': 'error', 'error': str(e)
                    }))
                    return
                self._send_json_response(200, json.dumps(result))
                self.status_data_ref.add_event(
                    'settings',
                    f'Config restored from uploaded backup ({len(result.get("restored", []))} files)'
                )
            except Exception as e:
                logger.exception("[backup] restore_from_blob failed")
                self._send_json_response(500, json.dumps({'error': str(e)}))
            return

        if self.path.startswith('/api/settings/restore/'):
            # Restore from a saved backup under /config/backups/.
            try:
                bare_path = urlparse(self.path).path
                filename = url_unquote(bare_path[len('/api/settings/restore/'):])
                from utils import backup as _backup
                backup_dir = os.environ.get('CONFIG_BACKUP_DIR', _backup.DEFAULT_BACKUP_DIR)
                try:
                    result = _backup.restore_from_saved(filename, backup_dir=backup_dir)
                except _backup.RestoreError as e:
                    self._send_json_response(400, json.dumps({
                        'status': 'error', 'error': str(e)
                    }))
                    return
                self._send_json_response(200, json.dumps(result))
                self.status_data_ref.add_event(
                    'settings',
                    f'Config restored from saved backup {filename}'
                )
            except Exception as e:
                logger.exception("[backup] restore_from_saved failed")
                self._send_json_response(500, json.dumps({'error': str(e)}))
            return

        if self.path == '/api/settings/oauth/start':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(413, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                data = json.loads(body.decode('utf-8'))
                service = data.get('service', '')

                from utils.settings_api import oauth_start
                result = oauth_start(service)
                self._send_json_response(200, json.dumps(result))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception as e:
                self._send_json_response(500, json.dumps({'error': str(e)}))
            return

        if self.path == '/api/settings/oauth/poll':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(413, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                data = json.loads(body.decode('utf-8'))
                service = data.get('service', '')
                device_code = data.get('device_code', '')

                from utils.settings_api import oauth_poll
                result = oauth_poll(service, device_code)
                self._send_json_response(200, json.dumps(result))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception as e:
                self._send_json_response(500, json.dumps({'error': str(e)}))
            return

        if self.path == '/api/settings/reset/plex-debrid':
            try:
                from utils.settings_api import get_plex_debrid_defaults
                defaults = get_plex_debrid_defaults()
                self._send_json_response(200, json.dumps(defaults))
            except Exception as e:
                self._send_json_response(500, json.dumps({'error': str(e)}))
            return

        if self.path == '/api/settings/reset/env':
            try:
                from utils.settings_api import get_env_defaults
                defaults = get_env_defaults()
                self._send_json_response(200, json.dumps(defaults))
            except Exception as e:
                self._send_json_response(500, json.dumps({'error': str(e)}))
            return

        if self.path.startswith('/api/tasks/') and self.path.endswith('/run'):
            # POST /api/tasks/{name}/run — trigger a task manually
            task_name = self.path[len('/api/tasks/'):-len('/run')]
            if task_name:
                from utils.task_scheduler import scheduler
                task_status = scheduler.get_task(task_name)
                if task_status is None:
                    self._send_json_response(404, json.dumps({
                        'error': f'Unknown task: {task_name}'
                    }))
                elif task_status.get('running'):
                    self._send_json_response(409, json.dumps({
                        'error': f'Task {task_name} is already running'
                    }))
                else:
                    scheduler.run_now(task_name)
                    self._send_json_response(200, json.dumps({
                        'status': 'started', 'task': task_name
                    }))
                    self.status_data_ref.add_event(
                        'admin', f'Manual run triggered for task: {task_name}'
                    )
            else:
                self._send_json_response(400, json.dumps({'error': 'Invalid task path'}))
            return

        if self.path.startswith('/api/restart/'):
            service = self.path.split('/')[-1]
            allowed = {'zurg', 'rclone', 'plex_debrid'}
            if service not in allowed:
                self._send_json_response(400, json.dumps({
                    'error': f'Unknown service: {service}. Must be one of: {", ".join(sorted(allowed))}'
                }))
                return

            try:
                from utils.processes import restart_service
                threading.Thread(
                    target=restart_service,
                    args=(service,),
                    daemon=True
                ).start()
                self._send_json_response(200, json.dumps({
                    'status': 'restarting', 'service': service
                }))
                self.status_data_ref.add_event(
                    'admin', f'Manual restart triggered for {service}'
                )
            except Exception as e:
                self._send_json_response(500, json.dumps({'error': str(e)}))
        elif self.path == '/api/blocklist':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
            except (json.JSONDecodeError, ValueError):
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
                return
            info_hash = (values.get('info_hash') or '').strip()
            title = (values.get('title') or '').strip()
            reason = (values.get('reason') or '').strip()
            if not info_hash and not title:
                self._send_json_response(400, json.dumps({'error': 'info_hash or title required'}))
                return
            # If no info_hash provided, use a prefixed hash of the title as a synthetic key.
            # The TITLE: prefix prevents collision with real BitTorrent SHA1 info hashes.
            if not info_hash:
                import hashlib
                info_hash = 'TITLE:' + hashlib.sha1(title.encode('utf-8')).hexdigest().upper()
            from utils import blocklist as blocklist_mod
            entry_id = blocklist_mod.add(info_hash, title, reason=reason, source='manual')
            if entry_id:
                # A manual block changes the Stuck tab's annotations — drop
                # its 60s cache so the follow-up reload reflects it.
                try:
                    from utils import stuck as _stuck
                    _stuck.invalidate_cache()
                except Exception:
                    pass
                self._send_json_response(200, json.dumps({'status': 'added', 'id': entry_id}))
            else:
                self._send_json_response(500, json.dumps({'error': 'Failed to add entry'}))
        elif self.path == '/api/stuck/retry':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                key = (values.get('key') or '').strip()
                title = (values.get('title') or '').strip()
                imdb_id = (values.get('imdb_id') or '').strip()
                if not key:
                    self._send_json_response(400, json.dumps({'error': 'key required'}))
                    return
                if len(key) > 512 or len(title) > 512:
                    self._send_json_response(400, json.dumps({'error': 'key/title too long'}))
                    return
                if imdb_id:
                    import re as _re
                    if not _re.match(r'^tt\d{7,8}$', imdb_id):
                        self._send_json_response(400, json.dumps({'error': 'imdb_id must be tt followed by 7-8 digits'}))
                        return
                from utils import stuck
                cleared = stuck.clear_retry_state(key, title=title or None,
                                                  imdb_id=imdb_id or None)
                self._send_json_response(200, json.dumps({'status': 'cleared', **cleared}))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[stuck] retry failed")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
        elif self.path == '/api/setup-check/dismiss':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 10_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                values = json.loads(self.rfile.read(content_length).decode('utf-8'))
                fid = values.get('id') if isinstance(values, dict) else None
                fid = fid.strip() if isinstance(fid, str) else ''
                if not fid or len(fid) > 200:
                    self._send_json_response(400, json.dumps({'error': 'id required'}))
                    return
                from utils import setup_check
                if not setup_check.dismiss(fid):
                    self._send_json_response(400, json.dumps({'error': 'Only current recommendations can be dismissed'}))
                    return
                self._send_json_response(200, json.dumps({'status': 'dismissed'}))
            except (ValueError, UnicodeDecodeError):
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
        elif self.path == '/api/stuck/dismiss':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                key = (values.get('key') or '').strip()
                if not key:
                    self._send_json_response(400, json.dumps({'error': 'key required'}))
                    return
                if len(key) > 512:
                    self._send_json_response(400, json.dumps({'error': 'key too long'}))
                    return
                from utils import stuck
                stuck.dismiss(key)
                self._send_json_response(200, json.dumps({'status': 'dismissed'}))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[stuck] dismiss failed")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
        elif self.path == '/api/stuck/undismiss':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                key = (values.get('key') or '').strip()
                if not key:
                    self._send_json_response(400, json.dumps({'error': 'key required'}))
                    return
                if len(key) > 512:
                    self._send_json_response(400, json.dumps({'error': 'key too long'}))
                    return
                from utils import stuck
                stuck.undismiss(key)
                self._send_json_response(200, json.dumps({'status': 'undismissed'}))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[stuck] undismiss failed")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
        elif self.path == '/api/search':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                imdb_id = (values.get('imdb_id') or '').strip()
                media_type = (values.get('type') or 'movie').strip()
                season = values.get('season')
                episode = values.get('episode')
                if not imdb_id:
                    self._send_json_response(400, json.dumps({'error': 'imdb_id required'}))
                    return
                import re as _re
                if not _re.match(r'^tt\d{7,8}$', imdb_id):
                    self._send_json_response(400, json.dumps({'error': 'imdb_id must be tt followed by 7-8 digits'}))
                    return
                if media_type not in ('movie', 'series'):
                    self._send_json_response(400, json.dumps({'error': 'type must be "movie" or "series"'}))
                    return
                if season is not None:
                    try:
                        season = int(season)
                        if season < 0 or season > 1000:
                            self._send_json_response(400, json.dumps({'error': 'season out of range'}))
                            return
                    except (ValueError, TypeError):
                        self._send_json_response(400, json.dumps({'error': 'season must be integer'}))
                        return
                if episode is not None:
                    try:
                        episode = int(episode)
                        if episode < 0 or episode > 10000:
                            self._send_json_response(400, json.dumps({'error': 'episode out of range'}))
                            return
                    except (ValueError, TypeError):
                        self._send_json_response(400, json.dumps({'error': 'episode must be integer'}))
                        return
                # Optional title/year feed the text-keyed Prowlarr merge
                # leg inside search_torrents; absent, search stays
                # Torrentio-only (imdb-keyed) exactly as before.
                title = values.get('title')
                if title is not None:
                    if not isinstance(title, str) or len(title) > 300:
                        self._send_json_response(400, json.dumps({'error': 'title must be a string of at most 300 chars'}))
                        return
                    title = title.strip() or None
                year = values.get('year')
                if year is not None:
                    try:
                        year = int(year)
                        if year < 1850 or year > 2100:
                            self._send_json_response(400, json.dumps({'error': 'year out of range'}))
                            return
                    except (ValueError, TypeError):
                        self._send_json_response(400, json.dumps({'error': 'year must be integer'}))
                        return
                from utils.search import search_torrents, list_configured_services
                results = search_torrents(imdb_id, media_type, season, episode,
                                          annotate_cache=True,
                                          cache_service='auto_probe',
                                          title=title, year=year)
                self._send_json_response(200, json.dumps({
                    'results': results,
                    'providers': list_configured_services(),
                }))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[search] Unexpected error")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
        elif self.path == '/api/search/add':
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                if content_length > 100_000:
                    self._send_json_response(400, json.dumps({'error': 'Request body too large'}))
                    return
                body = self.rfile.read(content_length)
                values = json.loads(body.decode('utf-8'))
                if not isinstance(values, dict):
                    self._send_json_response(400, json.dumps({'error': 'Expected JSON object'}))
                    return
                # Reject non-string fields explicitly so {"media_title": 123}
                # returns a clean 400 instead of a 500 from .strip()
                # AttributeError caught by the bare-Exception fallthrough.
                for _f in ('info_hash', 'title', 'media_title', 'episode', 'service'):
                    if _f in values and values[_f] is not None and not isinstance(values[_f], str):
                        self._send_json_response(400, json.dumps({'error': f'{_f} must be a string'}))
                        return
                info_hash = (values.get('info_hash') or '').strip()
                title = (values.get('title') or '').strip()[:500]
                media_title = (values.get('media_title') or '').strip()[:500] or None
                episode = (values.get('episode') or '').strip()[:16] or None
                service = (values.get('service') or '').strip()[:64] or None
                if service is not None:
                    from utils.search import is_service_configured
                    if not is_service_configured(service):
                        self._send_json_response(400, json.dumps(
                            {'error': f'service {service!r} is not configured'}))
                        return
                # Episode tag is server-trusted as 'SxxEyy' shape — clients
                # may post any string; reject anything that isn't the shape
                # we expect rather than letting garbage land in history.jsonl
                # and the per-show Activity feed.
                if episode is not None and not _EPISODE_TAG_RE.match(episode):
                    self._send_json_response(400, json.dumps({'error': 'episode must match SxxEyy'}))
                    return
                if not info_hash:
                    self._send_json_response(400, json.dumps({'error': 'info_hash required'}))
                    return
                if not _INFO_HASH_RE.match(info_hash):
                    self._send_json_response(400, json.dumps(
                        {'error': 'info_hash must be a 40-character hex string'}))
                    return
                from utils.search import add_to_debrid
                result = add_to_debrid(info_hash, title=title,
                                       media_title=media_title,
                                       episode=episode,
                                       service=service)
                status_code = 200 if result.get('success') else 400
                self._send_json_response(status_code, json.dumps(result))
            except json.JSONDecodeError:
                self._send_json_response(400, json.dumps({'error': 'Invalid JSON'}))
            except Exception:
                logger.exception("[search/add] Unexpected error")
                self._send_json_response(500, json.dumps({'error': 'Internal server error'}))
        else:
            self.send_response(404)
            self.end_headers()

    def do_DELETE(self):
        if not self._origin_allowed():
            self._reject_cross_origin()
            return

        if not self.auth_credentials:
            self._send_json_response(403, json.dumps({
                'error': 'This endpoint requires STATUS_UI_AUTH to be configured'
            }))
            return
        if not self._check_auth():
            return
        if self.path == '/api/history':
            from utils import history as history_mod
            history_mod.clear()
            self._send_json_response(200, json.dumps({'status': 'cleared'}))
        elif self.path == '/api/blocklist':
            confirm = self.headers.get('X-Confirm-Clear', '')
            if confirm != 'true':
                self._send_json_response(400, json.dumps({
                    'error': 'Set X-Confirm-Clear: true header to confirm'
                }))
                return
            from utils import blocklist as blocklist_mod
            blocklist_mod.clear()
            self._send_json_response(200, json.dumps({'status': 'cleared'}))
        elif self.path.startswith('/api/blocklist/'):
            entry_id = self.path[len('/api/blocklist/'):]
            if not entry_id:
                self._send_json_response(400, json.dumps({'error': 'Entry ID required'}))
                return
            from utils import blocklist as blocklist_mod
            if blocklist_mod.remove(entry_id):
                self._send_json_response(200, json.dumps({'status': 'removed'}))
            else:
                self._send_json_response(404, json.dumps({'error': 'Entry not found'}))
        elif self.path.startswith('/api/settings/backup/'):
            # Strip query string defensively so a future regex loosening
            # can't let ``?foo=bar`` slip into the filename.
            bare_path = urlparse(self.path).path
            filename = url_unquote(bare_path[len('/api/settings/backup/'):])
            try:
                from utils import backup as _backup
                backup_dir = os.environ.get('CONFIG_BACKUP_DIR', _backup.DEFAULT_BACKUP_DIR)
                try:
                    _backup.delete_backup(filename, backup_dir=backup_dir)
                except _backup.RestoreError as e:
                    status = 404 if 'not found' in str(e).lower() else 400
                    self._send_json_response(status, json.dumps({'error': str(e)}))
                    return
            except Exception as e:
                logger.exception("[backup] delete archive failed")
                self._send_json_response(500, json.dumps({'error': str(e)}))
                return
            self._send_json_response(200, json.dumps({'status': 'deleted', 'name': filename}))
        elif self.path.startswith('/api/settings/snapshot/'):
            bare_path = urlparse(self.path).path
            dirname = url_unquote(bare_path[len('/api/settings/snapshot/'):])
            try:
                from utils import backup as _backup
                backup_dir = os.environ.get('CONFIG_BACKUP_DIR', _backup.DEFAULT_BACKUP_DIR)
                try:
                    _backup.delete_snapshot(dirname, backup_dir=backup_dir)
                except _backup.RestoreError as e:
                    status = 404 if 'not found' in str(e).lower() else 400
                    self._send_json_response(status, json.dumps({'error': str(e)}))
                    return
            except Exception as e:
                logger.exception("[backup] delete snapshot failed")
                self._send_json_response(500, json.dumps({'error': str(e)}))
                return
            self._send_json_response(200, json.dumps({'status': 'deleted', 'name': dirname}))
        else:
            self.send_response(404)
            self.end_headers()

    def _send_auth_required(self):
        self.send_response(401)
        self.send_header('WWW-Authenticate', 'Basic realm="Zurgarr"')
        self.end_headers()

    def _accepts_gzip(self):
        """Check if the client accepts gzip encoding."""
        accept = self.headers.get('Accept-Encoding', '')
        return 'gzip' in accept

    def _gzip_body(self, body):
        """Compress body with gzip, using cache for repeated content."""
        content_hash = hashlib.md5(body, usedforsecurity=False).hexdigest()
        with _gzip_cache_lock:
            cached = _gzip_cache.get(content_hash)
            if cached is not None:
                return cached
        compressed = gzip_mod.compress(body, compresslevel=6)
        with _gzip_cache_lock:
            # Re-check: another thread may have inserted while we compressed
            if content_hash in _gzip_cache:
                return _gzip_cache[content_hash]
            if len(_gzip_cache) >= _GZIP_CACHE_MAX:
                try:
                    del _gzip_cache[next(iter(_gzip_cache))]
                except StopIteration:
                    pass
            _gzip_cache[content_hash] = compressed
        return compressed

    def _send_html_response(self, html_bytes):
        """Send an HTML response with gzip compression, ETag, and cache headers."""
        etag = '"' + hashlib.md5(html_bytes, usedforsecurity=False).hexdigest() + '"'

        # Check If-None-Match for 304
        if_none_match = self.headers.get('If-None-Match', '')
        if etag in [t.strip() for t in if_none_match.split(',')] or if_none_match == '*':
            self.send_response(304)
            self.send_header('ETag', etag)
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Vary', 'Accept-Encoding')
            self.end_headers()
            return

        body = html_bytes
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('ETag', etag)
        self.send_header('Cache-Control', 'no-cache')

        if self._accepts_gzip() and len(body) >= _GZIP_MIN_SIZE:
            body = self._gzip_body(body)
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')

        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json_response(self, code, data):
        """Send a JSON response with gzip compression and cache headers."""
        body = data.encode() if isinstance(data, str) else data
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')

        if self._accepts_gzip() and len(body) >= _GZIP_MIN_SIZE:
            # Compress inline — don't pollute the cache with one-off JSON
            body = gzip_mod.compress(body, compresslevel=6)
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')

        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _origin_allowed(self):
        """Reject browser-initiated cross-site state changes (CSRF).
        Basic auth is attached automatically by browsers, and a
        text/plain form submission parses as JSON — so Origin (falling
        back to Referer) must match Host (or X-Forwarded-Host, for
        proxies that don't rewrite Host) or be explicitly allow-listed
        via STATUS_UI_TRUSTED_ORIGINS (reverse-proxy deployments).
        Requests with neither header (curl, scripts) are allowed.
        Comparison is case-insensitive on both sides — Host header
        casing varies, and STATUS_UI_TRUSTED_ORIGINS may be entered
        with mixed case.

        Both urlparse calls are wrapped: Origin/Referer are
        attacker-controlled and unbalanced brackets (e.g. 'http://[')
        raise ValueError. An unparseable Referer is treated like an
        absent one (fail open, matching the no-header case — browsers
        never send a malformed Referer, so this only affects
        non-browser callers). An unparseable Origin fails closed —
        a browser always sends a well-formed Origin, so a malformed
        one is never a legitimate same-origin request."""
        origin = self.headers.get('Origin')
        if origin is None:
            ref = self.headers.get('Referer')
            if not ref:
                return True
            try:
                p = urlparse(ref)
            except ValueError:
                return True
            if not p.scheme or not p.netloc:
                return True
            origin = f'{p.scheme}://{p.netloc}'
        origin = origin.rstrip('/').lower()
        if origin == 'null':
            return False
        if origin in {o.lower() for o in self.trusted_origins}:
            return True
        try:
            origin_netloc = urlparse(origin).netloc
        except ValueError:
            return False
        host = self.headers.get('Host', '').lower()
        if host and origin_netloc == host:
            return True
        fwd_host = self.headers.get('X-Forwarded-Host', '')
        if fwd_host:
            fwd_host = fwd_host.split(',')[0].strip().lower()
        return bool(fwd_host) and origin_netloc == fwd_host

    def _reject_cross_origin(self):
        self._send_json_response(403, json.dumps({
            'error': 'cross-origin request rejected. If the dashboard is '
                     'served behind a reverse proxy or a different hostname, '
                     'add its public origin (e.g. https://zurgarr.example.com) '
                     'to STATUS_UI_TRUSTED_ORIGINS.'
        }))

    def _is_authenticated(self):
        """Return True if the request passes Basic auth or auth is not
        configured. Pure check — sends no response. Callers decide how to
        handle failure (401 for challenges, 403 for the auth probe)."""
        creds = self.auth_credentials  # snapshot to survive SIGHUP reload
        if not creds:
            return True
        auth_header = self.headers.get('Authorization', '')
        if not auth_header.startswith('Basic '):
            return False
        raw = auth_header[6:]
        if len(raw) > 256:
            return False
        try:
            decoded = base64.b64decode(raw, validate=True).decode('utf-8')
        except (ValueError, UnicodeDecodeError):
            return False
        return hmac.compare_digest(decoded.encode(), creds.encode())

    def _check_auth(self):
        """Verify basic auth credentials. Returns True if valid, sends 401 if not."""
        if self._is_authenticated():
            return True
        self._send_auth_required()
        return False

    def log_message(self, format, *args):
        pass  # Suppress default request logging


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

def setup():
    """Start the status web UI server if enabled."""
    enabled = os.environ.get('STATUS_UI_ENABLED', 'false').lower() == 'true'
    if not enabled:
        return

    try:
        port = int(os.environ.get('STATUS_UI_PORT', '8080'))
        if not (1 <= port <= 65535):
            raise ValueError("port out of range")
    except ValueError:
        logger.error("Invalid STATUS_UI_PORT, defaulting to 8080")
        port = 8080
    auth = os.environ.get('STATUS_UI_AUTH')

    StatusHandler.status_data_ref = status_data
    StatusHandler.auth_credentials = auth if auth and ':' in auth else None
    trusted = os.environ.get('STATUS_UI_TRUSTED_ORIGINS', '')
    StatusHandler.trusted_origins = frozenset(
        o.strip().rstrip('/').lower() for o in trusted.split(',') if o.strip())

    # Initialize library scanner
    try:
        from utils import library as library_mod
        library_mod.setup()
    except Exception as e:
        logger.error(f"Failed to initialize library scanner: {e}")

    server = http.server.ThreadingHTTPServer(('0.0.0.0', port), StatusHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info(f"Status UI started on port {port}")

    status_data.add_event('status_ui', f'Dashboard available on port {port}')
