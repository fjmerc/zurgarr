"""A release's episode numbers against Sonarr's titles: a file whose title
fits another episode isn't linked on its number alone (Survivorman S04)."""

from unittest.mock import MagicMock

import pytest

import utils.library as lib
from utils.episode_numbering import UNPLACED, retag, title_confirms, title_says_other
from utils.library_dedup import parse_episode_numbers


def ep(season, number, title, runtime=45):
    return {'seasonNumber': season, 'episodeNumber': number, 'title': title, 'runtime': runtime}


SV = [
    ep(2, 1, 'Kalahari'), ep(2, 3, 'Labrador'),
    ep(4, 1, 'Norway Mountain – Part 1'), ep(4, 3, 'Tiburón Island Coast – Part 1'),
    ep(5, 1, 'Grenada Jungle'), ep(5, 2, 'Frigate Island'),
    ep(6, 2, 'Survivorman Bigfoot: Where the Myth Began'),
    ep(6, 3, 'Survivorman Bigfoot: Mystery of Bigfoot Mountain'),
    ep(8, 1, 'Survivorman and Son: Tofino'), ep(8, 3, 'Survivorman and Son: Ecuador'),
]
DD = [ep(1, 2, 'Optics', 47), ep(1, 5, 'With Interest', 40)]


@pytest.mark.parametrize('name,key', [
    ('Show.S02.E01.Kalahari.mkv', (2, 1)), ('Show S02 E01.mkv', (2, 1)),
    ('Show_S02_E01.mkv', (2, 1)), ('Show.S02E01.mkv', (2, 1)), ('Show.s2e1.mkv', (2, 1)),
])
def test_tag_written_apart(name, key):
    m = lib._EPISODE_ID_PATTERN.search(name)
    assert (int(m[1]), int(m[2])) == key
    assert parse_episode_numbers(name) == [key]
    assert parse_episode_numbers(retag(name, *key)) == [key]


def test_split_tag_is_closed_up_in_the_link_name():
    assert retag('Show.S02.E01.Kalahari.mkv', 2, 1) == 'Show.S02E01.Kalahari.mkv'
    assert retag('Show.s02e01.mkv', 2, 1) == 'Show.s02e01.mkv'


@pytest.mark.parametrize('name', ['Show.S2.E1.mkv', 'Show.S02.Extras.mkv', 'Show.S02.1080p.mkv'])
def test_not_a_split_tag(name):
    assert not lib._EPISODE_ID_PATTERN.search(name)


class TestTitleSaysOther:
    @pytest.mark.parametrize('key,name', [
        ((4, 1), 'Survivorman.S04E01.Mexican.Desert.Island.Pt.1.720p.HDTV.x264-DHD.mkv'),
        ((8, 1), 'Survivorman.S08E01.400p.238mb.hdtv.x264-][ Survivorman and Son (S01E03) - Ecuador ].mp4'),
    ])
    def test_another_episodes_title(self, key, name):
        assert title_says_other(key, name, SV, 'Survivorman')

    @pytest.mark.parametrize('key,name', [
        ((2, 1), 'Survivorman.S02.E01.Kalahari.720p.mkv'),
        ((5, 1), 'Survivorman.S05E01.Jungles.of.Grenada.720p.mkv'),
        ((5, 2), 'survivorman.s05e02.720p.hdtv.x264-killers.mkv'),
        ((2, 1), 'Survivorman.S02E01.Il.Deserto.ITA.1080p.mkv'),
        ((9, 9), 'Survivorman.S09E09.Ecuador.mkv'),
    ])
    def test_nothing_against_the_number(self, key, name):
        assert title_says_other(key, name, SV, 'Survivorman') == []


MORE = [
    ep(1, 1, 'Pilot Light'), ep(1, 2, 'TBA'), ep(1, 3, 'The Color of Nights'), ep(1, 4, 'The Arrivals'),
    ep(1, 5, 'Killers'), ep(1, 6, 'Dual'), ep(1, 7, 'The Final Problem'), ep(1, 8, 'Night Shift'),
    ep(1, 9, 'Departure'), ep(1, 10, 'The Return Home')]


