"""Structured event history for the debrid pipeline.

Logs pipeline events (grabs, symlinks, failures, etc.) to a JSONL file
for querying via API and display in the dashboard Activity tab.

Callers pass a stable ``meta['cause']`` slug from the CAUSE_* constants
below; the UI builds the human-readable detail from meta. The free-form
``detail`` string is only kept for backward-compat with events written
before the cause vocabulary existed.
"""

import json
import os
import threading
import uuid
from datetime import datetime, timezone, timedelta
from utils.file_utils import atomic_write
from utils.logger import get_logger

logger = get_logger()

# Module-level state
_file_path = None
_lock = threading.Lock()
_retention_days = 30


# ---------------------------------------------------------------------------
# Cause vocabulary — stable slugs attached to events via ``meta['cause']``.
# The UI translates these to human strings; never rename an existing slug
# without also updating utils/activity_format.py and the JS mirror.
# ---------------------------------------------------------------------------

# Acquisition
CAUSE_BLACKHOLE_NEW_IMPORT = 'blackhole_new_import'
CAUSE_BLACKHOLE_CACHE_HIT = 'blackhole_cache_hit'
CAUSE_BLACKHOLE_GRAB_SUBMITTED = 'blackhole_grab_submitted'
CAUSE_BLACKHOLE_MOUNT_HANDOFF = 'blackhole_mount_handoff'
CAUSE_LIBRARY_NEW_IMPORT = 'library_new_import'
CAUSE_LIBRARY_UPGRADE_REPLACED = 'library_upgrade_replaced'
CAUSE_LIBRARY_STATE_INIT = 'library_state_init'
CAUSE_COMPROMISE_GRAB = 'compromise_grab'

# Failure
CAUSE_DEBRID_ADD_FAILED = 'debrid_add_failed'
CAUSE_SYMLINK_CREATE_FAILED = 'symlink_create_failed'
CAUSE_DISC_RIP_REJECTED = 'disc_rip_rejected'
CAUSE_FAKE_RELEASE_REJECTED = 'fake_release_rejected'
CAUSE_NOTHING_LINKED = 'nothing_linked'
CAUSE_SYMLINK_REMOVAL_HELD = 'symlink_removal_held'
CAUSE_TERMINAL_ERROR = 'terminal_error'
CAUSE_UNCACHED_TIMEOUT = 'uncached_timeout'
CAUSE_UNCACHED_REJECTED = 'uncached_rejected'
CAUSE_INCOMPLETE_RELEASE = 'incomplete_release'
CAUSE_ALTS_EXHAUSTED = 'alts_exhausted'
CAUSE_DUPLICATE_SKIPPED = 'duplicate_skipped'
# Re-dropped grab already in the debrid account, handed to the monitor so
# the arr imports the existing torrent instead of re-grabbing it.
CAUSE_DUPLICATE_LINKED = 'duplicate_linked'
CAUSE_BLOCKLISTED_HASH = 'blocklisted_hash'
# Uncached-rejected grab reported back to the owning arr via the failed-
# download API: the arr blocklists THAT release and immediately searches for
# a different one.  Distinct from CAUSE_BLOCKLISTED_HASH (local pd_zurg
# blocklist rejecting an incoming drop) — this is the outbound feedback that
# breaks the silent delete → identical re-grab loop.
CAUSE_ARR_FEEDBACK_BLOCKLISTED = 'arr_feedback_blocklisted'
# A blackhole download the arr filed under the wrong title (a yearless name
# of a reboot parses as its older namesake): re-imported under the title the
# grab was for when the arr blocked it, reported when it already imported.
CAUSE_IMPORT_REDIRECTED = 'import_redirected'
CAUSE_IMPORT_MISFILED = 'import_misfiled'
CAUSE_DUPLICATE_LINK_REMOVED = 'duplicate_link_removed'
CAUSE_DEBRID_UNAVAILABLE_MARKED = 'debrid_unavailable_marked'
CAUSE_DEBRID_ADD_VIA_SEARCH = 'debrid_add_via_search'
# A "Wanted" library ghost (monitored, no file) that the arr never grabbed was
# found cached on TorBox and added directly by the library recovery pass —
# bypassing the arr→indexer search pool entirely.  Distinct from
# CAUSE_DEBRID_ADD_VIA_SEARCH (user-driven interactive add) because this fires
# automatically during the scan effects phase against the Wanted backlog.
CAUSE_WANTED_TB_RECOVERED = 'wanted_tb_recovered'
# RD leg of the same Wanted-recovery pass.  RD's cache probe is dead
# (deprecated Nov 2024) so the add itself is the probe: add the magnet,
# keep it if it goes instantly ready (cached), delete and fall back to
# the TorBox trickle otherwise.  RECOVERED = kept; UNCACHED = probe add
# deleted (never ready / dead state / filter-blocked at add time — see
# meta['reason']).  Together the two causes are the RD cache-hit-rate
# measurement on the Wanted backlog.
CAUSE_WANTED_RD_RECOVERED = 'wanted_rd_recovered'
CAUSE_WANTED_RD_UNCACHED = 'wanted_rd_uncached'
# Terminal give-up for a Wanted ghost: its top releases were confirmed
# filter-blocked on RealDebrid AND uncached on TorBox across
# WANTED_FILTER_GIVEUP_STRIKES recovery passes, so the recovery legs stop
# probing it (persisted as a ``wantedblock:<imdb>`` attempt-ledger strike).
# Surfaced on the Stuck tab; cleared by an operator Retry or ledger prune.
CAUSE_WANTED_FILTER_GIVEUP = 'wanted_filter_giveup'

