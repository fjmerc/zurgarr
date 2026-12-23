"""Human-readable formatting for history events.

Single source of truth for the activity detail string — used by the
dashboard renderers (via /api/history) and by utils.notifications to
keep push-message wording consistent with the UI.

Contract: given an event dict from history.jsonl, ``format_event`` returns
a dict with:

    short       — one-line detail shown on the activity feed row
    long        — richer multi-line version for notification bodies
    group_key   — tuple used for consecutive-run grouping in the UI;
                  events sharing a group_key within a time window can
                  collapse to "N× over Xd"

When ``meta['cause']`` is missing (pre-vocab events within the 30-day
retention window) the helper falls back to the event's raw ``detail``
string so nothing renders empty.
"""

from datetime import datetime, timezone


_UNIT_TABLE = (
    (86400, 'd'),
    (3600, 'h'),
    (60, 'm'),
)


def fmt_duration_ms(dur):
    """Format a millisecond duration: <1000ms as integer ms, otherwise seconds with one decimal.

    Returns '' for non-numeric, NaN, infinite, or non-positive inputs so callers
    can ``or`` a fallback. Mirrors the inline JS in FORMATTER_JS — keep the two
    in sync.
    """
    try:
        ms = float(dur)
    except (TypeError, ValueError):
        return ''
    if ms != ms or ms <= 0:  # NaN check + drop zero/negatives (matches JS guard)
        return ''
    if ms < 1000:
        return f'{int(round(ms))}ms'
    return f'{ms / 1000:.1f}s'


def _elapsed_human(first_ts):
    """Return '5d 3h' / '2h 14m' / '45m' / '30s' for an ISO timestamp, or ''.

    Mirrored in utils/activity_format.FORMATTER_JS — keep the two in sync.
    """
    if not first_ts:
        return ''
    try:
        dt = datetime.fromisoformat(first_ts.replace('Z', '+00:00'))
    except (ValueError, AttributeError):
        return ''
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    sec = int((datetime.now(timezone.utc) - dt).total_seconds())
    if sec < 60:
        return f'{sec}s'
    # Divisors: d gets h-remainder (3600), h gets m-remainder (60).
    # The previous version used `unit // 60` for the 'd' case, which
    # produced 1440 (seconds-per-24-minutes) instead of 3600 — so 5d 3h
    # formatted as "5d 7h".  Use an explicit sub-unit per label.
    sub_units = {'d': ('h', 3600), 'h': ('m', 60)}
    for unit, label in _UNIT_TABLE:
        if sec >= unit:
            primary = sec // unit
            sub = sub_units.get(label)
            if sub:
                sub_label, sub_unit = sub
                rem = (sec - primary * unit) // sub_unit
                if rem:
                    return f'{primary}{label} {rem}{sub_label}'
            return f'{primary}{label}'
    return f'{sec}s'


def _size_human(size_bytes):
    """Return '4.3 GB' / '720 MB' / '' for an integer byte count."""
    try:
        n = int(size_bytes)
    except (TypeError, ValueError):
        return ''
    if n <= 0:
        return ''
    for unit, div in (('TB', 1 << 40), ('GB', 1 << 30), ('MB', 1 << 20), ('KB', 1 << 10)):
        if n >= div:
            return f'{n / div:.1f} {unit}' if n / div < 10 else f'{n / div:.0f} {unit}'
    return f'{n} B'


def _file_label(meta):
    """Compose a "(quality, size)" suffix from meta."""
    parts = []
    q = meta.get('quality')
    if q:
        parts.append(str(q))
    size_h = _size_human(meta.get('size_bytes'))
    if size_h:
        parts.append(size_h)
    return f' ({", ".join(parts)})' if parts else ''


def _cycle_suffix(meta):
    """Compose ' — retry #14, first attempt 5d 3h ago' from cycle meta."""
    n = meta.get('cycle_n')
    if not n or n < 2:
        return ''
    ago = _elapsed_human(meta.get('cycle_first_ts'))
    if ago:
        return f' — retry #{n}, first attempt {ago} ago'
    return f' — retry #{n}'


# ---------------------------------------------------------------------------
# Per-cause formatters
# ---------------------------------------------------------------------------

def _fmt_library_new_import(ev, meta):
    f = meta.get('file', '')
    short = f'New import: {f}{_file_label(meta)}' if f else 'New debrid file symlinked'
    return short, short


def _fmt_library_upgrade_replaced(ev, meta):
    f = meta.get('file', '')
    prior = meta.get('replaces', '')
    if f and prior:
        short = f'Upgraded: {prior} → {f}{_file_label(meta)}'
    elif f:
        short = f'Upgraded: new file {f}{_file_label(meta)}'
    else:
        short = 'Upgraded: previous symlink replaced'
    return short, short


def _fmt_library_state_init(ev, meta):
    f = meta.get('file', '')
    short = f'Initial scan linked: {f}{_file_label(meta)}' if f else 'Initial scan linked existing file'
    return short, short


def _fmt_blackhole_new_import(ev, meta):
    count = meta.get('count')
    release = meta.get('release') or ev.get('title') or ''
    if count and count > 1:
        short = f'Blackhole import: {count} files from {release}'
    else:
        short = f'Blackhole import from {release}' if release else 'Blackhole import'
    return short, short


def _fmt_blackhole_cache_hit(ev, meta):
    prov = meta.get('provider', 'debrid')
    short = f'Cached on {prov} — ready to link'
    return short, short


def _fmt_blackhole_grab_submitted(ev, meta):
    prov = meta.get('provider', 'debrid')
    return f'Submitted to {prov}', f'Submitted to {prov}'


def _fmt_blackhole_mount_handoff(ev, meta):
    prov = meta.get('provider', 'debrid')
    short = f'Ready on {prov}, mount slow — handed to library scanner'
    return short, short


