"""Scoped debrid deletion (audit finding #2, CRITICAL data loss).

The TV 'mixed' prefer-local toggle deleted EVERY torrent matching
title+year — including sole copies of debrid-only episodes — seconds
after triggering an async Sonarr search that takes minutes to hours.
Torrents must only be deleted when every episode they claim has a local
copy; unparseable claims fail closed (kept)."""
import json
import threading

import pytest

from utils.debrid_client import filter_safe_torrent_deletes, _torrent_episode_claim


def _m(filename, tid='1'):
    return {'id': tid, 'filename': filename, 'hash': '', 'parsed_title': '',
            'year': None, 'service': 'realdebrid'}


class TestTorrentEpisodeClaim:
    def test_single_episode(self):
        seasons, eps = _torrent_episode_claim('Show.S01E06.1080p.WEB.mkv')
        assert eps == {(1, 6)}

    def test_multi_episode(self):
        _, eps = _torrent_episode_claim('Show.S01E04E05.mkv')
        assert eps == {(1, 4), (1, 5)}

    def test_episode_range(self):
        _, eps = _torrent_episode_claim('Show.S01E04-E06.mkv')
        assert eps == {(1, 4), (1, 5), (1, 6)}

    def test_season_pack(self):
        seasons, eps = _torrent_episode_claim('Show.S01.1080p.Complete')
        assert seasons == {1}
        assert eps == set()

    def test_season_word(self):
        seasons, _ = _torrent_episode_claim('Show Season 2 720p')
        assert seasons == {2}

    def test_season_range(self):
        seasons, _ = _torrent_episode_claim('Show.S01-S03.1080p')
        assert seasons == {1, 2, 3}

    def test_unparseable_is_whole_show(self):
        seasons, eps = _torrent_episode_claim('Show Complete Collection 1080p')
        assert seasons == set() and eps == set()

    def test_bare_season_range_two_digit(self):
        """Fix-round-1 CRITICAL 1: 'S01-03' (no second S) must be a season
        range, NEVER an episode claim of E03."""
        seasons, eps = _torrent_episode_claim('The.Wire.S01-03.1080p')
        assert seasons >= {1, 2, 3}
        assert eps == set()

    def test_bare_season_range_single_digit(self):
        seasons, eps = _torrent_episode_claim('Show.S1-3.1080p')
        assert seasons >= {1, 2, 3}
        assert eps == set()

    def test_cross_season_episode_span_covers_both_seasons(self):
        """Fix-round-1 CRITICAL 2: a cross-season episode range must
        season-wide-block every season it touches, since the middle
        episodes (S01E21-24, S02E01-04) are never named explicitly."""
        seasons, eps = _torrent_episode_claim('Show.S01E20-S02E05.mkv')
        assert 1 in seasons and 2 in seasons
        assert eps == {(1, 20), (2, 5)}

    def test_year_titled_show_still_parses_episode(self):
        _, eps = _torrent_episode_claim('1923.S01E06.mkv')
        assert eps == {(1, 6)}

    def test_same_season_sxxeyy_span_season_blocks(self):
        """Fix-round-2: 'S04E01-S04E10' is two separate _EP_GROUP_RE
        matches ({(4,1),(4,10)}) with the middle (E2-E9) unclaimed, and
        being same-season the round-1 cross-season widening never
        triggers — a dedicated SxxEyy-SxxEzz pattern must season-block
        the whole season regardless."""
        seasons, eps = _torrent_episode_claim('Show.S04E01-S04E10.mkv')
        assert 4 in seasons
        assert eps == {(4, 1), (4, 10)}

    def test_cross_season_sxxeyy_span_still_covers_both_seasons(self):
        """Fix-round-2 regression: the new SxxEyy-SxxEzz pattern must not
        disturb the round-1 cross-season widening."""
        seasons, _ = _torrent_episode_claim('Show.S01E20-S02E05.mkv')
        assert 1 in seasons and 2 in seasons

    def test_single_season_explicit_range_has_no_season_wide_block(self):
        """Fix-round-2 regression: a plain single-season explicit range
        (S01E04-E06, no repeated 'S') must NOT be season-blocked — it
        stays a precise, fully-deletable episode claim when all its
        episodes are safe."""
        seasons, eps = _torrent_episode_claim('Show.S01E04-E06.mkv')
        assert eps == {(1, 4), (1, 5), (1, 6)}
        assert seasons == set()

    def test_disjoint_season_only_claims_fill_gap(self):
        """Audit finding #4: 'Show.S01.S03.Complete' has two season-only
        claims (1 and 3) with no episode detail — the middle season (2)
        of what is really a 1-3 pack must not be left unclaimed/
        unprotected."""
        seasons, eps = _torrent_episode_claim('Show.S01.S03.Complete')
        assert seasons >= {1, 2, 3}
        assert eps == set()

    def test_space_separated_disjoint_seasons_fill_gap(self):
        seasons, eps = _torrent_episode_claim('Show S01 S03')
        assert seasons >= {1, 2, 3}
        assert eps == set()

    def test_separator_mangled_season_range_fills_gap(self):
        """'S01_S03' doesn't match the dedicated 'S01-S03' range regex
        (underscore, not hyphen) and falls through to two independent
        season-only matches — still must be gap-filled."""
        seasons, eps = _torrent_episode_claim('Show.S01_S03.Complete')
        assert seasons >= {1, 2, 3}
        assert eps == set()

    def test_single_episode_claim_unaffected_by_gap_fill(self):
        """Regression: a plain single-episode release must not trip the
        new gap-fill logic (it has zero season-only claims)."""
        seasons, eps = _torrent_episode_claim('Show.S01E01.mkv')
        assert eps == {(1, 1)}
        assert seasons == set()


