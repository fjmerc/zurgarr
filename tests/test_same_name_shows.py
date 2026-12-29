"""Two shows under one name, and packs named "Show Season S01-S10".

Prod 2026-12-28: Wanted recovery added "Alone UK S01" for the US "Alone" and
its six episodes were linked as the US season 1, while the pack holding the
real seasons stayed invisible.
"""

import os

import pytest

import utils.library as library
import utils.tmdb as tmdb
from utils.library import LibraryScanner, _collect_episodes, _release_matches_title

PACK = 'Alone Season S01-S10 Complete (2015-2023) 720p x264 aac 2.0.djd'
UK = 'Alone UK S01 1080p WEBRip x264.aac 2.0 .engsub [djd]'
US_ID, UK_ID = 63726, 231625
CACHE = {'shows': {
    'alone': {'tmdb_id': US_ID, 'imdb_id': 'tt4803766', 'title': 'Alone'},
    'alone uk': {'tmdb_id': UK_ID, 'imdb_id': 'tt27795373', 'title': 'Alone'},
}, 'movies': {}}


def _touch(*parts):
    os.makedirs(os.path.dirname(os.path.join(*parts)), exist_ok=True)
    open(os.path.join(*parts), 'w').close()


@pytest.fixture
def cached_ids(monkeypatch):
    monkeypatch.setattr('utils.tmdb.get_cached_tmdb_ids', lambda: {
        'shows': {k: v['tmdb_id'] for k, v in CACHE['shows'].items()}, 'movies': {}})
    monkeypatch.setattr('utils.tmdb.get_show_countries',
                        lambda i: {US_ID: ('US',), UK_ID: ('GB',), 1: ('US',), 2: ('GB',)}.get(i, ()))


