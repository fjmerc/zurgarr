"""Tests for the symlink switch, pending transitions, and auto-enforcement."""

import json
import os
import pytest
from unittest.mock import patch, MagicMock
import utils.library_prefs as lp


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate(tmp_dir, monkeypatch):
    """Isolate prefs and pending files to temp dir."""
    monkeypatch.setattr(lp, 'PREFS_PATH', os.path.join(tmp_dir, 'prefs.json'))
    monkeypatch.setattr(lp, 'PENDING_PATH', os.path.join(tmp_dir, 'pending.json'))


@pytest.fixture(autouse=True)
def identity_checks(monkeypatch):
    """These tests cover the swap mechanics; the identity guard has its own
    suite (test_switch_identity.py).  Records each check's media_type."""
    import utils.library as _library
    calls = []

    def _ok(local_path, debrid_path, local_root, media_type, mounts, **kw):
        calls.append(media_type)
        return True, ''
    monkeypatch.setattr(_library, 'verify_switch_identity', _ok)
    return calls


@pytest.fixture
def local_tv(tmp_dir):
    """Create a fake local TV library with real files."""
    tv_root = os.path.join(tmp_dir, 'tv')
    show_dir = os.path.join(tv_root, 'Show Name (2025)', 'Season 01')
    os.makedirs(show_dir)
    # Create fake episode files
    for ep in [1, 2, 3]:
        path = os.path.join(show_dir, f'Show Name - S01E0{ep} - Episode Title.mkv')
        with open(path, 'w') as f:
            f.write(f'fake video content for episode {ep}')
    return tv_root


@pytest.fixture
def debrid_mount(tmp_dir):
    """Create a fake debrid mount with episode files."""
    mount_root = os.path.join(tmp_dir, 'mount')
    for ep in [1, 2, 3]:
        torrent_dir = os.path.join(mount_root, 'shows',
                                   f'Show.Name.S01E0{ep}.1080p.WEB-DL')
        os.makedirs(torrent_dir)
        path = os.path.join(torrent_dir, f'Show.Name.S01E0{ep}.1080p.WEB-DL.mkv')
        with open(path, 'w') as f:
            f.write(f'debrid content for episode {ep}')
    return mount_root


# ---------------------------------------------------------------------------
# replace_local_with_symlinks
# ---------------------------------------------------------------------------

