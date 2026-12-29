"""Tests for the scheduled Plex "unavailable" rescan
(scheduled_tasks.plex_unavailable_rescan)."""

import os
from unittest.mock import patch

import pytest

from utils import scheduled_tasks
from utils.plex_versions import MediaRef, PartRef, PlexError


class FakePlex:
    """Marked parts per media type; a finished scan clears the marks of the
    scanned folder (unless *sticky* names a rel path Plex keeps marking)."""

    def __init__(self, marked, idle=True, sticky=(), empty_trash=False):
        self.marked = {k: list(v) for k, v in marked.items()}
        self.idle = idle
        self.sticky = set(sticky)
        self.empty_trash = empty_trash
        self.scans = []
        self.waits = []
        self.listings = 0
        self.deleted = []
        # Per-item version state for the superseded-version clean-up: by
        # default no item has another version, so nothing is ever removed.
        self.status = {}
        self.status_seq = {}   # rating key -> list of later media_status answers
        self.deletion_allowed = True
        self.side_libraries = {}   # section key -> its files (other libraries of the type)
        self.samples = {}          # section key -> files, for the main libraries
        self.status_reads = []

    def sections(self, media_type):
        main = {'show': '2', 'movie': '1'}[media_type]
        return [(main, ['/plex/' + media_type])] + [(k, ['/plex/' + k])
                                                    for k in self.side_libraries]

    def sample_paths(self, section, media_type, count=50):
        return list({**self.samples, **self.side_libraries}.get(section, []))

    def auto_empty_trash(self):
        return self.empty_trash

    def unavailable_parts(self, media_type, trashed_only=False):
        self.listings += 1
        self.trashed_only = trashed_only
        return list(self.marked.get(media_type, []))

    def scan_path(self, section, rel_dir):
        self.scans.append((section, rel_dir))
        if self.idle:
            for mt in self.marked:
                self.marked[mt] = [p for p in self.marked[mt]
                                   if os.path.dirname(p.rel_path) != rel_dir
                                   or p.rel_path in self.sticky]

    def wait_idle(self, section, timeout=300, poll=5):
        self.waits.append((section, timeout))
        return self.idle

    def media_deletion_allowed(self):
        return self.deletion_allowed

    def media_status(self, rating_key):
        self.status_reads.append(rating_key)
        seq = self.status_seq.get(rating_key)
        if seq and len([r for r in self.status_reads if r == rating_key]) > 1:
            return list(seq.pop(0))
        return list(self.status.get(rating_key, []))

    def delete_media(self, rating_key, media_id):
        self.deleted.append((rating_key, media_id))
        self.status[rating_key] = [m for m in self.status[rating_key]
                                   if m.media_id != media_id]
        for mt in self.marked:
            self.marked[mt] = [p for p in self.marked[mt] if p.media_id != media_id]


@pytest.fixture
def env(tmp_path, monkeypatch):
    tv, movies, mount = tmp_path / 'tv', tmp_path / 'movies', tmp_path / 'mount'
    for d in (tv, movies, mount):
        d.mkdir()
    for d in (tv, movies, mount):
        (d / 'something').mkdir()   # an empty folder reads as not mounted
    monkeypatch.setenv('PLEX_REFRESH', 'true')
    monkeypatch.setenv('BLACKHOLE_LOCAL_LIBRARY_TV', str(tv))
    monkeypatch.setenv('BLACKHOLE_LOCAL_LIBRARY_MOVIES', str(movies))
    monkeypatch.setattr('utils.library_dedup.target_mount_pairs',
                        lambda: [('/mnt/debrid/', str(mount))])
    scheduled_tasks._plex_rescan_held.clear()
    scheduled_tasks._plex_rescan_cursor.clear()
    scheduled_tasks._plex_prune_held.clear()
    scheduled_tasks._plex_prune_said.clear()
    monkeypatch.setattr('utils.arr_client.get_download_service', lambda mt: (None, None))
    monkeypatch.setattr(scheduled_tasks, '_plex_prune_halted', False)
    monkeypatch.setattr(scheduled_tasks, '_tidy_halted', False)
    monkeypatch.setattr(scheduled_tasks, '_PLEX_PRUNE_HALT', str(tmp_path / 'prune_halt.json'))
    monkeypatch.setattr(scheduled_tasks, '_DUPLICATE_TIDY_HALT', str(tmp_path / 'tidy_halt.json'))
    monkeypatch.setattr(scheduled_tasks, '_DUPLICATE_TIDY_PENDING',
                        str(tmp_path / 'tidy_pending.json'))
    yield tmp_path
    scheduled_tasks._plex_prune_held.clear()
    scheduled_tasks._plex_rescan_held.clear()
    scheduled_tasks._plex_rescan_cursor.clear()


def _use(monkeypatch, plex):
    monkeypatch.setattr('utils.plex_versions.PlexLibrary.from_env',
                        classmethod(lambda cls: plex))
    return plex


def _link(env, rel, kind='tv', playable=True, prefix='/mnt/debrid/'):
    """A library link into the fake debrid mount; *playable* creates its file."""
    target = env / 'mount' / rel
    if playable:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('')
    path = env / kind / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(prefix + rel, path)
    return path


def _part(rel, section='2', rk='1', mid=None, deleted_at=1):
    """A marked part; by default marked long ago (epoch 1)."""
    return PartRef(rk, mid or rk, rel, 0, section, deleted_at)


EP1 = 'Andor (2022)/Season 01/Andor - S01E01.mkv'
EP2 = 'Andor (2022)/Season 01/Andor - S01E02.mkv'
SEASON = 'Andor (2022)/Season 01'


def test_off_when_plex_refresh_is_off(env, monkeypatch):
    monkeypatch.setenv('PLEX_REFRESH', 'false')
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1)]}))
    out = scheduled_tasks.plex_unavailable_rescan()
    assert out['status'] == 'disabled' and plex.scans == []


def test_skipped_when_plex_not_configured(env, monkeypatch):
    _use(monkeypatch, None)
    assert scheduled_tasks.plex_unavailable_rescan()['status'] == 'skipped'


