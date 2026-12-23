"""Blocklist for debrid torrents by info hash.

Allows users to permanently reject specific torrents so they are skipped
during blackhole processing and library symlink creation. Entries persist
across restarts in a JSON file under /config.
"""

import json
import os
import re
import threading
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from utils.file_utils import atomic_write
from utils.logger import get_logger

logger = get_logger()

# Module-level state
_file_path = None
_lock = threading.Lock()
_entries = {}       # id -> entry dict
_hash_index = {}    # uppercase info_hash -> id  (O(1) lookup)
_title_index = {}   # normalized title -> id
_expiry_days = 0    # 0 = no expiry; >0 = auto-expire auto-added entries after N days

# Reason the blackhole records when a debrid didn't finish a torrent in time.
UNCACHED_TIMEOUT_REASON = 'Uncached on debrid (timed out)'


def init(config_dir='/config'):
    """Initialize the blocklist module. Call once at startup."""
    global _file_path, _expiry_days
    with _lock:
        _file_path = os.path.join(config_dir, 'blocklist.json')
        _load()
    try:
        _expiry_days = int(os.environ.get('BLOCKLIST_EXPIRY_DAYS') or 0)
    except (ValueError, TypeError):
        _expiry_days = 0
    logger.info(f"[blocklist] Initialized — {_file_path} ({len(_entries)} entries, expiry: {_expiry_days}d)")


def add(info_hash, title, reason='', source='manual'):
    """Add a torrent to the blocklist.

    Args:
        info_hash: Torrent info hash (will be uppercased)
        title: Human-readable torrent/release title
        reason: Why it was blocked (e.g. 'wrong content', 'virus')
        source: 'manual' or 'auto'

    Returns:
        Entry ID (uuid string), or existing entry ID if already blocked.
    """
    if _file_path is None:
        return None

    info_hash = (info_hash or '').strip().upper()
    if not info_hash:
        return None

    with _lock:
        # Deduplicate by info_hash
        existing_id = _hash_index.get(info_hash)
        if existing_id:
            return existing_id

        entry_id = str(uuid.uuid4())
        entry = {
            'id': entry_id,
            'info_hash': info_hash,
            'title': title or '',
            'reason': reason or '',
            'date': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'source': source,
        }

        _entries[entry_id] = entry
        _hash_index[info_hash] = entry_id
        norm = _title_key(entry)
        if norm:
            _title_index[norm] = entry_id

        _save_unlocked()
        logger.info(f"[blocklist] Added: {title} ({info_hash[:16]}...) reason={reason} source={source}")

    # Notify outside the lock to avoid holding it during I/O
    try:
        from utils.notifications import notify
        reason_str = f': {reason}' if reason else ''
        notify('blocklist_added',
               f'Blocklisted: {title[:60]}',
               f'Torrent blocklisted ({source}){reason_str}')
    except Exception:
        pass

    return entry_id


def remove(entry_id):
    """Remove a blocklist entry by ID.

    Returns:
        True if removed, False if not found.
    """
    if _file_path is None:
        return False

    with _lock:
        entry = _entries.pop(entry_id, None)
        if not entry:
            return False

        h = entry.get('info_hash', '')
        if h and _hash_index.get(h) == entry_id:
            del _hash_index[h]

        norm = _title_key(entry)
        if norm and _title_index.get(norm) == entry_id:
            # Check if another entry shares the same normalized title
            replacement = None
            for eid, e in _entries.items():
                if _title_key(e) == norm:
                    replacement = eid
                    break
            if replacement:
                _title_index[norm] = replacement
            else:
                del _title_index[norm]

        _save_unlocked()
        logger.info(f"[blocklist] Removed: {entry.get('title', '')} ({h[:16]}...)")
        return True


def clear():
    """Remove all blocklist entries."""
    if _file_path is None:
        return

    with _lock:
        count = len(_entries)
        _entries.clear()
        _hash_index.clear()
        _title_index.clear()
        _save_unlocked()
        logger.info(f"[blocklist] Cleared {count} entries")


def expire():
    """Remove auto-added entries older than BLOCKLIST_EXPIRY_DAYS.

    Only expires entries with source='auto'. Manual entries are kept forever.
    No-op if BLOCKLIST_EXPIRY_DAYS is 0 or unset.
    """
    if _file_path is None or _expiry_days <= 0:
        return 0

    cutoff = (datetime.now(timezone.utc) - timedelta(days=_expiry_days)).isoformat(timespec='seconds')
    expired_ids = []

    with _lock:
        for entry_id, entry in _entries.items():
            if entry.get('source') != 'auto':
                continue
            if entry.get('date', '') < cutoff:
                expired_ids.append(entry_id)

        if not expired_ids:
            return 0

        for entry_id in expired_ids:
            entry = _entries.pop(entry_id)
            h = (entry.get('info_hash') or '').upper()
            if h and _hash_index.get(h) == entry_id:
                del _hash_index[h]
            norm = _title_key(entry)
            if norm and _title_index.get(norm) == entry_id:
                replacement = None
                for eid, e in _entries.items():
                    if _title_key(e) == norm:
                        replacement = eid
                        break
                if replacement:
                    _title_index[norm] = replacement
                else:
                    del _title_index[norm]

        _save_unlocked()

    logger.info(f"[blocklist] Expired {len(expired_ids)} auto-added entries older than {_expiry_days} days")
    return len(expired_ids)


