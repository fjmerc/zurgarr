"""Tests for verify_symlinks in utils/scheduled_tasks.py."""

import json
import os
import time
from unittest.mock import MagicMock, patch
import pytest


@pytest.fixture
def symlink_env(tmp_dir, monkeypatch):
    """Set up directories and env vars for verify_symlinks tests."""
    completed = os.path.join(tmp_dir, 'completed')
    local_tv = os.path.join(tmp_dir, 'tv')
    local_movies = os.path.join(tmp_dir, 'movies')
    mount = os.path.join(tmp_dir, 'mount')
    target_base = os.path.join(tmp_dir, 'mnt_debrid')

    for d in (completed, local_tv, local_movies, mount, target_base):
        os.makedirs(d, exist_ok=True)
    # Mount must have a non-empty category dir so the health check passes
    os.makedirs(os.path.join(mount, 'movies', '_placeholder'), exist_ok=True)

    monkeypatch.setenv('BLACKHOLE_COMPLETED_DIR', completed)
    monkeypatch.setenv('BLACKHOLE_LOCAL_LIBRARY_TV', local_tv)
    monkeypatch.setenv('BLACKHOLE_LOCAL_LIBRARY_MOVIES', local_movies)
    monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', mount)
    monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', target_base)

    return {
        'completed': completed,
        'local_tv': local_tv,
        'local_movies': local_movies,
        'mount': mount,
        'target_base': target_base,
    }


def _make_symlink(directory, name, target):
    """Create a symlink at directory/name -> target."""
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, name)
    os.symlink(target, path)
    return path


class TestVerifySymlinks:

    def test_removes_broken_mount_symlink(self, symlink_env):
        """Broken symlinks pointing to rclone mount are removed."""
        from utils.scheduled_tasks import verify_symlinks
        link = _make_symlink(
            symlink_env['completed'], 'ep.mkv',
            os.path.join(symlink_env['mount'], 'shows', 'gone', 'ep.mkv'),
        )
        assert os.path.islink(link)

        result = verify_symlinks()
        assert result['items'] == 1
        assert not os.path.exists(link)

    def test_removes_broken_target_base_symlink(self, symlink_env):
        """Broken symlinks pointing to SYMLINK_TARGET_BASE are removed."""
        from utils.scheduled_tasks import verify_symlinks
        show_dir = os.path.join(symlink_env['local_tv'], 'Outlander', 'Season 07')
        link = _make_symlink(
            show_dir, 'S07E01.mkv',
            os.path.join(symlink_env['target_base'], 'shows', 'gone', 'S07E01.mkv'),
        )
        assert os.path.islink(link)

        result = verify_symlinks()
        assert result['items'] == 1
        assert not os.path.exists(link)

    def test_keeps_valid_symlink(self, symlink_env):
        """Valid symlinks pointing to existing files are kept."""
        from utils.scheduled_tasks import verify_symlinks
        # Create a real target file
        target_dir = os.path.join(symlink_env['mount'], 'shows', 'Good')
        os.makedirs(target_dir, exist_ok=True)
        target = os.path.join(target_dir, 'ep.mkv')
        with open(target, 'w') as f:
            f.write('data')

        link = _make_symlink(symlink_env['completed'], 'ep.mkv', target)

        result = verify_symlinks()
        assert result['items'] == 0
        assert os.path.islink(link)

    def test_ignores_non_debrid_symlink(self, symlink_env):
        """Symlinks pointing outside debrid paths are not checked."""
        from utils.scheduled_tasks import verify_symlinks
        link = _make_symlink(
            symlink_env['local_tv'], 'other.mkv',
            '/some/other/path/ep.mkv',  # not a debrid path
        )
        assert os.path.islink(link)

        result = verify_symlinks()
        assert result['items'] == 0
        assert os.path.islink(link)  # untouched

    def test_no_target_base_env(self, symlink_env, monkeypatch):
        """Without SYMLINK_TARGET_BASE, only mount-prefix symlinks are checked."""
        from utils.scheduled_tasks import verify_symlinks
        monkeypatch.delenv('BLACKHOLE_SYMLINK_TARGET_BASE')

        # Broken symlink to target_base — should be ignored now
        link = _make_symlink(
            symlink_env['local_tv'], 'ep.mkv',
            os.path.join(symlink_env['target_base'], 'shows', 'gone.mkv'),
        )

        result = verify_symlinks()
        assert result['items'] == 0
        assert os.path.islink(link)  # not removed

    def test_broken_in_local_movies(self, symlink_env):
        """Broken symlinks in local movies dir are also cleaned."""
        from utils.scheduled_tasks import verify_symlinks
        link = _make_symlink(
            symlink_env['local_movies'], 'movie.mkv',
            os.path.join(symlink_env['target_base'], 'movies', 'gone.mkv'),
        )

        result = verify_symlinks()
        assert result['items'] == 1
        assert not os.path.exists(link)

    def test_keeps_symlink_when_target_base_differs_from_mount(self, symlink_env):
        """Symlinks pointing to SYMLINK_TARGET_BASE are checked against the
        rclone mount, not the target base path itself.  This handles the
        common case where target_base (e.g. /mnt/debrid) is only mounted in
        Radarr/Sonarr's container but not in Zurgarr's."""
        from utils.scheduled_tasks import verify_symlinks
        # Create real file on the rclone mount
        mount_file = os.path.join(symlink_env['mount'], 'movies', 'F1', 'f1.mkv')
        os.makedirs(os.path.dirname(mount_file), exist_ok=True)
        with open(mount_file, 'w') as f:
            f.write('data')

        # Symlink points to target_base path (not directly resolvable here)
        target_path = os.path.join(symlink_env['target_base'], 'movies', 'F1', 'f1.mkv')
        link = _make_symlink(symlink_env['local_movies'], 'f1.mkv', target_path)

        result = verify_symlinks()
        assert result['items'] == 0
        assert os.path.islink(link)  # kept — file exists on mount

    def test_removes_symlink_when_mount_file_also_gone(self, symlink_env):
        """When both the target_base path and the translated mount path are
        gone, the symlink is removed (content truly expired)."""
        from utils.scheduled_tasks import verify_symlinks
        target_path = os.path.join(symlink_env['target_base'], 'movies', 'Expired', 'ep.mkv')
        movie_dir = os.path.join(symlink_env['local_movies'], 'Expired (2024)')
        os.makedirs(movie_dir, exist_ok=True)
        link = _make_symlink(movie_dir, 'ep.mkv', target_path)

        result = verify_symlinks()
        assert result['items'] == 1
        assert not os.path.islink(link)
        # Parent dir should be cleaned up too (no media files left)
        assert not os.path.isdir(movie_dir)

    def test_mass_broken_symlinks_deleted_when_mount_healthy(self, symlink_env, monkeypatch):
        """Limit off: with a healthy mount, all broken symlinks are removed regardless of count."""
        from utils.scheduled_tasks import verify_symlinks
        monkeypatch.setenv('SYMLINK_REMOVAL_LIMIT', '0')
        # Create 60 broken symlinks (all pointing to nonexistent mount paths)
        for i in range(60):
            _make_symlink(
                symlink_env['completed'], f'ep{i}.mkv',
                os.path.join(symlink_env['mount'], 'shows', f'gone{i}', f'ep{i}.mkv'),
            )

        result = verify_symlinks()
        assert result['status'] == 'success'
        assert result['items'] == 60
        # All symlinks should be removed
        remaining = [f for f in os.listdir(symlink_env['completed']) if
                     os.path.islink(os.path.join(symlink_env['completed'], f))]
        assert len(remaining) == 0

    def test_aborts_when_mount_does_not_exist(self, symlink_env, monkeypatch, tmp_dir):
        """Mount directory missing: abort without deleting any symlinks."""
        from utils.scheduled_tasks import verify_symlinks
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', os.path.join(tmp_dir, 'nonexistent_mount'))
        link = _make_symlink(
            symlink_env['completed'], 'ep.mkv',
            os.path.join(tmp_dir, 'nonexistent_mount', 'shows', 'gone', 'ep.mkv'),
        )
        result = verify_symlinks()
        assert result['status'] == 'error'
        assert os.path.islink(link)  # must NOT be deleted

    def test_aborts_when_mount_empty(self, symlink_env, monkeypatch, tmp_dir):
        """Empty mount (Zurg still starting): abort without deleting symlinks."""
        from utils.scheduled_tasks import verify_symlinks
        empty_mount = os.path.join(tmp_dir, 'empty_mount')
        os.makedirs(empty_mount)
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', empty_mount)
        link = _make_symlink(
            symlink_env['completed'], 'ep.mkv',
            os.path.join(empty_mount, 'shows', 'gone', 'ep.mkv'),
        )
        result = verify_symlinks()
        assert result['status'] == 'error'
        assert 'empty' in result['message'].lower()
        assert os.path.islink(link)  # must NOT be deleted

    def test_aborts_when_mount_categories_empty(self, symlink_env, monkeypatch, tmp_dir):
        """Mount has category stubs but no content: abort without deleting."""
        from utils.scheduled_tasks import verify_symlinks
        stub_mount = os.path.join(tmp_dir, 'stub_mount')
        # Create empty category dirs (like Zurg with no torrents)
        os.makedirs(os.path.join(stub_mount, 'movies'))
        os.makedirs(os.path.join(stub_mount, 'shows'))
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', stub_mount)
        link = _make_symlink(
            symlink_env['completed'], 'ep.mkv',
            os.path.join(stub_mount, 'shows', 'gone', 'ep.mkv'),
        )
        result = verify_symlinks()
        assert result['status'] == 'error'
        assert 'empty' in result['message'].lower()
        assert os.path.islink(link)  # must NOT be deleted


