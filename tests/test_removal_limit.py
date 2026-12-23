"""SYMLINK_REMOVAL_LIMIT: too many broken links at once are kept, not removed."""
import os
import shutil

import pytest

from tests.test_cleanup_mount_drop import left, setup  # noqa: F401
from utils import scheduled_tasks

BOTH = pytest.mark.parametrize('run', ['cleanup', 'verify'])


@pytest.fixture(autouse=True)
def told(monkeypatch):
    out = {'notes': [], 'events': []}
    monkeypatch.setattr(scheduled_tasks, '_held', {})
    monkeypatch.setattr(scheduled_tasks, '_held_announced_at', None)
    monkeypatch.setattr('utils.notifications.notify', lambda *a, **k: out['notes'].append(a))
    monkeypatch.setattr(scheduled_tasks._history, 'log_event',
                        lambda *a, **k: out['events'].append((k.get('meta') or {}).get('cause')))
    return out


@BOTH
def test_over_the_limit_nothing_is_removed(setup, run, told, monkeypatch):  # noqa: F811
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '3')
    setup[run]()
    assert left(setup) == 4
    assert [n[0] for n in told['notes']] == ['health_error']
    assert told['events'].count('symlink_removal_held') == 1


@BOTH
@pytest.mark.parametrize('limit', ['4', '0', '', 'nonsense'])
def test_at_the_limit_or_without_one_links_are_removed(setup, run, told, limit, monkeypatch):  # noqa: F811
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', limit)
    setup[run]()
    assert left(setup) == 0
    assert 'symlink_removal_held' not in told['events']


@BOTH
def test_a_season_pack_counts_once(setup, run, monkeypatch):  # noqa: F811
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '1')
    for n, link in enumerate(setup['links']):
        os.unlink(link)
        os.symlink(f'/mnt/debrid_torbox/Pack/e{n}.mkv', link)
    setup[run]()
    assert left(setup) == 0


@BOTH
def test_a_mount_that_dropped_is_not_reported_as_dead_torrents(setup, run, told, monkeypatch):  # noqa: F811
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '3')
    real = scheduled_tasks.drop_unanswering

    def dropped(*a):
        shutil.rmtree(setup['tb'] / 'Keep')
        return real(*a)
    monkeypatch.setattr(scheduled_tasks, 'drop_unanswering', dropped)
    setup[run]()
    assert left(setup) == 4
    assert told['notes'] == []


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(scheduled_tasks.time, 'monotonic', lambda: now[0])
    return now


def links(*nums):
    return [(f'/l{n}', f'/m/Rel{n}/f.mkv') for n in nums]


def test_said_once_then_daily_and_again_after_it_clears(told, clock, monkeypatch):
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '2')

    def kept(*nums):
        return not scheduled_tasks.removable_links('t', links(*nums), ['/m/'], ['/m/'])
    assert kept(1, 2, 3) and kept(1, 2, 3) and len(told['notes']) == 1
    clock[0] += 24 * 3600
    assert kept(4, 5, 6) and len(told['notes']) == 2
    scheduled_tasks.removable_links('t', [], ['/m/'], ['/m/'])      # all back
    assert kept(4, 5, 6) and len(told['notes']) == 3


@BOTH
def test_links_still_broken_after_a_day_are_removed(setup, run, clock, monkeypatch):  # noqa: F811
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '3')
    setup[run]()
    clock[0] += 25 * 3600
    setup[run]()
    assert left(setup) == 4                 # a day passed, but only seen broken twice
    setup[run]()
    assert left(setup) == 0


def test_dead_links_do_not_block_later_cleanups(clock, monkeypatch):
    # The April 2026 lock-up: dead links stayed over the threshold for good.
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '2')

    def go(*nums):
        return [n for n, _ in scheduled_tasks.removable_links('t', links(*nums), ['/m/'], ['/m/'])]
    assert go(1, 2, 3) == []
    clock[0] += 12 * 3600
    assert go(1, 2, 3, 4, 5, 6) == []
    clock[0] += 13 * 3600
    assert go(1, 2, 3, 4, 5, 6) == ['/l1', '/l2', '/l3']
    clock[0] += 12 * 3600
    assert go(4, 5, 6, 7) == ['/l4', '/l5', '/l6', '/l7']   # one new one is under the limit


