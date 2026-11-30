"""Interactive debrid torrent search via Torrentio.

Allows users to search for torrents from the library detail view
and one-click add them to their debrid provider.  Uses urllib only
(no requests dependency).
"""

import collections
import http.client
import itertools
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from base import load_secret_or_env
from utils.logger import get_logger

logger = get_logger()


class SearchUnavailable(Exception):
    """A ``strict=True`` search got no answer (connection error, timeout,
    5xx/408/429, cut-off or unparseable body) — as opposed to an answer,
    which includes "no torrents" and other 4xx errors."""


_SEARCH_TIMEOUT = 10
_ADD_TIMEOUT = 15

# Quality tiers — higher score = better
# An explicit resolution wins over a "4K"/"UHD" tag ("Akira.4K.Remastered.
# 1080p" is 1080p); the tag counts only when no resolution is named.
_QUALITY_PATTERNS = [
    (re.compile(r'2160p', re.IGNORECASE), '2160p', 4),
    (re.compile(r'1080p', re.IGNORECASE), '1080p', 3),
    (re.compile(r'720p', re.IGNORECASE), '720p', 2),
    (re.compile(r'480p', re.IGNORECASE), '480p', 1),
    (re.compile(r'4k|uhd', re.IGNORECASE), '2160p', 4),
]
# Score of every resolution label parse_quality can give (besides 'Unknown').
RESOLUTION_SCORES = {label: score for _, label, score in _QUALITY_PATTERNS}

# Hash validation — 40-char hex
_HASH_RE = re.compile(r'^[a-fA-F0-9]{40}$')

# IMDb ID validation — tt followed by 7-8 digits
_IMDB_RE = re.compile(r'^tt\d{7,8}$')

# Safe magnet prefix
_MAGNET_PREFIX = 'magnet:?xt=urn:btih:'


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_torrentio_url():
    return (os.environ.get('TORRENTIO_URL') or '').rstrip('/')


_SERVICE_KEY_NAMES = {
    'realdebrid': 'rd_api_key',
    'alldebrid': 'ad_api_key',
    'torbox': 'torbox_api_key',
}


def _get_debrid_service():
    """Detect configured debrid service. Returns (service, api_key) or (None, None)."""
    rd = load_secret_or_env('rd_api_key')
    if rd:
        return 'realdebrid', rd
    ad = load_secret_or_env('ad_api_key')
    if ad:
        return 'alldebrid', ad
    tb = load_secret_or_env('torbox_api_key')
    if tb:
        return 'torbox', tb
    return None, None


def _resolve_service_key(service):
    """Resolve the API key for an explicitly-named debrid service, or None."""
    key_name = _SERVICE_KEY_NAMES.get(service)
    if not key_name:
        return None
    return load_secret_or_env(key_name)


def list_configured_services():
    """Return the ids of all configured debrid services, in the stable
    RD → AD → TB priority order used by ``_get_debrid_service``."""
    return [s for s in ('realdebrid', 'alldebrid', 'torbox')
            if load_secret_or_env(_SERVICE_KEY_NAMES[s])]


def is_service_configured(service):
    """True when ``service`` is a known debrid id with a configured key."""
    return bool(_resolve_service_key(service))


def _cache_probe_service():
    """Pick the service to use for cache-annotation probes.

    TorBox is the only provider whose pre-add cache endpoint still works
    (RD deprecated instantAvailability in Nov 2024, AD discontinued
    /v4/magnet/instant in May 2026), so prefer TB whenever a key is
    configured — otherwise fall back to the RD-first auto-detect, whose
    stub probes return all-None.
    """
    tb = load_secret_or_env('torbox_api_key')
    if tb:
        return 'torbox', tb
    return _get_debrid_service()


def _safe_log_url(url):
    """Strip query parameters from a URL for safe logging (no credentials)."""
    parsed = urllib.parse.urlparse(url)
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, parsed.path, '', '', ''))


def _urllib_get(url, headers=None, timeout=_SEARCH_TIMEOUT, strict=False):
    """GET request returning parsed JSON or None.

    *strict*: raise SearchUnavailable for transient failures (see
    ``SearchUnavailable``) instead of returning None; other 4xx still
    return None.
    """
    req = urllib.request.Request(url, headers=headers or {})
    req.add_header('User-Agent', 'zurgarr/1.0')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read(10 * 1024 * 1024).decode('utf-8'))
        if strict and data is None:   # JSON null: None must mean a 4xx answer
            raise ValueError('null body')
        return data
    except (urllib.error.URLError, urllib.error.HTTPError, http.client.HTTPException,
            json.JSONDecodeError, OSError, ValueError) as e:
        # HTTP status carries no credential and makes a rotated API key
        # (401/403) distinguishable from a timeout in the logs.
        code = getattr(e, 'code', None)
        detail = f"{type(e).__name__}{f' {code}' if code else ''}"
        logger.warning(f"[search] GET {_safe_log_url(url)}: {detail}")
        if strict and not (isinstance(e, urllib.error.HTTPError)
                           and e.code < 500 and e.code not in (408, 429)):
            raise SearchUnavailable(f"GET {_safe_log_url(url)}: {detail}") from e
        return None