def test_skipped_while_no_debrid_mount_is_readable(env, monkeypatch):
    monkeypatch.setattr('utils.library_dedup.target_mount_pairs',
                        lambda: [('/mnt/debrid/', str(env / 'not-mounted'))])
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1)]}))
    out = scheduled_tasks.plex_unavailable_rescan()
    assert out['status'] == 'skipped' and plex.scans == []


def test_skipped_when_plex_empties_trash_after_every_scan(env, monkeypatch):
    """With auto-empty-trash on, a scan that misses a file deletes the
    version — never trigger one."""
    _link(env, EP1)
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1)]}, empty_trash=True))
    out = scheduled_tasks.plex_unavailable_rescan()
    assert out['status'] == 'skipped' and plex.scans == []


def test_rescans_each_folder_once_and_touches_it_first(env, monkeypatch):
    _link(env, EP1)
    _link(env, EP2)
    season = env / 'tv' / SEASON
    os.utime(season, (1, 1))
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1, rk='1'), _part(EP2, rk='2')]}))
    out = scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == [('2', SEASON)]
    assert os.stat(season).st_mtime > 1
    assert plex.waits and plex.waits[0][0] == '2'
    assert out['status'] == 'success'
    assert '1 folder' in out['message'] and 'cleared 2' in out['message']


def test_movies_are_rescanned_too(env, monkeypatch):
    rel = 'Heat (1995)/Heat (1995).mkv'
    _link(env, rel, kind='movies')
    plex = _use(monkeypatch, FakePlex({'movie': [_part(rel, section='1')]}))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == [('1', 'Heat (1995)')]


def test_real_local_file_counts_as_present(env, monkeypatch):
    path = env / 'tv' / EP1
    path.parent.mkdir(parents=True)
    path.write_text('')
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1)]}))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == [('2', SEASON)]


@pytest.mark.parametrize('case', ['file-gone', 'link-removed', 'unknown-target'])
def test_leaves_versions_whose_file_is_really_gone(env, monkeypatch, case):
    if case == 'file-gone':
        _link(env, EP1, playable=False)
    elif case == 'unknown-target':
        path = env / 'tv' / EP1
        path.parent.mkdir(parents=True)
        os.symlink('/somewhere/else/a.mkv', path)
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1)]}))
    out = scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == []
    assert out['status'] == 'success'


def test_folder_with_a_link_on_a_mount_that_is_not_answering_is_left(env, monkeypatch):
    """The scan covers the whole folder: an unmarked sibling on a mount that
    isn't back (TorBox still down) would get marked unavailable."""
    _link(env, EP1)
    _link(env, EP2, prefix='/mnt/debrid_torbox/')
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1)]}))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == []


def test_file_loose_in_the_library_root_never_scans_the_whole_section(env, monkeypatch):
    _link(env, 'Loose.mkv', kind='movies')
    plex = _use(monkeypatch, FakePlex({'movie': [_part('Loose.mkv', section='1')]}))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == []


def test_version_counts_only_when_every_part_plays(env, monkeypatch):
    cd1, cd2 = 'Film (1990)/Film cd1.mkv', 'Film (1990)/Film cd2.mkv'
    _link(env, cd1, kind='movies')
    _link(env, cd2, kind='movies', playable=False)
    plex = _use(monkeypatch, FakePlex({'movie': [_part(cd1, section='1', rk='5', mid='9'),
                                                 _part(cd2, section='1', rk='5', mid='9')]}))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == []


def test_paths_outside_the_library_are_ignored(env, monkeypatch):
    outside = env / 'elsewhere' / 'x.mkv'
    outside.parent.mkdir()
    outside.write_text('')
    plex = _use(monkeypatch, FakePlex({'show': [_part(str(outside)),
                                                _part('../elsewhere/x.mkv')]}))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == []


def test_folder_cap_per_run(env, monkeypatch):
    rels = [f'Show {i} (2020)/Season 01/Show - S01E01.mkv' for i in range(3)]
    for r in rels:
        _link(env, r)
    monkeypatch.setattr(scheduled_tasks, '_PLEX_RESCAN_MAX_FOLDERS', 2)
    plex = _use(monkeypatch, FakePlex({'show': [_part(r, rk=str(i)) for i, r in enumerate(rels)]}))
    scheduled_tasks.plex_unavailable_rescan()
    assert len(plex.scans) == 2


def test_folder_whose_marks_do_not_clear_twice_waits(env, monkeypatch):
    """One miss may be Plex not having started the scan yet; two in a row
    hold the folder so it can't take every run's slots."""
    _link(env, EP1)
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1)]}, sticky=[EP1]))
    scheduled_tasks.plex_unavailable_rescan()
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == [('2', SEASON)] * 2
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == [('2', SEASON)] * 2


def test_folders_past_the_cap_get_the_next_turn(env, monkeypatch):
    rels = [f'Show {i} (2020)/Season 01/Show - S01E01.mkv' for i in range(3)]
    for r in rels:
        _link(env, r)
    monkeypatch.setattr(scheduled_tasks, '_PLEX_RESCAN_MAX_FOLDERS', 2)
    plex = _use(monkeypatch, FakePlex({'show': [_part(r, rk=str(i)) for i, r in enumerate(rels)]},
                                      sticky=rels))
    scheduled_tasks.plex_unavailable_rescan()
    assert [d for _s, d in plex.scans] == ['Show 0 (2020)/Season 01', 'Show 1 (2020)/Season 01']
    plex.scans.clear()
    scheduled_tasks.plex_unavailable_rescan()
    assert [d for _s, d in plex.scans][0] == 'Show 2 (2020)/Season 01'


def _out_of_time_on(monkeypatch, calls):
    """Make the time-budget check say "out of time" on the given call numbers."""
    n = {'i': 0}

    def fake(deadline):
        n['i'] += 1
        return n['i'] in calls
    monkeypatch.setattr(scheduled_tasks, '_out_of_time', fake)
    return n


def test_running_out_of_time_on_tv_still_checks_movies(env, monkeypatch):
    rel = 'Heat (1995)/Heat (1995).mkv'
    _link(env, EP1)
    _link(env, rel, kind='movies')
    _out_of_time_on(monkeypatch, {1})
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1)],
                                       'movie': [_part(rel, section='1', rk='7')]}))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == [('1', 'Heat (1995)')]


