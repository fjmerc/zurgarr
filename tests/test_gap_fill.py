"""Tests for the unconditional episode-completeness reconcile (gap-fill).

Verifies the Phase 1 behavior change: ``_search_for_missing_episodes`` now
runs for every monitored item regardless of source preference, driven by
the TMDB-vs-scan diff rather than only the local-only-under-prefer-debrid
case the function previously covered.
"""

import os
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

import pytest

import utils.library_prefs as lp
import utils.tmdb as tmdb_mod


@pytest.fixture(autouse=True)
def _isolate_pending(tmp_dir, monkeypatch):
    pending_path = os.path.join(tmp_dir, 'library_pending.json')
    prefs_path = os.path.join(tmp_dir, 'library_prefs.json')
    monkeypatch.setattr(lp, 'PENDING_PATH', pending_path)
    monkeypatch.setattr(lp, 'PREFS_PATH', prefs_path)


@pytest.fixture
def scanner(monkeypatch):
    from utils.library import LibraryScanner
    monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', '/data/mount')
    monkeypatch.setenv('GAP_FILL_ENABLED', 'true')
    s = LibraryScanner.__new__(LibraryScanner)
    s._alias_norms = {}
    s._search_cooldown = {}
    s._SEARCH_RETRY_HOURS = 6
    s._SEARCH_BUDGET_SECONDS = 30
    s._force_grab_max_attempts = 12
    return s


@pytest.fixture
def mock_sonarr():
    c = MagicMock()
    c.ensure_and_search.return_value = {'status': 'sent', 'command_id': 1}
    return c


@pytest.fixture
def mock_radarr():
    c = MagicMock()
    c.ensure_and_search.return_value = {'status': 'sent', 'command_id': 1}
    return c


def _show(title, present_episodes, year=None):
    """present_episodes: list of (season, episode) that the scan FOUND.
    All marked as source='debrid' by default — what's absent is 'missing'."""
    by_season = {}
    for sn, en in present_episodes:
        by_season.setdefault(sn, []).append({'number': en, 'source': 'debrid'})
    return {
        'title': title,
        'year': year,
        'season_data': [
            {'number': sn, 'episodes': eps} for sn, eps in sorted(by_season.items())
        ],
    }


def _stub_tmdb_episodes(expected):
    """Patch tmdb.get_cached_episode_list to return the given (sn, en) list."""
    def _fake(norm, year=None):
        return [{'season': sn, 'number': en, 'air_date': '2020-01-01'} for sn, en in expected]
    return patch('utils.tmdb.get_cached_episode_list', side_effect=_fake)


class TestRouteSelector:

    def test_prefer_debrid_maps_to_true(self, scanner):
        assert scanner._route_for('foo', {'foo': 'prefer-debrid'}) is True

    def test_prefer_local_maps_to_false(self, scanner):
        assert scanner._route_for('foo', {'foo': 'prefer-local'}) is False

    def test_unset_maps_to_none(self, scanner):
        assert scanner._route_for('foo', {}) is None