def _urllib_post(url, data=None, json_body=None, headers=None,
                 timeout=_ADD_TIMEOUT, doseq=False, _failure=None):
    """POST request returning parsed JSON or None.

    ``_failure``: optional dict, set on a None return: ``transient`` is
    True when no answer came back (timeout, network error, 5xx/408/429,
    cut-off or unparseable reply), False for a 4xx rejection.  An empty
    200 body returns ``{}`` and isn't flagged.

    ``doseq=True`` lets callers pass list-valued dict entries (or a list
    of ``(key, value)`` tuples) so repeated form fields like ``magnets[]``
    encode correctly — without it, ``urlencode`` stringifies the list as
    a single ``['m1', 'm2']`` value.  Default stays False so existing
    scalar-valued callers are unchanged.
    """
    hdrs = dict(headers or {})
    hdrs['User-Agent'] = 'zurgarr/1.0'
    if json_body is not None:
        body = json.dumps(json_body).encode('utf-8')
        hdrs['Content-Type'] = 'application/json'
    elif data is not None:
        body = urllib.parse.urlencode(data, doseq=doseq).encode('utf-8')
        hdrs['Content-Type'] = 'application/x-www-form-urlencoded'
    else:
        body = b''
    req = urllib.request.Request(url, data=body, headers=hdrs, method='POST')
    if _failure is not None:
        _failure.pop('transient', None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(10 * 1024 * 1024)
            if not raw:
                return {}
            return json.loads(raw.decode('utf-8'))
    except (urllib.error.URLError, urllib.error.HTTPError, http.client.HTTPException,
            json.JSONDecodeError, OSError, ValueError) as e:
        logger.warning(f"[search] POST {_safe_log_url(url)}: {type(e).__name__}")
        if _failure is not None:
            _failure['transient'] = not (isinstance(e, urllib.error.HTTPError)
                                         and e.code < 500 and e.code not in (408, 429))
        return None


# Cinema captures and pre-release sources (CAM, telesync, telecine,
# screener, ...).  Tags that only ever mean that ("HDCAM", "TeleSync",
# "DVDScr") count anywhere in the release tags; bare "TS"/"TC"/"SCR" are
# also a .ts container, Traditional-Chinese subs or group names, so they
# count only when the name carries no real source (WEB-DL, BluRay, ...).
_PRERELEASE_STRONG_RE = re.compile(r"""
    (?<![a-z0-9])
    (?:(?:hd|hq|new)[ ._-]?)*            # HD / HQ / NEW prefixes, stackable
    (?: cam
      | h[dq][ ._-]?(?:ts|tc)            # HDTS, HQ-TC
      | tele[ ._-]?(?:sync|cine)
      | (?:dvd|bd|web)[ ._-]?scr(?:eener)?
      | screener
      | pre[ ._-]?dvd | pdvd
      | s[ ._-]?print | workprint )
    (?:[ ._-]?rip)?
    (?![a-z0-9])""", re.IGNORECASE | re.VERBOSE)
_PRERELEASE_WEAK_RE = re.compile(
    r'(?<![a-z0-9])(?:ts|tc|scr)(?:[ ._-]?rip)?(?![a-z0-9])', re.IGNORECASE)
_REAL_SOURCE_RE = re.compile(
    r'(?<![a-z0-9])(?:blu[ ._-]?ray|b[dr][ ._-]?rip|web(?:[ ._-]?(?:dl|rip))?'
    r'|hdtv|remux|hdrip|dvdrip|amzn|nf|dsnp|hmax|atvp)(?![a-z0-9])', re.IGNORECASE)
_EPISODE_TAG_RE = re.compile(r'\bS\d{1,2}(?:E\d{1,3})?\b', re.IGNORECASE)
_YEAR_TAG_RE = re.compile(r'(?<![0-9])(?:19|20)\d{2}(?![0-9])')
_RESOLUTION_TAG_RE = re.compile(r'\b(?:2160|1080|720|480)p\b', re.IGNORECASE)


def is_prerelease_source(title):
    """True when *title* is a cinema capture or pre-release copy (CAM,
    telesync, telecine, screener, ...).  Automation that adds straight to
    a debrid (Wanted recovery, quality compromise, TB-alt) bypasses the
    arr's quality profile, so it must skip these itself.

    Only the release tags are read — after SxxEyy (and an episode name up
    to the resolution) or the year — so a film or episode called "Cam"
    isn't one.  With neither, everything after the first word is read for
    the unambiguous tags only, and only when no real source (WEB-DL,
    BluRay, ...) is named — a capture never carries one.
    """
    if not title or not isinstance(title, str):
        return False
    anchor = _EPISODE_TAG_RE.search(title) or _YEAR_TAG_RE.search(title)
    if not anchor:
        rest = re.split(r'[ ._]', title, 1)
        return (len(rest) > 1 and bool(_PRERELEASE_STRONG_RE.search(rest[1]))
                and not _REAL_SOURCE_RE.search(title))
    tags = title[anchor.end():]
    if anchor.group(0)[:1] in 'sS':
        res = _RESOLUTION_TAG_RE.search(tags)
        if res:
            tags = tags[res.start():]
    if _PRERELEASE_STRONG_RE.search(tags):
        return True
    return bool(_PRERELEASE_WEAK_RE.search(tags)) and not _REAL_SOURCE_RE.search(title)


# Audio languages, named as Sonarr/Radarr name them.  Torrentio ends a
# stream's title with flags for the languages its name carries; scene
# names carry the same as words.  Wanted recovery keeps a copy in the
# profile's language or the title's original one (see
# LibraryScanner._drop_wrong_language).  A flag that can mean several
# languages names a family (🇮🇳 'Indian' — Torrentio flags Telugu, Tamil,
# Hindi… alike); Cyrillic in a name says 'Cyrillic', not which language.
_FLAG_LANGUAGES = {
    'GB': 'English', 'US': 'English', 'DE': 'German', 'FR': 'French',
    'IT': 'Italian', 'ES': 'Spanish', 'MX': 'Spanish (Latino)', 'RU': 'Russian',
    'PT': 'Portuguese', 'BR': 'Portuguese (Brazil)', 'JP': 'Japanese',
    'KR': 'Korean', 'CN': 'Chinese', 'TW': 'Chinese', 'HK': 'Chinese', 'IN': 'Indian',
    'NL': 'Dutch', 'PL': 'Polish', 'UA': 'Ukrainian', 'SE': 'Swedish',
    'DK': 'Danish', 'NO': 'Norwegian', 'FI': 'Finnish', 'TR': 'Turkish',
    'CZ': 'Czech', 'HU': 'Hungarian', 'GR': 'Greek', 'RO': 'Romanian',
    'BG': 'Bulgarian', 'HR': 'Croatian', 'RS': 'Serbian', 'IL': 'Hebrew',
    'SA': 'Arabic', 'TH': 'Thai', 'VN': 'Vietnamese', 'ID': 'Indonesian',
    'LT': 'Lithuanian', 'LV': 'Latvian', 'EE': 'Estonian', 'SK': 'Slovak',
    'IR': 'Persian',
}
_LANGUAGE_FAMILIES = {
    'indian': {'hindi', 'tamil', 'telugu', 'malayalam', 'kannada', 'marathi',
               'bengali', 'punjabi', 'gujarati', 'urdu'},
    'cyrillic': {'russian', 'ukrainian', 'bulgarian', 'serbian', 'macedonian',
                 'belarusian', 'kazakh'},
    'chinese': {'chinese', 'cantonese', 'mandarin'},
}
_FLAG_RE = re.compile('([\U0001F1E6-\U0001F1FF]{2})')
_MULTI_AUDIO_RE = re.compile(r'\b(?:multi|dual)[ -]audio\b', re.IGNORECASE)
_MULTI_SUBS_RE = re.compile(r'\bmulti[ -]?subs?\b', re.IGNORECASE)
_NAME_LANGUAGES = {
    'english': 'English', 'eng': 'English',
    'german': 'German', 'deutsch': 'German', 'ger': 'German',
    'french': 'French', 'truefrench': 'French', 'vff': 'French', 'vfq': 'French',
    'fre': 'French', 'fra': 'French',
    'italian': 'Italian', 'ita': 'Italian',
    'spanish': 'Spanish', 'castellano': 'Spanish', 'esp': 'Spanish', 'spa': 'Spanish',
    'latino': 'Spanish (Latino)',
    'russian': 'Russian', 'rus': 'Russian',
    'portuguese': 'Portuguese', 'por': 'Portuguese',
    'japanese': 'Japanese', 'jpn': 'Japanese', 'jap': 'Japanese',
    'korean': 'Korean', 'kor': 'Korean',
    'chinese': 'Chinese', 'cantonese': 'Chinese', 'mandarin': 'Chinese',
    'hindi': 'Indian', 'hin': 'Indian', 'tamil': 'Indian', 'tam': 'Indian',
    'telugu': 'Indian', 'tel': 'Indian', 'malayalam': 'Indian', 'kannada': 'Indian',
    'marathi': 'Indian', 'bengali': 'Indian', 'punjabi': 'Indian',
    'dutch': 'Dutch', 'polish': 'Polish', 'swedish': 'Swedish', 'swe': 'Swedish',
    'danish': 'Danish', 'norwegian': 'Norwegian', 'finnish': 'Finnish',
    'turkish': 'Turkish', 'czech': 'Czech', 'hungarian': 'Hungarian',
    'ukrainian': 'Ukrainian', 'ukr': 'Ukrainian', 'arabic': 'Arabic',
    'hebrew': 'Hebrew', 'thai': 'Thai', 'vietnamese': 'Vietnamese',
    'greek': 'Greek', 'romanian': 'Romanian',
}
# Words that make the copy carry the original audio besides any dub:
# MULTi / DUAL / "+ Original" / RAW (and German "DL", handled in place).
_NAME_MULTI = {'multi', 'dual', 'original', 'orig', 'raw'}
# Subtitle markers: a language word beside one names subtitles, not audio;
# a name carrying one has its Torrentio flags made of subtitle tags too.
_SUB_WORDS = {'sub', 'subs', 'subbed', 'subtitle', 'subtitles', 'subtitled',
              'hardsub', 'hardsubs', 'hardcoded', 'softsub', 'softsubs',
              'esub', 'esubs', 'vostfr', 'vost', 'vosta', 'fansub', 'nordic'}
_NAME_WORD_RE = re.compile(r'[^\W_]+')
_CYRILLIC_RE = re.compile('[\u0400-\u04FF]')
_GROUP_SUFFIX_RE = re.compile(r'-[A-Za-z0-9]+(?:\[[^\]]*\])?\s*$')


def _is_sub_word(w):
    return w in _SUB_WORDS or (len(w) > 3 and w.endswith(('sub', 'subs')))


def flag_languages(text):
    """``(languages, multi)`` from a Torrentio stream title: the flags it
    ends with, and whether it carries the original besides them ("Multi
    Audio"/"Dual Audio", or three or more audio flags — a multi-track
    copy).  Flags after "Multi Subs", or on a release whose name carries a
    subtitle tag (SWESUB, VOSTFR…), are subtitle languages and say nothing.
    A flag outside the table is ignored."""
    text = text or ''
    if _MULTI_SUBS_RE.search(text):
        return frozenset(), False
    first = text.split('\n', 1)[0]
    if any(_is_sub_word(w.lower()) for w in _NAME_WORD_RE.findall(first)):
        return frozenset(), False
    langs = set()
    for pair in _FLAG_RE.findall(text):
        code = ''.join(chr(ord(c) - 0x1F1E6 + ord('A')) for c in pair)
        if code in _FLAG_LANGUAGES:
            langs.add(_FLAG_LANGUAGES[code])
    return frozenset(langs), bool(_MULTI_AUDIO_RE.search(text)) or len(langs) >= 3


def release_languages(name, title=''):
    """``(languages, multi)`` from a release name's language words (GERMAN,
    ITA, MULTi…) — not words of the media *title* itself (*The Italian
    Job*), not a language beside a subtitle marker ("Eng Subs", "Sub ITA"),
    not the scene group — and Cyrillic in the name (a Russian-script
    tracker's copy)."""
    name = name or ''
    words = [w.lower() for w in _NAME_WORD_RE.findall(_GROUP_SUFFIX_RE.sub('', name))]
    title_words = [w.lower() for w in _NAME_WORD_RE.findall(title or '')]
    n = len(title_words)
    at = next((i for i in range(len(words) - n + 1) if n and words[i:i + n] == title_words),
              None)
    if at is not None:
        words = words[:at] + words[at + n:]       # the title, once; its tags stay
    else:
        tw = set(title_words)
        words = [w for w in words if w not in tw]
    langs, multi = set(), False
    in_subs = False
    for i, w in enumerate(words):
        if _is_sub_word(w):
            in_subs = True                        # "Sub ITA ENG": the languages after it
            continue
        if w in _NAME_LANGUAGES:
            nxt = words[i + 1] if i + 1 < len(words) else ''
            if in_subs or _is_sub_word(nxt):
                continue
            langs.add(_NAME_LANGUAGES[w])
            if nxt == 'dl' or (nxt not in ('', 'web') and i + 2 < len(words)
                               and words[i + 2] == 'dl'):
                multi = True                      # German.DL / German.DTSD.DL, not WEB-DL
            continue
        in_subs = False
        if w in _NAME_MULTI:
            multi = True
    if _CYRILLIC_RE.search(name) and not _CYRILLIC_RE.search(title or ''):
        langs.add('Cyrillic')
    return frozenset(langs), multi


def _language_base(name):
    return (name or '').split(' (')[0].strip().lower()


def language_matches(lang, wanted):
    """Whether a release language is one of *wanted*: same base name
    ('Spanish (Latino)' is Spanish), or a family holding it (🇮🇳 'Indian'
    is Telugu)."""
    base = _language_base(lang)
    bases = {_language_base(w) for w in wanted}
    return base in bases or bool(_LANGUAGE_FAMILIES.get(base, set()) & bases)


def parse_quality(title):
    """Extract quality label and numeric score from a release title.

    Returns {'label': '1080p', 'score': 3} or {'label': 'Unknown', 'score': 0}.
    """
    for pattern, label, score in _QUALITY_PATTERNS:
        if pattern.search(title):
            return {'label': label, 'score': score}
    return {'label': 'Unknown', 'score': 0}


def _parse_size_bytes(size_str):
    """Parse a human-readable size like '4.2 GB' into bytes."""
    if not size_str:
        return 0
    m = re.search(r'([\d.]+)\s*(GB|MB|TB|KB)', size_str, re.IGNORECASE)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).upper()
    multipliers = {'KB': 1024, 'MB': 1024**2, 'GB': 1024**3, 'TB': 1024**4}
    return int(val * multipliers.get(unit, 1))