def test_running_out_of_time_is_not_reported_as_nothing_to_do(env, monkeypatch):
    _link(env, EP1)
    monkeypatch.setattr(scheduled_tasks, '_out_of_time', lambda deadline: True)
    _use(monkeypatch, FakePlex({'show': [_part(EP1)]}))
    out = scheduled_tasks.plex_unavailable_rescan()
    assert 'No unavailable' not in out['message'] and 'next run' in out['message']


def test_next_run_continues_where_the_time_budget_stopped(env, monkeypatch):
    rels = [f'Show {i} (2020)/Season 01/Show - S01E01.mkv' for i in range(3)]
    for r in rels:
        _link(env, r)
    n = _out_of_time_on(monkeypatch, {2, 4})   # one folder checked per run
    monkeypatch.setenv('BLACKHOLE_LOCAL_LIBRARY_MOVIES', '')
    plex = _use(monkeypatch, FakePlex({'show': [_part(r, rk=str(i)) for i, r in enumerate(rels)]},
                                      sticky=rels))
    scheduled_tasks.plex_unavailable_rescan()
    scheduled_tasks.plex_unavailable_rescan()
    assert [d for _s, d in plex.scans] == ['Show 0 (2020)/Season 01', 'Show 1 (2020)/Season 01']


@pytest.mark.skipif(os.geteuid() == 0, reason='root ignores file permissions')
def test_unreadable_subfolder_blocks_the_rescan(env, monkeypatch):
    rel = 'Heat (1995)/Heat (1995).mkv'
    _link(env, rel, kind='movies')
    extras = env / 'movies' / 'Heat (1995)' / 'Extras'
    extras.mkdir()
    extras.chmod(0)
    try:
        plex = _use(monkeypatch, FakePlex({'movie': [_part(rel, section='1')]}))
        scheduled_tasks.plex_unavailable_rescan()
        assert plex.scans == []
    finally:
        extras.chmod(0o755)


def test_version_moved_to_a_new_item_but_still_marked_is_not_cleared(env, monkeypatch):
    _link(env, EP1)

    class Moving(FakePlex):
        def scan_path(self, section, rel_dir):
            self.scans.append((section, rel_dir))
            self.marked['show'] = [PartRef('99', '1', EP1, 0, '2')]   # same media id
    _use(monkeypatch, Moving({'show': [_part(EP1, rk='1', mid='1')]}))
    out = scheduled_tasks.plex_unavailable_rescan()
    assert 'cleared 0 of 1' in out['message']


def test_busy_plex_is_not_recounted_or_reported(env, monkeypatch):
    _link(env, EP1)
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1)]}, idle=False))
    with patch('utils.history.log_event') as log:
        out = scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == [('2', SEASON)]
    assert plex.listings == 2 and not log.called   # TV + movies, no recount
    assert 'still busy' in out['message']
    assert not scheduled_tasks._plex_rescan_held   # not counted as a failure


def test_counts_cover_only_the_versions_rescanned(env, monkeypatch):
    """A gone sibling that stays marked must not make 'cleared' negative."""
    _link(env, EP1)
    _link(env, EP2, playable=False)
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1, rk='1'), _part(EP2, rk='2')]},
                                      sticky=[EP2]))
    out = scheduled_tasks.plex_unavailable_rescan()
    assert 'cleared 1 of 1' in out['message']


def test_plex_unreachable_is_skipped_not_an_error(env, monkeypatch):
    class Broken(FakePlex):
        def unavailable_parts(self, media_type, trashed_only=False):
            raise PlexError('GET /library/sections failed: refused')
    _use(monkeypatch, Broken({}))
    assert scheduled_tasks.plex_unavailable_rescan()['status'] == 'skipped'


def test_plex_error_while_waiting_does_not_escape(env, monkeypatch):
    class Flaky(FakePlex):
        def wait_idle(self, section, timeout=300, poll=5):
            raise PlexError('GET /library/sections failed: reset')
    _link(env, EP1)
    plex = _use(monkeypatch, Flaky({'show': [_part(EP1)]}))
    out = scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == [('2', SEASON)] and out['status'] == 'success'


def test_library_folder_that_does_not_answer_is_skipped(env, monkeypatch):
    _link(env, EP1)

    def slow(path, timeout):
        if path == os.environ['BLACKHOLE_LOCAL_LIBRARY_TV']:
            raise TimeoutError('stuck')
        return ['x']
    monkeypatch.setattr(scheduled_tasks, '_listdir_with_timeout', slow)
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1)]}))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == []


def test_file_checks_stop_at_the_time_budget(env, monkeypatch):
    _link(env, EP1)
    monkeypatch.setattr(scheduled_tasks, '_PLEX_RESCAN_BUDGET', -1)
    plex = _use(monkeypatch, FakePlex({'show': [_part(EP1)]}))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.scans == []


def test_history_event_per_title_for_cleared_versions(env, monkeypatch):
    _link(env, EP1)
    _link(env, EP2)
    _use(monkeypatch, FakePlex({'show': [_part(EP1, rk='1'), _part(EP2, rk='2')]}))
    with patch('utils.history.log_event') as log:
        scheduled_tasks.plex_unavailable_rescan()
    assert log.call_count == 1
    args, kwargs = log.call_args
    assert args[:2] == ('plex_rescan', 'Andor (2022)')
    assert kwargs['meta']['cause'] == 'plex_unavailable_rescan'
    assert kwargs['meta']['count'] == 2
    assert kwargs['meta']['media_type'] == 'show'


def test_no_history_event_when_nothing_cleared(env, monkeypatch):
    _link(env, EP1)
    _use(monkeypatch, FakePlex({'show': [_part(EP1)]}, sticky=[EP1]))
    with patch('utils.history.log_event') as log:
        out = scheduled_tasks.plex_unavailable_rescan()
    assert not log.called and 'cleared 0 of 1' in out['message']


def test_nothing_marked_logs_nothing(env, monkeypatch):
    plex = _use(monkeypatch, FakePlex({}))
    with patch('utils.history.log_event') as log:
        out = scheduled_tasks.plex_unavailable_rescan()
    assert not log.called and plex.scans == [] and out['status'] == 'success'


