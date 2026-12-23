"""Fakes stay out, mass removals are announced, hopeless retries stop."""
import datetime
import os
import threading
import time
from unittest.mock import MagicMock

import pytest

from utils import attempt_ledger, blocklist, debrid_health, media_check, scheduled_tasks
from utils.arr_client import SonarrClient
from utils.blackhole import BlackholeWatcher
from utils.library import LibraryScanner

NTB = 'Bad.Monkey.S02E04.1080p.WEB.h264-NTb'


@pytest.fixture(autouse=True)
def _own_state(monkeypatch):
    """Put the modules' in-memory state back: other tests use the same hashes."""
    for name, value in (('_file_path', None), ('_entries', {}), ('_hash_index', {}),
                        ('_title_index', {})):
        monkeypatch.setattr(blocklist, name, value)
    monkeypatch.setattr(attempt_ledger, '_file_path', None)
    monkeypatch.setattr(attempt_ledger, '_state', {})


# --- length check ---------------------------------------------------------

@pytest.mark.parametrize('minutes,listed,is_tv,fake', [
    (2.7, 47, True, True),
    (22, 60, True, False),        # Sonarr's series runtime can be far off
    (43, 109, False, True),
    (95, 109, False, False),
    (None, 47, True, False),      # couldn't be probed: never a reason to reject
    (2.7, 0, True, False),        # no listed runtime
    (2.7, None, True, False),
])
def test_too_short(monkeypatch, minutes, listed, is_tv, fake):
    monkeypatch.setattr(media_check, 'probe_minutes', lambda p: minutes)
    assert bool(media_check.too_short('/x.mkv', listed, is_tv)) is fake


def test_probe_that_cannot_answer_is_unknown(monkeypatch, tmp_path):
    fake_bin = tmp_path / 'ffprobe'
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    for body, want in (('echo 162.98', 162.98 / 60), ('echo N/A', None), ('exit 1', None),
                       ('exec sleep 5', None)):
        fake_bin.write_text('#!/bin/sh\n' + body + '\n')
        fake_bin.chmod(0o755)
        started = time.monotonic()
        assert media_check.probe_minutes('/x.mkv', timeout=0.5) == want
        assert time.monotonic() - started < 3
    fake_bin.unlink()
    monkeypatch.setenv('PATH', str(tmp_path))
    assert media_check.probe_minutes('/x.mkv') is None


# --- grab -----------------------------------------------------------------

@pytest.fixture
def watcher(monkeypatch):
    h = BlackholeWatcher.__new__(BlackholeWatcher)
    client = MagicMock()
    client.find_series_in_library.return_value = {'runtime': 47}
    client.find_movie_in_library.return_value = {'runtime': 109, 'year': 2008}
    monkeypatch.setattr('utils.arr_client.get_download_service',
                        lambda kind: (client, 'sonarr' if kind == 'show' else 'radarr'))
    h.client = client
    return h


def test_grabbed_clip_is_a_fake(watcher, tmp_path, monkeypatch):
    (tmp_path / 'readme').mkdir()
    (tmp_path / 'readme' / 'readme.mkv').write_bytes(b'x' * 10)
    (tmp_path / f'{NTB}.exe').write_bytes(b'x' * 99)
    probed = []
    monkeypatch.setattr(media_check, 'probe_minutes', lambda p: probed.append(p) or 2.7)
    assert '2.7 min' in watcher._fake_reason(NTB + '.magnet', str(tmp_path), [f'{NTB}/readme/readme.mkv'])
    assert probed == [str(tmp_path / 'readme' / 'readme.mkv')]


@pytest.mark.parametrize('name', ['Show.S02.1080p.WEB.magnet', 'Show.S00E04.1080p.WEB.magnet',
                                  'The.Wrestler.1974.1080p.magnet'])
def test_packs_specials_and_other_years_are_not_judged(watcher, tmp_path, monkeypatch, name):
    (tmp_path / 'a.mkv').write_bytes(b'x')
    monkeypatch.setattr(media_check, 'probe_minutes', lambda p: 1)
    assert watcher._fake_reason(name, str(tmp_path), ['a.mkv']) is None