class TestTorBoxFlatMount:
    """TB-specific verify_symlinks behaviour (plan 39 follow-up).

    TB's WebDAV mount is FLAT (no shows/movies/anime/__all__ subdirs).
    Symlinks point at BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX (default
    ``<RD base>_torbox``) and resolve to the TB mount.  verify_symlinks
    must route translation through the correct (target_base, mount) pair
    or every TB symlink translates to a non-existent path on the RD
    mount and gets mass-deleted on every sweep.
    """

    @pytest.fixture
    def tb_env(self, tmp_dir, monkeypatch):
        completed = os.path.join(tmp_dir, 'completed')
        # Two-tiered: RCLONE_MOUNT_NAME under a parent dir, so the TB
        # sibling resolves via mount_for_debrid().
        mount_parent = os.path.join(tmp_dir, 'data')
        zurg_mount = os.path.join(mount_parent, 'zurg')
        tb_mount = os.path.join(mount_parent, 'torbox')
        rd_target_base = os.path.join(tmp_dir, 'mnt', 'debrid')
        tb_target_base = os.path.join(tmp_dir, 'mnt', 'debrid_torbox')
        for d in (completed, zurg_mount, tb_mount, rd_target_base, tb_target_base):
            os.makedirs(d, exist_ok=True)
        # RD mount needs a non-empty category dir so the mount-health gate passes
        os.makedirs(os.path.join(zurg_mount, 'shows', '_placeholder'), exist_ok=True)
        monkeypatch.setenv('BLACKHOLE_COMPLETED_DIR', completed)
        monkeypatch.setenv('BLACKHOLE_RCLONE_MOUNT', zurg_mount)
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE', rd_target_base)
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX', tb_target_base)
        monkeypatch.setenv('RCLONE_MOUNT_NAME', 'zurg')
        monkeypatch.setenv('TORBOX_MOUNT_NAME', 'torbox')
        monkeypatch.setenv('TORBOX_API_KEY', 'fake-tb-key')
        # local_tv / local_movies unset for these tests
        monkeypatch.delenv('BLACKHOLE_LOCAL_LIBRARY_TV', raising=False)
        monkeypatch.delenv('BLACKHOLE_LOCAL_LIBRARY_MOVIES', raising=False)
        return {
            'completed': completed,
            'zurg_mount': zurg_mount,
            'tb_mount': tb_mount,
            'rd_target_base': rd_target_base,
            'tb_target_base': tb_target_base,
        }

    def test_tb_symlink_existence_check_uses_tb_mount(self, tb_env):
        """Symlink target on TB base must translate to TB mount, not RD mount.

        Regression for the HIGH bug-hunter finding: without per-pair
        routing, TB symlinks translate to <RD_mount>/<TB_release>/file
        which never exists, and every sweep mass-deletes them.
        """
        from utils.scheduled_tasks import verify_symlinks
        # File EXISTS on the TB mount.  Mount is flat — no category subdir.
        release_dir = os.path.join(tb_env['tb_mount'], 'TB.Show.S01E01-NTb')
        os.makedirs(release_dir)
        with open(os.path.join(release_dir, 'ep.mkv'), 'w') as f:
            f.write('video')
        # Symlink points at TB base
        link_target = os.path.join(tb_env['tb_target_base'], 'TB.Show.S01E01-NTb', 'ep.mkv')
        link = _make_symlink(tb_env['completed'], 'ep.mkv', link_target)

        result = verify_symlinks()
        assert result['status'] == 'success'
        assert os.path.islink(link), "TB symlink with existing file must NOT be deleted"

    def test_tb_symlink_survives_when_tb_mount_throttled(self, tb_env):
        """Regression for the TB-throttle symlink-thrash bug: when the Zurg/RD
        mount is healthy but the TB mount is empty/stalled/throttled
        (os.path.exists False for every TB target), the global 'any mount up'
        guard passes — so per-mount gating must SKIP TB symlinks rather than
        queue them for deletion.  Otherwise every TB link is deleted, then
        re-created next scan, looping forever.
        """
        from utils.scheduled_tasks import verify_symlinks
        # tb_env leaves tb_mount empty (throttled); zurg_mount has content.
        link_target = os.path.join(tb_env['tb_target_base'], 'TB.Show.S01E01-NTb', 'ep.mkv')
        link = _make_symlink(tb_env['completed'], 'ep.mkv', link_target)

        result = verify_symlinks()
        assert result['status'] == 'success'
        assert os.path.islink(link), \
            "TB symlink must survive while the TB mount is unhealthy/throttled"

    def test_tb_symlink_repaired_after_release_re_lands_on_flat_mount(self, tb_env):
        """When the TB mount folder changes name (e.g. re-grab with different
        torrent name), repair must find the new folder via the flat-root probe
        and rebuild the symlink against the TB base — not the RD base.
        """
        from utils.scheduled_tasks import verify_symlinks
        # Old symlink points at a folder that no longer exists on the mount
        old_link_target = os.path.join(tb_env['tb_target_base'], 'old_name', 'ep.mkv')
        link = _make_symlink(tb_env['completed'], 'ep.mkv', old_link_target)
        # New folder with same rel_file exists on the FLAT TB mount root
        new_dir = os.path.join(tb_env['tb_mount'], 'old_name')
        os.makedirs(new_dir)
        with open(os.path.join(new_dir, 'ep.mkv'), 'w') as f:
            f.write('video')
        # Note: the symlink check_target translates to <tb_mount>/old_name/ep.mkv
        # which DOES exist after we created it — symlink stays
        result = verify_symlinks()
        assert result['status'] == 'success'
        assert os.path.islink(link)

    def test_tb_only_mount_with_empty_zurg_still_runs(self, tb_env, monkeypatch):
        """If Zurg mount has no content but TB does, verify_symlinks must
        NOT abort with 'Mount categories empty'.  Otherwise TB-only setups
        can never run symlink verification.
        """
        from utils.scheduled_tasks import verify_symlinks
        # Wipe Zurg categories (simulate RD removed everything)
        import shutil
        shutil.rmtree(os.path.join(tb_env['zurg_mount'], 'shows'))
        os.makedirs(os.path.join(tb_env['zurg_mount'], 'shows'), exist_ok=True)
        # TB mount has content
        os.makedirs(os.path.join(tb_env['tb_mount'], 'Some.Release'))
        with open(os.path.join(tb_env['tb_mount'], 'Some.Release', 'f.mkv'), 'w') as f:
            f.write('x')
        result = verify_symlinks()
        assert result['status'] == 'success'

    def test_extract_release_info_accepts_two_part_tb_path(self):
        """_extract_release_info must accept TB's <base>/<release>/<rel_file> layout."""
        from utils.scheduled_tasks import _extract_release_info
        target = '/mnt/debrid_torbox/My.Release.S01E01/episode.mkv'
        prefixes = ['/mnt/debrid_torbox/']
        release_name, rel_file, category = _extract_release_info(target, prefixes)
        assert release_name == 'My.Release.S01E01'
        assert rel_file == 'episode.mkv'
        assert category == ''

    @pytest.mark.parametrize('target, expected', [
        ('/tb/Pack/Season 3/e.mkv', ('Pack', 'Season 3/e.mkv', '')),
        ('/rd/shows/Pack/Season 3/e.mkv', ('Pack', 'Season 3/e.mkv', 'shows')),
        ('/rd/4k/Pack/Season 3/e.mkv', ('Pack', 'Season 3/e.mkv', '4k')),      # custom Zurg folder
        ('/tb/movies/Sub/f.mkv', ('movies', 'Sub/f.mkv', '')),                 # a torrent named so
        ('/tb_fast/Pack/Season 3/e.mkv', ('Pack', 'Season 3/e.mkv', '')),
        ('/tb/Pack/../e.mkv', (None, None, None)),
    ])
    def test_extract_release_info_nested_folders(self, target, expected, monkeypatch):
        from utils.scheduled_tasks import _extract_release_info
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX', '/tb')
        monkeypatch.delenv('BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX_FAST', raising=False)
        assert _extract_release_info(
            target, ['/data/', '/rd/', '/tb/', '/tb_fast/', '/data/torbox/']) == expected

    def test_extract_release_info_still_accepts_three_part_zurg_path(self):
        """Zurg layout still parses correctly (regression guard)."""
        from utils.scheduled_tasks import _extract_release_info
        target = '/mnt/debrid/shows/My.Release.S01E01/episode.mkv'
        prefixes = ['/mnt/debrid/']
        release_name, rel_file, category = _extract_release_info(target, prefixes)
        assert release_name == 'My.Release.S01E01'
        assert rel_file == 'episode.mkv'
        assert category == 'shows'

    def test_find_release_on_mount_probes_flat_root(self, tmp_dir):
        """_find_release_on_mount must fall through to bare mount root
        for TB-flat layouts where the release isn't under shows/movies/anime/__all__.
        """
        from utils.scheduled_tasks import _find_release_on_mount
        # Flat-style mount: release directly under root
        os.makedirs(os.path.join(tmp_dir, 'TB.Release.S01E01'))
        path, category = _find_release_on_mount('TB.Release.S01E01', tmp_dir)
        assert path == os.path.join(tmp_dir, 'TB.Release.S01E01')
        assert category == ''