def _fmt_compromise_grab(ev, meta):
    pref = meta.get('preferred_tier', '?')
    got = meta.get('grabbed_tier', '?')
    strat = meta.get('strategy', '')
    short = f'Compromise grab: preferred {pref}, grabbed {got}'
    if strat:
        short += f' ({strat})'
    return short, short


def _fmt_post_symlink_rescan(ev, meta):
    svc = meta.get('arr_service', 'arr').capitalize()
    short = f'{svc} rescan — new symlink available for import'
    return short, short


def _fmt_post_grab_rescan(ev, meta):
    svc = meta.get('arr_service', 'arr').capitalize()
    short = f'{svc} rescan — new grab dropped'
    return short, short


def _fmt_user_triggered_rescan(ev, meta):
    svc = meta.get('arr_service', 'arr').capitalize()
    return f'{svc} rescan — user-triggered', f'{svc} rescan — user-triggered'


def _fmt_missing_file_rescan(ev, meta):
    svc = meta.get('arr_service', 'arr').capitalize()
    msg = f"{svc} rescan — its file is gone from the folder"
    return msg, msg


def _fmt_user_triggered_search(ev, meta):
    svc = meta.get('arr_service', 'arr').capitalize()
    return f'{svc} search — user-triggered', f'{svc} search — user-triggered'


def _fmt_routing_audit_retry(ev, meta):
    svc = meta.get('arr_service', 'arr').capitalize()
    short = f'{svc} search — scheduled routing audit retry{_cycle_suffix(meta)}'
    return short, short


def _fmt_stale_grab_retry(ev, meta):
    svc = meta.get('arr_service', 'arr').capitalize()
    age = meta.get('age_minutes')
    extra = f' (previous grab idle {int(age)}m)' if age else ''
    short = f'{svc} search — stale-grab retry{extra}{_cycle_suffix(meta)}'
    return short, short


def _fmt_symlink_repair_research(ev, meta):
    svc = meta.get('arr_service', 'arr').capitalize()
    short = f'{svc} search — symlink repair fallback{_cycle_suffix(meta)}'
    return short, short


def _fmt_preference_enforce_search(ev, meta):
    svc = meta.get('arr_service', 'arr').capitalize()
    short = f'{svc} search — preference enforcement{_cycle_suffix(meta)}'
    return short, short


def _fmt_gap_fill_search(ev, meta):
    svc = meta.get('arr_service', 'arr').capitalize()
    short = f'{svc} search — missing from the library (gap-fill){_cycle_suffix(meta)}'
    return short, short


def _fmt_incomplete_release_research(ev, meta):
    svc = meta.get('arr_service', 'arr').capitalize()
    short = f'{svc} search — a release lacked episodes it claimed{_cycle_suffix(meta)}'
    return short, short


def _fmt_local_fallback_grab(ev, meta):
    svc = meta.get('arr_service', 'arr').capitalize()
    short = f'{svc} local fallback — grabbed from usenet/local indexer'
    return short, short


def _fmt_preference_source_switch(ev, meta):
    frm = meta.get('from', '?')
    to = meta.get('to', '?')
    short = f'Source switch: {frm} → {to}'
    return short, short


def _fmt_routing_repaired(ev, meta):
    tc = meta.get('tagged_count')
    sc = meta.get('search_count', 0)
    svc = meta.get('arr_service', 'arr').capitalize()
    pieces = []
    if tc:
        pieces.append(f'tagged {tc} item(s)')
    if sc:
        pieces.append(f'triggered {sc} search(es)')
    detail = ', '.join(pieces) or 'applied routing fix'
    return f'{svc} routing repaired — {detail}', f'{svc} routing repaired — {detail}'


def _fmt_arr_deleted(ev, meta):
    svc = meta.get('arr_service', meta.get('service', 'arr')).capitalize()
    reason = meta.get('reason', '')
    suffix = f' ({reason})' if reason else ''
    return f'Deleted from {svc}{suffix}', f'Deleted from {svc}{suffix}'


def _fmt_auto_blocklist(ev, meta):
    reason = meta.get('blocklist_reason') or meta.get('reason') or 'auto-blocklisted'
    return f'Auto-blocklisted: {reason}', f'Auto-blocklisted: {reason}'


def _fmt_debrid_filtered(ev, meta):
    """Format a debrid-filter remediation event.

    The same cause slug fires whether AUTO_REMEDIATE is on (with action
    flags set) or detection only (no action flags). The action tail
    surfaces what actually succeeded so a partial failure (e.g. delete
    worked but arr re-search didn't) reads clearly in the activity feed.
    """
    reason = meta.get('reason', 'infringing_file')
    http = meta.get('http')
    head = f'Filter-blocked on debrid ({reason}'
    if http:
        head += f', HTTP {http}'
    head += ')'
    actions = []
    if meta.get('deleted'):
        actions.append('removed from debrid')
    if meta.get('blocklisted'):
        actions.append('hash blocklisted')
    if meta.get('researched'):
        actions.append('arr re-search triggered')
    tail = ' — ' + ', '.join(actions) if actions else ' — detection only'
    return head + tail, head + tail