def test_arr_down_does_not_reject(watcher, tmp_path, monkeypatch):
    (tmp_path / 'a.mkv').write_bytes(b'x')
    monkeypatch.setattr(media_check, 'probe_minutes', lambda p: 1)
    watcher.client.find_series_in_library.side_effect = OSError('down')
    assert watcher._fake_reason(NTB + '.magnet', str(tmp_path), ['a.mkv']) is None


def test_an_earlier_fakes_clip_in_the_shared_folder_is_not_judged(watcher, tmp_path, monkeypatch):
    (tmp_path / 'readme.mkv').write_bytes(b'x')
    monkeypatch.setattr(media_check, 'probe_minutes', lambda p: 2.7)
    assert watcher._fake_reason(NTB + '.magnet', str(tmp_path), [f'{NTB}/{NTB}.mkv']) is None


def test_fake_is_rejected_before_anything_is_linked(monkeypatch, tmp_path):
    (tmp_path / f'{NTB}.mkv').write_bytes(b'x')
    monkeypatch.setattr('utils.blackhole._history', None)
    monkeypatch.setattr('utils.blackhole._coalesced_root_refresh', lambda: None)
    h = BlackholeWatcher.__new__(BlackholeWatcher)
    h.debrid_service, h.mount_poll_timeout, h.mount_poll_interval = 'realdebrid', 5, 0
    h._stop_event = threading.Event()
    h._api_key_for = lambda d: 'k'
    h._check_realdebrid_status = lambda *a, **k: ('downloaded', {})
    h._is_torrent_ready = lambda *a, **k: True
    h._extract_release_name = lambda *a, **k: NTB
    h._has_usable_media_files = lambda *a, **k: True
    h._extract_filenames_from_info = lambda *a, **k: [f'{NTB}.mkv']
    h._find_on_mount = lambda *a, **k: (str(tmp_path), 'shows', NTB)
    h._fake_reason = lambda f, p, names: 'video runs 2.7 min' if names else None
    for name in ('_reject_no_media', '_research_missing', '_remove_pending', '_create_symlinks'):
        setattr(h, name, MagicMock())
    h._monitor_and_symlink('T1', NTB + '.magnet')
    assert h._reject_no_media.call_args.kwargs['fake']
    h._research_missing.assert_called_once_with(NTB + '.magnet', NTB, [4])
    h._remove_pending.assert_called_once_with('T1')
    h._create_symlinks.assert_not_called()


# --- library scan ---------------------------------------------------------

def test_scan_opens_only_small_files_and_remembers(tmp_path, monkeypatch):
    clip, film = tmp_path / 'clip.mkv', tmp_path / 'film.mkv'
    clip.write_bytes(b'x')
    with open(film, 'wb') as f:
        f.truncate(47 * media_check.SUSPICIOUS_BYTES_PER_MIN)
    probed = []
    monkeypatch.setattr(media_check, 'probe_minutes', lambda p: probed.append(p) or 2.7)
    sc = LibraryScanner.__new__(LibraryScanner)
    assert sc._is_fake_video(str(clip), 47, True) is True
    assert sc._is_fake_video(str(clip), 47, True) is True
    assert sc._is_fake_video(str(film), 47, True) is False
    assert sc._is_fake_video(str(clip), None, True) is False
    assert probed == [str(clip)]


def test_scan_probe_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(media_check, 'probe_minutes', lambda p: 2.7)
    sc = LibraryScanner.__new__(LibraryScanner)
    sc._fake_probes_left = 1
    a, b = tmp_path / 'a.mkv', tmp_path / 'b.mkv'
    a.write_bytes(b'x'), b.write_bytes(b'x')
    assert sc._is_fake_video(str(a), 47, True) is True
    assert sc._is_fake_video(str(b), 47, True) is False


# --- blocklist ------------------------------------------------------------

