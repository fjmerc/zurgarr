"""Tests for utils/search.py — Torrentio search and debrid add."""

import http.client
import json
import os
import urllib.error
import sys
import time
import pytest
from unittest.mock import patch, MagicMock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from utils.search import (
    parse_quality,
    _parse_size_bytes,
    _parse_seeds,
    _parse_size_from_title,
    _parse_source,
    search_torrentio, search_torrents, SearchUnavailable,
    search_torrents,
    add_to_debrid,
    check_debrid_cache,
    _TORBOX_MAX_PROBES,
    _existing_hashes,
    remember_added_hash,
    invalidate_existing_hashes_cache,
    list_configured_services,
    is_service_configured,
    _cache_probe_service,
)


@pytest.fixture(autouse=True)
def _reset_search_env_and_cache(monkeypatch):
    """Each test starts with gates at their default values and the dedup
    cache empty so cross-test pollution (e.g. a previous test priming the
    cache with ``remember_added_hash``) cannot leak into the next."""
    monkeypatch.delenv('SEARCH_DEDUP_ENABLED', raising=False)
    monkeypatch.delenv('SEARCH_REQUIRE_CACHED', raising=False)
    invalidate_existing_hashes_cache()
    yield
    invalidate_existing_hashes_cache()


# ---------------------------------------------------------------------------
# Torrentio response parsing
# ---------------------------------------------------------------------------

SAMPLE_TORRENTIO_RESPONSE = {
    'streams': [
        {
            'name': 'Torrentio\n4k',
            'title': 'Movie.Name.2024.2160p.WEB-DL.DDP5.1.Atmos.DV.x265-GROUP\n'
                     '👤 250 💾 8.5 GB ⚙️ TorrentGalaxy',
            'infoHash': 'a' * 40,
        },
        {
            'name': 'Torrentio\n1080p',
            'title': 'Movie.Name.2024.1080p.BluRay.x264-OTHER\n'
                     '👤 120 💾 4.2 GB ⚙️ RARBG',
            'infoHash': 'b' * 40,
        },
        {
            'name': 'Torrentio\n720p',
            'title': 'Movie.Name.2024.720p.WEBRip.x264\n'
                     '👤 30 💾 1.8 GB ⚙️ 1337x',
            'infoHash': 'c' * 40,
        },
        {
            'name': 'Torrentio',
            'title': 'Movie.Name.2024.HDTV\n👤 5 💾 700 MB',
            'infoHash': 'd' * 40,
        },
    ]
}


class TestParseQuality:

    def test_2160p(self):
        q = parse_quality('Movie.2024.2160p.WEB-DL')
        assert q['label'] == '2160p'
        assert q['score'] == 4

    def test_4k(self):
        q = parse_quality('Movie.2024.4K.HDR')
        assert q['label'] == '2160p'
        assert q['score'] == 4

    def test_1080p(self):
        q = parse_quality('Movie.2024.1080p.BluRay')
        assert q['label'] == '1080p'
        assert q['score'] == 3

    def test_720p(self):
        q = parse_quality('Movie.2024.720p.WEBRip')
        assert q['label'] == '720p'
        assert q['score'] == 2

    def test_480p(self):
        q = parse_quality('Movie.2024.480p.DVDRip')
        assert q['label'] == '480p'
        assert q['score'] == 1

    def test_unknown(self):
        q = parse_quality('Movie.2024.HDTV')
        assert q['label'] == 'Unknown'
        assert q['score'] == 0

    def test_case_insensitive(self):
        q = parse_quality('movie.2024.UHD.remux')
        assert q['label'] == '2160p'


class TestParseSizeBytes:

    def test_gb(self):
        assert _parse_size_bytes('4.2 GB') == int(4.2 * 1024**3)

    def test_mb(self):
        assert _parse_size_bytes('700 MB') == int(700 * 1024**2)

    def test_tb(self):
        assert _parse_size_bytes('1.5 TB') == int(1.5 * 1024**4)

    def test_empty(self):
        assert _parse_size_bytes('') == 0

    def test_no_match(self):
        assert _parse_size_bytes('no size here') == 0


class TestParseSeeds:

    def test_emoji_format(self):
        assert _parse_seeds('👤 250 💾 8 GB') == 250

    def test_zero(self):
        assert _parse_seeds('no seeders listed') == 0


class TestParseSizeFromTitle:

    def test_emoji_format(self):
        assert _parse_size_from_title('👤 250 💾 8.5 GB ⚙️ Source') == '8.5 GB'

    def test_plain_format(self):
        assert _parse_size_from_title('Size: 4.2 GB') == '4.2 GB'


class TestParseSource:

    def test_emoji_format(self):
        assert _parse_source('👤 250 💾 8.5 GB ⚙️ TorrentGalaxy') == 'TorrentGalaxy'

    def test_no_source(self):
        assert _parse_source('no source info') == ''


class TestSearchTorrentio:

    @patch('utils.search._urllib_get')
    def test_parse_torrentio_response(self, mock_get, monkeypatch):
        """Mock Torrentio response JSON, verify parsed results."""
        monkeypatch.setenv('TORRENTIO_URL', 'https://torrentio.strem.fun')
        mock_get.return_value = SAMPLE_TORRENTIO_RESPONSE

        results = search_torrentio('tt1234567', media_type='movie')

        assert len(results) == 4
        assert results[0]['info_hash'] == 'a' * 40
        assert results[0]['quality']['label'] == '2160p'
        assert results[0]['quality']['score'] == 4
        assert results[0]['seeds'] == 250
        assert results[0]['size_bytes'] == int(8.5 * 1024**3)
        assert results[0]['source_name'] == 'TorrentGalaxy'

        assert results[1]['quality']['label'] == '1080p'
        assert results[2]['quality']['label'] == '720p'
        assert results[3]['quality']['label'] == 'Unknown'

    @patch('utils.search._urllib_get')
    def test_series_url_format(self, mock_get, monkeypatch):
        """Series search should include season:episode in URL."""
        monkeypatch.setenv('TORRENTIO_URL', 'https://torrentio.strem.fun')
        mock_get.return_value = {'streams': []}

        search_torrentio('tt1234567', media_type='series', season=2, episode=5)

        call_url = mock_get.call_args[0][0]
        assert '/stream/series/tt1234567:2:5.json' in call_url

    @patch('utils.search._urllib_get')
    def test_deduplication(self, mock_get, monkeypatch):
        """Duplicate info hashes should be filtered."""
        monkeypatch.setenv('TORRENTIO_URL', 'https://torrentio.strem.fun')
        mock_get.return_value = {
            'streams': [
                {'infoHash': 'a' * 40, 'title': 'First', 'name': 'T'},
                {'infoHash': 'a' * 40, 'title': 'Duplicate', 'name': 'T'},
            ]
        }
        results = search_torrentio('tt1234567')
        assert len(results) == 1

    def test_no_url_configured(self, monkeypatch):
        """Should return empty list if TORRENTIO_URL not set."""
        monkeypatch.delenv('TORRENTIO_URL', raising=False)
        results = search_torrentio('tt1234567')
        assert results == []

    def test_invalid_imdb_id(self, monkeypatch):
        """Should return empty list for invalid IMDb IDs."""
        monkeypatch.setenv('TORRENTIO_URL', 'https://torrentio.strem.fun')
        assert search_torrentio('') == []
        assert search_torrentio('invalid') == []
        assert search_torrentio('tt') == []
        assert search_torrentio('tt../../admin') == []
        assert search_torrentio('tt12345') == []  # too short

    @patch('utils.search._urllib_get')
    def test_empty_streams(self, mock_get, monkeypatch):
        """Should handle empty response gracefully."""
        monkeypatch.setenv('TORRENTIO_URL', 'https://torrentio.strem.fun')
        mock_get.return_value = {'streams': []}
        assert search_torrentio('tt1234567') == []

    @patch('utils.search._urllib_get')
    def test_api_error(self, mock_get, monkeypatch):
        """Should return empty list on API error."""
        monkeypatch.setenv('TORRENTIO_URL', 'https://torrentio.strem.fun')
        mock_get.return_value = None
        assert search_torrentio('tt1234567') == []


class TestIsPrereleaseSource:
    """Cinema captures and pre-release sources (CAM/TS/TC/screener) must
    be recognisable from the release name — the Wanted recovery and the
    compromise path add straight to a debrid, so no arr quality profile
    filters them (prod 2026-10-25: a 360p camrip reached Plex)."""

    @pytest.mark.parametrize('title', [
        'You.Can.See.Everything.2026.CAM.EN-OnlyFlix',
        'You.Can.See.Everything.2026.camrip.360',
        'You.Can.See.Everything.2026.CAM.1080p.EN-OnlyFlix',
        'Movie 2026 HDCAM x264-GRP',
        'Movie.2026.NEWCAM.x264',
        'Movie.2026.HDTS.1080p',
        'Movie.2026.1080p.HD-TS.x264',
        'Movie (2026) TS 720p',
        'Movie.2026.TELESYNC.XviD',
        'Movie 2026 TC 720p',
        'Movie.2026.HDTC.x264',
        'Movie.2026.TELECINE',
        'Movie.2026.DVDScr.XviD',
        'Movie.2026.SCREENER.x264',
        'Movie (2026) [CAM-Rip]',
        # no year: the tag sits before the resolution
        'You.Can.See.Everything.CAM.1080p.EN',
        'You Can See Everything HDCAM 720p x264',
        # -Rip / prefixed / spelled-out variants
        'Movie.2024.HDTSRip', 'Movie.2024.TSRip', 'Movie.2024.HDTCRip',
        'Movie.2024.TCRip', 'Movie.2024.DVDScrRip', 'Movie.2024.DVDScreener',
        'Movie.2024.WEBScreener', 'Movie.2024.HQCAM.x264', 'Movie.2024.HQCAMRip',
        'Movie.2024.NEWHDCAM', 'Movie.2024.PreDVD.x264', 'Movie.2024.Pre-DVDRip',
        'Movie.2024.PDVDRip', 'Movie.2024.TELE-SYNC', 'Movie.2024.HDTELESYNC',
        'Movie (2024) Hindi 1080p HQ S-Print x264', 'Movie.2024.WORKPRINT',
    ])
    def test_prerelease(self, title):
        from utils.search import is_prerelease_source
        assert is_prerelease_source(title)

    @pytest.mark.parametrize('title', [
        'Cam.2018.1080p.WEB-DL.x264',                 # the film "Cam"
        'Camera.Shy.2020.1080p.BluRay.x264',
        'The.Cam.Kid.2021.1080p.WEB',
        'Movie.2026.1080p.WEB-DL.DTS-HD.MA.5.1.x264',  # DTS, not TS
        'Scream.2022.1080p.BluRay',
        'Movie.2026.2160p.UHD.BluRay.x265-SCREAM',
        'Show.S01E01.1080p.WEB.H264-NTb',
        'Tsunami.2026.1080p.WEB',
        # episode names after SxxEyy aren't release tags
        'Show.S01E05.Nanny.Cam.1080p.WEB.h264-GRP',
        'Show.S02E03.The.Cam.720p.HDTV.x264',
        'Show.S03E04.TC.1080p.WEB',
        '1923 S02E03 Ts and Cs 1080p WEB-DL',
        # bare ts/tc next to a real source: container, subs or group tags
        'Movie.2024.1080p.WEB-DL.x264.ts',
        'Spy x Family S01E01 1080p WEB [TC]',
        'Movie.2024.1080p.BluRay.x264 - TC',
        # no year at all
        'The.Cam.Kid.WEB-DL', 'Cam Girl WEB-DL x264',
        '',
        None,
        42,            # a malformed result field must not raise
    ])
    def test_not_prerelease(self, title):
        from utils.search import is_prerelease_source
        assert not is_prerelease_source(title)


class TestAddToTbFailureKind:
    """A TorBox create that never got an answer (timeout, network, 5xx,
    408/429, cut-off reply) is flagged transient; a real rejection (4xx,
    e.g. the cooldown's 400 DOWNLOAD_SERVER_ERROR) is not."""

    @pytest.mark.parametrize('failure,transient', [
        (TimeoutError('timed out'), True),
        (urllib.error.URLError('Connection refused'), True),
        (http.client.IncompleteRead(b''), True),
        (urllib.error.HTTPError('https://t', 503, 'Unavailable', {}, None), True),
        (urllib.error.HTTPError('https://t', 429, 'Too Many', {}, None), True),
        (urllib.error.HTTPError('https://t', 400, 'Bad Request', {}, None), False),
    ])
    @patch('urllib.request.urlopen')
    def test_failure_kind(self, mock_urlopen, failure, transient):
        from utils.search import _add_to_tb
        mock_urlopen.side_effect = failure
        result = _add_to_tb('magnet:?xt=urn:btih:' + 'a' * 40, 'key')
        assert result['success'] is False
        assert bool(result.get('transient')) is transient

    @patch('urllib.request.urlopen')
    def test_rejection_body_is_not_transient(self, mock_urlopen):
        from utils.search import _add_to_tb
        mock_urlopen.return_value = _mock_urlopen_response(
            {'success': False, 'error': 'DOWNLOAD_SERVER_ERROR', 'detail': 'nope'})
        result = _add_to_tb('magnet:?xt=urn:btih:' + 'a' * 40, 'key')
        assert result['success'] is False and not result.get('transient')


