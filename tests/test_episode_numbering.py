"""Sonarr and TMDB can number a show's seasons differently (Sister Wives:
TMDB's season 2 is Sonarr's seasons 2 and 3).  Sonarr's numbering decides
what is missing, and a pack in a folder named only "Season 2" is placed by
its files, on Sonarr's numbers."""

import os
from unittest.mock import MagicMock

import pytest

from utils.episode_numbering import place_on_sonarr, retag


def ep(season, number, title='', date='', **kw):
    return dict({'seasonNumber': season, 'episodeNumber': number, 'title': title,
                 'airDate': date, 'airDateUtc': f'{date}T01:00:00Z' if date else None,
                 'monitored': True, 'hasFile': False}, **kw)


def tm(season, number, title='', date=''):
    return {'season': season, 'number': number, 'title': title, 'air_date': date}


SONARR = [
    ep(0, 1, 'Honeymoon Special', '2011-03-01'),
    ep(2, 1, 'Browns Out of Hiding', '2011-03-13'),
    ep(2, 2, 'Free Range Browns', '2011-03-20'),
    ep(3, 1, 'The Announcement', '2011-09-25'),
    ep(3, 2, 'Teen Talk', '2011-10-02'),
    ep(3, 3, 'Polygamist Pilgrims', '2011-10-09'),
]
TMDB = [
    tm(2, 1, 'Browns Out of Hiding', '2011-03-13'),
    tm(2, 2, 'Free Range Browns', '2011-03-20'),
    tm(2, 3, 'The Announcement', '2011-09-25'),
    tm(2, 4, 'Teen Sex Talk', '2011-10-02'),
    tm(2, 5, 'Pilgrims', '2011-10-09'),
]


class TestPlaceOnSonarr:

    def test_title_places_an_episode_sonarr_numbers_differently(self):
        got = place_on_sonarr({(2, 3): 'Sister.Wives.S02E03.The.Announcement.1080p.WEB-DL.m4v'},
                              SONARR, [], 'Sister Wives')
        assert got == {(2, 3): (3, 1)}

    def test_air_date_places_an_episode_whose_title_differs(self):
        got = place_on_sonarr({(2, 3): 'SW.S02E03.The.Announcement.1080p.mkv',
                               (2, 4): 'SW.S02E04.Teen.Sex.Talk.720p.mkv'}, SONARR, TMDB, 'SW')
        assert got == {(2, 3): (3, 1), (2, 4): (3, 2)}

    def test_no_title_and_no_date_is_not_placed(self):
        assert place_on_sonarr({(2, 4): 'SW.S02E04.720p.mkv'}, SONARR, [], 'SW') == {}

    def test_dates_are_not_used_when_titles_show_sonarrs_numbering(self):
        # Titles prove the pack is numbered like Sonarr, so S02E02 is S02E02.
        eps = SONARR + [ep(2, 3, 'Another One', '2011-03-27')]
        tmdb = [tm(2, 1, '', '2011-09-25'), tm(2, 2, '', '2011-10-02')]
        got = place_on_sonarr({(2, 1): 'SW.S02E01.Browns.Out.of.Hiding.720p.mkv',
                               (2, 2): 'SW.S02E02.720p.mkv'}, eps, tmdb, 'SW')
        assert got == {(2, 1): (2, 1), (2, 2): (2, 2)}

    def test_numberings_that_disagree_without_titles_place_nothing(self):
        eps = [ep(3, 1, 'A', '2012-01-01'), ep(4, 1, 'B', '2013-01-01')]
        tmdb = [tm(3, 1, 'B', '2013-01-01')]
        assert place_on_sonarr({(3, 1): 'SW.S03E01.720p.mkv'}, eps, tmdb, 'SW') == {}

    def test_untitled_pack_waits_for_tmdb_data(self):
        # Its numbers can't be confirmed yet; a wrong link would stay.
        files = {(2, 1): 'SW.S02E01.720p.mkv'}
        assert place_on_sonarr(files, SONARR, [], 'SW') == {}
        assert place_on_sonarr(files, SONARR, TMDB, 'SW') == {(2, 1): (2, 1)}

    def test_undatable_file_is_not_left_on_its_own_number(self):
        eps = [ep(2, 1, 'A', '2011-01-01'), ep(2, 2, 'B', '2011-01-08'),
               ep(2, 3, 'C', '2011-01-08'), ep(3, 1, 'D', '2011-02-01')]
        tmdb = [tm(2, 1, '', '2011-02-01'), tm(2, 2, '', '2011-01-08'), tm(2, 3, '', '2011-01-08')]
        assert place_on_sonarr({(2, n): f'SW.S02E0{n}.720p.mkv' for n in (1, 2, 3)},
                               eps, tmdb, 'SW') == {}

    @pytest.mark.parametrize('title', ['Episode 3', 'Season Finale', 'Part Two', 'The Special'])
    def test_generic_title_proves_nothing(self, title):
        name = f"SW.S02E03.{title.replace(' ', '.')}.720p.mkv"
        assert place_on_sonarr({(2, 3): name}, [ep(4, 3, title)], [], 'SW') == {}

    def test_two_episodes_on_one_day_are_not_guessed(self):
        eps = [ep(3, 1, 'Xx', '2011-10-02'), ep(3, 2, 'Yy', '2011-10-02')]
        tmdb = [tm(2, 3, '', '2011-10-02'), tm(2, 4, '', '2011-10-02')]
        assert place_on_sonarr({(2, 3): 'SW.S02E03.mkv', (2, 4): 'SW.S02E04.mkv'},
                               eps, tmdb, 'SW') == {}

    def test_title_that_only_starts_like_an_episodes_is_not_a_match(self):
        eps = [ep(5, 1, 'The Price'), ep(5, 2, 'Other Thing')]
        got = place_on_sonarr({(2, 9): 'SW.S02E09.The.Price.Of.Polygamy.720p.mkv'}, eps, [], 'SW')
        assert got == {}

    def test_two_files_never_share_an_episode(self):
        got = place_on_sonarr({(2, 3): 'SW.S02E03.The.Announcement.720p.mkv',
                               (2, 9): 'SW.S02E09.The.Announcement.720p.mkv'}, SONARR, [], 'SW')
        assert got == {}

    def test_specials_are_not_placed(self):
        assert place_on_sonarr({(2, 0): 'SW.S02E00.Honeymoon.Special.720p.mkv'},
                               SONARR, [], 'SW') == {}

    def test_multi_episode_file_is_not_renumbered(self):
        got = place_on_sonarr({(2, 3): 'SW.S02E03E04.The.Announcement.720p.mkv'},
                              SONARR, [], 'SW')
        assert got == {}