def test_registered_with_scheduler(monkeypatch):
    from utils.task_scheduler import scheduler
    names = []
    monkeypatch.setattr(scheduler, 'register',
                        lambda name, *a, **k: names.append(name))
    monkeypatch.setattr(scheduler, 'get_status', lambda: {})
    scheduled_tasks.register_all()
    assert 'plex_unavailable_rescan' in names and 'plex_upgrade_cleanup' in names


# --- Superseded versions: Plex's leftovers after an upgrade -------------
# Sonarr/Radarr delete the old file when they import a better one; Plex
# keeps the old version marked unavailable (the red trash can) because
# auto-empty-trash is off.  Removed only when the old file is truly gone
# AND the same item has another version that plays.

OLD = 'Fallout (2024)/Season 01/Fallout - S01E02 - WEBDL-ETHEL.mkv'
NEW = 'Fallout (2024)/Season 01/Fallout - S01E02 - WEBDL-PiA.mkv'


def _ghost_plex(old_exists=False, new_exists=True, other=True, **kw):
    plex = FakePlex({'show': [_part(OLD, rk='5', mid='50')]}, **kw)
    versions = [MediaRef('50', [OLD], old_exists)]
    if other:
        versions.append(MediaRef('51', [NEW], new_exists))
    plex.status = {'5': versions}
    return plex


def test_removes_superseded_version_when_another_plays(env, monkeypatch):
    _link(env, NEW)
    plex = _use(monkeypatch, _ghost_plex())
    out = scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == [('5', '50')]
    assert 'removed 1' in out['message']


def test_keeps_only_version_even_when_file_is_gone(env, monkeypatch):
    """The Odyssey case: nothing else plays — removing the user's call."""
    plex = _use(monkeypatch, _ghost_plex(other=False))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_keeps_version_whose_link_is_still_there(env, monkeypatch):
    """A link whose debrid file is missing is a mount outage, not an
    upgrade — the rescan brings it back; never remove it."""
    _link(env, NEW)
    _link(env, OLD, playable=False)
    plex = _use(monkeypatch, _ghost_plex())
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_keeps_version_when_the_other_one_does_not_play(env, monkeypatch):
    """Plex says the other version exists, but its link's file is gone."""
    _link(env, NEW, playable=False)
    plex = _use(monkeypatch, _ghost_plex())
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_keeps_version_plex_now_sees_again(env, monkeypatch):
    _link(env, NEW)
    plex = _use(monkeypatch, _ghost_plex(old_exists=True))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_keeps_version_whose_paths_changed(env, monkeypatch):
    """Plex re-pointed the marked version at another path since it was
    listed — delete only a version still naming exactly the gone file."""
    _link(env, NEW)
    plex = _ghost_plex()
    plex.status['5'][0] = MediaRef('50', [OLD, 'Fallout (2024)/Season 01/x.mkv'], False)
    _use(monkeypatch, plex)
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_nothing_removed_when_plex_forbids_deletion(env, monkeypatch):
    _link(env, NEW)
    plex = _ghost_plex()
    plex.deletion_allowed = False
    _use(monkeypatch, plex)
    out = scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []
    assert 'deletion' in out['message'].lower()


def test_nothing_removed_while_library_is_unreadable(env, monkeypatch):
    """A stale network share reads as everything gone — never act on it."""
    _link(env, NEW)
    plex = _use(monkeypatch, _ghost_plex())
    monkeypatch.setattr(scheduled_tasks, '_listdir_with_timeout',
                        lambda path, timeout: (_ for _ in ()).throw(TimeoutError()))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_nothing_removed_while_plex_empties_its_own_trash(env, monkeypatch):
    _link(env, NEW)
    plex = _use(monkeypatch, _ghost_plex(empty_trash=True))
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_superseded_movie_version_removed(env, monkeypatch):
    old, new = 'Heat (1995)/Heat 720p.mkv', 'Heat (1995)/Heat 1080p.mkv'
    _link(env, new, kind='movies')
    plex = FakePlex({'movie': [_part(old, section='1', rk='9', mid='90')]})
    plex.status = {'9': [MediaRef('90', [old], False), MediaRef('91', [new], True)]}
    _use(monkeypatch, plex)
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == [('9', '90')]


def test_removals_capped_per_run(env, monkeypatch):
    monkeypatch.setattr(scheduled_tasks, '_PLEX_PRUNE_MAX', 1)
    old2 = 'Fallout (2024)/Season 01/Fallout - S01E03 - WEBDL-ETHEL.mkv'
    new2 = 'Fallout (2024)/Season 01/Fallout - S01E03 - WEBDL-PiA.mkv'
    _link(env, NEW)
    _link(env, new2)
    plex = FakePlex({'show': [_part(OLD, rk='5', mid='50'), _part(old2, rk='6', mid='60')]})
    plex.status = {'5': [MediaRef('50', [OLD], False), MediaRef('51', [NEW], True)],
                   '6': [MediaRef('60', [old2], False), MediaRef('61', [new2], True)]}
    _use(monkeypatch, plex)
    scheduled_tasks.plex_unavailable_rescan()
    assert len(plex.deleted) == 1


def test_one_failed_removal_does_not_stop_the_rest(env, monkeypatch):
    old2 = 'Fallout (2024)/Season 01/Fallout - S01E03 - WEBDL-ETHEL.mkv'
    new2 = 'Fallout (2024)/Season 01/Fallout - S01E03 - WEBDL-PiA.mkv'
    _link(env, NEW)
    _link(env, new2)
    plex = FakePlex({'show': [_part(OLD, rk='5', mid='50'), _part(old2, rk='6', mid='60')]})
    plex.status = {'5': [MediaRef('50', [OLD], False), MediaRef('51', [NEW], True)],
                   '6': [MediaRef('60', [old2], False), MediaRef('61', [new2], True)]}
    real_delete = plex.delete_media

    def flaky(rk, mid):
        if rk == '5':
            raise PlexError('boom')
        real_delete(rk, mid)
    plex.delete_media = flaky
    _use(monkeypatch, plex)
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == [('6', '60')]