class TestSearchTorrentioStrict:
    """strict=True (the quality-compromise path): Torrentio not answering
    raises SearchUnavailable instead of looking like "no torrents"."""

    @pytest.fixture(autouse=True)
    def _url(self, monkeypatch):
        monkeypatch.setenv('TORRENTIO_URL', 'https://torrentio.strem.fun')

    @pytest.mark.parametrize('failure', [
        urllib.error.URLError('Connection refused'),
        urllib.error.HTTPError('https://t', 503, 'Unavailable', {}, None),
        urllib.error.HTTPError('https://t', 429, 'Too Many Requests', {}, None),
        TimeoutError('timed out'),
        http.client.IncompleteRead(b''),
    ])
    @patch('urllib.request.urlopen')
    def test_strict_raises_when_unreachable(self, mock_urlopen, failure):
        mock_urlopen.side_effect = failure
        with pytest.raises(SearchUnavailable):
            search_torrentio('tt1234567', strict=True)
        with pytest.raises(SearchUnavailable):
            search_torrents('tt1234567', strict=True)

    @patch('urllib.request.urlopen')
    def test_strict_client_error_is_an_answer(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.HTTPError(
            'https://t', 404, 'Not Found', {}, None)
        assert search_torrentio('tt1234567', strict=True) == []

    @patch('urllib.request.urlopen')
    def test_default_swallows_cut_off_response(self, mock_urlopen):
        # Was uncaught: IncompleteRead isn't an OSError.
        mock_urlopen.side_effect = http.client.IncompleteRead(b'')
        assert search_torrentio('tt1234567') == []

    @patch('urllib.request.urlopen')
    def test_strict_null_body_raises(self, mock_urlopen):
        mock_urlopen.return_value.__enter__.return_value.read.return_value = b'null'
        with pytest.raises(SearchUnavailable):
            search_torrentio('tt1234567', strict=True)

    @patch('utils.search._urllib_get')
    def test_null_streams_is_no_torrents(self, mock_get):
        mock_get.return_value = {'streams': None}
        assert search_torrentio('tt1234567', strict=True) == []

    @pytest.mark.parametrize('body', [[], 0, '', ['x']])
    @patch('utils.search._urllib_get')
    def test_strict_non_object_body_raises(self, mock_get, body):
        mock_get.return_value = body
        with pytest.raises(SearchUnavailable):
            search_torrentio('tt1234567', strict=True)
        assert search_torrentio('tt1234567') == []

    @pytest.mark.parametrize('not_probed', [True, False])
    @patch('utils.search.check_debrid_cache')
    @patch('utils.search.search_torrentio')
    def test_strict_cache_raises_when_torbox_not_asked(self, mock_tio, mock_cache,
                                                       not_probed):
        # TorBox throttle / breaker / HTTP failure: every verdict is "unknown"
        # without TorBox having been asked — no answer, not "uncached".
        mock_tio.return_value = [{'info_hash': 'a' * 40, 'title': 'x', 'seeds': 5,
                                  'quality': {'label': '1080p', 'score': 3}}]

        def probe(hashes, service=None, api_key=None, _stats=None):
            if not_probed and _stats is not None:
                _stats['tb_not_probed'] = True
                _stats['tb_unavailable'] = True
            return {h: None for h in hashes}
        mock_cache.side_effect = probe
        if not_probed:
            with pytest.raises(SearchUnavailable):
                search_torrents('tt1234567', annotate_cache=True, strict_cache=True)
        else:
            assert search_torrents('tt1234567', annotate_cache=True, strict_cache=True)
        # default: unknowns pass through as before
        assert search_torrents('tt1234567', annotate_cache=True)[0]['cached'] is None

    @patch('utils.search._urllib_get')
    def test_strict_empty_answer_is_not_an_error(self, mock_get):
        mock_get.return_value = {'streams': []}
        assert search_torrentio('tt1234567', strict=True) == []


class TestSearchSortAndFilter:

    @patch('utils.search.search_torrentio')
    def test_blocklist_filtering(self, mock_search):
        """Verify blocked hashes are excluded from results."""
        mock_search.return_value = [
            {'info_hash': 'a' * 40, 'title': 'R1', 'seeds': 100,
             'quality': {'label': '1080p', 'score': 3}, 'size_bytes': 1000, 'source_name': 'S'},
            {'info_hash': 'b' * 40, 'title': 'R2', 'seeds': 50,
             'quality': {'label': '720p', 'score': 2}, 'size_bytes': 500, 'source_name': 'S'},
        ]

        with patch('utils.blocklist.is_blocked', side_effect=lambda h: h == 'a' * 40):
            results = search_torrents('tt1234567')

        hashes = [r['info_hash'] for r in results]
        assert 'a' * 40 not in hashes
        assert 'b' * 40 in hashes

    @patch('utils.search.search_torrentio')
    def test_sort_order(self, mock_search):
        """Verify sort: quality desc, then seeds desc."""
        mock_search.return_value = [
            {'info_hash': 'a' * 40, 'title': 'R1', 'seeds': 10,
             'quality': {'label': '720p', 'score': 2}, 'size_bytes': 500, 'source_name': 'S'},
            {'info_hash': 'b' * 40, 'title': 'R2', 'seeds': 200,
             'quality': {'label': '1080p', 'score': 3}, 'size_bytes': 1000, 'source_name': 'S'},
            {'info_hash': 'c' * 40, 'title': 'R3', 'seeds': 50,
             'quality': {'label': '2160p', 'score': 4}, 'size_bytes': 2000, 'source_name': 'S'},
        ]

        results = search_torrents('tt1234567')

        # Sorted by quality desc: c (2160p) > b (1080p) > a (720p)
        assert results[0]['info_hash'] == 'c' * 40
        assert results[1]['info_hash'] == 'b' * 40
        assert results[2]['info_hash'] == 'a' * 40


class TestAddToDebrid:

    @pytest.fixture(autouse=True)
    def _no_dead_copies(self, monkeypatch):
        """The dead-copy lookup lists the account; keep it offline."""
        monkeypatch.setattr('utils.search.dead_only_hashes', lambda *a, **kw: set())

    @pytest.fixture(autouse=True)
    def _stub_dedup_probe(self, monkeypatch):
        """Stub the debrid-account list call so the dedup gate never makes a
        real HTTP request.  Each test that needs to exercise dedup can still
        patch ``_existing_hashes`` directly."""
        monkeypatch.setattr('utils.search._existing_hashes',
                            lambda *a, **kw: set())

    @patch('utils.search._urllib_post')
    @patch('utils.search._get_debrid_service')
    def test_add_to_rd_success(self, mock_service, mock_post):
        """RD add should call addMagnet then selectFiles."""
        mock_service.return_value = ('realdebrid', 'test_key')
        mock_post.side_effect = [
            {'id': 'ABC123'},  # addMagnet response
            {},                # selectFiles response
        ]

        result = add_to_debrid('a' * 40, title='Test Movie')

        assert result['success'] is True
        assert result['torrent_id'] == 'ABC123'
        assert result['service'] == 'realdebrid'
        assert mock_post.call_count == 2

    @pytest.fixture
    def watched(self, monkeypatch):
        import utils.blackhole as bh
        calls = []
        monkeypatch.setattr(bh, 'watch_torbox_add',
                            lambda tid, title='', **k: calls.append((tid, title)) or True)
        return calls

    def test_torbox_add_tells_the_watch_whether_the_torrent_is_new(self, monkeypatch):
        """The watch may delete a fake (no-video) add from TorBox — only one
        the account-list check confirmed wasn't there before."""
        import utils.blackhole as bh
        seen, stamps = [], []
        t0 = time.time()
        monkeypatch.setattr(bh, 'watch_torbox_add',
                            lambda tid, title='', preexisting=True, added_at=None, **k:
                            seen.append(preexisting) or stamps.append(added_at) or True)
        monkeypatch.setattr('utils.search._add_to_tb', lambda magnet, key: {
            'success': True, 'torrent_id': '1', 'error': ''})
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: {'b' * 40})
        add_to_debrid('a' * 40, service='torbox', api_key='k')
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: None)  # unknown
        add_to_debrid('c' * 40, service='torbox', api_key='k')
        monkeypatch.setenv('SEARCH_DEDUP_ENABLED', 'false')                         # not checked
        add_to_debrid('d' * 40, service='torbox', api_key='k')
        assert seen == [False, True, True]
        assert all(t0 <= t <= time.time() for t in stamps)   # when each add began

    def test_torbox_add_tells_the_watch_what_it_was_for(self, monkeypatch):
        """A Wanted add says what it wants, so the watch can reject a delivery
        that isn't it; the search page's Add says nothing."""
        import utils.blackhole as bh
        seen = []
        monkeypatch.setattr(bh, 'watch_torbox_add',
                            lambda tid, title='', **k: seen.append(k.get('expect')) or True)
        monkeypatch.setattr('utils.search._add_to_tb', lambda magnet, key: {
            'success': True, 'torrent_id': '1', 'error': ''})
        add_to_debrid('a' * 40, service='torbox', api_key='k', expect={'kind': 'movie'})
        add_to_debrid('c' * 40, service='torbox', api_key='k')
        assert seen == [{'kind': 'movie'}, None]

    def test_rejected_hash_is_refused_with_its_reason(self, monkeypatch):
        import utils.search as search
        monkeypatch.setattr(search, '_rejected_hashes', {})
        search.remember_rejected_hash('torbox', 'a' * 40, 'not what was wanted: 3 films')
        search.remember_rejected_hash('torbox', 'b' * 40)
        r = add_to_debrid('a' * 40, service='torbox', api_key='k')
        assert r['success'] is False and r['error'] == 'Rejected earlier: not what was wanted: 3 films'
        r = add_to_debrid('b' * 40, service='torbox', api_key='k')
        assert r['error'] == 'Rejected earlier: no usable media files'

    def test_torbox_add_is_watched_until_it_reaches_the_mount(self, monkeypatch, watched):
        monkeypatch.setattr('utils.search._add_to_tb', lambda magnet, key: {
            'success': True, 'torrent_id': '130129458', 'error': ''})
        r = add_to_debrid('a' * 40, title='Red October', service='torbox', api_key='k')
        assert r['success'] is True
        assert watched == [('130129458', 'Red October')]

    def test_failed_or_duplicate_torbox_add_is_not_watched(self, monkeypatch, watched):
        monkeypatch.setattr('utils.search._add_to_tb', lambda magnet, key: {
            'success': False, 'torrent_id': '', 'error': 'boom'})
        add_to_debrid('a' * 40, service='torbox', api_key='k')
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: {'b' * 40})
        assert add_to_debrid('b' * 40, service='torbox', api_key='k')['duplicate'] is True
        assert watched == []

    def test_realdebrid_add_is_not_watched(self, monkeypatch, watched):
        monkeypatch.setattr('utils.search._add_to_rd', lambda magnet, key: {
            'success': True, 'torrent_id': 'R1', 'error': ''})
        add_to_debrid('a' * 40, service='realdebrid', api_key='k')
        assert watched == []

    def test_watch_failure_never_fails_the_add(self, monkeypatch):
        import utils.blackhole as bh
        def boom(*a, **k):
            raise RuntimeError('x')
        monkeypatch.setattr(bh, 'watch_torbox_add', boom)
        monkeypatch.setattr('utils.search._add_to_tb', lambda magnet, key: {
            'success': True, 'torrent_id': '1', 'error': ''})
        assert add_to_debrid('a' * 40, service='torbox', api_key='k')['success'] is True

    @patch('utils.search._get_debrid_service')
    def test_no_service_configured(self, mock_service):
        """Should fail gracefully when no debrid service configured."""
        mock_service.return_value = (None, None)
        result = add_to_debrid('a' * 40)
        assert result['success'] is False
        assert 'No debrid service' in result['error']

    def test_invalid_hash(self):
        """Should reject invalid info hashes."""
        result = add_to_debrid('invalid')
        assert result['success'] is False
        assert 'Invalid' in result['error']

    def test_empty_hash(self):
        """Should reject empty hashes."""
        result = add_to_debrid('')
        assert result['success'] is False

    @patch('utils.search._urllib_post')
    @patch('utils.search._get_debrid_service')
    def test_add_to_ad_success(self, mock_service, mock_post):
        """AD add should succeed with correct response."""
        mock_service.return_value = ('alldebrid', 'test_key')
        mock_post.return_value = {
            'status': 'success',
            'data': {'magnets': [{'id': 456}]},
        }

        result = add_to_debrid('b' * 40)
        assert result['success'] is True
        assert result['torrent_id'] == '456'
        assert result['service'] == 'alldebrid'

    @patch('utils.search._urllib_post')
    @patch('utils.search._get_debrid_service')
    def test_add_to_tb_success(self, mock_service, mock_post):
        """TorBox add should succeed with correct response."""
        mock_service.return_value = ('torbox', 'test_key')
        mock_post.return_value = {
            'success': True,
            'data': {'torrent_id': 789},
        }

        result = add_to_debrid('c' * 40)
        assert result['success'] is True
        assert result['torrent_id'] == '789'
        assert result['service'] == 'torbox'

    @patch('utils.search._urllib_post')
    @patch('utils.search._get_debrid_service')
    def test_add_failure_returns_error(self, mock_service, mock_post):
        """Should return error dict on API failure."""
        mock_service.return_value = ('realdebrid', 'test_key')
        mock_post.return_value = None  # API error

        result = add_to_debrid('a' * 40, title='Test')
        assert result['success'] is False
        assert result['error'] != ''

    @patch('utils.search._add_to_tb')
    @patch('utils.search._add_to_rd')
    @patch('utils.search._get_debrid_service')
    def test_explicit_service_overrides_autodetect(self, mock_service, mock_rd, mock_tb):
        """Passing service= explicitly must bypass the RD-first auto-detect."""
        mock_service.return_value = ('realdebrid', 'rd_key')  # would pick RD
        mock_tb.return_value = {'success': True, 'torrent_id': '789'}

        result = add_to_debrid('c' * 40, service='torbox', api_key='tb_key')

        assert result['success'] is True
        assert result['service'] == 'torbox'
        mock_tb.assert_called_once()
        mock_rd.assert_not_called()
        assert mock_tb.call_args[0][1] == 'tb_key'  # key threaded through

    @patch('utils.search._resolve_service_key')
    @patch('utils.search._add_to_tb')
    @patch('utils.search._get_debrid_service')
    def test_explicit_service_resolves_key_when_omitted(self, mock_service, mock_tb, mock_resolve):
        """service= without api_key= resolves the key for that service."""
        mock_service.return_value = ('realdebrid', 'rd_key')
        mock_resolve.return_value = 'resolved_tb_key'
        mock_tb.return_value = {'success': True, 'torrent_id': '1'}

        result = add_to_debrid('c' * 40, service='torbox')

        assert result['success'] is True
        mock_resolve.assert_called_once_with('torbox')
        assert mock_tb.call_args[0][1] == 'resolved_tb_key'

    @patch('utils.search._resolve_service_key')
    @patch('utils.search._get_debrid_service')
    def test_explicit_service_without_resolvable_key_fails(self, mock_service, mock_resolve):
        """service= whose key can't be resolved fails cleanly, no add attempted."""
        mock_service.return_value = ('realdebrid', 'rd_key')
        mock_resolve.return_value = None
        result = add_to_debrid('c' * 40, service='torbox')
        assert result['success'] is False
        assert 'No debrid service' in result['error']

    @patch('utils.history.log_event')
    @patch('utils.search._add_to_tb')
    @patch('utils.search._get_debrid_service')
    def test_cause_and_source_threaded_to_history(self, mock_service, mock_tb, mock_log):
        """cause/source overrides land in the emitted history event."""
        mock_service.return_value = ('torbox', 'k')
        mock_tb.return_value = {'success': True, 'torrent_id': '5'}

        add_to_debrid('d' * 40, service='torbox', api_key='k',
                      cause='wanted_tb_recovered', source='library')

        assert mock_log.called
        _, kwargs = mock_log.call_args
        assert kwargs['source'] == 'library'
        assert kwargs['meta']['cause'] == 'wanted_tb_recovered'


