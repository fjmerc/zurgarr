"""API clients for Sonarr, Radarr, and Overseerr.

Delegates media acquisition from the Library "Download" button to the
user's media management stack.  All HTTP calls use urllib (no new deps).

Service priority:
  - TV shows:  Sonarr > Overseerr
  - Movies:    Radarr > Overseerr
  Sonarr/Radarr are preferred because the Download button targets content
  already visible in Plex (via debrid).  Overseerr rejects requests for
  media it considers "available," so it only works as a fallback for
  content not yet in the library.
"""

import datetime
import http.client
import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from base import load_secret_or_env
from utils.logger import get_logger

logger = get_logger()

try:
    from utils import history as _history
except ImportError:
    _history = None

_TIMEOUT = 15  # seconds — Arr APIs can be slow on large libraries
_RELEASE_TIMEOUT = 120  # seconds — interactive search queries all indexers synchronously
_NOT_FOUND = object()  # sentinel for "looked up, not found" in tag cache
_tag_creation_lock = threading.Lock()  # prevents duplicate tags from concurrent requests

# Search causes that repeat on a schedule: their search events carry a
# per-target retry count ("retry #N" on the Activity page).
_RETRY_COUNTED_CAUSES = frozenset({
    'routing_audit_retry', 'stale_grab_retry', 'symlink_repair_research',
    'preference_enforce_search', 'gap_fill_search', 'incomplete_release_research',
})


