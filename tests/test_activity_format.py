"""Golden-file tests for utils.activity_format.format_event.

Every cause slug in utils/history.py CAUSE_* constants must have a
corresponding formatter and a test here — the UI relies on that.
"""

import pytest

from utils.activity_format import format_event


def _ev(cause, **meta_kwargs):
    """Helper: build an event dict with the given cause."""
    return {
        'id': 't',
        'ts': '2026-04-24T12:00:00+00:00',
        'type': 'x',
        'title': 'Thing',
        'meta': {'cause': cause, **meta_kwargs},
    }


def test_library_new_import_with_file():
    ev = _ev('library_new_import', file='Movie.1080p.mkv',
             quality='1080p', size_bytes=4_500_000_000)
    got = format_event(ev)
    assert 'New import: Movie.1080p.mkv' in got['short']
    assert '1080p' in got['short']
    assert '4.2 GB' in got['short']


def test_library_new_import_without_file():
    ev = _ev('library_new_import')
    assert format_event(ev)['short'] == 'New debrid file symlinked'


def test_library_upgrade_replaced_with_both():
    ev = _ev('library_upgrade_replaced', file='Movie.1080p.mkv',
             replaces='Movie.720p.mkv', quality='1080p')
    s = format_event(ev)['short']
    assert 'Upgraded' in s
    assert 'Movie.720p.mkv' in s
    assert 'Movie.1080p.mkv' in s
    assert '1080p' in s


def test_library_state_init_with_file():
    ev = _ev('library_state_init', file='X.mkv')
    assert 'Initial scan linked: X.mkv' in format_event(ev)['short']


def test_post_symlink_rescan_service_cap():
    ev = _ev('post_symlink_rescan', arr_service='radarr')
    assert format_event(ev)['short'] == 'Radarr rescan — new symlink available for import'


def test_routing_audit_retry_cycle_formatting():
    from datetime import datetime, timezone, timedelta
    first_ts = (datetime.now(timezone.utc) - timedelta(days=5, hours=3)).isoformat(
        timespec='seconds')
    ev = _ev('routing_audit_retry', arr_service='radarr',
             cycle_n=14, cycle_first_ts=first_ts)
    s = format_event(ev)['short']
    assert 'Radarr search' in s
    assert 'routing audit retry' in s
    assert 'retry #14' in s
    assert 'first attempt' in s
    # Regression: the d-unit remainder used to compute as "5d 7h" because
    # the divisor was wrongly `unit // 60` (1440) instead of 3600.
    assert '5d 7h' not in s
    # Elapsed spans 5d 3h, give or take a few seconds for test latency.
    assert '5d 3h' in s or '5d 2h' in s


def test_routing_audit_retry_no_cycle_suffix_on_first():
    ev = _ev('routing_audit_retry', arr_service='sonarr', cycle_n=1)
    assert 'retry #' not in format_event(ev)['short']


def test_debrid_unavailable_marked_includes_retries_tail():
    ev = _ev('debrid_unavailable_marked', age_days=3, search_attempts=14)
    s = format_event(ev)['short']
    assert 'Marked unavailable after 3d' in s
    assert '14 searches so far' in s
    assert 'retries continue' in s


def test_debrid_unavailable_marked_without_attempts():
    ev = _ev('debrid_unavailable_marked', age_days=3)
    assert 'retries continue in arr' in format_event(ev)['short']


def test_preference_source_switch_arrow():
    ev = _ev('preference_source_switch', **{'from': 'local', 'to': 'debrid'})
    assert format_event(ev)['short'] == 'Source switch: local → debrid'


def test_task_library_scan_counts():
    ev = _ev('task_library_scan', movies=565, shows=117, duration_ms=80645)
    s = format_event(ev)['short']
    assert '565 movies' in s and '117 shows' in s and '80.6s' in s


def test_task_library_scan_sub_second_uses_ms():
    ev = _ev('task_library_scan', movies=10, shows=2, duration_ms=850)
    s = format_event(ev)['short']
    assert '850ms' in s


def test_task_library_scan_exactly_1000ms_uses_seconds():
    ev = _ev('task_library_scan', movies=1, shows=0, duration_ms=1000)
    s = format_event(ev)['short']
    assert '1.0s' in s


def test_task_library_scan_drops_non_positive_duration():
    """Zero/negative durations are dropped so server and JS renderers agree."""
    from utils.activity_format import fmt_duration_ms
    assert fmt_duration_ms(0) == ''
    assert fmt_duration_ms(-1) == ''
    assert fmt_duration_ms(float('nan')) == ''
    assert fmt_duration_ms('abc') == ''
    assert fmt_duration_ms(None) == ''