# ---------------------------------------------------------------------------
# Debrid cache probe (plan 33 Phase 3)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _tb_probe_state_isolation():
    """Module-wide: the TB probe verdict cache / breaker / rate window
    are module-level state in utils.search — leaked verdicts would let
    one test's probe result satisfy another test from cache."""
    import utils.search as search_mod
    reset = getattr(search_mod, '_reset_tb_probe_state', lambda: None)
    reset()
    yield
    reset()


def _mock_urlopen_response(payload):
    """Build a context-manager mock that yields *payload* as JSON bytes."""
    resp = MagicMock()
    resp.read.return_value = json.dumps(payload).encode('utf-8')
    resp.__enter__ = MagicMock(return_value=resp)
    resp.__exit__ = MagicMock(return_value=False)
    return resp


class TestCheckDebridCache:
    """check_debrid_cache contract — batch probe, unknown semantics,
    provider dispatch, URL redaction."""

    def test_empty_input_returns_empty(self):
        assert check_debrid_cache([]) == {}
        assert check_debrid_cache(None) == {}

    def test_invalid_hashes_filtered(self):
        """Non-string and non-hex entries must be dropped before probing."""
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = (None, None)
            result = check_debrid_cache(['not-a-hash', 'a' * 40, None, 123, 'b' * 39])
        # Only the 40-char hex passes through
        assert list(result.keys()) == ['a' * 40]

    def test_hash_dedup_preserves_order(self):
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = (None, None)
            result = check_debrid_cache(['a' * 40, 'b' * 40, 'a' * 40])
        assert list(result.keys()) == ['a' * 40, 'b' * 40]

    def test_no_service_configured_returns_none_map(self):
        """All hashes map to None when no debrid is configured — the
        'unknown, safe default' branch of the I4 contract."""
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = (None, None)
            result = check_debrid_cache(['a' * 40, 'b' * 40])
        assert result == {'a' * 40: None, 'b' * 40: None}

    def test_real_debrid_returns_unknown(self):
        """RD deprecated instantAvailability Nov 2024 — probe is a
        deliberate no-op that returns None uniformly so compromise
        logic treats RD responses as 'unknown' (safe default refuses
        escalation unless QUALITY_COMPROMISE_ONLY_CACHED=false)."""
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('realdebrid', 'rd-key')
            result = check_debrid_cache(['a' * 40, 'b' * 40])
        assert result == {'a' * 40: None, 'b' * 40: None}

    def test_real_debrid_does_not_hit_network(self):
        """Regression: the RD stub must NOT emit an HTTP call — the
        deprecated endpoint would just return {} but a stray call
        wastes an RD API-rate-limit slot on every compromise decision."""
        with patch('utils.search._get_debrid_service') as ms, \
             patch('urllib.request.urlopen') as mock_urlopen:
            ms.return_value = ('realdebrid', 'rd-key')
            check_debrid_cache(['a' * 40])
            assert mock_urlopen.call_count == 0

    def test_alldebrid_returns_unknown(self):
        """AD discontinued /v4/magnet/instant (and there is no
        replacement) — probe is a deliberate no-op that returns None
        uniformly so compromise logic treats AD responses as 'unknown'
        (safe default refuses escalation unless
        QUALITY_COMPROMISE_ONLY_CACHED=false)."""
        import utils.search as search_mod
        # Reset the module-level flag so test order doesn't hide the emit;
        # restore it afterwards so a later test exercising the same flag
        # starts from a clean slate (mirrors the RD pattern below).
        search_mod._ad_cache_warning_emitted = False
        try:
            with patch('utils.search._get_debrid_service') as ms:
                ms.return_value = ('alldebrid', 'ad-key')
                result = check_debrid_cache(['a' * 40, 'b' * 40])
            assert result == {'a' * 40: None, 'b' * 40: None}
        finally:
            search_mod._ad_cache_warning_emitted = False

    def test_alldebrid_does_not_hit_network(self):
        """Regression: the AD stub must NOT emit an HTTP call —
        v4 + v4.1 /magnet/instant both return DISCONTINUED, so a
        stray call wastes an AD API-rate-limit slot on every
        compromise decision."""
        with patch('utils.search._get_debrid_service') as ms, \
             patch('urllib.request.urlopen') as mock_urlopen:
            ms.return_value = ('alldebrid', 'ad-key')
            check_debrid_cache(['a' * 40])
            assert mock_urlopen.call_count == 0

    def test_ad_warning_emits_once(self, caplog):
        """Users with AD + only-cached mode must see a one-time warning
        explaining why compromise never fires.  Repeated probes must
        not spam the log."""
        import logging
        import utils.search as search_mod
        search_mod._ad_cache_warning_emitted = False
        try:
            with patch('utils.search._get_debrid_service') as ms, \
                 caplog.at_level(logging.WARNING, logger='ProjectDebridZurg'):
                ms.return_value = ('alldebrid', 'ad-key')
                check_debrid_cache(['a' * 40])
                check_debrid_cache(['b' * 40])
                check_debrid_cache(['c' * 40])
            ad_msgs = [r for r in caplog.records if 'AllDebrid' in r.message]
            assert len(ad_msgs) == 1
            assert 'discontinued' in ad_msgs[0].message.lower()
        finally:
            search_mod._ad_cache_warning_emitted = False

    @patch('urllib.request.urlopen')
    def test_torbox_batch_success(self, mock_urlopen):
        """TB returns a dict keyed by hash; presence = cached.  All
        hashes ride ONE batched request (per-hash fan-out earned the
        2026-08-16 abuse warning)."""
        mock_urlopen.return_value = _mock_urlopen_response({
            'success': True,
            'data': {'a' * 40: {'name': 'some.file'}},
        })
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            result = check_debrid_cache(['a' * 40, 'b' * 40])
        assert result == {'a' * 40: True, 'b' * 40: False}
        assert mock_urlopen.call_count == 1

    @patch('urllib.request.urlopen')
    def test_torbox_batch_failure_returns_unknowns(self, mock_urlopen):
        """A failed batch request leaves every probed hash as None
        (unknown) — request-volume control outweighs per-hash
        isolation."""
        mock_urlopen.side_effect = OSError('transient')
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            result = check_debrid_cache(['a' * 40, 'b' * 40])
        assert result == {'a' * 40: None, 'b' * 40: None}
        assert mock_urlopen.call_count == 1

    @patch('urllib.request.urlopen')
    def test_torbox_url_redaction(self, mock_urlopen, caplog):
        import logging
        mock_urlopen.side_effect = OSError('boom')
        with patch('utils.search._get_debrid_service') as ms, \
             caplog.at_level(logging.WARNING, logger='ProjectDebridZurg'):
            ms.return_value = ('torbox', 'TB-SECRET-XYZ')
            check_debrid_cache(['a' * 40])
        for record in caplog.records:
            assert 'TB-SECRET-XYZ' not in record.message

    @patch('urllib.request.urlopen')
    def test_torbox_none_payload_returns_none_not_false(self, mock_urlopen):
        """I4: unknown (null payload / non-dict) must stay None — not
        be conflated with 'confirmed uncached'.  Previously the code
        treated non-dict payload as False, violating the plan's
        'caller decides how to treat unknown' contract."""
        mock_urlopen.return_value = _mock_urlopen_response({
            'success': True, 'data': None,
        })
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            result = check_debrid_cache(['a' * 40])
        assert result == {'a' * 40: None}

    @patch('urllib.request.urlopen')
    def test_torbox_non_dict_payload_returns_none(self, mock_urlopen):
        """Similar: a list payload (broken TB response) also → None."""
        mock_urlopen.return_value = _mock_urlopen_response({
            'success': True, 'data': ['not', 'a', 'dict'],
        })
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            result = check_debrid_cache(['a' * 40])
        assert result == {'a' * 40: None}

    @patch('urllib.request.urlopen')
    def test_torbox_caps_batch_size(self, mock_urlopen):
        """The batch is capped at _TORBOX_MAX_PROBES hashes; overflow
        hashes never hit the network and stay as None (unknown)."""
        mock_urlopen.return_value = _mock_urlopen_response({
            'success': True, 'data': {},
        })
        n = _TORBOX_MAX_PROBES + 5
        hashes = [f'{i:040x}' for i in range(n)]
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            result = check_debrid_cache(hashes)
        # ONE batched HTTP call carrying exactly _TORBOX_MAX_PROBES hashes
        assert mock_urlopen.call_count == 1
        url = mock_urlopen.call_args[0][0].full_url
        assert url.count(',') == _TORBOX_MAX_PROBES - 1
        # Probed hashes get a confirmed False (empty dict = uncached);
        # un-probed overflow hashes stay as None (unknown).
        probed = [h for h, v in result.items() if v is False]
        unprobed = [h for h, v in result.items() if v is None]
        assert len(probed) == _TORBOX_MAX_PROBES
        assert len(unprobed) == 5

    def test_rd_warning_emits_once(self, caplog):
        """Users with RD + only-cached mode must see a one-time warning
        explaining why compromise never fires.  Repeated probes must
        not spam the log."""
        import logging
        import utils.search as search_mod
        # Reset the module-level flag so test order doesn't hide the emit
        search_mod._rd_cache_warning_emitted = False
        with patch('utils.search._get_debrid_service') as ms, \
             caplog.at_level(logging.WARNING, logger='ProjectDebridZurg'):
            ms.return_value = ('realdebrid', 'rd-key')
            check_debrid_cache(['a' * 40])
            check_debrid_cache(['b' * 40])
            check_debrid_cache(['c' * 40])
        rd_msgs = [r for r in caplog.records if 'RD' in r.message or 'Real-Debrid' in r.message]
        assert len(rd_msgs) == 1
        assert 'deprecated' in rd_msgs[0].message.lower()
        # Reset so other tests start from a clean slate
        search_mod._rd_cache_warning_emitted = False

    def test_service_override(self):
        """Explicit service+key must bypass auto-detect."""
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('realdebrid', 'auto-key')  # auto-detected RD
            # Override to an unconfigured service — api_key must also be
            # provided to enter the dispatch path
            result = check_debrid_cache(['a' * 40], service='unknown-service',
                                        api_key='x')
            # Unknown service falls through to the default None map
            assert result == {'a' * 40: None}
            # Auto-detect must NOT have been consulted when both overrides
            # supplied
            ms.assert_not_called()