def _airs_later(ep):
    """True when *ep* hasn't aired yet: its air time is still to come, or
    Sonarr lists none (same rule as ``search_missing_episodes``)."""
    try:
        aired = datetime.datetime.fromisoformat(str(ep.get('airDateUtc')).replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return True
    if aired.tzinfo is None:
        aired = aired.replace(tzinfo=datetime.timezone.utc)
    return aired > datetime.datetime.now(datetime.timezone.utc)


class ArrUnavailable(Exception):
    """A ``strict=True`` request got no answer from the arr (connection
    error, timeout, 5xx/408/429, cut-off or unparseable body — e.g. a proxy
    page while the arr restarts) — as opposed to an answer, which includes
    "nothing found" and other 4xx errors (a bad API key's 401 or a wrong
    path's 404 won't fix itself on a retry)."""


# A queue record still on its way in.  Blocked/failed/failing imports and
# "download client unavailable" leftovers don't count: they may never import.
# A warned, paused or queued item only counts for its first hour.
_QUEUE_ACTIVE_STATES = {'downloading', 'importPending', 'importing'}
_QUEUE_STUCK_STATUSES = {'failed', 'warning', 'downloadClientUnavailable'}
_QUEUE_STALLED_STATUSES = {'paused', 'queued'}
_QUEUE_GRACE_SECONDS = 3600


def _queue_active(record):
    """Whether a queue record is a download the arr will import soon."""
    state = record.get('trackedDownloadState')
    if state is not None and state not in _QUEUE_ACTIVE_STATES:
        return False
    if record.get('status') in _QUEUE_STUCK_STATUSES:
        return False
    health = record.get('trackedDownloadStatus')
    if health == 'error':
        return False
    if health == 'warning' or record.get('status') in _QUEUE_STALLED_STATUSES:
        age = _queue_age(record)
        return age is not None and age < _QUEUE_GRACE_SECONDS
    return True


def _queue_age(record):
    """Seconds since the record was added, or None when unknown."""
    try:
        added = datetime.datetime.fromisoformat(record['added'].replace('Z', '+00:00'))
        return (datetime.datetime.now(datetime.timezone.utc) - added).total_seconds()
    except (KeyError, AttributeError, TypeError, ValueError):
        return None


# HTTP statuses that say "ask again later" rather than "no"
_TRANSIENT_HTTP = (408, 429)


def _as_list(result, strict, service, what):
    """*result* if it is a list, else ``[]``.  With *strict* the request
    already raised for transient failures, so None is a 4xx answer (→ ``[]``)
    while an empty or non-list body from a list endpoint raises
    ArrUnavailable."""
    if isinstance(result, list):
        return result
    if strict and result is not None:
        raise ArrUnavailable(f"{service} gave no usable answer for {what}")
    return []


# Sonarr/Radarr rejection-reason substrings that the force-grab is designed
# to override (the feature's whole purpose is bypassing the cutoff when the
# user wants a debrid copy of a file they already have locally).  A release
# whose rejections are ALL in this family is still eligible; rejections for
# anything else (profile quality tier, custom format score, size floor,
# parse failure, etc.) disqualify the release.
_CUTOFF_REJECTION_SUBSTRINGS = (
    'meets quality cutoff',
    'equal or higher custom format score',
    'equal or higher preference',
)


def _is_number(v):
    """True for real numeric types (int/float), False for bool or non-numeric.

    `bool` subclasses `int` in Python, so `isinstance(True, int)` is True —
    exclude it explicitly so a `customFormatScore=True` from a buggy
    serializer doesn't sort as 1 above a legitimate score of 0.
    """
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _force_grab_eligible(release):
    """Return True if *release* should be considered by _grab_debrid_release.

    Non-rejected releases are always eligible.  Rejected releases are
    eligible only if every rejection reason is a string falling within
    the cutoff-met family — the force-grab's sole intended bypass.
    Rejections for profile violations (quality tier, custom format score,
    etc.) always disqualify.

    Note: the cutoff-met substrings are English only.  On a non-English
    Sonarr/Radarr instance, cutoff rejections won't match, and the feature
    degrades to "grab only non-rejected candidates" — still safe, just
    less permissive.  Configure `uiLanguage` to English on the arr or
    adjust the allowlist if this matters.
    """
    if not release.get('rejected'):
        return True
    reasons = release.get('rejections') or []
    if not reasons:
        logger.warning(
            f"[arr] Release marked rejected with no rejection reasons — "
            f"treating as ineligible: guid={release.get('guid')!r} "
            f"title={release.get('title')!r}"
        )
        return False
    return all(
        isinstance(reason, str)
        and any(sub in reason.lower() for sub in _CUTOFF_REJECTION_SUBSTRINGS)
        for reason in reasons
    )


def _force_grab_sort_key(release):
    """Sort key for force-grab candidates: highest customFormatScore, then seeders.

    Missing or non-numeric scores/seeders sort to the BOTTOM (via -inf/-1),
    not to zero — that prevents a release with an unknown score from
    outranking a release with a legitimately-negative score.  Booleans are
    rejected (bool is-a int in Python) to avoid False sorting as 0.
    """
    score = release.get('customFormatScore')
    if not _is_number(score):
        score = float('-inf')
    seeders = release.get('seeders')
    if not _is_number(seeders):
        seeders = -1
    return (score, seeders)


def _release_identifier(release):
    """Return the best stable identifier for dedup/logging, or None.

    Prefers guid → infoHash → title.  A release with none of these is
    undedupable and should be filtered out before push rather than
    pushed with a placeholder that collides on subsequent iterations.
    """
    return release.get('guid') or release.get('infoHash') or release.get('title') or None


def _log_val(v):
    """Format a release field for log output: number as-is, else '?'."""
    return v if _is_number(v) else '?'


# ---------------------------------------------------------------------------
# Quality-profile tier parsing (shared by Sonarr and Radarr — I5 parity)
# ---------------------------------------------------------------------------

# Per-profile cache TTL.  Profiles rarely change; paying an HTTP round trip
# on every compromise decision would be wasteful.  15 min matches the plan.
_PROFILE_CACHE_TTL_SECONDS = 15 * 60

# Fallback resolution-label parser when quality.resolution is missing or 0.
# Sonarr/Radarr quality names follow `<source>-<resolution>p` (`WEBDL-2160p`,
# `Bluray-1080p`, `HDTV-720p`, `WEBRip-480p`), so the resolution token is
# always at the end of the name.  Anchoring to end-of-string prevents a
# custom user-defined quality like `Mobile-480p-low` from being silently
# collapsed into the standard 480p tier (which would violate I1 — the
# profile is the ceiling, never invent a tier).  Anything outside the
# recognised tokens returns None and is dropped from the tier list.
_RESOLUTION_NAME_PATTERN = re.compile(r'(?:^|[^0-9])(2160|1080|720|576|480|360)p\Z', re.IGNORECASE)


def _resolution_label(quality):
    """Return a canonical resolution tier label ('2160p'/'1080p'/...) or None.

    Prefers the integer ``quality.resolution`` field (present since Sonarr v3
    and Radarr v4, values in pixels — 2160, 1080, 720, 576, 480, 360).  Falls
    back to parsing the quality name for older servers that don't populate
    ``resolution``.  Anything unrecognised returns None; the caller treats
    that as "drop this item" rather than assigning it to an arbitrary tier —
    this preserves Invariant I1 (the profile is the ceiling: never grab a
    tier we couldn't classify).
    """
    if not isinstance(quality, dict):
        return None
    res = quality.get('resolution')
    if _is_number(res) and res > 0:
        return f'{int(res)}p'
    name = quality.get('name')
    if not isinstance(name, str):
        return None
    m = _RESOLUTION_NAME_PATTERN.search(name)
    if m:
        return f'{m.group(1)}p'
    return None


def _iter_allowed_qualities(profile_items):
    """Yield (resolution_label, quality_name) pairs for every allowed quality.

    Handles both bare top-level items and groups:
      - Bare item: ``{'quality': {...}, 'allowed': true, 'items': []}``
      - Group:    ``{'name': 'HD-1080p', 'items': [...], 'allowed': true}``

    A disallowed top-level entry suppresses its entire subtree (matches
    Sonarr/Radarr UI semantics — unchecking a group hides every quality
    inside it even if their inner ``allowed`` flags are still ``true``).
    Inner items within an allowed group contribute only when their own
    ``allowed`` is ``true`` so partial-group selections are respected.
    """
    if not isinstance(profile_items, list):
        return
    for entry in profile_items:
        if not isinstance(entry, dict) or not entry.get('allowed'):
            continue
        inner_items = entry.get('items')
        if isinstance(inner_items, list) and inner_items:
            for inner in inner_items:
                if not isinstance(inner, dict) or not inner.get('allowed'):
                    continue
                q = inner.get('quality')
                label = _resolution_label(q)
                if label is not None:
                    yield label, (q or {}).get('name')
            continue
        q = entry.get('quality')
        label = _resolution_label(q)
        if label is not None:
            yield label, (q or {}).get('name')


# ---------------------------------------------------------------------------
# Misfiled blackhole imports — module state + helpers
# ---------------------------------------------------------------------------

# Grab history read back this far (the blackhole's folder -> hash map covers
# 7 days), a page of 1000 at a time, at most this many pages.
_GRAB_LOOKBACK = 8 * 86400
_GRAB_HISTORY_PAGE_SIZE = 1000
_GRAB_HISTORY_MAX_PAGES = 10
_IMPORT_HISTORY_PAGE_SIZE = 250
# How long to wait for an arr ManualImport command to finish.
_COMMAND_WAIT = 60
_COMMAND_POLL = 2
# A download whose checks keep failing (arr not answering, grab not found
# yet) is retried this many sweeps, then left alone.
_REDIRECT_MAX_ATTEMPTS = 4
# Downloads decided / warned about, as (kind, service, key) -> monotonic
# time; attempts as (service, key) -> count.  Module-level: the queue
# sweep builds fresh clients every run.
_REDIRECT_MEMO_TTL = 7 * 86400
_redirect_memo = {}
_redirect_attempts = {}   # (service, key) -> (count, monotonic time of last)
_redirect_memo_lock = threading.Lock()


def _memo_has(kind, service, key):
    with _redirect_memo_lock:
        now = time.monotonic()
        for k, t in list(_redirect_memo.items()):
            if now - t > _REDIRECT_MEMO_TTL:
                del _redirect_memo[k]
        for k, (_n, t) in list(_redirect_attempts.items()):
            if now - t > _REDIRECT_MEMO_TTL:
                del _redirect_attempts[k]
        return (kind, service, key) in _redirect_memo


def _memo_set(kind, service, key):
    with _redirect_memo_lock:
        _redirect_memo[(kind, service, key)] = time.monotonic()
        _redirect_attempts.pop((service, key), None)


def _redirect_failed_attempt(service, key):
    """Count a failed check of a download; after ``_REDIRECT_MAX_ATTEMPTS``
    it is decided (left alone)."""
    with _redirect_memo_lock:
        n = _redirect_attempts.get((service, key), (0, 0))[0] + 1
        _redirect_attempts[(service, key)] = (n, time.monotonic())
    if n >= _REDIRECT_MAX_ATTEMPTS:
        _memo_set('redirect', service, key)


def _path_parts(path):
    """Components of an arr-side path (POSIX or Windows)."""
    return [p for p in re.split(r'[\\/]', str(path or '')) if p]


def _path_basename(path):
    parts = _path_parts(path)
    return parts[-1] if parts else ''


def _norm_title(title):
    """Lower-case ASCII letters and digits only: "Dark.Matter" == "Dark
    Matter", "Shōgun" == "Shogun"."""
    folded = unicodedata.normalize('NFKD', str(title or '')).encode(
        'ascii', 'ignore').decode('ascii')
    return re.sub(r'[^0-9a-z]+', '', folded.lower())


_PAREN_YEAR_RE = re.compile(r'\s*\((?:19|20)\d{2}\)\s*$')


def _norm_ids(data):
    """Non-empty external ids of a record or grab: {('imdb', '4159076'), ...}."""
    out = set()
    for kind, key in (('imdb', 'imdbId'), ('tvdb', 'tvdbId'), ('tmdb', 'tmdbId')):
        v = str((data or {}).get(key) or '').strip().lower()
        if kind == 'imdb':
            v = v[2:] if v.startswith('tt') else v
        v = v.lstrip('0')
        if v:
            out.add((kind, v))
    return out


# ---------------------------------------------------------------------------
# Base HTTP helpers
# ---------------------------------------------------------------------------

class _ArrClientBase:
    """Shared HTTP plumbing for Arr-style APIs."""

    def __init__(self, url, api_key, service_name):
        self._base = url.rstrip('/') if url else ''
        self._api_key = api_key or ''
        self._name = service_name
        # profile_id -> (expiry_monotonic, profile_dict).  15-min TTL; see
        # get_quality_profile.  Successful fetches only — failed fetches are
        # not cached so a transient 5xx doesn't lock us out of a profile for
        # 15 minutes.
        self._profile_cache = {}
        self._profile_cache_lock = threading.Lock()
        self._list_cache = {}       # API path -> (expires, list), same TTL

    @property
    def configured(self):
        return bool(self._base and self._api_key)

    @property
    def base_url(self):
        """Public accessor for the arr's base URL.

        Used by callers that need a stable identifier for the instance
        (e.g. the compromise engine's ``arr_url_hash`` that disambiguates
        per-arr tier state in multi-instance setups).  Reaching into
        ``_base`` directly couples to the private layout; this property
        is the contract.
        """
        return self._base

    def _request(self, method, path, body=None, params=None, timeout=None, strict=False):
        """Make an HTTP request. Returns parsed JSON or None on error.

        *strict*: raise ArrUnavailable for transient failures (see
        ``ArrUnavailable``) instead of returning None; other 4xx still
        return None.
        """
        if not self.configured:
            return None

        url = self._base + path
        if params:
            url += '?' + urllib.parse.urlencode(params)

        headers = {
            'User-Agent': 'zurgarr/1.0',
            'Accept': 'application/json',
        }

        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        self._add_auth(req)

        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT if timeout is None else timeout) as resp:
                raw = resp.read(50 * 1024 * 1024)
                if not raw:
                    return {}
                return json.loads(raw.decode('utf-8'))
        except urllib.error.HTTPError as e:
            body_text = ''
            try:
                body_text = e.read(4096).decode('utf-8', errors='replace')
            except Exception as read_err:
                logger.debug(f"[{self._name}] Could not read error body: {read_err}")
            logger.error(f"[{self._name}] HTTP {e.code} for {method} {path}")
            if body_text:
                logger.debug(f"[{self._name}] Response body: {body_text[:200]}")
            if strict and (e.code >= 500 or e.code in _TRANSIENT_HTTP):
                raise ArrUnavailable(f"{self._name} HTTP {e.code} for {method} {path}") from e
            return None
        except (urllib.error.URLError, http.client.HTTPException, json.JSONDecodeError,
                OSError, ValueError) as e:
            # HTTPException: IncompleteRead/BadStatusLine when the arr
            # restarts mid-response (not OSError subclasses)
            logger.error(f"[{self._name}] Request failed for {method} {path}: {e}")
            if strict:
                raise ArrUnavailable(f"{self._name} request failed for {method} {path}: {e}") from e
            return None

    def _add_auth(self, req):
        """Add service-specific auth header. Override in subclasses."""
        raise NotImplementedError

    def _get(self, path, params=None, timeout=None, strict=False):
        return self._request('GET', path, params=params, timeout=timeout, strict=strict)

    def _post(self, path, body=None):
        return self._request('POST', path, body=body)

    def _put(self, path, body=None):
        return self._request('PUT', path, body=body)

    def _delete(self, path, params=None):
        return self._request('DELETE', path, params=params)

    # -- Quality profile reader (shared, Invariant I5 parity) --------------

    def get_quality_profile(self, profile_id):
        """Fetch a single quality profile by ID; 15-min in-memory cache.

        Profiles rarely change and compromise checks can fire repeatedly for
        the same item; caching amortises the HTTP cost across the dwell
        window.  ``profile_id`` must be a positive int; anything else
        returns None without an HTTP call.  Failed fetches (network error,
        404) return None and are NOT cached.
        """
        if not _is_number(profile_id) or profile_id <= 0:
            return None
        profile_id = int(profile_id)
        now = time.monotonic()
        with self._profile_cache_lock:
            entry = self._profile_cache.get(profile_id)
            if entry and entry[0] > now:
                return entry[1]
        profile = self._get(f'/api/v3/qualityprofile/{profile_id}')
        if not isinstance(profile, dict):
            return None
        with self._profile_cache_lock:
            self._profile_cache[profile_id] = (
                time.monotonic() + _PROFILE_CACHE_TTL_SECONDS,
                profile,
            )
        return profile

    def _cached_list(self, path):
        """GET a list endpoint that rarely changes, cached like profiles.
        None (not cached) when it can't be read."""
        now = time.monotonic()
        with self._profile_cache_lock:
            entry = self._list_cache.get(path)
            if entry and entry[0] > now:
                return entry[1]
        data = self._get(path)
        if not isinstance(data, list):
            return None
        with self._profile_cache_lock:
            self._list_cache[path] = (time.monotonic() + _PROFILE_CACHE_TTL_SECONDS, data)
        return data

    def get_custom_formats(self):
        """Every custom format (``id``, ``name``, ``specifications``)."""
        return self._cached_list('/api/v3/customformat')

    def get_languages(self):
        """The arr's language list (``id``, ``name``) — custom-format
        language specs name languages by id."""
        return self._cached_list('/api/v3/language')

    def get_tier_order(self, profile_id):
        """Return the profile's allowed resolutions in preference order,
        preferred (highest-quality) first.

        Example: for a profile permitting HDTV-720p, WEBDL-1080p, Bluray-1080p,
        WEBDL-2160p, Remux-2160p, returns ``['2160p', '1080p', '720p']`` —
        within-resolution sources are collapsed (the arr's
        ``customFormatScore`` handles that preference within a tier; see
        ``_force_grab_sort_key``).

        Sonarr/Radarr's ``qualityprofile`` API returns ``items`` in ASCENDING
        quality order (SDTV first, Remux-2160p last) — this is the arrs'
        stable internal quality-weight ordering (each quality has a fixed
        integer weight in the arr's source, and the profile serializer
        sorts by that weight before returning), not implementation accident.
        The compromise engine expects ``tier_order[0]`` to be the USER'S
        PREFERRED tier (what they actually want to grab), with subsequent
        entries being progressively lower fallbacks.  We therefore iterate
        the API response (preserving de-dup-first-win semantics for
        collapsed within-resolution sources) and reverse the final list
        so preferred-first is the contract.  If the arrs ever change that
        API ordering the fix will surface as a sudden engine-wide inversion,
        caught by the frozen real-Sonarr regression test in
        ``tests/test_arr_client.py::test_get_tier_order_real_sonarr_any_profile``.

        Invariant I1 — profile is the ceiling: entries with ``allowed: false``
        are excluded, groups marked not-allowed suppress their whole subtree,
        and unrecognised resolution labels are dropped rather than guessed.

        Returns an empty list if the profile is missing, malformed, or
        contains no allowed resolvable qualities.
        """
        profile = self.get_quality_profile(profile_id)
        if not profile:
            return []
        seen = set()
        ordered = []
        for label, _quality_name in _iter_allowed_qualities(profile.get('items')):
            if label not in seen:
                seen.add(label)
                ordered.append(label)
        ordered.reverse()
        return ordered

    def _profile_id_from_record(self, record):
        """Extract ``qualityProfileId`` from a series/movie record, or None."""
        if not isinstance(record, dict):
            return None
        pid = record.get('qualityProfileId')
        if _is_number(pid) and pid > 0:
            return int(pid)
        return None

    # -- Failed-download feedback (shared, Sonarr/Radarr parity) -----------

    def mark_download_failed(self, info_hash, search_again=True,
                             grabbed_since=None):
        """Report the grab identified by *info_hash* as failed so the arr
        blocklists that release and (with ``search_again``) immediately
        searches for a different one.

        Looks the grab up by ``downloadId`` in the queue, then in history;
        when neither matches — Torrent Blackhole grabs carry no hash
        ``downloadId`` (live Sonarr: null in history, "<client>_<title>_
        <ticks>" in the queue) — by the ``torrentInfoHash`` of recent grab
        records (see ``_fail_grab_by_info_hash``; *grabbed_since* is the
        drop's mtime, which bounds that match).  A history match is marked
        failed: same blocklist + redownload semantics as removing the queue
        item, on both arrs — except that the history endpoint has no
        skip-redownload option, so there ``search_again`` has no effect; the
        arr's "Redownload Failed" setting decides its search.

        Returns True when the arr accepted the failure report.  Never
        raises; any HTTP failure returns False.
        """
        if not self.configured or not info_hash:
            return False
        h = str(info_hash).strip().upper()
        if not h:
            return False

        queue = self._get('/api/v3/queue', {'pageSize': 1000})
        records = (queue or {}).get('records') or []
        item = next(
            (r for r in records
             if isinstance(r, dict)
             and str(r.get('downloadId') or '').strip().upper() == h),
            None)
        if item is not None and item.get('id') is not None:
            result = self._delete(
                f'/api/v3/queue/{item["id"]}',
                {'removeFromClient': 'true', 'blocklist': 'true',
                 'skipRedownload': 'false' if search_again else 'true'})
            if result is not None:
                logger.info(
                    f"[{self._name}] Marked failed + blocklisted: "
                    f"{str(item.get('title', '?'))[:70]}")
                return True
            return False

        history = self._get('/api/v3/history',
                            {'downloadId': h, 'pageSize': 20})
        for rec in (history or {}).get('records') or []:
            if not isinstance(rec, dict) or rec.get('id') is None:
                continue
            if str(rec.get('eventType') or '') != 'grabbed':
                continue
            result = self._post(f'/api/v3/history/failed/{rec["id"]}', {})
            if result is not None:
                logger.info(
                    f"[{self._name}] Marked grab-history record failed: "
                    f"{str(rec.get('sourceTitle', '?'))[:70]}")
                return True
            # POST failed for this record — a re-grabbed release can leave
            # several 'grabbed' records for the same downloadId, so try the
            # rest before giving up.
        if self._fail_grab_by_info_hash(h, grabbed_since):
            return True
        logger.debug(
            f"[{self._name}] No queue or grab-history record found for "
            f"downloadId {h} — cannot report failure")
        return False

    # Slack before the drop's mtime: the arr writes the drop, then records
    # the grab, but clocks and filesystems differ.
    _GRAB_MATCH_SLACK = 600
    # A season pack's per-episode grab records share one timestamp; two
    # grabs of the same release further apart than this are separate grabs.
    # Failing one record blocklists the whole release; the arr searches only
    # that record's episode, and the pack's others wait for its normal
    # missing-episode searches — searching them here would run one search
    # per episode (packs rejected) on top of the arr's own, so could grab
    # the same episode twice or every episode separately.
    _GRAB_GROUP_WINDOW = 60

    @staticmethod
    def _history_epoch(rec):
        try:
            return datetime.datetime.fromisoformat(
                str(rec.get('date') or '').replace('Z', '+00:00')).timestamp()
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _history_item_key(rec):
        """(sourceTitle, episode/movie id) — what ties a downloadFailed
        record to the grab it failed (it carries no hash)."""
        return (rec.get('sourceTitle'),
                rec.get('episodeId') if rec.get('episodeId') is not None
                else rec.get('movieId'))

    def _fail_grab_by_info_hash(self, h, grabbed_since):
        """Mark failed the newest grab whose ``data.torrentInfoHash`` is *h*.

        Torrent Blackhole grabs record no downloadId in history, so the
        lookups by downloadId can't match them.  Only grabs since
        *grabbed_since* (default: the last day) count — an older grab of
        the same release is not the one that produced this drop — and a
        grab the arr already has a downloadFailed record for is left alone,
        so a re-drop isn't blocklisted and searched twice.
        """
        cutoff = (grabbed_since if grabbed_since else time.time() - 86400) \
            - self._GRAB_MATCH_SLACK
        recent = self._get('/api/v3/history',
                           {'eventType': 1, 'pageSize': 250,
                            'sortKey': 'date', 'sortDirection': 'descending'})
        matches = []
        for rec in (recent or {}).get('records') or []:
            if not isinstance(rec, dict) or rec.get('id') is None:
                continue
            if str(rec.get('eventType') or '') != 'grabbed':
                continue
            when = self._history_epoch(rec)
            if when is None or when < cutoff:
                continue
            data = rec.get('data') if isinstance(rec.get('data'), dict) else {}
            if str(data.get('torrentInfoHash') or '').strip().upper() == h:
                matches.append((when, rec))
        if not matches:
            return False
        matches.sort(key=lambda m: m[0], reverse=True)
        newest_when, newest = matches[0]
        grab = [rec for when, rec in matches
                if newest_when - when <= self._GRAB_GROUP_WINDOW
                and rec.get('sourceTitle') == newest.get('sourceTitle')]

        # The newest 250 failures: on a busy arr an older one can fall out
        # and that grab be reported again — harmless, the arr dedups it.
        failed = self._get('/api/v3/history',
                           {'eventType': 4, 'pageSize': 250,
                            'sortKey': 'date', 'sortDirection': 'descending'})
        for rec in (failed or {}).get('records') or []:
            if not isinstance(rec, dict):
                continue
            if str(rec.get('eventType') or '') != 'downloadFailed':
                continue
            when = self._history_epoch(rec)
            if when is not None and when >= newest_when and any(
                    self._history_item_key(rec) == self._history_item_key(g)
                    for g in grab):
                logger.debug(
                    f"[{self._name}] Grab already marked failed: "
                    f"{str(newest.get('sourceTitle', '?'))[:70]}")
                return False

        # One POST only: a timed-out POST may have gone through, and failing
        # another record of the same grab would blocklist + search twice.
        if self._post(f'/api/v3/history/failed/{newest["id"]}', {}) is None:
            return False
        logger.info(
            f"[{self._name}] Marked grab-history record failed: "
            f"{str(newest.get('sourceTitle', '?'))[:70]}")
        return True

    # -- Misfiled blackhole imports (shared, Sonarr/Radarr parity) ---------
    #
    # A Torrent Blackhole grab records no downloadId, so the arr ties the
    # finished download to a show/movie by parsing its name again — and a
    # yearless release of a reboot ("Dark.Matter.S02E07") parses as the
    # older namesake.  The grab record still says what was grabbed; it is
    # found by the grab's torrent hash, which the blackhole records per
    # completed folder (*folder_hashes*: folder name -> info hash).

    _MEDIA_ID_KEY = None          # 'seriesId' / 'movieId'
    _QUEUE_UNKNOWN_PARAM = None   # queue flag that includes unmatched items

    def _queue_records(self, extra=None):
        """Every queue record, in one unpaged read (``/queue/details``).
        Raises ArrUnavailable when the arr gives no usable answer — an unread
        queue is not an empty one."""
        body = self._get('/api/v3/queue/details', dict(extra or {}), strict=True)
        if not isinstance(body, list):
            raise ArrUnavailable(f"{self._name} gave no usable answer for the queue")
        return body

    def _media_record(self, media_id):
        """The series/movie record, or None."""
        raise NotImplementedError

    def _display_title(self, record, media_id):
        raise NotImplementedError

    def _redirect_files(self, output_path, download_id, target, bases, grabs):
        """ManualImport ``files`` placing the download under *target* (its
        record); *bases* are its normalised titles.

        None when the arr didn't answer (retried later); [] when the
        download can't be placed safely (left alone).
        """
        raise NotImplementedError

    def _grab_records(self, since):
        """Grab history records since epoch *since*, newest first; None when
        the arr didn't answer."""
        out = []
        for page in range(1, _GRAB_HISTORY_MAX_PAGES + 1):
            resp = self._get('/api/v3/history',
                             {'eventType': 1, 'page': page,
                              'pageSize': _GRAB_HISTORY_PAGE_SIZE,
                              'sortKey': 'date', 'sortDirection': 'descending'})
            if not isinstance(resp, dict):
                return None
            records = resp.get('records') or []
            older = False
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                when = self._history_epoch(rec)
                if when is not None and when < since:
                    older = True
                    continue
                out.append(rec)
            if older or len(records) < _GRAB_HISTORY_PAGE_SIZE:
                break
        return out

    def _grabs_by_hash(self, since):
        """Grab records since epoch *since*, keyed by upper-case
        ``torrentInfoHash``; None when the arr didn't answer."""
        records = self._grab_records(since)
        if records is None:
            return None
        out = {}
        for rec in records:
            data = rec.get('data') if isinstance(rec.get('data'), dict) else {}
            h = str(data.get('torrentInfoHash') or '').strip().upper()
            if h:
                out.setdefault(h, []).append(rec)
        return out

    def searching_ids(self):
        """Series/movie ids with a search command queued or running in the
        arr; None when it didn't answer."""
        cmds = self._get('/api/v3/command')
        if not isinstance(cmds, list):
            return None
        out = set()
        for c in cmds:
            if not isinstance(c, dict) or c.get('status') not in ('queued', 'started'):
                continue
            out.update(self._searched_ids(c.get('name'), c.get('body') or {}))
        return out

    def _searched_ids(self, name, body):
        raise NotImplementedError

    def recent_grab_ids(self, since):
        """Series/movie ids grabbed since epoch *since* — every grab, with or
        without a torrent hash (usenet); None when the arr didn't answer."""
        records = self._grab_records(since)
        if records is None:
            return None
        return {rec.get(self._MEDIA_ID_KEY) for rec in records
                if rec.get(self._MEDIA_ID_KEY) is not None}

    def recent_grabs_by_hash(self, since):
        """Public form of ``_grabs_by_hash`` — grab records since epoch
        *since*, keyed by upper-case info hash; None when the arr didn't
        answer."""
        return self._grabs_by_hash(since)

    def _grab_target(self, grabs):
        """The single series/movie id *grabs* were made for, else None."""
        ids = {g.get(self._MEDIA_ID_KEY) for g in grabs or ()
               if g.get(self._MEDIA_ID_KEY) is not None}
        return ids.pop() if len(ids) == 1 else None

    @staticmethod
    def _base_titles(record, alternates=True):
        """Normalised title (+ alternate titles) of a series/movie record,
        each also without a "(YYYY)" suffix or the record's own trailing
        year — "Dark Matter (2024)" -> {'darkmatter2024', 'darkmatter'};
        "Blade Runner 2049" (2017) never becomes "Blade Runner"."""
        year = str(record.get('year') or '')
        out = set()
        alts = record.get('alternateTitles') if alternates else None
        for t in [record.get('title')] + [
                a.get('title') for a in alts or [] if isinstance(a, dict)]:
            n = _norm_title(t)
            if not n:
                continue
            out.add(n)
            # A "(YYYY)" suffix is a disambiguator whatever the year;
            # a bare one only when it is the record's own.
            bare = _norm_title(_PAREN_YEAR_RE.sub('', str(t)))
            if bare and bare != n:
                out.add(bare)
            elif year and n.endswith(year) and len(n) > len(year):
                out.add(n[:-len(year)])
        return out

    def _import_landed(self, target, files):
        """True when the arr now has a file for everything *files* placed,
        False when it doesn't, None when it didn't answer."""
        raise NotImplementedError

    def _await_command(self, command):
        """Final status of an arr command, or its last one after
        ``_COMMAND_WAIT`` seconds."""
        cmd_id = command.get('id') if isinstance(command, dict) else None
        if cmd_id is None:
            return None
        deadline = time.monotonic() + _COMMAND_WAIT
        status = None
        while True:
            st = self._get(f'/api/v3/command/{cmd_id}')
            status = st.get('status') if isinstance(st, dict) else status
            if status in ('completed', 'failed', 'aborted', 'cancelled'):
                return status
            if time.monotonic() >= deadline:
                return status
            time.sleep(_COMMAND_POLL)

    def redirect_misfiled_imports(self, folder_hashes, max_per_run=5):
        """Import blackhole downloads the arr blocked under a same-name title.

        Only an ``importBlocked`` queue item from a Torrent Blackhole client
        is touched, and only when its grab names a different series/movie
        that shares a title with the one the arr filed it under (the
        reboot case) — a rejection within the grabbed title ("not an
        upgrade") stands, and a release the arr couldn't place at all,
        placed under an unrelated title, or that the grab's indexer said is
        the title it was filed under, is never moved.  Left alone too
        when the grab is ambiguous or ``_redirect_files`` can't place every
        file.  Each download is decided once a week (and again after a
        restart); one whose checks keep failing (arr not answering, grab not
        found) is retried for ``_REDIRECT_MAX_ATTEMPTS`` sweeps.

        Returns a list of ``{'title', 'from_title', 'to_title'}`` dicts for
        the imports the arr completed.
        """
        if not self.configured or not folder_hashes:
            return []
        clients = self._get('/api/v3/downloadclient')
        bh_names = {c.get('name') for c in clients or []
                    if isinstance(c, dict)
                    and str(c.get('implementation') or '').lower()
                    == 'torrentblackhole'}
        if not bh_names:
            return []
        queue = self._get('/api/v3/queue',
                          {'pageSize': 1000, self._QUEUE_UNKNOWN_PARAM: 'true'})
        # One record per episode for a multi-episode download.
        downloads = {}
        for r in (queue or {}).get('records') or []:
            if (not isinstance(r, dict)
                    or r.get('downloadClient') not in bh_names
                    or r.get('trackedDownloadState') != 'importBlocked'
                    or not r.get('downloadId') or not r.get('outputPath')):
                continue
            h = folder_hashes.get(_path_basename(r['outputPath']))
            if h:
                d = downloads.setdefault(r['downloadId'],
                                         {'rec': r, 'hash': h, 'from': set()})
                d['from'].add(r.get(self._MEDIA_ID_KEY))
        downloads = {did: d for did, d in downloads.items()
                     if not _memo_has('redirect', self._name, did)}
        if not downloads:
            return []

        by_hash = self._grabs_by_hash(time.time() - _GRAB_LOOKBACK)
        if by_hash is None:
            return []
        sent = []
        attempted = 0
        for did, d in downloads.items():
            if attempted >= max_per_run:
                break
            try:
                outcome = self._redirect_one(did, d, by_hash.get(d['hash']) or [])
            except Exception as e:
                logger.warning(f"[{self._name}] Misfiled-import check failed for "
                               f"{str(d['rec'].get('title') or '?')[:70]}: {e}")
                _redirect_failed_attempt(self._name, did)
                outcome = 'attempted'
            if outcome == 'skipped':
                continue
            attempted += 1
            if isinstance(outcome, dict):
                sent.append(outcome)
        return sent

    def _redirect_one(self, did, d, grabs):
        """One blocked download: 'skipped' (decided without API calls), the
        sent-import dict, or 'attempted'."""
        rec = d['rec']
        title = str(rec.get('title') or '?')
        if not grabs:
            # Not found within the lookback: may still turn up (the arr
            # writes the grab before the drop); give up after a few sweeps.
            _redirect_failed_attempt(self._name, did)
            return 'skipped'
        target = self._grab_target(grabs)
        from_ids = d['from'] - {None}
        if target is None or target in d['from'] or len(from_ids) != 1:
            # Ambiguous grab, the right title already, or a release the arr
            # couldn't place at all: its own verdict stands.
            _memo_set('redirect', self._name, did)
            return 'skipped'
        from_id = from_ids.pop()
        from_rec = self._media_record(from_id)
        target_rec = self._media_record(target)
        if from_rec is None or target_rec is None:
            _redirect_failed_attempt(self._name, did)
            return 'attempted'
        bases = self._base_titles(target_rec)
        grab_ids = set().union(*(_norm_ids(g.get('data') if isinstance(g.get('data'), dict)
                                           else {}) for g in grabs))
        # Main titles only: alternate-title lists hold junk ("2", "Lego")
        # that would make unrelated titles look alike.
        unrelated = not (self._base_titles(from_rec, alternates=False)
                         & self._base_titles(target_rec, alternates=False))
        if unrelated or (grab_ids & _norm_ids(from_rec)
                         and not grab_ids & _norm_ids(target_rec)):
            # Not a same-name title, or the indexer said the release is the
            # title it was filed under — the grab matched it to the wrong
            # one; never move it.
            _memo_set('redirect', self._name, did)
            logger.info(f"[{self._name}] Not redirecting {title[:70]}: grabbed for "
                        f"{self._display_title(target_rec, target)}, but "
                        f"{'filed under the unrelated' if unrelated else 'the indexer says it is'} "
                        f"{self._display_title(from_rec, from_id)}")
            return 'skipped'
        files = self._redirect_files(rec['outputPath'], did, target_rec, bases, grabs)
        if files is None:
            _redirect_failed_attempt(self._name, did)
            return 'attempted'
        # Decided before sending: a timed-out POST may still import.
        _memo_set('redirect', self._name, did)
        if not files:
            logger.info(f"[{self._name}] Not redirecting misfiled import "
                        f"{title[:70]}: its files can't be placed safely")
            return 'attempted'
        status = self._await_command(
            self._post('/api/v3/command', {'name': 'ManualImport', 'files': files,
                                           'importMode': 'auto'}))
        item = {'title': title,
                'from_title': self._display_title(from_rec, from_id),
                'to_title': self._display_title(target_rec, target)}
        if status != 'completed':
            logger.warning(f"[{self._name}] Import of misfiled {title[:70]} into "
                           f"{item['to_title']} did not complete "
                           f"({status or 'not accepted'})")
            return 'attempted'
        # A completed command can still have skipped files (destination
        # exists, path gone) — only the arr's records say what landed.
        landed = self._import_landed(target_rec, files)
        if not landed:
            time.sleep(_COMMAND_POLL)
            landed = self._import_landed(target_rec, files)
        if not landed:
            logger.warning(f"[{self._name}] Import of misfiled {title[:70]} into "
                           f"{item['to_title']} finished, but "
                           + ("its files aren't there" if landed is False
                              else "the result couldn't be checked"))
            return 'attempted'
        logger.info(f"[{self._name}] Redirected misfiled import {title[:70]}: "
                    f"{item['from_title']} -> {item['to_title']}")
        if _history:
            _history.log_event(
                'import_redirected', title, source='scheduler',
                meta={'cause': 'import_redirected',
                      'arr_service': self._name,
                      'from_title': item['from_title'],
                      'to_title': item['to_title']})
        return item

    def find_misfiled_imports(self, folder_hashes, since):
        """Warn about blackhole downloads already imported under the wrong
        title (epoch *since* onward) — the silent case of
        ``redirect_misfiled_imports``, when nothing blocked the import.
        Report-only: the files stay where the arr put them.  One warning
        per download.

        Returns a list of ``{'title', 'imported_title', 'grabbed_title'}``,
        or None when the arr didn't answer (the window should be re-read).
        """
        if not self.configured or not folder_hashes:
            return []
        records = []
        for page in range(1, _GRAB_HISTORY_MAX_PAGES + 1):
            resp = self._get('/api/v3/history',
                             {'eventType': 3, 'page': page,
                              'pageSize': _IMPORT_HISTORY_PAGE_SIZE,
                              'sortKey': 'date', 'sortDirection': 'descending'})
            if not isinstance(resp, dict):
                return None
            page_records = [r for r in resp.get('records') or [] if isinstance(r, dict)]
            records.extend(page_records)
            oldest = self._history_epoch(page_records[-1]) if page_records else None
            if (len(page_records) < _IMPORT_HISTORY_PAGE_SIZE
                    or (oldest is not None and oldest < since)):
                break
        todo = {}
        for rec in records:
            if rec.get('id') is None:
                continue
            when = self._history_epoch(rec)
            if when is None or when < since:
                continue
            data = rec.get('data') if isinstance(rec.get('data'), dict) else {}
            # The release dir is the dropped file's parent, or further up
            # when the release nests its files.
            h = next((folder_hashes[p] for p in reversed(
                _path_parts(data.get('droppedPath'))[:-1]) if p in folder_hashes), None)
            key = rec.get('downloadId') or f"import:{rec['id']}"
            if h and key not in todo and not _memo_has('warned', self._name, key):
                todo[key] = (rec, h)
        if not todo:
            return []
        by_hash = self._grabs_by_hash(time.time() - _GRAB_LOOKBACK)
        if by_hash is None:
            return None
        found = []
        for key, (rec, h) in todo.items():
            grabs = by_hash.get(h)
            if not grabs:
                continue
            _memo_set('warned', self._name, key)
            target = self._grab_target(grabs)
            imported = rec.get(self._MEDIA_ID_KEY)
            if target is None or target == imported:
                continue
            title = str(rec.get('sourceTitle') or '?')
            item = {'title': title,
                    'imported_title': self._display_title(
                        self._media_record(imported), imported),
                    'grabbed_title': self._display_title(
                        self._media_record(target), target)}
            found.append(item)
            logger.warning(f"[{self._name}] {title[:70]} was grabbed for "
                           f"{item['grabbed_title']} but imported into "
                           f"{item['imported_title']}")
            if _history:
                _history.log_event(
                    'import_misfiled', title, source='scheduler',
                    meta={'cause': 'import_misfiled',
                          'arr_service': self._name,
                          'imported_title': item['imported_title'],
                          'grabbed_title': item['grabbed_title']})
        return found