class TestFilterSafeTorrentDeletes:
    def test_duplicate_episode_deletable(self):
        deletable, kept = filter_safe_torrent_deletes(
            [_m('Show.S01E02.mkv')], unsafe_episodes={(1, 6), (1, 7)})
        assert len(deletable) == 1 and kept == []

    def test_sole_copy_episode_kept(self):
        deletable, kept = filter_safe_torrent_deletes(
            [_m('Show.S01E06.mkv')], unsafe_episodes={(1, 6)})
        assert deletable == [] and len(kept) == 1
        assert 'S01E06' in kept[0]['kept_reason']

    def test_season_pack_spanning_unsafe_kept(self):
        deletable, kept = filter_safe_torrent_deletes(
            [_m('Show.S01.Complete.mkv')], unsafe_episodes={(1, 8)})
        assert deletable == [] and len(kept) == 1

    def test_season_pack_of_safe_season_deletable(self):
        deletable, kept = filter_safe_torrent_deletes(
            [_m('Show.S02.Complete.mkv')], unsafe_episodes={(1, 8)})
        assert len(deletable) == 1 and kept == []

    def test_unparseable_kept_when_any_unsafe(self):
        deletable, kept = filter_safe_torrent_deletes(
            [_m('Show Complete Collection')], unsafe_episodes={(3, 1)})
        assert deletable == [] and len(kept) == 1

    def test_unparseable_deletable_when_no_unsafe(self):
        deletable, kept = filter_safe_torrent_deletes(
            [_m('Show Complete Collection')], unsafe_episodes=set())
        assert len(deletable) == 1 and kept == []

    def test_bare_season_range_pack_kept_when_spanned_season_unsafe(self):
        """Fix-round-1 CRITICAL 1 regression: an 'S01-03' bare-range pack
        must be kept when a later season in the range has an unsafe
        episode — not treated as an (incorrect) E03 episode claim."""
        deletable, kept = filter_safe_torrent_deletes(
            [_m('Show.S01-03.1080p')], unsafe_episodes={(3, 5)})
        assert deletable == [] and len(kept) == 1

    def test_cross_season_episode_span_blocks_unnamed_middle_episodes(self):
        """Fix-round-1 CRITICAL 2 regression: neither an unsafe episode in
        the first season's unnamed tail nor the second season's unnamed
        head may be deleted alongside a 'S01E20-S02E05' release."""
        deletable1, kept1 = filter_safe_torrent_deletes(
            [_m('Show.S01E20-S02E05.mkv')], unsafe_episodes={(1, 22)})
        assert deletable1 == [] and len(kept1) == 1

        deletable2, kept2 = filter_safe_torrent_deletes(
            [_m('Show.S01E20-S02E05.mkv')], unsafe_episodes={(2, 3)})
        assert deletable2 == [] and len(kept2) == 1

    def test_same_season_sxxeyy_span_kept_when_middle_episode_unsafe(self):
        """Fix-round-2: 'S04E01-S04E10' must be kept when the unnamed
        middle (E5) is the sole debrid copy — it's a single-season claim
        so round-1's cross-season widening alone would miss this."""
        deletable, kept = filter_safe_torrent_deletes(
            [_m('Show.S04E01-S04E10.mkv')], unsafe_episodes={(4, 5)})
        assert deletable == [] and len(kept) == 1

    def test_disjoint_season_pack_kept_when_gap_season_unsafe(self):
        """Audit finding #4: 'Show.S01.S03.Complete' claims seasons {1,3}
        on the surface, but season 2 (in the gap) must be protected too —
        the pack is kept when a season-2 episode is unsafe, even though
        2 is never literally named in the release."""
        deletable, kept = filter_safe_torrent_deletes(
            [_m('Show.S01.S03.Complete')], unsafe_episodes={(2, 4)})
        assert deletable == [] and len(kept) == 1

    def test_audit_regression_scenario(self):
        """S1E1-5 both-source, S1E6-8 debrid-only: nothing backing E6-8
        may be deleted."""
        matches = [
            _m('Show.S01E01.mkv', '1'), _m('Show.S01E02.mkv', '2'),
            _m('Show.S01E06.mkv', '6'), _m('Show.S01E07E08.mkv', '7'),
            _m('Show.S01.Pack.mkv', 'p'),
        ]
        unsafe = {(1, 6), (1, 7), (1, 8)}
        deletable, kept = filter_safe_torrent_deletes(matches, unsafe)
        assert {m['id'] for m in deletable} == {'1', '2'}
        assert {m['id'] for m in kept} == {'6', '7', 'p'}