# Action
CAUSE_POST_SYMLINK_RESCAN = 'post_symlink_rescan'
CAUSE_POST_GRAB_RESCAN = 'post_grab_rescan'
CAUSE_USER_TRIGGERED_RESCAN = 'user_triggered_rescan'
CAUSE_MISSING_FILE_RESCAN = 'missing_file_rescan'
# Plex marked versions unavailable during a debrid-mount outage; their files
# are back, so zurgarr asked Plex to rescan the folder.
CAUSE_PLEX_UNAVAILABLE_RESCAN = 'plex_unavailable_rescan'
# An upgrade replaced a file; zurgarr removed the old Plex version that was
# left marked unavailable (another version of the item plays).
CAUSE_PLEX_SUPERSEDED_REMOVED = 'plex_superseded_removed'
# A Wanted recovery add delivered something other than what it was for
# (a multi-film pack for one film, other episodes) — rejected.
CAUSE_WANTED_WRONG_CONTENT = 'wanted_wrong_content'
CAUSE_USER_TRIGGERED_SEARCH = 'user_triggered_search'
CAUSE_ROUTING_AUDIT_RETRY = 'routing_audit_retry'
CAUSE_STALE_GRAB_RETRY = 'stale_grab_retry'
CAUSE_SYMLINK_REPAIR_RESEARCH = 'symlink_repair_research'
CAUSE_PREFERENCE_ENFORCE_SEARCH = 'preference_enforce_search'
# The library scan's gap-fill asked Sonarr/Radarr for episodes / a movie
# missing from both debrid and local (TMDB aired list vs. the library).
CAUSE_GAP_FILL_SEARCH = 'gap_fill_search'
# The blackhole's completeness audit: a release delivered fewer episodes
# than its name claimed, so Sonarr is asked for the rest.
CAUSE_INCOMPLETE_RELEASE_RESEARCH = 'incomplete_release_research'
CAUSE_LOCAL_FALLBACK_GRAB = 'local_fallback_grab'

# Management
CAUSE_PREFERENCE_SOURCE_SWITCH = 'preference_source_switch'
CAUSE_DEBRID_FILTERED = 'debrid_filtered'
# Plan 39 phase 3: filter-blocked content was auto-rehosted on the alt
# debrid (TB when source was RD).  Distinct from CAUSE_DEBRID_FILTERED
# because the user-visible outcome is different (file still plays, no
# arr re-search fired, no blocklist add).
CAUSE_DEBRID_RESCUED = 'debrid_rescued'
# A grab was rejected because its exact hash was uncached, but a DIFFERENT
# release of the same title was found cached on TorBox and grabbed in its
# place.  Distinct from CAUSE_DEBRID_RESCUED (same hash, different debrid) —
# here the hash differs and recovery happens at uncached-reject time.
CAUSE_TB_CACHED_ALT_GRABBED = 'tb_cached_alt_grabbed'
CAUSE_ROUTING_REPAIRED = 'routing_repaired'
CAUSE_ARR_DELETED_USER = 'arr_deleted_user'
CAUSE_ARR_DELETED_CLEANUP = 'arr_deleted_cleanup'
CAUSE_AUTO_BLOCKLIST_ADDED = 'auto_blocklist_added'