@pytest.mark.parametrize('key,name', [
    ((1, 1), 'Show.S01E01-KILLERS.mkv'), ((1, 1), 'Show.S01E01.DUAL.1080p.mkv'),
    ((1, 1), 'Show.S01E01.Final.Cut.1080p.mkv'), ((1, 3), 'Show.S01E03.The.Colour.of.Night.mkv'),
    ((1, 4), 'Show.S01E04-E05.Arrival.Departure.mkv'), ((1, 2), 'Show.S01E02.The.Return.1080p.mkv'),
])
def test_right_files_are_not_doubted(key, name):
    assert title_says_other(key, name, MORE, 'Show') == []


def test_title_confirms_in_any_order():
    name = 'Survivorman-Bigfoot.S02E03.Mystery.of.Bigfoot.Mountain.720p.HDTV.x264-DHD.mkv'
    assert title_confirms(name, SV[7]['title'], 'Survivorman')
    assert not title_confirms(name, SV[6]['title'], 'Survivorman')
    assert not title_confirms(name, None, 'Survivorman')
    assert not title_confirms('Show.S02E03.Pilot.mkv', 'Pilot', 'Show')
    assert not title_confirms('Big.Show.S02E03.Pilot.mkv', 'Big Show Pilot', 'Big Show')
    assert not title_confirms('Show.S02E03E04.Norway.Mountain.mkv', 'Norway Mountain', 'Show')


@pytest.mark.parametrize('name,title,ok', [
    ('Show.S09E01.Norway.Mountain.Pt.1.720p.mkv', 'Norway Mountain – Part 1', True),
    ('Show.S09E01.Norway.Mountain.Pt.2.720p.DDP5.1.mkv', 'Norway Mountain – Part 1', False),
    ('Show.S09E03.Tiburon.Island.Coast.mkv', 'Tiburón Island Coast', True),
    ('Show.S09E03.Salt.&.Stone.mkv', 'Salt and Stone', True),
])
def test_title_spellings(name, title, ok):
    assert title_confirms(name, title, 'Show') is ok


@pytest.fixture
def sonarr(monkeypatch):
    client = MagicMock()
    client.lists = {1: SV, 2: DD}
    series = [{'id': 1, 'title': 'Survivorman', 'year': 2005},
              {'id': 2, 'title': 'Daredevil: Born Again', 'year': 2025}]
    monkeypatch.setattr('utils.arr_client.get_download_service', lambda t: (client, 'sonarr'))
    client.series = series
    client.down = False

    def answer(value):
        if client.down or value is None:
            raise RuntimeError('no answer')
        return value
    client._get.side_effect = lambda path, *a, **k: answer(client.series)
    client.get_episodes.side_effect = lambda sid, strict=False: answer(client.lists[sid])
    monkeypatch.setattr(lib, '_get_sonarr_episodes', lambda c, sid: client.lists[sid])
    return client


PACK = 'Survivorman.S01-S06.720p.HDTV.x264'
MYSTERY = 'Survivorman-Bigfoot.S02E03.Mystery.of.Bigfoot.Mountain.720p.mkv'
MEXICAN = 'Survivorman.S04E01.Mexican.Desert.Island.Pt.1.720p.mkv'


def read(season_files, folder=PACK):
    contents = {'files': [], 'season_files': {
        d: [(f, 5, f'/m/{d}/{f}') for f in files] for d, files in season_files.items()}}
    title, year = lib._parse_folder_name(folder)
    lib._load_sonarr_titles()
    eps = lib.LibraryScanner._collect_episodes_from_webdav(contents, folder)
    return lib._identify_release(folder, title, year, eps)[2]


def test_pack_with_its_own_numbering(sonarr):
    eps = read({
        'Season 04': [MEXICAN],
        'Survivorman.S02.720p.HDTV.x264': ['Survivorman.S02.E01.Kalahari.720p.mkv'],
        'Survivorman.S05.720p.HDTV.x264-Scene': ['survivorman.s05e02.720p.mkv',
                                                 'Survivorman.and.Son.Northern.Ontario.720p.mkv'],
        'Survivorman.S06.720p.HDTV.x264-Scene': [MYSTERY, 'Survivorman-Bigfoot.S02E02.720p.mkv'],
    })
    assert set(eps) == {(2, 1), (5, 2), (6, 3), (4, UNPLACED + 1), (6, UNPLACED + 202)}
    assert not any('_claims' in i for i in eps.values())
    assert all(retag(eps[k]['file'], *k) is None for k in eps if k[1] >= UNPLACED)