def test_history_event_for_removed_versions(env, monkeypatch):
    _link(env, NEW)
    _use(monkeypatch, _ghost_plex())
    with patch('utils.history.log_event') as log:
        scheduled_tasks.plex_unavailable_rescan()
    calls = [c for c in log.call_args_list if c.args[0] == 'plex_cleanup']
    assert len(calls) == 1
    assert calls[0].args[1] == 'Fallout (2024)'
    meta = calls[0].kwargs['meta']
    assert meta['cause'] == 'plex_superseded_removed'
    assert meta['count'] == 1 and meta['media_type'] == 'show'


def test_unreadable_deletion_setting_keeps_all_but_still_rescans(env, monkeypatch):
    _link(env, NEW)
    _link(env, EP1)
    plex = _ghost_plex()
    plex.marked['show'].append(_part(EP1, rk='1'))

    def boom():
        raise PlexError('prefs down')
    plex.media_deletion_allowed = boom
    _use(monkeypatch, plex)
    out = scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []
    assert plex.scans == [('2', SEASON)] and out['status'] == 'success'


def test_keeps_version_marked_too_recently(env, monkeypatch):
    """Plex marked it moments ago and no arr confirms — wait a day."""
    import time as _t
    _link(env, NEW)
    plex = _ghost_plex()
    plex.marked['show'] = [_part(OLD, rk='5', mid='50', deleted_at=int(_t.time()))]
    _use(monkeypatch, plex)
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_keeps_version_never_given_a_mark_time(env, monkeypatch):
    _link(env, NEW)
    plex = _ghost_plex()
    plex.marked['show'] = [_part(OLD, rk='5', mid='50', deleted_at=0)]
    _use(monkeypatch, plex)
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_keeps_version_whose_replacement_is_in_another_folder(env, monkeypatch):
    """Not what an upgrade leaves — leave it to the user."""
    other = 'Fallout (2024)/Season 01 extra/Fallout - S01E02 - WEBDL-PiA.mkv'
    _link(env, other)
    plex = _ghost_plex()
    plex.status['5'][1] = MediaRef('51', [other], True)
    _use(monkeypatch, plex)
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_keeps_version_when_its_path_cannot_be_read(env, monkeypatch):
    """A permission/I-O error is not "the file is gone"."""
    _link(env, NEW)
    plex = _use(monkeypatch, _ghost_plex())
    real_lstat = os.lstat
    old_path = str(env / 'tv' / OLD)

    def lstat(path, *a, **k):
        if str(path) == old_path:
            raise PermissionError(13, 'denied')
        return real_lstat(path, *a, **k)
    monkeypatch.setattr(scheduled_tasks.os, 'lstat', lstat)
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_keeps_version_when_second_read_shows_it_back(env, monkeypatch):
    """The read right before the delete is a new one, and it wins."""
    _link(env, NEW)
    plex = _ghost_plex()
    plex.status_seq = {'5': [[MediaRef('50', [OLD], True), MediaRef('51', [NEW], True)]]}
    _use(monkeypatch, plex)
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []
    assert plex.status_reads.count('5') == 2


def test_keeps_version_when_second_read_loses_the_replacement(env, monkeypatch):
    _link(env, NEW)
    plex = _ghost_plex()
    plex.status_seq = {'5': [[MediaRef('50', [OLD], False), MediaRef('51', [NEW], False)]]}
    _use(monkeypatch, plex)
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_nothing_removed_while_duplicate_tidy_is_stopped(env, monkeypatch):
    _link(env, NEW)
    (env / 'tidy_halt.json').write_text('{}')
    plex = _use(monkeypatch, _ghost_plex())
    out = scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == [] and 'tidy is stopped' in out['message']


def test_item_with_a_pending_tidy_follow_up_is_left_to_the_tidy(env, monkeypatch):
    import json
    _link(env, NEW)
    (env / 'tidy_pending.json').write_text(json.dumps({'tv': [{'rating_key': '5'}],
                                                       'movie': []}))
    plex = _use(monkeypatch, _ghost_plex())
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_nothing_removed_when_two_plex_libraries_look_like_this_one(env, monkeypatch):
    _link(env, NEW)
    plex = _ghost_plex()
    plex.side_libraries = {'7': [NEW]}   # both look like this one
    plex.samples = {'2': [NEW]}
    _use(monkeypatch, plex)
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == []


def test_kept_copy_vanishing_after_a_removal_stops_the_clean_up(env, monkeypatch):
    """Tripwire: the kept copy's file is gone right after a delete (what
    Plex's media deletion could do) — stop, write the halt file, alert, and
    remove nothing more, this run or the next."""
    old2 = 'Fallout (2024)/Season 01/Fallout - S01E03 - WEBDL-ETHEL.mkv'
    new2 = 'Fallout (2024)/Season 01/Fallout - S01E03 - WEBDL-PiA.mkv'
    new_link = _link(env, NEW)
    _link(env, new2)
    plex = FakePlex({'show': [_part(OLD, rk='5', mid='50'), _part(old2, rk='6', mid='60')]})
    plex.status = {'5': [MediaRef('50', [OLD], False), MediaRef('51', [NEW], True)],
                   '6': [MediaRef('60', [old2], False), MediaRef('61', [new2], True)]}
    real_delete = plex.delete_media

    def deleting_too_much(rk, mid):
        real_delete(rk, mid)
        if rk == '5':
            os.unlink(new_link)
    plex.delete_media = deleting_too_much
    _use(monkeypatch, plex)
    with patch('utils.notifications.notify') as notify:
        out = scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == [('5', '50')]
    assert (env / 'prune_halt.json').exists()
    assert notify.called and notify.call_args.args[0] == 'health_error'
    assert 'stopped' in out['message']
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == [('5', '50')]


def test_item_with_nothing_playable_is_held_not_reread_every_run(env, monkeypatch):
    plex = _use(monkeypatch, _ghost_plex(other=False))
    scheduled_tasks.plex_unavailable_rescan()
    scheduled_tasks.plex_unavailable_rescan()
    assert plex.status_reads.count('5') == 1


