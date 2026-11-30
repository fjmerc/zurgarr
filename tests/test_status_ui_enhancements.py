"""Tests for Status UI enhancements (Plan 11).

Covers: log reader, config viewer, mount history, and restart_service.
"""

import json
import os
import shutil
import time
import pytest
from utils.status_server import (
    MountHistory, read_log_lines, get_sanitized_config,
    _SENSITIVE_PATTERNS, _CONFIG_PREFIXES,
)
from utils.processes import restart_service


# ---------------------------------------------------------------------------
# MountHistory
# ---------------------------------------------------------------------------

class TestMountHistory:

    def test_initial_empty(self):
        mh = MountHistory()
        assert mh.to_dict() == {}

    def test_record_first_entry(self):
        mh = MountHistory()
        mh.record('/data/test', True, True)
        hist = mh.to_dict()
        assert '/data/test' in hist
        assert len(hist['/data/test']) == 1
        entry = hist['/data/test'][0]
        assert entry['mounted'] is True
        assert entry['accessible'] is True
        assert 'timestamp' in entry

    def test_no_duplicate_on_same_state(self):
        """Unchanged state should not create a new entry."""
        mh = MountHistory()
        mh.record('/data/test', True, True)
        mh.record('/data/test', True, True)
        mh.record('/data/test', True, True)
        assert len(mh.to_dict()['/data/test']) == 1

    def test_records_state_change(self):
        """State changes should create new entries."""
        mh = MountHistory()
        mh.record('/data/test', True, True)
        mh.record('/data/test', False, False)
        mh.record('/data/test', True, True)
        assert len(mh.to_dict()['/data/test']) == 3

    def test_records_accessibility_change(self):
        """Mounted but inaccessible should be a distinct state."""
        mh = MountHistory()
        mh.record('/data/test', True, True)
        mh.record('/data/test', True, False)  # Mounted but not accessible
        entries = mh.to_dict()['/data/test']
        assert len(entries) == 2
        assert entries[1]['mounted'] is True
        assert entries[1]['accessible'] is False

    def test_multiple_paths_independent(self):
        """Different mount paths should have independent histories."""
        mh = MountHistory()
        mh.record('/data/rd', True, True)
        mh.record('/data/ad', False, False)
        hist = mh.to_dict()
        assert len(hist['/data/rd']) == 1
        assert len(hist['/data/ad']) == 1
        assert hist['/data/rd'][0]['mounted'] is True
        assert hist['/data/ad'][0]['mounted'] is False

    def test_max_entries_capped(self):
        """History should be capped at max_entries."""
        mh = MountHistory(max_entries=5)
        for i in range(10):
            mh.record('/data/test', i % 2 == 0, True)
        assert len(mh.to_dict()['/data/test']) == 5

    def test_to_dict_returns_lists(self):
        """to_dict should return plain lists, not deques."""
        mh = MountHistory()
        mh.record('/data/test', True, True)
        hist = mh.to_dict()
        assert isinstance(hist['/data/test'], list)

    def test_to_dict_serializable(self):
        """to_dict output should be JSON serializable."""
        mh = MountHistory()
        mh.record('/data/test', True, True)
        mh.record('/data/test', False, False)
        result = json.dumps(mh.to_dict())
        assert isinstance(result, str)


# ---------------------------------------------------------------------------
# Log reader
# ---------------------------------------------------------------------------