class TestSeasonRangePack:

    def _names(self):
        return [('Alone Season 01', 'Alone S01E01 - And So It Begins.mkv'),
                ('Alone Season 10', 'Alone S10E11 - By Any Means.mkv')]

    def test_found_on_the_mount_and_in_listings(self, tmp_dir):
        for d, f in self._names():
            _touch(tmp_dir, PACK, d, f)
        assert set(_collect_episodes(os.path.join(tmp_dir, PACK))) == {(1, 1), (10, 11)}
        contents = {'files': [], 'season_files': {
            d: [(f, 5, f'/m/{PACK}/{d}/{f}')] for d, f in self._names()}}
        assert set(LibraryScanner._collect_episodes_from_webdav(contents, PACK)) == {
            (1, 1), (10, 11)}

    def _place(self, folder, files):
        title, year = library._parse_folder_name(folder)
        eps = {(1, i): {'file': f} for i, f in enumerate(files, 1)}
        return library._place_season_folder(folder, title, year, eps)[0]

    def test_show_is_named_by_its_files(self):
        assert self._place(PACK, [f for _d, f in self._names()]) == 'Alone'

    @pytest.mark.parametrize('files', [
        ['Hunting Season S01E01.mkv'],
        ['Hunting S01E01.mkv', 'Hunting Season S01E02.mkv'],
        ['S01E01.mkv'],
    ])
    def test_a_title_ending_in_season_is_kept(self, files):
        assert self._place('Hunting Season S01-S02 1080p', files) == 'Hunting Season'

    @pytest.mark.parametrize('name, release, expected', [
        ('Alone Season 01', PACK, True),
        ('Alone Season 11', PACK, False),                 # outside the range
        ('Alone UK Season 01', PACK, False),              # another show
        ('Alone Season 01 Extras', PACK, False),
        ('Show Season 1', 'Show S01-S05 (2019-2023) 1080p', True),
        ('Show Season 1', 'Show (2019-2023) S01-S05 1080p', False),  # title reads with the years
        ('Show S01', 'Show (2019-2023) S01-S05 1080p', False),
        ('Show Season 1', 'Show (2019-2023) Complete', False),       # no range
        ('Show Season 1', 'Show (1978) + (2004) S01-S05', False),    # two shows
        ('Show Season 1', 'Show (1978-1980) + (2004-2009) S01-S05', False),
        ('Show Season 1', 'Show (2023-2019) S01-S05', False),
        ('Hunting Season S01', 'Hunting Season S01-S02 1080p', True),
    ])
    def test_which_subfolders_count(self, name, release, expected):
        assert library._same_show_subdir(name, release) is expected

    @pytest.mark.parametrize('release', [PACK, 'Alone S01-S10 (2015-2023) 720p'])
    def test_never_replaces_a_local_file(self, monkeypatch, release):
        series = [{'title': 'Alone', 'year': 2015, 'path': '/data/tv/Alone (2015)'}]
        monkeypatch.setattr('utils.arr_client.get_download_service', lambda k: (object(), 'sonarr'))
        monkeypatch.setattr(library, '_get_sonarr_series_list', lambda c: series)
        monkeypatch.setattr('utils.tmdb.get_yearless_collision_bases', lambda: {})

        def ok(folder, sub):
            return library.verify_switch_identity(
                '/tv/Alone (2015)/Season 01/Alone S01E01.mkv',
                f'/data/torbox/{folder}/{sub}/Alone S01E01.mkv', '/tv', 'show', ['/data/torbox'])[0]
        assert not ok(release, 'Alone Season 01')
        assert ok('Alone S01-S10 720p', 'Alone S01')        # plainly named: as before

    @pytest.mark.parametrize('release', [PACK, 'Alone S01-S10 (2015-2023) 720p'])
    def test_never_reads_as_safe_to_delete(self, tmp_dir, release):
        """Linking such a pack is worth a good guess; deleting it is not."""
        _touch(tmp_dir, release, 'Alone Season 01', 'Alone S01E01.mkv')
        folder = os.path.join(tmp_dir, release)
        path = os.path.join(folder, 'Alone Season 01', 'Alone S01E01.mkv')
        videos = [(os.path.join('Alone Season 01', 'Alone S01E01.mkv'), 1)]
        assert library._uncovered_video(folder, videos, [((1, 1), path)], {(1, 1)})