class TestRetag:

    def test_same_number_keeps_the_name(self):
        assert retag('Show.s2e3.mkv', 2, 3) == 'Show.s2e3.mkv'

    def test_other_number_is_written_into_the_name(self):
        assert retag('Show.S02E12.Title.mkv', 3, 1) == 'Show.S03E01.Title.mkv'

    def test_untagged_name_is_kept(self):
        assert retag('Part 1.mkv', 1, 1000) == 'Part 1.mkv'

    def test_tagged_file_without_a_place_has_no_name(self):
        assert retag('Show.S02E12.mkv', 2, 2012) is None


@pytest.fixture(autouse=True)
def _fresh_episode_lists():
    from utils.library import expire_arr_lists
    expire_arr_lists()
    yield
    expire_arr_lists()


@pytest.fixture
def sonarr(monkeypatch):
    import utils.arr_client as ac
    import utils.library as lib
    client = MagicMock()
    client.get_episodes.return_value = SONARR
    client.series = [{'id': 7, 'title': 'Sister Wives', 'year': 2010, 'tmdbId': 34045,
                      'path': '/tv/Sister Wives (2010)'}]
    monkeypatch.setattr(ac, 'get_download_service', lambda t: (client, 'sonarr'))
    monkeypatch.setattr(lib, '_get_sonarr_series_list', lambda c, **k: c.series)
    monkeypatch.setattr('utils.tmdb.get_cached_numbering', lambda tid: TMDB if tid == 34045 else [])
    return client


def _eps(names, folder='Season 2'):
    from utils.library import LibraryScanner
    return LibraryScanner._collect_episodes_from_webdav(
        {'files': [(n, 10, f'/data/torbox/{folder}/{n}') for n in names]}, folder)


PACK = ['Sister.Wives.S02E00.Honeymoon.Special.720p.mkv',
        'Sister.Wives.S02E01.Browns.Out.Of.Hiding.720p.HDTV.mkv',
        'Sister.Wives.S02E03.The.Announcement.1080p.WEB-DL.m4v']