class TestSymlinkRepair:
    """Tests for the repair cascade in verify_symlinks."""

    def test_repairs_symlink_from_different_category(self, symlink_env):
        """Content moved from movies/ to shows/ on mount — symlink is repaired."""
        from utils.scheduled_tasks import verify_symlinks
        mount = symlink_env['mount']

        # Content now lives under shows/ on the mount
        new_dir = os.path.join(mount, 'shows', 'MyRelease', 'sub')
        os.makedirs(new_dir, exist_ok=True)
        with open(os.path.join(new_dir, 'ep.mkv'), 'w') as f:
            f.write('data')

        # Symlink still points to old movies/ path (broken)
        old_target = os.path.join(mount, 'movies', 'MyRelease', 'sub', 'ep.mkv')
        link = _make_symlink(symlink_env['completed'], 'ep.mkv', old_target)
        assert os.path.islink(link)
        assert not os.path.exists(link)  # broken

        result = verify_symlinks()
        assert os.path.islink(link)  # still a symlink
        new_target = os.readlink(link)
        assert '/shows/' in new_target  # now points to shows/
        assert 'repaired 1' in result['message']

    def test_repairs_symlink_uses_target_base(self, symlink_env):
        """Repaired symlinks use BLACKHOLE_SYMLINK_TARGET_BASE, not rclone mount."""
        from utils.scheduled_tasks import verify_symlinks
        mount = symlink_env['mount']
        target_base = symlink_env['target_base']

        # Content on mount under shows/
        file_dir = os.path.join(mount, 'shows', 'Rel', 'sub')
        os.makedirs(file_dir, exist_ok=True)
        with open(os.path.join(file_dir, 'ep.mkv'), 'w') as f:
            f.write('data')

        # Broken symlink points to target_base/movies/ (old category)
        old_target = os.path.join(target_base, 'movies', 'Rel', 'sub', 'ep.mkv')
        link = _make_symlink(symlink_env['completed'], 'ep.mkv', old_target)

        result = verify_symlinks()
        assert os.path.islink(link)
        new_target = os.readlink(link)
        # Should use target_base, not rclone mount
        assert new_target.startswith(target_base)
        assert '/shows/' in new_target

    def test_deletes_when_truly_gone(self, symlink_env):
        """Content not on mount at all — symlink deleted, not repaired."""
        from utils.scheduled_tasks import verify_symlinks

        old_target = os.path.join(symlink_env['mount'], 'movies', 'Gone', 'movie.mkv')
        link = _make_symlink(symlink_env['completed'], 'movie.mkv', old_target)

        result = verify_symlinks()
        assert not os.path.exists(link)
        assert 'removed 1' in result['message']
        assert 'repaired' not in result['message']

    def test_repair_skips_path_traversal_in_release(self, symlink_env):
        """Symlink target with '..' in release name is not repaired, just deleted."""
        from utils.scheduled_tasks import verify_symlinks
        mount = symlink_env['mount']

        # Create symlink with raw target containing '..' in release name
        link = os.path.join(symlink_env['completed'], 'bad.mkv')
        os.symlink(f"{mount}/movies/../../../etc/passwd/file.mkv", link)

        result = verify_symlinks()
        assert not os.path.exists(link)

    def test_repair_skips_path_traversal_in_relfile(self, symlink_env):
        """Symlink target with '..' in relative file path is not repaired, just deleted."""
        from utils.scheduled_tasks import verify_symlinks
        mount = symlink_env['mount']

        # '..' in the file portion, not the release name
        link = os.path.join(symlink_env['completed'], 'bad2.mkv')
        os.symlink(f"{mount}/movies/LegitRelease/../../etc/passwd", link)

        result = verify_symlinks()
        assert not os.path.exists(link)

    def test_repair_checks_file_exists(self, symlink_env):
        """Release folder found on mount but specific file missing — deleted, not repaired."""
        from utils.scheduled_tasks import verify_symlinks
        mount = symlink_env['mount']

        # Folder exists but file doesn't
        os.makedirs(os.path.join(mount, 'shows', 'Partial'), exist_ok=True)

        old_target = os.path.join(mount, 'movies', 'Partial', 'ep.mkv')
        link = _make_symlink(symlink_env['completed'], 'ep.mkv', old_target)

        result = verify_symlinks()
        assert not os.path.exists(link)
        assert 'repaired' not in result['message']

    def test_auto_search_enabled_by_default_via_gap_fill(self, symlink_env):
        """GAP_FILL_ENABLED (default true) turns auto-search on even when the
        legacy SYMLINK_REPAIR_AUTO_SEARCH flag is unset — broken symlinks are
        treated as a gap to fill, not just housekeeping."""
        from utils.scheduled_tasks import verify_symlinks

        old_target = os.path.join(symlink_env['mount'], 'movies', 'Gone.Movie.2025', 'movie.mkv')
        _make_symlink(symlink_env['completed'], 'movie.mkv', old_target)

        with patch('utils.scheduled_tasks._attempt_arr_research', return_value=True) as mock_search:
            verify_symlinks()
            mock_search.assert_called_once_with('Gone.Movie.2025', season=None, owner=None)

    def test_auto_search_disabled_when_gap_fill_off_and_legacy_flag_off(self, symlink_env, monkeypatch):
        """Both knobs off = no auto-search (preserves the legacy opt-out)."""
        from utils.scheduled_tasks import verify_symlinks
        monkeypatch.setenv('GAP_FILL_ENABLED', 'false')
        monkeypatch.delenv('SYMLINK_REPAIR_AUTO_SEARCH', raising=False)

        old_target = os.path.join(symlink_env['mount'], 'movies', 'Gone.Movie.2025', 'movie.mkv')
        _make_symlink(symlink_env['completed'], 'movie.mkv', old_target)

        with patch('utils.scheduled_tasks._attempt_arr_research') as mock_search:
            verify_symlinks()
            mock_search.assert_not_called()

    def test_auto_search_triggers_on_delete(self, symlink_env, monkeypatch):
        """With auto-search enabled, arr research is attempted for deleted symlinks."""
        from utils.scheduled_tasks import verify_symlinks
        monkeypatch.setenv('SYMLINK_REPAIR_AUTO_SEARCH', 'true')

        old_target = os.path.join(symlink_env['mount'], 'movies', 'Gone.Movie.2025', 'movie.mkv')
        _make_symlink(symlink_env['completed'], 'movie.mkv', old_target)

        with patch('utils.scheduled_tasks._attempt_arr_research', return_value=True) as mock_search:
            result = verify_symlinks()
            mock_search.assert_called_once_with('Gone.Movie.2025', season=None, owner=None)
            assert 're-searched 1' in result['message']

    def test_auto_search_not_called_when_repaired(self, symlink_env, monkeypatch):
        """When symlink is successfully repaired, no arr search is triggered."""
        from utils.scheduled_tasks import verify_symlinks
        monkeypatch.setenv('SYMLINK_REPAIR_AUTO_SEARCH', 'true')
        mount = symlink_env['mount']

        # Content available under shows/
        file_dir = os.path.join(mount, 'shows', 'MyRelease')
        os.makedirs(file_dir, exist_ok=True)
        with open(os.path.join(file_dir, 'ep.mkv'), 'w') as f:
            f.write('data')

        old_target = os.path.join(mount, 'movies', 'MyRelease', 'ep.mkv')
        _make_symlink(symlink_env['completed'], 'ep.mkv', old_target)

        with patch('utils.scheduled_tasks._attempt_arr_research') as mock_search:
            result = verify_symlinks()
            mock_search.assert_not_called()
            assert 'repaired 1' in result['message']

    def test_cooldown_prevents_duplicate_search(self, symlink_env, monkeypatch):
        """Retrigger cooldown prevents searching the same item twice."""
        from utils.scheduled_tasks import _attempt_arr_research, _retrigger_history

        # Pre-populate cooldown for a radarr movie
        _retrigger_history[('radarr', 42)] = time.time()
        try:
            mock_client = MagicMock()
            mock_client.configured = True
            mock_client.find_movie_in_library.return_value = {'id': 42, 'title': 'Test'}

            with patch('utils.arr_client.RadarrClient', return_value=mock_client):
                result = _attempt_arr_research('Test.Movie.2025.1080p')
                assert result is False
                mock_client.search_movie.assert_not_called()
        finally:
            _retrigger_history.pop(('radarr', 42), None)