class TestReplaceLocalWithSymlinks:

    def test_basic_switch(self, local_tv, debrid_mount):
        """Local file deleted and replaced with symlink to debrid mount."""
        local_path = os.path.join(local_tv, 'Show Name (2025)', 'Season 01',
                                  'Show Name - S01E01 - Episode Title.mkv')
        debrid_path = os.path.join(debrid_mount, 'shows',
                                   'Show.Name.S01E01.1080p.WEB-DL',
                                   'Show.Name.S01E01.1080p.WEB-DL.mkv')

        result = lp.replace_local_with_symlinks(
            [{'local_path': local_path, 'debrid_path': debrid_path}],
            local_tv,
            debrid_mount,
            '/mnt/debrid',
        )

        assert result['status'] == 'switched'
        assert result['switched'] == 1
        assert result['errors'] == []
        # Original file should now be a symlink
        assert os.path.islink(local_path)
        # Symlink target should use the Sonarr namespace
        target = os.readlink(local_path)
        assert target.startswith('/mnt/debrid/')
        assert 'Show.Name.S01E01.1080p.WEB-DL.mkv' in target

    def test_multiple_episodes(self, local_tv, debrid_mount):
        """Switch multiple episodes at once."""
        episodes = []
        for ep in [1, 2, 3]:
            episodes.append({
                'local_path': os.path.join(local_tv, 'Show Name (2025)', 'Season 01',
                                           f'Show Name - S01E0{ep} - Episode Title.mkv'),
                'debrid_path': os.path.join(debrid_mount, 'shows',
                                            f'Show.Name.S01E0{ep}.1080p.WEB-DL',
                                            f'Show.Name.S01E0{ep}.1080p.WEB-DL.mkv'),
            })

        result = lp.replace_local_with_symlinks(episodes, local_tv, debrid_mount, '/mnt/debrid')

        assert result['switched'] == 3
        for ep in episodes:
            assert os.path.islink(ep['local_path'])

    def test_path_translation(self, local_tv, debrid_mount):
        """Debrid path is translated from Zurgarr namespace to Sonarr namespace."""
        local_path = os.path.join(local_tv, 'Show Name (2025)', 'Season 01',
                                  'Show Name - S01E01 - Episode Title.mkv')
        debrid_path = os.path.join(debrid_mount, 'shows',
                                   'Show.Name.S01E01.1080p.WEB-DL',
                                   'Show.Name.S01E01.1080p.WEB-DL.mkv')

        lp.replace_local_with_symlinks(
            [{'local_path': local_path, 'debrid_path': debrid_path}],
            local_tv,
            debrid_mount,
            '/mnt/debrid',
        )

        target = os.readlink(local_path)
        # Should replace mount root with symlink target base
        expected = '/mnt/debrid/shows/Show.Name.S01E01.1080p.WEB-DL/Show.Name.S01E01.1080p.WEB-DL.mkv'
        assert target == expected

    def test_rejects_path_outside_library(self, local_tv, debrid_mount, tmp_dir):
        """Path traversal outside local library root is rejected."""
        # Create a file outside the TV root
        evil_path = os.path.join(tmp_dir, 'outside', 'file.mkv')
        os.makedirs(os.path.dirname(evil_path))
        with open(evil_path, 'w') as f:
            f.write('important file')

        debrid_path = os.path.join(debrid_mount, 'shows', 'x', 'x.mkv')

        result = lp.replace_local_with_symlinks(
            [{'local_path': evil_path, 'debrid_path': debrid_path}],
            local_tv,
            debrid_mount,
            '/mnt/debrid',
        )

        assert result['switched'] == 0
        assert any('outside local library' in e for e in result['errors'])
        # File should still exist, untouched
        assert os.path.isfile(evil_path)

    def test_rejects_debrid_path_outside_mount(self, local_tv, debrid_mount):
        """Debrid path not under rclone mount is rejected."""
        local_path = os.path.join(local_tv, 'Show Name (2025)', 'Season 01',
                                  'Show Name - S01E01 - Episode Title.mkv')

        result = lp.replace_local_with_symlinks(
            [{'local_path': local_path, 'debrid_path': '/etc/passwd'}],
            local_tv,
            debrid_mount,
            '/mnt/debrid',
        )

        assert result['switched'] == 0
        assert any('outside rclone mount' in e for e in result['errors'])
        # Local file should still be a real file
        assert os.path.isfile(local_path)
        assert not os.path.islink(local_path)

    def test_missing_local_file(self, local_tv, debrid_mount):
        """Missing local file is reported as error."""
        nonexistent = os.path.join(local_tv, 'Show Name (2025)', 'Season 01',
                                   'Show Name - S01E99 - Missing.mkv')
        debrid_path = os.path.join(debrid_mount, 'shows', 'x', 'x.mkv')

        result = lp.replace_local_with_symlinks(
            [{'local_path': nonexistent, 'debrid_path': debrid_path}],
            local_tv,
            debrid_mount,
            '/mnt/debrid',
        )

        assert result['switched'] == 0
        assert any('not found' in e for e in result['errors'])

    def test_empty_paths_skipped(self, local_tv, debrid_mount):
        """Episodes with empty paths are silently skipped."""
        result = lp.replace_local_with_symlinks(
            [{'local_path': '', 'debrid_path': ''}, {'local_path': None, 'debrid_path': None}],
            local_tv,
            debrid_mount,
            '/mnt/debrid',
        )

        assert result['switched'] == 0
        assert result['errors'] == []

    def test_partial_success(self, local_tv, debrid_mount):
        """Some episodes switch, others fail — partial result reported."""
        good_local = os.path.join(local_tv, 'Show Name (2025)', 'Season 01',
                                  'Show Name - S01E01 - Episode Title.mkv')
        bad_local = os.path.join(local_tv, 'Show Name (2025)', 'Season 01',
                                 'Show Name - S01E99 - Missing.mkv')
        debrid_path = os.path.join(debrid_mount, 'shows',
                                   'Show.Name.S01E01.1080p.WEB-DL',
                                   'Show.Name.S01E01.1080p.WEB-DL.mkv')

        result = lp.replace_local_with_symlinks(
            [
                {'local_path': good_local, 'debrid_path': debrid_path},
                {'local_path': bad_local, 'debrid_path': debrid_path},
            ],
            local_tv,
            debrid_mount,
            '/mnt/debrid',
        )

        assert result['status'] == 'switched'
        assert result['switched'] == 1
        assert len(result['errors']) == 1

    def test_original_file_content_gone(self, local_tv, debrid_mount):
        """After switch, original file bytes are replaced by symlink."""
        local_path = os.path.join(local_tv, 'Show Name (2025)', 'Season 01',
                                  'Show Name - S01E01 - Episode Title.mkv')
        # Verify original content exists
        with open(local_path, 'r') as f:
            assert 'fake video content' in f.read()

        debrid_path = os.path.join(debrid_mount, 'shows',
                                   'Show.Name.S01E01.1080p.WEB-DL',
                                   'Show.Name.S01E01.1080p.WEB-DL.mkv')

        lp.replace_local_with_symlinks(
            [{'local_path': local_path, 'debrid_path': debrid_path}],
            local_tv,
            debrid_mount,
            '/mnt/debrid',
        )

        # Should be a symlink now, not a regular file
        assert os.path.islink(local_path)
        assert not os.path.isfile(local_path) or os.path.islink(local_path)


# ---------------------------------------------------------------------------
# Pending transitions
# ---------------------------------------------------------------------------

class TestFastLaneSwitch:
    def test_episode_in_the_fast_lane_waits_for_switch_back(self, local_tv, tmp_dir, monkeypatch):
        """A real local file is never swapped for a link into the fast lane:
        that link would depend on the lane until switch-back.  It's switched
        on a later pass, once the copy is on the TorBox mount."""
        fast = os.path.join(tmp_dir, 'torbox_fast')
        rel = os.path.join('Show.Name.S01.1080p', 'Show.Name.S01E01.mkv')
        os.makedirs(os.path.dirname(os.path.join(fast, rel)))
        open(os.path.join(fast, rel), 'w').close()
        monkeypatch.setattr('utils.fast_lane.mount_pair',
                            lambda: ('/mnt/debrid_torbox_fast/', os.path.realpath(fast)))
        local_path = os.path.join(local_tv, 'Show Name (2025)', 'Season 01',
                                  'Show Name - S01E01 - Episode Title.mkv')
        result = lp.replace_local_with_symlinks(
            [{'local_path': local_path, 'debrid_path': os.path.join(fast, rel)}],
            local_tv, os.path.join(tmp_dir, 'mount'), '/mnt/debrid')
        assert result['errors'] == [] and result['switched'] == 0
        assert not os.path.islink(local_path) and os.path.isfile(local_path)