def _parse_seeds(text):
    """Extract seeder count from Torrentio title metadata."""
    m = re.search(r'👤\s*(\d+)', text)
    if m:
        return int(m.group(1))
    m = re.search(r'seeders?[:\s]*(\d+)', text, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return 0


def _parse_size_from_title(text):
    """Extract size string from Torrentio title metadata."""
    m = re.search(r'💾\s*([\d.]+\s*(?:GB|MB|TB|KB))', text, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r'([\d.]+\s*(?:GB|MB|TB))', text, re.IGNORECASE)
    if m:
        return m.group(1)
    return ''


def _parse_source(text):
    """Extract source/tracker name from Torrentio title metadata."""
    m = re.search(r'⚙️\s*(.+?)(?:\n|$)', text)
    if m:
        return m.group(1).strip()
    return ''


def _hash_to_magnet(info_hash):
    """Convert an info hash to a magnet URI."""
    return f'{_MAGNET_PREFIX}{info_hash}'


# ---------------------------------------------------------------------------
# F9.1 — Torrentio search
# ---------------------------------------------------------------------------

def search_torrentio(imdb_id, media_type='movie', season=None, episode=None,
                     strict=False):
    """Search Torrentio for streams matching an IMDb ID.

    Args:
        imdb_id: IMDb ID (e.g. 'tt1234567')
        media_type: 'movie' or 'series'
        season: Season number (for series)
        episode: Episode number (for series)
        strict: raise SearchUnavailable when Torrentio doesn't answer
            instead of returning [].

    Returns:
        List of dicts: [{title, info_hash, size_bytes, seeds, source_name,
                         quality: {label, score}}]
    """
    base_url = _get_torrentio_url()
    if not base_url:
        logger.warning("[search] TORRENTIO_URL not configured")
        return []

    if not imdb_id or not _IMDB_RE.match(imdb_id):
        logger.warning(f"[search] Invalid IMDb ID format: {imdb_id!r}")
        return []

    # Build URL
    stream_type = 'movie' if media_type == 'movie' else 'series'
    if stream_type == 'series' and season is not None and episode is not None:
        path = f'/stream/{stream_type}/{imdb_id}:{season}:{episode}.json'
    else:
        path = f'/stream/{stream_type}/{imdb_id}.json'

    url = base_url + path
    data = _urllib_get(url, timeout=_SEARCH_TIMEOUT, strict=strict)
    if not isinstance(data, dict):
        # None: failed (strict already raised unless it was a 4xx answer)
        if strict and data is not None:
            raise SearchUnavailable(f"GET {_safe_log_url(url)}: non-object body")
        return []

    streams = data.get('streams') or []
    results = []
    seen_hashes = set()

    for stream in streams:
        info_hash = (stream.get('infoHash') or '').strip().lower()
        if not info_hash or not _HASH_RE.match(info_hash):
            continue
        if info_hash in seen_hashes:
            continue
        seen_hashes.add(info_hash)

        title_text = stream.get('title', '')
        name_text = stream.get('name', '')

        # The release title is typically the first line of the title field
        release_title = title_text.split('\n')[0].strip() if title_text else name_text

        quality = parse_quality(release_title or title_text)
        seeds = _parse_seeds(title_text)
        size_str = _parse_size_from_title(title_text)
        size_bytes = _parse_size_bytes(size_str)
        source_name = _parse_source(title_text)
        languages, multi = flag_languages(title_text)

        results.append({
            'title': release_title,
            'info_hash': info_hash,
            'size_bytes': size_bytes,
            'seeds': seeds,
            'source_name': source_name,
            'quality': quality,
            'languages': sorted(languages),
            'multi': multi,
        })

    return results


# ---------------------------------------------------------------------------
# F9.2 — Debrid cache probe (plan 33 Phase 3)
# ---------------------------------------------------------------------------

# Cache-probe timeout per the plan: short enough to keep the decision loop
# responsive, long enough that a slow but healthy debrid API doesn't
# spuriously return "unknown".
_CACHE_PROBE_TIMEOUT = 10

# mylist returns the FULL account (hundreds of torrents, each with its file
# list) in one response — a much bigger payload than a cache probe, so it
# gets a longer ceiling.  This is the library-enumeration path; it must not
# share the snappy cache-probe budget.
_MYLIST_TIMEOUT = 30

# Cap TorBox per-hash fan-out so a large Torrentio result set cannot
# produce a ``N * _CACHE_PROBE_TIMEOUT`` wall-clock stall holding the
# status-server worker thread.  Callers that want more coverage should
# pre-rank by quality/seeders and pass the top-K list.
_TORBOX_MAX_PROBES = 25

# Emit the "RD cache probe is a no-op" warning once per process so users
# with RD + QUALITY_COMPROMISE_ONLY_CACHED=true understand why compromise
# never fires.  A module-level flag avoids log-spam across many searches.
_rd_cache_warning_emitted = False
_ad_cache_warning_emitted = False


def check_debrid_cache(info_hashes, service=None, api_key=None, _stats=None):
    """Check debrid-cache availability for a batch of info hashes.

    Args:
        info_hashes: Iterable of 40-char hex hashes.  Invalid / non-string
            entries are dropped; duplicates are collapsed preserving
            first-seen order.
        service: Optional provider override (``'realdebrid'``,
            ``'alldebrid'``, or ``'torbox'``).  Defaults to the
            auto-detected service via ``_get_debrid_service()``.
        api_key: Optional API key override.  Defaults to the auto-detected
            key alongside the service.
        _stats: Optional dict side-channel.  The TB probe sets
            ``_stats['tb_not_probed'] = True`` when it returned unknowns
            WITHOUT actually asking TorBox (throttle backstop, auth
            circuit breaker, HTTP failure).  Callers that treat all-None
            as "confirmed uncached" evidence (the wanted-recovery
            give-up ledger) MUST check this flag — the throttles
            themselves are load-bearing and never bypassed.

    Returns:
        Mapping of hash -> True / False / None.  ``True`` = provider
        confirms the release is cached (instant debrid download).
        ``False`` = provider confirms uncached.  ``None`` = unknown
        (timeout, API failure, no service configured, or the provider
        does not expose a cache-query endpoint).  Per the plan's I4
        contract, callers under ``QUALITY_COMPROMISE_ONLY_CACHED`` treat
        ``None`` as "not cached" (safe) and under aggressive mode treat
        it as "assume cached".

    Provider notes:
      - **Real-Debrid** deprecated ``/torrents/instantAvailability`` in
        Nov 2024.  Stub returns ``{hash: None}``; no network call.
      - **AllDebrid** discontinued ``/v4/magnet/instant`` (404 ``DISCONTINUED``
        as of May 2026, verified against the live API + the public
        docs at https://docs.alldebrid.com).  No replacement endpoint
        exists — cache state is only knowable post-upload via the
        ``ready`` flag on ``/v4.1/magnet/upload``, which is a
        state-changing operation and therefore unsuitable for a
        read-only pre-add probe.  Stub returns ``{hash: None}``;
        no network call.
      - **TorBox** ``/api/torrents/checkcached`` is the only provider
        endpoint still exposing a working pre-add cache probe.

    URL redaction: every HTTP URL logged by this function is passed
    through ``_safe_log_url`` so API keys in query strings never leak
    into the Zurgarr logs.
    """
    hashes = []
    seen = set()
    for h in info_hashes or ():
        if not isinstance(h, str):
            continue
        h = h.strip().lower()
        if not _HASH_RE.match(h) or h in seen:
            continue
        seen.add(h)
        hashes.append(h)
    if not hashes:
        return {}

    if service is None:
        service, api_key = _get_debrid_service()
    if not service or not api_key:
        return {h: None for h in hashes}

    try:
        if service == 'realdebrid':
            return _check_cache_rd(hashes, api_key)
        if service == 'alldebrid':
            return _check_cache_ad(hashes, api_key)
        if service == 'torbox':
            return _check_cache_tb(hashes, api_key, _stats=_stats)
    except (urllib.error.URLError, urllib.error.HTTPError,
            json.JSONDecodeError, OSError, ValueError) as e:
        logger.warning(f"[search] Cache probe failed for {service}: {type(e).__name__}")
    return {h: None for h in hashes}


def _check_cache_rd(hashes, api_key):
    """Real-Debrid cache probe stub.

    ``/torrents/instantAvailability`` was deprecated by RD in Nov 2024
    and no replacement exists — there is no pre-add way to know if a
    hash is cached.  We return ``{hash: None}`` uniformly so the
    compromise engine treats RD responses as "unknown"; users who want
    aggressive escalation can set ``QUALITY_COMPROMISE_ONLY_CACHED=false``.
    A one-time ``warning`` surfaces so users with RD + only-cached
    mode understand why compromise never fires.
    """
    global _rd_cache_warning_emitted
    if not _rd_cache_warning_emitted:
        logger.warning(
            "[search] Real-Debrid cache probes are a no-op — RD deprecated "
            "instantAvailability in Nov 2024.  Cache-gated features "
            "(QUALITY_COMPROMISE_ONLY_CACHED, cached_first sort) will treat "
            "all RD releases as 'unknown' and refuse escalation; set "
            "QUALITY_COMPROMISE_ONLY_CACHED=false to opt into aggressive "
            "escalation without cache verification"
        )
        _rd_cache_warning_emitted = True
    return {h: None for h in hashes}


def _check_cache_ad(hashes, api_key):
    """AllDebrid cache probe stub.

    ``/v4/magnet/instant`` was discontinued by AD some time before
    May 2026 (verified live: every call to v4 and v4.1 returns
    ``{"status":"error","error":{"code":"DISCONTINUED",...}}``).  No
    replacement endpoint exists — AD's only remaining cache signal is
    the ``ready`` boolean on a successful ``/v4.1/magnet/upload``
    response, which is a state-changing operation and therefore
    unsuitable for a read-only pre-add probe.  We return
    ``{hash: None}`` uniformly without hitting the network and emit a
    single process-lifetime warning so users with AD +
    ``QUALITY_COMPROMISE_ONLY_CACHED=true`` understand why compromise
    never fires.
    """
    global _ad_cache_warning_emitted
    if not _ad_cache_warning_emitted:
        logger.warning(
            "[search] AllDebrid cache probes are a no-op — AD discontinued "
            "/v4/magnet/instant (no replacement endpoint).  Cache-gated "
            "features (QUALITY_COMPROMISE_ONLY_CACHED, cached_first sort) "
            "will treat all AD releases as 'unknown' and refuse escalation; "
            "set QUALITY_COMPROMISE_ONLY_CACHED=false to opt into aggressive "
            "escalation without cache verification"
        )
        _ad_cache_warning_emitted = True
    return {h: None for h in hashes}


# TB probe throttling state (2026-08-16 abuse-warning fixes).  All three
# mechanisms live behind one lock: the TTL verdict cache stops periodic
# passes from re-probing the same backlog hashes every cycle.
_TB_VERDICT_TTL = 900  # seconds a True/False verdict stays servable
_TB_VERDICT_CACHE_MAX = 5000  # entries; oldest evicted past the cap
_tb_verdict_cache = {}  # {hash: (monotonic_ts, True/False)}, insertion-ordered
# Auth circuit breaker: a 401/403 means the key is dead or rotated —
# retrying is pure abuse-signal.  All TB probes halt until the cooldown
# expires (a fixed key then recovers without a restart).
_TB_AUTH_COOLDOWN = 1800
_tb_auth_block_until = 0.0
# Rate-limit backstop: a hard cap on batch requests per sliding minute.
# Even a misbehaving caller loop upstream cannot push TB past
# _TB_PROBE_MAX_PER_MIN req/min (the abuse flag was earned at ~175/min).
_TB_PROBE_MAX_PER_MIN = 10
_tb_probe_call_times = collections.deque()
_tb_probe_state_lock = threading.Lock()


def _reset_tb_probe_state():
    """Clear all TB probe throttling state (test isolation hook)."""
    global _tb_auth_block_until
    with _tb_probe_state_lock:
        _tb_verdict_cache.clear()
        _tb_auth_block_until = 0.0
        _tb_probe_call_times.clear()


def _says_rate_limited(text):
    """TorBox reports some rate limits in a 200/4xx body rather than a 429
    (same test as the blackhole add path's ``_is_rate_limit_response``)."""
    text = (text or '').lower()
    return 'rate limit' in text or 'rate_limit' in text


def _check_cache_tb(hashes, api_key, _stats=None):
    """TorBox batched cache probe via ``/api/torrents/checkcached``.

    All hashes go out as ONE comma-joined request (``format=object``) —
    the endpoint accepts multiple hashes per call, so per-hash fan-out
    is pure request-volume waste (the live per-hash loop sustained
    ~175 req/min and earned a TorBox abuse warning + key rotation on
    2026-08-16).  The batch is capped at ``_TORBOX_MAX_PROBES``; hashes
    beyond the cap stay as ``None`` (unknown) — callers rank candidates
    before probing so the top few always get probed.

    ``_stats``: when the function returns unknowns WITHOUT the request
    having produced verdicts (auth breaker, per-minute backstop, HTTP
    failure, malformed response) it sets ``_stats['tb_not_probed']``
    so callers can tell "confirmed nothing cached" apart from "never
    asked" — see ``check_debrid_cache``.
    """
    global _tb_auth_block_until

    def _flag_not_probed(transient=False):
        # transient: asking again later may get verdicts (throttle,
        # 5xx/408/429, network, garbled reply) — vs. a dead key or a
        # 4xx/"success": false that a retry won't change
        if _stats is not None:
            _stats['tb_not_probed'] = True
            if transient:
                _stats['tb_unavailable'] = True

    result = {h: None for h in hashes}
    now = time.monotonic()
    with _tb_probe_state_lock:
        for h in hashes:
            entry = _tb_verdict_cache.get(h)
            if entry is not None and now - entry[0] < _TB_VERDICT_TTL:
                result[h] = entry[1]
        if now < _tb_auth_block_until:
            # Only "not probed" if the breaker actually withheld
            # verdicts — a fully TTL-served result is complete data.
            if any(v is None for v in result.values()):
                _flag_not_probed()
            return result
    batch = [h for h in hashes if result[h] is None][:_TORBOX_MAX_PROBES]
    if not batch:
        return result
    # The rate slot is consumed on ATTEMPT, not success — an errored
    # request may still have reached TB (a 503 certainly did), and at
    # warning 1-of-3 over-throttling beats under-throttling.
    with _tb_probe_state_lock:
        now = time.monotonic()
        while _tb_probe_call_times and now - _tb_probe_call_times[0] > 60:
            _tb_probe_call_times.popleft()
        if len(_tb_probe_call_times) >= _TB_PROBE_MAX_PER_MIN:
            _flag_not_probed(transient=True)
            return result
        _tb_probe_call_times.append(now)
    headers = {
        'Authorization': f'Bearer {api_key}',
        'User-Agent': 'zurgarr/1.0',
    }
    url = ('https://api.torbox.app/v1/api/torrents/checkcached'
           f'?hash={",".join(batch)}&format=object')
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=_CACHE_PROBE_TIMEOUT) as resp:
            raw = resp.read(1 * 1024 * 1024)
            data = json.loads(raw.decode('utf-8')) if raw else None
    except (urllib.error.URLError, urllib.error.HTTPError, http.client.HTTPException,
            json.JSONDecodeError, OSError, ValueError) as e:
        rate_limited = False
        if isinstance(e, urllib.error.HTTPError):
            try:
                rate_limited = _says_rate_limited(e.read(4096).decode('utf-8', 'replace'))
            except Exception:
                pass
        if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
            with _tb_probe_state_lock:
                _tb_auth_block_until = time.monotonic() + _TB_AUTH_COOLDOWN
            logger.error(
                f"[search] TB checkcached returned HTTP {e.code} — API key "
                f"rejected (rotated/expired?); suspending ALL TorBox cache "
                f"probes for {_TB_AUTH_COOLDOWN // 60} min"
            )
        else:
            logger.warning(
                f"[search] TB batch cache probe ({len(batch)} hashes): "
                f"{type(e).__name__}"
            )
        _flag_not_probed(transient=rate_limited or not (
            isinstance(e, urllib.error.HTTPError)
            and e.code < 500 and e.code not in (408, 429)))
        return result
    if not isinstance(data, dict):   # empty/garbled body
        _flag_not_probed(transient=True)
        return result
    if not data.get('success'):
        _flag_not_probed(transient=_says_rate_limited(
            f"{data.get('error', '')} {data.get('detail', '')}"))
        return result
    payload = data.get('data')
    if not isinstance(payload, dict):
        _flag_not_probed()
        return result
    with _tb_probe_state_lock:
        for h in batch:
            result[h] = h in payload
            # re-insert at the tail so insertion order tracks recency
            _tb_verdict_cache.pop(h, None)
            _tb_verdict_cache[h] = (now, result[h])
        while len(_tb_verdict_cache) > _TB_VERDICT_CACHE_MAX:
            _tb_verdict_cache.pop(next(iter(_tb_verdict_cache)))
    return result