# ─── Label-aware consumer tests ─────────────────────────────────────────

class TestVerifySymlinksLabeled:
    """verify_symlinks must also walk labeled completed/ layouts."""

    def test_walks_labeled_completed_dir(self, symlink_env):
        from utils.scheduled_tasks import verify_symlinks
        # Broken symlink under /completed/sonarr/Show/
        sonarr_release = os.path.join(symlink_env['completed'], 'sonarr', 'Show.S01')
        os.makedirs(sonarr_release)
        link = os.path.join(sonarr_release, 'ep.mkv')
        os.symlink(
            os.path.join(symlink_env['mount'], 'shows', 'gone', 'ep.mkv'),
            link,
        )

        result = verify_symlinks()
        assert result['items'] == 1
        assert not os.path.exists(link)


class TestHousekeepingEmptyDirSweep:
    """The empty-dir sweep in housekeeping must handle label subdirs."""

    def test_keeps_empty_label_dirs(self, tmp_dir, monkeypatch):
        from utils.scheduled_tasks import housekeeping
        completed = os.path.join(tmp_dir, 'completed')
        sonarr = os.path.join(completed, 'sonarr')
        release = os.path.join(sonarr, 'Empty.Release')
        os.makedirs(release)

        monkeypatch.setenv('BLACKHOLE_COMPLETED_DIR', completed)
        monkeypatch.setenv('BLACKHOLE_DIR', os.path.join(tmp_dir, 'watch'))
        os.makedirs(os.path.join(tmp_dir, 'watch'))

        housekeeping()

        # Empty release dirs go; the label dir (the arr's Watch Folder) stays
        assert not os.path.exists(release)
        assert os.path.isdir(sonarr)
        # Top-level completed_dir must be preserved
        assert os.path.isdir(completed)

    def test_removes_empty_flat_release_dirs(self, tmp_dir, monkeypatch):
        """Non-label top-level dirs (flat-mode releases) are still swept."""
        from utils.scheduled_tasks import housekeeping
        completed = os.path.join(tmp_dir, 'completed')
        release = os.path.join(completed, 'Empty.Release.2020')
        os.makedirs(release)

        monkeypatch.setenv('BLACKHOLE_COMPLETED_DIR', completed)
        monkeypatch.setenv('BLACKHOLE_DIR', os.path.join(tmp_dir, 'watch'))
        os.makedirs(os.path.join(tmp_dir, 'watch'))

        housekeeping()
        assert not os.path.exists(release)

    def test_preserves_completed_root(self, tmp_dir, monkeypatch):
        """Regression guard: housekeeping must never remove completed_dir itself."""
        from utils.scheduled_tasks import housekeeping
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(completed)

        monkeypatch.setenv('BLACKHOLE_COMPLETED_DIR', completed)
        monkeypatch.setenv('BLACKHOLE_DIR', os.path.join(tmp_dir, 'watch'))
        os.makedirs(os.path.join(tmp_dir, 'watch'))

        housekeeping()
        assert os.path.isdir(completed)