class TestSeasonOnlyFolder:

    def _place(self, names, folder='Season 2'):
        from utils.library import _parse_folder_name, _place_season_folder
        title, year = _parse_folder_name(folder)
        return _place_season_folder(folder, title, year, _eps(names, folder))

    def test_show_comes_from_the_files_on_sonarrs_numbers(self, sonarr):
        title, _year, eps = self._place(PACK)
        assert title == 'Sister Wives'
        assert eps[(2, 1)]['file'] == PACK[1]
        assert eps[(3, 1)]['file'] == PACK[2]
        assert (2, 3) not in eps

    def test_unplaced_file_stays_known_under_a_placeholder(self, sonarr):
        # Still counted as on debrid, so nothing deletes its torrent as a spare.
        _t, _y, eps = self._place(PACK)
        assert eps[(2, 2000)]['file'] == PACK[0]
        assert len(eps) == 3

    def test_files_of_two_shows_leave_the_folder_alone(self, sonarr):
        names = PACK + ['Other.Show.S02E07.720p.mkv']
        title, _y, eps = self._place(names)
        assert title == 'Season 2' and set(eps) == set(_eps(names))

    def test_show_sonarr_doesnt_track_leaves_the_folder_alone(self, sonarr):
        sonarr.series = [{'id': 1, 'title': 'Else', 'year': 2000}]
        assert self._place(PACK)[0] == 'Season 2'

    def test_unreadable_sonarr_leaves_the_folder_alone(self, sonarr):
        sonarr.series = None
        assert self._place(PACK)[0] == 'Season 2'
        sonarr.series = [{'id': 7, 'title': 'Sister Wives', 'year': 2010}]
        sonarr.get_episodes.side_effect = OSError('down')
        assert self._place(PACK)[0] == 'Season 2'

    def test_two_series_of_that_name_leave_the_folder_alone(self, sonarr):
        sonarr.series = sonarr.series + [{'id': 8, 'title': 'Sister Wives (2020)', 'year': 2020}]
        assert self._place(PACK)[0] == 'Season 2'

    def test_without_sonarr_the_files_name_the_show(self, monkeypatch):
        monkeypatch.setattr('utils.arr_client.get_download_service', lambda t: (None, None))
        title, _y, eps = self._place(PACK)
        assert title == 'Sister Wives' and set(eps) == {(2, 0), (2, 1), (2, 3)}

    def test_ordinary_release_folder_is_untouched(self, sonarr):
        name = 'Sister.Wives.S02.720p'
        title, _y, eps = self._place(PACK, name)
        assert title == 'Sister Wives' and (2, 3) in eps
        sonarr.get_episodes.assert_not_called()

    def test_torbox_scan_files_the_pack_under_its_show(self, sonarr, monkeypatch):
        import utils.search as search
        from utils.library import LibraryScanner
        monkeypatch.setenv('TORBOX_API_KEY', 'k')
        monkeypatch.setattr(search, 'list_torbox_torrents', lambda *a, **k: [
            {'id': 1, 'name': 'x', 'files': [{'name': f'Season 2/{n}', 'size': 5} for n in PACK]}])
        sc = LibraryScanner.__new__(LibraryScanner)
        _m, shows = sc._scan_torbox_via_api('/data/torbox')
        assert [s['title'] for s in shows] == ['Sister Wives']
        assert (3, 1) in shows[0]['_episodes']

    def test_mount_scan_files_the_pack_under_its_show(self, sonarr, tmp_path):
        from utils.library import LibraryScanner
        pack = tmp_path / 'Season 2'
        pack.mkdir()
        for n in PACK:
            (pack / n).write_text('x')
        sc = LibraryScanner.__new__(LibraryScanner)
        _m, shows = sc._scan_mount(str(tmp_path), flat_layout=True)
        assert [s['title'] for s in shows] == ['Sister Wives']
        assert (3, 1) in shows[0]['_episodes']


    def test_block_name_says_which_shows_season_2(self, sonarr):
        _t, _y, eps = self._place(PACK)
        assert {i['folder'] for i in eps.values()} == {'Sister Wives Season 2'}

    def test_season_folders_share_one_request_per_show(self, sonarr):
        self._place(PACK)
        self._place(PACK, 'Season 2 [1080p]')
        assert sonarr.get_episodes.call_count == 1


