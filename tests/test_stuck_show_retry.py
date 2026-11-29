"""The Stuck tab's Retry for a show: a Sonarr search for the show's missing
episodes, the counterpart of the Radarr search a movie's Retry triggers."""

import base64
import datetime
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from utils.arr_client import ArrUnavailable, SonarrClient
from utils.status_server import StatusHandler


def _iso(days):
    t = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days)
    return t.strftime('%Y-%m-%dT%H:%M:%SZ')


def _ep(i, season=1, monitored=True, has_file=False, aired=-30):
    return {'id': i, 'seasonNumber': season, 'episodeNumber': i, 'monitored': monitored,
            'hasFile': has_file, 'airDateUtc': None if aired is None else _iso(aired)}


@pytest.fixture
def sonarr(monkeypatch):
    c = SonarrClient('http://sonarr:8989', 'test-key')
    c.posted = []
    monkeypatch.setattr(c, '_post', lambda path, body=None, **k: c.posted.append((path, body)) or {'id': 99})
    return c


def _library(monkeypatch, c, series, episodes):
    monkeypatch.setattr(c, 'get_all_series', lambda strict=False: series)
    monkeypatch.setattr(c, 'get_episodes', lambda sid, strict=False: episodes)


SHOW = {'id': 7, 'title': 'The Show', 'tmdbId': 1, 'monitored': True}