class TestTorboxProbeThrottling:
    """TB probe-storm fixes (2026-08-16 TorBox abuse warning): batched
    checkcached requests, TTL verdict cache, auth circuit breaker, and
    a global rate-limit backstop.  The live per-hash fan-out sustained
    ~175 req/min and got the account flagged + key rotated."""

    @patch('urllib.request.urlopen')
    def test_batches_all_hashes_into_single_request(self, mock_urlopen):
        """One checkcached call for N hashes — per-hash fan-out is the
        request volume that tripped TorBox abuse detection."""
        mock_urlopen.return_value = _mock_urlopen_response({
            'success': True,
            'data': {'a' * 40: {'name': 'some.file'}},
        })
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            result = check_debrid_cache(['a' * 40, 'b' * 40])
        assert result == {'a' * 40: True, 'b' * 40: False}
        assert mock_urlopen.call_count == 1
        url = mock_urlopen.call_args[0][0].full_url
        assert f"{'a' * 40},{'b' * 40}" in url
        assert 'format=object' in url

    @patch('urllib.request.urlopen')
    def test_verdict_cache_serves_repeat_probes_without_network(self, mock_urlopen):
        """A hash probed twice within the TTL hits the network once —
        periodic passes re-probing the same backlog were the sustained
        volume component of the storm."""
        mock_urlopen.return_value = _mock_urlopen_response({
            'success': True, 'data': {'a' * 40: {'name': 'f'}},
        })
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            first = check_debrid_cache(['a' * 40, 'b' * 40])
            second = check_debrid_cache(['a' * 40, 'b' * 40])
        assert first == {'a' * 40: True, 'b' * 40: False}
        assert second == first
        assert mock_urlopen.call_count == 1

    @patch('urllib.request.urlopen')
    def test_verdict_cache_expires_after_ttl(self, mock_urlopen):
        """Aged-out cache entries must re-probe — cache-state changes on
        TB's side (newly cached releases) have to become visible."""
        import utils.search as search_mod
        mock_urlopen.return_value = _mock_urlopen_response({
            'success': True, 'data': {},
        })
        h = 'a' * 40
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            check_debrid_cache([h])
            ts, verdict = search_mod._tb_verdict_cache[h]
            search_mod._tb_verdict_cache[h] = (
                ts - search_mod._TB_VERDICT_TTL - 1, verdict)
            check_debrid_cache([h])
        assert mock_urlopen.call_count == 2

    @patch('urllib.request.urlopen')
    def test_auth_failure_opens_circuit_breaker(self, mock_urlopen):
        """A 401/403 means the key is dead/rotated — hot-retrying auth
        failures is what kept hammering TB after the key rotation.  One
        auth failure must halt ALL TB probes for the cooldown window."""
        import urllib.error
        mock_urlopen.side_effect = urllib.error.HTTPError(
            'https://api.torbox.app/x', 403, 'Forbidden', {}, None)
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            first = check_debrid_cache(['a' * 40])
            second = check_debrid_cache(['b' * 40])
        assert first == {'a' * 40: None}
        assert second == {'b' * 40: None}
        # Breaker open after the first 403 — the second probe never
        # reaches the network.
        assert mock_urlopen.call_count == 1

    @patch('urllib.request.urlopen')
    def test_circuit_breaker_closes_after_cooldown(self, mock_urlopen):
        """Once the cooldown expires probes resume (a fixed key must
        recover without a restart)."""
        import urllib.error
        import utils.search as search_mod
        mock_urlopen.side_effect = [
            urllib.error.HTTPError(
                'https://api.torbox.app/x', 403, 'Forbidden', {}, None),
            _mock_urlopen_response({'success': True, 'data': {}}),
        ]
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            check_debrid_cache(['a' * 40])
            # the 403 must have armed the breaker…
            assert search_mod._tb_auth_block_until > 0
            # …then age it past its cooldown
            search_mod._tb_auth_block_until = 0.0
            result = check_debrid_cache(['b' * 40])
        assert result == {'b' * 40: False}
        assert mock_urlopen.call_count == 2

    @patch('urllib.request.urlopen')
    def test_non_auth_http_error_does_not_trip_breaker(self, mock_urlopen):
        """A 500/503 is transient TB-side trouble, not a dead key — it
        must not blind the app to TB for the whole cooldown."""
        import urllib.error
        mock_urlopen.side_effect = urllib.error.HTTPError(
            'https://api.torbox.app/x', 503, 'Unavailable', {}, None)
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            check_debrid_cache(['a' * 40])
            check_debrid_cache(['b' * 40])
        assert mock_urlopen.call_count == 2

    @patch('urllib.request.urlopen')
    def test_rate_limit_backstop_caps_requests_per_minute(self, mock_urlopen):
        """Hard backstop: no matter how many callers stack up, TB sees
        at most _TB_PROBE_MAX_PER_MIN batch requests per sliding minute;
        excess probes return None (unknown) without network."""
        import utils.search as search_mod
        mock_urlopen.return_value = _mock_urlopen_response({
            'success': True, 'data': {},
        })
        limit = search_mod._TB_PROBE_MAX_PER_MIN
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            results = [check_debrid_cache([f'{i:040x}'])
                       for i in range(limit + 5)]
        assert mock_urlopen.call_count == limit
        # throttled calls are unknown, not confirmed-uncached
        assert all(v is None
                   for r in results[limit:] for v in r.values())

    @patch('urllib.request.urlopen')
    def test_rate_limit_window_slides(self, mock_urlopen):
        """Requests older than the window free up budget — the backstop
        throttles, it must not permanently blind the app to TB."""
        import utils.search as search_mod
        mock_urlopen.return_value = _mock_urlopen_response({
            'success': True, 'data': {},
        })
        limit = search_mod._TB_PROBE_MAX_PER_MIN
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            for i in range(limit):
                check_debrid_cache([f'{i:040x}'])
            # age every recorded request out of the sliding window
            with search_mod._tb_probe_state_lock:
                aged = [t - 61 for t in search_mod._tb_probe_call_times]
                search_mod._tb_probe_call_times.clear()
                search_mod._tb_probe_call_times.extend(aged)
            result = check_debrid_cache(['f' * 40])
        assert result == {'f' * 40: False}
        assert mock_urlopen.call_count == limit + 1

    @patch('urllib.request.urlopen')
    def test_verdict_cache_is_bounded(self, mock_urlopen):
        """The verdict cache must not grow without bound over weeks of
        daemon uptime — inserts past the cap evict oldest entries."""
        import time as _time
        import utils.search as search_mod
        mock_urlopen.return_value = _mock_urlopen_response({
            'success': True, 'data': {},
        })
        cap = search_mod._TB_VERDICT_CACHE_MAX
        now = _time.monotonic()
        with search_mod._tb_probe_state_lock:
            for i in range(cap):
                search_mod._tb_verdict_cache[f'{i:040x}'] = (now, False)
        with patch('utils.search._get_debrid_service') as ms:
            ms.return_value = ('torbox', 'tb-key')
            check_debrid_cache(['f' * 40])
        assert len(search_mod._tb_verdict_cache) <= cap
        # the new verdict is present; something old was evicted for it
        assert ('f' * 40) in search_mod._tb_verdict_cache


class TestSearchTorrentsCacheAnnotation:
    """search_torrents annotate_cache / sort_mode kwargs (plan 33 Phase 3)."""

    @patch('utils.search.search_torrentio')
    def test_annotate_cache_default_off(self, mock_search):
        """Default annotate_cache=False: results carry no cached field.
        The manual-search UI's behaviour is preserved unchanged."""
        mock_search.return_value = [
            {'info_hash': 'a' * 40, 'title': 'R1', 'seeds': 100,
             'quality': {'label': '1080p', 'score': 3},
             'size_bytes': 1000, 'source_name': 'S'},
        ]
        results = search_torrents('tt1234567')
        assert 'cached' not in results[0]
        assert 'cached_service' not in results[0]

    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._get_debrid_service')
    @patch('utils.search.search_torrentio')
    def test_annotate_cache_populates_fields(self, mock_search, mock_service,
                                             mock_check):
        mock_search.return_value = [
            {'info_hash': 'a' * 40, 'title': 'R1', 'seeds': 100,
             'quality': {'label': '2160p', 'score': 4},
             'size_bytes': 1000, 'source_name': 'S'},
            {'info_hash': 'b' * 40, 'title': 'R2', 'seeds': 50,
             'quality': {'label': '1080p', 'score': 3},
             'size_bytes': 500, 'source_name': 'S'},
        ]
        mock_service.return_value = ('alldebrid', 'ad-key')
        mock_check.return_value = {'a' * 40: False, 'b' * 40: True}
        results = search_torrents('tt1234567', annotate_cache=True)
        by_hash = {r['info_hash']: r for r in results}
        assert by_hash['a' * 40]['cached'] is False
        assert by_hash['a' * 40]['cached_service'] == 'alldebrid'
        assert by_hash['b' * 40]['cached'] is True
        assert by_hash['b' * 40]['cached_service'] == 'alldebrid'

    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._get_debrid_service')
    @patch('utils.search.search_torrentio')
    def test_cached_first_sort_outranks_higher_quality_uncached(
            self, mock_search, mock_service, mock_check):
        """Plan 33 core demo: cached 1080p ranks above uncached 2160p
        under sort_mode='cached_first' — the user gets something that
        streams immediately rather than something that makes them wait."""
        mock_search.return_value = [
            {'info_hash': 'a' * 40, 'title': 'Uncached 2160p', 'seeds': 500,
             'quality': {'label': '2160p', 'score': 4},
             'size_bytes': 8000, 'source_name': 'S'},
            {'info_hash': 'b' * 40, 'title': 'Cached 1080p', 'seeds': 10,
             'quality': {'label': '1080p', 'score': 3},
             'size_bytes': 4000, 'source_name': 'S'},
        ]
        mock_service.return_value = ('alldebrid', 'k')
        mock_check.return_value = {'a' * 40: False, 'b' * 40: True}
        results = search_torrents('tt1234567', sort_mode='cached_first')
        assert results[0]['info_hash'] == 'b' * 40  # cached 1080p on top
        assert results[1]['info_hash'] == 'a' * 40

    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._get_debrid_service')
    @patch('utils.search.search_torrentio')
    def test_cached_first_sort_unknown_treated_as_uncached(
            self, mock_search, mock_service, mock_check):
        """cached=None must not promote a release — we only boost to
        the top when the provider confirms True.  Unknown stays with
        uncached."""
        mock_search.return_value = [
            {'info_hash': 'a' * 40, 'title': 'Unknown 2160p', 'seeds': 100,
             'quality': {'label': '2160p', 'score': 4},
             'size_bytes': 1000, 'source_name': 'S'},
            {'info_hash': 'b' * 40, 'title': 'Cached 720p', 'seeds': 1,
             'quality': {'label': '720p', 'score': 2},
             'size_bytes': 500, 'source_name': 'S'},
        ]
        mock_service.return_value = ('realdebrid', 'k')
        mock_check.return_value = {'a' * 40: None, 'b' * 40: True}
        results = search_torrents('tt1234567', sort_mode='cached_first')
        assert results[0]['info_hash'] == 'b' * 40  # cached wins over unknown

    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._get_debrid_service')
    @patch('utils.search.search_torrentio')
    def test_cached_first_ties_fall_back_to_quality(
            self, mock_search, mock_service, mock_check):
        """Among all-cached or all-uncached, sort falls back to the
        existing quality-then-seeders order."""
        mock_search.return_value = [
            {'info_hash': 'a' * 40, 'title': 'Cached 720p', 'seeds': 999,
             'quality': {'label': '720p', 'score': 2},
             'size_bytes': 500, 'source_name': 'S'},
            {'info_hash': 'b' * 40, 'title': 'Cached 2160p', 'seeds': 1,
             'quality': {'label': '2160p', 'score': 4},
             'size_bytes': 8000, 'source_name': 'S'},
        ]
        mock_service.return_value = ('alldebrid', 'k')
        mock_check.return_value = {'a' * 40: True, 'b' * 40: True}
        results = search_torrents('tt1234567', sort_mode='cached_first')
        # Both cached → quality wins
        assert results[0]['info_hash'] == 'b' * 40
        assert results[1]['info_hash'] == 'a' * 40

    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._get_debrid_service')
    @patch('utils.search.search_torrentio')
    def test_annotated_search_resolves_service_once(
            self, mock_search, mock_service, mock_check):
        """search_torrents must call _get_debrid_service exactly once
        and pass the resolved service into check_debrid_cache — no
        double env-var read, no chance of a mid-call key rotation
        making cached_service disagree with the probe service."""
        mock_search.return_value = [
            {'info_hash': 'a' * 40, 'title': 'R1', 'seeds': 10,
             'quality': {'label': '1080p', 'score': 3},
             'size_bytes': 1000, 'source_name': 'S'},
        ]
        mock_service.return_value = ('alldebrid', 'ad-key')
        mock_check.return_value = {'a' * 40: True}
        search_torrents('tt1234567', annotate_cache=True)
        # Single resolution
        assert mock_service.call_count == 1
        # Probe got the explicit service, not None
        _, kwargs = mock_check.call_args
        assert kwargs['service'] == 'alldebrid'
        assert kwargs['api_key'] == 'ad-key'

    @patch('utils.search.search_torrentio')
    def test_sort_mode_quality_preserves_existing_behaviour(self, mock_search):
        """Regression guard: sort_mode='quality' (the default) must
        never touch the cache probe and must preserve the pre-Phase-3
        ordering contract."""
        mock_search.return_value = [
            {'info_hash': 'a' * 40, 'title': 'R', 'seeds': 10,
             'quality': {'label': '720p', 'score': 2},
             'size_bytes': 500, 'source_name': 'S'},
            {'info_hash': 'b' * 40, 'title': 'R', 'seeds': 50,
             'quality': {'label': '2160p', 'score': 4},
             'size_bytes': 8000, 'source_name': 'S'},
        ]
        with patch('utils.search.check_debrid_cache') as mock_check:
            results = search_torrents('tt1234567')  # defaults
            mock_check.assert_not_called()
        assert results[0]['info_hash'] == 'b' * 40