class TestHousekeepingMetadataCleanup:
    """Previously this step was a silent no-op (filtered `.meta.json` while
    RetryMeta writes `.meta`, and scanned watch_dir root while meta files
    live in watch_dir/failed/)."""

    def _setup(self, tmp_dir, monkeypatch):
        watch = os.path.join(tmp_dir, 'watch')
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(os.path.join(watch, 'failed'))
        os.makedirs(completed)
        monkeypatch.setenv('BLACKHOLE_DIR', watch)
        monkeypatch.setenv('BLACKHOLE_COMPLETED_DIR', completed)
        return watch

    def test_removes_stale_meta_in_failed_flat(self, tmp_dir, monkeypatch):
        from utils.scheduled_tasks import housekeeping
        watch = self._setup(tmp_dir, monkeypatch)
        meta = os.path.join(watch, 'failed', 'x.torrent.meta')
        with open(meta, 'w') as f:
            f.write('{}')
        old = time.time() - 8 * 86400
        os.utime(meta, (old, old))

        housekeeping()
        assert not os.path.exists(meta)

    def test_removes_stale_meta_in_failed_labeled(self, tmp_dir, monkeypatch):
        from utils.scheduled_tasks import housekeeping
        watch = self._setup(tmp_dir, monkeypatch)
        label_dir = os.path.join(watch, 'failed', 'sonarr')
        os.makedirs(label_dir)
        meta = os.path.join(label_dir, 'x.torrent.meta')
        with open(meta, 'w') as f:
            f.write('{}')
        old = time.time() - 8 * 86400
        os.utime(meta, (old, old))

        housekeeping()
        assert not os.path.exists(meta)

    def test_preserves_fresh_meta(self, tmp_dir, monkeypatch):
        from utils.scheduled_tasks import housekeeping
        watch = self._setup(tmp_dir, monkeypatch)
        meta = os.path.join(watch, 'failed', 'x.torrent.meta')
        with open(meta, 'w') as f:
            f.write('{}')
        # mtime is fresh → keep

        housekeeping()
        assert os.path.exists(meta)

    def test_removes_stale_torrent_payload_in_failed(self, tmp_dir, monkeypatch):
        """Items in failed/ never auto-retry, so a week-old .torrent/.magnet
        there is permanently abandoned — without sweeping them the payloads
        accumulate indefinitely (only their sidecars would ever be cleaned).
        Matches the .meta sidecar threshold for symmetry."""
        from utils.scheduled_tasks import housekeeping
        watch = self._setup(tmp_dir, monkeypatch)
        torrent = os.path.join(watch, 'failed', 'x.torrent')
        magnet = os.path.join(watch, 'failed', 'y.magnet')
        for path in (torrent, magnet):
            with open(path, 'w') as f:
                f.write('data')
        old = time.time() - 8 * 86400  # 8 days — just past threshold
        for path in (torrent, magnet):
            os.utime(path, (old, old))

        housekeeping()
        assert not os.path.exists(torrent)
        assert not os.path.exists(magnet)


    def test_removes_stale_payload_in_labeled_failed(self, tmp_dir, monkeypatch):
        """Labeled layout: failed/<label>/ must be swept recursively."""
        from utils.scheduled_tasks import housekeeping
        watch = self._setup(tmp_dir, monkeypatch)
        label_dir = os.path.join(watch, 'failed', 'sonarr')
        os.makedirs(label_dir)
        magnet = os.path.join(label_dir, 'stale.magnet')
        with open(magnet, 'w') as f:
            f.write('magnet:?xt=...')
        old = time.time() - 10 * 86400
        os.utime(magnet, (old, old))

        housekeeping()
        assert not os.path.exists(magnet)

    def test_preserves_fresh_payload_in_failed(self, tmp_dir, monkeypatch):
        """A <7d payload in failed/ must survive — we only sweep permanently-
        abandoned items, not items that just landed."""
        from utils.scheduled_tasks import housekeeping
        watch = self._setup(tmp_dir, monkeypatch)
        magnet = os.path.join(watch, 'failed', 'fresh.magnet')
        with open(magnet, 'w') as f:
            f.write('magnet:?xt=...')
        # mtime is now — younger than 7d threshold

        housekeeping()
        assert os.path.exists(magnet)

    def test_preserves_payload_outside_failed(self, tmp_dir, monkeypatch):
        """A stale .magnet in watch_dir root or .alt_pending/ must NOT be
        swept — those are in-flight drops or retries, not abandoned items."""
        from utils.scheduled_tasks import housekeeping
        watch = self._setup(tmp_dir, monkeypatch)
        # Root-level .magnet (Sonarr just dropped it, not yet processed)
        root_magnet = os.path.join(watch, 'incoming.magnet')
        alt_dir = os.path.join(watch, '.alt_pending')
        os.makedirs(alt_dir)
        alt_magnet = os.path.join(alt_dir, 'retrying.magnet')
        for path in (root_magnet, alt_magnet):
            with open(path, 'w') as f:
                f.write('magnet:?xt=...')
            old = time.time() - 100 * 86400  # deliberately ancient
            os.utime(path, (old, old))

        housekeeping()
        assert os.path.exists(root_magnet)
        assert os.path.exists(alt_magnet)

    def test_fresh_sidecar_stale_payload(self, tmp_dir, monkeypatch):
        """The exact production scenario that triggered this fix: a payload
        whose real mtime is ancient (>7d) but whose sidecar has been kept
        fresh by the retry loop's atomic_write rewriting it on every poll.
        Payload must be swept (it's abandoned); sidecar must survive one
        more housekeeping cycle (still under threshold on its own clock)."""
        from utils.scheduled_tasks import housekeeping
        watch = self._setup(tmp_dir, monkeypatch)
        magnet = os.path.join(watch, 'failed', 'old.magnet')
        sidecar = magnet + '.meta'
        with open(magnet, 'w') as f:
            f.write('magnet:?xt=...')
        with open(sidecar, 'w') as f:
            f.write('{"retries": 3, "alt_exhausted": true}')
        # Payload ancient, sidecar fresh
        os.utime(magnet, (time.time() - 20 * 86400, time.time() - 20 * 86400))
        os.utime(sidecar, (time.time() - 86400, time.time() - 86400))  # 1 day old

        housekeeping()
        assert not os.path.exists(magnet)   # swept
        assert os.path.exists(sidecar)      # preserved this cycle

    @pytest.mark.parametrize('last_attempt_age,kept', [(3600, True), (8 * 86400, False)])
    def test_parked_payload_swept_only_after_7_days_unretried(self, tmp_dir, monkeypatch,
                                                      last_attempt_age, kept):
        """A drop parked through a long outage keeps its arr-drop mtime
        (rename preserves it) but is still on the retry schedule — sweeping
        it would silently lose the grab.  Once nothing has retried it for
        7 days it's abandoned like any other."""
        from utils.scheduled_tasks import housekeeping
        watch = self._setup(tmp_dir, monkeypatch)
        magnet = os.path.join(watch, 'failed', 'parked.magnet')
        with open(magnet, 'w') as f:
            f.write('magnet:?xt=...')
        with open(magnet + '.meta', 'w') as f:
            json.dump({'retries': 0, 'parks': 9,
                       'last_attempt': time.time() - last_attempt_age}, f)
        os.utime(magnet, (time.time() - 20 * 86400, time.time() - 20 * 86400))

        housekeeping()
        assert os.path.exists(magnet) is kept

    @pytest.mark.parametrize('sidecar', [
        {'retries': 0, 'alt_exhausted': True},
        {'retries': 3},
        None,          # no sidecar
        'not json',    # corrupt sidecar
    ])
    def test_terminal_payload_swept_despite_recent_attempt(self, tmp_dir, monkeypatch,
                                                           sidecar):
        from utils.scheduled_tasks import housekeeping
        watch = self._setup(tmp_dir, monkeypatch)
        magnet = os.path.join(watch, 'failed', 'done.magnet')
        with open(magnet, 'w') as f:
            f.write('magnet:?xt=...')
        if sidecar is not None:
            with open(magnet + '.meta', 'w') as f:
                if isinstance(sidecar, dict):
                    json.dump(dict(sidecar, last_attempt=time.time() - 3600), f)
                else:
                    f.write(sidecar)
        os.utime(magnet, (time.time() - 20 * 86400, time.time() - 20 * 86400))

        housekeeping()
        assert not os.path.exists(magnet)

    def test_preserves_unknown_file_types_in_failed(self, tmp_dir, monkeypatch):
        """If anything other than .torrent/.magnet/.meta lands in failed/
        (e.g. an accidentally-misplaced user file), housekeeping must not
        sweep it — the operator can inspect and handle it manually."""
        from utils.scheduled_tasks import housekeeping
        watch = self._setup(tmp_dir, monkeypatch)
        unknown = os.path.join(watch, 'failed', 'notes.txt')
        with open(unknown, 'w') as f:
            f.write('note to self')
        old = time.time() - 30 * 86400
        os.utime(unknown, (old, old))

        housekeeping()
        assert os.path.exists(unknown)