# ---------------------------------------------------------------------------
# Sonarr
# ---------------------------------------------------------------------------

class SonarrClient(_ArrClientBase):
    """Sonarr v3 API client for TV show acquisition."""

    def __init__(self, url=None, api_key=None):
        url = url or os.environ.get('SONARR_URL', '')
        api_key = api_key or load_secret_or_env('sonarr_api_key') or ''
        super().__init__(url, api_key, 'sonarr')
        self._blackhole_tag_id = None  # None=not looked up, _NOT_FOUND=not found
        self._local_tag_id = None
        self._usenet_tag_id = None

    def _add_auth(self, req):
        req.add_header('X-Api-Key', self._api_key)

    def test_connection(self):
        """Test API connectivity. Returns True if reachable."""
        result = self._get('/api/v3/system/status')
        return result is not None

    # Usenet client implementations (lowercase for case-insensitive matching).
    # Used to distinguish usenet from torrent clients during tag discovery.
    _USENET_IMPLEMENTATIONS = frozenset({
        'nzbget', 'sabnzbd', 'nzbvortex', 'pneumatic',
        'usenetblackhole', 'usenetdownloadstation',
    })

    def _get_or_create_tag(self, label):
        """Find an existing tag by label or create one. Returns tag ID or None."""
        with _tag_creation_lock:
            tags = self._get('/api/v3/tag') or []
            for t in tags:
                if t.get('label', '').lower() == label.lower():
                    return t['id']
            result = self._post('/api/v3/tag', {'label': label})
            if result and 'id' in result:
                logger.info(f"[sonarr] Created tag '{label}' (ID: {result['id']})")
                return result['id']
            return None

    def _discover_routing_tags(self):
        """Discover tags used by download clients for routing.

        Identifies the blackhole tag, local tag, and usenet tag from existing
        clients. When a blackhole client exists, ensures all other enabled
        clients are tagged so they don't act as universal catch-alls that
        intercept downloads meant for the blackhole (debrid).

        Usenet clients get an additional 'usenet' tag so prefer-local routing
        can target usenet exclusively while keeping them available for
        untagged/local-tagged content.
        """
        if self._blackhole_tag_id is not None:
            return
        clients_raw = self._get('/api/v3/downloadclient')
        if clients_raw is None:
            return  # API error — leave uncached so next call retries
        self._blackhole_tag_id = _NOT_FOUND
        self._local_tag_id = _NOT_FOUND
        self._usenet_tag_id = _NOT_FOUND
        untagged_clients = []
        usenet_clients = []
        for c in clients_raw:
            if not c.get('enable'):
                continue
            impl = c.get('implementation', '')
            impl_lower = impl.lower()
            tags = c.get('tags', [])
            if impl_lower == 'torrentblackhole':
                if tags:
                    self._blackhole_tag_id = tags[0]
                    logger.debug(f"[sonarr] Blackhole client uses tag {self._blackhole_tag_id}")
                else:
                    bh_tag = self._get_or_create_tag('debrid')
                    if bh_tag is not None:
                        updated = dict(c, tags=[bh_tag])
                        if self._put(f'/api/v3/downloadclient/{c["id"]}', updated):
                            self._blackhole_tag_id = bh_tag
                            logger.info(f"[sonarr] Auto-tagged blackhole client '{c.get('name', '?')}' with debrid tag {bh_tag}")
                        else:
                            logger.warning(f"[sonarr] Failed to auto-tag blackhole client '{c.get('name', '?')}'")
                    else:
                        logger.warning(f"[sonarr] TorrentBlackhole client '{c.get('name', '?')}' has no tags — download routing will not work")
                continue
            if impl_lower in self._USENET_IMPLEMENTATIONS:
                usenet_clients.append(c)
            if not tags:
                untagged_clients.append(c)
                continue
            if impl_lower not in self._USENET_IMPLEMENTATIONS and self._local_tag_id is _NOT_FOUND:
                self._local_tag_id = tags[0]
                logger.debug(f"[sonarr] Local torrent client ({impl}) uses tag {self._local_tag_id}")

        # No blackhole client found — no routing to fix
        if self._blackhole_tag_id is _NOT_FOUND:
            return

        # When a blackhole exists, untagged clients intercept debrid downloads.
        # Tag them with the local tag so debrid routing is exclusive.
        local_tag = self._local_tag_id if self._local_tag_id is not _NOT_FOUND else None
        tagged_client_ids = set()
        if untagged_clients:
            if local_tag is None:
                local_tag = self._get_or_create_tag('local')
                if local_tag is not None:
                    self._local_tag_id = local_tag
            if local_tag is not None:
                for c in untagged_clients:
                    c_name = c.get('name', c.get('implementation', '?'))
                    updated = dict(c, tags=[local_tag])
                    result = self._put(f'/api/v3/downloadclient/{c["id"]}', updated)
                    if result:
                        tagged_client_ids.add(c['id'])
                        logger.info(f"[sonarr] Tagged untagged client '{c_name}' with local tag {local_tag} to prevent debrid interception")
                    else:
                        logger.warning(f"[sonarr] Failed to tag client '{c_name}'")

        # Ensure usenet clients carry a dedicated 'usenet' tag so
        # prefer-local routing can target usenet exclusively.
        usenet_tag = None
        if usenet_clients:
            usenet_tag = self._get_or_create_tag('usenet')
            if usenet_tag is not None:
                self._usenet_tag_id = usenet_tag
                # Refresh local_tag in case it was just created above
                if local_tag is None:
                    local_tag = self._local_tag_id if self._local_tag_id is not _NOT_FOUND else None
                for c in usenet_clients:
                    c_tags = list(c.get('tags', []))
                    needed = []
                    if local_tag is not None and local_tag not in c_tags:
                        needed.append(local_tag)
                    if usenet_tag not in c_tags:
                        needed.append(usenet_tag)
                    if not needed:
                        continue
                    new_tags = c_tags + needed
                    c_name = c.get('name', c.get('implementation', '?'))
                    updated = dict(c, tags=new_tags)
                    if self._put(f'/api/v3/downloadclient/{c["id"]}', updated):
                        logger.info(f"[sonarr] Ensured usenet client '{c_name}' has usenet tag {usenet_tag}")
                    else:
                        logger.warning(f"[sonarr] Failed to update tags on usenet client '{c_name}'")

        # Fix indexer routing: tag usenet indexers with local+usenet tags,
        # and ensure torrent indexers are accessible for debrid-tagged content
        indexers_fixed = self._fix_indexer_routing(tagged_client_ids, local_tag, self._blackhole_tag_id, usenet_tag)

        # If torrent indexer tags were just corrected, re-search debrid-tagged
        # series that previously failed (0 indexers were visible for them)
        if indexers_fixed:
            self._search_debrid_missing()

        # Clean up stale queue items from re-tagged clients
        if tagged_client_ids:
            tagged_client_names = {
                c['name'] for c in untagged_clients
                if c['id'] in tagged_client_ids and c.get('name')
            }
            if tagged_client_names:
                self._clear_stale_queue_items(tagged_client_names)

    def _fix_indexer_routing(self, tagged_client_ids, local_tag, debrid_tag=None, usenet_tag=None):
        """Fix indexer routing after auto-tagging download clients.

        1. Clear downloadClientId overrides pointing to newly-tagged clients
        2. Tag untagged usenet indexers with the local tag so they don't
           provide results for debrid-tagged series (which creates stale
           queue items that can't be delivered)
        3. Ensure torrent indexers with existing tags also carry the debrid
           tag so debrid-tagged series can discover them

        Returns True if any torrent indexer tags were fixed (debrid tag added).
        """
        torrent_indexers_fixed = False
        indexers = self._get('/api/v3/indexer')
        if not indexers:
            return False
        for ix in indexers:
            ix_name = ix.get('name', '?')
            changed = False
            torrent_fix_pending = False
            updated = dict(ix)
            # Clear hardcoded downloadClientId pointing to re-tagged clients
            if updated.get('downloadClientId', 0) in tagged_client_ids:
                updated['downloadClientId'] = 0
                changed = True
                logger.debug(f"[sonarr] Clearing downloadClientId on indexer '{ix_name}'")
            # Tag usenet indexers with local tag (and usenet tag if available)
            # so they only serve local/usenet-tagged series, not debrid ones.
            if ix.get('protocol') == 'usenet' and local_tag is not None:
                existing_tags = list(updated.get('tags', []))
                desired = [local_tag]
                if usenet_tag is not None:
                    desired.append(usenet_tag)
                if not existing_tags:
                    updated['tags'] = desired
                    changed = True
                    logger.debug(f"[sonarr] Tagging usenet indexer '{ix_name}' with tags {desired}")
                else:
                    missing = [t for t in desired if t not in existing_tags]
                    if missing:
                        updated['tags'] = existing_tags + missing
                        changed = True
                        logger.debug(f"[sonarr] Adding tags {missing} to usenet indexer '{ix_name}'")
                    elif local_tag not in existing_tags:
                        logger.info(f"[sonarr] Usenet indexer '{ix_name}' has existing tags {existing_tags} — verify it excludes debrid series")
            # Ensure torrent indexers are accessible for debrid-tagged content.
            # Sonarr v4 requires indexers to share a tag with the series —
            # untagged indexers are NOT universal. Add the debrid tag to:
            #   a) untagged torrent indexers (invisible to debrid series)
            #   b) indexers whose only tags are auto-routing ones (local/usenet)
            # Respect user-configured tags by warning instead of overriding.
            if ix.get('protocol') == 'torrent' and debrid_tag is not None:
                existing_tags = updated.get('tags', [])
                if debrid_tag not in existing_tags:
                    auto_tags = {t for t in (local_tag, usenet_tag) if t is not None}
                    if not existing_tags or (local_tag is not None and set(existing_tags) <= auto_tags):
                        # Add debrid tag; for untagged indexers also add local
                        # tag so the indexer serves both routing paths.
                        new_tags = set(existing_tags) | {debrid_tag}
                        if not existing_tags and local_tag is not None:
                            new_tags.add(local_tag)
                        updated['tags'] = list(new_tags)
                        changed = True
                        torrent_fix_pending = True
                        logger.debug(f"[sonarr] Adding debrid tag to torrent indexer '{ix_name}' so debrid-tagged content can use it")
                    else:
                        torrent_fix_pending = False
                        logger.info(f"[sonarr] Torrent indexer '{ix_name}' has tags {existing_tags} but not debrid — verify it should serve debrid content")
            else:
                torrent_fix_pending = False
            if changed:
                result = self._put(f'/api/v3/indexer/{ix["id"]}', updated)
                if result:
                    if torrent_fix_pending:
                        torrent_indexers_fixed = True
                    logger.info(f"[sonarr] Fixed indexer routing for '{ix_name}'")
                else:
                    logger.warning(f"[sonarr] Failed to fix indexer routing for '{ix_name}'")
        return torrent_indexers_fixed

    def _search_debrid_missing(self):
        """Trigger search for debrid-tagged series with missing episodes.

        Called once after torrent indexer tags are fixed so that previously
        failed searches (0 indexers visible) get retried.
        """
        debrid_tag = self._blackhole_tag_id
        if debrid_tag is None or debrid_tag is _NOT_FOUND:
            return
        series_list = self._get('/api/v3/series')
        if not series_list:
            return
        missing_ids = []
        for s in series_list:
            if debrid_tag not in s.get('tags', []):
                continue
            if not s.get('monitored'):
                continue
            stats = s.get('statistics', {})
            if stats.get('episodeCount', 0) > stats.get('episodeFileCount', 0):
                missing_ids.append(s['id'])
        if not missing_ids:
            return
        max_batch = 25
        if len(missing_ids) > max_batch:
            logger.warning(
                f"[sonarr] {len(missing_ids)} debrid series with missing episodes — "
                f"searching first {max_batch} to avoid overloading Sonarr"
            )
            missing_ids = missing_ids[:max_batch]
        logger.info(f"[sonarr] Searching {len(missing_ids)} debrid-tagged series with missing episodes after indexer routing fix")
        for series_id in missing_ids:
            result = self._post('/api/v3/command', {'name': 'SeriesSearch', 'seriesId': series_id})
            if result is None:
                logger.warning(f"[sonarr] Failed to trigger search for series {series_id}")

    def _audit_untagged_series(self):
        """Find monitored series with no routing tag and apply the debrid tag.

        Self-heals the silent-failure mode where Overseerr (or a direct
        Sonarr-UI add) creates a series with an empty tag list: torrent
        indexers tagged with a routing tag treat untagged series as
        ineligible, so the post-add search returns "0 active indexers" and
        the series sits idle forever.

        Considers a series untagged iff its tag list shares no element with
        {debrid, local, usenet} — any routing tag is treated as a deliberate
        user choice and left alone. Unmonitored series are also skipped.

        Capped at 25 per run to bound search pressure on Sonarr.
        """
        if os.environ.get('ROUTING_AUTO_TAG_UNTAGGED', 'true').strip().lower() != 'true':
            return
        debrid_tag = self._blackhole_tag_id
        if debrid_tag is None or debrid_tag is _NOT_FOUND:
            return
        routing_tags = {debrid_tag}
        if self._local_tag_id not in (None, _NOT_FOUND):
            routing_tags.add(self._local_tag_id)
        if self._usenet_tag_id not in (None, _NOT_FOUND):
            routing_tags.add(self._usenet_tag_id)

        series_list = self._get('/api/v3/series')
        if not series_list:
            return
        candidates = [
            s for s in series_list
            if s.get('monitored')
            and routing_tags.isdisjoint(s.get('tags') or [])
        ]
        if not candidates:
            return

        max_batch = 25
        if len(candidates) > max_batch:
            logger.warning(
                f"[sonarr] {len(candidates)} untagged monitored series — "
                f"tagging first {max_batch} this cycle (remainder next run)"
            )
            candidates = candidates[:max_batch]

        # Apply the debrid tag directly (bypassing _ensure_debrid_routing)
        # so the audit can trust _put's None/non-None return as the success
        # signal. _ensure_debrid_routing's return-shape-based detection breaks
        # on 200-with-empty-body responses, which would skip the search for a
        # series that was actually tagged on Sonarr's side. Candidates are
        # known to lack local/usenet tags (filtered by routing_tags.isdisjoint),
        # so there's nothing to strip — a plain append is sufficient.
        tagged_ids = []
        for series in candidates:
            new_tags = list(series.get('tags') or []) + [debrid_tag]
            result = self._put(f'/api/v3/series/{series["id"]}', dict(series, tags=new_tags))
            if result is None:
                logger.warning(f"[sonarr] Failed to auto-tag untagged series: {series.get('title')}")
                continue
            logger.info(f"[sonarr] Auto-tagged untagged series with debrid tag: {series.get('title')}")
            tagged_ids.append(series['id'])

        if not tagged_ids:
            return

        search_count = 0
        for series_id in tagged_ids:
            result = self._post('/api/v3/command', {'name': 'SeriesSearch', 'seriesId': series_id})
            if result is None:
                logger.warning(f"[sonarr] Failed to trigger search for auto-tagged series {series_id}")
            else:
                search_count += 1

        logger.info(
            f"[sonarr] Auto-tagged {len(tagged_ids)} untagged monitored series with debrid tag, "
            f"triggered {search_count} search(es)"
        )
        if _history:
            _history.log_event(
                'routing_repaired',
                f'Sonarr auto-tagged {len(tagged_ids)} series',
                source='scheduler',
                detail=f'Applied debrid tag + triggered {search_count} search(es)',
                meta={'cause': 'routing_repaired',
                      'arr_service': 'sonarr',
                      'tagged_count': len(tagged_ids),
                      'search_count': search_count},
            )

    def _clear_stale_queue_items(self, client_names):
        """Remove queue items stuck as unavailable for newly-tagged clients."""
        queue = self._get('/api/v3/queue', {'pageSize': 1000, 'includeUnknownSeriesItems': 'true'})
        if not queue:
            return
        for r in queue.get('records', []):
            if (r.get('status') == 'downloadClientUnavailable'
                    and r.get('downloadClient') in client_names):
                item_id = r.get('id')
                if item_id is None:
                    continue
                title = r.get('title', '?')[:60]
                result = self._delete(f'/api/v3/queue/{item_id}', {'removeFromClient': 'true', 'blocklist': 'false'})
                if result is not None:
                    logger.info(f"[sonarr] Removed stale queue item '{title}' (was assigned to re-tagged client)")
                else:
                    logger.warning(f"[sonarr] Failed to remove stale queue item '{title}'")

    def _get_blackhole_tag_id(self):
        """Find the tag ID used by the TorrentBlackhole download client."""
        self._discover_routing_tags()
        return None if self._blackhole_tag_id is _NOT_FOUND else self._blackhole_tag_id

    def _get_local_tag_id(self):
        """Find the tag ID used by non-blackhole download clients."""
        self._discover_routing_tags()
        return None if self._local_tag_id is _NOT_FOUND else self._local_tag_id

    def _get_usenet_tag_id(self):
        """Find the tag ID used exclusively by usenet download clients."""
        self._discover_routing_tags()
        return None if self._usenet_tag_id is _NOT_FOUND else self._usenet_tag_id

    def _ensure_debrid_routing(self, series):
        """Add debrid tag and remove local/usenet tags so downloads route through blackhole."""
        debrid_tag = self._get_blackhole_tag_id()
        local_tag = self._get_local_tag_id()
        usenet_tag = self._get_usenet_tag_id()
        if debrid_tag is None:
            logger.warning(f"[sonarr] No blackhole tag configured — cannot route to debrid: {series.get('title')}")
            return series
        tags = list(series.get('tags', []))
        changed = False
        if debrid_tag not in tags:
            tags.append(debrid_tag)
            changed = True
        if local_tag is not None and local_tag in tags:
            tags.remove(local_tag)
            changed = True
        if usenet_tag is not None and usenet_tag in tags:
            tags.remove(usenet_tag)
            changed = True
        if not changed:
            return series
        series_copy = dict(series, tags=tags)
        result = self._put(f'/api/v3/series/{series["id"]}', series_copy)
        if result:
            logger.info(f"[sonarr] Routed to debrid: {series.get('title')}")
            return result
        logger.warning(f"[sonarr] Failed to update routing tags for: {series.get('title')}")
        return series

    def _ensure_local_routing(self, series):
        """Route downloads to usenet (preferred) or any local client.

        When a usenet tag exists, applies usenet tag so only usenet clients
        and indexers handle the download.  Falls back to the local tag when
        no usenet client is configured.
        """
        debrid_tag = self._get_blackhole_tag_id()
        local_tag = self._get_local_tag_id()
        usenet_tag = self._get_usenet_tag_id()
        # Determine which tag to apply: usenet if available, else local
        target_tag = usenet_tag if usenet_tag is not None else local_tag
        if target_tag is None and debrid_tag is None:
            return series
        if target_tag is None:
            logger.warning(f"[sonarr] No local/usenet client tag configured — cannot route to local: {series.get('title')}")
            return series
        tags = list(series.get('tags', []))
        changed = False
        if debrid_tag is not None and debrid_tag in tags:
            tags.remove(debrid_tag)
            changed = True
        # When using usenet tag, remove stale local tag to keep routing clean
        if usenet_tag is not None and local_tag is not None and local_tag in tags:
            tags.remove(local_tag)
            changed = True
        if target_tag not in tags:
            tags.append(target_tag)
            changed = True
        if not changed:
            return series
        series_copy = dict(series, tags=tags)
        result = self._put(f'/api/v3/series/{series["id"]}', series_copy)
        if result:
            label = 'usenet' if usenet_tag is not None else 'local'
            logger.info(f"[sonarr] Routed to {label}: {series.get('title')}")
            return result
        logger.warning(f"[sonarr] Failed to update routing tags for: {series.get('title')}")
        return series

    def lookup_series(self, title=None, tmdb_id=None):
        """Find a series by title or TMDB ID.

        Returns the first match dict, or None.
        """
        if tmdb_id:
            result = self._get('/api/v3/series/lookup', {'term': f'tmdb:{tmdb_id}'})
        elif title:
            result = self._get('/api/v3/series/lookup', {'term': title})
        else:
            return None

        if isinstance(result, list) and result:
            return result[0]
        return None

    def get_series(self, series_id, strict=False):
        """Get a series already in Sonarr by its internal ID.

        *strict*: raise ArrUnavailable when Sonarr doesn't answer.
        """
        return self._get(f'/api/v3/series/{series_id}', strict=strict)

    def get_profile_id_for_series(self, series_id):
        """Return the quality profile ID assigned to a series, or None.

        Convenience wrapper around ``get_series`` that extracts the series
        record's ``qualityProfileId`` field; used by the compromise engine
        to look up which tier list to consult.
        """
        return self._profile_id_from_record(self.get_series(series_id))

    def get_all_series(self, strict=False):
        """Get all series currently in Sonarr.

        *strict*: raise ArrUnavailable when the arr doesn't answer instead
        of returning [].
        """
        return _as_list(self._get('/api/v3/series', strict=strict), strict, 'sonarr', 'series list')

    def find_series_in_library(self, tmdb_id=None, title=None, strict=False):
        """Check if a series is already added to Sonarr.

        When both tmdb_id and title are provided, prefers a match on both
        criteria before falling back to single-criterion matches.
        Returns the series dict if found, None otherwise.  *strict*: raise
        ArrUnavailable when Sonarr doesn't answer instead of returning None.
        """
        all_series = self.get_all_series(strict=strict)
        if tmdb_id and title:
            for s in all_series:
                if s.get('tmdbId') == tmdb_id and s.get('title', '').lower() == title.lower():
                    return s
        for s in all_series:
            if tmdb_id and s.get('tmdbId') == tmdb_id:
                return s
            if title and s.get('title', '').lower() == title.lower():
                return s
        return None

    def add_series(self, lookup_result, tags=None):
        """Add a series to Sonarr from a lookup result.

        Uses the first available root folder and quality profile.
        Returns the added series dict or None.
        """
        root_folders = self._get('/api/v3/rootfolder') or []
        if not root_folders:
            logger.error("[sonarr] No root folders configured")
            return None

        quality_profiles = self._get('/api/v3/qualityprofile') or []
        if not quality_profiles:
            logger.error("[sonarr] No quality profiles configured")
            return None

        body = {
            'title': lookup_result.get('title'),
            'tvdbId': lookup_result.get('tvdbId'),
            'tmdbId': lookup_result.get('tmdbId'),
            'imdbId': lookup_result.get('imdbId'),
            'titleSlug': lookup_result.get('titleSlug'),
            'images': lookup_result.get('images', []),
            'seasons': lookup_result.get('seasons', []),
            'qualityProfileId': quality_profiles[0]['id'],
            'rootFolderPath': root_folders[0]['path'],
            'monitored': True,
            'tags': tags or [],
            'addOptions': {
                'searchForMissingEpisodes': False,
            },
        }
        return self._post('/api/v3/series', body)

    def get_episodes(self, series_id, strict=False):
        """Get all episodes for a series.

        *strict*: raise ArrUnavailable when Sonarr doesn't answer.
        """
        return _as_list(self._get('/api/v3/episode', {'seriesId': series_id}, strict=strict),
                        strict, 'sonarr', 'episode list')

    def move_series(self, series_ids, root_folder):
        """Sonarr counterpart of ``RadarrClient.move_movies``: with the
        current root this renames each series folder to Sonarr's format."""
        return self._put('/api/v3/series/editor', {
            'seriesIds': list(series_ids), 'rootFolderPath': root_folder, 'moveFiles': True})

    def set_series_path(self, series, new_path):
        """Point a series at *new_path*, moving its files there."""
        return self._put(f'/api/v3/series/{series["id"]}?moveFiles=true', dict(series, path=new_path))

    def get_episode_files(self, series_id, strict=False):
        """Get all episode files (with their ``path``) for a series.

        *strict*: raise ArrUnavailable when Sonarr doesn't answer.
        """
        return _as_list(self._get('/api/v3/episodefile', {'seriesId': series_id}, strict=strict),
                        strict, 'sonarr', 'episode file list')

    def queued_episodes(self):
        """``{(series id, season, episode)}`` of every episode whose download
        is on its way into Sonarr (``_queue_active``) — about to be imported,
        so not to be linked too.  Raises ArrUnavailable when Sonarr doesn't
        answer."""
        out = set()
        for r in self._queue_records({'includeEpisode': 'true'}):
            if not _queue_active(r):
                continue
            ep = r.get('episode') or {}
            key = (r.get('seriesId'), ep.get('seasonNumber'), ep.get('episodeNumber'))
            if None not in key:
                out.add(key)
        return out

    _MEDIA_ID_KEY = 'seriesId'

    def _searched_ids(self, name, body):
        # SeriesSearch, SeasonSearch, MissingEpisodeSearch (what an add with
        # "search for missing" can queue) — any search naming the series
        if str(name or '').endswith('Search') and body.get('seriesId') is not None:
            return {body['seriesId']}
        return set()
    _QUEUE_UNKNOWN_PARAM = 'includeUnknownSeriesItems'

    def _media_record(self, media_id):
        return self.get_series(media_id) if media_id is not None else None

    def _display_title(self, record, media_id):
        if not record:
            return f'series {media_id}'
        # Sonarr titles a reboot "Dark Matter (2024)" itself.
        title = record.get('title') or f'series {media_id}'
        year = record.get('year')
        return title if not year or f'({year})' in title else f'{title} ({year})'

    def _import_landed(self, target, files):
        episodes = self._get('/api/v3/episode', {'seriesId': target.get('id')})
        if not isinstance(episodes, list):
            return None
        has = {e.get('id') for e in episodes if isinstance(e, dict) and e.get('hasFile')}
        return all(i in has for f in files for i in f['episodeIds'])

    def _redirect_files(self, output_path, download_id, target, bases, grabs):
        """Every file must be named for the grabbed series (*bases*, and its
        year when the name has one) and parse to grabbed episodes that have
        no file yet, each episode once —
        a ManualImport skips Sonarr's upgrade checks, so it must never
        replace a file.  Scene-numbered series are left alone: their file
        numbers needn't be Sonarr's."""
        if target.get('useSceneNumbering'):
            return []
        wanted = {g.get('episodeId') for g in grabs
                  if g.get('seriesId') == target.get('id')
                  and g.get('episodeId') is not None}
        episodes = self._get('/api/v3/episode', {'seriesId': target.get('id')})
        if not isinstance(episodes, list):
            return None
        by_number = {(e.get('seasonNumber'), e.get('episodeNumber')): e
                     for e in episodes if isinstance(e, dict)}
        candidates = self._get('/api/v3/manualimport',
                               {'folder': output_path, 'filterExistingFiles': 'false'},
                               timeout=_RELEASE_TIMEOUT)
        if not isinstance(candidates, list):
            return None
        files = []
        seen = set()
        for c in candidates:
            if not isinstance(c, dict) or not c.get('path'):
                return []
            # Parsed by name alone: the candidate's own episodes belong to
            # the series it was misfiled under, which may lack this season.
            parsed = self._get('/api/v3/parse', {'title': _path_basename(c['path'])})
            if parsed is None:
                return None
            info = parsed.get('parsedEpisodeInfo') if isinstance(parsed, dict) else None
            info = info if isinstance(info, dict) else {}
            numbers = info.get('episodeNumbers') or []
            name = info.get('seriesTitleInfo') if isinstance(info.get('seriesTitleInfo'), dict) else {}
            year = name.get('year') or 0
            if (_norm_title(name.get('titleWithoutYear') or info.get('seriesTitle')) not in bases
                    or (year and target.get('year') and year != target['year'])
                    or info.get('seasonNumber') is None or not numbers):
                return []
            ids = []
            for n in numbers:
                ep = by_number.get((info['seasonNumber'], n))
                if (ep is None or ep.get('id') not in wanted or ep.get('hasFile')
                        or ep.get('id') in seen):
                    return []
                seen.add(ep['id'])
                ids.append(ep['id'])
            files.append({'path': c['path'], 'seriesId': target.get('id'),
                          'episodeIds': ids,
                          'quality': c.get('quality'),
                          'languages': c.get('languages') or [],
                          'releaseGroup': c.get('releaseGroup'),
                          'downloadId': download_id})
        return files

    def get_episode_releases(self, episode_id, strict=False):
        """Fetch available releases for an episode from all indexers.

        Uses a longer timeout because this queries all indexers synchronously.
        Returns list of release dicts, or empty list on failure (*strict*:
        raise ArrUnavailable when the arr doesn't answer).
        """
        result = self._get('/api/v3/release', {'episodeId': episode_id},
                           timeout=_RELEASE_TIMEOUT, strict=strict)
        return _as_list(result, strict, 'sonarr', 'release search')

    def push_release(self, release):
        """Push a release for manual download, bypassing quality cutoff.

        Args:
            release: Release dict from get_episode_releases/get_movie_releases.

        Returns the response dict or None on failure.
        """
        return self._post('/api/v3/release', release)

    def _grab_debrid_release(self, episode_id, season_number=None, title='', seen_guids=None):
        """Interactive search + force grab of a torrent release for an episode.

        Used when prefer_debrid=True and the episode already has a file at
        cutoff quality.  Normal EpisodeSearch won't grab because the file
        isn't an upgrade — this bypasses the cutoff by doing an interactive
        search and manually pushing the best torrent release.

        Respects Sonarr's profile: releases rejected for reasons other than
        cutoff-met (quality tier not allowed, custom-format score below
        minimum, etc.) are excluded, and the remaining candidates are
        sorted by (customFormatScore desc, seeders desc) so the user's
        profile scoring picks the winner.  Filters by season_number because
        Sonarr returns releases for ALL seasons, not just the requested
        episode's season.  Skips releases already in seen_guids to avoid
        pushing the same season pack twice.

        Returns the pushed release's identifier (guid/infoHash/title) on
        success, or None on failure.
        """
        releases = self.get_episode_releases(episode_id)
        if not releases:
            logger.debug(f"[sonarr] No releases found for episode {episode_id}")
            return None
        _seen = seen_guids or set()
        torrents = [
            r for r in releases
            if r.get('protocol') == 'torrent'
            and (season_number is None
                 or r.get('seasonNumber') in (season_number, 0, None))
            and _release_identifier(r) is not None
            and r.get('guid') not in _seen
            and r.get('infoHash') not in _seen
            and _force_grab_eligible(r)
        ]
        if not torrents:
            logger.debug(f"[sonarr] No eligible torrent releases for episode {episode_id} S{season_number or '?'}")
            return None
        torrents.sort(key=_force_grab_sort_key, reverse=True)
        best = torrents[0]
        result = self.push_release(best)
        if result is not None:
            size_gb = round((best.get('size') or 0) / 1024**3, 2)
            logger.info(
                f"[sonarr] Force-grabbed debrid release for {title or f'episode {episode_id}'}: "
                f"{best.get('title', '?')} "
                f"(score={_log_val(best.get('customFormatScore'))}, "
                f"seeders={_log_val(best.get('seeders'))}, "
                f"size={size_gb}GB)"
            )
            return _release_identifier(best)
        logger.warning(f"[sonarr] Failed to push release for episode {episode_id}")
        return None

    def get_episode_id(self, series_title, season_number, episode_number, strict=False,
                       series=None):
        """Find a Sonarr episode ID by series title and S/E numbers.

        Returns the episode ID int, or None.  *strict*: raise ArrUnavailable
        when Sonarr doesn't answer instead of returning None.  *series*: an
        already-fetched series record, skipping the library lookup.
        """
        if series is None:
            series = self.find_series_in_library(title=series_title, strict=strict)
        if not series:
            return None
        # Use season filter to avoid fetching all episodes for long-running shows
        episodes = _as_list(self._get('/api/v3/episode', {
            'seriesId': series['id'],
            'seasonNumber': season_number,
        }, strict=strict), strict, 'sonarr', 'episode list')
        for ep in episodes:
            if ep.get('episodeNumber') == episode_number:
                return ep.get('id')
        return None

    def get_recent_grabs(self, page_size=50):
        """Fetch recent 'grabbed' history events.

        Returns list of history records with eventType='grabbed'.
        Filters client-side for compatibility with all Sonarr/Radarr versions.
        """
        result = self._get('/api/v3/history', {
            'pageSize': page_size,
            'sortKey': 'date',
            'sortDirection': 'descending',
        })
        if result and isinstance(result, dict):
            return [r for r in result.get('records', [])
                    if isinstance(r, dict) and r.get('eventType') == 'grabbed']
        return []

    def search_episodes(self, episode_ids, media_title=None, cause=None):
        """Trigger a search for specific episodes by their Sonarr episode IDs.

        Args:
            episode_ids: list of Sonarr episode ids.
            media_title: canonical show name for the activity feed.
            cause: cause slug from utils.history (CAUSE_*). Callers should
                pass the reason they are firing the search so the UI can
                explain why it ran (scheduled retry, user click, etc.).

        Returns the command dict or None.
        """
        if not episode_ids:
            return None
        result = self._post('/api/v3/command', {
            'name': 'EpisodeSearch',
            'episodeIds': episode_ids,
        })
        if result and _history:
            from utils import retry_counter
            meta = {'arr_service': 'sonarr',
                    'command_id': result.get('id'),
                    'episode_count': len(episode_ids)}
            if cause:
                meta['cause'] = cause
            # Track retries per (series, season) when possible; fall back to
            # the episode-id tuple.  Only meaningful for repeat-retry causes.
            if cause in _RETRY_COUNTED_CAUSES:
                key_id = ('episodes', tuple(sorted(episode_ids)))
                count, first_ts = retry_counter.bump('sonarr', key_id)
                meta['cycle_n'] = count
                meta['cycle_first_ts'] = first_ts
            _history.log_event('search_triggered', f'Sonarr episodes {episode_ids}',
                               source='arr',
                               detail=f'Sonarr search — {len(episode_ids)} episode' + ('s' if len(episode_ids) != 1 else ''),
                               meta=meta,
                               media_title=media_title)
        return result

    # Episodes per EpisodeSearch command.  A long list goes out as several
    # commands rather than one SeriesSearch: a SeriesSearch names no episodes,
    # so Sonarr would also search specials and upgrades for episodes that
    # already have a file.
    _MISSING_SEARCH_CHUNK = 50

    def search_missing_episodes(self, title, tmdb_id=None, prefer_debrid=None):
        """Search for every monitored, aired, missing episode of a series
        already in Sonarr (the Stuck tab's Retry for a show — the movie
        counterpart is ``RadarrClient.ensure_and_search``).

        Never adds a series and never changes monitoring: an unmonitored
        series or episode is the user's choice and is left alone.  Specials
        (season 0) are skipped, as are episodes that haven't aired.

        *prefer_debrid* routes the search like ``ensure_and_search`` does
        (True: blackhole, False: local/usenet, None: tags untouched) — only
        once there is something to search.  A title Sonarr doesn't list
        under that exact name still matches when exactly one series has
        the same normalised name (punctuation, accents, a trailing year).

        Returns a result dict with ``status``: 'sent' (search started),
        'nothing' (in Sonarr, nothing to search) or 'error'.
        """
        try:
            series = self.find_series_in_library(tmdb_id=tmdb_id, title=title, strict=True)
        except ArrUnavailable:
            return {'status': 'error', 'service': 'sonarr', 'message': 'Sonarr did not answer'}
        if not series:
            try:
                from utils.library import _norm_for_matching, normalize_title
                want = _norm_for_matching(normalize_title(title))
                same = [s for s in self.get_all_series(strict=True)
                        if want and _norm_for_matching(normalize_title(s.get('title') or '')) == want]
            except ArrUnavailable:
                return {'status': 'error', 'service': 'sonarr', 'message': 'Sonarr did not answer'}
            if len(same) == 1:               # two same-named series: don't guess
                series = same[0]
        if not series:
            return {'status': 'error', 'service': 'sonarr',
                    'message': f'{title} is not in Sonarr'}
        name = series.get('title') or title
        if not series.get('monitored'):
            return {'status': 'nothing', 'service': 'sonarr',
                    'message': f'{name} is unmonitored in Sonarr — not searched'}
        try:
            episodes = self.get_episodes(series['id'], strict=True)
        except ArrUnavailable:
            return {'status': 'error', 'service': 'sonarr', 'message': 'Sonarr did not answer'}
        now = datetime.datetime.now(datetime.timezone.utc)
        wanted = []
        for ep in episodes:
            if not ep.get('monitored') or ep.get('hasFile') or not ep.get('seasonNumber'):
                continue
            aired = ep.get('airDateUtc')
            try:
                aired_dt = datetime.datetime.fromisoformat(str(aired).replace('Z', '+00:00'))
                if aired_dt.tzinfo is None:
                    aired_dt = aired_dt.replace(tzinfo=datetime.timezone.utc)
            except (ValueError, TypeError):
                continue                      # no air date: not out yet
            if aired_dt > now or ep.get('id') is None:
                continue
            wanted.append(ep['id'])
        if not wanted:
            return {'status': 'nothing', 'service': 'sonarr',
                    'message': f'{name} has no monitored missing episodes in Sonarr'}
        if prefer_debrid is True:
            series = self._ensure_debrid_routing(series) or series
        elif prefer_debrid is False:
            series = self._ensure_local_routing(series) or series
        from utils.history import CAUSE_USER_TRIGGERED_SEARCH
        cmd, sent = None, 0
        for i in range(0, len(wanted), self._MISSING_SEARCH_CHUNK):
            chunk = wanted[i:i + self._MISSING_SEARCH_CHUNK]
            result = self.search_episodes(chunk, media_title=name, cause=CAUSE_USER_TRIGGERED_SEARCH)
            if not result:
                break                     # Sonarr stopped answering: report what went out
            cmd = cmd or result
            sent += len(chunk)
        if not cmd:
            return {'status': 'error', 'service': 'sonarr',
                    'message': 'Failed to trigger episode search'}
        return {'status': 'sent', 'service': 'sonarr', 'searched_count': sent,
                'message': f'Searching for {sent} of {len(wanted)} missing episode(s) of {name}'
                           if sent < len(wanted) else f'Searching for {sent} missing episode(s) of {name}',
                'command_id': cmd.get('id')}

    def rescan_series(self, series_id, media_title=None, cause=None,
                      prior_event_id=None):
        """Trigger a disk rescan for a series so Sonarr picks up new files.

        Args:
            cause: cause slug (CAUSE_POST_SYMLINK_RESCAN etc.).
            prior_event_id: id of the event that motivated this rescan
                (e.g. the symlink_created event) so the UI can chain them.
        """
        result = self._post('/api/v3/command', {
            'name': 'RescanSeries',
            'seriesId': series_id,
        })
        if result and _history:
            meta = {'arr_service': 'sonarr', 'command_id': result.get('id')}
            if cause:
                meta['cause'] = cause
            if prior_event_id:
                meta['prior_event_id'] = prior_event_id
            _history.log_event('rescan_triggered', f'Sonarr series {series_id}',
                               source='arr', detail='Sonarr rescan',
                               meta=meta,
                               media_title=media_title)
        return result

    def ensure_and_search(self, title, tmdb_id, season_number, episode_numbers,
                          prefer_debrid=None, respect_monitored=False, skip_has_file=False,
                          add_missing=True, cause=None, aired_only=False):
        """High-level: ensure series exists in Sonarr, then search for episodes.

        Args:
            title: Show title for lookup
            tmdb_id: TMDB ID (preferred for matching)
            season_number: Season number to search
            episode_numbers: List of episode numbers within the season
            prefer_debrid: True=route via blackhole, False=route locally, None=don't touch
            respect_monitored: When True, drop episodes with ``monitored=False`` from
                the target set before searching.  Used by the unconditional gap-fill
                reconcile so an explicit user-unmonitored episode isn't re-searched.
            skip_has_file: When True, only search episodes Sonarr has no file
                for.  Used by gap-fill: an episode with a file isn't missing,
                and searching it lets Sonarr hunt an upgrade — re-grabbing it
                every pass when the library can't see the file.
            add_missing: When False, a series not in Sonarr is not added —
                returns ``not_in_arr``.  Background scans pass False: what the
                library found on a debrid is no proof the user wants the show
                (a same-name show's packs added the wrong series this way).
            cause: ``CAUSE_*`` slug recorded on the search it triggers, so the
                Activity page can say why it ran.
            aired_only: When True, episodes Sonarr says haven't aired yet are
                left out.  Background searches pass it: before the air time
                all there is to find is fakes.

        Returns dict with status info, or raises on failure.
        """
        # Check if already in Sonarr.  Without adding, an unanswered lookup
        # must not read as "not in Sonarr".
        try:
            series = self.find_series_in_library(tmdb_id=tmdb_id, title=title,
                                                 strict=not add_missing)
        except ArrUnavailable as e:
            return {'status': 'error', 'service': 'sonarr', 'message': f'Sonarr unreachable: {e}'}
        if not series and not add_missing:
            logger.info(f"[sonarr] {title} is not in Sonarr — not adding it from a background search")
            return {'status': 'not_in_arr', 'service': 'sonarr',
                    'message': f'Sonarr has no series matching {title!r} — add it there '
                               f'(or use Download) to search'}

        just_added = False
        if not series:
            # Look up and add
            lookup = self.lookup_series(title=title, tmdb_id=tmdb_id)
            if not lookup:
                return {'status': 'error', 'message': f'Series not found: {title}'}

            add_tags = []
            if prefer_debrid is True:
                tag_id = self._get_blackhole_tag_id()
                if tag_id is not None:
                    add_tags.append(tag_id)
            elif prefer_debrid is False:
                usenet_id = self._get_usenet_tag_id()
                tag_id = usenet_id if usenet_id is not None else self._get_local_tag_id()
                if tag_id is not None:
                    add_tags.append(tag_id)
            else:
                # No preference — default to local tag so standard clients work
                tag_id = self._get_local_tag_id()
                if tag_id is not None:
                    add_tags.append(tag_id)
            series = self.add_series(lookup, tags=add_tags)
            if not series:
                # Race condition: may have been added between find and add
                series = self.find_series_in_library(tmdb_id=tmdb_id, title=title)
                if not series:
                    return {'status': 'error', 'message': f'Failed to add series to Sonarr: {title}'}
                logger.info(f"[sonarr] Series already existed (race): {title} (ID: {series.get('id')})")
                just_added = True
            else:
                logger.info(f"[sonarr] Added series: {title} (ID: {series.get('id')})")
                just_added = True

        series_id = series.get('id')
        if series_id is None:
            return {'status': 'error', 'message': f'Sonarr returned series without ID for: {title}'}

        # Route downloads through the correct client
        if prefer_debrid is True:
            series = self._ensure_debrid_routing(series)
        elif prefer_debrid is False:
            series = self._ensure_local_routing(series)

        # Get episodes and find the ones we want
        episodes = self.get_episodes(series_id)
        target_ids = []
        has_file_ids = []
        no_file_ids = []
        ep_number = {}  # episode id -> episode number, for 'searched_episodes'
        matched_any = False  # saw a requested (season, episode) regardless of monitor filter
        unaired = 0
        for ep in episodes:
            if (ep.get('seasonNumber') == season_number
                    and ep.get('episodeNumber') in episode_numbers):
                matched_any = True
                if respect_monitored and not ep.get('monitored'):
                    continue
                if aired_only and _airs_later(ep):
                    unaired += 1
                    continue
                ep_id = ep.get('id')
                if ep_id is not None:
                    ep_number[ep_id] = ep.get('episodeNumber')
                    target_ids.append(ep_id)
                    if ep.get('hasFile'):
                        has_file_ids.append(ep_id)
                    else:
                        no_file_ids.append(ep_id)

        if not target_ids:
            if just_added:
                return {
                    'status': 'pending',
                    'service': 'sonarr',
                    'message': f'Added {title} to Sonarr — episode data is loading. Try again in a moment.',
                }
            if unaired:
                return {
                    'status': 'skipped',
                    'service': 'sonarr',
                    'message': f"Requested episodes of {title} S{season_number:02d} haven't aired yet",
                }
            # Distinguish "all matched episodes were unmonitored" (respect user
            # intent — caller must not treat as error) from "nothing matched at
            # all" (probably wrong season/episode numbers — genuine error).
            if respect_monitored and matched_any:
                return {
                    'status': 'skipped',
                    'service': 'sonarr',
                    'message': f'All requested episodes of {title} S{season_number:02d} are unmonitored',
                }
            return {
                'status': 'error',
                'message': f'No matching episodes found in Sonarr for S{season_number:02d}',
            }

        if skip_has_file and has_file_ids:
            if not no_file_ids:
                return {
                    'status': 'skipped',
                    'service': 'sonarr',
                    'message': f'All requested episodes of {title} S{season_number:02d} already have files in Sonarr',
                }
            target_ids, has_file_ids = no_file_ids, []

        # Clear any stale queue items for this series before searching
        self._clear_unavailable_queue_items(series_id)

        # When prefer_debrid is set and episodes already have files, Sonarr's
        # automatic search won't grab because the existing files meet the
        # quality cutoff.  Use interactive search + manual push to bypass it.
        # Grabs each episode individually, deduplicating by GUID so season
        # packs are only pushed once.
        if prefer_debrid is True and has_file_ids:
            grabbed = 0
            seen_guids = set()
            for hf_id in has_file_ids:
                result_guid = self._grab_debrid_release(
                    hf_id, season_number=season_number,
                    title=f'{title} S{season_number:02d}', seen_guids=seen_guids,
                )
                if result_guid:
                    grabbed += 1
                    seen_guids.add(result_guid)
            # Search any episodes without files normally
            if no_file_ids:
                self.search_episodes(no_file_ids, media_title=title, cause=cause)
            if grabbed:
                return {
                    'status': 'sent',
                    'service': 'sonarr',
                    'grabbed': grabbed,
                    'message': f'Force-grabbed {grabbed} debrid release(s) for {title} S{season_number:02d}',
                }
            # All interactive grabs failed — no_file_ids already searched above,
            # only re-search has_file episodes as last resort.
            cmd = self.search_episodes(has_file_ids, media_title=title, cause=cause)
            return {
                'status': 'sent',
                'service': 'sonarr',
                'message': f'Searching for {len(target_ids)} episode(s) of {title} S{season_number:02d}',
                'command_id': cmd.get('id') if cmd else None,
            }

        # Trigger search
        cmd = self.search_episodes(target_ids, media_title=title, cause=cause)
        if cmd is None:
            return {'status': 'error', 'message': 'Failed to trigger episode search'}

        return {
            'searched_episodes': sorted(ep_number[i] for i in target_ids),
            'status': 'sent',
            'service': 'sonarr',
            'message': f'Searching for {len(target_ids)} episode(s) of {title} S{season_number:02d}',
            'command_id': cmd.get('id'),
        }

    def _clear_unavailable_queue_items(self, series_id):
        """Remove 'downloadClientUnavailable' queue items for the given series.

        Only removes items that have been stuck for at least 2 minutes to avoid
        deleting transiently unavailable items that may self-heal.
        """
        queue = self._get('/api/v3/queue', {'pageSize': 1000})
        if not queue:
            return
        # naive UTC, to compare with the arr's 'added' (parsed with its Z stripped)
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        for r in queue.get('records', []):
            if (r.get('status') == 'downloadClientUnavailable'
                    and r.get('seriesId') == series_id):
                added = r.get('added', '')
                try:
                    added_dt = datetime.datetime.fromisoformat(added.rstrip('Z'))
                    if (now - added_dt).total_seconds() < 120:
                        continue
                except (ValueError, TypeError, AttributeError):
                    pass
                item_id = r.get('id')
                if item_id is None:
                    continue
                title = r.get('title', '?')[:60]
                result = self._delete(f'/api/v3/queue/{item_id}',
                                      {'removeFromClient': 'true', 'blocklist': 'false'})
                if result is not None:
                    logger.info(f"[sonarr] Removed stale queue item '{title}'")
                else:
                    logger.warning(f"[sonarr] Failed to remove stale queue item '{title}'")

    def delete_episode_file(self, file_id):
        """Delete an episode file by its Sonarr file ID."""
        return self._delete(f'/api/v3/episodefile/{file_id}')

    def remove_episodes(self, title, tmdb_id, season_number, episode_numbers):
        """High-level: remove episode files via Sonarr.

        Finds the series, identifies episode files for the requested
        season/episodes, and deletes them through Sonarr's API.
        """
        series = self.find_series_in_library(tmdb_id=tmdb_id, title=title)
        if not series:
            return {'status': 'error', 'message': f'Series not found in Sonarr: {title}'}

        series_id = series.get('id')
        if series_id is None:
            return {'status': 'error', 'message': 'Sonarr returned series without ID'}

        episodes = self.get_episodes(series_id)
        file_ids = set()
        for ep in episodes:
            if (ep.get('seasonNumber') == season_number
                    and ep.get('episodeNumber') in episode_numbers
                    and ep.get('hasFile')
                    and ep.get('episodeFileId')):
                file_ids.add(ep['episodeFileId'])

        if not file_ids:
            return {
                'status': 'error',
                'message': f'No files found in Sonarr for {title} S{season_number:02d}',
            }

        deleted = 0
        for fid in file_ids:
            result = self.delete_episode_file(fid)
            if result is not None:
                deleted += 1

        if deleted == 0:
            return {'status': 'error', 'message': 'Failed to remove files via Sonarr'}

        return {
            'status': 'removed',
            'service': 'sonarr',
            'message': f'Removed {deleted} episode(s) via Sonarr',
            'removed': deleted,
        }

    def delete_series(self, title, tmdb_id=None, delete_files=True):
        """Delete a series entirely from Sonarr."""
        series = self.find_series_in_library(tmdb_id=tmdb_id, title=title)
        if not series:
            return {'status': 'error', 'message': f'Series not found in Sonarr: {title}'}

        series_id = series.get('id')
        if series_id is None:
            return {'status': 'error', 'message': 'Sonarr returned series without ID'}

        params = {'deleteFiles': str(delete_files).lower()}
        result = self._delete(f'/api/v3/series/{series_id}', params=params)
        # _request returns {} for 204 No Content (success), None for errors
        if result is not None:
            return {
                'status': 'deleted',
                'service': 'sonarr',
                'message': f'Deleted {title} from Sonarr',
            }
        return {'status': 'error', 'message': 'Failed to delete series from Sonarr'}

    def audit_routing(self):
        """Re-audit download client and indexer routing tags.

        Resets cached tag state and re-runs discovery so any manual changes
        in Sonarr are detected and corrected. Fixes are logged individually
        by _discover_routing_tags. Also sweeps for series that were added
        without a routing tag (e.g. via Overseerr with empty tag config) and
        applies the debrid tag so their searches succeed.
        """
        self._blackhole_tag_id = None
        self._local_tag_id = None
        self._usenet_tag_id = None
        self._discover_routing_tags()
        self._audit_untagged_series()

    def clean_all_stale_queue_items(self, max_age_seconds=120):
        """Remove ALL downloadClientUnavailable queue items older than max_age.

        Unlike _clear_stale_queue_items (which targets specific client names),
        this sweeps the entire queue.

        Returns number of items removed.
        """
        queue = self._get('/api/v3/queue', {'pageSize': 1000, 'includeUnknownSeriesItems': 'true'})
        if not queue:
            return 0
        removed = 0
        now = datetime.datetime.now(datetime.timezone.utc)
        for r in queue.get('records', []):
            if r.get('status') != 'downloadClientUnavailable':
                continue
            added = r.get('added', '')
            try:
                added_dt = datetime.datetime.fromisoformat(added.replace('Z', '+00:00'))
                if (now - added_dt).total_seconds() < max_age_seconds:
                    continue
            except (ValueError, TypeError, AttributeError):
                continue  # Can't determine age — skip rather than delete
            item_id = r.get('id')
            if item_id is None:
                continue
            title = r.get('title', '?')[:60]
            result = self._delete(f'/api/v3/queue/{item_id}',
                                  {'removeFromClient': 'true', 'blocklist': 'false'})
            if result is not None:
                removed += 1
                logger.info(f"[sonarr] Cleaned stale queue item '{title}'")
            else:
                logger.warning(f"[sonarr] Failed to clean stale queue item '{title}'")
        return removed