class TestConfiguredServicesHelpers:
    """list_configured_services / is_service_configured / _cache_probe_service."""

    @patch('utils.search.load_secret_or_env')
    def test_list_configured_services_stable_order(self, mock_load):
        keys = {'rd_api_key': 'rk', 'torbox_api_key': 'tk'}
        mock_load.side_effect = lambda name: keys.get(name)
        assert list_configured_services() == ['realdebrid', 'torbox']

    @patch('utils.search.load_secret_or_env')
    def test_list_configured_services_none_configured(self, mock_load):
        mock_load.return_value = None
        assert list_configured_services() == []

    @patch('utils.search.load_secret_or_env')
    def test_is_service_configured(self, mock_load):
        keys = {'torbox_api_key': 'tk'}
        mock_load.side_effect = lambda name: keys.get(name)
        assert is_service_configured('torbox') is True
        assert is_service_configured('realdebrid') is False
        # Unknown ids never resolve a key name → False, not a KeyError
        assert is_service_configured('bogus') is False

    @patch('utils.search.load_secret_or_env')
    def test_cache_probe_service_prefers_torbox(self, mock_load):
        """TB is the only provider with a working pre-add probe, so it
        wins even when RD (the add-priority leader) is also configured."""
        keys = {'rd_api_key': 'rk', 'torbox_api_key': 'tk'}
        mock_load.side_effect = lambda name: keys.get(name)
        assert _cache_probe_service() == ('torbox', 'tk')

    @patch('utils.search.load_secret_or_env')
    def test_cache_probe_service_falls_back_to_autodetect(self, mock_load):
        keys = {'rd_api_key': 'rk'}
        mock_load.side_effect = lambda name: keys.get(name)
        assert _cache_probe_service() == ('realdebrid', 'rk')


class TestCacheServiceSelection:
    """search_torrents cache_service kwarg (multi-provider search UI)."""

    _RESULT = {'info_hash': 'a' * 40, 'title': 'R1', 'seeds': 100,
               'quality': {'label': '1080p', 'score': 3},
               'size_bytes': 1000, 'source_name': 'S'}

    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._cache_probe_service')
    @patch('utils.search.search_torrentio')
    def test_auto_probe_uses_probe_service(self, mock_search, mock_probe,
                                           mock_check):
        mock_search.return_value = [dict(self._RESULT)]
        mock_probe.return_value = ('torbox', 'tb-key')
        mock_check.return_value = {'a' * 40: True}
        results = search_torrents('tt1234567', annotate_cache=True,
                                  cache_service='auto_probe')
        assert results[0]['cached'] is True
        assert results[0]['cached_service'] == 'torbox'
        _, kwargs = mock_check.call_args
        assert kwargs['service'] == 'torbox'
        assert kwargs['api_key'] == 'tb-key'

    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._cache_probe_service')
    @patch('utils.search._get_debrid_service')
    @patch('utils.search.search_torrentio')
    def test_default_never_uses_auto_probe(self, mock_search, mock_service,
                                           mock_probe, mock_check):
        """Compromise-engine regression guard: without an explicit
        cache_service, annotation must stay on the RD-first auto-detected
        service — a TB "cached" verdict says nothing about whether the
        primary provider (where compromise grabs land) has it cached."""
        mock_search.return_value = [dict(self._RESULT)]
        mock_service.return_value = ('realdebrid', 'rd-key')
        mock_check.return_value = {'a' * 40: None}
        results = search_torrents('tt1234567', annotate_cache=True)
        mock_probe.assert_not_called()
        assert mock_service.call_count == 1
        assert results[0]['cached_service'] == 'realdebrid'

    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._get_debrid_service')
    @patch('utils.search.search_torrentio')
    def test_probe_hash_list_is_quality_ranked(self, mock_search,
                                               mock_service, mock_check):
        """The TB probe caps its batch at _TORBOX_MAX_PROBES, so the hash
        list must lead with the best releases, not raw Torrentio order."""
        mock_search.return_value = [
            {'info_hash': 'a' * 40, 'title': '720p', 'seeds': 10,
             'quality': {'label': '720p', 'score': 2},
             'size_bytes': 500, 'source_name': 'S'},
            {'info_hash': 'b' * 40, 'title': '2160p', 'seeds': 5,
             'quality': {'label': '2160p', 'score': 4},
             'size_bytes': 8000, 'source_name': 'S'},
            {'info_hash': 'c' * 40, 'title': '1080p', 'seeds': 50,
             'quality': {'label': '1080p', 'score': 3},
             'size_bytes': 4000, 'source_name': 'S'},
        ]
        mock_service.return_value = ('torbox', 'k')
        mock_check.return_value = {}
        search_torrents('tt1234567', annotate_cache=True)
        args, _ = mock_check.call_args
        assert args[0] == ['b' * 40, 'c' * 40, 'a' * 40]


class TestDeadCopies:
    """A torrent TorBox expired or reported missing stays in its account
    list with nothing to play: it is no copy to stand behind."""

    def _rows(self, state, h='a' * 40):
        return [{'hash': h, 'id': 9, 'download_state': state}]

    @pytest.fixture(autouse=True)
    def _fresh_cache(self, monkeypatch):
        import utils.search as search
        monkeypatch.setattr(search, '_existing_ids_cache', {})
        monkeypatch.setattr(search, '_existing_hashes_cache', {})   # primed by listings

    @pytest.mark.parametrize('state', ['expired', 'reported missing'])
    def test_dead_states(self, state, monkeypatch):
        import utils.search as search
        monkeypatch.setattr(search, '_existing_ids_rows', lambda svc, key: self._rows(state))
        assert search.find_existing_torrent_id('torbox', 'k', 'a' * 40) is False
        assert search.dead_only_hashes('torbox', 'k') == {'a' * 40}

    def test_live_copy_beside_a_dead_one_is_not_dead(self, monkeypatch):
        import utils.search as search
        rows = self._rows('expired') + [{'hash': 'a' * 40, 'id': 10, 'download_state': 'cached'}]
        monkeypatch.setattr(search, '_existing_ids_rows', lambda svc, key: rows)
        assert search.dead_only_hashes('torbox', 'k') == set()
        assert search.find_existing_torrent_id('torbox', 'k', 'a' * 40) == '10'

    def test_realdebrid_magnet_error_is_dead(self, monkeypatch):
        import utils.search as search
        monkeypatch.setattr(search, '_existing_ids_rows',
                            lambda svc, key: [{'hash': 'a' * 40, 'id': 'X', 'status': 'magnet_error'}])
        assert search.dead_only_hashes('realdebrid', 'k') == {'a' * 40}

    @pytest.mark.parametrize('code, dead', [(5, True), (11, True), (3, False), (4, False)])
    def test_alldebrid_status_codes(self, code, dead, monkeypatch):
        import utils.search as search
        monkeypatch.setattr(search, '_existing_ids_rows', lambda svc, key: [
            {'hash': 'a' * 40, 'id': 1, 'status': 'whatever', 'statusCode': code}])
        assert (search.dead_only_hashes('alldebrid', 'k') == {'a' * 40}) is dead

    def test_listing_primes_the_dedup_cache(self, monkeypatch):
        """One account listing serves both lookups (_delivered_hashes asks both)."""
        import utils.search as search
        monkeypatch.setattr(search, '_existing_hashes_cache', {})
        monkeypatch.setattr(search, '_existing_ids_rows',
                            lambda svc, key: self._rows('expired') + [
                                {'hash': 'c' * 40, 'id': 2, 'download_state': 'cached'}])
        search.dead_only_hashes('torbox', 'k')
        monkeypatch.setattr(search, '_existing_hashes_tb',
                            lambda key: pytest.fail('listed the account a second time'))
        assert search._existing_hashes('torbox', 'k') == {'a' * 40, 'c' * 40}

    def test_unlisted_account_reads_as_no_dead_copies(self, monkeypatch):
        import utils.search as search
        monkeypatch.setattr(search, '_existing_ids_rows', lambda svc, key: None)
        assert search.dead_only_hashes('torbox', 'k') == set()

    @patch('utils.search._add_to_tb')
    def test_add_of_a_dead_copy_is_not_a_duplicate(self, mock_add, monkeypatch):
        import utils.search as search
        monkeypatch.setattr(search, '_existing_hashes', lambda *a, **kw: {'a' * 40})
        monkeypatch.setattr(search, '_existing_ids_rows',
                            lambda svc, key: self._rows('reported missing'))
        r = add_to_debrid('a' * 40, service='torbox', api_key='k')
        assert r['success'] is False
        assert r.get('dead_copy') is True and not r.get('duplicate')
        mock_add.assert_not_called()


class TestAddToDebridErrorRedaction:

    @patch('utils.search._add_to_rd')
    @patch('utils.search._get_debrid_service')
    def test_returned_error_is_redacted(self, mock_service, mock_add):
        """The result dict is returned verbatim to the browser by
        /api/search/add, so credential patterns in provider error strings
        must be scrubbed from the RETURNED dict — not only from the
        history copy."""
        mock_service.return_value = ('realdebrid', 'rd-key')
        mock_add.return_value = {
            'success': False, 'torrent_id': '',
            'error': 'GET https://api.example/x?apikey=SECRET123 failed '
                     '(Authorization: Bearer TOKEN456)',
        }
        result = add_to_debrid('a' * 40, title='T')
        assert 'SECRET123' not in result['error']
        assert 'TOKEN456' not in result['error']
        assert 'apikey=***' in result['error']


# ---------------------------------------------------------------------------
# Dedup and require-cached gates on add_to_debrid
# ---------------------------------------------------------------------------

class TestAddToDebridDedup:
    """Guards for the pre-add dedup probe — hashes already on the account
    must not be re-submitted."""

    @pytest.fixture(autouse=True)
    def _no_dead_copies(self, monkeypatch):
        """The dead-copy lookup lists the account; keep it offline."""
        monkeypatch.setattr('utils.search.dead_only_hashes', lambda *a, **kw: set())

    @patch('utils.search._urllib_post')
    @patch('utils.search._existing_hashes')
    @patch('utils.search._get_debrid_service')
    def test_duplicate_hash_blocks_add(self, mock_service, mock_existing, mock_post):
        mock_service.return_value = ('realdebrid', 'test_key')
        mock_existing.return_value = {'a' * 40}
        result = add_to_debrid('a' * 40, title='Dup')
        assert result['success'] is False
        assert result.get('duplicate') is True
        mock_post.assert_not_called()

    @patch('utils.search._urllib_post')
    @patch('utils.search._existing_hashes')
    @patch('utils.search._get_debrid_service')
    def test_new_hash_not_blocked(self, mock_service, mock_existing, mock_post):
        mock_service.return_value = ('realdebrid', 'test_key')
        mock_existing.return_value = {'b' * 40}  # different hash
        mock_post.side_effect = [{'id': 'ABC'}, {}]
        result = add_to_debrid('a' * 40)
        assert result['success'] is True

    @patch('utils.search._urllib_post')
    @patch('utils.search._existing_hashes')
    @patch('utils.search._get_debrid_service')
    def test_unknown_existing_does_not_block(self, mock_service, mock_existing, mock_post):
        """When we cannot query the account (``None``), dedup must defer
        to the add — refusing would lock users out on transient API errors."""
        mock_service.return_value = ('realdebrid', 'test_key')
        mock_existing.return_value = None  # unknown
        mock_post.side_effect = [{'id': 'ABC'}, {}]
        result = add_to_debrid('a' * 40)
        assert result['success'] is True

    @patch('utils.search._urllib_post')
    @patch('utils.search._existing_hashes')
    @patch('utils.search._get_debrid_service')
    def test_dedup_disabled_bypasses_probe(self, mock_service, mock_existing,
                                            mock_post, monkeypatch):
        monkeypatch.setenv('SEARCH_DEDUP_ENABLED', 'false')
        mock_service.return_value = ('realdebrid', 'test_key')
        mock_post.side_effect = [{'id': 'ABC'}, {}]
        result = add_to_debrid('a' * 40)
        assert result['success'] is True
        mock_existing.assert_not_called()

    @patch('utils.search._urllib_post')
    @patch('utils.search._existing_hashes')
    @patch('utils.search._get_debrid_service')
    def test_successful_add_primes_cache(self, mock_service, mock_existing,
                                           mock_post):
        """After a successful add, ``remember_added_hash`` should have
        injected the hash so a duplicate-click within TTL is caught."""
        mock_service.return_value = ('realdebrid', 'test_key')
        # Prime the real cache with an empty set so ``remember_added_hash``
        # has somewhere to write.
        invalidate_existing_hashes_cache()
        import utils.search as s
        s._existing_hashes_cache['realdebrid'] = (
            s.time.time(), set()
        )
        mock_existing.return_value = s._existing_hashes_cache['realdebrid'][1]
        mock_post.side_effect = [{'id': 'ABC'}, {}]
        add_to_debrid('a' * 40)
        assert 'a' * 40 in s._existing_hashes_cache['realdebrid'][1]