class TestCountryVersions:

    @pytest.mark.parametrize('release, title, expected', [
        (UK, 'Alone', False),
        ('Alone.Australia.S01E01.1080p.WEB', 'Alone', False),
        ('Love.Island.USA.S05E01.720p', 'Love Island', False),
        ('The Traitors (US) S02 1080p', 'The Traitors', False),
        ('The Traitors New Zealand S01', 'The Traitors', False),
        ('Alone UK 2023 S01 1080p', 'Alone', False),
        ('Alone.2023.UK.S01E01.1080p', 'Alone', False),
        ('Alone (2023) UK S01', 'Alone', False),
        ('Alone UK S01-S02 720p', 'Alone', False),
        ('Alone UK Season S01-S02 Complete 720p', 'Alone', False),
        ('Alone UK Seasons 1-2', 'Alone', False),
        ('Alone UK Complete S01 1080p', 'Alone', False),
        ('Alone.U.K.S01.1080p', 'Alone', False),
        ('Alone UK The Complete Series 720p', 'Alone', False),
        ('Alone.UK.Series.1.1080p', 'Alone', False),
        ('Alone UK 1080p S01', 'Alone', False),
        ('Alone.UK.REPACK.S01', 'Alone', False),
        ('Alone The Complete Series 720p', 'Alone', True),
        ('[TGx] Alone [UK] S01 1080p', 'Alone', False),
        ('Alone.US.S01.1080p', 'Alone', True),
        # the show itself carries the country
        ('Shameless.US.S01.1080p', 'Shameless (US)', True),
        ('MasterChef.Australia.S10E01', 'MasterChef Australia', True),
        # not a country version
        (PACK, 'Alone', True),
        ('Alone.S06E01.1080p.WEB.h264-TBS[rartv]', 'Alone', True),
        ('The.Last.of.Us.S01E01.1080p', 'The Last of Us', True),
        ('Life.Larry.and.the.Pursuit.of.Unhappiness.An.Almost.History.of.America.S01E04',
         'Life, Larry and the Pursuit of Unhappiness', True),
        ('Harry.Potter.and.the.Philosophers.Stone.S01E01.ITA', 'Harry Potter', True),
        ('Dallas.US.Marshals.S01E01', 'Dallas', True),
    ])
    def test_release_check(self, cached_ids, release, title, expected):
        assert _release_matches_title(release, title) is expected

    def test_films_are_not_affected(self):
        assert _release_matches_title('Death.at.a.Funeral.UK.2007.1080p',
                                      'Death at a Funeral', 2007, movie=True)

    @pytest.mark.parametrize('release, title, tmdb_id, expected', [
        ('Shameless.UK.S01.1080p', 'Shameless', 2, True),
        ('Shameless.US.S01.1080p', 'Shameless', 2, False),
        ('The.Office.US.S01.1080p', 'The Office', 1, True),
        ('Kitchen.Nightmares.US.S08E01', 'Kitchen Nightmares', 1, True),
        ('Kitchen.Nightmares.US.S08E01', 'Kitchen Nightmares', 3, False),    # unknown
    ])
    def test_the_shows_own_country_is_fine(self, cached_ids, release, title, tmdb_id, expected):
        assert _release_matches_title(release, title, tmdb_id=tmdb_id) is expected

    def test_without_a_tmdb_key_nothing_is_refused(self, monkeypatch):
        monkeypatch.setattr(tmdb, '_get_api_key', lambda: '')
        assert _release_matches_title(UK, 'Alone', tmdb_id=US_ID)

    def test_country_lookups_are_remembered_failures_for_a_while(self, monkeypatch):
        answers, calls, now = [None, {'origin_country': ['US']}], [], [1000]
        monkeypatch.setattr(tmdb, '_show_countries', {})
        monkeypatch.setattr(tmdb, '_get_api_key', lambda: 'k')
        monkeypatch.setattr(tmdb.time, 'monotonic', lambda: now[0])
        monkeypatch.setattr(tmdb, '_api_get', lambda p: calls.append(p) or answers.pop(0))
        assert tmdb.get_show_countries(None) == () and not calls
        assert [tmdb.get_show_countries(7) for _ in range(3)] == [(), (), ()]
        now[0] += 601
        assert [tmdb.get_show_countries(7) for _ in range(2)] == [('US',), ('US',)]
        assert len(calls) == 2

    def test_torbox_alternative_goes_by_the_cached_title(self, cached_ids):
        """The blackhole knows only the approved release's title, no id."""
        assert not _release_matches_title(UK, 'Alone')
        assert _release_matches_title('Alone.US.S01.1080p', 'Alone')
        assert not _release_matches_title('Unseen.UK.S01.1080p', 'Unseen')