# ---------------------------------------------------------------------------
# Debrid account dedup — listing hashes already on the account
# ---------------------------------------------------------------------------

# Short TTL so repeated adds in the same UI session hit the API once, but
# the cache goes stale fast enough that an external deletion (via DMM, etc.)
# is picked up on the next attempt.
_EXISTING_HASHES_TTL = 30

# {service: (fetched_at, set_of_lowercase_hashes)}
_existing_hashes_cache = {}
_existing_hashes_lock = threading.Lock()

# In-flight ``(service, hash)`` tuples — a second concurrent add of the
# same hash has to see the first one in progress, otherwise two sibling
# "Add" clicks racing the dedup check can both pass the cached-set probe
# and both submit.  Kept under ``_existing_hashes_lock`` so the check and
# insert are one atomic step.
_inflight_adds = set()


def _existing_hashes(service, api_key, force_refresh=False):
    """Return the set of lowercase info-hashes currently on the debrid account.

    Returns ``None`` when the account cannot be queried (missing service/key,
    API error, unexpected response).  Callers distinguish ``None`` (unknown —
    do not claim "no duplicate") from ``set()`` (confirmed empty account).

    Cached for ``_EXISTING_HASHES_TTL`` seconds per service so a burst of
    "add" clicks issues one list call, not N.  ``remember_added_hash`` keeps
    the cache honest by injecting newly-added hashes without waiting for TTL
    expiry.
    """
    if not service or not api_key:
        return None

    now = time.time()
    with _existing_hashes_lock:
        cached = _existing_hashes_cache.get(service)
        if cached and not force_refresh and (now - cached[0]) < _EXISTING_HASHES_TTL:
            # Return a snapshot so a concurrent ``remember_added_hash`` on
            # the cached set can't mutate the view the caller is iterating.
            return set(cached[1])

    try:
        if service == 'realdebrid':
            hashes = _existing_hashes_rd(api_key)
        elif service == 'alldebrid':
            hashes = _existing_hashes_ad(api_key)
        elif service == 'torbox':
            hashes = _existing_hashes_tb(api_key)
        else:
            return None
    except (urllib.error.URLError, urllib.error.HTTPError,
            json.JSONDecodeError, OSError, ValueError,
            AttributeError, TypeError, KeyError) as e:
        # AttributeError / TypeError / KeyError cover the "API returned an
        # unexpected shape" case (e.g. a list where we expected a dict, or
        # a non-string hash field) without bubbling up into the hot path
        # of add_to_debrid / _process_file and crashing the request.
        logger.warning(f"[search] Dedup probe failed for {service}: {type(e).__name__}")
        return None

    if hashes is None:
        return None
    with _existing_hashes_lock:
        _existing_hashes_cache[service] = (now, hashes)
        snapshot = set(hashes)
    return snapshot