def is_blocked(info_hash):
    """Check if an info hash is blocklisted. O(1) lookup."""
    if not info_hash:
        return False
    return info_hash.strip().upper() in _hash_index


def is_blocked_title(title):
    """Check if a title/folder name matches a blocklisted entry.

    Uses normalized matching (lowercase, strip punctuation, collapse whitespace)
    as a secondary lookup when info_hash is unavailable.
    """
    if not title:
        return False
    norm = _norm_title(title)
    return norm in _title_index if norm else False


def get_entry(info_hash):
    """Return a copy of the entry blocking *info_hash*, or None."""
    if not info_hash:
        return None
    with _lock:
        entry_id = _hash_index.get(info_hash.strip().upper())
        entry = _entries.get(entry_id) if entry_id else None
        return dict(entry) if entry else None


def get_all():
    """Return all blocklist entries sorted by date descending."""
    with _lock:
        entries = list(_entries.values())
    entries.sort(key=lambda e: e.get('date', ''), reverse=True)
    return entries


def _norm_title(title):
    """Normalize a title for fuzzy matching.

    Mirrors library._norm_for_matching: lowercase, transliterate unicode,
    convert & to 'and', replace dots/hyphens/underscores with spaces,
    strip remaining punctuation, collapse whitespace.
    """
    if not title:
        return ''
    t = title.lower()
    # Transliterate unicode to ASCII (e.g., e -> e, n -> n)
    t = unicodedata.normalize('NFKD', t).encode('ascii', 'ignore').decode('ascii')
    # Normalize common symbols to words before stripping
    t = t.replace('&', ' and ')
    # Replace word-separating punctuation with spaces (release name separators)
    t = re.sub(r'[._\-]', ' ', t)
    # Remove remaining punctuation, keep alphanumeric and spaces
    t = re.sub(r'[^a-z0-9\s]', '', t)
    t = re.sub(r'\s+', ' ', t).strip()
    return t


def _title_key(entry):
    """The key *entry* blocks a release folder under, or ''.

    Grabs are recorded under their drop file's name; the folder has no
    ``.magnet``/``.torrent``, so it is dropped here or the folder never
    matches.  Kept for a release blocked only because its download didn't
    finish: that says nothing about the content, and once it does finish the
    library must be able to link it.
    """
    title = entry.get('title') or ''
    reason = entry.get('reason') or ''
    if reason != UNCACHED_TIMEOUT_REASON and not reason.startswith('Terminal error'):
        title = re.sub(r'\.(magnet|torrent)$', '', title.strip(), flags=re.IGNORECASE)
    return _norm_title(title)


def _load():
    """Load entries from the JSON file into memory. NOT thread-safe — caller must ensure safety."""
    global _entries, _hash_index, _title_index
    _entries = {}
    _hash_index = {}
    _title_index = {}

    if not _file_path or not os.path.isfile(_file_path):
        return

    try:
        with open(_file_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.error(f"[blocklist] Failed to load {_file_path}: {e}")
        return

    if not isinstance(data, list):
        logger.warning("[blocklist] Invalid blocklist format, expected list")
        return

    for entry in data:
        if not isinstance(entry, dict):
            continue
        entry_id = entry.get('id')
        if not entry_id:
            continue
        _entries[entry_id] = entry
        h = (entry.get('info_hash') or '').upper()
        if h:
            _hash_index[h] = entry_id
        norm = _title_key(entry)
        if norm:
            _title_index[norm] = entry_id


def _save_unlocked():
    """Persist entries to disk. Caller must hold _lock."""
    if not _file_path:
        return
    try:
        entries = list(_entries.values())
        with atomic_write(_file_path) as f:
            json.dump(entries, f, indent=2)
    except OSError as e:
        logger.error(f"[blocklist] Failed to save: {e}")


def restore_bytes(data):
    """Replace the on-disk blocklist AND the in-memory indexes atomically.

    Backup-restore entry point.  Holding ``_lock`` across both the file
    write and the ``_load()`` rebuild guarantees an in-flight ``add``/
    ``remove`` can't persist pre-restore memory over the restored file.
    Before ``init()`` only the file is written (``_load`` needs a path);
    the eventual ``init()`` picks it up.
    """
    path = _file_path or '/config/blocklist.json'
    with _lock:
        with atomic_write(path, mode='wb') as f:
            f.write(data)
        if _file_path is not None:
            _load()