class TestReadLogLines:

    def test_empty_dir(self, tmp_dir):
        """Should return empty list when no log files exist."""
        lines = read_log_lines(log_dir=tmp_dir)
        assert lines == []

    def test_reads_last_n_lines(self, tmp_dir):
        """Should return last N lines from log file."""
        log_file = os.path.join(tmp_dir, 'ZURGARR-2026-03-21.log')
        with open(log_file, 'w') as f:
            for i in range(20):
                f.write(f'Mar 21, 2026 10:{i:02d}:00 - INFO - Line {i}\n')
        lines = read_log_lines(lines=5, log_dir=tmp_dir)
        assert len(lines) == 5
        assert 'Line 19' in lines[-1]
        assert 'Line 15' in lines[0]

    def test_level_filter(self, tmp_dir):
        """Should filter by log level."""
        log_file = os.path.join(tmp_dir, 'ZURGARR-2026-03-21.log')
        with open(log_file, 'w') as f:
            f.write('INFO - info line\n')
            f.write('ERROR - error line\n')
            f.write('WARNING - warning line\n')
            f.write('ERROR - another error\n')
        lines = read_log_lines(lines=100, level='ERROR', log_dir=tmp_dir)
        assert len(lines) == 2
        assert all('ERROR' in l for l in lines)

    def test_picks_most_recent_file(self, tmp_dir):
        """Should read from the most recent log file."""
        with open(os.path.join(tmp_dir, 'ZURGARR-2026-03-20.log'), 'w') as f:
            f.write('old log\n')
        with open(os.path.join(tmp_dir, 'ZURGARR-2026-03-21.log'), 'w') as f:
            f.write('new log\n')
        lines = read_log_lines(lines=10, log_dir=tmp_dir)
        assert len(lines) == 1
        assert 'new log' in lines[0]

    def test_prefers_active_file_over_rotation_backup(self, tmp_dir):
        """The active ``ZURGARR-<date>.log`` must win over a rolled-over
        ``ZURGARR-<date>_1.log`` backup.  A plain lexicographic max() picks
        ``_1`` (``_`` > ``.``) and shows stale logs that stop at the last
        rollover — selection must be by mtime, not name."""
        import time as _time
        backup = os.path.join(tmp_dir, 'ZURGARR-2026-03-21_1.log')
        with open(backup, 'w') as f:
            f.write('rolled-over backup line\n')
        # Ensure the active file is strictly newer on disk.
        _time.sleep(0.01)
        active = os.path.join(tmp_dir, 'ZURGARR-2026-03-21.log')
        with open(active, 'w') as f:
            f.write('live active line\n')
        lines = read_log_lines(lines=10, log_dir=tmp_dir)
        assert len(lines) == 1
        assert 'live active line' in lines[0]

    def test_handles_empty_log_file(self, tmp_dir):
        """Should return empty list for empty log file."""
        log_file = os.path.join(tmp_dir, 'ZURGARR-2026-03-21.log')
        open(log_file, 'w').close()
        lines = read_log_lines(log_dir=tmp_dir)
        assert lines == []

    def test_nonexistent_dir(self):
        """Should return empty list for nonexistent directory."""
        lines = read_log_lines(log_dir='/nonexistent/path')
        assert lines == []


# ---------------------------------------------------------------------------
# Config viewer
# ---------------------------------------------------------------------------

from utils.config_reload import restart_pending as _REAL_RESTART_PENDING