def test_blocked_grab_matches_its_folder(tmp_path):
    blocklist.init(str(tmp_path))
    blocklist.add('A' * 40, NTB + '.magnet', reason='incomplete release: missing episodes [4]')
    assert blocklist.is_blocked_title(NTB)
    blocklist.init(str(tmp_path))                  # and after a restart
    assert blocklist.is_blocked_title(NTB)


@pytest.mark.parametrize('reason', [blocklist.UNCACHED_TIMEOUT_REASON, 'Terminal error: magnet_error'])
def test_unfinished_download_does_not_block_its_folder(tmp_path, reason):
    blocklist.init(str(tmp_path))
    blocklist.add('B' * 40, 'Late.Show.S01E01.1080p.magnet', reason=reason)
    assert blocklist.is_blocked('B' * 40)
    assert not blocklist.is_blocked_title('Late.Show.S01E01.1080p')


# --- unaired --------------------------------------------------------------

def _sonarr(monkeypatch, *airs):
    c = SonarrClient('http://sonarr:8989', 'k')
    monkeypatch.setattr(c, 'find_series_in_library', lambda **k: {'id': 1})
    monkeypatch.setattr(c, 'get_episodes', lambda i: [
        {'id': n, 'seasonNumber': 2, 'episodeNumber': n, 'monitored': True, 'airDateUtc': a}
        for n, a in enumerate(airs, 1)])
    monkeypatch.setattr(c, '_clear_unavailable_queue_items', lambda i: None)
    c.searched = []
    monkeypatch.setattr(c, 'search_episodes', lambda ids, **k: c.searched.extend(ids) or {'id': 9})
    return c


def test_background_search_leaves_unaired_out(monkeypatch):
    now = datetime.datetime.now(datetime.timezone.utc)
    past, soon = ((now + datetime.timedelta(hours=h)).strftime('%Y-%m-%dT%H:%M:%SZ') for h in (-5, 5))
    c = _sonarr(monkeypatch, past, soon, None)
    assert c.ensure_and_search('S', None, 2, [1, 2, 3], aired_only=True)['status'] == 'sent'
    assert c.searched == [1]                       # no air date: not out yet
    c.searched.clear()
    assert c.ensure_and_search('S', None, 2, [2], aired_only=True)['status'] == 'skipped'
    assert c.searched == []
    c.ensure_and_search('S', None, 2, [2])         # the user's own search is not held back
    assert c.searched == [2]


# --- mass removal ---------------------------------------------------------

def test_mass_removal_is_announced_even_if_the_pass_is_cut_off(monkeypatch, tmp_path):
    tb, tv = tmp_path / 'tb', tmp_path / 'tv' / 'Show' / 'Season 01'
    (tb / 'Keep').mkdir(parents=True), tv.mkdir(parents=True)
    for n in range(25):
        (tv / f'e{n}.mkv').symlink_to(f'/mnt/debrid/Rel{n}/e{n}.mkv')
    for k, v in {'BLACKHOLE_SYMLINK_ENABLED': 'true', 'BLACKHOLE_RCLONE_MOUNT': str(tb),
                 'BLACKHOLE_SYMLINK_TARGET_BASE': '/mnt/debrid', 'GAP_FILL_ENABLED': 'false',
                 'SYMLINK_REMOVAL_LIMIT': '0'}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr('utils.fast_lane.mount_pair', lambda: None)
    monkeypatch.setattr('utils.library._mount_has_content', lambda *a, **k: True)
    monkeypatch.setattr('utils.processes._shutting_down', False)
    events, notes = [], []
    monkeypatch.setattr(scheduled_tasks._history, 'log_event', lambda *a, **k: events.append((a, k)))
    monkeypatch.setattr('utils.notifications.notify', lambda *a, **k: notes.append(a[0]))
    real, count = os.unlink, []

    def unlink(p, *a, **k):
        if len(count) == 22:
            raise SystemExit                       # the container stops here
        count.append(p)
        return real(p, *a, **k)
    monkeypatch.setattr('utils.library.os.unlink', unlink)
    sc = LibraryScanner.__new__(LibraryScanner)
    sc._local_movies_path, sc._local_tv_path = None, str(tmp_path / 'tv')
    sc._discover_torbox_mount = lambda: None
    with pytest.raises(SystemExit):
        sc._cleanup_broken_debrid_symlinks()
    assert notes == ['health_error']
    assert [k['meta']['mass_removal'] for _a, k in events] == [True]