# Scheduler / tasks
CAUSE_TASK_LIBRARY_SCAN = 'task_library_scan'
CAUSE_TASK_HOUSEKEEPING = 'task_housekeeping'
CAUSE_TASK_STALE_GRAB_DETECTION = 'task_stale_grab_detection'
CAUSE_TASK_ROUTING_AUDIT = 'task_routing_audit'
CAUSE_TASK_VERIFY_SYMLINKS = 'task_verify_symlinks'
CAUSE_LIBRARY_SYMLINK_CLEANUP = 'library_symlink_cleanup'
# mount_liveness detected a dead FUSE mount (ENOTCONN corpse) and
# automatically unmounted + restarted the owning rclone process.
CAUSE_MOUNT_SELFHEAL = 'mount_selfheal'
# TorBox fast lane: a torrent's links moved to the TorBox mount once TorBox's
# WebDAV listed it; or, after a day, it still isn't listed under a name
# zurgarr can match (it stays in the fast lane).
CAUSE_FAST_LANE_SWITCHED = 'fast_lane_switched'
CAUSE_FAST_LANE_UNMATCHED = 'fast_lane_unmatched'
# ...or it left the TorBox account while in the fast lane (its links are then
# repointed at TorBox's copy if one appears, else cleaned up).
CAUSE_FAST_LANE_DROPPED = 'fast_lane_dropped'
# A mount skipped at startup (WebDAV unreachable within the timeout) was
# successfully set up later by the mount_liveness deferred retry.
CAUSE_MOUNT_DEFERRED_START = 'mount_deferred_start'
# Debrid quota sweep: torrents entered the expiry warning window and/or a
# provider account nears its expiration.  Change-gated — fires only when
# the warning set differs from the previous sweep, never per-torrent.
CAUSE_DEBRID_EXPIRY_WARNING = 'debrid_expiry_warning'
# Seerr request-status writeback (opt-in): the matching Overseerr request
# was marked available after a scanner delivery, or declined after a
# terminal wanted give-up.
CAUSE_SEERR_MARKED_AVAILABLE = 'seerr_marked_available'
CAUSE_SEERR_REQUEST_DECLINED = 'seerr_request_declined'


def init(config_dir='/config'):
    """Initialize the history module. Call once at startup."""
    global _file_path, _retention_days
    _file_path = os.path.join(config_dir, 'history.jsonl')
    try:
        _retention_days = int(os.environ.get('HISTORY_RETENTION_DAYS') or 30)
    except (ValueError, TypeError):
        _retention_days = 30
        logger.warning("[history] Invalid HISTORY_RETENTION_DAYS, using default 30")
    logger.info(f"[history] Initialized — {_file_path} (retention: {_retention_days} days)")


def restore_bytes(data):
    """Replace the on-disk event log atomically (backup restore).

    Holding ``_lock`` across the write closes the lost-append race:
    ``log_event`` appends under the same lock, so an append can't land
    between restore's read-nothing and its rename.
    """
    path = _file_path or '/config/history.jsonl'
    with _lock:
        with atomic_write(path, mode='wb') as f:
            f.write(data)


def log_event(type, title, episode=None, detail='', source='', meta=None, media_title=None):
    """Append a single event to the history JSONL file.

    Args:
        type: Event type (grabbed, cached, failed, symlink_created, cleanup, etc.)
        title: Media title or technical identifier (e.g. torrent filename)
        episode: Episode identifier (e.g. "S01E05") or None for movies
        detail: Human-readable detail string (backward-compat fallback;
            prefer ``meta['cause']`` from the CAUSE_* vocab above — the UI
            builds the rendered detail from meta when present)
        source: Origin of the event (blackhole, library, arr, scheduler)
        meta: Optional dict of extra structured data. Canonical keys:
            cause, file, quality, size_bytes, cycle_n, cycle_first_ts,
            linked_to, replaces, command_id, arr_service, prior_event_id,
            provider, info_hash, age_days, search_attempts.
        media_title: Canonical show/movie name for matching on detail pages

    Returns:
        The event id (uuid string) on success, or None if history is
        uninitialised or the write failed.
    """
    if _file_path is None:
        return None

    event = {
        'id': str(uuid.uuid4()),
        'ts': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'type': type,
        'title': title,
    }
    if episode:
        event['episode'] = episode
    if detail:
        event['detail'] = detail
    if source:
        event['source'] = source
    if meta:
        event['meta'] = meta
    if media_title:
        event['media_title'] = media_title

    line = json.dumps(event, separators=(',', ':')) + '\n'

    with _lock:
        try:
            with open(_file_path, 'a', encoding='utf-8') as f:
                f.write(line)
        except OSError as e:
            logger.error(f"[history] Failed to write event: {e}")
            return None
    return event['id']


def query(type=None, title=None, start=None, end=None, page=1, limit=50):
    """Query history events with optional filters, newest first.

    Args:
        type: Filter by event type
        title: Filter by title (case-insensitive substring match)
        start: ISO datetime string — only events at or after this time
        end: ISO datetime string — only events at or before this time
        page: Page number (1-based)
        limit: Events per page (max 200)

    Returns:
        dict with 'events', 'total', 'page', 'pages'
    """
    if _file_path is None:
        return {'events': [], 'total': 0, 'page': page, 'pages': 0}

    limit = max(1, min(limit, 200))
    page = max(1, page)
    events = _read_all_events()
    events.reverse()  # newest first

    # Apply filters
    if type:
        events = [e for e in events if e.get('type') == type]
    if title:
        title_lower = title.lower()
        events = [e for e in events if title_lower in e.get('title', '').lower() or title_lower in e.get('media_title', '').lower()]
    if start:
        events = [e for e in events if e.get('ts', '') >= start]
    if end:
        events = [e for e in events if e.get('ts', '') <= end]

    total = len(events)
    pages = (total + limit - 1) // limit
    offset = (page - 1) * limit
    page_events = events[offset:offset + limit]

    return {
        'events': page_events,
        'total': total,
        'page': page,
        'pages': pages,
    }