class TestHousekeepingZurgLogPrune:
    """Zurg writes daily logs with no retention of its own — housekeeping
    prunes logs older than the retention window, never today's live file."""

    def _setup(self, tmp_dir, monkeypatch):
        from utils import scheduled_tasks
        watch = os.path.join(tmp_dir, 'watch')
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(watch)
        os.makedirs(completed)
        monkeypatch.setenv('BLACKHOLE_DIR', watch)
        monkeypatch.setenv('BLACKHOLE_COMPLETED_DIR', completed)
        rd_logs = os.path.join(tmp_dir, 'zurg_rd_logs')
        os.makedirs(rd_logs)
        missing = os.path.join(tmp_dir, 'zurg_ad_logs')  # never created
        monkeypatch.setattr(scheduled_tasks, '_ZURG_LOG_DIRS',
                            (rd_logs, missing))
        return rd_logs

    @staticmethod
    def _write(path, age_days=0):
        with open(path, 'w') as f:
            f.write('log line\n')
        if age_days:
            old = time.time() - age_days * 86400
            os.utime(path, (old, old))

    def test_removes_old_keeps_fresh(self, tmp_dir, monkeypatch):
        from utils.scheduled_tasks import housekeeping
        logs = self._setup(tmp_dir, monkeypatch)
        old = os.path.join(logs, 'zurg-2026-06-03.log')
        fresh = os.path.join(logs, 'zurg-2026-07-14.log')
        self._write(old, age_days=15)
        self._write(fresh)

        housekeeping()
        assert not os.path.exists(old)
        assert os.path.exists(fresh)

    def test_ignores_non_log_files(self, tmp_dir, monkeypatch):
        from utils.scheduled_tasks import housekeeping
        logs = self._setup(tmp_dir, monkeypatch)
        other = os.path.join(logs, 'notes.txt')
        wrong_prefix = os.path.join(logs, 'debug-2026-06-03.log')
        self._write(other, age_days=30)
        self._write(wrong_prefix, age_days=30)

        housekeeping()
        assert os.path.exists(other)
        assert os.path.exists(wrong_prefix)

    def test_missing_dir_tolerated(self, tmp_dir, monkeypatch):
        """The AD dir doesn't exist on an RD-only deployment — no error,
        and the RD dir is still swept."""
        from utils.scheduled_tasks import housekeeping
        logs = self._setup(tmp_dir, monkeypatch)
        old = os.path.join(logs, 'zurg-2026-06-01.log')
        self._write(old, age_days=20)

        result = housekeeping()
        assert result['status'] == 'success'
        assert not os.path.exists(old)