def test_removals_reach_history_even_if_a_later_item_blows_up(env, monkeypatch):
    old2 = 'Fallout (2024)/Season 01/Fallout - S01E03 - WEBDL-ETHEL.mkv'
    _link(env, NEW)
    plex = FakePlex({'show': [_part(OLD, rk='5', mid='50'), _part(old2, rk='6', mid='60')]})
    plex.status = {'5': [MediaRef('50', [OLD], False), MediaRef('51', [NEW], True)]}
    real_status = plex.media_status

    def status(rk):
        if rk == '6':
            raise RuntimeError('unexpected')
        return real_status(rk)
    plex.media_status = status
    _use(monkeypatch, plex)
    with patch('utils.history.log_event') as log, pytest.raises(RuntimeError):
        scheduled_tasks.plex_unavailable_rescan()
    assert any(c.args[0] == 'plex_cleanup' for c in log.call_args_list)


def test_plex_failing_on_the_libraries_list_skips_the_type_not_the_run(env, monkeypatch):
    _link(env, EP1)
    plex = FakePlex({'show': [_part(EP1)]})

    def boom(media_type):
        raise PlexError('down')
    plex.sections = boom
    _use(monkeypatch, plex)
    out = scheduled_tasks.plex_unavailable_rescan()
    assert out['status'] == 'success' and plex.scans == [('2', SEASON)]


# --- The quick clean-up: Sonarr/Radarr's word instead of a day's wait -----

HOUR = 3600


class FakeArr:
    """Sonarr or Radarr tracking *files* (paths relative to the library)."""

    def __init__(self, files, down=False, root='/data/media/x'):
        self.files, self.down, self.root, self.asked = files, down, root, 0

    def _folders(self):
        return sorted({f.split('/')[0] for f in self.files})

    def _answer(self, value):
        self.asked += 1
        if self.down:
            from utils.arr_client import ArrUnavailable
            raise ArrUnavailable('no answer')
        return value

    def get_all_series(self, strict=False):
        assert strict
        return self._answer([{'id': i, 'path': f'{self.root}/{d}'}
                             for i, d in enumerate(self._folders())])

    def get_episode_files(self, series_id, strict=False):
        assert strict
        folder = self._folders()[series_id]
        return self._answer([{'path': f'{self.root}/{f}'} for f in self.files
                             if f.startswith(folder + '/')])

    def get_all_movies(self, strict=False):
        assert strict
        return self._answer([{'id': i, 'path': f'{self.root}/{f.split("/")[0]}', 'hasFile': True,
                              'movieFile': {'path': f'{self.root}/{f}'}}
                             for i, f in enumerate(self.files)])


def _arr(monkeypatch, files, svc=None, **kw):
    arr = FakeArr(files, **kw)
    monkeypatch.setattr('utils.arr_client.get_download_service', lambda mt: (
        arr, svc or ('sonarr' if mt == 'show' else 'radarr')))
    return arr


def _fresh_ghost(age=20 * 60, **kw):
    import time as _t
    plex = _ghost_plex(**kw)
    plex.marked['show'] = [_part(OLD, rk='5', mid='50', deleted_at=int(_t.time() - age))]
    return plex


def test_quick_clean_up_acts_on_sonarrs_word(env, monkeypatch):
    _link(env, NEW)
    _arr(monkeypatch, [NEW])
    plex = _use(monkeypatch, _fresh_ghost())
    out = scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == [('5', '50')]
    assert out['items'] == 1 and plex.trashed_only and plex.scans == []
    assert not scheduled_tasks._plex_prune_lock.locked()


def test_quick_clean_up_covers_movies(env, monkeypatch):
    import time as _t
    old, new = 'Heat (1995)/Heat 720p.mkv', 'Heat (1995)/Heat 1080p.mkv'
    _link(env, new, kind='movies')
    _arr(monkeypatch, [new])
    plex = FakePlex({'movie': [_part(old, section='1', rk='9', mid='90',
                                     deleted_at=int(_t.time() - HOUR))]})
    plex.status = {'9': [MediaRef('90', [old], False), MediaRef('91', [new], True)]}
    _use(monkeypatch, plex)
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == [('9', '90')]


@pytest.mark.parametrize('files, kw', [
    ([OLD], {}),                       # the arr still points at the missing file
    ([OLD, NEW], {}),                  # it tracks both
    ([], {}),                          # it doesn't know the show
    ([NEW], {'down': True}),
    ([NEW], {'svc': 'overseerr'}),
    ([NEW.replace('PiA', 'other')], {}),   # its current file isn't the one that plays
])
def test_without_the_arrs_word_a_fresh_mark_waits_a_day(env, monkeypatch, files, kw):
    _link(env, NEW)
    _arr(monkeypatch, files, **kw)
    plex = _use(monkeypatch, _fresh_ghost())
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == []
    plex.marked['show'] = [_part(OLD, rk='5', mid='50')]   # marked long ago
    scheduled_tasks._plex_prune_held.clear()
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == [('5', '50')]


def test_radarr_still_on_the_old_file_confirms_nothing(env, monkeypatch):
    import time as _t
    old, new = 'Heat (1995)/Heat 720p.mkv', 'Heat (1995)/Heat 1080p.mkv'
    _link(env, new, kind='movies')
    _arr(monkeypatch, [old])
    plex = FakePlex({'movie': [_part(old, section='1', rk='9', mid='90',
                                     deleted_at=int(_t.time() - HOUR))]})
    plex.status = {'9': [MediaRef('90', [old], False), MediaRef('91', [new], True)]}
    _use(monkeypatch, plex)
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == []


def test_arr_confirms_only_within_one_title_folder(env, monkeypatch):
    from utils import library_dedup
    _arr(monkeypatch, [NEW])
    files = scheduled_tasks._ArrFiles(library_dedup)
    assert files.confirm('show', [NEW], [OLD])
    assert not files.confirm('show', [NEW], [OLD.replace('Fallout', 'Silo')])
    assert not files.confirm('show', [], [OLD])