class TestGetSanitizedConfig:

    @pytest.fixture(autouse=True)
    def _nothing_pending(self, monkeypatch):
        # restart_pending compares against the import-time boot snapshot
        from utils import config_reload
        monkeypatch.setattr(config_reload, 'restart_pending', lambda *a, **k: [])

    def test_masks_api_keys(self, monkeypatch):
        """API keys should be masked."""
        monkeypatch.setenv('RD_API_KEY', 'abcdefghijklmnop')
        config = get_sanitized_config()
        assert 'RD_API_KEY' in config
        assert 'abcdefghijklmnop' not in config['RD_API_KEY']
        assert '****' in config['RD_API_KEY']

    def test_masks_tokens(self, monkeypatch):
        """Tokens should be masked."""
        monkeypatch.setenv('PLEX_TOKEN', 'my-secret-token-value')
        config = get_sanitized_config()
        assert 'PLEX_TOKEN' in config
        assert 'my-secret-token-value' not in config['PLEX_TOKEN']

    def test_shows_non_sensitive_values(self, monkeypatch):
        """Non-sensitive values should be shown in full."""
        monkeypatch.setenv('ZURG_ENABLED', 'true')
        config = get_sanitized_config()
        assert config.get('ZURG_ENABLED') == 'true'

    def test_excludes_unrelated_vars(self, monkeypatch):
        """Non-Zurgarr env vars should be excluded."""
        monkeypatch.setenv('HOME', '/root')
        monkeypatch.setenv('PATH', '/usr/bin')
        config = get_sanitized_config()
        assert 'HOME' not in config
        assert 'PATH' not in config

    def test_empty_value_shows_not_set(self, monkeypatch):
        """Empty values should show '(not set)'."""
        monkeypatch.setenv('ZURG_ENABLED', '')
        config = get_sanitized_config()
        assert config.get('ZURG_ENABLED') == '(not set)'

    def test_short_sensitive_value_fully_masked(self, monkeypatch):
        """Short sensitive values should be fully masked."""
        monkeypatch.setenv('RD_API_KEY', 'short')
        config = get_sanitized_config()
        assert config['RD_API_KEY'] == '****'

    def test_long_sensitive_shows_partial(self, monkeypatch):
        """Long sensitive values should show first/last 4 chars."""
        monkeypatch.setenv('RD_API_KEY', 'abcdefghijklmnop')
        config = get_sanitized_config()
        val = config['RD_API_KEY']
        assert val.startswith('abcd')
        assert val.endswith('mnop')
        assert '****' in val

    def test_result_json_serializable(self, monkeypatch):
        """Config output should be JSON serializable."""
        monkeypatch.setenv('ZURG_ENABLED', 'true')
        result = json.dumps(get_sanitized_config())
        assert isinstance(result, str)

    def test_config_prefixes_coverage(self):
        """All expected prefixes should be defined."""
        assert 'ZURG' in _CONFIG_PREFIXES
        assert 'PLEX' in _CONFIG_PREFIXES
        assert 'BLACKHOLE' in _CONFIG_PREFIXES
        assert 'NOTIFICATION' in _CONFIG_PREFIXES

    def test_sensitive_patterns_coverage(self):
        """All expected sensitive patterns should be defined."""
        assert 'KEY' in _SENSITIVE_PATTERNS
        assert 'TOKEN' in _SENSITIVE_PATTERNS
        assert 'PASS' in _SENSITIVE_PATTERNS
        assert 'SECRET' in _SENSITIVE_PATTERNS

    def test_notification_url_masked(self, monkeypatch):
        """NOTIFICATION_URL embeds a credential the name-pattern misses."""
        monkeypatch.setenv('NOTIFICATION_URL', 'discord://sekrettoken@webhookid')
        config = get_sanitized_config()
        assert 'sekrettoken' not in config['NOTIFICATION_URL']
        assert '****' in config['NOTIFICATION_URL']
        # partial-mask, not over-masked to a bare '****' (still identifiable)
        assert config['NOTIFICATION_URL'].startswith('disc')

    def test_all_schema_secret_keys_masked(self, monkeypatch):
        """Every schema secret-typed field must be masked, name or not."""
        from utils.settings_api import _SECRET_KEYS
        for key in _SECRET_KEYS:
            monkeypatch.setenv(key, 'plaintextsecretvalue123')
        config = get_sanitized_config()
        for key in _SECRET_KEYS:
            assert 'plaintextsecretvalue123' not in config[key], key
            assert '****' in config[key], key

    def test_embedded_credential_key_consulted(self, monkeypatch):
        """A key in _EMBEDDED_CREDENTIAL_KEYS is masked even with a clean name."""
        import utils.status_server as ss
        # STATUS_UI_* matches a config prefix but the name has no secret token
        monkeypatch.setattr(ss, '_EMBEDDED_CREDENTIAL_KEYS', {'STATUS_UI_FAKECRED'})
        monkeypatch.setenv('STATUS_UI_FAKECRED', 'shouldbemaskedvalue')
        config = ss.get_sanitized_config()
        assert 'shouldbemaskedvalue' not in config['STATUS_UI_FAKECRED']
        assert '****' in config['STATUS_UI_FAKECRED']

    def test_all_schema_keys_present(self):
        """Every schema key must appear in the config dump (anti-drift)."""
        from utils.settings_api import _ALL_KEYS
        config = get_sanitized_config()
        missing = _ALL_KEYS - set(config.keys())
        assert not missing, f"schema keys missing from config dump: {sorted(missing)}"

    def test_formerly_missing_feature_keys_present(self):
        """Feature keys not covered by _CONFIG_PREFIXES still show up."""
        config = get_sanitized_config()
        for key in ('WANTED_TB_RECOVERY_ENABLED',
                    'QUALITY_COMPROMISE_ENABLED',
                    'DEBRID_HEALTH_ENABLED'):
            assert key in config, f"{key} missing from config dump"

    def test_prefix_only_var_still_shows(self, monkeypatch):
        """A prefix-matched var absent from the schema still appears."""
        monkeypatch.setenv('ZURG_INSTANCES_CONFIG', '/config/zurg.yml')
        config = get_sanitized_config()
        assert config.get('ZURG_INSTANCES_CONFIG') == '/config/zurg.yml'

    def test_docker_secret_key_says_so(self, monkeypatch):
        """A key set by Docker secret shows that, not a stale container value."""
        from utils import config_resolve
        monkeypatch.setenv('RD_API_KEY', 'containervalue123456')
        monkeypatch.setattr(config_resolve, '_CURRENT', {
            'RD_API_KEY': config_resolve.Resolved('', 'secret', 'set via Docker secret')})
        config = get_sanitized_config()
        assert config['RD_API_KEY'] == '(set via Docker secret)'

    def test_restart_pending_key_flagged(self, monkeypatch):
        """A changed start-up-only setting is marked as not running yet."""
        from utils import config_reload
        monkeypatch.setenv('RCLONE_VFS_CACHE_MODE', 'full')
        monkeypatch.setattr(config_reload, 'restart_pending',
                            lambda *a, **k: ['RCLONE_VFS_CACHE_MODE'])
        config = get_sanitized_config()
        assert config['RCLONE_VFS_CACHE_MODE'] == 'full (takes effect after a restart)'
        assert not config['ZURG_ENABLED'].endswith('restart)')

    def test_restart_pending_sensitive_key_stays_masked(self, monkeypatch):
        from utils import config_reload
        monkeypatch.setenv('ZURG_PASS', 'plaintextpassword99')
        monkeypatch.setattr(config_reload, 'restart_pending', lambda *a, **k: ['ZURG_PASS'])
        config = get_sanitized_config()
        assert 'plaintextpassword99' not in config['ZURG_PASS']
        assert config['ZURG_PASS'].endswith('(takes effect after a restart)')

    def test_secret_key_restart_pending_flagged(self, monkeypatch):
        """An edited secret file only takes effect after a restart too."""
        from utils import config_reload, config_resolve
        monkeypatch.setattr(config_resolve, '_CURRENT', {
            'RD_API_KEY': config_resolve.Resolved('', 'secret', 'set via Docker secret')})
        monkeypatch.setattr(config_reload, 'restart_pending', lambda *a, **k: ['RD_API_KEY'])
        config = get_sanitized_config()
        assert config['RD_API_KEY'] == '(set via Docker secret) (takes effect after a restart)'

    def test_cleared_restart_pending_key_says_old_value_runs(self, monkeypatch):
        from utils import config_reload
        monkeypatch.delenv('RCLONE_VFS_CACHE_MODE', raising=False)
        monkeypatch.setattr(config_reload, 'restart_pending',
                            lambda *a, **k: ['RCLONE_VFS_CACHE_MODE'])
        config = get_sanitized_config()
        assert config['RCLONE_VFS_CACHE_MODE'] == '(not set; the old value runs until a restart)'

    def test_restart_pending_key_outside_table_still_listed(self, monkeypatch):
        from utils import config_reload
        monkeypatch.delenv('ZZ_PENDING_ONLY', raising=False)
        monkeypatch.setattr(config_reload, 'restart_pending', lambda *a, **k: ['ZZ_PENDING_ONLY'])
        config = get_sanitized_config()
        assert config['ZZ_PENDING_ONLY'] == '(not set; the old value runs until a restart)'

    def test_real_restart_pending_marks_changed_rclone_setting(self, monkeypatch, snapshot_boot):
        """End to end with the real restart_pending, not a stub."""
        from utils import config_reload
        monkeypatch.setattr(config_reload, 'restart_pending', _REAL_RESTART_PENDING)
        monkeypatch.setenv('ZURG_ENABLED', 'true')
        monkeypatch.setenv('RD_API_KEY', 'abcdefghijklmnop')
        monkeypatch.setenv('RCLONE_VFS_CACHE_MODE', 'writes')
        snapshot_boot()
        assert get_sanitized_config()['RCLONE_VFS_CACHE_MODE'] == 'writes'
        monkeypatch.setenv('RCLONE_VFS_CACHE_MODE', 'full')
        config = get_sanitized_config()
        assert config['RCLONE_VFS_CACHE_MODE'] == 'full (takes effect after a restart)'
        assert config['ZURG_ENABLED'] == 'true'

    def test_password_fully_masked(self, monkeypatch):
        """A user-chosen password shows no characters at all."""
        monkeypatch.setenv('ZURG_PASS', 'hunter2hunter')
        monkeypatch.setenv('TORBOX_WEBDAV_PASS', 'abcdefghijklmnop')
        monkeypatch.setenv('STATUS_UI_AUTH', 'admin:longpassword')
        config = get_sanitized_config()
        assert config['ZURG_PASS'] == '****'
        assert config['STATUS_UI_AUTH'] == '****'
        assert config['TORBOX_WEBDAV_PASS'] == '****'

    def test_partly_live_key_names_zurg_rclone(self, monkeypatch):
        """zurgarr uses a new Plex token at once; only Zurg's hook waits."""
        from utils import config_reload
        monkeypatch.setenv('PLEX_ADDRESS', 'http://plex:32400')
        monkeypatch.delenv('PLEX_MOUNT_DIR', raising=False)
        monkeypatch.setattr(config_reload, 'restart_pending',
                            lambda *a, **k: ['PLEX_ADDRESS', 'PLEX_MOUNT_DIR'])
        config = get_sanitized_config()
        assert config['PLEX_ADDRESS'] == 'http://plex:32400 (Zurg/rclone use it after a restart)'
        assert config['PLEX_MOUNT_DIR'] == '(not set; Zurg/rclone keep the old value until a restart)'

    def test_restart_pending_failure_still_returns_config(self, monkeypatch):
        from utils import config_reload

        def boom(*a, **k):
            raise RuntimeError('x')
        monkeypatch.setattr(config_reload, 'restart_pending', boom)
        monkeypatch.setenv('ZURG_ENABLED', 'true')
        assert get_sanitized_config()['ZURG_ENABLED'] == 'true'