class TestFastLaneLinks:
    """Links into the TorBox fast lane: never removed while their torrent is
    in it, even if a read fails at that moment; checked like any other once
    it isn't."""

    @pytest.fixture
    def fast(self, symlink_env, tmp_dir, monkeypatch):
        import utils.fast_lane_registry as reg
        monkeypatch.setenv('TORBOX_FAST_LANE', 'true')
        monkeypatch.setattr(reg, 'REGISTRY_PATH', os.path.join(tmp_dir, 'fast_lane.json'))
        reg._reset_for_tests()
        base = os.path.join(tmp_dir, 'mnt_fast')
        mount = os.path.join(tmp_dir, 'fast_mount')
        os.makedirs(mount)
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX_FAST', base)
        monkeypatch.setattr('utils.fast_lane.mount_pair', lambda: (base + '/', mount))
        reg.admit(reg.FastLaneEntry(1, 'Kept (2020)', [reg.FastLaneFile('k.mkv', 1, 1)], 0.0, 0.0))
        yield base
        reg._reset_for_tests()

    def test_registered_fast_lane_link_kept_even_when_unreadable(self, symlink_env, fast):
        from utils.scheduled_tasks import verify_symlinks
        link = _make_symlink(symlink_env['local_movies'], 'k.mkv',
                             os.path.join(fast, 'Kept (2020)', 'k.mkv'))
        verify_symlinks()
        assert os.path.islink(link)

    def test_broken_link_to_a_folder_no_longer_in_the_lane_is_removed(self, symlink_env, fast):
        from utils.scheduled_tasks import verify_symlinks
        link = _make_symlink(symlink_env['local_tv'], 'g.mkv',
                             os.path.join(fast, 'Gone (2019)', 'g.mkv'))
        verify_symlinks()
        assert not os.path.lexists(link)