class TestAddToDebridRequireCached:
    """Guards for the pre-add cache check — uncached / unknown hashes must
    be refused when the strict gate is on."""

    @patch('utils.search._urllib_post')
    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._existing_hashes')
    @patch('utils.search._get_debrid_service')
    def test_uncached_blocked(self, mock_service, mock_existing, mock_cache,
                                mock_post, monkeypatch):
        monkeypatch.setenv('SEARCH_REQUIRE_CACHED', 'true')
        mock_service.return_value = ('alldebrid', 'test_key')
        mock_existing.return_value = set()
        mock_cache.return_value = {'a' * 40: False}
        result = add_to_debrid('a' * 40)
        assert result['success'] is False
        assert 'cached' in result['error'].lower()
        mock_post.assert_not_called()

    @patch('utils.search._urllib_post')
    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._existing_hashes')
    @patch('utils.search._get_debrid_service')
    def test_unknown_blocked(self, mock_service, mock_existing, mock_cache,
                               mock_post, monkeypatch):
        """RD's cache probe always returns None — strict mode must treat
        that as 'not cached' so uncached RD grabs are not snuck in."""
        monkeypatch.setenv('SEARCH_REQUIRE_CACHED', 'true')
        mock_service.return_value = ('realdebrid', 'test_key')
        mock_existing.return_value = set()
        mock_cache.return_value = {'a' * 40: None}
        result = add_to_debrid('a' * 40)
        assert result['success'] is False
        mock_post.assert_not_called()

    @patch('utils.search._urllib_post')
    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._existing_hashes')
    @patch('utils.search._get_debrid_service')
    def test_cached_allowed(self, mock_service, mock_existing, mock_cache,
                              mock_post, monkeypatch):
        monkeypatch.setenv('SEARCH_REQUIRE_CACHED', 'true')
        mock_service.return_value = ('alldebrid', 'test_key')
        mock_existing.return_value = set()
        mock_cache.return_value = {'a' * 40: True}
        mock_post.return_value = {
            'status': 'success', 'data': {'magnets': [{'id': 1}]}
        }
        result = add_to_debrid('a' * 40)
        assert result['success'] is True

    @patch('utils.search._urllib_post')
    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._existing_hashes')
    @patch('utils.search._get_debrid_service')
    def test_gate_off_allows_uncached(self, mock_service, mock_existing,
                                        mock_cache, mock_post):
        """Default behaviour (gate OFF) must be unchanged — uncached
        releases still land on the account."""
        mock_service.return_value = ('alldebrid', 'test_key')
        mock_existing.return_value = set()
        mock_post.return_value = {
            'status': 'success', 'data': {'magnets': [{'id': 1}]}
        }
        result = add_to_debrid('a' * 40)
        assert result['success'] is True
        mock_cache.assert_not_called()


class TestExistingHashesHelpers:
    """Parsing and caching guards for the account-listing helpers."""

    def test_rd_parses_list_response(self):
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = [
                {'id': '1', 'hash': 'A' * 40, 'status': 'downloaded'},
                {'id': '2', 'hash': 'B' * 40, 'status': 'queued'},
                {'id': '3', 'hash': 'not-a-hash', 'status': 'x'},  # dropped
                'garbage',  # dropped
            ]
            from utils.search import _existing_hashes_rd
            result = _existing_hashes_rd('key')
        assert result == {'a' * 40, 'b' * 40}

    def test_ad_parses_success_response(self):
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = {
                'status': 'success',
                'data': {'magnets': [
                    {'hash': 'A' * 40}, {'hash': 'C' * 40},
                    {'hash': ''}, 'garbage',
                ]},
            }
            from utils.search import _existing_hashes_ad
            result = _existing_hashes_ad('key')
        assert result == {'a' * 40, 'c' * 40}

    def test_ad_failure_returns_none(self):
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = {'status': 'error'}
            from utils.search import _existing_hashes_ad
            assert _existing_hashes_ad('key') is None

    def test_tb_parses_success_response(self):
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = {
                'success': True,
                'data': [{'hash': 'D' * 40}, {'hash': 'e' * 40}],
            }
            from utils.search import _existing_hashes_tb
            result = _existing_hashes_tb('key')
        assert result == {'d' * 40, 'e' * 40}

    def test_cache_hit_within_ttl_skips_api(self):
        invalidate_existing_hashes_cache()
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = [{'id': '1', 'hash': 'a' * 40}]
            _existing_hashes('realdebrid', 'key')
            _existing_hashes('realdebrid', 'key')
            _existing_hashes('realdebrid', 'key')
            assert mock_get.call_count == 1

    def test_force_refresh_bypasses_ttl(self):
        invalidate_existing_hashes_cache()
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = [{'id': '1', 'hash': 'a' * 40}]
            _existing_hashes('realdebrid', 'key')
            _existing_hashes('realdebrid', 'key', force_refresh=True)
            assert mock_get.call_count == 2

    def test_missing_service_returns_none(self):
        assert _existing_hashes(None, 'key') is None
        assert _existing_hashes('realdebrid', '') is None

    def test_remember_added_hash_updates_cache(self):
        invalidate_existing_hashes_cache()
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = []
            cached = _existing_hashes('realdebrid', 'key')
        assert cached == set()
        remember_added_hash('realdebrid', 'A' * 40)
        # Re-read: same cache object, now contains the new hash
        cached = _existing_hashes('realdebrid', 'key')
        assert 'a' * 40 in cached

    def test_remember_ignores_invalid_hash(self):
        invalidate_existing_hashes_cache()
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = []
            _existing_hashes('realdebrid', 'key')
        remember_added_hash('realdebrid', 'not-a-hash')
        cached = _existing_hashes('realdebrid', 'key')
        assert cached == set()

    def test_rd_non_list_response_returns_none(self):
        """RD error responses are dicts (``{'error': 'not_authenticated'}``);
        the dedup helper must return None, not crash on ``.strip()`` of the
        dict's 'hash' field."""
        from utils.search import _existing_hashes_rd
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = {'error': 'not_authenticated'}
            assert _existing_hashes_rd('key') is None

    def test_ad_non_dict_response_returns_none(self):
        """AD is supposed to return a dict; a list / string / None slipping
        through (gateway HTML error page that parsed as JSON, etc.) must
        not raise AttributeError from the new helper."""
        from utils.search import _existing_hashes_ad
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = ['garbage']
            assert _existing_hashes_ad('key') is None
            mock_get.return_value = None
            assert _existing_hashes_ad('key') is None

    def test_tb_non_dict_response_returns_none(self):
        from utils.search import _existing_hashes_tb
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = ['garbage']
            assert _existing_hashes_tb('key') is None

    def test_list_torbox_torrents_parses_success(self):
        from utils.search import list_torbox_torrents
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = {
                'success': True,
                'data': [
                    {
                        'name': 'Some.Movie.2021.1080p',
                        'hash': 'A' * 40,
                        'id': 7,
                        'created_at': '2024-01-15T12:00:00Z',
                        'download_finished': True,
                        'download_present': False,
                        'files': [
                            {'name': 'Some.Movie.2021.1080p/movie.mkv',
                             'short_name': 'movie.mkv', 'size': 1234},
                        ],
                    },
                ],
            }
            out = list_torbox_torrents('key')
        assert out == [{
            'name': 'Some.Movie.2021.1080p',
            'hash': 'a' * 40,
            'id': 7,
            'created_at': '2024-01-15T12:00:00Z',
            'download_finished': True,
            'download_present': False,
            'files': [{'name': 'Some.Movie.2021.1080p/movie.mkv',
                       'short_name': 'movie.mkv', 'size': 1234}],
        }]

    def test_list_torbox_torrents_drops_non_bool_flags(self):
        """Only real booleans pass through: a "false" string must not read
        as a dead torrent downstream (the scan skips on ``is False``)."""
        from utils.search import list_torbox_torrents
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = {'success': True, 'data': [
                {'name': 'X', 'id': 1, 'download_finished': 'true', 'download_present': 0,
                 'files': []}]}
            out = list_torbox_torrents('key')
        assert 'download_finished' not in out[0] and 'download_present' not in out[0]

    def test_list_torbox_torrents_failure_returns_none(self):
        from utils.search import list_torbox_torrents
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = None
            assert list_torbox_torrents('key') is None
            mock_get.return_value = {'success': False}
            assert list_torbox_torrents('key') is None
            mock_get.return_value = ['garbage']
            assert list_torbox_torrents('key') is None

    def test_list_torbox_torrents_skips_malformed_entries(self):
        from utils.search import list_torbox_torrents
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = {
                'success': True,
                'data': [
                    'not-a-dict',
                    {'name': ''},                      # empty name → skip
                    {'name': None},                    # non-str name → skip
                    {'name': 'OK', 'files': 'nope'},   # files not a list → []
                    {'name': 'Has.Files', 'files': [
                        'not-a-dict',
                        {'name': ''},                  # empty file name → skip
                        {'name': 123},                 # non-str → skip
                        {'name': 'Has.Files/a.mkv', 'size': -5},  # bad size → 0
                        {'name': 'Has.Files/b.mkv'},   # missing size → 0, short derived
                    ]},
                ],
            }
            out = list_torbox_torrents('key')
        names = [t['name'] for t in out]
        assert names == ['OK', 'Has.Files']
        ok = next(t for t in out if t['name'] == 'OK')
        assert ok['files'] == []
        hf = next(t for t in out if t['name'] == 'Has.Files')
        assert hf['files'] == [
            {'name': 'Has.Files/a.mkv', 'short_name': 'a.mkv', 'size': 0},
            {'name': 'Has.Files/b.mkv', 'short_name': 'b.mkv', 'size': 0},
        ]
        assert hf['hash'] is None

    class _FakeMylist:
        """TorBox mylist honouring offset/limit like the live API: at most
        ``cap`` rows per call (live cap 1000; prod account 1514).  ``ids``
        is the live account, so a test can mutate it between calls."""

        def __init__(self, total, cap=1000, fail_offset=None, ignore_offset=False,
                     degraded_offset=None, between_calls=None):
            self.ids = list(range(total))
            self.cap, self.fail_offset = cap, fail_offset
            self.ignore_offset, self.degraded_offset = ignore_offset, degraded_offset
            self.between_calls = between_calls
            self.calls = []

        def __call__(self, url, headers=None, timeout=None, **kw):
            import urllib.parse
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            off = 0 if self.ignore_offset else int(q.get('offset', ['0'])[0])
            lim = int(q.get('limit', ['1000'])[0])
            self.calls.append((off, lim, q.get('bypass_cache', [''])[0]))
            if self.between_calls and len(self.calls) > 1:
                self.between_calls(self)
            if off == self.fail_offset:
                return None
            if off == self.degraded_offset:
                return {'success': True, 'data': None}
            rows = self.ids[off:off + min(lim, self.cap)]
            return {'success': True, 'data': [
                {'id': i, 'name': f'Rel.{i}', 'hash': f'{i:040x}', 'files': []} for i in rows]}

    def _list(self, fake):
        from utils.search import list_torbox_torrents
        with patch('utils.search._urllib_get', side_effect=fake):
            return list_torbox_torrents('key')

    def test_list_torbox_torrents_pages_past_api_cap(self):
        fake = self._FakeMylist(1514)
        out = self._list(fake)
        assert sorted(t['id'] for t in out) == list(range(1514))
        assert all(c[2] == 'true' for c in fake.calls)  # bypass_cache on every page

    def test_list_torbox_torrents_lower_server_cap_still_complete(self):
        # A page shorter than asked isn't the end of the list.
        out = self._list(self._FakeMylist(1514, cap=500))
        assert len(out) == 1514

    def test_list_torbox_torrents_small_account(self):
        assert len(self._list(self._FakeMylist(3))) == 3
        assert self._list(self._FakeMylist(0)) == []

    def test_list_torbox_torrents_failed_page_returns_none(self):
        # A partial list must never pass for the whole account.
        assert self._list(self._FakeMylist(1514, fail_offset=950)) is None

    def test_list_torbox_torrents_degraded_page_returns_none(self):
        assert self._list(self._FakeMylist(1514, degraded_offset=950)) is None

    def test_list_torbox_torrents_offset_ignored_fails_fast(self):
        fake = self._FakeMylist(1514, ignore_offset=True)
        assert self._list(fake) is None
        assert len(fake.calls) <= 3

    def test_list_torbox_torrents_add_between_pages(self):
        # A new torrent at the top shifts page 1's last entry onto page 2.
        def add(f):
            if len(f.calls) == 2:
                f.ids.insert(0, 99999)
        out = self._list(self._FakeMylist(1514, between_calls=add))
        assert len(out) == len({t['id'] for t in out}) >= 1514

    def test_list_torbox_torrents_delete_between_pages(self):
        # A delete on page 1 pulls page 2's first entry back across the
        # boundary; the page overlap still sees it.
        def delete(f):
            if len(f.calls) == 2:
                del f.ids[:10]
        out = self._list(self._FakeMylist(1514, between_calls=delete))
        assert set(range(10, 1514)) <= {t['id'] for t in out}

    def test_list_torbox_torrents_page_limit_returns_none(self, monkeypatch):
        import utils.search as search
        monkeypatch.setattr(search, '_TB_MYLIST_MAX_PAGES', 2)
        assert self._list(self._FakeMylist(5000)) is None

    def test_existing_hashes_tb_pages_whole_account(self):
        from utils.search import _existing_hashes_tb
        fake = self._FakeMylist(1514)
        with patch('utils.search._urllib_get', side_effect=fake):
            hashes = _existing_hashes_tb('key')
        assert len(hashes) == 1514 and f'{1513:040x}' in hashes
        assert all(c[2] == 'true' for c in fake.calls)

    def test_existing_hashes_tb_failed_page_is_unknown(self):
        from utils.search import _existing_hashes_tb
        with patch('utils.search._urllib_get', side_effect=self._FakeMylist(1514, fail_offset=950)):
            assert _existing_hashes_tb('key') is None

    def test_list_torbox_torrents_passes_timeout(self):
        from utils.search import list_torbox_torrents
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = {'success': True, 'data': []}
            list_torbox_torrents('key', timeout=42)
        assert mock_get.call_args.kwargs['timeout'] == 42

    def test_hash_field_not_a_string_skipped(self):
        """Entries with non-string ``hash`` fields (e.g. ``{'hash': 123}``)
        must be skipped, not crash on ``.strip()``."""
        from utils.search import _existing_hashes_rd
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = [
                {'id': '1', 'hash': 123},  # int — skip
                {'id': '2', 'hash': None},  # null — skip
                {'id': '3', 'hash': 'A' * 40},  # valid
            ]
            result = _existing_hashes_rd('key')
        assert result == {'a' * 40}

    def test_rd_truncation_warning(self, caplog):
        """When RD returns the full 2500-entry page, log a one-time warning
        so heavy users know dedup is degraded."""
        from utils.search import _existing_hashes_rd, _RD_LIST_LIMIT
        import utils.search as s
        s._rd_list_truncation_warned = False  # reset for this test
        with patch('utils.search._urllib_get') as mock_get:
            mock_get.return_value = [
                {'id': str(i), 'hash': f'{i:040x}'[:40]}
                for i in range(_RD_LIST_LIMIT)
            ]
            with caplog.at_level('WARNING'):
                _existing_hashes_rd('key')
        assert any('dedup may miss older entries' in r.message
                   for r in caplog.records)

    def test_unexpected_exception_returns_none(self):
        """If a dedup helper raises an unexpected exception (schema drift,
        etc.) the outer ``_existing_hashes`` must swallow it and return
        None — a crash here would propagate into the ``/api/search/add``
        handler and the blackhole watcher."""
        with patch('utils.search._existing_hashes_rd',
                    side_effect=AttributeError('unexpected')):
            assert _existing_hashes('realdebrid', 'key') is None