# ---------------------------------------------------------------------------
# localStorage keys (post-Phase-6)
# ---------------------------------------------------------------------------

class TestLocalStorageKeys:
    """Plan 35 Phase 6 removed the pd_zurg→zurgarr localStorage migration
    helper. The theme and log-wrap scripts now read/write ``zurgarr_*``
    keys directly via plain ``localStorage.getItem/setItem``. These tests
    lock down that the legacy prefix is gone and the new keys are present
    on every surface.
    """

    def test_base_head_uses_zurgarr_theme_key(self):
        from utils.ui_common import get_base_head
        html = get_base_head('Test')
        assert "getItem('zurgarr_theme')" in html

    def test_base_head_has_no_legacy_prefix(self):
        from utils.ui_common import get_base_head
        html = get_base_head('Test')
        assert 'pd_zurg_' not in html
        assert '_zurgarrLS' not in html

    def test_theme_init_preserves_fouc_contract(self):
        from utils.ui_common import THEME_INIT_SCRIPT
        assert "getItem('zurgarr_theme')" in THEME_INIT_SCRIPT
        assert "setAttribute('data-theme'" in THEME_INIT_SCRIPT

    def test_theme_toggle_writes_zurgarr_key(self):
        from utils.ui_common import THEME_TOGGLE_JS
        assert "setItem('zurgarr_theme'" in THEME_TOGGLE_JS
        assert 'pd_zurg_' not in THEME_TOGGLE_JS

    def test_system_page_log_wrap_uses_zurgarr_key(self):
        from utils.system_page import get_system_html
        html = get_system_html()
        assert "getItem('zurgarr_log_wrap')" in html
        assert "setItem('zurgarr_log_wrap'" in html
        assert 'pd_zurg_' not in html

    def test_settings_setup_fallback_uses_zurgarr_key(self):
        """The auth-not-configured settings page is a self-contained HTML
        string that reads the theme key directly (no shared helper)."""
        from utils.status_server import _SETTINGS_SETUP_HTML
        assert "getItem('zurgarr_theme')" in _SETTINGS_SETUP_HTML
        assert "setAttribute('data-theme'" in _SETTINGS_SETUP_HTML
        assert 'pd_zurg_' not in _SETTINGS_SETUP_HTML