class TestStrandedFastLaneLinks:
    """With the lane off (or a torrent no longer in it), a fast-lane link is
    repaired to TorBox's copy — never deleted for want of a lane."""

    @pytest.fixture
    def off(self, symlink_env, tmp_dir, monkeypatch):
        monkeypatch.setenv('TORBOX_FAST_LANE', 'false')
        tb = os.path.join(tmp_dir, 'tb_mount')
        os.makedirs(os.path.join(tb, 'Kept.S01'))
        open(os.path.join(tb, 'Kept.S01', 'e.mkv'), 'w').close()
        base = os.path.join(tmp_dir, 'mnt_tb')
        monkeypatch.setenv('BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX', base)
        monkeypatch.setattr('utils.library.LibraryScanner._discover_torbox_mount',
                            staticmethod(lambda: tb))
        return base

    def test_stranded_link_repaired_to_torbox(self, symlink_env, off):
        from utils.scheduled_tasks import verify_symlinks
        link = _make_symlink(symlink_env['local_tv'], 'e.mkv', off + '_fast/Kept.S01/e.mkv')
        verify_symlinks()
        assert os.readlink(link) == off + '/Kept.S01/e.mkv'

    def test_stranded_link_without_a_torbox_copy_is_left_alone(self, symlink_env, off):
        from utils.scheduled_tasks import verify_symlinks
        link = _make_symlink(symlink_env['local_tv'], 'g.mkv', off + '_fast/Gone.S01/g.mkv')
        verify_symlinks()
        assert os.readlink(link) == off + '_fast/Gone.S01/g.mkv'


def test_no_fast_lane_base_never_skips_every_link(symlink_env, monkeypatch):
    """An empty fast-lane base must not turn the check into a no-op ('/'
    prefixes every link)."""
    from utils.scheduled_tasks import verify_symlinks
    monkeypatch.setattr('utils.fast_lane.fast_base', lambda: '')
    link = _make_symlink(symlink_env['completed'], 'ep.mkv',
                         os.path.join(symlink_env['mount'], 'shows', 'gone', 'ep.mkv'))
    verify_symlinks()
    assert not os.path.lexists(link)