class TestPending:

    def test_set_and_get_pending(self):
        eps = [{'season': 1, 'episode': 6}, {'season': 1, 'episode': 8}]
        lp.set_pending('alien earth', eps, 'to-debrid')

        pending = lp.get_all_pending()
        assert 'alien earth' in pending
        assert pending['alien earth']['direction'] == 'to-debrid'
        assert len(pending['alien earth']['episodes']) == 2

    def test_set_pending_no_duplicates(self):
        lp.set_pending('show', [{'season': 1, 'episode': 1}])
        lp.set_pending('show', [{'season': 1, 'episode': 1}, {'season': 1, 'episode': 2}])

        pending = lp.get_all_pending()
        assert len(pending['show']['episodes']) == 2

    def test_clear_all_pending(self):
        lp.set_pending('show', [{'season': 1, 'episode': 1}])
        lp.clear_pending('show')

        assert lp.get_all_pending() == {}

    def test_clear_specific_episodes(self):
        lp.set_pending('show', [
            {'season': 1, 'episode': 1},
            {'season': 1, 'episode': 2},
            {'season': 1, 'episode': 3},
        ])
        lp.clear_pending('show', [{'season': 1, 'episode': 2}])

        pending = lp.get_all_pending()
        eps = pending['show']['episodes']
        assert len(eps) == 2
        ep_nums = {e['episode'] for e in eps}
        assert ep_nums == {1, 3}

    def test_clear_all_episodes_removes_entry(self):
        lp.set_pending('show', [{'season': 1, 'episode': 1}])
        lp.clear_pending('show', [{'season': 1, 'episode': 1}])

        assert 'show' not in lp.get_all_pending()

    def test_clear_nonexistent_title(self):
        """Clearing a title that doesn't exist is a no-op."""
        lp.clear_pending('nonexistent')
        assert lp.get_all_pending() == {}

    def test_pending_empty_on_fresh_start(self):
        assert lp.get_all_pending() == {}


# ---------------------------------------------------------------------------
# Auto-enforcement (_enforce_preferences)
# ---------------------------------------------------------------------------