def test_task_verify_symlinks_empty_when_no_action():
    ev = _ev('task_verify_symlinks')
    assert 'nothing to do' in format_event(ev)['short']


def test_task_verify_symlinks_with_counts():
    ev = _ev('task_verify_symlinks', repaired=2, searched=5, deleted=1)
    s = format_event(ev)['short']
    assert 'repaired 2' in s and 'searched 5' in s and 'deleted 1' in s


def test_library_symlink_cleanup_empty_when_no_action():
    ev = _ev('library_symlink_cleanup')
    assert 'nothing to do' in format_event(ev)['short']


def test_library_symlink_cleanup_with_counts():
    ev = _ev('library_symlink_cleanup', deleted=24, searched=2)
    s = format_event(ev)['short']
    assert 'deleted 24' in s and 'searched 2' in s
    assert 'Library symlink cleanup' in s


def test_mount_selfheal_restarted():
    ev = _ev('mount_selfheal', mount='/data', restarted=True)
    s = format_event(ev)['short']
    assert 'Self-healed dead mount /data' in s
    assert 'rclone remounted' in s


def test_mount_selfheal_restart_failed():
    ev = _ev('mount_selfheal', mount='/mnt/torbox', restarted=False)
    s = format_event(ev)['short']
    assert 'Dead mount /mnt/torbox' in s
    assert 'operator attention needed' in s


def test_mount_deferred_start():
    ev = _ev('mount_deferred_start', mount='/data/torbox')
    s = format_event(ev)['short']
    assert 'Deferred rclone setup succeeded' in s
    assert '/data/torbox' in s


def test_blackhole_new_import_with_count():
    ev = _ev('blackhole_new_import', count=5, release='Big.Pack.2024')
    assert 'Blackhole import: 5 files from Big.Pack.2024' in format_event(ev)['short']


def test_blackhole_cache_hit_lists_provider():
    ev = _ev('blackhole_cache_hit', provider='realdebrid')
    assert 'realdebrid' in format_event(ev)['short']


def test_blackhole_mount_handoff_lists_provider():
    ev = _ev('blackhole_mount_handoff', provider='torbox')
    s = format_event(ev)['short']
    assert 'torbox' in s
    assert 'library scanner' in s


def test_tb_cached_alt_grabbed_names_rejected_provider_and_tier():
    ev = _ev('tb_cached_alt_grabbed', rejected_provider='realdebrid', tier='1080p')
    s = format_event(ev)['short']
    assert 'realdebrid' in s
    assert '1080p' in s
    assert 'TorBox' in s


def test_tb_cached_alt_grabbed_without_tier_still_renders():
    ev = _ev('tb_cached_alt_grabbed', rejected_provider='realdebrid')
    s = format_event(ev)['short']
    assert 'realdebrid' in s
    assert 'TorBox' in s


def test_wanted_tb_recovered_names_service():
    ev = _ev('wanted_tb_recovered', service='torbox')
    s = format_event(ev)['short']
    assert 'Recovered Wanted' in s
    assert 'torbox' in s


def test_wanted_tb_recovered_defaults_service_to_torbox():
    ev = _ev('wanted_tb_recovered')
    s = format_event(ev)['short']
    assert 'TorBox' in s


def test_wanted_rd_recovered_names_service():
    ev = _ev('wanted_rd_recovered', service='realdebrid')
    s = format_event(ev)['short']
    assert 'Recovered Wanted' in s
    assert 'realdebrid' in s


def test_wanted_rd_recovered_defaults_service_display_case():
    # Default matches the TB formatter's display-cased 'TorBox'.
    ev = _ev('wanted_rd_recovered')
    assert 'RealDebrid' in format_event(ev)['short']


def test_wanted_rd_uncached_plain_miss():
    ev = _ev('wanted_rd_uncached', reason='never_ready')
    s = format_event(ev)['short']
    assert 'not cached on RealDebrid' in s


def test_wanted_rd_uncached_filter_block():
    ev = _ev('wanted_rd_uncached', reason='infringing_file')
    s = format_event(ev)['short']
    assert 'filter-blocked' in s
    assert 'RealDebrid' in s


def test_wanted_rd_uncached_add_time_filter_block():
    ev = _ev('wanted_rd_uncached', reason='infringing_add')
    s = format_event(ev)['short']
    assert 'filter-blocked' in s
    assert 'RealDebrid' in s