def test_debrid_only_episodes_from_indexes():
    from utils.library import LibraryScanner
    scanner = LibraryScanner.__new__(LibraryScanner)  # no full init
    scanner._path_lock = threading.Lock()
    scanner._alias_norms = {}
    scanner._path_index = {
        ('myshow', 1, 1): '/d/e1', ('myshow', 1, 6): '/d/e6',
        ('myshow (2007)', 2, 1): '/d/s2e1',
        ('othershow', 1, 1): '/d/o',
    }
    scanner._local_path_index = {('myshow', 1, 1): '/l/e1'}
    assert scanner.debrid_only_episodes('myshow') == {(1, 6), (2, 1)}


def test_debrid_only_episodes_excludes_symlinked_local_copy(tmp_path):
    """Audit finding #5: a debrid symlink recorded in
    `_local_path_index` (e.g. from switch-to-debrid) is NOT a real local
    copy — its episode must still be reported as debrid-only so its
    backing torrent is never deleted, leaving a broken symlink."""
    from utils.library import LibraryScanner

    real_file = tmp_path / 'e1.mkv'
    real_file.write_bytes(b'x')
    symlink_target = tmp_path / 'debrid_e2.mkv'
    symlink_target.write_bytes(b'x')
    symlink_path = tmp_path / 'e2.mkv'
    symlink_path.symlink_to(symlink_target)

    scanner = LibraryScanner.__new__(LibraryScanner)  # no full init
    scanner._path_lock = threading.Lock()
    scanner._alias_norms = {}
    scanner._path_index = {
        ('myshow', 1, 1): '/d/e1', ('myshow', 1, 2): '/d/e2',
    }
    scanner._local_path_index = {
        ('myshow', 1, 1): str(real_file),   # real file — safe
        ('myshow', 1, 2): str(symlink_path),  # symlink — NOT safe
    }
    result = scanner.debrid_only_episodes('myshow')
    assert (1, 2) in result
    assert (1, 1) not in result


# --- Endpoint contract test (step 8) ------------------------------------
# Pattern copied from tests/test_compromise_observability.py:132-144.

@pytest.fixture
def status_server_harness(clean_env):
    import base64
    from http.server import ThreadingHTTPServer
    import urllib.request
    import urllib.error
    from utils import status_server as status_server_module

    StatusHandler = status_server_module.StatusHandler
    prior_auth = StatusHandler.auth_credentials
    prior_status_data_ref = StatusHandler.status_data_ref
    # do_POST rejects every POST with 403 unless auth_credentials is set
    # (see status_server.py:1846-1851) — supply real creds and send them.
    creds = 'testuser:testpass'
    StatusHandler.auth_credentials = creds
    StatusHandler.status_data_ref = None
    basic_auth = base64.b64encode(creds.encode()).decode()

    httpd = ThreadingHTTPServer(('127.0.0.1', 0), StatusHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    class Harness:
        def post_json(self, path, payload):
            data = json.dumps(payload).encode('utf-8')
            req = urllib.request.Request(
                f'http://127.0.0.1:{port}{path}', data=data,
                headers={'Content-Type': 'application/json',
                         'Authorization': f'Basic {basic_auth}'}, method='POST')
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode('utf-8'))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode('utf-8'))

    try:
        yield Harness()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        StatusHandler.auth_credentials = prior_auth
        StatusHandler.status_data_ref = prior_status_data_ref