def _fmt_debrid_rescued(ev, meta):
    """Format a cross-debrid rescue event.

    Two rescue stages produce this event with slightly different shapes:

      - ``rescue_stage='sweep'`` (plan 39 phase 3, ``debrid_health``):
        a previously-grabbed torrent went filter-blocked between syncs;
        cross-rescue re-hosted it on the alt and retargeted existing
        in-library symlinks.  ``retargeted`` is the symlink count.

      - ``rescue_stage='add_time'`` (plan 41 phase A, ``blackhole``):
        a fresh Sonarr/Radarr grab hit the filter at magnet-add;
        cross-rescue routed the same hash to the alt before the watch-dir
        file was failed.  No symlinks exist yet — the alt-side monitor
        takes over from here.

    Pre-plan-41 events lack the ``rescue_stage`` field; default to
    ``sweep`` semantics for back-compat with events still inside the
    30-day retention window.
    """
    frm = (meta.get('from') or '?').upper()
    to = (meta.get('to') or '?').upper()
    head = f'Filter-blocked on {frm} — rescued via {to}'
    stage = meta.get('rescue_stage') or 'sweep'

    if stage == 'add_time':
        tail = ' — routed to alt at add time, alt monitor took over'
    else:
        n = meta.get('retargeted', 0)
        if n:
            tail = f' — {n} symlink(s) retargeted'
        elif meta.get('rescue_outcome') == 'no_symlinks_found':
            tail = ' — alt-debrid has cache, no in-library symlinks to retarget'
        else:
            tail = ' — alt-debrid has cache, file accessible via alt mount'
    return head + tail, head + tail


def _fmt_tb_cached_alt_grabbed(ev, meta):
    tier = meta.get('tier')
    rejected = (meta.get('rejected_provider') or 'debrid')
    tier_part = f' {tier}' if tier else ''
    msg = (f'Recovered — release uncached on {rejected}, grabbed a cached'
           f'{tier_part} alternative on TorBox')
    return msg, msg


def _fmt_debrid_unavailable_marked(ev, meta):
    days = meta.get('age_days')
    attempts = meta.get('search_attempts')
    base = f'Marked unavailable after {days}d' if days else 'Marked unavailable'
    tail = ' — retries continue in arr'
    if attempts and attempts > 1:
        tail = f' — {attempts} searches so far, retries continue in arr'
    return base + tail, base + tail


def _fmt_terminal_error(ev, meta):
    st = meta.get('status') or meta.get('error') or 'unknown'
    prov = meta.get('provider', 'debrid')
    return f'Failed on {prov}: {st}', f'Failed on {prov}: {st}'


def _fmt_uncached_timeout(ev, meta):
    deleted = meta.get('deleted')
    tail = ' — removed from debrid' if deleted else ' — debrid cleanup skipped'
    return f'Timed out waiting for cache{tail}', f'Timed out waiting for cache{tail}'


def _fmt_uncached_rejected(ev, meta):
    prov = meta.get('provider', 'debrid')
    cross = meta.get('cross_confirmed_via')
    suffix = f' (cross-confirmed via {cross})' if cross else ''
    msg = f'Rejected — not cached on {prov}{suffix}'
    return msg, msg


def _fmt_incomplete_release(ev, meta):
    missing = meta.get('missing', [])
    if isinstance(missing, list):
        joined = ', '.join(str(m) for m in missing)
    else:
        joined = str(missing)
    s = f'Incomplete release — missing {joined}' if joined else 'Incomplete release'
    return s, s


def _fmt_alts_exhausted(ev, meta):
    return 'All alternative releases tried and failed', 'All alternative releases tried and failed'


def _fmt_duplicate_skipped(ev, meta):
    prov = meta.get('provider', 'debrid')
    return f'Skipped — already on {prov}', f'Skipped — already on {prov}'


def _fmt_duplicate_linked(ev, meta):
    prov = meta.get('provider', 'debrid')
    return f'Already on {prov} — linking for import', f'Already on {prov} — linking for import'


def _fmt_blocklisted_hash(ev, meta):
    return 'Skipped — info hash is blocklisted', 'Skipped — info hash is blocklisted'


def _fmt_arr_feedback_blocklisted(ev, meta):
    arr = {'sonarr': 'Sonarr', 'radarr': 'Radarr'}.get(
        str(meta.get('arr_service', '')).lower(), 'arr')
    msg = f'Reported failed to {arr} — release blocklisted, new search triggered'
    strikes = meta.get('strikes')
    cap = meta.get('max_strikes')
    if strikes and cap:
        msg += f' (strike {strikes}/{cap})'
    return msg, msg


def _fmt_import_redirected(ev, meta):
    arr = {'sonarr': 'Sonarr', 'radarr': 'Radarr'}.get(
        str(meta.get('arr_service', '')).lower(), 'arr')
    msg = (f"{arr} filed it under {meta.get('from_title') or '?'} — "
           f"imported into {meta.get('to_title') or '?'}")
    return msg, msg


def _fmt_duplicate_link_removed(ev, meta):
    f = meta.get('file') or '?'
    keep = meta.get('keep_file')
    kept = f' (kept {keep})' if keep else ''
    n = meta.get('count') or 1
    if n > 1:
        msg = f'Removed {n} duplicate links, e.g. {f}{kept}'
    else:
        msg = f'Removed duplicate link: {f}{kept}'
    return msg, msg


def _fmt_plex_unavailable_rescan(ev, meta):
    n = meta.get('count') or 1
    msg = (f"Plex rescan — {n} version{'s' if n != 1 else ''} marked unavailable "
           f"during a mount outage {'are' if n != 1 else 'is'} back")
    return msg, msg


def _fmt_plex_superseded_removed(ev, meta):
    n = meta.get('count') or 1
    msg = (f"Plex clean-up — removed {n} old version{'s' if n != 1 else ''} "
           f"left behind by an upgrade")
    return msg, msg


def _fmt_import_misfiled(ev, meta):
    arr = {'sonarr': 'Sonarr', 'radarr': 'Radarr'}.get(
        str(meta.get('arr_service', '')).lower(), 'arr')
    msg = (f"Grabbed for {meta.get('grabbed_title') or '?'} but {arr} "
           f"imported it into {meta.get('imported_title') or '?'}")
    return msg, msg


def _fmt_fake_release_rejected(ev, meta):
    return 'Rejected — fake release', 'Rejected — fake release (video far too short)'