# ---------------------------------------------------------------------------
# restart_service
# ---------------------------------------------------------------------------

class TestRestartService:

    def test_nonexistent_service_returns_false(self):
        """Restarting unknown service should return False."""
        result = restart_service('nonexistent_service')
        assert result is False

    def test_case_insensitive_match(self):
        """Service name matching should be case-insensitive."""
        # With no processes registered, all return False
        # but we verify it doesn't crash with different cases
        assert restart_service('ZURG') is False
        assert restart_service('zurg') is False
        assert restart_service('Zurg') is False

    @staticmethod
    def _fake_entry(name, key_type, restarted):
        class FakeHandler:
            process = None
            subprocess_logger = None
            _restart_count = 3
            _first_restart_time = 123.0

            def restart_process(self):
                restarted.append((name, key_type))
        return {'process_name': name, 'key_type': key_type,
                'handler': FakeHandler()}

    def test_no_key_type_restarts_every_instance(self, monkeypatch):
        """The UI's 'restart rclone' must reach BOTH mounts — key_type=None
        restarts every registered instance of the name, not just the
        first-registered one."""
        import utils.processes as processes
        restarted = []
        monkeypatch.setattr(processes, '_process_registry', [
            self._fake_entry('rclone', 'zurgarr', restarted),
            self._fake_entry('rclone', 'torbox', restarted),
            self._fake_entry('Zurg', 'zurgarr', restarted),
        ])
        assert restart_service('rclone') is True
        assert restarted == [('rclone', 'zurgarr'), ('rclone', 'torbox')]

    def test_key_type_filter_restarts_only_matching_instance(self, monkeypatch):
        import utils.processes as processes
        restarted = []
        monkeypatch.setattr(processes, '_process_registry', [
            self._fake_entry('rclone', 'zurgarr', restarted),
            self._fake_entry('rclone', 'torbox', restarted),
        ])
        assert restart_service('rclone', key_type='torbox') is True
        assert restarted == [('rclone', 'torbox')]
        assert restart_service('rclone', key_type='nosuchmount') is False