def test_confirm_endpoint_requires_type(status_server_harness):
    """POST /api/library/remove-debrid/confirm without type -> 400."""
    status, body = status_server_harness.post_json(
        '/api/library/remove-debrid/confirm',
        {'items': [{'id': '1', 'service': 'realdebrid'}]})
    assert status == 400
    assert 'type' in body.get('error', '')


def test_confirm_endpoint_uses_provider_error_reason_on_outage(
        status_server_harness, monkeypatch):
    """Fix-round-1 IMPORTANT 5: when the confirm-time fresh re-listing hits
    a provider outage, a requested item on that provider must be refused
    with a reason naming the outage — not the generic 'not found in a
    fresh provider listing' reason, which would misleadingly suggest the
    torrent no longer exists rather than 'try again once RD is back'."""
    class _FakeScanner:
        def aliases_for(self, norm):
            return set()

        def debrid_only_episodes(self, norm):
            return set()

        def show_in_index(self, norm):
            return True

    monkeypatch.setattr('utils.library.get_scanner', lambda: _FakeScanner())
    monkeypatch.setattr(
        'utils.debrid_client.find_torrents_by_title_multi',
        lambda norms, target_year=None: ([], {'realdebrid': 'RD API down'}))

    status, body = status_server_harness.post_json(
        '/api/library/remove-debrid/confirm',
        {'items': [{'id': '1', 'service': 'realdebrid'}],
         'title': 'Some Show', 'type': 'show'})
    assert status == 200
    assert body.get('status') == 'skipped'
    skipped = body.get('skipped', [])
    assert len(skipped) == 1
    assert 'could not be queried' in skipped[0]['reason']
    assert 'not found' not in skipped[0]['reason']


# --- Movie parity: never delete a movie's only copy ---------------------
# Shows refuse to delete the sole cloud copy of an episode with no local
# file; movies had no such check, so "remove debrid copy" on a movie with
# no local file deleted the only copy (The Odyssey, 2026-11-05).

def _movie_scanner(movies, alias_norms=None):
    from utils.library import LibraryScanner
    scanner = LibraryScanner.__new__(LibraryScanner)  # no full init
    scanner._lock = threading.Lock()
    scanner._path_lock = threading.Lock()
    scanner._alias_norms = alias_norms or {}
    scanner._cache = {'movies': movies, 'shows': []}
    return scanner


def _local_movie_dir(tmp_path, name='The Film (2026)', real=True):
    d = tmp_path / name
    d.mkdir()
    if real:
        (d / 'The Film 2026.mkv').write_bytes(b'x' * 2048)
    else:
        target = tmp_path / 'debrid.mkv'
        target.write_bytes(b'x' * 2048)
        (d / 'The Film 2026.mkv').symlink_to(target)
    return d


class TestMovieHasLocalCopy:
    def test_real_local_file_counts(self, tmp_path):
        d = _local_movie_dir(tmp_path)
        sc = _movie_scanner([{'title': 'The Film', 'year': 2026, 'source': 'both',
                              'local_path': str(d)}])
        assert sc.movie_has_local_copy('the film', 2026) is True

    def test_local_only_item_uses_path(self, tmp_path):
        d = _local_movie_dir(tmp_path)
        sc = _movie_scanner([{'title': 'The Film', 'year': 2026, 'source': 'local',
                              'path': str(d)}])
        assert sc.movie_has_local_copy('the film', 2026) is True

    def test_debrid_only_movie_is_not_a_local_copy(self, tmp_path):
        sc = _movie_scanner([{'title': 'The Film', 'year': 2026, 'source': 'debrid',
                              'path': '/mnt/debrid/The Film'}])
        assert sc.movie_has_local_copy('the film', 2026) is False

    def test_symlink_is_not_a_local_copy(self, tmp_path):
        d = _local_movie_dir(tmp_path, real=False)
        sc = _movie_scanner([{'title': 'The Film', 'year': 2026, 'source': 'both',
                              'local_path': str(d)}])
        assert sc.movie_has_local_copy('the film', 2026) is False

    def test_file_gone_since_scan_is_not_a_local_copy(self, tmp_path):
        d = _local_movie_dir(tmp_path)
        for f in d.iterdir():
            f.unlink()
        sc = _movie_scanner([{'title': 'The Film', 'year': 2026, 'source': 'both',
                              'local_path': str(d)}])
        assert sc.movie_has_local_copy('the film', 2026) is False

    def test_other_year_does_not_count(self, tmp_path):
        d = _local_movie_dir(tmp_path, 'The Film (1997)')
        sc = _movie_scanner([{'title': 'The Film', 'year': 1997, 'source': 'local',
                              'path': str(d)}])
        assert sc.movie_has_local_copy('the film', 2026) is False

    def test_alias_title_counts(self, tmp_path):
        d = _local_movie_dir(tmp_path)
        sc = _movie_scanner([{'title': 'Film Canonical', 'year': 2026, 'source': 'local',
                              'path': str(d)}],
                            alias_norms={'the film': {'film canonical'}})
        assert sc.movie_has_local_copy('the film', 2026) is True

    def test_no_scan_yet_fails_closed(self):
        sc = _movie_scanner([])
        sc._cache = None
        assert sc.movie_has_local_copy('the film', 2026) is False