def _fmt_symlink_removal_held(ev, meta):
    msg = (f"{meta.get('links', '?')} links look broken at once "
           f"({meta.get('torrents', '?')} torrents) — kept for now")
    return msg, msg


def _fmt_nothing_linked(ev, meta):
    return 'Nothing could be linked', 'On the mount, but no file in it could be linked'


def _fmt_disc_rip_rejected(ev, meta):
    return 'Rejected — no usable media files', 'Rejected — no usable media files'


def _fmt_wanted_wrong_content(ev, meta):
    why = meta.get('reason')
    msg = 'Rejected — not what was wanted' + (f': {why}' if why else '')
    return msg, msg


def _fmt_debrid_add_failed(ev, meta):
    err = meta.get('error', 'unknown error')
    return f'Debrid add failed — {err}', f'Debrid add failed — {err}'


def _fmt_debrid_add_via_search(ev, meta):
    svc = meta.get('service', 'debrid')
    return f'Added to {svc} via search', f'Added to {svc} via search'


def _fmt_wanted_tb_recovered(ev, meta):
    svc = meta.get('service', 'TorBox')
    msg = f'Recovered Wanted — added cached copy on {svc}'
    return msg, msg


def _fmt_wanted_rd_recovered(ev, meta):
    svc = meta.get('service', 'RealDebrid')
    msg = f'Recovered Wanted — added cached copy on {svc}'
    return msg, msg


def _fmt_wanted_rd_uncached(ev, meta):
    if meta.get('reason') in ('infringing_file', 'infringing_add'):
        msg = 'Wanted recovery — release is filter-blocked on RealDebrid'
    else:
        msg = 'Wanted recovery — not cached on RealDebrid (probe add removed)'
    return msg, msg


def _fmt_wanted_filter_giveup(ev, meta):
    msg = ('Recovery gave up — filter-blocked on RealDebrid and uncached '
           'on TorBox')
    return msg, msg


def _fmt_symlink_create_failed(ev, meta):
    err = meta.get('error', 'unknown error')
    return f'Symlink creation failed — {err}', f'Symlink creation failed — {err}'


def _fmt_task_library_scan(ev, meta):
    m = meta.get('movies', 0)
    s = meta.get('shows', 0)
    sc = meta.get('symlinks_created', 0)
    dur = meta.get('duration_ms')
    pieces = [f'{m} movies', f'{s} shows']
    if sc:
        pieces.append(f'{sc} new symlinks')
    d = fmt_duration_ms(dur)
    if d:
        pieces.append(d)
    short = 'Library scan — ' + ', '.join(pieces)
    return short, short


def _fmt_task_housekeeping(ev, meta):
    return 'Housekeeping — retention/cleanup pass complete', 'Housekeeping — retention/cleanup pass complete'


def _fmt_task_stale_grab_detection(ev, meta):
    found = meta.get('stale_found', 0)
    retried = meta.get('searches_triggered', 0)
    short = f'Stale-grab detection — found {found}, retried {retried}'
    return short, short


def _fmt_task_routing_audit(ev, meta):
    return 'Routing audit — tag/search sweep complete', 'Routing audit — tag/search sweep complete'


def _fmt_task_verify_symlinks(ev, meta):
    r = meta.get('repaired', 0)
    s = meta.get('searched', 0)
    d = meta.get('deleted', 0)
    pieces = []
    if r:
        pieces.append(f'repaired {r}')
    if s:
        pieces.append(f'searched {s}')
    if d:
        pieces.append(f'deleted {d}')
    short = 'Symlink verify — ' + (', '.join(pieces) if pieces else 'nothing to do')
    return short, short


def _fmt_fast_lane_switched(ev, meta):
    n = meta.get('links') or 0
    msg = f"Moved from the TorBox fast lane to the TorBox mount ({n} link{'' if n == 1 else 's'})"
    return msg, msg


def _fmt_fast_lane_unmatched(ev, meta):
    msg = ("Still in the TorBox fast lane after a day — TorBox's WebDAV doesn't list it "
           "under a name zurgarr can match")
    return msg, msg


def _fmt_fast_lane_dropped(ev, meta):
    msg = 'Left the TorBox account while in the TorBox fast lane'
    return msg, msg


def _fmt_mount_selfheal(ev, meta):
    mount = meta.get('mount', 'mount')
    ok = meta.get('restarted')
    if ok:
        short = f'Self-healed dead mount {mount} — rclone remounted'
    else:
        short = (f'Dead mount {mount} — unmounted stale FUSE but rclone '
                 f'restart failed, operator attention needed')
    return short, short


def _fmt_mount_deferred_start(ev, meta):
    mount = meta.get('mount', 'mount')
    short = f'Deferred rclone setup succeeded — {mount} starting'
    return short, short


def _fmt_debrid_expiry_warning(ev, meta):
    torrents = meta.get('torrents', 0)
    accounts = meta.get('accounts', 0)
    warn_days = meta.get('warn_days', 7)
    pieces = []
    if torrents:
        plural = 's' if torrents != 1 else ''
        pieces.append(f'{torrents} torrent{plural} expiring within {warn_days} days')
    if accounts:
        plural = 's' if accounts != 1 else ''
        pieces.append(f'{accounts} account{plural} near expiry')
    short = 'Debrid expiry warning — ' + (', '.join(pieces) if pieces else 'cleared')
    return short, short


def _fmt_seerr_marked_available(ev, meta):
    short = 'Seerr request marked available'
    return short, short


def _fmt_seerr_request_declined(ev, meta):
    short = 'Seerr request declined — recovery gave up'
    return short, short