class TestAddToDebridInFlightRace:
    """Guard against two simultaneous Add clicks (or two browser tabs)
    both passing the dedup probe before either hits ``addMagnet``."""

    def test_inflight_blocks_concurrent_add(self, monkeypatch):
        """While one thread is mid-add, a sibling call for the same hash
        must be rejected — the account-list probe cannot see the in-flight
        submission yet."""
        import utils.search as s
        monkeypatch.setattr(s, '_existing_hashes', lambda *a, **kw: set())
        monkeypatch.setattr(s, '_get_debrid_service',
                             lambda: ('realdebrid', 'key'))
        h = 'a' * 40

        # Pre-mark the hash as in-flight so add_to_debrid sees it.
        with s._existing_hashes_lock:
            s._inflight_adds.add(('realdebrid', h))
        try:
            result = add_to_debrid(h)
        finally:
            with s._existing_hashes_lock:
                s._inflight_adds.discard(('realdebrid', h))
        assert result['success'] is False
        assert result.get('duplicate') is True
        assert 'in progress' in result['error'].lower()

    def test_inflight_released_after_add(self, monkeypatch):
        import utils.search as s
        monkeypatch.setattr(s, '_existing_hashes', lambda *a, **kw: set())
        monkeypatch.setattr(s, '_get_debrid_service',
                             lambda: ('realdebrid', 'key'))
        monkeypatch.setattr(s, '_urllib_post',
                             lambda *a, **kw: {'id': 'ABC'})
        h = 'a' * 40
        add_to_debrid(h)
        # After the add completes the in-flight tuple must be cleared so
        # the user can retry without a spurious "already in progress".
        with s._existing_hashes_lock:
            assert ('realdebrid', h) not in s._inflight_adds


class TestSearchTorrentsProwlarrMerge:
    """search_torrents merges Prowlarr results when title is provided."""

    _TORRENTIO = [
        {'info_hash': 'a' * 40, 'title': 'Movie.2024.1080p-TIO', 'seeds': 100,
         'quality': {'label': '1080p', 'score': 3},
         'size_bytes': 1000, 'source_name': 'RARBG'},
    ]
    _PROWLARR = [
        # duplicate hash of a Torrentio entry — Torrentio's copy must win
        {'info_hash': 'a' * 40, 'title': 'Movie.2024.1080p-PRW', 'seeds': 50,
         'quality': {'label': '1080p', 'score': 3},
         'size_bytes': 1000, 'source_name': 'TorrentLeech',
         'origin': 'prowlarr'},
        {'info_hash': 'e' * 40, 'title': 'Movie.2024.2160p-PRW', 'seeds': 40,
         'quality': {'label': '2160p', 'score': 4},
         'size_bytes': 9000, 'source_name': 'TorrentLeech',
         'origin': 'prowlarr'},
    ]

    @patch('utils.prowlarr.is_prowlarr_configured', return_value=True)
    @patch('utils.prowlarr.search_prowlarr')
    @patch('utils.search.search_torrentio')
    def test_merges_and_dedupes_by_hash(self, mock_tio, mock_prw, _cfg):
        mock_tio.return_value = [dict(r) for r in self._TORRENTIO]
        mock_prw.return_value = [dict(r) for r in self._PROWLARR]
        results = search_torrents('tt1234567', title='Movie', year=2024)
        by_hash = {r['info_hash']: r for r in results}
        assert set(by_hash) == {'a' * 40, 'e' * 40}
        # Torrentio's copy of the duplicate hash wins
        assert by_hash['a' * 40]['title'] == 'Movie.2024.1080p-TIO'
        assert by_hash['e' * 40]['origin'] == 'prowlarr'
        mock_prw.assert_called_once_with('Movie', year=2024,
                                         media_type='movie',
                                         season=None, episode=None)

    @patch('utils.prowlarr.is_prowlarr_configured', return_value=True)
    @patch('utils.prowlarr.search_prowlarr')
    @patch('utils.search.search_torrentio')
    def test_no_title_skips_prowlarr(self, mock_tio, mock_prw, _cfg):
        mock_tio.return_value = [dict(r) for r in self._TORRENTIO]
        search_torrents('tt1234567')
        mock_prw.assert_not_called()

    @patch('utils.prowlarr.is_prowlarr_configured', return_value=False)
    @patch('utils.prowlarr.search_prowlarr')
    @patch('utils.search.search_torrentio')
    def test_unconfigured_skips_prowlarr(self, mock_tio, mock_prw, _cfg):
        mock_tio.return_value = [dict(r) for r in self._TORRENTIO]
        results = search_torrents('tt1234567', title='Movie')
        mock_prw.assert_not_called()
        assert len(results) == 1

    @patch('utils.prowlarr.is_prowlarr_configured', return_value=True)
    @patch('utils.prowlarr.search_prowlarr')
    @patch('utils.search.search_torrentio')
    def test_prowlarr_only_when_torrentio_empty(self, mock_tio, mock_prw,
                                                _cfg):
        """Empty Torrentio must not short-circuit the Prowlarr leg — that
        is the whole acquisition-gap point of the feature."""
        mock_tio.return_value = []
        mock_prw.return_value = [dict(self._PROWLARR[1])]
        results = search_torrents('tt1234567', title='Movie', year=2024)
        assert len(results) == 1
        assert results[0]['info_hash'] == 'e' * 40

    @patch('utils.prowlarr.is_prowlarr_configured', return_value=True)
    @patch('utils.prowlarr.search_prowlarr')
    @patch('utils.search.search_torrentio')
    def test_blocklist_filters_prowlarr_results(self, mock_tio, mock_prw,
                                                _cfg, monkeypatch):
        mock_tio.return_value = []
        mock_prw.return_value = [dict(r) for r in self._PROWLARR]
        import utils.blocklist as bl
        monkeypatch.setattr(bl, 'is_blocked',
                            lambda h: h == 'e' * 40)
        results = search_torrents('tt1234567', title='Movie')
        assert {r['info_hash'] for r in results} == {'a' * 40}

    @patch('utils.prowlarr.is_prowlarr_configured', return_value=True)
    @patch('utils.prowlarr.search_prowlarr')
    @patch('utils.search.search_torrentio')
    def test_series_media_type_forwarded(self, mock_tio, mock_prw, _cfg):
        mock_tio.return_value = []
        mock_prw.return_value = []
        search_torrents('tt1234567', media_type='series', season=1,
                        episode=2, title='Show', year=2020)
        mock_prw.assert_called_once_with('Show', year=2020,
                                         media_type='series',
                                         season=1, episode=2)


class TestSearchTorrentsProbeFairness:
    """Cache-probe selection must interleave sources: a flat quality-ranked
    top-K would let a wall of high-score Prowlarr rows starve Torrentio's
    (often actually-cached) candidates out of the TB probe window."""

    @patch('utils.prowlarr.is_prowlarr_configured', return_value=True)
    @patch('utils.prowlarr.search_prowlarr')
    @patch('utils.search.check_debrid_cache')
    @patch('utils.search._get_debrid_service')
    @patch('utils.search.search_torrentio')
    def test_probe_order_interleaves_sources(self, mock_tio, mock_service,
                                             mock_check, mock_prw, _cfg):
        mock_tio.return_value = [
            {'info_hash': f'{i:040x}', 'title': f'T{i}.1080p', 'seeds': 10,
             'quality': {'label': '1080p', 'score': 3}, 'size_bytes': 1,
             'source_name': 'S'}
            for i in range(5)]
        mock_prw.return_value = [
            {'info_hash': f'{i + 100:040x}', 'title': f'P{i}.2160p',
             'seeds': 0, 'quality': {'label': '2160p', 'score': 4},
             'size_bytes': 1, 'source_name': 'X', 'origin': 'prowlarr'}
            for i in range(5)]
        mock_service.return_value = ('torbox', 'k')
        mock_check.return_value = {}
        search_torrents('tt1234567', title='Movie', annotate_cache=True)
        probed = mock_check.call_args[0][0]
        assert probed[0] == f'{0:040x}'      # torrentio top first
        assert probed[1] == f'{100:040x}'    # then prowlarr top
        assert probed[2] == f'{1:040x}'


class TestCheckCacheTbNotProbedSignal:
    """_check_cache_tb must tell callers when it silently declined to
    probe (throttle/breaker) so all-None is never misread as a clean
    'confirmed uncached' verdict."""

    def test_rate_cap_sets_flag(self, monkeypatch):
        import utils.search as s
        s._reset_tb_probe_state()
        monkeypatch.setattr(s, '_TB_PROBE_MAX_PER_MIN', 0)
        stats = {}
        out = s._check_cache_tb(['a' * 40], 'key', _stats=stats)
        assert out == {'a' * 40: None}
        assert stats.get('tb_not_probed') is True
        s._reset_tb_probe_state()

    def test_auth_block_sets_flag(self, monkeypatch):
        import time as _time
        import utils.search as s
        s._reset_tb_probe_state()
        monkeypatch.setattr(s, '_tb_auth_block_until',
                            _time.monotonic() + 1000)
        stats = {}
        out = s._check_cache_tb(['b' * 40], 'key', _stats=stats)
        assert out == {'b' * 40: None}
        assert stats.get('tb_not_probed') is True
        s._reset_tb_probe_state()

    def test_rate_cap_is_transient(self, monkeypatch):
        import utils.search as s
        s._reset_tb_probe_state()
        monkeypatch.setattr(s, '_TB_PROBE_MAX_PER_MIN', 0)
        stats = {}
        s._check_cache_tb(['a' * 40], 'key', _stats=stats)
        assert stats.get('tb_unavailable') is True
        s._reset_tb_probe_state()

    def test_auth_block_is_not_transient(self, monkeypatch):
        # A dead key won't fix itself on a retry.
        import time as _time
        import utils.search as s
        s._reset_tb_probe_state()
        monkeypatch.setattr(s, '_tb_auth_block_until', _time.monotonic() + 1000)
        stats = {}
        s._check_cache_tb(['b' * 40], 'key', _stats=stats)
        assert not stats.get('tb_unavailable')
        s._reset_tb_probe_state()

    @pytest.mark.parametrize('failure,transient', [
        (urllib.error.HTTPError('https://t', 503, 'Unavailable', {}, None), True),
        (urllib.error.HTTPError('https://t', 429, 'Too Many', {}, None), True),
        (urllib.error.URLError('Connection refused'), True),
        (TimeoutError('timed out'), True),
        (http.client.IncompleteRead(b''), True),
        (urllib.error.HTTPError('https://t', 404, 'Not Found', {}, None), False),
        (urllib.error.HTTPError('https://t', 401, 'Unauthorized', {}, None), False),
    ])
    @patch('urllib.request.urlopen')
    def test_http_failures_classified(self, mock_urlopen, failure, transient):
        import utils.search as s
        s._reset_tb_probe_state()
        mock_urlopen.side_effect = failure
        stats = {}
        assert s._check_cache_tb(['c' * 40], 'key', _stats=stats) == {'c' * 40: None}
        assert stats.get('tb_not_probed') is True
        assert bool(stats.get('tb_unavailable')) is transient
        s._reset_tb_probe_state()

    @patch('urllib.request.urlopen')
    def test_rate_limit_in_body_is_transient(self, mock_urlopen):
        # TorBox reports some rate limits in the body (as the add path
        # already handles), not as a 429.
        import io
        import utils.search as s
        s._reset_tb_probe_state()
        mock_urlopen.side_effect = urllib.error.HTTPError(
            'https://t', 400, 'Bad Request', {},
            io.BytesIO(b'{"success": false, "detail": "Rate limit exceeded"}'))
        stats = {}
        s._check_cache_tb(['d' * 40], 'key', _stats=stats)
        assert stats.get('tb_unavailable') is True
        s._reset_tb_probe_state()
        mock_urlopen.side_effect = None
        mock_urlopen.return_value = _mock_urlopen_response(
            {'success': False, 'error': 'RATE_LIMIT', 'detail': 'slow down'})
        stats = {}
        s._check_cache_tb(['e' * 40], 'key', _stats=stats)
        assert stats.get('tb_unavailable') is True
        s._reset_tb_probe_state()

    def test_check_debrid_cache_forwards_stats(self, monkeypatch):
        import utils.search as s
        seen = {}

        def _fake_tb(hashes, api_key, _stats=None):
            seen['stats'] = _stats
            return {h: None for h in hashes}
        monkeypatch.setattr(s, '_check_cache_tb', _fake_tb)
        stats = {}
        s.check_debrid_cache(['c' * 40], service='torbox', api_key='k',
                             _stats=stats)
        assert seen['stats'] is stats