@BOTH
def test_a_pass_without_the_mount_keeps_the_hold(setup, run, clock, monkeypatch):  # noqa: F811
    # Held, then the mount is down for a pass, then all but one are back.
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '3')
    setup[run]()
    shutil.rmtree(setup['tb'] / 'Keep')
    setup[run]()
    for n in range(4):
        (setup['tb'] / f'Rel{n}').mkdir()
        if n:
            (setup['tb'] / f'Rel{n}' / f'e{n}.mkv').touch()
    clock[0] += 3600
    setup[run]()
    assert left(setup) == 4


@BOTH
def test_time_without_the_mount_does_not_count_or_reset(setup, run, clock, monkeypatch):  # noqa: F811
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '3')

    def go(hours):
        clock[0] += hours * 3600
        setup[run]()
        return left(setup)
    assert [go(0), go(10), go(10)] == [4, 4, 4]        # 20 h seen broken
    shutil.rmtree(setup['tb'] / 'Keep')
    assert go(1) == 4
    (setup['tb'] / 'Keep').mkdir()
    assert go(30) == 4                                  # the outage isn't counted
    assert go(5) == 0


def test_the_last_held_ones_stay_held_while_the_debrid_recovers(clock, monkeypatch):
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '2')

    def go(*nums):
        return [n for n, _ in scheduled_tasks.removable_links('t', links(*nums), ['/m/'], ['/m/'])]
    assert go(1, 2, 3) == []
    assert go(1) == []
    assert go(1, 9) == ['/l9']              # broke on its own since: routine
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '0')
    assert go(1) == ['/l1']


@pytest.mark.parametrize('target, folder', [
    ('/tb/Pack/Season 01/e.mkv', '/tb/Pack'), ('/tb/Pack/e.mkv', '/tb/Pack'),
    ('/rd/shows/Pack/Season 01/e.mkv', '/rd/shows/Pack'), ('/rd/movies/Rel/f.mkv', '/rd/movies/Rel'),
    ('/tb/movies/f.mkv', '/tb/movies'), ('/rd/__all__/Rel/f.mkv', '/rd/__all__/Rel'), ('/else/x/f.mkv', '/else/x'),
])
def test_torrents_are_told_apart_by_their_own_folder(target, folder, monkeypatch):
    monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX', '/tb')
    assert scheduled_tasks._torrent_folder(target, ['/rd/', '/tb/']) == folder


def test_the_real_history_event_can_be_shown(tmp_path, monkeypatch):
    from utils import activity_format, history
    monkeypatch.undo()                      # the real log_event
    monkeypatch.setattr(scheduled_tasks, '_held', {})
    monkeypatch.setattr(scheduled_tasks, '_held_announced_at', None)
    sent = []

    def notify(event, title, body, level='info'):
        sent.append((event, level))
    monkeypatch.setattr('utils.notifications.notify', notify)
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '2')
    history.init(str(tmp_path))
    try:
        scheduled_tasks.removable_links('t', links(1, 2, 3), ['/m/'], ['/m/'])
        [ev] = history.query()['events']
    finally:
        history._file_path = None
    assert ev['meta']['torrents'] == 3 and sent == [('health_error', 'error')]
    assert '3 torrents' in str(activity_format._fmt_symlink_removal_held(ev, ev['meta']))


def test_a_torrent_that_came_back_starts_over(clock, monkeypatch):
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '1')
    for nums in ((1, 2, 3), (1, 2, 3), (2, 3)):
        assert scheduled_tasks.removable_links('t', links(*nums), ['/m/'], ['/m/']) == []
    clock[0] += 25 * 3600
    got = scheduled_tasks.removable_links('t', links(1, 2, 3, 4), ['/m/'], ['/m/'])
    assert [n for n, _ in got] == ['/l2', '/l3']


@BOTH
@pytest.mark.parametrize('new', ['file', 'link', 'relative link'])
def test_a_link_replaced_since_the_walk_is_kept(setup, run, new, monkeypatch):  # noqa: F811
    real, path = scheduled_tasks.drop_unanswering, setup['links'][0]

    def replace(*a):
        os.unlink(path)
        if new == 'file':
            with open(path, 'w') as f:
                f.write('a real episode')
        else:
            os.symlink('/mnt/debrid_torbox/Other/e0.mkv' if new == 'link' else 'other.mkv', path)
        return real(*a)
    monkeypatch.setattr(scheduled_tasks, 'drop_unanswering', replace)
    setup[run]()
    assert os.path.lexists(path) and not any(map(os.path.lexists, setup['links'][1:]))