def _reads(monkeypatch, plex, minutes):
    """Item reads per run of the quick task, at *minutes* after now."""
    import time as _t
    base, wall, out = _t.monotonic(), _t.time(), []
    for m in minutes:
        monkeypatch.setattr(scheduled_tasks.time, 'monotonic', lambda m=m: base + m * 60)
        monkeypatch.setattr(scheduled_tasks.time, 'time', lambda m=m: wall + m * 60)
        before = len(plex.status_reads)
        scheduled_tasks.plex_upgrade_cleanup()
        out.append(len(plex.status_reads) - before)
    return out


def test_item_without_a_replacement_is_read_less_and_less(env, monkeypatch):
    plex = _use(monkeypatch, _fresh_ghost(other=False))   # marked 20 min ago
    assert _reads(monkeypatch, plex, [0, 10, 20, 40, 50, 60, 90, 101]) == [1, 1, 1, 1, 0, 0, 0, 1]
    day = 24 * 60
    assert _reads(monkeypatch, plex, [day, day + 70, day + 170, day + 181]) == [1, 0, 0, 1]


def test_refused_removal_is_reported_and_not_retried_at_once(env, monkeypatch):
    _link(env, NEW)
    plex = _use(monkeypatch, _ghost_plex())
    tries = []

    def refuse(rk, mid):
        tries.append(mid)
        raise PlexError('no')
    plex.delete_media = refuse
    out = scheduled_tasks.plex_upgrade_cleanup()
    scheduled_tasks.plex_upgrade_cleanup()
    assert tries == ['50'] and 'refused to remove 1' in out['message']


def test_newest_marks_come_first(env, monkeypatch):
    """Out of time on the leftovers must not keep a recent upgrade waiting."""
    import time as _t
    _link(env, NEW)
    _arr(monkeypatch, [NEW])
    plex = _fresh_ghost()
    dead = [_part(OLD.replace('E02', f'E{i}'), rk=str(i), mid=str(i),
                  deleted_at=int(_t.time() - 2 * HOUR)) for i in range(10, 15)]
    plex.marked['show'] = dead + plex.marked['show']
    _use(monkeypatch, plex)
    _out_of_time_on(monkeypatch, {2})
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == [('5', '50')]


def test_rescan_goes_on_while_the_other_clean_up_runs(env, monkeypatch):
    _link(env, NEW)
    _link(env, EP1)
    plex = _ghost_plex()
    plex.marked['show'].append(_part(EP1, rk='1'))
    _use(monkeypatch, plex)
    with scheduled_tasks._plex_prune_lock:
        out = scheduled_tasks.plex_unavailable_rescan()
    assert plex.deleted == [] and plex.scans == [('2', SEASON)]
    assert 'still running' in out['message']


@pytest.mark.parametrize('deleted_at', [None, 1])   # 20 minutes ago; long ago
def test_upgrade_that_moved_the_file_is_cleaned_on_sonarrs_word(env, monkeypatch, deleted_at):
    """Sonarr put the better copy beside the season folder, not in it."""
    moved = 'Fallout (2024)/Fallout - S01E02 - WEBDL-PiA.mkv'
    _link(env, moved)
    _arr(monkeypatch, [moved])
    plex = _fresh_ghost()
    if deleted_at:
        plex.marked['show'] = [_part(OLD, rk='5', mid='50', deleted_at=deleted_at)]
    plex.status['5'][1] = MediaRef('51', [moved], True)
    _use(monkeypatch, plex)
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == [('5', '50')]


def test_one_show_sonarr_cannot_answer_for_costs_only_itself(env, monkeypatch):
    import time as _t
    old2, new2 = OLD.replace('Fallout', 'Silo'), NEW.replace('Fallout', 'Silo')
    _link(env, NEW)
    _link(env, new2)
    arr = _arr(monkeypatch, [NEW, new2])
    real = arr.get_episode_files

    def files(series_id, strict=False):
        if series_id == 1:   # Silo
            raise RuntimeError('500')
        return real(series_id, strict=strict)
    arr.get_episode_files = files
    plex = _fresh_ghost()
    plex.marked['show'].append(_part(old2, rk='6', mid='60', deleted_at=int(_t.time() - 700)))
    plex.status['6'] = [MediaRef('60', [old2], False), MediaRef('61', [new2], True)]
    _use(monkeypatch, plex)
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == [('5', '50')]


def test_two_series_in_one_folder_name_confirm_nothing(env, monkeypatch):
    _link(env, NEW)
    arr = _arr(monkeypatch, [NEW])
    twice = arr.get_all_series(strict=True) * 2
    arr.get_all_series = lambda strict=False: twice
    plex = _use(monkeypatch, _fresh_ghost())
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == []


@pytest.mark.parametrize('age', [60, -HOUR])   # just marked; clocks disagree
def test_a_mark_minutes_old_is_left_to_settle(env, monkeypatch, age):
    _link(env, NEW)
    arr = _arr(monkeypatch, [NEW])
    plex = _use(monkeypatch, _fresh_ghost(age=age))
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == [] and arr.asked == 0


def test_outage_is_never_an_upgrade(env, monkeypatch):
    """The debrid file behind the link is gone, but the link is there."""
    _link(env, NEW)
    _link(env, OLD, playable=False)
    _arr(monkeypatch, [NEW])
    plex = _use(monkeypatch, _fresh_ghost())
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == []


def test_replacement_plex_has_not_added_yet_is_not_held(env, monkeypatch):
    """The check may run between Plex marking the old file and adding the
    new one: the next run looks again."""
    _link(env, NEW)
    _arr(monkeypatch, [NEW])
    plex = _use(monkeypatch, _fresh_ghost(other=False))
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == []
    plex.status['5'].append(MediaRef('51', [NEW], True))
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == [('5', '50')]


def test_fresh_mark_is_looked_at_though_the_item_is_held(env, monkeypatch):
    """An item long without a playable file gets one, then an upgrade."""
    import time as _t
    plex = _use(monkeypatch, _ghost_plex(other=False))
    scheduled_tasks.plex_upgrade_cleanup()
    assert '5' in scheduled_tasks._plex_prune_held
    mid = 'Fallout (2024)/Season 01/Fallout - S01E02 - HDTV.mkv'
    _link(env, NEW)
    _arr(monkeypatch, [NEW])
    plex.marked['show'].append(_part(mid, rk='5', mid='52', deleted_at=int(_t.time() - HOUR)))
    plex.status['5'] += [MediaRef('52', [mid], False), MediaRef('51', [NEW], True)]
    scheduled_tasks.plex_upgrade_cleanup()
    assert sorted(plex.deleted) == [('5', '50'), ('5', '52')]