class _MovieScanner:
    def __init__(self, has_local):
        self._has_local = has_local

    def aliases_for(self, norm):
        return set()

    def movie_has_local_copy(self, norm, year=None):
        return self._has_local

    def movie_local_copy_problem(self, norm, year=None):
        return None if self._has_local else "no real local video file (links and extras don't count)"

    def split_film_releases(self, matches, service=None, strict=True):
        from utils.debrid_client import split_film_packs
        return split_film_packs(matches)

    def refresh(self):
        pass


def _movie_torrent(tid='7'):
    return {'id': tid, 'filename': 'The.Film.2026.1080p.WEB-DL.mkv', 'hash': 'h',
            'parsed_title': 'the film', 'year': 2026, 'service': 'torbox'}


def test_preview_keeps_movie_with_no_local_copy(status_server_harness, monkeypatch):
    monkeypatch.setattr('utils.library.get_scanner', lambda: _MovieScanner(False))
    monkeypatch.setattr('utils.debrid_client.has_configured_debrid', lambda: True)
    monkeypatch.setattr('utils.debrid_client.find_torrents_by_title_multi',
                        lambda norms, target_year=None: ([_movie_torrent()], {}))
    status, body = status_server_harness.post_json(
        '/api/library/remove-debrid', {'title': 'The Film', 'year': 2026, 'type': 'movie'})
    assert status == 200
    assert body['count'] == 0
    assert [k['id'] for k in body['kept']] == ['7']
    assert 'local' in body['kept'][0]['kept_reason']


def test_confirm_refuses_movie_with_no_local_copy(status_server_harness, monkeypatch):
    deleted = []
    monkeypatch.setattr('utils.library.get_scanner', lambda: _MovieScanner(False))
    monkeypatch.setattr('utils.debrid_client.find_torrents_by_title_multi',
                        lambda norms, target_year=None: ([_movie_torrent()], {}))
    monkeypatch.setattr('utils.debrid_client.delete_torrents_multi',
                        lambda items: (deleted.extend(items), (len(items), []))[1])
    status, body = status_server_harness.post_json(
        '/api/library/remove-debrid/confirm',
        {'items': [{'id': '7', 'service': 'torbox'}], 'title': 'The Film',
         'year': 2026, 'type': 'movie'})
    assert status == 200
    assert body['status'] == 'skipped'
    assert deleted == []
    assert 'movie' in body['message']


def test_confirm_refuses_movie_when_scanner_missing(status_server_harness, monkeypatch):
    monkeypatch.setattr('utils.library.get_scanner', lambda: None)
    status, body = status_server_harness.post_json(
        '/api/library/remove-debrid/confirm',
        {'items': [{'id': '7', 'service': 'torbox'}], 'title': 'The Film', 'type': 'movie'})
    assert status == 503


def test_confirm_deletes_movie_with_local_copy(status_server_harness, monkeypatch):
    deleted = []
    monkeypatch.setattr('utils.library.get_scanner', lambda: _MovieScanner(True))
    monkeypatch.setattr('utils.debrid_client.find_torrents_by_title_multi',
                        lambda norms, target_year=None: ([_movie_torrent()], {}))
    fake = lambda items: (deleted.extend(items), (len(items), []))[1]
    monkeypatch.setattr('utils.debrid_client.delete_torrents_multi', fake)
    status, body = status_server_harness.post_json(
        '/api/library/remove-debrid/confirm',
        {'items': [{'id': '7', 'service': 'torbox'}], 'title': 'The Film',
         'year': 2026, 'type': 'movie'})
    assert status == 200
    assert body['status'] == 'removed'
    assert deleted == [{'id': '7', 'service': 'torbox'}]


def _film_pack(tid='8'):
    return {'id': tid, 'filename': 'The Film Complete Series 1080p', 'hash': 'h2',
            'parsed_title': 'the film', 'year': None, 'service': 'torbox'}