def test_every_claim_on_an_episode_is_tried(sonarr):
    other = 'Survivorman.S01E03.Big.Red.Truck.mkv'
    assert read({'Survivorman.S06.720p': [other, MYSTERY]})[(6, 3)]['file'] == MYSTERY


def test_special_from_another_season_needs_proof(sonarr):
    eps = read({'Survivorman.S00.720p': ['Survivorman.S02E03.Behind.It.mkv']})
    assert set(eps) == {(0, UNPLACED + 203)}


def test_sonarr_outage(sonarr):
    pack = {'Survivorman.S06.720p': [MYSTERY], 'Survivorman.S04.720p': [MEXICAN]}
    sonarr.lists[1] = None
    assert set(read(pack)) == {(6, UNPLACED + 203), (4, 1)}      # never asked: linking waits
    assert lib._sonarr_titles(sonarr, 1) is None
    sonarr.lists[1] = SV
    known = set(read(pack))
    assert known == {(6, 3), (4, UNPLACED + 1)}
    sonarr.lists[1] = None
    lib._episode_titles[1] = (-lib._EPISODE_TITLES_TTL, SV)     # stale, but all there is
    assert set(read(pack)) == known


def test_set_aside_release_is_not_added_again(sonarr):
    read({'Season 04': [MEXICAN]})
    assert lib._is_set_aside(PACK, 4, 1) and lib._is_set_aside(PACK, 4, None)
    assert not lib._is_set_aside(PACK, 4, 2) and not lib._is_set_aside('Other.S04', 4, 1)


@pytest.mark.parametrize('minutes,key', [(46.9, 2), (39.7, UNPLACED + 2), (None, UNPLACED + 2)])
def test_length_settles_a_wrong_title(sonarr, monkeypatch, minutes, key):
    monkeypatch.setattr('utils.media_check.probe_minutes', lambda p, **k: minutes)
    folder = 'Daredevil.Born.Again.S01E02.With.Interest.1080p.DSNP.WEB-DL-FLUX'
    lib._load_sonarr_titles()
    monkeypatch.setattr(lib.os.path, 'exists', lambda p: True)
    info = {'file': folder + '.mkv', 'path': f'/m/{folder}.mkv', 'size_bytes': 5}
    _t, _y, eps = lib._identify_release(folder, 'Daredevil Born Again', None, {(1, 2): info})
    assert set(eps) == {(1, key)}