class TestAutoEnforcement:
    """Tests for LibraryScanner._enforce_preferences."""

    def _make_scanner(self, local_tv, monkeypatch):
        from utils.library import LibraryScanner
        monkeypatch.setenv('BLACKHOLE_LOCAL_LIBRARY_TV', local_tv)
        monkeypatch.setenv('RCLONE_MOUNT_NAME', '')
        scanner = LibraryScanner()
        scanner._local_tv_path = local_tv
        return scanner

    def _make_show(self, title, episodes):
        """Build a show dict with season_data matching the scanner output format."""
        season_data = []
        by_season = {}
        for sn, en, source in episodes:
            if sn not in by_season:
                by_season[sn] = []
            by_season[sn].append({'number': en, 'file': f'ep{en}.mkv', 'source': source})
        for sn in sorted(by_season.keys()):
            season_data.append({'number': sn, 'episode_count': len(by_season[sn]), 'episodes': by_season[sn]})
        return {'title': title, 'source': 'both', 'type': 'show', 'season_data': season_data}

    @staticmethod
    def _real_local_index(tmp_dir, path_index):
        """A real (non-link) local file for every indexed debrid episode —
        what a 'both' episode really has."""
        out = {}
        for (n, sn, en) in path_index:
            p = os.path.join(tmp_dir, 'tv', 'Show (2025)', f'Season {sn:02d}',
                             f'Show - S{sn:02d}E{en:02d}.mkv')
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, 'wb') as f:
                f.write(b'x' * 1024)
            out[(n, sn, en)] = p
        return out

    @staticmethod
    def _real_local_movie(tmp_dir, title, year):
        """A real local copy of the film; returns its folder."""
        d = os.path.join(tmp_dir, 'movies', f'{title} ({year})')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f'{title} ({year}).mkv'), 'wb') as f:
            f.write(b'x' * 1024)
        return d

    def test_prefer_debrid_switches_both_to_symlink(self, tmp_dir, monkeypatch,
                                                    identity_checks):
        """source=both + prefer-debrid → local file replaced with symlink."""
        local_tv = os.path.join(tmp_dir, 'tv')
        show_dir = os.path.join(local_tv, 'Show (2025)', 'Season 01')
        os.makedirs(show_dir)
        local_file = os.path.join(show_dir, 'ep1.mkv')
        with open(local_file, 'w') as f:
            f.write('local content')

        mount = os.path.join(tmp_dir, 'mount')
        debrid_file = os.path.join(mount, 'shows', 'Show.S01E01', 'ep1.mkv')
        os.makedirs(os.path.dirname(debrid_file))
        with open(debrid_file, 'w') as f:
            f.write('debrid content')

        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', mount)
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')

        scanner = self._make_scanner(local_tv, monkeypatch)
        show = self._make_show('Show', [(1, 1, 'both')])
        from utils.library import _normalize_title
        norm = _normalize_title('Show')
        path_index = {(norm, 1, 1): debrid_file}
        local_path_index = {(norm, 1, 1): local_file}
        preferences = {norm: 'prefer-debrid'}

        result = scanner._enforce_preferences([show], [], preferences, path_index, local_path_index)

        assert result is True
        assert os.path.islink(local_file)
        assert os.readlink(local_file).startswith('/mnt/debrid/')
        assert identity_checks == ['show']  # checked against Sonarr

    def test_local_fallback_guard_applies_to_reboot_family_show(self, tmp_dir, monkeypatch):
        """Local-fallback pending is written under the bare title; a
        reboot-family sibling's year-qualified norm must still find it, or
        auto-enforce replaces the local-fallback download with a symlink."""
        local_tv = os.path.join(tmp_dir, 'tv')
        show_dir = os.path.join(local_tv, 'Show (2024)', 'Season 01')
        os.makedirs(show_dir)
        local_file = os.path.join(show_dir, 'ep1.mkv')
        with open(local_file, 'w') as f:
            f.write('local content')
        mount = os.path.join(tmp_dir, 'mount')
        debrid_file = os.path.join(mount, 'shows', 'Show.2024.S01E01', 'ep1.mkv')
        os.makedirs(os.path.dirname(debrid_file))
        with open(debrid_file, 'w') as f:
            f.write('debrid content')
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', mount)
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')

        scanner = self._make_scanner(local_tv, monkeypatch)
        show = self._make_show('Show', [(1, 1, 'both')])
        show['year'] = 2024
        show['_norm_key'] = 'show (2024)'
        path_index = {('show (2024)', 1, 1): debrid_file}
        local_path_index = {('show (2024)', 1, 1): local_file}
        lp.set_pending('show', [{'season': 1, 'episode': 1}], 'to-local-fallback')

        scanner._enforce_preferences([show], [], {'show': 'prefer-debrid'},
                                     path_index, local_path_index)

        assert not os.path.islink(local_file)

    def test_prefer_debrid_skips_already_symlinked(self, tmp_dir, monkeypatch):
        """Already-symlinked files should not be re-processed."""
        local_tv = os.path.join(tmp_dir, 'tv')
        show_dir = os.path.join(local_tv, 'Show (2025)', 'Season 01')
        os.makedirs(show_dir)
        local_file = os.path.join(show_dir, 'ep1.mkv')
        os.symlink('/mnt/debrid/shows/ep1.mkv', local_file)

        mount = os.path.join(tmp_dir, 'mount')
        debrid_file = os.path.join(mount, 'shows', 'Show.S01E01', 'ep1.mkv')
        os.makedirs(os.path.dirname(debrid_file))
        with open(debrid_file, 'w') as f:
            f.write('debrid')

        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', mount)
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')

        scanner = self._make_scanner(local_tv, monkeypatch)
        show = self._make_show('Show', [(1, 1, 'both')])
        from utils.library import _normalize_title
        norm = _normalize_title('Show')
        path_index = {(norm, 1, 1): debrid_file}
        local_path_index = {(norm, 1, 1): local_file}
        preferences = {norm: 'prefer-debrid'}

        # Should be a no-op since already symlinked
        with patch.object(lp, 'replace_local_with_symlinks') as mock_switch:
            scanner._enforce_preferences([show], [], preferences, path_index, local_path_index)
            mock_switch.assert_not_called()

    def test_prefer_local_deletes_debrid_torrents(self, tmp_dir, monkeypatch):
        """source=both + prefer-local → debrid torrents deleted."""
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)

        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', os.path.join(tmp_dir, 'mount'))
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')

        scanner = self._make_scanner(local_tv, monkeypatch)
        show = self._make_show('Show', [(1, 1, 'both')])
        from utils.library import _normalize_title
        norm = _normalize_title('Show')
        preferences = {norm: 'prefer-local'}

        mock_client = MagicMock()
        mock_client.find_torrents_by_title.return_value = [{'id': 'ABC', 'filename': 'Show.S01.mkv', 'parsed_title': 'Show', 'year': None}]
        mock_client.delete_torrent.return_value = True

        path_index = {(norm, 1, 1): os.path.join(tmp_dir, 'mount', 'shows', 'Show.S01.mkv',
                                                  'Show.S01E01.mkv')}
        with patch('utils.debrid_client.get_debrid_client', return_value=(mock_client, 'realdebrid')):
            scanner._enforce_preferences([show], [], preferences, path_index,
                                         self._real_local_index(tmp_dir, path_index))

        mock_client.delete_torrent.assert_called_once_with('ABC')

    def test_prefer_local_keeps_torrents_the_scan_didnt_see(self, tmp_dir, monkeypatch):
        """A torrent added after the scan's read (say a new season pack still
        waiting to show on the TorBox mount) has no local copy yet: never
        delete it, only the ones whose folder the scan saw."""
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', os.path.join(tmp_dir, 'mount'))
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')
        scanner = self._make_scanner(local_tv, monkeypatch)
        show = self._make_show('Show', [(1, 1, 'both')])
        from utils.library import _normalize_title
        norm = _normalize_title('Show')
        path_index = {(norm, 1, 1): os.path.join(tmp_dir, 'mount', 'shows', 'Show.S01.1080p',
                                                  'Show.S01E01.mkv')}
        mock_client = MagicMock()
        mock_client.find_torrents_by_title.return_value = [
            {'id': 'S1', 'filename': 'Show.S01.1080p', 'parsed_title': 'Show', 'year': None},
            {'id': 'S2', 'filename': 'Show.S02.1080p', 'parsed_title': 'Show', 'year': None},
        ]
        mock_client.delete_torrent.return_value = True
        with patch('utils.debrid_client.get_debrid_client', return_value=(mock_client, 'realdebrid')):
            scanner._enforce_preferences([show], [], {norm: 'prefer-local'}, path_index,
                                         self._real_local_index(tmp_dir, path_index))
        mock_client.delete_torrent.assert_called_once_with('S1')

    def _prefer_local_movie(self, tmp_dir, monkeypatch, folder, matches):
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv, exist_ok=True)
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', os.path.join(tmp_dir, 'mount'))
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')
        scanner = self._make_scanner(local_tv, monkeypatch)
        from utils.library import _normalize_title
        movie = {'title': 'Movie', 'year': 2020, 'source': 'both',
                 'path': os.path.join(tmp_dir, 'mount', 'movies', folder),
                 'local_path': self._real_local_movie(tmp_dir, 'Movie', 2020)}
        mock_client = MagicMock()
        mock_client.find_torrents_by_title.return_value = matches
        mock_client.delete_torrent.return_value = True
        with patch('utils.debrid_client.get_debrid_client', return_value=(mock_client, 'realdebrid')):
            scanner._enforce_preferences([], [movie], {_normalize_title('Movie'): 'prefer-local'},
                                         {}, {})
        return mock_client

    def test_prefer_local_rd_single_file_movie_still_deleted(self, tmp_dir, monkeypatch):
        """RD lists a single-file torrent as "X.mkv"; Zurg's folder is "X"."""
        c = self._prefer_local_movie(tmp_dir, monkeypatch, 'Movie.2020.1080p.WEB', [
            {'id': 'R1', 'filename': 'Movie.2020.1080p.WEB.mkv', 'parsed_title': 'Movie', 'year': 2020}])
        c.delete_torrent.assert_called_once_with('R1')

    def test_prefer_local_torbox_folder_name_still_deleted(self, tmp_dir, monkeypatch):
        """TorBox's display name differs from its mount folder; the match's
        ``folder`` (from its files) and the dropped '&' still line up."""
        c = self._prefer_local_movie(tmp_dir, monkeypatch, 'Fast  Furious 2009 1080p', [
            {'id': 'T1', 'filename': 'Fast and Furious 2009', 'folder': 'Fast & Furious 2009 1080p',
             'parsed_title': 'Movie', 'year': 2020}])
        c.delete_torrent.assert_called_once_with('T1')

    def test_prefer_local_ignores_file_names_inside_a_seen_folder(self, tmp_dir, monkeypatch):
        """A new single-episode torrent named like a file inside a seen pack
        wasn't itself seen: keep it."""
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', os.path.join(tmp_dir, 'mount'))
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')
        scanner = self._make_scanner(local_tv, monkeypatch)
        show = self._make_show('Show', [(1, 1, 'both')])
        from utils.library import _normalize_title
        norm = _normalize_title('Show')
        path_index = {(norm, 1, 1): os.path.join(tmp_dir, 'mount', 'shows', 'Show.S01.1080p',
                                                  'Show.S01E01.1080p.mkv')}
        mock_client = MagicMock()
        mock_client.find_torrents_by_title.return_value = [
            {'id': 'P', 'filename': 'Show.S01.1080p', 'parsed_title': 'Show', 'year': None},
            {'id': 'E', 'filename': 'Show.S01E01.1080p.mkv', 'parsed_title': 'Show', 'year': None},
        ]
        mock_client.delete_torrent.return_value = True
        with patch('utils.debrid_client.get_debrid_client', return_value=(mock_client, 'realdebrid')):
            scanner._enforce_preferences([show], [], {norm: 'prefer-local'}, path_index,
                                         self._real_local_index(tmp_dir, path_index))
        mock_client.delete_torrent.assert_called_once_with('P')

    def test_prefer_local_season_folder_and_mount_dirs_arent_releases(self, tmp_dir, monkeypatch):
        """Only the release folder counts as seen — not "Season 2" inside it,
        nor the mount's own directories."""
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', os.path.join(tmp_dir, 'mount'))
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')
        scanner = self._make_scanner(local_tv, monkeypatch)
        show = self._make_show('Show', [(2, 1, 'both')])
        from utils.library import _normalize_title
        norm = _normalize_title('Show')
        path_index = {(norm, 2, 1): os.path.join(tmp_dir, 'mount', 'shows', 'Show.Complete.1080p',
                                                  'Season 2', 'Show.S02E01.mkv')}
        mock_client = MagicMock()
        mock_client.find_torrents_by_title.return_value = [
            {'id': 'P', 'filename': 'Show.Complete.1080p', 'parsed_title': 'Show', 'year': None},
            {'id': 'S', 'filename': 'Season 2', 'parsed_title': 'Show', 'year': None},
            {'id': 'M', 'filename': 'shows', 'parsed_title': 'Show', 'year': None},
        ]
        mock_client.delete_torrent.return_value = True
        with patch('utils.debrid_client.get_debrid_client', return_value=(mock_client, 'realdebrid')):
            scanner._enforce_preferences([show], [], {norm: 'prefer-local'}, path_index,
                                         self._real_local_index(tmp_dir, path_index))
        mock_client.delete_torrent.assert_called_once_with('P')

    def test_prefer_local_movie_keeps_an_unseen_release(self, tmp_dir, monkeypatch):
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', os.path.join(tmp_dir, 'mount'))
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')
        scanner = self._make_scanner(local_tv, monkeypatch)
        from utils.library import _normalize_title
        norm = _normalize_title('Movie')
        movie = {'title': 'Movie', 'year': 2020, 'source': 'both',
                 'path': os.path.join(tmp_dir, 'mount', 'movies', 'Movie.2020.1080p'),
                 'local_path': self._real_local_movie(tmp_dir, 'Movie', 2020)}
        mock_client = MagicMock()
        mock_client.find_torrents_by_title.return_value = [
            {'id': 'M1', 'filename': 'Movie.2020.1080p', 'parsed_title': 'Movie', 'year': 2020},
            {'id': 'M2', 'filename': 'Movie.2020.2160p', 'parsed_title': 'Movie', 'year': 2020},
        ]
        mock_client.delete_torrent.return_value = True
        with patch('utils.debrid_client.get_debrid_client', return_value=(mock_client, 'realdebrid')):
            scanner._enforce_preferences([], [movie], {norm: 'prefer-local'}, {}, {})
        mock_client.delete_torrent.assert_called_once_with('M1')

    def test_disabled_by_config(self, tmp_dir, monkeypatch):
        """LIBRARY_PREFERENCE_AUTO_ENFORCE=false disables enforcement."""
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'false')
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', '/mount')
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')

        scanner = self._make_scanner(local_tv, monkeypatch)
        show = self._make_show('Show', [(1, 1, 'both')])
        from utils.library import _normalize_title
        norm = _normalize_title('Show')
        preferences = {norm: 'prefer-debrid'}

        with patch.object(lp, 'replace_local_with_symlinks') as mock_switch:
            result = scanner._enforce_preferences([show], [], preferences, {(norm, 1, 1): '/x'}, {(norm, 1, 1): '/y'})
            mock_switch.assert_not_called()
            assert result is False

    def test_no_action_for_non_both_source(self, tmp_dir, monkeypatch):
        """Episodes with source=local or source=debrid are not auto-enforced."""
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', '/mount')
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')

        scanner = self._make_scanner(local_tv, monkeypatch)
        show = self._make_show('Show', [(1, 1, 'local'), (1, 2, 'debrid')])
        from utils.library import _normalize_title
        norm = _normalize_title('Show')
        preferences = {norm: 'prefer-debrid'}

        with patch.object(lp, 'replace_local_with_symlinks') as mock_switch:
            scanner._enforce_preferences([show], [], preferences, {}, {})
            mock_switch.assert_not_called()

    def test_no_action_without_preference(self, tmp_dir, monkeypatch):
        """Shows without a preference are not enforced."""
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', '/mount')
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')

        scanner = self._make_scanner(local_tv, monkeypatch)
        show = self._make_show('Show', [(1, 1, 'both')])

        with patch.object(lp, 'replace_local_with_symlinks') as mock_switch:
            scanner._enforce_preferences([show], [], {}, {}, {})
            mock_switch.assert_not_called()

    # --- Movie enforcement ---

    def _make_movie_scanner(self, local_movies, local_tv, monkeypatch):
        from utils.library import LibraryScanner
        monkeypatch.setenv('BLACKHOLE_LOCAL_LIBRARY_MOVIES', local_movies)
        monkeypatch.setenv('BLACKHOLE_LOCAL_LIBRARY_TV', local_tv)
        monkeypatch.setenv('RCLONE_MOUNT_NAME', '')
        scanner = LibraryScanner()
        scanner._local_tv_path = local_tv
        scanner._local_movies_path = local_movies
        return scanner

    def test_prefer_debrid_movie_switches_to_symlink(self, tmp_dir, monkeypatch,
                                                      identity_checks):
        """source=both movie + prefer-debrid → local file replaced with symlink."""
        local_movies = os.path.join(tmp_dir, 'movies')
        movie_dir = os.path.join(local_movies, 'Black Adam (2022)')
        os.makedirs(movie_dir)
        local_file = os.path.join(movie_dir, 'Black Adam (2022).mkv')
        with open(local_file, 'w') as f:
            f.write('local movie content')

        mount = os.path.join(tmp_dir, 'mount')
        debrid_dir = os.path.join(mount, 'movies', 'Black.Adam.2022.1080p')
        os.makedirs(debrid_dir)
        debrid_file = os.path.join(debrid_dir, 'Black.Adam.2022.1080p.mkv')
        with open(debrid_file, 'w') as f:
            f.write('debrid movie content')

        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', mount)
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')

        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        scanner = self._make_movie_scanner(local_movies, local_tv, monkeypatch)

        from utils.library import _normalize_title
        norm = _normalize_title('Black Adam')
        preferences = {norm: 'prefer-debrid'}
        movie = {
            'title': 'Black Adam', 'year': 2022, 'source': 'both',
            'type': 'movie', 'path': debrid_dir, 'local_path': movie_dir,
        }

        result = scanner._enforce_preferences([], [movie], preferences, {}, {})

        assert result is True
        assert os.path.islink(local_file)
        target = os.readlink(local_file)
        assert target.startswith('/mnt/debrid/')
        assert 'Black.Adam.2022.1080p.mkv' in target
        # Checked against Radarr, not Sonarr.
        assert identity_checks == ['movie']

    def test_prefer_debrid_movie_never_swaps_for_a_far_smaller_file(self, tmp_dir, monkeypatch,
                                                                    identity_checks):
        """Whatever the release is called, a debrid "copy" a fraction of the
        local film's size (a featurette, a sample) never replaces it."""
        local_movies = os.path.join(tmp_dir, 'movies')
        movie_dir = os.path.join(local_movies, 'Black Adam (2022)')
        os.makedirs(movie_dir)
        local_file = os.path.join(movie_dir, 'Black Adam (2022).mkv')
        with open(local_file, 'w') as f:
            f.write('x' * 4000)
        mount = os.path.join(tmp_dir, 'mount')
        debrid_dir = os.path.join(mount, 'movies', 'Black.Adam.2022.1080p')
        os.makedirs(debrid_dir)
        with open(os.path.join(debrid_dir, 'Black.Adam.2022.1080p.mkv'), 'w') as f:
            f.write('x' * 100)
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', mount)
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        scanner = self._make_movie_scanner(local_movies, local_tv, monkeypatch)
        from utils.library import _normalize_title
        movie = {'title': 'Black Adam', 'year': 2022, 'source': 'both', 'type': 'movie',
                 'path': debrid_dir, 'local_path': movie_dir}
        scanner._enforce_preferences([], [movie], {_normalize_title('Black Adam'): 'prefer-debrid'},
                                     {}, {})
        assert not os.path.islink(local_file)

    def test_prefer_debrid_ampersand_torbox_movie_switches(self, tmp_dir, monkeypatch):
        """A TorBox movie whose listed folder has '&' (the mount drops it)
        is switched, and the link points at the TorBox target base — not
        refused as "outside rclone mount"."""
        import utils.debrid_routing as routing
        local_movies = os.path.join(tmp_dir, 'movies')
        movie_dir = os.path.join(local_movies, 'Fast & Furious (2009)')
        os.makedirs(movie_dir)
        local_file = os.path.join(movie_dir, 'Fast & Furious (2009).mkv')
        with open(local_file, 'w') as f:
            f.write('local movie content')

        rd_mount = os.path.join(tmp_dir, 'mount')
        os.makedirs(rd_mount)
        tb_mount = os.path.join(tmp_dir, 'torbox')
        on_disk = os.path.join(tb_mount, 'Fast..Furious.2009.1080p')
        os.makedirs(on_disk)
        with open(os.path.join(on_disk, 'Fast.Furious.2009.1080p.mkv'), 'w') as f:
            f.write('debrid movie content')

        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', rd_mount)
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX', '/mnt/debrid_torbox')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')
        monkeypatch.setattr(routing, 'mount_for_debrid', lambda d, **k: tb_mount)

        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        scanner = self._make_movie_scanner(local_movies, local_tv, monkeypatch)

        from utils.library import _normalize_title
        movie = {
            'title': 'Fast & Furious', 'year': 2009, 'source': 'both', 'type': 'movie',
            'path': os.path.join(tb_mount, 'Fast.&.Furious.2009.1080p'),
            'local_path': movie_dir,
        }
        scanner._enforce_preferences([], [movie], {_normalize_title('Fast & Furious'): 'prefer-debrid'}, {}, {})

        assert os.path.islink(local_file)
        assert os.readlink(local_file) == (
            '/mnt/debrid_torbox/Fast..Furious.2009.1080p/Fast.Furious.2009.1080p.mkv')

    def test_prefer_debrid_movie_skips_local_only(self, tmp_dir, monkeypatch):
        """source=local movie + prefer-debrid → no action (debrid copy not yet available)."""
        local_movies = os.path.join(tmp_dir, 'movies')
        os.makedirs(local_movies)
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)

        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', os.path.join(tmp_dir, 'mount'))
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')

        scanner = self._make_movie_scanner(local_movies, local_tv, monkeypatch)

        from utils.library import _normalize_title
        norm = _normalize_title('Black Adam')
        preferences = {norm: 'prefer-debrid'}
        movie = {
            'title': 'Black Adam', 'year': 2022, 'source': 'local',
            'type': 'movie', 'path': os.path.join(local_movies, 'Black Adam (2022)'),
        }

        with patch.object(lp, 'replace_local_with_symlinks') as mock_switch:
            scanner._enforce_preferences([], [movie], preferences, {}, {})
            mock_switch.assert_not_called()

    def test_prefer_debrid_movie_skips_already_symlinked(self, tmp_dir, monkeypatch):
        """Movie whose only media file is already a symlink → no action."""
        local_movies = os.path.join(tmp_dir, 'movies')
        movie_dir = os.path.join(local_movies, 'Black Adam (2022)')
        os.makedirs(movie_dir)
        local_file = os.path.join(movie_dir, 'Black Adam (2022).mkv')
        os.symlink('/mnt/debrid/movies/Black.Adam.mkv', local_file)

        mount = os.path.join(tmp_dir, 'mount')
        debrid_dir = os.path.join(mount, 'movies', 'Black.Adam.2022')
        os.makedirs(debrid_dir)
        debrid_file = os.path.join(debrid_dir, 'Black.Adam.mkv')
        with open(debrid_file, 'w') as f:
            f.write('debrid')

        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', mount)
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')

        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        scanner = self._make_movie_scanner(local_movies, local_tv, monkeypatch)

        from utils.library import _normalize_title
        norm = _normalize_title('Black Adam')
        preferences = {norm: 'prefer-debrid'}
        movie = {
            'title': 'Black Adam', 'year': 2022, 'source': 'both',
            'type': 'movie', 'path': debrid_dir, 'local_path': movie_dir,
        }

        with patch.object(lp, 'replace_local_with_symlinks') as mock_switch:
            scanner._enforce_preferences([], [movie], preferences, {}, {})
            mock_switch.assert_not_called()

    def test_prefer_local_movie_deletes_debrid_torrent(self, tmp_dir, monkeypatch):
        """source=both movie + prefer-local → debrid torrent deleted."""
        local_movies = os.path.join(tmp_dir, 'movies')
        os.makedirs(local_movies)
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)

        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', os.path.join(tmp_dir, 'mount'))
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')

        scanner = self._make_movie_scanner(local_movies, local_tv, monkeypatch)

        from utils.library import _normalize_title
        norm = _normalize_title('Black Adam')
        preferences = {norm: 'prefer-local'}
        movie = {
            'title': 'Black Adam', 'year': 2022, 'source': 'both',
            'type': 'movie',
            # the debrid folder this scan saw (prefer-local only deletes those)
            'path': os.path.join(tmp_dir, 'mount', 'movies', 'Black.Adam.2022.mkv'),
            'local_path': self._real_local_movie(tmp_dir, 'Black Adam', 2022),
        }

        mock_client = MagicMock()
        mock_client.find_torrents_by_title.return_value = [
            {'id': 'XYZ', 'filename': 'Black.Adam.2022.mkv', 'parsed_title': 'Black Adam', 'year': 2022}
        ]
        mock_client.delete_torrent.return_value = True

        with patch('utils.debrid_client.get_debrid_client', return_value=(mock_client, 'realdebrid')):
            scanner._enforce_preferences([], [movie], preferences, {}, {})

        mock_client.delete_torrent.assert_called_once_with('XYZ')

    def test_prefer_debrid_movie_does_not_trigger_prefer_local_in_same_pass(self, tmp_dir, monkeypatch):
        """After switching movie to debrid symlink, prefer-local must NOT delete the debrid torrent."""
        local_movies = os.path.join(tmp_dir, 'movies')
        movie_dir = os.path.join(local_movies, 'Black Adam (2022)')
        os.makedirs(movie_dir)
        local_file = os.path.join(movie_dir, 'Black Adam (2022).mkv')
        with open(local_file, 'w') as f:
            f.write('local movie content')

        mount = os.path.join(tmp_dir, 'mount')
        debrid_dir = os.path.join(mount, 'movies', 'Black.Adam.2022.1080p')
        os.makedirs(debrid_dir)
        debrid_file = os.path.join(debrid_dir, 'Black.Adam.2022.1080p.mkv')
        with open(debrid_file, 'w') as f:
            f.write('debrid movie content')

        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', mount)
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')

        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        scanner = self._make_movie_scanner(local_movies, local_tv, monkeypatch)

        from utils.library import _normalize_title
        norm = _normalize_title('Black Adam')
        preferences = {norm: 'prefer-debrid'}
        movie = {
            'title': 'Black Adam', 'year': 2022, 'source': 'both',
            'type': 'movie', 'path': debrid_dir, 'local_path': movie_dir,
        }

        mock_client = MagicMock()
        mock_client.find_torrents_by_title.return_value = [{'id': 'ABC', 'filename': 'f.mkv', 'parsed_title': 'Black Adam', 'year': 2022}]
        mock_client.delete_torrent.return_value = True

        with patch('utils.debrid_client.get_debrid_client', return_value=(mock_client, 'realdebrid')):
            scanner._enforce_preferences([], [movie], preferences, {}, {})

        # Symlink should have been created
        assert os.path.islink(local_file)
        # But debrid torrent should NOT have been deleted (enforced_this_scan guard)
        mock_client.delete_torrent.assert_not_called()

    def test_prefer_debrid_movie_skips_local_fallback(self, tmp_dir, monkeypatch):
        """Movies in to-local-fallback pending state should not be auto-switched."""
        local_movies = os.path.join(tmp_dir, 'movies')
        movie_dir = os.path.join(local_movies, 'Black Adam (2022)')
        os.makedirs(movie_dir)
        local_file = os.path.join(movie_dir, 'Black Adam (2022).mkv')
        with open(local_file, 'w') as f:
            f.write('local movie content')

        mount = os.path.join(tmp_dir, 'mount')
        debrid_dir = os.path.join(mount, 'movies', 'Black.Adam.2022')
        os.makedirs(debrid_dir)
        with open(os.path.join(debrid_dir, 'movie.mkv'), 'w') as f:
            f.write('debrid')

        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', mount)
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')

        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        scanner = self._make_movie_scanner(local_movies, local_tv, monkeypatch)

        from utils.library import _normalize_title
        norm = _normalize_title('Black Adam')
        preferences = {norm: 'prefer-debrid'}
        movie = {
            'title': 'Black Adam', 'year': 2022, 'source': 'both',
            'type': 'movie', 'path': debrid_dir, 'local_path': movie_dir,
        }

        # Mark movie as to-local-fallback pending
        lp.set_pending(norm, [{'season': 0, 'episode': 0}], 'to-local-fallback')

        with patch.object(lp, 'replace_local_with_symlinks') as mock_switch:
            scanner._enforce_preferences([], [movie], preferences, {}, {})
            mock_switch.assert_not_called()

        # Local file should still be a real file
        assert os.path.isfile(local_file)
        assert not os.path.islink(local_file)



