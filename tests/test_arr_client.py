"""Tests for the Arr API client module (utils/arr_client.py)."""

import datetime
import http.client
import json
import os
import time
import urllib.error
import pytest
from unittest.mock import patch, MagicMock

from utils.arr_client import (
    SonarrClient, RadarrClient, OverseerrClient, ArrUnavailable,
    get_download_service, get_configured_services,
    _NOT_FOUND,
    _force_grab_eligible, _force_grab_sort_key, _release_identifier,
    _PROFILE_CACHE_TTL_SECONDS,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def sonarr():
    return SonarrClient('http://sonarr:8989', 'test-key')


@pytest.fixture
def radarr():
    return RadarrClient('http://radarr:7878', 'test-key')


@pytest.fixture
def overseerr():
    return OverseerrClient('http://overseerr:5055', 'test-key')


def _mock_urlopen(response_data, status=200):
    """Create a mock for urllib.request.urlopen that returns JSON data."""
    mock_resp = MagicMock()
    mock_resp.read.return_value = json.dumps(response_data).encode('utf-8')
    mock_resp.__enter__ = MagicMock(return_value=mock_resp)
    mock_resp.__exit__ = MagicMock(return_value=False)
    return mock_resp


# ---------------------------------------------------------------------------
# Force-grab helpers (_force_grab_eligible, _force_grab_sort_key,
# _release_identifier)
# ---------------------------------------------------------------------------

class TestForceGrabEligible:
    def test_non_rejected_is_eligible(self):
        assert _force_grab_eligible({'rejected': False}) is True
        assert _force_grab_eligible({}) is True  # rejected key absent

    def test_cutoff_only_rejection_is_eligible(self):
        r = {'rejected': True,
             'rejections': ['Existing file on disk meets quality cutoff: WEBDL-1080p']}
        assert _force_grab_eligible(r) is True

    def test_preference_only_rejection_is_eligible(self):
        r = {'rejected': True,
             'rejections': ['Existing file on disk is of equal or higher preference: WEBDL-1080p v1']}
        assert _force_grab_eligible(r) is True

    def test_profile_violation_is_ineligible(self):
        r = {'rejected': True,
             'rejections': ['Remux-2160p is not wanted in profile',
                            'Existing file on disk meets quality cutoff: WEBDL-1080p']}
        assert _force_grab_eligible(r) is False

    def test_empty_rejections_list_is_ineligible(self, caplog):
        """rejected=True with no reasons is a malformed response; log + reject."""
        import logging
        with caplog.at_level(logging.WARNING):
            assert _force_grab_eligible({'rejected': True, 'rejections': []}) is False
        assert any('no rejection reasons' in rec.message for rec in caplog.records)

    def test_missing_rejections_key_is_ineligible(self):
        assert _force_grab_eligible({'rejected': True}) is False

    def test_non_string_rejection_entry_does_not_crash(self):
        """Regression: earlier version crashed with AttributeError on None."""
        r = {'rejected': True,
             'rejections': [None, 'Existing file on disk meets quality cutoff: WEBDL-1080p']}
        assert _force_grab_eligible(r) is False  # None entry fails isinstance check

    def test_dict_rejection_entry_does_not_crash(self):
        r = {'rejected': True,
             'rejections': [{'reason': 'x'}, 'meets quality cutoff']}
        assert _force_grab_eligible(r) is False


class TestForceGrabSortKey:
    def test_numeric_score_and_seeders(self):
        assert _force_grab_sort_key({'customFormatScore': 3400, 'seeders': 500}) == (3400, 500)

    def test_zero_score_sorts_above_negative(self):
        assert _force_grab_sort_key({'customFormatScore': 0, 'seeders': 0}) > \
               _force_grab_sort_key({'customFormatScore': -50, 'seeders': 9999})

    def test_missing_score_sorts_below_negative(self):
        negative = _force_grab_sort_key({'customFormatScore': -50, 'seeders': 10})
        missing = _force_grab_sort_key({'seeders': 500})
        assert negative > missing

    def test_string_score_demoted(self):
        """Stringified score from a buggy proxy is treated as unknown."""
        assert _force_grab_sort_key({'customFormatScore': '3400', 'seeders': 5})[0] == float('-inf')

    def test_bool_score_demoted(self):
        """True/False must not sneak past isinstance int."""
        assert _force_grab_sort_key({'customFormatScore': True, 'seeders': 0})[0] == float('-inf')

    def test_float_seeders_accepted(self):
        """Some proxies emit seeders as float; don't demote them."""
        assert _force_grab_sort_key({'customFormatScore': 0, 'seeders': 500.0})[1] == 500.0


class TestReleaseIdentifier:
    def test_prefers_guid(self):
        assert _release_identifier({'guid': 'g', 'infoHash': 'h', 'title': 't'}) == 'g'

    def test_falls_back_to_infohash(self):
        assert _release_identifier({'guid': '', 'infoHash': 'h', 'title': 't'}) == 'h'

    def test_falls_back_to_title(self):
        assert _release_identifier({'title': 't'}) == 't'

    def test_returns_none_when_empty(self):
        assert _release_identifier({'guid': '', 'infoHash': '', 'title': ''}) is None
        assert _release_identifier({}) is None


# ---------------------------------------------------------------------------
# Configuration & routing
# ---------------------------------------------------------------------------

class TestConfiguration:

    def test_unconfigured_client(self):
        client = SonarrClient('', '')
        assert not client.configured

    def test_configured_client(self, sonarr):
        assert sonarr.configured

    def test_missing_url(self):
        client = SonarrClient('', 'key')
        assert not client.configured

    def test_missing_key(self):
        client = SonarrClient('http://localhost', '')
        assert not client.configured

    def test_env_fallback(self, monkeypatch):
        monkeypatch.setenv('SONARR_URL', 'http://env-sonarr:8989')
        monkeypatch.setenv('SONARR_API_KEY', 'env-key')
        client = SonarrClient()
        assert client.configured

    def test_overseerr_uses_seerr_env(self, monkeypatch):
        monkeypatch.setenv('SEERR_ADDRESS', 'http://overseerr:5055')
        monkeypatch.setenv('SEERR_API_KEY', 'seerr-key')
        client = OverseerrClient()
        assert client.configured


class TestServiceRouting:

    def test_nothing_configured(self, monkeypatch):
        for var in ('SONARR_URL', 'SONARR_API_KEY', 'RADARR_URL',
                    'RADARR_API_KEY', 'SEERR_ADDRESS', 'SEERR_API_KEY'):
            monkeypatch.delenv(var, raising=False)
        client, name = get_download_service('show')
        assert client is None
        assert name is None

    def test_sonarr_priority_over_overseerr(self, monkeypatch):
        monkeypatch.setenv('SEERR_ADDRESS', 'http://overseerr:5055')
        monkeypatch.setenv('SEERR_API_KEY', 'key')
        monkeypatch.setenv('SONARR_URL', 'http://sonarr:8989')
        monkeypatch.setenv('SONARR_API_KEY', 'key')
        client, name = get_download_service('show')
        assert name == 'sonarr'

    def test_radarr_priority_over_overseerr(self, monkeypatch):
        monkeypatch.setenv('SEERR_ADDRESS', 'http://overseerr:5055')
        monkeypatch.setenv('SEERR_API_KEY', 'key')
        monkeypatch.setenv('RADARR_URL', 'http://radarr:7878')
        monkeypatch.setenv('RADARR_API_KEY', 'key')
        client, name = get_download_service('movie')
        assert name == 'radarr'

    def test_overseerr_fallback_when_no_sonarr(self, monkeypatch):
        monkeypatch.delenv('SONARR_URL', raising=False)
        monkeypatch.delenv('SONARR_API_KEY', raising=False)
        monkeypatch.setenv('SEERR_ADDRESS', 'http://overseerr:5055')
        monkeypatch.setenv('SEERR_API_KEY', 'key')
        client, name = get_download_service('show')
        assert name == 'overseerr'

    def test_overseerr_fallback_when_no_radarr(self, monkeypatch):
        monkeypatch.delenv('RADARR_URL', raising=False)
        monkeypatch.delenv('RADARR_API_KEY', raising=False)
        monkeypatch.setenv('SEERR_ADDRESS', 'http://overseerr:5055')
        monkeypatch.setenv('SEERR_API_KEY', 'key')
        client, name = get_download_service('movie')
        assert name == 'overseerr'

    def test_get_configured_services_overseerr_only(self, monkeypatch):
        monkeypatch.setenv('SEERR_ADDRESS', 'http://overseerr:5055')
        monkeypatch.setenv('SEERR_API_KEY', 'key')
        monkeypatch.delenv('SONARR_URL', raising=False)
        monkeypatch.delenv('RADARR_URL', raising=False)
        result = get_configured_services()
        assert result == {'show': 'overseerr', 'movie': 'overseerr'}

    def test_mixed_services(self, monkeypatch):
        monkeypatch.delenv('SEERR_ADDRESS', raising=False)
        monkeypatch.delenv('SEERR_API_KEY', raising=False)
        monkeypatch.setenv('SONARR_URL', 'http://sonarr:8989')
        monkeypatch.setenv('SONARR_API_KEY', 'key')
        monkeypatch.delenv('RADARR_URL', raising=False)
        monkeypatch.delenv('RADARR_API_KEY', raising=False)
        result = get_configured_services()
        assert result == {'show': 'sonarr', 'movie': None}


# ---------------------------------------------------------------------------
# Sonarr client
# ---------------------------------------------------------------------------

class TestSonarrClient:

    @patch('urllib.request.urlopen')
    def test_lookup_by_title(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen([{'title': 'Breaking Bad', 'tvdbId': 81189}])
        result = sonarr.lookup_series(title='Breaking Bad')
        assert result['title'] == 'Breaking Bad'

    @patch('urllib.request.urlopen')
    def test_lookup_by_tmdb_id(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen([{'title': 'Breaking Bad', 'tmdbId': 1396}])
        result = sonarr.lookup_series(tmdb_id=1396)
        assert result['tmdbId'] == 1396

    @patch('urllib.request.urlopen')
    def test_lookup_empty_result(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen([])
        result = sonarr.lookup_series(title='Nonexistent')
        assert result is None

    def test_lookup_no_args(self, sonarr):
        assert sonarr.lookup_series() is None

    @patch('urllib.request.urlopen')
    def test_find_series_in_library_by_tmdb(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen([
            {'id': 1, 'title': 'Show A', 'tmdbId': 100},
            {'id': 2, 'title': 'Show B', 'tmdbId': 200},
        ])
        result = sonarr.find_series_in_library(tmdb_id=200)
        assert result['id'] == 2

    @patch('urllib.request.urlopen')
    def test_find_series_in_library_not_found(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen([])
        result = sonarr.find_series_in_library(tmdb_id=999)
        assert result is None

    @patch('urllib.request.urlopen')
    def test_search_episodes(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen({'id': 42})
        result = sonarr.search_episodes([10, 11, 12])
        assert result['id'] == 42

    def test_search_episodes_empty(self, sonarr):
        assert sonarr.search_episodes([]) is None

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_existing_series(self, mock_urlopen, sonarr):
        # get_all_series, get_episodes, queue cleanup, search_episodes
        responses = [
            _mock_urlopen([{'id': 5, 'title': 'My Show', 'tmdbId': 123}]),
            _mock_urlopen([
                {'id': 100, 'seasonNumber': 1, 'episodeNumber': 1},
                {'id': 101, 'seasonNumber': 1, 'episodeNumber': 2},
                {'id': 102, 'seasonNumber': 1, 'episodeNumber': 3},
            ]),
            _mock_urlopen({'records': []}),  # queue cleanup
            _mock_urlopen({'id': 42}),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr.ensure_and_search('My Show', 123, 1, [1, 3])
        assert result['status'] == 'sent'
        assert result['service'] == 'sonarr'
        assert '2 episode(s)' in result['message']

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_records_its_cause(self, mock_urlopen, sonarr, monkeypatch):
        """The search it triggers says why it ran (prod: 142 of 145 search
        events in 30 days had no cause, so the Activity page couldn't say)."""
        mock_urlopen.side_effect = [
            _mock_urlopen([{'id': 5, 'title': 'My Show', 'tmdbId': 123}]),
            _mock_urlopen([{'id': 100, 'seasonNumber': 1, 'episodeNumber': 1}]),
            _mock_urlopen({'records': []}),  # queue cleanup
        ]
        seen = []
        monkeypatch.setattr(sonarr, 'search_episodes',
                            lambda ids, media_title=None, cause=None: seen.append(cause) or {'id': 1})
        sonarr.ensure_and_search('My Show', 123, 1, [1], cause='gap_fill_search')
        assert seen == ['gap_fill_search']

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_not_found(self, mock_urlopen, sonarr):
        # get_all_series empty, lookup empty
        responses = [
            _mock_urlopen([]),
            _mock_urlopen([]),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr.ensure_and_search('Missing Show', None, 1, [1])
        assert result['status'] == 'error'

    @patch('urllib.request.urlopen')
    def test_http_error_returns_none(self, mock_urlopen, sonarr):
        mock_urlopen.side_effect = urllib.error.HTTPError(
            'http://sonarr:8989/api/v3/series', 500, 'Server Error', {}, None
        )
        result = sonarr.lookup_series(title='Test')
        assert result is None

    @patch('urllib.request.urlopen')
    def test_connection_error_returns_none(self, mock_urlopen, sonarr):
        mock_urlopen.side_effect = urllib.error.URLError('Connection refused')
        result = sonarr.lookup_series(title='Test')
        assert result is None

    def test_unconfigured_returns_none(self):
        client = SonarrClient('', '')
        assert client.lookup_series(title='Test') is None

    @patch('urllib.request.urlopen')
    def test_remove_episodes(self, mock_urlopen, sonarr):
        # get_all_series, get_episodes, delete file1, delete file2
        responses = [
            _mock_urlopen([{'id': 5, 'title': 'My Show', 'tmdbId': 123}]),
            _mock_urlopen([
                {'id': 100, 'seasonNumber': 1, 'episodeNumber': 1, 'hasFile': True, 'episodeFileId': 50},
                {'id': 101, 'seasonNumber': 1, 'episodeNumber': 2, 'hasFile': True, 'episodeFileId': 51},
                {'id': 102, 'seasonNumber': 1, 'episodeNumber': 3, 'hasFile': False, 'episodeFileId': 0},
            ]),
            _mock_urlopen({}),  # delete file 50
            _mock_urlopen({}),  # delete file 51
        ]
        mock_urlopen.side_effect = responses
        result = sonarr.remove_episodes('My Show', 123, 1, [1, 2, 3])
        assert result['status'] == 'removed'
        assert result['removed'] == 2

    @patch('urllib.request.urlopen')
    def test_remove_episodes_not_found(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen([])
        result = sonarr.remove_episodes('Missing', None, 1, [1])
        assert result['status'] == 'error'

    @patch('urllib.request.urlopen')
    def test_remove_episodes_no_files(self, mock_urlopen, sonarr):
        responses = [
            _mock_urlopen([{'id': 5, 'title': 'My Show', 'tmdbId': 123}]),
            _mock_urlopen([
                {'id': 100, 'seasonNumber': 1, 'episodeNumber': 1, 'hasFile': False, 'episodeFileId': 0},
            ]),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr.remove_episodes('My Show', 123, 1, [1])
        assert result['status'] == 'error'
        assert 'No files' in result['message']

    @patch('urllib.request.urlopen')
    def test_get_blackhole_tag_id_found(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen([
            {'implementation': 'QBittorrent', 'enable': True, 'tags': []},
            {'implementation': 'TorrentBlackhole', 'enable': True, 'tags': [7]},
        ])
        assert sonarr._get_blackhole_tag_id() == 7

    @patch('urllib.request.urlopen')
    def test_get_blackhole_tag_id_not_found(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen([
            {'implementation': 'QBittorrent', 'enable': True, 'tags': []},
        ])
        assert sonarr._get_blackhole_tag_id() is None

    @patch('urllib.request.urlopen')
    def test_get_blackhole_tag_id_cached(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen([
            {'implementation': 'TorrentBlackhole', 'enable': True, 'tags': [7]},
        ])
        assert sonarr._get_blackhole_tag_id() == 7
        # Second call should not hit the API
        mock_urlopen.side_effect = Exception('should not be called')
        assert sonarr._get_blackhole_tag_id() == 7

    @patch('urllib.request.urlopen')
    def test_get_blackhole_tag_id_zero(self, mock_urlopen, sonarr):
        """Tag ID 0 should be handled correctly, not treated as falsy."""
        mock_urlopen.return_value = _mock_urlopen([
            {'implementation': 'TorrentBlackhole', 'enable': True, 'tags': [0]},
        ])
        assert sonarr._get_blackhole_tag_id() == 0

    @patch('urllib.request.urlopen')
    def test_ensure_debrid_routing_adds_tag(self, mock_urlopen, sonarr):
        sonarr._blackhole_tag_id = 7
        series = {'id': 5, 'title': 'My Show', 'tags': []}
        mock_urlopen.return_value = _mock_urlopen(dict(series, tags=[7]))
        result = sonarr._ensure_debrid_routing(series)
        assert 7 in result['tags']

    @patch('urllib.request.urlopen')
    def test_ensure_debrid_routing_already_tagged(self, mock_urlopen, sonarr):
        sonarr._blackhole_tag_id = 7
        series = {'id': 5, 'title': 'My Show', 'tags': [7]}
        result = sonarr._ensure_debrid_routing(series)
        assert result is series  # no API call needed
        mock_urlopen.assert_not_called()

    @patch('urllib.request.urlopen')
    def test_ensure_local_routing_removes_tag(self, mock_urlopen, sonarr):
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = 8
        series = {'id': 5, 'title': 'My Show', 'tags': [7]}
        mock_urlopen.return_value = _mock_urlopen(dict(series, tags=[8]))
        result = sonarr._ensure_local_routing(series)
        assert 7 not in result['tags']
        assert 8 in result['tags']

    def test_ensure_local_routing_noop_when_no_local_tag(self, sonarr):
        """When no local tag exists, don't remove debrid tag (would leave series unroutable)."""
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = _NOT_FOUND
        series = {'id': 5, 'title': 'My Show', 'tags': [7]}
        result = sonarr._ensure_local_routing(series)
        assert result is series  # unchanged, no PUT

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_with_prefer_debrid(self, mock_urlopen, sonarr):
        """prefer_debrid=True should add the blackhole tag before searching."""
        sonarr._blackhole_tag_id = 7
        responses = [
            _mock_urlopen([{'id': 5, 'title': 'My Show', 'tmdbId': 123, 'tags': []}]),
            _mock_urlopen({'id': 5, 'title': 'My Show', 'tmdbId': 123, 'tags': [7]}),  # PUT
            _mock_urlopen([
                {'id': 100, 'seasonNumber': 1, 'episodeNumber': 1},
            ]),
            _mock_urlopen({'records': []}),  # queue cleanup
            _mock_urlopen({'id': 42}),  # search
        ]
        mock_urlopen.side_effect = responses
        result = sonarr.ensure_and_search('My Show', 123, 1, [1], prefer_debrid=True)
        assert result['status'] == 'sent'

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_prefer_debrid_force_grabs_when_has_file(self, mock_urlopen, sonarr):
        """prefer_debrid=True with existing files should interactive-grab each, dedup by GUID."""
        sonarr._blackhole_tag_id = 7
        responses = [
            _mock_urlopen([{'id': 5, 'title': 'Tulsa King', 'tmdbId': 200, 'tags': [7]}]),  # find
            _mock_urlopen([  # episodes — both have files
                {'id': 100, 'seasonNumber': 1, 'episodeNumber': 1, 'hasFile': True},
                {'id': 101, 'seasonNumber': 1, 'episodeNumber': 2, 'hasFile': True},
            ]),
            _mock_urlopen({'records': []}),  # queue cleanup
            # Episode 100: unique release → push
            _mock_urlopen([
                {'guid': 'ep1-torrent', 'indexerId': 2, 'protocol': 'torrent', 'title': 'S01E01', 'seasonNumber': 1},
            ]),
            _mock_urlopen({'id': 99}),  # push ep1
            # Episode 101: different release → push
            _mock_urlopen([
                {'guid': 'ep2-torrent', 'indexerId': 2, 'protocol': 'torrent', 'title': 'S01E02', 'seasonNumber': 1},
            ]),
            _mock_urlopen({'id': 98}),  # push ep2
        ]
        mock_urlopen.side_effect = responses
        result = sonarr.ensure_and_search('Tulsa King', 200, 1, [1, 2], prefer_debrid=True)
        assert result['status'] == 'sent'
        assert 'Force-grabbed 2' in result['message']

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_prefer_debrid_tries_next_on_failure(self, mock_urlopen, sonarr):
        """If first episode grab fails, try next episode."""
        sonarr._blackhole_tag_id = 7
        responses = [
            _mock_urlopen([{'id': 5, 'title': 'Show', 'tmdbId': 200, 'tags': [7]}]),
            _mock_urlopen([
                {'id': 100, 'seasonNumber': 1, 'episodeNumber': 1, 'hasFile': True},
                {'id': 101, 'seasonNumber': 1, 'episodeNumber': 2, 'hasFile': True},
            ]),
            _mock_urlopen({'records': []}),  # queue cleanup
            _mock_urlopen([]),  # ep 100: no releases
            _mock_urlopen([  # ep 101: has accepted torrent
                {'guid': 'found', 'indexerId': 2, 'protocol': 'torrent', 'title': 'S01E02', 'rejected': False, 'seasonNumber': 1},
            ]),
            _mock_urlopen({'id': 99}),  # push
        ]
        mock_urlopen.side_effect = responses
        result = sonarr.ensure_and_search('Show', 200, 1, [1, 2], prefer_debrid=True)
        assert result['status'] == 'sent'
        assert 'Force-grabbed' in result['message']

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_prefer_debrid_mixed_has_file_and_no_file(self, mock_urlopen, sonarr):
        """Mixed: interactive grab for has-file episodes, normal search for no-file."""
        sonarr._blackhole_tag_id = 7
        responses = [
            _mock_urlopen([{'id': 5, 'title': 'Show', 'tmdbId': 200, 'tags': [7]}]),  # find
            _mock_urlopen([  # episodes: ep1 has file, ep2+3 don't
                {'id': 100, 'seasonNumber': 1, 'episodeNumber': 1, 'hasFile': True},
                {'id': 101, 'seasonNumber': 1, 'episodeNumber': 2, 'hasFile': False},
                {'id': 102, 'seasonNumber': 1, 'episodeNumber': 3, 'hasFile': False},
            ]),
            _mock_urlopen({'records': []}),  # queue cleanup
            _mock_urlopen([  # interactive search for ep1
                {'guid': 'pack', 'indexerId': 2, 'protocol': 'torrent', 'title': 'Season.Pack', 'rejected': False, 'seasonNumber': 1},
            ]),
            _mock_urlopen({'id': 99}),  # push release
            _mock_urlopen({'id': 43}),  # search_episodes for no_file_ids [101, 102]
        ]
        mock_urlopen.side_effect = responses
        result = sonarr.ensure_and_search('Show', 200, 1, [1, 2, 3], prefer_debrid=True)
        assert result['status'] == 'sent'
        assert 'Force-grabbed' in result['message']
        # Verify no_file episodes were searched via normal EpisodeSearch
        search_call = mock_urlopen.call_args_list[-1]
        search_body = json.loads(search_call[0][0].data)
        assert search_body['name'] == 'EpisodeSearch'
        assert set(search_body['episodeIds']) == {101, 102}

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_prefer_debrid_falls_through_when_no_torrents(self, mock_urlopen, sonarr):
        """When interactive grab finds no torrents, fall through to normal search."""
        sonarr._blackhole_tag_id = 7
        responses = [
            _mock_urlopen([{'id': 5, 'title': 'My Show', 'tmdbId': 123, 'tags': [7]}]),  # find
            _mock_urlopen([  # episodes with files
                {'id': 100, 'seasonNumber': 1, 'episodeNumber': 1, 'hasFile': True},
            ]),
            _mock_urlopen({'records': []}),  # queue cleanup
            _mock_urlopen([  # interactive search — only usenet, no torrents
                {'guid': 'abc', 'indexerId': 1, 'protocol': 'usenet', 'title': 'NZB', 'rejected': False},
            ]),
            _mock_urlopen({'id': 42}),  # fallback: normal EpisodeSearch
        ]
        mock_urlopen.side_effect = responses
        result = sonarr.ensure_and_search('My Show', 123, 1, [1], prefer_debrid=True)
        assert result['status'] == 'sent'
        # Should have fallen through to normal search (message won't say Force-grabbed)
        assert 'Force-grabbed' not in result['message']

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_skips_rejected(self, mock_urlopen, sonarr):
        """Rejected releases are excluded — profile rules are respected."""
        responses = [
            _mock_urlopen([
                {'guid': 'bad', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'Remux-2160p', 'rejected': True, 'customFormatScore': -10000},
                {'guid': 'good', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'WEBDL-1080p', 'rejected': False, 'customFormatScore': 3400},
            ]),
            _mock_urlopen({'id': 1}),  # push
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(100, title='Test')
        assert result == 'good'
        push_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert push_body['guid'] == 'good'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_all_rejected_returns_none(self, mock_urlopen, sonarr):
        """When every candidate is rejected, fall through (no push)."""
        responses = [
            _mock_urlopen([
                {'guid': 'r1', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'Remux', 'rejected': True, 'customFormatScore': -10000},
                {'guid': 'r2', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'BR-DISK', 'rejected': True, 'customFormatScore': -20000},
            ]),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(100, title='Test')
        assert result is None
        assert mock_urlopen.call_count == 1  # only GET, no push

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_prefers_higher_custom_format_score(self, mock_urlopen, sonarr):
        """Among accepted releases, highest customFormatScore wins."""
        responses = [
            _mock_urlopen([
                {'guid': 'low', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'HDTV', 'rejected': False, 'customFormatScore': 100},
                {'guid': 'high', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'WEBDL-1080p', 'rejected': False, 'customFormatScore': 3400},
                {'guid': 'mid', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'WEBRip', 'rejected': False, 'customFormatScore': 1600},
            ]),
            _mock_urlopen({'id': 1}),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(100, title='Test')
        assert result == 'high'
        push_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert push_body['guid'] == 'high'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_tie_breaks_on_seeders(self, mock_urlopen, sonarr):
        """Same customFormatScore → higher seeders wins."""
        responses = [
            _mock_urlopen([
                {'guid': 'few', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'A', 'rejected': False, 'customFormatScore': 100, 'seeders': 5},
                {'guid': 'many', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'B', 'rejected': False, 'customFormatScore': 100, 'seeders': 200},
            ]),
            _mock_urlopen({'id': 1}),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(100, title='Test')
        assert result == 'many'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_allows_cutoff_only_rejection(self, mock_urlopen, sonarr):
        """A release rejected ONLY for cutoff-met is still eligible — that's
        the force-grab's intended bypass."""
        responses = [
            _mock_urlopen([
                {'guid': 'cutoff-only', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'S01E01 WEBDL-1080p', 'rejected': True,
                 'rejections': ['Existing file on disk meets quality cutoff: WEBDL-1080p'],
                 'customFormatScore': 3400},
            ]),
            _mock_urlopen({'id': 1}),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(100, title='Test')
        assert result == 'cutoff-only'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_excludes_profile_violation_even_with_cutoff(self, mock_urlopen, sonarr):
        """A rejection combining cutoff-met AND a profile violation is NOT eligible."""
        responses = [
            _mock_urlopen([
                {'guid': 'mixed', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'Remux-2160p', 'rejected': True,
                 'rejections': [
                     'Existing file on disk meets quality cutoff: WEBDL-1080p',
                     'Remux-2160p is not wanted in profile',
                 ],
                 'customFormatScore': -10000},
            ]),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(100, title='Test')
        assert result is None
        assert mock_urlopen.call_count == 1  # no push attempted

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_missing_score_sorts_below_negative(self, mock_urlopen, sonarr):
        """Releases with missing customFormatScore must NOT outrank releases with a
        legitimately negative score. Regression guard for the `or 0` bug."""
        responses = [
            _mock_urlopen([
                {'guid': 'no-score', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'A', 'rejected': False, 'seeders': 500},  # score absent
                {'guid': 'negative', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'B', 'rejected': False, 'customFormatScore': -50, 'seeders': 10},
            ]),
            _mock_urlopen({'id': 1}),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(100, title='Test')
        # -50 > -inf, so the negative-score release wins over the unknown one
        assert result == 'negative'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_dedups_by_infohash(self, mock_urlopen, sonarr):
        """Releases already pushed in a prior iteration (identified by infoHash)
        are skipped, even when the GUID differs."""
        seen = {'abc123hash'}
        responses = [
            _mock_urlopen([
                {'guid': 'different-guid', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'Duplicate pack', 'rejected': False,
                 'infoHash': 'abc123hash', 'seasonNumber': 1},
                {'guid': 'new', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'Fresh', 'rejected': False,
                 'infoHash': 'different-hash', 'seasonNumber': 1},
            ]),
            _mock_urlopen({'id': 1}),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(100, season_number=1, title='Test', seen_guids=seen)
        assert result == 'new'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_skips_usenet(self, mock_urlopen, sonarr):
        """Only torrent releases should be grabbed, not usenet."""
        responses = [
            _mock_urlopen([
                {'guid': 'nzb', 'indexerId': 1, 'protocol': 'usenet', 'title': 'NZB'},
            ]),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(100, title='Test')
        assert result is None

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_filters_by_season(self, mock_urlopen, sonarr):
        """Only releases matching the requested season should be grabbed."""
        responses = [
            _mock_urlopen([
                {'guid': 's1', 'indexerId': 1, 'protocol': 'torrent', 'title': 'S01E01', 'seasonNumber': 1},
                {'guid': 's2', 'indexerId': 1, 'protocol': 'torrent', 'title': 'S02E01', 'seasonNumber': 2},
            ]),
            _mock_urlopen({'id': 10}),  # push
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(200, season_number=2, title='Test')
        assert result == 's2'
        push_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert push_body['guid'] == 's2'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_accepts_multiseason_pack(self, mock_urlopen, sonarr):
        """Multi-season packs (seasonNumber=0) should be accepted for any season."""
        responses = [
            _mock_urlopen([
                {'guid': 'pack', 'indexerId': 1, 'protocol': 'torrent', 'title': 'S01-S03 Complete', 'seasonNumber': 0},
            ]),
            _mock_urlopen({'id': 10}),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(200, season_number=2, title='Test')
        assert result == 'pack'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_accepts_missing_season(self, mock_urlopen, sonarr):
        """Releases without seasonNumber should be accepted (untagged indexer results)."""
        responses = [
            _mock_urlopen([
                {'guid': 'unknown', 'indexerId': 1, 'protocol': 'torrent', 'title': 'Tulsa King'},
            ]),
            _mock_urlopen({'id': 10}),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(200, season_number=1, title='Test')
        assert result == 'unknown'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_deduplicates_by_guid(self, mock_urlopen, sonarr):
        """Releases already in seen_guids should be skipped."""
        responses = [
            _mock_urlopen([
                {'guid': 'already-seen', 'indexerId': 1, 'protocol': 'torrent', 'title': 'Pack', 'seasonNumber': 1},
                {'guid': 'new-one', 'indexerId': 1, 'protocol': 'torrent', 'title': 'Ep2', 'seasonNumber': 1},
            ]),
            _mock_urlopen({'id': 10}),
        ]
        mock_urlopen.side_effect = responses
        result = sonarr._grab_debrid_release(200, season_number=1, title='Test', seen_guids={'already-seen'})
        assert result == 'new-one'

    # --- _fix_indexer_routing: torrent indexer debrid tag ---

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_adds_debrid_tag_to_local_tagged_torrent(self, mock_urlopen, sonarr):
        """Torrent indexer with only the local tag gets debrid tag added."""
        indexers = [
            {'id': 1, 'name': '1337x', 'protocol': 'torrent', 'tags': [5], 'downloadClientId': 0},
        ]
        mock_urlopen.side_effect = [
            _mock_urlopen(indexers),       # GET /indexer
            _mock_urlopen(indexers[0]),     # PUT /indexer/1
        ]
        result = sonarr._fix_indexer_routing(set(), 5, debrid_tag=3)
        assert result is True
        put_call = mock_urlopen.call_args_list[1]
        put_body = json.loads(put_call[0][0].data)
        assert 3 in put_body['tags']
        assert 5 in put_body['tags']

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_warns_custom_tagged_torrent(self, mock_urlopen, sonarr):
        """Torrent indexer with custom tags (not just local) is warned, not modified."""
        indexers = [
            {'id': 1, 'name': '1337x', 'protocol': 'torrent', 'tags': [99], 'downloadClientId': 0},
        ]
        mock_urlopen.return_value = _mock_urlopen(indexers)
        result = sonarr._fix_indexer_routing(set(), 5, debrid_tag=3)
        assert result is False
        assert mock_urlopen.call_count == 1  # only GET, no PUT

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_tags_untagged_torrent(self, mock_urlopen, sonarr):
        """Untagged torrent indexer gets debrid tag (Sonarr v4 requires shared tags)."""
        indexers = [
            {'id': 1, 'name': 'TPB', 'protocol': 'torrent', 'tags': [], 'downloadClientId': 0},
        ]
        mock_urlopen.side_effect = [_mock_urlopen(indexers), _mock_urlopen(indexers[0])]
        result = sonarr._fix_indexer_routing(set(), None, debrid_tag=3)
        assert result is True
        assert mock_urlopen.call_count == 2  # GET + PUT
        put_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert 3 in put_body['tags']

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_tags_untagged_torrent_with_local(self, mock_urlopen, sonarr):
        """Untagged torrent indexer gets both debrid and local tags for dual routing."""
        indexers = [
            {'id': 1, 'name': 'TPB', 'protocol': 'torrent', 'tags': [], 'downloadClientId': 0},
        ]
        mock_urlopen.side_effect = [_mock_urlopen(indexers), _mock_urlopen(indexers[0])]
        result = sonarr._fix_indexer_routing(set(), 5, debrid_tag=3)
        assert result is True
        put_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert 3 in put_body['tags']
        assert 5 in put_body['tags']

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_skips_torrent_already_tagged(self, mock_urlopen, sonarr):
        """Torrent indexer already carrying debrid tag should not be re-written."""
        indexers = [
            {'id': 1, 'name': 'YTS', 'protocol': 'torrent', 'tags': [5, 3], 'downloadClientId': 0},
        ]
        mock_urlopen.return_value = _mock_urlopen(indexers)
        result = sonarr._fix_indexer_routing(set(), None, debrid_tag=3)
        assert result is False
        assert mock_urlopen.call_count == 1  # only GET, no PUT

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_no_debrid_tag_skips_torrent(self, mock_urlopen, sonarr):
        """When debrid_tag is None, torrent indexers are not touched."""
        indexers = [
            {'id': 1, 'name': '1337x', 'protocol': 'torrent', 'tags': [5], 'downloadClientId': 0},
        ]
        mock_urlopen.return_value = _mock_urlopen(indexers)
        result = sonarr._fix_indexer_routing(set(), None, debrid_tag=None)
        assert result is False
        assert mock_urlopen.call_count == 1  # only GET, no PUT

    # --- _search_debrid_missing ---

    @patch('urllib.request.urlopen')
    def test_search_debrid_missing_triggers_search(self, mock_urlopen, sonarr):
        """After indexer fix, debrid-tagged series with missing episodes get searched."""
        sonarr._blackhole_tag_id = 3
        series = [
            {'id': 10, 'tags': [3], 'monitored': True, 'statistics': {'episodeCount': 10, 'episodeFileCount': 5}},
            {'id': 20, 'tags': [5], 'monitored': True, 'statistics': {'episodeCount': 8, 'episodeFileCount': 2}},
            {'id': 30, 'tags': [3], 'monitored': True, 'statistics': {'episodeCount': 6, 'episodeFileCount': 6}},
        ]
        mock_urlopen.side_effect = [
            _mock_urlopen(series),      # GET /series
            _mock_urlopen({}),          # POST /command (series 10)
        ]
        sonarr._search_debrid_missing()
        assert mock_urlopen.call_count == 2  # GET + 1 POST (only series 10 is debrid+missing)
        post_body = json.loads(mock_urlopen.call_args_list[1][0][0].data)
        assert post_body['name'] == 'SeriesSearch'
        assert post_body['seriesId'] == 10

    @patch('urllib.request.urlopen')
    def test_search_debrid_missing_noop_when_none_missing(self, mock_urlopen, sonarr):
        """No search triggered when all debrid series are complete."""
        sonarr._blackhole_tag_id = 3
        series = [
            {'id': 10, 'tags': [3], 'monitored': True, 'statistics': {'episodeCount': 6, 'episodeFileCount': 6}},
        ]
        mock_urlopen.return_value = _mock_urlopen(series)
        sonarr._search_debrid_missing()
        assert mock_urlopen.call_count == 1  # only GET, no POST

    # --- Usenet tag routing ---

    @patch('urllib.request.urlopen')
    def test_get_usenet_tag_id_found(self, mock_urlopen, sonarr):
        """Usenet client + blackhole → usenet tag is created and cached."""
        mock_urlopen.side_effect = [
            # GET /downloadclient
            _mock_urlopen([
                {'implementation': 'Nzbget', 'enable': True, 'tags': [8], 'id': 1, 'name': 'NZBget'},
                {'implementation': 'TorrentBlackhole', 'enable': True, 'tags': [7], 'id': 2},
                {'implementation': 'QBittorrent', 'enable': True, 'tags': [8], 'id': 3, 'name': 'qBit'},
            ]),
            # GET /tag (usenet tag doesn't exist yet)
            _mock_urlopen([{'label': 'debrid', 'id': 7}, {'label': 'standard', 'id': 8}]),
            # POST /tag (create usenet)
            _mock_urlopen({'label': 'usenet', 'id': 9}),
            # PUT /downloadclient/1 (add usenet tag to NZBget)
            _mock_urlopen({'id': 1, 'tags': [8, 9]}),
            # GET /indexer
            _mock_urlopen([]),
        ]
        assert sonarr._get_usenet_tag_id() == 9

    @patch('urllib.request.urlopen')
    def test_get_usenet_tag_id_no_usenet_client(self, mock_urlopen, sonarr):
        """No usenet client → usenet tag is None."""
        mock_urlopen.return_value = _mock_urlopen([
            {'implementation': 'QBittorrent', 'enable': True, 'tags': [8], 'id': 1, 'name': 'qBit'},
            {'implementation': 'TorrentBlackhole', 'enable': True, 'tags': [7], 'id': 2},
        ])
        assert sonarr._get_usenet_tag_id() is None

    @patch('urllib.request.urlopen')
    def test_ensure_local_routing_prefers_usenet(self, mock_urlopen, sonarr):
        """When usenet tag exists, _ensure_local_routing applies usenet tag, not local."""
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = 8
        sonarr._usenet_tag_id = 9
        series = {'id': 5, 'title': 'My Show', 'tags': [7]}
        mock_urlopen.return_value = _mock_urlopen(dict(series, tags=[9]))
        result = sonarr._ensure_local_routing(series)
        assert 9 in result['tags']
        assert 7 not in result['tags']
        assert 8 not in result['tags']

    @patch('urllib.request.urlopen')
    def test_ensure_local_routing_falls_back_to_local(self, mock_urlopen, sonarr):
        """When no usenet tag exists, _ensure_local_routing uses local tag."""
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = 8
        sonarr._usenet_tag_id = _NOT_FOUND
        series = {'id': 5, 'title': 'My Show', 'tags': [7]}
        mock_urlopen.return_value = _mock_urlopen(dict(series, tags=[8]))
        result = sonarr._ensure_local_routing(series)
        assert 8 in result['tags']
        assert 7 not in result['tags']

    @patch('urllib.request.urlopen')
    def test_ensure_local_routing_removes_stale_local_tag(self, mock_urlopen, sonarr):
        """When switching to usenet, stale local tag is removed from series."""
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = 8
        sonarr._usenet_tag_id = 9
        series = {'id': 5, 'title': 'My Show', 'tags': [8]}
        mock_urlopen.return_value = _mock_urlopen(dict(series, tags=[9]))
        result = sonarr._ensure_local_routing(series)
        assert 9 in result['tags']
        assert 8 not in result['tags']

    @patch('urllib.request.urlopen')
    def test_ensure_debrid_routing_removes_usenet_tag(self, mock_urlopen, sonarr):
        """Switching to debrid strips usenet tag alongside local tag."""
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = 8
        sonarr._usenet_tag_id = 9
        series = {'id': 5, 'title': 'My Show', 'tags': [9]}
        mock_urlopen.return_value = _mock_urlopen(dict(series, tags=[7]))
        result = sonarr._ensure_debrid_routing(series)
        assert 7 in result['tags']
        assert 9 not in result['tags']

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_usenet_indexer_gets_both_tags(self, mock_urlopen, sonarr):
        """Usenet indexer gets both local and usenet tags."""
        indexers = [
            {'id': 1, 'name': 'NZBgeek', 'protocol': 'usenet', 'tags': [], 'downloadClientId': 0},
        ]
        mock_urlopen.side_effect = [
            _mock_urlopen(indexers),       # GET /indexer
            _mock_urlopen(indexers[0]),     # PUT /indexer/1
        ]
        sonarr._fix_indexer_routing(set(), 8, debrid_tag=7, usenet_tag=9)
        put_body = json.loads(mock_urlopen.call_args_list[1][0][0].data)
        assert 8 in put_body['tags']
        assert 9 in put_body['tags']

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_usenet_indexer_adds_missing_usenet_tag(self, mock_urlopen, sonarr):
        """Usenet indexer with only local tag gets usenet tag added."""
        indexers = [
            {'id': 1, 'name': 'NZBgeek', 'protocol': 'usenet', 'tags': [8], 'downloadClientId': 0},
        ]
        mock_urlopen.side_effect = [
            _mock_urlopen(indexers),
            _mock_urlopen(indexers[0]),
        ]
        sonarr._fix_indexer_routing(set(), 8, debrid_tag=7, usenet_tag=9)
        put_body = json.loads(mock_urlopen.call_args_list[1][0][0].data)
        assert 8 in put_body['tags']
        assert 9 in put_body['tags']

    # -----------------------------------------------------------------------
    # _audit_untagged_series (self-heal for Overseerr tag=[] misconfig)
    # -----------------------------------------------------------------------

    @patch('urllib.request.urlopen')
    def test_audit_untagged_tags_and_searches(self, mock_urlopen, sonarr):
        """Untagged monitored series gets the debrid tag + SeriesSearch fired."""
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = _NOT_FOUND
        sonarr._usenet_tag_id = _NOT_FOUND
        series_list = [
            {'id': 1, 'title': 'Paradise', 'tags': [], 'monitored': True},
        ]
        mock_urlopen.side_effect = [
            _mock_urlopen(series_list),                                    # GET /series
            _mock_urlopen(dict(series_list[0], tags=[7])),                 # PUT /series/1
            _mock_urlopen({'id': 42}),                                     # POST /command SeriesSearch
        ]
        sonarr._audit_untagged_series()
        # Verify PUT carried the debrid tag
        put_body = json.loads(mock_urlopen.call_args_list[1][0][0].data)
        assert 7 in put_body['tags']
        # Verify SeriesSearch was called for that series id
        cmd_body = json.loads(mock_urlopen.call_args_list[2][0][0].data)
        assert cmd_body == {'name': 'SeriesSearch', 'seriesId': 1}

    @patch('urllib.request.urlopen')
    def test_audit_untagged_skips_already_routed(self, mock_urlopen, sonarr):
        """Series already carrying a routing tag (debrid/local/usenet) left alone."""
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = 8
        sonarr._usenet_tag_id = 9
        series_list = [
            {'id': 1, 'title': 'Debrid', 'tags': [7], 'monitored': True},
            {'id': 2, 'title': 'Local', 'tags': [8], 'monitored': True},
            {'id': 3, 'title': 'Usenet', 'tags': [9], 'monitored': True},
            {'id': 4, 'title': 'Mixed', 'tags': [100, 7], 'monitored': True},
        ]
        mock_urlopen.side_effect = [_mock_urlopen(series_list)]
        sonarr._audit_untagged_series()
        # Only the GET — no PUTs, no searches
        assert mock_urlopen.call_count == 1

    @patch('urllib.request.urlopen')
    def test_audit_untagged_skips_unmonitored(self, mock_urlopen, sonarr):
        """Unmonitored series are not auto-tagged even if untagged."""
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = _NOT_FOUND
        sonarr._usenet_tag_id = _NOT_FOUND
        series_list = [{'id': 1, 'title': 'Archived', 'tags': [], 'monitored': False}]
        mock_urlopen.side_effect = [_mock_urlopen(series_list)]
        sonarr._audit_untagged_series()
        assert mock_urlopen.call_count == 1

    @patch('urllib.request.urlopen')
    def test_audit_untagged_preserves_user_tags(self, mock_urlopen, sonarr):
        """Non-routing user tags are preserved when adding the debrid tag."""
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = 8
        sonarr._usenet_tag_id = _NOT_FOUND
        series = {'id': 1, 'title': 'Tagged', 'tags': [42], 'monitored': True}
        mock_urlopen.side_effect = [
            _mock_urlopen([series]),
            _mock_urlopen(dict(series, tags=[42, 7])),
            _mock_urlopen({'id': 99}),
        ]
        sonarr._audit_untagged_series()
        put_body = json.loads(mock_urlopen.call_args_list[1][0][0].data)
        assert 42 in put_body['tags']
        assert 7 in put_body['tags']

    @patch('urllib.request.urlopen')
    def test_audit_untagged_respects_cap(self, mock_urlopen, sonarr):
        """More than 25 untagged series: only the first 25 are processed."""
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = _NOT_FOUND
        sonarr._usenet_tag_id = _NOT_FOUND
        series_list = [
            {'id': i, 'title': f'S{i}', 'tags': [], 'monitored': True}
            for i in range(30)
        ]
        responses = [_mock_urlopen(series_list)]
        # Implementation PUTs all 25 first, then searches all 25
        for s in series_list[:25]:
            responses.append(_mock_urlopen(dict(s, tags=[7])))
        for _ in range(25):
            responses.append(_mock_urlopen({'id': 1}))
        mock_urlopen.side_effect = responses
        sonarr._audit_untagged_series()
        # 1 GET + 25 PUT + 25 search = 51 calls
        assert mock_urlopen.call_count == 51

    @patch('urllib.request.urlopen')
    def test_audit_untagged_no_blackhole_tag(self, mock_urlopen, sonarr):
        """No blackhole tag configured → early return, no API calls."""
        sonarr._blackhole_tag_id = _NOT_FOUND
        sonarr._audit_untagged_series()
        mock_urlopen.assert_not_called()

    def test_audit_untagged_kill_switch(self, sonarr, monkeypatch):
        """ROUTING_AUTO_TAG_UNTAGGED=false disables the sweep entirely."""
        monkeypatch.setenv('ROUTING_AUTO_TAG_UNTAGGED', 'false')
        sonarr._blackhole_tag_id = 7
        with patch('urllib.request.urlopen') as mock_urlopen:
            sonarr._audit_untagged_series()
            mock_urlopen.assert_not_called()

    @patch('urllib.request.urlopen')
    def test_audit_untagged_search_only_for_successfully_tagged(self, mock_urlopen, sonarr):
        """PUT failure on one series means that series is not searched."""
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = _NOT_FOUND
        sonarr._usenet_tag_id = _NOT_FOUND
        series_list = [
            {'id': 1, 'title': 'OK', 'tags': [], 'monitored': True},
            {'id': 2, 'title': 'Fails', 'tags': [], 'monitored': True},
        ]
        # GET, PUT-OK, PUT-fail (HTTPError), then only ONE search for id=1
        mock_urlopen.side_effect = [
            _mock_urlopen(series_list),
            _mock_urlopen(dict(series_list[0], tags=[7])),
            urllib.error.HTTPError('u', 500, 'err', {}, None),
            _mock_urlopen({'id': 99}),
        ]
        sonarr._audit_untagged_series()
        # Last call should be SeriesSearch for id=1 only
        last_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert last_body == {'name': 'SeriesSearch', 'seriesId': 1}

    @patch('urllib.request.urlopen')
    def test_audit_untagged_empty_body_put_still_triggers_search(self, mock_urlopen, sonarr):
        """200-with-empty-body PUT (proxy strips body) must still count as success.

        Regression guard: an earlier revision relied on `_ensure_debrid_routing`'s
        return-shape check, which treated empty-body responses as failure and
        silently skipped the search for series that were actually tagged
        server-side.
        """
        sonarr._blackhole_tag_id = 7
        sonarr._local_tag_id = _NOT_FOUND
        sonarr._usenet_tag_id = _NOT_FOUND
        series = {'id': 1, 'title': 'EmptyBody', 'tags': [], 'monitored': True}
        # Mock a 200 response with empty body (urlopen -> empty bytes -> {})
        empty_resp = MagicMock()
        empty_resp.read.return_value = b''
        empty_resp.__enter__ = MagicMock(return_value=empty_resp)
        empty_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.side_effect = [
            _mock_urlopen([series]),
            empty_resp,                    # PUT returns 200 with empty body
            _mock_urlopen({'id': 42}),     # Search should still fire
        ]
        sonarr._audit_untagged_series()
        # Verify a search was actually fired for id=1
        assert mock_urlopen.call_count == 3
        last_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert last_body == {'name': 'SeriesSearch', 'seriesId': 1}


# ---------------------------------------------------------------------------
# Radarr client
# ---------------------------------------------------------------------------

class TestEnsureAndSearchNoAutoAdd:
    def test_sonarr_series_not_added_when_asked_not_to(self, sonarr, monkeypatch):
        calls = []
        monkeypatch.setattr(sonarr, 'find_series_in_library', lambda **kw: None)
        monkeypatch.setattr(sonarr, 'lookup_series', lambda **kw: calls.append('lookup') or {'title': 'X'})
        monkeypatch.setattr(sonarr, 'add_series', lambda *a, **kw: calls.append('add') or {'id': 1})
        result = sonarr.ensure_and_search('Dark Matter', 62196, 2, [1], add_missing=False)
        assert result['status'] == 'not_in_arr'
        assert calls == []

    def test_unreachable_sonarr_is_not_reported_as_not_in_sonarr(self, sonarr, monkeypatch):
        def find(**kw):
            assert kw.get('strict') is True
            raise ArrUnavailable('sonarr request failed')
        monkeypatch.setattr(sonarr, 'find_series_in_library', find)
        result = sonarr.ensure_and_search('Some Show', 1, 1, [1], add_missing=False)
        assert result['status'] == 'error'
        assert 'unreachable' in result['message']

    def test_unreachable_radarr_is_not_reported_as_not_in_radarr(self, radarr, monkeypatch):
        def find(**kw):
            raise ArrUnavailable('radarr request failed')
        monkeypatch.setattr(radarr, 'find_movie_in_library', find)
        result = radarr.ensure_and_search('Some Film', 1, add_missing=False)
        assert result['status'] == 'error'

    def test_sonarr_still_adds_by_default(self, sonarr, monkeypatch):
        # The library page's Download button relies on this.
        calls = []
        monkeypatch.setattr(sonarr, 'find_series_in_library', lambda **kw: None)
        monkeypatch.setattr(sonarr, 'lookup_series', lambda **kw: calls.append('lookup') or None)
        result = sonarr.ensure_and_search('Some Show', 1, 1, [1])
        assert calls == ['lookup']
        assert result['status'] == 'error'   # lookup found nothing


class TestRadarrClient:

    @patch('urllib.request.urlopen')
    def test_lookup_by_title(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen([{'title': 'Inception', 'tmdbId': 27205}])
        result = radarr.lookup_movie(title='Inception')
        assert result['title'] == 'Inception'

    @patch('urllib.request.urlopen')
    def test_lookup_by_tmdb_id(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen([{'title': 'Inception', 'tmdbId': 27205}])
        result = radarr.lookup_movie(tmdb_id=27205)
        assert result['tmdbId'] == 27205

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_existing_with_file(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen([
            {'id': 1, 'title': 'Inception', 'tmdbId': 27205, 'hasFile': True, 'tags': []}
        ])
        result = radarr.ensure_and_search('Inception', 27205)
        assert result['status'] == 'exists'

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_records_its_cause(self, mock_urlopen, radarr, monkeypatch):
        mock_urlopen.side_effect = [
            _mock_urlopen([{'id': 1, 'title': 'Inception', 'tmdbId': 27205, 'hasFile': True, 'tags': []}]),
            _mock_urlopen([]),  # download clients (no blackhole)
            _mock_urlopen({'records': []}),  # queue cleanup
        ]
        seen = []
        monkeypatch.setattr(radarr, 'search_movie',
                            lambda mid, media_title=None, cause=None: seen.append(cause) or {'id': 1})
        radarr.ensure_and_search('Inception', 27205, prefer_debrid=False,
                                 cause='user_triggered_search')
        assert seen == ['user_triggered_search']

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_existing_with_file_prefer_debrid_triggers_search(self, mock_urlopen, radarr):
        """When prefer_debrid is set (local), hasFile should not block routing + search."""
        responses = [
            _mock_urlopen([{'id': 1, 'title': 'Inception', 'tmdbId': 27205, 'hasFile': True, 'tags': []}]),
            _mock_urlopen([]),  # download clients (no blackhole)
            _mock_urlopen({'records': []}),  # queue cleanup
            _mock_urlopen({'id': 42}),  # search_movie
        ]
        mock_urlopen.side_effect = responses
        result = radarr.ensure_and_search('Inception', 27205, prefer_debrid=False)
        assert result['status'] == 'sent'

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_prefer_debrid_force_grabs_when_has_file(self, mock_urlopen, radarr):
        """prefer_debrid=True with existing file should use interactive grab."""
        radarr._blackhole_tag_id = 7
        responses = [
            _mock_urlopen([{'id': 1, 'title': 'Inception', 'tmdbId': 27205, 'hasFile': True, 'tags': [7]}]),
            _mock_urlopen({'records': []}),  # queue cleanup
            _mock_urlopen([  # interactive search releases
                {'guid': 'abc', 'indexerId': 1, 'protocol': 'usenet', 'title': 'NZB', 'rejected': False},
                {'guid': 'def', 'indexerId': 2, 'protocol': 'torrent', 'title': 'Torrent', 'rejected': False},
            ]),
            _mock_urlopen({'id': 99}),  # push release
        ]
        mock_urlopen.side_effect = responses
        result = radarr.ensure_and_search('Inception', 27205, prefer_debrid=True)
        assert result['status'] == 'sent'
        assert 'Force-grabbed' in result['message']
        push_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert push_body['protocol'] == 'torrent'

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_prefer_debrid_falls_through_movie(self, mock_urlopen, radarr):
        """When interactive grab finds no torrents for movie, fall through to normal search."""
        radarr._blackhole_tag_id = 7
        responses = [
            _mock_urlopen([{'id': 1, 'title': 'Inception', 'tmdbId': 27205, 'hasFile': True, 'tags': [7]}]),
            _mock_urlopen({'records': []}),  # queue cleanup
            _mock_urlopen([]),  # interactive search — no releases at all
            _mock_urlopen({'id': 42}),  # fallback: normal MoviesSearch
        ]
        mock_urlopen.side_effect = responses
        result = radarr.ensure_and_search('Inception', 27205, prefer_debrid=True)
        assert result['status'] == 'sent'
        assert 'Force-grabbed' not in result['message']

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_skips_rejected_movie(self, mock_urlopen, radarr):
        """Rejected releases are excluded — Radarr profile rules are respected."""
        responses = [
            _mock_urlopen([
                {'guid': 'bad', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'Remux-2160p', 'rejected': True, 'customFormatScore': -10000},
                {'guid': 'good', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'WEBDL-1080p', 'rejected': False, 'customFormatScore': 3400},
            ]),
            _mock_urlopen({'id': 1}),  # push
        ]
        mock_urlopen.side_effect = responses
        result = radarr._grab_debrid_release(50, title='Test')
        assert result is True
        push_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert push_body['guid'] == 'good'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_all_rejected_returns_false_movie(self, mock_urlopen, radarr):
        """When every candidate is rejected, force-grab fails without pushing."""
        responses = [
            _mock_urlopen([
                {'guid': 'r1', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'Remux', 'rejected': True, 'customFormatScore': -10000},
                {'guid': 'r2', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'BR-DISK', 'rejected': True, 'customFormatScore': -20000},
            ]),
        ]
        mock_urlopen.side_effect = responses
        result = radarr._grab_debrid_release(50, title='Test')
        assert result is False
        assert mock_urlopen.call_count == 1  # only GET, no push

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_prefers_higher_custom_format_score_movie(self, mock_urlopen, radarr):
        """Among accepted releases, highest customFormatScore wins."""
        responses = [
            _mock_urlopen([
                {'guid': 'low', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'HDTV', 'rejected': False, 'customFormatScore': 100},
                {'guid': 'high', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'WEBDL-1080p', 'rejected': False, 'customFormatScore': 3400},
                {'guid': 'mid', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'WEBRip', 'rejected': False, 'customFormatScore': 1600},
            ]),
            _mock_urlopen({'id': 1}),
        ]
        mock_urlopen.side_effect = responses
        result = radarr._grab_debrid_release(50, title='Test')
        assert result is True
        push_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert push_body['guid'] == 'high'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_tie_breaks_on_seeders_movie(self, mock_urlopen, radarr):
        """Same customFormatScore → higher seeders wins."""
        responses = [
            _mock_urlopen([
                {'guid': 'few', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'A', 'rejected': False, 'customFormatScore': 100, 'seeders': 5},
                {'guid': 'many', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'B', 'rejected': False, 'customFormatScore': 100, 'seeders': 200},
            ]),
            _mock_urlopen({'id': 1}),
        ]
        mock_urlopen.side_effect = responses
        result = radarr._grab_debrid_release(50, title='Test')
        assert result is True
        push_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert push_body['guid'] == 'many'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_allows_cutoff_only_rejection_movie(self, mock_urlopen, radarr):
        """A Radarr release rejected ONLY for cutoff/preference-met is still eligible."""
        responses = [
            _mock_urlopen([
                {'guid': 'cutoff-only', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'WEBDL-1080p', 'rejected': True,
                 'rejections': ['Existing file on disk is of equal or higher preference: WEBDL-1080p v1'],
                 'customFormatScore': 3400},
            ]),
            _mock_urlopen({'id': 1}),
        ]
        mock_urlopen.side_effect = responses
        result = radarr._grab_debrid_release(50, title='Test')
        assert result is True
        push_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert push_body['guid'] == 'cutoff-only'

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_excludes_profile_violation_even_with_cutoff_movie(self, mock_urlopen, radarr):
        """Live-data pattern: Remux-2160p rejections pair 'cutoff met' with a profile
        violation.  The profile violation must disqualify the release."""
        responses = [
            _mock_urlopen([
                {'guid': 'remux', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'Joker.Folie.a.Deux.2024.Remux-2160p', 'rejected': True,
                 'rejections': [
                     "Custom Formats DV have score -10000 below Movie's profile minimum 0",
                     'Remux-2160p is not wanted in profile',
                     'Existing file on disk meets quality cutoff: WEBDL-1080p',
                 ],
                 'customFormatScore': -10000},
            ]),
        ]
        mock_urlopen.side_effect = responses
        result = radarr._grab_debrid_release(50, title='Test')
        assert result is False
        assert mock_urlopen.call_count == 1  # no push attempted

    @patch('urllib.request.urlopen')
    def test_grab_debrid_release_missing_score_sorts_below_negative_movie(self, mock_urlopen, radarr):
        """Regression guard: missing customFormatScore sorts to the BOTTOM, not to 0."""
        responses = [
            _mock_urlopen([
                {'guid': 'no-score', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'A', 'rejected': False, 'seeders': 500},  # score absent
                {'guid': 'negative', 'indexerId': 1, 'protocol': 'torrent',
                 'title': 'B', 'rejected': False, 'customFormatScore': -50, 'seeders': 10},
            ]),
            _mock_urlopen({'id': 1}),
        ]
        mock_urlopen.side_effect = responses
        result = radarr._grab_debrid_release(50, title='Test')
        assert result is True
        push_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert push_body['guid'] == 'negative'

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_existing_no_file(self, mock_urlopen, radarr):
        responses = [
            _mock_urlopen([{'id': 1, 'title': 'Inception', 'tmdbId': 27205, 'hasFile': False}]),
            _mock_urlopen({'records': []}),  # queue cleanup
            _mock_urlopen({'id': 42}),
        ]
        mock_urlopen.side_effect = responses
        result = radarr.ensure_and_search('Inception', 27205)
        assert result['status'] == 'sent'
        assert result['service'] == 'radarr'

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_adds_new(self, mock_urlopen, radarr):
        responses = [
            _mock_urlopen([]),  # get_all_movies
            _mock_urlopen([{'title': 'New Movie', 'tmdbId': 999, 'titleSlug': 'new-movie',
                           'images': [], 'year': 2024}]),  # lookup
            _mock_urlopen([]),  # download clients (for routing tag discovery)
            _mock_urlopen([{'id': 1, 'path': '/movies'}]),  # rootfolder
            _mock_urlopen([{'id': 1, 'name': 'HD'}]),  # qualityprofile
            _mock_urlopen({'id': 10, 'title': 'New Movie'}),  # add_movie
        ]
        mock_urlopen.side_effect = responses
        result = radarr.ensure_and_search('New Movie', 999)
        assert result['status'] == 'sent'
        assert 'Added' in result['message']

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_does_not_add_when_asked_not_to(self, mock_urlopen, radarr):
        # Background scans: a movie not in Radarr is left alone.
        mock_urlopen.side_effect = [_mock_urlopen([])]  # get_all_movies only
        result = radarr.ensure_and_search('New Movie', 999, add_missing=False)
        assert result['status'] == 'not_in_arr'
        assert mock_urlopen.call_count == 1   # no lookup, no add

    @patch('urllib.request.urlopen')
    def test_ensure_and_search_not_found(self, mock_urlopen, radarr):
        responses = [
            _mock_urlopen([]),  # get_all_movies
            _mock_urlopen([]),  # lookup
        ]
        mock_urlopen.side_effect = responses
        result = radarr.ensure_and_search('Missing', None)
        assert result['status'] == 'error'

    @patch('urllib.request.urlopen')
    def test_get_blackhole_tag_id_found(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen([
            {'implementation': 'TorrentBlackhole', 'enable': True, 'tags': [3]},
        ])
        assert radarr._get_blackhole_tag_id() == 3

    @patch('urllib.request.urlopen')
    def test_get_blackhole_tag_id_not_found(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen([
            {'implementation': 'QBittorrent', 'enable': True, 'tags': []},
        ])
        assert radarr._get_blackhole_tag_id() is None

    @patch('urllib.request.urlopen')
    def test_ensure_debrid_routing_adds_tag(self, mock_urlopen, radarr):
        radarr._blackhole_tag_id = 3
        movie = {'id': 1, 'title': 'Inception', 'tags': []}
        mock_urlopen.return_value = _mock_urlopen(dict(movie, tags=[3]))
        result = radarr._ensure_debrid_routing(movie)
        assert 3 in result['tags']

    @patch('urllib.request.urlopen')
    def test_ensure_local_routing_removes_tag(self, mock_urlopen, radarr):
        radarr._blackhole_tag_id = 3
        radarr._local_tag_id = 5
        movie = {'id': 1, 'title': 'Inception', 'tags': [3]}
        mock_urlopen.return_value = _mock_urlopen(dict(movie, tags=[5]))
        result = radarr._ensure_local_routing(movie)
        assert 3 not in result['tags']
        assert 5 in result['tags']

    @patch('urllib.request.urlopen')
    def test_remove_movie(self, mock_urlopen, radarr):
        responses = [
            _mock_urlopen([{
                'id': 1, 'title': 'Inception', 'tmdbId': 27205,
                'hasFile': True, 'movieFile': {'id': 99},
            }]),
            _mock_urlopen({}),  # delete file
        ]
        mock_urlopen.side_effect = responses
        result = radarr.remove_movie('Inception', 27205)
        assert result['status'] == 'removed'
        assert result['removed'] == 1

    @patch('urllib.request.urlopen')
    def test_remove_movie_no_file(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen([{
            'id': 1, 'title': 'Inception', 'tmdbId': 27205, 'hasFile': False,
        }])
        result = radarr.remove_movie('Inception', 27205)
        assert result['status'] == 'error'
        assert 'no file' in result['message']

    @patch('urllib.request.urlopen')
    def test_remove_movie_not_found(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen([])
        result = radarr.remove_movie('Missing', None)
        assert result['status'] == 'error'

    @patch('urllib.request.urlopen')
    def test_remove_movie_null_movie_file(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen([{
            'id': 1, 'title': 'Inception', 'tmdbId': 27205,
            'hasFile': True, 'movieFile': None,
        }])
        result = radarr.remove_movie('Inception', 27205)
        assert result['status'] == 'error'
        assert 'file ID' in result['message']

    # --- _fix_indexer_routing: torrent indexer debrid tag ---

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_adds_debrid_tag_to_local_tagged_torrent(self, mock_urlopen, radarr):
        """Torrent indexer with only the local tag gets debrid tag added."""
        indexers = [
            {'id': 1, 'name': '1337x', 'protocol': 'torrent', 'tags': [5], 'downloadClientId': 0},
        ]
        mock_urlopen.side_effect = [
            _mock_urlopen(indexers),       # GET /indexer
            _mock_urlopen(indexers[0]),     # PUT /indexer/1
        ]
        result = radarr._fix_indexer_routing(set(), 5, debrid_tag=3)
        assert result is True
        put_call = mock_urlopen.call_args_list[1]
        put_body = json.loads(put_call[0][0].data)
        assert 3 in put_body['tags']
        assert 5 in put_body['tags']

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_warns_custom_tagged_torrent(self, mock_urlopen, radarr):
        """Torrent indexer with custom tags (not just local) is warned, not modified."""
        indexers = [
            {'id': 1, 'name': '1337x', 'protocol': 'torrent', 'tags': [99], 'downloadClientId': 0},
        ]
        mock_urlopen.return_value = _mock_urlopen(indexers)
        result = radarr._fix_indexer_routing(set(), 5, debrid_tag=3)
        assert result is False
        assert mock_urlopen.call_count == 1  # only GET, no PUT

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_tags_untagged_torrent(self, mock_urlopen, radarr):
        """Untagged torrent indexer gets debrid tag (Radarr v4 requires shared tags)."""
        indexers = [
            {'id': 1, 'name': 'TPB', 'protocol': 'torrent', 'tags': [], 'downloadClientId': 0},
        ]
        mock_urlopen.side_effect = [_mock_urlopen(indexers), _mock_urlopen(indexers[0])]
        result = radarr._fix_indexer_routing(set(), None, debrid_tag=3)
        assert result is True
        assert mock_urlopen.call_count == 2  # GET + PUT
        put_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert 3 in put_body['tags']

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_tags_untagged_torrent_with_local(self, mock_urlopen, radarr):
        """Untagged torrent indexer gets both debrid and local tags for dual routing."""
        indexers = [
            {'id': 1, 'name': 'TPB', 'protocol': 'torrent', 'tags': [], 'downloadClientId': 0},
        ]
        mock_urlopen.side_effect = [_mock_urlopen(indexers), _mock_urlopen(indexers[0])]
        result = radarr._fix_indexer_routing(set(), 5, debrid_tag=3)
        assert result is True
        put_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert 3 in put_body['tags']
        assert 5 in put_body['tags']

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_skips_torrent_already_tagged(self, mock_urlopen, radarr):
        """Torrent indexer already carrying debrid tag should not be re-written."""
        indexers = [
            {'id': 1, 'name': 'YTS', 'protocol': 'torrent', 'tags': [5, 3], 'downloadClientId': 0},
        ]
        mock_urlopen.return_value = _mock_urlopen(indexers)
        result = radarr._fix_indexer_routing(set(), None, debrid_tag=3)
        assert result is False
        assert mock_urlopen.call_count == 1  # only GET, no PUT

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_no_debrid_tag_skips_torrent(self, mock_urlopen, radarr):
        """When debrid_tag is None, torrent indexers are not touched."""
        indexers = [
            {'id': 1, 'name': '1337x', 'protocol': 'torrent', 'tags': [5], 'downloadClientId': 0},
        ]
        mock_urlopen.return_value = _mock_urlopen(indexers)
        result = radarr._fix_indexer_routing(set(), None, debrid_tag=None)
        assert result is False
        assert mock_urlopen.call_count == 1  # only GET, no PUT

    # --- _search_debrid_missing ---

    @patch('urllib.request.urlopen')
    def test_search_debrid_missing_triggers_search(self, mock_urlopen, radarr):
        """After indexer fix, debrid-tagged movies without files get searched."""
        radarr._blackhole_tag_id = 3
        movies = [
            {'id': 10, 'tags': [3], 'monitored': True, 'hasFile': False},
            {'id': 20, 'tags': [5], 'monitored': True, 'hasFile': False},
            {'id': 30, 'tags': [3], 'monitored': True, 'hasFile': True},
        ]
        mock_urlopen.side_effect = [
            _mock_urlopen(movies),      # GET /movie
            _mock_urlopen({}),          # POST /command
        ]
        radarr._search_debrid_missing()
        assert mock_urlopen.call_count == 2  # GET + 1 POST
        post_body = json.loads(mock_urlopen.call_args_list[1][0][0].data)
        assert post_body['name'] == 'MoviesSearch'
        assert post_body['movieIds'] == [10]

    @patch('urllib.request.urlopen')
    def test_search_debrid_missing_noop_when_none_missing(self, mock_urlopen, radarr):
        """No search triggered when all debrid movies have files."""
        radarr._blackhole_tag_id = 3
        movies = [
            {'id': 10, 'tags': [3], 'monitored': True, 'hasFile': True},
        ]
        mock_urlopen.return_value = _mock_urlopen(movies)
        radarr._search_debrid_missing()
        assert mock_urlopen.call_count == 1  # only GET, no POST

    # --- Usenet tag routing ---

    @patch('urllib.request.urlopen')
    def test_get_usenet_tag_id_found(self, mock_urlopen, radarr):
        """Usenet client + blackhole → usenet tag is created and cached."""
        mock_urlopen.side_effect = [
            _mock_urlopen([
                {'implementation': 'Nzbget', 'enable': True, 'tags': [5], 'id': 1, 'name': 'NZBget'},
                {'implementation': 'TorrentBlackhole', 'enable': True, 'tags': [3], 'id': 2},
                {'implementation': 'QBittorrent', 'enable': True, 'tags': [5], 'id': 3, 'name': 'qBit'},
            ]),
            _mock_urlopen([{'label': 'debrid', 'id': 3}, {'label': 'standard', 'id': 5}]),
            _mock_urlopen({'label': 'usenet', 'id': 6}),
            _mock_urlopen({'id': 1, 'tags': [5, 6]}),
            _mock_urlopen([]),
        ]
        assert radarr._get_usenet_tag_id() == 6

    @patch('urllib.request.urlopen')
    def test_get_usenet_tag_id_no_usenet_client(self, mock_urlopen, radarr):
        """No usenet client → usenet tag is None."""
        mock_urlopen.return_value = _mock_urlopen([
            {'implementation': 'QBittorrent', 'enable': True, 'tags': [5], 'id': 1, 'name': 'qBit'},
            {'implementation': 'TorrentBlackhole', 'enable': True, 'tags': [3], 'id': 2},
        ])
        assert radarr._get_usenet_tag_id() is None

    @patch('urllib.request.urlopen')
    def test_ensure_local_routing_prefers_usenet(self, mock_urlopen, radarr):
        """When usenet tag exists, _ensure_local_routing applies usenet tag."""
        radarr._blackhole_tag_id = 3
        radarr._local_tag_id = 5
        radarr._usenet_tag_id = 6
        movie = {'id': 1, 'title': 'Inception', 'tags': [3]}
        mock_urlopen.return_value = _mock_urlopen(dict(movie, tags=[6]))
        result = radarr._ensure_local_routing(movie)
        assert 6 in result['tags']
        assert 3 not in result['tags']
        assert 5 not in result['tags']

    @patch('urllib.request.urlopen')
    def test_ensure_local_routing_falls_back_to_local(self, mock_urlopen, radarr):
        """When no usenet tag exists, _ensure_local_routing uses local tag."""
        radarr._blackhole_tag_id = 3
        radarr._local_tag_id = 5
        radarr._usenet_tag_id = _NOT_FOUND
        movie = {'id': 1, 'title': 'Inception', 'tags': [3]}
        mock_urlopen.return_value = _mock_urlopen(dict(movie, tags=[5]))
        result = radarr._ensure_local_routing(movie)
        assert 5 in result['tags']
        assert 3 not in result['tags']

    def test_ensure_local_routing_noop_when_no_local_tag(self, radarr):
        """When no local tag exists, don't remove debrid tag (would leave movie unroutable)."""
        radarr._blackhole_tag_id = 3
        radarr._local_tag_id = _NOT_FOUND
        radarr._usenet_tag_id = _NOT_FOUND
        movie = {'id': 1, 'title': 'Inception', 'tags': [3]}
        result = radarr._ensure_local_routing(movie)
        assert result is movie  # unchanged, no PUT

    @patch('urllib.request.urlopen')
    def test_ensure_local_routing_removes_stale_local_tag(self, mock_urlopen, radarr):
        """When switching to usenet, stale local tag is removed from movie."""
        radarr._blackhole_tag_id = 3
        radarr._local_tag_id = 5
        radarr._usenet_tag_id = 6
        movie = {'id': 1, 'title': 'Inception', 'tags': [5]}
        mock_urlopen.return_value = _mock_urlopen(dict(movie, tags=[6]))
        result = radarr._ensure_local_routing(movie)
        assert 6 in result['tags']
        assert 5 not in result['tags']

    @patch('urllib.request.urlopen')
    def test_ensure_debrid_routing_removes_usenet_tag(self, mock_urlopen, radarr):
        """Switching to debrid strips usenet tag."""
        radarr._blackhole_tag_id = 3
        radarr._local_tag_id = 5
        radarr._usenet_tag_id = 6
        movie = {'id': 1, 'title': 'Inception', 'tags': [6]}
        mock_urlopen.return_value = _mock_urlopen(dict(movie, tags=[3]))
        result = radarr._ensure_debrid_routing(movie)
        assert 3 in result['tags']
        assert 6 not in result['tags']

    @patch('urllib.request.urlopen')
    def test_fix_indexer_routing_usenet_indexer_gets_both_tags(self, mock_urlopen, radarr):
        """Usenet indexer gets both local and usenet tags."""
        indexers = [
            {'id': 1, 'name': 'NZBgeek', 'protocol': 'usenet', 'tags': [], 'downloadClientId': 0},
        ]
        mock_urlopen.side_effect = [
            _mock_urlopen(indexers),
            _mock_urlopen(indexers[0]),
        ]
        radarr._fix_indexer_routing(set(), 5, debrid_tag=3, usenet_tag=6)
        put_body = json.loads(mock_urlopen.call_args_list[1][0][0].data)
        assert 5 in put_body['tags']
        assert 6 in put_body['tags']

    # -----------------------------------------------------------------------
    # _audit_untagged_movies (self-heal for Overseerr tag=[] misconfig)
    # -----------------------------------------------------------------------

    @patch('urllib.request.urlopen')
    def test_audit_untagged_tags_and_searches(self, mock_urlopen, radarr):
        """Untagged monitored movie gets the debrid tag + MoviesSearch fired for its id."""
        radarr._blackhole_tag_id = 3
        radarr._local_tag_id = _NOT_FOUND
        radarr._usenet_tag_id = _NOT_FOUND
        movies = [{'id': 10, 'title': 'Inception', 'tags': [], 'monitored': True}]
        mock_urlopen.side_effect = [
            _mock_urlopen(movies),                                       # GET /movie
            _mock_urlopen(dict(movies[0], tags=[3])),                    # PUT /movie/10
            _mock_urlopen({'id': 55}),                                   # POST /command MoviesSearch
        ]
        radarr._audit_untagged_movies()
        put_body = json.loads(mock_urlopen.call_args_list[1][0][0].data)
        assert 3 in put_body['tags']
        cmd_body = json.loads(mock_urlopen.call_args_list[2][0][0].data)
        assert cmd_body == {'name': 'MoviesSearch', 'movieIds': [10]}

    @patch('urllib.request.urlopen')
    def test_audit_untagged_skips_already_routed(self, mock_urlopen, radarr):
        """Movie already carrying a routing tag (debrid/local/usenet) left alone."""
        radarr._blackhole_tag_id = 3
        radarr._local_tag_id = 5
        radarr._usenet_tag_id = 6
        movies = [
            {'id': 1, 'title': 'Debrid', 'tags': [3], 'monitored': True},
            {'id': 2, 'title': 'Local', 'tags': [5], 'monitored': True},
            {'id': 3, 'title': 'Usenet', 'tags': [6], 'monitored': True},
            {'id': 4, 'title': 'Mixed', 'tags': [99, 3], 'monitored': True},
        ]
        mock_urlopen.side_effect = [_mock_urlopen(movies)]
        radarr._audit_untagged_movies()
        assert mock_urlopen.call_count == 1

    @patch('urllib.request.urlopen')
    def test_audit_untagged_skips_unmonitored(self, mock_urlopen, radarr):
        """Unmonitored movies are not auto-tagged even if untagged."""
        radarr._blackhole_tag_id = 3
        radarr._local_tag_id = _NOT_FOUND
        radarr._usenet_tag_id = _NOT_FOUND
        movies = [{'id': 1, 'title': 'Archived', 'tags': [], 'monitored': False}]
        mock_urlopen.side_effect = [_mock_urlopen(movies)]
        radarr._audit_untagged_movies()
        assert mock_urlopen.call_count == 1

    @patch('urllib.request.urlopen')
    def test_audit_untagged_preserves_user_tags(self, mock_urlopen, radarr):
        """Non-routing user tags are preserved when adding the debrid tag."""
        radarr._blackhole_tag_id = 3
        radarr._local_tag_id = 5
        radarr._usenet_tag_id = _NOT_FOUND
        movie = {'id': 1, 'title': 'Tagged', 'tags': [42], 'monitored': True}
        mock_urlopen.side_effect = [
            _mock_urlopen([movie]),
            _mock_urlopen(dict(movie, tags=[42, 3])),
            _mock_urlopen({'id': 99}),
        ]
        radarr._audit_untagged_movies()
        put_body = json.loads(mock_urlopen.call_args_list[1][0][0].data)
        assert 42 in put_body['tags']
        assert 3 in put_body['tags']

    @patch('urllib.request.urlopen')
    def test_audit_untagged_respects_cap(self, mock_urlopen, radarr):
        """More than 25 untagged movies: only the first 25 tagged, one batched search."""
        radarr._blackhole_tag_id = 3
        radarr._local_tag_id = _NOT_FOUND
        radarr._usenet_tag_id = _NOT_FOUND
        movies = [{'id': i, 'title': f'M{i}', 'tags': [], 'monitored': True} for i in range(30)]
        responses = [_mock_urlopen(movies)]
        for m in movies[:25]:
            responses.append(_mock_urlopen(dict(m, tags=[3])))
        responses.append(_mock_urlopen({'id': 1}))  # single batched MoviesSearch
        mock_urlopen.side_effect = responses
        radarr._audit_untagged_movies()
        # 1 GET + 25 PUT + 1 batched search = 27
        assert mock_urlopen.call_count == 27
        last_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert last_body['name'] == 'MoviesSearch'
        assert len(last_body['movieIds']) == 25

    @patch('urllib.request.urlopen')
    def test_audit_untagged_no_blackhole_tag(self, mock_urlopen, radarr):
        """No blackhole tag configured → early return, no API calls."""
        radarr._blackhole_tag_id = _NOT_FOUND
        radarr._audit_untagged_movies()
        mock_urlopen.assert_not_called()

    def test_audit_untagged_kill_switch(self, radarr, monkeypatch):
        """ROUTING_AUTO_TAG_UNTAGGED=false disables the sweep entirely."""
        monkeypatch.setenv('ROUTING_AUTO_TAG_UNTAGGED', 'false')
        radarr._blackhole_tag_id = 3
        with patch('urllib.request.urlopen') as mock_urlopen:
            radarr._audit_untagged_movies()
            mock_urlopen.assert_not_called()

    @patch('urllib.request.urlopen')
    def test_audit_untagged_search_only_for_successfully_tagged(self, mock_urlopen, radarr):
        """PUT failure on one movie means its id is not in the MoviesSearch batch."""
        radarr._blackhole_tag_id = 3
        radarr._local_tag_id = _NOT_FOUND
        radarr._usenet_tag_id = _NOT_FOUND
        movies = [
            {'id': 1, 'title': 'OK', 'tags': [], 'monitored': True},
            {'id': 2, 'title': 'Fails', 'tags': [], 'monitored': True},
        ]
        mock_urlopen.side_effect = [
            _mock_urlopen(movies),
            _mock_urlopen(dict(movies[0], tags=[3])),
            urllib.error.HTTPError('u', 500, 'err', {}, None),
            _mock_urlopen({'id': 1}),
        ]
        radarr._audit_untagged_movies()
        last_body = json.loads(mock_urlopen.call_args_list[-1][0][0].data)
        assert last_body == {'name': 'MoviesSearch', 'movieIds': [1]}


# ---------------------------------------------------------------------------
# Overseerr client
# ---------------------------------------------------------------------------

class TestOverseerrClient:

    @patch('urllib.request.urlopen')
    def test_search(self, mock_urlopen, overseerr):
        mock_urlopen.return_value = _mock_urlopen({
            'results': [{'id': 1396, 'mediaType': 'tv', 'name': 'Breaking Bad'}]
        })
        result = overseerr.search('Breaking Bad')
        assert result['id'] == 1396

    @patch('urllib.request.urlopen')
    def test_search_no_results(self, mock_urlopen, overseerr):
        mock_urlopen.return_value = _mock_urlopen({'results': []})
        result = overseerr.search('Nonexistent')
        assert result is None

    @patch('urllib.request.urlopen')
    def test_request_tv(self, mock_urlopen, overseerr):
        mock_urlopen.return_value = _mock_urlopen({'id': 1, 'status': 2})
        result = overseerr.request_tv(1396, [1, 2])
        assert result is not None

    @patch('urllib.request.urlopen')
    def test_request_movie(self, mock_urlopen, overseerr):
        mock_urlopen.return_value = _mock_urlopen({'id': 1, 'status': 2})
        result = overseerr.request_movie(27205)
        assert result is not None

    @patch('urllib.request.urlopen')
    def test_ensure_and_request_tv_with_tmdb_id(self, mock_urlopen, overseerr):
        mock_urlopen.return_value = _mock_urlopen({'id': 1, 'status': 2})
        result = overseerr.ensure_and_request_tv('Breaking Bad', 1396, [1])
        assert result['status'] == 'requested'
        assert result['service'] == 'overseerr'

    @patch('urllib.request.urlopen')
    def test_ensure_and_request_tv_searches_when_no_tmdb(self, mock_urlopen, overseerr):
        responses = [
            _mock_urlopen({'results': [{'id': 1396}]}),  # search
            _mock_urlopen({'id': 1, 'status': 2}),  # request_tv
        ]
        mock_urlopen.side_effect = responses
        result = overseerr.ensure_and_request_tv('Breaking Bad', None, [1])
        assert result['status'] == 'requested'

    @patch('urllib.request.urlopen')
    def test_ensure_and_request_tv_not_found(self, mock_urlopen, overseerr):
        mock_urlopen.return_value = _mock_urlopen({'results': []})
        result = overseerr.ensure_and_request_tv('Missing', None, [1])
        assert result['status'] == 'error'

    @patch('urllib.request.urlopen')
    def test_ensure_and_request_movie_with_tmdb_id(self, mock_urlopen, overseerr):
        mock_urlopen.return_value = _mock_urlopen({'id': 1, 'status': 2})
        result = overseerr.ensure_and_request_movie('Inception', 27205)
        assert result['status'] == 'requested'

    @patch('urllib.request.urlopen')
    def test_ensure_and_request_movie_not_found(self, mock_urlopen, overseerr):
        mock_urlopen.return_value = _mock_urlopen({'results': []})
        result = overseerr.ensure_and_request_movie('Missing', None)
        assert result['status'] == 'error'


# ---------------------------------------------------------------------------
# get_recent_grabs — client-side eventType filtering
# ---------------------------------------------------------------------------

class TestGetRecentGrabs:
    """Tests for SonarrClient.get_recent_grabs and RadarrClient.get_recent_grabs."""

    @pytest.fixture(params=['sonarr', 'radarr'])
    def client(self, request, sonarr, radarr):
        return sonarr if request.param == 'sonarr' else radarr

    @patch('urllib.request.urlopen')
    def test_filters_grabbed_events_only(self, mock_urlopen, client):
        mock_urlopen.return_value = _mock_urlopen({
            'records': [
                {'eventType': 'grabbed', 'title': 'Show A'},
                {'eventType': 'downloadFolderImported', 'title': 'Show A'},
                {'eventType': 'grabbed', 'title': 'Show B'},
                {'eventType': 'episodeFileRenamed', 'title': 'Show C'},
                {'eventType': 'episodeFileDeleted', 'title': 'Show D'},
            ]
        })
        result = client.get_recent_grabs(page_size=10)
        assert len(result) == 2
        assert all(r['eventType'] == 'grabbed' for r in result)
        assert result[0]['title'] == 'Show A'
        assert result[1]['title'] == 'Show B'

    @patch('urllib.request.urlopen')
    def test_returns_empty_when_no_grabs(self, mock_urlopen, client):
        mock_urlopen.return_value = _mock_urlopen({
            'records': [
                {'eventType': 'downloadFolderImported', 'title': 'Show A'},
                {'eventType': 'episodeFileRenamed', 'title': 'Show B'},
            ]
        })
        result = client.get_recent_grabs(page_size=10)
        assert result == []

    @patch('urllib.request.urlopen')
    def test_returns_empty_on_api_error(self, mock_urlopen, client):
        mock_urlopen.side_effect = urllib.error.HTTPError(
            'http://test', 500, 'Server Error', {}, None
        )
        result = client.get_recent_grabs()
        assert result == []

    @patch('urllib.request.urlopen')
    def test_returns_empty_on_empty_records(self, mock_urlopen, client):
        mock_urlopen.return_value = _mock_urlopen({'records': []})
        result = client.get_recent_grabs()
        assert result == []

    @patch('urllib.request.urlopen')
    def test_returns_empty_on_missing_records_key(self, mock_urlopen, client):
        mock_urlopen.return_value = _mock_urlopen({'page': 1})
        result = client.get_recent_grabs()
        assert result == []

    @patch('urllib.request.urlopen')
    def test_returns_empty_on_url_error(self, mock_urlopen, client):
        mock_urlopen.side_effect = urllib.error.URLError('Connection refused')
        result = client.get_recent_grabs()
        assert result == []

    @patch('urllib.request.urlopen')
    def test_skips_records_missing_eventtype_key(self, mock_urlopen, client):
        mock_urlopen.return_value = _mock_urlopen({
            'records': [
                {'title': 'No eventType field'},
                {'eventType': 'grabbed', 'title': 'Good'},
            ]
        })
        result = client.get_recent_grabs()
        assert len(result) == 1
        assert result[0]['title'] == 'Good'

    @patch('urllib.request.urlopen')
    def test_skips_non_dict_records(self, mock_urlopen, client):
        mock_urlopen.return_value = _mock_urlopen({
            'records': [None, 42, 'bad', {'eventType': 'grabbed', 'title': 'OK'}]
        })
        result = client.get_recent_grabs()
        assert len(result) == 1
        assert result[0]['title'] == 'OK'

    @patch('urllib.request.urlopen')
    def test_returns_empty_on_non_dict_response(self, mock_urlopen, client):
        mock_urlopen.return_value = _mock_urlopen([{'eventType': 'grabbed'}])
        result = client.get_recent_grabs()
        assert result == []

    @patch('urllib.request.urlopen')
    def test_does_not_send_eventtype_param(self, mock_urlopen, client):
        """Ensure eventType is NOT sent but sort params ARE (older arr compat)."""
        mock_urlopen.return_value = _mock_urlopen({'records': []})
        client.get_recent_grabs(page_size=30)
        assert mock_urlopen.called
        url = mock_urlopen.call_args[0][0].full_url
        assert 'eventType' not in url
        assert 'sortKey=date' in url
        assert 'sortDirection=descending' in url

    @patch('urllib.request.urlopen')
    def test_respects_page_size(self, mock_urlopen, client):
        mock_urlopen.return_value = _mock_urlopen({'records': []})
        client.get_recent_grabs(page_size=200)
        assert mock_urlopen.called
        assert 'pageSize=200' in mock_urlopen.call_args[0][0].full_url

    @patch('urllib.request.urlopen')
    def test_all_grabs_returned_when_page_is_all_grabs(self, mock_urlopen, client):
        records = [{'eventType': 'grabbed', 'title': f'Item {i}'} for i in range(30)]
        mock_urlopen.return_value = _mock_urlopen({'records': records})
        result = client.get_recent_grabs(page_size=30)
        assert len(result) == 30


# ---------------------------------------------------------------------------
# Quality profile reader (plan 33 Phase 1 — Sonarr/Radarr parity, I5)
# ---------------------------------------------------------------------------

# Fixture representing a real Sonarr/Radarr v3 profile response shape.
# Top-level items are ordered top-to-bottom as the user ranked them in the
# UI; that order drives preference.  Inner items within a group inherit the
# group's allowed flag visually but still carry their own ``allowed`` field
# (matches what the API actually returns — we respect partial group ticks).
_PROFILE_WITH_GROUP = {
    'id': 4,
    'name': 'HD-2160p',
    'items': [
        # Sonarr/Radarr return profile items in ASCENDING quality order
        # (SDTV / lowest first, Remux-2160p / highest last — this is the
        # engine's quality-weight ordering).  ``get_tier_order`` reverses
        # this so callers see preferred (highest) first.
        #
        # Disallowed group — entire subtree suppressed even though inner
        # items carry ``allowed: true`` (matches Sonarr UI: unticking the
        # group hides everything inside it).
        {'name': 'SD',
         'allowed': False,
         'items': [
             {'quality': {'id': 1, 'name': 'SDTV', 'resolution': 480},
              'allowed': True, 'items': []},
         ]},
        # Bare disallowed quality at a lower tier — must not appear in output
        {'quality': {'id': 4, 'name': 'HDTV-720p', 'resolution': 720},
         'allowed': False, 'items': []},
        # Group — HD 1080p bucket with multiple sources collapsed to one tier
        {'name': 'HD-1080p',
         'allowed': True,
         'items': [
             {'quality': {'id': 3, 'name': 'WEBDL-1080p', 'resolution': 1080},
              'allowed': True, 'items': []},
             {'quality': {'id': 7, 'name': 'Bluray-1080p', 'resolution': 1080},
              'allowed': True, 'items': []},
         ]},
        # Bare top-level qualities at the top of the profile (highest-weight)
        {'quality': {'id': 18, 'name': 'WEBDL-2160p', 'source': 'web', 'resolution': 2160},
         'allowed': True, 'items': []},
        {'quality': {'id': 19, 'name': 'Bluray-2160p', 'source': 'bluray', 'resolution': 2160},
         'allowed': True, 'items': []},
    ],
}


class TestQualityProfileReader:
    """Phase 1 of plan 33 — profile reader, tier ordering, TTL cache, parity."""

    @patch('urllib.request.urlopen')
    def test_get_quality_profile_fetches_single_profile(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen(_PROFILE_WITH_GROUP)
        profile = sonarr.get_quality_profile(4)
        assert profile is not None
        assert profile['id'] == 4
        # URL targets the specific-profile endpoint, not the collection listing
        called_url = mock_urlopen.call_args[0][0].full_url
        assert '/api/v3/qualityprofile/4' in called_url

    def test_get_quality_profile_rejects_non_positive_ids(self, sonarr):
        # Invalid IDs short-circuit without hitting HTTP — tests no mock needed
        assert sonarr.get_quality_profile(0) is None
        assert sonarr.get_quality_profile(-1) is None
        assert sonarr.get_quality_profile(None) is None
        assert sonarr.get_quality_profile('4') is None  # string, not int
        assert sonarr.get_quality_profile(True) is None  # bool disallowed

    @patch('urllib.request.urlopen')
    def test_get_quality_profile_returns_none_on_http_error(self, mock_urlopen, sonarr):
        mock_urlopen.side_effect = urllib.error.HTTPError(
            'http://sonarr:8989/api/v3/qualityprofile/99', 404, 'Not Found', {}, None
        )
        assert sonarr.get_quality_profile(99) is None

    @patch('urllib.request.urlopen')
    def test_get_quality_profile_does_not_cache_failures(self, mock_urlopen, sonarr):
        # First call fails, second succeeds — failed fetches must not be
        # cached or a transient 5xx would lock the profile for 15 min.
        mock_urlopen.side_effect = [
            urllib.error.URLError('Connection refused'),
            _mock_urlopen(_PROFILE_WITH_GROUP),
        ]
        assert sonarr.get_quality_profile(4) is None
        assert sonarr.get_quality_profile(4) is not None
        assert mock_urlopen.call_count == 2

    @patch('urllib.request.urlopen')
    def test_get_quality_profile_cache_hit_within_ttl(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen(_PROFILE_WITH_GROUP)
        first = sonarr.get_quality_profile(4)
        second = sonarr.get_quality_profile(4)
        assert first is second  # cache returns same object reference
        assert mock_urlopen.call_count == 1  # only one HTTP round-trip

    @patch('utils.arr_client.time.monotonic')
    @patch('urllib.request.urlopen')
    def test_get_quality_profile_cache_expires_after_ttl(self, mock_urlopen, mock_mono, sonarr):
        mock_urlopen.return_value = _mock_urlopen(_PROFILE_WITH_GROUP)
        # Drive monotonic from a mutable clock so the test stays robust if
        # get_quality_profile ever changes how many times it samples the
        # clock per call.  First call is "now"; second is well past the
        # 15-min TTL so the cache entry must be treated as expired.
        current_time = {'now': 1000.0}
        mock_mono.side_effect = lambda: current_time['now']
        sonarr.get_quality_profile(4)
        current_time['now'] = 1000.0 + _PROFILE_CACHE_TTL_SECONDS + 1.0
        sonarr.get_quality_profile(4)
        assert mock_urlopen.call_count == 2  # cache miss forced a second fetch

    @patch('urllib.request.urlopen')
    def test_get_tier_order_simple_profile(self, mock_urlopen, sonarr):
        # Bare qualities at 720p + 1080p (two sources) — the real Sonarr API
        # returns items ASCENDING (lowest quality first); ``get_tier_order``
        # reverses so the caller sees preferred-first.  720p below; 1080p
        # duplicates collapse to one tier.
        mock_urlopen.return_value = _mock_urlopen({
            'id': 1,
            'name': 'HD',
            'items': [
                {'quality': {'id': 4, 'name': 'HDTV-720p', 'resolution': 720},
                 'allowed': True, 'items': []},
                {'quality': {'id': 3, 'name': 'WEBDL-1080p', 'resolution': 1080},
                 'allowed': True, 'items': []},
                {'quality': {'id': 7, 'name': 'Bluray-1080p', 'resolution': 1080},
                 'allowed': True, 'items': []},
            ],
        })
        assert sonarr.get_tier_order(1) == ['1080p', '720p']

    @patch('urllib.request.urlopen')
    def test_get_tier_order_grouped_profile(self, mock_urlopen, sonarr):
        # HD-1080p group with multiple inner sources should collapse to a
        # single 1080p tier.  The plan calls this out explicitly — groups are
        # a user's way of saying "any of these sources at this resolution".
        mock_urlopen.return_value = _mock_urlopen({
            'id': 2,
            'name': 'Grouped',
            'items': [
                {'name': 'HD-1080p',
                 'allowed': True,
                 'items': [
                     {'quality': {'id': 7, 'name': 'Bluray-1080p', 'resolution': 1080},
                      'allowed': True, 'items': []},
                     {'quality': {'id': 3, 'name': 'WEBDL-1080p', 'resolution': 1080},
                      'allowed': True, 'items': []},
                     {'quality': {'id': 8, 'name': 'HDTV-1080p', 'resolution': 1080},
                      'allowed': True, 'items': []},
                 ]},
            ],
        })
        assert sonarr.get_tier_order(2) == ['1080p']

    @patch('urllib.request.urlopen')
    def test_get_tier_order_skips_disallowed(self, mock_urlopen, sonarr):
        # Mix of allowed/disallowed at every level — I1: profile is the
        # ceiling, so disallowed items NEVER appear in the tier list.
        mock_urlopen.return_value = _mock_urlopen(_PROFILE_WITH_GROUP)
        # 720p is individually disallowed; SD group is disallowed (suppressing
        # the inner allowed SDTV item); only 2160p + 1080p should surface.
        assert sonarr.get_tier_order(4) == ['2160p', '1080p']

    @patch('urllib.request.urlopen')
    def test_get_tier_order_disallowed_group_suppresses_inner_allowed(
            self, mock_urlopen, sonarr):
        # Regression guard — a disallowed group must hide its inner items
        # even when the API marks them as allowed individually.
        mock_urlopen.return_value = _mock_urlopen({
            'id': 5,
            'name': 'SDOnlyOff',
            'items': [
                {'quality': {'id': 7, 'name': 'Bluray-1080p', 'resolution': 1080},
                 'allowed': True, 'items': []},
                {'name': 'SD',
                 'allowed': False,
                 'items': [
                     {'quality': {'id': 1, 'name': 'SDTV', 'resolution': 480},
                      'allowed': True, 'items': []},
                 ]},
            ],
        })
        assert sonarr.get_tier_order(5) == ['1080p']

    @patch('urllib.request.urlopen')
    def test_get_tier_order_uses_resolution_int_when_present(self, mock_urlopen, sonarr):
        # resolution=1080 and a non-standard name string — we should still
        # return 1080p via the numeric path rather than guessing from the name.
        mock_urlopen.return_value = _mock_urlopen({
            'id': 6,
            'items': [
                {'quality': {'id': 99, 'name': 'Custom-Unusual-Tag', 'resolution': 1080},
                 'allowed': True, 'items': []},
            ],
        })
        assert sonarr.get_tier_order(6) == ['1080p']

    @patch('urllib.request.urlopen')
    def test_get_tier_order_falls_back_to_name_parse_when_resolution_missing(
            self, mock_urlopen, sonarr):
        # Older Sonarr might not populate resolution — name parser fallback.
        # Items ASCENDING as the real API returns; reversed output.
        mock_urlopen.return_value = _mock_urlopen({
            'id': 7,
            'items': [
                {'quality': {'id': 4, 'name': 'HDTV-720p'},
                 'allowed': True, 'items': []},
                {'quality': {'id': 7, 'name': 'Bluray-1080p'},
                 'allowed': True, 'items': []},
            ],
        })
        assert sonarr.get_tier_order(7) == ['1080p', '720p']

    @patch('urllib.request.urlopen')
    def test_get_tier_order_drops_custom_name_with_trailing_suffix(
            self, mock_urlopen, sonarr):
        # Regression: older arrs may not populate quality.resolution, so we
        # parse the name — but the token must be at end-of-name.  A custom
        # user quality named `Mobile-480p-low` must NOT be collapsed into
        # the standard `480p` tier (I1: profile is the ceiling, never
        # promote an unrecognised custom quality into a sibling tier).
        mock_urlopen.return_value = _mock_urlopen({
            'id': 10,
            'items': [
                {'quality': {'id': 50, 'name': 'Mobile-480p-low'},
                 'allowed': True, 'items': []},
                {'quality': {'id': 7, 'name': 'Bluray-1080p'},
                 'allowed': True, 'items': []},
            ],
        })
        assert sonarr.get_tier_order(10) == ['1080p']

    @patch('urllib.request.urlopen')
    def test_get_tier_order_drops_unrecognised_quality(self, mock_urlopen, sonarr):
        # Unparseable name and no resolution → drop rather than guess.
        # Invariant I1 demands we never invent a tier; dropping is safe.
        mock_urlopen.return_value = _mock_urlopen({
            'id': 8,
            'items': [
                {'quality': {'id': 42, 'name': 'Unknown-Quality'},
                 'allowed': True, 'items': []},
                {'quality': {'id': 7, 'name': 'Bluray-1080p', 'resolution': 1080},
                 'allowed': True, 'items': []},
            ],
        })
        assert sonarr.get_tier_order(8) == ['1080p']

    @patch('urllib.request.urlopen')
    def test_get_tier_order_empty_on_missing_profile(self, mock_urlopen, sonarr):
        mock_urlopen.side_effect = urllib.error.HTTPError(
            'http://sonarr:8989/api/v3/qualityprofile/99', 404, 'Not Found', {}, None
        )
        assert sonarr.get_tier_order(99) == []

    @patch('urllib.request.urlopen')
    def test_get_tier_order_empty_on_all_disallowed(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen({
            'id': 9,
            'items': [
                {'quality': {'id': 1, 'name': 'SDTV', 'resolution': 480},
                 'allowed': False, 'items': []},
            ],
        })
        assert sonarr.get_tier_order(9) == []

    @patch('urllib.request.urlopen')
    def test_get_tier_order_cached(self, mock_urlopen, sonarr):
        # Consecutive calls within TTL hit the cache once.
        mock_urlopen.return_value = _mock_urlopen(_PROFILE_WITH_GROUP)
        first = sonarr.get_tier_order(4)
        second = sonarr.get_tier_order(4)
        assert first == second == ['2160p', '1080p']
        assert mock_urlopen.call_count == 1

    @patch('urllib.request.urlopen')
    def test_get_tier_order_parity_sonarr_radarr(self, mock_urlopen, sonarr, radarr):
        # I5 parity: identical profile fixture → identical tier output.
        # Two HTTP calls (one per client) — caches are per-client so the
        # second call does not pick up the first client's cached entry.
        mock_urlopen.side_effect = [
            _mock_urlopen(_PROFILE_WITH_GROUP),
            _mock_urlopen(_PROFILE_WITH_GROUP),
        ]
        sonarr_order = sonarr.get_tier_order(4)
        radarr_order = radarr.get_tier_order(4)
        assert sonarr_order == radarr_order == ['2160p', '1080p']

    @patch('urllib.request.urlopen')
    def test_get_tier_order_real_sonarr_any_profile(self, mock_urlopen, sonarr):
        # Regression guard — frozen copy of the actual ``/api/v3/qualityprofile/1``
        # response from a live Sonarr v3 instance for the "Any" profile.  The API
        # returns items ASCENDING by quality weight (SDTV, 480p variants, DVD,
        # 720p, 1080p variants, 2160p variants) — this is the engine's internal
        # ordering and pre-dates any UI-level preference sorting.  The compromise
        # engine expects preferred-first, so ``get_tier_order`` must reverse the
        # API output.  Without the reversal the engine treats 480p as the
        # "preferred" tier and compromise advancement goes UPWARD in quality —
        # the opposite of user intent.
        mock_urlopen.return_value = _mock_urlopen({
            'id': 1, 'name': 'Any',
            'cutoff': 7,
            'items': [
                {'quality': {'id': 0, 'name': 'Unknown'}, 'allowed': False, 'items': []},
                {'quality': {'id': 1, 'name': 'SDTV', 'resolution': 480},
                 'allowed': True, 'items': []},
                {'name': 'WEB 480p', 'allowed': True, 'items': [
                    {'quality': {'id': 12, 'name': 'WEBRip-480p', 'resolution': 480},
                     'allowed': True, 'items': []},
                    {'quality': {'id': 8, 'name': 'WEBDL-480p', 'resolution': 480},
                     'allowed': True, 'items': []},
                ]},
                {'quality': {'id': 2, 'name': 'DVD', 'resolution': 480},
                 'allowed': True, 'items': []},
                {'quality': {'id': 4, 'name': 'HDTV-720p', 'resolution': 720},
                 'allowed': True, 'items': []},
                {'quality': {'id': 5, 'name': 'HDTV-1080p', 'resolution': 1080},
                 'allowed': True, 'items': []},
                {'name': 'WEB 720p', 'allowed': True, 'items': [
                    {'quality': {'id': 14, 'name': 'WEBRip-720p', 'resolution': 720},
                     'allowed': True, 'items': []},
                    {'quality': {'id': 5, 'name': 'WEBDL-720p', 'resolution': 720},
                     'allowed': True, 'items': []},
                ]},
                {'name': 'WEB 1080p', 'allowed': True, 'items': [
                    {'quality': {'id': 15, 'name': 'WEBRip-1080p', 'resolution': 1080},
                     'allowed': True, 'items': []},
                    {'quality': {'id': 3, 'name': 'WEBDL-1080p', 'resolution': 1080},
                     'allowed': True, 'items': []},
                ]},
                {'quality': {'id': 7, 'name': 'Bluray-1080p', 'resolution': 1080},
                 'allowed': True, 'items': []},
            ],
        })
        # Preferred-first: 1080p (the user's top-allowed tier) → 720p → 480p.
        # A fall-through to 720p must NEVER be reached before a 1080p probe.
        assert sonarr.get_tier_order(1) == ['1080p', '720p', '480p']

    @patch('urllib.request.urlopen')
    def test_profile_cache_is_per_client(self, mock_urlopen, sonarr, radarr):
        # Each client has its own cache — Sonarr caching profile 4 must not
        # affect Radarr's fetch for the same ID.
        mock_urlopen.side_effect = [
            _mock_urlopen(_PROFILE_WITH_GROUP),
            _mock_urlopen(_PROFILE_WITH_GROUP),
        ]
        sonarr.get_quality_profile(4)
        sonarr.get_quality_profile(4)  # cache hit
        radarr.get_quality_profile(4)  # separate cache — cache miss
        assert mock_urlopen.call_count == 2


class TestProfileIdLookups:
    """Phase 1 — convenience accessors off the series/movie record."""

    @patch('urllib.request.urlopen')
    def test_get_profile_id_for_series(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen({'id': 7, 'qualityProfileId': 4})
        assert sonarr.get_profile_id_for_series(7) == 4

    @patch('urllib.request.urlopen')
    def test_get_profile_id_for_series_missing_field(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen({'id': 7})
        assert sonarr.get_profile_id_for_series(7) is None

    @patch('urllib.request.urlopen')
    def test_get_profile_id_for_series_not_found(self, mock_urlopen, sonarr):
        mock_urlopen.side_effect = urllib.error.HTTPError(
            'http://sonarr:8989/api/v3/series/99', 404, 'Not Found', {}, None
        )
        assert sonarr.get_profile_id_for_series(99) is None

    @patch('urllib.request.urlopen')
    def test_get_profile_id_for_movie(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen({'id': 12, 'qualityProfileId': 2})
        assert radarr.get_profile_id_for_movie(12) == 2

    @patch('urllib.request.urlopen')
    def test_get_profile_id_for_movie_missing_field(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen({'id': 12})
        assert radarr.get_profile_id_for_movie(12) is None

    @patch('urllib.request.urlopen')
    def test_get_profile_id_rejects_bool(self, mock_urlopen, sonarr):
        # bool is-a int in Python — a buggy serialiser returning True must
        # not be promoted to profile ID 1 (mirrors _is_number bool guard).
        mock_urlopen.return_value = _mock_urlopen({'id': 7, 'qualityProfileId': True})
        assert sonarr.get_profile_id_for_series(7) is None

    @patch('urllib.request.urlopen')
    def test_get_profile_id_rejects_non_positive(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen({'id': 12, 'qualityProfileId': 0})
        assert radarr.get_profile_id_for_movie(12) is None


# ---------------------------------------------------------------------------
# strict=True — "arr didn't answer" must not look like "nothing found"
# ---------------------------------------------------------------------------

class TestStrictLookups:
    """The blackhole's alt-release search treats an empty result as a
    verdict; an unreachable arr is not one.  strict=True raises
    ArrUnavailable on a failed request, while a real empty answer still
    comes back empty and the default (non-strict) contract is unchanged."""

    # (fixture, method, args) — Sonarr and Radarr in lockstep
    LOOKUPS = [
        ('sonarr', 'get_all_series', ()),
        ('radarr', 'get_all_movies', ()),
        ('sonarr', 'find_series_in_library', ()),
        ('radarr', 'find_movie_in_library', ()),
        ('sonarr', 'get_episode_releases', (5,)),
        ('radarr', 'get_movie_releases', (5,)),
        ('sonarr', 'get_episode_id', ('Show', 1, 2)),
        ('sonarr', 'get_episodes', (3,)),
        ('sonarr', 'get_episode_files', (3,)),
    ]

    @staticmethod
    def _call(request, fixture, method, args, **kw):
        client = request.getfixturevalue(fixture)
        if method.startswith('find_'):
            return getattr(client, method)(title='Show', **kw)
        return getattr(client, method)(*args, **kw)

    @pytest.mark.parametrize('fixture,method,args', LOOKUPS)
    @pytest.mark.parametrize('failure', [
        urllib.error.URLError('Connection refused'),
        urllib.error.HTTPError('http://arr/api', 503, 'Unavailable', {}, None),
        urllib.error.HTTPError('http://arr/api', 429, 'Too Many Requests', {}, None),
        TimeoutError('timed out'),
        http.client.IncompleteRead(b''),   # arr restarted mid-response
    ])
    @patch('urllib.request.urlopen')
    def test_strict_raises_when_arr_unreachable(self, mock_urlopen, request,
                                                fixture, method, args, failure):
        mock_urlopen.side_effect = failure
        with pytest.raises(ArrUnavailable):
            self._call(request, fixture, method, args, strict=True)

    @pytest.mark.parametrize('fixture,method,args', LOOKUPS)
    @pytest.mark.parametrize('body', [{}, {'message': 'Unauthorized'}])
    @patch('urllib.request.urlopen')
    def test_strict_raises_on_non_list_body(self, mock_urlopen, request,
                                            fixture, method, args, body):
        mock_urlopen.return_value = _mock_urlopen(body)
        with pytest.raises(ArrUnavailable):
            self._call(request, fixture, method, args, strict=True)

    @pytest.mark.parametrize('fixture,method,args', LOOKUPS)
    @patch('urllib.request.urlopen')
    def test_strict_empty_answer_is_not_an_error(self, mock_urlopen, request,
                                                 fixture, method, args):
        mock_urlopen.return_value = _mock_urlopen([])
        assert not self._call(request, fixture, method, args, strict=True)

    @pytest.mark.parametrize('fixture,method,args', LOOKUPS)
    @pytest.mark.parametrize('code', [400, 401, 404])
    @patch('urllib.request.urlopen')
    def test_strict_client_error_is_an_answer(self, mock_urlopen, request,
                                              fixture, method, args, code):
        # A bad API key / URL base / request won't fix itself on retry:
        # it ends the search the old way instead of parking forever.
        mock_urlopen.side_effect = urllib.error.HTTPError(
            'http://arr/api', code, 'Client Error', {}, None)
        assert not self._call(request, fixture, method, args, strict=True)

    @pytest.mark.parametrize('fixture,method,args', LOOKUPS)
    @patch('urllib.request.urlopen')
    def test_default_still_swallows_failure(self, mock_urlopen, request,
                                            fixture, method, args):
        mock_urlopen.side_effect = urllib.error.URLError('Connection refused')
        assert not self._call(request, fixture, method, args)

    @pytest.mark.parametrize('fixture,method', [('sonarr', 'get_series'),
                                                ('radarr', 'get_movie')])
    @patch('urllib.request.urlopen')
    def test_strict_record_lookups(self, mock_urlopen, request, fixture, method):
        client = request.getfixturevalue(fixture)
        mock_urlopen.side_effect = urllib.error.URLError('Connection refused')
        with pytest.raises(ArrUnavailable):
            getattr(client, method)(3, strict=True)
        mock_urlopen.side_effect = urllib.error.HTTPError(
            'http://arr/api', 404, 'Not Found', {}, None)
        assert getattr(client, method)(3, strict=True) is None
        mock_urlopen.side_effect = None
        mock_urlopen.return_value = _mock_urlopen({'id': 3})
        assert getattr(client, method)(3, strict=True) == {'id': 3}

    @patch('urllib.request.urlopen')
    def test_episode_id_reuses_known_series(self, mock_urlopen, sonarr):
        # The alt search already holds the series record — no second
        # full-library fetch.
        mock_urlopen.return_value = _mock_urlopen([{'id': 9, 'episodeNumber': 2}])
        assert sonarr.get_episode_id('Show', 1, 2, series={'id': 3}) == 9
        assert mock_urlopen.call_count == 1
        assert 'seriesId=3' in mock_urlopen.call_args[0][0].full_url

    @patch('urllib.request.urlopen')
    def test_episode_id_strict_covers_episode_fetch(self, mock_urlopen, sonarr):
        # Series lookup answers, the per-season episode fetch doesn't —
        # still unavailable, not "episode not in Sonarr".
        mock_urlopen.side_effect = [
            _mock_urlopen([{'id': 3, 'title': 'Show'}]),
            urllib.error.URLError('Connection refused'),
        ]
        with pytest.raises(ArrUnavailable):
            sonarr.get_episode_id('Show', 1, 2, strict=True)


# ---------------------------------------------------------------------------
# mark_download_failed — failed-download feedback (blocklist + re-search)
# ---------------------------------------------------------------------------

def _iso_ago(seconds):
    """Arr-style UTC timestamp *seconds* in the past."""
    return datetime.datetime.fromtimestamp(
        time.time() - seconds, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class TestMarkDownloadFailed:
    """The arr must be told an uncached grab failed, or it re-grabs the
    identical release on every RSS pass.  Queue path: DELETE the queue item
    with blocklist=true.  Fallback: POST /history/failed/{id} when the queue
    item was already pruned."""

    HASH = 'AB' * 20

    def _wire(self, client, monkeypatch, queue=None, history=None,
              delete_result=None, post_result=None, recent_grabs=None,
              failed_records=None):
        calls = {'get': [], 'delete': [], 'post': []}

        def fake_get(path, params=None, timeout=None):
            calls['get'].append((path, params))
            if path == '/api/v3/queue':
                return queue
            if path == '/api/v3/history':
                params = params or {}
                if 'downloadId' in params:
                    return history
                if params.get('eventType') == 4:
                    return failed_records
                return recent_grabs if recent_grabs is not None else history
            return None

        def fake_delete(path, params=None):
            calls['delete'].append((path, params))
            return delete_result

        def fake_post(path, body=None):
            calls['post'].append((path, body))
            return post_result

        monkeypatch.setattr(client, '_get', fake_get)
        monkeypatch.setattr(client, '_delete', fake_delete)
        monkeypatch.setattr(client, '_post', fake_post)
        return calls

    def test_unconfigured_returns_false(self, monkeypatch):
        client = SonarrClient('', '')
        assert client.mark_download_failed(self.HASH) is False

    def test_empty_hash_returns_false(self, sonarr, monkeypatch):
        calls = self._wire(sonarr, monkeypatch)
        assert sonarr.mark_download_failed('') is False
        assert sonarr.mark_download_failed('   ') is False
        assert calls['get'] == []

    def test_queue_item_deleted_with_blocklist_and_research(self, sonarr, monkeypatch):
        queue = {'records': [
            {'id': 7, 'downloadId': self.HASH.lower(), 'title': 'Show.S01E01'}]}
        calls = self._wire(sonarr, monkeypatch, queue=queue, delete_result={})
        assert sonarr.mark_download_failed(self.HASH) is True
        assert len(calls['delete']) == 1
        path, params = calls['delete'][0]
        assert path == '/api/v3/queue/7'
        assert params['blocklist'] == 'true'
        assert params['removeFromClient'] == 'true'
        assert params['skipRedownload'] == 'false'
        assert calls['post'] == []

    def test_search_again_false_skips_redownload(self, radarr, monkeypatch):
        queue = {'records': [{'id': 3, 'downloadId': self.HASH}]}
        calls = self._wire(radarr, monkeypatch, queue=queue, delete_result={})
        assert radarr.mark_download_failed(self.HASH, search_again=False) is True
        assert calls['delete'][0][1]['skipRedownload'] == 'true'

    def test_queue_delete_http_failure_returns_false(self, sonarr, monkeypatch):
        queue = {'records': [{'id': 7, 'downloadId': self.HASH}]}
        calls = self._wire(sonarr, monkeypatch, queue=queue, delete_result=None)
        assert sonarr.mark_download_failed(self.HASH) is False
        # Must NOT fall through to the history path after a failed delete —
        # the queue item still exists; retrying is the caller's decision.
        assert calls['post'] == []

    def test_history_fallback_when_queue_pruned(self, sonarr, monkeypatch):
        history = {'records': [
            {'id': 99, 'eventType': 'downloadFolderImported'},
            {'id': 41, 'eventType': 'grabbed', 'sourceTitle': 'Show.S01E01'}]}
        calls = self._wire(sonarr, monkeypatch, queue={'records': []},
                           history=history, post_result={})
        assert sonarr.mark_download_failed(self.HASH) is True
        assert calls['post'] == [('/api/v3/history/failed/41', {})]

    def test_history_lookup_sends_uppercase_hash(self, sonarr, monkeypatch):
        calls = self._wire(sonarr, monkeypatch, queue={'records': []},
                           history={'records': []})
        assert sonarr.mark_download_failed(self.HASH.lower()) is False
        hist_calls = [p for p in calls['get'] if p[0] == '/api/v3/history']
        assert hist_calls[0][1]['downloadId'] == self.HASH.upper()

    def test_no_queue_or_history_record_returns_false(self, radarr, monkeypatch):
        calls = self._wire(radarr, monkeypatch, queue={'records': []},
                           history={'records': []})
        assert radarr.mark_download_failed(self.HASH) is False
        assert calls['delete'] == []
        assert calls['post'] == []

    def test_blackhole_grab_found_by_torrent_info_hash(self, sonarr, monkeypatch):
        # Torrent Blackhole grabs carry no downloadId (prod Sonarr: null in
        # history, "<client>_<title>_<ticks>" in the queue) — only
        # data.torrentInfoHash identifies them.  Without this, failed
        # feedback never matched a blackhole grab in prod.
        recent = {'records': [
            {'id': 70, 'eventType': 'grabbed', 'date': _iso_ago(60),
             'data': {'torrentInfoHash': 'CD' * 20}},
            {'id': 71, 'eventType': 'grabbed', 'date': _iso_ago(90),
             'data': {'torrentInfoHash': self.HASH.lower()}}]}
        calls = self._wire(sonarr, monkeypatch, queue={'records': []},
                           history={'records': []}, recent_grabs=recent, post_result={})
        assert sonarr.mark_download_failed(self.HASH) is True
        assert calls['post'] == [('/api/v3/history/failed/71', {})]

    def test_recent_grabs_without_matching_hash_returns_false(self, radarr, monkeypatch):
        recent = {'records': [
            {'id': 70, 'eventType': 'grabbed', 'data': {'torrentInfoHash': 'CD' * 20}},
            {'id': 72, 'eventType': 'downloadFailed', 'data': {'torrentInfoHash': self.HASH}}]}
        calls = self._wire(radarr, monkeypatch, queue={'records': []},
                           history={'records': []}, recent_grabs=recent, post_result={})
        assert radarr.mark_download_failed(self.HASH) is False
        assert calls['post'] == []

    def test_radarr_blackhole_grab_found_by_torrent_info_hash(self, radarr, monkeypatch):
        recent = {'records': [
            {'id': 9, 'eventType': 'grabbed', 'date': _iso_ago(60),
             'data': {'torrentInfoHash': self.HASH}}]}
        calls = self._wire(radarr, monkeypatch, queue={'records': []},
                           history={'records': []}, recent_grabs=recent, post_result={})
        assert radarr.mark_download_failed(self.HASH) is True
        assert calls['post'] == [('/api/v3/history/failed/9', {})]

    def test_hash_match_older_than_drop_is_not_failed(self, sonarr, monkeypatch):
        # Only the grab that produced this drop may be failed: an older grab
        # of the same release (imported days ago, or failed already) is
        # outside the window anchored on the drop's mtime.
        recent = {'records': [
            {'id': 71, 'eventType': 'grabbed', 'date': _iso_ago(3 * 3600),
             'data': {'torrentInfoHash': self.HASH}}]}
        calls = self._wire(sonarr, monkeypatch, queue={'records': []},
                           history={'records': []}, recent_grabs=recent, post_result={})
        assert sonarr.mark_download_failed(
            self.HASH, grabbed_since=time.time() - 60) is False
        assert calls['post'] == []

    def test_hash_match_default_window_is_a_day(self, radarr, monkeypatch):
        recent = {'records': [
            {'id': 71, 'eventType': 'grabbed', 'date': _iso_ago(2 * 86400),
             'data': {'torrentInfoHash': self.HASH}}]}
        calls = self._wire(radarr, monkeypatch, queue={'records': []},
                           history={'records': []}, recent_grabs=recent, post_result={})
        assert radarr.mark_download_failed(self.HASH) is False
        assert calls['post'] == []

    def test_grab_already_marked_failed_is_not_failed_again(self, sonarr, monkeypatch):
        # A failed report writes a downloadFailed record (no hash in it) but
        # leaves the grab record as is; a re-drop of the same file must not
        # blocklist + search a second time.
        recent = {'records': [
            {'id': 71, 'eventType': 'grabbed', 'date': _iso_ago(600),
             'sourceTitle': 'Show.S01E01', 'episodeId': 11,
             'data': {'torrentInfoHash': self.HASH}}]}
        failed = {'records': [
            {'id': 80, 'eventType': 'downloadFailed', 'date': _iso_ago(500),
             'sourceTitle': 'Show.S01E01', 'episodeId': 11}]}
        calls = self._wire(sonarr, monkeypatch, queue={'records': []},
                           history={'records': []}, recent_grabs=recent,
                           failed_records=failed, post_result={})
        assert sonarr.mark_download_failed(self.HASH) is False
        assert calls['post'] == []

    def test_radarr_grab_already_marked_failed_is_not_failed_again(self, radarr, monkeypatch):
        recent = {'records': [
            {'id': 9, 'eventType': 'grabbed', 'date': _iso_ago(600),
             'sourceTitle': 'Film.2020', 'movieId': 5,
             'data': {'torrentInfoHash': self.HASH}}]}
        failed = {'records': [
            {'id': 10, 'eventType': 'downloadFailed', 'date': _iso_ago(500),
             'sourceTitle': 'Film.2020', 'movieId': 5}]}
        calls = self._wire(radarr, monkeypatch, queue={'records': []},
                           history={'records': []}, recent_grabs=recent,
                           failed_records=failed, post_result={})
        assert radarr.mark_download_failed(self.HASH) is False
        assert calls['post'] == []

    def test_earlier_failure_of_same_release_does_not_block_new_grab(self, sonarr, monkeypatch):
        recent = {'records': [
            {'id': 71, 'eventType': 'grabbed', 'date': _iso_ago(60),
             'sourceTitle': 'Show.S01E01', 'episodeId': 11,
             'data': {'torrentInfoHash': self.HASH}}]}
        failed = {'records': [
            {'id': 80, 'eventType': 'downloadFailed', 'date': _iso_ago(3600),
             'sourceTitle': 'Show.S01E01', 'episodeId': 11}]}
        calls = self._wire(sonarr, monkeypatch, queue={'records': []},
                           history={'records': []}, recent_grabs=recent,
                           failed_records=failed, post_result={})
        assert sonarr.mark_download_failed(self.HASH) is True
        assert calls['post'] == [('/api/v3/history/failed/71', {})]

    def _pack(self):
        # Sonarr writes one grab record per episode of a season pack, all
        # with the pack's hash and title.
        when = _iso_ago(120)
        return {'records': [
            {'id': 73, 'eventType': 'grabbed', 'date': when, 'sourceTitle': 'Show.S01',
             'episodeId': 13, 'data': {'torrentInfoHash': self.HASH}},
            {'id': 72, 'eventType': 'grabbed', 'date': when, 'sourceTitle': 'Show.S01',
             'episodeId': 12, 'data': {'torrentInfoHash': self.HASH}},
            {'id': 71, 'eventType': 'grabbed', 'date': when, 'sourceTitle': 'Show.S01',
             'episodeId': 11, 'data': {'torrentInfoHash': self.HASH}}]}

    def test_season_pack_fails_one_record_and_searches_nothing_more(self, sonarr, monkeypatch):
        # Failing one record blocklists the whole pack; Sonarr searches that
        # record's episode.  zurgarr adds no search of its own: an
        # EpisodeSearch runs one single-episode search per id (packs
        # rejected) on top of Sonarr's — the same episode twice, or every
        # episode separately, each a "Grabbed" notification.
        calls = self._wire(sonarr, monkeypatch, queue={'records': []},
                           history={'records': []}, recent_grabs=self._pack(),
                           post_result={})
        assert sonarr.mark_download_failed(self.HASH) is True
        assert calls['post'] == [('/api/v3/history/failed/73', {})]

    def test_season_pack_already_failed_on_any_episode_is_not_failed_again(
            self, sonarr, monkeypatch):
        failed = {'records': [
            {'id': 80, 'eventType': 'downloadFailed', 'date': _iso_ago(60),
             'sourceTitle': 'Show.S01', 'episodeId': 12}]}
        calls = self._wire(sonarr, monkeypatch, queue={'records': []},
                           history={'records': []}, recent_grabs=self._pack(),
                           failed_records=failed, post_result={})
        assert sonarr.mark_download_failed(self.HASH) is False
        assert calls['post'] == []

    def test_failed_post_is_not_retried_on_another_record(self, sonarr, monkeypatch):
        # A POST that timed out may have gone through: failing the next
        # record of the same grab could blocklist + search twice.
        calls = self._wire(sonarr, monkeypatch, queue={'records': []},
                           history={'records': []}, recent_grabs=self._pack(),
                           post_result=None)
        assert sonarr.mark_download_failed(self.HASH) is False
        assert calls['post'] == [('/api/v3/history/failed/73', {})]

    def test_regrab_of_same_release_fails_only_the_newest_grab(self, sonarr, monkeypatch):
        # Two separate grabs of one release (hours apart) are not a pack.
        recent = {'records': [
            {'id': 75, 'eventType': 'grabbed', 'date': _iso_ago(60), 'sourceTitle': 'Show.S01E01',
             'episodeId': 11, 'data': {'torrentInfoHash': self.HASH}},
            {'id': 71, 'eventType': 'grabbed', 'date': _iso_ago(7200), 'sourceTitle': 'Show.S01E01',
             'episodeId': 11, 'data': {'torrentInfoHash': self.HASH}}]}
        calls = self._wire(sonarr, monkeypatch, queue={'records': []},
                           history={'records': []}, recent_grabs=recent, post_result={})
        assert sonarr.mark_download_failed(self.HASH) is True
        assert calls['post'] == [('/api/v3/history/failed/75', {})]

    def test_history_post_failure_returns_false(self, sonarr, monkeypatch):
        history = {'records': [{'id': 41, 'eventType': 'grabbed'}]}
        self._wire(sonarr, monkeypatch, queue={'records': []},
                   history=history, post_result=None)
        assert sonarr.mark_download_failed(self.HASH) is False

    def test_history_second_grabbed_record_tried_after_first_post_fails(
            self, sonarr, monkeypatch):
        # A re-grabbed release leaves several 'grabbed' records for the same
        # downloadId — a failed POST on the first must not abort the rest.
        history = {'records': [
            {'id': 41, 'eventType': 'grabbed'},
            {'id': 52, 'eventType': 'grabbed'}]}
        calls = self._wire(sonarr, monkeypatch, queue={'records': []},
                           history=history)
        results = iter([None, {}])

        def fake_post(path, body=None):
            calls['post'].append((path, body))
            return next(results)

        monkeypatch.setattr(sonarr, '_post', fake_post)
        assert sonarr.mark_download_failed(self.HASH) is True
        assert [p[0] for p in calls['post']] == [
            '/api/v3/history/failed/41', '/api/v3/history/failed/52']

    def test_radarr_inherits_same_method(self):
        # Sonarr/Radarr parity by inheritance — one implementation on the base.
        assert RadarrClient.mark_download_failed is SonarrClient.mark_download_failed


class TestMisfiledImports:
    """Torrent Blackhole grabs carry no downloadId, so the arr re-parses the
    finished download's name — a yearless reboot release ("Dark.Matter.
    S02E07") lands on the older namesake.  The grab record (matched by torrent
    hash via the blackhole's folder -> hash map) says what was grabbed."""

    HASH = 'C0' * 20
    FOLDER = 'Dark.Matter.S02E07.The.Pyramid.1080p.ATVP.WEB-DL-G66'
    OUT = '/completed/sonarr/' + FOLDER
    DL = 'RD (Blackhole)_' + FOLDER + '_639286714006488598'
    SERIES = {103: {'id': 103, 'title': 'Dark Matter (2024)', 'year': 2024},
              214: {'id': 214, 'title': 'Dark Matter', 'year': 2015},
              300: {'id': 300, 'title': 'Some Other Show', 'year': 2020}}

    @pytest.fixture(autouse=True)
    def _fresh(self, monkeypatch):
        import utils.arr_client as ac
        monkeypatch.setattr(ac, '_redirect_memo', {})
        monkeypatch.setattr(ac, '_redirect_attempts', {})
        monkeypatch.setattr(ac, '_COMMAND_POLL', 0)
        self.hist = MagicMock()
        monkeypatch.setattr(ac, '_history', self.hist)

    def _queue_item(self, **kw):
        item = {'id': 1, 'title': self.FOLDER, 'downloadId': self.DL,
                'downloadClient': 'RD (Blackhole)', 'outputPath': self.OUT,
                'trackedDownloadState': 'importBlocked',
                'seriesId': 214, 'episodeId': 26666}
        item.update(kw)
        return item

    def _wire(self, client, monkeypatch, queue=None, grabs=None, episodes=None,
              candidates=None, parse=None, imports=None, series=None,
              movies=None, post_result=None, command_status='completed',
              impl='TorrentBlackhole', grab_pages=None, landed=True):
        calls = {'get': [], 'post': []}
        series = self.SERIES if series is None else series

        def fake_get(path, params=None, timeout=None, strict=False):
            calls['get'].append((path, params))
            params = params or {}
            if path == '/api/v3/downloadclient':
                return [{'name': 'RD (Blackhole)', 'implementation': impl}]
            if path == '/api/v3/queue':
                return {'records': queue or []}
            if path == '/api/v3/history':
                if params.get('eventType') == 1:
                    if grab_pages is not None:
                        return grab_pages(params['page'])
                    return {'records': (grabs or []) if params.get('page', 1) == 1 else []}
                if params.get('eventType') == 3:
                    return {'records': imports or []}
            if path == '/api/v3/episode':
                # After an import the episodes it placed have files.
                placed = {i for _, b in calls['post'] for f in b.get('files', [])
                          for i in f.get('episodeIds', [])} if landed else set()
                return [dict(e, hasFile=True) if e['id'] in placed else e
                        for e in (episodes or {}).get(params.get('seriesId'), [])]
            if path == '/api/v3/manualimport':
                return candidates
            if path == '/api/v3/parse':
                return (parse or {}).get(params.get('title'))
            if path.startswith('/api/v3/command/'):
                return {'status': command_status}
            if path.startswith('/api/v3/series/'):
                return series.get(int(path.rsplit('/', 1)[1]))
            if path.startswith('/api/v3/movie/'):
                mid = int(path.rsplit('/', 1)[1])
                m = (movies or {}).get(mid)
                placed = {f.get('movieId') for _, b in calls['post']
                          for f in b.get('files', [])} if landed else set()
                return dict(m, hasFile=True) if m and mid in placed else m
            return None

        def fake_post(path, body=None):
            calls['post'].append((path, body))
            return {'id': 99} if post_result is None else post_result

        monkeypatch.setattr(client, '_get', fake_get)
        monkeypatch.setattr(client, '_post', fake_post)
        return calls

    def _grab(self, series_id=103, episode_id=17251, h=None, age=3600):
        return {'id': 5, 'eventType': 'grabbed', 'seriesId': series_id,
                'episodeId': episode_id, 'date': _iso_ago(age),
                'data': {'torrentInfoHash': (h or self.HASH).lower()}}

    def _ep(self, ep_id, number, has_file=False):
        return {'id': ep_id, 'seasonNumber': 2, 'episodeNumber': number,
                'hasFile': has_file}

    def _parsed(self, *numbers, title='Dark Matter'):
        return {'parsedEpisodeInfo': {'seriesTitle': title, 'seasonNumber': 2,
                                      'episodeNumbers': list(numbers)}}

    def _sonarr_wire(self, sonarr, monkeypatch, **kw):
        kw.setdefault('queue', [self._queue_item()])
        kw.setdefault('grabs', [self._grab()])
        kw.setdefault('episodes', {103: [self._ep(17251, 7)]})
        kw.setdefault('candidates', [{'path': self.OUT + '/e07.mkv',
                                      'quality': {'quality': {'name': 'WEBDL-1080p'}},
                                      'languages': [{'id': 1}], 'releaseGroup': 'G66'}])
        kw.setdefault('parse', {'e07.mkv': self._parsed(7)})
        return self._wire(sonarr, monkeypatch, **kw)

    def _redirect(self, client, folders=None):
        return client.redirect_misfiled_imports(folders or {self.FOLDER: self.HASH})

    def test_sonarr_blocked_import_reimported_under_grabbed_series(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch)
        sent = self._redirect(sonarr)
        assert sent == [{'title': self.FOLDER, 'from_title': 'Dark Matter (2015)',
                         'to_title': 'Dark Matter (2024)'}]
        assert len(calls['post']) == 1
        path, body = calls['post'][0]
        assert path == '/api/v3/command'
        assert body['name'] == 'ManualImport'
        assert body['importMode'] == 'auto'
        assert body['files'] == [{
            'path': self.OUT + '/e07.mkv', 'seriesId': 103, 'episodeIds': [17251],
            'quality': {'quality': {'name': 'WEBDL-1080p'}},
            'languages': [{'id': 1}], 'releaseGroup': 'G66', 'downloadId': self.DL}]
        args, kwargs = self.hist.log_event.call_args
        assert args[0] == 'import_redirected'
        assert kwargs['meta']['cause'] == 'import_redirected'
        assert kwargs['meta']['to_title'] == 'Dark Matter (2024)'

    def test_import_that_does_not_complete_is_not_reported_done(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch, command_status='failed')
        assert self._redirect(sonarr) == []
        assert len(calls['post']) == 1
        self.hist.log_event.assert_not_called()
        self._redirect(sonarr)
        assert len(calls['post']) == 1   # not sent twice

    def test_completed_import_that_placed_nothing_not_reported_done(self, sonarr, monkeypatch):
        # ManualImport finishes "completed" even when it skipped the file.
        calls = self._sonarr_wire(sonarr, monkeypatch, landed=False)
        assert self._redirect(sonarr) == []
        assert len(calls['post']) == 1
        self.hist.log_event.assert_not_called()

    def test_indexer_naming_the_filed_under_show_blocks_redirect(self, sonarr, monkeypatch):
        # The grab matched a 2015 release to the 2024 show; Sonarr's re-parse
        # filed it where the indexer said it belongs.
        series = dict(self.SERIES)
        series[214] = dict(series[214], imdbId='tt4159076')
        series[103] = dict(series[103], imdbId='tt19231492')
        grab = self._grab()
        grab['data']['imdbId'] = 'tt4159076'
        calls = self._sonarr_wire(sonarr, monkeypatch, series=series, grabs=[grab])
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_indexer_naming_the_grabbed_show_allows_redirect(self, sonarr, monkeypatch):
        series = dict(self.SERIES)
        series[214] = dict(series[214], imdbId='tt4159076')
        series[103] = dict(series[103], imdbId='tt19231492')
        grab = self._grab()
        grab['data'].update(imdbId='tt19231492', tvdbId='0')
        self._sonarr_wire(sonarr, monkeypatch, series=series, grabs=[grab])
        assert len(self._redirect(sonarr)) == 1

    def test_file_naming_another_year_blocks_redirect(self, sonarr, monkeypatch):
        parsed = self._parsed(7)
        parsed['parsedEpisodeInfo']['seriesTitleInfo'] = {
            'title': 'Dark Matter 2015', 'titleWithoutYear': 'Dark Matter', 'year': 2015}
        calls = self._sonarr_wire(sonarr, monkeypatch, parse={'e07.mkv': parsed})
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_file_naming_the_grabbed_year_redirects(self, sonarr, monkeypatch):
        parsed = self._parsed(7, title='Dark Matter 2024')
        parsed['parsedEpisodeInfo']['seriesTitleInfo'] = {
            'title': 'Dark Matter 2024', 'titleWithoutYear': 'Dark Matter', 'year': 2024}
        self._sonarr_wire(sonarr, monkeypatch, parse={'e07.mkv': parsed})
        assert len(self._redirect(sonarr)) == 1

    def test_rejection_within_grabbed_series_stands(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch,
                                  queue=[self._queue_item(seriesId=103, episodeId=17251)])
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_unrelated_series_never_redirected(self, sonarr, monkeypatch):
        # A grab matched by an indexer's (wrong) id: the files are another
        # show's, filed under that show — not a same-name mix-up.
        calls = self._sonarr_wire(sonarr, monkeypatch,
                                  queue=[self._queue_item(seriesId=300)])
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_release_the_arr_could_not_place_never_redirected(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch,
                                  queue=[self._queue_item(seriesId=None, episodeId=None)])
        assert self._redirect(sonarr) == []
        assert self._redirect(sonarr) == []
        assert calls['post'] == []
        # Decided on the first sweep, not retried.
        assert len([q for p, q in calls['get']
                    if p == '/api/v3/history' and q.get('eventType') == 1]) == 1

    def test_file_named_for_another_show_blocks_redirect(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch, parse={
            'e07.mkv': self._parsed(7, title='Some Other Show')})
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_shared_alternate_title_is_not_the_same_name(self, sonarr, monkeypatch):
        # Live Radarr/Sonarr alternate titles include junk ("2", "Lego");
        # only main titles decide whether two entries are namesakes.
        series = dict(self.SERIES)
        series[214] = {'id': 214, 'title': 'Materia Oscura', 'year': 2015,
                       'alternateTitles': [{'title': 'Dark Matter'}]}
        calls = self._sonarr_wire(sonarr, monkeypatch, series=series)
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_file_may_use_the_grabbed_shows_alternate_title(self, sonarr, monkeypatch):
        series = dict(self.SERIES)
        series[103] = dict(series[103], alternateTitles=[{'title': 'Materia Oscura'}])
        self._sonarr_wire(sonarr, monkeypatch, series=series,
                          parse={'e07.mkv': self._parsed(7, title='Materia Oscura')})
        assert len(self._redirect(sonarr)) == 1

    def test_scene_numbered_series_left_alone(self, sonarr, monkeypatch):
        series = dict(self.SERIES)
        series[103] = dict(series[103], useSceneNumbering=True)
        calls = self._sonarr_wire(sonarr, monkeypatch, series=series)
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_never_replaces_an_existing_episode_file(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch,
                                  episodes={103: [self._ep(17251, 7, has_file=True)]})
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_two_files_for_one_episode_left_alone(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(
            sonarr, monkeypatch,
            candidates=[{'path': self.OUT + '/a.mkv'}, {'path': self.OUT + '/b.mkv'}],
            parse={'a.mkv': self._parsed(7), 'b.mkv': self._parsed(7)})
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_file_for_an_episode_not_grabbed_blocks_redirect(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch,
                                  episodes={103: [self._ep(17251, 7), self._ep(17252, 8)]},
                                  parse={'e07.mkv': self._parsed(8)})
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_unparseable_file_blocks_redirect(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch,
                                  parse={'e07.mkv': {'parsedEpisodeInfo': None}})
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_pack_imports_every_grabbed_episode(self, sonarr, monkeypatch):
        grabs = [self._grab(episode_id=17251), self._grab(episode_id=17252)]
        candidates = [{'path': self.OUT + '/e07.mkv'}, {'path': self.OUT + '/e08.mkv'}]
        parse = {'e07.mkv': self._parsed(7), 'e08.mkv': self._parsed(8)}
        queue = [self._queue_item(), self._queue_item(id=2, episodeId=26667)]
        calls = self._sonarr_wire(sonarr, monkeypatch, queue=queue, grabs=grabs,
                                  episodes={103: [self._ep(17251, 7), self._ep(17252, 8)]},
                                  candidates=candidates, parse=parse)
        assert len(self._redirect(sonarr)) == 1
        files = calls['post'][0][1]['files']
        assert [f['episodeIds'] for f in files] == [[17251], [17252]]

    def test_ambiguous_grab_left_alone(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch,
                                  grabs=[self._grab(), self._grab(series_id=300)])
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_missing_grab_retried_then_given_up(self, sonarr, monkeypatch):
        import utils.arr_client as ac
        calls = self._sonarr_wire(sonarr, monkeypatch, grabs=[self._grab(h='D1' * 20)])
        for _ in range(ac._REDIRECT_MAX_ATTEMPTS + 2):
            assert self._redirect(sonarr) == []
        history_reads = [q for p, q in calls['get']
                         if p == '/api/v3/history' and q.get('eventType') == 1]
        assert len(history_reads) == ac._REDIRECT_MAX_ATTEMPTS
        assert calls['post'] == []

    def test_grab_found_on_a_later_history_page(self, sonarr, monkeypatch):
        import utils.arr_client as ac
        monkeypatch.setattr(ac, '_GRAB_HISTORY_PAGE_SIZE', 1)
        pages = {1: [self._grab(h='D1' * 20)], 2: [self._grab()]}
        self._sonarr_wire(sonarr, monkeypatch,
                          grab_pages=lambda n: {'records': pages.get(n, [])})
        assert len(self._redirect(sonarr)) == 1

    def test_grab_history_paging_stops_at_lookback(self, sonarr, monkeypatch):
        import utils.arr_client as ac
        monkeypatch.setattr(ac, '_GRAB_HISTORY_PAGE_SIZE', 1)
        pages = {1: [self._grab(h='D1' * 20, age=ac._GRAB_LOOKBACK + 60)],
                 2: [self._grab()]}
        calls = self._sonarr_wire(sonarr, monkeypatch,
                                  grab_pages=lambda n: {'records': pages.get(n, [])})
        assert self._redirect(sonarr) == []
        assert [q['page'] for p, q in calls['get']
                if p == '/api/v3/history' and q.get('eventType') == 1] == [1]

    def test_only_blackhole_clients(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch, impl='QBittorrent')
        assert self._redirect(sonarr) == []
        assert not any(p == '/api/v3/queue' for p, _ in calls['get'])

    def test_only_blocked_imports(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch, queue=[
            self._queue_item(trackedDownloadState='importPending')])
        assert self._redirect(sonarr) == []
        assert calls['post'] == []

    def test_unknown_folder_ignored(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch)
        assert self._redirect(sonarr, {'Other.Folder': self.HASH}) == []
        assert calls['post'] == []

    def test_each_download_decided_once(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch)
        self._redirect(sonarr)
        self._redirect(sonarr)
        assert len(calls['post']) == 1

    def test_failed_post_not_resent(self, sonarr, monkeypatch):
        # A timed-out POST may still have imported.
        calls = self._sonarr_wire(sonarr, monkeypatch)
        monkeypatch.setattr(sonarr, '_post', lambda path, body=None: (
            calls['post'].append((path, body)) or None))
        assert self._redirect(sonarr) == []
        self._redirect(sonarr)
        assert len(calls['post']) == 1

    def test_arr_not_answering_retried_next_sweep(self, sonarr, monkeypatch):
        calls = self._sonarr_wire(sonarr, monkeypatch, candidates=None)
        assert self._redirect(sonarr) == []
        assert calls['post'] == []
        self._sonarr_wire(sonarr, monkeypatch)
        assert len(self._redirect(sonarr)) == 1

    def test_episode_list_not_answering_retried(self, sonarr, monkeypatch):
        self._sonarr_wire(sonarr, monkeypatch)
        real_get = sonarr._get
        monkeypatch.setattr(sonarr, '_get', lambda path, params=None, **kw: (
            None if path == '/api/v3/episode' else real_get(path, params, **kw)))
        assert self._redirect(sonarr) == []
        monkeypatch.setattr(sonarr, '_get', real_get)
        assert len(self._redirect(sonarr)) == 1

    def test_deleted_target_retried_then_given_up(self, sonarr, monkeypatch):
        import utils.arr_client as ac
        series = {214: self.SERIES[214]}   # grabbed series since deleted
        calls = self._sonarr_wire(sonarr, monkeypatch, series=series)
        for _ in range(ac._REDIRECT_MAX_ATTEMPTS + 2):
            self._redirect(sonarr)
        series_reads = [p for p, _ in calls['get'] if p == '/api/v3/series/103']
        assert len(series_reads) == ac._REDIRECT_MAX_ATTEMPTS

    def test_unexpected_reply_does_not_stop_other_downloads(self, sonarr, monkeypatch):
        queue = [self._queue_item(downloadId='bad', outputPath='/completed/sonarr/BAD'),
                 self._queue_item()]
        self._sonarr_wire(sonarr, monkeypatch, queue=queue)
        real_get = sonarr._get

        def flaky(path, params=None, **kw):
            if path == '/api/v3/manualimport' and params['folder'].endswith('BAD'):
                return 42   # not a list: raises inside the check
            return real_get(path, params, **kw)
        monkeypatch.setattr(sonarr, '_get', flaky)
        sent = self._redirect(sonarr, {'BAD': self.HASH, self.FOLDER: self.HASH})
        assert len(sent) == 1

    def test_per_run_cap(self, sonarr, monkeypatch):
        hashes = [f'{i:02d}' * 20 for i in range(3)]
        queue = [self._queue_item(id=i, downloadId=f'dl{i}',
                                  outputPath=f'/completed/sonarr/F{i}')
                 for i in range(3)]
        grabs = [self._grab(episode_id=17251 + i, h=hashes[i]) for i in range(3)]
        episodes = {103: [self._ep(17251 + i, 7 + i) for i in range(3)]}
        parse = {f'e{i}.mkv': self._parsed(7 + i) for i in range(3)}
        calls = self._sonarr_wire(sonarr, monkeypatch, queue=queue, grabs=grabs,
                                  episodes=episodes, parse=parse, candidates=None)
        real_get = sonarr._get
        monkeypatch.setattr(sonarr, '_get', lambda path, params=None, **kw: (
            [{'path': params['folder'] + f"/e{params['folder'][-1]}.mkv"}]
            if path == '/api/v3/manualimport' else real_get(path, params, **kw)))
        folders = {f'F{i}': hashes[i] for i in range(3)}
        assert len(sonarr.redirect_misfiled_imports(folders, max_per_run=1)) == 1
        # The rest wait for the next sweep.
        assert len(sonarr.redirect_misfiled_imports(folders, max_per_run=5)) == 2
        assert [b['files'][0]['episodeIds'] for _, b in calls['post']] == \
            [[17251], [17252], [17253]]

    # -- Radarr --------------------------------------------------------------

    def _radarr_wire(self, radarr, monkeypatch, movies=None, candidates=None,
                     parse=None, from_movie=5):
        queue = [{'id': 1, 'title': 'Lucky.2017.1080p', 'downloadId': 'dl',
                  'downloadClient': 'RD (Blackhole)',
                  'outputPath': '/completed/radarr/Lucky.2017.1080p',
                  'trackedDownloadState': 'importBlocked', 'movieId': from_movie}]
        grabs = [{'id': 3, 'movieId': 9, 'date': _iso_ago(60),
                  'data': {'torrentInfoHash': self.HASH}}]
        if movies is None:
            movies = {5: {'id': 5, 'title': 'Lucky', 'year': 2011, 'hasFile': True},
                      9: {'id': 9, 'title': 'Lucky', 'year': 2017, 'hasFile': False},
                      7: {'id': 7, 'title': 'Logan Lucky', 'year': 2017, 'hasFile': True}}
        if candidates is None:
            candidates = [{'path': '/completed/radarr/Lucky.2017.1080p/l.mkv',
                           'releaseGroup': 'X'}]
        if parse is None:
            parse = {'l.mkv': {'parsedMovieInfo': {'movieTitles': ['Lucky']}}}
        return self._wire(radarr, monkeypatch, queue=queue, grabs=grabs, movies=movies,
                          candidates=candidates, parse=parse)

    def test_radarr_blocked_import_reimported_under_grabbed_movie(self, radarr, monkeypatch):
        calls = self._radarr_wire(radarr, monkeypatch)
        sent = radarr.redirect_misfiled_imports({'Lucky.2017.1080p': self.HASH})
        assert sent == [{'title': 'Lucky.2017.1080p', 'from_title': 'Lucky (2011)',
                         'to_title': 'Lucky (2017)'}]
        f = calls['post'][0][1]['files'][0]
        assert f['movieId'] == 9 and f['downloadId'] == 'dl'
        assert 'seriesId' not in f

    def test_radarr_unrelated_movie_never_redirected(self, radarr, monkeypatch):
        calls = self._radarr_wire(radarr, monkeypatch, from_movie=7)
        assert radarr.redirect_misfiled_imports({'Lucky.2017.1080p': self.HASH}) == []
        assert calls['post'] == []

    def test_radarr_title_ending_in_a_number_is_not_the_same_title(self, radarr, monkeypatch):
        # "Blade Runner 2049" is not "Blade Runner" with a year.
        movies = {5: {'id': 5, 'title': 'Blade Runner 2049', 'year': 2017},
                  9: {'id': 9, 'title': 'Blade Runner', 'year': 1982, 'hasFile': False}}
        calls = self._radarr_wire(radarr, monkeypatch, movies=movies, parse={
            'l.mkv': {'parsedMovieInfo': {'movieTitles': ['Blade Runner 2049'], 'year': 2017}}})
        assert radarr.redirect_misfiled_imports({'Lucky.2017.1080p': self.HASH}) == []
        assert calls['post'] == []

    def test_radarr_file_of_another_year_left_alone(self, radarr, monkeypatch):
        calls = self._radarr_wire(radarr, monkeypatch, parse={
            'l.mkv': {'parsedMovieInfo': {'movieTitles': ['Lucky'], 'year': 2011}}})
        assert radarr.redirect_misfiled_imports({'Lucky.2017.1080p': self.HASH}) == []
        assert calls['post'] == []

    def test_radarr_import_that_placed_nothing_not_reported(self, radarr, monkeypatch):
        calls = self._radarr_wire(radarr, monkeypatch)
        monkeypatch.setattr(radarr, '_import_landed', lambda target, files: False)
        assert radarr.redirect_misfiled_imports({'Lucky.2017.1080p': self.HASH}) == []
        assert len(calls['post']) == 1
        self.hist.log_event.assert_not_called()

    def test_radarr_file_named_for_another_movie_left_alone(self, radarr, monkeypatch):
        calls = self._radarr_wire(radarr, monkeypatch, parse={
            'l.mkv': {'parsedMovieInfo': {'movieTitles': ['Logan Lucky']}}})
        assert radarr.redirect_misfiled_imports({'Lucky.2017.1080p': self.HASH}) == []
        assert calls['post'] == []

    def test_radarr_never_replaces_an_existing_movie_file(self, radarr, monkeypatch):
        movies = {5: {'id': 5, 'title': 'Lucky', 'year': 2011},
                  9: {'id': 9, 'title': 'Lucky', 'year': 2017, 'hasFile': True}}
        calls = self._radarr_wire(radarr, monkeypatch, movies=movies)
        assert radarr.redirect_misfiled_imports({'Lucky.2017.1080p': self.HASH}) == []
        assert calls['post'] == []

    def test_radarr_multi_file_download_left_alone(self, radarr, monkeypatch):
        calls = self._radarr_wire(radarr, monkeypatch,
                                  candidates=[{'path': '/a.mkv'}, {'path': '/b.mkv'}])
        assert radarr.redirect_misfiled_imports({'Lucky.2017.1080p': self.HASH}) == []
        assert calls['post'] == []

    def test_radarr_target_not_answering_retried(self, radarr, monkeypatch):
        movies = {5: {'id': 5, 'title': 'Lucky', 'year': 2011}}
        self._radarr_wire(radarr, monkeypatch, movies=movies)
        assert radarr.redirect_misfiled_imports({'Lucky.2017.1080p': self.HASH}) == []
        self._radarr_wire(radarr, monkeypatch)
        assert len(radarr.redirect_misfiled_imports({'Lucky.2017.1080p': self.HASH})) == 1

    # -- find_misfiled_imports (report-only) ------------------------------

    def _import(self, series_id=214, age=60, folder=None, dropped=None, rec_id=77,
                download_id='dlA'):
        return {'id': rec_id, 'eventType': 'downloadFolderImported', 'seriesId': series_id,
                'sourceTitle': 'Dark.Matter.S02E07', 'date': _iso_ago(age),
                'downloadId': download_id,
                'data': {'droppedPath': dropped or
                         f'/completed/sonarr/{folder or self.FOLDER}/e07.mkv'}}

    def _find(self, client, folders=None):
        return client.find_misfiled_imports(folders or {self.FOLDER: self.HASH},
                                            time.time() - 900)

    def test_silent_wrong_series_import_reported_once(self, sonarr, monkeypatch):
        self._wire(sonarr, monkeypatch, imports=[self._import()], grabs=[self._grab()])
        found = self._find(sonarr)
        assert found == [{'title': 'Dark.Matter.S02E07',
                          'imported_title': 'Dark Matter (2015)',
                          'grabbed_title': 'Dark Matter (2024)'}]
        args, kwargs = self.hist.log_event.call_args
        assert args[0] == 'import_misfiled'
        assert kwargs['meta']['cause'] == 'import_misfiled'
        assert self._find(sonarr) == []

    def test_misfiled_pack_reported_once(self, sonarr, monkeypatch):
        imports = [self._import(rec_id=77), self._import(rec_id=78)]
        self._wire(sonarr, monkeypatch, imports=imports, grabs=[self._grab()])
        assert len(self._find(sonarr)) == 1

    def test_nested_release_file_found(self, sonarr, monkeypatch):
        self._wire(sonarr, monkeypatch, grabs=[self._grab()], imports=[self._import(
            dropped=f'/completed/sonarr/{self.FOLDER}/Season 2/e07.mkv')])
        assert len(self._find(sonarr)) == 1

    def test_correct_series_import_not_reported(self, sonarr, monkeypatch):
        self._wire(sonarr, monkeypatch, imports=[self._import(series_id=103)],
                   grabs=[self._grab()])
        assert self._find(sonarr) == []
        self.hist.log_event.assert_not_called()

    def test_import_without_grab_not_reported(self, sonarr, monkeypatch):
        self._wire(sonarr, monkeypatch, imports=[self._import()],
                   grabs=[self._grab(h='D1' * 20)])
        assert self._find(sonarr) == []

    def test_imports_before_window_ignored(self, sonarr, monkeypatch):
        calls = self._wire(sonarr, monkeypatch, imports=[self._import(age=3600)],
                           grabs=[self._grab()])
        assert self._find(sonarr) == []
        assert not any(p == '/api/v3/history' and (q or {}).get('eventType') == 1
                       for p, q in calls['get'])

    def test_radarr_silent_wrong_movie_import_reported(self, radarr, monkeypatch):
        imports = [{'id': 5, 'movieId': 7, 'sourceTitle': 'Lucky.2017', 'date': _iso_ago(60),
                    'downloadId': 'dl',
                    'data': {'droppedPath': '/completed/radarr/Lucky.2017/l.mkv'}}]
        grabs = [{'id': 3, 'movieId': 9, 'date': _iso_ago(600),
                  'data': {'torrentInfoHash': self.HASH}}]
        movies = {9: {'id': 9, 'title': 'Lucky', 'year': 2017},
                  7: {'id': 7, 'title': 'Logan Lucky', 'year': 2017}}
        self._wire(radarr, monkeypatch, imports=imports, grabs=grabs, movies=movies)
        assert self._find(radarr, {'Lucky.2017': self.HASH}) == [{
            'title': 'Lucky.2017', 'imported_title': 'Logan Lucky (2017)',
            'grabbed_title': 'Lucky (2017)'}]

    def test_memo_entries_expire(self, monkeypatch):
        import utils.arr_client as ac
        ac._memo_set('redirect', 'sonarr', 'dl')
        assert ac._memo_has('redirect', 'sonarr', 'dl')
        ac._redirect_memo[('redirect', 'sonarr', 'dl')] -= ac._REDIRECT_MEMO_TTL + 1
        assert not ac._memo_has('redirect', 'sonarr', 'dl')
        assert ac._redirect_memo == {}

    def test_base_titles_strip_only_the_records_own_year(self):
        from utils.arr_client import _ArrClientBase as B
        assert B._base_titles({'title': 'Dark Matter (2024)', 'year': 2024}) == \
            {'darkmatter2024', 'darkmatter'}
        assert B._base_titles({'title': 'Blade Runner 2049', 'year': 2017}) == \
            {'bladerunner2049'}
        assert B._base_titles({'title': '1923', 'year': 2022}) == {'1923'}
        assert B._base_titles({'title': 'X', 'year': 2020,
                               'alternateTitles': [{'title': 'Y (2020)'}]}) == {'x', 'y2020', 'y'}

    def test_base_titles_disambiguating_year_and_accents(self):
        from utils.arr_client import _ArrClientBase as B, _norm_title
        assert 'battlestargalactica' in B._base_titles(
            {'title': 'Battlestar Galactica (2003)', 'year': 2004})
        assert _norm_title('Shogun') in B._base_titles({'title': 'Shōgun (2024)', 'year': 2024})

    def test_import_check_unanswered_is_retried_once(self, sonarr, monkeypatch):
        answers = iter([None, True])
        self._sonarr_wire(sonarr, monkeypatch)
        monkeypatch.setattr(sonarr, '_import_landed', lambda t, f: next(answers))
        assert len(self._redirect(sonarr)) == 1

    def test_misfiled_report_returns_none_when_arr_silent(self, sonarr, monkeypatch):
        self._wire(sonarr, monkeypatch, imports=[self._import()], grabs=[self._grab()])
        monkeypatch.setattr(sonarr, '_get', lambda path, params=None, **kw: None)
        assert self._find(sonarr) is None

    def test_misfiled_report_reads_older_import_pages(self, sonarr, monkeypatch):
        import utils.arr_client as ac
        monkeypatch.setattr(ac, '_IMPORT_HISTORY_PAGE_SIZE', 1)
        pages = {1: [self._import(rec_id=1, download_id='other', folder='Other')],
                 2: [self._import(rec_id=2)]}
        calls = self._wire(sonarr, monkeypatch, grabs=[self._grab()])
        real_get = sonarr._get
        monkeypatch.setattr(sonarr, '_get', lambda path, params=None, **kw: (
            {'records': pages.get(params['page'], [])}
            if path == '/api/v3/history' and params.get('eventType') == 3
            else real_get(path, params, **kw)))
        assert len(self._find(sonarr)) == 1

    def test_attempt_counts_expire(self, monkeypatch):
        import utils.arr_client as ac
        ac._redirect_failed_attempt('sonarr', 'gone')
        n, t = ac._redirect_attempts[('sonarr', 'gone')]
        ac._redirect_attempts[('sonarr', 'gone')] = (n, t - ac._REDIRECT_MEMO_TTL - 1)
        ac._memo_has('redirect', 'sonarr', 'x')
        assert ac._redirect_attempts == {}


class TestOverseerrWriteback:
    """Status-writeback additions: list requests, mark media available,
    decline a request."""

    @patch('urllib.request.urlopen')
    def test_list_requests_params_and_results(self, mock_urlopen, overseerr):
        mock_urlopen.return_value = _mock_urlopen({
            'pageInfo': {'pages': 1, 'results': 1},
            'results': [{'id': 9, 'type': 'movie',
                         'media': {'id': 5, 'tmdbId': 27205, 'status': 3}}],
        })
        out = overseerr.list_requests(take=100, skip=0, filter='approved')
        assert out['results'][0]['media']['tmdbId'] == 27205
        url = mock_urlopen.call_args[0][0].full_url
        assert '/api/v1/request?' in url
        assert 'take=100' in url and 'skip=0' in url and 'filter=approved' in url

    @patch('urllib.request.urlopen')
    def test_mark_media_available_posts_expected_body(self, mock_urlopen, overseerr):
        mock_urlopen.return_value = _mock_urlopen({'id': 5, 'status': 5})
        assert overseerr.mark_media_available(5) is True
        req = mock_urlopen.call_args[0][0]
        assert req.full_url.endswith('/api/v1/media/5/available')
        import json as _json
        assert _json.loads(req.data.decode()) == {'is4k': False}

    @patch('urllib.request.urlopen')
    def test_mark_media_available_failure_returns_false(self, mock_urlopen, overseerr):
        import urllib.error
        mock_urlopen.side_effect = urllib.error.URLError('down')
        assert overseerr.mark_media_available(5) is False

    @patch('urllib.request.urlopen')
    def test_decline_request_posts_status_path(self, mock_urlopen, overseerr):
        mock_urlopen.return_value = _mock_urlopen({'id': 9, 'status': 3})
        assert overseerr.decline_request(9) is True
        req = mock_urlopen.call_args[0][0]
        assert req.full_url.endswith('/api/v1/request/9/decline')

    @patch('urllib.request.urlopen')
    def test_decline_request_rejects_junk_id(self, mock_urlopen, overseerr):
        """IDs are interpolated into the URL path — only ints allowed."""
        assert overseerr.decline_request('9; rm -rf') is False
        assert overseerr.mark_media_available(None) is False
        assert mock_urlopen.call_count == 0


class TestFolderMoves:
    """Sonarr/Radarr parity: folder renames go through the arr's own editor."""

    @patch('urllib.request.urlopen')
    def test_move_movies_puts_editor_body(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen({})
        radarr.move_movies([5], '/data/media/movies')
        req = mock_urlopen.call_args[0][0]
        assert req.get_method() == 'PUT' and req.full_url.endswith('/api/v3/movie/editor')
        assert json.loads(req.data) == {'movieIds': [5], 'rootFolderPath': '/data/media/movies',
                                        'moveFiles': True}

    @patch('urllib.request.urlopen')
    def test_move_series_puts_editor_body(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen({})
        sonarr.move_series([7], '/data/media/tv')
        req = mock_urlopen.call_args[0][0]
        assert req.get_method() == 'PUT' and req.full_url.endswith('/api/v3/series/editor')
        assert json.loads(req.data) == {'seriesIds': [7], 'rootFolderPath': '/data/media/tv',
                                        'moveFiles': True}

    @patch('urllib.request.urlopen')
    def test_set_movie_path_moves_files(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen({})
        radarr.set_movie_path({'id': 5, 'path': '/m/Old'}, '/m/New (1974)')
        req = mock_urlopen.call_args[0][0]
        assert req.full_url.endswith('/api/v3/movie/5?moveFiles=true')
        assert json.loads(req.data)['path'] == '/m/New (1974)'

    @patch('urllib.request.urlopen')
    def test_set_series_path_moves_files(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen({})
        sonarr.set_series_path({'id': 7, 'path': '/t/Old'}, '/t/New (2020)')
        req = mock_urlopen.call_args[0][0]
        assert req.full_url.endswith('/api/v3/series/7?moveFiles=true')
        assert json.loads(req.data)['path'] == '/t/New (2020)'


class TestQueuedItems:
    """What Sonarr/Radarr are about to import — the library scan leaves those
    to them instead of linking a second copy."""

    def _details(self, client, monkeypatch, records):
        calls = []

        def get(path, params=None, timeout=None, strict=False):
            calls.append((path, dict(params or {}), strict))
            return records
        monkeypatch.setattr(client, '_get', get)
        return calls

    def _ago(self, seconds):
        t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)
        return t.strftime('%Y-%m-%dT%H:%M:%SZ')

    def test_radarr_queued_movie_ids_from_the_whole_queue(self, radarr, monkeypatch):
        calls = self._details(radarr, monkeypatch, [{'movieId': 1}, {'movieId': 2},
                                                    {'title': 'unknown item'}])
        assert radarr.queued_movie_ids() == {1, 2}
        assert calls == [('/api/v3/queue/details', {}, True)]

    def test_sonarr_queued_episodes_by_series_season_episode(self, sonarr, monkeypatch):
        calls = self._details(sonarr, monkeypatch, [
            {'seriesId': 7, 'episode': {'seasonNumber': 1, 'episodeNumber': 2}},
            {'seriesId': 7, 'episode': {'seasonNumber': 1, 'episodeNumber': 3}},
            {'seriesId': 7, 'episode': None},
            {'seriesId': 8},
        ])
        assert sonarr.queued_episodes() == {(7, 1, 2), (7, 1, 3)}
        assert calls[0][0] == '/api/v3/queue/details'
        assert calls[0][1].get('includeEpisode') == 'true'

    def test_queue_without_an_answer_raises(self, radarr, monkeypatch):
        from utils.arr_client import ArrUnavailable
        monkeypatch.setattr(radarr, '_get', lambda *a, **k: None)
        with pytest.raises(ArrUnavailable):
            radarr.queued_movie_ids()

    @pytest.mark.parametrize('kind', ['sonarr', 'radarr'])
    def test_only_downloads_on_their_way_in_count(self, kind, sonarr, radarr, monkeypatch):
        """A blocked, failed or failing import may never finish — counting it
        would keep the title unlinked forever."""
        client = sonarr if kind == 'sonarr' else radarr
        rows = [
            ('completed', 'importPending', 'ok', 60, True),
            ('downloading', 'downloading', 'ok', 60, True),
            ('delay', None, None, 60, True),
            ('completed', 'importBlocked', 'warning', 60, False),
            ('failed', 'failedPending', 'error', 60, False),
            ('downloadClientUnavailable', 'downloading', 'ok', 60, False),
            ('completed', 'importPending', 'error', 60, False),     # failing import
            ('completed', 'importPending', 'warning', 60, True),    # may just be slow...
            ('completed', 'importPending', 'warning', 7200, False),  # ...not for hours
            ('paused', 'downloading', 'ok', 7200, False),           # stalled
            ('queued', 'downloading', 'ok', 60, True),
        ]
        records = []
        for i, (status, state, health, age, _want) in enumerate(rows):
            rec = {'status': status, 'trackedDownloadState': state,
                   'trackedDownloadStatus': health, 'added': self._ago(age)}
            if kind == 'sonarr':
                rec.update(seriesId=1, episode={'seasonNumber': 1, 'episodeNumber': i})
            else:
                rec['movieId'] = i
            records.append(rec)
        self._details(client, monkeypatch, records)
        got = client.queued_episodes() if kind == 'sonarr' else client.queued_movie_ids()
        want = {i for i, r in enumerate(rows) if r[4]}
        assert {k[2] for k in got} == want if kind == 'sonarr' else got == want

    def test_warning_without_a_known_age_does_not_count(self, radarr, monkeypatch):
        self._details(radarr, monkeypatch, [
            {'movieId': 1, 'status': 'completed', 'trackedDownloadState': 'importPending',
             'trackedDownloadStatus': 'warning'}])
        assert radarr.queued_movie_ids() == set()


class TestRecentGrabIds:
    """Media ids grabbed since a time — including grabs with no torrent hash
    (usenet, an indexer that gives none), which the hash-keyed lookup drops."""

    @pytest.fixture(params=['sonarr', 'radarr'])
    def client(self, request, sonarr, radarr):
        return sonarr if request.param == 'sonarr' else radarr

    @patch('urllib.request.urlopen')
    def test_ids_include_grabs_without_a_hash(self, mock_urlopen, client):
        key = client._MEDIA_ID_KEY
        mock_urlopen.return_value = _mock_urlopen({'records': [
            {'eventType': 'grabbed', key: 1, 'date': '2099-01-01T00:00:00Z',
             'data': {'torrentInfoHash': 'ABC'}},
            {'eventType': 'grabbed', key: 2, 'date': '2099-01-01T00:00:00Z', 'data': {}},
        ]})
        assert client.recent_grab_ids(0) == {1, 2}

    @patch('urllib.request.urlopen')
    def test_unreadable_history_is_none(self, mock_urlopen, client):
        mock_urlopen.return_value = _mock_urlopen(['not', 'a', 'dict'])
        assert client.recent_grab_ids(0) is None


class TestSearchingIds:
    """Series/movie ids with an arr search queued or running."""

    @patch('urllib.request.urlopen')
    def test_radarr_movie_search_ids(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen([
            {'name': 'MoviesSearch', 'status': 'started', 'body': {'movieIds': [760]}},
            {'name': 'MoviesSearch', 'status': 'completed', 'body': {'movieIds': [5]}},
            {'name': 'RssSync', 'status': 'queued', 'body': {}},
        ])
        assert radarr.searching_ids() == {760}

    @patch('urllib.request.urlopen')
    def test_sonarr_series_season_episode_search_ids(self, mock_urlopen, sonarr):
        mock_urlopen.return_value = _mock_urlopen([
            {'name': 'SeriesSearch', 'status': 'queued', 'body': {'seriesId': 9}},
            {'name': 'SeasonSearch', 'status': 'started', 'body': {'seriesId': 4}},
            {'name': 'MissingEpisodeSearch', 'status': 'queued', 'body': {'seriesId': 6}},
            {'name': 'RefreshSeries', 'status': 'started', 'body': {'seriesId': 8}},
            {'name': 'EpisodeSearch', 'status': 'started', 'body': {'episodeIds': [1]}},
            {'name': 'SeriesSearch', 'status': 'completed', 'body': {'seriesId': 3}},
        ])
        assert sonarr.searching_ids() == {9, 4, 6}

    @patch('urllib.request.urlopen')
    def test_unreadable_is_none(self, mock_urlopen, radarr):
        mock_urlopen.return_value = _mock_urlopen({'error': 'x'})
        assert radarr.searching_ids() is None


class TestLanguageReaders:
    """Wanted recovery's language rule reads the arr's custom formats and
    language list (Sonarr and Radarr alike)."""

    @pytest.mark.parametrize('cls', ['SonarrClient', 'RadarrClient'])
    def test_custom_formats_and_languages_are_read_and_cached(self, cls):
        import utils.arr_client as ac
        client = getattr(ac, cls)('http://arr', 'key')
        calls = []

        def fake_get(path, **k):
            calls.append(path)
            return [{'id': 1, 'name': 'x'}]
        client._get = fake_get
        assert client.get_custom_formats() == [{'id': 1, 'name': 'x'}]
        assert client.get_languages() == [{'id': 1, 'name': 'x'}]
        client.get_custom_formats(); client.get_languages()
        assert calls == ['/api/v3/customformat', '/api/v3/language']

    def test_unreadable_is_none_and_not_cached(self):
        import utils.arr_client as ac
        client = ac.RadarrClient('http://arr', 'key')
        answers = [None, [{'id': 1}]]
        client._get = lambda path, **k: answers.pop(0)
        assert client.get_custom_formats() is None
        assert client.get_custom_formats() == [{'id': 1}]


class TestClearUnavailableQueueItems:
    """`_clear_unavailable_queue_items` compares the arr's naive-UTC `added`
    with "now": the clock read must be UTC (not local time) and must not use
    the deprecated ``datetime.utcnow``."""

    @staticmethod
    def _added(seconds_ago):
        import datetime as _dt
        t = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=seconds_ago)
        return t.strftime('%Y-%m-%dT%H:%M:%SZ')

    @pytest.mark.parametrize('kind', ['sonarr', 'radarr'])
    def test_fresh_item_kept_old_item_removed(self, kind, sonarr, radarr, monkeypatch):
        import warnings
        client = sonarr if kind == 'sonarr' else radarr
        key = 'seriesId' if kind == 'sonarr' else 'movieId'
        records = [
            {'id': 1, 'status': 'downloadClientUnavailable', key: 7, 'added': self._added(30), 'title': 'fresh'},
            {'id': 2, 'status': 'downloadClientUnavailable', key: 7, 'added': self._added(600), 'title': 'old'},
            {'id': 3, 'status': 'downloadClientUnavailable', key: 8, 'added': self._added(600), 'title': 'other title'},
            {'id': 4, 'status': 'downloading', key: 7, 'added': self._added(600), 'title': 'healthy'},
        ]
        deleted = []
        monkeypatch.setattr(client, '_get', lambda *a, **k: {'records': records})
        monkeypatch.setattr(client, '_delete', lambda path, params=None: deleted.append(path) or {})
        with warnings.catch_warnings():
            warnings.simplefilter('error', DeprecationWarning)
            client._clear_unavailable_queue_items(7)
        assert deleted == ['/api/v3/queue/2']



def test_every_ensure_and_search_caller_says_why():
    """Every production call names its cause, so its search event can say
    why it ran (prod: 142 of 145 search events in 30 days had none)."""
    import ast
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    missing = []
    for path in list((root / 'utils').glob('*.py')) + list(root.glob('*.py')):
        if path.name == 'arr_client.py':
            continue
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ('ensure_and_search', 'search_episodes', 'search_movie')
                    and not any(k.arg == 'cause' for k in node.keywords)):
                missing.append(f'{path.name}:{node.lineno}')
    assert not missing, f'arr searches without cause=: {missing}'


@pytest.mark.parametrize('cause, counted', [
    ('gap_fill_search', True), ('incomplete_release_research', True),
    ('user_triggered_search', False),
])
def test_repeating_search_causes_carry_a_retry_count(cause, counted, monkeypatch):
    """Gap-fill re-searches the same targets every scan: its events say
    which retry they are ("retry #N"); a user's click doesn't."""
    from utils import retry_counter, history
    from utils.arr_client import SonarrClient
    retry_counter.reset_all()
    events = []
    monkeypatch.setattr(history, 'log_event', lambda *a, **kw: events.append(kw.get('meta')))
    client = SonarrClient.__new__(SonarrClient)
    monkeypatch.setattr(client, '_post', lambda path, body: {'id': 7}, raising=False)
    for _ in range(2):
        client.search_episodes([101, 102], media_title='Lucky Hank', cause=cause)
    retry_counter.reset_all()
    assert [m.get('cycle_n') for m in events] == ([1, 2] if counted else [None, None])