def test_probe_uses_the_mounts_spelling_and_gives_up_on_a_hung_mount(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr('utils.media_check.probe_minutes',
                        lambda p, **k: seen.append(p) or (47 if 'A  B' in p else None))
    (tmp_path / 'A  B.mkv').touch()
    assert lib._probe_length(str(tmp_path / 'A & B.mkv')) == 47
    assert seen == [str(tmp_path / 'A  B.mkv')]
    for n in range(6):
        (tmp_path / f'{n}.mkv').touch()
        assert lib._probe_length(str(tmp_path / f'{n}.mkv')) is None
    assert len(seen) == 1 + lib._PROBE_MAX_FAILURES
    # after the pause the dead ones still wait, the others get their turn
    for p in lib._probe_failures:
        lib._probe_failures[p] -= lib._PROBE_PAUSE_SECONDS
    assert lib._probe_length(str(tmp_path / '0.mkv')) is None and len(seen) == 1 + lib._PROBE_MAX_FAILURES
    (tmp_path / 'A  B 2.mkv').touch()
    assert lib._probe_length(str(tmp_path / 'A  B 2.mkv')) == 47


def test_nested_folder_still_keeps_the_release_out(tmp_path):
    f = tmp_path / 'Show.S01-S02.720p' / 'Show.S01.720p'
    (f / 'Show.S01E02').mkdir(parents=True)
    (f / 'Show.S01E01.mkv').touch()
    assert lib._collect_episodes(str(f.parent)) == {}


def test_local_files_keep_their_own_number(tmp_path):
    f = tmp_path / 'Show (2004)' / 'Show (2004) S06'
    f.mkdir(parents=True)
    (f / 'Show (2004) S02E03 Mystery.mkv').touch()
    eps = lib._by_own_numbers(lib._collect_episodes(str(f.parent)))
    assert set(eps) == {(2, 3)} and '_claims' not in eps[(2, 3)]


def test_file_tagged_for_another_season_keeps_the_release(tmp_path):
    root = tmp_path / 'Show.S01-S06.720p'
    (root / 'Show.S06.720p').mkdir(parents=True)
    path = root / 'Show.S06.720p' / 'Show.S02E03.Some.Title.mkv'
    path.touch()
    problem = lib._show_release_problem(str(root), [((6, 3), str(path))], {(2, 3), (6, 3)})
    assert problem and 'S02E03' in problem


def test_set_aside_file_keeps_its_release(tmp_path):
    root = tmp_path / 'Show.S04E01.Third.Title.720p'
    root.mkdir()
    path = root / 'Show.S04E01.Third.Title.720p.mkv'
    path.touch()
    assert lib._show_release_problem(str(root), [((4, 1), str(path))], {(4, 1)}) is None
    assert lib._show_release_problem(str(root), [((4, UNPLACED + 1), str(path))], {(4, 1)})


def test_double_episode_with_split_tags():
    assert parse_episode_numbers('Show.S01.E05.S01.E06.mkv') == [(1, 5), (1, 6)]


def test_scene_group_is_not_a_clip_folder():
    assert not lib._is_junk_folder('Survivorman.S05.720p.HDTV.x264-Scene')
    assert lib._is_junk_folder('Deleted Scenes')
    assert lib._is_junk_folder('S01 Behind the Scenes')


SINGLE = 'Survivorman.S04E01.Tiburon.Island.Coast.720p'


def single():
    lib._load_sonarr_titles()
    info = {'file': SINGLE + '.mkv', 'path': f'/m/{SINGLE}/{SINGLE}.mkv'}
    return set(lib._identify_release(SINGLE, 'Survivorman', None, {(4, 1): info})[2])


def test_known_titles_survive_a_full_outage(sonarr, monkeypatch):
    assert single() == {(4, UNPLACED + 1)}
    sonarr.down = True
    assert single() == {(4, UNPLACED + 1)}
    assert not lib._unchecked_releases


@pytest.mark.parametrize('series_down', [True, False])
def test_nothing_is_deleted_on_unchecked_numbers(sonarr, monkeypatch, series_down):
    sonarr.down = series_down
    sonarr.lists[1] = None
    assert single() == {(4, 1)}
    index = {('survivorman', 4, 1): f'/m/{SINGLE}/{SINGLE}.mkv', ('other', 1, 1): '/m/Other/o.mkv'}
    assert lib._unchecked_shows(index) == {'survivorman'}


def test_enforcement_skips_unchecked_shows(monkeypatch, tmp_path):
    monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')
    monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', '/m')
    monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/m')
    switched = []
    monkeypatch.setattr('utils.library_prefs.replace_local_with_symlinks',
                        lambda *a, **k: switched.append(a) or {'switched': 0, 'errors': []})
    sc = lib.LibraryScanner()
    sc._local_tv_path = str(tmp_path)
    local = tmp_path / 'a.mkv'
    local.touch()
    show = {'title': 'Survivorman', 'season_data': [
        {'number': 4, 'episodes': [{'number': 1, 'source': 'both'}]}]}
    args = ([show], [], {'survivorman': 'prefer-debrid'},
            {('survivorman', 4, 1): f'/m/{SINGLE}/x.mkv'}, {('survivorman', 4, 1): str(local)})
    lib._unchecked_releases.add(lib._same_release_key(SINGLE))
    sc._enforce_preferences(*args)
    assert not switched
    lib._unchecked_releases.clear()
    sc._enforce_preferences(*args)
    assert switched


def test_new_series_without_episodes_yet_is_asked_again(sonarr):
    sonarr.lists[1] = []
    assert lib._sonarr_titles(sonarr, 1) is None
    sonarr.lists[1] = SV
    assert lib._sonarr_titles(sonarr, 1) == SV


def test_failing_series_dont_hold_up_the_others(sonarr, monkeypatch):
    sonarr.series = [{'id': i} for i in range(40)]
    asked = []

    def get(sid, strict=False):
        asked.append(sid)
        if sid < 3:
            raise RuntimeError('500')
        return SV
    sonarr.get_episodes.side_effect = get
    lib._load_sonarr_titles()
    assert set(lib._episode_titles) == set(range(3, 40))
    monkeypatch.setattr(lib, '_LOAD_TITLES_SECONDS', -1)
    asked.clear()
    lib._load_sonarr_titles()
    assert asked == []


def test_set_aside_verdict_expires(sonarr):
    single()
    assert lib._is_set_aside(SINGLE, 4, 1)
    when, eps = lib._set_aside[lib._same_release_key(SINGLE)]
    lib._set_aside[lib._same_release_key(SINGLE)] = (when - lib._VERDICT_SECONDS, eps)
    assert not lib._is_set_aside(SINGLE, 4, 1)


def test_file_the_link_pass_refused_is_set_aside(monkeypatch):
    monkeypatch.setattr('utils.arr_client.get_download_service', lambda t: (None, None))
    path = f'/m/{SINGLE}/{SINGLE}.mkv'
    assert single() == {(4, 1)}
    lib._refused_files.add(path)
    assert single() == {(4, UNPLACED + 1)}


def test_unchecked_release_is_never_deleted_or_switched_to(monkeypatch, tmp_path):
    """Prefer-local, manual removal and a switch all end at these two."""
    root = tmp_path / SINGLE
    root.mkdir()
    path = root / f'{SINGLE}.mkv'
    path.touch()
    args = (str(root), [((4, 1), str(path))], {(4, 1)})
    assert lib._show_release_problem(*args) is None
    lib._unchecked_releases.add(lib._same_release_key(SINGLE))
    assert 'could not be checked' in lib._show_release_problem(*args)
    ok, why = lib.verify_switch_identity('/l/S/a.mkv', str(path), '/l', 'show', [str(tmp_path)])
    assert not ok and 'could not be checked' in why


@pytest.mark.parametrize('unchecked', [True, False])
def test_prefer_local_deletes_no_unchecked_torrent(monkeypatch, tmp_path, unchecked):
    monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')
    root = tmp_path / 'mount' / SINGLE
    root.mkdir(parents=True)
    cloud = root / f'{SINGLE}.mkv'
    cloud.touch()
    local = tmp_path / 'local.S04E01.mkv'
    local.touch()
    client = MagicMock()
    client.find_torrents_by_title.return_value = [{'id': 't1', 'filename': SINGLE, 'name': SINGLE}]
    monkeypatch.setattr('utils.debrid_client.get_debrid_client', lambda *a, **k: (client, 'realdebrid'))
    monkeypatch.setattr(lib, '_debrid_release_dirs', lambda paths, are_files: {str(root)})
    if unchecked:
        lib._unchecked_releases.add(lib._same_release_key(SINGLE))
    show = {'title': 'Survivorman', 'season_data': [
        {'number': 4, 'episodes': [{'number': 1, 'source': 'both'}]}]}
    lib.LibraryScanner()._enforce_preferences(
        [show], [], {'survivorman': 'prefer-local'},
        {('survivorman', 4, 1): str(cloud)}, {('survivorman', 4, 1): str(local)})
    assert client.delete_torrent.called is not unchecked


@pytest.mark.parametrize('series,unchecked', [
    ([{'id': 1, 'title': 'Survivorman: Les Stroud', 'year': 2005}], True),
    ([{'id': 1, 'title': 'Survivorman'}, {'id': 2, 'title': 'Survivorman'}], True),
    ([{'id': 1, 'title': 'Survivorman'}], False),
    ([], False),        # an empty Sonarr manages nothing
])
def test_only_one_show_of_the_name_counts_as_checked(sonarr, series, unchecked):
    sonarr.series = series
    single()
    assert bool(lib._unchecked_releases) is unchecked


def test_refused_request_is_not_an_empty_sonarr(sonarr):
    assert single() == {(4, UNPLACED + 1)}
    sonarr._get.side_effect = lambda path, *a, **k: None        # e.g. 401
    assert single() == {(4, UNPLACED + 1)}
    lib._known_series = None
    assert single() == {(4, 1)} and lib._unchecked_releases


def test_scan_asks_sonarr_nothing(sonarr):
    lib._load_sonarr_titles()
    sonarr.reset_mock()
    info = {'file': SINGLE + '.mkv', 'path': f'/m/{SINGLE}/{SINGLE}.mkv'}
    lib._check_titles(SINGLE, 'Survivorman', None, {(4, 1): info})
    lib._check_titles(SINGLE, 'Not There', None, {(4, 1): info})
    assert not sonarr.method_calls


def test_file_not_on_the_mount_yet_is_probed_later(tmp_path, monkeypatch):
    monkeypatch.setattr('utils.media_check.probe_minutes', lambda p, **k: 47)
    path = tmp_path / 'new.mkv'
    assert lib._probe_length(str(path)) is None and not lib._probe_failures
    path.touch()
    assert lib._probe_length(str(path)) == 47


def test_unchecked_marks_survive_a_restart(tmp_path):
    sc = lib.LibraryScanner()
    sc._library_cache_path = str(tmp_path / 'cache.json')
    index = {('survivorman', 4, 1): f'/m/{SINGLE}/x.mkv'}
    lib._unchecked_releases.add(lib._same_release_key(SINGLE))
    sc._persist_cache({'movies': [], 'shows': [], 'last_scan': '', 'scan_duration_ms': 1}, index, {}, {})
    lib._unchecked_releases.clear()
    sc._load_persisted_cache()
    assert sc.cloud_copy_unchecked('Survivorman', 4, {1})
    assert sc.cloud_copy_unchecked('Survivorman')
    assert not sc.cloud_copy_unchecked('Survivorman', 4, {2})
    assert not sc.cloud_copy_unchecked('Other')
    sc._path_index = {('survivorman (2004)', 4, 1): f'/m/{SINGLE}/x.mkv'}
    assert sc.cloud_copy_unchecked('Survivorman', 4, {1})


def test_release_with_a_set_aside_file_is_kept(tmp_path):
    root = tmp_path / SINGLE
    root.mkdir()
    path = root / f'{SINGLE}.mkv'
    path.touch()
    lib._set_aside[lib._same_release_key(SINGLE)] = (0, {(4, 1)})
    assert 'another episode' in lib._show_release_problem(str(root), [((4, 1), str(path))], {(4, 1)})


@pytest.mark.parametrize('unchecked', [True, False])
def test_remove_local_keeps_what_may_be_the_only_copy(monkeypatch, unchecked):
    import io
    import json
    import utils.status_server as ss
    client = MagicMock()
    client.remove_episodes.return_value = {'status': 'error', 'message': 'stop here'}
    monkeypatch.setattr('utils.arr_client.get_download_service', lambda t: (client, 'sonarr'))
    scanner = MagicMock()
    scanner.cloud_copy_unchecked.return_value = unchecked
    monkeypatch.setattr(lib, 'get_scanner', lambda: scanner)
    handler = ss.StatusHandler.__new__(ss.StatusHandler)
    body = json.dumps({'title': 'Survivorman', 'type': 'show', 'season': 4, 'episodes': [1]}).encode()
    handler.path, handler.rfile = '/api/library/remove-local', io.BytesIO(body)
    handler.headers = {'Content-Length': str(len(body))}
    sent = []
    handler._send_json_response = lambda code, text: sent.append((code, text))
    handler._check_auth = lambda *a, **k: True
    handler._origin_allowed = lambda: True
    handler.auth_credentials = 'set'
    handler.do_POST()
    scanner.cloud_copy_unchecked.assert_called_once_with('Survivorman', 4, {1})
    assert client.remove_episodes.called is not unchecked
    assert sent[0][0] == 400 and ('only copy' in sent[0][1]) is unchecked