def test_a_repair_does_not_overwrite_a_file_that_replaced_the_link(setup, monkeypatch):  # noqa: F811
    path = setup['links'][0]
    found = setup['tb'] / 'Rel0'

    def find(release, _mount):
        if release != 'Rel0':
            return None, None
        found.mkdir()
        (found / 'e0.mkv').touch()
        os.unlink(path)
        with open(path, 'w') as f:
            f.write('a real episode')
        return str(found), ''
    monkeypatch.setattr(scheduled_tasks, '_find_release_on_mount', find)
    setup['verify']()
    assert not os.path.islink(path) and open(path).read() == 'a real episode'
    assert not os.path.lexists(path + '.repair_tmp')


@pytest.mark.parametrize('first, second', [('cleanup', 'verify'), ('verify', 'cleanup')])
def test_one_pass_respects_the_others_hold(setup, first, second, clock, monkeypatch):  # noqa: F811
    monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '3')
    setup[first]()
    for n in (0, 1):                        # the debrid is coming back
        (setup['tb'] / f'Rel{n}').mkdir()
        (setup['tb'] / f'Rel{n}' / f'e{n}.mkv').touch()
    setup[second]()
    assert left(setup) == 4
    # ...but a hold the other pass never renews doesn't last for good
    clock[0] += 25 * 3600
    setup[second]()
    setup[second]()
    assert left(setup) == 2


@BOTH
def test_a_lost_pack_is_searched_by_name_and_season(setup, run, monkeypatch):  # noqa: F811
    monkeypatch.setenv('GAP_FILL_ENABLED', 'true')
    files = ['Season 3/Show.S03E01.mkv', 'Season 3/e2.mkv', 'S04/Show s04e01.mkv', 'Extras/x.mkv']
    show = os.path.dirname(os.path.dirname(setup['links'][0]))
    for link, name in zip(setup['links'], files):
        os.unlink(link)                     # out of "Season 01": the torrent's file has to say
        link = os.path.join(show, os.path.basename(link))
        setup['links'].append(link)
        os.symlink(f'/mnt/debrid_torbox/Show S01-S04 1080p/{name}', link)
    asked = set()
    monkeypatch.setattr(scheduled_tasks, '_attempt_arr_research',
                        lambda name, season=None, owner=None: asked.add((name, season, owner)))
    setup[run]()
    assert left(setup) == 0
    assert asked == {('Show S01-S04 1080p', s, ('show', 'Show')) for s in (3, 4, None)}


@pytest.mark.parametrize('season, wanted', [(3, [31]), (0, [1])])
def test_search_uses_the_lost_files_season(season, wanted, monkeypatch):
    searched = []

    class Sonarr:
        configured = True

        def find_series_in_library(self, title):
            return {'id': 7} if title == 'Show' else None

        def get_all_series(self):
            return [{'id': 9, 'path': '/tv/Other (2001)'}, {'id': 7, 'path': '/tv/Show: Two (2020)/'}]

        def get_episodes(self, _id):
            return [{'id': i, 'seasonNumber': n, 'episodeNumber': 1, 'hasFile': False,
                     'monitored': True, 'airDateUtc': '2020-01-01T00:00:00Z'}
                    for i, n in ((1, 0), (11, 1), (31, 3))] + [
                {'id': 32, 'seasonNumber': 3, 'hasFile': True, 'monitored': True,
                 'airDateUtc': '2020-01-08T00:00:00Z'},                 # Sonarr still lists a file
                {'id': 33, 'seasonNumber': 3, 'hasFile': False, 'monitored': False,
                 'airDateUtc': '2020-01-15T00:00:00Z'},
                {'id': 34, 'seasonNumber': 3, 'hasFile': False, 'monitored': True,
                 'airDateUtc': '2999-01-01T00:00:00Z'},                 # not out yet
                {'id': 35, 'seasonNumber': 3, 'hasFile': False, 'monitored': True}]

        def search_episodes(self, ids, **_k):
            searched.extend(ids)
    monkeypatch.setattr('utils.arr_client.SonarrClient', Sonarr)
    monkeypatch.setattr(scheduled_tasks, '_retrigger_history', {})
    assert scheduled_tasks._attempt_arr_research('Show S01-S04 1080p', season=season)
    assert searched == wanted + ([33, 34, 35] if season else [])     # as before, without a folder
    # by the library folder: the release name needn't say anything usable
    monkeypatch.setattr(scheduled_tasks, '_retrigger_history', {})
    del searched[:]
    assert scheduled_tasks._attempt_arr_research('www.Site.org - Shw S01E01', season=season,
                                                 owner=('show', 'Show: Two (2020)'))
    assert searched == wanted
    # no season known: left to the library scan's gap-fill — not every season
    # searched, nor the one a pack's name starts with
    for name in ('x', 'Show Season 1-3 1080p'):
        monkeypatch.setattr(scheduled_tasks, '_retrigger_history', {})
        del searched[:]
        assert not scheduled_tasks._attempt_arr_research(name, owner=('show', 'Show: Two (2020)'))
        assert searched == []
    # folder not in Sonarr: back to the name, which the season range is taken out of
    monkeypatch.setattr(scheduled_tasks, '_retrigger_history', {})
    del searched[:]
    assert scheduled_tasks._attempt_arr_research('Show S01-S04 1080p', season=season,
                                                 owner=('show', 'Nope'))
    assert searched == wanted