def test_pack_of_films_is_kept_from_a_movies_removal(status_server_harness, monkeypatch):
    """A local copy of one film doesn't cover the pack's others."""
    deleted = []
    monkeypatch.setattr('utils.library.get_scanner', lambda: _MovieScanner(True))
    monkeypatch.setattr('utils.debrid_client.has_configured_debrid', lambda: True)
    monkeypatch.setattr('utils.debrid_client.find_torrents_by_title_multi',
                        lambda norms, target_year=None: ([_movie_torrent(), _film_pack()], {}))
    monkeypatch.setattr('utils.debrid_client.delete_torrents_multi',
                        lambda items: (deleted.extend(items), (len(items), []))[1])
    req = {'title': 'The Film', 'year': 2026, 'type': 'movie'}
    _status, body = status_server_harness.post_json('/api/library/remove-debrid', req)
    assert [t['id'] for t in body['torrents']] == ['7']
    assert 'several films' in body['kept'][0]['kept_reason']
    _status, body = status_server_harness.post_json(
        '/api/library/remove-debrid/confirm',
        dict(req, items=[{'id': '7', 'service': 'torbox'}, {'id': '8', 'service': 'torbox'}]))
    assert [d['id'] for d in deleted] == ['7']
    assert 'several films' in body['skipped'][0]['reason']


@pytest.mark.parametrize('name, tv', [
    ('The Gentlemen S02E04 The Bigger Picture 1080p WEB-DL', True),
    ('The.Gentlemen.S01.COMPLETE.1080p.WEB', True),
    ('The Gentlemen Season 2 1080p', True),
    ('The.Gentlemen.2019.1080p.BluRay', False),
    ('Se7en.1995.1080p.BluRay', False),
])
def test_a_movies_removal_keeps_a_shows_releases(name, tv):
    """Found on real data: the film and the series "The Gentlemen" share a
    title, and one episode's only cloud copy was offered with the film."""
    from utils.debrid_client import split_film_packs
    ok, kept = split_film_packs([{'id': '1', 'filename': name}])
    assert (len(ok), len(kept)) == ((0, 1) if tv else (1, 0))
    if tv:
        assert 'TV' in kept[0]['kept_reason']


def test_deleting_a_movie_keeps_a_pack_of_films(status_server_harness, monkeypatch):
    from unittest.mock import MagicMock
    debrid, radarr = MagicMock(), MagicMock()
    debrid.find_torrents_by_title.return_value = [_movie_torrent(), _film_pack()]
    debrid.delete_torrent.return_value = True
    radarr.delete_movie.return_value = {'status': 'deleted'}
    monkeypatch.setattr('utils.library.get_scanner', lambda: _MovieScanner(True))
    monkeypatch.setattr('utils.debrid_client.get_debrid_client', lambda: (debrid, 'torbox'))
    monkeypatch.setattr('utils.arr_client.get_download_service', lambda t: (radarr, 'radarr'))
    monkeypatch.setattr('utils.library.remove_title_symlinks', lambda *a, **k: [])
    monkeypatch.setattr('utils.library_prefs.remove_preference', lambda n: None)
    monkeypatch.setattr('utils.library_prefs.clear_pending', lambda *a: None)
    monkeypatch.setattr('utils.tmdb.remove_cached_entry', lambda *a, **k: None)
    monkeypatch.setattr('utils.history.log_event', lambda *a, **k: None)
    monkeypatch.setattr('utils.notifications.notify', lambda *a, **k: None)
    status, _body = status_server_harness.post_json(
        '/api/library/delete', {'title': 'The Film', 'type': 'movie', 'year': 2026})
    assert status == 200
    assert [c.args[0] for c in debrid.delete_torrent.call_args_list] == ['7']


def test_movie_has_local_copy_rejects_empty_title(tmp_path):
    """An empty title must never match a movie lacking `_parsed_title`."""
    d = _local_movie_dir(tmp_path)
    sc = _movie_scanner([{'title': 'The Film', 'year': 2026, 'source': 'local',
                          'path': str(d)}])
    assert sc.movie_has_local_copy('', None) is False


def test_movie_has_local_copy_tolerates_bad_cached_year(tmp_path):
    d = _local_movie_dir(tmp_path)
    sc = _movie_scanner([{'title': 'The Film', 'year': 'n/a', 'source': 'local',
                          'path': str(d)}])
    assert sc.movie_has_local_copy('the film', 2026) is True


def test_confirm_requires_title_for_movies(status_server_harness, monkeypatch):
    monkeypatch.setattr('utils.library.get_scanner', lambda: _MovieScanner(True))
    status, body = status_server_harness.post_json(
        '/api/library/remove-debrid/confirm',
        {'items': [{'id': '7', 'service': 'torbox'}], 'title': '', 'type': 'movie'})
    assert status == 400