def test_wanted_filter_giveup():
    ev = _ev('wanted_filter_giveup', imdb_id='tt9999999', strikes=3)
    s = format_event(ev)['short']
    assert 'gave up' in s
    assert 'RealDebrid' in s
    assert 'TorBox' in s


def test_arr_feedback_blocklisted_names_arr_and_strikes():
    ev = _ev('arr_feedback_blocklisted', arr_service='sonarr',
             info_hash='ABC123', provider='torbox', strikes=2, max_strikes=8)
    s = format_event(ev)['short']
    assert 'Sonarr' in s
    assert 'blocklisted' in s
    assert 'strike 2/8' in s


def test_arr_feedback_blocklisted_radarr_without_strikes():
    ev = _ev('arr_feedback_blocklisted', arr_service='radarr')
    s = format_event(ev)['short']
    assert 'Radarr' in s
    assert 'strike' not in s


def test_import_redirected_names_both_titles():
    ev = _ev('import_redirected', arr_service='sonarr',
             from_title='Dark Matter (2015)', to_title='Dark Matter (2024)')
    s = format_event(ev)['short']
    assert s == 'Sonarr filed it under Dark Matter (2015) — imported into Dark Matter (2024)'


def test_import_misfiled_names_both_titles():
    ev = _ev('import_misfiled', arr_service='radarr',
             grabbed_title='Lucky (2017)', imported_title='Logan Lucky (2017)')
    s = format_event(ev)['short']
    assert s == 'Grabbed for Lucky (2017) but Radarr imported it into Logan Lucky (2017)'


def test_import_redirect_causes_mirrored_in_js():
    from utils.activity_format import FORMATTER_JS
    assert 'import_redirected:' in FORMATTER_JS
    assert 'import_misfiled:' in FORMATTER_JS


def test_duplicate_link_removed_names_both_files():
    ev = _ev('duplicate_link_removed', file='Show.S01E01.mkv',
             keep_file='Show (2020) - S01E01.mkv', count=1)
    s = format_event(ev)['short']
    assert s == 'Removed duplicate link: Show.S01E01.mkv (kept Show (2020) - S01E01.mkv)'


def test_duplicate_link_removed_counts_several():
    ev = _ev('duplicate_link_removed', file='a.mkv', keep_file='b.mkv', count=3)
    assert format_event(ev)['short'] == 'Removed 3 duplicate links, e.g. a.mkv (kept b.mkv)'


def test_duplicate_link_removed_mirrored_in_js():
    from utils.activity_format import FORMATTER_JS
    assert 'duplicate_link_removed:' in FORMATTER_JS


def test_missing_file_rescan_names_arr():
    ev = _ev('missing_file_rescan', arr_service='sonarr')
    assert format_event(ev)['short'] == 'Sonarr rescan — its file is gone from the folder'
    from utils.activity_format import FORMATTER_JS
    assert 'missing_file_rescan:' in FORMATTER_JS


def test_terminal_error_shows_status():
    ev = _ev('terminal_error', provider='realdebrid', status='magnet_error')
    assert 'Failed on realdebrid: magnet_error' == format_event(ev)['short']


def test_debrid_filtered_detection_only():
    """AUTO_REMEDIATE off — no action flags, render as 'detection only'."""
    ev = _ev('debrid_filtered', reason='infringing_file', http=451)
    s = format_event(ev)['short']
    assert 'Filter-blocked on debrid (infringing_file, HTTP 451)' in s
    assert 'detection only' in s


def test_debrid_filtered_with_all_actions():
    """AUTO_REMEDIATE on, everything succeeded — action tail lists each."""
    ev = _ev('debrid_filtered', reason='infringing_file', http=451,
             deleted=True, blocklisted=True, researched=True)
    s = format_event(ev)['short']
    assert 'removed from debrid' in s
    assert 'hash blocklisted' in s
    assert 'arr re-search triggered' in s


def test_debrid_filtered_partial_action():
    """Delete succeeded but arr re-search didn't — only true flags appear."""
    ev = _ev('debrid_filtered', reason='infringing_file', http=451,
             deleted=True, blocklisted=True, researched=False)
    s = format_event(ev)['short']
    assert 'removed from debrid' in s
    assert 'hash blocklisted' in s
    assert 'arr re-search triggered' not in s