def test_a_movie_is_searched_by_its_library_folder(monkeypatch):
    searched, state = [], {}

    class Radarr:
        configured = True

        def get_all_movies(self):
            return [{'id': 4, 'title': 'Film', 'path': '/movies/Film (1999)', **state}]

        def find_movie_in_library(self, title):
            return None

        def search_movie(self, movie_id, **_k):
            searched.append(movie_id)
    monkeypatch.setattr('utils.arr_client.RadarrClient', Radarr)

    def search(**kw):
        monkeypatch.setattr(scheduled_tasks, '_retrigger_history', {})
        del searched[:]
        return scheduled_tasks._attempt_arr_research('www.Site.org - Film.1999.1080p', **kw), searched
    state = {'monitored': True, 'hasFile': True}
    assert search() == (False, [])
    assert search(owner=('movie', 'Film (1999)')) == (True, [4])
    state = {'monitored': False, 'hasFile': True}      # unmonitored by the user
    assert search(owner=('movie', 'Film (1999)')) == (False, [])
    state = {'monitored': False, 'hasFile': False}     # by Radarr, when the file went
    assert search(owner=('movie', 'Film (1999)')) == (True, [4])


def test_library_owner():
    own = scheduled_tasks.library_owner
    assert own('/tv/Show (2020)/Season 01/e.mkv', '/tv', '/movies/') == ('show', 'Show (2020)')
    assert own('/movies/Film (1999)/f.mkv', '/tv', '/movies/') == ('movie', 'Film (1999)')
    assert own('/completed/Rel/f.mkv', '/tv', '') is None


@pytest.mark.parametrize('link, rel_file, season', [
    ('/tv/Show (2020)/Season 03/x.mkv', 'Show Season 1-3/Season 1/e.mkv', 3),   # the library first
    ('/tv/Show (2020)/Show (2020) - S02E05 - T.mkv', 'Season 4/e.mkv', 2),
    ('/tv/Show (2020)/Specials/x.mkv', 'e.mkv', 0),
    ('/tv/Show (2020)/Season 00/x.mkv', 'e.mkv', 0),
    ('/tv/Show (2020)/x.mkv', 'Season 4/e.mkv', 4),
    ('/tv/Show (2020)/x.mkv', 'Show 3x05.mkv', 3),
    ('/tv/Show (2020)/x.mkv', 'Show.S01E02.1920x1080.x264.mkv', 1),
    ('/tv/Show (2020)/x.mkv', 'Show.1920x1080.x264.mkv', None),
    ('/tv/Show (2020)/x.mkv', 'Extras/x.mkv', None),
    ('/tv/Season 5 (2020)/x.mkv', 'e.mkv', None),                               # a show named so
])
def test_lost_season(link, rel_file, season):
    owner = scheduled_tasks.library_owner(link, '/tv', '')
    assert scheduled_tasks.lost_season(link, owner, rel_file) == season
    assert scheduled_tasks.lost_season('/completed/Rel/x.mkv', None, 'Season 4/e.mkv') == 4