def test_confirm_refuses_movie_ids_not_in_a_fresh_listing(status_server_harness, monkeypatch):
    """Title A has a local copy, but the ids sent belong to movie B — never
    delete an id the fresh listing for this title doesn't contain."""
    deleted = []
    monkeypatch.setattr('utils.library.get_scanner', lambda: _MovieScanner(True))
    monkeypatch.setattr('utils.debrid_client.find_torrents_by_title_multi',
                        lambda norms, target_year=None: ([_movie_torrent('7')], {}))
    monkeypatch.setattr('utils.debrid_client.delete_torrents_multi',
                        lambda items: (deleted.extend(items), (len(items), []))[1])
    status, body = status_server_harness.post_json(
        '/api/library/remove-debrid/confirm',
        {'items': [{'id': '99', 'service': 'torbox'}], 'title': 'The Film',
         'year': 2026, 'type': 'movie'})
    assert body['status'] == 'skipped' and deleted == []
    assert 'not found' in body['skipped'][0]['reason']


class TestMovieRealLocalCopy:
    """The lock-free check shared by the Library page and enforcement."""

    def _m(self, folder, title='The Film', year=2026, source='local', **kw):
        key = 'local_path' if source == 'both' else 'path'
        return dict({'title': title, 'year': year, 'source': source, key: str(folder)}, **kw)

    def test_same_named_film_of_another_year_does_not_vouch(self, tmp_path):
        """Debrid Dune (2021) merged by bare title with a local Dune (1984)."""
        from utils.library import _movie_real_local_copy
        d = _local_movie_dir(tmp_path, 'Dune (1984)')
        movie = self._m(d, title='Dune', year=2021, source='both')
        assert _movie_real_local_copy(movie, {'dune'}, 2021) is False

    def test_trailer_is_not_the_film(self, tmp_path):
        from utils.library import _movie_real_local_copy
        d = tmp_path / 'The Film (2026)'
        d.mkdir()
        (d / 'The Film (2026)-trailer.mkv').write_bytes(b'x' * 2048)
        (d / 'The.Film.2026.sample.mkv').write_bytes(b'x' * 2048)
        assert _movie_real_local_copy(self._m(d), {'the film'}, 2026) is False

    def test_folder_of_another_title_does_not_vouch(self, tmp_path):
        from utils.library import _movie_real_local_copy
        d = _local_movie_dir(tmp_path, 'Other Film (2026)')
        assert _movie_real_local_copy(self._m(d), {'the film'}, 2026) is False

    def test_folder_named_with_punctuation_variant_counts(self, tmp_path):
        """Radarr writes "Mission- Impossible" for "Mission: Impossible"."""
        from utils.library import _movie_real_local_copy
        d = _local_movie_dir(tmp_path, 'Mission- Impossible (1996)')
        movie = self._m(d, title='Mission: Impossible', year=1996)
        assert _movie_real_local_copy(movie, {'mission: impossible'}, 1996) is True


def test_movie_has_local_copy_without_year_refuses_ambiguous_titles(tmp_path):
    a = _local_movie_dir(tmp_path, 'The Film (1997)')
    sc = _movie_scanner([
        {'title': 'The Film', 'year': 1997, 'source': 'local', 'path': str(a)},
        {'title': 'The Film', 'year': 2026, 'source': 'debrid', 'path': '/mnt/d/x'},
    ])
    assert sc.movie_has_local_copy('the film', None) is False
    assert sc.movie_has_local_copy('the film', 1997) is True


def test_show_in_index():
    from utils.library import LibraryScanner
    scanner = LibraryScanner.__new__(LibraryScanner)
    scanner._path_lock = threading.Lock()
    scanner._alias_norms = {}
    scanner._path_index = {('myshow (2007)', 1, 1): '/d/e1'}
    assert scanner.show_in_index('myshow') is True
    assert scanner.show_in_index('the film') is False
    assert scanner.show_in_index('') is False


class _UnknownShowScanner(_MovieScanner):
    def __init__(self):
        super().__init__(True)

    def show_in_index(self, norm):
        return False

    def debrid_only_episodes(self, norm):
        return set()


def test_preview_refuses_show_the_scan_does_not_know(status_server_harness, monkeypatch):
    """A movie sent as type 'show' must not slip past both guards."""
    monkeypatch.setattr('utils.library.get_scanner', lambda: _UnknownShowScanner())
    monkeypatch.setattr('utils.debrid_client.has_configured_debrid', lambda: True)
    monkeypatch.setattr('utils.debrid_client.find_torrents_by_title_multi',
                        lambda norms, target_year=None: ([_movie_torrent()], {}))
    status, body = status_server_harness.post_json(
        '/api/library/remove-debrid', {'title': 'The Film', 'type': 'show'})
    assert body['count'] == 0 and len(body['kept']) == 1