def _fmt_library_symlink_cleanup(ev, meta):
    s = meta.get('searched', 0)
    d = meta.get('deleted', 0)
    pieces = []
    if s:
        pieces.append(f'searched {s}')
    if d:
        pieces.append(f'deleted {d}')
    short = 'Library symlink cleanup — ' + (', '.join(pieces) if pieces else 'nothing to do')
    return short, short


_CAUSE_FORMATTERS = {
    'library_new_import': _fmt_library_new_import,
    'library_upgrade_replaced': _fmt_library_upgrade_replaced,
    'library_state_init': _fmt_library_state_init,
    'blackhole_new_import': _fmt_blackhole_new_import,
    'blackhole_cache_hit': _fmt_blackhole_cache_hit,
    'blackhole_grab_submitted': _fmt_blackhole_grab_submitted,
    'blackhole_mount_handoff': _fmt_blackhole_mount_handoff,
    'compromise_grab': _fmt_compromise_grab,
    'post_symlink_rescan': _fmt_post_symlink_rescan,
    'post_grab_rescan': _fmt_post_grab_rescan,
    'user_triggered_rescan': _fmt_user_triggered_rescan,
    'missing_file_rescan': _fmt_missing_file_rescan,
    'user_triggered_search': _fmt_user_triggered_search,
    'routing_audit_retry': _fmt_routing_audit_retry,
    'stale_grab_retry': _fmt_stale_grab_retry,
    'symlink_repair_research': _fmt_symlink_repair_research,
    'preference_enforce_search': _fmt_preference_enforce_search,
    'gap_fill_search': _fmt_gap_fill_search,
    'incomplete_release_research': _fmt_incomplete_release_research,
    'local_fallback_grab': _fmt_local_fallback_grab,
    'preference_source_switch': _fmt_preference_source_switch,
    'routing_repaired': _fmt_routing_repaired,
    'arr_deleted_user': _fmt_arr_deleted,
    'arr_deleted_cleanup': _fmt_arr_deleted,
    'auto_blocklist_added': _fmt_auto_blocklist,
    'debrid_unavailable_marked': _fmt_debrid_unavailable_marked,
    'debrid_filtered': _fmt_debrid_filtered,
    'debrid_rescued': _fmt_debrid_rescued,
    'tb_cached_alt_grabbed': _fmt_tb_cached_alt_grabbed,
    'terminal_error': _fmt_terminal_error,
    'uncached_timeout': _fmt_uncached_timeout,
    'uncached_rejected': _fmt_uncached_rejected,
    'incomplete_release': _fmt_incomplete_release,
    'alts_exhausted': _fmt_alts_exhausted,
    'duplicate_skipped': _fmt_duplicate_skipped,
    'duplicate_linked': _fmt_duplicate_linked,
    'blocklisted_hash': _fmt_blocklisted_hash,
    'arr_feedback_blocklisted': _fmt_arr_feedback_blocklisted,
    'import_redirected': _fmt_import_redirected,
    'duplicate_link_removed': _fmt_duplicate_link_removed,
    'plex_unavailable_rescan': _fmt_plex_unavailable_rescan,
    'plex_superseded_removed': _fmt_plex_superseded_removed,
    'import_misfiled': _fmt_import_misfiled,
    'disc_rip_rejected': _fmt_disc_rip_rejected,
    'fake_release_rejected': _fmt_fake_release_rejected,
    'nothing_linked': _fmt_nothing_linked,
    'symlink_removal_held': _fmt_symlink_removal_held,
    'wanted_wrong_content': _fmt_wanted_wrong_content,
    'debrid_add_failed': _fmt_debrid_add_failed,
    'debrid_add_via_search': _fmt_debrid_add_via_search,
    'wanted_tb_recovered': _fmt_wanted_tb_recovered,
    'wanted_rd_recovered': _fmt_wanted_rd_recovered,
    'wanted_rd_uncached': _fmt_wanted_rd_uncached,
    'wanted_filter_giveup': _fmt_wanted_filter_giveup,
    'symlink_create_failed': _fmt_symlink_create_failed,
    'task_library_scan': _fmt_task_library_scan,
    'task_housekeeping': _fmt_task_housekeeping,
    'task_stale_grab_detection': _fmt_task_stale_grab_detection,
    'task_routing_audit': _fmt_task_routing_audit,
    'task_verify_symlinks': _fmt_task_verify_symlinks,
    'library_symlink_cleanup': _fmt_library_symlink_cleanup,
    'mount_selfheal': _fmt_mount_selfheal,
    'fast_lane_switched': _fmt_fast_lane_switched,
    'fast_lane_unmatched': _fmt_fast_lane_unmatched,
    'fast_lane_dropped': _fmt_fast_lane_dropped,
    'mount_deferred_start': _fmt_mount_deferred_start,
    'debrid_expiry_warning': _fmt_debrid_expiry_warning,
    'seerr_marked_available': _fmt_seerr_marked_available,
    'seerr_request_declined': _fmt_seerr_request_declined,
}


def format_event(event):
    """Return {'short': str, 'long': str, 'group_key': tuple} for an event.

    Events emitted before the cause vocabulary existed fall back to the
    raw ``detail`` string. Never raises — a malformed event still produces
    a best-effort string.
    """
    if not isinstance(event, dict):
        return {'short': '', 'long': '', 'group_key': ('',)}

    meta = event.get('meta') or {}
    cause = meta.get('cause') if isinstance(meta, dict) else None
    detail = event.get('detail', '') or ''

    fmt = _CAUSE_FORMATTERS.get(cause) if cause else None
    if fmt:
        try:
            short, long_ = fmt(event, meta)
        except Exception:
            short, long_ = detail, detail
    else:
        short, long_ = detail, detail

    group_key = (
        event.get('type', ''),
        event.get('source', ''),
        cause or '',
        (event.get('media_title') or event.get('title') or ''),
    )
    return {'short': short, 'long': long_, 'group_key': group_key}