class TestMissingOnSonarrsNumbers:

    def _scanner(self):
        from utils.library import LibraryScanner
        return LibraryScanner.__new__(LibraryScanner)

    def _show(self, **kw):
        return dict({'title': 'Sister Wives', 'year': None, '_sonarr_series_id': 7,
                     'missing_episodes': 4, 'season_data': [
                         {'number': 2, 'episodes': [{'number': 1, 'source': 'debrid'}]}]}, **kw)

    @pytest.fixture(autouse=True)
    def _tmdb(self, monkeypatch):
        self.tmdb = [{'season': 2, 'number': n, 'air_date': '2011-01-01'} for n in range(1, 6)]
        monkeypatch.setattr('utils.tmdb.get_cached_episode_list', lambda n, y=None: self.tmdb)

    def test_asks_only_for_episodes_sonarr_has(self, sonarr):
        assert self._scanner()._compute_missing_episodes(self._show()) == [
            (2, 2), (3, 1), (3, 2), (3, 3)]

    def test_unmonitored_and_unaired_are_left_out(self, sonarr):
        sonarr.get_episodes.return_value = [
            ep(2, 2, 'a', '2011-03-20', monitored=False), ep(3, 1, 'b', '2999-01-01'),
            ep(3, 2, 'c', '2011-10-02'), ep(4, 1, 'd', '2011-10-02')]
        assert self._scanner()._compute_missing_episodes(
            self._show(unmonitored_seasons=[4])) == [(3, 2)]

    def test_finds_gaps_tmdb_doesnt_know(self, sonarr):
        self.tmdb = []
        assert (3, 3) in self._scanner()._compute_missing_episodes(self._show())

    def test_unreadable_sonarr_asks_for_nothing_and_isnt_hammered(self, sonarr):
        sonarr.get_episodes.side_effect = OSError('down')
        sc = self._scanner()
        for sid in (7, 7, 8, 9, 10):
            assert sc._compute_missing_episodes(self._show(_sonarr_series_id=sid)) == []
        assert sonarr.get_episodes.call_count == 2    # two series failed: Sonarr is down

    def test_one_failing_series_doesnt_block_the_others(self, sonarr):
        def get(sid, strict=False):
            if sid == 8:
                raise OSError('500')
            return SONARR
        sonarr.get_episodes.side_effect = get
        sc = self._scanner()
        assert sc._compute_missing_episodes(self._show(_sonarr_series_id=8)) == []
        assert sc._compute_missing_episodes(self._show())

    def test_episode_sonarr_has_a_file_for_isnt_missing(self, sonarr):
        # S02E01E02 in one file: the scan sees E01 only.
        sonarr.get_episodes.return_value = [
            ep(2, 2, 'a', '2011-03-20', hasFile=True), ep(3, 1, 'b', '2011-09-25')]
        assert self._scanner()._compute_missing_episodes(self._show()) == [(3, 1)]

    def test_complete_show_costs_no_request(self, sonarr):
        self.tmdb = [{'season': 2, 'number': 1, 'air_date': '2011-01-01'}]
        assert self._scanner()._compute_missing_episodes(self._show(missing_episodes=0)) == []
        sonarr.get_episodes.assert_not_called()

    def test_one_request_serves_both_passes(self, sonarr):
        sc = self._scanner()
        sc._compute_missing_episodes(self._show())
        sc._compute_missing_episodes(self._show())
        assert sonarr.get_episodes.call_count == 1

    def test_show_without_a_series_still_uses_tmdb(self, sonarr):
        show = self._show()
        del show['_sonarr_series_id']
        assert self._scanner()._compute_missing_episodes(show) == [(2, n) for n in range(2, 6)]