class TestUrllibGetErrorLogging:

    def test_http_error_status_code_logged(self, caplog, monkeypatch):
        import io
        import logging
        import urllib.error
        import utils.search as s

        def _raise(req, timeout=None):
            raise urllib.error.HTTPError(
                'http://prowlarr:9696/api', 401, 'Unauthorized', {},
                io.BytesIO(b''))
        monkeypatch.setattr(s.urllib.request, 'urlopen', _raise)
        with caplog.at_level(logging.WARNING):
            out = s._urllib_get('http://prowlarr:9696/api?x=1')
        assert out is None
        assert any('401' in rec.message for rec in caplog.records)


class TestFindExistingTorrentId:
    """Id of a torrent already in the account, for handing a re-dropped
    duplicate to the blackhole monitor.  Only a usable copy counts."""

    def setup_method(self):
        from utils.search import invalidate_existing_hashes_cache
        invalidate_existing_hashes_cache()

    teardown_method = setup_method

    def test_torbox_ready_copy_preferred_over_expired(self):
        from utils.search import find_existing_torrent_id
        rows = [{'id': 1, 'hash': 'AB' * 20, 'download_state': 'expired'},
                {'id': 2, 'hash': 'ab' * 20, 'download_state': 'cached'}]
        with patch('utils.search._tb_mylist_rows', return_value=rows):
            assert find_existing_torrent_id('torbox', 'k', 'AB' * 20) == '2'


    def test_realdebrid_downloaded_copy(self):
        from utils.search import find_existing_torrent_id
        rows = [{'id': 'X1', 'hash': 'cd' * 20, 'status': 'magnet_error'},
                {'id': 'X2', 'hash': 'cd' * 20, 'status': 'downloaded'}]
        with patch('utils.search._urllib_get', return_value=rows):
            assert find_existing_torrent_id('realdebrid', 'k', 'cd' * 20) == 'X2'

    def test_alldebrid_ready_copy(self):
        from utils.search import find_existing_torrent_id
        data = {'status': 'success', 'data': {'magnets': [
            {'id': 77, 'hash': 'ef' * 20, 'status': 'Ready'}]}}
        with patch('utils.search._urllib_get', return_value=data):
            assert find_existing_torrent_id('alldebrid', 'k', 'ef' * 20) == '77'

    def test_alldebrid_errored_copy_is_dead(self):
        # AllDebrid's status text is free-form, but statusCode 5+ is an
        # error ("not downloaded in 20 min", "no peer", ...); 0-3 is still
        # in progress and must never be reported failed.
        from utils.search import find_existing_torrent_id
        data = {'status': 'success', 'data': {'magnets': [
            {'id': 5, 'hash': 'aa' * 20, 'status': 'Not downloaded in 20 min', 'statusCode': 7},
            {'id': 6, 'hash': 'bb' * 20, 'status': 'Downloading', 'statusCode': 1}]}}
        with patch('utils.search._urllib_get', return_value=data):
            assert find_existing_torrent_id('alldebrid', 'k2', 'aa' * 20) is False
            assert find_existing_torrent_id('alldebrid', 'k2', 'bb' * 20) is None

    def test_not_present_or_unlistable_is_none(self):
        from utils.search import find_existing_torrent_id
        with patch('utils.search._tb_mylist_rows', return_value=[]):
            assert find_existing_torrent_id('torbox', 'k', 'ab' * 20) is None
        with patch('utils.search._tb_mylist_rows', return_value=None):
            assert find_existing_torrent_id('torbox', 'k2', 'ab' * 20) is None
        assert find_existing_torrent_id('torbox', '', 'ab' * 20) is None
        assert find_existing_torrent_id('premiumize', 'k', 'ab' * 20) is None

    def test_burst_of_lookups_lists_once(self):
        # A Sonarr burst of N duplicates must not list the account N times.
        from utils.search import find_existing_torrent_id
        rows = [{'id': i, 'hash': f'{i:040x}', 'download_state': 'cached'} for i in range(5)]
        with patch('utils.search._tb_mylist_rows', return_value=rows) as listing:
            for i in range(5):
                assert find_existing_torrent_id('torbox', 'k', f'{i:040x}') == str(i)
        assert listing.call_count == 1

    def test_only_dead_copies_is_false_not_none(self):
        # False = "listed, and the only copies are unusable" (the blackhole
        # reports the grab failed); None = absent or unknown (it doesn't).
        from utils.search import find_existing_torrent_id
        rows = [{'id': 1, 'hash': 'ab' * 20, 'download_state': 'expired'}]
        with patch('utils.search._tb_mylist_rows', return_value=rows):
            assert find_existing_torrent_id('torbox', 'k', 'ab' * 20) is False
            assert find_existing_torrent_id('torbox', 'k', 'cd' * 20) is None

    @pytest.mark.parametrize('service, field, state', [
        ('torbox', 'download_state', 'downloading'),
        ('torbox', 'download_state', 'stalled (no seeds)'),
        ('realdebrid', 'status', 'waiting_files_selection'),
        ('realdebrid', 'status', 'downloading'),
        ('alldebrid', 'status', 'Downloading'),
    ])
    def test_in_progress_copy_is_not_reported_dead(self, service, field, state):
        # A download zurgarr may be in the middle of must never make the
        # blackhole tell the arr the grab failed.
        from utils.search import find_existing_torrent_id
        row = {'id': 1, 'hash': 'ab' * 20, field: state}
        if service == 'torbox':
            ctx = patch('utils.search._tb_mylist_rows', return_value=[row])
        elif service == 'realdebrid':
            ctx = patch('utils.search._urllib_get', return_value=[row])
        else:
            ctx = patch('utils.search._urllib_get', return_value={
                'status': 'success', 'data': {'magnets': [row]}})
        with ctx:
            assert find_existing_torrent_id(service, 'k', 'ab' * 20) is None

    def test_realdebrid_dead_copy_is_false(self):
        from utils.search import find_existing_torrent_id
        with patch('utils.search._urllib_get',
                   return_value=[{'id': 'X', 'hash': 'ab' * 20, 'status': 'magnet_error'}]):
            assert find_existing_torrent_id('realdebrid', 'k', 'ab' * 20) is False


class TestReleaseLanguages:
    """Which audio languages a release says it has: Torrentio's flags line
    (``flag_languages``) and the language words scene names carry
    (``release_languages``).  Neither: untagged — the arr reads that as the
    title's original language."""

    @pytest.mark.parametrize('text, langs, multi', [
        ('Baby.Reindeer.S01.COMPLETE.1080p.WEBRip.x265-PGW\nfile.mkv\n👤 77 💾 195 MB ⚙️ ThePirateBay',
         set(), False),
        ('Baby.Reindeer.S01.ITA.ENG.2160p.NF.WEB-DL\nfile.mkv\n👤 3 ⚙️ ilCorSaRoNeRo\n🇬🇧 / 🇮🇹',
         {'English', 'Italian'}, False),
        ('Baby.Reindeer.2024.S01.MULTI.2160p.WEB-DL\nS01/x.mkv\n👤 25 ⚙️ TorrentGalaxy\nMulti Audio / 🇬🇧',
         {'English'}, True),
        ('Movie.2020.1080p\nx\n🇫🇷 / 🇧🇷', {'French', 'Portuguese (Brazil)'}, False),
        ('RRR.2022.1080p.WEB\nx\n🇮🇳', {'Indian'}, False),
        # flags after "Multi Subs" are subtitle languages
        ('[Erai-raws] Sousou no Frieren - 01 [1080p][Multiple Subtitle]\nx\n👤 49 ⚙️ NyaaSi\n'
         'Multi Subs / 🇬🇧 / 🇷🇺 / 🇮🇹', set(), False),
        # …and so are flags Torrentio made of a subtitle tag
        ('Johnny.English.2003.SWESUB.1080p.BluRay\nx\n🇸🇪', set(), False),
        ('Dune.Part.Two.2024.FANSUB.VOSTFR.1080p\nx\n🇫🇷', set(), False),
        # a multi-track copy (three or more audio flags) holds the original
        ('Your.Name.2016.2160p.HMAX.WEB-DL\nx\n🇬🇧 / 🇫🇷 / 🇩🇪 / 🇮🇹', {'English', 'French', 'German', 'Italian'}, True),
    ])
    def test_flag_languages(self, text, langs, multi):
        from utils.search import flag_languages
        assert flag_languages(text) == (frozenset(langs), multi)

    @pytest.mark.parametrize('name, title, langs, multi', [
        ('Das.Boot.1981.GERMAN.1080p.BluRay.x264-GRP', 'Das Boot', {'German'}, False),
        ('Das.Boot.1981.MULTi.1080p.BluRay.x264-GRP', 'Das Boot', set(), True),
        ('Baby.Reindeer.S01.ITA.ENG.2160p.NF.WEB-DL', 'Baby Reindeer', {'Italian', 'English'}, False),
        ('Олененок / Baby Reindeer / Сезон: 1 [2024 WEB-DL 1080p]', 'Baby Reindeer', {'Cyrillic'}, False),
        ('Greyhound.2020.1080p.WEBRip.x264-GRP', 'Greyhound', set(), False),
        ('Germany.Year.Zero.1948.1080p.BluRay', 'Germany Year Zero', set(), False),
        # a language word in the title itself isn't a tag
        ('The.Italian.Job.2003.1080p.BluRay.x264', 'The Italian Job', set(), False),
        ('The.Italian.Job.2003.FRENCH.1080p.BluRay', 'The Italian Job', {'French'}, False),
        ('The.Italian.Job.2003.ITALIAN.1080p.BluRay', 'The Italian Job', {'Italian'}, False),
        # subtitle languages aren't audio
        ('Parasite 2019 1080p [Eng Subs]', 'Parasite', set(), False),
        ('Movie.2023.1080p.Sub.ITA', 'Movie', set(), False),
        ('Amelie 2001 English subs BluRay Rip', 'Amelie', set(), False),
        ('City Of God (2002) - English Hardcoded Subs', 'City Of God', set(), False),
        ('Pathaan 2023 1080p Hindi WEB-DL ESub', 'Pathaan', {'Indian'}, False),
        # German DL is German plus the original; WEB-DL isn't
        ('Oppenheimer.2023.IMAX.German.DTSD.DL.2160p.Remux-QfG', 'Oppenheimer', {'German'}, True),
        ('Oppenheimer.2023.1080p.WEB-DL.x264', 'Oppenheimer', set(), False),
        ('Your.Name.2016.BDRemux Ita Eng Jap x265-NAHOM', 'Your Name', {'Italian', 'English', 'Japanese'}, False),
        ('RRR.2022.1080p.TELUGU.WEB-DL', 'RRR', {'Indian'}, False),
        ('RRR.2022.2160p.Malayalam.WEB-DL', 'RRR', {'Indian'}, False),
        # a Russian tracker's multi-track copy that keeps the original
        ('Сёгун / Shogun [S01] MVO (LostFilm) + Original', 'Shogun', {'Cyrillic'}, True),
        # RAW: the untouched original audio (here with Russian subtitles)
        ('Игра в кальмара / Squid Game / Сезон: 1 [2021 WEBRip] [RAW] [1080p] + Sub Rus',
         'Squid Game', {'Cyrillic'}, True),
        # a scene group named like a language isn't a tag
        ('Movie.2020.1080p.BluRay.x264-RUS', 'Movie', set(), False),
    ])
    def test_release_languages(self, name, title, langs, multi):
        from utils.search import release_languages
        assert release_languages(name, title) == (frozenset(langs), multi)

    @patch('utils.search._urllib_get')
    def test_torrentio_results_carry_their_flags(self, mock_get, monkeypatch):
        monkeypatch.setenv('TORRENTIO_URL', 'https://torrentio.strem.fun')
        mock_get.return_value = {'streams': [
            {'infoHash': 'a' * 40,
             'title': 'Show.S01.MULTI.1080p.WEB\nx.mkv\n👤 3 💾 4 GB ⚙️ X\nMulti Audio / 🇬🇧 / 🇮🇹'},
            {'infoHash': 'b' * 40, 'title': 'Show.S01.1080p.WEB-GRP\nx.mkv\n👤 9 💾 2 GB ⚙️ Y'},
        ]}
        results = search_torrentio('tt1234567', media_type='series', season=1, episode=1)
        assert results[0]['languages'] == ['English', 'Italian']
        assert results[0]['multi'] is True
        assert results[1]['languages'] == [] and results[1]['multi'] is False


class TestLanguageMatches:
    """A release language matches a wanted one by base name (🇲🇽 Latino is
    Spanish) or family (🇮🇳 is any Indian language, Cyrillic any Cyrillic-
    script one)."""

    @pytest.mark.parametrize('lang, wanted, ok', [
        ('Spanish (Latino)', {'Spanish'}, True),
        ('Portuguese (Brazil)', {'Portuguese'}, True),
        ('Portuguese', {'Portuguese (Brazil)'}, True),
        ('Indian', {'Telugu'}, True),
        ('Indian', {'English'}, False),
        ('Cyrillic', {'Ukrainian'}, True),
        ('Cyrillic', {'English'}, False),
        ('Chinese', {'Cantonese'}, True),
        ('French', {'English', 'Korean'}, False),
        ('english', {'English'}, True),
    ])
    def test_matches(self, lang, wanted, ok):
        from utils.search import language_matches
        assert language_matches(lang, wanted) is ok