__all__ = ['format_event', 'FORMATTER_JS', 'fmt_duration_ms']


# ---------------------------------------------------------------------------
# JS mirror — injected into both activity_page.py and library_page.py so
# the UI renders the same text.  Keep in sync with format_event above.
# ---------------------------------------------------------------------------

FORMATTER_JS = r"""
(function(){
  function sizeHuman(n){
    n = parseInt(n, 10);
    if (!n || n <= 0) return '';
    var units = [['TB', 1099511627776],['GB', 1073741824],['MB', 1048576],['KB', 1024]];
    for (var i=0;i<units.length;i++){
      var u = units[i];
      if (n >= u[1]){
        var v = n / u[1];
        return (v < 10 ? v.toFixed(1) : Math.round(v)) + ' ' + u[0];
      }
    }
    return n + ' B';
  }
  function elapsedHuman(iso){
    if (!iso) return '';
    var then = Date.parse(iso);
    if (isNaN(then)) return '';
    var sec = Math.max(0, Math.floor((Date.now() - then) / 1000));
    if (sec < 60) return sec + 's';
    if (sec < 3600) return Math.floor(sec/60) + 'm';
    if (sec < 86400){
      var h = Math.floor(sec/3600), m = Math.floor((sec%3600)/60);
      return m ? (h+'h '+m+'m') : (h+'h');
    }
    var d = Math.floor(sec/86400), hh = Math.floor((sec%86400)/3600);
    return hh ? (d+'d '+hh+'h') : (d+'d');
  }
  function fileLabel(meta){
    var parts = [];
    if (meta.quality) parts.push(String(meta.quality));
    var sz = sizeHuman(meta.size_bytes);
    if (sz) parts.push(sz);
    return parts.length ? ' (' + parts.join(', ') + ')' : '';
  }
  function cycleSuffix(meta){
    var n = meta.cycle_n;
    if (!n || n < 2) return '';
    var ago = elapsedHuman(meta.cycle_first_ts);
    return ago ? (' — retry #' + n + ', first attempt ' + ago + ' ago') : (' — retry #' + n);
  }
  function cap(s){ s = s || 'arr'; return s.charAt(0).toUpperCase() + s.slice(1); }

  var F = {
    library_new_import: function(ev,m){
      var f = m.file || '';
      return f ? ('New import: ' + f + fileLabel(m)) : 'New debrid file symlinked';
    },
    library_upgrade_replaced: function(ev,m){
      var f = m.file || '', p = m.replaces || '';
      if (f && p) return 'Upgraded: ' + p + ' → ' + f + fileLabel(m);
      if (f) return 'Upgraded: new file ' + f + fileLabel(m);
      return 'Upgraded: previous symlink replaced';
    },
    library_state_init: function(ev,m){
      var f = m.file || '';
      return f ? ('Initial scan linked: ' + f + fileLabel(m)) : 'Initial scan linked existing file';
    },
    blackhole_new_import: function(ev,m){
      var rel = m.release || ev.title || '';
      if (m.count && m.count > 1) return 'Blackhole import: ' + m.count + ' files from ' + rel;
      return rel ? ('Blackhole import from ' + rel) : 'Blackhole import';
    },
    blackhole_cache_hit: function(ev,m){ return 'Cached on ' + (m.provider || 'debrid') + ' — ready to link'; },
    blackhole_grab_submitted: function(ev,m){ return 'Submitted to ' + (m.provider || 'debrid'); },
    blackhole_mount_handoff: function(ev,m){ return 'Ready on ' + (m.provider || 'debrid') + ', mount slow — handed to library scanner'; },
    compromise_grab: function(ev,m){
      var s = 'Compromise grab: preferred ' + (m.preferred_tier||'?') + ', grabbed ' + (m.grabbed_tier||'?');
      if (m.strategy) s += ' (' + m.strategy + ')';
      return s;
    },
    post_symlink_rescan: function(ev,m){ return cap(m.arr_service) + ' rescan — new symlink available for import'; },
    post_grab_rescan:   function(ev,m){ return cap(m.arr_service) + ' rescan — new grab dropped'; },
    user_triggered_rescan: function(ev,m){ return cap(m.arr_service) + ' rescan — user-triggered'; },
    missing_file_rescan: function(ev,m){ return cap(m.arr_service) + ' rescan — its file is gone from the folder'; },
    user_triggered_search: function(ev,m){ return cap(m.arr_service) + ' search — user-triggered'; },
    routing_audit_retry: function(ev,m){ return cap(m.arr_service) + ' search — scheduled routing audit retry' + cycleSuffix(m); },
    stale_grab_retry:   function(ev,m){
      var age = m.age_minutes ? (' (previous grab idle ' + Math.round(m.age_minutes) + 'm)') : '';
      return cap(m.arr_service) + ' search — stale-grab retry' + age + cycleSuffix(m);
    },
    symlink_repair_research: function(ev,m){ return cap(m.arr_service) + ' search — symlink repair fallback' + cycleSuffix(m); },
    preference_enforce_search: function(ev,m){ return cap(m.arr_service) + ' search — preference enforcement' + cycleSuffix(m); },
    gap_fill_search: function(ev,m){ return cap(m.arr_service) + ' search — missing from the library (gap-fill)' + cycleSuffix(m); },
    incomplete_release_research: function(ev,m){ return cap(m.arr_service) + ' search — a release lacked episodes it claimed' + cycleSuffix(m); },
    local_fallback_grab: function(ev,m){ return cap(m.arr_service) + ' local fallback — grabbed from usenet/local indexer'; },
    preference_source_switch: function(ev,m){ return 'Source switch: ' + (m.from||'?') + ' → ' + (m.to||'?'); },
    routing_repaired: function(ev,m){
      var parts = [];
      if (m.tagged_count) parts.push('tagged ' + m.tagged_count + ' item(s)');
      if (m.search_count) parts.push('triggered ' + m.search_count + ' search(es)');
      var detail = parts.length ? parts.join(', ') : 'applied routing fix';
      return cap(m.arr_service) + ' routing repaired — ' + detail;
    },
    arr_deleted_user:    function(ev,m){ return 'Deleted from ' + cap(m.arr_service || m.service) + (m.reason ? ' (' + m.reason + ')' : ''); },
    arr_deleted_cleanup: function(ev,m){ return 'Deleted from ' + cap(m.arr_service || m.service) + (m.reason ? ' (' + m.reason + ')' : ''); },
    auto_blocklist_added: function(ev,m){ return 'Auto-blocklisted: ' + (m.blocklist_reason || m.reason || 'auto-blocklisted'); },
    debrid_unavailable_marked: function(ev,m){
      var base = m.age_days ? ('Marked unavailable after ' + m.age_days + 'd') : 'Marked unavailable';
      var tail = (m.search_attempts && m.search_attempts > 1)
        ? (' — ' + m.search_attempts + ' searches so far, retries continue in arr')
        : ' — retries continue in arr';
      return base + tail;
    },
    debrid_filtered: function(ev,m){
      var reason = m.reason || 'infringing_file';
      var head = 'Filter-blocked on debrid (' + reason + (m.http ? (', HTTP ' + m.http) : '') + ')';
      var actions = [];
      if (m.deleted)     actions.push('removed from debrid');
      if (m.blocklisted) actions.push('hash blocklisted');
      if (m.researched)  actions.push('arr re-search triggered');
      return head + ' — ' + (actions.length ? actions.join(', ') : 'detection only');
    },
    debrid_rescued: function(ev,m){
      var frm = (m.from || '?').toUpperCase();
      var to  = (m.to   || '?').toUpperCase();
      var head = 'Filter-blocked on ' + frm + ' — rescued via ' + to;
      var stage = m.rescue_stage || 'sweep';
      var tail;
      if (stage === 'add_time') {
        tail = ' — routed to alt at add time, alt monitor took over';
      } else {
        var n = m.retargeted || 0;
        if (n) tail = ' — ' + n + ' symlink(s) retargeted';
        else if (m.rescue_outcome === 'no_symlinks_found') tail = ' — alt-debrid has cache, no in-library symlinks to retarget';
        else tail = ' — alt-debrid has cache, file accessible via alt mount';
      }
      return head + tail;
    },
    tb_cached_alt_grabbed: function(ev,m){
      var tier = m.tier ? (' ' + m.tier) : '';
      return 'Recovered — release uncached on ' + (m.rejected_provider||'debrid') + ', grabbed a cached' + tier + ' alternative on TorBox';
    },
    terminal_error: function(ev,m){ return 'Failed on ' + (m.provider||'debrid') + ': ' + (m.status || m.error || 'unknown'); },
    uncached_timeout: function(ev,m){ return 'Timed out waiting for cache' + (m.deleted ? ' — removed from debrid' : ' — debrid cleanup skipped'); },
    uncached_rejected: function(ev,m){ return 'Rejected — not cached on ' + (m.provider||'debrid') + (m.cross_confirmed_via ? ' (cross-confirmed via ' + m.cross_confirmed_via + ')' : ''); },
    incomplete_release: function(ev,m){
      var miss = Array.isArray(m.missing) ? m.missing.join(', ') : String(m.missing || '');
      return miss ? ('Incomplete release — missing ' + miss) : 'Incomplete release';
    },
    alts_exhausted: function(){ return 'All alternative releases tried and failed'; },
    duplicate_skipped: function(ev,m){ return 'Skipped — already on ' + (m.provider||'debrid'); },
    duplicate_linked: function(ev,m){ return 'Already on ' + (m.provider||'debrid') + ' — linking for import'; },
    blocklisted_hash: function(){ return 'Skipped — info hash is blocklisted'; },
    arr_feedback_blocklisted: function(ev,m){
      var arr = m.arr_service === 'sonarr' ? 'Sonarr' : (m.arr_service === 'radarr' ? 'Radarr' : 'arr');
      var msg = 'Reported failed to ' + arr + ' — release blocklisted, new search triggered';
      if (m.strikes && m.max_strikes) msg += ' (strike ' + m.strikes + '/' + m.max_strikes + ')';
      return msg;
    },
    import_redirected: function(ev,m){
      var arr = m.arr_service === 'sonarr' ? 'Sonarr' : (m.arr_service === 'radarr' ? 'Radarr' : 'arr');
      return arr + ' filed it under ' + (m.from_title || '?') + ' — imported into ' + (m.to_title || '?');
    },
    duplicate_link_removed: function(ev,m){
      var f = m.file || '?';
      var kept = m.keep_file ? ' (kept ' + m.keep_file + ')' : '';
      var n = m.count || 1;
      return n > 1 ? 'Removed ' + n + ' duplicate links, e.g. ' + f + kept
                   : 'Removed duplicate link: ' + f + kept;
    },
    plex_unavailable_rescan: function(ev,m){
      var n = m.count || 1;
      return 'Plex rescan — ' + n + ' version' + (n !== 1 ? 's' : '') + ' marked unavailable during a mount outage ' + (n !== 1 ? 'are' : 'is') + ' back';
    },
    plex_superseded_removed: function(ev,m){
      var n = m.count || 1;
      return 'Plex clean-up — removed ' + n + ' old version' + (n !== 1 ? 's' : '') + ' left behind by an upgrade';
    },
    import_misfiled: function(ev,m){
      var arr = m.arr_service === 'sonarr' ? 'Sonarr' : (m.arr_service === 'radarr' ? 'Radarr' : 'arr');
      return 'Grabbed for ' + (m.grabbed_title || '?') + ' but ' + arr + ' imported it into ' + (m.imported_title || '?');
    },
    disc_rip_rejected: function(){ return 'Rejected — no usable media files'; },
    fake_release_rejected: function(){ return 'Rejected — fake release'; },
    symlink_removal_held: function(ev,m){ return (m.links||'?') + ' links look broken at once (' + (m.torrents||'?') + ' torrents) — kept for now'; },
    nothing_linked: function(){ return 'Nothing could be linked'; },
    wanted_wrong_content: function(ev,m){ return 'Rejected — not what was wanted' + (m.reason ? ': ' + m.reason : ''); },
    debrid_add_failed: function(ev,m){ return 'Debrid add failed — ' + (m.error || 'unknown error'); },
    debrid_add_via_search: function(ev,m){ return 'Added to ' + (m.service || 'debrid') + ' via search'; },
    wanted_tb_recovered: function(ev,m){ return 'Recovered Wanted — added cached copy on ' + (m.service || 'TorBox'); },
    wanted_rd_recovered: function(ev,m){ return 'Recovered Wanted — added cached copy on ' + (m.service || 'RealDebrid'); },
    wanted_rd_uncached: function(ev,m){ return (m.reason === 'infringing_file' || m.reason === 'infringing_add') ? 'Wanted recovery — release is filter-blocked on RealDebrid' : 'Wanted recovery — not cached on RealDebrid (probe add removed)'; },
    wanted_filter_giveup: function(){ return 'Recovery gave up — filter-blocked on RealDebrid and uncached on TorBox'; },
    symlink_create_failed: function(ev,m){ return 'Symlink creation failed — ' + (m.error || 'unknown error'); },
    task_library_scan: function(ev,m){
      var parts = [(m.movies||0) + ' movies', (m.shows||0) + ' shows'];
      if (m.symlinks_created) parts.push(m.symlinks_created + ' new symlinks');
      if (m.duration_ms) {
        var ms = Number(m.duration_ms);
        if (isFinite(ms) && ms > 0) {
          parts.push(ms < 1000 ? Math.round(ms) + 'ms' : (ms / 1000).toFixed(1) + 's');
        }
      }
      return 'Library scan — ' + parts.join(', ');
    },
    task_housekeeping: function(){ return 'Housekeeping — retention/cleanup pass complete'; },
    task_stale_grab_detection: function(ev,m){ return 'Stale-grab detection — found ' + (m.stale_found||0) + ', retried ' + (m.searches_triggered||0); },
    task_routing_audit: function(){ return 'Routing audit — tag/search sweep complete'; },
    task_verify_symlinks: function(ev,m){
      var parts = [];
      if (m.repaired) parts.push('repaired ' + m.repaired);
      if (m.searched) parts.push('searched ' + m.searched);
      if (m.deleted)  parts.push('deleted ' + m.deleted);
      return 'Symlink verify — ' + (parts.length ? parts.join(', ') : 'nothing to do');
    },
    library_symlink_cleanup: function(ev,m){
      var parts = [];
      if (m.searched) parts.push('searched ' + m.searched);
      if (m.deleted)  parts.push('deleted ' + m.deleted);
      return 'Library symlink cleanup — ' + (parts.length ? parts.join(', ') : 'nothing to do');
    },
    fast_lane_switched: function(ev,m){
      var n = m.links || 0;
      return 'Moved from the TorBox fast lane to the TorBox mount (' + n + ' link' + (n === 1 ? '' : 's') + ')';
    },
    fast_lane_dropped: function(ev,m){
      return 'Left the TorBox account while in the TorBox fast lane';
    },
    fast_lane_unmatched: function(ev,m){
      return "Still in the TorBox fast lane after a day \u2014 TorBox's WebDAV doesn't list it under a name zurgarr can match";
    },
    mount_selfheal: function(ev,m){
      var mount = m.mount || 'mount';
      if (m.restarted) return 'Self-healed dead mount ' + mount + ' — rclone remounted';
      return 'Dead mount ' + mount + ' — unmounted stale FUSE but rclone restart failed, operator attention needed';
    },
    mount_deferred_start: function(ev,m){
      return 'Deferred rclone setup succeeded — ' + (m.mount || 'mount') + ' starting';
    },
    seerr_marked_available: function(ev,m){
      return 'Seerr request marked available';
    },
    seerr_request_declined: function(ev,m){
      return 'Seerr request declined — recovery gave up';
    },
    debrid_expiry_warning: function(ev,m){
      var t = m.torrents || 0, a = m.accounts || 0, w = m.warn_days || 7;
      var pieces = [];
      if (t) pieces.push(t + ' torrent' + (t !== 1 ? 's' : '') + ' expiring within ' + w + ' days');
      if (a) pieces.push(a + ' account' + (a !== 1 ? 's' : '') + ' near expiry');
      return 'Debrid expiry warning — ' + (pieces.length ? pieces.join(', ') : 'cleared');
    }
  };

  window._formatActivityEvent = function(ev){
    if (!ev || typeof ev !== 'object') return {short:'', long:'', groupKey:''};
    var meta = (ev.meta && typeof ev.meta === 'object') ? ev.meta : {};
    var cause = meta.cause || '';
    var detail = ev.detail || '';
    var s;
    var fmt = cause ? F[cause] : null;
    if (fmt){
      try { s = fmt(ev, meta); } catch(e){ s = detail; }
    } else {
      s = detail;
    }
    return {
      short: s,
      long:  s,
      /* NUL separator — avoids collisions when any field contains '|'. */
      groupKey: [ev.type||'', ev.source||'', cause||'', (ev.media_title||ev.title||'')].join('\u0000')
    };
  };
})();
"""