class TestLinkName:

    def _tidy_reason(self, tmp_path, link_name, target_name):
        from utils.library_dedup import series_names, episode_file_mismatch
        link = tmp_path / link_name
        os.symlink(f'/mnt/debrid/Season 2/{target_name}', link)
        return episode_file_mismatch(str(link), (3, 2), series_names('Sister Wives'))

    def test_duplicate_tidy_accepts_a_renumbered_link(self, tmp_path):
        assert self._tidy_reason(tmp_path, 'Sister.Wives.S03E02.Free.mkv',
                                 'Sister.Wives.S02E02.Free.mkv') is None

    def test_duplicate_tidy_still_refuses_another_episode(self, tmp_path):
        assert self._tidy_reason(tmp_path, 'Sister Wives - S03E02 - Free.mkv',
                                 'Sister.Wives.S02E02.Free.mkv')

    def test_link_carries_sonarrs_number_and_unplaced_files_get_none(self, tmp_path, monkeypatch):
        from utils.library import LibraryScanner, _normalize_title
        mount, tv = tmp_path / 'mount', tmp_path / 'tv'
        pack = mount / 'Season 2'
        pack.mkdir(parents=True)
        tv.mkdir()
        for n in PACK:
            (pack / n).write_text('x')
        monkeypatch.setenv('BLACKHOLE_SYMLINK_ENABLED', 'true')
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', str(mount))
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.delenv('BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX', raising=False)
        sc = LibraryScanner.__new__(LibraryScanner)
        sc._local_movies_path, sc._local_tv_path = None, str(tv)
        sc._last_had_local, sc._local_drop_alerted, sc._local_empty_scans = True, False, 0
        sc._last_symlinked_files, sc._pending_rescan_prior_ids = {}, {}
        sc._discover_torbox_mount = lambda: None
        norm = _normalize_title('Sister Wives')
        shows = [{'title': 'Anchor', 'year': 2020, 'source': 'local', 'season_data': []},
                 {'title': 'Sister Wives', 'year': 2010, 'source': 'debrid', 'season_data': [
                     {'number': 2, 'episodes': [{'number': 2000, 'source': 'debrid'}]},
                     {'number': 3, 'episodes': [{'number': 1, 'source': 'debrid'}]}]}]
        index = {(norm, 2, 2000): str(pack / PACK[0]), (norm, 3, 1): str(pack / PACK[2])}
        for _ in range(2):                    # the second scan adds nothing
            sc._create_debrid_symlinks(shows, [], index)
        links = [os.path.relpath(os.path.join(d, f), tv) for d, _s, fs in os.walk(tv) for f in fs]
        assert links == [os.path.join('Sister Wives (2010)', 'Season 03',
                                      'Sister.Wives.S03E01.The.Announcement.1080p.WEB-DL.m4v')]
        assert os.readlink(tv / links[0]) == f'/mnt/debrid/Season 2/{PACK[2]}'


def test_torrent_in_a_season_only_folder_is_kept_while_anything_is_cloud_only():
    # Its episodes may be Sonarr's season 3, whatever its name says.
    from utils.debrid_client import filter_safe_torrent_deletes
    m = {'id': 1, 'filename': 'Sister Wives Season 2 720p', 'folder': 'Season 2'}
    assert filter_safe_torrent_deletes([m], {(3, 1)})[0] == []
    assert filter_safe_torrent_deletes([m], set())[0] == [m]


def test_cached_numbering_is_looked_up_by_tmdb_id(monkeypatch):
    import utils.tmdb as t
    monkeypatch.setattr(t, '_load_cache', lambda: {'shows': {'sw': {'tmdb_id': 5, 'seasons': [
        {'number': 2, 'episodes': [{'number': 1, 'title': 'A', 'air_date': '2011-03-13'}]}]}}})
    assert t.get_cached_numbering(5) == [tm(2, 1, 'A', '2011-03-13')]
    assert t.get_cached_numbering(6) == [] and t.get_cached_numbering(None) == []


def test_number_past_99_is_not_written_into_a_name():
    # The scanner reads two-digit episode numbers: E105 would come back as E10.
    eps = [ep(1, 105, 'The Announcement', '2011-09-25')]
    assert place_on_sonarr({(2, 3): 'SW.S02E03.The.Announcement.720p.mkv'}, eps, [], 'SW') == {}


def test_fully_missing_show_goes_by_sonarr_too(sonarr, monkeypatch):
    from utils.library import LibraryScanner
    monkeypatch.setattr('utils.tmdb.get_cached_episode_list',
                        lambda n, y=None: [{'season': 1, 'number': 1, 'air_date': '2010-01-01'}])
    ghost = {'title': 'Sister Wives', 'source': 'wanted', '_sonarr_id': 7,
             'missing_episodes': 5, 'season_data': []}
    assert LibraryScanner.__new__(LibraryScanner)._compute_missing_episodes(ghost)[0] == (2, 1)


class TestSeasonOnlyFolderNames:

    def _place(self, names):
        from utils.library import _place_season_folder
        return _place_season_folder('Season 2', 'Season 2', None, _eps(names))

    def test_card_is_titled_like_sonarrs_series(self, sonarr):
        # Found by an alternate title, which nothing downstream would match.
        sonarr.series = [{'id': 7, 'title': 'Sister Wives (2010)', 'year': 2010,
                          'alternateTitles': [{'title': 'The Wives'}]}]
        title, year, eps = self._place(['The.Wives.S02E03.The.Announcement.720p.mkv'])
        assert (title, year) == ('Sister Wives', 2010)
        assert eps[(3, 1)]['folder'] == 'The Wives Season 2'

    def test_files_that_name_no_show_leave_the_folder_alone(self, monkeypatch):
        monkeypatch.setattr('utils.arr_client.get_download_service', lambda t: (None, None))
        assert self._place(['S02E01.720p.mkv'])[0] == 'Season 2'