def test_arr_that_is_down_is_asked_once_per_run(env, monkeypatch):
    import time as _t
    old2, new2 = OLD.replace('Fallout', 'Silo'), NEW.replace('Fallout', 'Silo')
    _link(env, NEW)
    _link(env, new2)
    arr = _arr(monkeypatch, [NEW, new2], down=True)
    plex = _fresh_ghost()
    plex.marked['show'].append(_part(old2, rk='6', mid='60', deleted_at=int(_t.time() - HOUR)))
    plex.status['6'] = [MediaRef('60', [old2], False), MediaRef('61', [new2], True)]
    _use(monkeypatch, plex)
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == [] and arr.asked == 1


def test_a_side_library_does_not_stop_the_clean_up(env, monkeypatch):
    """A second movie library of home videos kept every film's trash can."""
    _link(env, NEW)
    plex = _ghost_plex()
    plex.side_libraries = {'6': ['Home Video.mp4']}
    plex.samples = {'2': [NEW]}
    plex.marked['show'].append(_part(OLD, section='6', rk='8', mid='80'))   # not ours
    plex.status['8'] = [MediaRef('80', [OLD], False), MediaRef('81', [NEW], True)]
    _use(monkeypatch, plex)
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == [('5', '50')]


def test_main_library_with_two_folders_is_not_swapped_for_its_mirror(env, monkeypatch):
    _link(env, NEW)
    plex = _ghost_plex()
    plex.side_libraries = {'6': [NEW]}
    plex.side_libraries['6'] += ['Elsewhere/a.mkv', 'Elsewhere/b.mkv']   # its other folder
    plex.samples = {'2': [NEW]}
    plex.sections = lambda mt: [('6', ['/plex/a', '/plex/b']), ('2', ['/plex/mirror'])]
    _use(monkeypatch, plex)
    out = scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == [] and "can't tell" in out['message']


def test_nothing_removed_when_no_library_looks_like_this_one(env, monkeypatch):
    _link(env, NEW)
    plex = _ghost_plex()
    plex.side_libraries = {'6': ['Home Video.mp4']}
    plex.samples = {'2': [NEW, 'Elsewhere (2020)/a.mkv']}   # half of them unknown here
    _use(monkeypatch, plex)
    scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == []


@pytest.mark.parametrize('case', ['off', 'no plex', 'empties trash', 'no mount', 'plex down',
                                  'deletion off', 'halted', 'already running'])
def test_quick_clean_up_gates(env, monkeypatch, case):
    _link(env, NEW)
    _arr(monkeypatch, [NEW])
    plex = _fresh_ghost(empty_trash=case == 'empties trash')
    _use(monkeypatch, None if case == 'no plex' else plex)
    if case == 'off':
        monkeypatch.setenv('PLEX_REFRESH', 'false')
    elif case == 'no mount':
        monkeypatch.setattr('utils.library_dedup.target_mount_pairs', lambda: [])
    elif case == 'plex down':
        def down(media_type, trashed_only=False):
            raise PlexError('down')
        plex.unavailable_parts = down
    elif case == 'deletion off':
        plex.deletion_allowed = False
    elif case == 'halted':
        (env / 'prune_halt.json').write_text('{}')
    if case == 'already running':
        with scheduled_tasks._plex_prune_lock:
            out = scheduled_tasks.plex_upgrade_cleanup()
    else:
        out = scheduled_tasks.plex_upgrade_cleanup()
    assert plex.deleted == [] and out['status'] in ('skipped', 'disabled')


def test_nothing_marked_asks_nothing_more(env, monkeypatch):
    arr = _arr(monkeypatch, [NEW])
    plex = _use(monkeypatch, FakePlex({}))
    plex.auto_empty_trash = None   # calling it would raise
    assert scheduled_tasks.plex_upgrade_cleanup()['status'] == 'success'
    assert arr.asked == 0


def test_plex_filter_and_samples(monkeypatch):
    """The request asks Plex for trashed items, and an answer that ignored
    the filter is still checked; samples leave marked files out."""
    from utils.plex_versions import PlexLibrary
    asked = []
    items = [{'ratingKey': 1, 'Media': [
        {'id': 10, 'deletedAt': 5, 'Part': [{'file': '/p/A/old.mkv'}]},
        {'id': 11, 'Part': [{'file': '/p/A/new.mkv'}]}]}]

    def request(self, method, path, params=None):
        if path == '/library/sections':
            return {'MediaContainer': {'Directory': [
                {'key': 1, 'type': 'movie', 'Location': [{'path': '/p'}]}]}}
        asked.append(params)
        return {'MediaContainer': {'Metadata': items, 'totalSize': 1}}
    monkeypatch.setattr(PlexLibrary, '_request', request)
    plex = PlexLibrary('http://plex', 't')
    assert [p.rel_path for p in plex.unavailable_parts('movie', trashed_only=True)] == ['A/old.mkv']
    assert asked[-1]['trash'] == 1 and asked[-1]['type'] == 1
    plex.unavailable_parts('movie')
    assert 'trash' not in asked[-1]
    assert plex.sample_paths('1', 'movie') == ['A/new.mkv']


@pytest.mark.parametrize('total, starts', [(6000, [0, 1200, 2400, 3600, 4800]), (30, [0, 10, 20]),
                                           (0, [0])])
def test_sample_is_spread_over_the_library(monkeypatch, total, starts):
    from utils.plex_versions import PlexLibrary
    asked = []

    def request(self, method, path, params=None):
        asked.append(params['X-Plex-Container-Start'])
        return {'MediaContainer': {'Metadata': [], 'totalSize': total}}
    monkeypatch.setattr(PlexLibrary, '_request', request)
    PlexLibrary('http://plex', 't').sample_paths('1', 'show')
    assert asked == starts