class TestSameNameStaysApart:

    def _enrich(self, monkeypatch, shows_cache, *items):
        cache = {'shows': {k: dict(v, cached_at='x', seasons=[{'number': n, 'episodes': []}
                                                              for n in v.get('seasons', [1])])
                           for k, v in shows_cache.items()}, 'movies': {}}
        monkeypatch.setattr(tmdb, '_load_cache', lambda: cache)
        monkeypatch.setattr(tmdb, '_get_api_key', lambda: 'k')
        monkeypatch.setattr(tmdb, '_is_fresh', lambda e: True)
        monkeypatch.setattr(tmdb, 'background_populate_cache', lambda items: None)
        shows = [{'title': t, 'year': y, 'episodes': 1,
                  'season_data': [{'number': n, 'episodes': []} for n in range(1, top + 1)]}
                 for t, y, top in items]
        library._enrich_with_tmdb_cache([], shows, _shared_tmdb_cache=cache)
        return shows

    @pytest.mark.parametrize('us_key, uk_key, uk_title, uk_year', [
        ('alone', 'alone uk', 'Alone UK', None),
        ('alone (2015)', 'alone uk', 'Alone UK', None),
        ('alone', 'alone uk (2023)', 'Alone UK', 2023),
        ('alone', 'alone uk', 'Alone UK', 2023),
        ('alone', 'alone uk', 'Alone UK djd', None),        # by prefix
    ])
    def test_not_renamed_to_another_shows_title(self, monkeypatch, us_key, uk_key,
                                                uk_title, uk_year):
        us, uk = CACHE['shows']['alone'], CACHE['shows']['alone uk']
        show, = self._enrich(monkeypatch, {us_key: us, uk_key: uk}, (uk_title, uk_year, 1))
        assert show['title'] == uk_title
        assert show['imdb_id'] in (None, uk['imdb_id'])

    def test_same_show_is_still_renamed(self, monkeypatch):
        us = CACHE['shows']['alone']
        show, = self._enrich(monkeypatch, {'alone': us, 'alone us': us}, ('Alone US', None, 1))
        assert (show['title'], show['_title_tmdb_id']) == ('Alone', US_ID)

    def test_change_of_capitals_is_not_a_rename(self, monkeypatch):
        """The folder names the show itself: matched by name, as before."""
        reboot = {'tmdb_id': 9, 'title': 'Quantum Leap'}
        show, = self._enrich(monkeypatch, {'quantum leap': reboot}, ('quantum leap', None, 1))
        assert show['title'] == 'Quantum Leap' and '_title_tmdb_id' not in show

    def test_rename_by_season_keeps_its_own_id(self, monkeypatch):
        """"Daredevil S01-S03" is cached as Born Again but is the 2015 show."""
        cache = {'daredevil': {'tmdb_id': 2, 'title': 'Daredevil: Born Again', 'seasons': [1, 2]},
                 "marvel's daredevil": {'tmdb_id': 1, 'title': "Marvel's Daredevil",
                                        'seasons': [1, 2, 3]}}
        show, = self._enrich(monkeypatch, cache, ('Daredevil', None, 3))
        assert show['title'] == "Marvel's Daredevil"
        infos = [{'title': "Marvel's Daredevil", 'tmdbId': 1, 'path': '/a'},
                 {'title': 'Daredevil: Born Again', 'tmdbId': 2, 'path': '/b'}]
        maps = library.arr_title_maps(infos, None, True)
        got = library._match_arr_entry(
            show['title'], None, show['_parsed_title'], *maps, {'daredevil': 2}, True, 3,
            _tmdb_cache={}, title_tmdb_id=show['_title_tmdb_id'])
        assert got['folder'] == 'a'

    def _match(self, title_id, arr_id=US_ID):
        info = {'title': 'Alone', 'folder': 'Alone (2015)', 'tmdb_id': arr_id}
        return library._match_arr_entry(
            'Alone', None, 'Alone UK', {'alone': info}, {'alone': info}, {arr_id: info}, {},
            is_tv=True, _tmdb_cache={}, title_tmdb_id=title_id) is info

    def test_renamed_item_is_matched_by_id_not_by_name(self):
        assert not self._match(UK_ID)
        assert self._match(US_ID)
        assert self._match(None)
        assert self._match(UK_ID, arr_id=None)

    def test_prefix_hop_into_a_local_copy_needs_the_same_id(self):
        same = library._local_is_canonical
        assert not same({'title': 'Alone', 'tmdb_id': UK_ID}, 'alone', None, CACHE['shows'])
        assert same({'title': 'Alone', 'tmdb_id': US_ID}, 'alone', 2015, CACHE['shows'])
        assert same({'title': 'Other', 'tmdb_id': 5}, 'other', None, CACHE['shows'])