# ---------------------------------------------------------------------------
# Radarr
# ---------------------------------------------------------------------------

class RadarrClient(_ArrClientBase):
    """Radarr v3 API client for movie acquisition."""

    def __init__(self, url=None, api_key=None):
        url = url or os.environ.get('RADARR_URL', '')
        api_key = api_key or load_secret_or_env('radarr_api_key') or ''
        super().__init__(url, api_key, 'radarr')
        self._blackhole_tag_id = None  # None=not looked up, _NOT_FOUND=not found
        self._local_tag_id = None
        self._usenet_tag_id = None

    def _add_auth(self, req):
        req.add_header('X-Api-Key', self._api_key)

    def test_connection(self):
        """Test API connectivity. Returns True if reachable."""
        result = self._get('/api/v3/system/status')
        return result is not None

    _USENET_IMPLEMENTATIONS = SonarrClient._USENET_IMPLEMENTATIONS

    def _get_or_create_tag(self, label):
        """Find an existing tag by label or create one. Returns tag ID or None."""
        with _tag_creation_lock:
            tags = self._get('/api/v3/tag') or []
            for t in tags:
                if t.get('label', '').lower() == label.lower():
                    return t['id']
            result = self._post('/api/v3/tag', {'label': label})
            if result and 'id' in result:
                logger.info(f"[radarr] Created tag '{label}' (ID: {result['id']})")
                return result['id']
            return None

    def _discover_routing_tags(self):
        """Discover tags used by download clients for routing.

        Identifies the blackhole tag, local tag, and usenet tag from existing
        clients. When a blackhole client exists, ensures all other enabled
        clients are tagged so they don't act as universal catch-alls that
        intercept downloads meant for the blackhole (debrid).

        Usenet clients get an additional 'usenet' tag so prefer-local routing
        can target usenet exclusively while keeping them available for
        untagged/local-tagged content.
        """
        if self._blackhole_tag_id is not None:
            return
        clients_raw = self._get('/api/v3/downloadclient')
        if clients_raw is None:
            return  # API error — leave uncached so next call retries
        self._blackhole_tag_id = _NOT_FOUND
        self._local_tag_id = _NOT_FOUND
        self._usenet_tag_id = _NOT_FOUND
        untagged_clients = []
        usenet_clients = []
        for c in clients_raw:
            if not c.get('enable'):
                continue
            impl = c.get('implementation', '')
            impl_lower = impl.lower()
            tags = c.get('tags', [])
            if impl_lower == 'torrentblackhole':
                if tags:
                    self._blackhole_tag_id = tags[0]
                    logger.debug(f"[radarr] Blackhole client uses tag {self._blackhole_tag_id}")
                else:
                    bh_tag = self._get_or_create_tag('debrid')
                    if bh_tag is not None:
                        updated = dict(c, tags=[bh_tag])
                        if self._put(f'/api/v3/downloadclient/{c["id"]}', updated):
                            self._blackhole_tag_id = bh_tag
                            logger.info(f"[radarr] Auto-tagged blackhole client '{c.get('name', '?')}' with debrid tag {bh_tag}")
                        else:
                            logger.warning(f"[radarr] Failed to auto-tag blackhole client '{c.get('name', '?')}'")
                    else:
                        logger.warning(f"[radarr] TorrentBlackhole client '{c.get('name', '?')}' has no tags — download routing will not work")
                continue
            if impl_lower in self._USENET_IMPLEMENTATIONS:
                usenet_clients.append(c)
            if not tags:
                untagged_clients.append(c)
                continue
            if impl_lower not in self._USENET_IMPLEMENTATIONS and self._local_tag_id is _NOT_FOUND:
                self._local_tag_id = tags[0]
                logger.debug(f"[radarr] Local torrent client ({impl}) uses tag {self._local_tag_id}")

        # No blackhole client found — no routing to fix
        if self._blackhole_tag_id is _NOT_FOUND:
            return

        # When a blackhole exists, untagged clients intercept debrid downloads.
        # Tag them with the local tag so debrid routing is exclusive.
        local_tag = self._local_tag_id if self._local_tag_id is not _NOT_FOUND else None
        tagged_client_ids = set()
        if untagged_clients:
            if local_tag is None:
                local_tag = self._get_or_create_tag('local')
                if local_tag is not None:
                    self._local_tag_id = local_tag
            if local_tag is not None:
                for c in untagged_clients:
                    c_name = c.get('name', c.get('implementation', '?'))
                    updated = dict(c, tags=[local_tag])
                    result = self._put(f'/api/v3/downloadclient/{c["id"]}', updated)
                    if result:
                        tagged_client_ids.add(c['id'])
                        logger.info(f"[radarr] Tagged untagged client '{c_name}' with local tag {local_tag} to prevent debrid interception")
                    else:
                        logger.warning(f"[radarr] Failed to tag client '{c_name}'")

        # Ensure usenet clients carry a dedicated 'usenet' tag so
        # prefer-local routing can target usenet exclusively.
        usenet_tag = None
        if usenet_clients:
            usenet_tag = self._get_or_create_tag('usenet')
            if usenet_tag is not None:
                self._usenet_tag_id = usenet_tag
                # Refresh local_tag in case it was just created above
                if local_tag is None:
                    local_tag = self._local_tag_id if self._local_tag_id is not _NOT_FOUND else None
                for c in usenet_clients:
                    c_tags = list(c.get('tags', []))
                    needed = []
                    if local_tag is not None and local_tag not in c_tags:
                        needed.append(local_tag)
                    if usenet_tag not in c_tags:
                        needed.append(usenet_tag)
                    if not needed:
                        continue
                    new_tags = c_tags + needed
                    c_name = c.get('name', c.get('implementation', '?'))
                    updated = dict(c, tags=new_tags)
                    if self._put(f'/api/v3/downloadclient/{c["id"]}', updated):
                        logger.info(f"[radarr] Ensured usenet client '{c_name}' has usenet tag {usenet_tag}")
                    else:
                        logger.warning(f"[radarr] Failed to update tags on usenet client '{c_name}'")

        # Fix indexer routing: tag usenet indexers with local+usenet tags,
        # and ensure torrent indexers are accessible for debrid-tagged content
        indexers_fixed = self._fix_indexer_routing(tagged_client_ids, local_tag, self._blackhole_tag_id, usenet_tag)

        # If torrent indexer tags were just corrected, re-search debrid-tagged
        # movies that previously failed (0 indexers were visible for them)
        if indexers_fixed:
            self._search_debrid_missing()

        # Clean up stale queue items from re-tagged clients
        if tagged_client_ids:
            tagged_client_names = {
                c['name'] for c in untagged_clients
                if c['id'] in tagged_client_ids and c.get('name')
            }
            if tagged_client_names:
                self._clear_stale_queue_items(tagged_client_names)

    def _fix_indexer_routing(self, tagged_client_ids, local_tag, debrid_tag=None, usenet_tag=None):
        """Fix indexer routing after auto-tagging download clients.

        1. Clear downloadClientId overrides pointing to newly-tagged clients
        2. Tag untagged usenet indexers with the local tag so they don't
           provide results for debrid-tagged movies
        3. Ensure torrent indexers with existing tags also carry the debrid
           tag so debrid-tagged movies can discover them

        Returns True if any torrent indexer tags were fixed (debrid tag added).
        """
        torrent_indexers_fixed = False
        indexers = self._get('/api/v3/indexer')
        if not indexers:
            return False
        for ix in indexers:
            ix_name = ix.get('name', '?')
            changed = False
            torrent_fix_pending = False
            updated = dict(ix)
            if updated.get('downloadClientId', 0) in tagged_client_ids:
                updated['downloadClientId'] = 0
                changed = True
                logger.debug(f"[radarr] Clearing downloadClientId on indexer '{ix_name}'")
            # Tag usenet indexers with local tag (and usenet tag if available)
            # so they only serve local/usenet-tagged movies, not debrid ones.
            if ix.get('protocol') == 'usenet' and local_tag is not None:
                existing_tags = list(updated.get('tags', []))
                desired = [local_tag]
                if usenet_tag is not None:
                    desired.append(usenet_tag)
                if not existing_tags:
                    updated['tags'] = desired
                    changed = True
                    logger.debug(f"[radarr] Tagging usenet indexer '{ix_name}' with tags {desired}")
                else:
                    missing = [t for t in desired if t not in existing_tags]
                    if missing:
                        updated['tags'] = existing_tags + missing
                        changed = True
                        logger.debug(f"[radarr] Adding tags {missing} to usenet indexer '{ix_name}'")
                    elif local_tag not in existing_tags:
                        logger.info(f"[radarr] Usenet indexer '{ix_name}' has existing tags {existing_tags} — verify it excludes debrid movies")
            # Ensure torrent indexers are accessible for debrid-tagged content.
            # Sonarr/Radarr v4 requires indexers to share a tag with the
            # movie — untagged indexers are NOT universal. Add the debrid tag
            # to untagged and auto-routing-only torrent indexers. Respect
            # user-configured tags by warning instead of overriding.
            if ix.get('protocol') == 'torrent' and debrid_tag is not None:
                existing_tags = updated.get('tags', [])
                if debrid_tag not in existing_tags:
                    auto_tags = {t for t in (local_tag, usenet_tag) if t is not None}
                    if not existing_tags or (local_tag is not None and set(existing_tags) <= auto_tags):
                        new_tags = set(existing_tags) | {debrid_tag}
                        if not existing_tags and local_tag is not None:
                            new_tags.add(local_tag)
                        updated['tags'] = list(new_tags)
                        changed = True
                        torrent_fix_pending = True
                        logger.debug(f"[radarr] Adding debrid tag to torrent indexer '{ix_name}' so debrid-tagged content can use it")
                    else:
                        torrent_fix_pending = False
                        logger.info(f"[radarr] Torrent indexer '{ix_name}' has tags {existing_tags} but not debrid — verify it should serve debrid content")
            else:
                torrent_fix_pending = False
            if changed:
                result = self._put(f'/api/v3/indexer/{ix["id"]}', updated)
                if result:
                    if torrent_fix_pending:
                        torrent_indexers_fixed = True
                    logger.info(f"[radarr] Fixed indexer routing for '{ix_name}'")
                else:
                    logger.warning(f"[radarr] Failed to fix indexer routing for '{ix_name}'")
        return torrent_indexers_fixed

    def _search_debrid_missing(self):
        """Trigger search for debrid-tagged movies missing files.

        Called once after torrent indexer tags are fixed so that previously
        failed searches (0 indexers visible) get retried.
        """
        debrid_tag = self._blackhole_tag_id
        if debrid_tag is None or debrid_tag is _NOT_FOUND:
            return
        movies = self._get('/api/v3/movie')
        if not movies:
            return
        missing_ids = [
            m['id'] for m in movies
            if debrid_tag in m.get('tags', [])
            and m.get('monitored')
            and not m.get('hasFile')
        ]
        if not missing_ids:
            return
        logger.info(f"[radarr] Searching {len(missing_ids)} debrid-tagged missing movie(s) after indexer routing fix")
        self._post('/api/v3/command', {'name': 'MoviesSearch', 'movieIds': missing_ids})

    def _audit_untagged_movies(self):
        """Find monitored movies with no routing tag and apply the debrid tag.

        Self-heals the silent-failure mode where Overseerr (or a direct
        Radarr-UI add) creates a movie with an empty tag list: torrent
        indexers tagged with a routing tag treat untagged movies as
        ineligible, so the post-add search returns "0 active indexers" and
        the movie sits idle forever.

        Considers a movie untagged iff its tag list shares no element with
        {debrid, local, usenet} — any routing tag is treated as a deliberate
        user choice and left alone. Unmonitored movies are also skipped.

        Capped at 25 per run to bound search pressure on Radarr.
        """
        if os.environ.get('ROUTING_AUTO_TAG_UNTAGGED', 'true').strip().lower() != 'true':
            return
        debrid_tag = self._blackhole_tag_id
        if debrid_tag is None or debrid_tag is _NOT_FOUND:
            return
        routing_tags = {debrid_tag}
        if self._local_tag_id not in (None, _NOT_FOUND):
            routing_tags.add(self._local_tag_id)
        if self._usenet_tag_id not in (None, _NOT_FOUND):
            routing_tags.add(self._usenet_tag_id)

        movies = self._get('/api/v3/movie')
        if not movies:
            return
        candidates = [
            m for m in movies
            if m.get('monitored')
            and routing_tags.isdisjoint(m.get('tags') or [])
        ]
        if not candidates:
            return

        max_batch = 25
        if len(candidates) > max_batch:
            logger.warning(
                f"[radarr] {len(candidates)} untagged monitored movies — "
                f"tagging first {max_batch} this cycle (remainder next run)"
            )
            candidates = candidates[:max_batch]

        # Direct PUT (see Sonarr counterpart for rationale — avoids response
        # shape fragility in _ensure_debrid_routing).
        tagged_ids = []
        for movie in candidates:
            new_tags = list(movie.get('tags') or []) + [debrid_tag]
            result = self._put(f'/api/v3/movie/{movie["id"]}', dict(movie, tags=new_tags))
            if result is None:
                logger.warning(f"[radarr] Failed to auto-tag untagged movie: {movie.get('title')}")
                continue
            logger.info(f"[radarr] Auto-tagged untagged movie with debrid tag: {movie.get('title')}")
            tagged_ids.append(movie['id'])

        if not tagged_ids:
            return

        search_ok = self._post('/api/v3/command', {'name': 'MoviesSearch', 'movieIds': tagged_ids}) is not None
        if not search_ok:
            logger.warning(f"[radarr] Failed to trigger search for {len(tagged_ids)} auto-tagged movie(s)")
        search_count = len(tagged_ids) if search_ok else 0

        logger.info(
            f"[radarr] Auto-tagged {len(tagged_ids)} untagged monitored movie(s) with debrid tag, "
            f"triggered {search_count} search(es)"
        )
        if _history:
            _history.log_event(
                'routing_repaired',
                f'Radarr auto-tagged {len(tagged_ids)} movie(s)',
                source='scheduler',
                detail=f'Applied debrid tag + triggered {search_count} search(es)',
                meta={'cause': 'routing_repaired',
                      'arr_service': 'radarr',
                      'tagged_count': len(tagged_ids),
                      'search_count': search_count},
            )

    def _clear_stale_queue_items(self, client_names):
        """Remove queue items stuck as unavailable for newly-tagged clients."""
        queue = self._get('/api/v3/queue', {'pageSize': 1000, 'includeUnknownMovieItems': 'true'})
        if not queue:
            return
        for r in queue.get('records', []):
            if (r.get('status') == 'downloadClientUnavailable'
                    and r.get('downloadClient') in client_names):
                item_id = r.get('id')
                if item_id is None:
                    continue
                title = r.get('title', '?')[:60]
                result = self._delete(f'/api/v3/queue/{item_id}', {'removeFromClient': 'true', 'blocklist': 'false'})
                if result is not None:
                    logger.info(f"[radarr] Removed stale queue item '{title}' (was assigned to re-tagged client)")
                else:
                    logger.warning(f"[radarr] Failed to remove stale queue item '{title}'")

    def _clear_unavailable_queue_items(self, movie_id):
        """Remove 'downloadClientUnavailable' queue items for the given movie.

        Only removes items that have been stuck for at least 2 minutes to avoid
        deleting transiently unavailable items that may self-heal.
        """
        queue = self._get('/api/v3/queue', {'pageSize': 1000})
        if not queue:
            return
        # naive UTC, to compare with the arr's 'added' (parsed with its Z stripped)
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        for r in queue.get('records', []):
            if (r.get('status') == 'downloadClientUnavailable'
                    and r.get('movieId') == movie_id):
                added = r.get('added', '')
                try:
                    added_dt = datetime.datetime.fromisoformat(added.rstrip('Z'))
                    if (now - added_dt).total_seconds() < 120:
                        continue
                except (ValueError, TypeError, AttributeError):
                    pass
                item_id = r.get('id')
                if item_id is None:
                    continue
                title = r.get('title', '?')[:60]
                result = self._delete(f'/api/v3/queue/{item_id}',
                                      {'removeFromClient': 'true', 'blocklist': 'false'})
                if result is not None:
                    logger.info(f"[radarr] Removed stale queue item '{title}'")
                else:
                    logger.warning(f"[radarr] Failed to remove stale queue item '{title}'")

    def _get_blackhole_tag_id(self):
        """Find the tag ID used by the TorrentBlackhole download client."""
        self._discover_routing_tags()
        return None if self._blackhole_tag_id is _NOT_FOUND else self._blackhole_tag_id

    def _get_local_tag_id(self):
        """Find the tag ID used by non-blackhole download clients."""
        self._discover_routing_tags()
        return None if self._local_tag_id is _NOT_FOUND else self._local_tag_id

    def _get_usenet_tag_id(self):
        """Find the tag ID used exclusively by usenet download clients."""
        self._discover_routing_tags()
        return None if self._usenet_tag_id is _NOT_FOUND else self._usenet_tag_id

    def _ensure_debrid_routing(self, movie):
        """Add debrid tag and remove local/usenet tags so downloads route through blackhole."""
        debrid_tag = self._get_blackhole_tag_id()
        local_tag = self._get_local_tag_id()
        usenet_tag = self._get_usenet_tag_id()
        if debrid_tag is None:
            logger.warning(f"[radarr] No blackhole tag configured — cannot route to debrid: {movie.get('title')}")
            return movie
        tags = list(movie.get('tags', []))
        changed = False
        if debrid_tag not in tags:
            tags.append(debrid_tag)
            changed = True
        if local_tag is not None and local_tag in tags:
            tags.remove(local_tag)
            changed = True
        if usenet_tag is not None and usenet_tag in tags:
            tags.remove(usenet_tag)
            changed = True
        if not changed:
            return movie
        movie_copy = dict(movie, tags=tags)
        result = self._put(f'/api/v3/movie/{movie["id"]}', movie_copy)
        if result:
            logger.info(f"[radarr] Routed to debrid: {movie.get('title')}")
            return result
        logger.warning(f"[radarr] Failed to update routing tags for: {movie.get('title')}")
        return movie

    def _ensure_local_routing(self, movie):
        """Route downloads to usenet (preferred) or any local client.

        When a usenet tag exists, applies usenet tag so only usenet clients
        and indexers handle the download.  Falls back to the local tag when
        no usenet client is configured.
        """
        debrid_tag = self._get_blackhole_tag_id()
        local_tag = self._get_local_tag_id()
        usenet_tag = self._get_usenet_tag_id()
        target_tag = usenet_tag if usenet_tag is not None else local_tag
        if target_tag is None and debrid_tag is None:
            return movie
        if target_tag is None:
            logger.warning(f"[radarr] No local/usenet client tag configured — cannot route to local: {movie.get('title')}")
            return movie
        tags = list(movie.get('tags', []))
        changed = False
        if debrid_tag is not None and debrid_tag in tags:
            tags.remove(debrid_tag)
            changed = True
        if usenet_tag is not None and local_tag is not None and local_tag in tags:
            tags.remove(local_tag)
            changed = True
        if target_tag not in tags:
            tags.append(target_tag)
            changed = True
        if not changed:
            return movie
        movie_copy = dict(movie, tags=tags)
        result = self._put(f'/api/v3/movie/{movie["id"]}', movie_copy)
        if result:
            label = 'usenet' if usenet_tag is not None else 'local'
            logger.info(f"[radarr] Routed to {label}: {movie.get('title')}")
            return result
        logger.warning(f"[radarr] Failed to update routing tags for: {movie.get('title')}")
        return movie

    def lookup_movie(self, title=None, tmdb_id=None):
        """Find a movie by title or TMDB ID.

        Returns the first match dict, or None.
        """
        if tmdb_id:
            result = self._get('/api/v3/movie/lookup', {'term': f'tmdb:{tmdb_id}'})
        elif title:
            result = self._get('/api/v3/movie/lookup', {'term': title})
        else:
            return None

        if isinstance(result, list) and result:
            return result[0]
        return None

    def get_all_movies(self, strict=False):
        """Get all movies currently in Radarr.

        *strict*: raise ArrUnavailable when the arr doesn't answer instead
        of returning [].
        """
        return _as_list(self._get('/api/v3/movie', strict=strict), strict, 'radarr', 'movie list')

    def get_movie(self, movie_id, strict=False):
        """Get a movie already in Radarr by its internal ID.

        *strict*: raise ArrUnavailable when Radarr doesn't answer.
        """
        return self._get(f'/api/v3/movie/{movie_id}', strict=strict)

    def move_movies(self, movie_ids, root_folder):
        """Move movies to *root_folder* via the movie editor — with the
        current root this renames each movie folder to Radarr's naming
        format.  Returns the API response (None on failure)."""
        return self._put('/api/v3/movie/editor', {
            'movieIds': list(movie_ids), 'rootFolderPath': root_folder, 'moveFiles': True})

    def set_movie_path(self, movie, new_path):
        """Point a movie at *new_path*, moving its files there."""
        return self._put(f'/api/v3/movie/{movie["id"]}?moveFiles=true', dict(movie, path=new_path))

    def queued_movie_ids(self):
        """Ids of movies whose download is on its way into Radarr
        (``_queue_active``) — about to be imported, so not to be linked too.
        Raises ArrUnavailable when Radarr doesn't answer."""
        return {r['movieId'] for r in self._queue_records()
                if r.get('movieId') is not None and _queue_active(r)}

    _MEDIA_ID_KEY = 'movieId'

    def _searched_ids(self, name, body):
        if str(name or '').endswith('Search'):      # MoviesSearch, ...
            return {i for i in body.get('movieIds') or () if i is not None}
        return set()
    _QUEUE_UNKNOWN_PARAM = 'includeUnknownMovieItems'

    def _media_record(self, media_id):
        return self.get_movie(media_id) if media_id is not None else None

    def _display_title(self, record, media_id):
        if not record:
            return f'movie {media_id}'
        title = record.get('title') or f'movie {media_id}'
        year = record.get('year')
        return f'{title} ({year})' if year else title

    def _import_landed(self, target, files):
        movie = self.get_movie(target.get('id'))
        if not isinstance(movie, dict):
            return None
        return bool(movie.get('hasFile'))

    def _redirect_files(self, output_path, download_id, target, bases, grabs):
        """A single file named for the grabbed movie (*bases*, and within a
        year of its year when the name has one), and only into a movie with
        no file yet — a ManualImport skips Radarr's upgrade checks."""
        if target.get('hasFile'):
            return []
        candidates = self._get('/api/v3/manualimport',
                               {'folder': output_path, 'filterExistingFiles': 'false'},
                               timeout=_RELEASE_TIMEOUT)
        if not isinstance(candidates, list):
            return None
        if (len(candidates) != 1 or not isinstance(candidates[0], dict)
                or not candidates[0].get('path')):
            return []
        c = candidates[0]
        parsed = self._get('/api/v3/parse', {'title': _path_basename(c['path'])})
        if parsed is None:
            return None
        info = parsed.get('parsedMovieInfo') if isinstance(parsed, dict) else None
        info = info if isinstance(info, dict) else {}
        names = info.get('movieTitles') or [info.get('movieTitle')]
        year = info.get('year') or 0
        if (not any(_norm_title(n) in bases for n in names)
                or (year and target.get('year') and abs(year - target['year']) > 1)):
            return []
        return [{'path': c['path'], 'movieId': target.get('id'),
                 'quality': c.get('quality'),
                 'languages': c.get('languages') or [],
                 'releaseGroup': c.get('releaseGroup'),
                 'downloadId': download_id}]

    def get_profile_id_for_movie(self, movie_id):
        """Return the quality profile ID assigned to a movie, or None.

        Convenience wrapper around ``get_movie`` that extracts the movie
        record's ``qualityProfileId`` field; mirrors Sonarr's
        ``get_profile_id_for_series``.
        """
        return self._profile_id_from_record(self.get_movie(movie_id))

    def find_movie_in_library(self, tmdb_id=None, title=None, strict=False):
        """Check if a movie is already added to Radarr.

        When both tmdb_id and title are provided, prefers a match on both
        criteria before falling back to single-criterion matches.
        Returns the movie dict if found, None otherwise.  *strict*: raise
        ArrUnavailable when Radarr doesn't answer instead of returning None.
        """
        all_movies = self.get_all_movies(strict=strict)
        if tmdb_id and title:
            for m in all_movies:
                if m.get('tmdbId') == tmdb_id and m.get('title', '').lower() == title.lower():
                    return m
        for m in all_movies:
            if tmdb_id and m.get('tmdbId') == tmdb_id:
                return m
            if title and m.get('title', '').lower() == title.lower():
                return m
        return None

    def add_movie(self, lookup_result, tags=None):
        """Add a movie to Radarr from a lookup result.

        Uses the first available root folder and quality profile.
        Returns the added movie dict or None.
        """
        root_folders = self._get('/api/v3/rootfolder') or []
        if not root_folders:
            logger.error("[radarr] No root folders configured")
            return None

        quality_profiles = self._get('/api/v3/qualityprofile') or []
        if not quality_profiles:
            logger.error("[radarr] No quality profiles configured")
            return None

        body = {
            'title': lookup_result.get('title'),
            'tmdbId': lookup_result.get('tmdbId'),
            'imdbId': lookup_result.get('imdbId'),
            'titleSlug': lookup_result.get('titleSlug'),
            'images': lookup_result.get('images', []),
            'year': lookup_result.get('year'),
            'qualityProfileId': quality_profiles[0]['id'],
            'rootFolderPath': root_folders[0]['path'],
            'monitored': True,
            'tags': tags or [],
            'addOptions': {
                'searchForMovie': True,
            },
        }
        return self._post('/api/v3/movie', body)

    def get_movie_releases(self, movie_id, strict=False):
        """Fetch available releases for a movie from all indexers.

        Uses a longer timeout because this queries all indexers synchronously.
        Returns list of release dicts, or empty list on failure (*strict*:
        raise ArrUnavailable when the arr doesn't answer).
        """
        result = self._get('/api/v3/release', {'movieId': movie_id},
                           timeout=_RELEASE_TIMEOUT, strict=strict)
        return _as_list(result, strict, 'radarr', 'release search')

    def push_release(self, release):
        """Push a release for manual download, bypassing quality cutoff."""
        return self._post('/api/v3/release', release)

    def _grab_debrid_release(self, movie_id, title=''):
        """Interactive search + force grab of a torrent release for a movie.

        Used when prefer_debrid=True and the movie already has a file at
        cutoff quality.  Bypasses the cutoff via manual push.

        Respects Radarr's profile: releases rejected for reasons other than
        cutoff-met (quality tier not allowed, custom-format score below
        minimum, etc.) are excluded, and the remaining candidates are
        sorted by (customFormatScore desc, seeders desc) so the user's
        profile scoring picks the winner.

        Returns True if a release was pushed, False otherwise.
        """
        releases = self.get_movie_releases(movie_id)
        if not releases:
            logger.debug(f"[radarr] No releases found for movie {movie_id}")
            return False
        torrents = [
            r for r in releases
            if r.get('protocol') == 'torrent'
            and _release_identifier(r) is not None
            and _force_grab_eligible(r)
        ]
        if not torrents:
            logger.debug(f"[radarr] No eligible torrent releases for movie {movie_id}")
            return False
        torrents.sort(key=_force_grab_sort_key, reverse=True)
        best = torrents[0]
        result = self.push_release(best)
        if result is not None:
            size_gb = round((best.get('size') or 0) / 1024**3, 2)
            logger.info(
                f"[radarr] Force-grabbed debrid release for {title or f'movie {movie_id}'}: "
                f"{best.get('title', '?')} "
                f"(score={_log_val(best.get('customFormatScore'))}, "
                f"seeders={_log_val(best.get('seeders'))}, "
                f"size={size_gb}GB)"
            )
            return True
        logger.warning(f"[radarr] Failed to push release for movie {movie_id}")
        return False

    def get_recent_grabs(self, page_size=50):
        """Fetch recent 'grabbed' history events.

        Returns list of history records with eventType='grabbed'.
        Filters client-side for compatibility with all Sonarr/Radarr versions.
        """
        result = self._get('/api/v3/history', {
            'pageSize': page_size,
            'sortKey': 'date',
            'sortDirection': 'descending',
        })
        if result and isinstance(result, dict):
            return [r for r in result.get('records', [])
                    if isinstance(r, dict) and r.get('eventType') == 'grabbed']
        return []

    def search_movie(self, movie_id, media_title=None, cause=None):
        """Trigger a search for a specific movie.

        Args:
            cause: cause slug (CAUSE_ROUTING_AUDIT_RETRY etc.) — drives the
                retry cycle counter and the UI explanation string.

        Returns the command dict or None.
        """
        result = self._post('/api/v3/command', {
            'name': 'MoviesSearch',
            'movieIds': [movie_id],
        })
        if result and _history:
            from utils import retry_counter
            meta = {'arr_service': 'radarr', 'command_id': result.get('id')}
            if cause:
                meta['cause'] = cause
            if cause in _RETRY_COUNTED_CAUSES:
                count, first_ts = retry_counter.bump('radarr', movie_id)
                meta['cycle_n'] = count
                meta['cycle_first_ts'] = first_ts
            _history.log_event('search_triggered', f'Radarr movie {movie_id}',
                               source='arr', detail='Radarr search',
                               meta=meta,
                               media_title=media_title)
        return result

    def rescan_movie(self, movie_id, media_title=None, cause=None,
                     prior_event_id=None):
        """Trigger a disk rescan for a movie so Radarr picks up new files."""
        result = self._post('/api/v3/command', {
            'name': 'RescanMovie',
            'movieId': movie_id,
        })
        if result and _history:
            meta = {'arr_service': 'radarr', 'command_id': result.get('id')}
            if cause:
                meta['cause'] = cause
            if prior_event_id:
                meta['prior_event_id'] = prior_event_id
            _history.log_event('rescan_triggered', f'Radarr movie {movie_id}',
                               source='arr', detail='Radarr rescan',
                               meta=meta,
                               media_title=media_title)
        return result

    def ensure_and_search(self, title, tmdb_id, prefer_debrid=None, respect_monitored=False,
                          skip_has_file=False, add_missing=True, cause=None):
        """High-level: ensure movie exists in Radarr, then trigger search.

        Args:
            title: Movie title for lookup
            tmdb_id: TMDB ID (preferred for matching)
            prefer_debrid: True=route via blackhole, False=route locally, None=don't touch
            respect_monitored: When True and the movie is already in Radarr with
                ``monitored=False``, return early without searching.  Used by the
                gap-fill reconcile to skip explicitly-unmonitored movies.
            skip_has_file: When True, don't search a movie Radarr already has a
                file for (gap-fill: it isn't missing; a search would only hunt
                an upgrade).  Mirrors the Sonarr flag.
            add_missing: When False, a movie not in Radarr is not added —
                returns ``not_in_arr`` (background scans; mirrors Sonarr).
            cause: ``CAUSE_*`` slug recorded on the search it triggers, so the
                Activity page can say why it ran.

        Returns dict with status info.
        """
        # Check if already in Radarr (an unanswered lookup without adding
        # must not read as "not in Radarr").
        try:
            movie = self.find_movie_in_library(tmdb_id=tmdb_id, title=title,
                                               strict=not add_missing)
        except ArrUnavailable as e:
            return {'status': 'error', 'service': 'radarr', 'message': f'Radarr unreachable: {e}'}

        if movie:
            if respect_monitored and not movie.get('monitored'):
                return {
                    'status': 'skipped',
                    'service': 'radarr',
                    'message': f'{title} is unmonitored — gap-fill respects user intent',
                }
            # Route downloads through the correct client before any search
            if prefer_debrid is True:
                movie = self._ensure_debrid_routing(movie)
            elif prefer_debrid is False:
                movie = self._ensure_local_routing(movie)
            if skip_has_file and movie.get('hasFile'):
                return {
                    'status': 'skipped',
                    'service': 'radarr',
                    'message': f'{title} already has a file in Radarr',
                }

            # Already in Radarr — skip search only if no routing preference
            if movie.get('hasFile') and prefer_debrid is None:
                return {
                    'status': 'exists',
                    'service': 'radarr',
                    'message': f'{title} already has a file in Radarr',
                }
            movie_id = movie.get('id')
            if movie_id is None:
                return {'status': 'error', 'message': 'Radarr returned movie without ID'}

            # Clear any stale queue items for this movie before searching
            self._clear_unavailable_queue_items(movie_id)

            # When prefer_debrid is set and movie already has a file, use
            # interactive search + manual push to bypass quality cutoff.
            if prefer_debrid is True and movie.get('hasFile'):
                grabbed = self._grab_debrid_release(movie_id, title=title)
                if grabbed:
                    return {
                        'status': 'sent',
                        'service': 'radarr',
                        'grabbed': 1,
                        'message': f'Force-grabbed debrid release for {title}',
                    }
                # Fall through to normal search as last resort

            cmd = self.search_movie(movie_id, media_title=title, cause=cause)
            if cmd is None:
                return {'status': 'error', 'message': 'Failed to trigger movie search'}
            return {
                'status': 'sent',
                'service': 'radarr',
                'message': f'Searching for {title}',
                'command_id': cmd.get('id'),
            }

        if not add_missing:
            logger.info(f"[radarr] {title} is not in Radarr — not adding it from a background search")
            return {'status': 'not_in_arr', 'service': 'radarr',
                    'message': f'Radarr has no movie matching {title!r} — add it there '
                               f'(or use Download) to search'}

        # Look up and add (addOptions.searchForMovie=True triggers immediate search)
        lookup = self.lookup_movie(title=title, tmdb_id=tmdb_id)
        if not lookup:
            return {'status': 'error', 'message': f'Movie not found: {title}'}

        add_tags = []
        if prefer_debrid is True:
            tag_id = self._get_blackhole_tag_id()
            if tag_id is not None:
                add_tags.append(tag_id)
        elif prefer_debrid is False:
            usenet_id = self._get_usenet_tag_id()
            tag_id = usenet_id if usenet_id is not None else self._get_local_tag_id()
            if tag_id is not None:
                add_tags.append(tag_id)
        else:
            tag_id = self._get_local_tag_id()
            if tag_id is not None:
                add_tags.append(tag_id)
        movie = self.add_movie(lookup, tags=add_tags)
        if not movie:
            # Race condition: may have been added between find and add
            movie = self.find_movie_in_library(tmdb_id=tmdb_id, title=title)
            if not movie:
                return {'status': 'error', 'message': f'Failed to add movie to Radarr: {title}'}
            logger.info(f"[radarr] Movie already existed (race): {title} (ID: {movie.get('id')})")
            # Apply routing to the race-found movie
            if prefer_debrid is True:
                movie = self._ensure_debrid_routing(movie)
            elif prefer_debrid is False:
                movie = self._ensure_local_routing(movie)
            if movie.get('id') is not None:
                self._clear_unavailable_queue_items(movie['id'])
        else:
            logger.info(f"[radarr] Added movie: {title} (ID: {movie.get('id')})")
        return {
            'status': 'sent',
            'service': 'radarr',
            'message': f'Added {title} to Radarr — searching now',
        }

    def delete_movie_file(self, file_id):
        """Delete a movie file by its Radarr file ID."""
        return self._delete(f'/api/v3/moviefile/{file_id}')

    def remove_movie(self, title, tmdb_id):
        """High-level: remove a movie file via Radarr."""
        movie = self.find_movie_in_library(tmdb_id=tmdb_id, title=title)
        if not movie:
            return {'status': 'error', 'message': f'Movie not found in Radarr: {title}'}

        if not movie.get('hasFile'):
            return {'status': 'error', 'message': f'{title} has no file in Radarr'}

        movie_file = movie.get('movieFile') or {}
        movie_file_id = movie_file.get('id')
        if movie_file_id is None:
            return {'status': 'error', 'message': 'Radarr movie missing file ID'}

        result = self.delete_movie_file(movie_file_id)
        if result is None:
            return {'status': 'error', 'message': 'Failed to remove movie file via Radarr'}

        return {
            'status': 'removed',
            'service': 'radarr',
            'message': f'Removed {title} via Radarr',
            'removed': 1,
        }

    def delete_movie(self, title, tmdb_id=None, delete_files=True):
        """Delete a movie entirely from Radarr."""
        movie = self.find_movie_in_library(tmdb_id=tmdb_id, title=title)
        if not movie:
            return {'status': 'error', 'message': f'Movie not found in Radarr: {title}'}

        movie_id = movie.get('id')
        if movie_id is None:
            return {'status': 'error', 'message': 'Radarr returned movie without ID'}

        params = {'deleteFiles': str(delete_files).lower()}
        result = self._delete(f'/api/v3/movie/{movie_id}', params=params)
        # _request returns {} for 204 No Content (success), None for errors
        if result is not None:
            return {
                'status': 'deleted',
                'service': 'radarr',
                'message': f'Deleted {title} from Radarr',
            }
        return {'status': 'error', 'message': 'Failed to delete movie from Radarr'}

    def audit_routing(self):
        """Re-audit download client and indexer routing tags.

        Resets cached tag state and re-runs discovery so any manual changes
        in Radarr are detected and corrected. Fixes are logged individually
        by _discover_routing_tags. Also sweeps for movies that were added
        without a routing tag (e.g. via Overseerr with empty tag config) and
        applies the debrid tag so their searches succeed.
        """
        self._blackhole_tag_id = None
        self._local_tag_id = None
        self._usenet_tag_id = None
        self._discover_routing_tags()
        self._audit_untagged_movies()

    def clean_all_stale_queue_items(self, max_age_seconds=120):
        """Remove ALL downloadClientUnavailable queue items older than max_age.

        Returns number of items removed.
        """
        queue = self._get('/api/v3/queue', {'pageSize': 1000, 'includeUnknownMovieItems': 'true'})
        if not queue:
            return 0
        removed = 0
        now = datetime.datetime.now(datetime.timezone.utc)
        for r in queue.get('records', []):
            if r.get('status') != 'downloadClientUnavailable':
                continue
            added = r.get('added', '')
            try:
                added_dt = datetime.datetime.fromisoformat(added.replace('Z', '+00:00'))
                if (now - added_dt).total_seconds() < max_age_seconds:
                    continue
            except (ValueError, TypeError, AttributeError):
                continue  # Can't determine age — skip rather than delete
            item_id = r.get('id')
            if item_id is None:
                continue
            title = r.get('title', '?')[:60]
            result = self._delete(f'/api/v3/queue/{item_id}',
                                  {'removeFromClient': 'true', 'blocklist': 'false'})
            if result is not None:
                removed += 1
                logger.info(f"[radarr] Cleaned stale queue item '{title}'")
            else:
                logger.warning(f"[radarr] Failed to clean stale queue item '{title}'")
        return removed