def test_unplaced_episode_keeps_its_torrent(sonarr):
    """The placeholder reaches the guard that decides what may be deleted."""
    from utils.debrid_client import filter_safe_torrent_deletes
    from utils.library import _debrid_only_keys, _place_season_folder
    _t, _y, eps = _place_season_folder('Season 2', 'Season 2', None, _eps(PACK))
    index = {('sister wives', s, e): i['path'] for (s, e), i in eps.items()}
    unsafe = _debrid_only_keys({'sister wives'}, index, {})
    assert (2, 2000) in unsafe
    torrent = {'id': 1, 'filename': 'Sister Wives Season 2', 'folder': 'Season 2'}
    assert filter_safe_torrent_deletes([torrent], {(2, 2000)})[0] == []


@pytest.fixture
def page_js(tmp_path):
    import json
    import re
    import shutil
    import subprocess
    if not shutil.which('node'):
        pytest.skip('node not installed')
    from utils.library_page import get_library_html
    html = get_library_html()
    funcs = '\n'.join(re.search(r'^function %s\(.*?^}' % n, html, re.S | re.M).group(0)
                      for n in ('_isUnplacedEp', '_mergeShowMeta', '_renderSeasonEpisodes'))
    stubs = '''var _detailItem=null,_pending={},_downloadServices={show:'sonarr'},_searchEnabled=false;
function esc(s){return String(s)} function escAttr(s){return String(s)} function buildBadges(){return ''}
function _qualityBadge(){return ''} function _formatBytes(){return ''} function _formatDate(s){return s}
function _relativeDate(){return ''}'''

    def run(expr):
        f = tmp_path / 'p.js'
        f.write_text(f'{stubs}\n{funcs}\nconsole.log(JSON.stringify({expr}))')
        r = subprocess.run(['node', str(f)], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr[:600]
        return json.loads(r.stdout)
    return run


SHOW_JS = ("_mergeShowMeta({season_data:[{number:2,episodes:["
           "{number:1,file:'a',source:'debrid',folder:'Pack A'},"
           "{number:2012,file:'b',source:'debrid',folder:'Pack B'}]}]},"
           "{seasons:[{number:2,total_episodes:2,episodes:["
           "{number:1,title:'x',air_date:'2011-01-01'},{number:2,title:'y',air_date:'2011-01-08'}]}]})")


def test_page_doesnt_count_an_unplaced_file_as_an_episode(page_js):
    assert page_js(SHOW_JS)[0]['episode_count'] == 1


def test_page_shows_an_unplaced_file_without_episode_actions(page_js):
    html = page_js('_renderSeasonEpisodes({number:2,episodes:[{number:2012,file:"b",source:"debrid"}]},0)')
    assert '2012' not in html and 'Switch to Local' not in html and 'Block this release' in html


def test_page_blocks_the_release_not_the_show(page_js):
    eps = page_js(SHOW_JS)[0]['episodes']
    assert [e['folder'] for e in eps if e['number'] == 1] == ['Pack A']


def test_webdav_scan_files_the_pack_under_its_show(sonarr, monkeypatch):
    from tests.test_library import TestWebDAVUnsupportedMemoization as Base
    from utils import library
    scanner = Base._make_scanner(Base())
    monkeypatch.setattr(library, '_discover_zurg_url', lambda mp: 'http://zurg:9999')
    monkeypatch.setattr(library, '_get_zurg_auth', lambda: None)

    def coll(href, name):
        return {'href': href, 'name': name, 'is_collection': True, 'size': 0}
    files = [{'href': f'/dav/shows/Season 2/{n}', 'name': n, 'is_collection': False, 'size': 5}
             for n in PACK]
    monkeypatch.setattr('utils.webdav.propfind', lambda url, depth, auth, timeout: (
        [coll('/dav/', ''), coll('/dav/shows/', 'shows')] if depth == 1
        else [coll('/dav/shows/', 'shows'), coll('/dav/shows/Season 2/', 'Season 2')] + files))
    _movies, shows = scanner._webdav_scan_mount()
    assert [s['title'] for s in shows] == ['Sister Wives']
    assert (3, 1) in shows[0]['_episodes']