def remember_added_hash(service, info_hash):
    """Update the dedup cache after a successful add so back-to-back duplicates
    are caught without waiting for TTL refresh.  (``_existing_ids_cache`` isn't
    touched: a just-added hash is neither ready nor dead there, which reads
    as "not there" — the same answer it gives until the next listing.)"""
    if not service or not info_hash:
        return
    h = info_hash.strip().lower()
    if not _HASH_RE.match(h):
        return
    with _existing_hashes_lock:
        cached = _existing_hashes_cache.get(service)
        if cached:
            cached[1].add(h)


# (service, lowercase hash) of torrents found to hold no usable media file —
# in memory: a restart forgets them, and the blocklist (when on) remembers.
_rejected_hashes = {}


def remember_rejected_hash(service, info_hash, reason='no usable media files'):
    """Record that *info_hash* on *service* was rejected after an add — it
    held no usable media, or (*reason*) wasn't what a Wanted add was for —
    so ``add_to_debrid`` never adds it again."""
    if not service or not info_hash:
        return
    h = info_hash.strip().lower()
    if _HASH_RE.match(h):
        with _existing_hashes_lock:
            _rejected_hashes[(service, h)] = (time.time(), reason)


def was_rejected(service, info_hash):
    with _existing_hashes_lock:
        return (service, (info_hash or '').strip().lower()) in _rejected_hashes


def rejected_reason(service, info_hash):
    """Why *info_hash* on *service* was rejected, or None."""
    with _existing_hashes_lock:
        entry = _rejected_hashes.get((service, (info_hash or '').strip().lower()))
    if entry is None:
        return None
    return entry[1] if isinstance(entry, tuple) else 'no usable media files'


def invalidate_existing_hashes_cache(service=None):
    """Drop the dedup caches for one service (or all if None)."""
    with _existing_hashes_lock:
        if service is None:
            _existing_hashes_cache.clear()
            _existing_ids_cache.clear()
        else:
            _existing_hashes_cache.pop(service, None)
            _existing_ids_cache.pop(service, None)


def _coerce_hash(value):
    """Return a valid lowercase 40-char hex hash or None.

    Defensive against API responses that return non-string hash fields
    (int, null, nested dict) — ``(x or '').strip().lower()`` would raise
    AttributeError on those, so we type-check first.
    """
    if not isinstance(value, str):
        return None
    h = value.strip().lower()
    return h if _HASH_RE.match(h) else None


# RD list cap.  At 2501 torrents the API truncates silently and the dedup
# gate starts missing older hashes.  We emit a one-time warning when the
# response fills the window so users with heavy accounts at least see
# "dedup may be incomplete" instead of a silent-degradation failure mode.
_RD_LIST_LIMIT = 2500
_rd_list_truncation_warned = False


def _existing_hashes_rd(api_key):
    """RD: GET /torrents?limit=2500 → list of {id, hash, status, ...}."""
    global _rd_list_truncation_warned
    headers = {'Authorization': f'Bearer {api_key}'}
    data = _urllib_get(
        f'https://api.real-debrid.com/rest/1.0/torrents?limit={_RD_LIST_LIMIT}',
        headers=headers, timeout=_CACHE_PROBE_TIMEOUT,
    )
    if not isinstance(data, list):
        return None
    out = set()
    for entry in data:
        if not isinstance(entry, dict):
            continue
        h = _coerce_hash(entry.get('hash'))
        if h:
            out.add(h)
    if len(data) >= _RD_LIST_LIMIT and not _rd_list_truncation_warned:
        logger.warning(
            f"[search] RD returned {len(data)} torrents (limit {_RD_LIST_LIMIT}) — "
            "dedup may miss older entries.  See SEARCH_DEDUP_ENABLED docs."
        )
        _rd_list_truncation_warned = True
    return out


def _existing_hashes_ad(api_key):
    """AD: GET /v4/magnet/status → {data: {magnets: [{hash, ...}]}}."""
    qs = urllib.parse.urlencode({'agent': 'zurgarr', 'apikey': api_key})
    data = _urllib_get(
        f'https://api.alldebrid.com/v4/magnet/status?{qs}',
        timeout=_CACHE_PROBE_TIMEOUT,
    )
    if not isinstance(data, dict) or data.get('status') != 'success':
        return None
    inner = data.get('data') if isinstance(data.get('data'), dict) else {}
    magnets = inner.get('magnets') if isinstance(inner.get('magnets'), list) else []
    out = set()
    for entry in magnets:
        if not isinstance(entry, dict):
            continue
        h = _coerce_hash(entry.get('hash'))
        if h:
            out.add(h)
    return out


def _existing_hashes_tb(api_key):
    """TB: GET /v1/api/torrents/mylist (paged) → {data: [{hash, ...}]}."""
    payload = _tb_mylist_rows(api_key, _CACHE_PROBE_TIMEOUT)
    if payload is None:
        return None
    out = set()
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        h = _coerce_hash(entry.get('hash'))
        if h:
            out.add(h)
    return out


# TorBox's mylist returns at most this many torrents per call; larger
# accounts must be paged with offset/limit (prod: 1514 torrents, and the
# unpaged call silently showed the library only 1000 of them).  Keep in
# sync with debrid_client.TB_LIST_PAGE / TB_LIST_OVERLAP.
_TB_MYLIST_PAGE = 1000
# Consecutive pages overlap by this many rows: a delete between two calls
# shifts the list forward, and the overlap still catches the entries that
# slide back across the page boundary.
_TB_MYLIST_OVERLAP = 50
# Safety stop: no account needs this many pages.
_TB_MYLIST_MAX_PAGES = 20