# ---------------------------------------------------------------------------
# Overseerr
# ---------------------------------------------------------------------------

class OverseerrClient(_ArrClientBase):
    """Overseerr API client for media requests."""

    def __init__(self, url=None, api_key=None):
        url = url or load_secret_or_env('seerr_address') or ''
        api_key = api_key or load_secret_or_env('seerr_api_key') or ''
        super().__init__(url, api_key, 'overseerr')

    def _add_auth(self, req):
        req.add_header('X-Api-Key', self._api_key)

    def test_connection(self):
        """Test API connectivity. Returns True if reachable."""
        result = self._get('/api/v1/status')
        return result is not None

    def search(self, title):
        """Search Overseerr for a title. Returns first result or None."""
        result = self._get('/api/v1/search', {
            'query': title,
            'page': '1',
            'language': 'en',
        })
        if not result:
            return None
        results = result.get('results', [])
        return results[0] if results else None

    def list_requests(self, take=100, skip=0, filter='approved'):
        """One page of Overseerr requests. Returns the raw page dict
        ({'pageInfo', 'results'}) or None on error."""
        return self._get('/api/v1/request', {
            'take': str(take),
            'skip': str(skip),
            'filter': filter,
        })

    def mark_media_available(self, media_id):
        """Mark an Overseerr media item available (the writeback the
        requester sees). Returns True on success."""
        if not isinstance(media_id, int):
            return False
        result = self._post(f'/api/v1/media/{media_id}/available',
                            {'is4k': False})
        return result is not None

    def decline_request(self, request_id):
        """Decline an Overseerr request (the closest thing its API has to
        'failed'). Returns True on success."""
        if not isinstance(request_id, int):
            return False
        result = self._post(f'/api/v1/request/{request_id}/decline')
        return result is not None

    def request_tv(self, tmdb_id, seasons):
        """Request a TV show (specific seasons) in Overseerr.

        Args:
            tmdb_id: TMDB ID of the show
            seasons: List of season numbers to request

        Returns the request dict or None.
        """
        return self._post('/api/v1/request', {
            'mediaType': 'tv',
            'mediaId': tmdb_id,
            'seasons': seasons,
        })

    def request_movie(self, tmdb_id):
        """Request a movie in Overseerr.

        Returns the request dict or None.
        """
        return self._post('/api/v1/request', {
            'mediaType': 'movie',
            'mediaId': tmdb_id,
        })

    def ensure_and_request_tv(self, title, tmdb_id, seasons):
        """High-level: request TV seasons in Overseerr.

        Args:
            title: Show title (for messages)
            tmdb_id: TMDB ID of the show
            seasons: List of season numbers

        Returns dict with status info.
        """
        if not tmdb_id:
            # Try to find it via search
            match = self.search(title)
            if not match:
                return {'status': 'error', 'message': f'Show not found: {title}'}
            tmdb_id = match.get('id')
            if not tmdb_id:
                return {'status': 'error', 'message': f'No TMDB ID found for: {title}'}

        result = self.request_tv(tmdb_id, seasons)
        if result is None:
            return {'status': 'error', 'message': f'Failed to request {title} in Overseerr'}

        season_str = ', '.join(f'S{s:02d}' for s in seasons)
        if _history:
            _history.log_event('search_triggered', f'Overseerr request: {title}',
                               source='arr',
                               detail=f'Requested {title} {season_str} in Overseerr',
                               meta={'cause': 'user_triggered_search',
                                     'arr_service': 'overseerr'},
                               media_title=title)
        return {
            'status': 'requested',
            'service': 'overseerr',
            'message': f'Requested {title} {season_str} in Overseerr',
        }

    def ensure_and_request_movie(self, title, tmdb_id):
        """High-level: request a movie in Overseerr.

        Args:
            title: Movie title (for messages)
            tmdb_id: TMDB ID of the movie

        Returns dict with status info.
        """
        if not tmdb_id:
            match = self.search(title)
            if not match:
                return {'status': 'error', 'message': f'Movie not found: {title}'}
            tmdb_id = match.get('id')
            if not tmdb_id:
                return {'status': 'error', 'message': f'No TMDB ID found for: {title}'}

        result = self.request_movie(tmdb_id)
        if result is None:
            return {'status': 'error', 'message': f'Failed to request {title} in Overseerr'}

        if _history:
            _history.log_event('search_triggered', f'Overseerr request: {title}',
                               source='arr',
                               detail=f'Requested {title} in Overseerr',
                               meta={'cause': 'user_triggered_search',
                                     'arr_service': 'overseerr'},
                               media_title=title)
        return {
            'status': 'requested',
            'service': 'overseerr',
            'message': f'Requested {title} in Overseerr',
        }