def test_debrid_filtered_without_http_still_renders():
    """Defensive: a malformed event missing http still renders cleanly."""
    ev = _ev('debrid_filtered', reason='infringing_file', deleted=True)
    s = format_event(ev)['short']
    assert 'Filter-blocked on debrid (infringing_file)' in s
    assert 'HTTP' not in s
    assert 'removed from debrid' in s


def test_uncached_timeout_deleted_vs_not():
    kept = format_event(_ev('uncached_timeout', deleted=False))['short']
    removed = format_event(_ev('uncached_timeout', deleted=True))['short']
    assert 'debrid cleanup skipped' in kept
    assert 'removed from debrid' in removed


def test_uncached_rejected_renders_cross_confirmation_when_present():
    """The cross-probe path attaches meta['cross_confirmed_via']='torbox' so
    audit-trail readers can distinguish single-probe rejections (chosen
    debrid said no) from cross-confirmed ones (chosen debrid said unknown,
    TB said no).  The formatter must surface that distinction."""
    plain = format_event(_ev('uncached_rejected', provider='realdebrid'))['short']
    crossed = format_event(_ev('uncached_rejected', provider='realdebrid',
                                cross_confirmed_via='torbox'))['short']
    assert 'Rejected — not cached on realdebrid' in plain
    assert '(cross-confirmed' not in plain
    assert 'Rejected — not cached on realdebrid' in crossed
    assert '(cross-confirmed via torbox)' in crossed


def test_unknown_cause_falls_back_to_detail():
    ev = {'id': 't', 'ts': '2026', 'type': 'x', 'title': 'Y',
          'detail': 'legacy string', 'meta': {'cause': 'not_a_real_cause'}}
    assert format_event(ev)['short'] == 'legacy string'


def test_event_without_cause_uses_detail():
    ev = {'id': 't', 'ts': '2026', 'type': 'x', 'title': 'Y',
          'detail': 'before vocab'}
    assert format_event(ev)['short'] == 'before vocab'


def test_event_without_meta_or_detail_is_empty():
    ev = {'id': 't', 'ts': '2026', 'type': 'x', 'title': 'Y'}
    assert format_event(ev)['short'] == ''


def test_malformed_event_no_crash():
    assert format_event(None)['short'] == ''
    assert format_event('not a dict')['short'] == ''
    assert format_event({})['short'] == ''


def test_group_key_includes_type_source_cause_media():
    ev = {'id': 't', 'ts': '2026', 'type': 'search_triggered',
          'title': 'Radarr movie 217', 'source': 'arr',
          'media_title': 'LEGO Marvel',
          'meta': {'cause': 'routing_audit_retry', 'arr_service': 'radarr'}}
    gk = format_event(ev)['group_key']
    assert gk == ('search_triggered', 'arr', 'routing_audit_retry', 'LEGO Marvel')


def test_every_cause_constant_has_a_formatter():
    """Every CAUSE_* constant must map to a formatter or the UI degrades to the
    raw detail string.  Keep parity — this guards against adding a new slug
    and forgetting to wire the renderer."""
    from utils import history, activity_format
    constants = [v for k, v in vars(history).items()
                 if k.startswith('CAUSE_') and isinstance(v, str)]
    missing = [c for c in constants if c not in activity_format._CAUSE_FORMATTERS]
    assert not missing, f'CAUSE_* constants without formatters: {missing}'


def test_debrid_expiry_warning_torrents_and_accounts():
    ev = _ev('debrid_expiry_warning', torrents=3, accounts=1, warn_days=7)
    s = format_event(ev)['short']
    assert '3 torrents expiring within 7 days' in s
    assert '1 account near expiry' in s


def test_debrid_expiry_warning_torrents_only_singular():
    ev = _ev('debrid_expiry_warning', torrents=1, accounts=0, warn_days=14)
    s = format_event(ev)['short']
    assert '1 torrent expiring within 14 days' in s
    assert 'account' not in s


def test_debrid_expiry_warning_accounts_only():
    ev = _ev('debrid_expiry_warning', torrents=0, accounts=2, warn_days=7)
    s = format_event(ev)['short']
    assert '2 accounts near expiry' in s
    assert 'torrent' not in s


def test_debrid_expiry_warning_in_js_table():
    """The JS mirror must carry the same slug or the browser feed degrades
    to the raw detail string."""
    from utils.activity_format import FORMATTER_JS
    assert 'debrid_expiry_warning:' in FORMATTER_JS


def test_seerr_marked_available():
    ev = _ev('seerr_marked_available', tmdb_id=27205, request_id=9)
    s = format_event(ev)['short']
    assert 'marked available' in s.lower()
    assert 'seerr' in s.lower()


