"""Broken-link removal when a debrid mount drops partway through a pass."""
import errno
import os
import shutil

import pytest

from utils.library import LibraryScanner, link_target_gone


@pytest.fixture
def setup(tmp_path, monkeypatch):
    rd, tb, tv = tmp_path / 'rd', tmp_path / 'torbox', tmp_path / 'tv'
    (rd / 'shows' / '_keep').mkdir(parents=True)
    (tb / 'Keep').mkdir(parents=True)
    season = tv / 'Show' / 'Season 01'
    season.mkdir(parents=True)
    links = []
    for n in range(4):
        link = season / f'e{n}.mkv'
        link.symlink_to(f'/mnt/debrid_torbox/Rel{n}/e{n}.mkv')
        links.append(str(link))
    monkeypatch.setenv('BLACKHOLE_SYMLINK_ENABLED', 'true')
    monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', str(rd))
    monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
    monkeypatch.setenv('BLACKHOLE_LOCAL_LIBRARY_TV', str(tv))
    monkeypatch.setenv('BLACKHOLE_LOCAL_LIBRARY_MOVIES', '')
    monkeypatch.setenv('BLACKHOLE_COMPLETED_DIR', str(tmp_path / 'none'))
    monkeypatch.setenv('GAP_FILL_ENABLED', 'false')
    monkeypatch.delenv('BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX', raising=False)
    monkeypatch.setattr('utils.fast_lane.mount_pair', lambda: None)
    monkeypatch.setattr('utils.debrid_routing.mount_for_debrid', lambda *a, **k: str(tb))
    monkeypatch.setattr('utils.processes._shutting_down', False)

    def cleanup():
        sc = LibraryScanner.__new__(LibraryScanner)
        sc._local_movies_path, sc._local_tv_path = None, str(tv)
        sc._discover_torbox_mount = lambda: str(tb)
        sc._cleanup_broken_debrid_symlinks()

    def verify():
        from utils.scheduled_tasks import verify_symlinks
        verify_symlinks()

    return {'tb': tb, 'links': links, 'cleanup': cleanup, 'verify': verify}


def left(s):
    return sum(os.path.islink(p) for p in s['links'])


@pytest.mark.parametrize('run', ['cleanup', 'verify'])
def test_broken_links_are_still_removed(setup, run):
    setup[run]()
    assert left(setup) == 0


@pytest.mark.parametrize('run', ['cleanup', 'verify'])
def test_mount_dropping_midway_keeps_the_rest(setup, run, monkeypatch):
    real, removed = os.unlink, []

    def unlink(path, *a, **k):
        real(path, *a, **k)
        if str(path) in setup['links']:
            removed.append(path)
            shutil.rmtree(setup['tb'] / 'Keep', ignore_errors=True)   # mount gone, empty dir left

    monkeypatch.setattr(os, 'unlink', unlink)
    monkeypatch.setattr(os, 'remove', unlink)
    setup[run]()
    assert len(removed) == 1 and left(setup) == 3


@pytest.mark.parametrize('run', ['cleanup', 'verify'])
def test_nothing_is_removed_while_shutting_down(setup, run, monkeypatch):
    monkeypatch.setattr('utils.processes._shutting_down', True)
    setup[run]()
    assert left(setup) == 4


@pytest.mark.parametrize('run', ['cleanup', 'verify'])
@pytest.mark.parametrize('code', [errno.ENOTCONN, errno.EIO])
def test_a_read_error_is_not_a_missing_file(setup, run, code, monkeypatch):
    real = os.stat

    def stat(path, *a, **k):
        if str(path).startswith(str(setup['tb'] / 'Rel')):
            raise OSError(code, os.strerror(code))
        return real(path, *a, **k)

    monkeypatch.setattr(os, 'stat', stat)
    setup[run]()
    assert left(setup) == 4


def test_target_back_after_the_health_check_is_kept(tmp_path):
    f = tmp_path / 'e.mkv'

    def came_back():
        f.touch()
        return True

    assert link_target_gone(str(f), came_back) is False


def test_unmounted_fast_lane_is_not_up(tmp_path, monkeypatch):
    from utils import fast_lane
    pair = ('/mnt/debrid_torbox_fast/', str(tmp_path))
    monkeypatch.setattr(fast_lane, 'mount_pair', lambda: pair)
    assert fast_lane.mount_still_up(pair) is True
    monkeypatch.setattr(fast_lane, 'mount_pair', lambda: None)      # folder left, nothing mounted
    assert fast_lane.mount_still_up(pair) is False