class TestSearchMissingEpisodes:
    def test_searches_only_monitored_aired_missing_regular_episodes(self, sonarr, monkeypatch):
        _library(monkeypatch, sonarr, [SHOW], [
            _ep(1),                          # wanted
            _ep(2, has_file=True),           # has a file
            _ep(3, monitored=False),         # the user unmonitored it
            _ep(4, aired=+7),                # not out yet
            _ep(5, aired=None),              # no air date
            _ep(6, season=0),                # a special
            _ep(8),                          # wanted
        ])
        r = sonarr.search_missing_episodes('the show')          # title match ignores case
        assert r['status'] == 'sent' and r['searched_count'] == 2 and r['command_id'] == 99
        assert sonarr.posted == [('/api/v3/command', {'name': 'EpisodeSearch', 'episodeIds': [1, 8]})]

    def test_many_missing_episodes_go_out_in_chunks_never_as_a_series_search(self, sonarr, monkeypatch):
        """A SeriesSearch names no episodes, so Sonarr would also search
        specials and upgrades: a long list is several EpisodeSearch commands."""
        n = SonarrClient._MISSING_SEARCH_CHUNK * 2 + 1
        _library(monkeypatch, sonarr, [SHOW], [_ep(i) for i in range(1, n + 1)] + [_ep(900, season=0), _ep(901, has_file=True)])
        r = sonarr.search_missing_episodes('The Show')
        assert r['status'] == 'sent' and r['searched_count'] == n
        assert [b['name'] for _p, b in sonarr.posted] == ['EpisodeSearch'] * 3
        ids = [i for _p, b in sonarr.posted for i in b['episodeIds']]
        assert ids == list(range(1, n + 1))
        assert max(len(b['episodeIds']) for _p, b in sonarr.posted) == SonarrClient._MISSING_SEARCH_CHUNK

    def test_a_chunk_that_fails_reports_what_went_out(self, sonarr, monkeypatch):
        n = SonarrClient._MISSING_SEARCH_CHUNK + 5
        _library(monkeypatch, sonarr, [SHOW], [_ep(i) for i in range(1, n + 1)])
        answers = iter([{'id': 99}, None])
        monkeypatch.setattr(sonarr, '_post', lambda *a, **k: next(answers))
        r = sonarr.search_missing_episodes('The Show')
        assert r['status'] == 'sent' and r['searched_count'] == SonarrClient._MISSING_SEARCH_CHUNK
        assert f'of {n} missing' in r['message']

    def test_nothing_missing_searches_nothing(self, sonarr, monkeypatch):
        _library(monkeypatch, sonarr, [SHOW], [_ep(1, has_file=True)])
        r = sonarr.search_missing_episodes('The Show')
        assert r['status'] == 'nothing' and sonarr.posted == []

    def test_unmonitored_series_is_left_alone(self, sonarr, monkeypatch):
        _library(monkeypatch, sonarr, [dict(SHOW, monitored=False)], [_ep(1)])
        r = sonarr.search_missing_episodes('The Show')
        assert r['status'] == 'nothing' and 'unmonitored' in r['message'] and sonarr.posted == []

    def test_series_not_in_sonarr_is_an_error_and_never_added(self, sonarr, monkeypatch):
        _library(monkeypatch, sonarr, [SHOW], [_ep(1)])
        r = sonarr.search_missing_episodes('Another Show')
        assert r['status'] == 'error' and 'not in Sonarr' in r['message'] and sonarr.posted == []

    @pytest.mark.parametrize('asked', ['The Show (2020)', 'the-show', 'Thé Show!'])
    def test_a_differently_written_title_still_matches_one_series(self, sonarr, monkeypatch, asked):
        _library(monkeypatch, sonarr, [SHOW, dict(SHOW, id=8, title='Other')], [_ep(1)])
        r = sonarr.search_missing_episodes(asked)
        assert r['status'] == 'sent' and 'The Show' in r['message']

    def test_two_series_with_the_same_normalised_name_are_not_guessed(self, sonarr, monkeypatch):
        _library(monkeypatch, sonarr, [dict(SHOW, title='The Show!'), dict(SHOW, id=8, title='The-Show')], [_ep(1)])
        r = sonarr.search_missing_episodes('the show')
        assert r['status'] == 'error' and sonarr.posted == []

    @pytest.mark.parametrize('pref,called', [(True, 'debrid'), (False, 'local'), (None, None)])
    def test_routing_preference_is_applied_like_the_season_search(self, sonarr, monkeypatch, pref, called):
        _library(monkeypatch, sonarr, [SHOW], [_ep(1)])
        seen = []
        monkeypatch.setattr(sonarr, '_ensure_debrid_routing', lambda s: seen.append('debrid') or s)
        monkeypatch.setattr(sonarr, '_ensure_local_routing', lambda s: seen.append('local') or s)
        assert sonarr.search_missing_episodes('The Show', prefer_debrid=pref)['status'] == 'sent'
        assert seen == ([called] if called else [])

    def test_routing_is_untouched_when_nothing_is_searched(self, sonarr, monkeypatch):
        _library(monkeypatch, sonarr, [SHOW], [_ep(1, has_file=True)])
        monkeypatch.setattr(sonarr, '_ensure_debrid_routing', lambda s: (_ for _ in ()).throw(AssertionError('routed')))
        assert sonarr.search_missing_episodes('The Show', prefer_debrid=True)['status'] == 'nothing'

    @pytest.mark.parametrize('broken', ['series', 'episodes'])
    def test_sonarr_not_answering_is_an_error(self, sonarr, monkeypatch, broken):
        def boom(*a, **k):
            raise ArrUnavailable('down')
        _library(monkeypatch, sonarr, [SHOW], [_ep(1)])
        monkeypatch.setattr(sonarr, 'get_all_series' if broken == 'series' else 'get_episodes', boom)
        r = sonarr.search_missing_episodes('The Show')
        assert r['status'] == 'error' and sonarr.posted == []

    def test_failed_command_is_an_error(self, sonarr, monkeypatch):
        _library(monkeypatch, sonarr, [SHOW], [_ep(1)])
        monkeypatch.setattr(sonarr, '_post', lambda *a, **k: None)
        assert sonarr.search_missing_episodes('The Show')['status'] == 'error'


AUTH = {'Authorization': 'Basic ' + base64.b64encode(b'u:p').decode()}


