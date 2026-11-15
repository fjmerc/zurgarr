"""Tests for blackhole watch folder logic."""

import json
import os
import threading
from unittest.mock import MagicMock
import time
import pytest
from utils.blackhole import (
    RetryMeta, BlackholeWatcher, RETRY_SCHEDULE, MAX_RETRIES,
    MEDIA_EXTENSIONS, MOUNT_CATEGORIES, parse_release_name,
    _is_multi_season_pack, _extract_file_season, _build_season_release_name,
    _enrich_for_history,
    _is_valid_label, iter_release_dirs,
    _is_rate_limit_response, _check_rate_limit, _mark_rate_limited,
    _rate_limit_until,
    _check_torbox_cooldown, _tb_cooldown_cache,
    _is_resolving_video, _dir_has_video, _local_episodes,
    _coalesced_root_refresh, _ROOT_REFRESH_COALESCE_S,
)


class TestRetryMeta:

    def test_read_nonexistent(self, tmp_dir):
        """Reading meta for file without sidecar should return (0, 0)."""
        path = os.path.join(tmp_dir, 'test.torrent')
        retries, last = RetryMeta.read(path)
        assert retries == 0
        assert last == 0

    def test_write_and_read(self, tmp_dir):
        """Should persist retry count and timestamp."""
        path = os.path.join(tmp_dir, 'test.torrent')
        before = time.time()
        RetryMeta.write(path, 3)
        retries, last = RetryMeta.read(path)
        assert retries == 3
        assert last >= before

    def test_incremental_writes(self, tmp_dir):
        """Each write should update the retry count."""
        path = os.path.join(tmp_dir, 'test.torrent')
        for i in range(1, 4):
            RetryMeta.write(path, i)
            retries, _ = RetryMeta.read(path)
            assert retries == i

    def test_remove(self, tmp_dir):
        """Should clean up sidecar meta file."""
        path = os.path.join(tmp_dir, 'test.torrent')
        RetryMeta.write(path, 1)
        assert os.path.exists(path + '.meta')
        RetryMeta.remove(path)
        assert not os.path.exists(path + '.meta')

    def test_remove_nonexistent(self, tmp_dir):
        """Removing meta for file without sidecar should not raise."""
        path = os.path.join(tmp_dir, 'test.torrent')
        RetryMeta.remove(path)  # Should not raise

    def test_corrupt_meta_returns_defaults(self, tmp_dir):
        """Corrupt meta file should return defaults instead of crashing."""
        path = os.path.join(tmp_dir, 'test.torrent')
        meta = path + '.meta'
        with open(meta, 'w') as f:
            f.write('not json')
        retries, last = RetryMeta.read(path)
        assert retries == 0
        assert last == 0

    def test_meta_path(self, tmp_dir):
        """Meta path should be original path + .meta suffix."""
        path = os.path.join(tmp_dir, 'movie.torrent')
        assert RetryMeta.meta_path(path) == path + '.meta'

    def test_write_preserves_other_fields(self, tmp_dir):
        """write() must not wipe unrelated keys like alt_exhausted or tier_state.

        Without this guarantee, the first retry after tier_state is
        seeded would silently reset the compromise state machine —
        the dwell timer would be lost and I3 (dwell before compromise)
        would never actually gate.
        """
        path = os.path.join(tmp_dir, 'test.torrent')
        meta = path + '.meta'
        # Hand-craft a sidecar with extra fields (simulates alt-exhausted
        # path writing raw JSON, as the existing code does).
        with open(meta, 'w') as f:
            json.dump({
                'retries': 1,
                'last_attempt': 100.0,
                'alt_exhausted': True,
                'custom_future_field': 'keep-me',
            }, f)
        RetryMeta.write(path, 2)
        with open(meta, 'r') as f:
            data = json.load(f)
        assert data['retries'] == 2  # bumped
        assert data['last_attempt'] > 100.0  # refreshed
        assert data['alt_exhausted'] is True  # preserved
        assert data['custom_future_field'] == 'keep-me'  # preserved


class TestRetryMetaTierStateV2:
    """Plan 33 Phase 2 — tier_state schema on RetryMeta."""

    def test_arr_url_hash_stable_and_short(self):
        h = RetryMeta.arr_url_hash('http://sonarr:8989')
        assert len(h) == 6
        assert all(c in '0123456789abcdef' for c in h)
        # Deterministic — same input yields the same hash
        assert RetryMeta.arr_url_hash('http://sonarr:8989') == h

    def test_arr_url_hash_differentiates_instances(self):
        # Isolation for sonarr-4k vs sonarr-hd (per plan 33's per-arr keying)
        a = RetryMeta.arr_url_hash('http://sonarr-4k:8989')
        b = RetryMeta.arr_url_hash('http://sonarr-hd:8989')
        assert a != b

    def test_arr_url_hash_empty_url_returns_empty(self):
        assert RetryMeta.arr_url_hash('') == ''
        assert RetryMeta.arr_url_hash(None) == ''

    def test_read_tier_state_returns_none_for_legacy_file(self, tmp_dir):
        """Legacy v1 sidecar (no tier_state) must load as None, not raise.

        Backward compat is the load-bearing promise of the v2 schema —
        a user upgrading Zurgarr mid-retry must not lose retry state
        or crash the blackhole on the first legacy sidecar it reads.
        """
        path = os.path.join(tmp_dir, 'legacy.torrent')
        meta = path + '.meta'
        with open(meta, 'w') as f:
            json.dump({'retries': 2, 'last_attempt': 100.0}, f)
        assert RetryMeta.read_tier_state(path) is None
        # And the legacy retries/last_attempt readers still work
        retries, last = RetryMeta.read(path)
        assert retries == 2
        assert last == 100.0

    def test_read_tier_state_returns_none_for_missing_file(self, tmp_dir):
        path = os.path.join(tmp_dir, 'missing.torrent')
        assert RetryMeta.read_tier_state(path) is None

    def test_init_tier_state_seeds_fresh_file(self, tmp_dir):
        """Fresh init creates a v1 tier_state with current_tier_index=0
        and first_attempted_at=now.  These two fields are load-bearing
        for the dwell check (I3: dwell measured from first attempt)."""
        path = os.path.join(tmp_dir, 'show.torrent')
        now = 1_700_000_000.0
        ts = RetryMeta.init_tier_state(
            path, 'sonarr', 'http://sonarr:8989',
            profile_id=4, tier_order=['2160p', '1080p', '720p'], now=now,
        )
        assert ts['schema_version'] == RetryMeta.TIER_STATE_SCHEMA_VERSION
        assert ts['arr_service'] == 'sonarr'
        assert len(ts['arr_url_hash']) == 6
        assert ts['profile_id'] == 4
        assert ts['tier_order'] == ['2160p', '1080p', '720p']
        assert ts['current_tier_index'] == 0
        assert ts['first_attempted_at'] == now
        assert ts['tier_attempts'] == []
        assert ts['compromise_fired_at'] is None
        assert ts['season_pack_attempted'] is False
        # Round-trip
        loaded = RetryMeta.read_tier_state(path)
        assert loaded == ts

    def test_init_tier_state_is_idempotent(self, tmp_dir):
        """Re-init must NOT reset first_attempted_at — that would let a
        user-initiated retry game the dwell clock (I3)."""
        path = os.path.join(tmp_dir, 'show.torrent')
        t1 = 1_700_000_000.0
        t2 = t1 + 86400  # one day later
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=t1,
        )
        second = RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=t2,
        )
        assert second['first_attempted_at'] == t1

    def test_init_tier_state_preserves_legacy_fields(self, tmp_dir):
        """Seeding tier_state on a sidecar that already carries
        retries/alt_exhausted must keep those top-level fields intact."""
        path = os.path.join(tmp_dir, 'show.torrent')
        meta = path + '.meta'
        with open(meta, 'w') as f:
            json.dump({'retries': 1, 'last_attempt': 100.0, 'alt_exhausted': True}, f)
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p'], now=200.0,
        )
        with open(meta, 'r') as f:
            data = json.load(f)
        assert data['retries'] == 1
        assert data['alt_exhausted'] is True
        assert data['tier_state']['profile_id'] == 4

    def test_record_tier_attempt_creates_entry(self, tmp_dir):
        path = os.path.join(tmp_dir, 'show.torrent')
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=100.0,
        )
        assert RetryMeta.record_tier_attempt(
            path, tier_index=0, cached_hits=0, uncached_hits=5,
            outcome='no_cached_alts_exhausted', now=150.0,
        ) is True
        ts = RetryMeta.read_tier_state(path)
        assert len(ts['tier_attempts']) == 1
        entry = ts['tier_attempts'][0]
        assert entry['tier'] == '2160p'
        assert entry['tier_index'] == 0
        assert entry['first_tried_at'] == 150.0
        assert entry['last_tried_at'] == 150.0
        assert entry['attempts'] == 1
        assert entry['cached_hits_found'] == 0
        assert entry['uncached_hits_found'] == 5
        assert entry['outcome'] == 'no_cached_alts_exhausted'

    def test_record_tier_attempt_updates_existing_entry(self, tmp_dir):
        path = os.path.join(tmp_dir, 'show.torrent')
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=100.0,
        )
        RetryMeta.record_tier_attempt(path, 0, 0, 3, 'waiting', now=150.0)
        RetryMeta.record_tier_attempt(path, 0, 0, 5, 'no_cached_alts_exhausted', now=200.0)
        ts = RetryMeta.read_tier_state(path)
        assert len(ts['tier_attempts']) == 1  # upserted, not appended
        entry = ts['tier_attempts'][0]
        assert entry['first_tried_at'] == 150.0  # preserved
        assert entry['last_tried_at'] == 200.0  # refreshed
        assert entry['attempts'] == 2  # incremented
        assert entry['uncached_hits_found'] == 5  # latest value
        assert entry['outcome'] == 'no_cached_alts_exhausted'

    def test_record_tier_attempt_without_tier_state_returns_false(self, tmp_dir):
        """Guard: caller must seed tier_state first; recording without it
        is a programming error we refuse rather than silently create an
        orphan tier_attempts list."""
        path = os.path.join(tmp_dir, 'show.torrent')
        assert RetryMeta.record_tier_attempt(
            path, 0, 0, 0, 'test',
        ) is False

    def test_record_tier_attempt_rejects_bool_index(self, tmp_dir):
        """bool is-a int in Python — record_tier_attempt(True, ...) would
        otherwise alias to tier_index=1 and corrupt tier attribution."""
        path = os.path.join(tmp_dir, 'show.torrent')
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=100.0,
        )
        assert RetryMeta.record_tier_attempt(path, True, 0, 0, 'x') is False
        assert RetryMeta.record_tier_attempt(path, False, 0, 0, 'x') is False

    def test_advance_tier_monotonic_downward_only(self, tmp_dir):
        """I2 — current_tier_index never decrements and never stays."""
        path = os.path.join(tmp_dir, 'show.torrent')
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p', '720p'], now=100.0,
        )
        assert RetryMeta.advance_tier(path, 1, 'dwell_elapsed', now=200.0) is True
        # Can't stay
        assert RetryMeta.advance_tier(path, 1, 'x') is False
        # Can't go back
        assert RetryMeta.advance_tier(path, 0, 'x') is False
        # Can go further down
        assert RetryMeta.advance_tier(path, 2, 'still_no_cached', now=300.0) is True
        ts = RetryMeta.read_tier_state(path)
        assert ts['current_tier_index'] == 2
        # compromise_fired_at set ONLY on first advance (not refreshed
        # on subsequent advances — the history value is the original
        # compromise moment, not the last tier change).
        assert ts['compromise_fired_at'] == 200.0
        assert ts['last_advance_reason'] == 'still_no_cached'

    def test_advance_tier_out_of_range_refused(self, tmp_dir):
        """I1 — never advance outside the profile's tier list."""
        path = os.path.join(tmp_dir, 'show.torrent')
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=100.0,
        )
        # tier_order has 2 entries (indices 0, 1); index 2 is out of range
        assert RetryMeta.advance_tier(path, 2, 'x') is False
        ts = RetryMeta.read_tier_state(path)
        assert ts['current_tier_index'] == 0  # unchanged

    def test_advance_tier_rejects_bool_index(self, tmp_dir):
        """bool-as-int guard: True would otherwise advance from 0 to 1."""
        path = os.path.join(tmp_dir, 'show.torrent')
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=100.0,
        )
        assert RetryMeta.advance_tier(path, True, 'x') is False
        ts = RetryMeta.read_tier_state(path)
        assert ts['current_tier_index'] == 0

    def test_advance_tier_without_state_returns_false(self, tmp_dir):
        path = os.path.join(tmp_dir, 'show.torrent')
        assert RetryMeta.advance_tier(path, 1, 'x') is False

    def test_mark_season_pack_attempted_flips_flag(self, tmp_dir):
        path = os.path.join(tmp_dir, 'show.torrent')
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=100.0,
        )
        assert RetryMeta.mark_season_pack_attempted(path) is True
        ts = RetryMeta.read_tier_state(path)
        assert ts['season_pack_attempted'] is True

    def test_mark_season_pack_attempted_without_state_returns_false(self, tmp_dir):
        path = os.path.join(tmp_dir, 'show.torrent')
        assert RetryMeta.mark_season_pack_attempted(path) is False

    def test_tier_state_survives_retry_count_bump(self, tmp_dir):
        """Regression: the load-bearing behavior of the write() change.
        Seeding tier_state, then bumping retries via RetryMeta.write(),
        must leave the tier_state intact."""
        path = os.path.join(tmp_dir, 'show.torrent')
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=100.0,
        )
        RetryMeta.write(path, 2)
        ts = RetryMeta.read_tier_state(path)
        assert ts is not None
        assert ts['profile_id'] == 4
        retries, _ = RetryMeta.read(path)
        assert retries == 2

    def test_per_arr_url_hash_keying_isolates_state(self, tmp_dir):
        """Two arr instances, same filename, separate sidecars
        (filenames already differ by directory in practice — this test
        asserts that the URL hash in tier_state is the disambiguator
        for the compromise engine, not the filename)."""
        path_a = os.path.join(tmp_dir, 'sonarr-4k', 'show.torrent')
        path_b = os.path.join(tmp_dir, 'sonarr-hd', 'show.torrent')
        os.makedirs(os.path.dirname(path_a))
        os.makedirs(os.path.dirname(path_b))
        RetryMeta.init_tier_state(
            path_a, 'sonarr', 'http://sonarr-4k:8989', 4, ['2160p'], now=100.0,
        )
        RetryMeta.init_tier_state(
            path_b, 'sonarr', 'http://sonarr-hd:8989', 2, ['1080p', '720p'], now=200.0,
        )
        ts_a = RetryMeta.read_tier_state(path_a)
        ts_b = RetryMeta.read_tier_state(path_b)
        assert ts_a['arr_url_hash'] != ts_b['arr_url_hash']
        assert ts_a['tier_order'] == ['2160p']
        assert ts_b['tier_order'] == ['1080p', '720p']
        assert ts_a['profile_id'] == 4
        assert ts_b['profile_id'] == 2

    def test_mark_alt_exhausted_preserves_tier_state(self, tmp_dir):
        """Regression: the old raw writers wiped tier_state; the new helper
        must preserve it.  This is the load-bearing fix that prevents
        alt-exhaustion from silently resetting the dwell timer."""
        path = os.path.join(tmp_dir, 'show.torrent')
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=100.0,
        )
        RetryMeta.record_tier_attempt(
            path, 0, cached_hits=0, uncached_hits=5,
            outcome='no_cached_alts_exhausted', now=150.0,
        )
        assert RetryMeta.mark_alt_exhausted(path) is True
        # Top-level fields set
        assert RetryMeta.is_alt_exhausted(path) is True
        retries, _ = RetryMeta.read(path)
        assert retries == 1
        # tier_state still intact — first_attempted_at unchanged,
        # tier_attempts history survived
        ts = RetryMeta.read_tier_state(path)
        assert ts is not None
        assert ts['first_attempted_at'] == 100.0
        assert len(ts['tier_attempts']) == 1
        assert ts['tier_attempts'][0]['uncached_hits_found'] == 5

    def test_is_alt_exhausted_default_false(self, tmp_dir):
        path = os.path.join(tmp_dir, 'fresh.torrent')
        assert RetryMeta.is_alt_exhausted(path) is False

    def test_read_tier_state_rejects_future_schema_version(self, tmp_dir):
        """Forward-compat guard: a downgrade to this reader must not act
        on a sidecar written by a newer schema version."""
        path = os.path.join(tmp_dir, 'show.torrent')
        meta = path + '.meta'
        future = {
            'tier_state': {
                'schema_version': RetryMeta.TIER_STATE_SCHEMA_VERSION + 1,
                'tier_order': ['2160p'],
                'current_tier_index': 0,
                'first_attempted_at': 100.0,
                'tier_attempts': [],
            }
        }
        with open(meta, 'w') as f:
            json.dump(future, f)
        assert RetryMeta.read_tier_state(path) is None

    def test_read_tier_state_rejects_pre_fix_v1_schema(self, tmp_dir):
        """Backward-compat guard: v1 sidecars seeded under the inverted-
        tier_order bug must be invalidated so ``init_tier_state`` re-seeds
        with the corrected preferred-first order on the next retry pass.
        The stored ``tier_order`` in a v1 sidecar could have ``tier_order[0]``
        as the LOWEST-quality tier; trusting it would send compromise
        upward in quality."""
        path = os.path.join(tmp_dir, 'show.torrent')
        meta = path + '.meta'
        # Perfectly valid v1 shape — only the version number makes it stale.
        # Note the ascending tier_order that pre-fix get_tier_order would
        # have produced (buggy output shape).
        stale = {
            'tier_state': {
                'schema_version': 1,
                'arr_service': 'sonarr',
                'arr_url_hash': 'a9f2c4',
                'profile_id': 4,
                'tier_order': ['480p', '720p', '1080p'],  # buggy ascending
                'current_tier_index': 0,
                'first_attempted_at': 100.0,
                'tier_attempts': [],
                'compromise_fired_at': None,
                'last_advance_reason': None,
                'season_pack_attempted': False,
            }
        }
        with open(meta, 'w') as f:
            json.dump(stale, f)
        assert RetryMeta.read_tier_state(path) is None
        # And a subsequent init_tier_state call seeds fresh with the new
        # (correct) order, resetting the dwell clock to the new ``now``.
        fresh = RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4,
            ['1080p', '720p', '480p'], now=500.0,
        )
        assert fresh['schema_version'] == RetryMeta.TIER_STATE_SCHEMA_VERSION
        assert fresh['tier_order'] == ['1080p', '720p', '480p']
        assert fresh['first_attempted_at'] == 500.0

    def test_read_tier_state_rejects_malformed_tier_order(self, tmp_dir):
        """A sidecar with tier_order=dict (hand-edit / corruption) must
        degrade to None rather than crash downstream subscripting."""
        path = os.path.join(tmp_dir, 'show.torrent')
        meta = path + '.meta'
        with open(meta, 'w') as f:
            json.dump({
                'tier_state': {
                    'schema_version': RetryMeta.TIER_STATE_SCHEMA_VERSION,
                    'tier_order': {'not': 'a list'},
                    'current_tier_index': 0,
                    'first_attempted_at': 100.0,
                    'tier_attempts': [],
                }
            }, f)
        assert RetryMeta.read_tier_state(path) is None

    def test_read_tier_state_rejects_negative_current_index(self, tmp_dir):
        """Malformed current_tier_index must fail validation."""
        path = os.path.join(tmp_dir, 'show.torrent')
        meta = path + '.meta'
        with open(meta, 'w') as f:
            json.dump({
                'tier_state': {
                    'schema_version': RetryMeta.TIER_STATE_SCHEMA_VERSION,
                    'tier_order': ['2160p'],
                    'current_tier_index': -1,
                    'first_attempted_at': 100.0,
                    'tier_attempts': [],
                }
            }, f)
        assert RetryMeta.read_tier_state(path) is None

    def test_init_tier_state_reseeds_malformed_existing(self, tmp_dir):
        """A malformed pre-existing tier_state is replaced — not silently
        trusted — so future runs have a well-formed baseline."""
        path = os.path.join(tmp_dir, 'show.torrent')
        meta = path + '.meta'
        with open(meta, 'w') as f:
            json.dump({
                'tier_state': {
                    'schema_version': RetryMeta.TIER_STATE_SCHEMA_VERSION,
                    'tier_order': 'bogus',
                }
            }, f)
        ts = RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=300.0,
        )
        assert ts['first_attempted_at'] == 300.0
        assert ts['tier_order'] == ['2160p', '1080p']

    def test_record_tier_attempt_out_of_range_refused(self, tmp_dir):
        """I1 — record_tier_attempt refuses indices outside tier_order so
        a future caller race can't stuff tier=None into the history."""
        path = os.path.join(tmp_dir, 'show.torrent')
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=100.0,
        )
        assert RetryMeta.record_tier_attempt(path, 2, 0, 0, 'x') is False
        assert RetryMeta.record_tier_attempt(path, 99, 0, 0, 'x') is False
        ts = RetryMeta.read_tier_state(path)
        assert ts['tier_attempts'] == []

    def test_save_raw_catches_type_error(self, tmp_dir, monkeypatch):
        """A non-serializable value in tier_state must not crash the
        watcher — catches TypeError alongside I/O errors."""
        path = os.path.join(tmp_dir, 'show.torrent')
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=100.0,
        )
        # Inject a non-serializable object via monkeypatched _save_raw call
        # path: pass an un-JSONable set() as the outcome string.
        class Unserializable:
            pass

        # advance_tier goes through _save_raw; stuff a bad advance_reason
        # via a mock that short-circuits the public API.  Easier: call
        # _save_raw directly with a broken payload.
        bad = {'tier_state': {'outcome': Unserializable()}}
        assert RetryMeta._save_raw(path, bad) is False
        # Original sidecar unchanged
        ts = RetryMeta.read_tier_state(path)
        assert ts is not None
        assert ts['first_attempted_at'] == 100.0

    def test_atomic_write_leaves_old_file_intact_on_failure(self, tmp_dir, monkeypatch):
        """Simulated crash during write must leave the prior sidecar
        readable rather than corrupting it — the entire reason for
        routing tier_state through utils.file_utils.atomic_write.

        We patch json.dump to raise mid-flight; atomic_write should
        delete the temp file without replacing the target.
        """
        path = os.path.join(tmp_dir, 'show.torrent')
        # Seed a valid sidecar first
        RetryMeta.init_tier_state(
            path, 'sonarr', 'http://s:8989', 4, ['2160p', '1080p'], now=100.0,
        )
        before = RetryMeta.read_tier_state(path)
        assert before is not None

        # Simulate a crash during the next save
        import utils.blackhole as bh
        real_dump = bh.json.dump

        def exploding_dump(obj, fp, *a, **kw):
            fp.write('{"partial": tr')  # write a torn prefix
            raise OSError('simulated disk failure')

        monkeypatch.setattr(bh.json, 'dump', exploding_dump)
        # advance_tier goes through _save_raw which uses atomic_write
        result = RetryMeta.advance_tier(path, 1, 'test', now=200.0)
        monkeypatch.setattr(bh.json, 'dump', real_dump)

        assert result is False  # write reported failure
        # The target file must still be readable as the original state
        after = RetryMeta.read_tier_state(path)
        assert after is not None
        assert after == before  # unchanged

        # And no leftover temp files should linger next to it
        parent = os.path.dirname(path)
        leftovers = [f for f in os.listdir(parent)
                     if f.startswith('tmp') and f != 'show.torrent.meta']
        assert leftovers == []


class TestBlackholeWatcher:

    def test_supported_extensions(self):
        """Should support .torrent and .magnet extensions."""
        assert '.torrent' in BlackholeWatcher.SUPPORTED_EXTENSIONS
        assert '.magnet' in BlackholeWatcher.SUPPORTED_EXTENSIONS
        assert '.nzb' not in BlackholeWatcher.SUPPORTED_EXTENSIONS

    def test_scan_finds_torrent_files(self, tmp_dir):
        """Scan should detect .torrent files in watch directory."""
        # Create test files
        for name in ['movie.torrent', 'show.torrent', 'readme.txt']:
            path = os.path.join(tmp_dir, name)
            with open(path, 'w') as f:
                f.write('test')
            # Set mtime to past so files aren't skipped as "still being written"
            os.utime(path, (time.time() - 10, time.time() - 10))

        watcher = BlackholeWatcher(tmp_dir, 'fake_key', 'realdebrid')
        found = []
        for filename in os.listdir(tmp_dir):
            ext = os.path.splitext(filename)[1].lower()
            if ext in watcher.SUPPORTED_EXTENSIONS:
                found.append(filename)
        assert len(found) == 2
        assert 'readme.txt' not in found

    def test_scan_ignores_subdirectories(self, tmp_dir):
        """Scan should not process files in subdirectories."""
        subdir = os.path.join(tmp_dir, 'subdir')
        os.makedirs(subdir)
        with open(os.path.join(subdir, 'nested.torrent'), 'w') as f:
            f.write('test')

        # Only files directly in watch_dir should be found
        watcher = BlackholeWatcher(tmp_dir, 'fake_key', 'realdebrid')
        top_files = [
            f for f in os.listdir(tmp_dir)
            if os.path.isfile(os.path.join(tmp_dir, f))
        ]
        assert len(top_files) == 0

    def test_scan_skips_recent_files(self, tmp_dir):
        """Files modified within last 2 seconds should be skipped."""
        path = os.path.join(tmp_dir, 'new.torrent')
        with open(path, 'w') as f:
            f.write('still writing...')
        # File just created — mtime is now

        watcher = BlackholeWatcher(tmp_dir, 'fake_key', 'realdebrid')
        now = time.time()
        mtime = os.path.getmtime(path)
        assert now - mtime < 2.0  # Should be skipped


class TestRetrySchedule:

    def test_schedule_values(self):
        """Retry schedule should have increasing delays."""
        for i in range(1, len(RETRY_SCHEDULE)):
            assert RETRY_SCHEDULE[i] > RETRY_SCHEDULE[i - 1]

    def test_max_retries_matches_schedule(self):
        """MAX_RETRIES should be reasonable relative to schedule length."""
        assert MAX_RETRIES >= 1
        assert MAX_RETRIES <= 10

    def test_schedule_first_retry_reasonable(self):
        """First retry should be at least 60 seconds."""
        assert RETRY_SCHEDULE[0] >= 60


class TestRateLimitGate:
    """Per-provider rate-limit detection + backoff.

    Regression for observed search-storm behaviour: Sonarr's
    ``MissingEpisodeSearch`` fires dozens of magnet drops within the same
    second.  Each one was being submitted to RD/TB/AD blindly — even after
    the API returned ``rate limit exceeded`` — so the whole batch failed,
    landed in the 5-min retry queue, then hit the rate limit again on the
    next retry pass.  This class verifies the detector + per-provider
    backoff window prevent that loop.
    """

    def setup_method(self):
        """Clear the global rate-limit map so tests don't bleed into each other."""
        _rate_limit_until.clear()

    def teardown_method(self):
        _rate_limit_until.clear()

    @pytest.mark.parametrize('status,body,expected', [
        (429, '', True),
        (429, 'Too Many Requests', True),
        (200, 'rate limit exceeded', True),  # RD returns 200 + error text
        (503, 'rate_limit_exceeded', True),  # underscored variant
        (200, 'success', False),
        (500, 'internal server error', False),
        (404, 'not found', False),
    ])
    def test_is_rate_limit_response(self, status, body, expected):
        class _R:
            def __init__(self, s, b):
                self.status_code = s
                self.text = b
        assert _is_rate_limit_response(_R(status, body)) is expected

    def test_is_rate_limit_response_handles_missing_attrs(self):
        """A response object with no .text attribute must not crash."""
        class _R:
            status_code = 500
        # Should not raise; non-429 with no body falls through to False.
        assert _is_rate_limit_response(_R()) is False

    def test_mark_then_check_sleeps_until_window_expires(self, monkeypatch):
        """``_check_rate_limit`` blocks until the marked window expires."""
        sleeps = []
        monkeypatch.setattr('utils.blackhole.time.sleep', lambda s: sleeps.append(s))
        _mark_rate_limited('realdebrid', seconds=2)
        _check_rate_limit('realdebrid')
        assert len(sleeps) == 1
        # Slept for approximately the remaining window (allow 0.5s test jitter).
        assert 1.0 < sleeps[0] <= 2.0

    def test_check_rate_limit_no_op_when_no_window(self, monkeypatch):
        """No active window → no sleep."""
        sleeps = []
        monkeypatch.setattr('utils.blackhole.time.sleep', lambda s: sleeps.append(s))
        _check_rate_limit('realdebrid')
        assert sleeps == []

    def test_per_provider_isolation(self, monkeypatch):
        """A rate-limit on RD must NOT pause adds to TB (cache_aware still works)."""
        sleeps = []
        monkeypatch.setattr('utils.blackhole.time.sleep', lambda s: sleeps.append(s))
        _mark_rate_limited('realdebrid', seconds=5)
        _check_rate_limit('torbox')
        assert sleeps == []  # TB unaffected
        _check_rate_limit('realdebrid')
        assert len(sleeps) == 1  # RD waited

    def test_window_expires(self, monkeypatch):
        """An expired window doesn't cause a sleep."""
        sleeps = []
        monkeypatch.setattr('utils.blackhole.time.sleep', lambda s: sleeps.append(s))
        # Mark with negative duration → already expired.
        _mark_rate_limited('realdebrid', seconds=-1)
        _check_rate_limit('realdebrid')
        assert sleeps == []


class TestTorboxCooldownProbe:
    """``_check_torbox_cooldown`` converts TB's account-level
    ``cooldown_until`` field into a "seconds remaining" value so a
    failed createtorrent can be gated via the existing rate-limit
    window infrastructure.  TB returns HTTP 400 + generic
    ``DOWNLOAD_SERVER_ERROR`` while the cooldown is active (not the
    standard 429 path), so without this probe every subsequent add
    silently wastes an API call until the cooldown lifts.
    """

    def setup_method(self):
        _tb_cooldown_cache['checked_at'] = 0.0
        _tb_cooldown_cache['seconds_until'] = 0.0

    def teardown_method(self):
        _tb_cooldown_cache['checked_at'] = 0.0
        _tb_cooldown_cache['seconds_until'] = 0.0

    def _mock_response(self, status_code, json_body):
        from unittest.mock import MagicMock
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = json_body
        return resp

    def test_active_cooldown_returns_seconds_remaining(self, monkeypatch):
        """Cooldown_until 600s in the future → returns ~600.0 (within
        wall-clock jitter)."""
        from datetime import datetime, timedelta, timezone
        future = datetime.now(timezone.utc) + timedelta(seconds=600)
        iso = future.strftime('%Y-%m-%dT%H:%M:%SZ')
        resp = self._mock_response(200, {'data': {'cooldown_until': iso}})
        monkeypatch.setattr('utils.blackhole.requests.get', lambda *a, **kw: resp)
        seconds = _check_torbox_cooldown('tb-key')
        assert 595 <= seconds <= 605

    def test_no_cooldown_returns_zero(self, monkeypatch):
        """``cooldown_until`` absent / null → 0.0."""
        resp = self._mock_response(200, {'data': {'cooldown_until': None}})
        monkeypatch.setattr('utils.blackhole.requests.get', lambda *a, **kw: resp)
        assert _check_torbox_cooldown('tb-key') == 0.0

    def test_expired_cooldown_returns_zero(self, monkeypatch):
        """A cooldown_until in the past must clamp to 0 (not negative)
        so callers can use the raw value as a sleep duration."""
        from datetime import datetime, timedelta, timezone
        past = datetime.now(timezone.utc) - timedelta(seconds=60)
        iso = past.strftime('%Y-%m-%dT%H:%M:%SZ')
        resp = self._mock_response(200, {'data': {'cooldown_until': iso}})
        monkeypatch.setattr('utils.blackhole.requests.get', lambda *a, **kw: resp)
        assert _check_torbox_cooldown('tb-key') == 0.0

    def test_network_failure_degrades_to_zero(self, monkeypatch):
        """A network hiccup on /user/me must NOT wedge the add path —
        treat unknown cooldown state as 'no cooldown' (caller will
        decide based on the original error response)."""
        def _boom(*a, **kw):
            raise OSError('connection refused')
        monkeypatch.setattr('utils.blackhole.requests.get', _boom)
        assert _check_torbox_cooldown('tb-key') == 0.0

    def test_non_200_response_returns_zero(self, monkeypatch):
        """401/500/etc. → treat as unknown → 0.0."""
        resp = self._mock_response(401, {})
        monkeypatch.setattr('utils.blackhole.requests.get', lambda *a, **kw: resp)
        assert _check_torbox_cooldown('tb-key') == 0.0

    def test_missing_api_key_returns_zero_without_network(self, monkeypatch):
        """Empty api_key must not hit /user/me — silently return 0."""
        calls = []
        monkeypatch.setattr('utils.blackhole.requests.get',
                            lambda *a, **kw: calls.append(a) or None)
        assert _check_torbox_cooldown('') == 0.0
        assert _check_torbox_cooldown(None) == 0.0
        assert calls == []

    def test_cache_suppresses_repeat_calls(self, monkeypatch):
        """Within the TTL the helper must NOT re-hit /user/me — a retry
        storm of failed adds would otherwise hammer the cooldown probe."""
        from datetime import datetime, timedelta, timezone
        future = datetime.now(timezone.utc) + timedelta(seconds=300)
        iso = future.strftime('%Y-%m-%dT%H:%M:%SZ')
        resp = self._mock_response(200, {'data': {'cooldown_until': iso}})
        call_count = {'n': 0}
        def _get(*a, **kw):
            call_count['n'] += 1
            return resp
        monkeypatch.setattr('utils.blackhole.requests.get', _get)
        s1 = _check_torbox_cooldown('tb-key')
        s2 = _check_torbox_cooldown('tb-key')
        s3 = _check_torbox_cooldown('tb-key')
        assert call_count['n'] == 1  # cache hit on second + third
        assert s1 > 0 and s2 > 0 and s3 > 0
        # Cached value decays with elapsed time so the caller sees a
        # monotonically non-increasing snapshot, not a stale fixed number.
        assert s2 <= s1 + 0.5  # allow tiny clock jitter
        assert s3 <= s2 + 0.5

    def test_cache_expires_after_ttl(self, monkeypatch):
        """Past the TTL the helper re-fetches /user/me so a manually
        lifted cooldown is picked up promptly."""
        from datetime import datetime, timedelta, timezone
        future = datetime.now(timezone.utc) + timedelta(seconds=300)
        iso = future.strftime('%Y-%m-%dT%H:%M:%SZ')
        resp = self._mock_response(200, {'data': {'cooldown_until': iso}})
        call_count = {'n': 0}
        def _get(*a, **kw):
            call_count['n'] += 1
            return resp
        monkeypatch.setattr('utils.blackhole.requests.get', _get)
        now = time.time()
        _check_torbox_cooldown('tb-key', _now=now)
        # Jump past the cache TTL — should refresh.
        _check_torbox_cooldown('tb-key', _now=now + 999)
        assert call_count['n'] == 2

    def test_force_refresh_bypasses_fresh_cache(self, monkeypatch):
        """The enforcement re-check must see a cooldown armed AFTER the
        pass's advisory pre-check cached 0 — force_refresh re-queries even
        within the TTL, so a just-armed cooldown isn't masked."""
        from datetime import datetime, timedelta, timezone
        # Pre-seed the cache as "no cooldown, just checked".
        _tb_cooldown_cache['checked_at'] = time.time()
        _tb_cooldown_cache['seconds_until'] = 0.0
        future = datetime.now(timezone.utc) + timedelta(seconds=600)
        iso = future.strftime('%Y-%m-%dT%H:%M:%SZ')
        resp = self._mock_response(200, {'data': {'cooldown_until': iso}})
        calls = {'n': 0}
        def _get(*a, **kw):
            calls['n'] += 1
            return resp
        monkeypatch.setattr('utils.blackhole.requests.get', _get)
        # A normal read would return the cached 0; force_refresh re-queries.
        assert _check_torbox_cooldown('tb-key') == 0.0
        assert calls['n'] == 0
        seconds = _check_torbox_cooldown('tb-key', force_refresh=True)
        assert 595 <= seconds <= 605
        assert calls['n'] == 1


class TestCoalescedRootRefresh:
    """``_coalesced_root_refresh`` collapses the N-way root-relist burst a
    landing season pack would otherwise produce (one full-root PROPFIND per
    episode monitor) into a single re-list per ``_ROOT_REFRESH_COALESCE_S``
    window — without it the burst trips TorBox's WebDAV listing rate-limit.
    """

    def setup_method(self):
        import utils.blackhole as bh
        bh._root_refresh_ts = 0.0

    def teardown_method(self):
        import utils.blackhole as bh
        bh._root_refresh_ts = 0.0

    def _count_refreshes(self, monkeypatch):
        calls = {'n': 0, 'dirs': []}

        def _fake_refresh_dir(d='', recursive=False):
            calls['n'] += 1
            calls['dirs'].append(d)
        monkeypatch.setattr('utils.rclone_rc.refresh_dir', _fake_refresh_dir)
        return calls

    def test_first_call_fires_refresh(self, monkeypatch):
        calls = self._count_refreshes(monkeypatch)
        assert _coalesced_root_refresh(_now=1000.0) is True
        assert calls['n'] == 1
        assert calls['dirs'] == ['']

    def test_burst_within_window_collapses_to_one(self, monkeypatch):
        """A season pack's N monitors all reaching Phase 2 in the same
        second must trigger exactly one re-list, not N."""
        calls = self._count_refreshes(monkeypatch)
        results = [_coalesced_root_refresh(_now=2000.0 + i * 0.01)
                   for i in range(8)]
        assert results[0] is True
        assert all(r is False for r in results[1:])
        assert calls['n'] == 1

    def test_call_after_window_fires_again(self, monkeypatch):
        calls = self._count_refreshes(monkeypatch)
        assert _coalesced_root_refresh(_now=3000.0) is True
        # Just past the coalesce window — a genuinely later monitor refreshes.
        later = 3000.0 + _ROOT_REFRESH_COALESCE_S + 0.01
        assert _coalesced_root_refresh(_now=later) is True
        assert calls['n'] == 2

    def test_real_threads_collapse_to_one(self, monkeypatch):
        """The actual motivation: N real monitor threads hitting the unseamed
        path concurrently must fire exactly one refresh — this exercises the
        lock, not the ``_now`` simulation."""
        import threading
        calls = self._count_refreshes(monkeypatch)
        barrier = threading.Barrier(8)

        def _worker():
            barrier.wait()  # release all threads as simultaneously as possible
            _coalesced_root_refresh()
        threads = [threading.Thread(target=_worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert calls['n'] == 1

    def test_refresh_failure_is_swallowed_but_claims_window(self, monkeypatch):
        """A failed refresh must not raise, and must still claim the window
        so a retry storm can't bypass the coalesce guard."""
        import utils.blackhole as bh
        def _boom(d='', recursive=False):
            raise RuntimeError('rc down')
        monkeypatch.setattr('utils.rclone_rc.refresh_dir', _boom)
        assert _coalesced_root_refresh(_now=4000.0) is True
        # The window is claimed (timestamp advanced) even though refresh raised.
        assert bh._root_refresh_ts == 4000.0
        assert _coalesced_root_refresh(_now=4000.5) is False


class TestTorboxAddCooldownGate:
    """``_add_to_torbox`` must convert a TB cooldown-shape failure
    (HTTP 400 ``DOWNLOAD_SERVER_ERROR`` while /user/me reports an
    active cooldown) into a rate-limit window so subsequent adds
    block on ``_check_rate_limit('torbox')`` rather than wasting an
    API call each.  Plain non-cooldown failures must still surface as
    a generic error without setting a window.
    """

    def setup_method(self):
        import utils.blackhole as bh
        _rate_limit_until.clear()
        _tb_cooldown_cache['checked_at'] = 0.0
        _tb_cooldown_cache['seconds_until'] = 0.0
        bh._tb_cooldown_state.update(strikes=0, last_strike=0.0)

    teardown_method = setup_method

    def _make_watcher(self, tmp_dir, monkeypatch):
        monkeypatch.setattr('utils.blackhole.os.path.exists', lambda *_a, **_k: True)
        return BlackholeWatcher(
            watch_dir=tmp_dir, debrid_api_key='tb-key',
            debrid_service='torbox', completed_dir=tmp_dir,
        )

    def _magnet_path(self, tmp_dir):
        path = os.path.join(tmp_dir, 'test.magnet')
        with open(path, 'w') as f:
            f.write('magnet:?xt=urn:btih:' + ('a' * 40))
        return path

    def test_cooldown_failure_marks_rate_limit_window(self, tmp_dir, monkeypatch):
        """A 400 ``DOWNLOAD_SERVER_ERROR`` while cooldown_until is set
        must set the TB rate-limit window so the *next* add blocks
        instead of hitting createtorrent again."""
        from unittest.mock import MagicMock
        from datetime import datetime, timedelta, timezone

        watcher = self._make_watcher(tmp_dir, monkeypatch)
        path = self._magnet_path(tmp_dir)

        # First call: createtorrent returns 400 cooldown error.
        post_resp = MagicMock()
        post_resp.status_code = 400
        post_resp.text = '{"success":false,"error":"DOWNLOAD_SERVER_ERROR"}'
        post_resp.json.return_value = {'success': False, 'error': 'DOWNLOAD_SERVER_ERROR'}
        # /user/me returns an active cooldown.
        future = datetime.now(timezone.utc) + timedelta(seconds=300)
        iso = future.strftime('%Y-%m-%dT%H:%M:%SZ')
        get_resp = MagicMock()
        get_resp.status_code = 200
        get_resp.json.return_value = {'data': {'cooldown_until': iso}}

        monkeypatch.setattr('utils.blackhole.tracked_request',
                            lambda *a, **kw: post_resp)
        monkeypatch.setattr('utils.blackhole.requests.get',
                            lambda *a, **kw: get_resp)

        ok, msg = watcher._add_to_torbox(path)
        assert ok is False
        assert 'cooldown' in msg.lower()
        # Window must be set so the next _check_rate_limit('torbox') blocks.
        assert _rate_limit_until.get('torbox', 0) > time.time() + 250

    def test_plain_failure_does_not_set_window(self, tmp_dir, monkeypatch):
        """A non-cooldown error (e.g. 400 with no active cooldown) must
        propagate without arming a rate-limit window — otherwise a
        single bad torrent would gate the whole TB pipeline for the
        full window duration."""
        from unittest.mock import MagicMock

        watcher = self._make_watcher(tmp_dir, monkeypatch)
        path = self._magnet_path(tmp_dir)

        post_resp = MagicMock()
        post_resp.status_code = 400
        post_resp.text = '{"success":false,"error":"INVALID_MAGNET"}'
        post_resp.json.return_value = {'success': False, 'error': 'INVALID_MAGNET'}
        get_resp = MagicMock()
        get_resp.status_code = 200
        # No cooldown_until → helper returns 0 → no window arming.
        get_resp.json.return_value = {'data': {'cooldown_until': None}}

        monkeypatch.setattr('utils.blackhole.tracked_request',
                            lambda *a, **kw: post_resp)
        monkeypatch.setattr('utils.blackhole.requests.get',
                            lambda *a, **kw: get_resp)

        ok, msg = watcher._add_to_torbox(path)
        assert ok is False
        assert 'cooldown' not in msg.lower()
        assert _rate_limit_until.get('torbox', 0) <= time.time()


class TestTorboxAddPauses:
    """A failed TorBox add pauses TorBox adds briefly — never for the
    account's advisory ``cooldown_until`` (pinned ~24h on this account) —
    and a paused TorBox never stalls the serial worker: TorBox-bound drops
    wait in the watch dir while other providers keep adding.  Regression
    for 2026-10-25, when one failed add during a TorBox API outage gated
    every TorBox add for 23h and the worker slept through it, queueing
    every grab behind it."""

    def setup_method(self):
        import utils.blackhole as bh
        _rate_limit_until.clear()
        _tb_cooldown_cache['checked_at'] = 0.0
        _tb_cooldown_cache['seconds_until'] = 0.0
        bh._tb_cooldown_state.update(strikes=0, last_strike=0.0)

    teardown_method = setup_method

    def _watcher(self, tmp_dir, service='torbox'):
        return BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'key', service,
            completed_dir=os.path.join(tmp_dir, 'completed'),
        )

    def _magnet(self, tmp_dir, name='Movie.2026.1080p.WEB.x264-GRP.magnet'):
        d = os.path.join(tmp_dir, 'watch')
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name)
        with open(path, 'w') as f:
            f.write('magnet:?xt=urn:btih:' + ('a' * 40))
        os.utime(path, (time.time() - 60, time.time() - 60))
        return path

    def _post(self, monkeypatch, status, text='{}'):
        from unittest.mock import MagicMock
        resp = MagicMock()
        resp.status_code = status
        resp.text = text
        monkeypatch.setattr('utils.blackhole.tracked_request', lambda *a, **kw: resp)

    def test_cooldown_flag_pauses_15_minutes_not_its_full_window(self, tmp_dir, monkeypatch):
        from unittest.mock import MagicMock
        from datetime import datetime, timedelta, timezone
        from utils.blackhole import _TB_COOLDOWN_PAUSE_MAX
        self._post(monkeypatch, 400, '{"error":"DOWNLOAD_SERVER_ERROR"}')
        me = MagicMock()
        me.status_code = 200
        until = datetime.now(timezone.utc) + timedelta(seconds=84353)
        me.json.return_value = {'data': {'cooldown_until': until.strftime('%Y-%m-%dT%H:%M:%SZ')}}
        monkeypatch.setattr('utils.blackhole.requests.get', lambda *a, **kw: me)
        ok, msg = self._watcher(tmp_dir)._add_to_torbox(self._magnet(tmp_dir))
        assert ok is False and 'cooldown' in msg
        remaining = _rate_limit_until['torbox'] - time.time()
        assert _TB_COOLDOWN_PAUSE_MAX - 5 < remaining <= _TB_COOLDOWN_PAUSE_MAX

    def test_repeated_cooldown_failures_back_off_and_success_resets(self, tmp_dir, monkeypatch):
        """If enforcement is real, each create can re-arm TorBox's 24h
        penalty — consecutive cooldown-flagged failures double the pause
        (never past the flag); a successful add resets the streak."""
        from unittest.mock import MagicMock
        from datetime import datetime, timedelta, timezone
        from utils.blackhole import _TB_COOLDOWN_PAUSE_MAX as base
        resp = MagicMock()
        monkeypatch.setattr('utils.blackhole.tracked_request', lambda *a, **kw: resp)
        me = MagicMock()
        me.status_code = 200
        until = datetime.now(timezone.utc) + timedelta(seconds=5000)
        me.json.return_value = {'data': {'cooldown_until': until.strftime('%Y-%m-%dT%H:%M:%SZ')}}
        monkeypatch.setattr('utils.blackhole.requests.get', lambda *a, **kw: me)
        monkeypatch.setattr('utils.blackhole._check_rate_limit', lambda *a, **kw: None)
        w, path = self._watcher(tmp_dir), self._magnet(tmp_dir)
        pauses = []
        for _ in range(4):
            resp.status_code, resp.text = 400, '{"error":"DOWNLOAD_SERVER_ERROR"}'
            _rate_limit_until.clear()   # the previous pause has run out
            w._add_to_torbox(path)
            pauses.append(round(_rate_limit_until['torbox'] - time.time(), -1))
        assert pauses[0] == base and pauses[1] == 2 * base
        assert pauses[2] == 4 * base and pauses[3] <= 5000      # capped by the flag
        resp.status_code = 200
        resp.json.return_value = {'data': {'torrent_id': 1}}
        _rate_limit_until.clear()
        assert w._add_to_torbox(path)[0] is True
        resp.status_code = 400
        w._add_to_torbox(path)
        assert round(_rate_limit_until['torbox'] - time.time(), -1) == base

    def test_timeout_pauses_torbox_adds_and_reraises(self, tmp_dir, monkeypatch):
        import requests as _rq
        from utils.blackhole import _TB_ERROR_PAUSE

        def boom(*a, **kw):
            raise _rq.exceptions.ReadTimeout('read timed out')
        monkeypatch.setattr('utils.blackhole.tracked_request', boom)
        with pytest.raises(_rq.exceptions.ReadTimeout):
            self._watcher(tmp_dir)._add_to_torbox(self._magnet(tmp_dir))
        assert _rate_limit_until['torbox'] - time.time() > _TB_ERROR_PAUSE - 5

    def test_server_error_pauses_torbox_adds(self, tmp_dir, monkeypatch):
        from utils.blackhole import _TB_ERROR_PAUSE
        self._post(monkeypatch, 502, 'Bad Gateway')
        ok, msg = self._watcher(tmp_dir)._add_to_torbox(self._magnet(tmp_dir))
        assert ok is False and '502' in msg
        assert _rate_limit_until['torbox'] - time.time() > _TB_ERROR_PAUSE - 5

    def test_short_window_still_waits_inline(self):
        from utils.blackhole import _rate_limit_remaining, _RATE_LIMIT_MAX_INLINE_WAIT
        w = BlackholeWatcher('/tmp', 'key', 'torbox')
        _rate_limit_until['torbox'] = time.time() + _RATE_LIMIT_MAX_INLINE_WAIT - 5
        assert w._defer_for_provider_pause('torbox', 'x.magnet') is False
        _rate_limit_until['torbox'] = time.time() + 600
        assert w._defer_for_provider_pause('torbox', 'x.magnet') is True
        assert _rate_limit_remaining('realdebrid') == 0.0

    def _no_sleep_no_probe(self, monkeypatch):
        def boom(*a, **k):
            raise AssertionError('must not sleep or probe while TorBox is paused')
        monkeypatch.setattr('utils.blackhole._check_rate_limit', boom)
        monkeypatch.setattr('utils.search._existing_hashes', boom)
        monkeypatch.setattr('utils.search.check_debrid_cache', boom)

    def test_paused_torbox_defers_drop_without_adding_sleeping_or_probing(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_REQUIRE_CACHED', 'true')
        self._no_sleep_no_probe(monkeypatch)
        w = self._watcher(tmp_dir)
        added = []
        monkeypatch.setattr(w, '_add_to_torbox', lambda *a, **k: added.append(1) or (True, {}))
        _rate_limit_until['torbox'] = time.time() + 600
        path = self._magnet(tmp_dir)
        w._process_file(path)
        assert not added
        assert os.path.exists(path)          # retried once the pause ends

    def test_paused_add_returns_at_once_without_calling_torbox(self, tmp_dir, monkeypatch):
        from utils.blackhole import _is_paused_result
        self._no_sleep_no_probe(monkeypatch)
        monkeypatch.setattr('utils.blackhole.tracked_request',
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError('called TorBox')))
        _rate_limit_until['torbox'] = time.time() + 600
        ok, msg = self._watcher(tmp_dir)._add_to_torbox(self._magnet(tmp_dir))
        assert ok is False and _is_paused_result(msg)

    def test_other_4xx_with_flag_set_is_not_a_cooldown_strike(self, tmp_dir, monkeypatch):
        """The flag is pinned on this account: a bad .torrent must not pause
        TorBox (one poison file would otherwise escalate pauses to a day)."""
        import utils.blackhole as bh
        self._post(monkeypatch, 400, '{"error":"BOZO_TORRENT"}')
        monkeypatch.setattr('utils.blackhole.requests.get',
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError('probed')))
        ok, msg = self._watcher(tmp_dir)._add_to_torbox(self._magnet(tmp_dir))
        assert ok is False and 'BOZO_TORRENT' in msg
        assert _rate_limit_until.get('torbox', 0) <= time.time()
        assert bh._tb_cooldown_state['strikes'] == 0

    def test_strike_streak_expires(self):
        import utils.blackhole as bh
        bh._tb_cooldown_state.update(strikes=5, last_strike=time.time() - bh._TB_STRIKE_RESET - 1)
        assert bh._tb_cooldown_pause(86400) == bh._TB_COOLDOWN_PAUSE_MAX

    def test_server_error_leaves_drop_in_watch_dir_without_retry_bump(self, tmp_dir, monkeypatch):
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())
        monkeypatch.setattr('utils.blackhole._check_rate_limit', lambda *a, **k: None)
        self._post(monkeypatch, 502, 'Bad Gateway')
        w = self._watcher(tmp_dir)
        path = self._magnet(tmp_dir)
        w._process_file(path)
        assert os.path.exists(path)
        assert not os.path.exists(os.path.join(tmp_dir, 'watch', 'failed'))

    def test_tb_alt_pause_mid_attempt_keeps_drop_and_skips_arr_feedback(self, tmp_dir, monkeypatch):
        """Call-site wiring: TB-alt returning None (paused) leaves the drop;
        False deletes it.  Neither reports the grab failed — uncached is
        temporary, and the arr's blocklist is not."""
        monkeypatch.setenv('BLACKHOLE_REQUIRE_CACHED', 'true')
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())
        monkeypatch.setattr('utils.search.check_debrid_cache',
                            lambda hashes, **k: {h: False for h in hashes})
        for verdict, kept in ((None, True), (False, False)):
            w = self._watcher(tmp_dir)
            fed_back = []
            monkeypatch.setattr(w, '_try_torbox_cached_alternative', lambda *a, **k: verdict)
            monkeypatch.setattr(w, '_push_arr_failed_feedback', lambda *a, **k: fed_back.append(1))
            path = self._magnet(tmp_dir)
            w._process_file(path)
            assert os.path.exists(path) is kept
            assert fed_back == []

    def test_paused_torbox_does_not_hold_up_realdebrid(self, tmp_dir, monkeypatch):
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())
        w = self._watcher(tmp_dir, service='realdebrid')
        added = []
        monkeypatch.setattr(w, '_add_to_realdebrid',
                            lambda *a, **k: added.append(1) or (True, 'RDID'))
        _rate_limit_until['torbox'] = time.time() + 600
        w._process_file(self._magnet(tmp_dir))
        assert added == [1]

    def test_rescue_skipped_while_alt_paused(self, tmp_dir, monkeypatch):
        """The add-time cross-rescue (RD filter-block -> TorBox) must not
        sleep the worker through a TorBox pause."""
        import utils.debrid_routing as dr
        import utils.debrid_client as dc
        monkeypatch.setattr(dr, 'pick_alt_debrid', lambda src: 'torbox')
        fake = type('C', (), {'configured': True})()
        monkeypatch.setattr(dc, 'get_debrid_client', lambda service=None, api_key=None: (fake, service))
        w = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'rdkey', 'realdebrid',
                             completed_dir=os.path.join(tmp_dir, 'completed'),
                             debrid_api_keys={'realdebrid': 'rdkey', 'torbox': 'tbkey'})
        called = []
        _rate_limit_until['torbox'] = time.time() + 900
        path = self._magnet(tmp_dir)
        assert w._attempt_add_time_rescue(
            path, os.path.basename(path), 'a' * 40, 'realdebrid', None,
            {'torbox': lambda *a, **k: called.append(1) or (True, {})}) is None
        assert not called and os.path.exists(path)

    def test_alt_release_search_stops_on_pause_and_uses_routed_key(self, tmp_dir, monkeypatch):
        from utils.blackhole import _PAUSED_RESULT
        w = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'rdkey', 'realdebrid',
                             completed_dir=os.path.join(tmp_dir, 'completed'),
                             debrid_api_keys={'realdebrid': 'rdkey', 'torbox': 'tbkey'})
        orig = self._magnet(tmp_dir)
        rels = [{'guid': 'magnet:?xt=urn:btih:' + c * 40, 'title': f'Alt {c}'} for c in 'bcd']
        calls = []

        def handler(path, api_key=None):
            calls.append(api_key)
            return False, f'{_PAUSED_RESULT}: TorBox adds paused for 600s'
        assert w._try_releases(rels, handler, os.path.basename(orig), orig,
                               debrid='torbox') is None   # "retry later", not "exhausted"
        assert calls == ['tbkey']        # stopped at the first pause, routed key

    def test_transient_error_in_alt_search_parks_instead_of_exhausting(self, tmp_dir, monkeypatch):
        """An RD 503 (no rate-limit window) during the alt-release search is
        no verdict on the alternatives: park, don't mark exhausted."""
        from utils.blackhole import RetryMeta
        w = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'rdkey', 'realdebrid',
                             completed_dir=os.path.join(tmp_dir, 'completed'))
        rels = [{'guid': 'magnet:?xt=urn:btih:' + c * 40, 'title': f'Alt {c}'} for c in 'bcd']
        compromise = []
        monkeypatch.setattr(w, '_seed_tier_state', lambda *a, **k: None)
        monkeypatch.setattr(w, '_try_compromise', lambda *a, **k: compromise.append(1) or False)
        import utils.arr_client as ac
        fake = type('R', (), {'configured': True,
                              'find_movie_in_library': lambda self, **k: {'id': 1},
                              'get_movie_releases': lambda self, mid, **k: rels})()
        monkeypatch.setattr(ac, 'RadarrClient', lambda: fake)
        staged = self._magnet(tmp_dir, 'Movie.2026.1080p.WEB.x264-GRP.magnet')
        handler = lambda path, **k: (False, 'temporary failure: Real-Debrid HTTP 503')
        w._try_alternative_release(os.path.basename(staged), staged, handler, debrid='realdebrid')
        dest = os.path.join(tmp_dir, 'watch', 'failed', os.path.basename(staged))
        assert os.path.exists(dest) and not compromise
        assert RetryMeta.is_alt_exhausted(dest) is False
        assert RetryMeta.read(dest)[0] == 0

    def _arr_alt_search(self, tmp_dir, monkeypatch, filename, down=None):
        """Run the alt-release search against fake arrs where the call named
        *down* raises ArrUnavailable (None: every call answers, nothing
        found).  Returns (failed/ dest, compromise calls, notifications)."""
        import utils.arr_client as ac
        import utils.blackhole as bh
        w = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'rdkey', 'realdebrid',
                             completed_dir=os.path.join(tmp_dir, 'completed'))
        compromise, notes = [], []
        monkeypatch.setattr(w, '_seed_tier_state', lambda *a, **k: None)
        monkeypatch.setattr(w, '_try_compromise', lambda *a, **k: compromise.append(1) or False)
        monkeypatch.setattr(bh, '_notify', lambda *a, **k: notes.append(a))

        def call(name, found):
            def fn(self, *a, **k):
                if name == down:
                    assert k.get('strict') is True, f'{name} must be strict'
                    raise ac.ArrUnavailable(name)
                return found
            return fn

        fake = lambda **calls: type('Arr', (), {'configured': True, **{
            n: call(n, v) for n, v in calls.items()}})()
        monkeypatch.setattr(ac, 'SonarrClient', lambda: fake(
            find_series_in_library={'id': 1}, get_episode_id=7, get_episode_releases=[]))
        monkeypatch.setattr(ac, 'RadarrClient', lambda: fake(
            find_movie_in_library={'id': 1}, get_movie_releases=[]))
        staged = self._magnet(tmp_dir, filename)
        w._try_alternative_release(filename, staged, lambda *a, **k: (False, 'rejected'),
                                   debrid='realdebrid')
        return os.path.join(tmp_dir, 'watch', 'failed', filename), compromise, notes

    @pytest.mark.parametrize('filename,down', [
        ('Show.S01E02.1080p.WEB.x264-GRP.magnet', 'find_series_in_library'),
        ('Show.S01E02.1080p.WEB.x264-GRP.magnet', 'get_episode_id'),
        ('Show.S01E02.1080p.WEB.x264-GRP.magnet', 'get_episode_releases'),
        ('Movie.2026.1080p.WEB.x264-GRP.magnet', 'find_movie_in_library'),
        ('Movie.2026.1080p.WEB.x264-GRP.magnet', 'get_movie_releases'),
    ])
    def test_unreachable_arr_in_alt_search_parks_instead_of_exhausting(
            self, tmp_dir, monkeypatch, filename, down):
        """Sonarr/Radarr not answering during the alt-release search is no
        verdict on the alternatives: park for a later retry, uncounted, no
        compromise, no "All Alternatives Failed" notification."""
        from utils.blackhole import RetryMeta
        dest, compromise, notes = self._arr_alt_search(tmp_dir, monkeypatch, filename, down)
        assert os.path.exists(dest)
        assert RetryMeta.is_alt_exhausted(dest) is False
        assert RetryMeta.read(dest)[0] == 0
        assert RetryMeta.parks(dest) == 1
        assert not compromise and not notes

    @pytest.fixture
    def held_search(self, monkeypatch):
        """held_search(w): *w*'s alt searches block until the returned
        release event is set; teardown releases and joins them so no test
        leaves a search slot taken."""
        import threading
        release = threading.Event()
        before = set(threading.enumerate())

        def hold(w):
            running = threading.Event()

            def held(*a, **k):
                running.set()
                release.wait(5)
            monkeypatch.setattr(w, '_alt_search', held)
            return release, running
        yield hold
        release.set()
        for t in set(threading.enumerate()) - before:
            if t.name.startswith('alt-retry-'):
                t.join(5)

    def test_settings_reload_recovery_leaves_running_search_alone(self, tmp_dir, held_search):
        """A settings reload starts a new watcher whose startup recovery
        sweeps .alt_pending/ — a search still running in the old watcher's
        thread must keep its file (else it's retried and grabbed twice)."""
        w = self._watcher(tmp_dir, 'realdebrid')
        release, running = held_search(w)
        path = self._magnet(tmp_dir)
        assert w._start_alt_search(path, os.path.basename(path), None, None, 'realdebrid')
        assert running.wait(5)
        staged = os.path.join(tmp_dir, 'watch', '.alt_pending', os.path.basename(path))

        self._watcher(tmp_dir, 'realdebrid')._recover_alt_pending()
        assert os.path.exists(staged)
        assert not os.path.exists(os.path.join(tmp_dir, 'watch', 'failed'))

    @pytest.mark.parametrize('copy_name', [
        'Movie.2026.1080p.WEB.x264-GRP.magnet',
        'Movie.2026.1080p.WEB.x264-GRP_1761400999.magnet',   # a parked copy, retried
    ])
    def test_second_copy_parks_while_its_search_runs(self, tmp_dir, held_search, copy_name):
        """Another copy of a drop whose alt search is running must not
        search too (both would grab) or be staged over it (one shared
        file and sidecar); it's left for the caller to park."""
        w = self._watcher(tmp_dir, 'realdebrid')
        release, running = held_search(w)
        path = self._magnet(tmp_dir)
        assert w._start_alt_search(path, os.path.basename(path), None, None, 'realdebrid')
        assert running.wait(5)
        again = self._magnet(tmp_dir, copy_name)
        assert w._start_alt_search(again, copy_name, None, None, 'realdebrid') is None
        assert os.path.exists(again)

    def test_finished_search_frees_its_slot_for_the_next_copy(self, tmp_dir, held_search):
        import threading
        w = self._watcher(tmp_dir, 'realdebrid')
        release, running = held_search(w)
        path = self._magnet(tmp_dir)
        assert w._start_alt_search(path, os.path.basename(path), None, None, 'realdebrid')
        assert running.wait(5)
        release.set()
        for t in threading.enumerate():
            if t.name.startswith('alt-retry-'):
                t.join(5)
        again = self._magnet(tmp_dir)
        assert w._start_alt_search(again, os.path.basename(again), None, None, 'realdebrid')

    def test_thread_start_failure_unstages_the_drop(self, tmp_dir, monkeypatch):
        # Out of threads says nothing about the torrent: None → the caller
        # parks it (uncounted) rather than spending a retry.
        import threading
        w = self._watcher(tmp_dir, 'realdebrid')
        path = self._magnet(tmp_dir)
        RetryMeta.record_park(path)

        def boom(self):
            raise RuntimeError("can't start new thread")
        monkeypatch.setattr(threading.Thread, 'start', boom)
        assert w._start_alt_search(path, os.path.basename(path), None, None,
                                   'realdebrid') is None
        assert os.path.exists(path) and RetryMeta.parks(path) == 1
        assert not os.listdir(os.path.join(tmp_dir, 'watch', '.alt_pending'))
        monkeypatch.undo()
        monkeypatch.setattr(w, '_alt_search', lambda *a, **k: None)
        assert w._start_alt_search(path, os.path.basename(path), None, None, 'realdebrid')

    def test_copy_stays_parked_while_its_drop_is_searched(self, tmp_dir):
        """A parked copy isn't woken while another copy's search runs (it
        would only park again) — kept in failed/, the finishing search
        settles it instead of it slipping past from the watch dir."""
        import utils.blackhole as bh
        w = self._watcher(tmp_dir, 'realdebrid')
        failed = os.path.join(tmp_dir, 'watch', 'failed')
        os.makedirs(failed)
        copy = os.path.join(failed, 'Movie.2026.1080p.WEB.x264-GRP_1761400999.magnet')
        with open(copy, 'w') as f:
            f.write('magnet:?xt=urn:btih:' + 'a' * 40)
        RetryMeta.write(copy, 0)
        data = RetryMeta._load_raw(copy)
        data['last_attempt'] = time.time() - 3600
        RetryMeta._save_raw(copy, data)
        key = bh._drop_key(os.path.join(tmp_dir, 'watch', '.alt_pending',
                                        'Movie.2026.1080p.WEB.x264-GRP.magnet'))
        bh._alt_inflight.add(key)
        try:
            w._retry_failed()
            assert os.path.exists(copy)
        finally:
            bh._alt_inflight.discard(key)
        w._retry_failed()
        assert not os.path.exists(copy)

    def test_grab_by_stopped_watcher_is_monitored_by_the_new_one(self, tmp_dir, monkeypatch):
        """A search already running when a settings reload stopped its
        watcher grabs after the new watcher resumed its monitors: the
        monitor goes to the new watcher (the old one's exits at once)."""
        import utils.blackhole as bh
        old = self._watcher(tmp_dir, 'realdebrid')
        new = self._watcher(tmp_dir, 'realdebrid')
        started = []
        monkeypatch.setattr(new, '_start_monitor',
                            lambda *a, **k: started.append((a, k)))
        monkeypatch.setattr(bh, '_watcher', new)
        old._stop_event.set()
        old._start_monitor('tid1', 'Movie.magnet', label='radarr', debrid='realdebrid')
        assert started == [(('tid1', 'Movie.magnet'),
                            {'label': 'radarr', 'compromise': None,
                             'debrid': 'realdebrid', 'file_scope': None,
                             'preexisting': False})]
        assert 'tid1' not in old._active_monitors

    def test_search_after_watcher_stopped_parks_for_the_new_watcher(self, tmp_dir, monkeypatch):
        """A search queued for a slot when a settings reload stopped its
        watcher must not run on the old watcher (its symlink monitor would
        exit at once): park it for the new watcher instead."""
        w = self._watcher(tmp_dir, 'realdebrid')
        ran = []
        monkeypatch.setattr(w, '_alt_search', lambda *a, **k: ran.append(1))
        staged = self._magnet(tmp_dir)
        w._stop_event.set()
        w._try_alternative_release(os.path.basename(staged), staged, None, debrid='realdebrid')
        dest = os.path.join(tmp_dir, 'watch', 'failed', os.path.basename(staged))
        assert not ran and os.path.exists(dest)
        assert RetryMeta.read(dest)[0] == 0 and RetryMeta.parks(dest) == 1

    def test_exhausted_search_exhausts_parked_copies(self, tmp_dir, monkeypatch):
        """A copy parked while the search ran mustn't repeat the same
        search (and notification) once it's exhausted."""
        name = 'Movie.2026.1080p.WEB.x264-GRP.magnet'
        failed = os.path.join(tmp_dir, 'watch', 'failed')
        os.makedirs(failed)
        parked = os.path.join(failed, name)
        with open(parked, 'w') as f:
            f.write('magnet:?xt=urn:btih:' + 'a' * 40)
        RetryMeta.record_park(parked)
        dest, _, notes = self._arr_alt_search(tmp_dir, monkeypatch,
                                              'Movie.2026.1080p.WEB.x264-GRP_1761400999.magnet')
        assert RetryMeta.is_alt_exhausted(dest) is True
        assert RetryMeta.is_alt_exhausted(parked) is True
        assert len(notes) == 1

    def test_rejection_with_search_running_parks_the_copy(self, tmp_dir, monkeypatch):
        w = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'rdkey', 'realdebrid',
                             completed_dir=os.path.join(tmp_dir, 'completed'))
        monkeypatch.setattr(w, '_route_grab', lambda h: 'realdebrid')
        monkeypatch.setattr(w, '_add_to_realdebrid', lambda *a, **k: (
            False, '{"error": "infringing_file", "error_code": 35}'))
        monkeypatch.setattr(w, '_attempt_add_time_rescue', lambda *a, **k: False)
        monkeypatch.setattr(w, '_start_alt_search', lambda *a, **k: None)
        path = self._magnet(tmp_dir)
        w._process_file(path)
        dest = os.path.join(tmp_dir, 'watch', 'failed', os.path.basename(path))
        assert os.path.exists(dest)
        assert RetryMeta.read(dest)[0] == 0 and RetryMeta.parks(dest) == 1

    def test_alt_searches_run_at_most_two_at_a_time(self, tmp_dir, monkeypatch):
        """Everything parked through one outage wakes together; their
        indexer searches must not all run at once."""
        import threading
        w = self._watcher(tmp_dir, 'realdebrid')
        lock, live, peak = threading.Lock(), [0], [0]
        release = threading.Event()

        def search(*a, **k):
            with lock:
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            time.sleep(0.3)
            with lock:
                live[0] -= 1
        monkeypatch.setattr(w, '_alt_search', search)
        threads = [threading.Thread(target=w._try_alternative_release,
                                    args=(f'f{i}.magnet', f'/nowhere/f{i}.magnet', None))
                   for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert 1 <= peak[0] <= 2

    def test_alt_grab_retires_parked_copies_of_the_same_drop(self, tmp_dir, monkeypatch):
        """The arr re-drops a release whose first copy is parked (outage):
        once one copy's alt search grabs an alternative, the parked copies
        must not grab another."""
        w = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'rdkey', 'realdebrid',
                             completed_dir=os.path.join(tmp_dir, 'completed'))
        name = 'Show.S01E02.1080p.WEB.x264-GRP.magnet'
        failed = os.path.join(tmp_dir, 'watch', 'failed')
        os.makedirs(failed)
        parked = [os.path.join(failed, name),
                  os.path.join(failed, 'Show.S01E02.1080p.WEB.x264-GRP_1761400000.magnet')]
        other = os.path.join(failed, 'Show.S01E03.1080p.WEB.x264-GRP.magnet')
        for p in parked + [other]:
            with open(p, 'w') as f:
                f.write('magnet:?xt=urn:btih:' + 'a' * 40)
            RetryMeta.record_park(p)
        # the re-dropped copy, retried with its timestamped name
        staged = self._magnet(tmp_dir, 'Show.S01E02.1080p.WEB.x264-GRP_1761400999.magnet')
        rels = [{'guid': 'magnet:?xt=urn:btih:' + 'b' * 40, 'title': 'Alt b'}]
        assert w._try_releases(rels, lambda *a, **k: (True, '{"id": "1"}'),
                               os.path.basename(staged), staged, debrid='realdebrid')
        assert not any(os.path.exists(p) or os.path.exists(p + '.meta') for p in parked)
        assert os.path.exists(other) and os.path.exists(other + '.meta')

    def test_park_backoff_escalates_and_caps(self, tmp_dir):
        from utils.blackhole import PARK_SCHEDULE
        w = self._watcher(tmp_dir)
        path = self._magnet(tmp_dir)
        failed = os.path.join(tmp_dir, 'watch', 'failed')
        os.makedirs(failed)
        dest = os.path.join(failed, os.path.basename(path))
        os.rename(path, dest)

        # due_after: give the parked file *parks* parks and a last attempt
        # *age* seconds ago, run one retry pass, report whether it was
        # retried (and move it back to failed/ for the next probe).
        def due_after(parks, age):
            for _ in range(parks - RetryMeta.parks(dest)):
                RetryMeta.record_park(dest)
            data = RetryMeta._load_raw(dest)
            data['last_attempt'] = time.time() - age
            RetryMeta._save_raw(dest, data)
            w._retry_failed()
            moved = not os.path.exists(dest)
            if moved:   # put it back for the next probe
                os.rename(os.path.join(tmp_dir, 'watch', os.path.basename(dest)), dest)
                RetryMeta.carry(os.path.join(tmp_dir, 'watch', os.path.basename(dest)), dest)
            return moved

        assert due_after(1, RETRY_SCHEDULE[0] + 5)            # first park: unchanged 5 min
        assert not due_after(3, RETRY_SCHEDULE[0] + 5)        # repeated parks back off
        assert due_after(3, PARK_SCHEDULE[2] + 5)
        assert not due_after(50, PARK_SCHEDULE[-1] - 5)       # capped, never longer
        assert due_after(50, PARK_SCHEDULE[-1] + 5)
        assert RetryMeta.read(dest)[0] == 0                   # parks never count

    def test_counted_failure_after_outage_uses_normal_backoff(self, tmp_dir):
        # The outage's park backoff must not leak into a real failure.
        path = self._magnet(tmp_dir)
        for _ in range(5):
            RetryMeta.record_park(path)
        RetryMeta.write(path, 1)
        assert RetryMeta.parks(path) == 0

    @pytest.mark.parametrize('filename', ['Show.S01E02.1080p.WEB.x264-GRP.magnet',
                                          'Movie.2026.1080p.WEB.x264-GRP.magnet'])
    def test_arr_answering_with_no_alternatives_still_exhausts(self, tmp_dir, monkeypatch,
                                                               filename):
        from utils.blackhole import RetryMeta
        dest, compromise, notes = self._arr_alt_search(tmp_dir, monkeypatch, filename)
        assert os.path.exists(dest)
        assert RetryMeta.is_alt_exhausted(dest) is True
        assert compromise and notes

    def test_paused_alt_search_retries_instead_of_marking_exhausted(self, tmp_dir, monkeypatch):
        from utils.blackhole import RetryMeta
        w = self._watcher(tmp_dir)
        monkeypatch.setattr(w, '_try_alt_movie', lambda *a, **k: False)
        _rate_limit_until['torbox'] = time.time() + 600
        staged = self._magnet(tmp_dir, 'Movie.2026.1080p.WEB.x264-GRP.magnet')
        w._try_alternative_release(os.path.basename(staged), staged, lambda *a, **k: (False, ''),
                                   debrid='torbox')
        dest = os.path.join(tmp_dir, 'watch', 'failed', os.path.basename(staged))
        assert os.path.exists(dest)
        assert RetryMeta.is_alt_exhausted(dest) is False
        retries, last = RetryMeta.read(dest)
        assert retries == 0 and last > 0      # not counted, but backed off

    def test_filter_block_with_torbox_paused_parks_for_rescue_retry(self, tmp_dir, monkeypatch):
        """RD filter-blocks the hash while TorBox (the rescue target) is
        paused: park in failed/ for a later same-hash rescue — never the
        RD-only alt-release search that would mark it exhausted forever."""
        from utils.blackhole import RetryMeta
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())
        w = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'rdkey', 'realdebrid',
                             completed_dir=os.path.join(tmp_dir, 'completed'),
                             debrid_api_keys={'realdebrid': 'rdkey', 'torbox': 'tbkey'})
        monkeypatch.setattr(w, '_route_grab', lambda h: 'realdebrid')
        monkeypatch.setattr(w, '_add_to_realdebrid', lambda *a, **k: (
            False, '{"error": "infringing_file", "error_code": 35}'))
        monkeypatch.setattr(w, '_attempt_add_time_rescue', lambda *a, **k: None)
        alt_threads = []
        monkeypatch.setattr(w, '_try_alternative_release', lambda *a, **k: alt_threads.append(1))
        path = self._magnet(tmp_dir)
        w._process_file(path)
        dest = os.path.join(tmp_dir, 'watch', 'failed', os.path.basename(path))
        assert os.path.exists(dest) and not alt_threads
        assert RetryMeta.is_alt_exhausted(dest) is False
        assert RetryMeta.read(dest)[0] == 0

    @pytest.mark.parametrize('result', ['rate limit exceeded',
                                        'temporary failure: Real-Debrid HTTP 503'])
    def test_transient_failure_retries_without_counting(self, tmp_dir, monkeypatch, result):
        from utils.blackhole import RetryMeta
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())
        w = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'rdkey', 'realdebrid',
                             completed_dir=os.path.join(tmp_dir, 'completed'))
        monkeypatch.setattr(w, '_add_to_realdebrid', lambda *a, **k: (False, result))
        path = self._magnet(tmp_dir)
        w._process_file(path)
        dest = os.path.join(tmp_dir, 'watch', 'failed', os.path.basename(path))
        retries, last = RetryMeta.read(dest)
        assert os.path.exists(dest) and retries == 0 and last > 0

    def test_realdebrid_5xx_is_a_temporary_failure(self, tmp_dir, monkeypatch):
        from unittest.mock import MagicMock
        from utils.blackhole import _is_retry_later
        resp = MagicMock()
        resp.status_code, resp.text = 503, 'Service Unavailable'
        monkeypatch.setattr('utils.blackhole.tracked_request', lambda *a, **kw: resp)
        monkeypatch.setattr('utils.blackhole._check_rate_limit', lambda *a, **k: None)
        w = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'rdkey', 'realdebrid')
        ok, msg = w._add_to_realdebrid(self._magnet(tmp_dir))
        assert ok is False and _is_retry_later(msg)

    @pytest.mark.parametrize('service', ['realdebrid', 'alldebrid'])
    @pytest.mark.parametrize('exc', ['ConnectTimeout', 'ConnectionError'])
    def test_unreachable_rd_ad_is_a_temporary_failure(self, tmp_dir, monkeypatch, service, exc):
        import requests as _rq
        from utils.blackhole import _is_retry_later

        def boom(*a, **k):
            raise getattr(_rq.exceptions, exc)('unreachable')
        monkeypatch.setattr('utils.blackhole.tracked_request', boom)
        monkeypatch.setattr('utils.blackhole._check_rate_limit', lambda *a, **k: None)
        w = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'key', service)
        ok, msg = getattr(w, f'_add_to_{service}')(self._magnet(tmp_dir))
        assert ok is False and _is_retry_later(msg)

    def test_unreachable_rd_parks_main_path_and_alt_search(self, tmp_dir, monkeypatch):
        """A network error from RD: the main path parks once (no re-add every
        poll), and an alt-release search stops with "retry later" instead of
        counting five rejections and marking alts exhausted."""
        import requests as _rq
        from utils.blackhole import RetryMeta
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise _rq.exceptions.ConnectTimeout('timed out')
        monkeypatch.setattr('utils.blackhole.tracked_request', boom)
        monkeypatch.setattr('utils.blackhole._check_rate_limit', lambda *a, **k: None)
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())
        w = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'rdkey', 'realdebrid',
                             completed_dir=os.path.join(tmp_dir, 'completed'))
        path = self._magnet(tmp_dir)
        w._process_file(path)
        dest = os.path.join(tmp_dir, 'watch', 'failed', os.path.basename(path))
        assert os.path.exists(dest) and RetryMeta.read(dest)[0] == 0
        calls.clear()
        rels = [{'guid': 'magnet:?xt=urn:btih:' + c * 40, 'title': f'Alt {c}'} for c in 'bcdef']
        orig = self._magnet(tmp_dir, 'Other.2026.1080p.WEB.x264-GRP.magnet')
        assert w._try_releases(rels, w._add_to_realdebrid, os.path.basename(orig), orig,
                               debrid='realdebrid') is None
        assert len(calls) == 1

    def test_alt_pending_recovery_skips_sidecars_and_carries_them(self, tmp_dir):
        from utils.blackhole import RetryMeta
        watch = os.path.join(tmp_dir, 'watch')
        staging = os.path.join(watch, '.alt_pending', 'radarr')
        os.makedirs(staging)
        staged = os.path.join(staging, 'Movie.magnet')
        with open(staged, 'w') as f:
            f.write('magnet:?xt=urn:btih:' + 'a' * 40)
        RetryMeta.write(staged, 2)
        w = BlackholeWatcher(watch, 'key', 'torbox', completed_dir=os.path.join(tmp_dir, 'c'))
        w._recover_alt_pending()
        failed = os.path.join(watch, 'failed', 'radarr')
        assert sorted(os.listdir(failed)) == ['Movie.magnet', 'Movie.magnet.meta']

    def test_tb_alt_waits_instead_of_failing_the_grab(self, tmp_dir, monkeypatch):
        """With TorBox paused, an uncached drop that TB-alt would try to
        recover stays in the watch dir — not failed to the arr, not slept on."""
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'tbkey', 'torbox',
                             completed_dir=os.path.join(tmp_dir, 'completed'),
                             debrid_api_keys={'torbox': 'tbkey'})
        _rate_limit_until['torbox'] = time.time() + 600
        assert w._tb_alt_would_wait('x.magnet', 'a' * 40) is True
        assert w._tb_alt_would_wait('x.magnet', '') is False
        _rate_limit_until.clear()
        assert w._tb_alt_would_wait('x.magnet', 'a' * 40) is False


class TestRetryCountSurvivesRetries:
    """The retry count follows a drop between failed/ and the watch dir.
    Pre-fix ``_retry_failed`` deleted the sidecar on every retry, so the
    count never passed 1, MAX_RETRIES was never reached and a failing drop
    retried forever."""

    def test_count_climbs_to_max_retries_then_stops(self, tmp_dir, monkeypatch):
        from unittest.mock import MagicMock
        from utils.blackhole import RetryMeta, MAX_RETRIES
        _rate_limit_until.clear()
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())
        resp = MagicMock()
        resp.status_code, resp.text = 400, '{"error":"INVALID_MAGNET"}'
        monkeypatch.setattr('utils.blackhole.tracked_request', lambda *a, **kw: resp)
        watch = os.path.join(tmp_dir, 'watch')
        os.makedirs(watch)
        w = BlackholeWatcher(watch, 'key', 'torbox', completed_dir=os.path.join(tmp_dir, 'c'))
        name = 'Movie.2026.1080p.WEB.x264-GRP.magnet'
        path = os.path.join(watch, name)
        with open(path, 'w') as f:
            f.write('magnet:?xt=urn:btih:' + 'a' * 40)
        failed = os.path.join(watch, 'failed', name)
        counts = []
        for _ in range(MAX_RETRIES + 1):
            if os.path.exists(path):
                w._process_file(path)
            counts.append(RetryMeta.read(failed)[0])
            # make the backoff elapse, then let the retry pass run
            data = RetryMeta._load_raw(failed)
            data['last_attempt'] = 0
            RetryMeta._save_raw(failed, data)
            w._retry_failed()
        assert counts == [1, 2, 3, 3]
        assert os.path.exists(failed) and not os.path.exists(path)

    def test_orphan_sidecar_swept_from_watch_dir(self, tmp_dir):
        from utils.blackhole import RetryMeta
        watch = os.path.join(tmp_dir, 'watch')
        os.makedirs(os.path.join(watch, 'radarr'))
        w = BlackholeWatcher(watch, 'key', 'torbox', completed_dir=os.path.join(tmp_dir, 'c'))
        gone = os.path.join(watch, 'radarr', 'Gone.magnet')
        kept = os.path.join(watch, 'radarr', 'Kept.magnet')
        RetryMeta.write(gone, 2)
        RetryMeta.write(kept, 2)
        with open(kept, 'w') as f:
            f.write('magnet:?xt=urn:btih:' + 'b' * 40)
        os.utime(kept, (time.time(), time.time()))   # too fresh to process
        w._scan()
        assert not os.path.exists(RetryMeta.meta_path(gone))
        assert os.path.exists(RetryMeta.meta_path(kept))


class TestSymlinkConstants:

    def test_media_extensions_include_common_video(self):
        """MEDIA_EXTENSIONS should include common video formats."""
        for ext in ['.mkv', '.mp4', '.avi', '.ts', '.webm']:
            assert ext in MEDIA_EXTENSIONS

    def test_media_extensions_exclude_non_video(self):
        """MEDIA_EXTENSIONS should not include non-video formats."""
        for ext in ['.nfo', '.txt', '.jpg', '.png', '.srt', '.sub']:
            assert ext not in MEDIA_EXTENSIONS

    def test_mount_categories(self):
        """MOUNT_CATEGORIES should include the standard Zurg categories."""
        assert 'shows' in MOUNT_CATEGORIES
        assert 'movies' in MOUNT_CATEGORIES
        assert 'anime' in MOUNT_CATEGORIES


class TestExtractTorrentId:

    def test_realdebrid_string_id(self):
        """RD returns torrent_id as a plain string."""
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        assert watcher._extract_torrent_id('TGLXHJIH2IFL6') == 'TGLXHJIH2IFL6'

    def test_alldebrid_json_response(self):
        """AD returns full JSON; extract magnet ID."""
        watcher = BlackholeWatcher('/tmp', 'key', 'alldebrid')
        result = {'data': {'magnets': [{'id': 12345}]}}
        assert watcher._extract_torrent_id(result) == '12345'

    def test_torbox_json_response(self):
        """TorBox returns full JSON; extract torrent_id."""
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        result = {'data': {'torrent_id': 67890}}
        assert watcher._extract_torrent_id(result) == '67890'

    def test_torbox_fallback_to_id(self):
        """TorBox should fallback to 'id' if 'torrent_id' is missing."""
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        result = {'data': {'id': 11111}}
        assert watcher._extract_torrent_id(result) == '11111'

    def test_alldebrid_malformed_response(self):
        """Should return None for malformed AD response."""
        watcher = BlackholeWatcher('/tmp', 'key', 'alldebrid')
        assert watcher._extract_torrent_id({}) is None
        assert watcher._extract_torrent_id({'data': {}}) is None

    def test_torbox_malformed_response(self):
        """Should return None for malformed TorBox response."""
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        # Empty data with no torrent_id or id returns empty string which is falsy
        result = watcher._extract_torrent_id({'data': {}})
        assert not result  # empty string or None


class TestFindOnMount:

    @pytest.fixture(autouse=True)
    def _flat_mount_root(self, monkeypatch):
        # These tests pass the mount root itself as rclone_mount; with
        # RCLONE_MOUNT_NAME set (the resolver applies its 'zurgarr'
        # default) the search would look under <root>/zurgarr instead.
        monkeypatch.delenv('RCLONE_MOUNT_NAME', raising=False)
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_folder_refresh_ts', {})
        monkeypatch.setattr(bh, '_folder_refresh_last', float('-inf'))

    @staticmethod
    def _video(folder):
        open(os.path.join(folder, 'video.mkv'), 'w').close()

    def test_finds_in_shows(self, tmp_dir):
        """Should find content in the shows category."""
        shows_dir = os.path.join(tmp_dir, 'shows', 'My.Show.S01')
        os.makedirs(shows_dir)
        with open(os.path.join(shows_dir, 'ep01.mkv'), 'w') as f:
            f.write('video')

        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount('My.Show.S01')
        assert path == shows_dir
        assert category == 'shows'
        assert matched == 'My.Show.S01'

    def test_finds_in_movies(self, tmp_dir):
        """Should find content in the movies category."""
        movies_dir = os.path.join(tmp_dir, 'movies', 'My.Movie.2024')
        os.makedirs(movies_dir)

        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount('My.Movie.2024')
        assert path == movies_dir
        assert category == 'movies'
        assert matched == 'My.Movie.2024'

    def test_finds_in_anime(self, tmp_dir):
        """Should find content in the anime category."""
        anime_dir = os.path.join(tmp_dir, 'anime', 'My.Anime.S01')
        os.makedirs(anime_dir)

        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount('My.Anime.S01')
        assert path == anime_dir
        assert category == 'anime'
        assert matched == 'My.Anime.S01'

    def test_fallback_to_all(self, tmp_dir):
        """Should fall back to __all__ if not in categorized dirs."""
        all_dir = os.path.join(tmp_dir, '__all__', 'Random.Content')
        os.makedirs(all_dir)

        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount('Random.Content')
        assert path == all_dir
        assert category == '__all__'
        assert matched == 'Random.Content'

    def test_not_found(self, tmp_dir):
        """Should return (None, None, None) when content is not on mount."""
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount('Nonexistent.Release')
        assert path is None
        assert category is None
        assert matched is None

    def test_prefers_categorized_over_all(self, tmp_dir):
        """Categorized dirs should be checked before __all__."""
        # Create in both shows and __all__
        for cat in ['shows', '__all__']:
            d = os.path.join(tmp_dir, cat, 'My.Show.S01')
            os.makedirs(d)

        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount('My.Show.S01')
        assert category == 'shows'
        assert matched == 'My.Show.S01'

    def test_strips_video_extension(self, tmp_dir):
        """Should find folder when release name has video extension that Zurg strips."""
        # Zurg creates folder without .mkv extension
        shows_dir = os.path.join(tmp_dir, 'shows', 'Bad.Monkey.S01E01.1080p')
        os.makedirs(shows_dir)
        with open(os.path.join(shows_dir, 'Bad.Monkey.S01E01.1080p.mkv'), 'w') as f:
            f.write('video')

        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid', rclone_mount=tmp_dir)
        # RD returns filename WITH .mkv extension
        path, category, matched = watcher._find_on_mount('Bad.Monkey.S01E01.1080p.mkv')
        assert path == shows_dir
        assert category == 'shows'
        assert matched == 'Bad.Monkey.S01E01.1080p'

    def test_prefers_exact_name_over_stripped(self, tmp_dir):
        """Should prefer exact name match over extension-stripped match."""
        # Both exist: exact match (with .mkv in folder name) and stripped
        exact_dir = os.path.join(tmp_dir, 'shows', 'Release.Name.mkv')
        stripped_dir = os.path.join(tmp_dir, 'shows', 'Release.Name')
        os.makedirs(exact_dir)
        os.makedirs(stripped_dir)

        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount('Release.Name.mkv')
        assert path == exact_dir
        assert matched == 'Release.Name.mkv'

    def test_no_strip_for_non_media_extension(self, tmp_dir):
        """Should not strip non-media extensions like .nfo."""
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount('Release.Name.nfo')
        assert path is None
        assert matched is None

    def test_torbox_flat_mount(self, tmp_dir):
        """TorBox's WebDAV mount has no category subdirs — search the bare root."""
        # TB mount layout: /<rclone_mount>/torbox/<release_name>
        tb_mount = os.path.join(tmp_dir, 'torbox')
        release_dir = os.path.join(tb_mount, 'Show.S01E01.1080p-FLUX')
        os.makedirs(release_dir)
        self._video(release_dir)

        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount('Show.S01E01.1080p-FLUX', debrid='torbox')
        assert path == release_dir
        assert category == ''  # Flat layout — no category subdivision
        assert matched == 'Show.S01E01.1080p-FLUX'

    def test_torbox_folder_without_a_video_is_not_on_the_mount_yet(self, tmp_dir, monkeypatch):
        """TorBox lists a release folder minutes before its files (Greyhound,
        2026-10-29: empty for ~10 min) — the folder alone isn't arrival, and
        the cached empty listing must be re-read, not kept for the 2h
        dir-cache."""
        import utils.rclone_rc as rc
        relisted = []
        monkeypatch.setattr(rc, 'refresh_dir', lambda d='', **k: relisted.append(d) or True)
        name = 'Greyhound (2020) [1080p] [WEBRip] [5.1] [YTS.MX]'
        release_dir = os.path.join(tmp_dir, 'torbox', name)
        os.makedirs(os.path.join(release_dir, 'Subs'))
        open(os.path.join(release_dir, 'Subs', 'English.eng.srt'), 'w').close()

        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        assert watcher._find_on_mount(name, debrid='torbox') == (None, None, None)
        assert relisted == [name]

        open(os.path.join(release_dir, 'Greyhound.2020.1080p.WEBRip.mp4'), 'w').close()
        assert watcher._find_on_mount(name, debrid='torbox') == (release_dir, '', name)

    def test_torbox_video_one_level_down_counts(self, tmp_dir):
        name = 'Show.S01.1080p-GRP'
        nested = os.path.join(tmp_dir, 'torbox', name, 'Show.S01.1080p-GRP')
        os.makedirs(nested)
        open(os.path.join(nested, 'Show.S01E01.mkv'), 'w').close()
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        assert watcher._find_on_mount(name, debrid='torbox')[0] == os.path.join(tmp_dir, 'torbox', name)

    def test_torbox_empty_folder_relist_is_spaced_out(self, tmp_dir, monkeypatch):
        """Every waiting loop polls every few seconds — one re-list of the
        folder per refresh interval, not one per poll."""
        import utils.rclone_rc as rc
        relisted = []
        monkeypatch.setattr(rc, 'refresh_dir', lambda d='', **k: relisted.append(d) or True)
        name = 'Empty.Release.2020.1080p-GRP'
        os.makedirs(os.path.join(tmp_dir, 'torbox', name))
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        for _ in range(3):
            watcher._find_on_mount(name, debrid='torbox')
        assert relisted == [name]

    def test_torbox_fuzzy_match_without_a_video_waits_too(self, tmp_dir, monkeypatch):
        import utils.rclone_rc as rc
        relisted = []
        monkeypatch.setattr(rc, 'refresh_dir', lambda d='', **k: relisted.append(d) or True)
        folder = '[scraper.to] My Show S01E01 1080p WEB-DL-FLUX [TGx]'
        os.makedirs(os.path.join(tmp_dir, 'torbox', folder))
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        assert watcher._find_on_mount('My Show S01E01 1080p WEB-DL-FLUX [TGx]',
                                      debrid='torbox') == (None, None, None)
        assert relisted == [folder]

    def test_torbox_video_deep_in_a_box_set_counts(self, tmp_dir):
        """Linking walks the whole tree; arrival must too (a complete-series
        pack: Wrapper/Show/Season 1/Disc 1/*.mkv)."""
        name = 'Show.Complete.Series'
        deep = os.path.join(tmp_dir, 'torbox', name, 'Show', 'Season 1', 'Disc 1')
        os.makedirs(deep)
        self._video(deep)
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        assert watcher._find_on_mount(name, debrid='torbox')[0] == os.path.join(tmp_dir, 'torbox', name)

    def test_torbox_sample_alone_is_not_arrival(self, tmp_dir, monkeypatch):
        """Linking skips samples — a folder holding only one hasn't arrived."""
        import utils.rclone_rc as rc
        monkeypatch.setattr(rc, 'refresh_dir', lambda d='', **k: True)
        name = 'Movie.2020.1080p-GRP'
        sample = os.path.join(tmp_dir, 'torbox', name, 'Sample')
        os.makedirs(sample)
        open(os.path.join(sample, 'movie-sample.mkv'), 'w').close()
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        assert watcher._find_on_mount(name, debrid='torbox') == (None, None, None)

    def test_torbox_empty_first_candidate_doesnt_hide_the_real_folder(self, tmp_dir, monkeypatch):
        """An empty folder under the API display name (a leftover, or a
        placeholder) must not stop the lookup trying the torrent's real
        folder name."""
        import utils.rclone_rc as rc
        monkeypatch.setattr(rc, 'refresh_dir', lambda d='', **k: True)
        tb = os.path.join(tmp_dir, 'torbox')
        os.makedirs(os.path.join(tb, 'API Display Name'))
        real = os.path.join(tb, 'Real.Info.Name.2020')
        os.makedirs(real)
        self._video(real)
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        assert watcher._find_on_mount('API Display Name', debrid='torbox',
                                      file_names=['Real.Info.Name.2020/video.mkv']) == \
            (real, '', 'Real.Info.Name.2020')

    def test_torbox_relist_is_torbox_only_and_reaches_subfolders(self, tmp_dir, monkeypatch):
        """The folder exists only on the TorBox mount; and a subfolder the
        mount cached empty (Season 01/ shown before its files) needs
        re-reading too."""
        import utils.rclone_rc as rc
        from utils import boot_layout
        calls = []
        monkeypatch.setattr(rc, 'refresh_dir', lambda d='', **k: calls.append((d, k)) or True)
        name = 'Show.S01.1080p-GRP'
        os.makedirs(os.path.join(tmp_dir, 'torbox', name, 'Season 01'))
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        watcher._find_on_mount(name, debrid='torbox')
        assert calls == [(name, {'recursive': True,
                                 'only_mounts': {boot_layout.torbox_mount_name()}})]

    def test_torbox_strips_indexer_prefix(self, tmp_dir):
        """TB API ``data.name`` sometimes has a leading ``[indexer.to] ``
        prefix the actual mount folder doesn't — strip it for the lookup.

        Regression: live grab of Landman S02E01 — TB API returned
        ``[bitsearch.to] www.UIndex.org    -    Landman ...`` but mount
        folder was ``www.UIndex.org    -    Landman ...``.
        """
        tb_mount = os.path.join(tmp_dir, 'torbox')
        # Mount folder has NO indexer prefix
        release_dir = os.path.join(
            tb_mount,
            'www.UIndex.org    -    Landman S02E01 Death and a Sunset 1080p AMZN WEB-DL DDP5 1 H 264-FLUX'
        )
        os.makedirs(release_dir)
        self._video(release_dir)

        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        # API returns name WITH the leading bracket prefix
        api_name = '[bitsearch.to] www.UIndex.org    -    Landman S02E01 Death and a Sunset 1080p AMZN WEB-DL DDP5 1 H 264-FLUX'
        path, category, matched = watcher._find_on_mount(api_name, debrid='torbox')
        assert path == release_dir
        assert category == ''
        # matched is the actual folder name on the mount (without prefix)
        assert matched == 'www.UIndex.org    -    Landman S02E01 Death and a Sunset 1080p AMZN WEB-DL DDP5 1 H 264-FLUX'

    def test_torbox_fuzzy_listdir_fallback(self, tmp_dir):
        """When exact + leading-bracket-strip both miss, walk the mount
        and fuzzy-norm-match against folder names. Handles the inverse
        case: mount has a leading bracket the API name dropped.
        """
        tb_mount = os.path.join(tmp_dir, 'torbox')
        # Mount has leading [indexer] that API name dropped
        release_dir = os.path.join(
            tb_mount,
            '[scraper.to] My Show S01E01 1080p WEB-DL-FLUX [TGx]'
        )
        os.makedirs(release_dir)
        self._video(release_dir)

        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        api_name = 'My Show S01E01 1080p WEB-DL-FLUX [TGx]'
        path, category, matched = watcher._find_on_mount(api_name, debrid='torbox')
        assert path == release_dir
        assert category == ''
        # matched is the folder name that exists on the mount
        assert matched == '[scraper.to] My Show S01E01 1080p WEB-DL-FLUX [TGx]'

    def test_torbox_not_found_when_no_match(self, tmp_dir):
        """No match anywhere on TB mount returns (None, None, None)."""
        tb_mount = os.path.join(tmp_dir, 'torbox')
        os.makedirs(tb_mount)
        os.makedirs(os.path.join(tb_mount, 'Other.Release.S01E01-NTb'))

        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount('Something.Else.S05E10-XYZ', debrid='torbox')
        assert path is None
        assert category is None
        assert matched is None

    def test_torbox_fuzzy_match_refuses_ambiguous(self, tmp_dir):
        """If multiple TB mount folders fuzzy-match, refuse to guess."""
        tb_mount = os.path.join(tmp_dir, 'torbox')
        # Two folders that norm to the same fuzzy key after leading-bracket strip
        os.makedirs(os.path.join(tb_mount, '[a.to] Show S01E01 GROUP'))
        os.makedirs(os.path.join(tb_mount, '[b.to] Show S01E01 GROUP'))

        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount('Show S01E01 GROUP', debrid='torbox')
        # Exact-path probes miss (both candidates have brackets); fuzzy
        # finds two matches → refuses.
        assert path is None
        assert category is None
        assert matched is None

    @pytest.mark.parametrize('hostile', [
        '/etc',
        '/etc/passwd',
        '../../etc',
        '..',
        '.',
        'foo/../bar',
        'a/b',
        '',
        'name\x00with\x00nul',
    ])
    def test_torbox_rejects_path_traversal_candidates(self, tmp_dir, hostile):
        """Adversarial release-name candidates must NEVER escape mount_path.

        ``os.path.join('/mnt/tb', '/etc')`` collapses to ``'/etc'`` because
        the absolute right-side argument resets the join — a TB ``data.name``
        field that an uploader chose as ``/etc`` would otherwise make
        ``os.path.isdir`` return True for the real ``/etc`` and walk it as
        the symlink-source tree. ``..`` segments are equally dangerous.
        Regression guard for the CRITICAL bug-hunter finding.
        """
        tb_mount = os.path.join(tmp_dir, 'torbox')
        os.makedirs(tb_mount)
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount(hostile, debrid='torbox')
        assert path is None
        assert category is None
        assert matched is None

    @pytest.mark.parametrize('hostile', [
        '/etc',
        '../../etc',
        '..',
        'a/b',
    ])
    def test_rd_mount_rejects_path_traversal_candidates(self, tmp_dir, hostile):
        """Same path-traversal guard applies to the Zurg (RD/AD) branch."""
        os.makedirs(os.path.join(tmp_dir, 'shows'))
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid', rclone_mount=tmp_dir)
        path, category, matched = watcher._find_on_mount(hostile)
        assert path is None
        assert category is None
        assert matched is None


class TestCreateSymlinks:

    def _make_watcher(self, tmp_dir):
        """Create a watcher configured for symlink testing."""
        completed = os.path.join(tmp_dir, 'completed')
        mount = os.path.join(tmp_dir, 'mount')
        os.makedirs(completed)
        os.makedirs(mount)
        watcher = BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'key', 'realdebrid',
            symlink_enabled=True,
            completed_dir=completed,
            rclone_mount=mount,
            symlink_target_base='/mnt/debrid',
        )
        return watcher, completed, mount

    def test_creates_symlinks_for_media_files(self, tmp_dir):
        """Should create symlinks only for media files."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        # Create mock content on mount
        release = 'My.Show.S01E01'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        for name in ['episode.mkv', 'episode.nfo', 'poster.jpg', 'sample.mkv']:
            with open(os.path.join(release_dir, name), 'w') as f:
                f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir)
        # Only episode.mkv — sample.mkv is skipped, .nfo and .jpg are non-media
        assert count == 1

        symlink = os.path.join(completed, release, 'episode.mkv')
        assert os.path.islink(symlink)
        target = os.readlink(symlink)
        assert target == f'/mnt/debrid/shows/{release}/episode.mkv'

    def test_skips_sample_files(self, tmp_dir):
        """Files with 'sample' in the name should be skipped."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Movie.2024'
        release_dir = os.path.join(mount, 'movies', release)
        os.makedirs(release_dir)
        for name in ['Movie.2024.mkv', 'Sample.mkv', 'movie-sample.mp4']:
            with open(os.path.join(release_dir, name), 'w') as f:
                f.write('data')

        count = watcher._create_symlinks(release, 'movies', release_dir)
        assert count == 1  # Only Movie.2024.mkv

    def test_skips_existing_symlinks(self, tmp_dir):
        """Should not recreate existing symlinks."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Movie.2024'
        release_dir = os.path.join(mount, 'movies', release)
        os.makedirs(release_dir)
        with open(os.path.join(release_dir, 'movie.mkv'), 'w') as f:
            f.write('data')

        # Create first time
        count1 = watcher._create_symlinks(release, 'movies', release_dir)
        assert count1 == 1

        # Try again — should skip existing
        count2 = watcher._create_symlinks(release, 'movies', release_dir)
        assert count2 == 0

    def test_handles_nested_directories(self, tmp_dir):
        """Should handle files in subdirectories within a release."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Show.S01.Complete'
        release_dir = os.path.join(mount, 'shows', release)
        sub = os.path.join(release_dir, 'Season 01')
        os.makedirs(sub)
        with open(os.path.join(sub, 'S01E01.mkv'), 'w') as f:
            f.write('data')
        with open(os.path.join(sub, 'S01E02.mkv'), 'w') as f:
            f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir)
        assert count == 2

        symlink = os.path.join(completed, release, 'Season 01', 'S01E01.mkv')
        assert os.path.islink(symlink)
        target = os.readlink(symlink)
        assert target == f'/mnt/debrid/shows/{release}/Season 01/S01E01.mkv'

    def test_symlink_target_uses_configured_base(self, tmp_dir):
        """Symlink targets should use the configured target base path."""
        completed = os.path.join(tmp_dir, 'completed')
        mount = os.path.join(tmp_dir, 'mount')
        os.makedirs(completed)
        os.makedirs(mount)
        watcher = BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'key', 'realdebrid',
            symlink_enabled=True,
            completed_dir=completed,
            rclone_mount=mount,
            symlink_target_base='/custom/path',
        )

        release = 'Movie.2024'
        release_dir = os.path.join(mount, 'movies', release)
        os.makedirs(release_dir)
        with open(os.path.join(release_dir, 'movie.mp4'), 'w') as f:
            f.write('data')

        watcher._create_symlinks(release, 'movies', release_dir)
        target = os.readlink(os.path.join(completed, release, 'movie.mp4'))
        assert target.startswith('/custom/path/')

    def test_path_traversal_blocked(self, tmp_dir):
        """Release names with path traversal should be handled safely."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Normal.Release'
        release_dir = os.path.join(mount, 'movies', release)
        # Create a file with a path-traversal relative path
        sub = os.path.join(release_dir, '..', '..', 'escape')
        os.makedirs(sub, exist_ok=True)
        with open(os.path.join(sub, 'evil.mkv'), 'w') as f:
            f.write('data')

        # The traversal should be caught by the guard
        count = watcher._create_symlinks(release, 'movies', release_dir)
        # Should not create symlinks outside the completed release dir
        assert not os.path.exists(os.path.join(completed, 'escape'))


class TestIsObfuscatedName:

    def test_hex_folder_with_tracker_tag_is_obfuscated(self):
        from utils.blackhole import is_obfuscated_name
        assert is_obfuscated_name('1f9da83faaf847949e043d0dae9684aa[eztv.re]')
        assert is_obfuscated_name('050bd19ee9934249a2ce4c9762c0d710[EZTVx.to]')

    def test_hex_media_file_is_obfuscated(self):
        from utils.blackhole import is_obfuscated_name
        assert is_obfuscated_name('1f9da83faaf847949e043d0dae9684aa[eztv.re].mkv')

    def test_hex_magnet_file_is_obfuscated(self):
        from utils.blackhole import is_obfuscated_name
        assert is_obfuscated_name('06bc5039b73b477f83c1e6750991d607[EZTVx.to].magnet')

    def test_bare_hex_is_obfuscated(self):
        from utils.blackhole import is_obfuscated_name
        assert is_obfuscated_name('050bd19ee9934249a2ce4c9762c0d710')

    def test_real_release_is_not_obfuscated(self):
        from utils.blackhole import is_obfuscated_name
        assert not is_obfuscated_name(
            'What We Do in the Shadows S05E03 1080p DSNP WEB-DL DDP5 1 H 264-NTb')
        assert not is_obfuscated_name('Movie.2024.1080p.BluRay.x264-GROUP')
        assert not is_obfuscated_name('My.Show.S01E01.mkv')

    def test_short_hex_is_not_obfuscated(self):
        # Below the 16-char floor — could be a legit short title fragment.
        from utils.blackhole import is_obfuscated_name
        assert not is_obfuscated_name('deadbeef')

    def test_empty_and_none_are_not_obfuscated(self):
        from utils.blackhole import is_obfuscated_name
        assert not is_obfuscated_name('')
        assert not is_obfuscated_name(None)


class TestCreateSymlinksObfuscated:

    def _make_watcher(self, tmp_dir):
        completed = os.path.join(tmp_dir, 'completed')
        mount = os.path.join(tmp_dir, 'mount')
        os.makedirs(completed)
        os.makedirs(mount)
        watcher = BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'key', 'realdebrid',
            symlink_enabled=True,
            completed_dir=completed,
            rclone_mount=mount,
            symlink_target_base='/mnt/debrid',
        )
        return watcher, completed, mount

    def test_obfuscated_payload_uses_display_name(self, tmp_dir):
        """Hex mount folder + single hex media file: completed dir and link
        basename take the display name; target keeps the hex mount name."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        matched = '1f9da83faaf847949e043d0dae9684aa[eztv.re]'
        release_dir = os.path.join(mount, matched)
        os.makedirs(release_dir)
        with open(os.path.join(release_dir, matched + '.mkv'), 'w') as f:
            f.write('data')

        display = 'What We Do in the Shadows S05E03 1080p DSNP WEB-DL DDP5 1 H 264-NTb'
        count = watcher._create_symlinks(matched, '', release_dir, display_name=display)
        assert count == 1

        symlink = os.path.join(completed, display, display + '.mkv')
        assert os.path.islink(symlink)
        # Target still points at the real (hex) mount folder + file
        target = os.readlink(symlink)
        assert target == f'/mnt/debrid/{matched}/{matched}.mkv'

    def test_non_obfuscated_ignores_display_name(self, tmp_dir):
        """A normal release name must keep its own folder/file names even
        when a display_name is passed."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'My.Show.S01E01.1080p-GROUP'
        release_dir = os.path.join(mount, release)
        os.makedirs(release_dir)
        with open(os.path.join(release_dir, 'episode.mkv'), 'w') as f:
            f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir,
                                         display_name='Something Else')
        assert count == 1
        assert os.path.islink(os.path.join(completed, release, 'episode.mkv'))

    def test_obfuscated_multi_file_keeps_original_basenames(self, tmp_dir):
        """When the payload has >1 media file we can't safely rename any single
        one to the release title — completed dir is renamed, files are not."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        matched = 'abcdef0123456789abcdef0123456789[eztv.re]'
        release_dir = os.path.join(mount, matched)
        os.makedirs(release_dir)
        for name in ['aaaa1111bbbb2222aaaa1111bbbb2222.mkv',
                     'cccc3333dddd4444cccc3333dddd4444.mkv']:
            with open(os.path.join(release_dir, name), 'w') as f:
                f.write('data')

        display = 'Some Show S01 1080p WEB-DL-GRP'
        count = watcher._create_symlinks(matched, '', release_dir, display_name=display)
        assert count == 2
        # Dir renamed to display; files keep their (hex) basenames
        assert os.path.isdir(os.path.join(completed, display))
        assert os.path.islink(os.path.join(
            completed, display, 'aaaa1111bbbb2222aaaa1111bbbb2222.mkv'))

    def test_obfuscated_multiseason_uses_display_name_for_season_dirs(self, tmp_dir):
        """Obfuscated mount folder + season-parseable files + multi-season
        display name: per-season completed dirs must be built from the
        display name (so Sonarr parses them), targets from the hex folder."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        matched = 'abcdef0123456789abcdef0123456789[eztv.re]'
        release_dir = os.path.join(mount, matched)
        os.makedirs(release_dir)
        # Real season/episode names inside a hex folder (partial obfuscation).
        for name in ['Show.S01E01.mkv', 'Show.S02E01.mkv']:
            with open(os.path.join(release_dir, name), 'w') as f:
                f.write('data')

        display = 'Show.S01-S02.1080p.WEB-DL-GRP'
        count = watcher._create_symlinks(matched, '', release_dir, display_name=display)
        assert count == 2
        # Season dirs derive from the display name, not the hex folder.
        s1 = os.path.join(completed, 'Show.S01.1080p.WEB-DL-GRP', 'Show.S01E01.mkv')
        s2 = os.path.join(completed, 'Show.S02.1080p.WEB-DL-GRP', 'Show.S02E01.mkv')
        assert os.path.islink(s1)
        assert os.path.islink(s2)
        # Target still points at the real (hex) mount folder.
        assert os.readlink(s1) == f'/mnt/debrid/{matched}/Show.S01E01.mkv'


class TestAuditReleaseCompleteness:

    def _make_watcher(self, tmp_dir):
        completed = os.path.join(tmp_dir, 'completed')
        mount = os.path.join(tmp_dir, 'mount')
        os.makedirs(completed)
        os.makedirs(mount)
        return BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'key', 'realdebrid',
            symlink_enabled=True,
            completed_dir=completed,
            rclone_mount=mount,
            symlink_target_base='/mnt/debrid',
        )

    def test_obfuscated_payload_skips_audit(self, tmp_dir, monkeypatch):
        """An obfuscated payload's hex file names carry no episode info, so a
        parse-derived 'missing' must NOT trigger blocklist/history/re-search."""
        import utils.blackhole as bh
        watcher = self._make_watcher(tmp_dir)

        matched = '1f9da83faaf847949e043d0dae9684aa[eztv.re]'
        mount_path = os.path.join(tmp_dir, 'mount', matched)
        os.makedirs(mount_path)
        with open(os.path.join(mount_path, matched + '.mkv'), 'w') as f:
            f.write('data')

        events = []
        fake_history = type('H', (), {'log_event': lambda self, *a, **k: events.append((a, k))})()
        blocked = []
        fake_blocklist = type('B', (), {'add': lambda self, *a, **k: blocked.append((a, k))})()
        monkeypatch.setattr(bh, '_history', fake_history, raising=False)
        monkeypatch.setattr(bh, '_blocklist', fake_blocklist, raising=False)

        # filename is the REAL release name (claims S05E03)
        filename = 'What.We.Do.in.the.Shadows.S05E03.1080p.mkv'
        watcher._audit_release_completeness(filename, matched, mount_path, {})

        assert events == []
        assert blocked == []


class TestPendingMonitors:

    def test_add_and_load_pending(self, tmp_dir):
        """Should persist pending monitors to disk."""
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(completed)
        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
        )

        watcher._add_pending('torrent123', 'movie.torrent')
        entries = watcher._load_pending()
        assert len(entries) == 1
        assert entries[0]['torrent_id'] == 'torrent123'
        assert entries[0]['filename'] == 'movie.torrent'
        assert entries[0]['service'] == 'realdebrid'

    def test_add_pending_deduplicates(self, tmp_dir):
        """Should not add duplicate torrent IDs."""
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(completed)
        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
        )

        watcher._add_pending('torrent123', 'movie.torrent')
        watcher._add_pending('torrent123', 'movie.torrent')
        entries = watcher._load_pending()
        assert len(entries) == 1

    def test_remove_pending(self, tmp_dir):
        """Should remove a specific torrent from pending."""
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(completed)
        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
        )

        watcher._add_pending('torrent1', 'file1.torrent')
        watcher._add_pending('torrent2', 'file2.torrent')
        watcher._remove_pending('torrent1')
        entries = watcher._load_pending()
        assert len(entries) == 1
        assert entries[0]['torrent_id'] == 'torrent2'

    def test_load_pending_missing_file(self, tmp_dir):
        """Should return empty list when no pending file exists."""
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(completed)
        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
        )
        assert watcher._load_pending() == []

    def test_load_pending_corrupt_file(self, tmp_dir):
        """Should return empty list for corrupt pending file."""
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(completed)
        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
        )
        with open(watcher._pending_file, 'w') as f:
            f.write('not valid json')
        assert watcher._load_pending() == []

    def test_pending_file_in_completed_dir(self, tmp_dir):
        """Pending file should be stored in completed_dir, not watch_dir."""
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(completed)
        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
        )
        assert watcher._pending_file.startswith(completed)


class TestSymlinkCleanup:

    def test_repairs_a_stranded_fast_lane_link(self, tmp_dir, monkeypatch):
        completed = os.path.join(tmp_dir, 'completed')
        release_dir = os.path.join(completed, 'Rel')
        os.makedirs(release_dir)
        link = os.path.join(release_dir, 'e.mkv')
        os.symlink('/mnt/debrid_torbox_fast/Rel/e.mkv', link)
        real = os.path.join(tmp_dir, 'real.mkv')
        open(real, 'w').close()
        monkeypatch.setattr('utils.fast_lane.protected', lambda t: False)
        monkeypatch.setattr('utils.fast_lane.repair_target',
                            lambda t: real if t.startswith('/mnt/debrid_torbox_fast/') else None)
        watcher = BlackholeWatcher(tmp_dir, 'key', 'torbox', symlink_enabled=True,
                                   completed_dir=completed)
        watcher._cleanup_symlinks()
        assert os.readlink(link) == real

    def test_keeps_a_fast_lane_link_while_its_torrent_is_in_the_lane(self, tmp_dir, monkeypatch):
        """Its target is a host path that doesn't exist in the container:
        checked as is, every link Radarr/Sonarr are about to import would
        look broken."""
        completed = os.path.join(tmp_dir, 'completed')
        release_dir = os.path.join(completed, 'Rel')
        os.makedirs(release_dir)
        link = os.path.join(release_dir, 'e.mkv')
        os.symlink('/mnt/debrid_torbox_fast/Rel/e.mkv', link)
        monkeypatch.setattr('utils.fast_lane.protected',
                            lambda t: t.startswith('/mnt/debrid_torbox_fast/Rel/'))
        watcher = BlackholeWatcher(tmp_dir, 'key', 'torbox', symlink_enabled=True,
                                   completed_dir=completed)
        watcher._cleanup_symlinks()
        assert os.path.islink(link)


    def test_removes_broken_symlinks(self, tmp_dir):
        """Should remove symlinks whose targets no longer exist."""
        completed = os.path.join(tmp_dir, 'completed')
        release_dir = os.path.join(completed, 'Old.Release')
        os.makedirs(release_dir)

        # Create a broken symlink
        symlink = os.path.join(release_dir, 'episode.mkv')
        os.symlink('/nonexistent/path/episode.mkv', symlink)
        assert os.path.islink(symlink)
        assert not os.path.exists(symlink)  # broken

        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
        )
        watcher._cleanup_symlinks()

        # Broken symlink should be removed, and empty dir cleaned up
        assert not os.path.islink(symlink)
        assert not os.path.exists(release_dir)

    def test_preserves_valid_symlinks(self, tmp_dir):
        """Should not remove directories with valid symlinks."""
        completed = os.path.join(tmp_dir, 'completed')
        release_dir = os.path.join(completed, 'Good.Release')
        os.makedirs(release_dir)

        # Create a valid symlink target
        target_file = os.path.join(tmp_dir, 'real_file.mkv')
        with open(target_file, 'w') as f:
            f.write('video data')

        symlink = os.path.join(release_dir, 'episode.mkv')
        os.symlink(target_file, symlink)
        assert os.path.exists(symlink)

        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
            symlink_max_age=0,  # Disable age-based cleanup
        )
        watcher._cleanup_symlinks()

        assert os.path.islink(symlink)
        assert os.path.isdir(release_dir)

    def test_age_based_cleanup(self, tmp_dir):
        """Should remove directories older than max age."""
        completed = os.path.join(tmp_dir, 'completed')
        release_dir = os.path.join(completed, 'Old.Release')
        os.makedirs(release_dir)

        # Create a valid symlink
        target_file = os.path.join(tmp_dir, 'real_file.mkv')
        with open(target_file, 'w') as f:
            f.write('data')
        symlink = os.path.join(release_dir, 'ep.mkv')
        os.symlink(target_file, symlink)

        # Set mtime to 100 hours ago
        old_time = time.time() - (100 * 3600)
        os.utime(release_dir, (old_time, old_time))

        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
            symlink_max_age=72,  # 72 hours
        )
        watcher._cleanup_symlinks()

        assert not os.path.exists(release_dir)

    def test_age_zero_disables_age_cleanup(self, tmp_dir):
        """symlink_max_age=0 should disable age-based removal."""
        completed = os.path.join(tmp_dir, 'completed')
        release_dir = os.path.join(completed, 'Old.Release')
        os.makedirs(release_dir)

        target_file = os.path.join(tmp_dir, 'real_file.mkv')
        with open(target_file, 'w') as f:
            f.write('data')
        symlink = os.path.join(release_dir, 'ep.mkv')
        os.symlink(target_file, symlink)

        # Set very old mtime
        old_time = time.time() - (1000 * 3600)
        os.utime(release_dir, (old_time, old_time))

        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
            symlink_max_age=0,
        )
        watcher._cleanup_symlinks()

        assert os.path.exists(release_dir)

    def test_cleanup_skipped_when_disabled(self, tmp_dir):
        """Cleanup should do nothing when symlinks are disabled."""
        watcher = BlackholeWatcher(tmp_dir, 'key', 'realdebrid', symlink_enabled=False)
        # Should not raise even with no completed_dir
        watcher._cleanup_symlinks()


class TestTorrentStatusHelpers:

    def test_is_torrent_ready_realdebrid(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        assert watcher._is_torrent_ready('downloaded') is True
        assert watcher._is_torrent_ready('downloading') is False
        assert watcher._is_torrent_ready('queued') is False

    def test_is_torrent_ready_alldebrid(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'alldebrid')
        assert watcher._is_torrent_ready('Ready') is True
        assert watcher._is_torrent_ready('Downloading') is False

    def test_is_torrent_ready_torbox(self):
        """TB returns ``cached`` for instant cache hits (the dominant
        case under plan 39 cache_aware routing — every TB-routed grab
        is cache-positive at probe time), ``completed`` for torrents
        that went through a full BT cycle, and ``uploading`` for the
        post-download seeding phase.  All three indicate the file is
        on TB storage and reachable via WebDAV, so the blackhole
        should stop polling and proceed to symlink creation.

        Pre-fix this checked only ``status == 'completed'`` — every
        cached TB grab timed out at ``mount_poll_timeout`` (default
        300s) and got auto-blocklisted as 'Uncached on debrid (timed
        out)', even though the file was ready immediately."""
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        # Ready states — all three must be accepted.
        assert watcher._is_torrent_ready('completed') is True
        assert watcher._is_torrent_ready('cached') is True
        assert watcher._is_torrent_ready('uploading') is True
        # Not-ready states — file isn't on TB storage yet.
        assert watcher._is_torrent_ready('downloading') is False
        assert watcher._is_torrent_ready('queued') is False
        assert watcher._is_torrent_ready('metadl') is False
        assert watcher._is_torrent_ready('paused') is False
        # Defensive: unknown/garbage strings don't accidentally pass.
        assert watcher._is_torrent_ready('') is False
        assert watcher._is_torrent_ready('something_new') is False

    def test_is_terminal_error_realdebrid(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        assert watcher._is_terminal_error('magnet_error') is True
        assert watcher._is_terminal_error('error') is True
        assert watcher._is_terminal_error('virus') is True
        assert watcher._is_terminal_error('dead') is True
        assert watcher._is_terminal_error('downloading') is False

    def test_is_terminal_error_alldebrid(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'alldebrid')
        assert watcher._is_terminal_error('Error') is True
        assert watcher._is_terminal_error('Ready') is False

    def test_is_terminal_error_torbox(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        assert watcher._is_terminal_error('error') is True
        assert watcher._is_terminal_error('failed') is True
        assert watcher._is_terminal_error('completed') is False


class TestExtractReleaseName:

    def test_realdebrid(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        info = {'filename': 'Landman.S01.1080p'}
        assert watcher._extract_release_name(info) == 'Landman.S01.1080p'

    def test_alldebrid(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'alldebrid')
        info = {'data': {'magnets': {'filename': 'Movie.2024'}}}
        assert watcher._extract_release_name(info) == 'Movie.2024'

    def test_torbox(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        info = {'data': {'name': 'Show.S02'}}
        assert watcher._extract_release_name(info) == 'Show.S02'

    def test_missing_data(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        assert watcher._extract_release_name({}) == ''


class TestWatcherSymlinkInit:

    def test_default_symlink_disabled(self):
        """Symlink should be disabled by default."""
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        assert watcher.symlink_enabled is False

    def test_symlink_config_passed_through(self, tmp_dir):
        """All symlink config should be stored on the watcher."""
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(completed)
        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True,
            completed_dir=completed,
            rclone_mount='/data',
            symlink_target_base='/mnt/debrid',
            mount_poll_timeout=600,
            mount_poll_interval=15,
            symlink_max_age=48,
        )
        assert watcher.symlink_enabled is True
        assert watcher.completed_dir == completed
        assert watcher.rclone_mount == '/data'
        assert watcher.symlink_target_base == '/mnt/debrid'
        assert watcher.mount_poll_timeout == 600
        assert watcher.mount_poll_interval == 15
        assert watcher.symlink_max_age == 48


class TestParseReleaseName:

    def test_tv_episode(self):
        name, season, is_tv = parse_release_name('Bad.Monkey.S01E01.1080p.ATVP.WEB-DL.DDP5.1.H.264-NTb.torrent')
        assert name == 'Bad Monkey'
        assert season == 1
        assert is_tv is True

    def test_tv_season_pack(self):
        name, season, is_tv = parse_release_name('Fargo.S05.COMPLETE.1080p.torrent')
        assert name == 'Fargo'
        assert season == 5
        assert is_tv is True

    def test_tv_with_year(self):
        name, season, is_tv = parse_release_name('Fargo.2014.S03E01.720p.torrent')
        assert name == 'Fargo'
        assert season == 3
        assert is_tv is True

    def test_movie(self):
        name, season, is_tv = parse_release_name('Gattaca.1997.1080p.BluRay.torrent')
        assert name == 'Gattaca'
        assert season is None
        assert is_tv is False

    def test_movie_no_year(self):
        name, season, is_tv = parse_release_name('Some.Movie.1080p.WEB.torrent')
        assert name == 'Some Movie'
        assert season is None
        assert is_tv is False

    def test_magnet_extension(self):
        name, season, is_tv = parse_release_name('Show.S02E05.720p.magnet')
        assert name == 'Show'
        assert season == 2
        assert is_tv is True

    def test_season_at_end(self):
        """S01 at end of name with no episode number."""
        name, season, is_tv = parse_release_name('Some.Show.S01.torrent')
        assert name == 'Some Show'
        assert season == 1
        assert is_tv is True


class TestDirHasVideo:
    """Unit tests for the resolving-video helpers underpinning local dedup."""

    def test_is_resolving_video_real_file(self, tmp_dir):
        p = os.path.join(tmp_dir, 'ep.mkv')
        with open(p, 'w') as f:
            f.write('data')
        assert _is_resolving_video(p) is True

    def test_is_resolving_video_subtitle_rejected(self, tmp_dir):
        p = os.path.join(tmp_dir, 'ep.srt')
        with open(p, 'w') as f:
            f.write('sub')
        assert _is_resolving_video(p) is False

    def test_is_resolving_video_broken_symlink_rejected(self, tmp_dir):
        link = os.path.join(tmp_dir, 'ep.mkv')
        os.symlink(os.path.join(tmp_dir, 'gone.mkv'), link)
        assert _is_resolving_video(link) is False

    def test_dir_has_video_flat_true(self, tmp_dir):
        with open(os.path.join(tmp_dir, 'movie.mp4'), 'w') as f:
            f.write('data')
        assert _dir_has_video(tmp_dir) is True

    def test_dir_has_video_subtitle_only_false(self, tmp_dir):
        with open(os.path.join(tmp_dir, 'movie.srt'), 'w') as f:
            f.write('sub')
        assert _dir_has_video(tmp_dir) is False

    def test_dir_has_video_nonrecursive_ignores_subdir(self, tmp_dir):
        sub = os.path.join(tmp_dir, 'Season 01')
        os.makedirs(sub)
        with open(os.path.join(sub, 'ep.mkv'), 'w') as f:
            f.write('data')
        assert _dir_has_video(tmp_dir, recursive=False) is False

    def test_dir_has_video_recursive_finds_subdir(self, tmp_dir):
        sub = os.path.join(tmp_dir, 'Season 01')
        os.makedirs(sub)
        with open(os.path.join(sub, 'ep.mkv'), 'w') as f:
            f.write('data')
        assert _dir_has_video(tmp_dir, recursive=True) is True

    def test_dir_has_video_recursive_subtitle_only_false(self, tmp_dir):
        sub = os.path.join(tmp_dir, 'Season 01')
        os.makedirs(sub)
        with open(os.path.join(sub, 'ep.srt'), 'w') as f:
            f.write('sub')
        assert _dir_has_video(tmp_dir, recursive=True) is False

    def test_dir_has_video_recursive_depth_bounded(self, tmp_dir):
        """Recursion is one level only — video two levels deep is NOT found."""
        deep = os.path.join(tmp_dir, 'Season 01', 'extras')
        os.makedirs(deep)
        with open(os.path.join(deep, 'ep.mkv'), 'w') as f:
            f.write('data')
        assert _dir_has_video(tmp_dir, recursive=True) is False

    def test_dir_has_video_missing_path_false(self, tmp_dir):
        assert _dir_has_video(os.path.join(tmp_dir, 'nope')) is False

    def test_local_episodes_skips_subtitles(self, tmp_dir):
        with open(os.path.join(tmp_dir, 'Show.S01E01.mkv'), 'w') as f:
            f.write('data')
        with open(os.path.join(tmp_dir, 'Show.S01E02.srt'), 'w') as f:
            f.write('sub')
        assert _local_episodes(tmp_dir) == {1}


class TestCheckLocalLibrary:

    def _make_watcher(self, tmp_dir):
        tv_dir = os.path.join(tmp_dir, 'tv')
        movies_dir = os.path.join(tmp_dir, 'movies')
        os.makedirs(tv_dir)
        os.makedirs(movies_dir)
        watcher = BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'key', 'realdebrid',
            dedup_enabled=True,
            local_library_tv=tv_dir,
            local_library_movies=movies_dir,
        )
        return watcher, tv_dir, movies_dir

    def test_skips_existing_tv_episode(self, tmp_dir):
        """Should skip if the specific episode exists locally."""
        watcher, tv_dir, _ = self._make_watcher(tmp_dir)
        season_dir = os.path.join(tv_dir, 'Fargo (2014)', 'Season 05')
        os.makedirs(season_dir)
        with open(os.path.join(season_dir, 'Fargo (2014) - S05E01 - The Tragedy of the Commons.mkv'), 'w') as f:
            f.write('data')

        assert watcher._check_local_library('Fargo.S05E01.1080p.WEB.torrent') is True

    def test_allows_missing_episode(self, tmp_dir):
        """Should allow if the season exists but the specific episode doesn't."""
        watcher, tv_dir, _ = self._make_watcher(tmp_dir)
        season_dir = os.path.join(tv_dir, 'Fargo (2014)', 'Season 05')
        os.makedirs(season_dir)
        with open(os.path.join(season_dir, 'Fargo (2014) - S05E01 - The Tragedy of the Commons.mkv'), 'w') as f:
            f.write('data')

        # E03 is not present locally — should NOT skip
        assert watcher._check_local_library('Fargo.S05E03.1080p.WEB.torrent') is False

    def test_allows_missing_season(self, tmp_dir):
        """Should allow if the show exists but the season doesn't."""
        watcher, tv_dir, _ = self._make_watcher(tmp_dir)
        season_dir = os.path.join(tv_dir, 'Fargo (2014)', 'Season 01')
        os.makedirs(season_dir)
        with open(os.path.join(season_dir, 'Fargo (2014) - S01E01 - The Crocodiles Dilemma.mkv'), 'w') as f:
            f.write('data')

        assert watcher._check_local_library('Fargo.S05E01.1080p.WEB.torrent') is False

    def test_skips_existing_movie(self, tmp_dir):
        """Should skip if the movie exists locally."""
        watcher, _, movies_dir = self._make_watcher(tmp_dir)
        movie_dir = os.path.join(movies_dir, 'Gattaca (1997)')
        os.makedirs(movie_dir)
        with open(os.path.join(movie_dir, 'Gattaca.mkv'), 'w') as f:
            f.write('data')

        assert watcher._check_local_library('Gattaca.1997.1080p.BluRay.torrent') is True

    def test_allows_missing_movie(self, tmp_dir):
        """Should allow if the movie doesn't exist locally."""
        watcher, _, _ = self._make_watcher(tmp_dir)
        assert watcher._check_local_library('Gattaca.1997.1080p.BluRay.torrent') is False

    def test_skips_punctuation_movie(self, tmp_dir):
        """Apostrophe in the on-disk folder must not defeat dedup.

        parse_release_name strips punctuation from the release side
        (dots→spaces), but arr folders keep it — a strict compare misses
        "Whats Eating Gilbert Grape" vs "What's Eating Gilbert Grape (1993)"
        and lets a duplicate import through.
        """
        watcher, _, movies_dir = self._make_watcher(tmp_dir)
        movie_dir = os.path.join(movies_dir, "What's Eating Gilbert Grape (1993)")
        os.makedirs(movie_dir)
        with open(os.path.join(movie_dir, 'movie.mkv'), 'w') as f:
            f.write('data')

        assert watcher._check_local_library(
            'Whats.Eating.Gilbert.Grape.1993.1080p.BluRay.torrent') is True

    def test_skips_punctuation_tv_episode(self, tmp_dir):
        """Same punctuation tolerance on the TV side."""
        watcher, tv_dir, _ = self._make_watcher(tmp_dir)
        season_dir = os.path.join(tv_dir, "Schitt's Creek (2015)", 'Season 01')
        os.makedirs(season_dir)
        with open(os.path.join(season_dir, "Schitt's Creek - S01E01.mkv"), 'w') as f:
            f.write('data')

        assert watcher._check_local_library('Schitts.Creek.S01E01.1080p.WEB.torrent') is True

    def test_dedup_empty_fuzzy_forms_never_match(self, tmp_dir):
        """Two distinct non-ASCII titles that both collapse to '' under
        transliteration must not fuzzy-match each other; identical names
        still match via the strict path."""
        watcher, _, _ = self._make_watcher(tmp_dir)
        assert watcher._dedup_names_match('妖猫伝 (2017)', '悪人', '') is False
        assert watcher._dedup_names_match('悪人 (2010)', '悪人', '') is True

    def test_fuzzy_does_not_conflate_distinct_titles(self, tmp_dir):
        """Fuzzy fallback must not match a genuinely different movie."""
        watcher, _, movies_dir = self._make_watcher(tmp_dir)
        movie_dir = os.path.join(movies_dir, 'Gattaca (1997)')
        os.makedirs(movie_dir)
        with open(os.path.join(movie_dir, 'movie.mkv'), 'w') as f:
            f.write('data')

        assert watcher._check_local_library('Attack.1997.1080p.BluRay.torrent') is False

    def test_disabled_by_default(self, tmp_dir):
        """Should always return False when dedup is disabled."""
        watcher = BlackholeWatcher(os.path.join(tmp_dir, 'watch'), 'key', 'realdebrid')
        assert watcher._check_local_library('Fargo.S05E01.torrent') is False

    def test_no_false_positive_substring(self, tmp_dir):
        """Should not match 'Fargo' against 'Wells Fargo Documentary'."""
        watcher, tv_dir, _ = self._make_watcher(tmp_dir)
        other_dir = os.path.join(tv_dir, 'Wells Fargo Documentary', 'Season 01')
        os.makedirs(other_dir)
        with open(os.path.join(other_dir, 'ep01.mkv'), 'w') as f:
            f.write('data')

        assert watcher._check_local_library('Fargo.S01E01.torrent') is False

    def test_missing_library_path(self, tmp_dir):
        """Should not crash when library path doesn't exist."""
        watcher = BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'key', 'realdebrid',
            dedup_enabled=True,
            local_library_tv='/nonexistent/path',
            local_library_movies='/nonexistent/path',
        )
        assert watcher._check_local_library('Fargo.S01E01.torrent') is False

    def test_empty_season_dir_not_matched(self, tmp_dir):
        """Should not match a season directory that has no files."""
        watcher, tv_dir, _ = self._make_watcher(tmp_dir)
        season_dir = os.path.join(tv_dir, 'Fargo (2014)', 'Season 05')
        os.makedirs(season_dir)
        # Empty season dir

        assert watcher._check_local_library('Fargo.S05E01.1080p.WEB.torrent') is False

    def test_subtitle_only_season_pack_not_matched(self, tmp_dir):
        """A season folder holding only subtitles must NOT block a season pack.

        Regression: an orphan ``.srt`` season made every Sonarr grab skip with
        "Season N exists locally", leaving the show permanently missing.
        """
        watcher, tv_dir, _ = self._make_watcher(tmp_dir)
        season_dir = os.path.join(tv_dir, 'Adolescence', 'Season 01')
        os.makedirs(season_dir)
        for ep in range(1, 5):
            with open(os.path.join(season_dir, f'Adolescence.S01E{ep:02d}.srt'), 'w') as f:
                f.write('1\n00:00:00,000 --> 00:00:01,000\nhi\n')

        # Season pack (no specific episodes) — subtitles alone must not count.
        assert watcher._check_local_library('Adolescence.S01.1080p.NF.WEB-DL.magnet') is False

    def test_subtitle_only_does_not_satisfy_episode(self, tmp_dir):
        """A stray ``.srt`` for an episode must not mark that episode present."""
        watcher, tv_dir, _ = self._make_watcher(tmp_dir)
        season_dir = os.path.join(tv_dir, 'Fargo (2014)', 'Season 05')
        os.makedirs(season_dir)
        with open(os.path.join(season_dir, 'Fargo.S05E01.srt'), 'w') as f:
            f.write('sub')

        assert watcher._check_local_library('Fargo.S05E01.1080p.WEB.torrent') is False

    def test_subtitle_only_movie_not_matched(self, tmp_dir):
        """A movie folder with only a subtitle must not block the grab."""
        watcher, _, movies_dir = self._make_watcher(tmp_dir)
        movie_dir = os.path.join(movies_dir, 'Gattaca (1997)')
        os.makedirs(movie_dir)
        with open(os.path.join(movie_dir, 'Gattaca.srt'), 'w') as f:
            f.write('sub')

        assert watcher._check_local_library('Gattaca.1997.1080p.BluRay.torrent') is False

    def test_broken_symlink_video_not_matched(self, tmp_dir):
        """A dangling video symlink (dead debrid target) must not count as local."""
        watcher, tv_dir, _ = self._make_watcher(tmp_dir)
        season_dir = os.path.join(tv_dir, 'Fargo (2014)', 'Season 05')
        os.makedirs(season_dir)
        link = os.path.join(season_dir, 'Fargo (2014) - S05E01.mkv')
        os.symlink(os.path.join(tmp_dir, 'does-not-exist.mkv'), link)

        assert watcher._check_local_library('Fargo.S05E01.1080p.WEB.torrent') is False

    def test_mixed_video_and_subtitle_still_matches(self, tmp_dir):
        """A real video alongside subtitles must still register as present."""
        watcher, tv_dir, _ = self._make_watcher(tmp_dir)
        season_dir = os.path.join(tv_dir, 'Fargo (2014)', 'Season 05')
        os.makedirs(season_dir)
        with open(os.path.join(season_dir, 'Fargo.S05E01.srt'), 'w') as f:
            f.write('sub')
        with open(os.path.join(season_dir, 'Fargo (2014) - S05E01.mkv'), 'w') as f:
            f.write('data')

        assert watcher._check_local_library('Fargo.S05E01.1080p.WEB.torrent') is True


class TestCheckLocalLibraryPreferDebridBypass:
    """Dedup bypass when the user has 'prefer-debrid' set for the title.

    The preference key uses the canonical title (potentially with colons,
    apostrophes, ampersands) while the release filename is dot-separated
    and loses that punctuation during parsing.  The bypass must match
    punctuation-insensitively or prefer-debrid force-grabs get dropped.
    """

    @pytest.fixture(autouse=True)
    def _isolate_prefs(self, tmp_dir, monkeypatch):
        import utils.library_prefs as lp
        monkeypatch.setattr(lp, 'PREFS_PATH', os.path.join(tmp_dir, 'library_prefs.json'))

    def _make_watcher(self, tmp_dir):
        tv_dir = os.path.join(tmp_dir, 'tv')
        movies_dir = os.path.join(tmp_dir, 'movies')
        os.makedirs(tv_dir)
        os.makedirs(movies_dir)
        watcher = BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'key', 'realdebrid',
            dedup_enabled=True,
            local_library_tv=tv_dir,
            local_library_movies=movies_dir,
        )
        return watcher, tv_dir, movies_dir

    def _seed_movie(self, movies_dir, folder):
        movie_path = os.path.join(movies_dir, folder)
        os.makedirs(movie_path)
        with open(os.path.join(movie_path, 'movie.mkv'), 'w') as f:
            f.write('data')

    def _seed_show_episode(self, tv_dir, folder, season, episode_basename):
        season_dir = os.path.join(tv_dir, folder, f'Season {season:02d}')
        os.makedirs(season_dir)
        with open(os.path.join(season_dir, episode_basename), 'w') as f:
            f.write('data')

    def test_bypass_movie_with_colon_in_pref_key(self, tmp_dir):
        """Pref key 'lego dc batman: family matters' must match dot-separated release."""
        import utils.library_prefs as lp
        watcher, _, movies_dir = self._make_watcher(tmp_dir)
        self._seed_movie(movies_dir, 'Lego DC Batman Family Matters (2019)')
        lp.set_preference('lego dc batman: family matters', 'prefer-debrid')

        assert watcher._check_local_library(
            'LEGO.DC.Batman.Family.Matters.2019.1080p.WEB-DL.DD5.1.H264-CMRG.magnet'
        ) is False

    def test_bypass_movie_with_apostrophe_in_pref_key(self, tmp_dir):
        """Pref key with apostrophe must match release that dropped it."""
        import utils.library_prefs as lp
        watcher, _, movies_dir = self._make_watcher(tmp_dir)
        self._seed_movie(movies_dir, "Ocean's Eleven (2001)")
        lp.set_preference("ocean's eleven", 'prefer-debrid')

        assert watcher._check_local_library(
            'Oceans.Eleven.2001.1080p.BluRay.x264.torrent'
        ) is False

    def test_bypass_show_with_colon_in_pref_key(self, tmp_dir):
        """TV parity: colon in canonical show title must still bypass dedup."""
        import utils.library_prefs as lp
        watcher, tv_dir, _ = self._make_watcher(tmp_dir)
        self._seed_show_episode(
            tv_dir, 'Marvels Agents of SHIELD (2013)', 1,
            'Marvels Agents of SHIELD (2013) - S01E01.mkv',
        )
        lp.set_preference("marvel's agents of s.h.i.e.l.d.", 'prefer-debrid')

        assert watcher._check_local_library(
            'Marvels.Agents.of.SHIELD.S01E01.1080p.WEB.torrent'
        ) is False

    def test_no_bypass_for_prefer_local(self, tmp_dir):
        """Only 'prefer-debrid' bypasses — 'prefer-local' must not."""
        import utils.library_prefs as lp
        watcher, _, movies_dir = self._make_watcher(tmp_dir)
        self._seed_movie(movies_dir, 'Lego DC Batman Family Matters (2019)')
        lp.set_preference('lego dc batman: family matters', 'prefer-local')

        assert watcher._check_local_library(
            'LEGO.DC.Batman.Family.Matters.2019.1080p.WEB-DL.torrent'
        ) is True

    def test_no_bypass_without_matching_pref(self, tmp_dir):
        """Different title with prefer-debrid must not bypass unrelated release."""
        import utils.library_prefs as lp
        watcher, _, movies_dir = self._make_watcher(tmp_dir)
        self._seed_movie(movies_dir, 'Gattaca (1997)')
        lp.set_preference('some other movie', 'prefer-debrid')

        assert watcher._check_local_library(
            'Gattaca.1997.1080p.BluRay.torrent'
        ) is True

    def test_no_bypass_when_prefs_empty(self, tmp_dir):
        """Baseline: no preferences set, dedup still runs normally."""
        watcher, _, movies_dir = self._make_watcher(tmp_dir)
        self._seed_movie(movies_dir, 'Gattaca (1997)')

        assert watcher._check_local_library(
            'Gattaca.1997.1080p.BluRay.torrent'
        ) is True

    def test_bypass_when_release_retains_parenthesized_year(self, tmp_dir):
        """Release filenames with `(YYYY)` parens must still match a pref
        key stored under the _normalize_title-stripped form.

        parse_release_name's year regex requires `[.\\s](\\d{4})[.\\s]` but
        a filename like `Name.(2014).quality.torrent` has `(` before the
        year, so it falls through to the quality-match path and preserves
        `(2014)` in the parsed name.  norm_for_matching keeps digits, so a
        fuzzy-only bypass would miss.  The strict (_normalize_title) branch
        must catch it.
        """
        import utils.library_prefs as lp
        watcher, _, movies_dir = self._make_watcher(tmp_dir)
        self._seed_movie(movies_dir, 'Gattaca (1997)')
        lp.set_preference('gattaca', 'prefer-debrid')

        assert watcher._check_local_library(
            'Gattaca.(1997).1080p.BluRay.x264.torrent'
        ) is False

    def test_bypass_for_non_ascii_title(self, tmp_dir):
        """Native-script pref key matching native-script release name.

        norm_for_matching transliterates to ASCII via NFKD+encode-ignore,
        which drops non-decomposable CJK/Arabic/Cyrillic characters to
        empty string.  The strict branch compares _normalize_title
        directly (preserves non-ASCII) so this case still bypasses.
        """
        import utils.library_prefs as lp
        watcher, tv_dir, _ = self._make_watcher(tmp_dir)
        self._seed_show_episode(
            tv_dir, '鬼滅の刃', 1, 'ep01.mkv',
        )
        lp.set_preference('鬼滅の刃', 'prefer-debrid')

        assert watcher._check_local_library('鬼滅の刃.S01E01.1080p.torrent') is False


class TestIsMultiSeasonPack:

    def test_s01_s05(self):
        is_multi, start, end = _is_multi_season_pack('Show.S01-S05.1080p')
        assert is_multi is True
        assert start == 1
        assert end == 5

    def test_s01_05_bare(self):
        is_multi, start, end = _is_multi_season_pack('Show.S01-05.BluRay')
        assert is_multi is True
        assert start == 1
        assert end == 5

    def test_cross_season_episodes(self):
        is_multi, start, end = _is_multi_season_pack('Show.S01E01-S03E12.1080p')
        assert is_multi is True
        assert start == 1
        assert end == 3

    def test_complete_series(self):
        is_multi, start, end = _is_multi_season_pack('Show.Complete.Series.1080p')
        assert is_multi is True
        assert start is None
        assert end is None

    def test_complete_collection(self):
        is_multi, start, end = _is_multi_season_pack('Show.Complete.Collection.BluRay')
        assert is_multi is True
        assert start is None
        assert end is None

    def test_seasons_range(self):
        is_multi, start, end = _is_multi_season_pack('Show.Seasons.1-3.1080p')
        assert is_multi is True
        assert start == 1
        assert end == 3

    def test_season_singular_range(self):
        is_multi, start, end = _is_multi_season_pack('Show.Season.1-5.1080p')
        assert is_multi is True
        assert start == 1
        assert end == 5

    def test_seasons_ampersand(self):
        is_multi, start, end = _is_multi_season_pack('Show.Seasons.1.&.2.1080p')
        assert is_multi is True
        assert start == 1
        assert end == 2

    def test_seasons_and_separator(self):
        is_multi, start, end = _is_multi_season_pack('Project Blue Book Seasons 1 and 2 Mp4 1080p')
        assert is_multi is True
        assert start == 1
        assert end == 2

    def test_series_range(self):
        is_multi, start, end = _is_multi_season_pack('Show.Series.1-3.1080p')
        assert is_multi is True
        assert start == 1
        assert end == 3

    def test_single_season_not_multi(self):
        is_multi, _, _ = _is_multi_season_pack('Show.S03.1080p')
        assert is_multi is False

    def test_single_episode_not_multi(self):
        is_multi, _, _ = _is_multi_season_pack('Show.S03E01.1080p')
        assert is_multi is False

    def test_movie_not_multi(self):
        is_multi, _, _ = _is_multi_season_pack('Movie.2024.1080p')
        assert is_multi is False

    def test_single_season_episode_range_not_multi(self):
        """S01E01-E05 is a multi-episode single-season pack, NOT multi-season."""
        is_multi, _, _ = _is_multi_season_pack('Show.S01E01-E05.1080p')
        assert is_multi is False

    def test_en_dash_separator(self):
        is_multi, start, end = _is_multi_season_pack('Show.S01\u2013S05.1080p')
        assert is_multi is True
        assert start == 1
        assert end == 5

    def test_encoding_marker_not_multi(self):
        """S05-10bit is an encoding marker, NOT a multi-season range."""
        is_multi, _, _ = _is_multi_season_pack('Show.S05-10bit.HEVC.1080p')
        assert is_multi is False

    def test_3d_marker_not_multi(self):
        is_multi, _, _ = _is_multi_season_pack('Show.S02-3D.BluRay.1080p')
        assert is_multi is False

    def test_same_season_number_not_multi(self):
        is_multi, _, _ = _is_multi_season_pack('Show.S02-S02.1080p')
        assert is_multi is False


class TestExtractFileSeason:

    def test_standard_sxxexx(self):
        assert _extract_file_season('Show.S01E04.1080p.mkv') == 1

    def test_high_season_number(self):
        assert _extract_file_season('Show.S12E01.mkv') == 12

    def test_lowercase(self):
        assert _extract_file_season('show.s3e12.mkv') == 3

    def test_parent_dir_season(self):
        assert _extract_file_season('Season 2/Show.E05.mkv') == 2

    def test_parent_dir_season_dot_format(self):
        assert _extract_file_season('Season.02/Show.E05.mkv') == 2

    def test_no_season_info(self):
        assert _extract_file_season('Show.1080p.mkv') is None

    def test_absolute_episode_only(self):
        assert _extract_file_season('Show.E26.mkv') is None

    def test_s_prefix_dir(self):
        assert _extract_file_season('S03/Show.E01.mkv') == 3

    def test_season_zero_specials(self):
        assert _extract_file_season('Show.S00E01.Special.mkv') == 0

    def test_sxx_without_exx(self):
        """Sxx without episode number should still extract season."""
        assert _extract_file_season('Show.S03.Special.mkv') == 3

    def test_sxx_with_title(self):
        assert _extract_file_season('Show.S02.The.Cats.Meow.mkv') == 2


class TestBuildSeasonReleaseName:

    def test_s_range(self):
        result = _build_season_release_name('Breaking.Bad.S01-S05.1080p.BluRay-GROUP', 3)
        assert result == 'Breaking.Bad.S03.1080p.BluRay-GROUP'

    def test_complete_series(self):
        result = _build_season_release_name('The.Wire.Complete.Series.1080p', 2)
        assert result == 'The.Wire.S02.1080p'

    def test_cross_season_episodes(self):
        result = _build_season_release_name('Show.S01E01-S03E12.1080p', 1)
        assert result == 'Show.S01.1080p'

    def test_seasons_range(self):
        result = _build_season_release_name('Show.Seasons.1-5.BluRay', 4)
        assert result == 'Show.S04.BluRay'

    def test_s_bare_range(self):
        result = _build_season_release_name('Show.S01-05.1080p', 3)
        assert result == 'Show.S03.1080p'

    def test_preserves_group_tag(self):
        result = _build_season_release_name('Show.S01-S03.1080p.WEB-DL-GROUP', 2)
        assert result == 'Show.S02.1080p.WEB-DL-GROUP'

    def test_complete_collection(self):
        result = _build_season_release_name('Show.Complete.Collection.BluRay', 1)
        assert result == 'Show.S01.BluRay'

    def test_no_double_dots(self):
        result = _build_season_release_name('Show.Complete.Series.1080p', 5)
        assert '..' not in result

    def test_fallback_appends_season(self):
        result = _build_season_release_name('Random.Name.1080p', 3)
        assert result == 'Random.Name.1080p.S03'


class TestMultiSeasonSymlinks:

    def _make_watcher(self, tmp_dir):
        completed = os.path.join(tmp_dir, 'completed')
        mount = os.path.join(tmp_dir, 'mount')
        os.makedirs(completed)
        os.makedirs(mount)
        watcher = BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'key', 'realdebrid',
            symlink_enabled=True,
            completed_dir=completed,
            rclone_mount=mount,
            symlink_target_base='/mnt/debrid',
        )
        return watcher, completed, mount

    def test_splits_multi_season_pack(self, tmp_dir):
        """Multi-season pack should create per-season directories."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Show.S01-S03.1080p.BluRay-GROUP'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)

        for ep in ['Show.S01E01.1080p.mkv', 'Show.S01E02.1080p.mkv',
                    'Show.S02E01.1080p.mkv', 'Show.S03E01.1080p.mkv',
                    'Show.S03E02.1080p.mkv']:
            with open(os.path.join(release_dir, ep), 'w') as f:
                f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir)
        assert count == 5

        # Verify per-season directories exist
        s1_dir = os.path.join(completed, 'Show.S01.1080p.BluRay-GROUP')
        s2_dir = os.path.join(completed, 'Show.S02.1080p.BluRay-GROUP')
        s3_dir = os.path.join(completed, 'Show.S03.1080p.BluRay-GROUP')
        assert os.path.isdir(s1_dir)
        assert os.path.isdir(s2_dir)
        assert os.path.isdir(s3_dir)

        # Verify file counts per season
        assert len(os.listdir(s1_dir)) == 2
        assert len(os.listdir(s2_dir)) == 1
        assert len(os.listdir(s3_dir)) == 2

        # Verify symlink targets still point to original mount path
        link = os.path.join(s1_dir, 'Show.S01E01.1080p.mkv')
        assert os.path.islink(link)
        target = os.readlink(link)
        assert target == f'/mnt/debrid/shows/{release}/Show.S01E01.1080p.mkv'

    def test_single_season_unchanged(self, tmp_dir):
        """Single-season pack should use original single-dir behavior."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Show.S03.1080p'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        with open(os.path.join(release_dir, 'Show.S03E01.mkv'), 'w') as f:
            f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir)
        assert count == 1

        # Should be in the original release name dir, not a constructed one
        assert os.path.isdir(os.path.join(completed, release))
        assert os.path.islink(os.path.join(completed, release, 'Show.S03E01.mkv'))

    def test_no_original_dir_when_split(self, tmp_dir):
        """When split succeeds, the original multi-season dir should NOT be created."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Show.S01-S02.1080p'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        for ep in ['Show.S01E01.mkv', 'Show.S02E01.mkv']:
            with open(os.path.join(release_dir, ep), 'w') as f:
                f.write('data')

        watcher._create_symlinks(release, 'shows', release_dir)
        assert not os.path.exists(os.path.join(completed, release))

    def test_fallback_when_no_seasons_parseable(self, tmp_dir):
        """Multi-season name with unparseable files falls back to single dir."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Show.Complete.Series.1080p'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        # Files without SxxExx patterns
        with open(os.path.join(release_dir, 'episode1.mkv'), 'w') as f:
            f.write('data')
        with open(os.path.join(release_dir, 'episode2.mkv'), 'w') as f:
            f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir)
        assert count == 2

        # Should fall back to original single-dir behavior
        assert os.path.isdir(os.path.join(completed, release))

    def test_fallback_when_only_one_season(self, tmp_dir):
        """Multi-season name but all files are one season — use single dir."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Show.S01-S05.1080p'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        # All files are season 3
        for ep in ['Show.S03E01.mkv', 'Show.S03E02.mkv']:
            with open(os.path.join(release_dir, ep), 'w') as f:
                f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir)
        assert count == 2

        # Falls back to single dir since only 1 season found
        assert os.path.isdir(os.path.join(completed, release))

    def test_skips_unparseable_files_in_split(self, tmp_dir):
        """Files without season info should be skipped during splitting."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Show.S01-S02.1080p'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        with open(os.path.join(release_dir, 'Show.S01E01.mkv'), 'w') as f:
            f.write('data')
        with open(os.path.join(release_dir, 'Show.S02E01.mkv'), 'w') as f:
            f.write('data')
        with open(os.path.join(release_dir, 'extras.mkv'), 'w') as f:
            f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir)
        # Only 2 files with parseable seasons, extras skipped
        assert count == 2

    def test_season_zero_specials(self, tmp_dir):
        """Season 0 (specials) should get their own directory."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Show.S00-S02.1080p'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        with open(os.path.join(release_dir, 'Show.S00E01.mkv'), 'w') as f:
            f.write('data')
        with open(os.path.join(release_dir, 'Show.S01E01.mkv'), 'w') as f:
            f.write('data')
        with open(os.path.join(release_dir, 'Show.S02E01.mkv'), 'w') as f:
            f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir)
        assert count == 3
        assert os.path.isdir(os.path.join(completed, 'Show.S00.1080p'))
        assert os.path.isdir(os.path.join(completed, 'Show.S01.1080p'))
        assert os.path.isdir(os.path.join(completed, 'Show.S02.1080p'))

    def test_subdirectory_season_extraction(self, tmp_dir):
        """Files in Season subdirs should preserve directory structure in split."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Show.S01-S02.1080p'
        release_dir = os.path.join(mount, 'shows', release)
        s1_dir = os.path.join(release_dir, 'Season 01')
        s2_dir = os.path.join(release_dir, 'Season 02')
        os.makedirs(s1_dir)
        os.makedirs(s2_dir)
        with open(os.path.join(s1_dir, 'Show.S01E01.mkv'), 'w') as f:
            f.write('data')
        with open(os.path.join(s2_dir, 'Show.S02E01.mkv'), 'w') as f:
            f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir)
        assert count == 2

        s1_completed = os.path.join(completed, 'Show.S01.1080p')
        s2_completed = os.path.join(completed, 'Show.S02.1080p')
        assert os.path.isdir(s1_completed)
        assert os.path.isdir(s2_completed)

        # Subdirectory structure should be preserved
        symlink = os.path.join(s1_completed, 'Season 01', 'Show.S01E01.mkv')
        assert os.path.islink(symlink)
        target = os.readlink(symlink)
        assert target == f'/mnt/debrid/shows/{release}/Season 01/Show.S01E01.mkv'

    def test_sample_files_skipped_in_split(self, tmp_dir):
        """Sample files should be skipped during multi-season splitting too."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Show.S01-S02.1080p'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        with open(os.path.join(release_dir, 'Show.S01E01.mkv'), 'w') as f:
            f.write('data')
        with open(os.path.join(release_dir, 'Show.S02E01.mkv'), 'w') as f:
            f.write('data')
        with open(os.path.join(release_dir, 'Sample.S01E01.mkv'), 'w') as f:
            f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir)
        assert count == 2

    def test_split_idempotency(self, tmp_dir):
        """Calling _create_symlinks twice on a multi-season pack should be idempotent."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Show.S01-S02.1080p'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        for ep in ['Show.S01E01.mkv', 'Show.S02E01.mkv']:
            with open(os.path.join(release_dir, ep), 'w') as f:
                f.write('data')

        count1 = watcher._create_symlinks(release, 'shows', release_dir)
        assert count1 == 2

        count2 = watcher._create_symlinks(release, 'shows', release_dir)
        assert count2 == 0

    def test_fallback_does_not_create_split_dirs(self, tmp_dir):
        """When falling back to single dir, no per-season directories should exist."""
        watcher, completed, mount = self._make_watcher(tmp_dir)

        release = 'Show.Complete.Series.1080p'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        with open(os.path.join(release_dir, 'episode1.mkv'), 'w') as f:
            f.write('data')
        with open(os.path.join(release_dir, 'episode2.mkv'), 'w') as f:
            f.write('data')

        watcher._create_symlinks(release, 'shows', release_dir)
        # No per-season dirs should be created
        assert not os.path.exists(os.path.join(completed, 'Show.S01.1080p'))


class TestEnrichForHistory:
    """Tests for _enrich_for_history helper that extracts media_title and episode."""

    def test_tv_single_episode(self):
        name, ep = _enrich_for_history('Breaking.Bad.S01E05.1080p.WEB.mkv.torrent')
        assert name == 'Breaking Bad'
        assert ep == 'S01E05'

    def test_tv_multi_episode(self):
        name, ep = _enrich_for_history('Show.Name.S02E03E04.720p.torrent')
        assert name == 'Show Name'
        assert ep == 'S02E03E04'

    def test_tv_season_pack(self):
        name, ep = _enrich_for_history('Show.S03.Complete.1080p.torrent')
        assert name == 'Show'
        assert ep == 'S03'

    def test_movie(self):
        name, ep = _enrich_for_history('The.Dark.Knight.2008.BluRay.1080p.torrent')
        assert name == 'The Dark Knight'
        assert ep is None

    def test_movie_no_year(self):
        name, ep = _enrich_for_history('SomeMovie.1080p.WEB.torrent')
        assert name == 'SomeMovie'
        assert ep is None

    def test_empty_name_returns_none(self):
        name, ep = _enrich_for_history('.torrent')
        assert name is None


class TestEnrichForHistoryRobustParsing:
    """Tests for robust title parsing in _enrich_for_history.

    Covers cases where the naive parse_release_name fails: parens around
    year, brackets around year, dash separators, and inline-junk
    (actor/genre tags) before the year.  These all fall back to the
    library parser path since no TMDB cache is present in the test env.
    """

    def test_parens_year_movie(self):
        """Filename with `(YYYY)` — naive year regex misses; library parser
        catches it via MID_YEAR_PATTERN."""
        name, ep = _enrich_for_history('Gattaca.(1997).1080p.BluRay.x264.torrent')
        assert name == 'Gattaca'
        assert ep is None

    def test_parens_year_with_actor_and_genre(self):
        """The reported Gattaca regression: actor name + genre tag before
        the parenthesized year. Library parser strips year/quality and
        leaves "Gattaca Ethan Hawke Sci Fi" — still cleaner than the
        naive parser's "Gattaca Ethan Hawke Sci Fi (1997)" output (year
        and quality artifacts gone).  The TMDB-cache lookup recovers the
        canonical title — exercised in TestCanonicalTitleResolution."""
        name, ep = _enrich_for_history(
            'Gattaca.Ethan.Hawke.Sci.Fi.(1997).1080p.BluRay.x264-GROUP.torrent'
        )
        # No cache file in test env → falls back to library parser output.
        # The year MUST be stripped (this is the core regression).
        assert name == 'Gattaca Ethan Hawke Sci Fi'
        assert '(1997)' not in name
        assert '1080p' not in name
        assert ep is None

    def test_bracket_year_movie(self):
        """Bracketed year `[YYYY]` — naive year regex misses; library
        parser's BRACKET_YEAR_PATTERN catches it."""
        name, ep = _enrich_for_history('Gattaca.[1997].1080p.BluRay.torrent')
        assert name == 'Gattaca'
        assert ep is None

    def test_dash_separated_year_movie(self):
        """Dashes around the year — naive regex requires `.`/space."""
        name, ep = _enrich_for_history('Gattaca-1997-1080p-BluRay-GROUP.torrent')
        assert name == 'Gattaca'
        assert ep is None

    def test_edition_tag_stripped(self):
        """Edition/cut tags between title and quality — library parser
        strips via _EDITION_PATTERN."""
        name, ep = _enrich_for_history('Blade.Runner.1982.Final.Cut.1080p.BluRay.torrent')
        # year stripped, quality stripped; "Final Cut" is also an edition tag
        assert name == 'Blade Runner'
        assert ep is None

    def test_site_prefix_stripped(self):
        """Indexer URL prefix at start of filename — library parser
        strips via _SITE_PREFIX_PATTERN."""
        name, ep = _enrich_for_history('www.UIndex.org.Gattaca.1997.1080p.BluRay.torrent')
        assert name == 'Gattaca'
        assert ep is None

    def test_existing_dotted_year_still_works(self):
        """Regression guard: filenames the naive parser already handled
        (dot-separated year) must still resolve."""
        name, ep = _enrich_for_history('Gattaca.1997.1080p.BluRay.torrent')
        assert name == 'Gattaca'
        assert ep is None

    def test_tv_unaffected_by_robust_path(self):
        """Regression guard: TV episode parsing path still produces the
        same media_title and ep_str."""
        name, ep = _enrich_for_history('Bad.Monkey.S01E01.1080p.ATVP.WEB-DL.torrent')
        assert name == 'Bad Monkey'
        assert ep == 'S01E01'

    def test_tv_with_year_prefix(self):
        """TV release with year prefix, no parens — library parser
        strips trailing year after season cut."""
        name, ep = _enrich_for_history('Fargo.2014.S03E01.720p.torrent')
        assert name == 'Fargo'
        assert ep == 'S03E01'

    def test_empty_filename_after_strip(self):
        """Pathological input: only the extension. Must still return
        None, not crash."""
        name, ep = _enrich_for_history('.torrent')
        assert name is None
        assert ep is None


class TestCanonicalTitleResolution:
    """Tests for _resolve_canonical_title and _lookup_canonical_in_tmdb.

    Each test stubs the TMDB cache loader to return a controlled fixture,
    so the lookup logic is exercised deterministically without touching
    the real /config/tmdb_cache.json file.
    """

    def _patch_cache(self, monkeypatch, cache):
        """Patch tmdb._load_cache so the resolver sees the fixture."""
        from utils import tmdb as _tmdb
        monkeypatch.setattr(_tmdb, '_load_cache', lambda: cache)

    def test_direct_year_qualified_hit(self, monkeypatch):
        """Parser produces clean title; cache has a year-qualified entry
        — lookup returns its canonical 'title' field."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'gattaca (1997)': {
                    'title': 'Gattaca',
                    'release_date': '1997-10-24',
                },
            },
        })
        result = _resolve_canonical_title(
            'Gattaca.1997.1080p.BluRay.torrent', 'Gattaca', is_tv=False,
        )
        assert result == 'Gattaca'

    def test_prefix_match_recovers_from_actor_genre_junk(self, monkeypatch):
        """The Gattaca regression case — parser leaves "Gattaca Ethan
        Hawke Sci Fi" and the prefix matcher resolves it to canonical
        "Gattaca" via the cache."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'gattaca (1997)': {
                    'title': 'Gattaca',
                    'release_date': '1997-10-24',
                },
            },
        })
        result = _resolve_canonical_title(
            'Gattaca.Ethan.Hawke.Sci.Fi.(1997).1080p.BluRay.x264-GROUP.torrent',
            'Gattaca Ethan Hawke Sci Fi (1997)', is_tv=False,
        )
        assert result == 'Gattaca'

    def test_year_mismatch_excludes_candidate(self, monkeypatch):
        """When parsed year disagrees with cache entry's year, prefix
        match must NOT fire — no false positive."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'gattaca (2020)': {
                    'title': 'Gattaca',
                    'release_date': '2020-01-01',
                },
            },
        })
        result = _resolve_canonical_title(
            'Gattaca.Ethan.Hawke.Sci.Fi.(1997).1080p.torrent',
            'fallback', is_tv=False,
        )
        # Year mismatch → cache miss → falls back to library parser output.
        assert result == 'Gattaca Ethan Hawke Sci Fi'

    def test_longest_prefix_wins(self, monkeypatch):
        """When multiple cache entries are valid prefixes, the longest
        (most specific) wins. Prevents 'The Dark' from beating 'The
        Dark Knight' for a Dark Knight release."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'the dark (2005)': {
                    'title': 'The Dark',
                    'release_date': '2005-01-01',
                },
                'the dark knight (2008)': {
                    'title': 'The Dark Knight',
                    'release_date': '2008-07-18',
                },
            },
        })
        result = _resolve_canonical_title(
            'The.Dark.Knight.2008.BluRay.1080p.torrent',
            'The Dark Knight', is_tv=False,
        )
        assert result == 'The Dark Knight'

    def test_non_prefix_does_not_match(self, monkeypatch):
        """A cache entry whose tokens appear MID-string (not at start)
        must not match. Real release names put the title first."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'sci fi (2020)': {
                    'title': 'Sci Fi',
                    'release_date': '2020-01-01',
                },
            },
        })
        result = _resolve_canonical_title(
            'Gattaca.Ethan.Hawke.Sci.Fi.(1997).1080p.torrent',
            'fallback', is_tv=False,
        )
        # "sci fi" appears mid-string in parsed tokens, not at start.
        # No prefix match → fall back to library parser output.
        assert result == 'Gattaca Ethan Hawke Sci Fi'

    def test_show_section_used_for_tv(self, monkeypatch):
        """is_tv=True must look in the 'shows' section, not 'movies'."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'breaking bad (2008)': {
                    'title': 'Breaking Bad MOVIE',
                    'release_date': '2008-01-01',
                },
            },
            'shows': {
                'breaking bad': {
                    'title': 'Breaking Bad',
                    'first_air_date': '2008-01-20',
                },
            },
        })
        result = _resolve_canonical_title(
            'Breaking.Bad.S01E05.1080p.torrent',
            'Breaking Bad', is_tv=True,
        )
        assert result == 'Breaking Bad'  # from shows, not the movie spoof

    def test_empty_cache_falls_back_to_library_parser(self, monkeypatch):
        """No cache file — resolver returns library parser output."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {})
        result = _resolve_canonical_title(
            'Gattaca.(1997).1080p.BluRay.torrent', 'fallback', is_tv=False,
        )
        assert result == 'Gattaca'

    def test_load_cache_exception_falls_back(self, monkeypatch):
        """Cache load raises — resolver still produces library parser
        output (never propagates the error)."""
        from utils.blackhole import _resolve_canonical_title
        from utils import tmdb as _tmdb

        def _raise():
            raise OSError("disk error")
        monkeypatch.setattr(_tmdb, '_load_cache', _raise)
        result = _resolve_canonical_title(
            'Gattaca.1997.1080p.torrent', 'Gattaca', is_tv=False,
        )
        assert result == 'Gattaca'

    def test_robust_parser_failure_falls_back_to_naive(self, monkeypatch):
        """If parse_folder_name explodes for any reason, resolver returns
        the original fallback_name (never None, never empty)."""
        from utils.blackhole import _resolve_canonical_title
        from utils import library

        def _raise(name):
            raise RuntimeError("boom")
        monkeypatch.setattr(library, 'parse_folder_name', _raise)
        result = _resolve_canonical_title(
            'Gattaca.1997.torrent', 'naive fallback', is_tv=False,
        )
        assert result == 'naive fallback'

    def test_empty_filename_returns_fallback(self):
        """Defensive: empty input returns the fallback unchanged."""
        from utils.blackhole import _resolve_canonical_title
        assert _resolve_canonical_title('', 'x', is_tv=False) == 'x'
        assert _resolve_canonical_title(None, 'x', is_tv=False) == 'x'

    def test_only_extension_returns_fallback(self):
        """Filename of just `.torrent` strips to empty — fallback
        passthrough, no resolver work."""
        from utils.blackhole import _resolve_canonical_title
        assert _resolve_canonical_title('.torrent', 'x', is_tv=False) == 'x'

    def test_year_missing_does_not_filter(self, monkeypatch):
        """When parsed_year is None, year filtering is skipped entirely."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'somemovie': {
                    'title': 'SomeMovie',
                    'release_date': '2000-01-01',
                },
            },
        })
        # Library parser won't find a year in this filename.
        result = _resolve_canonical_title(
            'SomeMovie.1080p.WEB.torrent', 'SomeMovie', is_tv=False,
        )
        # Direct match: norm "somemovie" hits the bare key.
        assert result == 'SomeMovie'

    def test_multi_token_entry_year_missing_fails_open(self, monkeypatch):
        """Multi-token cache entry without release_date: parsed-year
        filter falls open (legacy entries lack the field; the candidate's
        token-count specificity already protects against false positives).

        Single-token candidates use stricter fail-closed semantics — see
        test_single_token_prefix_no_entry_year_rejected.
        """
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'the dark knight (2008)': {
                    'title': 'The Dark Knight',
                    # no release_date — legacy entry
                },
            },
        })
        # Multi-token prefix ["the","dark","knight"] matches parser
        # output exactly.  Parsed year 2008, entry year missing →
        # fail-open accepts.
        result = _resolve_canonical_title(
            'The.Dark.Knight.Extras.2008.1080p.torrent',
            'fallback', is_tv=False,
        )
        assert result == 'The Dark Knight'

    def test_non_dict_cache_entry_skipped(self, monkeypatch):
        """Defensive: malformed cache shouldn't crash. Non-dict entries
        must be skipped silently."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'gattaca': 'not a dict',  # corrupt entry
                'gattaca (1997)': {
                    'title': 'Gattaca',
                    'release_date': '1997-10-24',
                },
            },
        })
        result = _resolve_canonical_title(
            'Gattaca.Ethan.Hawke.(1997).torrent', 'fallback', is_tv=False,
        )
        assert result == 'Gattaca'

    def test_non_string_title_in_entry_does_not_crash(self, monkeypatch):
        """Defensive: malformed cache entry where 'title' is a dict/list/int
        must not raise AttributeError out of the resolver.  Pre-fix this
        would propagate up to _enrich_for_history's caller and break the
        whole grab-event logging path on a single bad entry."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'gattaca (1997)': {
                    'title': {'unexpected': 'dict'},  # corrupt — not a string
                    'release_date': '1997-10-24',
                },
                'gattaca (2020)': {
                    'title': ['also', 'wrong'],  # corrupt — not a string
                    'release_date': '2020-01-01',
                },
            },
        })
        # Direct hit returns '' (skipped), prefix match also returns '' →
        # falls back to library parser output.  Critically: no exception.
        result = _resolve_canonical_title(
            'Gattaca.1997.1080p.BluRay.torrent', 'fallback', is_tv=False,
        )
        assert result == 'Gattaca'

    def test_non_string_title_during_prefix_scan_skipped(self, monkeypatch):
        """Even when the bad entry would otherwise prefix-match, it must
        be skipped without crashing, and a sibling valid entry must
        still win."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'gattaca (1997)': {
                    'title': 12345,  # int — not a string
                    'release_date': '1997-10-24',
                },
                'gattaca ethan hawke sci fi (1997)': {
                    'title': 'Gattaca',  # the valid one
                    'release_date': '1997-10-24',
                },
            },
        })
        result = _resolve_canonical_title(
            'Gattaca.Ethan.Hawke.Sci.Fi.(1997).1080p.torrent',
            'fallback', is_tv=False,
        )
        assert result == 'Gattaca'

    def test_single_token_prefix_requires_year(self, monkeypatch):
        """Single-word cache entry like 'The' (the 2017 film) must NOT
        prefix-match a multi-word parse without year confirmation —
        otherwise every release starting with 'The' resolves to the
        wrong canonical."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'the': {
                    'title': 'The',
                    'release_date': '2017-01-01',
                },
            },
        })
        result = _resolve_canonical_title(
            'The.Dark.Knight.2008.BluRay.1080p.torrent',
            'fallback', is_tv=False,
        )
        # Year mismatch (2008 vs 2017): single-token guard rejects.
        # Falls back to library parser output.
        assert result == 'The Dark Knight'

    def test_single_token_prefix_no_year_in_filename_rejected(self, monkeypatch):
        """If the filename has no year, single-token cache entries must
        not prefix-match (no way to disambiguate)."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'the': {
                    'title': 'The',
                    'release_date': '2017-01-01',
                },
            },
        })
        # No year-bearing filename → parser yields year=None
        result = _resolve_canonical_title(
            'The.Dark.Knight.BluRay.1080p.torrent',
            'fallback', is_tv=False,
        )
        # Single-token guard fires (year is None) → no match → fallback
        assert result == 'The Dark Knight'

    def test_single_token_prefix_year_match_accepted(self, monkeypatch):
        """Single-token candidate with matching year IS accepted —
        the year provides the disambiguation."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'gattaca': {
                    'title': 'Gattaca',
                    'release_date': '1997-10-24',
                },
            },
        })
        # Single-token candidate "gattaca" matches multi-word parsed
        # output, year 1997 == entry year 1997 → accepted.
        result = _resolve_canonical_title(
            'Gattaca.Ethan.Hawke.(1997).1080p.torrent',
            'fallback', is_tv=False,
        )
        assert result == 'Gattaca'

    def test_single_token_prefix_no_entry_year_rejected(self, monkeypatch):
        """Single-token candidate without an entry year is rejected even
        if the filename has a year — fail-closed for narrow guard."""
        from utils.blackhole import _resolve_canonical_title
        self._patch_cache(monkeypatch, {
            'movies': {
                'the': {
                    'title': 'The',
                    # no release_date
                },
            },
        })
        result = _resolve_canonical_title(
            'The.Dark.Knight.2008.1080p.torrent',
            'fallback', is_tv=False,
        )
        # Single-token + missing entry_year + non-None parsed_year:
        # fail-closed → no match → fallback to library parser.
        assert result == 'The Dark Knight'

    def test_extract_entry_year_release_date(self):
        """_extract_entry_year reads release_date for movies."""
        from utils.blackhole import _extract_entry_year
        assert _extract_entry_year({'release_date': '1997-10-24'}) == 1997
        assert _extract_entry_year({'release_date': '2008-07-18'}) == 2008

    def test_extract_entry_year_first_air_date(self):
        """_extract_entry_year reads first_air_date for shows."""
        from utils.blackhole import _extract_entry_year
        assert _extract_entry_year({'first_air_date': '2008-01-20'}) == 2008
        # release_date takes precedence when both present
        assert _extract_entry_year(
            {'release_date': '1997-10-24', 'first_air_date': '2020-01-01'}
        ) == 1997

    def test_extract_entry_year_missing_returns_none(self):
        """No date field → None."""
        from utils.blackhole import _extract_entry_year
        assert _extract_entry_year({}) is None
        assert _extract_entry_year({'title': 'X'}) is None

    def test_extract_entry_year_malformed_returns_none(self):
        """Malformed date strings, non-string values, short strings →
        None (no crash)."""
        from utils.blackhole import _extract_entry_year
        assert _extract_entry_year({'release_date': ''}) is None
        assert _extract_entry_year({'release_date': '19'}) is None  # too short
        assert _extract_entry_year({'release_date': '19xx-01-01'}) is None
        assert _extract_entry_year({'release_date': None}) is None
        assert _extract_entry_year({'release_date': 1997}) is None  # int, not str
        assert _extract_entry_year({'release_date': ['1997']}) is None  # list

    def test_enrich_uses_canonical_title_end_to_end(self, monkeypatch):
        """End-to-end: _enrich_for_history must surface the canonical
        TMDB title when a hit is found."""
        from utils import tmdb as _tmdb
        monkeypatch.setattr(_tmdb, '_load_cache', lambda: {
            'movies': {
                'gattaca (1997)': {
                    'title': 'Gattaca',
                    'release_date': '1997-10-24',
                },
            },
        })
        name, ep = _enrich_for_history(
            'Gattaca.Ethan.Hawke.Sci.Fi.(1997).1080p.BluRay.x264-GROUP.torrent'
        )
        assert name == 'Gattaca'
        assert ep is None


class TestDiscRipDetection:
    """Tests for _has_usable_media_files and _extract_filenames_from_info."""

    # ── RealDebrid ────────────────────────────────────────────────────

    def test_rd_mkv_files_usable(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        info = {'files': [
            {'path': '/Movie/Movie.mkv', 'bytes': 5000000, 'selected': 1},
            {'path': '/Movie/Sample.mkv', 'bytes': 50000, 'selected': 1},
        ]}
        assert watcher._has_usable_media_files(info) is True

    def test_rd_m2ts_only_not_usable(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        info = {'files': [
            {'path': '/BDMV/STREAM/00001.m2ts', 'bytes': 30000000000, 'selected': 1},
            {'path': '/BDMV/STREAM/00002.m2ts', 'bytes': 500000000, 'selected': 1},
            {'path': '/BDMV/index.bdmv', 'bytes': 1000, 'selected': 1},
        ]}
        assert watcher._has_usable_media_files(info) is False

    def test_rd_mixed_m2ts_and_mkv_usable(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        info = {'files': [
            {'path': '/BDMV/STREAM/00001.m2ts', 'bytes': 30000000000, 'selected': 1},
            {'path': '/Movie.mkv', 'bytes': 5000000000, 'selected': 1},
        ]}
        assert watcher._has_usable_media_files(info) is True

    def test_rd_only_unselected_files(self):
        """Unselected files should be ignored; no selected files means assume usable."""
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        info = {'files': [
            {'path': '/Movie.mkv', 'bytes': 5000000000, 'selected': 0},
        ]}
        # No selected files → empty filenames → assume usable
        assert watcher._has_usable_media_files(info) is True

    def test_rd_no_files_key(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        info = {'status': 'downloaded', 'id': '123'}
        assert watcher._has_usable_media_files(info) is True

    def test_rd_empty_files_list(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        info = {'files': []}
        assert watcher._has_usable_media_files(info) is True

    # ── AllDebrid ─────────────────────────────────────────────────────

    def test_ad_mkv_in_nested_dirs(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'alldebrid')
        info = {'data': {'magnets': {'files': [
            {'n': 'Movie', 'e': [
                {'n': 'Movie.mkv', 's': 5000000000},
                {'n': 'Movie.srt', 's': 50000},
            ]},
        ]}}}
        assert watcher._has_usable_media_files(info) is True

    def test_ad_m2ts_only_not_usable(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'alldebrid')
        info = {'data': {'magnets': {'files': [
            {'n': 'BDMV', 'e': [
                {'n': 'STREAM', 'e': [
                    {'n': '00001.m2ts', 's': 30000000000},
                    {'n': '00002.m2ts', 's': 500000000},
                ]},
                {'n': 'index.bdmv', 's': 1000},
            ]},
        ]}}}
        assert watcher._has_usable_media_files(info) is False

    def test_ad_missing_structure(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'alldebrid')
        info = {'data': {'magnets': {}}}
        assert watcher._has_usable_media_files(info) is True

    def test_ad_flat_files(self):
        """AD response with no nesting (single-file torrent)."""
        watcher = BlackholeWatcher('/tmp', 'key', 'alldebrid')
        info = {'data': {'magnets': {'files': [
            {'n': 'Movie.mp4', 's': 5000000000},
        ]}}}
        assert watcher._has_usable_media_files(info) is True

    # ── TorBox ────────────────────────────────────────────────────────

    def test_tb_mp4_usable(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        info = {'data': {'files': [
            {'name': 'Movie.mp4', 'size': 5000000000},
        ]}}
        assert watcher._has_usable_media_files(info) is True

    def test_tb_m2ts_only_not_usable(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        info = {'data': {'files': [
            {'name': '00001.m2ts', 'size': 30000000000},
            {'name': '00002.m2ts', 'size': 500000000},
        ]}}
        assert watcher._has_usable_media_files(info) is False

    def test_tb_missing_files(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        info = {'data': {}}
        assert watcher._has_usable_media_files(info) is True

    # ── _extract_filenames_from_info ──────────────────────────────────

    def test_extract_rd_filenames(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        info = {'files': [
            {'path': '/Movie/Movie.mkv', 'bytes': 5000, 'selected': 1},
            {'path': '/Movie/Extras.mkv', 'bytes': 1000, 'selected': 0},
            {'path': '/Movie/Subs.srt', 'bytes': 100, 'selected': 1},
        ]}
        names = watcher._extract_filenames_from_info(info)
        assert names == ['Movie.mkv', 'Subs.srt']

    def test_extract_ad_filenames_nested(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'alldebrid')
        info = {'data': {'magnets': {'files': [
            {'n': 'BDMV', 'e': [
                {'n': 'STREAM', 'e': [
                    {'n': '00001.m2ts', 's': 30000},
                ]},
            ]},
            {'n': 'readme.txt', 's': 100},
        ]}}}
        names = watcher._extract_filenames_from_info(info)
        assert set(names) == {'00001.m2ts', 'readme.txt'}

    def test_extract_tb_filenames(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        info = {'data': {'files': [
            {'name': 'Movie.avi', 'size': 5000},
            {'name': 'info.nfo', 'size': 100},
        ]}}
        names = watcher._extract_filenames_from_info(info)
        assert names == ['Movie.avi', 'info.nfo']

    def test_extract_unknown_provider(self):
        watcher = BlackholeWatcher('/tmp', 'key', 'unknown_service')
        names = watcher._extract_filenames_from_info({'files': []})
        assert names == []

    def test_empty_info_dict(self):
        """Empty info dict should return empty list (provider can't extract)."""
        for provider in ('realdebrid', 'alldebrid', 'torbox'):
            watcher = BlackholeWatcher('/tmp', 'key', provider)
            names = watcher._extract_filenames_from_info({})
            assert names == [], f"Expected empty list for {provider} with empty info"


# ─── Per-arr label routing ──────────────────────────────────────────────

class TestIsValidLabel:

    def test_accepts_simple_name(self):
        assert _is_valid_label('sonarr') is True
        assert _is_valid_label('radarr') is True
        assert _is_valid_label('sonarr-4k') is True
        assert _is_valid_label('sonarr_hd') is True
        assert _is_valid_label('Readarr') is True
        assert _is_valid_label('arr1') is True

    def test_rejects_reserved(self):
        assert _is_valid_label('failed') is False
        assert _is_valid_label('.alt_pending') is False
        # Case-insensitive reserved match
        assert _is_valid_label('Failed') is False
        assert _is_valid_label('FAILED') is False

    def test_rejects_invalid_chars(self):
        assert _is_valid_label('sonarr; rm -rf /') is False
        assert _is_valid_label('sonarr/radarr') is False
        assert _is_valid_label('sonarr radarr') is False
        assert _is_valid_label('sonarr.arr') is False
        assert _is_valid_label('..') is False

    def test_rejects_path_traversal(self):
        assert _is_valid_label('../../etc') is False
        assert _is_valid_label('..') is False
        assert _is_valid_label('.') is False
        assert _is_valid_label('a/..') is False

    def test_rejects_empty_and_long(self):
        assert _is_valid_label('') is False
        assert _is_valid_label(None) is False
        assert _is_valid_label('a' * 64) is True
        assert _is_valid_label('a' * 65) is False


class TestScanLabelDiscovery:

    def _make_watcher(self, tmp_dir):
        watch = os.path.join(tmp_dir, 'watch')
        os.makedirs(watch)
        return BlackholeWatcher(watch, 'key', 'realdebrid'), watch

    def _old_file(self, path):
        """Backdate mtime so _scan doesn't skip file as in-flight."""
        t = time.time() - 10
        os.utime(path, (t, t))

    def test_scan_discovers_label_from_subdir(self, tmp_dir, monkeypatch):
        """Subdir name should be passed as label to _process_file."""
        watcher, watch = self._make_watcher(tmp_dir)
        sub = os.path.join(watch, 'sonarr')
        os.makedirs(sub)
        f = os.path.join(sub, 'Show.S01E01.torrent')
        with open(f, 'w') as h:
            h.write('x')
        self._old_file(f)

        calls = []
        monkeypatch.setattr(
            watcher, '_process_file',
            lambda fp, label=None: calls.append((fp, label)),
        )
        watcher._scan()
        assert len(calls) == 1
        assert calls[0][1] == 'sonarr'
        assert calls[0][0] == f

    def test_scan_root_file_has_no_label(self, tmp_dir, monkeypatch):
        """Files in watch_dir root should pass label=None (flat mode)."""
        watcher, watch = self._make_watcher(tmp_dir)
        f = os.path.join(watch, 'Movie.2024.torrent')
        with open(f, 'w') as h:
            h.write('x')
        self._old_file(f)

        calls = []
        monkeypatch.setattr(
            watcher, '_process_file',
            lambda fp, label=None: calls.append((fp, label)),
        )
        watcher._scan()
        assert calls == [(f, None)]

    def test_scan_mixed_flat_and_labeled(self, tmp_dir, monkeypatch):
        watcher, watch = self._make_watcher(tmp_dir)
        root_file = os.path.join(watch, 'Flat.torrent')
        with open(root_file, 'w') as h:
            h.write('x')
        self._old_file(root_file)

        sub = os.path.join(watch, 'radarr')
        os.makedirs(sub)
        sub_file = os.path.join(sub, 'Movie.magnet')
        with open(sub_file, 'w') as h:
            h.write('magnet:?xt=x')
        self._old_file(sub_file)

        seen = {}
        monkeypatch.setattr(
            watcher, '_process_file',
            lambda fp, label=None: seen.update({os.path.basename(fp): label}),
        )
        watcher._scan()
        assert seen == {'Flat.torrent': None, 'Movie.magnet': 'radarr'}

    def test_scan_rejects_invalid_label_characters(self, tmp_dir, monkeypatch):
        """Subdirs with invalid label names should be skipped entirely."""
        watcher, watch = self._make_watcher(tmp_dir)
        # '.' in name is not in the whitelist
        sub = os.path.join(watch, 'evil.path')
        os.makedirs(sub)
        f = os.path.join(sub, 'x.torrent')
        with open(f, 'w') as h:
            h.write('x')
        self._old_file(f)

        calls = []
        monkeypatch.setattr(
            watcher, '_process_file',
            lambda fp, label=None: calls.append((fp, label)),
        )
        watcher._scan()
        assert calls == []

    def test_scan_reserved_labels_skipped(self, tmp_dir, monkeypatch):
        """failed/ and .alt_pending/ must never be treated as labels."""
        watcher, watch = self._make_watcher(tmp_dir)
        for name in ('failed', '.alt_pending'):
            sub = os.path.join(watch, name)
            os.makedirs(sub)
            f = os.path.join(sub, 'x.torrent')
            with open(f, 'w') as h:
                h.write('x')
            self._old_file(f)

        calls = []
        monkeypatch.setattr(
            watcher, '_process_file',
            lambda fp, label=None: calls.append((fp, label)),
        )
        watcher._scan()
        assert calls == []

    def test_path_traversal_via_label_rejected(self, tmp_dir, monkeypatch):
        """A crafted '..' subdir must not be accepted as a label."""
        watcher, watch = self._make_watcher(tmp_dir)
        # Can't literally create '..' but invalid chars path is covered by _is_valid_label
        # Create a dir whose name would escape if not validated (uses chars outside whitelist)
        sub = os.path.join(watch, '../escape-attempt')
        try:
            os.makedirs(os.path.normpath(sub))
        except (OSError, FileExistsError):
            pass
        # Also create a dir with a bogus name in the watch tree
        weird = os.path.join(watch, 'sonarr..evil')
        os.makedirs(weird)
        with open(os.path.join(weird, 'x.torrent'), 'w') as h:
            h.write('x')
        self._old_file(os.path.join(weird, 'x.torrent'))

        calls = []
        monkeypatch.setattr(
            watcher, '_process_file',
            lambda fp, label=None: calls.append((fp, label)),
        )
        watcher._scan()
        assert calls == []


class TestCreateSymlinksWithLabel:

    def _make_watcher(self, tmp_dir):
        completed = os.path.join(tmp_dir, 'completed')
        mount = os.path.join(tmp_dir, 'mount')
        os.makedirs(completed)
        os.makedirs(mount)
        watcher = BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'key', 'realdebrid',
            symlink_enabled=True,
            completed_dir=completed,
            rclone_mount=mount,
            symlink_target_base='/mnt/debrid',
        )
        return watcher, completed, mount

    def test_create_symlinks_with_label_writes_to_label_subdir(self, tmp_dir):
        watcher, completed, mount = self._make_watcher(tmp_dir)
        release = 'My.Show.S01E01'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        with open(os.path.join(release_dir, 'ep.mkv'), 'w') as f:
            f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir, label='sonarr')
        assert count == 1
        link = os.path.join(completed, 'sonarr', release, 'ep.mkv')
        assert os.path.islink(link)
        # Flat path must NOT have been created
        assert not os.path.exists(os.path.join(completed, release))

    def test_create_symlinks_without_label_writes_flat(self, tmp_dir):
        """Regression guard: label=None falls through to legacy flat output."""
        watcher, completed, mount = self._make_watcher(tmp_dir)
        release = 'My.Show.S01E01'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        with open(os.path.join(release_dir, 'ep.mkv'), 'w') as f:
            f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir)
        assert count == 1
        assert os.path.islink(os.path.join(completed, release, 'ep.mkv'))

    def test_create_split_season_symlinks_with_label(self, tmp_dir):
        watcher, completed, mount = self._make_watcher(tmp_dir)
        release = 'Show.S01-S02.1080p'
        release_dir = os.path.join(mount, 'shows', release)
        os.makedirs(release_dir)
        for ep in ('Show.S01E01.mkv', 'Show.S02E01.mkv'):
            with open(os.path.join(release_dir, ep), 'w') as f:
                f.write('data')

        count = watcher._create_symlinks(release, 'shows', release_dir, label='sonarr')
        assert count == 2
        assert os.path.isdir(os.path.join(completed, 'sonarr', 'Show.S01.1080p'))
        assert os.path.isdir(os.path.join(completed, 'sonarr', 'Show.S02.1080p'))
        # Make sure flat-mode dirs were NOT created
        assert not os.path.exists(os.path.join(completed, 'Show.S01.1080p'))


class TestPendingMonitorsWithLabel:

    def _make_watcher(self, tmp_dir):
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(completed)
        return BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
        )

    def test_pending_monitors_persist_label(self, tmp_dir):
        w = self._make_watcher(tmp_dir)
        w._add_pending('torrent1', 'sonarr.torrent', label='sonarr')
        w._add_pending('torrent2', 'radarr.magnet', label='radarr')
        w._add_pending('torrent3', 'flat.torrent')

        entries = {e['torrent_id']: e for e in w._load_pending()}
        assert entries['torrent1']['label'] == 'sonarr'
        assert entries['torrent2']['label'] == 'radarr'
        # label=None should not be persisted, keeping JSON compact
        assert 'label' not in entries['torrent3']

    def test_pending_monitors_load_legacy_without_label(self, tmp_dir):
        """Existing in-flight entries from before the upgrade have no label field."""
        w = self._make_watcher(tmp_dir)
        legacy = [
            {'torrent_id': 't1', 'filename': 'old.torrent',
             'service': 'realdebrid', 'timestamp': time.time()}
        ]
        with open(w._pending_file, 'w') as f:
            json.dump(legacy, f)

        entries = w._load_pending()
        assert len(entries) == 1
        assert entries[0].get('label') is None

    def test_resume_pending_validates_label(self, tmp_dir, monkeypatch):
        """A tampered label value in the JSON must be dropped on resume,
        not piped into os.path.join (directory escape primitive)."""
        w = self._make_watcher(tmp_dir)
        tampered = [
            {'torrent_id': 't1', 'filename': 'x.torrent',
             'service': 'realdebrid', 'timestamp': time.time(),
             'label': '../../etc'},  # path traversal attempt
            {'torrent_id': 't2', 'filename': 'y.torrent',
             'service': 'realdebrid', 'timestamp': time.time(),
             'label': '/etc/cron.d'},  # absolute path attempt
            {'torrent_id': 't3', 'filename': 'z.torrent',
             'service': 'realdebrid', 'timestamp': time.time(),
             'label': ['not', 'a', 'string']},  # wrong type
            {'torrent_id': 't4', 'filename': 'ok.torrent',
             'service': 'realdebrid', 'timestamp': time.time(),
             'label': 'sonarr'},  # valid
        ]
        with open(w._pending_file, 'w') as f:
            json.dump(tampered, f)

        captured = []
        monkeypatch.setattr(
            w, '_start_monitor',
            # **_ swallows the new `debrid` kwarg added in plan 39 phase 2
            # — this test only cares about (tid, label) sanitisation.
            lambda tid, fn, label=None, **_: captured.append((tid, label)),
        )
        w._resume_pending_monitors()
        by_id = dict(captured)
        assert by_id['t1'] is None  # traversal → sanitized
        assert by_id['t2'] is None  # absolute path → sanitized
        assert by_id['t3'] is None  # wrong type → sanitized
        assert by_id['t4'] == 'sonarr'  # valid passes through

    def test_resume_pending_skips_bad_entries(self, tmp_dir, monkeypatch):
        """A non-dict entry must not crash the resume loop and kill the worker."""
        w = self._make_watcher(tmp_dir)
        bad = [
            'banana',  # not a dict
            42,        # not a dict
            {'torrent_id': 't_ok', 'filename': 'x.torrent',
             'service': 'realdebrid', 'timestamp': time.time()},
        ]
        with open(w._pending_file, 'w') as f:
            json.dump(bad, f)

        captured = []
        monkeypatch.setattr(
            w, '_start_monitor',
            # **_ swallows the new `debrid` kwarg added in plan 39 phase 2.
            lambda tid, fn, label=None, **_: captured.append(tid),
        )
        w._resume_pending_monitors()  # must not raise
        assert captured == ['t_ok']


class TestFailedRetryPreservesLabel:

    def test_failed_retry_preserves_label(self, tmp_dir):
        """A labeled failed file moves back to /watch/<label>/ for retry."""
        watch = os.path.join(tmp_dir, 'watch')
        os.makedirs(watch)
        watcher = BlackholeWatcher(watch, 'key', 'realdebrid')
        label_dir = os.path.join(watch, 'failed', 'sonarr')
        os.makedirs(label_dir)
        failed_path = os.path.join(label_dir, 'x.torrent')
        with open(failed_path, 'w') as f:
            f.write('data')
        # Write retry meta with old timestamp so backoff has elapsed
        with open(failed_path + '.meta', 'w') as f:
            json.dump({'retries': 0, 'last_attempt': 0}, f)

        watcher._retry_failed()
        assert not os.path.exists(failed_path)
        assert os.path.exists(os.path.join(watch, 'sonarr', 'x.torrent'))

    def test_flat_retry_still_works(self, tmp_dir):
        """Legacy flat failed/ layout must still be retried to watch_dir root."""
        watch = os.path.join(tmp_dir, 'watch')
        os.makedirs(watch)
        watcher = BlackholeWatcher(watch, 'key', 'realdebrid')
        failed_dir = os.path.join(watch, 'failed')
        os.makedirs(failed_dir)
        failed_path = os.path.join(failed_dir, 'y.magnet')
        with open(failed_path, 'w') as f:
            f.write('magnet:?xt=x')
        with open(failed_path + '.meta', 'w') as f:
            json.dump({'retries': 0, 'last_attempt': 0}, f)

        watcher._retry_failed()
        assert not os.path.exists(failed_path)
        assert os.path.exists(os.path.join(watch, 'y.magnet'))

    def test_retry_does_not_clobber_fresh_drop(self, tmp_dir):
        """If the arr has just dropped a same-filename file in the label dir,
        the retry must leave the failed file in place rather than silently
        overwriting the fresh drop."""
        watch = os.path.join(tmp_dir, 'watch')
        os.makedirs(watch)
        watcher = BlackholeWatcher(watch, 'key', 'realdebrid')
        label_dir = os.path.join(watch, 'sonarr')
        os.makedirs(label_dir)

        # Fresh drop from the arr
        fresh = os.path.join(label_dir, 'x.torrent')
        with open(fresh, 'w') as f:
            f.write('FRESH_CONTENT')

        # Failed file from a prior attempt
        failed_dir = os.path.join(watch, 'failed', 'sonarr')
        os.makedirs(failed_dir)
        failed_path = os.path.join(failed_dir, 'x.torrent')
        with open(failed_path, 'w') as f:
            f.write('OLD_CONTENT')
        with open(failed_path + '.meta', 'w') as f:
            json.dump({'retries': 0, 'last_attempt': 0}, f)

        watcher._retry_failed()
        # Fresh drop is preserved, failed file stays in place
        with open(fresh) as f:
            assert f.read() == 'FRESH_CONTENT'
        assert os.path.exists(failed_path)


class TestAltPendingRecoveryPreservesLabel:

    def test_alt_pending_recovery_preserves_label(self, tmp_dir):
        watch = os.path.join(tmp_dir, 'watch')
        os.makedirs(watch)
        watcher = BlackholeWatcher(watch, 'key', 'realdebrid')
        staged_dir = os.path.join(watch, '.alt_pending', 'sonarr')
        os.makedirs(staged_dir)
        stranded = os.path.join(staged_dir, 'stranded.torrent')
        with open(stranded, 'w') as f:
            f.write('data')

        watcher._recover_alt_pending()
        assert not os.path.exists(stranded)
        recovered = os.path.join(watch, 'failed', 'sonarr', 'stranded.torrent')
        assert os.path.exists(recovered)
        # An interrupted search is no verdict: parked (uncounted) so the
        # search runs again, never marked exhausted.
        assert RetryMeta.is_alt_exhausted(recovered) is False
        assert RetryMeta.parks(recovered) == 1
        assert RetryMeta.read(recovered)[0] == 0

    def test_alt_pending_flat_recovery(self, tmp_dir):
        """Legacy flat .alt_pending/ layout must still be recovered."""
        watch = os.path.join(tmp_dir, 'watch')
        os.makedirs(watch)
        watcher = BlackholeWatcher(watch, 'key', 'realdebrid')
        staged = os.path.join(watch, '.alt_pending')
        os.makedirs(staged)
        stranded = os.path.join(staged, 'flat.torrent')
        with open(stranded, 'w') as f:
            f.write('data')

        watcher._recover_alt_pending()
        assert not os.path.exists(stranded)
        assert os.path.exists(os.path.join(watch, 'failed', 'flat.torrent'))


class TestIterReleaseDirs:

    def test_empty_dir(self, tmp_dir):
        assert list(iter_release_dirs(tmp_dir)) == []

    def test_missing_dir(self, tmp_dir):
        assert list(iter_release_dirs(os.path.join(tmp_dir, 'missing'))) == []

    def test_flat_layout(self, tmp_dir):
        # Release dir containing a file (typical flat release)
        r1 = os.path.join(tmp_dir, 'Show.S01E01')
        os.makedirs(r1)
        with open(os.path.join(r1, 'ep.mkv'), 'w') as f:
            f.write('x')

        got = list(iter_release_dirs(tmp_dir))
        assert len(got) == 1
        label, name, path = got[0]
        assert label is None
        assert name == 'Show.S01E01'
        assert path == r1

    def test_labeled_layout(self, tmp_dir):
        sonarr = os.path.join(tmp_dir, 'sonarr')
        os.makedirs(os.path.join(sonarr, 'Show.S01E01'))
        os.makedirs(os.path.join(sonarr, 'Show.S01E02'))

        radarr = os.path.join(tmp_dir, 'radarr')
        os.makedirs(os.path.join(radarr, 'Movie.2024'))

        got = {(label, name) for label, name, _ in iter_release_dirs(tmp_dir)}
        assert got == {
            ('sonarr', 'Show.S01E01'),
            ('sonarr', 'Show.S01E02'),
            ('radarr', 'Movie.2024'),
        }

    def test_mixed_layout(self, tmp_dir):
        """Flat release dirs and labeled parents coexisting."""
        # Labeled parent (only subdirs, no files)
        sonarr = os.path.join(tmp_dir, 'sonarr')
        os.makedirs(os.path.join(sonarr, 'Show.S01E01'))

        # Flat release dir (has files directly)
        flat = os.path.join(tmp_dir, 'Legacy.Release')
        os.makedirs(flat)
        with open(os.path.join(flat, 'file.mkv'), 'w') as f:
            f.write('x')

        got = {(label, name) for label, name, _ in iter_release_dirs(tmp_dir)}
        assert got == {
            ('sonarr', 'Show.S01E01'),
            (None, 'Legacy.Release'),
        }

    def test_ignores_pending_monitors_file(self, tmp_dir):
        """pending_monitors.json is a file at the top level — must be ignored."""
        pending = os.path.join(tmp_dir, 'pending_monitors.json')
        with open(pending, 'w') as f:
            f.write('[]')
        assert list(iter_release_dirs(tmp_dir)) == []

    def test_empty_label_dir_yields_nothing_and_is_not_flat_release(self, tmp_dir):
        """An empty dir with a label-compatible name must not be treated as a flat release.

        Misclassification would cause _cleanup_symlinks to shutil.rmtree the
        user's label subdir (via 'no valid files' → should_remove=True).
        """
        os.makedirs(os.path.join(tmp_dir, 'sonarr'))  # label-compatible, empty
        assert list(iter_release_dirs(tmp_dir)) == []

    def test_label_dir_with_stray_loose_file_still_classified_as_label(self, tmp_dir):
        """A stray file (e.g. .DS_Store, arr lockfile) inside a label dir must not
        demote the dir to a flat release — that would cause _cleanup_symlinks to
        wipe the entire label tree."""
        sonarr = os.path.join(tmp_dir, 'sonarr')
        os.makedirs(os.path.join(sonarr, 'Show.S01E01'))
        # Loose file alongside the release dir
        with open(os.path.join(sonarr, '.DS_Store'), 'w') as f:
            f.write('noise')

        got = {(label, name) for label, name, _ in iter_release_dirs(tmp_dir)}
        assert got == {('sonarr', 'Show.S01E01')}


class TestCleanupSymlinksLabeled:

    def test_keeps_empty_label_dir_after_cleanup(self, tmp_dir):
        """After every release under a label is removed, the label dir stays —
        it's the arr's blackhole Watch Folder and the arr fails while it's missing."""
        completed = os.path.join(tmp_dir, 'completed')
        sonarr_dir = os.path.join(completed, 'sonarr')
        release_dir = os.path.join(sonarr_dir, 'Old.Release')
        os.makedirs(release_dir)
        # Broken symlink → release gets removed by _cleanup_symlinks
        os.symlink('/nonexistent/path.mkv', os.path.join(release_dir, 'ep.mkv'))

        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
        )
        watcher._cleanup_symlinks()

        assert not os.path.exists(release_dir)
        assert os.path.isdir(sonarr_dir)
        assert os.path.isdir(completed)

    def test_recreates_missing_label_dirs_from_watch_labels(self, tmp_dir):
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(completed)
        for label in ('sonarr', 'radarr', 'failed'):
            os.makedirs(os.path.join(tmp_dir, label))

        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
        )
        watcher._cleanup_symlinks()

        assert os.path.isdir(os.path.join(completed, 'sonarr'))
        assert os.path.isdir(os.path.join(completed, 'radarr'))
        # Reserved names and the completed dir itself are not labels
        assert not os.path.exists(os.path.join(completed, 'failed'))
        assert not os.path.exists(os.path.join(completed, 'completed'))

    def test_labeled_broken_symlink_removed(self, tmp_dir):
        completed = os.path.join(tmp_dir, 'completed')
        sonarr_dir = os.path.join(completed, 'sonarr')
        release_dir = os.path.join(sonarr_dir, 'Show.S01E01')
        os.makedirs(release_dir)
        os.symlink('/nonexistent/gone.mkv', os.path.join(release_dir, 'ep.mkv'))

        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
        )
        watcher._cleanup_symlinks()
        assert not os.path.exists(release_dir)

    def test_empty_label_dir_not_removed_by_cleanup(self, tmp_dir):
        """Regression: cleanup must not misclassify an empty label dir as a
        flat release with no valid files, which would trigger shutil.rmtree."""
        completed = os.path.join(tmp_dir, 'completed')
        sonarr_dir = os.path.join(completed, 'sonarr')
        os.makedirs(sonarr_dir)  # Empty — no releases yet

        watcher = BlackholeWatcher(
            tmp_dir, 'key', 'realdebrid',
            symlink_enabled=True, completed_dir=completed,
        )
        watcher._cleanup_symlinks()
        # Empty label dir must survive cleanup (the user created it for a reason)
        assert os.path.isdir(sonarr_dir)


# ---------------------------------------------------------------------------
# Plan 41 phase A — add-time filter-block cross-rescue
# ---------------------------------------------------------------------------

class TestAddTimeFilterBlockRescue:
    """When RD returns infringing_file on a magnet add and TB is configured,
    the same hash is routed to TB before the file is failed.  Data-loss
    bug — regression here means popular Disney/HBO/Apple titles silently
    vanish into /watch/.alt_pending/ instead of landing on TB.
    """

    _HASH = 'A' * 40  # canonical magnet info-hash
    _MAGNET_CONTENT = f'magnet:?xt=urn:btih:{_HASH}&dn=Andor.S02E01'
    _FILENAME = 'Andor.S02E01.1080p.DSNP.WEB-DL.DDP5.1.Atmos.H.264-FLUX.magnet'

    def _make_watcher(self, tmp_dir, monkeypatch, with_tb=True):
        """BlackholeWatcher with both RD and TB configured."""
        watch_dir = os.path.join(tmp_dir, 'watch')
        completed_dir = os.path.join(tmp_dir, 'completed')
        os.makedirs(watch_dir)
        os.makedirs(completed_dir)

        monkeypatch.setenv('RD_API_KEY', 'rd-key')
        if with_tb:
            monkeypatch.setenv('TORBOX_API_KEY', 'tb-key')
        else:
            monkeypatch.delenv('TORBOX_API_KEY', raising=False)

        watcher = BlackholeWatcher(
            watch_dir, 'rd-key', 'realdebrid',
            symlink_enabled=True,
            completed_dir=completed_dir,
            debrid_api_keys={'realdebrid': 'rd-key', 'torbox': 'tb-key'} if with_tb else {'realdebrid': 'rd-key'},
        )
        return watcher, watch_dir

    def _drop_magnet(self, watch_dir):
        path = os.path.join(watch_dir, self._FILENAME)
        with open(path, 'w') as f:
            f.write(self._MAGNET_CONTENT)
        os.utime(path, (time.time() - 10, time.time() - 10))
        return path

    class _FakeTbClient:
        """Stub TB client matching the surface attempt_add_rescue uses."""

        def __init__(self, configured=True):
            self.configured = configured
            self.delete_calls = []

        def add_magnet(self, h):
            # Should NOT be called — blackhole uses _add_to_torbox instead.
            raise AssertionError('add_magnet should not be called from blackhole rescue')

        def torrent_status(self, tid):
            return 'cached'

        def delete_torrent(self, tid):
            self.delete_calls.append(tid)
            return True

    def test_rescues_to_tb_on_rd_filter_block(self, tmp_dir, monkeypatch):
        watcher, watch_dir = self._make_watcher(tmp_dir, monkeypatch)
        magnet_path = self._drop_magnet(watch_dir)

        # RD says filter-block.  TB cache says yes (probed via search.check_debrid_cache).
        # TB add succeeds.
        rd_calls = []

        def fake_rd_add(file_path, api_key=None):
            rd_calls.append(file_path)
            return False, '{"error":"infringing_file","error_code":35}'

        tb_calls = []

        def fake_tb_add(file_path, api_key=None):
            tb_calls.append(file_path)
            return True, {'data': {'torrent_id': 'tb-123'}}

        monkeypatch.setattr(watcher, '_add_to_realdebrid', fake_rd_add)
        monkeypatch.setattr(watcher, '_add_to_torbox', fake_tb_add)

        def fake_cache(hashes, service=None, api_key=None):
            # Both providers report cached — but RD's filter still hits
            # at the add stage (the cache check is informational, the add
            # is where the filter actually fires).
            return {h.lower(): True for h in hashes}

        monkeypatch.setattr('utils.search.check_debrid_cache', fake_cache)
        # Stub the existing-hashes dedup check to avoid hitting RD's
        # /torrents endpoint during the route decision.
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())

        fake_tb_client = self._FakeTbClient()
        monkeypatch.setattr(
            'utils.debrid_client.get_debrid_client',
            lambda service=None, api_key=None: (fake_tb_client, service),
        )

        # Force routing to RD as primary so the rescue direction is RD→TB
        # even though the cache probe lies and says both are cached.
        monkeypatch.setenv('BLACKHOLE_DEBRID_PRIMARY', 'realdebrid')

        # Capture history events
        history_events = []
        import utils.history as history_mod
        original_log = history_mod.log_event

        def capture_log(*args, **kwargs):
            history_events.append((args, kwargs))
            return original_log(*args, **kwargs)

        monkeypatch.setattr(history_mod, 'log_event', capture_log)

        # Capture monitor starts
        monitor_calls = []
        monkeypatch.setattr(
            watcher, '_start_monitor',
            lambda tid, fn, label=None, debrid=None, **kw: monitor_calls.append((tid, fn, debrid)),
        )

        watcher._process_file(magnet_path)

        # The watch-dir file should be gone (rescued — moved to staged
        # path during rescue, then removed after success).
        assert not os.path.exists(magnet_path), \
            f"magnet should be removed after rescue, still at {magnet_path}"
        # The unique staged path should also be cleaned up post-rescue.
        staging_dir = os.path.join(watch_dir, '.alt_pending')
        if os.path.exists(staging_dir):
            staged_entries = [e for e in os.listdir(staging_dir) if e.startswith('.rescue-')]
            assert staged_entries == [], \
                f"staged rescue file should be removed after success, found: {staged_entries}"
        # TB add was called once via _add_to_torbox.  Plan-41-phase-A
        # rev-2 stages the file under .alt_pending/.rescue-<uuid8>-<name>
        # BEFORE the rescue wait_ready loop to protect against Sonarr
        # re-grab clobbering file_path during a 60s wait — so the TB
        # add now reads from the staged path, not the original.
        assert len(tb_calls) == 1, f"expected exactly one TB add call, got {tb_calls}"
        assert os.path.basename(tb_calls[0]).startswith('.rescue-'), \
            f"TB add should target the rescue-staged file; got {tb_calls[0]}"
        assert os.path.basename(tb_calls[0]).endswith(self._FILENAME), \
            f"staged filename should preserve original suffix; got {tb_calls[0]}"
        # Monitor entry started on TB
        assert len(monitor_calls) == 1
        tid, fn, debrid = monitor_calls[0]
        assert tid == 'tb-123'
        assert debrid == 'torbox'
        # History event emitted with rescue_stage='add_time'
        rescue_events = [
            (a, kw) for a, kw in history_events
            if kw.get('meta', {}).get('cause') == 'debrid_rescued'
        ]
        assert len(rescue_events) == 1, f"expected 1 debrid_rescued event, got {len(rescue_events)}"
        _args, kw = rescue_events[0]
        meta = kw['meta']
        assert meta['rescue_stage'] == 'add_time'
        assert meta['from'] == 'realdebrid'
        assert meta['to'] == 'torbox'

    def test_no_tb_configured_falls_through_to_alt_release(self, tmp_dir, monkeypatch):
        """When only RD is configured, the rescue helper short-circuits and
        the existing alt-release search path runs."""
        watcher, watch_dir = self._make_watcher(tmp_dir, monkeypatch, with_tb=False)
        magnet_path = self._drop_magnet(watch_dir)

        def fake_rd_add(file_path, api_key=None):
            return False, '{"error":"infringing_file","error_code":35}'

        monkeypatch.setattr(watcher, '_add_to_realdebrid', fake_rd_add)
        monkeypatch.setattr('utils.search.check_debrid_cache', lambda *a, **kw: {})
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())

        # Track whether the alt-release thread was kicked off (it's the
        # fallback path when cross-rescue isn't available).
        import threading as _threading
        alt_thread_started = []
        original_thread = _threading.Thread

        class _CapturingThread(original_thread):
            def __init__(self, *a, **kw):
                if 'alt-retry' in kw.get('name', ''):
                    alt_thread_started.append(True)
                super().__init__(*a, **kw)

            def start(self):
                pass  # Don't actually run the alt-release search

        monkeypatch.setattr('utils.blackhole.threading.Thread', _CapturingThread)

        watcher._process_file(magnet_path)

        assert alt_thread_started == [True], \
            "alt-release thread should fire when cross-rescue isn't available"

    def test_tb_also_filter_blocks_blocklists_hash(self, tmp_dir, monkeypatch):
        """If TB also returns infringing_file, the hash is filter-blocked on
        BOTH debrids — annotate the blocklist so future re-grabs short-circuit."""
        watcher, watch_dir = self._make_watcher(tmp_dir, monkeypatch)
        magnet_path = self._drop_magnet(watch_dir)

        def fake_rd_add(file_path, api_key=None):
            return False, '{"error":"infringing_file","error_code":35}'

        def fake_tb_add(file_path, api_key=None):
            return False, '{"error":"infringing_file","error_code":35}'

        monkeypatch.setattr(watcher, '_add_to_realdebrid', fake_rd_add)
        monkeypatch.setattr(watcher, '_add_to_torbox', fake_tb_add)
        monkeypatch.setattr('utils.search.check_debrid_cache',
                            lambda h, service=None, api_key=None: {x.lower(): True for x in h})
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())

        monkeypatch.setattr(
            'utils.debrid_client.get_debrid_client',
            lambda service=None, api_key=None: (self._FakeTbClient(), service),
        )
        monkeypatch.setenv('BLACKHOLE_DEBRID_PRIMARY', 'realdebrid')

        # Mock the blocklist
        blocklist_adds = []
        import utils.blocklist as bl_mod

        class _FakeBlocklist:
            def add(self, h, fn, reason='', source=''):
                blocklist_adds.append((h, fn, reason, source))
                return 'entry-1'

            def is_blocked(self, h):
                return False

            def get_entry(self, h):
                return None

        monkeypatch.setattr('utils.blackhole._blocklist', _FakeBlocklist())

        # Disable alt-release fallback (we're testing the blocklist annotation)
        monkeypatch.setattr(watcher, '_alt_exhausted', lambda fp: True)

        watcher._process_file(magnet_path)

        # Blocklist should have the "filter_blocked_everywhere" annotation.
        # One entry from rescue (the add-time double-block) — alt-release
        # was disabled via _alt_exhausted so no second entry from that path.
        rescue_entries = [
            e for e in blocklist_adds if 'filter_blocked_everywhere' in e[2]
        ]
        assert len(rescue_entries) >= 1, \
            f"expected filter_blocked_everywhere blocklist entry, got {blocklist_adds!r}"

    def test_unsupported_source_does_not_rescue(self, tmp_dir, monkeypatch):
        """ALLDEBRID has no rescue partner — _attempt_add_time_rescue
        returns False quickly without contacting the network."""
        watcher, watch_dir = self._make_watcher(tmp_dir, monkeypatch)
        magnet_path = self._drop_magnet(watch_dir)

        cache_calls = []

        def fake_cache(*args, **kwargs):
            cache_calls.append(args)
            return {}

        monkeypatch.setattr('utils.search.check_debrid_cache', fake_cache)

        result = watcher._attempt_add_time_rescue(
            magnet_path, self._FILENAME, self._HASH,
            'alldebrid', label=None, dispatch={'alldebrid': lambda *a, **kw: (True, {})},
        )
        assert result is False
        # No cache probe was issued — short-circuit before hitting the network
        assert cache_calls == []

    def test_invalid_torrent_does_not_trigger_rescue(self, tmp_dir, monkeypatch):
        """RD code 30 (torrent_file_invalid) is a permanent rejection
        for the hash — cross-rescue would just hit the same wall on TB.
        The _process_file gate compares classify_add_failure(result) ==
        'filter_block' so invalid_torrent falls through to alt-release
        search WITHOUT touching the TB pipeline at all.  Regression
        guard for the code-reviewer's missing-integration-test gap."""
        watcher, watch_dir = self._make_watcher(tmp_dir, monkeypatch)
        magnet_path = self._drop_magnet(watch_dir)

        def fake_rd_add(file_path, api_key=None):
            return False, '{"error":"torrent_file_invalid","error_code":30}'

        tb_calls = []

        def fake_tb_add(file_path, api_key=None):
            tb_calls.append(file_path)
            return True, {'data': {'torrent_id': 'tb-shouldnt-be-called'}}

        monkeypatch.setattr(watcher, '_add_to_realdebrid', fake_rd_add)
        monkeypatch.setattr(watcher, '_add_to_torbox', fake_tb_add)
        monkeypatch.setattr('utils.search.check_debrid_cache',
                            lambda h, service=None, api_key=None: {x.lower(): True for x in h})
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())

        # Stub the alt-release thread so it doesn't fire real work
        import threading as _threading
        original_thread = _threading.Thread

        class _NoOpThread(original_thread):
            def start(self):
                pass

        monkeypatch.setattr('utils.blackhole.threading.Thread', _NoOpThread)

        watcher._process_file(magnet_path)

        # TB add must NOT have been called — invalid_torrent isn't a
        # filter_block, so the rescue gate never opens.
        assert tb_calls == [], \
            f"invalid_torrent must not trigger TB rescue; tb_calls={tb_calls}"

    def test_torrent_file_path_routes_through_rescue(self, tmp_dir, monkeypatch):
        """`.torrent` files (bencoded) should rescue identically to
        `.magnet` files — _add_to_torbox handles both by extension, and
        the rescue closure passes the staged file path through opaquely.
        Regression guard for the code-reviewer's missing-test gap."""
        watcher, watch_dir = self._make_watcher(tmp_dir, monkeypatch)

        # Drop a synthetic .torrent file (content doesn't need to be
        # valid bencoding — _add_to_torbox is mocked).
        torrent_path = os.path.join(watch_dir, 'Andor.S02E01.torrent')
        with open(torrent_path, 'wb') as f:
            f.write(b'd4:infod4:name20:Andor.S02E01.WEB-DL5:filesle4:type5:hashee')
        os.utime(torrent_path, (time.time() - 10, time.time() - 10))

        # Patch the info-hash extractor so we get a deterministic hash
        # without depending on .torrent bencoding.
        monkeypatch.setattr(watcher, '_extract_info_hash_from_file',
                            lambda fp: self._HASH)

        def fake_rd_add(file_path, api_key=None):
            return False, '{"error":"infringing_file","error_code":35}'

        tb_calls = []

        def fake_tb_add(file_path, api_key=None):
            tb_calls.append(file_path)
            return True, {'data': {'torrent_id': 'tb-456'}}

        monkeypatch.setattr(watcher, '_add_to_realdebrid', fake_rd_add)
        monkeypatch.setattr(watcher, '_add_to_torbox', fake_tb_add)
        monkeypatch.setattr('utils.search.check_debrid_cache',
                            lambda h, service=None, api_key=None: {x.lower(): True for x in h})
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())
        monkeypatch.setattr(
            'utils.debrid_client.get_debrid_client',
            lambda service=None, api_key=None: (self._FakeTbClient(), service),
        )
        monkeypatch.setenv('BLACKHOLE_DEBRID_PRIMARY', 'realdebrid')

        monitor_calls = []
        monkeypatch.setattr(
            watcher, '_start_monitor',
            lambda tid, fn, label=None, debrid=None, **kw: monitor_calls.append((tid, fn, debrid)),
        )

        watcher._process_file(torrent_path)

        assert not os.path.exists(torrent_path), \
            f".torrent should be removed after rescue, still at {torrent_path}"
        assert len(tb_calls) == 1
        # Staging preserves the extension so _add_to_torbox's ext branch
        # picks the .torrent code path.
        assert tb_calls[0].endswith('.torrent'), \
            f"staged path should end with .torrent; got {tb_calls[0]}"
        assert monitor_calls == [('tb-456', 'Andor.S02E01.torrent', 'torbox')]


class TestRescueOrphanRecovery:
    """Plan 41 phase A second-pass reviewer fix-up: rescue orphans
    (files staged under ``.alt_pending/.rescue-<uuid8>-<filename>``
    when the container died mid-rescue) must be recovered to ``failed/``
    under their ORIGINAL filename so Sonarr/Radarr's blackhole import
    recognises them on the next retry cycle.  Pre-fix the recovery
    moved them with the ``.rescue-`` prefix intact and they rotted
    silently."""

    def test_restore_basename_strips_prefix(self):
        """Pure-function pin on the prefix-strip regex."""
        from utils.blackhole import _restore_rescue_basename
        assert _restore_rescue_basename(
            '.rescue-deadbeef-Show.Name.S01E01.1080p.WEB-DL.magnet'
        ) == 'Show.Name.S01E01.1080p.WEB-DL.magnet'

    def test_restore_basename_passes_through_non_prefixed(self):
        """Files staged by the older alt-release path have no prefix —
        must be returned unchanged."""
        from utils.blackhole import _restore_rescue_basename
        assert _restore_rescue_basename('Show.Name.S01E01.torrent') == 'Show.Name.S01E01.torrent'

    def test_restore_basename_only_matches_8_hex_chars(self):
        """The regex is anchored to 8 hex chars exactly — a file that
        coincidentally starts with ``.rescue-`` but has a non-hex segment
        (or different length) is NOT treated as a rescue orphan."""
        from utils.blackhole import _restore_rescue_basename
        # 7 hex chars — too short, regex misses, name unchanged.
        assert _restore_rescue_basename('.rescue-deadbee-name') == '.rescue-deadbee-name'
        # 9 hex chars — too long, regex anchors on 8, but then the next
        # char is hex not '-', so the regex doesn't match. Unchanged.
        assert _restore_rescue_basename('.rescue-deadbeef9-name') == '.rescue-deadbeef9-name'
        # Non-hex chars in the uuid slot — must NOT match.
        assert _restore_rescue_basename('.rescue-xyzzy123-name') == '.rescue-xyzzy123-name'

    def test_restore_basename_empty(self):
        from utils.blackhole import _restore_rescue_basename
        assert _restore_rescue_basename('') == ''
        assert _restore_rescue_basename(None) is None

    def test_recover_alt_pending_strips_rescue_prefix(self, tmp_dir):
        """Integration: a rescue orphan in .alt_pending/ gets moved to
        failed/ under its ORIGINAL filename so Sonarr/Radarr's
        blackhole import can recognise it on the next retry."""
        watch_dir = os.path.join(tmp_dir, 'watch')
        alt_pending = os.path.join(watch_dir, '.alt_pending')
        os.makedirs(alt_pending)

        # Simulate a rescue orphan — file staged with the .rescue-<uuid8>- prefix.
        orphan_path = os.path.join(alt_pending, '.rescue-deadbeef-Andor.S02E01.magnet')
        with open(orphan_path, 'w') as f:
            f.write('magnet:?xt=urn:btih:abc')

        watcher = BlackholeWatcher(watch_dir, 'rd-key', 'realdebrid')
        watcher._recover_alt_pending()

        # The rescue orphan must now be in failed/ as ``Andor.S02E01.magnet``
        # (the prefix stripped), NOT ``.rescue-deadbeef-Andor.S02E01.magnet``.
        failed_dir = os.path.join(watch_dir, 'failed')
        assert os.path.isdir(failed_dir)
        recovered = os.path.join(failed_dir, 'Andor.S02E01.magnet')
        assert os.path.isfile(recovered), \
            f"orphan not recovered under original name; failed/ contents: {os.listdir(failed_dir)}"
        # Mangled name must NOT be present.
        mangled = os.path.join(failed_dir, '.rescue-deadbeef-Andor.S02E01.magnet')
        assert not os.path.exists(mangled), \
            f"orphan recovered with prefix intact — Sonarr would not recognise this"

    def test_recover_alt_pending_with_label(self, tmp_dir):
        """Labeled rescue orphan recovered under the matching failed/label/."""
        watch_dir = os.path.join(tmp_dir, 'watch')
        alt_pending_sonarr = os.path.join(watch_dir, '.alt_pending', 'sonarr')
        os.makedirs(alt_pending_sonarr)

        orphan_path = os.path.join(alt_pending_sonarr, '.rescue-cafebabe-Yellowjackets.S02E09.magnet')
        with open(orphan_path, 'w') as f:
            f.write('magnet:?xt=urn:btih:def')

        watcher = BlackholeWatcher(watch_dir, 'rd-key', 'realdebrid')
        watcher._recover_alt_pending()

        recovered = os.path.join(watch_dir, 'failed', 'sonarr', 'Yellowjackets.S02E09.magnet')
        assert os.path.isfile(recovered), \
            f"labeled orphan not recovered correctly; failed/sonarr/ contents: " \
            f"{os.listdir(os.path.join(watch_dir, 'failed', 'sonarr')) if os.path.isdir(os.path.join(watch_dir, 'failed', 'sonarr')) else 'missing'}"

    def test_recover_alt_pending_legacy_no_prefix_unchanged(self, tmp_dir):
        """Alt-release-path orphans (no .rescue- prefix) keep their
        original behaviour — moved to failed/ with the same name."""
        watch_dir = os.path.join(tmp_dir, 'watch')
        alt_pending = os.path.join(watch_dir, '.alt_pending')
        os.makedirs(alt_pending)

        # No prefix — pre-plan-41 alt-release staging.
        orphan_path = os.path.join(alt_pending, 'Old.Style.Release.torrent')
        with open(orphan_path, 'w') as f:
            f.write('d4:infod4:name3:Olde')

        watcher = BlackholeWatcher(watch_dir, 'rd-key', 'realdebrid')
        watcher._recover_alt_pending()

        recovered = os.path.join(watch_dir, 'failed', 'Old.Style.Release.torrent')
        assert os.path.isfile(recovered), \
            f"non-prefixed orphan should recover unchanged; failed/ contents: " \
            f"{os.listdir(os.path.join(watch_dir, 'failed'))}"

    def test_recover_alt_pending_rescue_orphan_not_alt_exhausted(self, tmp_dir):
        """Neither orphan may be marked alt_exhausted on recovery — that
        flag makes _retry_failed skip the file forever (permanent
        dead-end).  A rescue orphan never ran an alt-release search; an
        alt-release orphan's search was interrupted, which is no verdict
        on the alternatives either."""
        from utils.blackhole import RetryMeta
        watch_dir = os.path.join(tmp_dir, 'watch')
        alt_pending = os.path.join(watch_dir, '.alt_pending')
        os.makedirs(alt_pending)

        rescue_orphan = os.path.join(alt_pending, '.rescue-deadbeef-Andor.S02E01.magnet')
        with open(rescue_orphan, 'w') as f:
            f.write('magnet:?xt=urn:btih:' + 'a' * 40)
        legacy_orphan = os.path.join(alt_pending, 'Old.Style.Release.magnet')
        with open(legacy_orphan, 'w') as f:
            f.write('magnet:?xt=urn:btih:' + 'b' * 40)

        watcher = BlackholeWatcher(watch_dir, 'rd-key', 'realdebrid')
        watcher._recover_alt_pending()

        failed_dir = os.path.join(watch_dir, 'failed')
        recovered_rescue = os.path.join(failed_dir, 'Andor.S02E01.magnet')
        recovered_legacy = os.path.join(failed_dir, 'Old.Style.Release.magnet')
        assert os.path.isfile(recovered_rescue)
        assert os.path.isfile(recovered_legacy)
        assert not RetryMeta.is_alt_exhausted(recovered_rescue), \
            "rescue orphan wrongly marked alt_exhausted — _retry_failed would skip it forever"
        assert not RetryMeta.is_alt_exhausted(recovered_legacy), \
            "interrupted alt-release orphan marked exhausted — never retried"


class TestAltReleaseProviderBinding:
    """The alt-release / compromise chain must bind torrent-ID extraction
    and the symlink monitor to the ROUTED provider, not the primary.
    Regression: with RD primary and the handler routed to TorBox,
    _extract_torrent_id defaulted to RD's schema (str(result)) and the
    monitor polled RD for a TorBox torrent — content landed on TorBox
    but was never symlinked."""

    def test_try_releases_binds_routed_debrid(self, tmp_dir, monkeypatch):
        watch_dir = os.path.join(tmp_dir, 'watch')
        os.makedirs(watch_dir)
        watcher = BlackholeWatcher(watch_dir, 'rd-key', 'realdebrid',
                                   symlink_enabled=True)

        orig_path = os.path.join(tmp_dir, 'orig.magnet')
        with open(orig_path, 'w') as f:
            f.write('magnet:?xt=urn:btih:' + 'c' * 40)

        tb_result = {'success': True, 'data': {'torrent_id': 999}}
        captured = {}
        monkeypatch.setattr(
            watcher, '_start_monitor',
            lambda tid, fn, label=None, debrid=None, **_: captured.update(
                {'tid': tid, 'debrid': debrid}),
        )

        releases = [{'guid': 'magnet:?xt=urn:btih:' + 'd' * 40,
                     'title': 'Alt.Release.1080p'}]
        ok = watcher._try_releases(
            releases, lambda path, **_: (True, tb_result),
            'orig.magnet', orig_path, label=None, debrid='torbox',
        )
        assert ok is True
        assert captured['tid'] == '999', \
            f"TorBox result parsed with wrong provider schema: {captured['tid']!r}"
        assert captured['debrid'] == 'torbox', \
            "monitor not bound to the routed provider"


class TestRescueStagingFilenameLength:
    """Plan 41 phase A second-pass reviewer fix-up: long multi-byte
    filenames (Russian-tracker releases with Cyrillic in the .torrent
    name) can push the staged basename over POSIX NAME_MAX (255
    bytes).  Truncation in the staging path keeps ``os.rename`` from
    raising ENAMETOOLONG and silently dropping the rescue.
    """

    _HASH = 'A' * 40

    def _make_watcher(self, tmp_dir, monkeypatch):
        watch_dir = os.path.join(tmp_dir, 'watch')
        completed_dir = os.path.join(tmp_dir, 'completed')
        os.makedirs(watch_dir)
        os.makedirs(completed_dir)
        monkeypatch.setenv('RD_API_KEY', 'rd-key')
        monkeypatch.setenv('TORBOX_API_KEY', 'tb-key')
        return BlackholeWatcher(
            watch_dir, 'rd-key', 'realdebrid',
            symlink_enabled=True,
            completed_dir=completed_dir,
            debrid_api_keys={'realdebrid': 'rd-key', 'torbox': 'tb-key'},
        ), watch_dir

    def test_long_filename_staged_under_name_max(self, tmp_dir, monkeypatch):
        """A 240-byte filename + .rescue-<uuid8>- prefix would exceed
        NAME_MAX without truncation.  Verify the staged basename is
        capped so ``os.rename`` succeeds."""
        watcher, watch_dir = self._make_watcher(tmp_dir, monkeypatch)
        # 240-char filename — plus the 17-byte prefix overhead would
        # push past 255 if not truncated.
        long_filename = 'A' * 240 + '.magnet'
        magnet_path = os.path.join(watch_dir, long_filename)
        with open(magnet_path, 'w') as f:
            f.write(f'magnet:?xt=urn:btih:{self._HASH}')
        os.utime(magnet_path, (time.time() - 10, time.time() - 10))

        def fake_rd_add(file_path, api_key=None):
            return False, '{"error":"infringing_file","error_code":35}'

        tb_calls = []

        def fake_tb_add(file_path, api_key=None):
            tb_calls.append(file_path)
            return True, {'data': {'torrent_id': 'tb-long-1'}}

        monkeypatch.setattr(watcher, '_add_to_realdebrid', fake_rd_add)
        monkeypatch.setattr(watcher, '_add_to_torbox', fake_tb_add)
        monkeypatch.setattr('utils.search.check_debrid_cache',
                            lambda h, service=None, api_key=None: {x.lower(): True for x in h})
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())

        class _FakeTbClient:
            configured = True

            def add_magnet(self, h):
                raise AssertionError('should not be called')

            def torrent_status(self, tid):
                return 'cached'

            def delete_torrent(self, tid):
                return True

        monkeypatch.setattr(
            'utils.debrid_client.get_debrid_client',
            lambda service=None, api_key=None: (_FakeTbClient(), service),
        )
        monkeypatch.setenv('BLACKHOLE_DEBRID_PRIMARY', 'realdebrid')
        monkeypatch.setattr(watcher, '_start_monitor', lambda *a, **kw: None)

        # Should not raise (used to raise ENAMETOOLONG inside the staging
        # os.rename before the truncation fix).
        watcher._process_file(magnet_path)

        # Rescue should have run successfully.
        assert len(tb_calls) == 1
        # The staged basename used for the TB add must fit under NAME_MAX.
        assert len(os.path.basename(tb_calls[0]).encode('utf-8')) <= 255, \
            f"staged basename exceeds NAME_MAX: {os.path.basename(tb_calls[0])!r}"


class TestRescueRestoreAtomicity:
    """Plan 41 phase A second-pass reviewer fix-up: the rescue-failure
    restore path uses ``os.link`` + ``os.unlink`` instead of a
    check-then-rename sequence so a fresh Sonarr drop landing at
    ``file_path`` during the rescue wait cannot be silently
    overwritten by the staged file.
    """

    _HASH = 'A' * 40

    def _make_watcher(self, tmp_dir, monkeypatch, with_tb=True):
        watch_dir = os.path.join(tmp_dir, 'watch')
        completed_dir = os.path.join(tmp_dir, 'completed')
        os.makedirs(watch_dir)
        os.makedirs(completed_dir)
        monkeypatch.setenv('RD_API_KEY', 'rd-key')
        if with_tb:
            monkeypatch.setenv('TORBOX_API_KEY', 'tb-key')
        return BlackholeWatcher(
            watch_dir, 'rd-key', 'realdebrid',
            symlink_enabled=True,
            completed_dir=completed_dir,
            debrid_api_keys={'realdebrid': 'rd-key', 'torbox': 'tb-key'} if with_tb else {'realdebrid': 'rd-key'},
        ), watch_dir

    def test_fresh_drop_during_rescue_wait_preserves_both_files(self, tmp_dir, monkeypatch):
        """Simulate Sonarr re-grabbing the same filename while our rescue
        is in flight: the fresh drop at file_path survives, AND the
        rescue's staged content survives under its unique name."""
        watcher, watch_dir = self._make_watcher(tmp_dir, monkeypatch)
        filename = 'Andor.S02E01.magnet'
        original_path = os.path.join(watch_dir, filename)
        with open(original_path, 'w') as f:
            f.write('magnet:?xt=urn:btih:' + self._HASH + '&n=original')
        os.utime(original_path, (time.time() - 10, time.time() - 10))

        def fake_rd_add(file_path, api_key=None):
            return False, '{"error":"infringing_file","error_code":35}'

        # Closure: during the alt_add_fn call, simulate Sonarr dropping
        # a new file at the ORIGINAL file_path while we're "waiting"
        # for the alt add to complete.  The rescue's restore path
        # should then leave the original at the staged path.
        def fake_tb_add(file_path, api_key=None):
            # Fresh Sonarr drop arrives mid-rescue, before we've decided
            # success/failure.
            with open(original_path, 'w') as f:
                f.write('magnet:?xt=urn:btih:' + self._HASH + '&n=fresh-drop')
            # Then we return a failure so the rescue tries to restore.
            return False, '{"error":"rate limit exceeded"}'

        monkeypatch.setattr(watcher, '_add_to_realdebrid', fake_rd_add)
        monkeypatch.setattr(watcher, '_add_to_torbox', fake_tb_add)
        monkeypatch.setattr('utils.search.check_debrid_cache',
                            lambda h, service=None, api_key=None: {x.lower(): True for x in h})
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())

        class _FakeTbClient:
            configured = True

            def add_magnet(self, h):
                raise AssertionError('unreached')

            def torrent_status(self, tid):
                return ''

            def delete_torrent(self, tid):
                return True

        monkeypatch.setattr(
            'utils.debrid_client.get_debrid_client',
            lambda service=None, api_key=None: (_FakeTbClient(), service),
        )
        monkeypatch.setenv('BLACKHOLE_DEBRID_PRIMARY', 'realdebrid')

        # Disable the existing alt-release fallback so we can observe
        # the rescue-restore behaviour in isolation.
        import threading as _threading

        class _NoOpThread(_threading.Thread):
            def start(self):
                pass

        monkeypatch.setattr('utils.blackhole.threading.Thread', _NoOpThread)

        watcher._process_file(original_path)

        # After _process_file: fresh drop has been processed by the
        # post-rescue rejection-handling path (alt-release staging or
        # failed-dir move).  We don't care WHICH happened — both are
        # legitimate outcomes for an ``infringing_file``-shaped failure
        # after rescue couldn't recover.  We DO care that:
        #   (a) the fresh-drop content survived rather than being
        #       overwritten by the older staged file, and
        #   (b) the rescue's staged file remained at its unique
        #       .rescue-* name for manual recovery.
        # Walk the watch-dir tree looking for the content markers.
        fresh_drop_survived = False
        rescue_orphan_survived = False
        for dp, _dn, files in os.walk(watch_dir):
            for fn in files:
                fpath = os.path.join(dp, fn)
                try:
                    with open(fpath) as f:
                        body = f.read()
                except OSError:
                    continue
                if 'fresh-drop' in body:
                    fresh_drop_survived = True
                if 'n=original' in body and fn.startswith('.rescue-'):
                    rescue_orphan_survived = True

        assert fresh_drop_survived, \
            "Fresh Sonarr drop must survive the rescue-restore path " \
            "(silently overwritten = data loss)"
        assert rescue_orphan_survived, \
            "Rescue's staged file must remain under its unique .rescue-* " \
            "name for manual recovery — collision-with-fresh-drop case"


class TestScannerHandoff:
    """Mount-timeout-but-confirmed-ready hand-off to the library scanner.

    When a torrent is confirmed added + ready on the debrid but doesn't
    surface on the rclone mount within mount_poll_timeout (common under
    TorBox 429 rate-limiting), the worker must NOT treat it as a hard
    failure.  It registers a 'to-debrid' library pending entry so the
    scanner resolves it on a later pass.
    """

    @pytest.fixture(autouse=True)
    def _isolate_prefs(self, tmp_dir, monkeypatch):
        import utils.library_prefs as lp
        monkeypatch.setattr(lp, 'PREFS_PATH', os.path.join(tmp_dir, 'library_prefs.json'))
        monkeypatch.setattr(lp, 'PENDING_PATH', os.path.join(tmp_dir, 'library_pending.json'))

    # ── _register_scanner_handoff unit tests ──────────────────────────

    def test_handoff_movie_registers_pending(self):
        import utils.library_prefs as lp
        from utils.library import normalize_title
        watcher = BlackholeWatcher('/tmp', 'key', 'realdebrid')
        ok = watcher._register_scanner_handoff(
            'Inside.Out.2.2024.1080p.WEB-DL.x264.magnet')
        assert ok is True
        pending = lp.get_all_pending()
        key = normalize_title('Inside Out 2')
        assert key in pending
        entry = pending[key]
        assert entry['direction'] == 'to-debrid'
        assert entry['episodes'] == [{'season': 0, 'episode': 0}]
        assert entry.get('created')  # escalation clock starts

    def test_handoff_show_single_episode(self):
        import utils.library_prefs as lp
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        ok = watcher._register_scanner_handoff(
            'The.Show.S01E05.1080p.WEB.H264-GROUP.torrent')
        assert ok is True
        pending = lp.get_all_pending()
        # exactly one entry, direction to-debrid, the parsed episode
        assert len(pending) == 1
        entry = next(iter(pending.values()))
        assert entry['direction'] == 'to-debrid'
        assert entry['episodes'] == [{'season': 1, 'episode': 5}]

    def test_handoff_show_episode_range(self):
        import utils.library_prefs as lp
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        ok = watcher._register_scanner_handoff(
            'The.Show.S02E01-E03.1080p.WEB.torrent')
        assert ok is True
        entry = next(iter(lp.get_all_pending().values()))
        assert entry['episodes'] == [
            {'season': 2, 'episode': 1},
            {'season': 2, 'episode': 2},
            {'season': 2, 'episode': 3},
        ]

    def test_handoff_season_pack_skips(self):
        """Season pack (no parseable episodes) must NOT register pending —
        an empty episode list would falsely escalate to debrid-unavailable
        even after the scanner creates symlinks."""
        import utils.library_prefs as lp
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        ok = watcher._register_scanner_handoff(
            'The.Show.S03.1080p.WEB.Complete.Season.torrent')
        assert ok is False
        assert lp.get_all_pending() == {}

    def test_handoff_multi_season_pack_skips(self):
        """Multi-season pack (S01-S05) parses as is_tv=False — must NOT
        register a bogus movie (0,0) entry under the show's title (would
        never resolve and falsely escalate to debrid-unavailable)."""
        import utils.library_prefs as lp
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        ok = watcher._register_scanner_handoff(
            'The.Show.S01-S05.1080p.WEB.Complete.torrent')
        assert ok is False
        assert lp.get_all_pending() == {}

    def test_handoff_cross_season_range_skips(self):
        """Cross-season episode range (S01E01-S02E10) can't be one
        (season, episodes) entry — must skip, not register a partial list."""
        import utils.library_prefs as lp
        watcher = BlackholeWatcher('/tmp', 'key', 'torbox')
        ok = watcher._register_scanner_handoff(
            'The.Show.S01E01-S02E10.1080p.WEB.torrent')
        assert ok is False
        assert lp.get_all_pending() == {}

    # ── timeout-branch integration ────────────────────────────────────

    def _make_symlink_watcher(self, tmp_dir, debrid):
        completed = os.path.join(tmp_dir, 'completed')
        os.makedirs(completed, exist_ok=True)
        return BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'key', debrid,
            symlink_enabled=True, completed_dir=completed,
            rclone_mount=os.path.join(tmp_dir, 'data'),
            mount_poll_timeout=0.3, mount_poll_interval=0.02,
            late_arrival_window=0.15, late_arrival_poll=0.02,
        )

    @pytest.fixture(autouse=True)
    def _no_real_scan(self, monkeypatch):
        """Record library-scan triggers instead of running the scheduler."""
        import utils.task_scheduler as ts
        import utils.blackhole as bh
        self.scans = []
        monkeypatch.setattr(ts.scheduler, 'run_now',
                            lambda name: self.scans.append(name) or True)
        monkeypatch.setattr(ts.scheduler, 'get_task', lambda name: {'name': name})
        # A scanner where every scan we start links the folder.
        self.linked = False
        self.busy = []                      # effects_busy() answers, consumed in order
        self.passes = 0                     # completed link passes
        scanner = type('S', (), {
            'linked_from': lambda _s, folder, since=None: self.linked,
            'effects_busy': lambda _s: self.busy.pop(0) if self.busy else False,
            'link_passes': lambda _s: self.passes,
        })()
        monkeypatch.setattr('utils.library.get_scanner', lambda: scanner)

        def run_now(name):
            self.scans.append(name)
            self.linked = True
            return True
        monkeypatch.setattr(ts.scheduler, 'run_now', run_now)

    def _after_handoff(self, watcher, monkeypatch):
        """An Event set once the mount wait has timed out and handed off, and
        a find() that only hits after that (no clock races)."""
        handed = threading.Event()
        real = watcher._register_scanner_handoff
        monkeypatch.setattr(watcher, '_register_scanner_handoff',
                            lambda fn: (real(fn), handed.set())[0])

        def find(*a, **k):
            return ('/data/torbox/x', 'movies', 'x') if handed.is_set() else (None, None, None)
        return find

    def _drive_timeout(self, watcher, monkeypatch, torrent_id, filename,
                       debrid, ready_status, label=None, find=None):
        """Run _monitor_and_symlink with stubs so it reaches the Phase-2
        mount-timeout branch (ready on debrid, never on mount)."""
        status_attr = {
            'realdebrid': '_check_realdebrid_status',
            'torbox': '_check_torbox_status',
        }[debrid]
        monkeypatch.setattr(
            watcher, status_attr,
            lambda tid, api_key=None: (ready_status, {'filename': filename}))
        monkeypatch.setattr(watcher, '_has_usable_media_files',
                            lambda *a, **k: True)
        monkeypatch.setattr(watcher, '_extract_release_name',
                            lambda info, debrid=None: filename.rsplit('.', 1)[0])
        monkeypatch.setattr(watcher, '_extract_filenames_from_info',
                            lambda *a, **k: [])
        # Never surfaces on the mount (unless a test passes ``find``) → forces
        # the timeout branch.
        monkeypatch.setattr(watcher, '_find_on_mount',
                            find or (lambda *a, **k: (None, None, None)))
        # Seed the blackhole monitor entry so we can assert it's removed.
        watcher._add_pending(torrent_id, filename, label=label, debrid=debrid)
        watcher._monitor_and_symlink(torrent_id, filename, label, debrid)

    def test_mount_timeout_movie_hands_off(self, tmp_dir, monkeypatch):
        import utils.library_prefs as lp
        from utils.library import normalize_title
        watcher = self._make_symlink_watcher(tmp_dir, 'realdebrid')
        self._drive_timeout(
            watcher, monkeypatch, 'rd-abc',
            'Inside.Out.2.2024.1080p.WEB-DL.x264.magnet',
            'realdebrid', 'downloaded')
        # Library pending registered for the scanner.
        pending = lp.get_all_pending()
        assert normalize_title('Inside Out 2') in pending
        assert pending[normalize_title('Inside Out 2')]['direction'] == 'to-debrid'
        # Blackhole monitor handed off (removed) — not retried / resumed.
        assert all(e['torrent_id'] != 'rd-abc' for e in watcher._load_pending())

    def test_mount_timeout_show_hands_off(self, tmp_dir, monkeypatch):
        """Sonarr parity: a show grab takes the same hand-off path."""
        import utils.library_prefs as lp
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        self._drive_timeout(
            watcher, monkeypatch, 'tb-xyz',
            'The.Show.S01E05.1080p.WEB.H264-GROUP.torrent',
            'torbox', 'completed', label='sonarr')
        pending = lp.get_all_pending()
        assert len(pending) == 1
        entry = next(iter(pending.values()))
        assert entry['direction'] == 'to-debrid'
        assert entry['episodes'] == [{'season': 1, 'episode': 5}]
        assert all(e['torrent_id'] != 'tb-xyz' for e in watcher._load_pending())


    # ── TorBox listing lag: keep re-reading, and watch past the timeout ──

    def test_mount_wait_rereads_the_listing_more_than_once(self, tmp_dir, monkeypatch):
        """TorBox can list a ready torrent minutes after its API says ready;
        one re-list at the start of the wait isn't enough."""
        import utils.blackhole as bh
        calls = []
        monkeypatch.setattr(bh, '_coalesced_root_refresh', lambda **k: calls.append(1) or True)
        monkeypatch.setattr(bh, '_MOUNT_REFRESH_EVERY_S', 0.05)
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        self._drive_timeout(watcher, monkeypatch, 'tb-1',
                            'Crimson.Tide.1995.1080p.WEB-DL.magnet', 'torbox', 'completed')
        assert len(calls) >= 4      # at the start, during the wait, and while watching late

    def test_late_arrival_runs_the_library_scan(self, tmp_dir, monkeypatch):
        """Surfaces after the timeout → the library scan runs right away
        (it links, tells the arr and refreshes Plex), instead of an hour later."""
        import utils.library_prefs as lp
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_coalesced_root_refresh', lambda **k: True)
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        watcher.late_arrival_window = 2.0
        made = []
        monkeypatch.setattr(watcher, '_create_symlinks', lambda *a, **k: made.append(1) or 1)
        find = self._after_handoff(watcher, monkeypatch)
        self._drive_timeout(watcher, monkeypatch, 'tb-2',
                            'Crimson.Tide.1995.1080p.WEB-DL.magnet', 'torbox', 'completed',
                            find=find)
        assert self.scans == ['library_scan']
        assert made == []           # the scan links it; no second /completed copy
        assert lp.get_all_pending()                     # handoff safety net still registered
        assert all(e['torrent_id'] != 'tb-2' for e in watcher._load_pending())

    def test_late_watch_gives_up_after_its_window(self, tmp_dir, monkeypatch):
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_coalesced_root_refresh', lambda **k: True)
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        t0 = time.monotonic()
        self._drive_timeout(watcher, monkeypatch, 'tb-3',
                            'Crimson.Tide.1995.1080p.WEB-DL.magnet', 'torbox', 'completed')
        assert time.monotonic() - t0 < 2
        assert self.scans == []
        assert all(e['torrent_id'] != 'tb-3' for e in watcher._load_pending())

    def test_late_arrival_retries_while_a_scan_is_already_running(self, tmp_dir, monkeypatch):
        """A scan that started before the item surfaced may miss it: retry until
        one starts after."""
        import utils.blackhole as bh
        import utils.task_scheduler as ts
        monkeypatch.setattr(bh, '_coalesced_root_refresh', lambda **k: True)
        answers = iter([False, False, True])

        def run_now(name):          # busy twice, then a scan starts
            self.scans.append(name)
            started = next(answers)
            if started:
                self.linked = True
            return started
        monkeypatch.setattr(ts.scheduler, 'run_now', run_now)
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        watcher.late_arrival_window = 2.0
        find = self._after_handoff(watcher, monkeypatch)
        self._drive_timeout(watcher, monkeypatch, 'tb-4',
                            'Crimson.Tide.1995.1080p.WEB-DL.magnet', 'torbox', 'completed',
                            find=find)
        assert self.scans == ['library_scan'] * 3

    def test_stop_ends_the_late_watch_promptly(self, tmp_dir, monkeypatch):
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_coalesced_root_refresh', lambda **k: True)
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        watcher.late_arrival_window = 60
        watcher.late_arrival_poll = 30
        threading.Timer(0.5, watcher._stop_event.set).start()
        t0 = time.monotonic()
        self._drive_timeout(watcher, monkeypatch, 'tb-5',
                            'Crimson.Tide.1995.1080p.WEB-DL.magnet', 'torbox', 'completed')
        assert time.monotonic() - t0 < 3
        assert self.scans == []
        # kept, so the grab is picked up again after the restart
        assert any(e['torrent_id'] == 'tb-5' for e in watcher._load_pending())

    def test_resume_after_restart_doesnt_hand_off_twice(self, tmp_dir, monkeypatch):
        """A restart mid-watch resumes the grab: no second hand-off event, and
        the late window still counts from the first hand-off."""
        import utils.blackhole as bh
        events = []
        monkeypatch.setattr(bh, '_coalesced_root_refresh', lambda **k: True)
        monkeypatch.setattr(bh, '_history', type('H', (), {
            'log_event': staticmethod(lambda *a, **k: events.append(k.get('meta', {}).get('cause')))})())
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        watcher.late_arrival_window = 60
        watcher.late_arrival_poll = 30
        threading.Timer(0.5, watcher._stop_event.set).start()
        fn = 'Crimson.Tide.1995.1080p.WEB-DL.magnet'
        self._drive_timeout(watcher, monkeypatch, 'tb-8', fn, 'torbox', 'completed')
        assert events.count('blackhole_mount_handoff') == 1
        entry = next(e for e in watcher._load_pending() if e['torrent_id'] == 'tb-8')
        assert entry.get('handed_off_at')
        # the restarted watcher resumes the same entry
        again = self._make_symlink_watcher(tmp_dir, 'torbox')
        again.late_arrival_window = 0.15
        self._drive_timeout(again, monkeypatch, 'tb-8', fn, 'torbox', 'completed')
        assert events.count('blackhole_mount_handoff') == 1
        assert all(e['torrent_id'] != 'tb-8' for e in again._load_pending())

    def test_resumed_hand_off_skips_the_mount_wait(self, tmp_dir, monkeypatch):
        """After a restart, a grab already handed off goes straight back to its
        late watch (no second 5-minute wait, no /completed race)."""
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_coalesced_root_refresh', lambda **k: True)
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        watcher.mount_poll_timeout = 30
        watcher.late_arrival_window = 2.0
        fn = 'Crimson.Tide.1995.1080p.WEB-DL.magnet'
        watcher._add_pending('tb-9', fn, debrid='torbox')
        watcher._mark_handed_off('tb-9', time.time() - 0.5)   # handed off before the restart
        made = []
        monkeypatch.setattr(watcher, '_create_symlinks', lambda *a, **k: made.append(1) or 1)
        t0 = time.monotonic()
        self._drive_timeout(watcher, monkeypatch, 'tb-9', fn, 'torbox', 'completed',
                            find=lambda *a, **k: ('/data/torbox/x', 'movies', 'x'))
        assert time.monotonic() - t0 < 5
        assert made == []                      # the scan links it, not /completed
        assert self.scans == ['library_scan']

    def test_resumed_hand_off_past_its_window_just_ends(self, tmp_dir, monkeypatch):
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_coalesced_root_refresh', lambda **k: True)
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        watcher.mount_poll_timeout = 30
        fn = 'Crimson.Tide.1995.1080p.WEB-DL.magnet'
        watcher._add_pending('tb-10', fn, debrid='torbox')
        watcher._mark_handed_off('tb-10', time.time() - 3 * 3600)
        t0 = time.monotonic()
        self._drive_timeout(watcher, monkeypatch, 'tb-10', fn, 'torbox', 'completed')
        assert time.monotonic() - t0 < 5
        assert self.scans == []
        assert all(e['torrent_id'] != 'tb-10' for e in watcher._load_pending())

    def test_realdebrid_keeps_the_single_relist_and_no_late_watch(self, tmp_dir, monkeypatch):
        """Zurg has no TorBox-style listing lag, and every re-list also hits
        the TorBox mount: Real-Debrid grabs behave as before."""
        import utils.blackhole as bh
        calls = []
        monkeypatch.setattr(bh, '_coalesced_root_refresh', lambda **k: calls.append(1) or True)
        monkeypatch.setattr(bh, '_MOUNT_REFRESH_EVERY_S', 0.05)
        watcher = self._make_symlink_watcher(tmp_dir, 'realdebrid')
        watcher.late_arrival_window = 30
        t0 = time.monotonic()
        self._drive_timeout(watcher, monkeypatch, 'rd-6',
                            'Crimson.Tide.1995.1080p.WEB-DL.magnet', 'realdebrid', 'downloaded')
        assert time.monotonic() - t0 < 3
        assert calls == [1]
        assert self.scans == []

    def test_a_mount_error_doesnt_end_the_late_watch(self, tmp_dir, monkeypatch):
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_coalesced_root_refresh', lambda **k: True)
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        watcher.late_arrival_window = 2.0
        hit = self._after_handoff(watcher, monkeypatch)
        state = {'n': 0}

        def find(*a, **k):
            r = hit()
            if r[0]:
                state['n'] += 1
                if state['n'] == 1:
                    raise OSError(107, 'Transport endpoint is not connected')
            return r
        self._drive_timeout(watcher, monkeypatch, 'tb-7',
                            'Crimson.Tide.1995.1080p.WEB-DL.magnet', 'torbox', 'completed',
                            find=find)
        assert self.scans == ['library_scan']

    # ── zurgarr's own TorBox adds (Wanted recovery, manual search) ────

    # ── the TorBox fast lane ──────────────────────────────────────────

    @pytest.fixture
    def lane(self, tmp_dir, monkeypatch):
        import utils.fast_lane_registry as reg
        monkeypatch.setenv('TORBOX_FAST_LANE', 'true')
        monkeypatch.setenv('TORBOX_MOUNT_NAME', 'torbox')
        monkeypatch.setattr(reg, 'REGISTRY_PATH', os.path.join(tmp_dir, 'fast_lane.json'))
        reg._reset_for_tests()
        admitted = []
        monkeypatch.setattr('utils.fast_lane.admit_record',
                            lambda record: admitted.append(record) or True)
        yield admitted
        reg._reset_for_tests()

    def _register(self, folder, tid=9):
        import utils.fast_lane_registry as reg
        reg.admit(reg.FastLaneEntry(tid, folder, [reg.FastLaneFile('v.mkv', 1, 1)], 0.0, 0.0))

    def _spy_links(self, watcher, monkeypatch):
        made = []
        monkeypatch.setattr(watcher, '_create_symlinks',
                            lambda *a, **k: made.append(k.get('debrid')) or 1)
        monkeypatch.setattr(watcher, '_audit_release_completeness', lambda *a, **k: None)
        return made

    def test_ready_torbox_grab_is_admitted_and_linked_via_the_fast_lane(self, tmp_dir, monkeypatch, lane):
        monkeypatch.setattr('os.path.ismount', lambda p: p.endswith('torbox_fast'))
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        fast = os.path.join(tmp_dir, 'data', 'torbox_fast', 'Rel')
        made = self._spy_links(watcher, monkeypatch)
        self._drive_timeout(watcher, monkeypatch, 'tb-f1', 'Rel.2020.1080p.torrent', 'torbox',
                            'completed', find=lambda *a, **k: (fast, '', 'Rel'))
        assert len(lane) == 1
        assert made == ['torbox_fast']

    def test_unregistered_grab_links_as_today(self, tmp_dir, monkeypatch, lane):
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        tb = os.path.join(tmp_dir, 'data', 'torbox', 'Rel')
        made = self._spy_links(watcher, monkeypatch)
        self._drive_timeout(watcher, monkeypatch, 'tb-f2', 'Rel.2020.1080p.torrent', 'torbox',
                            'completed', find=lambda *a, **k: (tb, '', 'Rel'))
        assert made == ['torbox']

    def test_fast_lane_off_never_classifies_a_path_as_fast(self, tmp_dir, monkeypatch, lane):
        """With the lane off there is no fast mount — never fall back to the
        main mount, which would make every path look like a fast-lane one."""
        monkeypatch.setenv('TORBOX_FAST_LANE', 'false')
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        made = self._spy_links(watcher, monkeypatch)
        self._drive_timeout(watcher, monkeypatch, 'tb-f3', 'Rel.2020.1080p.torrent', 'torbox',
                            'completed', find=lambda *a, **k: (os.path.join(tmp_dir, 'data', 'x', 'Rel'), '', 'Rel'))
        assert made == ['torbox']

    def test_registered_folder_falls_back_to_torbox_when_the_lane_is_down(self, tmp_dir, lane, monkeypatch):
        """A dead or unmounted fast lane must not make grabs wait for it."""
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        self._register('Rel')
        os.makedirs(os.path.join(tmp_dir, 'data', 'torbox_fast', 'Rel'))   # not a mount
        tb = os.path.join(tmp_dir, 'data', 'torbox', 'Rel')
        os.makedirs(tb)
        open(os.path.join(tb, 'v.mkv'), 'w').close()
        monkeypatch.setattr('os.path.ismount', lambda p: False)
        assert watcher._find_on_mount('Rel', debrid='torbox') == (tb, '', 'Rel')

    def test_find_on_mount_prefers_the_registered_fast_lane_folder(self, tmp_dir, lane, monkeypatch):
        monkeypatch.setattr('os.path.ismount', lambda p: p.endswith('torbox_fast'))
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        self._register('Law  Order (1990)')
        fast = os.path.join(tmp_dir, 'data', 'torbox_fast', 'Law  Order (1990)')
        os.makedirs(fast)
        open(os.path.join(fast, 'v.mkv'), 'w').close()
        assert watcher._find_on_mount('Law & Order (1990)', debrid='torbox') == \
            (fast, '', 'Law  Order (1990)')

    def test_registered_folder_not_yet_on_the_fast_mount_waits(self, tmp_dir, lane, monkeypatch):
        monkeypatch.setattr('os.path.ismount', lambda p: p.endswith('torbox_fast'))
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        self._register('Rel')
        assert watcher._find_on_mount('Rel', debrid='torbox') == (None, None, None)

    def test_own_add_admitted_once_ready(self, tmp_dir, monkeypatch, lane):
        watcher = self._added_watcher(tmp_dir, monkeypatch)
        watcher._watch_added_torrent('130129458')
        assert lane == [{'id': '130129458'}]

    def _added_watcher(self, tmp_dir, monkeypatch, status='completed', find=None):
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_coalesced_root_refresh', lambda **k: True)
        monkeypatch.setattr(bh, '_MOUNT_REFRESH_EVERY_S', 0.01)
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        statuses = [status] if isinstance(status, str) else list(status)
        monkeypatch.setattr(
            watcher, '_check_torbox_status',
            lambda tid, api_key=None: (statuses.pop(0) if len(statuses) > 1 else statuses[0],
                                       {'data': {'id': tid}}))
        monkeypatch.setattr(watcher, '_extract_release_name',
                            lambda info, debrid=None: 'The.Hunt.for.Red.October.1990.1080p')
        monkeypatch.setattr(watcher, '_extract_filenames_from_info', lambda *a, **k: [])
        self.finds = 0

        def default_find(*a, **k):
            self.finds += 1
            return ('/data/torbox/x', '', 'x') if self.finds >= 3 else (None, None, None)
        monkeypatch.setattr(watcher, '_find_on_mount', find or default_find)
        return watcher

    def test_own_add_is_linked_once_it_reaches_the_mount(self, tmp_dir, monkeypatch):
        """TorBox lists a Wanted-recovery add minutes later; the mount re-reads
        only every 2h — keep re-listing and scan the moment it shows."""
        watcher = self._added_watcher(tmp_dir, monkeypatch)
        assert watcher._watch_added_torrent('130129458') is True
        assert self.scans == ['library_scan']

    def test_own_add_waits_for_ready_first(self, tmp_dir, monkeypatch):
        watcher = self._added_watcher(tmp_dir, monkeypatch,
                                      status=['queued', 'downloading', 'completed'])
        assert watcher._watch_added_torrent('1') is True
        assert self.scans == ['library_scan']

    def test_own_add_never_ready_gives_up(self, tmp_dir, monkeypatch):
        watcher = self._added_watcher(tmp_dir, monkeypatch, status='downloading')
        assert watcher._watch_added_torrent('1') is False
        assert self.scans == [] and self.finds == 0

    def test_own_add_terminal_error_gives_up(self, tmp_dir, monkeypatch):
        watcher = self._added_watcher(tmp_dir, monkeypatch, status='error')
        assert watcher._watch_added_torrent('1') is False
        assert self.scans == []

    def test_own_add_late_arrival_still_scans(self, tmp_dir, monkeypatch):
        """Past the mount wait, the late watch keeps going."""
        def find(*a, **k):
            self.finds += 1
            return ('/data/torbox/x', '', 'x') if self.finds >= 40 else (None, None, None)
        watcher = self._added_watcher(tmp_dir, monkeypatch, find=find)
        watcher.mount_poll_timeout = 0.05
        watcher.late_arrival_window = 5
        watcher.late_arrival_poll = 0.005
        assert watcher._watch_added_torrent('1') is True
        assert self.scans == ['library_scan']

    def test_own_add_watch_ends_on_shutdown(self, tmp_dir, monkeypatch):
        watcher = self._added_watcher(tmp_dir, monkeypatch,
                                      find=lambda *a, **k: (None, None, None))
        watcher.late_arrival_window = 60
        threading.Timer(0.2, watcher._stop_event.set).start()
        t0 = time.monotonic()
        assert watcher._watch_added_torrent('1') is False
        assert time.monotonic() - t0 < 5

    def _no_video_add(self, tmp_dir, monkeypatch, created=None, delete_ok=True):
        """An own add whose only file is not a video (a fake '.exe' release).
        *created* is TorBox's created_at for it (default: just now)."""
        from datetime import datetime, timezone
        import utils.search as search
        watcher = self._added_watcher(tmp_dir, monkeypatch)
        created = created or datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        monkeypatch.setattr(watcher, '_check_torbox_status', lambda tid, api_key=None: (
            'completed', {'data': {'id': tid, 'hash': 'e87b' * 10, 'created_at': created}}))
        monkeypatch.setattr(watcher, '_extract_filenames_from_info',
                            lambda *a, **k: ['Greys Anatomy S23E03 1080p HEVC x265-MeGusta.exe'])
        self.blocked, self.events, self.notes = [], [], []
        monkeypatch.setattr('utils.blackhole._blocklist', type('B', (), {
            'add': staticmethod(lambda h, t, **k: self.blocked.append((h, k.get('reason'))))})())
        monkeypatch.setattr('utils.blackhole._history', type('H', (), {
            'log_event': staticmethod(lambda *a, **k: self.events.append(
                (a[0], k.get('meta', {}).get('cause'))))})())
        monkeypatch.setattr('utils.blackhole._notify',
                            lambda event, title, body, level=None: self.notes.append((title, body)))
        self.client = MagicMock()
        self.client.delete_torrent.return_value = delete_ok
        monkeypatch.setattr('utils.debrid_client.get_debrid_client',
                            lambda service=None, api_key=None: (self.client, service))
        monkeypatch.setattr(search, '_rejected_hashes', {})
        return watcher

    def test_own_add_with_no_video_is_rejected_and_removed(self, tmp_dir, monkeypatch, lane):
        """A fake release (one '.exe', no video) zurgarr added itself is
        blocklisted — so Wanted recovery never picks it again — and removed
        from TorBox, like a blackhole grab with no media; never admitted to
        the fast lane or waited for on the mount."""
        watcher = self._no_video_add(tmp_dir, monkeypatch)
        assert watcher._watch_added_torrent('131208495', 'Greys Anatomy S23E03', preexisting=False,
                                            added_at=time.time()) is False
        assert self.blocked == [('E87B' * 10, 'no usable media files')]
        self.client.delete_torrent.assert_called_once_with('131208495')
        assert ('failed', 'disc_rip_rejected') in self.events
        assert lane == [] and self.finds == 0 and self.scans == []
        assert self.notes and self.notes[0][0] == 'TorBox add: No Media Files'
        assert 'removed from TorBox' in self.notes[0][1]

    def _trilogy_add(self, tmp_dir, monkeypatch):
        """An own add that delivered three films (the Portuguese "Paranormal
        Activity" trilogy Wanted recovery added for the single 2009 film)."""
        watcher = self._no_video_add(tmp_dir, monkeypatch)
        info = watcher._check_torbox_status('1')[1]
        info['data']['files'] = [
            {'name': f'Atividade Paranormal Dual - Trilogia/Atividade Paranormal {n} - Dual.avi',
             'size': int(sz)} for n, sz in ((1, 790e6), (2, 890e6), (3, 900e6))]
        monkeypatch.setattr(watcher, '_check_torbox_status', lambda tid, api_key=None: ('completed', info))
        monkeypatch.setattr(watcher, '_extract_filenames_from_info',
                            lambda *a, **k: [f['name'] for f in info['data']['files']])
        return watcher

    def test_own_wanted_add_of_the_wrong_content_is_rejected_and_removed(self, tmp_dir, monkeypatch,
                                                                         lane):
        watcher = self._trilogy_add(tmp_dir, monkeypatch)
        import utils.library as lib
        import utils.search as search
        marked = []
        monkeypatch.setattr(lib, 'mark_wanted_wrong', lambda key, h: marked.append((key, h)) or True)
        assert watcher._watch_added_torrent(
            '142850320', 'Paranormal Activity Dublado', preexisting=False, added_at=time.time(),
            expect={'kind': 'movie', 'key': 'tt1179904'}) is False
        # Wrong for this film only: remembered for it, never blocklisted.
        assert marked == [('tt1179904', 'E87B' * 10)]
        assert self.blocked == [] and search._rejected_hashes == {}
        self.client.delete_torrent.assert_called_once_with('142850320')
        assert ('failed', 'wanted_wrong_content') in self.events
        assert lane == [] and self.finds == 0 and self.scans == []
        assert 'removed from TorBox' in self.notes[0][1] and '3 films' in self.notes[0][1]
        assert "won't be added for this title again" in self.notes[0][1].lower()

    def test_own_add_without_an_expectation_is_not_judged(self, tmp_dir, monkeypatch, lane):
        """The search page's Add is the user's own pick — a pack they chose stays."""
        watcher = self._trilogy_add(tmp_dir, monkeypatch)
        watcher._watch_added_torrent('142850320', 'X', preexisting=False, added_at=time.time())
        assert self.blocked == [] and self.client.delete_torrent.call_count == 0

    def test_own_add_with_no_video_already_in_the_account_is_kept(self, tmp_dir, monkeypatch, lane):
        """An add that may have returned a torrent already in the account is
        blocklisted but never deleted."""
        watcher = self._no_video_add(tmp_dir, monkeypatch)
        assert watcher._watch_added_torrent('131208495', 'X', preexisting=True,
                                            added_at=time.time()) is False
        assert len(self.blocked) == 1
        self.client.delete_torrent.assert_not_called()
        assert lane == [] and 'kept on TorBox' in self.notes[0][1]

    def test_own_add_created_before_the_add_is_kept(self, tmp_dir, monkeypatch, lane):
        """TorBox answers an add of a hash the account already holds with that
        torrent: created long before the add, so it is the user's — even when
        a stale account list said the hash was new."""
        watcher = self._no_video_add(tmp_dir, monkeypatch, created='2026-10-01T00:00:00Z')
        assert watcher._watch_added_torrent('131208495', 'X', preexisting=False,
                                            added_at=time.time()) is False
        self.client.delete_torrent.assert_not_called()
        assert len(self.blocked) == 1

    @pytest.mark.parametrize('created', ['', 'not a date', '2026-10-30T02:01:17'])
    def test_own_add_without_a_usable_creation_time_is_kept(self, tmp_dir, monkeypatch, lane, created):
        watcher = self._no_video_add(tmp_dir, monkeypatch)
        monkeypatch.setattr(watcher, '_check_torbox_status', lambda tid, api_key=None: (
            'completed', {'data': {'id': tid, 'hash': 'e87b' * 10, 'created_at': created}}))
        watcher._watch_added_torrent('131208495', 'X', preexisting=False, added_at=time.time())
        self.client.delete_torrent.assert_not_called()

    def test_own_add_is_assumed_preexisting_unless_told(self, tmp_dir, monkeypatch, lane):
        watcher = self._no_video_add(tmp_dir, monkeypatch)
        assert watcher._watch_added_torrent('131208495') is False
        self.client.delete_torrent.assert_not_called()

    def test_a_failed_delete_is_reported_as_such(self, tmp_dir, monkeypatch, lane, caplog):
        import logging
        watcher = self._no_video_add(tmp_dir, monkeypatch, delete_ok=False)
        with caplog.at_level(logging.WARNING):
            watcher._watch_added_torrent('131208495', 'X', preexisting=False, added_at=time.time())
        assert "couldn't be removed from TorBox" in self.notes[0][1]
        assert "couldn't be removed from TorBox" in caplog.text

    def test_a_delete_error_is_a_warning_without_the_key(self, tmp_dir, monkeypatch, lane, caplog):
        import logging
        watcher = self._no_video_add(tmp_dir, monkeypatch)
        self.client.delete_torrent.side_effect = RuntimeError('boom for key')
        with caplog.at_level(logging.WARNING):
            watcher._watch_added_torrent('131208495', 'X', preexisting=False, added_at=time.time())
        assert 'boom for ***' in caplog.text and 'boom for key' not in caplog.text
        assert "couldn't be removed from TorBox" in self.notes[0][1]

    def test_with_auto_blocklist_off_nothing_claims_it_was_blocklisted(self, tmp_dir, monkeypatch, lane):
        monkeypatch.setenv('BLOCKLIST_AUTO_ADD', 'false')
        watcher = self._no_video_add(tmp_dir, monkeypatch)
        watcher._watch_added_torrent('131208495', 'X', preexisting=False, added_at=time.time())
        assert self.blocked == [] and 'blocklisted' not in self.notes[0][1].lower()
        assert 'media files. Removed from TorBox.' in self.notes[0][1]

    def test_a_rejected_fake_is_never_added_again(self, tmp_dir, monkeypatch, lane):
        """Even with auto-blocklisting off, zurgarr's own adds never re-add a
        hash it has rejected — no add/delete churn every cooldown."""
        import utils.search as search
        monkeypatch.setenv('BLOCKLIST_AUTO_ADD', 'false')
        watcher = self._no_video_add(tmp_dir, monkeypatch)
        watcher._watch_added_torrent('131208495', 'X', preexisting=False, added_at=time.time())
        monkeypatch.setattr(search, '_add_to_tb',
                            lambda *a: pytest.fail('a rejected fake must not be re-added'))
        r = search.add_to_debrid('e87b' * 10, service='torbox', api_key='key')
        assert r['success'] is False and 'no usable media' in r['error']

    def test_watch_torbox_add_passes_preexisting_through(self, tmp_dir, monkeypatch):
        import utils.blackhole as bh
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        seen = []
        done = threading.Event()
        monkeypatch.setattr(watcher, '_watch_added_torrent',
                            lambda tid, title='', preexisting=True, added_at=None, expect=None:
                            seen.append((preexisting, added_at, expect)) or done.set() or True)
        monkeypatch.setattr(bh, '_watcher', watcher)
        assert bh.watch_torbox_add('11', 'X', preexisting=False, added_at=123.0,
                                   expect={'kind': 'movie'}) is True
        assert done.wait(2) and seen == [(False, 123.0, {'kind': 'movie'})]

    def test_watch_torbox_add_starts_one_watch_per_torrent(self, tmp_dir, monkeypatch):
        import utils.blackhole as bh
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        started = []
        gate = threading.Event()
        monkeypatch.setattr(watcher, '_watch_added_torrent',
                            lambda tid, title='', **k: (started.append(tid), gate.wait(2)))
        monkeypatch.setattr(bh, '_watcher', watcher)
        assert bh.watch_torbox_add('7', 'X') is True
        assert bh.watch_torbox_add('7', 'X') is False      # already watched
        gate.set()
        for _ in range(100):
            if started:
                break
            time.sleep(0.01)
        assert started == ['7']

    def test_watch_torbox_add_can_watch_again_after_a_failed_watch(self, tmp_dir, monkeypatch):
        import utils.blackhole as bh
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        done = threading.Event()

        def boom(tid, title='', **k):
            done.set()
            raise RuntimeError('mount gone')
        monkeypatch.setattr(watcher, '_watch_added_torrent', boom)
        monkeypatch.setattr(bh, '_watcher', watcher)
        assert bh.watch_torbox_add('8') is True
        assert done.wait(2)
        for _ in range(100):
            if '8' not in bh._added_watches:
                break
            time.sleep(0.01)
        assert bh.watch_torbox_add('8') is True

    def test_watch_moves_to_the_new_watcher_after_a_settings_reload(
            self, tmp_dir, monkeypatch):
        """A settings save restarts the blackhole; an in-flight watch carries
        on with the new watcher instead of waiting for the hourly scan."""
        import utils.blackhole as bh
        old = self._make_symlink_watcher(tmp_dir, 'torbox')
        new = self._make_symlink_watcher(tmp_dir, 'torbox')
        monkeypatch.setattr(bh, '_RELOAD_HANDOVER_WAIT_S', 2)
        monkeypatch.setattr(bh, '_RELOAD_HANDOVER_POLL_S', 0.01)
        on_new = threading.Event()

        def old_watch(tid, title='', **k):
            old._stop_event.wait(5)
            return False
        monkeypatch.setattr(old, '_watch_added_torrent', old_watch)
        monkeypatch.setattr(new, '_watch_added_torrent',
                            lambda tid, title='', **k: on_new.set() or True)
        monkeypatch.setattr(bh, '_watcher', old)
        assert bh.watch_torbox_add('9', 'X') is True
        old._stop_event.set()                  # the reload stops the old watcher...
        monkeypatch.setattr(bh, '_watcher', None)
        time.sleep(0.05)
        monkeypatch.setattr(bh, '_watcher', new)   # ...and starts a new one
        assert on_new.wait(2)

    def test_watch_is_not_handed_to_a_watcher_without_a_torbox_key(
            self, tmp_dir, monkeypatch):
        """A settings save that drops TorBox must not get the watch running
        with the Real-Debrid key sent to TorBox."""
        import utils.blackhole as bh
        old = self._make_symlink_watcher(tmp_dir, 'torbox')
        rd_only = self._make_symlink_watcher(tmp_dir, 'realdebrid')
        rd_only.debrid_api_keys = {'realdebrid': 'RDKEY'}
        monkeypatch.setattr(bh, '_watcher', rd_only)
        old._stop_event.set()
        monkeypatch.setattr(bh, '_RELOAD_HANDOVER_WAIT_S', 0.05)
        monkeypatch.setattr(bh, '_RELOAD_HANDOVER_POLL_S', 0.01)
        assert bh._next_watcher(old) is None

    def test_watch_without_a_torbox_key_never_calls_torbox(self, tmp_dir, monkeypatch):
        watcher = self._make_symlink_watcher(tmp_dir, 'realdebrid')
        watcher.debrid_api_keys = {'realdebrid': 'RDKEY'}
        calls = []
        monkeypatch.setattr(watcher, '_check_torbox_status',
                            lambda tid, api_key=None: calls.append(api_key) or ('completed', {}))
        assert watcher._watch_added_torrent('1') is False
        assert calls == []

    def test_a_finished_watch_is_not_rerun_after_a_reload(self, tmp_dir, monkeypatch):
        import utils.blackhole as bh
        old = self._make_symlink_watcher(tmp_dir, 'torbox')
        new = self._make_symlink_watcher(tmp_dir, 'torbox')
        reran = []
        swapped = threading.Event()
        monkeypatch.setattr(bh, '_RELOAD_HANDOVER_POLL_S', 0.01)

        def linked_then_stopped(tid, title='', **k):
            swapped.wait(2)
            old._stop_event.set()          # the reload lands just as it links
            return True
        monkeypatch.setattr(old, '_watch_added_torrent', linked_then_stopped)
        monkeypatch.setattr(new, '_watch_added_torrent',
                            lambda tid, title='', **k: reran.append(tid) or True)
        monkeypatch.setattr(bh, '_watcher', old)
        bh.watch_torbox_add('11')
        monkeypatch.setattr(bh, '_watcher', new)
        swapped.set()
        for _ in range(200):
            if '11' not in bh._added_watches:
                break
            time.sleep(0.01)
        assert '11' not in bh._added_watches
        assert reran == []

    def test_watch_torbox_add_without_blackhole_is_a_noop(self, monkeypatch):
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_watcher', None)
        assert bh.watch_torbox_add('7', 'X') is False

    def test_watch_torbox_add_needs_symlink_mode(self, monkeypatch):
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_watcher', BlackholeWatcher('/tmp', 'key', 'torbox'))
        assert bh.watch_torbox_add('7', 'X') is False

    # ── a grab turned down as uncached: look for a cached copy now ────

    def _wanted_scan(self, monkeypatch):
        import utils.blackhole as bh
        monkeypatch.setattr('utils.library.wanted_recovery_possible', lambda: True)
        monkeypatch.setattr(bh, '_wanted_scan_ts', float('-inf'))
        monkeypatch.setattr(bh, '_wanted_scan_pending', False)
        stop = threading.Event()
        return bh, stop

    def _settle(self, bh):
        for _ in range(200):
            if not bh._wanted_scan_pending:
                return
            time.sleep(0.01)

    def test_rejected_grab_starts_a_scan_soon(self, monkeypatch):
        """The library scan's Wanted pass finds a cached copy of a title whose
        grab was uncached — run it now instead of at the next hourly scan,
        and let that scan's Wanted pass run though it's paced hourly."""
        import utils.library as lib
        bh, stop = self._wanted_scan(monkeypatch)
        requested = []
        type(lib.get_scanner()).request_wanted_pass = lambda _s: requested.append(1)
        try:
            assert bh._request_wanted_scan(stop, retry=0.01) is True
            self._settle(bh)
        finally:
            del type(lib.get_scanner()).request_wanted_pass
        assert self.scans == ['library_scan']
        assert requested == [1]

    def test_rejection_scan_reads_fresh_arr_lists(self, monkeypatch):
        """A new request's grab is turned down seconds after the arr added
        the title: the scan must not read a list cached before that."""
        import utils.library as lib
        bh, stop = self._wanted_scan(monkeypatch)
        monkeypatch.setitem(lib._radarr_movies_cache, 'ts', time.time())
        monkeypatch.setitem(lib._sonarr_series_cache, 'ts', time.time())
        bh._request_wanted_scan(stop, retry=0.01)
        self._settle(bh)
        assert lib._radarr_movies_cache['ts'] == 0.0
        assert lib._sonarr_series_cache['ts'] == 0.0

    def test_rejection_scan_thread_failure_does_not_wedge(self, monkeypatch):
        bh, stop = self._wanted_scan(monkeypatch)

        class NoThreads:
            def __init__(self, *a, **k):
                pass

            def start(self):
                raise RuntimeError("can't start new thread")
        monkeypatch.setattr(bh.threading, 'Thread', NoThreads)
        assert bh._request_wanted_scan(stop, retry=0.01) is False
        assert bh._wanted_scan_pending is False

    def test_rejection_inside_the_window_gets_a_scan_when_it_ends(self, monkeypatch):
        """The scan that just ran read the arrs before this rejection — so a
        rejection inside the window gets one more scan once it ends, and
        any further rejections ride on that one."""
        bh, stop = self._wanted_scan(monkeypatch)
        monkeypatch.setattr(bh, '_WANTED_SCAN_MIN_GAP_S', 0.3)
        bh._request_wanted_scan(stop, retry=0.01)
        self._settle(bh)
        t0 = time.monotonic()
        assert bh._request_wanted_scan(stop, retry=0.01) is True
        assert bh._request_wanted_scan(stop, retry=0.01) is False   # rides on it
        self._settle(bh)
        assert self.scans == ['library_scan'] * 2
        assert time.monotonic() - t0 >= 0.25

    def test_rejection_scan_waits_out_the_wanted_tb_gap(self, monkeypatch):
        """A scan inside the Wanted pass's 10-min gap after a TorBox add skips
        Wanted recovery — wait until it would run."""
        bh, stop = self._wanted_scan(monkeypatch)
        import utils.library as lib
        gaps = [0.2, 0.0]
        scanner = lib.get_scanner()
        type(scanner).wanted_tb_gap_left = lambda _s: gaps.pop(0) if len(gaps) > 1 else gaps[0]
        try:
            t0 = time.monotonic()
            bh._request_wanted_scan(stop, retry=0.01)
            self._settle(bh)
        finally:
            del type(scanner).wanted_tb_gap_left
        assert self.scans == ['library_scan']
        assert time.monotonic() - t0 >= 0.15

    def test_rejected_grab_waits_for_a_linking_scan_to_finish(self, monkeypatch):
        bh, stop = self._wanted_scan(monkeypatch)
        self.busy = [True, True]
        bh._request_wanted_scan(stop, retry=0.01)
        self._settle(bh)
        assert self.scans == ['library_scan']

    def test_rejected_grab_retries_while_a_scan_is_running(self, monkeypatch):
        import utils.task_scheduler as ts
        bh, stop = self._wanted_scan(monkeypatch)
        answers = [False, False, True]
        monkeypatch.setattr(ts.scheduler, 'run_now',
                            lambda name: self.scans.append(name) or answers.pop(0))
        bh._request_wanted_scan(stop, retry=0.01)
        self._settle(bh)
        assert self.scans == ['library_scan'] * 3
        assert bh._wanted_scan_ts > float('-inf')

    def test_rejected_grab_without_library_scan_is_a_noop(self, monkeypatch):
        import utils.task_scheduler as ts
        bh, stop = self._wanted_scan(monkeypatch)
        monkeypatch.setattr(ts.scheduler, 'get_task', lambda name: None)
        bh._request_wanted_scan(stop, retry=0.01)
        self._settle(bh)
        assert self.scans == []

    def test_already_linked_folder_needs_no_scan(self, tmp_dir, monkeypatch):
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        self.linked = True               # e.g. the dashboard's refresh linked it
        assert watcher._run_library_scan_now('/data/torbox/x') is True
        assert self.scans == []

    def test_a_scan_that_linked_nothing_doesnt_count(self, tmp_dir, monkeypatch):
        """run_now says started, but that scan skipped linking (a refresh was
        busy): keep going until the folder is really linked."""
        import utils.task_scheduler as ts
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        calls = []

        def run_now(name):
            calls.append(name)
            if len(calls) == 2:          # the second scan links it
                self.linked = True
            return True
        monkeypatch.setattr(ts.scheduler, 'run_now', run_now)
        assert watcher._run_library_scan_now('/data/torbox/x') is True
        assert len(calls) == 2

    def test_gives_up_after_three_scans_that_link_nothing(self, tmp_dir, monkeypatch):
        """Scans keep failing before they link anything: stop asking after
        three instead of scanning back to back."""
        import utils.task_scheduler as ts
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        calls = []
        monkeypatch.setattr(ts.scheduler, 'run_now', lambda name: calls.append(name) or True)
        assert watcher._run_library_scan_now('/data/torbox/x') is False
        assert len(calls) == 3

    def test_stops_after_two_full_passes_that_chose_not_to_link(self, tmp_dir, monkeypatch):
        """The scan won't link it (Radarr already has a file, an upgrade
        grab): two completed passes since the folder appeared settle it —
        one scan, not three back to back."""
        import utils.task_scheduler as ts
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        calls = []

        def run_now(name):
            calls.append(name)
            self.passes += 2      # e.g. the running refresh finished, then this scan
            return True
        monkeypatch.setattr(ts.scheduler, 'run_now', run_now)
        assert watcher._run_library_scan_now('/data/torbox/x') is False
        assert len(calls) == 1

    def test_no_scan_while_a_refresh_is_linking(self, tmp_dir, monkeypatch):
        """A scan started while another run is linking would read the library
        and skip linking — don't start one until that run is done."""
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        self.busy = [True, True, False]
        assert watcher._run_library_scan_now('/data/torbox/x') is True
        assert self.scans == ['library_scan']
        assert self.busy == []

    def test_no_library_scan_task_means_no_retry_loop(self, tmp_dir, monkeypatch):
        import utils.task_scheduler as ts
        monkeypatch.setattr(ts.scheduler, 'get_task', lambda name: None)
        watcher = self._make_symlink_watcher(tmp_dir, 'torbox')
        t0 = time.monotonic()
        assert watcher._run_library_scan_now('/data/torbox/x') is False
        assert self.scans == [] and time.monotonic() - t0 < 1


class TestTorboxCachedAlternative:
    """_try_torbox_cached_alternative: when a grabbed release is uncached,
    grab a same-title, same-tier alternative that IS cached on TorBox rather
    than dropping the title to 'Wanted'."""

    REJECTED = 'a' * 40   # the uncached hash the arr picked
    CACHED_ALT = 'b' * 40  # a same-title release cached on TorBox

    @pytest.fixture(autouse=True)
    def _ledger(self):
        """Reset attempt_ledger to the pristine uninitialized state.

        The sibling-grab dedup now mirrors into the module-global
        attempt_ledger, so a ledger initialized by an unrelated earlier
        test would leak tbaltdedup keys across tests in this class.
        Subclasses that WANT a live ledger (TestTorboxAltGiveUpCap)
        override this fixture with one that reloads AND initializes.
        """
        import importlib
        from utils import attempt_ledger
        importlib.reload(attempt_ledger)
        yield

    def _make_watcher(self, tmp_dir, tb_key='tbkey', symlink_enabled=False):
        return BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), tb_key, 'torbox',
            symlink_enabled=symlink_enabled,
            completed_dir=os.path.join(tmp_dir, 'completed'),
            rclone_mount=os.path.join(tmp_dir, 'data'),
            debrid_api_keys={'torbox': tb_key} if tb_key else None,
        )

    def _make_file(self, tmp_dir, name):
        os.makedirs(tmp_dir, exist_ok=True)
        path = os.path.join(tmp_dir, name)
        with open(path, 'w') as f:
            f.write('magnet:?xt=urn:btih:' + self.REJECTED)
        return path

    def _stub_search(self, monkeypatch, results):
        import utils.search as search
        monkeypatch.setattr(search, 'search_torrentio',
                            lambda *a, **k: results)

    def _stub_cache(self, monkeypatch, cache_map):
        import utils.search as search
        monkeypatch.setattr(search, 'check_debrid_cache',
                            lambda hashes, **k: {h: cache_map.get(h) for h in hashes})
        monkeypatch.setattr(search, 'remember_added_hash', lambda *a, **k: None)

    def _candidate(self, info_hash, tier='1080p', seeds=10, size=8_000_000_000,
                   title=None):
        score = {'2160p': 4, '1080p': 3, '720p': 2}.get(tier, 0)
        return {
            'title': title or f'Sing.2.{tier}.WEB.x264-GRP',
            'info_hash': info_hash,
            'size_bytes': size,
            'seeds': seeds,
            'quality': {'label': tier, 'score': score},
        }

    def test_disabled_via_env_declines_and_keeps_file(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'false')
        w = self._make_watcher(tmp_dir)
        fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is False
        assert os.path.exists(fp)

    def test_no_info_hash_declines(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), '', 'realdebrid') is False
        assert os.path.exists(fp)

    def test_no_torbox_key_declines(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir, tb_key='')
        fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is False
        assert os.path.exists(fp)

    def test_unparseable_tier_declines(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        # No 1080p/720p/2160p marker -> parse_quality returns 'Unknown'.
        fp = self._make_file(tmp_dir, 'Sing.2.WEB.x264-CYBER.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is False
        assert os.path.exists(fp)

    def test_no_imdb_declines(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: (None, None, None, None))
        fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is False
        assert os.path.exists(fp)

    def test_no_cached_alternative_declines_and_keeps_file(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt1234567', 'movie', None, None))
        self._stub_search(monkeypatch, [self._candidate(self.CACHED_ALT)])
        # The only alternative is uncached on TorBox.
        self._stub_cache(monkeypatch, {self.CACHED_ALT: False})
        add_called = []
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: add_called.append(1) or (True, {}))
        fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is False
        assert not add_called
        assert os.path.exists(fp)

    def test_wrong_tier_alternative_declined(self, tmp_dir, monkeypatch):
        """A cached alternative at a DIFFERENT tier than the arr approved
        must not be grabbed (don't silently downgrade/upgrade quality)."""
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt1234567', 'movie', None, None))
        # Rejected release was 1080p; only cached alt is 720p.
        self._stub_search(monkeypatch,
                          [self._candidate(self.CACHED_ALT, tier='720p')])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True})
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: (True, {}))
        fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is False
        assert os.path.exists(fp)

    def test_mislabeled_same_tier_candidate_excluded(self, tmp_dir, monkeypatch):
        """A same-tier cached candidate whose release name doesn't match the
        arr-approved title is a mislabeled Torrentio upload — grabbing it
        would park the wrong movie under this title."""
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt1234567', 'movie', None, None))
        self._stub_search(monkeypatch, [self._candidate(
            self.CACHED_ALT, title='Fight.Club.1999.1080p.WEB.x264-JUNK')])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True})
        adds = []
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: adds.append(1) or (True, {}))
        fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is False
        assert not adds
        assert os.path.exists(fp)

    def test_rejected_hash_excluded_from_candidates(self, tmp_dir, monkeypatch):
        """Even if the rejected hash is reported cached, it is excluded from
        the candidate set (it's the one we already know fails downstream)."""
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt1234567', 'movie', None, None))
        # Search returns ONLY the rejected hash -> nothing left after exclusion.
        self._stub_search(monkeypatch, [self._candidate(self.REJECTED)])
        self._stub_cache(monkeypatch, {self.REJECTED: True})
        monkeypatch.setattr(w, '_add_to_torbox', lambda *a, **k: (True, {}))
        fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is False
        assert os.path.exists(fp)

    def test_happy_path_grabs_cached_alt_and_removes_file(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt1234567', 'movie', None, None))
        # One uncached alt + one cached alt, same tier as rejected (1080p).
        self._stub_search(monkeypatch, [
            self._candidate(self.CACHED_ALT, tier='1080p', seeds=50),
            self._candidate('c' * 40, tier='1080p', seeds=5),
        ])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True, 'c' * 40: False})
        added = {}
        def fake_add(path, api_key=None):
            with open(path) as f:
                added['magnet'] = f.read()
            return True, {'data': {'torrent_id': 999}}
        monkeypatch.setattr(w, '_add_to_torbox', fake_add)
        fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')

        events = []
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_history', type('H', (), {
            'log_event': staticmethod(lambda *a, **k: events.append((a, k)))})())

        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is True
        # Grabbed the cached alternative (best seeded), not the uncached one.
        assert self.CACHED_ALT in added['magnet']
        # Original watch-dir file removed so the scanner won't re-process it.
        assert not os.path.exists(fp)
        # History event records the recovery with the right cause + provider.
        assert events
        _, kwargs = events[0]
        assert kwargs['meta']['cause'] == 'tb_cached_alt_grabbed'
        assert kwargs['meta']['provider'] == 'torbox'
        assert kwargs['meta']['rejected_provider'] == 'realdebrid'
        assert kwargs['meta']['info_hash'] == self.CACHED_ALT

    def test_torbox_add_failure_keeps_file(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt1234567', 'movie', None, None))
        self._stub_search(monkeypatch, [self._candidate(self.CACHED_ALT)])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True})
        # A rate limit is no verdict on the alternative: None (caller keeps
        # the drop for a retry); a real rejection is False (caller fails it).
        for result, verdict in (('rate limit exceeded', None),
                                ('{"error":"INVALID_MAGNET"}', False)):
            monkeypatch.setattr(w, '_add_to_torbox', lambda *a, _r=result, **k: (False, _r))
            fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')
            assert w._try_torbox_cached_alternative(
                fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is verdict
            # Add failed -> leave the file for the caller's normal handling.
            assert os.path.exists(fp)

    def test_symlink_mode_starts_monitor_and_removes_file(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir, symlink_enabled=True)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt1234567', 'movie', None, None))
        self._stub_search(monkeypatch, [self._candidate(self.CACHED_ALT)])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True})
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: (True, {'data': {'torrent_id': 777}}))
        started = []
        monkeypatch.setattr(w, '_start_monitor',
                            lambda tid, fn, label=None, debrid=None, file_scope=None:
                            started.append((tid, debrid, file_scope)))
        fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is True
        # Movies carry no file scope — every media file is linked.
        assert started == [('777', 'torbox', None)]
        assert not os.path.exists(fp)

    def test_symlink_mode_no_torrent_id_declines_and_keeps_file(self, tmp_dir, monkeypatch):
        """If the torrent id can't be extracted in symlink mode, the alt would
        be orphaned on TorBox with no monitor — decline (and keep the original
        for the caller's normal handling) rather than silently claim success."""
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir, symlink_enabled=True)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt1234567', 'movie', None, None))
        self._stub_search(monkeypatch, [self._candidate(self.CACHED_ALT)])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True})
        # TorBox add "succeeds" but returns a body with no extractable id.
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: (True, {'data': {}}))
        started = []
        monkeypatch.setattr(w, '_start_monitor',
                            lambda *a, **k: started.append(1))
        fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is False
        assert not started
        assert os.path.exists(fp)

    def test_dedup_suppresses_regrab_of_same_episode(self, tmp_dir, monkeypatch):
        """After an episode grabs an alternative, a re-drop of the SAME
        episode within the TTL is skipped before any search/probe/grab."""
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt999', 'series', 2, 1))
        self._stub_search(monkeypatch, [self._candidate(
            self.CACHED_ALT, title='Show.S02E01.1080p.WEB.x264-OTHER')])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True})
        adds = []
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: adds.append(1) or (True, {}))
        fp1 = self._make_file(tmp_dir, 'Show.S02E01.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp1, os.path.basename(fp1), self.REJECTED, 'realdebrid') is True
        assert len(adds) == 1
        # Same episode re-dropped: suppressed, file kept, no 2nd add.
        fp2 = self._make_file(tmp_dir, 'Show.S02E01.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp2, os.path.basename(fp2), self.REJECTED, 'realdebrid') is False
        assert len(adds) == 1
        assert os.path.exists(fp2)

    def test_dedup_does_not_suppress_a_sibling_episode(self, tmp_dir, monkeypatch):
        """The dedup key is (imdb_id, episode scope): with season packs no
        longer accepted for an episode grab, each episode must recover on
        its own — E01's grab must not block E02."""
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        ident = {'episode': 1}
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt999', 'series', 2, ident['episode']))
        alt_e2 = 'c' * 40
        self._stub_search(monkeypatch, [
            self._candidate(self.CACHED_ALT, title='Show.S02E01.1080p.WEB.x264-OTHER'),
            self._candidate(alt_e2, title='Show.S02E02.1080p.WEB.x264-OTHER'),
        ])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True, alt_e2: True})
        added = []

        def fake_add(path, api_key=None):
            with open(path) as f:
                added.append(f.read())
            return True, {}
        monkeypatch.setattr(w, '_add_to_torbox', fake_add)
        fp1 = self._make_file(tmp_dir, 'Show.S02E01.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp1, os.path.basename(fp1), self.REJECTED, 'realdebrid') is True
        ident['episode'] = 2
        fp2 = self._make_file(tmp_dir, 'Show.S02E02.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp2, os.path.basename(fp2), self.REJECTED, 'realdebrid') is True
        assert len(added) == 2
        assert self.CACHED_ALT in added[0] and alt_e2 in added[1]

    def test_dedup_does_not_suppress_a_different_season(self, tmp_dir, monkeypatch):
        """A season-pack grab for S02 must not block recovery of S03."""
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        ident = {'season': 2}
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt999', 'series', ident['season'], None))
        alt_s3 = 'c' * 40
        self._stub_search(monkeypatch, [
            self._candidate(self.CACHED_ALT, title='Show.S02.1080p.WEB.x264-OTHER'),
            self._candidate(alt_s3, title='Show.S03.1080p.WEB.x264-OTHER'),
        ])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True, alt_s3: True})
        adds = []
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: adds.append(1) or (True, {}))
        fp1 = self._make_file(tmp_dir, 'Show.S02.1080p.WEB.x264-GRP.magnet')
        assert w._try_torbox_cached_alternative(
            fp1, os.path.basename(fp1), self.REJECTED, 'realdebrid') is True
        ident['season'] = 3
        fp2 = self._make_file(tmp_dir, 'Show.S03.1080p.WEB.x264-GRP.magnet')
        assert w._try_torbox_cached_alternative(
            fp2, os.path.basename(fp2), self.REJECTED, 'realdebrid') is True
        assert len(adds) == 2

    def test_dedup_not_set_when_grab_fails(self, tmp_dir, monkeypatch):
        """The guard records only on a committed grab — a failed first attempt
        (no cached alt) must not poison the episode, so a re-drop can still
        recover once an alternative becomes cached."""
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt999', 'series', 2, 1))
        self._stub_search(monkeypatch, [self._candidate(
            self.CACHED_ALT, title='Show.S02E01.1080p.WEB.x264-OTHER')])
        cache = {self.CACHED_ALT: False}  # uncached on first attempt
        import utils.search as search
        monkeypatch.setattr(search, 'check_debrid_cache',
                            lambda hashes, **k: {h: cache.get(h) for h in hashes})
        monkeypatch.setattr(search, 'remember_added_hash', lambda *a, **k: None)
        adds = []
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: adds.append(1) or (True, {}))
        fp1 = self._make_file(tmp_dir, 'Show.S02E01.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp1, os.path.basename(fp1), self.REJECTED, 'realdebrid') is False
        assert not adds
        # Now the alternative is cached — the episode was NOT poisoned, so the
        # re-drop recovers normally.
        cache[self.CACHED_ALT] = True
        assert w._try_torbox_cached_alternative(
            fp1, os.path.basename(fp1), self.REJECTED, 'realdebrid') is True
        assert len(adds) == 1


class TestTorboxAltGiveUpCap(TestTorboxCachedAlternative):
    """Persistent give-up cap: after BLACKHOLE_TB_ALT_MAX_ATTEMPTS cached-alt
    grabs for one (imdb_id, season), decline so the title falls back to Wanted
    instead of re-arming TorBox's abuse cooldown on every .magnet re-drop."""

    @pytest.fixture(autouse=True)
    def _ledger(self, tmp_dir):
        import importlib
        from utils import attempt_ledger
        importlib.reload(attempt_ledger)
        attempt_ledger.init(config_dir=tmp_dir)
        self.ledger = attempt_ledger
        yield

    def test_successful_grab_bumps_ledger(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt777', 'series', 2, 1))
        self._stub_search(monkeypatch, [self._candidate(
            self.CACHED_ALT, title='Show.S02E01.1080p.WEB.x264-OTHER')])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True})
        monkeypatch.setattr(w, '_add_to_torbox', lambda *a, **k: (True, {}))
        fp = self._make_file(tmp_dir, 'Show.S02E01.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is True
        # Episode grabs count per episode, so a long season can't exhaust
        # one shared cap.
        assert self.ledger.get('tbalt:tt777:s2e1') == 1
        assert self.ledger.get('tbalt:tt777:s2') == 0

    def test_season_pack_grab_bumps_season_ledger_key(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt777', 'series', 2, None))
        self._stub_search(monkeypatch, [self._candidate(
            self.CACHED_ALT, title='Show.S02.1080p.WEB.x264-OTHER')])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True})
        monkeypatch.setattr(w, '_add_to_torbox', lambda *a, **k: (True, {}))
        fp = self._make_file(tmp_dir, 'Show.S02.1080p.WEB.x264-GRP.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is True
        assert self.ledger.get('tbalt:tt777:s2') == 1

    def test_cap_declines_and_keeps_file(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        w._tb_alt_max_attempts = 2
        for _ in range(2):
            self.ledger.bump('tbalt:tt777:s2e3')
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt777', 'series', 2, 3))
        self._stub_search(monkeypatch, [self._candidate(
            self.CACHED_ALT, title='Show.S02E03.1080p.WEB.x264-OTHER')])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True})
        adds = []
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: adds.append(1) or (True, {}))
        fp = self._make_file(tmp_dir, 'Show.S02E03.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is False
        assert not adds              # never probed/grabbed
        assert os.path.exists(fp)    # caller falls through to its own delete

    def test_dedup_key_for_movie_uses_none_season(self, tmp_dir, monkeypatch):
        """Movies key on (imdb_id, None).  A successful grab records the key,
        so a re-drop of the same movie is suppressed — and the None season
        never collides with a different movie's key."""
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        imdb = {'id': 'tt111'}
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: (imdb['id'], 'movie', None, None))
        alt_b = 'c' * 40
        self._stub_search(monkeypatch, [
            self._candidate(self.CACHED_ALT, title='Movie.A.1080p.WEB.x264-GRP'),
            self._candidate(alt_b, title='Movie.B.1080p.WEB.x264-GRP'),
        ])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True, alt_b: True})
        adds = []
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: adds.append(1) or (True, {}))
        fp1 = self._make_file(tmp_dir, 'Movie.A.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp1, os.path.basename(fp1), self.REJECTED, 'realdebrid') is True
        # Same movie re-dropped -> suppressed (already recovered).
        fp2 = self._make_file(tmp_dir, 'Movie.A.REPACK.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp2, os.path.basename(fp2), self.REJECTED, 'realdebrid') is False
        # A DIFFERENT movie (different imdb) is not collided by the None season.
        imdb['id'] = 'tt222'
        fp3 = self._make_file(tmp_dir, 'Movie.B.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp3, os.path.basename(fp3), self.REJECTED, 'realdebrid') is True
        assert len(adds) == 2

    def test_sibling_dedup_survives_restart(self, tmp_dir):
        """The 6h re-grab suppression must survive a container restart.

        Pre-fix it lived only in an in-memory dict, so a restart re-enabled
        duplicate grabs — each redundant TB create being the volume event
        that arms TB Essential's cooldown.
        """
        import importlib
        from utils import attempt_ledger
        w = self._make_watcher(tmp_dir)
        w._remember_tb_alt_grab(('tt777', 's2e1'))

        # "Restart": reload the ledger from the same file, fresh watcher
        # (empty in-memory dedup dict).
        importlib.reload(attempt_ledger)
        attempt_ledger.init(config_dir=tmp_dir)
        w2 = self._make_watcher(tmp_dir)
        assert w2._tb_alt_recently_grabbed(('tt777', 's2e1')) is True
        assert w2._tb_alt_recently_grabbed(('tt777', 's2e2')) is False
        assert w2._tb_alt_recently_grabbed(('tt777', 's3e1')) is False
        assert w2._tb_alt_recently_grabbed(('tt888', 's2e1')) is False

    def test_sibling_dedup_ledger_entry_expires(self, tmp_dir):
        """A ledger-mirrored dedup entry older than the TTL does not suppress."""
        from datetime import datetime, timezone, timedelta
        from utils.blackhole import _TB_ALT_DEDUP_TTL
        w = self._make_watcher(tmp_dir)
        key = ('tt777', 's2')
        w._remember_tb_alt_grab(key)
        with w._tb_alt_grabs_lock:
            w._tb_alt_recent_grabs.clear()  # drop the in-memory fast path
        old = (datetime.now(timezone.utc)
               - timedelta(seconds=_TB_ALT_DEDUP_TTL + 60)).isoformat(timespec='seconds')
        self.ledger._state['tbaltdedup:tt777:s2']['last_ts'] = old
        assert w._tb_alt_recently_grabbed(key) is False

class TestTorboxAltRetryLoopBreaker(TestTorboxCachedAlternative):
    """Failed-import loop breaker: a cached alternative that was already
    grabbed (or blocklisted) must never be re-grabbed for the same
    (imdb_id, season).  Pre-fix, an alt that failed to import (mislabeled
    payload, no symlink) was re-grabbed every ~6h — the sibling dedup TTL
    expiring in step with the arr's search cycle — burning a TorBox create
    and re-arming the abuse cooldown each time."""

    @pytest.fixture(autouse=True)
    def _ledger(self, tmp_dir):
        import importlib
        from utils import attempt_ledger
        importlib.reload(attempt_ledger)
        attempt_ledger.init(config_dir=tmp_dir)
        self.ledger = attempt_ledger
        yield

    def test_blocklisted_candidate_excluded(self, tmp_dir, monkeypatch):
        """A blocklisted hash must not be selectable as a cached alternative
        (parity with the legacy alt-retry path and the main grab gate)."""
        import utils.blackhole as bh
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt1234567', 'movie', None, None))
        self._stub_search(monkeypatch, [self._candidate(self.CACHED_ALT)])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True})
        seen = []
        stub = type('B', (), {'is_blocked': staticmethod(
            lambda h: seen.append(h) or h.lower() == self.CACHED_ALT)})()
        monkeypatch.setattr(bh, '_blocklist', stub)
        adds = []
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: adds.append(1) or (True, {}))
        fp = self._make_file(tmp_dir, 'Sing.2.1080p.WEB.x264-CYBER.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is False
        assert not adds
        assert os.path.exists(fp)
        assert seen  # the blocklist was actually consulted

    def test_grab_records_tried_hash_in_ledger(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt777', 'series', 2, 1))
        self._stub_search(monkeypatch, [self._candidate(
            self.CACHED_ALT, title='Show.S02E01.1080p.WEB.x264-OTHER')])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True})
        monkeypatch.setattr(w, '_add_to_torbox', lambda *a, **k: (True, {}))
        fp = self._make_file(tmp_dir, 'Show.S02E01.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is True
        assert self.ledger.get(f'tbalttried:tt777:s2e1:{self.CACHED_ALT}') == 1

    def test_tried_alt_not_regrabbed_next_cycle(self, tmp_dir, monkeypatch):
        """Second recovery cycle for the same (imdb, season) — i.e. the first
        alt failed to import and the arr searched again after the dedup TTL —
        must pick a DIFFERENT candidate, and give up once all are tried."""
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt777', 'series', 2, 1))
        alt_b = 'c' * 40
        self._stub_search(monkeypatch, [
            self._candidate(self.CACHED_ALT, seeds=50,
                            title='Show.S02E01.1080p.WEB.x264-ALT'),
            self._candidate(alt_b, seeds=5,
                            title='Show.S02E01.1080p.WEB.x264-OTHER'),
        ])
        self._stub_cache(monkeypatch,
                         {self.CACHED_ALT: True, alt_b: True})
        added = []
        def fake_add(path, api_key=None):
            with open(path) as f:
                added.append(f.read())
            return True, {}
        monkeypatch.setattr(w, '_add_to_torbox', fake_add)

        # Cycle 1: grabs the best-seeded candidate.
        fp1 = self._make_file(tmp_dir, 'Show.S02E01.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp1, os.path.basename(fp1), self.REJECTED, 'realdebrid') is True
        assert self.CACHED_ALT in added[0]
        # Original removed by the grab — the later cycles' _make_file calls
        # reuse this name, so a leaked file would silently mask cycle 3's
        # file-kept assertion.
        assert not os.path.exists(fp1)

        # The 6h sibling dedup would suppress the next call outright; the
        # real loop fires only after it expires, so neutralize it here to
        # isolate the tried-hash memory.
        monkeypatch.setattr(w, '_tb_alt_recently_grabbed', lambda k: False)

        # Cycle 2: the tried hash is excluded -> the OTHER candidate wins.
        fp2 = self._make_file(tmp_dir, 'Show.S02E01.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp2, os.path.basename(fp2), self.REJECTED, 'realdebrid') is True
        assert alt_b in added[1]

        # Cycle 3: every candidate tried -> decline, no TorBox create.
        fp3 = self._make_file(tmp_dir, 'Show.S02E01.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp3, os.path.basename(fp3), self.REJECTED, 'realdebrid') is False
        assert len(added) == 2
        assert os.path.exists(fp3)

    def test_tried_hash_is_scope_scoped(self, tmp_dir, monkeypatch):
        """A hash tried for S02E01 must not be barred for S03E01 of the
        same show (and vice versa) — the key is (imdb, scope, hash)."""
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        w = self._make_watcher(tmp_dir)
        ident = {'season': 2}
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt777', 'series', ident['season'], 1))
        # One hash, listed under both episodes (Torrentio mislabels happen);
        # the scope match picks the right listing per cycle.
        self._stub_search(monkeypatch, [
            self._candidate(self.CACHED_ALT, title='Show.S02E01.1080p.WEB.x264-OTHER'),
            self._candidate(self.CACHED_ALT, title='Show.S03E01.1080p.WEB.x264-OTHER'),
        ])
        self._stub_cache(monkeypatch, {self.CACHED_ALT: True})
        adds = []
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: adds.append(1) or (True, {}))
        fp1 = self._make_file(tmp_dir, 'Show.S02E01.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp1, os.path.basename(fp1), self.REJECTED, 'realdebrid') is True
        ident['season'] = 3
        fp2 = self._make_file(tmp_dir, 'Show.S03E01.1080p.WEB.x264-GRP.mkv.magnet')
        assert w._try_torbox_cached_alternative(
            fp2, os.path.basename(fp2), self.REJECTED, 'realdebrid') is True
        assert len(adds) == 2


class TestTorboxAltLikeForLike:
    """TB-alt only accepts an alternative the arr would have accepted in
    place of its grab: same scope (episode set / season / movie) and same
    codec family.  Regression for 2026-10-25: an H.264 single-episode grab
    of Tulsa King S02E05 was "recovered" with an x265 S02 season pack,
    every episode symlinked, and Sonarr rejected the import forever."""

    REJECTED = TestTorboxCachedAlternative.REJECTED
    ALT = 'b' * 40
    PACK = 'c' * 40

    EP_GRAB = 'Tulsa King S02E05 Tilting at Windmills 1080p AMZN WEB-DL DDP5 1 H 264-NTb.magnet'
    PACK_GRAB = 'Tulsa.King.S02.1080p.AMZN.WEB-DL.DDP5.1.H.264-NTb.magnet'

    _make_watcher = TestTorboxCachedAlternative._make_watcher
    _make_file = TestTorboxCachedAlternative._make_file
    _stub_search = TestTorboxCachedAlternative._stub_search
    _stub_cache = TestTorboxCachedAlternative._stub_cache
    _candidate = TestTorboxCachedAlternative._candidate

    @pytest.fixture(autouse=True)
    def _ledger(self, tmp_dir, monkeypatch):
        import importlib
        from utils import attempt_ledger
        importlib.reload(attempt_ledger)
        attempt_ledger.init(config_dir=tmp_dir)
        monkeypatch.setenv('BLACKHOLE_TB_ALT_RECOVERY_ENABLED', 'true')
        yield

    def _run(self, tmp_dir, monkeypatch, grab, ident, candidates, label='sonarr'):
        """Drive one TB-alt attempt in symlink mode; every candidate is
        TorBox-cached.  Returns (result, added_hashes, monitor_calls, path)."""
        w = self._make_watcher(tmp_dir, symlink_enabled=True)
        monkeypatch.setattr(w, '_resolve_arr_identity', lambda fn, label=None: ident)
        self._stub_search(monkeypatch, candidates)
        self._stub_cache(monkeypatch, {c['info_hash']: True for c in candidates})
        added = []

        def fake_add(path, api_key=None):
            with open(path) as f:
                added.append(f.read().rsplit(':', 1)[-1])
            return True, {'data': {'torrent_id': 4242}}
        monkeypatch.setattr(w, '_add_to_torbox', fake_add)
        started = []
        monkeypatch.setattr(w, '_start_monitor',
                            lambda tid, fn, label=None, debrid=None, file_scope=None:
                            started.append(file_scope))
        fp = self._make_file(tmp_dir, grab)
        result = w._try_torbox_cached_alternative(
            fp, grab, self.REJECTED, 'realdebrid', label=label)
        return result, added, started, fp

    def test_episode_grab_rejects_season_pack_alt(self, tmp_dir, monkeypatch, caplog):
        caplog.set_level('INFO')
        result, added, started, fp = self._run(
            tmp_dir, monkeypatch, self.EP_GRAB, ('tt16358384', 'series', 2, 5),
            [self._candidate(self.PACK, seeds=90,
                             title='Tulsa.King.S02.COMPLETE.1080p.AMZN.WEBRip.H.264-PGW')])
        assert result is False          # caller fails the grab (arr feedback + delete)
        assert not added and not started
        assert os.path.exists(fp)
        assert ('TB-alt: rejected Tulsa.King.S02.COMPLETE.1080p.AMZN.WEBRip.H.264-PGW '
                '(S02 season pack, wanted S02E05)') in caplog.text

    def test_h264_grab_rejects_x265_alt(self, tmp_dir, monkeypatch, caplog):
        caplog.set_level('INFO')
        grab = 'Tulsa.King.S01E04.Visitation.Place.1080p.AMZN.WEBRip.DDP5.1.x264-NTb[rartv].magnet'
        result, added, started, fp = self._run(
            tmp_dir, monkeypatch, grab, ('tt16358384', 'series', 1, 4),
            [self._candidate(self.ALT,
                             title='Tulsa.King.S01E04.1080p.AMZN.WEBRip.x265-PGW')])
        assert result is False
        assert not added
        assert os.path.exists(fp)
        assert 'TB-alt: rejected Tulsa.King.S01E04.1080p.AMZN.WEBRip.x265-PGW ' \
               '(codec x265, wanted x264)' in caplog.text

    def test_cam_alt_rejected_before_cache_probe(self, tmp_dir, monkeypatch, caplog):
        # A high-seed CAM of the same scope/codec must neither be grabbed
        # nor spend a TorBox cache-probe slot.
        import utils.search as search
        caplog.set_level('INFO')
        probed = []
        monkeypatch.setattr(search, 'check_debrid_cache',
                            lambda hashes, **k: probed.extend(hashes) or
                            {h: True for h in hashes})
        grab = 'Tulsa.King.S01E04.Visitation.Place.1080p.AMZN.WEBRip.DDP5.1.x264-NTb[rartv].magnet'
        cam = self._candidate(self.ALT, seeds=900,
                              title='Tulsa.King.S01E04.1080p.HDCAM.x264-GRP')
        w = self._make_watcher(tmp_dir, symlink_enabled=True)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt16358384', 'series', 1, 4))
        self._stub_search(monkeypatch, [cam])
        added = []
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda path, api_key=None: added.append(path) or (True, {}))
        fp = self._make_file(tmp_dir, grab)
        result = w._try_torbox_cached_alternative(fp, grab, self.REJECTED, 'realdebrid',
                                                  label='sonarr')
        assert result is False and not added and not probed
        assert 'TB-alt: rejected Tulsa.King.S01E04.1080p.HDCAM.x264-GRP ' \
               '(cinema capture / pre-release)' in caplog.text

    def test_x265_grab_rejects_h264_alt(self, tmp_dir, monkeypatch):
        grab = 'Show.S01E04.1080p.WEB.x265-GRP.magnet'
        result, added, _, _ = self._run(
            tmp_dir, monkeypatch, grab, ('tt1', 'series', 1, 4),
            [self._candidate(self.ALT, title='Show.S01E04.1080p.WEB.H.264-OTHER')])
        assert result is False and not added

    def test_matching_single_episode_alt_accepted(self, tmp_dir, monkeypatch):
        result, added, started, fp = self._run(
            tmp_dir, monkeypatch, self.EP_GRAB, ('tt16358384', 'series', 2, 5),
            [self._candidate(self.ALT,
                             title='Tulsa King S02E05 1080p AMZN WEB-DL DDP5 1 H 264-FLUX')])
        assert result is True
        assert added == [self.ALT]
        # Monitor links only the requested episode out of whatever lands.
        assert started == [{'season': 2, 'episodes': [5]}]
        assert not os.path.exists(fp)

    def test_episode_grab_picks_matching_episode_over_better_seeded_pack(
            self, tmp_dir, monkeypatch):
        result, added, _, _ = self._run(
            tmp_dir, monkeypatch, self.EP_GRAB, ('tt16358384', 'series', 2, 5),
            [self._candidate(self.PACK, seeds=500,
                             title='Tulsa.King.S02.COMPLETE.1080p.AMZN.WEBRip.x264-PGW'),
             self._candidate(self.ALT, seeds=3,
                             title='Tulsa.King.S02E05.1080p.WEB.h264-ETHEL')])
        assert result is True
        assert added == [self.ALT]

    def test_episode_grab_rejects_other_episode_and_multi_episode(self, tmp_dir, monkeypatch,
                                                                   caplog):
        caplog.set_level('INFO')
        result, added, _, _ = self._run(
            tmp_dir, monkeypatch, self.EP_GRAB, ('tt16358384', 'series', 2, 5),
            [self._candidate(self.ALT, title='Tulsa.King.S02E06.1080p.WEB.h264-ETHEL'),
             self._candidate(self.PACK, title='Tulsa.King.S02E05E06.1080p.WEB.h264-ETHEL'),
             self._candidate('d' * 40, title='Tulsa.King.S01E05.1080p.WEB.h264-ETHEL')])
        assert result is False and not added
        assert '(S02E06, wanted S02E05)' in caplog.text
        assert '(S02E05E06, wanted S02E05)' in caplog.text
        assert '(S01E05, wanted S02E05)' in caplog.text

    def test_season_grab_accepts_pack_alt(self, tmp_dir, monkeypatch):
        result, added, started, fp = self._run(
            tmp_dir, monkeypatch, self.PACK_GRAB, ('tt16358384', 'series', 2, None),
            [self._candidate(self.PACK,
                             title='Tulsa.King.S02.COMPLETE.1080p.AMZN.WEBRip.x264-PGW')])
        assert result is True
        assert added == [self.PACK]
        assert started == [{'season': 2, 'episodes': None}]
        assert not os.path.exists(fp)

    def test_season_grab_rejects_episode_other_season_and_multi_season(
            self, tmp_dir, monkeypatch, caplog):
        caplog.set_level('INFO')
        result, added, _, _ = self._run(
            tmp_dir, monkeypatch, self.PACK_GRAB, ('tt16358384', 'series', 2, None),
            [self._candidate(self.ALT, title='Tulsa.King.S02E05.1080p.WEB.h264-ETHEL'),
             self._candidate(self.PACK, title='Tulsa.King.S01.1080p.WEB.h264-ETHEL'),
             self._candidate('d' * 40, title='Tulsa.King.S01-S02.1080p.WEB.h264-ETHEL')])
        assert result is False and not added
        assert '(S02E05, wanted S02 season pack)' in caplog.text
        assert '(S01 season pack, wanted S02 season pack)' in caplog.text
        assert '(multi-season pack, wanted S02 season pack)' in caplog.text

    def test_movie_grab_rejects_tv_shaped_alt_and_accepts_movie(self, tmp_dir, monkeypatch):
        grab = 'Sing.2.2021.1080p.WEB.x264-CYBER.magnet'
        result, added, started, _ = self._run(
            tmp_dir, monkeypatch, grab, ('tt6467266', 'movie', None, None),
            [self._candidate(self.PACK, seeds=99, title='Sing.2.S01.1080p.WEB.x264-JUNK'),
             self._candidate(self.ALT, seeds=1, title='Sing.2.2021.1080p.BluRay.x264-OTHER')],
            label='radarr')
        assert result is True
        assert added == [self.ALT]
        assert started == [None]

    def test_dotted_episode_grab_rejects_season_pack(self, tmp_dir, monkeypatch):
        """"S02.E05" is an episode grab, not a season grab — it must not
        accept (and link every episode of) a season pack."""
        result, added, _, _ = self._run(
            tmp_dir, monkeypatch, 'Show.Name.S02.E05.1080p.WEB.H264-GRP.magnet',
            ('tt1', 'series', 2, 5),
            [self._candidate(self.PACK, title='Show.Name.S02.1080p.WEB.H264-PACK')])
        assert result is False and not added

    def test_dotted_episode_alt_accepted(self, tmp_dir, monkeypatch):
        result, added, started, _ = self._run(
            tmp_dir, monkeypatch, self.EP_GRAB, ('tt16358384', 'series', 2, 5),
            [self._candidate(self.ALT, title='Tulsa.King.S02.E05.1080p.WEB.H264-OTHER')])
        assert result is True and added == [self.ALT]
        assert started == [{'season': 2, 'episodes': [5]}]

    @pytest.mark.parametrize('title', [
        'The Matrix Trilogy 1999-2003 1080p BluRay x264-GRP',
        'The.Matrix.Collection.1080p.BluRay.x264-GRP',
        'The Matrix 1999-2003 1080p BluRay x264-GRP',
    ])
    def test_movie_grab_rejects_collection_pack(self, tmp_dir, monkeypatch, title):
        result, added, _, _ = self._run(
            tmp_dir, monkeypatch, 'The.Matrix.1999.1080p.BluRay.x264-GRP.magnet',
            ('tt0133093', 'movie', None, None),
            [self._candidate(self.PACK, title=title)], label='radarr')
        assert result is False and not added

    @pytest.mark.parametrize('grab,ident,want_episode', [
        # Season grab: ask Torrentio for the season's first episode, not the
        # bare series list that mixes every season.
        (PACK_GRAB, ('tt16358384', 'series', 2, None), 1),
        (EP_GRAB, ('tt16358384', 'series', 2, 5), 5),
    ])
    def test_search_targets_the_grabbed_season(self, tmp_dir, monkeypatch,
                                               grab, ident, want_episode):
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity', lambda fn, label=None: ident)
        import utils.search as search
        calls = []
        monkeypatch.setattr(search, 'search_torrentio',
                            lambda *a, **k: calls.append(k) or [])
        fp = self._make_file(tmp_dir, grab)
        w._try_torbox_cached_alternative(fp, grab, self.REJECTED, 'realdebrid',
                                         label='sonarr')
        assert calls == [{'media_type': 'series', 'season': 2,
                          'episode': want_episode}]

    @pytest.mark.parametrize('n_packs,shown', [(3, 3), (8, 5)])
    def test_rejection_lines_capped_at_info(self, tmp_dir, monkeypatch, caplog,
                                            n_packs, shown):
        """The first few rejections are logged at INFO, the rest at DEBUG
        and counted in the summary line, so one drop can't flood the log."""
        from utils.blackhole import _TB_ALT_REJECT_LOG_MAX
        assert _TB_ALT_REJECT_LOG_MAX == 5
        caplog.set_level('INFO', logger='ZURGARR')
        packs = [self._candidate(f'{i:x}' * 40 if i < 10 else 'e' * 40,
                                 title=f'Tulsa.King.S02.1080p.WEB.H264-GRP{i}')
                 for i in range(1, n_packs + 1)]
        result, added, _, _ = self._run(
            tmp_dir, monkeypatch, self.EP_GRAB, ('tt16358384', 'series', 2, 5), packs)
        assert result is False and not added
        info = [r.getMessage() for r in caplog.records if r.levelname == 'INFO']
        assert sum('TB-alt: rejected' in m for m in info) == shown
        summary = [m for m in info if 'no like-for-like alternative' in m]
        assert len(summary) == 1 and f'{n_packs} same-tier rejected' in summary[0]
        assert ('not shown above' in summary[0]) is (n_packs > shown)

    def test_paused_add_returns_none_and_keeps_file(self, tmp_dir, monkeypatch):
        """TorBox pausing during TB-alt's own add is not a verdict on the
        alternative: return None (caller retries later), keep the drop, and
        don't burn the alternative or the give-up cap."""
        from utils.blackhole import _PAUSED_RESULT
        from utils import attempt_ledger
        w = self._make_watcher(tmp_dir, symlink_enabled=True)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt16358384', 'series', 2, 5))
        cand = [self._candidate(self.ALT, title='Tulsa.King.S02E05.1080p.WEB.h264-ETHEL')]
        self._stub_search(monkeypatch, cand)
        self._stub_cache(monkeypatch, {self.ALT: True})
        monkeypatch.setattr(w, '_add_to_torbox',
                            lambda *a, **k: (False, f'{_PAUSED_RESULT}: TorBox API error 502'))
        fp = self._make_file(tmp_dir, self.EP_GRAB)
        assert w._try_torbox_cached_alternative(
            fp, self.EP_GRAB, self.REJECTED, 'realdebrid', label='sonarr') is None
        assert os.path.exists(fp)
        assert attempt_ledger.get('tbalt:tt16358384:s2e5') == 0

    def test_unparseable_codec_declines_before_search(self, tmp_dir, monkeypatch):
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt1', 'series', 2, 5))
        import utils.search as search
        searched = []
        monkeypatch.setattr(search, 'search_torrentio',
                            lambda *a, **k: searched.append(1) or [])
        fp = self._make_file(tmp_dir, 'Show.S02E05.1080p.WEB-DL.DDP5.1-GRP.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid') is False
        assert not searched
        assert os.path.exists(fp)

    def test_multi_season_grab_declines_before_search(self, tmp_dir, monkeypatch):
        w = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt1', 'series', 1, None))
        import utils.search as search
        searched = []
        monkeypatch.setattr(search, 'search_torrentio',
                            lambda *a, **k: searched.append(1) or [])
        fp = self._make_file(tmp_dir, 'Show.S01-S03.1080p.WEB.x264-GRP.magnet')
        assert w._try_torbox_cached_alternative(
            fp, os.path.basename(fp), self.REJECTED, 'realdebrid', label='sonarr') is False
        assert not searched


class TestTbAltFileScope:
    """Symlink creation for a TB-alt grab links only the requested
    season/episode(s), names the completed dir after the arr's own grab,
    and the scope survives a restart via pending_monitors.json."""

    def _make_watcher(self, tmp_dir):
        completed = os.path.join(tmp_dir, 'completed')
        mount = os.path.join(tmp_dir, 'mount')
        os.makedirs(completed)
        os.makedirs(mount)
        w = BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'key', 'torbox',
            symlink_enabled=True, completed_dir=completed, rclone_mount=mount,
            symlink_target_base='/mnt/debrid',
        )
        return w, completed, mount

    def _payload(self, mount, release, files):
        d = os.path.join(mount, 'shows', release)
        for name in files:
            path = os.path.join(d, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w') as f:
                f.write('data')
        return d

    def test_episode_scope_links_only_requested_episode(self, tmp_dir):
        w, completed, mount = self._make_watcher(tmp_dir)
        release = 'Tulsa.King.S02.1080p.WEB.h264-GRP'
        d = self._payload(mount, release, [
            'Tulsa.King.S02E04.1080p.WEB.h264-GRP.mkv',
            'Tulsa.King.S02E05.1080p.WEB.h264-GRP.mkv',
            'Tulsa.King.S02E06.1080p.WEB.h264-GRP.mkv',
        ])
        grab = 'Tulsa King S02E05 Tilting at Windmills 1080p AMZN WEB-DL DDP5 1 H 264-NTb'
        count = w._create_symlinks(release, 'shows', d, label='sonarr', debrid='torbox',
                                   display_name=grab,
                                   file_scope={'season': 2, 'episodes': [5]})
        assert count == 1
        # Named after the release Sonarr grabbed, never the pack.
        out = os.path.join(completed, 'sonarr', grab)
        assert os.listdir(out) == ['Tulsa.King.S02E05.1080p.WEB.h264-GRP.mkv']
        assert not os.path.exists(os.path.join(completed, 'sonarr', release))
        # Target still resolves against the real mount folder.
        assert os.readlink(os.path.join(out, 'Tulsa.King.S02E05.1080p.WEB.h264-GRP.mkv')) \
            .endswith(f'/shows/{release}/Tulsa.King.S02E05.1080p.WEB.h264-GRP.mkv')

    def test_season_scope_drops_other_seasons_keeps_unparseable(self, tmp_dir):
        w, completed, mount = self._make_watcher(tmp_dir)
        release = 'Show.S02.1080p.WEB.h264-GRP'
        d = self._payload(mount, release, [
            'Show.S02E01.mkv', 'Show.S02E02.mkv', 'Show.S01E09.mkv', 'Bonus.Feature.mkv',
        ])
        count = w._create_symlinks(release, 'shows', d, label='sonarr', debrid='torbox',
                                   display_name='Show.S02.1080p.WEB.h264-NTb',
                                   file_scope={'season': 2, 'episodes': None})
        assert count == 3
        out = os.path.join(completed, 'sonarr', 'Show.S02.1080p.WEB.h264-NTb')
        assert sorted(os.listdir(out)) == ['Bonus.Feature.mkv', 'Show.S02E01.mkv',
                                           'Show.S02E02.mkv']

    def test_scope_matching_nothing_creates_no_dir(self, tmp_dir):
        """An empty release dir in the arr's watch folder is a download it
        can never import — none is created when nothing is in scope."""
        w, completed, mount = self._make_watcher(tmp_dir)
        release = 'Show.S02E05.1080p.WEB.h264-GRP'
        d = self._payload(mount, release, ['Show.S02E06.mkv'])
        assert w._create_symlinks(release, 'shows', d, label='sonarr',
                                  display_name='Show.S02E05.1080p.WEB.h264-NTb',
                                  file_scope={'season': 2, 'episodes': [5]}) == 0
        out = os.path.join(completed, 'sonarr')
        assert not os.path.isdir(out) or os.listdir(out) == []

    @pytest.mark.parametrize('rel,keep', [
        ('Show.S02E05.mkv', True),
        ('Show.S02E05E06.mkv', False),          # carries an episode not asked for
        ('Show.S03E05.mkv', False),             # other season, same episode number
        ('Season 2/Show - 05.mkv', True),       # season from the parent dir, no SxxExx
        ('Season 3/Show - 05.mkv', False),
        ('Show - 05.mkv', True),                # unparseable: kept
    ])
    def test_in_file_scope_episode(self, rel, keep):
        from utils.blackhole import _in_file_scope
        assert _in_file_scope(rel, {'season': 2, 'episodes': [5]}) is keep

    @pytest.mark.parametrize('rel,keep', [
        ('Show.S02E05-720p.mkv', True),        # "-720p" is not an episode range
        ('Show - 05 [DTS5.1].mkv', True),      # "S5." inside DTS5.1 is not a season
        ('Show.S02.E05.mkv', True),
        ('Show.S02.E06.mkv', False),
    ])
    def test_in_file_scope_odd_names(self, rel, keep):
        from utils.blackhole import _in_file_scope
        assert _in_file_scope(rel, {'season': 2, 'episodes': [5]}) is keep

    def test_second_substitute_replaces_first_in_grab_named_dir(self, tmp_dir):
        """Both substitutes for one grab link into the dir named after it;
        the second must replace the first's links, never sit beside them."""
        w, completed, mount = self._make_watcher(tmp_dir)
        grab = 'Show.S02E05.1080p.WEB.h264-NTb'
        scope = {'season': 2, 'episodes': [5]}
        d1 = self._payload(mount, 'Alt1.S02E05', ['Alt1.S02E05.mkv'])
        assert w._create_symlinks('Alt1.S02E05', 'shows', d1, label='sonarr',
                                  display_name=grab, file_scope=scope) == 1
        d2 = self._payload(mount, 'Alt2.S02E05', ['Alt2.S02E05.mkv'])
        assert w._create_symlinks('Alt2.S02E05', 'shows', d2, label='sonarr',
                                  display_name=grab, file_scope=scope) == 1
        assert os.listdir(os.path.join(completed, 'sonarr', grab)) == ['Alt2.S02E05.mkv']

    def test_multi_episode_scope_keeps_each_requested_episode(self):
        from utils.blackhole import _in_file_scope
        scope = {'season': 2, 'episodes': [5, 6]}
        assert _in_file_scope('Show.S02E05.mkv', scope)
        assert _in_file_scope('Show.S02E05E06.mkv', scope)
        assert not _in_file_scope('Show.S02E07.mkv', scope)

    def test_monitor_passes_scope_to_symlinks_and_audits_zero_link(self, tmp_dir, monkeypatch):
        """The monitor threads the scope into _create_symlinks; a scoped
        grab that links nothing runs the completeness audit (blocklist +
        re-search of the missing episode) instead of vanishing silently."""
        import utils.blackhole as bh
        w, _, mount = self._make_watcher(tmp_dir)
        monkeypatch.setattr(bh, '_history', None)
        monkeypatch.setattr(bh, '_notify', None)
        monkeypatch.setattr(bh, '_coalesced_root_refresh', lambda *a, **k: None)
        monkeypatch.setattr(w, '_check_torbox_status', lambda tid, api_key=None: ('cached', {}))
        monkeypatch.setattr(w, '_is_torrent_ready', lambda status, debrid=None: True)
        monkeypatch.setattr(w, '_extract_release_name', lambda info, debrid=None: 'Alt.S02E05')
        monkeypatch.setattr(w, '_has_usable_media_files', lambda info, debrid=None: True)
        monkeypatch.setattr(w, '_extract_filenames_from_info', lambda info, debrid=None: [])
        monkeypatch.setattr(w, '_find_on_mount',
                            lambda name, debrid=None, file_names=None:
                            (os.path.join(mount, 'shows', name), 'shows', name))
        removed = []
        monkeypatch.setattr(w, '_remove_pending', lambda tid: removed.append(tid))
        seen, audits = [], []
        monkeypatch.setattr(w, '_create_symlinks',
                            lambda *a, file_scope=None, **k: seen.append(file_scope) or 0)
        monkeypatch.setattr(w, '_audit_release_completeness',
                            lambda *a, **k: audits.append(a[0]))
        scope = {'season': 2, 'episodes': [5]}
        w._monitor_and_symlink('t1', 'Show.S02E05.x264.magnet', 'sonarr', 'torbox',
                               file_scope=scope)
        assert seen == [scope]
        assert audits == ['Show.S02E05.x264.magnet']
        assert removed == ['t1']
        # Unscoped zero-link keeps the old behaviour: no audit.
        w._monitor_and_symlink('t2', 'Show.S02E05.x264.magnet', 'sonarr', 'torbox')
        assert seen[-1] is None and len(audits) == 1

    def test_no_scope_links_everything_unchanged(self, tmp_dir):
        w, completed, mount = self._make_watcher(tmp_dir)
        release = 'Show.S02.1080p.WEB.h264-GRP'
        d = self._payload(mount, release, ['Show.S02E01.mkv', 'Show.S02E02.mkv'])
        assert w._create_symlinks(release, 'shows', d, label='sonarr',
                                  display_name='Something.Else') == 2
        assert os.path.isdir(os.path.join(completed, 'sonarr', release))

    def test_file_scope_persisted_and_resumed(self, tmp_dir, monkeypatch):
        w, _, _ = self._make_watcher(tmp_dir)
        monkeypatch.setattr(w, '_monitor_and_symlink', lambda *a, **k: None)
        w._start_monitor('t1', 'Show.S02E05.x264.magnet', label='sonarr', debrid='torbox',
                         file_scope={'season': 2, 'episodes': [5]})
        w._start_monitor('t2', 'Movie.2020.x264.magnet', label='radarr', debrid='torbox')
        entries = {e['torrent_id']: e for e in w._load_pending()}
        assert entries['t1']['file_scope'] == {'season': 2, 'episodes': [5]}
        assert 'file_scope' not in entries['t2']

        w2, _, _ = self._make_watcher(os.path.join(tmp_dir, 'b'))
        w2._pending_file = w._pending_file
        entries = w2._load_pending()
        # A corrupt scope must not fail open into linking the whole payload:
        # rebuilt from the grab's name when possible, otherwise not resumed.
        entries.append({'torrent_id': 't3', 'filename': 'Show.S03E07.1080p.x264.magnet',
                        'debrid': 'torbox', 'label': 'sonarr',
                        'file_scope': {'season': '2; rm', 'episodes': 'all'}})
        entries.append({'torrent_id': 't4', 'filename': 'x.magnet', 'debrid': 'torbox',
                        'label': 'sonarr', 'file_scope': ['bogus']})
        w2._save_pending(entries)
        resumed = {}
        monkeypatch.setattr(w2, '_start_monitor',
                            lambda tid, fn, label=None, debrid=None, file_scope=None, **_:
                            resumed.__setitem__(tid, file_scope))
        w2._resume_pending_monitors()
        assert resumed == {'t1': {'season': 2, 'episodes': [5]}, 't2': None,
                           't3': {'season': 3, 'episodes': [7]}}
        # The unrecoverable entry is dropped, not re-skipped every restart.
        assert 't4' not in {e['torrent_id'] for e in w2._load_pending()}


class TestArrFailedFeedback:
    """_push_arr_failed_feedback: a grab that can never work (blocklisted
    hash, only a dead copy in the account) must be reported back to the
    owning arr (blocklist + immediate re-search) instead of silently
    deleted — otherwise the arr re-grabs the identical release on every
    RSS pass.  A persistent per-title strike cap bounds the walk down the
    arr's candidate list."""

    HASH = 'c' * 40

    @pytest.fixture(autouse=True)
    def _ledger(self, tmp_dir):
        import importlib
        from utils import attempt_ledger
        importlib.reload(attempt_ledger)
        attempt_ledger.init(config_dir=tmp_dir)
        self.ledger = attempt_ledger
        yield

    def _make_watcher(self, tmp_dir):
        return BlackholeWatcher(
            os.path.join(tmp_dir, 'watch'), 'rdkey', 'realdebrid',
            completed_dir=os.path.join(tmp_dir, 'completed'),
            rclone_mount=os.path.join(tmp_dir, 'data'),
        )

    def _fake_arrs(self, monkeypatch, configured=True, result=True,
                   raise_on_call=False):
        """Patch SonarrClient/RadarrClient with call-recording fakes."""
        import utils.arr_client as arr_client
        record = {'sonarr': [], 'radarr': []}

        def make(service):
            class Fake:
                def __init__(self):
                    self.configured = configured

                def mark_download_failed(self, info_hash, search_again=True,
                                         grabbed_since=None):
                    if raise_on_call:
                        raise RuntimeError('boom')
                    record[service].append(info_hash)
                    record.setdefault('since', []).append(grabbed_since)
                    return result
            return Fake

        monkeypatch.setattr(arr_client, 'SonarrClient', make('sonarr'))
        monkeypatch.setattr(arr_client, 'RadarrClient', make('radarr'))
        return record

    TV_FILE = 'Show.S01E02.1080p.WEB.x264-GRP.mkv.magnet'
    MOVIE_FILE = 'Sing.2.2021.1080p.WEB.x264-GRP.mkv.magnet'

    def test_disabled_via_env_declines(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_ARR_FAILED_FEEDBACK_ENABLED', 'false')
        w = self._make_watcher(tmp_dir)
        record = self._fake_arrs(monkeypatch)
        assert w._push_arr_failed_feedback(
            self.TV_FILE, self.HASH, 'realdebrid') is False
        assert record == {'sonarr': [], 'radarr': []}

    def test_no_info_hash_declines(self, tmp_dir, monkeypatch):
        w = self._make_watcher(tmp_dir)
        record = self._fake_arrs(monkeypatch)
        assert w._push_arr_failed_feedback(
            self.TV_FILE, None, 'realdebrid') is False
        assert record == {'sonarr': [], 'radarr': []}

    def test_tv_success_routes_sonarr_and_bumps_ledger(self, tmp_dir, monkeypatch):
        w = self._make_watcher(tmp_dir)
        record = self._fake_arrs(monkeypatch)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt123', 'series', 1, 2))
        assert w._push_arr_failed_feedback(
            self.TV_FILE, self.HASH, 'realdebrid') is True
        assert record['sonarr'] == [self.HASH]
        assert record['radarr'] == []
        assert self.ledger.get('arrfail:tt123:s1e2') == 1

    def test_grabbed_since_forwarded_to_arr(self, tmp_dir, monkeypatch):
        w = self._make_watcher(tmp_dir)
        record = self._fake_arrs(monkeypatch)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt123', 'series', 1, 2))
        assert w._push_arr_failed_feedback(
            self.TV_FILE, self.HASH, 'realdebrid', grabbed_since=1234.0) is True
        assert record['since'] == [1234.0]

    def test_hourly_cap_stops_a_burst(self, tmp_dir, monkeypatch):
        # Each report makes the arr search every indexer and grab again; a
        # chain across many titles must not hammer indexers.  Over the cap,
        # the drop is just deleted (the arr re-grabs it later and it's
        # reported then).
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_ARR_FEEDBACK_PER_HOUR', 2)
        monkeypatch.setattr(bh, '_arr_feedback_times', bh.collections.deque())
        w = self._make_watcher(tmp_dir)
        record = self._fake_arrs(monkeypatch)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: (fn, 'series', 1, 2))
        results = [w._push_arr_failed_feedback(
            f'Show{i}.S01E02.1080p.WEB.x264-GRP.mkv.magnet', self.HASH, 'realdebrid')
            for i in range(3)]
        assert results == [True, True, False]
        assert len(record['sonarr']) == 2

    def test_arr_error_gives_the_hourly_slot_back(self, tmp_dir, monkeypatch):
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_ARR_FEEDBACK_PER_HOUR', 1)
        monkeypatch.setattr(bh, '_arr_feedback_times', bh.collections.deque())
        w = self._make_watcher(tmp_dir)
        self._fake_arrs(monkeypatch, raise_on_call=True)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt123', 'series', 1, 2))
        assert w._push_arr_failed_feedback(self.TV_FILE, self.HASH, 'realdebrid') is False
        assert len(bh._arr_feedback_times) == 0

    def test_rejected_report_does_not_use_the_hourly_cap(self, tmp_dir, monkeypatch):
        import utils.blackhole as bh
        monkeypatch.setattr(bh, '_ARR_FEEDBACK_PER_HOUR', 1)
        monkeypatch.setattr(bh, '_arr_feedback_times', bh.collections.deque())
        w = self._make_watcher(tmp_dir)
        self._fake_arrs(monkeypatch, result=False)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt123', 'series', 1, 2))
        w._push_arr_failed_feedback(self.TV_FILE, self.HASH, 'realdebrid')
        record = self._fake_arrs(monkeypatch)
        assert w._push_arr_failed_feedback(self.TV_FILE, self.HASH, 'realdebrid') is True

    def test_movie_success_routes_radarr_and_bumps_ledger(self, tmp_dir, monkeypatch):
        w = self._make_watcher(tmp_dir)
        record = self._fake_arrs(monkeypatch)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt777', 'movie', None, None))
        assert w._push_arr_failed_feedback(
            self.MOVIE_FILE, self.HASH, 'realdebrid') is True
        assert record['radarr'] == [self.HASH]
        assert record['sonarr'] == []
        assert self.ledger.get('arrfail:tt777') == 1

    def test_label_overrides_parsed_media_type(self, tmp_dir, monkeypatch):
        # A movie-looking filename dropped in the sonarr/ label dir must be
        # reported to Sonarr — directory layout is authoritative routing.
        w = self._make_watcher(tmp_dir)
        record = self._fake_arrs(monkeypatch)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt555', 'movie', None, None))
        assert w._push_arr_failed_feedback(
            self.MOVIE_FILE, self.HASH, 'realdebrid', label='sonarr') is True
        assert record['sonarr'] == [self.HASH]
        assert record['radarr'] == []

    def test_resolve_identity_honors_label_override(self, tmp_dir, monkeypatch):
        # The identity lookup must follow the same authoritative label
        # routing as the client choice — a movie-shaped filename under the
        # sonarr/ label queried against Radarr would return the wrong (or
        # no) IMDb id, corrupting the strike key.
        import utils.arr_client as arr_client
        w = self._make_watcher(tmp_dir)

        class FakeSonarr:
            configured = True

            def find_series_in_library(self, title=None):
                return {'imdbId': 'tt42'}

        class FakeRadarr:
            configured = True

            def find_movie_in_library(self, title=None):
                raise AssertionError(
                    'label said sonarr — Radarr must not be queried')

        monkeypatch.setattr(arr_client, 'SonarrClient', FakeSonarr)
        monkeypatch.setattr(arr_client, 'RadarrClient', FakeRadarr)
        imdb, mtype, _season, _episode = w._resolve_arr_identity(
            self.MOVIE_FILE, label='sonarr')
        assert imdb == 'tt42'
        assert mtype == 'series'

    def test_strike_cap_declines_without_calling_arr(self, tmp_dir, monkeypatch):
        monkeypatch.setenv('BLACKHOLE_ARR_FEEDBACK_MAX_STRIKES', '2')
        w = self._make_watcher(tmp_dir)
        record = self._fake_arrs(monkeypatch)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt123', 'series', 1, 2))
        self.ledger.bump('arrfail:tt123:s1e2')
        self.ledger.bump('arrfail:tt123:s1e2')
        assert w._push_arr_failed_feedback(
            self.TV_FILE, self.HASH, 'realdebrid') is False
        assert record['sonarr'] == []
        assert self.ledger.get('arrfail:tt123:s1e2') == 2

    def test_unconfigured_arr_declines(self, tmp_dir, monkeypatch):
        w = self._make_watcher(tmp_dir)
        self._fake_arrs(monkeypatch, configured=False)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt123', 'series', 1, 2))
        assert w._push_arr_failed_feedback(
            self.TV_FILE, self.HASH, 'realdebrid') is False
        assert self.ledger.get('arrfail:tt123:s1e2') == 0

    def test_arr_rejection_does_not_bump_ledger(self, tmp_dir, monkeypatch):
        w = self._make_watcher(tmp_dir)
        self._fake_arrs(monkeypatch, result=False)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt123', 'series', 1, 2))
        assert w._push_arr_failed_feedback(
            self.TV_FILE, self.HASH, 'realdebrid') is False
        assert self.ledger.get('arrfail:tt123:s1e2') == 0

    def test_arr_exception_degrades_to_false(self, tmp_dir, monkeypatch):
        w = self._make_watcher(tmp_dir)
        self._fake_arrs(monkeypatch, raise_on_call=True)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt123', 'series', 1, 2))
        assert w._push_arr_failed_feedback(
            self.TV_FILE, self.HASH, 'realdebrid') is False

    def test_identity_fallback_uses_parsed_title(self, tmp_dir, monkeypatch):
        # Arr lookup failed (no IMDb id) — the strike key falls back to the
        # parsed title so the cap still binds.
        w = self._make_watcher(tmp_dir)
        self._fake_arrs(monkeypatch)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: (None, None, None, None))
        assert w._push_arr_failed_feedback(
            self.MOVIE_FILE, self.HASH, 'realdebrid') is True
        keys = [k for k in self.ledger._state if k.startswith('arrfail:')]
        assert len(keys) == 1
        assert self.ledger.get(keys[0]) == 1

    def test_success_logs_history_event(self, tmp_dir, monkeypatch):
        import utils.blackhole as bh
        events = []

        class FakeHistory:
            @staticmethod
            def log_event(type, title, **kwargs):
                events.append((type, title, kwargs))
                return 'evt-1'

        monkeypatch.setattr(bh, '_history', FakeHistory)
        w = self._make_watcher(tmp_dir)
        self._fake_arrs(monkeypatch)
        monkeypatch.setattr(w, '_resolve_arr_identity',
                            lambda fn, label=None: ('tt123', 'series', 1, 2))
        assert w._push_arr_failed_feedback(
            self.TV_FILE, self.HASH, 'realdebrid') is True
        assert len(events) == 1
        etype, _title, kwargs = events[0]
        # Info, not a warning: the caller already logs the reject itself.
        assert etype == 'arr_feedback'
        meta = kwargs['meta']
        assert meta['cause'] == 'arr_feedback_blocklisted'
        assert meta['info_hash'] == self.HASH
        assert meta['arr_service'] == 'sonarr'
        assert meta['strikes'] == 1


class TestRequireCachedTbCrossProbeReroute:
    """require_cached gate: when the routed debrid's cache verdict is
    None (RD/AD stubs always are — their cache endpoints are dead) and
    the TorBox cross-probe confirms the hash IS cached, the drop must be
    re-routed and added to TorBox in the same pass.

    Normally ``cache_aware`` routing already picks TorBox before the
    gate.  But the router's per-instance probe cache holds outcomes for
    ``_PROBE_CACHE_TTL`` (60s) — a stale None cached while the TB probe
    budget was exhausted keeps routing at the primary even after the
    gate's cross-probe lands a fresh True verdict.  Discarding that True
    defers the file and burns duplicate probe budget on the next cycle.
    """

    _HASH = 'b' * 40

    def _make_watcher(self, tmp_dir, monkeypatch):
        watch_dir = os.path.join(tmp_dir, 'watch')
        os.makedirs(watch_dir)
        monkeypatch.setenv('RD_API_KEY', 'rd-key')
        monkeypatch.setenv('TORBOX_API_KEY', 'tb-key')
        monkeypatch.setenv('BLACKHOLE_REQUIRE_CACHED', 'true')
        monkeypatch.setenv('BLACKHOLE_DEBRID_PRIMARY', 'realdebrid')
        return BlackholeWatcher(
            watch_dir, 'rd-key', 'realdebrid',
            symlink_enabled=False,
            debrid_api_keys={'realdebrid': 'rd-key', 'torbox': 'tb-key'},
        ), watch_dir

    def test_router_picks_torbox_on_cached_hit(self, tmp_dir, monkeypatch):
        """Documents the normal path: cache_aware routing re-routes a
        TB-cached hash to TorBox before the require_cached gate runs."""
        watcher, watch_dir = self._make_watcher(tmp_dir, monkeypatch)
        magnet_path = os.path.join(watch_dir, 'Andor.S02E03.magnet')
        with open(magnet_path, 'w') as f:
            f.write(f'magnet:?xt=urn:btih:{self._HASH}')
        os.utime(magnet_path, (time.time() - 10, time.time() - 10))

        probes = []

        def fake_cache(hashes, service=None, api_key=None):
            probes.append(service)
            if service == 'torbox':
                return {h.lower(): True for h in hashes}
            return {h.lower(): None for h in hashes}

        monkeypatch.setattr('utils.search.check_debrid_cache', fake_cache)
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())

        rd_calls, tb_calls = [], []
        monkeypatch.setattr(
            watcher, '_add_to_realdebrid',
            lambda fp, api_key=None: rd_calls.append((fp, api_key)) or (True, {'id': 'rd-1'}))
        monkeypatch.setattr(
            watcher, '_add_to_torbox',
            lambda fp, api_key=None: tb_calls.append((fp, api_key)) or (True, {'data': {'torrent_id': 'tb-1'}}))

        watcher._process_file(magnet_path)

        assert rd_calls == [], "RD add must not fire — RD cache verdict was unknown"
        assert len(tb_calls) == 1, "TB-confirmed-cached drop must be added to TorBox"
        assert tb_calls[0][1] == 'tb-key', "TB add must use the TorBox key, not the RD key"
        assert not os.path.exists(magnet_path), "drop must leave the watch dir (not defer forever)"
        assert 'torbox' in probes

    def test_gate_cross_probe_true_reroutes_despite_stale_router_probe(
            self, tmp_dir, monkeypatch):
        """The skew window: the router's probe cache holds a stale None
        for torbox (cached while the TB probe budget was exhausted), so
        routing falls back to the primary — but the gate's cross-probe
        gets a fresh True.  That True must trigger a TorBox add, not the
        defer path."""
        watcher, watch_dir = self._make_watcher(tmp_dir, monkeypatch)
        magnet_path = os.path.join(watch_dir, 'Andor.S02E05.magnet')
        with open(magnet_path, 'w') as f:
            f.write(f'magnet:?xt=urn:btih:{self._HASH}')
        os.utime(magnet_path, (time.time() - 10, time.time() - 10))

        # Seed the stale router-side None verdict for torbox.
        watcher._ensure_probe_cache()
        watcher._probe_cache[('torbox', self._HASH.lower())] = (
            time.time() + 60, None)

        def fake_cache(hashes, service=None, api_key=None):
            if service == 'torbox':
                return {h.lower(): True for h in hashes}
            return {h.lower(): None for h in hashes}

        monkeypatch.setattr('utils.search.check_debrid_cache', fake_cache)
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())

        rd_calls, tb_calls = [], []
        monkeypatch.setattr(
            watcher, '_add_to_realdebrid',
            lambda fp, api_key=None: rd_calls.append((fp, api_key)) or (True, {'id': 'rd-1'}))
        monkeypatch.setattr(
            watcher, '_add_to_torbox',
            lambda fp, api_key=None: tb_calls.append((fp, api_key)) or (True, {'data': {'torrent_id': 'tb-1'}}))

        watcher._process_file(magnet_path)

        assert rd_calls == [], "RD add must not fire — RD cache verdict was unknown"
        assert len(tb_calls) == 1, \
            "gate cross-probe True must re-route the add to TorBox"
        assert tb_calls[0][1] == 'tb-key', \
            "TB add must use the TorBox key, not the RD key"
        assert not os.path.exists(magnet_path), \
            "drop must leave the watch dir, not defer"
        # The stale router-side None must be repaired so the next routing
        # decision (e.g. a Sonarr re-drop) agrees without a fresh probe.
        with watcher._probe_cache_lock:
            entry = watcher._probe_cache.get(('torbox', self._HASH.lower()))
        assert entry is not None, "probe cache must be refreshed after re-route"
        assert entry[1] is True, "probe cache must hold the True verdict"
        assert entry[0] > time.time(), "probe cache entry must not be expired"

    def test_tb_cached_none_still_defers(self, tmp_dir, monkeypatch):
        """Regression guard: an actually-unknown TB verdict (probe outage)
        must keep the existing defer-and-retry behaviour."""
        watcher, watch_dir = self._make_watcher(tmp_dir, monkeypatch)
        magnet_path = os.path.join(watch_dir, 'Andor.S02E04.magnet')
        with open(magnet_path, 'w') as f:
            f.write(f'magnet:?xt=urn:btih:{self._HASH}')
        os.utime(magnet_path, (time.time() - 10, time.time() - 10))

        monkeypatch.setattr('utils.search.check_debrid_cache',
                            lambda h, service=None, api_key=None: {x.lower(): None for x in h})
        monkeypatch.setattr('utils.search._existing_hashes', lambda *a, **kw: set())

        added = []
        monkeypatch.setattr(watcher, '_add_to_realdebrid',
                            lambda fp, api_key=None: added.append('rd') or (True, {}))
        monkeypatch.setattr(watcher, '_add_to_torbox',
                            lambda fp, api_key=None: added.append('tb') or (True, {}))

        watcher._process_file(magnet_path)

        assert added == []
        assert os.path.exists(magnet_path), "unknown-everywhere drop must stay in watch dir"


class TestSetupIdempotent:

    def test_setup_stops_a_running_watcher_first(self, monkeypatch):
        # a reload during startup and main's own setup() both start one:
        # two watchers would poll /watch and double-add torrents
        from unittest.mock import MagicMock
        import utils.blackhole as bh
        old, thread = MagicMock(), MagicMock()
        thread.is_alive.return_value = False
        monkeypatch.setattr(bh, '_watcher', old)
        monkeypatch.setattr(bh, '_watcher_thread', thread, raising=False)
        monkeypatch.setenv('BLACKHOLE_ENABLED', 'false')
        bh.setup()
        old.stop.assert_called_once()
        thread.join.assert_called_once()
        assert bh._watcher is None


class TestStopIsPrompt:

    def test_a_stopping_watcher_processes_no_more_files(self, tmp_path):
        # a long pass must end at the next file once stopped — a replacement
        # watcher would otherwise handle the same files (double adds)
        import os
        import time
        from unittest.mock import MagicMock
        import utils.blackhole as bh
        w = bh.BlackholeWatcher.__new__(bh.BlackholeWatcher)
        w._stop_event = __import__('threading').Event()
        w.SUPPORTED_EXTENSIONS = bh.BlackholeWatcher.SUPPORTED_EXTENSIONS
        w._process_file = MagicMock()
        f = tmp_path / 'x.torrent'
        f.write_bytes(b'd')
        os.utime(f, (time.time() - 60, time.time() - 60))
        w._stop_event.set()
        w._maybe_process_watch_file(str(f), 'x.torrent', time.time(), label=None)
        w._process_file.assert_not_called()

    def test_setup_waits_for_the_old_watcher_to_finish(self, monkeypatch):
        from unittest.mock import MagicMock
        import utils.blackhole as bh
        old, thread = MagicMock(), MagicMock()
        thread.is_alive.side_effect = [True, True, False]       # finishing its file
        monkeypatch.setattr(bh, '_watcher', old)
        monkeypatch.setattr(bh, '_watcher_thread', thread)
        monkeypatch.setenv('BLACKHOLE_ENABLED', 'false')
        bh.setup()
        assert thread.join.call_count == 3


class TestRoutesOnlyToStartedInstances:

    def test_debrid_added_after_start_is_not_routed_until_restart(self, monkeypatch, tmp_path):
        # booted with RD only, AD key added later: AD grabs would be looked
        # for on the RD mount (there's no AD Zurg mount until a restart)
        from unittest.mock import MagicMock
        import utils.blackhole as bh
        from base import config
        from utils import boot_layout
        monkeypatch.setattr(boot_layout, 'BOOTED', True)
        monkeypatch.setattr(boot_layout, 'BOOT_LAYOUT',
                            boot_layout.Layout(True, frozenset({'RD'}), 'z', False, '', '', False))
        monkeypatch.setattr(config, 'RDAPIKEY', 'rd', raising=False)
        monkeypatch.setattr(config, 'ADAPIKEY', 'ad', raising=False)
        monkeypatch.setenv('BLACKHOLE_ENABLED', 'true')
        monkeypatch.setenv('BLACKHOLE_DIR', str(tmp_path))
        captured = {}
        monkeypatch.setattr(bh, 'BlackholeWatcher',
                            lambda *a, **k: captured.update(keys=k.get('debrid_api_keys')) or MagicMock())
        monkeypatch.setattr(bh.threading, 'Thread', lambda *a, **k: MagicMock())
        monkeypatch.setattr(bh, '_watcher', None)
        monkeypatch.setattr(bh, '_watcher_thread', None)
        bh.setup()
        assert set(captured['keys']) == {'realdebrid'}


class TestRateLimitWaitIsInterruptible:

    def test_stopping_watcher_leaves_a_rate_limited_add_for_the_next_one(self, tmp_path):
        # the wait could last hours (TorBox cooldown); a restart must not hang
        # behind it, and the file must stay in the watch folder (not failed/)
        import threading
        import time
        import utils.blackhole as bh
        stop = threading.Event()
        with bh._rate_limit_lock:
            bh._rate_limit_until['torbox'] = time.time() + 3600
        try:
            t0 = time.time()
            threading.Timer(0.2, stop.set).start()
            try:
                bh._check_rate_limit('torbox', stop_event=stop)
                raised = False
            except bh._WatcherStopping:
                raised = True
            assert raised and time.time() - t0 < 5
            assert not issubclass(bh._WatcherStopping, Exception)   # skips "move to failed/"
        finally:
            with bh._rate_limit_lock:
                bh._rate_limit_until.pop('torbox', None)

    def test_stop_gives_up_after_a_bound_and_never_starts_a_second_watcher(self, monkeypatch):
        from unittest.mock import MagicMock
        import utils.blackhole as bh
        old, thread = MagicMock(), MagicMock()
        thread.is_alive.return_value = True                     # wedged for good
        monkeypatch.setattr(bh, '_STOP_WAIT_LIMIT', 0.05)
        monkeypatch.setattr(bh, '_watcher', old)
        monkeypatch.setattr(bh, '_watcher_thread', thread)
        monkeypatch.setenv('BLACKHOLE_ENABLED', 'true')
        started = []
        monkeypatch.setattr(bh, '_setup_locked', lambda: started.append(1))
        assert bh.setup() is None
        assert started == []                                    # left stopped, not doubled


class TestPrimaryFromUsableKeys:

    def test_dropped_primary_falls_back_instead_of_disabling(self, monkeypatch, tmp_path):
        # booted with AD only; RD added later (first in routing order) must
        # not leave the blackhole switched off as "primary has no key"
        from unittest.mock import MagicMock
        import utils.blackhole as bh
        from base import config
        from utils import boot_layout
        monkeypatch.setattr(boot_layout, 'BOOTED', True)
        monkeypatch.setattr(boot_layout, 'BOOT_LAYOUT',
                            boot_layout.Layout(True, frozenset({'AD'}), 'z', False, '', '', False))
        monkeypatch.setattr(config, 'RDAPIKEY', 'rd', raising=False)
        monkeypatch.setattr(config, 'ADAPIKEY', 'ad', raising=False)
        monkeypatch.setenv('RD_API_KEY', 'rd')
        monkeypatch.setenv('AD_API_KEY', 'ad')
        monkeypatch.setenv('BLACKHOLE_ENABLED', 'true')
        monkeypatch.setenv('BLACKHOLE_DIR', str(tmp_path))
        captured = {}

        def fake(*a, **k):
            captured.update(service=a[2], keys=k.get('debrid_api_keys'))
            return MagicMock()
        monkeypatch.setattr(bh, 'BlackholeWatcher', fake)
        monkeypatch.setattr(bh.threading, 'Thread', lambda *a, **k: MagicMock())
        monkeypatch.setattr(bh, '_watcher', None)
        monkeypatch.setattr(bh, '_watcher_thread', None)
        assert bh.setup() is not None
        assert captured['service'] == 'alldebrid' and set(captured['keys']) == {'alldebrid'}

    def test_routing_only_picks_debrids_this_watcher_serves(self, monkeypatch):
        import utils.blackhole as bh
        from utils import debrid_routing
        w = bh.BlackholeWatcher.__new__(bh.BlackholeWatcher)
        w.debrid_api_keys = {'alldebrid': 'ad'}
        w.debrid_service = 'alldebrid'
        seen = {}

        def fake_pick(h, **kw):
            seen.update(kw)
            return kw.get('primary')
        monkeypatch.setattr(debrid_routing, 'pick_debrid_for_grab', fake_pick)
        monkeypatch.setattr(w, '_ensure_probe_cache', lambda: None, raising=False)
        assert w._route_grab('abc') == 'alldebrid'
        assert seen['configured'] == ('alldebrid',) and seen['primary'] == 'alldebrid'


def test_watchers_share_the_pending_monitors_lock(tmp_path):
    # an old watcher's monitor thread can still update pending_monitors.json
    # after a restart: per-watcher locks let the two overwrite each other
    import utils.blackhole as bh
    a = bh.BlackholeWatcher(str(tmp_path), 'k', 'realdebrid', 5)
    b = bh.BlackholeWatcher(str(tmp_path), 'k', 'realdebrid', 5)
    assert a._monitors_lock is b._monitors_lock


class TestFinalReviewFixes:

    def test_stopped_rescue_add_returns_the_file_to_the_watch_folder(self, monkeypatch, tmp_path):
        from unittest.mock import MagicMock
        import utils.blackhole as bh
        from utils import debrid_routing, debrid_client
        w = bh.BlackholeWatcher(str(tmp_path), 'k', 'realdebrid', 5)
        monkeypatch.setattr(w, '_api_key_for', lambda svc: 'k')
        monkeypatch.setattr(debrid_routing, 'pick_alt_debrid', lambda src: 'torbox')
        monkeypatch.setattr(debrid_client, 'get_debrid_client', lambda **k: (MagicMock(), None))

        def stopping(*a, **k):
            raise bh._WatcherStopping()
        monkeypatch.setattr(debrid_routing, 'attempt_add_rescue', stopping)
        f = tmp_path / 'x.magnet'
        f.write_text('magnet:?xt=urn:btih:abc')
        try:
            w._attempt_add_time_rescue(str(f), 'x.magnet', 'abc', 'realdebrid', None,
                                       {'torbox': lambda *a, **k: (True, {})})
            raised = False
        except bh._WatcherStopping:
            raised = True
        assert raised and f.exists()

    def test_blackhole_restart_reported_only_when_it_happened(self, monkeypatch):
        import utils.blackhole as bh
        import utils.config_reload as cr
        calls = []
        monkeypatch.setattr(cr, '_drop_not_running', lambda s: set(s))
        monkeypatch.setenv('BLACKHOLE_ENABLED', 'true')
        monkeypatch.setattr(bh, 'stop', lambda: calls.append('stop') or True)
        monkeypatch.setattr(bh, 'setup', lambda: calls.append('setup') or None)   # off / wedged
        assert cr._apply_service_restarts({'blackhole'}, set()) == set()
        assert calls == ['setup']                               # setup() stops the old one itself

    def test_primary_change_applies_to_routing_without_a_restart(self, monkeypatch):
        import utils.blackhole as bh
        from utils import debrid_routing
        w = bh.BlackholeWatcher.__new__(bh.BlackholeWatcher)
        w.debrid_api_keys = {'realdebrid': 'r', 'torbox': 't'}
        w.debrid_service = 'realdebrid'
        seen = {}
        monkeypatch.setattr(debrid_routing, 'pick_debrid_for_grab', lambda h, **kw: seen.update(kw))
        monkeypatch.setattr(debrid_routing, 'resolve_primary', lambda: 'torbox')
        monkeypatch.setattr(w, '_ensure_probe_cache', lambda: None, raising=False)
        w._route_grab('abc')
        assert seen['primary'] == 'torbox'

    def test_routing_settings_restart_the_blackhole(self):
        from utils.config_reload import SERVICE_DEPENDENCIES
        assert {'BLACKHOLE_DEBRID_PRIMARY', 'BLACKHOLE_DEBRID_ROUTING', 'TORBOX_API_KEY'} <= SERVICE_DEPENDENCIES['blackhole']


class TestLastFixes:

    def _watcher_setup(self, monkeypatch, tmp_path, tb_at_start):
        from unittest.mock import MagicMock
        import utils.blackhole as bh
        from base import config
        from utils import boot_layout
        monkeypatch.setattr(boot_layout, 'BOOTED', True)
        monkeypatch.setattr(boot_layout, 'BOOT_LAYOUT',
                            boot_layout.Layout(True, frozenset({'RD'}), 'z', False, '', '', False))
        monkeypatch.setattr(boot_layout, 'BOOT_VALUES',
                            dict(boot_layout.BOOT_VALUES, RD_API_KEY='rd', TORBOX_API_KEY='t' if tb_at_start else ''))
        monkeypatch.setattr(config, 'RDAPIKEY', 'rd', raising=False)
        monkeypatch.setattr(config, 'ADAPIKEY', None, raising=False)
        monkeypatch.setenv('TORBOX_API_KEY', 't')
        monkeypatch.setenv('BLACKHOLE_ENABLED', 'true')
        monkeypatch.setenv('BLACKHOLE_DIR', str(tmp_path))
        captured = {}
        monkeypatch.setattr(bh, 'BlackholeWatcher',
                            lambda *a, **k: captured.update(keys=k.get('debrid_api_keys')) or MagicMock())
        monkeypatch.setattr(bh.threading, 'Thread', lambda *a, **k: MagicMock())
        monkeypatch.setattr(bh, '_watcher', None)
        monkeypatch.setattr(bh, '_watcher_thread', None)
        bh.setup()
        return captured

    def test_torbox_key_added_after_start_waits_for_its_mount(self, monkeypatch, tmp_path):
        assert set(self._watcher_setup(monkeypatch, tmp_path, False)['keys']) == {'realdebrid'}

    def test_torbox_key_present_at_start_is_used(self, monkeypatch, tmp_path):
        assert set(self._watcher_setup(monkeypatch, tmp_path, True)['keys']) == {'realdebrid', 'torbox'}

    def test_rescue_stopped_during_the_ready_wait_returns_the_file(self, monkeypatch, tmp_path):
        from unittest.mock import MagicMock
        import utils.blackhole as bh
        from utils import debrid_routing, debrid_client
        w = bh.BlackholeWatcher(str(tmp_path), 'k', 'realdebrid', 5)
        monkeypatch.setattr(w, '_api_key_for', lambda svc: 'k')
        monkeypatch.setattr(debrid_routing, 'pick_alt_debrid', lambda src: 'torbox')
        monkeypatch.setattr(debrid_client, 'get_debrid_client', lambda **k: (MagicMock(), None))
        monkeypatch.setattr(debrid_routing, 'attempt_add_rescue',
                            lambda *a, **k: {'rescued': False, 'reason': 'stop_requested'})
        f = tmp_path / 'x.magnet'
        f.write_text('magnet:?xt=urn:btih:abc')
        import pytest
        with pytest.raises(bh._WatcherStopping):
            w._attempt_add_time_rescue(str(f), 'x.magnet', 'abc', 'realdebrid', None,
                                       {'torbox': lambda *a, **k: (True, {})})
        assert f.exists()

    def test_no_blackhole_restart_or_warning_where_it_isnt_used(self, monkeypatch, caplog):
        import utils.blackhole as bh
        import utils.config_reload as cr
        calls = []
        monkeypatch.setattr(cr, '_drop_not_running', lambda s: set(s))
        monkeypatch.setattr(bh, '_watcher', None)
        monkeypatch.setenv('BLACKHOLE_ENABLED', 'false')
        monkeypatch.setattr(bh, 'setup', lambda: calls.append('setup'))
        assert cr._apply_service_restarts({'blackhole'}, {'TORBOX_API_KEY'}) == set()
        assert calls == [] and 'not running' not in caplog.text


class TestRelistFolder:
    """Re-reading one TorBox folder: per folder at most every
    _MOUNT_REFRESH_EVERY_S, and a short gap between any two so a burst of
    waiting grabs can't hammer TorBox's WebDAV."""

    @pytest.fixture
    def relists(self, monkeypatch):
        import utils.blackhole as bh
        import utils.rclone_rc as rc
        calls = []
        monkeypatch.setattr(bh, '_folder_refresh_ts', {})
        monkeypatch.setattr(bh, '_folder_refresh_last', float('-inf'))
        monkeypatch.setattr(rc, 'refresh_dir', lambda d='', **k: calls.append(d) or True)
        return calls

    def test_same_folder_again_after_the_interval(self, relists):
        import utils.blackhole as bh
        assert bh._relist_folder('A', _now=1000.0)
        assert not bh._relist_folder('A', _now=1000.0 + bh._MOUNT_REFRESH_EVERY_S - 1)
        assert bh._relist_folder('A', _now=1000.0 + bh._MOUNT_REFRESH_EVERY_S)
        assert relists == ['A', 'A']

    def test_different_folders_are_spaced_apart(self, relists):
        import utils.blackhole as bh
        assert bh._relist_folder('A', _now=1000.0)
        assert not bh._relist_folder('B', _now=1000.0 + bh._FOLDER_REFRESH_MIN_GAP_S / 2)
        assert bh._relist_folder('B', _now=1000.0 + bh._FOLDER_REFRESH_MIN_GAP_S)
        assert relists == ['A', 'B']

    def test_reports_false_when_no_mount_answered(self, monkeypatch, relists):
        import utils.blackhole as bh
        import utils.rclone_rc as rc
        monkeypatch.setattr(rc, 'refresh_dir', lambda d='', **k: False)
        assert bh._relist_folder('A', _now=1000.0) is False


    def test_first_sighting_and_a_failed_relist_show_in_the_log(self, relists, monkeypatch, caplog):
        """Once per folder at INFO, so the log shows the wait happened — and
        that the re-read reached no TorBox mount, which would otherwise look
        exactly like the 2h stale listing it exists to fix."""
        import logging
        import utils.blackhole as bh
        import utils.rclone_rc as rc
        monkeypatch.setattr(rc, 'refresh_dir', lambda d='', **k: False)
        with caplog.at_level(logging.INFO):
            bh._relist_folder('A', _now=1000.0)
            bh._relist_folder('A', _now=1000.0 + bh._MOUNT_REFRESH_EVERY_S)
        lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
        assert sum('without its files yet' in m for m in lines) == 1
        assert sum('no TorBox mount answered' in m for m in lines) == 1


class TestHoldsVideo:
    def test_unreadable_folder_is_not_arrival(self, tmp_dir):
        import utils.blackhole as bh
        assert bh._holds_video(os.path.join(tmp_dir, 'gone')) is False

    def test_a_folder_named_like_a_video_is_not_one(self, tmp_dir):
        import utils.blackhole as bh
        os.makedirs(os.path.join(tmp_dir, 'R', 'Movie.mkv'))
        assert bh._holds_video(os.path.join(tmp_dir, 'R')) is False


class TestCollectionScopeUnchanged:
    """The TB-alt like-for-like scope keeps its original pack words: a
    "Wolf Pack" grab is a film, not a collection."""

    def test_film_named_pack_scopes_as_movie(self):
        from utils.blackhole import _release_scope
        assert _release_scope('Wolf.Pack.2003.1080p.x264', is_tv=False)[0] == 'movie'


class TestWrongContent:
    """What a Wanted add delivered, against what it was for."""

    GB = 1024 ** 3

    def _wc(self, files, expect):
        from utils.blackhole import wrong_content
        return wrong_content(files, expect)

    def test_trilogy_for_one_film_is_wrong(self):
        files = [('Atividade Paranormal Dual - Trilogia/Atividade Paranormal 1 - Dual.avi', 790e6),
                 ('Atividade Paranormal Dual - Trilogia/Atividade Paranormal 2 - Dual.avi', 890e6),
                 ('Atividade Paranormal Dual - Trilogia/Atividade Paranormal 3 - Dual.avi', 900e6)]
        reason = self._wc(files, {'kind': 'movie'})
        assert reason and '3 films' in reason

    def test_one_film_with_extras_is_right(self):
        files = [('Film/Film.2020.1080p.mkv', 8 * self.GB),
                 ('Film/Featurettes/Making Of.mkv', 900e6),
                 ('Film/Film.2020.1080p-sample.mkv', 60e6),
                 ('Film/Film.2020-trailer.mp4', 400e6)]
        assert self._wc(files, {'kind': 'movie'}) is None

    def test_small_film_with_big_extra_in_an_extras_folder_is_right(self):
        files = [('Film (1960)/Film (1960).avi', 700e6),
                 ('Film (1960)/Featurettes/Making Of.avi', 500e6),
                 ('Film (1960)/Extras/Interview.avi', 450e6)]
        assert self._wc(files, {'kind': 'movie'}) is None

    @pytest.mark.parametrize('pair', [
        ('Film (2010)/Film.2010.1080p.BluRay.x264.mkv', 'Film (2010)/Film.2010.2160p.UHD.BluRay.x265.mkv'),
        ('Film/Film.Theatrical.Cut.2010.1080p.mkv', 'Film/Film.Extended.Cut.2010.1080p.mkv'),
        ('Film/Film.2010.ENG.1080p.mkv', 'Film/Film.2010.ITA.1080p.mkv'),
        ('Film/Film 2010 Dual.avi', 'Film/Film 2010 Dublado.avi'),
        ('Film/Film.2010.3D.HSBS.1080p.mkv', 'Film/Film.2010.1080p.mkv'),
    ])
    def test_two_versions_of_one_film_are_right(self, pair):
        files = [(pair[0], 8 * self.GB), (pair[1], 9 * self.GB)]
        assert self._wc(files, {'kind': 'movie'}) is None

    @pytest.mark.parametrize('pair', [
        ('Logan.2017.1080p.mkv', 'Logan.Noir.2017.1080p.mkv'),
        ('Mad.Max.Fury.Road.2015.mkv', 'Mad.Max.Fury.Road.Black.and.Chrome.Edition.2015.mkv'),
        ('Apocalypse.Now.1979.mkv', 'Apocalypse.Now.Redux.1979.mkv'),
        ('Blade Runner (1982) Final Cut.mkv', 'Blade Runner (1982) Workprint.mkv'),
        ('Kill.Bill.The.Whole.Bloody.Affair.mkv', 'Kill.Bill.Vol.1.2003.mkv'),
        ('Atividade.Paranormal.2009.mkv', 'Paranormal.Activity.2009.mkv'),
        ('Amélie.2001.mkv', 'Amelie.2001.mkv'),
        ('Movie - FRA.mkv', 'Movie - ENG.mkv'),
        ('Movie 10bit.mkv', 'Movie.mkv'),
        ('Avatar 3D Half-OU.mkv', 'Avatar.mkv'),
        ('Grindhouse/Planet Terror.mkv', 'Grindhouse/Death Proof.mkv'),
        ('Film/Film-a.avi', 'Film/Film-b.avi'),
        ('Film/Film 1of2.avi', 'Film/Film 2of2.avi'),
        ('Film/Bonus Disc/Documentary.mkv', 'Film/Film.mkv'),
    ])
    def test_versions_and_companions_are_never_judged(self, pair):
        files = [(pair[0], 9 * self.GB), (pair[1], 10 * self.GB)]
        assert self._wc(files, {'kind': 'movie'}) is None

    @pytest.mark.parametrize('names', [
        ('Paranormal.Activity.2009.mkv', 'Paranormal.Activity.2.2010.mkv'),
        ('Saw.2004.mkv', 'Saw.II.2005.mkv', 'Saw.III.2006.mkv'),
        ('Atividade Paranormal 1 - Dual.avi', 'Atividade Paranormal 2 - Dual.avi',
         'Atividade Paranormal 3 - Dual.avi'),
    ])
    def test_numbered_films_of_one_series_are_a_pack(self, names):
        files = [(n, 9 * self.GB) for n in names]
        assert self._wc(files, {'kind': 'movie'})

    @pytest.mark.parametrize('name', ['Show.S01E01+E02.mkv', 'Show.S01E01.E02.mkv',
                                      'Show.S01E01_E02.mkv', 'Show S01E01 & E02.mkv'])
    def test_double_episode_files_hold_both(self, name):
        assert self._wc([(name, self.GB)], {'kind': 'tv', 'season': 1, 'episode': 2}) is None

    @pytest.mark.parametrize('pair', [
        ('Gone.with.the.Wind.1.avi', 'Gone.with.the.Wind.2.avi'),
        ('Film-1.avi', 'Film-2.avi'), ('Film.Parte.1.avi', 'Film.Parte.2.avi'),
        ('Film.Teil.1.avi', 'Film.Teil.2.avi'), ('Film.Ep.1.avi', 'Film.Ep.2.avi'),
        ('Film.mkv', 'Film (2).mkv'), ('Film.mkv', 'Film.Version.2.mkv'),
        ('Film.mkv', 'Film.Cut.2.mkv'), ('Film.2.Audio.mkv', 'Film.mkv'),
        ('Film.Part.I.mkv', 'Film.Part.II.mkv'), ('Film.Part.One.mkv', 'Film.Part.Two.mkv'),
    ])
    def test_one_film_in_two_halves_or_copies_is_right(self, pair):
        files = [(pair[0], 2 * self.GB), (pair[1], 2 * self.GB)]
        assert self._wc(files, {'kind': 'movie'}) is None

    @pytest.mark.parametrize('files,target', [
        ([('Show.S01-S03/Season 1/Show.S01E01.mkv', 1), ('Show.S01-S03/Season 3/Show - 3x05.mkv', 1)],
         {'kind': 'tv', 'season': 3, 'episode': None}),
        ([('Show.S01-S03/Season 1/Show.S01E01.mkv', 1), ('Show.S01-S03/Season 3/Show - 3x05.mkv', 1)],
         {'kind': 'tv', 'season': 3, 'episode': 5}),
        ([('Show S3/01 - Pilot.mkv', 1), ('Show S3/Show.S00E01.Special.mkv', 1)],
         {'kind': 'tv', 'season': 3, 'episode': None}),
    ])
    def test_tv_files_not_all_labelled_are_not_judged(self, files, target):
        assert self._wc(files, target) is None

    def test_cd1_cd2_halves_are_one_film(self):
        files = [('Film/Film.CD1.avi', 700e6), ('Film/Film.CD2.avi', 690e6)]
        assert self._wc(files, {'kind': 'movie'}) is None

    def test_unknown_sizes_are_not_judged(self):
        files = [('A/Film 1.mkv', None), ('A/Film 2.mkv', None)]
        assert self._wc(files, {'kind': 'movie'}) is None

    def test_episode_present_is_right(self):
        files = [('Show.S02/Show.S02E04.1080p.mkv', 2 * self.GB),
                 ('Show.S02/Show.S02E05.1080p.mkv', 2 * self.GB)]
        assert self._wc(files, {'kind': 'tv', 'season': 2, 'episode': 5}) is None

    def test_other_episodes_only_is_wrong(self):
        files = [('Show.S02E04.1080p.mkv', 2 * self.GB)]
        reason = self._wc(files, {'kind': 'tv', 'season': 2, 'episode': 5})
        assert reason and 'S02E05' in reason

    def test_other_season_only_is_wrong(self):
        files = [('Show S01/Show.S01E01.mkv', self.GB), ('Show S01/Show.S01E02.mkv', self.GB)]
        assert self._wc(files, {'kind': 'tv', 'season': 3, 'episode': None})

    def test_season_present_is_right(self):
        files = [('Show S03/Show.S03E01.mkv', self.GB)]
        assert self._wc(files, {'kind': 'tv', 'season': 3, 'episode': None}) is None

    def test_files_without_episode_markers_are_not_judged(self):
        files = [('Show Season 3/01 - Pilot.mkv', self.GB), ('Show Season 3/02.mkv', self.GB)]
        assert self._wc(files, {'kind': 'tv', 'season': 2, 'episode': 4}) is None

    def test_no_expectation_judges_nothing(self):
        assert self._wc([('a.mkv', 1), ('b.mkv', 1)], None) is None