def test_seerr_request_declined():
    ev = _ev('seerr_request_declined', tmdb_id=27205, request_id=9)
    s = format_event(ev)['short']
    assert 'declined' in s.lower()
    assert 'gave up' in s.lower()


def test_seerr_causes_in_js_table():
    from utils.activity_format import FORMATTER_JS
    assert 'seerr_marked_available:' in FORMATTER_JS
    assert 'seerr_request_declined:' in FORMATTER_JS


def test_plex_unavailable_rescan_counts_versions():
    ev = _ev('plex_unavailable_rescan', count=1)
    assert format_event(ev)['short'] == ('Plex rescan — 1 version marked unavailable '
                                         'during a mount outage is back')
    ev = _ev('plex_unavailable_rescan', count=12)
    assert format_event(ev)['short'] == ('Plex rescan — 12 versions marked unavailable '
                                         'during a mount outage are back')
    from utils.activity_format import FORMATTER_JS
    assert 'plex_unavailable_rescan:' in FORMATTER_JS


def test_fast_lane_switched():
    ev = _ev('fast_lane_switched', links=3, folder='Show.S01')
    assert format_event(ev)['short'] == 'Moved from the TorBox fast lane to the TorBox mount (3 links)'


def test_fast_lane_unmatched():
    ev = _ev('fast_lane_unmatched')
    assert format_event(ev)['short'] == ("Still in the TorBox fast lane after a day — TorBox's WebDAV "
                                "doesn't list it under a name zurgarr can match")


def test_fast_lane_formatters_in_js():
    from utils.activity_format import FORMATTER_JS
    assert 'fast_lane_switched:' in FORMATTER_JS and 'fast_lane_unmatched:' in FORMATTER_JS



def test_fast_lane_dropped():
    assert format_event(_ev('fast_lane_dropped'))['short'] == \
        'Left the TorBox account while in the TorBox fast lane'


def test_no_media_rejection_names_no_cause_it_cannot_know():
    """The same cause covers disc rips and fake releases (a lone '.exe')."""
    s = format_event(_ev('disc_rip_rejected'))['short']
    assert s == 'Rejected — no usable media files'
    from utils.activity_format import FORMATTER_JS
    assert "disc_rip_rejected: function(){ return 'Rejected — no usable media files'; }" in FORMATTER_JS


def test_plex_superseded_removed_counts_versions():
    ev = _ev('plex_superseded_removed', count=1)
    assert format_event(ev)['short'] == ('Plex clean-up — removed 1 old version '
                                         'left behind by an upgrade')
    ev = _ev('plex_superseded_removed', count=3)
    assert format_event(ev)['short'] == ('Plex clean-up — removed 3 old versions '
                                         'left behind by an upgrade')
    from utils.activity_format import FORMATTER_JS
    assert 'plex_superseded_removed:' in FORMATTER_JS


def test_wanted_wrong_content_names_the_reason():
    ev = _ev('wanted_wrong_content', reason='3 films in one download, not the single film wanted')
    assert format_event(ev)['short'] == ('Rejected — not what was wanted: 3 films in one '
                                         'download, not the single film wanted')
    assert format_event(_ev('wanted_wrong_content'))['short'] == 'Rejected — not what was wanted'
    from utils.activity_format import FORMATTER_JS
    assert 'wanted_wrong_content:' in FORMATTER_JS


@pytest.mark.parametrize('cause, text', [
    ('gap_fill_search', 'Sonarr search — missing from the library (gap-fill)'),
    ('incomplete_release_research', 'Sonarr search — a release lacked episodes it claimed'),
])
def test_search_causes_read_why(cause, text):
    ev = {'id': 't', 'ts': '2026', 'type': 'search_triggered', 'title': 'Sonarr episodes [1]',
          'source': 'arr', 'meta': {'cause': cause, 'arr_service': 'sonarr'}}
    assert format_event(ev)['short'] == text


def test_every_python_formatter_is_mirrored_in_js():
    """The UI renders with FORMATTER_JS; a cause with only a Python
    formatter would show its raw detail string in the browser."""
    import re
    from utils.activity_format import FORMATTER_JS, _CAUSE_FORMATTERS
    missing = [k for k in _CAUSE_FORMATTERS
               if not re.search(r'(^|[\s{,])' + re.escape(k) + r'\s*:', FORMATTER_JS, re.M)]
    assert not missing, f'causes without a FORMATTER_JS entry: {missing}'