def _tb_mylist_rows(api_key, timeout):
    """Every torrent row of the TorBox account (``/torrents/mylist``, paged
    and deduped by id), or ``None`` when the listing can't be trusted — a
    failed or malformed page, an API that ignores ``offset`` (a full page
    of rows already seen), or more than ``_TB_MYLIST_MAX_PAGES`` pages.

    Paging stops on a page with nothing new, never on a merely short page:
    a server-side cap below ``_TB_MYLIST_PAGE`` would otherwise end the
    listing early and pass part of the account off as all of it.
    ``timeout`` applies per page.
    """
    headers = {'Authorization': f'Bearer {api_key}'}
    out, seen = [], set()
    offset = 0
    for _ in range(_TB_MYLIST_MAX_PAGES):
        # bypass_cache=true: TorBox caches mylist server-side, so without
        # this a scan can promote a STALE page as the authoritative TB
        # baseline and drop since-added titles to "Wanted".  Mirrors
        # debrid_client.list_torrents.
        data = _urllib_get(
            'https://api.torbox.app/v1/api/torrents/mylist?bypass_cache=true'
            f'&offset={offset}&limit={_TB_MYLIST_PAGE}',
            headers=headers, timeout=timeout,
        )
        if (not isinstance(data, dict) or not data.get('success')
                or not isinstance(data.get('data'), list)):
            return None
        rows = data['data']
        new = 0  # rows with an id not seen before — progress through the list
        for entry in rows:
            tid = entry.get('id') if isinstance(entry, dict) else None
            if tid is not None:
                if tid in seen:
                    continue
                seen.add(tid)
                new += 1
            out.append(entry)
        if not new:
            if offset and len(rows) > _TB_MYLIST_OVERLAP:
                logger.warning("[search] TB mylist returned an already-seen page "
                               "(offset ignored?); treating the listing as incomplete")
                return None
            return out
        offset += len(rows) - _TB_MYLIST_OVERLAP if len(rows) > _TB_MYLIST_OVERLAP else len(rows)
    logger.warning(f"[search] TB mylist still returning rows after {_TB_MYLIST_MAX_PAGES} "
                   f"pages; treating the listing as incomplete")
    return None


# States in which an existing torrent is usable as-is (its files are
# there).  A copy in any other state — TorBox "expired", RD "magnet_error",
# an AD error — is never handed to the blackhole monitor.
_READY_STATES = {
    'torbox': ('download_state', {'cached', 'completed', 'uploading'}),
    'realdebrid': ('status', {'downloaded'}),
    'alldebrid': ('status', {'Ready'}),
}
# States in which an existing torrent is definitely dead — the only ones
# that let the blackhole report a re-dropped grab failed.  Anything else
# that isn't ready (downloading, queued, waiting for file selection) may be
# a download zurgarr is in the middle of, so it is never treated as dead.
# RD mirrors blackhole.RD_TERMINAL_ERRORS.  AllDebrid's status text is
# free-form, so AD goes by its numeric statusCode: 0-3 in progress, 4 ready,
# 5 and up an error (upload failed, not downloaded in 20 min, no peer...).
_DEAD_STATES = {
    # "reported missing": TorBox lost the files (finished, no longer present,
    # gone from the mount) — as dead as "expired".
    'torbox': {'expired', 'reported missing', 'error', 'failed'},
    'realdebrid': {'magnet_error', 'error', 'virus', 'dead'},
    'alldebrid': set(),
}
_AD_FIRST_ERROR_CODE = 5
# {service: (fetched_at, api_key, {hash: id}, {hash whose copies are all dead})}
_existing_ids_cache = {}


def _existing_ids_rows(service, api_key):
    """Raw torrent rows for *service*, or None when they can't be listed."""
    if service == 'torbox':
        return _tb_mylist_rows(api_key, _MYLIST_TIMEOUT)
    if service == 'realdebrid':
        rows = _urllib_get(
            f'https://api.real-debrid.com/rest/1.0/torrents?limit={_RD_LIST_LIMIT}',
            headers={'Authorization': f'Bearer {api_key}'}, timeout=_CACHE_PROBE_TIMEOUT,
        )
        return rows if isinstance(rows, list) else None
    if service == 'alldebrid':
        qs = urllib.parse.urlencode({'agent': 'zurgarr', 'apikey': api_key})
        data = _urllib_get(f'https://api.alldebrid.com/v4/magnet/status?{qs}',
                           timeout=_CACHE_PROBE_TIMEOUT)
        if not isinstance(data, dict) or data.get('status') != 'success':
            return None
        inner = data.get('data') if isinstance(data.get('data'), dict) else {}
        rows = inner.get('magnets')
        return rows if isinstance(rows, list) else None
    return None


def _existing_ids_state(service, api_key):
    """``(ids, unusable)`` for the *service* account: usable copies by hash
    and hashes whose every copy is dead (``_DEAD_STATES``), cached for
    ``_EXISTING_HASHES_TTL``; None when the account can't be listed."""
    now = time.time()
    with _existing_hashes_lock:
        cached = _existing_ids_cache.get(service)
    if cached and cached[1] == api_key and (now - cached[0]) < _EXISTING_HASHES_TTL:
        ids, unusable = cached[2], cached[3]
    else:
        try:
            rows = _existing_ids_rows(service, api_key)
        except (urllib.error.URLError, OSError, ValueError, AttributeError, TypeError) as e:
            logger.warning(f"[search] Existing-torrent lookup failed for {service}: "
                           f"{type(e).__name__}")
            return None
        if rows is None:
            return None
        field, ready = _READY_STATES[service]
        dead_states = _DEAD_STATES[service]
        ids, dead, alive = {}, set(), set()
        for entry in rows:
            if not isinstance(entry, dict):
                continue
            h = _coerce_hash(entry.get('hash'))
            if not h:
                continue
            state = entry.get(field)
            tid = entry.get('id')
            if state in ready and tid not in (None, '') and h not in ids:
                ids[h] = str(tid)
            code = entry.get('statusCode') if service == 'alldebrid' else None
            if state in dead_states or (isinstance(code, int) and not isinstance(code, bool)
                                        and code >= _AD_FIRST_ERROR_CODE):
                dead.add(h)
            else:
                alive.add(h)
        unusable = dead - alive - set(ids)
        with _existing_hashes_lock:
            _existing_ids_cache[service] = (now, api_key, ids, unusable)
            # Same account listing as _existing_hashes: prime its cache so a
            # caller asking both (_delivered_hashes) lists the account once.
            hashes_cached = _existing_hashes_cache.get(service)
            if not hashes_cached or (now - hashes_cached[0]) >= _EXISTING_HASHES_TTL:
                _existing_hashes_cache[service] = (now, dead | alive | set(ids))
    return ids, unusable


def dead_only_hashes(service, api_key):
    """Hashes in the *service* account whose every copy is dead (TorBox
    expired / reported missing, RD magnet_error...): listed, but nothing to
    play.  Empty when the account can't be listed or the service has no
    known states (callers then keep their old, listing-only view)."""
    if not api_key or service not in _READY_STATES:
        return set()
    state = _existing_ids_state(service, api_key)
    return set(state[1]) if state else set()


def find_existing_torrent_id(service, api_key, info_hash):
    """Id of a usable copy of the torrent with *info_hash* already in the
    *service* account; ``False`` when the account was listed and every copy
    is dead (``_DEAD_STATES``: expired, reported missing, errored); ``None``
    when it isn't there, is still in progress, or can't be listed.  Used by
    the blackhole to hand a re-dropped duplicate to its normal monitor
    instead of discarding the arr's grab (and, on ``False``, to report the
    grab failed).

    The account listing is cached for ``_EXISTING_HASHES_TTL``
    (``_existing_ids_state``) so a burst of duplicate drops lists it once,
    not once per drop.
    """
    want = _coerce_hash(info_hash)
    if not want or not api_key or service not in _READY_STATES:
        return None
    state = _existing_ids_state(service, api_key)
    if state is None:
        return None
    ids, unusable = state
    if want in ids:
        return ids[want]
    return False if want in unusable else None


def list_torbox_torrents(api_key, timeout=_MYLIST_TIMEOUT):
    """TB: GET /v1/api/torrents/mylist → full per-torrent listing.

    Lists the whole account (``_tb_mylist_rows``) so the library scanner
    can enumerate TorBox content without walking the throttled FUSE mount
    (the source of the rclone 429 storms).  Each returned dict carries the
    release-folder ``name`` (matches the rclone mount folder) and a ``files``
    list whose ``name`` is the full relative path *including* that folder,
    plus TorBox's ``download_finished`` / ``download_present`` flags when
    the row has them.

    Returns a ``list[dict]`` on success or ``None`` when the listing can't be
    trusted (any failed page included), so the caller can distinguish "TB
    has zero torrents" (``[]``) from "couldn't list TB" (``None``) and fall
    back to its last-good baseline rather than take part of the account
    for all of it.
    """
    payload = _tb_mylist_rows(api_key, timeout)
    if payload is None:
        return None
    out = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        name = entry.get('name')
        if not isinstance(name, str) or not name:
            continue
        files = []
        raw_files = entry.get('files')
        if isinstance(raw_files, list):
            for f in raw_files:
                if not isinstance(f, dict):
                    continue
                fname = f.get('name')
                if not isinstance(fname, str) or not fname:
                    continue
                size = f.get('size')
                if not isinstance(size, int) or size < 0:
                    size = 0
                short = f.get('short_name')
                files.append({
                    'name': fname,
                    'short_name': short if isinstance(short, str) else os.path.basename(fname),
                    'size': size,
                })
        row = {
            'name': name,
            'hash': _coerce_hash(entry.get('hash')),
            'id': entry.get('id'),
            'files': files,
            'created_at': entry.get('created_at'),
        }
        # TorBox keeps expired / "reported missing" torrents listed
        # (finished, no longer present) while its mount drops them; the
        # scanner needs both flags to leave those out.
        for flag in ('download_finished', 'download_present'):
            if isinstance(entry.get(flag), bool):
                row[flag] = entry[flag]
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# F9.3 — Search + filter
# ---------------------------------------------------------------------------