class TestPreferLocalNeedsARealLocalCopy:
    """Prefer-local enforcement deletes debrid torrents; a 'both' item whose
    "local" copy is only a link, an extra, or another year's film must keep
    its cloud copy (the Library page's guard otherwise only delays it)."""

    def _scanner(self, tmp_dir, monkeypatch):
        from utils.library import LibraryScanner
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv, exist_ok=True)
        monkeypatch.setenv('BLACKHOLE_LOCAL_LIBRARY_TV', local_tv)
        monkeypatch.setenv('RCLONE_MOUNT_NAME', '')
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', os.path.join(tmp_dir, 'mount'))
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')
        scanner = LibraryScanner()
        scanner._local_tv_path = local_tv
        return scanner

    def _run(self, scanner, shows, movies, prefs, path_index, local_index, matches):
        client = MagicMock()
        client.find_torrents_by_title.return_value = matches
        client.delete_torrent.return_value = True
        with patch('utils.debrid_client.get_debrid_client', return_value=(client, 'realdebrid')):
            scanner._enforce_preferences(shows, movies, prefs, path_index, local_index)
        return client

    def test_movie_whose_local_copy_is_a_link_keeps_its_torrent(self, tmp_dir, monkeypatch):
        scanner = self._scanner(tmp_dir, monkeypatch)
        d = os.path.join(tmp_dir, 'movies', 'Movie (2020)')
        os.makedirs(d)
        target = os.path.join(tmp_dir, 'elsewhere.mkv')
        open(target, 'wb').write(b'x' * 1024)
        os.symlink(target, os.path.join(d, 'Movie (2020).mkv'))
        movie = {'title': 'Movie', 'year': 2020, 'source': 'both', 'local_path': d,
                 'path': os.path.join(tmp_dir, 'mount', 'movies', 'Movie.2020.1080p')}
        c = self._run(scanner, [], [movie], {'movie': 'prefer-local'}, {}, {}, [
            {'id': 'M1', 'filename': 'Movie.2020.1080p', 'parsed_title': 'Movie', 'year': 2020}])
        c.delete_torrent.assert_not_called()

    def test_movie_merged_with_another_years_film_keeps_its_torrent(self, tmp_dir, monkeypatch):
        scanner = self._scanner(tmp_dir, monkeypatch)
        d = os.path.join(tmp_dir, 'movies', 'Dune (1984)')
        os.makedirs(d)
        open(os.path.join(d, 'Dune (1984).mkv'), 'wb').write(b'x' * 1024)
        movie = {'title': 'Dune', 'year': 2021, 'source': 'both', 'local_path': d,
                 'path': os.path.join(tmp_dir, 'mount', 'movies', 'Dune.2021.2160p')}
        c = self._run(scanner, [], [movie], {'dune': 'prefer-local'}, {}, {}, [
            {'id': 'D', 'filename': 'Dune.2021.2160p', 'parsed_title': 'Dune', 'year': 2021}])
        c.delete_torrent.assert_not_called()

    def test_show_episode_whose_local_copy_is_a_link_keeps_its_torrent(self, tmp_dir,
                                                                       monkeypatch):
        """A show folder with real files can also hold zurgarr's debrid links;
        the merge calls those episodes 'both'."""
        scanner = self._scanner(tmp_dir, monkeypatch)
        season = os.path.join(tmp_dir, 'tv', 'Show (2025)', 'Season 01')
        os.makedirs(season)
        real = os.path.join(season, 'Show - S01E01.mkv')
        open(real, 'wb').write(b'x' * 1024)
        link = os.path.join(season, 'Show - S01E02.mkv')
        os.symlink('/mnt/debrid/shows/Show.S01.1080p/Show.S01E02.mkv', link)
        from utils.library import _normalize_title
        norm = _normalize_title('Show')
        pack = os.path.join(tmp_dir, 'mount', 'shows', 'Show.S01.1080p')
        path_index = {(norm, 1, 1): os.path.join(pack, 'Show.S01E01.mkv'),
                      (norm, 1, 2): os.path.join(pack, 'Show.S01E02.mkv')}
        show = TestAutoEnforcement._make_show(None, 'Show', [(1, 1, 'both'), (1, 2, 'both')])
        c = self._run(scanner, [show], [], {norm: 'prefer-local'}, path_index,
                      {(norm, 1, 1): real, (norm, 1, 2): link},
                      [{'id': 'P', 'filename': 'Show.S01.1080p', 'parsed_title': 'Show',
                        'year': None}])
        c.delete_torrent.assert_not_called()