def events_since(start):
    """Return all events at or after ISO timestamp ``start``, oldest first.

    Unpaginated — for aggregation readers (the /api/stuck collector) that
    need the full retention window, not a UI page.  Bounded by the 30-day
    ``rotate()`` retention.
    """
    if _file_path is None:
        return []
    events = _read_all_events()
    if start:
        events = [e for e in events if e.get('ts', '') >= start]
    return events


def count_by_cause(causes, start=None):
    """Count events whose ``meta['cause']`` is one of ``causes``.

    Args:
        causes: iterable of cause slugs to count
        start: ISO datetime string — only events at or after this time

    Returns:
        dict mapping each requested cause to its event count (0 when absent)
    """
    _, recent = count_by_cause_windows(causes, start=start or '')
    return recent


def count_by_cause_windows(causes, start=''):
    """Count matching events over the full file and a recent window in one pass.

    Args:
        causes: iterable of cause slugs to count
        start: ISO datetime string bounding the recent window ('' counts all)

    Returns:
        (total, recent) — two dicts mapping each cause to its count; ``total``
        covers every event on file, ``recent`` only those with ts >= start
    """
    total = {c: 0 for c in causes}
    recent = {c: 0 for c in causes}
    if _file_path is None:
        return total, recent
    for e in _read_all_events():
        cause = (e.get('meta') or {}).get('cause')
        if cause not in total:
            continue
        total[cause] += 1
        if e.get('ts', '') >= start:
            recent[cause] += 1
    return total, recent


def query_by_show(title, limit=20):
    """Return last N events for a specific show title (case-insensitive exact match).

    Args:
        title: Show title to match
        limit: Max events to return

    Returns:
        list of event dicts, newest first
    """
    if _file_path is None:
        return []

    title_lower = title.lower()
    events = _read_all_events()
    events.reverse()  # newest first

    matched = []
    for e in events:
        if e.get('title', '').lower() == title_lower or e.get('media_title', '').lower() == title_lower:
            matched.append(e)
            if len(matched) >= limit:
                break
    return matched


def clear():
    """Truncate the history file."""
    if _file_path is None:
        return
    with _lock:
        try:
            with open(_file_path, 'w', encoding='utf-8') as f:
                pass  # truncate
            logger.info("[history] History cleared")
        except OSError as e:
            logger.error(f"[history] Failed to clear history: {e}")


def rotate():
    """Remove events older than HISTORY_RETENTION_DAYS.

    Reads all events, keeps those within retention window, rewrites the file
    atomically using file_utils.atomic_write.
    """
    if _file_path is None or not os.path.isfile(_file_path):
        return

    cutoff = (datetime.now(timezone.utc) - timedelta(days=_retention_days)).isoformat(timespec='seconds')

    with _lock:
        events = _read_all_events_unlocked()
        kept = [e for e in events if e.get('ts', '') >= cutoff]
        removed = len(events) - len(kept)

        if removed == 0:
            return

        try:
            with atomic_write(_file_path) as f:
                for event in kept:
                    f.write(json.dumps(event, separators=(',', ':')) + '\n')
            logger.info(f"[history] Rotated: removed {removed} events older than {_retention_days} days, kept {len(kept)}")
        except (OSError, json.JSONDecodeError) as e:
            logger.error(f"[history] Rotation failed: {e}")


def _read_all_events():
    """Read all events from the JSONL file. Thread-safe.

    Holds the lock only for the raw file read; JSON parsing (the expensive
    part on large histories) happens outside it so log_event() writers
    aren't stalled while the UI paginates.
    """
    with _lock:
        lines = _read_lines()
    return _parse_lines(lines)


def _read_all_events_unlocked():
    """Read all events from the JSONL file. Caller must hold _lock."""
    return _parse_lines(_read_lines())


def _read_lines():
    try:
        # errors='replace': a torn multibyte write must not poison every read
        with open(_file_path, 'r', encoding='utf-8', errors='replace') as f:
            return f.readlines()
    except FileNotFoundError:
        return []
    except OSError as e:
        logger.error(f"[history] Failed to read history: {e}")
        return []


def _parse_lines(lines):
    events = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # skip corrupted lines
    return events