def search_torrents(imdb_id, media_type='movie', season=None, episode=None,
                    annotate_cache=False, sort_mode='quality',
                    cache_service=None, title=None, year=None, strict=False,
                    strict_cache=False):
    """Search Torrentio (and Prowlarr, when configured) for torrents,
    sorted by quality then seeds.

    Args:
        imdb_id / media_type / season / episode: forwarded to
            ``search_torrentio`` (see that function for details).
        title / year: media title and year for the Prowlarr leg, whose
            aggregated endpoint is text-keyed, not imdb-keyed.  When
            ``title`` is provided AND Prowlarr is configured, its results
            are merged in (deduped by hash, Torrentio's copy wins).
            Callers that surface merged results to automation MUST
            title-verify them — see the utils.prowlarr module docstring.
        annotate_cache: When True, every result carries ``cached``
            (``True``/``False``/``None``) and ``cached_service`` fields
            populated by ``check_debrid_cache``.  Default False — the
            manual-search UI preserves its existing behaviour unless the
            caller opts in.
        sort_mode: ``'quality'`` (default) sorts by quality score then
            seeders.  ``'cached_first'`` sorts by
            (cached desc, quality desc, seeders desc) so a cached 1080p
            outranks an uncached 2160p — useful when the caller wants
            to grab something that will actually stream immediately.
            Implies ``annotate_cache=True``.
        cache_service: Which provider to probe for cache annotation.
            ``None`` (default) uses the RD-first auto-detected service —
            this MUST stay the default because the quality-compromise
            engine's grabs land on the primary provider, and a TB
            "cached" verdict says nothing about RD cache state.
            ``'auto_probe'`` prefers TorBox when a TB key is configured
            (the only provider with a working pre-add probe) — used by
            the manual-search UI, where ``cached_service`` labels the
            badge and the user picks the add target themselves.
        strict: raise SearchUnavailable when Torrentio doesn't answer
            (Prowlarr stays best-effort).
        strict_cache: raise SearchUnavailable when the cache annotation
            came back unknown because TorBox couldn't be asked *for now*
            (``tb_unavailable``: per-minute throttle, 5xx/408/429, network
            error) — for callers that can only use confirmed-cached
            results.  A dead key or other 4xx is an answer, not a retry;
            RD/AD unknowns are by design and never raise; the TB
            throttles are untouched.

    Returns list of dicts sorted per the chosen ``sort_mode``.
    Blocklisted hashes are filtered out.

    Provider note: Real-Debrid's cache-query endpoint was deprecated in
    Nov 2024 and AllDebrid discontinued ``/v4/magnet/instant`` in May 2026,
    so RD and AD annotations are always ``None`` and ``'cached_first'`` sort
    degrades to quality order for those users.  Only TorBox
    (``/api/torrents/checkcached``) still returns meaningful True/False.
    """
    results = search_torrentio(imdb_id, media_type, season, episode, strict=strict)

    # Prowlarr merge — lazy import because utils.prowlarr imports from
    # this module at load time (one-way at import, both ways at call).
    # An empty Torrentio list must NOT short-circuit this leg: titles
    # Torrentio doesn't carry are the acquisition gap Prowlarr exists
    # to close.  Never let a Prowlarr failure break Torrentio search.
    if title:
        try:
            from utils.prowlarr import is_prowlarr_configured, search_prowlarr
            if is_prowlarr_configured():
                seen = {r['info_hash'] for r in results}
                # season/episode scope the free-text query (SxxEyy tag)
                # so an episode-targeted search isn't drowned by releases
                # from every other season of the show.
                for r in search_prowlarr(title, year=year,
                                         media_type=media_type,
                                         season=season, episode=episode):
                    if r['info_hash'] not in seen:
                        seen.add(r['info_hash'])
                        results.append(r)
        except Exception:
            logger.warning("[search] Prowlarr merge failed — continuing "
                           "with Torrentio-only results", exc_info=True)

    if not results:
        return []

    # Filter blocklisted hashes
    try:
        from utils.blocklist import is_blocked
        results = [r for r in results if not is_blocked(r['info_hash'])]
    except ImportError:
        pass

    # Rank by quality BEFORE probing — TB caps the probe batch at
    # _TORBOX_MAX_PROBES, so the hash list must lead with the releases
    # the caller actually cares about, not raw Torrentio order.
    results.sort(key=lambda r: (
        r['quality']['score'],
        r['seeds'],
    ), reverse=True)

    # Cache annotation — requested explicitly, or implied by cached_first
    # sort.  A single batched probe per search keeps the UI snappy.  We
    # resolve the service once and pass it into ``check_debrid_cache``
    # so the annotation label (``cached_service``) is provably the same
    # as the service that produced the cache map — no double env-var
    # read, no chance of a mid-call key rotation causing divergence.
    want_cache = annotate_cache or sort_mode == 'cached_first'
    if want_cache:
        if cache_service == 'auto_probe':
            service, api_key = _cache_probe_service()
        else:
            service, api_key = _get_debrid_service()
        # Fair probe selection: the TB probe caps its batch at
        # _TORBOX_MAX_PROBES taken in list order, and a flat
        # quality-ranked order would let a wall of high-score
        # (often 0-seed) Prowlarr rows starve Torrentio's candidates —
        # the ones most likely to actually be cached — out of the
        # window.  Interleave the two sources, Torrentio first; the
        # displayed result order stays quality-ranked.
        tio = [r for r in results if r.get('origin') != 'prowlarr']
        prw = [r for r in results if r.get('origin') == 'prowlarr']
        probe_order = []
        for pair in itertools.zip_longest(tio, prw):
            probe_order.extend(p for p in pair if p is not None)
        probe_stats = {}
        cache_map = check_debrid_cache(
            [r['info_hash'] for r in probe_order],
            service=service, api_key=api_key, _stats=probe_stats,
        )
        if strict_cache and probe_stats.get('tb_unavailable'):
            raise SearchUnavailable('TorBox cache check not answered')
        for r in results:
            r['cached'] = cache_map.get(r['info_hash'])
            r['cached_service'] = service

    if sort_mode == 'cached_first':
        # Normalise None to 0 so the sort can compare uniformly (Python
        # 3 refuses to order None against bool with <).  Unknown sorts
        # equal to uncached — we never promote an unverified release.
        results.sort(key=lambda r: (
            1 if r.get('cached') is True else 0,
            r['quality']['score'],
            r['seeds'],
        ), reverse=True)

    return results


# ---------------------------------------------------------------------------
# F9.3 — Add to debrid
# ---------------------------------------------------------------------------