class TestComputeMissingEpisodes:

    def test_returns_tmdb_expected_minus_present(self, scanner):
        show = _show('Lucky Hank', [(1, 1), (1, 2), (1, 3)])  # E4 missing
        with _stub_tmdb_episodes([(1, 1), (1, 2), (1, 3), (1, 4)]):
            missing = scanner._compute_missing_episodes(show)
        assert missing == [(1, 4)]

    def test_empty_tmdb_returns_empty_not_everything(self, scanner):
        """Empty TMDB cache must not trigger spurious searches for every episode."""
        show = _show('Unknown', [(1, 1)])
        with _stub_tmdb_episodes([]):
            missing = scanner._compute_missing_episodes(show)
        assert missing == []

    def test_local_counts_as_present(self, scanner):
        """Source=local satisfies the user story — not missing."""
        show = {
            'title': 'Show',
            'year': None,
            'season_data': [{'number': 1, 'episodes': [
                {'number': 1, 'source': 'local'},
                {'number': 2, 'source': 'debrid'},
            ]}],
        }
        with _stub_tmdb_episodes([(1, 1), (1, 2)]):
            assert scanner._compute_missing_episodes(show) == []

    def test_unmonitored_seasons_excluded(self, scanner):
        """Seasons in ``unmonitored_seasons`` must not feed gap-fill — otherwise
        each scan round-trips Sonarr once per unmonitored season only for
        ensure_and_search to short-circuit. Repro: Grey's Anatomy S1–S15
        unmonitored, S22 has one real gap."""
        show = {
            'title': 'Grey\'s Anatomy',
            'year': None,
            'season_data': [{'number': 22, 'episodes': [
                {'number': 1, 'source': 'debrid'},
                {'number': 2, 'source': 'debrid'},
            ]}],
            'unmonitored_seasons': [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
        }
        expected = (
            [(sn, en) for sn in range(1, 16) for en in range(1, 25)]  # S1–S15 full
            + [(22, 1), (22, 2), (22, 3)]  # S22: have 2, missing 1
        )
        with _stub_tmdb_episodes(expected):
            missing = scanner._compute_missing_episodes(show)
        assert missing == [(22, 3)]


class TestGapFillWithoutPreference:
    """Route=None: search runs for shows with no preference set."""

    def test_searches_episode_missing_from_all_sources(self, scanner, mock_sonarr):
        show = _show('Lucky Hank', [(1, 1), (1, 2), (1, 3)])
        with _stub_tmdb_episodes([(1, 1), (1, 2), (1, 3), (1, 4)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {})
        mock_sonarr.ensure_and_search.assert_called_once()
        args, kwargs = mock_sonarr.ensure_and_search.call_args
        # args: (title, tmdb_id, season_number, episode_numbers)
        assert args[2] == 1
        assert args[3] == [4]
        assert kwargs.get('prefer_debrid') is None
        assert kwargs.get('respect_monitored') is True
        # An episode Sonarr already has a file for isn't missing — searching
        # it lets Sonarr "upgrade" it, re-grabbing all day (Gotify spam).
        assert kwargs.get('skip_has_file') is True

    def test_pending_direction_is_to_any(self, scanner, mock_sonarr):
        show = _show('Lucky Hank', [(1, 1)])
        with _stub_tmdb_episodes([(1, 1), (1, 2)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {})
        entry = lp.get_all_pending().get('lucky hank')
        assert entry is not None
        assert entry['direction'] == 'to-any'

    def test_no_search_when_fully_present(self, scanner, mock_sonarr):
        show = _show('Complete Show', [(1, 1), (1, 2)])
        with _stub_tmdb_episodes([(1, 1), (1, 2)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                scanner._search_for_missing_episodes([show], [], {})
        mock_sonarr.ensure_and_search.assert_not_called()


class TestPreferDebridPreserved:
    """Route=True keeps the legacy 'search for debrid copy of local-only' behavior."""

    def test_local_only_episode_still_searched(self, scanner, mock_sonarr):
        show = {
            'title': 'Tulsa King',
            'year': None,
            'season_data': [{'number': 1, 'episodes': [
                {'number': 1, 'source': 'local'},  # local-only, route=True should search
            ]}],
        }
        with _stub_tmdb_episodes([(1, 1)]):  # TMDB says E1 exists (and it's present)
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {'tulsa king': 'prefer-debrid'})
        mock_sonarr.ensure_and_search.assert_called_once()
        _, kwargs = mock_sonarr.ensure_and_search.call_args
        assert kwargs.get('prefer_debrid') is True
        # prefer-debrid force-grabs episodes that HAVE files, on purpose.
        assert not kwargs.get('skip_has_file')
        # prefer-debrid honors Sonarr's monitored flag (same as every other route):
        # unmonitoring a season in Sonarr must suppress gap-fill for that season,
        # even under prefer-debrid force-grab semantics.
        assert kwargs.get('respect_monitored') is True

    def test_pending_direction_is_to_debrid(self, scanner, mock_sonarr):
        show = {
            'title': 'Tulsa King', 'year': None,
            'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'local'}]}],
        }
        with _stub_tmdb_episodes([(1, 1)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {'tulsa king': 'prefer-debrid'})
        entry = lp.get_all_pending().get('tulsa king')
        assert entry['direction'] == 'to-debrid'


class TestGapFillDisabled:

    def test_gap_fill_off_skips_missing_anywhere(self, scanner, monkeypatch, mock_sonarr):
        monkeypatch.setenv('GAP_FILL_ENABLED', 'false')
        show = _show('Lucky Hank', [(1, 1)])  # TMDB says E2 exists, scan has nothing
        with _stub_tmdb_episodes([(1, 1), (1, 2)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                scanner._search_for_missing_episodes([show], [], {})
        mock_sonarr.ensure_and_search.assert_not_called()

    def test_gap_fill_off_preserves_prefer_debrid(self, scanner, monkeypatch, mock_sonarr):
        """Legacy prefer-debrid local-only path must keep working even with gap-fill off."""
        monkeypatch.setenv('GAP_FILL_ENABLED', 'false')
        show = {
            'title': 'Tulsa King', 'year': None,
            'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'local'}]}],
        }
        with _stub_tmdb_episodes([(1, 1)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {'tulsa king': 'prefer-debrid'})
        mock_sonarr.ensure_and_search.assert_called_once()


class TestToAnyResolution:
    """to-any must resolve on any source, never escalate."""

    def test_resolves_on_local_source(self, scanner):
        from utils.library_prefs import set_pending, get_all_pending
        set_pending('foo', [{'season': 1, 'episode': 1}], 'to-any')
        # Simulate a scan where the episode is now present locally
        shows = [{
            'title': 'Foo', 'year': None,
            'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'local'}]}],
        }]
        scanner._clear_resolved_pending(shows, [])
        assert 'foo' not in get_all_pending()

    def test_resolves_on_debrid_source(self, scanner):
        from utils.library_prefs import set_pending, get_all_pending
        set_pending('foo', [{'season': 1, 'episode': 1}], 'to-any')
        shows = [{
            'title': 'Foo', 'year': None,
            'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'debrid'}]}],
        }]
        scanner._clear_resolved_pending(shows, [])
        assert 'foo' not in get_all_pending()

    def test_not_escalated_to_debrid_unavailable(self, scanner):
        """to-any entries must never be promoted to debrid-unavailable regardless of age."""
        from utils.library_prefs import _save_pending, _pending_lock, get_all_pending
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec='seconds')
        with _pending_lock:
            _save_pending({'foo': {
                'direction': 'to-any', 'created': old, 'last_searched': old,
                'episodes': [{'season': 1, 'episode': 1}],
            }})
        scanner._debrid_unavailable_days = 3
        scanner._escalate_stuck_pending()
        assert get_all_pending()['foo']['direction'] == 'to-any'


class TestSkippedStatusHandling:
    """Phase 1.3 hardening: respect_monitored-induced 'skipped' must not
    inflate retry_count or log a misleading error."""

    def test_show_skipped_does_not_touch_pending(self, scanner, mock_sonarr):
        """An unmonitored-all-episodes search result sets cooldown but leaves
        pending state untouched (no retry_count growth)."""
        mock_sonarr.ensure_and_search.return_value = {
            'status': 'skipped', 'message': 'unmonitored', 'service': 'sonarr',
        }
        show = _show('Lucky Hank', [(1, 1)])
        with _stub_tmdb_episodes([(1, 1), (1, 2)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {})
        # Cooldown applied so next scan doesn't re-hit the same (title, season)
        assert ('lucky hank', 1) in scanner._search_cooldown
        # No pending entry created (skipped != sent/pending)
        assert 'lucky hank' not in lp.get_all_pending()

    def test_movie_skipped_does_not_touch_pending(self, scanner, mock_radarr):
        mock_radarr.ensure_and_search.return_value = {
            'status': 'skipped', 'message': 'unmonitored', 'service': 'radarr',
        }
        movie = {'title': 'Dune', 'year': 2021, 'source': ''}
        with patch('utils.arr_client.get_download_service', return_value=(mock_radarr, 'radarr')):
            with patch('utils.tmdb.search_movie', return_value=None):
                scanner._search_for_missing_episodes([], [movie], {})
        assert ('dune', 0) in scanner._search_cooldown
        assert 'dune' not in lp.get_all_pending()


class TestSonarrSkippedReturn:
    """Phase 1.3: Sonarr's ensure_and_search should return 'skipped' (not
    'error') when respect_monitored drops all matched episodes."""

    def test_all_unmonitored_returns_skipped(self):
        from utils.arr_client import SonarrClient
        c = SonarrClient.__new__(SonarrClient)
        c.url = 'http://fake'
        c.api_key = 'k'
        with patch.object(c, 'find_series_in_library', return_value={'id': 1, 'title': 'X'}):
            with patch.object(c, 'get_episodes', return_value=[
                {'id': 10, 'seasonNumber': 1, 'episodeNumber': 1, 'monitored': False, 'hasFile': False},
                {'id': 11, 'seasonNumber': 1, 'episodeNumber': 2, 'monitored': False, 'hasFile': False},
            ]):
                with patch.object(c, '_ensure_debrid_routing', side_effect=lambda s: s):
                    result = c.ensure_and_search(
                        'X', None, 1, [1, 2], prefer_debrid=True, respect_monitored=True,
                    )
        assert result['status'] == 'skipped'


class TestSkipHasFile:
    """Gap-fill must not search episodes/movies the arr already has a file
    for: the arr treats the search as an upgrade hunt and re-grabs (prod
    2026-10-26: The Penguin S01E04 grabbed 7x in 20h, one Gotify each)."""

    def _sonarr(self, episodes):
        from utils.arr_client import SonarrClient
        c = SonarrClient.__new__(SonarrClient)
        c.url, c.api_key = 'http://fake', 'k'
        patches = [
            patch.object(c, 'find_series_in_library', return_value={'id': 1, 'title': 'X'}),
            patch.object(c, 'get_episodes', return_value=episodes),
            patch.object(c, '_clear_unavailable_queue_items'),
            patch.object(c, 'search_episodes', return_value={'id': 5}),
        ]
        return c, patches

    def test_only_episodes_without_files_are_searched(self):
        c, patches = self._sonarr([
            {'id': 10, 'seasonNumber': 1, 'episodeNumber': 3, 'monitored': True, 'hasFile': True},
            {'id': 11, 'seasonNumber': 1, 'episodeNumber': 4, 'monitored': True, 'hasFile': False},
        ])
        with patches[0], patches[1], patches[2], patches[3] as search:
            result = c.ensure_and_search('X', None, 1, [3, 4], skip_has_file=True)
        assert result['status'] == 'sent'
        assert search.call_args.args[0] == [11]

    def test_reports_which_episodes_were_searched(self):
        c, patches = self._sonarr([
            {'id': 10, 'seasonNumber': 1, 'episodeNumber': 3, 'monitored': True, 'hasFile': True},
            {'id': 11, 'seasonNumber': 1, 'episodeNumber': 4, 'monitored': True, 'hasFile': False},
        ])
        with patches[0], patches[1], patches[2], patches[3]:
            result = c.ensure_and_search('X', None, 1, [3, 4], skip_has_file=True)
        assert result['searched_episodes'] == [4]

    def test_gap_fill_pends_only_searched_episodes(self, scanner, mock_sonarr):
        # E1 has a file in Sonarr (not searched) — it mustn't sit in
        # Pending as "searching" forever.
        mock_sonarr.ensure_and_search.return_value = {
            'status': 'sent', 'service': 'sonarr', 'searched_episodes': [2]}
        show = _show('Lucky Hank', [])
        with _stub_tmdb_episodes([(1, 1), (1, 2)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {})
        entry = lp.get_all_pending()['lucky hank']
        assert entry['episodes'] == [{'season': 1, 'episode': 2}]

    def test_radarr_default_still_searches_movie_with_file(self):
        from utils.arr_client import RadarrClient
        c = RadarrClient.__new__(RadarrClient)
        c.url, c.api_key = 'http://fake', 'k'
        movie = {'id': 3, 'title': 'Dune', 'monitored': True, 'hasFile': True}
        with patch.object(c, 'find_movie_in_library', return_value=movie), \
                patch.object(c, '_ensure_local_routing', side_effect=lambda m: m), \
                patch.object(c, '_clear_unavailable_queue_items'), \
                patch.object(c, 'search_movie', return_value={'id': 1}) as search:
            result = c.ensure_and_search('Dune', None, prefer_debrid=False)
        assert result['status'] == 'sent'
        search.assert_called_once()

    def test_radarr_skip_applies_routing_first_like_sonarr(self):
        from utils.arr_client import RadarrClient
        c = RadarrClient.__new__(RadarrClient)
        c.url, c.api_key = 'http://fake', 'k'
        movie = {'id': 3, 'title': 'Dune', 'monitored': True, 'hasFile': True}
        with patch.object(c, 'find_movie_in_library', return_value=movie), \
                patch.object(c, '_ensure_local_routing', side_effect=lambda m: m) as routing:
            result = c.ensure_and_search('Dune', None, prefer_debrid=False, skip_has_file=True)
        assert result['status'] == 'skipped'
        routing.assert_called_once()

    def test_all_with_files_skipped_without_search(self):
        c, patches = self._sonarr([
            {'id': 10, 'seasonNumber': 1, 'episodeNumber': 3, 'monitored': True, 'hasFile': True},
        ])
        with patches[0], patches[1], patches[2], patches[3] as search:
            result = c.ensure_and_search('X', None, 1, [3], skip_has_file=True)
        assert result['status'] == 'skipped'
        search.assert_not_called()

    def test_default_still_searches_files(self):
        c, patches = self._sonarr([
            {'id': 10, 'seasonNumber': 1, 'episodeNumber': 3, 'monitored': True, 'hasFile': True},
        ])
        with patches[0], patches[1], patches[2], patches[3] as search:
            c.ensure_and_search('X', None, 1, [3])
        assert search.call_args.args[0] == [10]

    @pytest.mark.parametrize('prefer', [None, False])
    def test_radarr_movie_with_file_skipped(self, prefer):
        from utils.arr_client import RadarrClient
        c = RadarrClient.__new__(RadarrClient)
        c.url, c.api_key = 'http://fake', 'k'
        movie = {'id': 3, 'title': 'Dune', 'monitored': True, 'hasFile': True}
        with patch.object(c, 'find_movie_in_library', return_value=movie), \
                patch.object(c, '_ensure_local_routing', side_effect=lambda m: m), \
                patch.object(c, '_clear_unavailable_queue_items'), \
                patch.object(c, 'search_movie', return_value={'id': 1}) as search:
            result = c.ensure_and_search('Dune', None, prefer_debrid=prefer,
                                         respect_monitored=True, skip_has_file=True)
        assert result['status'] == 'skipped'
        search.assert_not_called()


class TestDirectionChangeClearsStale:
    """Phase 1.2 hardening: a direction change (e.g., user flips preference)
    must clear the stale-direction pending entry rather than leaving it
    to be poisoned by subsequent error-path writes."""

    def test_to_debrid_entry_cleared_when_route_changes_to_none(self, scanner, mock_sonarr):
        # Seed a stale to-debrid entry
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        old = (_dt.now(_tz.utc) - _td(hours=7)).isoformat(timespec='seconds')
        with lp._pending_lock:
            lp._save_pending({'lucky hank': {
                'direction': 'to-debrid', 'created': old, 'last_searched': old,
                'last_error': 'stale from old preference',
                'episodes': [{'season': 1, 'episode': 1}],
            }})
        # Flip to unset preference — direction becomes to-any
        show = _show('Lucky Hank', [(1, 1)])
        # Sonarr error so no new pending is written — this exposes the zombie
        mock_sonarr.ensure_and_search.return_value = {'status': 'error', 'message': 'no indexers'}
        with _stub_tmdb_episodes([(1, 1), (1, 2)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {})
        # The old to-debrid entry must be gone — not zombified with new error
        entry = lp.get_all_pending().get('lucky hank')
        # Either fully cleared (no entry) or rewritten under new direction; never
        # the old direction with the stale 'last_error' preserved.
        if entry is not None:
            assert entry.get('direction') != 'to-debrid'
            assert entry.get('last_error') != 'stale from old preference'


class TestWarnStalledIncludesToAny:
    """Phase 1.4 hardening: to-any entries must still trigger stall warnings
    after the threshold so users learn about long-standing gaps (even though
    to-any is never escalated to debrid-unavailable)."""

    def test_to_any_warned_after_threshold(self, scanner):
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        scanner._pending_warning_hours = 24
        old = (_dt.now(_tz.utc) - _td(hours=48)).isoformat(timespec='seconds')
        with lp._pending_lock:
            lp._save_pending({'lucky hank': {
                'direction': 'to-any', 'created': old, 'last_searched': old,
                'episodes': [{'season': 1, 'episode': 4}],
            }})
        with patch('utils.notifications.notify') as mock_notify:
            scanner._warn_stalled_pending()
        # warned_at should be set on the entry
        entry = lp.get_all_pending()['lucky hank']
        assert 'warned_at' in entry


class TestMovieGapFill:

    def test_missing_movie_searched_under_unset_preference(self, scanner, mock_radarr):
        movie = {'title': 'Dune', 'year': 2021, 'source': ''}  # missing everywhere
        with patch('utils.arr_client.get_download_service', return_value=(mock_radarr, 'radarr')):
            with patch('utils.tmdb.search_movie', return_value=None):
                scanner._search_for_missing_episodes([], [movie], {})
        mock_radarr.ensure_and_search.assert_called_once()
        _, kwargs = mock_radarr.ensure_and_search.call_args
        assert kwargs.get('prefer_debrid') is None
        assert kwargs.get('respect_monitored') is True
        assert kwargs.get('skip_has_file') is True

    def test_movie_already_on_local_not_searched_under_unset(self, scanner, mock_radarr):
        movie = {'title': 'Dune', 'year': 2021, 'source': 'local'}  # already available
        with patch('utils.arr_client.get_download_service', return_value=(mock_radarr, 'radarr')):
            scanner._search_for_missing_episodes([], [movie], {})
        mock_radarr.ensure_and_search.assert_not_called()


class TestForceGrabCap:
    """Persistent force-grab give-up: after FORCE_GRAB_MAX_ATTEMPTS futile
    debrid re-grabs on a stuck prefer-debrid title, stop poking debrid and
    escalate to debrid-unavailable so TorBox's abuse cooldown isn't re-armed
    every scan."""

    @pytest.fixture(autouse=True)
    def _ledger(self, tmp_dir):
        import importlib
        from utils import attempt_ledger
        importlib.reload(attempt_ledger)
        attempt_ledger.init(config_dir=tmp_dir)
        self.ledger = attempt_ledger
        yield

    def test_bump_on_force_grab(self, scanner, mock_sonarr):
        """A force-grab ('sent' with grabbed>0) increments the season ledger."""
        mock_sonarr.ensure_and_search.return_value = {
            'status': 'sent', 'grabbed': 1, 'service': 'sonarr',
        }
        show = {
            'title': 'Tulsa King', 'year': None,
            'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'local'}]}],
        }
        with _stub_tmdb_episodes([(1, 1)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {'tulsa king': 'prefer-debrid'})
        assert self.ledger.get('fg:tulsa king:s1') == 1

    def test_no_bump_when_not_force_grabbed(self, scanner, mock_sonarr):
        """A plain 'sent' (normal search, no grabbed) must NOT bump the ledger."""
        mock_sonarr.ensure_and_search.return_value = {'status': 'sent', 'service': 'sonarr'}
        show = {
            'title': 'Tulsa King', 'year': None,
            'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'local'}]}],
        }
        with _stub_tmdb_episodes([(1, 1)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {'tulsa king': 'prefer-debrid'})
        assert self.ledger.get('fg:tulsa king:s1') == 0

    def _seed_stale_pending(self, norm, episodes, direction):
        """Write a pending entry whose last_searched is old enough to be a
        stale retry, so the search loop reaches the force-grab gate instead of
        short-circuiting on the retry-cooldown path."""
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec='seconds')
        with lp._pending_lock:
            lp._save_pending({norm: {
                'direction': direction, 'created': old, 'last_searched': old,
                'episodes': episodes,
            }})

    def test_show_caps_and_escalates(self, scanner, mock_sonarr):
        """At the cap, the season is skipped (no ensure_and_search) and the
        title is marked debrid-unavailable."""
        scanner._force_grab_max_attempts = 3
        for _ in range(3):
            self.ledger.bump('fg:tulsa king:s1')
        # Seed a STALE to-debrid pending entry so the loop reaches the gate.
        self._seed_stale_pending('tulsa king', [{'season': 1, 'episode': 1}], 'to-debrid')
        show = {
            'title': 'Tulsa King', 'year': None,
            'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'local'}]}],
        }
        with _stub_tmdb_episodes([(1, 1)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {'tulsa king': 'prefer-debrid'})
        mock_sonarr.ensure_and_search.assert_not_called()
        assert lp.get_all_pending()['tulsa king']['direction'] == 'debrid-unavailable'

    def test_partial_cap_does_not_escalate(self, scanner, mock_sonarr):
        """A multi-season show where only ONE season is capped must NOT be
        escalated to debrid-unavailable when another season had a transient
        error — the title keeps its to-debrid direction and retries later."""
        scanner._force_grab_max_attempts = 3
        for _ in range(3):
            self.ledger.bump('fg:tulsa king:s1')  # S1 capped, S2 fresh
        self._seed_stale_pending(
            'tulsa king',
            [{'season': 1, 'episode': 1}, {'season': 2, 'episode': 1}],
            'to-debrid',
        )
        # S2 (the un-capped season) errors transiently.
        mock_sonarr.ensure_and_search.return_value = {
            'status': 'error', 'message': 'boom', 'service': 'sonarr',
        }
        show = {
            'title': 'Tulsa King', 'year': None,
            'season_data': [
                {'number': 1, 'episodes': [{'number': 1, 'source': 'local'}]},
                {'number': 2, 'episodes': [{'number': 1, 'source': 'local'}]},
            ],
        }
        with _stub_tmdb_episodes([(1, 1), (2, 1)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {'tulsa king': 'prefer-debrid'})
        # Only S2 was searched (S1 was gated); title NOT escalated.
        mock_sonarr.ensure_and_search.assert_called_once()
        assert lp.get_all_pending()['tulsa king']['direction'] == 'to-debrid'

    def test_movie_caps_and_escalates(self, scanner, mock_radarr):
        scanner._force_grab_max_attempts = 2
        for _ in range(2):
            self.ledger.bump('fg:dune')
        self._seed_stale_pending('dune', [{'season': 0, 'episode': 0}], 'to-debrid')
        movie = {'title': 'Dune', 'year': 2021, 'source': 'local'}  # local-only under prefer-debrid
        with patch('utils.arr_client.get_download_service', return_value=(mock_radarr, 'radarr')):
            with patch('utils.tmdb.search_movie', return_value=None):
                scanner._search_for_missing_episodes([], [movie], {'dune': 'prefer-debrid'})
        mock_radarr.ensure_and_search.assert_not_called()
        assert lp.get_all_pending()['dune']['direction'] == 'debrid-unavailable'

    def test_movie_bump_on_force_grab(self, scanner, mock_radarr):
        mock_radarr.ensure_and_search.return_value = {
            'status': 'sent', 'grabbed': 1, 'service': 'radarr',
        }
        movie = {'title': 'Dune', 'year': 2021, 'source': 'local'}
        with patch('utils.arr_client.get_download_service', return_value=(mock_radarr, 'radarr')):
            with patch('utils.tmdb.search_movie', return_value=None):
                scanner._search_for_missing_episodes([], [movie], {'dune': 'prefer-debrid'})
        assert self.ledger.get('fg:dune') == 1

    def test_resolution_resets_ledger(self, scanner):
        """When a to-debrid title lands on debrid, its force-grab counter clears."""
        self.ledger.bump('fg:foo')
        self.ledger.bump('fg:foo:s1')
        lp.set_pending('foo', [{'season': 1, 'episode': 1}], 'to-debrid')
        shows = [{
            'title': 'Foo', 'year': None,
            'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'debrid'}]}],
        }]
        scanner._clear_resolved_pending(shows, [])
        assert self.ledger.get('fg:foo') == 0
        assert self.ledger.get('fg:foo:s1') == 0

    def test_resolution_resets_tbalt_ledger(self, scanner):
        """Resolution also clears the imdb-keyed TB-alt give-up counter for
        the resolved season — other seasons keep their strikes."""
        self.ledger.bump('tbalt:tt123:s1')
        self.ledger.bump('tbalt:tt123:s2')
        lp.set_pending('foo', [{'season': 1, 'episode': 1}], 'to-debrid')
        shows = [{
            'title': 'Foo', 'year': None, 'imdb_id': 'tt123',
            'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'debrid'}]}],
        }]
        scanner._clear_resolved_pending(shows, [])
        assert self.ledger.get('tbalt:tt123:s1') == 0
        assert self.ledger.get('tbalt:tt123:s2') == 1

    def test_resolution_resets_per_episode_tbalt_ledger(self, scanner):
        """Blackhole keys episode-grab TB-alt counters per episode set
        (``s1e1``, ``s1e1e2``).  Resolving S01E01 clears every key whose set
        includes E01 and leaves other episodes' strikes alone."""
        self.ledger.bump('tbalt:tt123:s1e1')
        self.ledger.bump('tbalt:tt123:s1e1e2')
        self.ledger.bump('tbalt:tt123:s1e10')
        self.ledger.bump('tbalt:tt123:s1e2')
        lp.set_pending('foo', [{'season': 1, 'episode': 1}], 'to-debrid')
        shows = [{
            'title': 'Foo', 'year': None, 'imdb_id': 'tt123',
            'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'debrid'}]}],
        }]
        scanner._clear_resolved_pending(shows, [])
        assert self.ledger.get('tbalt:tt123:s1e1') == 0
        assert self.ledger.get('tbalt:tt123:s1e1e2') == 0
        assert self.ledger.get('tbalt:tt123:s1e10') == 1
        assert self.ledger.get('tbalt:tt123:s1e2') == 1

    def test_movie_resolution_resets_tbalt_snone(self, scanner):
        """Movie pendings carry season 0, but blackhole keys movie tbalt
        entries as sNone (parse_release_name returns season=None) — a movie
        resolution must clear both key forms."""
        self.ledger.bump('tbalt:tt456:sNone')
        self.ledger.bump('tbalt:tt456:s0')
        lp.set_pending('dune', [{'season': 0, 'episode': 0}], 'to-debrid')
        movies = [{'title': 'Dune', 'year': 2021, 'source': 'debrid', 'imdb_id': 'tt456'}]
        scanner._clear_resolved_pending([], movies)
        assert self.ledger.get('tbalt:tt456:sNone') == 0
        assert self.ledger.get('tbalt:tt456:s0') == 0

    def test_reboot_collision_skips_tbalt_reset(self, scanner):
        """Reboot siblings share the bare norm with distinct IMDb IDs — a
        bare-keyed pending resolution must not guess which sibling's tbalt:
        counter to clear (either guess could reset the wrong show's strikes
        while leaving the resolved show capped)."""
        self.ledger.bump('tbalt:tt2007:s1')
        self.ledger.bump('tbalt:tt2021:s1')
        lp.set_pending('icarly', [{'season': 1, 'episode': 1}], 'to-debrid')
        shows = [
            {'title': 'iCarly', 'year': 2007, 'imdb_id': 'tt2007',
             '_norm_key': 'icarly (2007)',
             'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'debrid'}]}]},
            {'title': 'iCarly', 'year': 2021, 'imdb_id': 'tt2021',
             '_norm_key': 'icarly (2021)',
             'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'debrid'}]}]},
        ]
        scanner._clear_resolved_pending(shows, [])
        # Pending resolved (fg: still cleared), but neither sibling's
        # tbalt strike is touched — identity is ambiguous at the bare key.
        assert 'icarly' not in lp.get_all_pending()
        assert self.ledger.get('tbalt:tt2007:s1') == 1
        assert self.ledger.get('tbalt:tt2021:s1') == 1


class TestRebootFamilyPendingKey:
    """Pending stays under the bare title (the UI reads, shows and cancels
    it there), but a reboot-family sibling's gap-fill episodes are tagged
    with its own norm.  Untagged, the resolver merged the siblings' episodes
    under the bare key, so Dark Matter (2015)'s S02E06 "satisfied" the 2024
    show's pending S02E06 every scan, the entry was cleared, and gap-fill
    re-searched it each pass (prod 2026-10-26: 4 grabs in 80 min)."""

    def _dm(self, year, present):
        show = _show('Dark Matter', present, year=year)
        show['_norm_key'] = f'dark matter ({year})'
        return show

    def test_family_item_pends_under_bare_key_with_tag(self, scanner, mock_sonarr):
        with _stub_tmdb_episodes([(2, 5), (2, 6)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([self._dm(2024, [(2, 5)])], [], {})
        assert lp.get_all_pending()['dark matter']['episodes'] == [
            {'season': 2, 'episode': 6, 'show': 'dark matter (2024)'}]

    def test_sibling_episodes_do_not_resolve_tagged_pending(self, scanner):
        from utils import attempt_ledger
        lp.set_pending('dark matter', [{'season': 2, 'episode': 6, 'show': 'dark matter (2024)'}],
                       'to-any')
        with patch.object(attempt_ledger, 'prune'):
            scanner._clear_resolved_pending(
                [self._dm(2024, [(2, 5)]), self._dm(2015, [(2, 6)])], [])
        assert lp.get_all_pending()['dark matter']['episodes'] == [
            {'season': 2, 'episode': 6, 'show': 'dark matter (2024)'}]

    def test_own_episode_arriving_resolves_tagged_pending(self, scanner):
        from utils import attempt_ledger
        lp.set_pending('dark matter', [{'season': 2, 'episode': 6, 'show': 'dark matter (2024)'}],
                       'to-any')
        with patch.object(attempt_ledger, 'prune'):
            scanner._clear_resolved_pending([self._dm(2024, [(2, 6)])], [])
        assert 'dark matter' not in lp.get_all_pending()

    def test_sibling_pending_does_not_block_this_shows_search(self, scanner, mock_sonarr):
        # 2015's own pending S02E06 mustn't stop 2024's S02E06 being searched.
        lp.set_pending('dark matter', [{'season': 2, 'episode': 6, 'show': 'dark matter (2015)'}],
                       'to-any')
        with _stub_tmdb_episodes([(2, 5), (2, 6)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([self._dm(2024, [(2, 5)])], [], {})
        mock_sonarr.ensure_and_search.assert_called_once()
        assert mock_sonarr.ensure_and_search.call_args.args[3] == [6]

    def test_own_pending_still_blocks_research(self, scanner, mock_sonarr):
        lp.set_pending('dark matter', [{'season': 2, 'episode': 6, 'show': 'dark matter (2024)'}],
                       'to-any')
        with _stub_tmdb_episodes([(2, 5), (2, 6)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([self._dm(2024, [(2, 5)])], [], {})
        mock_sonarr.ensure_and_search.assert_not_called()

    def test_untagged_bare_entry_blocks_family_item_as_before(self, scanner, mock_sonarr):
        # Entries written by the UI / blackhole hand-off carry no tag.
        lp.set_pending('dark matter', [{'season': 2, 'episode': 6}], 'to-any')
        with _stub_tmdb_episodes([(2, 5), (2, 6)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([self._dm(2024, [(2, 5)])], [], {})
        mock_sonarr.ensure_and_search.assert_not_called()

    def test_tag_for_a_show_no_longer_in_the_library_is_stale(self, scanner):
        # The 2024 sibling is gone (deleted in Sonarr, or re-attributed): its
        # tagged episode can't be judged against the survivor — clear it.
        from utils import attempt_ledger
        lp.set_pending('dark matter', [{'season': 2, 'episode': 9, 'show': 'dark matter (2024)'}],
                       'to-any')
        with patch.object(attempt_ledger, 'prune'):
            scanner._clear_resolved_pending([self._dm(2015, [(2, 6)])], [])
        assert 'dark matter' not in lp.get_all_pending()


class TestSearchCause:
    """Each search says why it ran: an episode or film missing everywhere
    is gap-fill; a local-only one searched for a debrid copy (prefer-debrid)
    is preference enforcement (prod: two LEGO films searched 48 times each
    that way showed only "Radarr search")."""

    def test_missing_everywhere_is_gap_fill(self, scanner, mock_sonarr):
        show = _show('Lucky Hank', [(1, 1)])
        with _stub_tmdb_episodes([(1, 1), (1, 2)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {})
        assert mock_sonarr.ensure_and_search.call_args.kwargs['cause'] == 'gap_fill_search'

    def test_local_only_under_prefer_debrid_is_preference(self, scanner, mock_sonarr):
        show = {'title': 'Tulsa King', 'year': None,
                'season_data': [{'number': 1, 'episodes': [{'number': 1, 'source': 'local'}]}]}
        with _stub_tmdb_episodes([(1, 1)]):
            with patch('utils.arr_client.get_download_service', return_value=(mock_sonarr, 'sonarr')):
                with patch('utils.tmdb.search_show', return_value=None):
                    scanner._search_for_missing_episodes([show], [], {'tulsa king': 'prefer-debrid'})
        assert mock_sonarr.ensure_and_search.call_args.kwargs['cause'] == 'preference_enforce_search'

    @pytest.mark.parametrize('source, pref, cause', [
        ('', {}, 'gap_fill_search'),
        ('', {'dune': 'prefer-debrid'}, 'gap_fill_search'),
        ('local', {'dune': 'prefer-debrid'}, 'preference_enforce_search'),
    ])
    def test_movie_cause(self, scanner, mock_radarr, source, pref, cause):
        movie = {'title': 'Dune', 'year': 2021, 'source': source}
        with patch('utils.arr_client.get_download_service', return_value=(mock_radarr, 'radarr')):
            with patch('utils.tmdb.search_movie', return_value=None):
                scanner._search_for_missing_episodes([], [movie], pref)
        assert mock_radarr.ensure_and_search.call_args.kwargs['cause'] == cause