# ---------------------------------------------------------------------------
# StatusHandler — client-disconnect swallowing
# ---------------------------------------------------------------------------

class TestStatusHandlerClientDisconnect:
    """The handler must swallow BrokenPipeError/ConnectionResetError so a
    client that closes mid-response doesn't spam multi-line tracebacks
    into zurgarr's logs.  Other exceptions must still propagate (those
    are real bugs the operator wants surfaced).

    Regression for live-observed log spam: traefik / watchtower /
    browser-closed-tab clients disconnect mid-response on the polling
    endpoints, and socketserver's default ``handle_error`` prints a
    ~10-line traceback per disconnect.
    """

    def _make_handler(self):
        """Construct a bare StatusHandler instance without driving
        BaseHTTPRequestHandler.__init__ (which expects a live socket)."""
        from utils.status_server import StatusHandler
        h = StatusHandler.__new__(StatusHandler)
        h.client_address = ('127.0.0.1', 9999)
        return h

    def test_broken_pipe_swallowed(self, monkeypatch):
        from utils import status_server as ss
        h = self._make_handler()
        def boom(self):
            raise BrokenPipeError("client gone")
        monkeypatch.setattr(
            ss.http.server.BaseHTTPRequestHandler, 'handle_one_request', boom,
        )
        h.handle_one_request()  # must NOT raise

    def test_connection_reset_swallowed(self, monkeypatch):
        from utils import status_server as ss
        h = self._make_handler()
        def boom(self):
            raise ConnectionResetError("RST")
        monkeypatch.setattr(
            ss.http.server.BaseHTTPRequestHandler, 'handle_one_request', boom,
        )
        h.handle_one_request()  # must NOT raise

    def test_other_exceptions_still_raise(self, monkeypatch):
        """Real bugs must NOT be silently swallowed."""
        from utils import status_server as ss
        h = self._make_handler()
        def boom(self):
            raise ValueError("real bug")
        monkeypatch.setattr(
            ss.http.server.BaseHTTPRequestHandler, 'handle_one_request', boom,
        )
        with pytest.raises(ValueError, match="real bug"):
            h.handle_one_request()

    def test_normal_request_passes_through(self, monkeypatch):
        """No exception → no interference."""
        from utils import status_server as ss
        h = self._make_handler()
        called = []
        monkeypatch.setattr(
            ss.http.server.BaseHTTPRequestHandler, 'handle_one_request',
            lambda self: called.append(True),
        )
        h.handle_one_request()
        assert called == [True]


class TestSystemPageTasks:
    @pytest.mark.skipif(shutil.which('node') is None, reason='node not installed')
    def test_system_page_tasks_sorted_by_name(self):
        """The task table lists tasks alphabetically, so rows (and their Run
        buttons) stay put while the table refreshes."""
        import re, subprocess
        from utils.system_page import get_system_html
        html = get_system_html()
        fn = re.search(r'function sortTasks\(tasks\)\{.*?\n\}', html, re.S).group(0)
        js = (fn + ';process.stdout.write(sortTasks([{name:"verify_symlinks"},'
              '{name:"audit_download_routing"},{name:"mount_liveness"}])'
              '.map(function(t){return t.name}).join(","))')
        out = subprocess.run(['node', '-e', js], capture_output=True,
                             text=True, check=True).stdout
        assert out == 'audit_download_routing,mount_liveness,verify_symlinks'
        assert 'sortTasks(tasks).forEach' in html