def add_to_debrid(info_hash, title='', media_title=None, episode=None,
                  *, service=None, api_key=None, cause=None, source='search', expect=None):
    """Add a torrent to a debrid provider via magnet.

    Args:
        info_hash: 40-char hex info hash
        title: Release title for logging/history
        media_title: Canonical library title (e.g. "The Wayfinders") so the
            event surfaces in that show/movie's detail-page Activity panel,
            which exact-matches on title or media_title.
        episode: Optional "SxxEyy" string for episode-scoped adds.
        service: Explicit debrid service ('realdebrid'/'alldebrid'/'torbox').
            When omitted, the RD-first auto-detected service is used. Callers
            that must target a specific provider (e.g. the Wanted→TorBox
            recovery pass) pass this to bypass the RD-first default.
        api_key: Explicit API key for ``service``. When omitted but ``service``
            is given, the key is resolved from env/secrets for that service.
        cause: Override the success-event ``meta['cause']`` slug. Defaults to
            ``'debrid_add_via_search'`` for the interactive-search path.
        source: History event ``source`` field (default ``'search'``).
        expect: What a Wanted add is for (``blackhole.wrong_content``) — the
            TorBox mount watch rejects a delivery that clearly isn't it.
            None for the search page's Add (the user's own pick).

    Returns:
        {'success': bool, 'torrent_id': str, 'service': str, 'error': str,
         'duplicate': bool}; a failed TorBox create also carries
        ``transient`` (True when TorBox never answered).
    """
    if not info_hash or not _HASH_RE.match(info_hash):
        return {'success': False, 'torrent_id': '', 'service': '', 'error': 'Invalid info hash'}

    if service:
        if not api_key:
            api_key = _resolve_service_key(service)
    else:
        service, api_key = _get_debrid_service()
    if not service or not api_key:
        return {'success': False, 'torrent_id': '', 'service': service or '', 'error': 'No debrid service configured'}

    lowered = info_hash.lower()
    add_started = time.time()

    # A hash found to hold no video (a fake release, a disc rip) is never
    # added again, even with BLOCKLIST_AUTO_ADD off — otherwise every
    # Wanted cooldown would re-add and re-delete it.
    if was_rejected(service, lowered):
        why = rejected_reason(service, lowered) or 'no usable media files'
        logger.info(f"[search] Skipping add: {title or lowered[:16]} was rejected earlier "
                    f"({why})")
        return {'success': False, 'torrent_id': '', 'service': service,
                'error': f'Rejected earlier: {why}'}

    # Dedup — skip hashes already on the account.  Default ON because adding
    # the same magnet twice just creates a second torrent entry pointing at
    # the same hash and leaves the user to clean it up in DMM.
    # True only once the account list confirmed this hash wasn't there: the
    # TorBox mount watch may then delete the add if it turns out to hold no
    # video (a fake release); anything unconfirmed is never deleted.
    confirmed_new = False
    if str(os.environ.get('SEARCH_DEDUP_ENABLED', 'true')).lower() == 'true':
        existing = _existing_hashes(service, api_key)
        confirmed_new = existing is not None and lowered not in existing
        if existing is not None and lowered in existing:
            if lowered in dead_only_hashes(service, api_key):
                # The account lists it but the provider expired it (or
                # reported it missing): nothing plays, so it isn't a
                # duplicate to stand behind — and re-adding a hash the
                # account still lists is untested, so don't.
                logger.info(f"[search] Skipping add: {title or lowered[:16]} is only "
                            f"an expired copy in the {service} account")
                return {'success': False, 'torrent_id': '', 'service': service,
                        'error': 'Only an expired copy is in the debrid account',
                        'dead_copy': True}
            logger.info(f"[search] Skipping add: {title or lowered[:16]} already in {service} account")
            return {'success': False, 'torrent_id': '', 'service': service,
                    'error': 'Already in debrid account', 'duplicate': True}

    # In-flight gate — another thread is mid-add for this same hash.  The
    # account-list probe above can miss this case because the sibling add
    # hasn't reached ``addMagnet`` yet (race between
    # ``_existing_hashes`` → ``add_to_debrid`` on both threads).
    inflight_key = (service, lowered)
    with _existing_hashes_lock:
        if inflight_key in _inflight_adds:
            return {'success': False, 'torrent_id': '', 'service': service,
                    'error': 'Add already in progress', 'duplicate': True}
        _inflight_adds.add(inflight_key)

    try:
        # Require-cached — opt-in gate that refuses uncached torrents before
        # they land in the account as 0%/0-seed entries.  Only TorBox has a
        # working probe: RD (Nov 2024) and AD (May 2026) are stubs that
        # return None, so on RD/AD this blocks every add.  Only safe when
        # TorBox is the sole debrid.
        if str(os.environ.get('SEARCH_REQUIRE_CACHED', 'false')).lower() == 'true':
            cache_map = check_debrid_cache([lowered], service=service, api_key=api_key)
            cached = cache_map.get(lowered)
            if cached is not True:
                cache_label = 'uncached' if cached is False else 'cache status unknown'
                logger.info(f"[search] Skipping add: {title or lowered[:16]} {cache_label} on {service}")
                return {'success': False, 'torrent_id': '', 'service': service,
                        'error': f'Not cached on {service} ({cache_label})'}

        magnet = _hash_to_magnet(lowered)

        try:
            if service == 'realdebrid':
                result = _add_to_rd(magnet, api_key)
            elif service == 'alldebrid':
                result = _add_to_ad(magnet, api_key)
            elif service == 'torbox':
                result = _add_to_tb(magnet, api_key)
            else:
                result = {'success': False, 'torrent_id': '', 'error': f'Unknown service: {service}'}
        except Exception as e:
            logger.error(f"[search] Add to {service} failed: {type(e).__name__}")
            result = {'success': False, 'torrent_id': '', 'error': f'Service error: {type(e).__name__}'}

        result['service'] = service
        if result.get('success'):
            remember_added_hash(service, lowered)
    finally:
        with _existing_hashes_lock:
            _inflight_adds.discard(inflight_key)

    # TorBox lists a new torrent minutes after the add and the mount only
    # re-reads every couple of hours: watch it so the library scan links it
    # (and Plex gets it) as soon as it shows.  Best-effort.
    if service == 'torbox' and result.get('success') and result.get('torrent_id'):
        try:
            from utils.blackhole import watch_torbox_add
            watch_torbox_add(result['torrent_id'], title or media_title or '',
                             expect=expect,
                             preexisting=not confirmed_new, added_at=add_started)
        except Exception as e:
            logger.debug(f"[search] mount watch for {title or lowered[:16]} not started: {e}")

    # Scrub well-known credential patterns from the provider error string
    # IN PLACE, so every downstream consumer gets the sanitized version:
    # history.jsonl, the notification body, AND the HTTP response returned
    # to the browser by /api/search/add — debrid clients have been seen to
    # echo the request URL (with apikey querystring) in failure messages.
    import re as _re

    def _redact(s):
        if not s:
            return s
        s = _re.sub(r'(apikey|api_key|token|key|bearer)=[^&\s]+',
                    r'\1=***', str(s), flags=_re.IGNORECASE)
        s = _re.sub(r'(Authorization:\s*Bearer\s+)\S+', r'\1***', s,
                    flags=_re.IGNORECASE)
        return s

    result['error'] = _redact(result.get('error', ''))

    try:
        from utils import history as _hist
        if result['success']:
            _hist.log_event(
                'debrid_add',
                title or info_hash[:16],
                episode=episode,
                detail=f'Added to {service} via {source}',
                source=source,
                media_title=media_title,
                meta={'cause': cause or 'debrid_add_via_search',
                      'info_hash': info_hash,
                      'service': service,
                      'torrent_id': result.get('torrent_id', '')},
            )
        else:
            err = result.get('error', '')
            _hist.log_event(
                'debrid_add_failed',
                title or info_hash[:16],
                episode=episode,
                detail=f'Failed to add to {service}: {err}',
                source=source,
                media_title=media_title,
                meta={'cause': 'debrid_add_failed',
                      'info_hash': info_hash,
                      'service': service,
                      'error': err},
            )
    except Exception:
        pass

    # Emit notification
    try:
        from utils.notifications import notify
        _via = 'interactive search' if source == 'search' else source
        if result['success']:
            notify('debrid_add_success',
                   f'Added to {service}',
                   f'{title or info_hash[:16]} added via {_via}')
        else:
            notify('debrid_add_failed',
                   f'Failed to add to {service}',
                   f'{title or info_hash[:16]}: {result.get("error", "")}',
                   level='warning')
    except Exception:
        pass

    return result


def _add_to_rd(magnet, api_key):
    """Add magnet to Real-Debrid and select all files."""
    headers = {'Authorization': f'Bearer {api_key}'}

    # Step 1: Add magnet
    resp = _urllib_post(
        'https://api.real-debrid.com/rest/1.0/torrents/addMagnet',
        data={'magnet': magnet},
        headers=headers,
        timeout=_ADD_TIMEOUT,
    )
    if not resp:
        return {'success': False, 'torrent_id': '', 'error': 'Failed to add magnet to RD'}

    torrent_id = resp.get('id', '')
    if not torrent_id:
        return {'success': False, 'torrent_id': '', 'error': 'No torrent ID returned from RD'}

    # Step 2: Select all files
    sel = _urllib_post(
        f'https://api.real-debrid.com/rest/1.0/torrents/selectFiles/{torrent_id}',
        data={'files': 'all'},
        headers=headers,
        timeout=_ADD_TIMEOUT,
    )
    if sel is None:
        logger.warning(f"[search] RD selectFiles failed for torrent {torrent_id}")

    return {'success': True, 'torrent_id': str(torrent_id), 'error': ''}


def _add_to_ad(magnet, api_key):
    """Add magnet to AllDebrid."""
    qs = urllib.parse.urlencode({'agent': 'zurgarr', 'apikey': api_key})
    resp = _urllib_post(
        f'https://api.alldebrid.com/v4/magnet/upload?{qs}',
        data={'magnets[]': magnet},
        timeout=_ADD_TIMEOUT,
    )
    if not resp:
        return {'success': False, 'torrent_id': '', 'error': 'Failed to add magnet to AD'}

    status = resp.get('status', '')
    data = resp.get('data', {})
    magnets = data.get('magnets', [])
    if status == 'success' and magnets:
        mag_id = str(magnets[0].get('id', ''))
        return {'success': True, 'torrent_id': mag_id, 'error': ''}

    error = data.get('error', {}).get('message', 'Unknown error')
    return {'success': False, 'torrent_id': '', 'error': error}


def _add_to_tb(magnet, api_key):
    """Add magnet to TorBox."""
    headers = {'Authorization': f'Bearer {api_key}'}
    failure = {}
    resp = _urllib_post(
        'https://api.torbox.app/v1/api/torrents/createtorrent',
        data={'magnet': magnet},
        headers=headers,
        timeout=_ADD_TIMEOUT,
        _failure=failure,
    )
    if not resp:
        # transient: TorBox never answered — no verdict on the create (a
        # timed-out create may even have gone through)
        return {'success': False, 'torrent_id': '', 'error': 'Failed to add magnet to TorBox',
                'transient': bool(failure.get('transient'))}

    if resp.get('success'):
        torrent_id = str(resp.get('data', {}).get('torrent_id', ''))
        return {'success': True, 'torrent_id': torrent_id, 'error': ''}

    error = resp.get('detail', resp.get('error', 'Unknown error'))
    return {'success': False, 'torrent_id': '', 'error': error}