@pytest.fixture
def server():
    StatusHandler.auth_credentials = 'u:p'
    StatusHandler.status_data_ref = None
    StatusHandler.trusted_origins = frozenset()
    srv = ThreadingHTTPServer(('127.0.0.1', 0), StatusHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f'127.0.0.1:{srv.server_address[1]}'
    srv.shutdown()
    StatusHandler.auth_credentials = None


def _post(host, body):
    req = urllib.request.Request(f'http://{host}/api/library/download', data=json.dumps(body).encode(),
                                 method='POST', headers={'Content-Type': 'application/json', **AUTH})
    try:
        resp = urllib.request.urlopen(req, timeout=5)
        return resp.status, json.loads(resp.read() or b'{}')
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'{}')


class TestDownloadEndpointMissing:
    def _client(self, monkeypatch, result):
        import utils.arr_client as ac
        calls = []

        class Fake:
            def search_missing_episodes(self, title, tmdb_id=None, prefer_debrid=None):
                calls.append(('missing', title, tmdb_id))
                return result

            def ensure_and_search(self, *a, **k):
                calls.append(('ensure', a, k))
                return {'status': 'sent'}
        monkeypatch.setattr(ac, 'get_download_service', lambda media_type: (Fake(), 'sonarr'))
        return calls

    def test_show_with_missing_true_searches_missing_episodes(self, server, monkeypatch):
        calls = self._client(monkeypatch, {'status': 'sent', 'searched_count': 3})
        status, body = _post(server, {'title': 'The Show', 'type': 'show', 'missing': True})
        assert status == 200 and body['searched_count'] == 3
        assert calls == [('missing', 'The Show', None)]

    def test_nothing_to_search_is_not_an_error(self, server, monkeypatch):
        self._client(monkeypatch, {'status': 'nothing', 'message': 'x'})
        assert _post(server, {'title': 'The Show', 'type': 'show', 'missing': True})[0] == 200

    def test_error_result_is_a_400(self, server, monkeypatch):
        self._client(monkeypatch, {'status': 'error', 'message': 'The Show is not in Sonarr'})
        status, body = _post(server, {'title': 'The Show', 'type': 'show', 'missing': True})
        assert status == 400 and body['message'] == 'The Show is not in Sonarr'

    @pytest.mark.parametrize('service', ['overseerr', None])
    def test_without_sonarr_a_show_retry_is_nothing_not_an_error(self, server, monkeypatch, service):
        """Overseerr-only (or no service): the Stuck Retry must not end in an
        error toast about seasons — nothing to search, the next scan retries."""
        import utils.arr_client as ac
        client = object() if service else None
        monkeypatch.setattr(ac, 'get_download_service', lambda media_type: (client, service))
        status, body = _post(server, {'title': 'The Show', 'type': 'show', 'missing': True})
        assert status == 200 and body['status'] == 'nothing' and 'Sonarr is not set up' in body['message']

    def test_missing_flag_never_applies_to_a_movie(self, server, monkeypatch):
        import utils.arr_client as ac
        monkeypatch.setattr(ac, 'get_download_service', lambda media_type: (None, None))
        status, body = _post(server, {'title': 'The Film', 'type': 'movie', 'missing': True})
        assert status == 400 and 'No download service' in body['error']

    @pytest.mark.parametrize('missing', [None, False, 'true', 1])
    def test_only_a_real_true_switches_the_mode(self, server, monkeypatch, missing):
        """Without `missing: true` the endpoint still demands season + episodes."""
        calls = self._client(monkeypatch, {'status': 'sent'})
        body = {'title': 'The Show', 'type': 'show'}
        if missing is not None:
            body['missing'] = missing
        status, resp = _post(server, body)
        assert status == 400 and 'season and episodes required' in resp['error'] and calls == []


def test_stuck_retry_script_searches_shows_too():
    from utils import activity_page
    src = open(activity_page.__file__, encoding='utf-8').read()
    fn = src[src.index('function stuckRetry(it){'):src.index('function stuckBlock(it){')]
    assert "{title:it.title,type:'show',missing:true}" in fn
    assert "{title:it.title,type:'movie'}" in fn
    assert "isMovie&&it.title" not in fn          # the search is no longer movie-only
    assert "d.status==='nothing'" in fn           # "nothing to search" is not shown as a failure