# ---------------------------------------------------------------------------
# Service routing
# ---------------------------------------------------------------------------

def get_download_service(media_type):
    """Return the appropriate client for a media type, or None.

    Priority: Sonarr/Radarr > Overseerr > None

    Sonarr/Radarr are preferred because the Library Download button
    targets content already visible in Plex via debrid.  Overseerr
    rejects requests for media it considers "available" (HTTP 403),
    so it only serves as a fallback for content not yet in the library.

    Args:
        media_type: 'show' or 'movie'

    Returns (client_instance, service_name) or (None, None).
    """
    if media_type == 'show':
        client = SonarrClient()
        if client.configured:
            return client, 'sonarr'
    elif media_type == 'movie':
        client = RadarrClient()
        if client.configured:
            return client, 'radarr'

    # Fallback to Overseerr (works for content not yet in Plex)
    client = OverseerrClient()
    if client.configured:
        return client, 'overseerr'

    return None, None


def get_configured_services():
    """Return dict of which services are configured, for the UI.

    Returns:
        {
            'show': 'sonarr' | 'overseerr' | None,
            'movie': 'radarr' | 'overseerr' | None,
        }
    """
    show_svc = get_download_service('show')[1]
    movie_svc = get_download_service('movie')[1]
    return {'show': show_svc, 'movie': movie_svc}
