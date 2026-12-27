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
        for debrid in path_index.values():      # ...and the cloud copy itself
            os.makedirs(os.path.dirname(debrid), exist_ok=True)
            open(debrid, 'w').close()
        return out

    @staticmethod
    def _cloud_film(tmp_dir, folder):
        d = os.path.join(tmp_dir, 'mount', 'movies', folder)
        os.makedirs(d)
        open(os.path.join(d, 'film.mkv'), 'w').close()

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
        self._cloud_film(tmp_dir, 'Movie.2020.1080p.WEB')
        c = self._prefer_local_movie(tmp_dir, monkeypatch, 'Movie.2020.1080p.WEB', [
            {'id': 'R1', 'filename': 'Movie.2020.1080p.WEB.mkv', 'parsed_title': 'Movie', 'year': 2020}])
        c.delete_torrent.assert_called_once_with('R1')

    def test_prefer_local_torbox_folder_name_still_deleted(self, tmp_dir, monkeypatch):
        """TorBox's display name differs from its mount folder; the match's
        ``folder`` (from its files) and the dropped '&' still line up."""
        self._cloud_film(tmp_dir, 'Fast  Furious 2009 1080p')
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
        self._cloud_film(tmp_dir, 'Movie.2020.1080p')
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

    def _prefer_local_pack(self, tmp_dir, monkeypatch, extra=(), remove=False):
        """Prefer-local with S01E01 of "Show Complete Series" also local;
        *extra* files sit in the pack too.  Returns the deleted ids."""
        import shutil
        local_tv = os.path.join(tmp_dir, 'tv')
        os.makedirs(local_tv)
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', os.path.join(tmp_dir, 'mount'))
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', '/mnt/debrid')
        monkeypatch.setenv('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'true')
        scanner = self._make_scanner(local_tv, monkeypatch)
        from utils.library import _normalize_title
        norm = _normalize_title('Show')
        pack = os.path.join(tmp_dir, 'mount', 'shows', 'Show Complete Series')
        path_index = {(norm, 1, 1): os.path.join(pack, 'Show S01', 'Show.S01E01.mkv')}
        local = self._real_local_index(tmp_dir, path_index)
        for rel in extra:
            f = os.path.join(pack, rel)
            os.makedirs(os.path.dirname(f), exist_ok=True)
            open(f, 'w').close()
        if remove:
            shutil.rmtree(pack)
        client = MagicMock()
        client.find_torrents_by_title.return_value = [
            {'id': 'P', 'filename': 'Show Complete Series', 'parsed_title': 'Show', 'year': None}]
        client.delete_torrent.return_value = True
        with patch('utils.debrid_client.get_debrid_client', return_value=(client, 'realdebrid')):
            scanner._enforce_preferences([self._make_show('Show', [(1, 1, 'both')])], [],
                                         {norm: 'prefer-local'}, path_index, local)
        return [c.args[0] for c in client.delete_torrent.call_args_list]

    @pytest.mark.parametrize('extra, deleted', [
        ((), ['P']),
        (('Show S01/Show.S01E01.720p.mkv',), ['P']),       # another copy of a local episode
        (('sample.mkv', 'Extras/Making of.mkv', 'info.nfo'), ['P']),
        (('The Movie.mkv',), []),                          # the scan never lists this
        (('Films/The Movie.mkv',), []),
        (('Show S02/Show.S02E01.mkv',), []),
        # S01E01 by number, but another show's (or nobody's)
        (('Show Atlantis/Season 1/Show Atlantis S01E01.mkv',), []),
        (('Other/01.mkv',), []),
        (('Show (2005) S01/Show.S01E01.mkv',), []),        # a reboot's folder
        # "Specials" and a title word like "Trailer" aren't extras
        (('Specials/Show S00E01.mkv',), []),
        # video the library doesn't list at all
        (('Show S02/Show.S02E01.mpg',), []),
        (('Show S02/disc.iso',), []),
        (('Trailer Park Show The Movie/film.mkv',), []),
        # more episodes than the first number says
        (('Show S01/Show.S01E01E02.mkv',), []),
        (('Show S01/Show.S01E100.mkv',), []),
    ])
    def test_prefer_local_keeps_a_pack_with_video_not_held_locally(
            self, tmp_dir, monkeypatch, extra, deleted):
        assert self._prefer_local_pack(tmp_dir, monkeypatch, extra) == deleted

    def test_prefer_local_keeps_a_pack_it_cannot_read(self, tmp_dir, monkeypatch):
        assert self._prefer_local_pack(tmp_dir, monkeypatch, remove=True) == []

    def test_prefer_local_keeps_a_pack_whose_files_dont_show_yet(self, tmp_dir, monkeypatch):
        """TorBox can list a folder minutes before its files."""
        from utils import library
        pack = os.path.join(tmp_dir, 'Show Complete Series')
        os.makedirs(pack)
        indexed = [((1, 1), os.path.join(pack, 'Show S01', 'Show.S01E01.mkv')),
                   ((1, 2), os.path.join(pack, 'Show S01', 'Show.S01E02.mkv'))]
        assert library._show_release_problem(pack, indexed, {(1, 1), (1, 2)})
        os.makedirs(os.path.dirname(indexed[0][1]))
        open(indexed[0][1], 'w').close()
        assert library._show_release_problem(pack, indexed, {(1, 1), (1, 2)})      # one of the two
        open(indexed[1][1], 'w').close()
        assert library._show_release_problem(pack, indexed, {(1, 1), (1, 2)}) is None

    def test_prefer_local_season_only_folder_matches_by_path(self, tmp_dir):
        """A "Season 2" pack's own numbers aren't the library's."""
        from utils import library
        pack = os.path.join(tmp_dir, 'Season 2')
        os.makedirs(pack)
        f = os.path.join(pack, 'Show.S02E12.Title.mkv')
        open(f, 'w').close()
        assert library._show_release_problem(pack, [((3, 1), f)], {(3, 1)}) is None
        open(os.path.join(pack, 'Show.S02E13.mkv'), 'w').close()
        assert library._show_release_problem(pack, [((3, 1), f)], {(3, 1)})

    def test_prefer_local_ampersand_path_matches_the_mounts_spelling(self, tmp_dir):
        from utils import library
        disk = os.path.join(tmp_dir, 'A  B S01')
        os.makedirs(disk)
        open(os.path.join(disk, 'A  B S01E01.mkv'), 'w').close()
        listed = os.path.join(tmp_dir, 'A & B S01')
        assert library._show_release_problem(
            listed, [((1, 1), os.path.join(listed, 'A & B S01E01.mkv'))], {(1, 1)}) is None

    def test_prefer_local_movie_keeps_a_folder_with_no_video_yet(self, tmp_dir, monkeypatch):
        assert not self._prefer_local_films(tmp_dir, monkeypatch, 'Movie 1080p', {})

    @pytest.mark.parametrize('name, episode', [
        ('Show.S01E01.1080p.WEB.x264.mkv', (1, 1)),
        ('Show S01E01 Pilot 720p.mkv', (1, 1)),
        ('Show.S01E01.10bit.mkv', (1, 1)),
        ('Show.S01E100.mkv', (1, 100)),
        ('Show.S01E01.4K.mkv', (1, 1)),
        ('Show.S01E01.2019.mkv', (1, 1)),
        # anything that may be more, or other, than one episode
        ('Show.S21E1001.mkv', None),
        ('Show.S01E01E02.mkv', None),
        ('Show.S01E01-E02.mkv', None),
        ('Show S01E01 and E02.mkv', None),
        ('Show S01E01 to E02.mkv', None),
        ('Show S01E01+02.mkv', None),
        ('Show S01E01_02.mkv', None),
        ('Show S01E01 - 02.mkv', None),
        ('Show S01E01 & 02.mkv', None),
        ('Show S01E01.02.mkv', None),
        ('Show S01E01 S01E05.mkv', None),
        ('Show 1x01.mkv', None),
    ])
    def test_clear_episode(self, name, episode):
        from utils import library
        assert library._clear_episode(name) == episode

    def test_local_episodes_need_a_real_file_now(self, tmp_dir):
        from utils import library

        def have(name, make=True, key=(1, 1)):
            f = os.path.join(tmp_dir, name)
            if make:
                open(f, 'w').close()
            return library._local_episodes({'show'}, {('show',) + key: f})
        assert have('Show - S01E01-E02.mkv') == {(1, 1), (1, 2)}
        assert have('Show S01E03.mkv', make=False, key=(1, 3)) == set()     # deleted since
        assert have('Show S21E1000.mkv', key=(21, 10)) == set()
        os.symlink(os.path.join(tmp_dir, 'Show - S01E01-E02.mkv'), os.path.join(tmp_dir, 'l S01E01.mkv'))
        assert library._local_episodes(
            {'show'}, {('show', 1, 1): os.path.join(tmp_dir, 'l S01E01.mkv')}) == set()

    def _pack_problem(self, tmp_dir, folder, names, indexed, local):
        from utils import library
        pack = os.path.join(tmp_dir, folder)
        for n in names:
            os.makedirs(os.path.dirname(os.path.join(pack, n)), exist_ok=True)
            open(os.path.join(pack, n), 'w').close()
        return library._show_release_problem(
            pack, [(k, os.path.join(pack, n)) for k, n in indexed], local)

    def test_harmless_extras_dont_keep_a_release(self, tmp_dir):
        ep, sample = 'show.s01e01-grp.mkv', 'show.s01e01-grp-sample.mkv'
        assert self._pack_problem(tmp_dir, 'Show S01', [ep, sample, 'Subs.zip'],
                                  [((1, 1), sample)], {(1, 1)}) is None
        assert self._pack_problem(tmp_dir, 'Show S02', ['Show S02E01.mkv', 'Specials/Show S00E01.mkv'],
                                  [((2, 1), 'Show S02E01.mkv')], {(2, 1), (0, 1)}) is None

    @pytest.mark.parametrize('extra', ['S02E01.m2v', 'S02E01.mk3d', 'x.r00', 'x.001', 'x.tar'])
    def test_rare_video_kinds_keep_a_release(self, tmp_dir, extra):
        assert self._pack_problem(tmp_dir, 'Show S01', ['Show S01E01.mkv', extra],
                                  [((1, 1), 'Show S01E01.mkv')], {(1, 1)})

    def test_files_titled_unlike_their_folder_keep_it(self, tmp_dir):
        """A spin-off alone in a folder looks just like a translated title."""
        assert self._pack_problem(tmp_dir, 'Show S01', ['Spinoff S01E01.mkv'],
                                  [((1, 1), 'Spinoff S01E01.mkv')], {(1, 1)})
        assert self._pack_problem(tmp_dir, 'Show S03', ['S03E01.mkv'],
                                  [((3, 1), 'S03E01.mkv')], {(3, 1)}) is None

    def test_removing_a_show_keeps_an_unscanned_release_of_another_year(self, tmp_dir, monkeypatch):
        sc = self._remove_scanner(tmp_dir, monkeypatch)
        for y in ('1978', '2004'):
            d = os.path.join(tmp_dir, 'mount', '__all__', f'Show {y} S01')
            os.makedirs(d)
            open(os.path.join(d, 'Show.S01E01.mkv'), 'w').close()
        f = os.path.join(tmp_dir, 'tv', 'Show (2004)', 'Season 01', 'Show S01E01.mkv')
        os.makedirs(os.path.dirname(f))
        open(f, 'w').close()
        sc._local_path_index = {('show', 1, 1): f}
        ok, _kept = sc.split_uncovered_releases('show', self._matches('Show 1978 S01', 'Show 2004 S01'))
        assert [m['id'] for m in ok] == ['Show 2004 S01']

    @pytest.mark.parametrize('videos, several', [
        ([('a.mkv', 60 << 30), ('b.mkv', 10 << 30)], True),
        ([('a.mkv', 60 << 30), ('trailer.mkv', 90 << 20)], False),
        ([('Film CD1.avi', 700 << 20), ('Film CD2.avi', 700 << 20)], False),
        ([('VTS_01_1.VOB', 1 << 30), ('VTS_01_2.VOB', 1 << 30)], False),
        ([('film.part1.rar', 1 << 30), ('film.part2.rar', 1 << 30)], False),
        ([('Film Part 1.mkv', 9 << 30), ('Film Part 2.mkv', 9 << 30)], True),
    ])
    def test_several_films(self, videos, several):
        from utils import library
        assert library._several_films(videos) is several

    def test_an_episode_titled_sample_is_not_a_sample(self, tmp_dir):
        from utils import library
        pack = os.path.join(tmp_dir, 'Show S01')
        os.makedirs(pack)
        f = os.path.join(pack, 'Show.S01E01.The.Sample.1080p.mkv')
        open(f, 'w').close()
        assert library._show_release_problem(pack, [((1, 1), f)], {(1, 1)}) is None

    def test_another_shows_file_loose_in_a_pack_keeps_it(self, tmp_dir):
        from utils import library
        pack = os.path.join(tmp_dir, 'Breaking Bad Complete Series')
        os.makedirs(pack)
        files = [((1, 1), os.path.join(pack, 'Better Call Saul S01E01.mkv')),
                 ((1, 2), os.path.join(pack, 'Breaking Bad S01E02.mkv'))]
        for _k, f in files:
            open(f, 'w').close()
        assert 'Better Call Saul' in library._show_release_problem(pack, files, {(1, 1), (1, 2)})

    @pytest.mark.parametrize('folder, name, key', [
        ('Show.S01.1080p', 'S01E01.mkv', (1, 1)),
        ('Season 2', 'Show.S02E12.mkv', (3, 1)),
    ])
    def test_removing_a_show_knows_the_category_path_of_a_release(
            self, tmp_dir, monkeypatch, folder, name, key):
        """The scan lists /shows/<release>; the check reads /__all__/<release>."""
        sc = self._remove_scanner(tmp_dir, monkeypatch)
        for cat in ('shows', '__all__'):
            d = os.path.join(tmp_dir, 'mount', cat, folder)
            os.makedirs(d)
            open(os.path.join(d, name), 'w').close()
        local = sc._local_path_index[('show', 1, 1)]
        real = os.path.join(tmp_dir, 'Show S%02dE%02d.mkv' % key)
        os.rename(local, real)
        sc._path_index = {('show',) + key: os.path.join(tmp_dir, 'mount', 'shows', folder, name)}
        sc._local_path_index = {('show',) + key: real}
        ok, kept = sc.split_uncovered_releases('show', self._matches(folder))
        assert (len(ok), kept) == (1, [])

    def _remove_scanner(self, tmp_dir, monkeypatch):
        """An RD mount with three releases of "Show"; all episodes local."""
        import threading
        from utils.library import LibraryScanner
        root = os.path.join(tmp_dir, 'mount', '__all__')

        def touch(*parts):
            f = os.path.join(root, *parts)
            os.makedirs(os.path.dirname(f), exist_ok=True)
            open(f, 'w').close()
            return f
        a = touch('Show S01 1080p', 'Show.S01E01.mkv')
        touch('Show Complete Series', 'Show.S01E01.mkv')        # loses to the one above
        touch('Show Complete Series', 'The Movie.mkv')
        touch('Show S01 720p', 'Show.S01E01.720p.mkv')
        os.makedirs(os.path.join(root, 'Show S01 480p'))        # files not there yet
        local = os.path.join(tmp_dir, 'local.S01E01.mkv')
        open(local, 'w').close()
        sc = LibraryScanner.__new__(LibraryScanner)
        sc._path_lock, sc._alias_norms = threading.Lock(), {}
        sc._mount_path = os.path.join(tmp_dir, 'mount')
        sc._path_index = {('show', 1, 1): a}
        sc._local_path_index = {('show', 1, 1): local}
        monkeypatch.setattr(LibraryScanner, '_discover_torbox_mount', staticmethod(lambda: None))
        return sc

    @staticmethod
    def _matches(*names, service='realdebrid'):
        return [{'id': n, 'filename': n, 'service': service} for n in names]

    def test_removing_a_show_checks_every_release_on_disk(self, tmp_dir, monkeypatch):
        """Also one whose episodes the index took from another release."""
        sc = self._remove_scanner(tmp_dir, monkeypatch)
        ok, kept = sc.split_uncovered_releases('show', self._matches(
            'Show S01 1080p', 'Show S01 720p', 'Show Complete Series', 'Show S01 480p',
            'Show S09 gone'))
        assert [m['id'] for m in ok] == ['Show S01 1080p', 'Show S01 720p']
        assert 'The Movie.mkv' in kept[0]['kept_reason']
        assert 'not all on the mount' in kept[1]['kept_reason']
        assert 'not found on the cloud mount' in kept[2]['kept_reason']      # or not yet

    def test_removing_a_show_keeps_what_it_cannot_look_into(self, tmp_dir, monkeypatch):
        sc = self._remove_scanner(tmp_dir, monkeypatch)
        ok, kept = sc.split_uncovered_releases(
            'show', self._matches('Show S02', service='torbox'))        # TorBox mount down
        assert ok == [] and 'could not be read' in kept[0]['kept_reason']
        os.makedirs(os.path.join(tmp_dir, 'empty'))
        sc._mount_path = os.path.join(tmp_dir, 'empty')
        assert sc.split_uncovered_releases('show', self._matches('Show S02'))[0] == []

    def test_removing_a_movie_checks_the_files(self, tmp_dir, monkeypatch):
        sc = self._remove_scanner(tmp_dir, monkeypatch)
        for folder, films in (('Movie 1080p', ('Movie.mkv', 'Movie 2.mkv')),
                              ('Movie 720p', ('Movie.mkv',))):
            os.makedirs(os.path.join(tmp_dir, 'mount', '__all__', folder))
            for f in films:
                with open(os.path.join(tmp_dir, 'mount', '__all__', folder, f), 'wb') as fh:
                    fh.truncate(900)
        names = ('Movie 1080p', 'Movie 720p', 'Movie Complete Series', 'Movie gone')
        ok, kept = sc.split_film_releases(self._matches(*names))
        assert [m['id'] for m in ok] == ['Movie 720p']
        assert {m['id'] for m in kept} == {'Movie 1080p', 'Movie Complete Series', 'Movie gone'}
        # Deleting the film altogether: an unreadable mount doesn't stop it
        tb = self._matches('Movie x', service='torbox')
        assert sc.split_film_releases(tb)[0] == []
        assert sc.split_film_releases(tb, strict=False)[0] == tb

    def _prefer_local_films(self, tmp_dir, monkeypatch, folder, sizes):
        d = os.path.join(tmp_dir, 'mount', 'movies', folder)
        os.makedirs(d)
        for name, size in sizes.items():
            with open(os.path.join(d, name), 'wb') as f:
                f.truncate(size)
        c = self._prefer_local_movie(tmp_dir, monkeypatch, folder, [
            {'id': 'F', 'filename': folder, 'parsed_title': 'Movie', 'year': None}])
        return c.delete_torrent.called

    def test_prefer_local_movie_keeps_a_pack_of_films(self, tmp_dir, monkeypatch):
        assert not self._prefer_local_films(
            tmp_dir, monkeypatch, 'Movie Complete Series 1080p', {'Movie.mkv': 900})

    def test_prefer_local_movie_keeps_a_folder_with_a_second_film(self, tmp_dir, monkeypatch):
        assert not self._prefer_local_films(
            tmp_dir, monkeypatch, 'Movie 1080p', {'Movie.mkv': 900, 'Movie 2.mkv': 800})

    def test_prefer_local_movie_ignores_a_short_bonus_video(self, tmp_dir, monkeypatch):
        assert self._prefer_local_films(
            tmp_dir, monkeypatch, 'Movie 1080p', {'Movie.mkv': 900, 'Trailer.mkv': 20})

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
        self._cloud_film(tmp_dir, 'Black.Adam.2022.mkv')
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