def test_confirm_refuses_show_the_scan_does_not_know(status_server_harness, monkeypatch):
    deleted = []
    monkeypatch.setattr('utils.library.get_scanner', lambda: _UnknownShowScanner())
    monkeypatch.setattr('utils.debrid_client.find_torrents_by_title_multi',
                        lambda norms, target_year=None: ([_movie_torrent()], {}))
    monkeypatch.setattr('utils.debrid_client.delete_torrents_multi',
                        lambda items: (deleted.extend(items), (len(items), []))[1])
    status, body = status_server_harness.post_json(
        '/api/library/remove-debrid/confirm',
        {'items': [{'id': '7', 'service': 'torbox'}], 'title': 'The Film', 'type': 'show'})
    assert body['status'] == 'skipped' and deleted == []


def test_confirm_outage_message_names_the_provider(status_server_harness, monkeypatch):
    monkeypatch.setattr('utils.library.get_scanner', lambda: _MovieScanner(True))
    monkeypatch.setattr('utils.debrid_client.find_torrents_by_title_multi',
                        lambda norms, target_year=None: ([], {'torbox': 'down'}))
    status, body = status_server_harness.post_json(
        '/api/library/remove-debrid/confirm',
        {'items': [{'id': '7', 'service': 'torbox'}], 'title': 'The Film', 'type': 'movie'})
    assert 'torbox could not be queried' in body['message']


class TestRoundTwoGuards:
    def test_country_tagged_sibling_is_not_the_bare_show(self):
        """"Shameless (US)" is a different show from "Shameless"; only a
        year qualifier ("show (2007)") names the same family."""
        from utils.library import _debrid_only_keys, LibraryScanner
        idx = {('shameless (us)', 1, 1): '/d/us', ('shameless (2011)', 2, 1): '/d/y'}
        assert _debrid_only_keys({'shameless'}, idx, {}) == {(2, 1)}
        sc = LibraryScanner.__new__(LibraryScanner)
        sc._path_lock = threading.Lock()
        sc._alias_norms = {}
        sc._path_index = {('shameless (us)', 1, 1): '/d/us'}
        assert sc.show_in_index('shameless') is False

    @pytest.mark.parametrize('name', ['The Big Short.mkv', 'The Interview.mkv', 'The Other.mkv',
                                      'Some.Film.2020.1080p.BluRay.x264-SCENE.mkv'])
    def test_film_named_like_an_extras_word_is_still_the_film(self, tmp_path, name):
        from utils.library import _has_real_media_file
        (tmp_path / name).write_bytes(b'x' * 1024)
        assert _has_real_media_file(str(tmp_path)) is ('SCENE' not in name)

    def test_alias_folder_counts_for_enforcement_too(self, tmp_path, monkeypatch):
        """Radarr folder "Star Wars Episode IV - A New Hope (1977)" for a
        movie titled "Star Wars" whose alias the scan recorded."""
        from utils.library import LibraryScanner
        d = _local_movie_dir(tmp_path, 'Star Wars Episode IV - A New Hope (1977)')
        sc = LibraryScanner()
        sc._alias_norms = {'star wars': {'star wars episode iv - a new hope'}}
        movie = {'title': 'Star Wars', 'year': 1977, 'source': 'both', 'local_path': str(d)}
        assert sc._movie_prefer_local_ok(movie, 'star wars') is True

    def test_refusal_reason_names_the_problem(self, tmp_path):
        d = _local_movie_dir(tmp_path, 'Dune (1984)')
        sc = _movie_scanner([{'title': 'Dune', 'year': 2021, 'source': 'both',
                              'local_path': str(d)}])
        assert 'another year' in sc.movie_local_copy_problem('dune', 2021)

    def test_release_year_one_off_still_matches(self, tmp_path):
        d = _local_movie_dir(tmp_path, 'F1 (2025)')
        sc = _movie_scanner([{'title': 'F1', 'year': 2025, 'source': 'local', 'path': str(d)}])
        assert sc.movie_has_local_copy('f1', 2026) is True


def test_string_year_on_a_movie_entry_does_not_crash_enforcement(tmp_path):
    from utils.library import _movie_local_copy_problem
    d = _local_movie_dir(tmp_path)
    movie = {'title': 'The Film', 'year': '2026', 'source': 'local', 'path': str(d)}
    assert _movie_local_copy_problem(movie, {'the film'}, '2026') is None
    assert _movie_local_copy_problem(movie, {'the film'}, 'n/a') is None