# --- hopeless retries -----------------------------------------------------

def test_undecided_torrents_are_probed_less_often():
    now = time.time()

    def skipped(n, hours):
        return debrid_health._should_skip('H', {'probed': {'H': {
            'status': 'unknown', 'unknown_count': n, 'ts': now - hours * 3600}}}, now)
    assert not skipped(1, 0) and not skipped(2, 0)
    assert skipped(3, 23) and not skipped(3, 25)
    assert skipped(5, 71) and not skipped(5, 73)
    assert skipped(8, 167) and not skipped(8, 169)


def test_undecided_torrent_is_reported_once(tmp_path, monkeypatch):
    monkeypatch.setattr(debrid_health, '_STATE_PATH', str(tmp_path / 's.json'))
    monkeypatch.setenv('DEBRID_HEALTH_ENABLED', 'true')
    monkeypatch.setattr(debrid_health, '_UNKNOWN_BACKOFF', ())
    debrid_health._reset_for_testing()
    client = MagicMock(configured=True)
    client.list_torrents.return_value = [{'id': 'T', 'hash': 'C' * 40, 'filename': 'Dead.Film'}]
    client.probe_file.return_value = {'status': 'unknown', 'reason': 'http_503'}
    monkeypatch.setattr(debrid_health, 'get_debrid_client', lambda **k: (client, 'realdebrid'))
    notes = []
    monkeypatch.setattr('utils.notifications.notify', lambda *a, **k: notes.append(a))
    for _ in range(7):
        debrid_health.run_sweep()
    assert len(notes) == 1 and 'Dead.Film' in notes[0][2]
    client.probe_file.return_value = {'status': 'healthy'}
    debrid_health.run_sweep()
    assert 'unknown_count' not in debrid_health._get_state()['probed']['C' * 40]
    debrid_health._reset_for_testing()


def test_torrent_that_never_gives_a_link_is_given_up(tmp_path, monkeypatch):
    attempt_ledger.init(str(tmp_path))
    monkeypatch.setattr('utils.blackhole._history', None)
    monkeypatch.setattr('utils.search.find_existing_torrent_id', lambda *a: 'T1')
    h = BlackholeWatcher.__new__(BlackholeWatcher)
    h.symlink_enabled, h._active_monitors, h._monitors_lock = True, set(), threading.Lock()
    h._start_monitor = MagicMock()
    got = [h._link_existing_duplicate('a.magnet', 'D' * 40, 'torbox', 'k') for _ in range(4)]
    assert got == [True, True, True, False]
    assert h._start_monitor.call_count == 3


# --- backups --------------------------------------------------------------

def test_restarts_do_not_push_older_backups_out(tmp_path, monkeypatch):
    monkeypatch.setenv('CONFIG_BACKUP_DIR', str(tmp_path / 'b'))
    monkeypatch.setattr('utils.backup.DEFAULT_CONFIG_DIR', str(tmp_path))
    (tmp_path / 'settings.json').write_text('{}')
    for _ in range(4):                             # four restarts
        monkeypatch.setattr(scheduled_tasks, '_backup_ran', False)
        assert scheduled_tasks.config_backup()['status'] == 'success'
    made = list((tmp_path / 'b').iterdir())
    assert len(made) == 1
    assert scheduled_tasks.config_backup()['items'] == 1      # Run now
    made = list((tmp_path / 'b').iterdir())
    assert len(made) == 2
    old = time.time() - 13 * 3600
    for f in made:
        os.utime(f, (old, old))
    monkeypatch.setattr(scheduled_tasks, '_backup_ran', False)
    assert scheduled_tasks.config_backup()['items'] == 1
    assert len(list((tmp_path / 'b').iterdir())) == 3
