"""Library scanner for debrid (rclone mount) and local media content.

Walks Zurg mount categories and local library directories to build a
unified item list, cross-referencing by title to detect content present
in both sources.
"""

import copy
import os
import re
import shutil
import threading
import unicodedata
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote as urllib_quote
from utils.env import completed_dir_from_env, env_or_default, secret_or_env
from utils.logger import get_logger
from utils.quality_parser import parse_quality

logger = get_logger()

try:
    from utils import history as _history
except ImportError:
    _history = None

try:
    from utils import blocklist as _blocklist
except ImportError:
    _blocklist = None

MEDIA_EXTENSIONS = {'.mkv', '.mp4', '.avi', '.mov', '.wmv', '.flv', '.ts', '.m4v', '.webm'}

# Wanted-recovery terminal give-up: after this many recovery passes where a
# title's top release is confirmed RD-filter-blocked AND TorBox-uncached in
# the SAME pass, stop probing it entirely (persisted in the attempt ledger as
# ``wantedblock:<imdb>``).  Without this a title doomed on both providers is
# re-probed on the 7-day RD-miss timer forever.  Read by the /api/stuck
# collector too, so it stays a single source of truth.
WANTED_FILTER_GIVEUP_STRIKES = 3
# Strikes count at most once per this many seconds: a turned-down grab can
# run Wanted recovery every 10 minutes, on TorBox verdicts cached for 15, and
# a give-up (which can decline the Seerr request) must rest on passes spread
# over time, as when recovery only ran hourly.
WANTED_GIVEUP_STRIKE_SPACING_S = 3600


def gap_fill_enabled():
    """Return ``True`` when the unconditional episode-completeness reconcile is
    enabled.  Single source of truth for the ``GAP_FILL_ENABLED`` env var so
    ``library.py`` and ``scheduled_tasks.py`` can't drift on parsing rules.
    Default ``true`` — opt-out, not opt-in.
    """
    return os.environ.get('GAP_FILL_ENABLED', 'true').strip().lower() == 'true'


def wanted_tb_recovery_enabled():
    """Return ``True`` when the Wanted→TorBox recovery pass is enabled.

    Default ``true`` — opt-out.  This pass proactively grabs cached TorBox
    copies of "Wanted" library ghosts (monitored, no file) that the arr's
    own indexer search never managed to grab.  The arr searches its
    Prowlarr/Torznab pool, a different population than the Torrentio feed
    zurgarr queries directly, so cached content can sit in Wanted forever.
    """
    return os.environ.get('WANTED_TB_RECOVERY_ENABLED', 'true').strip().lower() == 'true'


def wanted_tb_recovery_max_per_scan():
    """Per-scan cap on Wanted→TorBox recovery adds.  Default 2.

    Bounds TorBox create-API usage (60/hr limit) — but the binding
    constraint in practice is TB Essential's abuse system, which arms a
    ~24h account cooldown on create-volume *bursts* (observed live: a
    5-creates-in-one-minute burst armed it minutes later, capping
    throughput at ~5/day).  A trickle of 2 per scan (~11 min apart) works
    the same backlog at up to ~250/day without presenting as a burst.
    Non-integer/<=0 values fall back to the default rather than disabling
    the pass silently.
    """
    raw = os.environ.get('WANTED_TB_RECOVERY_MAX_PER_SCAN', '2')
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return 2
    return n if n > 0 else 2


def wanted_recovery_possible():
    """True when a Wanted recovery pass could add anything: a leg is on with
    its debrid key, and Torrentio or Prowlarr is configured to search."""
    if not (os.environ.get('TORRENTIO_URL')):
        try:
            from utils.prowlarr import is_prowlarr_configured
            if not is_prowlarr_configured():
                return False
        except Exception:
            return False
    from base import load_secret_or_env
    return bool((wanted_tb_recovery_enabled() and load_secret_or_env('torbox_api_key'))
                or (wanted_rd_recovery_enabled() and load_secret_or_env('rd_api_key')))


def wanted_rd_recovery_enabled():
    """Return ``True`` when the RD leg of Wanted recovery is enabled.

    Default ``true`` — opt-out.  RD's cache-query endpoint is dead
    (deprecated Nov 2024), so the RD leg probes by adding: magnet add →
    instantly ready means cached (keep it), anything else means uncached
    (delete the probe add and fall back to the TorBox trickle).  RD has
    no create-volume cooldown, so whenever RD has the content cached this
    leg drains the Wanted backlog far faster than the TB trickle.
    """
    return os.environ.get('WANTED_RD_RECOVERY_ENABLED', 'true').strip().lower() == 'true'


def wanted_rd_recovery_max_per_scan():
    """Per-scan cap on RD probe-adds.  Default 4.

    Counts ATTEMPTS (adds), not successes — the add itself is the
    expensive unit here (addMagnet + selectFiles + status polls + a
    delete on miss).  RD has no create-volume abuse cooldown, so this
    can safely sit higher than the TorBox trickle cap; the binding
    constraint is the pass's own time budget (each uncached attempt
    burns up to ``_WANTED_RD_READY_TIMEOUT`` seconds of polling).
    Non-integer/<=0 values fall back to the default rather than
    disabling the leg silently.
    """
    raw = os.environ.get('WANTED_RD_RECOVERY_MAX_PER_SCAN', '4')
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return 4
    return n if n > 0 else 4


def wanted_season_recovery_enabled():
    """Return ``True`` when Wanted recovery may also probe season packs for
    partially-present shows (not just fully-absent ghosts).

    Default ``true`` — opt-out.  Rides the TB leg only (shares its budget
    and requires ``WANTED_TB_RECOVERY_ENABLED``); a single cached
    season-pack add fills every gap in that season via the symlink phase,
    which is how scattered per-episode holes the arr's indexers never
    close actually drain.
    """
    return os.environ.get('WANTED_SEASON_RECOVERY_ENABLED', 'true').strip().lower() == 'true'


def wanted_deprioritize_unplayed_enabled():
    """Return ``True`` when Tautulli watch-correlation ordering is enabled.

    Default ``true`` — inert until Tautulli is configured. When active,
    wanted-recovery targets whose title has never been played (per
    Tautulli history) sort to the back of the queue, so the per-scan
    TB/RD budgets flow to content people actually watch. Ordering only:
    nothing is skipped and no budget rules change.
    """
    return os.environ.get('WANTED_DEPRIORITIZE_UNPLAYED', 'true').strip().lower() == 'true'


def _wanted_target_played(target, played):
    """Whether a wanted-recovery target's title has recorded plays.

    Movies match on normalized title with ±1-year tolerance against the
    play-history years (a yearless history entry matches on title alone —
    so does a yearless wanted item). Shows and season targets match on
    the show title. ``played`` is the dict from
    ``utils.tautulli.played_titles``.
    """
    from utils.tautulli import normalize
    media_type, item, _season, _episode = target
    title = normalize(item.get('title'))
    if not title:
        return False
    if media_type == 'movie':
        years = played.get('movies', {}).get(title)
        if years is None:
            return False
        if not years:
            return True
        item_year = item.get('year')
        if not isinstance(item_year, int):
            return True
        return any(abs(item_year - y) <= 1 for y in years)
    return title in played.get('shows', set())


# Plan 41 phase B.2 — NFS attribute-cache delay between symlink creation
# and arr rescan trigger.  See ``_create_debrid_symlinks`` for the
# narrative.  Lifted to a module-level helper so it can be unit-tested
# in isolation without exercising the entire scanner pipeline.
_NFS_RESCAN_DELAY_MAX = 300


def _resolve_nfs_rescan_delay():
    """Return the configured rescan delay in seconds, clamped to ``[0, 300]``.

    Empty/unset env yields 0.  Non-integer values yield 0 (best-effort —
    a typo shouldn't crash the scanner; it just disables the mitigation).
    Values >300 are clamped — a 5-minute ceiling caps user mistakes
    without ever blocking the scan loop indefinitely.  Negative values
    are clamped to 0.
    """
    raw = os.environ.get('LIBRARY_RESCAN_NFS_DELAY', '0') or '0'
    try:
        delay = int(raw)
    except (TypeError, ValueError):
        return 0
    return max(0, min(delay, _NFS_RESCAN_DELAY_MAX))


def _maybe_refresh_plex(symlinked_shows, symlinked_movies):
    """Ask Plex to rescan the sections that just received scanner-symlinked
    content.

    Content the scanner symlinks in is discovered by an arr *rescan* (not an
    import), so the arr's own "update Plex library" connection never fires; and
    Zurg's ``on_library_update`` hook only covers RealDebrid, not TorBox.  This
    is the only trigger that refreshes Plex for scanner/TorBox-delivered titles.

    Gated by ``PLEX_REFRESH`` (same switch as Zurg's RD hook) and only fires for
    the media types that actually got new symlinks.  Best-effort: never raises
    into the scan loop.
    """
    if str(os.environ.get('PLEX_REFRESH', '')).lower() != 'true':
        return
    if not symlinked_shows and not symlinked_movies:
        return
    # Independent per-media-type calls so a failure refreshing show sections
    # can't skip the movie refresh (mirrors the Sonarr/Radarr rescan parity
    # this method already keeps).
    if symlinked_shows:
        try:
            from utils.plex_refresh import refresh_plex_sections
            refresh_plex_sections('show')
        except Exception as e:
            logger.warning(f"[library] Plex show-section refresh failed: {e}")
    if symlinked_movies:
        try:
            from utils.plex_refresh import refresh_plex_sections
            refresh_plex_sections('movie')
        except Exception as e:
            logger.warning(f"[library] Plex movie-section refresh failed: {e}")


def _build_delivered_for_seerr(symlinked_shows, symlinked_movies, shows,
                               movies, sonarr_map, radarr_map, new_files,
                               upgrades, state_init, years=None,
                               sonarr_map_norm=None, radarr_map_norm=None):
    """Genuine new deliveries for the Seerr writeback, with tmdb identity.

    Excludes state-init bootstrap replays (not real deliveries) and
    quality upgrades (the request was already fulfilled). Movies always
    qualify; shows qualify only once the scanner knows the show is now
    complete — pre-scan ``missing_episodes`` minus the media files this
    scan symlinked (season-pack extras could theoretically inflate the
    count, so this can mark a hair early, never chronically late).
    Unknown completeness (``missing_episodes`` is None — TMDB miss) is
    NEVER treated as complete.

    This feeds external writes, so ambiguity means skip, not guess:
    same-title collisions (remakes/reboots) are resolved by the
    symlink-time year (``years``, the scanner's ``_symlink_years`` map)
    or dropped, and titles with no resolvable tmdb id are dropped — the
    writeback matches Seerr requests by ``media.tmdbId`` and has nothing
    else to go on.
    """
    if state_init:
        return []
    years = years or {}
    sonarr_map_norm = sonarr_map_norm or {}
    radarr_map_norm = radarr_map_norm or {}

    # A movie and a show sharing a display title in one scan cross-
    # contaminate the shared per-title bookkeeping (upgrade flags,
    # new-file counts are single dicts keyed by bare title) — neither
    # side's gates can be trusted, so such titles are skipped outright.
    cross_type = symlinked_shows & symlinked_movies

    def _resolve_item(title, items):
        """(item, ambiguous): the unique library item for a title. On a
        same-title collision, only an exact symlink-year match wins."""
        matches = [i for i in items if i.get('title') == title]
        if len(matches) <= 1:
            return (matches[0] if matches else None), False
        year = years.get(title)
        filtered = [i for i in matches if year and i.get('year') == year]
        return (filtered[0] if len(filtered) == 1 else None), True

    def _tmdb_for(title, arr_map, arr_map_norm, item, ambiguous, item_keys):
        # On a collision the arr maps' title keys can't disambiguate
        # either — trust only the year-resolved item.
        if not ambiguous:
            info = (arr_map.get(title.lower())
                    or arr_map_norm.get(_norm_for_matching(title)))
            if info and info.get('tmdb_id'):
                return info['tmdb_id']
        if item:
            for key in item_keys:
                if item.get(key):
                    return item[key]
        return None

    delivered = []
    for title in sorted(symlinked_movies):
        if title in cross_type or upgrades.get(title):
            continue
        item, ambiguous = _resolve_item(title, movies)
        if ambiguous and item is None:
            continue
        tmdb = _tmdb_for(title, radarr_map, radarr_map_norm, item, ambiguous,
                         ('tmdb_id', '_radarr_tmdb_id'))
        if tmdb:
            delivered.append({'title': title, 'tmdb_id': tmdb,
                              'media_type': 'movie'})
    for title in sorted(symlinked_shows):
        if title in cross_type or upgrades.get(title):
            continue
        item, ambiguous = _resolve_item(title, shows)
        if item is None:
            continue  # unknown show (or unresolved collision) — never assert
        missing = item.get('missing_episodes')
        if missing is None:
            continue  # completeness unknown — never assert availability
        if missing - len(new_files.get(title, [])) > 0:
            continue
        tmdb = _tmdb_for(title, sonarr_map, sonarr_map_norm, item, ambiguous,
                         ('tmdb_id', '_sonarr_tmdb_id'))
        if tmdb:
            delivered.append({'title': title, 'tmdb_id': tmdb,
                              'media_type': 'tv'})
    return delivered


def _maybe_writeback_seerr(delivered):
    """Best-effort Seerr writeback for this scan's deliveries. Gating
    (toggle + credentials) lives in the writeback module; this wrapper
    only guarantees a failure can never raise into the scan loop."""
    try:
        from utils import seerr_writeback
        seerr_writeback.writeback_scan_delivery(delivered)
    except Exception as e:
        logger.warning(f"[library] Seerr writeback failed: {type(e).__name__}")


# Consecutive empty local-library scans before warning that local content
# has never been seen this container lifetime.  Covers the stale-bind-at-boot
# case (docker binds the local library path before the host's network share
# mounts): the drop alert can't fire because local was never True, so without
# this the condition only ever surfaces as an hourly INFO line.
# Intentionally not env-tunable: it only shifts when the one-shot warning
# fires (~2h after boot at the hourly cadence), not any behavior.
_LOCAL_EMPTY_ALERT_SCANS = 3

# Folders to skip during library scans (non-media content)
_SKIP_FOLDERS = {
    'plex versions', 'subs', 'subtitles', 'featurettes',
    'behind the scenes', 'behind-the-scenes', 'deleted scenes',
    'interviews', 'scenes', 'trailers', 'sample', 'samples',
    '.actors', 'bonus', 'bonuses',
    '.recycle', '@eadir', '@recently-snapshot',
}


def _all_debrid_symlink_prefixes():
    """Return all configured per-debrid symlink-target prefixes (each with
    trailing ``os.sep`` so ``startswith`` matches whole path components only).

    Plan 39 introduced per-debrid target bases — TorBox content lives under
    ``BLACKHOLE_SYMLINK_TARGET_BASE_TORBOX`` (or auto-derived ``<RD>_torbox``).
    Local scanners that only checked the RD base would silently misclassify
    TB-routed folders as local content, dropping them into the wrong
    movies/shows bucket and rendering show episodes in the movies UI.

    Iterates ``VALID_DEBRIDS`` rather than hard-coding TB so future providers
    (AD's pending per-base env var, Premiumize) auto-extend without touching
    this helper.  Paths are normalised via ``os.path.normpath`` so
    consecutive separators (``/mnt//debrid``) and relative configs collapse
    to canonical form before the prefix is built.  Empty bases are dropped;
    the result is deduped and order-preserved.
    """
    bases = []
    rd = (os.environ.get('BLACKHOLE_SYMLINK_TARGET_BASE') or '').strip()
    if rd:
        bases.append(rd)
    try:
        from utils.debrid_routing import VALID_DEBRIDS, symlink_target_base_for_debrid
        from utils.debrid_routing import TORBOX_FAST
        # the fast lane's base even with it off: links it left behind are
        # debrid content, never local copies
        for svc in VALID_DEBRIDS + (TORBOX_FAST,):
            try:
                b = (symlink_target_base_for_debrid(svc) or '').strip()
            except Exception as e:
                logger.debug("[library] symlink_target_base_for_debrid(%r) failed: %s", svc, e)
                continue
            if b:
                bases.append(b)
    except ImportError as e:
        # debrid_routing import shouldn't fail in production but log it so
        # a misconfigured install leaves a trace instead of silently
        # degrading to RD-only behaviour (re-introducing the very bug
        # this helper exists to prevent).
        logger.debug("[library] debrid_routing import failed: %s", e)
    seen = set()
    result = []
    for b in bases:
        # normpath collapses consecutive seps + resolves relative segments
        prefix = os.path.normpath(b).rstrip(os.sep) + os.sep
        if prefix not in seen:
            seen.add(prefix)
            result.append(prefix)
    return tuple(result)

# Quality and codec markers stripped when parsing folder names
_QUALITY_PATTERN = re.compile(
    r'[\s.\-_(\[]('
    r'2160p|1080p|1080i|720p|480p|4K|UHD|HD|SD|'
    r'BluRay|Blu-Ray|BDRip|BDRemux|REMUX|BDMV|'
    r'WEB-DL|WEBRip|WEBRIP|WEBDL|WEB|'
    r'HDTV|DVDRip|DVD|HDRip|'
    r'x264|x265|H264|H265|HEVC|AVC|AV1|VP9|'
    r'AAC|AC3|DTS|TrueHD|FLAC|MP3|EAC3|'
    r'HDR|HDR10|DV|DoVi|Atmos|'
    r'PROPER|REPACK|EXTENDED|THEATRICAL|'
    r'NF|AMZN|HULU|DSNP|ATVP|PCOK|HBOMAX|HBO|IMAX'
    r').*$',
    re.IGNORECASE,
)

# A resolution written without its "p" as the last word of a release name
# ("Evil Dead Burn 1080", "Evil.Dead.Burn.1080.mkv") — or the last word left
# once quality tags are cut ("Evil.Dead.Burn.1080.x264").  A number inside a
# title ("Apollo 13") is left alone.
_BARE_RESOLUTION_TAIL = re.compile(
    r'[\s._-]\(?(?:2160|1080|720|480)\)?'
    r'(?:\.(?:mkv|mp4|avi|m4v|mov|wmv|flv|ts|webm))?\s*$', re.IGNORECASE)


def _strip_bare_resolution(title):
    """*title* without a trailing bare resolution (``_BARE_RESOLUTION_TAIL``),
    unless that would leave nothing (a title that is just "1080")."""
    stripped = _BARE_RESOLUTION_TAIL.sub('', title.rstrip(' ._-'))
    return stripped if stripped.strip(' ._-') else title


# Single-file disc rips: Zurg names the folder without the extension.
_DISC_IMAGE_EXTENSIONS = frozenset({'.iso', '.img', '.bin', '.m2ts', '.rar', '.zip'})


def _same_release_key(name):
    """A torrent/folder name compared loosely: media extension dropped
    (single-file torrents) and "&" ignored (the TorBox mount drops it)."""
    name = str(name or '')
    root, ext = os.path.splitext(name)
    if ext.lower() in MEDIA_EXTENSIONS:
        name = root
    return name.replace('&', '').strip().lower()


def _release_keys(match):
    """Every name a debrid torrent's mount folder can have: its listed name
    (without a disc-image extension too — Zurg drops it for single files)
    and, for TorBox, the folder its files sit in.  Only known extensions are
    dropped: "Movie.2020.1080p.BluRay" must not become "Movie.2020.1080p"."""
    names = [match.get('filename'), match.get('folder')]
    root, ext = os.path.splitext(str(match.get('filename') or ''))
    if ext.lower() in _DISC_IMAGE_EXTENSIONS:
        names.append(root)
    return {_same_release_key(n) for n in names if n}


_SEASON_EPISODE_PATTERN = re.compile(
    r'[\s.\-_]S\d{1,2}(E\d{1,2})?.*$',
    re.IGNORECASE,
)

_YEAR_PATTERN = re.compile(r'\s*\((\d{4})\)\s*$')
_YEAR_INLINE_PATTERN = re.compile(r'[\s.\-_](\d{4})(?=[\s.\-_]|$)')
_DOTS_DASHES_PATTERN = re.compile(r'[.\-_]')
_MULTI_SPACE_PATTERN = re.compile(r'\s{2,}')


_SITE_PREFIX_PATTERN = re.compile(
    r'^(?:www\.[\w-]+\.(?:org|com|net|to|io|me|cc)[\s.\-_]+)',
    re.IGNORECASE,
)
_BRACKET_TAG_PATTERN = re.compile(r'^\[.*?\][\s.\-_]*')

# "Title - <GenreWord(s)> <year> ..." — some release naming conventions put a
# genre descriptor between the title and the year.  Strip it ONLY when the
# word(s) after the dash match a closed allowlist and a plausible 19xx/20xx
# year follows, so titles with legitimate " - Subtitle" (Leon - The
# Professional, Blade Runner - The Final Cut, Inception - Director's Cut)
# stay untouched.  "War" is deliberately excluded — too ambiguous between
# genre and real title word.  "Phycological" is the user-observed misspelling.
# Separator class `[\s._]` accepts space-dash-space AND dotted/underscored
# variants (Movie.-.Sci-Fi.2014..., Movie_-_Sci-Fi_2014_...).  Year boundary
# accepts whitespace/punctuation/close-paren/close-bracket/end-of-string only
# so `2020s`/`2014th` can't masquerade as years and silently lose the year.
# The optional `[(\[]?` inside the lookahead handles parenthesized years
# (Movie - Sci-Fi (2014) 1080p) without consuming the opening bracket, so
# the downstream _MID_YEAR_PATTERN still extracts the year.
_GENRE_SUFFIX_PATTERN = re.compile(
    r'[\s._]-[\s._]+('
    r'Sci-?Fi|Science[\s._]+Fiction|'
    r'(?:Psychological|Phycological)[\s._]+Thriller|'
    r'Action|Adventure|Animation|Biography|Comedy|Crime|'
    r'Documentary|Drama|Family|Fantasy|Horror|Musical|'
    r'Mystery|Romance|Thriller|Western'
    r')[\s._]+(?=[(\[]?(?:19|20)\d{2}(?:[\s.\-_)\]]|$))',
    re.IGNORECASE,
)

# Patterns for _clean_title
_SEASON_TEXT_PATTERN = re.compile(
    r'[\s.\-_]+Seasons?[\s.\-_]+\d+(?:[\s.\-_]*[-\u2013][\s.\-_]*\d+|[\s.\-_]+(?:to|and|&)[\s.\-_]+\d+)?'
    r'|[\s.\-_]+S\d{1,2}[\s.\-_]*[-\u2013][\s.\-_]*S\d{1,2}',
    re.IGNORECASE,
)
_MID_YEAR_PATTERN = re.compile(r'\s*\((\d{4})\)')
_EMPTY_PARENS_PATTERN = re.compile(r'\s*\(\s*\)')
_CONTAINER_SUFFIX_PATTERN = re.compile(r'\s+(?:Mp4|MKV|AVI)\s*$', re.IGNORECASE)
_EXTRAS_PATTERN = re.compile(r'\s*\+\s*\w+.*$')
# A release of a film's bonus material only ("The.Big.Sick.2017.EXTRAS.1080p"):
# the marker comes after the year, so a title like "Extras" is not caught.
_EXTRAS_RELEASE_RE = re.compile(
    r'(?<!\d)(?:19|20)\d\d(?!\d).*?(?:^|[\s._\-\[(])'
    r'(?P<marker>extras|featurettes?|bonus[\s._\-]?(?:disc|features?|material)'
    r'|special[\s._\-]features)(?=$|[\s._\-\])])', re.IGNORECASE)
# ...unless the extras come with the film — said right at the marker:
# "+ Extras", "Incl.Extras", "With.Extras" before it, "Extras.Included" after
# it.  "Extras.Including.Deleted.Scenes" lists what extras-only holds.
_EXTRAS_INCLUDED_BEFORE_RE = re.compile(
    r'(?:(?<![a-z])(?:incl|including|with|plus|w)[\s._\-]+|[+&][\s._\-]*)$', re.IGNORECASE)
_EXTRAS_INCLUDED_AFTER_RE = re.compile(r'^[\s._\-]+included(?![a-z])', re.IGNORECASE)
_TRAILING_YEAR_PATTERN = re.compile(r'\s+(\d{4})\s*$')
# "Show Complete", "Show The Complete Series" — but a folder named only "The
# Complete Series" has no show name to leave behind.
_COMPLETE_SUFFIX_PATTERN = re.compile(
    r'(?<!^The)(?:\s+The(?=\s+Complete\s+(?:TV\s+)?Series))?'
    r'\s+Complete(?:\s+(?:TV\s+)?Series)?\s*$', re.IGNORECASE)

# Parenthesized/bracketed blocks containing quality keywords
_QUALITY_KEYWORDS = (
    r'1080p|720p|2160p|480p|4K|BluRay|BDRip|BDRemux|BDmux|REMUX|'
    r'WEB-DL|WEBRip|WEBDL|WEB DL|x264|x265|H264|H265|HEVC|AVC|'
    r'AAC|AC3|DTS|EAC3|FLAC|TrueHD|Atmos|HDR|DDP\d'
)
_PAREN_QUALITY_PATTERN = re.compile(
    r'\s*\([^)]*(?:' + _QUALITY_KEYWORDS + r')[^)]*\)',
    re.IGNORECASE,
)
_BRACKET_QUALITY_PATTERN = re.compile(
    r'\s*\[[^\]]*(?:' + _QUALITY_KEYWORDS + r')[^\]]*\]',
    re.IGNORECASE,
)

# Edition/cut tags that appear between title and quality info
_EDITION_PATTERN = re.compile(
    r'\s+(?:'
    r'DC|Director\'?s?\s*Cut|Extended(?:\s+(?:Edition|Cut))?|'
    r'Theatrical(?:\s+Cut)?|Unrated|Remastered|'
    r'Criterion|Special\s+Edition|Platinum\s+Edition|'
    r'Anniversary(?:\s+\w+)*\s+Edition|'
    r'\d+(?:st|nd|rd|th)\s+Anniversary(?:\s+\w+)*\s+Edition'
    r')\s*$',
    re.IGNORECASE,
)

# Language tag followed by codec/audio info (e.g., "ITA Ac3 2.0 ENG ...")
# or trailing standalone language tags (e.g., "Title ITA")
_LANG_CODEC_PATTERN = re.compile(
    r'\s+(?:ITA|ENG|FRA|GER|ESP|MULTI|DUAL|LATINO)\s+'
    r'(?:Ac3|AAC|DTS|DD|DDP|FLAC).*$',
    re.IGNORECASE,
)
_TRAILING_LANG_PATTERN = re.compile(
    r'\s+(?:ITA|FRA|GER|ESP|MULTI|DUAL|LATINO)\s*$',
    re.IGNORECASE,
)

# Bracketed year: "[2011]" — strip brackets, extract year
_BRACKET_YEAR_PATTERN = re.compile(r'\s*\[(\d{4})\]\s*$')


def _is_extras_release(name):
    """True for a release folder holding only a film's extras."""
    name = name or ''
    m = _EXTRAS_RELEASE_RE.search(name)
    if not m:
        return False
    return not (_EXTRAS_INCLUDED_BEFORE_RE.search(name[:m.start('marker')])
                or _EXTRAS_INCLUDED_AFTER_RE.match(name[m.end('marker'):]))


def _replaces_extras(group, new_path):
    """True when a movie group found an extras-only release first and
    *new_path* is a folder of the film itself — the film wins."""
    return (_is_extras_release(os.path.basename(group.get('path') or ''))
            and not _is_extras_release(os.path.basename(new_path)))


def _seen_debrid_names(paths, are_files):
    """Release keys (``_same_release_key``) of the release folders in the
    debrid paths a scan saw — the torrent's own folder only: never a file
    name, a "Season N" or same-show subfolder (``_is_release_subdir``) or
    the mount's directories, so nothing the scan didn't enumerate counts
    as seen.  *are_files*: the paths end in a file (episodes,
    ``<release>/[Season N/]<file>``) rather than the release folder itself
    (movies)."""
    return {_same_release_key(os.path.basename(d)) for d in _debrid_release_dirs(paths, are_files)}


def _debrid_release_dirs(paths, are_files):
    """The release folders behind ``_seen_debrid_names``."""
    dirs = set()
    for p in paths:
        if not p:
            continue
        p = os.path.normpath(p)
        if are_files:
            p = os.path.dirname(p)
            if _is_release_subdir(os.path.basename(p),
                                  os.path.basename(os.path.dirname(p))):
                p = os.path.dirname(p)          # <release>/<Season N>/<file>
        dirs.add(p)
    return dirs


# "sample.mkv", "Movie.2020-sample.mkv" — not an episode titled "The Sample".
_SAMPLE_FILE_RE = re.compile(r'^sample(?![a-z])|-sample\.\w+$', re.IGNORECASE)
# Folders whose videos may go with their release.  Exact names: "Specials"
# hold episodes, and a title can carry a junk word ("Trailer Park Boys").
_EXTRAS_FOLDERS = _SKIP_FOLDERS | {'extra', 'extras'}


# Video (or what may hold some) the library never lists: no scan can say it
# has a local copy.
_UNLISTED_VIDEO_EXTENSIONS = {
    '.mpg', '.mpeg', '.divx', '.xvid', '.iso', '.img', '.m2ts', '.mts', '.vob', '.rm', '.rmvb',
    '.ogm', '.ogv', '.asf', '.3gp', '.f4v', '.m2v', '.mpe', '.tp', '.wtv', '.mk3d', '.bin',
    '.rar', '.zip', '.7z', '.tar'}
_SPLIT_ARCHIVE_EXT_RE = re.compile(r'\.(?:r\d\d|\d{3})')      # .r00, .001
_SUBTITLE_ARCHIVE_RE = re.compile(r'(?:subs?|subtitles?)\.(?:zip|rar|7z)', re.IGNORECASE)


def _release_videos(folder, sizes=False):
    """``(relative path, size)`` of every video under a release folder,
    kinds the library doesn't list included, outside extras folders and samples (*size* is 0 unless *sizes*) — or
    None when any of it can't be read."""
    folder = _mount_path_on_disk(folder)
    errors, out = [], []

    def add(rel, path):
        try:
            out.append((rel, os.path.getsize(path) if sizes else 0))
        except OSError as e:
            errors.append(e)

    if os.path.isfile(folder):
        add(os.path.basename(folder), folder)
        return None if errors else out
    for root, dirs, files in os.walk(folder, onerror=errors.append):
        dirs[:] = [d for d in dirs if d.lower() not in _EXTRAS_FOLDERS]
        for name in files:
            ext = os.path.splitext(name)[1].lower()
            if ((ext in MEDIA_EXTENSIONS or ext in _UNLISTED_VIDEO_EXTENSIONS
                 or _SPLIT_ARCHIVE_EXT_RE.fullmatch(ext))
                    and not _SAMPLE_FILE_RE.search(name)
                    and not _SUBTITLE_ARCHIVE_RE.fullmatch(name)):
                path = os.path.join(root, name)
                add(os.path.relpath(path, folder), path)
    return None if errors else out


def _listed_paths(folder, indexed):
    """``{path inside the release: (season, episode)}`` of the *indexed*
    episodes under *folder*, in the mount's spelling (no '&')."""
    root = os.path.normpath(folder).replace('&', '') + os.sep
    paths = ((k, os.path.normpath(p).replace('&', '')) for k, p in indexed)
    return {p[len(root):]: k for k, p in paths if p.startswith(root)}


def _file_show_keys(name):
    """Match keys of the show an episode file names; empty when it names
    none ("S01E01.mkv")."""
    title = _parse_folder_name(name)[0] or ''
    return set() if _EPISODE_ID_PATTERN.search(title) else _title_match_keys(title)


# Decides what may be deleted, so a tag written apart ("S02.E01") isn't clear.
_CLEAR_EPISODE_RE = re.compile(r'(?<![a-z\d])S(\d{1,2})E(\d{1,3})(?!\d)', re.IGNORECASE)
_EPISODE_TAG_RE = re.compile(r'S\d+[\s._-]*E\d+', re.IGNORECASE)
# A number right after the tag that may be a second episode ("E01 and E02",
# "E01+02", "E01 - 02") — not a resolution, bit depth or year.
_MORE_AFTER_EPISODE_RE = re.compile(
    r'[\s._+&,~-]*(?:(?:and|to)[\s._-]*)?(?:EP?[\s._-]*)?\d{1,3}(?!\d|[pik](?![a-z])|[\s._-]?bit)',
    re.IGNORECASE)


def _clear_episode(name):
    """The one ``(season, episode)`` a file name plainly states, or None when
    it states none or could mean more than one.  For deciding what may be
    deleted, where a wrong reading loses an episode: doubt means None."""
    if len(_EPISODE_TAG_RE.findall(name)) != 1:
        return None
    m = _CLEAR_EPISODE_RE.search(name)
    if not m or _MORE_AFTER_EPISODE_RE.match(name, m.end()):
        return None
    return int(m[1]), int(m[2])


def _uncovered_video(folder, videos, indexed, local):
    """The first of a show release's *videos* that isn't plainly an episode
    with a real local copy, or None.  *indexed*: the show's cloud episodes,
    ``[((season, episode), debrid path)]``; *local*: every episode held
    locally (``_local_episodes``).

    Its name must state one episode (``_clear_episode``) that is local, and
    the show must be this one: the release's own title in a folder of that
    show, or no title at all for a file the scan listed.  Anything unclear
    is uncovered, and so is a file the scan set aside or whose folder is
    named for another season."""
    listed = _listed_paths(folder, indexed)
    release = os.path.basename(os.path.normpath(folder))
    # A "Season 2"-only folder can be numbered differently from the library
    # (_place_season_folder): only its paths say which episode a file is.
    renumbered = bool(_match_season_dir(release))
    rel_title, rel_year = _parse_folder_name(release)
    # ...also as TorBox's mount spells it, without the '&'
    rel_keys = _title_match_keys(rel_title) | _title_match_keys(
        _parse_folder_name(release.replace('&', ''))[0])
    for rel, _size in videos:
        *dirs, name = rel.split(os.sep)
        if any(_loosely_same_show(d, release) for d in dirs):
            return rel
        episode = _clear_episode(name)
        if not renumbered and episode and any(
                _subdir_season(d) not in (None, episode[0]) for d in dirs):
            return rel      # its folder says another season
        key = listed.get(rel.replace('&', ''))
        if key and key[1] >= 1000:
            return rel      # not the episode its name says (_check_titles)
        if renumbered:
            if episode and key in local:
                continue
        elif episode in local:
            show_keys = _file_show_keys(name)
            if key and (not show_keys or show_keys & rel_keys):
                continue
            if (show_keys & rel_keys and _parse_folder_name(name)[1] in (None, rel_year)
                    and all(_match_season_dir(d) or d.lower() == 'specials'
                            or _same_show_subdir(d, release) for d in dirs)):
                continue
        return rel
    return None


def _show_release_problem(folder, indexed, local):
    """Why a show's cloud release must stay although every episode the scan
    listed has a local copy, or None.  The scan skips some files (a film
    beside the season folders), and this is the last look before a delete.
    Arguments as for ``_uncovered_video``."""
    if _same_release_key(os.path.basename(os.path.normpath(folder))) in _unchecked_releases:
        return 'its episode numbers could not be checked against Sonarr'
    if _same_release_key(os.path.basename(os.path.normpath(folder))) in _set_aside:
        return 'a file in it holds another episode than its name says'
    videos = _release_videos(folder)
    if videos is None:
        return 'its folder could not be read'
    listed = {rel for rel in _listed_paths(folder, indexed)
              if not _SAMPLE_FILE_RE.search(os.path.basename(rel))}
    if not videos or not listed <= {rel.replace('&', '') for rel, _size in videos}:
        return 'its files are not all on the mount'
    uncovered = _uncovered_video(folder, videos, indexed, local)
    return f'it also holds "{uncovered}", which has no known local copy' if uncovered else None


def _unseen_release_problem(folders):
    """Why a torrent can't be checked, given ``_release_folders``' answer."""
    if folders is None:
        return 'its cloud mount could not be read'
    return None if folders else 'it was not found on the cloud mount, so its files could not be checked'


# One film in pieces: "CD1"/"CD2", a DVD's VTS_01_1.VOB..., a split archive.
_FILM_PIECE_RE = re.compile(
    r'(?<![a-z])cd[\s._-]?\d(?!\d)|(?<=vts_\d\d_)\d(?=\.vob$)|(?<=\.part)\d+(?=\.rar$)'
    r'|\.(?:r\d\d|rar|\d{3})$', re.IGNORECASE)
_FULL_LENGTH_BYTES = 500 * 1024 ** 2


def _several_films(videos):
    """More than one full-length video (not a feature with short extras, nor
    one film in pieces)."""
    films = {}
    for rel, size in videos:
        film = _FILM_PIECE_RE.sub('', rel).lower()
        films[film] = films.get(film, 0) + size
    sizes = sorted(films.values(), reverse=True)
    return len(sizes) > 1 and sizes[1] >= min(sizes[0] / 4, _FULL_LENGTH_BYTES)


def _movie_release_problem(folder):
    """Why a film's cloud release must stay although the film has a local
    copy, or None: it holds other films too.  Stricter than linking
    (``_film_folder``): a pack's name is enough, whatever its folder shows
    now, since the other films may not be listed yet."""
    if _is_film_pack(os.path.basename(folder)):
        return 'it is a pack of several films'
    videos = _release_videos(folder, sizes=True)
    if videos is None:
        return 'its folder could not be read'
    if not videos:
        return 'its files are not all on the mount'
    return 'it holds more than one full-length video' if _several_films(videos) else None


def _movie_debrid_dirs(movie, blocklist=None):
    """A movie's debrid folders in the order to try them — its own, then the
    other debrid's copy (``alt_path``) — without anti-DMCA obfuscated
    payloads or blocklisted releases.  Blocklist entries match the full
    release folder name (so blocking one release doesn't block the film)
    and carry the API/arr spelling ('&'), which the mount may drop."""
    # Lazy import (module-level would re-form the library ↔ blackhole cycle)
    from utils.blackhole import is_obfuscated_name
    out = []
    for d in (movie.get('path'), movie.get('alt_path')):
        if not d or is_obfuscated_name(os.path.basename(d)):
            continue
        if blocklist and any(blocklist.is_blocked_title(os.path.basename(x))
                             for x in {d, d.replace('&', '')}):
            continue
        out.append(d)
    return out


def _film_folder(path, year, title=None):
    """False for an extras-only release, a pack of several films (its
    largest file may be any of them), or one whose folder names another
    year than the film's (an ``alt_path`` merged by bare title) — or, given
    *title*, another title (a fallback carried in by an alias merge)."""
    name = os.path.basename(path)
    if _is_extras_release(name):
        return False
    if _is_film_pack(name):
        videos = _release_videos(path, sizes=True)
        if not videos or _several_films(videos):    # one film named like a pack is fine
            return False
    folder_title, folder_year = _parse_folder_name(name)
    if folder_year and year and not _same_film_year(folder_year, year):
        return False
    return title is None or _normalize_title(folder_title or '') == _normalize_title(title)


# A debrid file under a quarter of the local film's size AND under this is
# not the film (prefer-debrid never swaps for it).
_MIN_SWAP_BYTES = 2 * 1024 ** 3


# How long prefer-local leaves a cloud release it refused to delete alone
# before reading its folder again.
_PREFER_LOCAL_RECHECK_SECONDS = 6 * 3600

# How long after the blackhole hands a download over its files are left to
# the arr (the arr lists a blackhole item only after its next queue refresh).
_HANDOFF_GRACE_SECONDS = 1800


def _fresh_blackhole_handoffs(mount_target_pairs, max_age=_HANDOFF_GRACE_SECONDS):
    """Real debrid paths of files the blackhole linked into its completed
    folder (the arrs' watch folder) in the last *max_age* seconds."""
    from utils.blackhole import iter_release_dirs
    from utils.env import completed_dir_from_env
    completed = completed_dir_from_env()
    if not completed or not os.path.isdir(completed):
        return set()
    out = set()
    now = time.time()
    try:
        releases = list(iter_release_dirs(completed))
    except OSError:
        return out
    for _label, _name, release_path in releases:
        try:
            if now - os.lstat(release_path).st_mtime > max_age:
                continue
            for dirpath, _dirs, files in os.walk(release_path):
                for f in files:
                    link = os.path.join(dirpath, f)
                    if not os.path.islink(link):
                        continue
                    target = os.readlink(link)
                    for mount, base in mount_target_pairs:
                        base = (base or '').rstrip('/')
                        if base and target.startswith(base + '/'):
                            out.add(os.path.normpath(mount + target[len(base):]))
                            break
        except OSError:
            continue
    return out


def _same_film_year(a, b):
    """Both years known and at most one apart (release years drift)."""
    try:
        return bool(a and b) and abs(int(a) - int(b)) <= 1
    except (TypeError, ValueError):
        return False


def _extras_replacement(group, title, year, path):
    """The movie group for the film's folder *path* that replaces an
    extras-only one; a year only the extras folder carried is kept."""
    if year or not group.get('year'):
        return {'title': title, 'year': year, 'path': path}
    return {'title': group['title'], 'year': group['year'], 'path': path}


def _clean_title(title, year):
    """Normalize a partially-parsed title by stripping season text, container
    suffixes, and extracting mid-string years.  Runs BEFORE dots-to-spaces for
    season patterns, then after for the rest.
    """
    # Strip "+ Extras" suffixes (before dots-to-spaces)
    title = _EXTRAS_PATTERN.sub('', title)

    # Strip "Season X" / "Seasons X-Y" / "S01-S02" text and everything after
    season_match = _SEASON_TEXT_PATTERN.search(title)
    if season_match:
        title = title[:season_match.start()]

    # Convert dots/dashes/underscores to spaces
    title = _DOTS_DASHES_PATTERN.sub(' ', title)
    title = _MULTI_SPACE_PATTERN.sub(' ', title).strip()

    # Strip empty parentheses: "Badlands ()" → "Badlands"
    title = _EMPTY_PARENS_PATTERN.sub('', title).strip()

    # Strip container suffixes: "Mp4", "MKV", "AVI"
    title = _CONTAINER_SUFFIX_PATTERN.sub('', title).strip()

    # Strip "Complete" suffix
    title = _COMPLETE_SUFFIX_PATTERN.sub('', title).strip()

    # Strip parenthesized/bracketed quality blocks: "(1080p BluRay...)", "[BDremux 1080p]"
    title = _PAREN_QUALITY_PATTERN.sub('', title).strip()
    title = _BRACKET_QUALITY_PATTERN.sub('', title).strip()

    # Strip language + codec patterns: "ITA Ac3 2.0 ENG Ac3 5.1..."
    title = _LANG_CODEC_PATTERN.sub('', title).strip()
    # Strip trailing standalone language tags: "Title ITA"
    title = _TRAILING_LANG_PATTERN.sub('', title).strip()

    # Extract bracketed year: "[2011]" → year field
    if year is None:
        bracket_year_match = _BRACKET_YEAR_PATTERN.search(title)
        if bracket_year_match:
            candidate = int(bracket_year_match.group(1))
            if 1900 <= candidate <= 2100:
                year = candidate
                title = title[:bracket_year_match.start()] + title[bracket_year_match.end():]
                title = _MULTI_SPACE_PATTERN.sub(' ', title).strip()

    # Extract mid-string year in parens: "(2003)" → year field
    if year is None:
        mid_match = _MID_YEAR_PATTERN.search(title)
        if mid_match:
            candidate = int(mid_match.group(1))
            if 1900 <= candidate <= 2100:
                year = candidate
                title = title[:mid_match.start()] + title[mid_match.end():]
                title = _MULTI_SPACE_PATTERN.sub(' ', title).strip()

    # Extract trailing bare year: "Show Name 2023" → year field
    if year is None:
        trail_match = _TRAILING_YEAR_PATTERN.search(title)
        if trail_match:
            candidate = int(trail_match.group(1))
            remaining = title[:trail_match.start()].strip()
            if 1900 <= candidate <= 2100 and remaining:
                year = candidate
                title = remaining

    # Strip edition/cut tags: "Criterion", "Extended Edition", etc.
    # Guard: don't strip if it would empty the title
    stripped = _EDITION_PATTERN.sub('', title).strip()
    if stripped:
        title = stripped

    return title, year


def _parse_folder_name(name):
    title = name

    # Strip site/indexer prefixes: "www.UIndex.org.Show.Name" → "Show.Name"
    title = _SITE_PREFIX_PATTERN.sub('', title)
    # Strip bracket tags: "[TorrentDay] Show.Name" → "Show.Name"
    title = _BRACKET_TAG_PATTERN.sub('', title)
    # Strip genre descriptor between title and year (see _GENRE_SUFFIX_PATTERN):
    #   "Predestination - Sci-Fi 2014 ..." → "Predestination 2014 ..."
    title = _GENRE_SUFFIX_PATTERN.sub(' ', title)

    # Strip trailing year in parens: "Movie Name (2024)"
    year = None
    year_match = _YEAR_PATTERN.search(title)
    if year_match and 1900 <= int(year_match.group(1)) <= 2100:
        year = int(year_match.group(1))
        title = _strip_bare_resolution(title[:year_match.start()].strip())
        return _clean_title(title, year)

    # Extract mid-string year in parens before quality truncation:
    # "Almost Famous (2000) DC (1080p BluRay...)" → year=2000, strip at year
    # This prevents quality patterns from cutting mid-paren and leaving
    # mangled titles like "Almost Famous (2000) DC (1080p".
    mid_year_match = _MID_YEAR_PATTERN.search(title)
    if mid_year_match:
        candidate = int(mid_year_match.group(1))
        if 1900 <= candidate <= 2100:
            year = candidate
            title = _strip_bare_resolution(title[:mid_year_match.start()].strip())
            return _clean_title(title, year)

    # Strip S01E01-style markers (TV episodes/seasons)
    season_match = _SEASON_EPISODE_PATTERN.search(title)
    if season_match:
        title = _strip_bare_resolution(title[:season_match.start()])
        return _clean_title(title, None)

    # Strip quality markers
    title = _strip_bare_resolution(title)
    quality_match = _QUALITY_PATTERN.search(title)
    if quality_match:
        title = _strip_bare_resolution(title[:quality_match.start()])

    # Check for inline year before quality markers: "Movie.Name.2024.1080p".
    # The first plausible one: "Movie.1080.2024" -> 2024.
    for inline_match in _YEAR_INLINE_PATTERN.finditer(title):
        candidate = int(inline_match.group(1))
        if 1900 <= candidate <= 2100:
            year = candidate
            title = _strip_bare_resolution(title[:inline_match.start()])
            break

    return _clean_title(title, year)


# "S02E01", or "S02.E01" / "S02 E01" written apart (two-digit season only).
_EPISODE_PATTERN = re.compile(r'S\d{1,2}(?:(?<=S\d\d)[ ._])?E\d{1,2}', re.IGNORECASE)
_EPISODE_ID_PATTERN = re.compile(
    r'S(\d{1,2})(?:(?<=S\d\d)[ ._])?E(\d{1,2})', re.IGNORECASE)
# Season-dir recognition — three live pack dialects (all observed on the
# TB mount as owned-but-invisible content):
#   1. "Season 1", "Season 1 (BluRay)", "Season 3 [1080p x265]" — the word
#      form, optionally bracket-qualified (The Americans mega-pack).
#   2. "S01" — bare form (Broadchurch, Barry, Bad.Sisters packs).
#   3. "S01 Bluray", "S04 WEB-DL" — bare form with an UNBRACKETED
#      qualifier, accepted only when the qualifier starts with a known
#      source/quality keyword (Arrested Development pack).  Arbitrary bare
#      words ("Season 1 Extras", "S01 Bloopers") stay rejected.
#
# The prefix alternation keeps the season number in group(1) for every
# consumer.  Digits capped at 4 so year-based seasons ("Season 2023")
# survive while ``S99999`` shrapnel doesn't.  The end anchor rejects
# ``S01E01`` (episode tag), ``S01-S03`` (range), and ``S01.COMPLETE``
# (release-name shrapnel): after the digits only end-of-string, a bracket,
# or whitespace+allowlisted-keyword may follow.
#
# IMPORTANT: never call this pattern directly — use ``_match_season_dir``
# below, which applies the junk-tail denylist.  A raw match here says
# nothing about phantom-episode safety.
_SEASON_DIR_PATTERN = re.compile(
    r'^(?:Season\s+|S)(\d{1,4})'
    r'(?:'
    r'\s*[([].*'
    r'|\s+(?:blu-?ray|b[dr]-?rip|web-?(?:dl|rip)?|hdtv|dvd(?:rip)?|remux'
    r'|complete|proper|repack|uhd|4k|hdr10?(?:\+)?|dv|sdr'
    r'|amzn|dsnp|nf|hulu|hmax|max|atvp|pcok|itunes'
    r'|\d{3,4}p|[hx]\.?26[45]|hevc|avc|av1|xvid)\b.*'
    r')?$',
    re.IGNORECASE,
)

# Junk vocabulary (mirrors _SKIP_FOLDERS) searched over the WHOLE qualifier
# tail, not just its first token — "Season 1 (BluRay Extras)" and
# "S01 Bluray Extras" are junk dirs even though they lead with a legit
# source tag.  Files inside a matched season dir that lack an SxxEyy tag
# get synthetic sequential episode keys, so a false-positive season dir
# injects phantom episodes into season_data (Plex-visible junk); this
# denylist is the guard.  "x264-Scene" is a release group, not a clip.
_SEASON_DIR_JUNK_TAIL = re.compile(
    r'\b(?:extras?|featurettes?|bonus(?:es)?|specials?|samples?'
    r'|subs?|subtitles?|trailers?|interviews?|(?<![xh]26[45]-)scenes?|bloopers?'
    r'|making[\s.-]of|plex[\s.-]versions?)\b',
    re.IGNORECASE,
)


def _match_season_dir(name):
    """Match *name* as a season directory.

    Returns the ``re.Match`` (season number in ``group(1)``) or ``None``.
    The single gate for all season-dir decisions: shape via
    ``_SEASON_DIR_PATTERN``, then the junk-tail denylist over everything
    after the season number.
    """
    m = _SEASON_DIR_PATTERN.match(name)
    if not m:
        return None
    if _SEASON_DIR_JUNK_TAIL.search(name[m.end(1):]):
        return None
    return m


def _is_junk_folder(name):
    """A non-media folder inside a release (extras, samples, subs, NAS
    metadata...): ``_SKIP_FOLDERS`` by name, or junk vocabulary anywhere in
    it (``_SEASON_DIR_JUNK_TAIL``)."""
    return name.lower() in _SKIP_FOLDERS or bool(_SEASON_DIR_JUNK_TAIL.search(name))


# "X AKA Y" in a release title: either side names the show ("Pagan Peak
# AKA Der Pass (2019) S01-S03").
_AKA_SPLIT_RE = re.compile(r'\s+a\.?k\.?a\.?\s+', re.IGNORECASE)


def _title_match_keys(title):
    """``_norm_for_matching`` keys of a parsed folder title and of each
    side of an "X AKA Y" title."""
    return {k for k in (_norm_for_matching(t) for t in
                        [title or ''] + _AKA_SPLIT_RE.split(title or '')) if k}


_NUMBERED_SEASON_RE = re.compile(r'(.+?)[\s._\-]+Season[\s._]+(\d{1,2})', re.IGNORECASE)
_SEASON_TAIL_RE = re.compile(r'\s+Seasons?$', re.IGNORECASE)
_PAREN_YEAR_SPAN_RE = re.compile(r'\(((?:19|20)\d{2})\s*[-–]\s*((?:19|20)\d{2})\)')


def _range_pack_title(release_name, title):
    """*title* without its last word when that may be the word "Season" of
    "Show Season S01-S10", else None.  Only a guess ("Hunting Season
    S01-S02"): the folders or files inside must confirm it."""
    if not title or not _MULTI_SEASON_RANGE_PATTERN.search(release_name):
        return None
    short = _SEASON_TAIL_RE.sub('', title)
    return short if short != title else None


def _numbered_season_subdir(name, release_name, keys):
    """Whether *name* is "<show> Season NN" for a show in *keys*, NN being
    one of the seasons the release name spans ("S01-S10")."""
    m = _NUMBERED_SEASON_RE.fullmatch(name)
    span = _MULTI_SEASON_RANGE_PATTERN.search(release_name)
    return bool(m and span and _norm_for_matching(m[1]) in keys
                and int(span[1]) <= int(m[2]) <= int(span[2]))


def _same_show_subdir(name, release_name, strict=False):
    """Whether *name*, a subfolder of the release folder *release_name*, is
    not a Season folder but holds the same show's episodes: QxR-style packs
    repeat the show in each season folder ("Pagan Peak (2019) S02" inside
    "Pagan Peak (2019) S01-S03 (...)"), and single-episode torrents nest
    the file in a folder named after the release.  Both read as the
    release's own title.  Only SxxEyy-tagged files inside count (callers'
    job): unlike a Season folder, the name gives no season to number
    untagged files by.

    Refused, so the folder stays invisible as before: junk folders (a junk
    word the release name doesn't also carry — "Trailer Park Boys (2001)
    S02" is fine), another show's folder, a subfolder whose year isn't the
    release's ("(1978) + (2004)" packs hold two shows under one title, and
    a yearless release can't vouch for a dated subfolder), and a "release"
    that is only a title — a category or show folder ("shows", a custom
    Zurg directory named after a show), never a torrent.

    A "<show> Season NN" folder within the release's own "S01-S10" range
    also counts when the release is named "<show> Season S01-S10", or gives
    the run as one span of years ("(2015-2023)").  Good enough to link by,
    not to delete by: *strict* leaves that rule out."""
    if not name or not release_name or _match_season_dir(name):
        return False
    if name.lower() in _SKIP_FOLDERS:   # junk words are checked just below
        return False
    junk = ({w.lower() for w in _SEASON_DIR_JUNK_TAIL.findall(name)}
            - {w.lower() for w in _SEASON_DIR_JUNK_TAIL.findall(release_name)})
    if junk:
        return False
    rel_title, rel_year = _parse_folder_name(release_name)
    sub_title, sub_year = _parse_folder_name(name)
    rel_keys = _title_match_keys(rel_title)
    if not rel_keys or _norm_for_matching(release_name) in rel_keys:
        return False
    numbered = False
    if not strict:
        short_keys = _title_match_keys(_range_pack_title(release_name, rel_title))
        numbered = _numbered_season_subdir(name, release_name, rel_keys | short_keys)
        if numbered:
            rel_keys = rel_keys | short_keys
    if not (_title_match_keys(sub_title) & rel_keys):
        return False
    if sub_year is None:
        # An undated folder can't say which show of a multi-year release
        # ("(1978) + (2004)", "2019-2023") it holds.
        title_words = set(_norm_for_matching(rel_title or '').split())
        years = {y for y in _SWITCH_RAW_YEAR_RE.findall(release_name) if y not in title_words}
        if len(years) < 2:
            return True
        # One show's run, "(2015-2023)" — not two shows' years.
        span = _PAREN_YEAR_SPAN_RE.search(release_name)
        return bool(numbered and span and years == {span[1], span[2]} and span[1] < span[2])
    return sub_year == rel_year


def _loosely_same_show(name, release_name):
    """A subfolder only the link-only rule of ``_same_show_subdir`` accepts:
    no file, cloud or local, may be deleted on the strength of it."""
    return (_same_show_subdir(name, release_name)
            and not _same_show_subdir(name, release_name, strict=True))


def _foreign_subdir(name, files):
    """Whether a release subfolder the caller found to be neither a Season
    folder nor a same-show subfolder holds video outside junk: another
    show's folder, as in a "(1978) + (2004)" pack.  Its release then holds
    content the scan can't place, so its same-show subfolders don't count
    either (the release must never read as fully seen)."""
    if _is_junk_folder(name):
        return False
    return any(os.path.splitext(f)[1].lower() in MEDIA_EXTENSIONS for f, _sz, _p in files)


def _note_deep_media(bucket, inner_parts):
    """Flag a WebDAV/API folder bucket that holds video nested deeper than
    ``<release>/<subfolder>/<file>`` outside junk folders.  The buckets
    keep only the first two levels, so the collector can't place such a
    file, and then leaves out the same-show subfolders
    (``_collect_episodes_from_webdav``)."""
    if (len(inner_parts) > 2
            and os.path.splitext(inner_parts[-1])[1].lower() in MEDIA_EXTENSIONS
            and not any(_is_junk_folder(d) for d in inner_parts[:-1])):
        bucket['deep_media'] = True


_SUBDIR_SEASON_RE = re.compile(r'(?<![a-z\d])S(?:eason[\s._-]*)?(\d{1,2})(?![\dE])', re.IGNORECASE)


def _subdir_season(name):
    """The one season a release's subfolder is named for, or None."""
    seasons = {int(n) for n in _SUBDIR_SEASON_RE.findall(name)}
    if len(seasons) != 1 or _MULTI_SEASON_RANGE_PATTERN.search(name):
        return None
    return seasons.pop()


def _same_show_subdir_episodes(subdirs, folder_name):
    """Episodes from a release's same-show subfolders (``_same_show_subdir``),
    *subdirs* a list of ``(subfolder name, [(fname, size, path)])``.

    Only their tagged media: an untagged video ("Show and Son Ontario.mkv")
    is left out.  The release still never counts as fully seen: deleting it
    takes a look at every video on disk (``_uncovered_video``).  None at all
    when a subfolder holds folders of its own (``_scandir_files``).

    A file tagged with another season than its folder's ("Show-Bigfoot.S02E03"
    in "Show.S06") is numbered some other way.  It gets a placeholder number,
    with ``_claims`` the episode it may be: the folder's season, if its title
    proves it (``_check_titles``)."""
    from utils.episode_numbering import UNPLACED
    tagged = {}
    for subdir, files in subdirs:
        season = _subdir_season(subdir)
        for fname, fsize, fpath in files:
            if os.path.splitext(fname)[1].lower() not in MEDIA_EXTENSIONS:
                continue
            if fname == _NESTED_FOLDER:
                return {}
            ep_match = _EPISODE_ID_PATTERN.search(fname)
            if not ep_match:
                continue
            key = (int(ep_match.group(1)), int(ep_match.group(2)))
            info = {'file': fname, 'path': fpath, 'size_bytes': fsize, 'folder': folder_name}
            if season is not None and season != key[0]:
                info.update(_claims=(season, key[1]), _own=key)
                key = (season, UNPLACED + key[0] * 100 + key[1])
            tagged[key] = info
    return tagged


def _by_own_numbers(episodes):
    """A local folder's episodes with every file under the number in its own
    name: ``_claims`` are only for cloud releases, whose titles are checked."""
    out = {k: i for k, i in episodes.items() if '_claims' not in i}
    for info in episodes.values():
        if '_claims' in info:
            out.setdefault(info['_own'], {k: v for k, v in info.items()
                                          if k not in ('_claims', '_own')})
    return out


def _season_folder_block_name(folder_name, show_title):
    """Blocklist name of a release whose folder is only "Season 2"."""
    return f'{show_title} {folder_name}'


def _block_names(path, mount_target_pairs):
    """Names a debrid episode's release is blocked under: its folder, and
    for a folder named only "Season 2" also the show-specific name."""
    release = _release_folder_of(path, mount_target_pairs)
    if not _match_season_dir(release):
        return [release]
    show_title = _parse_folder_name(os.path.basename(path))[0]
    return [release, _season_folder_block_name(release, show_title)]


_series_names_index = (None, {})     # (the series list indexed, {norm title: [series]})


def _sonarr_series_named(listed, norm, year):
    """The series of Sonarr's list *listed* whose title or alternate title is
    *norm* (``_norm_for_matching``), a year apart at most when both are
    known."""
    global _series_names_index
    if not listed or not norm:
        return []
    indexed, index = _series_names_index
    if indexed is not listed:       # the list is cached, so once per fetch
        index = {}
        for series in listed:
            names = [series.get('title')] + [
                a.get('title') for a in series.get('alternateTitles') or () if isinstance(a, dict)]
            for key in {_norm_for_matching(_YEAR_SUFFIX_RE.sub('', n or '')) for n in names}:
                index.setdefault(key, []).append(series)
        _series_names_index = (listed, index)
    return [s for s in index.get(norm, ())
            if not year or not s.get('year') or abs(s['year'] - year) <= 1]


# Episode titles and runtimes by series id, ``(fetched at, episodes)``.  They
# rarely change, so they are kept long and outlive a Sonarr outage.
_EPISODE_TITLES_TTL = 6 * 3600
_UNTITLED_TTL = 1800        # while an episode is still "TBA"
_LOAD_TITLES_SECONDS = 12
_episode_titles = {}
_titles_failed = {}         # series id -> when it last didn't answer
_known_series = None        # Sonarr's series list as last answered, for _check_titles


def _titles_fresh(known):
    if not known:
        return False
    untitled = any((e.get('title') or 'TBA').strip().upper() in ('TBA', 'TBD') for e in known[1])
    return time.monotonic() - known[0] < (_UNTITLED_TTL if untitled else _EPISODE_TITLES_TTL)


def _sonarr_titles(client, series_id, fetch=None):
    """A series' episodes from Sonarr for their titles only (``hasFile`` may
    be hours old), the last known when it doesn't answer, else None.  An
    empty list is no answer: Sonarr fills a new series in after adding it."""
    known = _episode_titles.get(series_id)
    if _titles_fresh(known):
        return known[1]
    episodes = (fetch or _get_sonarr_episodes)(client, series_id)
    if not episodes:
        _titles_failed[series_id] = time.monotonic()
        return known[1] if known else None
    _titles_failed.pop(series_id, None)
    _episode_titles[series_id] = (time.monotonic(), episodes)
    return episodes


def _load_sonarr_titles():
    """Fetch the series list and titles ``_check_titles`` needs, a few series
    at a time, before the scan's clock starts; the scan itself never asks
    Sonarr for them.  Stops after ``_LOAD_TITLES_SECONDS`` (the next scan
    loads more), and asks for series that failed before last, so they can't
    keep the others waiting.  What was known stays when Sonarr is down."""
    global _known_series

    def fetch(client, series_id):
        try:
            return client.get_episodes(series_id, strict=True)
        except Exception as e:
            logger.debug("[library] No episode titles for series %s: %s", series_id, e)
            return None

    try:
        from concurrent.futures import ThreadPoolExecutor
        from utils.arr_client import get_download_service
        client, svc = get_download_service('show')
        if not client or svc != 'sonarr':
            return
        end = time.monotonic() + _LOAD_TITLES_SECONDS
        # Not get_all_series: a refused request (wrong API key) reads as an
        # empty Sonarr there.
        listed = client._get('/api/v3/series', strict=True)
        if not isinstance(listed, list):
            logger.warning("[library] Sonarr refused its series list — using what was known")
            return
        _known_series = listed
        ids = [s['id'] for s in listed if s.get('id') is not None]
        ids = sorted((i for i in ids if not _titles_fresh(_episode_titles.get(i))),
                     key=lambda i: _titles_failed.get(i, 0))
        if ids:
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda i: _sonarr_titles(client, i, fetch)
                              if time.monotonic() < end else None, ids))
    except Exception as e:
        logger.warning("[library] Could not load Sonarr's episode titles: %s", e)


_PROBE_TIMEOUT = 8
_PROBE_PAUSE_SECONDS = 600
_PROBE_MAX_FAILURES = 3
_PROBE_RETRY_SECONDS = 6 * 3600
_probed_minutes = {}        # path -> minutes
_probe_failures = {}        # path -> when


def _probe_length(path):
    """A cloud file's length in minutes, or None.  Lengths are remembered.
    ``_PROBE_MAX_FAILURES`` failed reads pause all of them, so a hung mount
    can't hold up a scan; a file that failed is left alone for longer than
    the pause, so a few dead ones can't keep the others from being read."""
    if path in _probed_minutes:
        return _probed_minutes[path]
    now = time.monotonic()
    failures = list(_probe_failures.items())
    for p, ts in failures:
        if now - ts >= _PROBE_RETRY_SECONDS:
            _probe_failures.pop(p, None)
    if (path in _probe_failures
            or sum(now - ts < _PROBE_PAUSE_SECONDS for _p, ts in failures) >= _PROBE_MAX_FAILURES):
        return None
    on_disk = _mount_path_on_disk(path)
    if not os.path.exists(on_disk):
        return None         # not on the mount yet: no failure to remember
    from utils.media_check import probe_minutes
    minutes = probe_minutes(on_disk, timeout=_PROBE_TIMEOUT)
    if minutes is None:
        _probe_failures[path] = time.monotonic()
    else:
        _probed_minutes[path] = minutes
    return minutes


def _wrong_title(path, key, listed, show_title):
    """Whether the title in a cloud file's name fits another episode of the
    season than *key*, and its length doesn't back *key* either: a release
    can name the right episode wrongly (Daredevil: Born Again S01E02 "With
    Interest" runs 47 min like E02; the real E05 runs 40)."""
    from utils.episode_numbering import title_says_other
    others = title_says_other(key, os.path.basename(path), listed, show_title)
    if not others:
        return False
    runtimes = {(e.get('seasonNumber'), e.get('episodeNumber')): e.get('runtime') or 0
                for e in listed}
    own = runtimes.get(key) or 0
    if not own or any(not runtimes.get(o) or abs(runtimes[o] - own) < 4 for o in others):
        return True         # lengths can't tell them apart
    minutes = _probe_length(path)
    return minutes is None or abs(minutes - own) >= 2


_VERDICT_SECONDS = 6 * 3600
# release (``_same_release_key``) -> (when, episodes it doesn't really hold)
_set_aside = {}
# Releases whose numbers couldn't be checked: Sonarr never gave their titles,
# or has no single show of that name.  Saved with the library cache.
_unchecked_releases = set()
# Files the link pass turned down.  It can find a show the scan couldn't (by
# TMDB id); scans that can't check the title themselves then go by this.
_refused_files = set()


def _is_set_aside(release_name, season, episode):
    """Whether *release_name* is in the cloud account but its file for the
    episode (any of the season when None) turned out to be another one.
    Forgotten when no scan has seen the release for ``_VERDICT_SECONDS``."""
    when, episodes = _set_aside.get(_same_release_key(release_name or ''), (0, ()))
    return (bool(episodes) and time.monotonic() - when < _VERDICT_SECONDS
            and any(s == season and episode in (None, e) for s, e in episodes))


def _unchecked_shows(path_index):
    """Norms of the shows with a file from a release in
    ``_unchecked_releases``: which episode it holds is not sure enough to
    delete anything by."""
    if not _unchecked_releases:
        return set()
    unchecked = _unchecked_releases.copy()
    return {norm for (norm, _s, _e), path in path_index.items()
            if any(_same_release_key(part) in unchecked for part in path.split(os.sep))}


def _check_titles(folder_name, title, year, episodes):
    """Set aside the files whose name speaks against their number.

    Releases number some shows their own way, so a tag alone can put one
    episode's file on another's place.  With Sonarr's episode titles at hand,
    a file whose title fits another episode loses its number
    (``_wrong_title``), and one with ``_claims`` gets the claimed number when
    its title proves it.  Set aside means a placeholder number
    (``UNPLACED``): not linked, and the episode still counts as missing.

    Works from what ``_load_sonarr_titles`` fetched.  When that doesn't name
    the show's episodes, numbers stay as they are, but nothing is deleted by
    them (``_unchecked_shows``), and the link pass asks Sonarr itself and
    makes no link without an answer."""
    from utils.episode_numbering import UNPLACED, title_confirms
    release = _same_release_key(folder_name)
    if not any(k[1] < 1000 or '_claims' in i for k, i in episodes.items()):
        _set_aside.pop(release, None)
        _unchecked_releases.discard(release)
        return episodes
    listed, show_title, unchecked = None, title, False
    try:
        from utils.arr_client import get_download_service
        client, svc = get_download_service('show')
        if client and svc == 'sonarr':
            matches = _sonarr_series_named(_known_series, _norm_for_matching(title), year)
            if len(matches) == 1:
                show_title = matches[0].get('title') or title
                listed = (_episode_titles.get(matches[0]['id']) or (0, None))[1]
            # A Sonarr with no series at all manages none: nothing to check by.
            unchecked = not listed and _known_series != []
    except Exception as e:
        unchecked = True
        logger.warning("[library] Could not check the episode titles of %r: %s", title, e)
    if unchecked:
        _unchecked_releases.add(release)
    else:
        _unchecked_releases.discard(release)
    listed = listed or ()
    names = {(e.get('seasonNumber'), e.get('episodeNumber')): e.get('title') for e in listed}
    result, claims, wrong = {}, [], set()
    for key, info in episodes.items():
        if '_claims' in info:
            claims.append((key, info))
        elif key[0] and key[1] < 1000 and (
                _wrong_title(info.get('path') or info.get('file') or '',
                             key, listed, show_title)
                if listed else info.get('path') in _refused_files):
            logger.debug("[library] %r doesn't look like %s S%02dE%02d; not using it",
                         info.get('file'), title, *key)
            wrong.add(key)
            result[(key[0], UNPLACED + key[1])] = info
        else:
            result[key] = info
    for key, info in claims:
        info = dict(info)
        claimed = info.pop('_claims')
        info.pop('_own')
        proven = claimed not in result and title_confirms(
            info.get('file') or '', names.get(claimed), show_title)
        result[claimed if proven else key] = info
    wrong -= set(result)
    if wrong:
        _set_aside[release] = (time.monotonic(), wrong)
    else:
        _set_aside.pop(release, None)
    return result


def _identify_release(folder_name, title, year, episodes):
    """A release's ``(title, year, episodes)`` after ``_place_season_folder``
    and, for a release that numbers its own files, ``_check_titles``."""
    title, year, episodes = _place_season_folder(folder_name, title, year, episodes)
    if episodes and not _match_season_dir(folder_name):
        episodes = _check_titles(folder_name, title, year, episodes)
    return title, year, episodes


def _place_season_folder(folder_name, title, year, episodes):
    """Identify a release whose folder is named only "Season 2" by its files.

    Returns ``(title, year, episodes)`` — unchanged for any other folder,
    except that "Show Season S01-S10" loses its "Season" when every file is
    named "Show ...".
    The show is the one title every file name carries.  Such a pack may use
    TMDB's numbering, so with Sonarr managing shows its episodes are moved to
    Sonarr's numbers (``place_on_sonarr``); a file with no clear place keeps
    a placeholder number: never linked, but still known to be on debrid.
    When Sonarr can't confirm the show (unreachable, not tracked, two series
    of that name), the release stays "Season 2" and is never linked.
    """
    unchanged = (title, year, episodes)
    if not episodes:
        return unchanged
    short = _range_pack_title(folder_name, title)
    if short:
        named = {_norm_for_matching(_parse_folder_name(i.get('file') or '')[0])
                 for i in episodes.values()}
        return (short, year, episodes) if named == {_norm_for_matching(short)} else unchanged
    if not _match_season_dir(folder_name):
        return unchanged
    names = {k: i.get('file') or '' for k, i in episodes.items()}
    if any(not _EPISODE_ID_PATTERN.search(n) for n in names.values()):
        return unchanged
    parsed = [_parse_folder_name(n) for n in names.values()]
    norms = {_norm_for_matching(t) for t, _y in parsed}
    years = {y for _t, y in parsed if y}
    if len(norms) != 1 or not all(norms) or len(years) > 1:
        return unchanged
    norm = norms.pop()
    show_title = parsed[0][0]
    show_year = years.pop() if years else None
    if _match_season_dir(show_title) or _EPISODE_ID_PATTERN.search(show_title):
        return unchanged        # the files don't name a show either

    try:
        from utils.arr_client import get_download_service
        client, svc = get_download_service('show')
        if not client or svc != 'sonarr':
            # no other numbering to follow
            block_name = _season_folder_block_name(folder_name, show_title)
            return show_title, show_year, {
                k: dict(i, folder=block_name) for k, i in episodes.items()}
        matches = _sonarr_series_named(_get_sonarr_series_list(client), norm, show_year)
        if len(matches) != 1:
            return unchanged
        sonarr_episodes = _get_sonarr_episodes(client, matches[0]['id'])
        if not sonarr_episodes:
            return unchanged
        from utils.episode_numbering import UNPLACED, place_on_sonarr
        from utils.tmdb import get_cached_numbering
        placed = place_on_sonarr(names, sonarr_episodes,
                                 get_cached_numbering(matches[0].get('tmdbId')), show_title)
    except Exception as e:
        logger.warning("[library] Could not place the pack in %r (%s) on Sonarr's episodes: %s",
                       folder_name, show_title, e)
        return unchanged
    # 'folder' is what the UI's Block button blocks: "Season 2" alone would
    # block every show's.
    block_name = _season_folder_block_name(folder_name, show_title)
    result = {placed.get((sn, en), (sn, UNPLACED + en)): dict(info, folder=block_name)
              for (sn, en), info in episodes.items()}
    logger.debug("[library] Folder %r holds %s: %d of %d file(s) placed on Sonarr's episodes",
                 folder_name, show_title, len(placed), len(episodes))
    # Sonarr's own title: later steps match by it, not by alternate titles.
    series = matches[0]
    return (_YEAR_SUFFIX_RE.sub('', series.get('title') or '') or show_title,
            series.get('year') or show_year, result)


def _is_release_subdir(name, release_name):
    """*name* is a folder inside the release *release_name* that holds its
    episodes: a Season folder or a same-show subfolder."""
    return bool(_match_season_dir(name)) or _same_show_subdir(name, release_name)


# Plan 41 phase B.1 — TV markers beyond ``SxxExx``.  Without these,
# season packs (``S22.COMPLETE``), multi-season packs (``S01-S04``),
# and ``Season 3`` folders that don't carry per-episode markers in the
# folder name AND lack ``SxxExx``-tagged media inside (TB partial caches,
# delete-after-watch torrents) get bucketed as movies — Radarr then
# fields wasted lookups + gap-fill searches that loop indefinitely.
#
# Order matters: multi-season range FIRST (otherwise ``S01-S04`` would
# match the single-season form ``S01`` and over-report a single season).
# Each pattern has a negative lookahead/lookaround so ``SxxExx`` isn't
# double-counted by the season-only matcher (the ``SxxExx`` form is
# already handled by ``_EPISODE_PATTERN`` via ``_collect_episodes``).
_MULTI_SEASON_RANGE_PATTERN = re.compile(
    r'\bS(\d{1,2})\s*[-–]\s*S?(\d{1,2})\b', re.IGNORECASE,
)
_SEASON_ONLY_PATTERN = re.compile(
    r'\bS(\d{1,2})(?![Ee\d])', re.IGNORECASE,
)
_SEASON_WORD_PATTERN = re.compile(
    r'\bSeasons?\.?\s*(\d{1,2})\b', re.IGNORECASE,
)


def _merge_show_group(show_groups, key, title, year, episodes, path):
    """Merge a newly-discovered folder's data into the running show-group dict.

    Single source of truth used by BOTH ``_scan_mount`` (FUSE-mount
    branch) and ``_webdav_scan_mount`` (WebDAV PROPFIND branch).  Plan
    41 phase B second-pass reviewer fix-up — the two scan paths
    previously carried structurally-identical merge code that drifted
    out of lockstep when the path-swap heuristic was added: the
    fix landed in the FUSE branch but missed the WebDAV branch (the
    HOT path, since PROPFIND runs before FUSE fallback).  Lifting
    the merge into a helper means a future change to merge semantics
    updates both scan paths atomically.

    Semantics:
      - If ``key`` is not in ``show_groups``, insert a fresh entry.
      - Otherwise, union the incoming ``episodes`` dict into the
        stored one, preferring per-season higher ``_folder_ep_count``
        on key collisions (season-pack > individual-episode grabs) —
        except that a copy from a yearless release placed under a
        reboot-family show by inference (``_attributed_yearless``) never
        holds a slot against one of the show's own (``_displaces_copy``).
      - Swap ``path`` to the new folder when its episode count
        (``len(episodes)``) is strictly greater than the stored
        folder's BEFORE-merge count.  Empty marker (len 0) loses to
        any populated folder; equal counts keep the first-seen path
        for stability.  A folder placed only by inference never takes
        the path from the show's own folder, and the show's own (non-empty)
        folder takes it back from one (tracked by ``_path_inferred``).
      - Prefer the title carrying a year over a no-year title.  On
        no-year tie, prefer title-cased over lower-cased capitalisation.

    Mutates ``show_groups`` in place.  Returns nothing.
    """
    inferred = bool(episodes) and all(
        isinstance(i, dict) and i.get('_attributed_yearless') for i in episodes.values())
    if key not in show_groups:
        show_groups[key] = {
            'title': title,
            'year': year,
            'episodes': dict(episodes),
            'path': path,
        }
        if inferred:
            show_groups[key]['_path_inferred'] = True
        return

    existing = show_groups[key]['episodes']
    existing_count_before = len(existing)
    for ep_key, ep_info in episodes.items():
        if ep_key not in existing:
            existing[ep_key] = ep_info
        elif _displaces_copy(ep_info, existing[ep_key]):
            existing[ep_key] = ep_info
    # The card's path belongs to the show's own folders: a folder placed
    # only by inference never takes it, and one of the show's own takes it
    # back from such a folder.
    if not inferred and episodes and (len(episodes) > existing_count_before
                                      or show_groups[key].get('_path_inferred')):
        show_groups[key]['path'] = path
        show_groups[key].pop('_path_inferred', None)
    elif inferred and len(episodes) > existing_count_before and (
            show_groups[key].get('_path_inferred') or existing_count_before == 0):
        # Bigger inferred folder beats a smaller inferred one; any populated
        # folder beats an empty marker (as before).
        show_groups[key]['path'] = path
        show_groups[key]['_path_inferred'] = True
    if year and not show_groups[key]['year']:
        show_groups[key]['year'] = year
        show_groups[key]['title'] = title
    elif title[0:1].isupper() and not show_groups[key]['title'][0:1].isupper():
        show_groups[key]['title'] = title


def _show_collision_bases():
    """Bare show norms with 2+ distinct-TMDB same-title siblings.

    Fail-open: an empty set on any error restores the pre-fix bare-key
    grouping, matching the fail-open stance of the season-merge veto.
    """
    try:
        from utils.tmdb import get_yearless_collision_bases
        return get_yearless_collision_bases().get('shows', set())
    except Exception as e:
        logger.debug("[library] collision-base load failed: %s", e)
        return set()


def _displaces_copy(new, old):
    """Should episode copy *new* replace the already-held copy *old*?

    The bigger folder (a season pack) wins, except when exactly one of the
    two comes from a yearless release we only attributed to a reboot-family
    show by inference: that copy may fill a gap but never holds a slot
    against one of the show's own, whichever order the folders were
    scanned in (the prefer-debrid identity check refuses a yearless
    release, so letting it hold the slot would switch that off).  Two
    inferred copies, or two of the show's own, compare by folder size.
    """
    new_inferred = bool(new.get('_attributed_yearless'))
    old_inferred = bool(old.get('_attributed_yearless'))
    if new_inferred != old_inferred:
        return old_inferred
    return new.get('_folder_ep_count', 1) > old.get('_folder_ep_count', 1)


def _all_inferred(item):
    """True when every episode of the show item came from a yearless release
    placed under a reboot-family show by inference."""
    eps = item.get('_episodes')
    return bool(eps) and isinstance(eps, dict) and all(
        isinstance(i, dict) and i.get('_attributed_yearless') for i in eps.values())


def _show_group_key(title, year, collision_bases, episodes):
    """Return ``(group_key, year)`` for a scanned show folder.

    Non-collision titles keep the plain normalized key (the common case —
    zero behavior change).  Reboot-family titles get a year-qualified key
    (``icarly (2007)``) so the siblings never merge into one item.  A
    yearless release in a collision family is attributed by episode shape
    (the unique sibling whose cached episode list covers the release);
    when that fails it stays on the ambiguous bare key — downstream treats
    bare-key collision items as identity-unknown and excludes them from
    symlink creation rather than linking content into the wrong show.

    The release's file names break a tie the episode shape can't (their
    episode titles against each sibling's).  When a year is attributed this
    way, the caller's *episodes* dicts are marked ``_attributed_yearless``:
    those copies may fill gaps but never displace the show's own.
    """
    norm = _normalize_title(title)
    if norm not in collision_bases:
        return norm, year
    if not year:
        try:
            from utils.tmdb import resolve_show_year_by_episodes
            year = resolve_show_year_by_episodes(
                norm, episodes.keys(),
                files={k: (v or {}).get('file') for k, v in episodes.items()
                       if isinstance(v, dict)})
        except Exception as e:
            logger.debug("[library] episode-shape year resolve failed for %r: %s", norm, e)
            year = None
        if year:
            logger.debug(
                "[library] reboot family %r: yearless release attributed to "
                "(%s) by episode shape or titles", norm, year)
            for info in episodes.values():
                if isinstance(info, dict):
                    info['_attributed_yearless'] = True
    if year:
        return f"{norm} ({year})", year
    return norm, None


def _stamp_reboot_identity(item, key, collision_bases):
    """Mark a built show item with its reboot-family identity.

    ``_norm_key`` (year-qualified) when the group key was disambiguated;
    ``_ambiguous_reboot`` when the title is a collision base but the item
    couldn't be attributed to a sibling — symlink creation skips those.
    """
    if key != _normalize_title(item.get('title') or ''):
        item['_norm_key'] = key
    elif key in collision_bases:
        item['_ambiguous_reboot'] = True


def _detect_tv_marker(folder_name):
    """Return ``True`` when *folder_name* carries any TV-content marker.

    Recognises:
      - ``SxxExx`` per-episode tags (the canonical case).
      - ``Sxx`` season-only tags (``S22.COMPLETE``, ``S03.1080p``).
      - ``Sxx-Syy`` or ``Sxx-yy`` multi-season ranges (``S01-S04``).
      - ``Season N`` / ``Seasons N`` word form (``Season.3.``,
        ``Seasons 1``).

    Used as a secondary classification gate in ``_scan_mount`` when
    ``_collect_episodes`` returned empty — common on TB's flat layout
    when the pack folder names a season range but the files inside are
    still being cached, or when an indexer sanitises file names to drop
    the per-episode marker.  Pre-fix these folders bucketed as movies
    and produced cascading wasted Radarr API calls.
    """
    if not folder_name:
        return False
    if _EPISODE_PATTERN.search(folder_name):
        return True
    if _MULTI_SEASON_RANGE_PATTERN.search(folder_name):
        return True
    if _SEASON_ONLY_PATTERN.search(folder_name):
        return True
    if _SEASON_WORD_PATTERN.search(folder_name):
        return True
    return False


def _release_covers_season(release_name, season, episode):
    """Classify *release_name* against a (season, episode) recovery target.

    Returns ``'pack'`` when the name marks a season pack covering *season*
    (``S03``, ``S01-S04``, ``Season 3``, ``S22.COMPLETE``), ``'episode'``
    when it carries an exact ``SxxEyy`` tag for the target episode, and
    ``None`` for everything else — a different episode, a pack for another
    season, or a name with no TV marker at all (Torrentio series result
    lists are imdb-keyed and polluted with mislabeled uploads).

    The ``SxxEyy`` check runs FIRST: an episode tag also matches the
    season-only pattern's number, so without the early return a
    wrong-episode release (``S03E09`` when we want ``S03E02``) would
    misclassify as a season-3 pack.
    """
    if not release_name:
        return None
    m = _EPISODE_ID_PATTERN.search(release_name)
    if m:
        if int(m.group(1)) == season and int(m.group(2)) == episode:
            return 'episode'
        return None
    m = _MULTI_SEASON_RANGE_PATTERN.search(release_name)
    if m:
        lo, hi = int(m.group(1)), int(m.group(2))
        if lo > hi:
            lo, hi = hi, lo
        return 'pack' if lo <= season <= hi else None
    m = _SEASON_ONLY_PATTERN.search(release_name)
    if m:
        return 'pack' if int(m.group(1)) == season else None
    m = _SEASON_WORD_PATTERN.search(release_name)
    if m:
        return 'pack' if int(m.group(1)) == season else None
    return None


def _get_folder_mtime(path):
    """Return folder mtime as Unix timestamp, or 0 on failure."""
    try:
        return int(os.path.getmtime(path))
    except OSError as e:
        logger.debug(f"[library] Cannot stat {path}: {e}")
        return 0


def _fast_lane_synth_path(fast_mount, fast_folder, subparts):
    """A TorBox file's path in the fast lane: its parts in TorBox's WebDAV
    spelling ('&' dropped), or None when a part is unsafe once spelled so
    ('&..' becomes '..') or the path would leave its folder."""
    from utils.fast_lane_registry import _safe_component, webdav_name
    parts = [webdav_name(p) for p in subparts]
    if not parts or not all(_safe_component(p) for p in parts):
        return None
    folder = os.path.join(fast_mount, fast_folder)
    path = os.path.normpath(os.path.join(folder, *parts))
    return path if path.startswith(folder + os.sep) else None


def _parse_tb_timestamp(value):
    """Parse a TorBox ``created_at`` string to a Unix timestamp, or 0.

    TorBox returns ISO-8601 (``2024-01-15T12:34:56.000Z`` or with a
    ``+00:00`` offset).  Used to populate ``date_added`` for API-scanned
    TB items — better than the old FUSE-walk folder mtime, since it's the
    real torrent-add time rather than whenever rclone materialised the dir.
    """
    if not isinstance(value, str) or not value:
        return 0
    v = value.strip()
    if v.endswith('Z'):
        v = v[:-1] + '+00:00'
    try:
        return int(datetime.fromisoformat(v).timestamp())
    except (ValueError, TypeError):
        return 0


def _collect_episodes(folder_path):
    """Collect episode details from a torrent folder.

    Returns dict: {(season_num, ep_num): {'file': str, 'path': str, 'folder': str}}
    Handles both structured (Season X subdirs) and flat layouts (S01E01.mkv
    directly in folder), plus the tagged files of same-show subfolders —
    unless the release holds another show's folder or folders nested too
    deep to read (see ``_same_show_subdir_episodes``).
    """
    episodes = {}
    same_show = []
    other_dirs = []
    nested = False
    folder_name = os.path.basename(folder_path)
    try:
        with os.scandir(folder_path) as it:
            for entry in it:
                if entry.is_dir(follow_symlinks=False):
                    season_match = _match_season_dir(entry.name)
                    if not season_match:
                        if _same_show_subdir(entry.name, folder_name):
                            same_show.append((entry.name, _scandir_files(entry.path)))
                        else:
                            other_dirs.append(entry)
                        continue
                    season_num = int(season_match.group(1))
                    try:
                        with os.scandir(entry.path) as season_it:
                            for f in season_it:
                                if not f.is_file(follow_symlinks=False):
                                    # A folder inside a Season folder isn't read:
                                    # it blocks same-show credit whatever it
                                    # holds — stricter than the WebDAV/API
                                    # buckets, which flag only nested video
                                    # (_note_deep_media); erring safe.
                                    if (f.is_dir(follow_symlinks=False)
                                            and not _is_junk_folder(f.name)):
                                        nested = True
                                    continue
                                ext = os.path.splitext(f.name)[1].lower()
                                if ext not in MEDIA_EXTENSIONS:
                                    continue
                                ep_match = _EPISODE_ID_PATTERN.search(f.name)
                                if ep_match:
                                    key = (int(ep_match.group(1)), int(ep_match.group(2)))
                                else:
                                    # File in Season dir but no S##E## in name — assign sequential
                                    key = (season_num, len(episodes) + 1000)
                                try:
                                    sz = f.stat(follow_symlinks=False).st_size
                                except OSError:
                                    sz = 0
                                episodes[key] = {'file': f.name, 'path': f.path, 'size_bytes': sz, 'folder': folder_name}
                    except (PermissionError, OSError):
                        pass
                elif entry.is_file(follow_symlinks=False):
                    ext = os.path.splitext(entry.name)[1].lower()
                    if ext in MEDIA_EXTENSIONS:
                        ep_match = _EPISODE_ID_PATTERN.search(entry.name)
                        if ep_match:
                            key = (int(ep_match.group(1)), int(ep_match.group(2)))
                            try:
                                sz = entry.stat(follow_symlinks=False).st_size
                            except OSError:
                                sz = 0
                            episodes[key] = {'file': entry.name, 'path': entry.path, 'size_bytes': sz, 'folder': folder_name}
    except (PermissionError, OSError, FileNotFoundError):
        pass
    # Rejected subfolders are read only when same-show ones exist (no extra
    # FUSE I/O for ordinary releases).
    if same_show and not nested and not any(
            _foreign_subdir(d.name, _scandir_files(d.path)) for d in other_dirs):
        for key, info in _same_show_subdir_episodes(same_show, folder_name).items():
            episodes.setdefault(key, info)
    return episodes


# Stands in for a folder _scandir_files doesn't, or can't, read.
_NESTED_FOLDER = 'nested-folder.mkv'


def _scandir_files(path):
    """``(name, size, path)`` of the regular files directly in *path*.  An
    unreadable folder, or one holding a non-junk folder (whose contents this
    doesn't read), holds a ``_NESTED_FOLDER`` entry, so the same-show pass
    treats it as not understood rather than as empty."""
    out = []
    try:
        with os.scandir(path) as it:
            for f in it:
                if f.is_dir(follow_symlinks=False):
                    if not _is_junk_folder(f.name):
                        out.append((_NESTED_FOLDER, 0, f.path))
                    continue
                if f.is_file(follow_symlinks=False):
                    try:
                        sz = f.stat(follow_symlinks=False).st_size
                    except OSError:
                        sz = 0
                    out.append((f.name, sz, f.path))
    except OSError:
        return [(_NESTED_FOLDER, 0, path)]
    return out


def _find_largest_movie_video(mount_dir):
    """Return ``(relpath, size)`` of the largest video file in a movie folder.

    Searches the top level first and only descends one level of
    subdirectories when the top level holds no video — some torrents nest
    the feature inside a release-named subfolder. The descent skips
    ``_SKIP_FOLDERS`` (sample/extras/featurettes/subs/...), the same set
    scan-time detection skips, so a featurette isn't picked as the feature.
    This mirrors the one-level depth scan-time movie detection uses, so a
    movie that was *detected* as on-debrid can also be *symlinked*.

    ``relpath`` is relative to *mount_dir* (may contain a subdir component).
    Returns ``(None, -1)`` when no video is found.
    """
    try:
        with os.scandir(mount_dir) as it:
            entries = list(it)
    except OSError:
        return None, -1
    best_rel = None
    best_size = -1
    for entry in entries:
        if os.path.splitext(entry.name)[1].lower() not in MEDIA_EXTENSIONS:
            continue
        try:
            if not entry.is_file(follow_symlinks=True):
                continue
            sz = entry.stat().st_size
        except OSError:
            sz = 0
        if sz > best_size:
            best_size = sz
            best_rel = entry.name
    if best_rel is not None:
        return best_rel, best_size
    # No top-level video — descend one level (nested-folder torrents).
    # Skip extras/sample/subtitle subdirs (same set scan-time detection
    # skips) so a featurette or sample isn't mistaken for the feature.
    for entry in entries:
        if entry.name.lower() in _SKIP_FOLDERS:
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        try:
            with os.scandir(entry.path) as sub:
                for f in sub:
                    if os.path.splitext(f.name)[1].lower() not in MEDIA_EXTENSIONS:
                        continue
                    try:
                        if not f.is_file(follow_symlinks=True):
                            continue
                        sz = f.stat().st_size
                    except OSError:
                        sz = 0
                    if sz > best_size:
                        best_size = sz
                        best_rel = os.path.join(entry.name, f.name)
        except OSError:
            continue
    return best_rel, best_size


def _mount_has_content(mount_real, flat=False):
    """Return True iff *mount_real* looks like a live, populated debrid mount.

    A missing or stalled/throttled FUSE mount makes ``os.path.exists`` return
    False for every path under it — which the symlink-cleanup pass would read
    as "all targets gone" and mass-delete valid symlinks.  This guard biases
    toward safety: when a mount can't be confirmed populated, callers must
    skip deletion for symlinks routed to it.

    The RD/Zurg mount is categorized (``movies/``, ``shows/``, ``anime/``);
    Zurg category stubs can persist when all content is gone, so "healthy"
    means at least one category dir is non-empty.  The TorBox mount is flat
    (no category dirs), so a non-empty top-level listing is the strongest
    signal available — pass ``flat=True`` for it.
    """
    try:
        if not os.path.isdir(mount_real) or not os.listdir(mount_real):
            return False
        if flat:
            return True
        # Single source of truth for the category set, shared with the
        # verify_symlinks guard and the blackhole scanner.
        from utils.blackhole import MOUNT_CATEGORIES
        return any(
            os.path.isdir(os.path.join(mount_real, c))
            and os.listdir(os.path.join(mount_real, c))
            for c in MOUNT_CATEGORIES
        )
    except OSError:
        return False


def _target_missing(path):
    """True only when the filesystem says *path* isn't there.  Any other error
    (a dropped mount's ENOTCONN, a throttled read's EIO) says nothing about
    the file, whereas ``os.path.exists`` reports those as missing too."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _absolute_target(link):
    """Where *link* points, relative targets made absolute."""
    target = os.readlink(link)
    if os.path.isabs(target):
        return target
    return os.path.normpath(os.path.join(os.path.dirname(link), target))


def link_target_gone(check_path, mount_answers_now):
    """Whether a link's target may be treated as gone, asked right before the
    link is deleted.

    Returns ``True`` (gone), ``False`` (there, or can't tell) or ``None`` (its
    mount no longer answers, or zurgarr is shutting down — the caller must
    stop deleting that mount's links).  A mount can drop in the middle of a
    pass, which makes every target look missing, so a health check from the
    start of the pass isn't enough.  The target is looked up again after the
    health check in case the mount went away and came back in between.
    """
    from utils.processes import is_shutting_down
    if not _target_missing(check_path):
        return False
    if is_shutting_down() or not mount_answers_now():
        return None
    return _target_missing(check_path)


def _build_season_data(episodes_dict, default_source='debrid'):
    """Build sorted season_data list from an episodes dict.

    Args:
        episodes_dict: {(season_num, ep_num): {'file': str, ...}}
        default_source: source label for episodes without explicit 'source' key

    Returns: list of season dicts sorted by season number, episodes sorted within.
    """
    by_season = {}
    for (season_num, ep_num), info in episodes_dict.items():
        if season_num not in by_season:
            by_season[season_num] = []
        ep = {
            'number': ep_num,
            'file': info['file'],
            'source': info.get('source', default_source),
        }
        ep['quality'] = parse_quality(info['file'])
        ep['size_bytes'] = info.get('size_bytes', 0)
        # 'both'-sourced episodes keep debrid's folder (see merge at ~L1278),
        # so blocking targets the debrid release the user saw — not the local dir.
        folder = info.get('folder')
        if folder:
            ep['folder'] = folder
        by_season[season_num].append(ep)

    result = []
    for snum in sorted(by_season.keys()):
        eps = sorted(by_season[snum], key=lambda e: e['number'])
        result.append({
            'number': snum,
            'episode_count': len(eps),
            'episodes': eps,
        })
    return result


def _get_movie_quality_from_folder(folder_path):
    """Find the primary media file in a movie folder and parse its quality + size.

    Returns (quality_dict, size_bytes) for the largest media file found.
    """
    best_file = None
    best_size = 0
    try:
        with os.scandir(folder_path) as it:
            for entry in it:
                if not entry.is_file(follow_symlinks=True):
                    continue
                ext = os.path.splitext(entry.name)[1].lower()
                if ext not in MEDIA_EXTENSIONS:
                    continue
                try:
                    sz = entry.stat(follow_symlinks=True).st_size
                except OSError:
                    sz = 0
                if sz > best_size or best_file is None:
                    best_file = entry.name
                    best_size = sz
    except (PermissionError, OSError):
        pass
    if best_file:
        return parse_quality(best_file), best_size
    return {'resolution': None, 'source': None, 'codec': None, 'hdr': None, 'label': None}, 0


def _get_movie_quality_from_webdav(contents):
    """Find the primary media file from WebDAV folder contents and parse its quality + size.

    Returns (quality_dict, size_bytes) for the largest media file found.
    Also checks subdirectories since some movie torrents nest the file.
    """
    best_file = None
    best_size = 0
    for fname, fsize, _fpath in contents.get('files', []):
        ext = os.path.splitext(fname)[1].lower()
        if ext not in MEDIA_EXTENSIONS:
            continue
        if fsize > best_size or best_file is None:
            best_file = fname
            best_size = fsize
    for _subdir, files in contents.get('season_files', {}).items():
        for fname, fsize, _fpath in files:
            ext = os.path.splitext(fname)[1].lower()
            if ext not in MEDIA_EXTENSIONS:
                continue
            if fsize > best_size or best_file is None:
                best_file = fname
                best_size = fsize
    if best_file:
        return parse_quality(best_file), best_size
    return {'resolution': None, 'source': None, 'codec': None, 'hdr': None, 'label': None}, 0


def _count_show_content(show_path):
    seen_seasons = set()
    episodes = 0
    flat_episodes = 0
    try:
        with os.scandir(show_path) as it:
            for entry in it:
                if entry.is_dir(follow_symlinks=False):
                    season_match = _match_season_dir(entry.name)
                    if season_match:
                        # Dedupe by season number — "Season 01" and a
                        # legacy "S01 Bluray" sibling are one season.
                        seen_seasons.add(int(season_match.group(1)))
                        try:
                            with os.scandir(entry.path) as season_it:
                                for file_entry in season_it:
                                    if file_entry.is_file(follow_symlinks=False):
                                        ext = os.path.splitext(file_entry.name)[1].lower()
                                        if ext in MEDIA_EXTENSIONS:
                                            episodes += 1
                        except (PermissionError, OSError):
                            pass
                elif entry.is_file(follow_symlinks=False):
                    # Count flat episode files (e.g., S03E01.mkv directly in folder)
                    ext = os.path.splitext(entry.name)[1].lower()
                    if ext in MEDIA_EXTENSIONS and _EPISODE_PATTERN.search(entry.name):
                        flat_episodes += 1
    except (PermissionError, OSError, FileNotFoundError):
        pass

    seasons = len(seen_seasons)
    # If no Season subdirs but flat episode files exist, report as 1 season
    if seasons == 0 and flat_episodes > 0:
        seasons = 1
        episodes = flat_episodes

    return seasons, episodes


def _discover_mount():
    from utils import boot_layout
    mount_name = boot_layout.rclone_mount_name()   # the running mount's name
    if mount_name:
        candidate = os.path.join('/data', mount_name)
        if os.path.isdir(candidate):
            for marker in ('__all__', 'movies', 'shows'):
                if os.path.isdir(os.path.join(candidate, marker)):
                    logger.debug(f"[library] Discovered mount via RCLONE_MOUNT_NAME: {candidate}")
                    return candidate

    blackhole_mount = os.environ.get('BLACKHOLE_RCLONE_MOUNT', '').strip()
    if blackhole_mount and os.path.isdir(blackhole_mount):
        for marker in ('__all__', 'movies', 'shows'):
            if os.path.isdir(os.path.join(blackhole_mount, marker)):
                logger.debug(f"[library] Discovered mount via BLACKHOLE_RCLONE_MOUNT: {blackhole_mount}")
                return blackhole_mount

    if os.path.isdir('/data'):
        for marker in ('__all__', 'movies', 'shows'):
            if os.path.isdir(os.path.join('/data', marker)):
                logger.debug("[library] Discovered mount at /data fallback")
                return '/data'

    return None


def _discover_zurg_url(mount_path):
    """Map a discovered rclone mount path back to the corresponding Zurg URL.

    Zurg stores its port in env vars ZURG_PORT_RealDebrid / ZURG_PORT_AllDebrid.
    When both providers are configured, mount names get _RD / _AD suffixes.
    """
    mount_name = os.path.basename(mount_path) if mount_path else ''
    rd_port = os.environ.get('ZURG_PORT_RealDebrid', '').strip()
    ad_port = os.environ.get('ZURG_PORT_AllDebrid', '').strip()

    if mount_name.endswith('_RD') and rd_port:
        return f'http://localhost:{rd_port}'
    if mount_name.endswith('_AD') and ad_port:
        return f'http://localhost:{ad_port}'
    # Single provider — use whichever port is set
    if rd_port:
        return f'http://localhost:{rd_port}'
    if ad_port:
        return f'http://localhost:{ad_port}'
    return None


def _get_zurg_auth():
    """Zurg WebDAV login — the one Zurg is running with (set at container
    start; a change in Settings applies at the next restart)."""
    from utils import boot_layout
    user = boot_layout.setting_at_start('ZURG_USER')
    password = boot_layout.setting_at_start('ZURG_PASS')
    return (user, password) if user and password else None


def _delivered_hashes(since):
    """Lowercase info hashes zurgarr delivered: every usable torrent on a
    configured debrid account (not one the provider expired, reported
    missing or errored — ``dead_only_hashes``), plus grabs the blackhole
    swapped for a TorBox alternative since epoch *since*.  None when an
    account can't be listed."""
    from utils import search as _search
    from utils import history as _hist
    out = set()
    for svc in _search.list_configured_services():
        svc_key = _search._resolve_service_key(svc)
        # A copy the provider expired (or reported missing) delivers nothing.
        # Asked first: its listing also fills _existing_hashes' cache.
        dead = _search.dead_only_hashes(svc, svc_key)
        have = _search._existing_hashes(svc, svc_key)
        if have is None:
            return None
        out |= have - dead
    start = datetime.fromtimestamp(since, timezone.utc).isoformat(timespec='seconds')
    for e in _hist.events_since(start):
        meta = e.get('meta') or {}
        if meta.get('cause') == 'tb_cached_alt_grabbed' and meta.get('rejected_info_hash'):
            out.add(str(meta['rejected_info_hash']).strip().lower())
    return out


def _iso_epoch(value):
    """An arr ISO timestamp ("2026-10-28T20:01:16Z") as epoch seconds, or None."""
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except (TypeError, ValueError):
        return None


_NEW_REQUEST_FIRST_S = 24 * 3600


def _new_requests_first(targets):
    """Stable-sort Wanted targets so titles added to Sonarr/Radarr in the
    last day go first: the pass adds only a couple per run, and a new
    request is never-played (Tautulli puts those last) by definition."""
    now = time.time()

    def recent(t):
        added = (t[1] or {}).get('_added')
        return added is not None and now - added <= _NEW_REQUEST_FIRST_S
    return sorted(targets, key=lambda t: 0 if recent(t) else 1)


def _arr_downloading(arr_id, busy):
    """True when the arr already has a download for this ghost (*arr_id*
    in *busy*), or that couldn't be told (*busy* None — fail closed: a
    skipped recovery costs one scan, a false one a second debrid copy)."""
    if arr_id is None:
        return False
    return busy is None or arr_id in busy


def _arr_imdb_id(item):
    """The imdb_id a Wanted ghost got from Radarr/Sonarr, else None.

    The arr's id is the identity it imports against, and a just-requested
    title isn't in the TMDB cache yet — without it the Wanted recovery pass
    skips the title until a later scan.  Only ghosts carry one into
    enrichment (today just Radarr's — Sonarr ghosts are injected after
    enrichment); on-disk items always take the cache's.
    """
    if item.get('source') != 'wanted':
        return None
    return item.get('imdb_id') or None


def _enrich_with_tmdb_cache(movies, shows, _shared_tmdb_cache=None):
    """Attach cached TMDB poster/status data to library items for grid cards.

    Performs a single bulk cache lookup (no API calls).  Items without
    cached data get None fields, except a wanted ghost's arr-supplied
    ``imdb_id`` (see ``_arr_imdb_id``).  Triggers background population
    for uncached items.

    When a TMDB hit yields a canonical title that differs from the parsed
    folder title (e.g. multi-language torrent folders that bundle both
    titles), the item's `title` is replaced with the canonical TMDB title
    so the UI shows a clean name.  Returns a list of (old_norm, new_norm)
    rename pairs so the caller can wire them into the scanner's alias map,
    keeping disk-stored prefs/pending lookups working.

    Args:
        movies, shows: lists of library items to enrich in place.
        _shared_tmdb_cache: optional pre-loaded TMDB cache dict from the
            caller.  When provided, skips the per-call disk read AND
            ensures the merge step and the enrichment step see the same
            cache snapshot — without that consistency, a populate-cache
            write between the two loads could leave a parser-junk
            debrid item un-merged at merge-time and renamed at
            enrichment-time, surfacing as a transient duplicate row.
    """
    try:
        from utils.tmdb import get_cached_posters, background_populate_cache, find_show_by_season
    except ImportError:
        for item in movies:
            item['poster_url'] = None
            item['tmdb_status'] = None
            item['imdb_id'] = _arr_imdb_id(item)
        for item in shows:
            item['poster_url'] = None
            item['tmdb_status'] = None
            item['imdb_id'] = _arr_imdb_id(item)
            item['total_episodes'] = None
            item['missing_episodes'] = None
        return []

    all_items = [
        {'title': m['title'], 'year': m.get('year'), 'type': 'movie'}
        for m in movies
    ] + [
        {'title': s['title'], 'year': s.get('year'), 'type': 'show'}
        for s in shows
    ]

    cached = get_cached_posters(all_items)

    # Pre-load full TMDB cache once for the canonical-prefix fallback
    # below.  Used when get_cached_posters returns no match for an item
    # because its parsed title carries extra junk (actor name, genre
    # tag) that prevents direct cache key lookup — the resolver bridges
    # parsed-folder-name to the canonical TMDB entry.  When the caller
    # already loaded the cache (the merge step in _scan_read does), we
    # reuse that snapshot so both phases see consistent state.
    if _shared_tmdb_cache is not None:
        _full_tmdb_cache = _shared_tmdb_cache
    else:
        try:
            from utils import tmdb as _tmdb_mod
            with _tmdb_mod._cache_lock:
                _full_tmdb_cache = _tmdb_mod._load_cache()
        except Exception as e:
            logger.debug("[library] full TMDB cache load for enrichment failed: %s", e)
            _full_tmdb_cache = {}

    def _resolve_canonical_info(item, is_tv):
        """When direct cache lookup misses, try the prefix resolver and
        rebuild a get_cached_posters-shaped info dict from the matched
        cache entry.  Returns the info dict on hit, None on miss.
        """
        parsed_t = item.get('_parsed_title') or item.get('title') or ''
        yr = item.get('year')
        canonical = _find_canonical_tmdb_via_prefix(
            parsed_t, yr, is_tv=is_tv, _tmdb_cache=_full_tmdb_cache,
        )
        if not canonical:
            return None
        # Re-query get_cached_posters with the canonical title — produces
        # the exact same shape get_cached_posters returns for direct hits,
        # so _maybe_rename and downstream code see a consistent dict.
        # ``yr`` is the debrid item's parsed year; if it diverges from the
        # canonical TMDB release year (off-by-one is common around
        # festival vs wide-release dates), the year-qualified key misses
        # but the yearless fallback below recovers it because
        # get_cached_posters stores info under both keys — except for a
        # reboot-family title, whose bare key is never published (it
        # would be some sibling's identity); that item is queued instead.
        try:
            recheck = get_cached_posters([{
                'title': canonical['title'],
                'year': yr,
                'type': 'show' if is_tv else 'movie',
            }])
        except Exception:
            return None
        canon_norm = _normalize_title(canonical['title'])
        info = (recheck.get(f"{canon_norm} ({yr})" if yr else canon_norm)
                or recheck.get(canon_norm))
        # Asking by title can answer with another entry of that name.
        if info and info.get('tmdb_id') and info['tmdb_id'] != canonical['tmdb_id']:
            return None
        return info

    uncached = []
    renames = []  # list of (old_norm, new_norm)

    def _names_another_show(item, info, section, new_norm):
        """Whether the canonical title is already another title's own name:
        TMDB calls "Alone UK" just "Alone", as it does the US show."""
        if not info.get('tmdb_id'):
            return False
        entries = _full_tmdb_cache.get(section) or {}
        if section == 'shows':
            # shows are keyed by title alone from here on, whatever the year
            keys = [k for k in entries if _BARE_YEAR_RE.sub('', k) == new_norm]
        else:
            yr = item.get('year')
            keys = [f"{new_norm} ({yr})" if yr else new_norm]
        ids = {entries[k].get('tmdb_id') for k in keys if isinstance(entries.get(k), dict)}
        return bool(ids - {None, info['tmdb_id']})

    def _maybe_rename(item, info, section):
        """Replace item['title'] with the canonical TMDB title when it
        differs — unless that is another title's name: everything after
        this step (cards, episode paths, Sonarr/Radarr) goes by title, and
        would mix the two.  Stashes the original parsed title in `_parsed_title` so
        downstream code that needs to match against parsed-name-keyed state
        (debrid filenames, TMDB cache, path_index) can still find it.
        Records the (old_norm, new_norm) pair for alias bookkeeping.
        """
        parsed_title = (item.get('title') or '').strip()
        if not parsed_title:
            return  # nothing meaningful to rename from
        canonical = (info.get('title') or '').strip()
        if not canonical or canonical == parsed_title:
            return
        old_norm = _normalize_title(parsed_title)
        new_norm = _normalize_title(canonical)
        if not old_norm or not new_norm:
            return  # never alias under an empty key — would pollute the map
        if old_norm != new_norm and _names_another_show(item, info, section, new_norm):
            return
        # Preserve the parsed title BEFORE overwriting so downstream lookups
        # (find_torrents_by_title, TMDB cache by parsed-folder key, etc.)
        # can still resolve the original.
        item['_parsed_title'] = parsed_title
        item['title'] = canonical
        if old_norm == new_norm:
            return  # display changed but normalize key didn't — no alias needed
        item['_title_tmdb_id'] = info.get('tmdb_id')
        renames.append((old_norm, new_norm))

    for movie in movies:
        key = _normalize_title(movie['title'])
        yr = movie.get('year')
        info = cached.get(f"{key} ({yr})" if yr else key) or cached.get(key)
        if not info:
            # Direct lookup missed — try the canonical-prefix fallback so
            # parser-junk titles like "Gattaca Ethan Hawke Sci Fi" still
            # get renamed to the canonical TMDB title and pick up posters.
            info = _resolve_canonical_info(movie, is_tv=False)
        if info:
            _maybe_rename(movie, info, 'movies')
            movie['poster_url'] = info['poster_url'] or None
            movie['tmdb_status'] = info.get('tmdb_status') or None
            movie['imdb_id'] = _arr_imdb_id(movie) or info.get('imdb_id') or None
        else:
            movie['poster_url'] = None
            movie['tmdb_status'] = None
            movie['imdb_id'] = _arr_imdb_id(movie)
            uncached.append({'title': movie['title'], 'year': movie.get('year'), 'type': 'movie'})

    for show in shows:
        key = _normalize_title(show['title'])
        yr = show.get('year')
        info = cached.get(f"{key} ({yr})" if yr else key) or cached.get(key)
        if not info:
            # Symmetric with the movies branch.
            info = _resolve_canonical_info(show, is_tv=True)
        if info:
            # Season-aware validation: if the show has seasons beyond what
            # the cached TMDB entry covers, the cache may have matched the
            # wrong show (e.g. "Daredevil" S03 hitting "Born Again" which
            # only has S01-S02 instead of Netflix's "Marvel's Daredevil").
            show_max = max(
                (s['number'] for s in show.get('season_data', []) if s.get('number')),
                default=0,
            )
            cached_max = info.get('max_cached_season', 0)
            if show_max > 0 and cached_max < show_max:
                better = find_show_by_season(key, show_max, yr)
                if better and better.get('max_cached_season', 0) >= show_max:
                    info = better
            _maybe_rename(show, info, 'shows')
            show['poster_url'] = info['poster_url'] or None
            show['tmdb_status'] = info.get('tmdb_status') or None
            show['imdb_id'] = _arr_imdb_id(show) or info.get('imdb_id') or None
            total = info.get('total_episodes') or 0
            show['total_episodes'] = total if total > 0 else None
            have = show.get('episodes', 0)
            show['missing_episodes'] = max(0, total - have) if total > 0 else None
        else:
            show['poster_url'] = None
            show['tmdb_status'] = None
            show['imdb_id'] = _arr_imdb_id(show)
            show['total_episodes'] = None
            show['missing_episodes'] = None
            uncached.append({'title': show['title'], 'year': show.get('year'), 'type': 'show'})

    if uncached:
        background_populate_cache(uncached)

    return renames


# Scan-scoped cache for Sonarr's series list.  ``_scan_read`` fetches
# once and the same read-phase pass is also reused by ``_scan_effects``
# (via ``_create_debrid_symlinks``) so the scanner doesn't round-trip
# Sonarr twice per cycle.  TTL is deliberately short — long enough to
# span one scan (read → effects takes seconds) but short enough that
# back-to-back manual refreshes get fresh data.
_SONARR_SERIES_TTL = 120
_sonarr_series_cache = {'data': None, 'ts': 0.0}
_sonarr_series_lock = threading.Lock()

# Radarr full-movie-list cache, mirroring the Sonarr posture above. Used
# by _apply_radarr_wanted_movies to inject monitored-but-no-file movies
# into the library data as "ghost" entries so they surface in the Wanted
# view. Same TTL — short enough that a manual rescan picks up changes,
# long enough to span a single scan_read pass without re-hitting Radarr.
_RADARR_MOVIES_TTL = 120
_radarr_movies_cache = {'data': None, 'ts': 0.0}
_radarr_movies_lock = threading.Lock()


def expire_arr_lists():
    """Make the next read fetch Sonarr's and Radarr's lists afresh — a
    title the arr added seconds ago (a new request whose grab was just
    turned down) must be in the scan's read, not missing from a list
    cached up to ``_RADARR_MOVIES_TTL`` earlier."""
    with _sonarr_series_lock:
        _sonarr_series_cache['ts'] = 0.0
    with _radarr_movies_lock:
        _radarr_movies_cache['ts'] = 0.0
    with _sonarr_episodes_lock:
        _sonarr_episodes_cache.clear()


# Sonarr episode lists by series id, ``(fetched at, list or None on failure)``,
# shared by the mount scans, gap-fill and Wanted recovery.
_SONARR_EPISODES_TTL = 120
_SONARR_EPISODES_MAX_FAILURES = 2
_sonarr_episodes_cache = {}
_sonarr_episodes_lock = threading.Lock()


def _get_sonarr_episodes(client, series_id):
    """A series' episodes from Sonarr, or None when it didn't answer.  Kept
    for ``_SONARR_EPISODES_TTL`` seconds, failures too; once that many series
    failed (``_SONARR_EPISODES_MAX_FAILURES``) Sonarr counts as down and no
    other is asked for, so a hung Sonarr can't cost a scan one timeout per
    show."""
    now = time.monotonic()
    with _sonarr_episodes_lock:
        for sid in [sid for sid, (ts, _e) in _sonarr_episodes_cache.items()
                    if now - ts >= _SONARR_EPISODES_TTL]:
            del _sonarr_episodes_cache[sid]
        if series_id in _sonarr_episodes_cache:
            return _sonarr_episodes_cache[series_id][1]
        if (sum(e is None for _ts, e in _sonarr_episodes_cache.values())
                >= _SONARR_EPISODES_MAX_FAILURES):
            return None
    try:
        episodes = client.get_episodes(series_id, strict=True) or []
    except Exception as e:
        logger.warning("[library] Sonarr episode list for series %s unavailable: %s",
                       series_id, e)
        episodes = None
    with _sonarr_episodes_lock:
        _sonarr_episodes_cache[series_id] = (time.monotonic(), episodes)
    return episodes


def _get_radarr_movies_list(client, force_refresh=False):
    """Fetch Radarr's full movie list with a short TTL cache.

    Returns the raw movie list on success, ``None`` on fetch failure, or
    ``[]`` when Radarr returns an empty library. Mirrors
    ``_get_sonarr_series_list``.
    """
    now = time.monotonic()
    with _radarr_movies_lock:
        if not force_refresh:
            cached = _radarr_movies_cache.get('data')
            ts = _radarr_movies_cache.get('ts', 0.0)
            if cached is not None and (now - ts) < _RADARR_MOVIES_TTL:
                return cached
    try:
        movie_list = client.get_all_movies() or []
    except Exception as e:
        logger.warning(f"[library] Could not fetch Radarr movies: {e}")
        return None
    with _radarr_movies_lock:
        _radarr_movies_cache['data'] = movie_list
        _radarr_movies_cache['ts'] = now
    return movie_list


def _get_sonarr_series_list(client, force_refresh=False):
    """Fetch Sonarr's full series list with a short TTL cache.

    Returns the raw series list on success, ``None`` on fetch failure, or
    ``[]`` when Sonarr returns an empty library.  Caches the result under
    a process-wide lock so concurrent callers share one HTTP round-trip.
    """
    now = time.monotonic()
    with _sonarr_series_lock:
        if not force_refresh:
            cached = _sonarr_series_cache.get('data')
            ts = _sonarr_series_cache.get('ts', 0.0)
            if cached is not None and (now - ts) < _SONARR_SERIES_TTL:
                return cached
    try:
        series_list = client.get_all_series() or []
    except Exception as e:
        logger.warning(f"[library] Could not fetch Sonarr series: {e}")
        return None
    with _sonarr_series_lock:
        _sonarr_series_cache['data'] = series_list
        _sonarr_series_cache['ts'] = now
    return series_list


_PAREN_YEAR_SUFFIX = re.compile(r'\s*\(\d{4}\)\s*$')


def arr_title_maps(entries, client, is_tv):
    """Index a Sonarr series list / Radarr movie list for ``_match_arr_entry``.

    Returns ``(by lowercase title, by _norm_for_matching key, by TMDB id)``,
    all mapping to the same per-entry info dict (``title``, ``year``,
    ``family`` — how many entries share the title without its year —
    ``folder``, ``path``, ``id``, ``tmdb_id``, ``client``; plus ``tvdb_id``
    for series and ``has_file`` for movies).  The TMDB map backs the cascade's fallback when
    torrent titles differ from TMDB titles ("F1 The Movie" vs "F1",
    "Special Ops Lioness" vs "Lioness").
    """
    by_title, by_norm, by_tmdb = {}, {}, {}
    family = {}
    for e in entries or []:
        k = _norm_for_matching(_PAREN_YEAR_SUFFIX.sub('', e.get('title') or ''))
        if k:
            family[k] = family.get(k, 0) + 1
    for e in entries or []:
        t = e.get('title') or ''
        if not t:
            continue
        p = e.get('path') or ''
        info = {
            'title': t,
            'year': e.get('year'),
            'family': family.get(_norm_for_matching(_PAREN_YEAR_SUFFIX.sub('', t)), 1),
            'folder': os.path.basename(os.path.normpath(p)) if p else '',   # Radarr may store '…/X (2022)/'
            'path': p,
            'id': e.get('id'),
            'tmdb_id': e.get('tmdbId'),
            'client': client,
            'runtime': e.get('runtime'),
        }
        if is_tv:
            info['tvdb_id'] = e.get('tvdbId')
        else:
            info['has_file'] = bool(e.get('hasFile'))
        by_title[t.lower()] = info
        nk = _norm_for_matching(t)
        if nk and nk not in by_norm:
            by_norm[nk] = info
    for info in by_title.values():
        if info.get('tmdb_id'):
            by_tmdb[info['tmdb_id']] = info
    return by_title, by_norm, by_tmdb


# Plex's local-extras file suffixes ("Film (2020)-trailer.mkv" — hyphen
# only, so "The Big Short.mkv" is still a film) plus a scene sample's
# trailing ".sample" token — a file named like this is never the film.
_EXTRAS_FILE_RE = re.compile(
    r'-(?:trailer|sample|featurette|behindthescenes|deleted|interview|scene'
    r'|short|other)$|[._ ]sample$', re.IGNORECASE)


def _has_real_media_file(path):
    """True when *path* holds a non-empty media file that is not a link and
    not an extra (trailer, sample, featurette...).

    The strict "real local copy" test behind deletion guards: a symlink —
    debrid or otherwise — never counts, and a folder that can't be read
    counts as holding nothing (unknown must never mean "safe to delete").
    """
    try:
        with os.scandir(path) as it:
            for e in it:
                stem, ext = os.path.splitext(e.name)
                if (ext.lower() in MEDIA_EXTENSIONS
                        and not _EXTRAS_FILE_RE.search(stem)
                        and not _is_extras_release(stem)
                        and e.is_file(follow_symlinks=False)
                        and e.stat(follow_symlinks=False).st_size > 0):
                    return True
    except OSError:
        return False
    return False


def _movie_names(movie, alias_norms):
    """A movie entry's normalized titles — canonical and debrid-parsed —
    plus every alias the scan recorded for either (aliases aren't
    transitive, so each name's own aliases are added)."""
    names = {_normalize_title(movie.get('title') or ''),
             _normalize_title(movie.get('_parsed_title') or '')} - {''}
    out = set(names)
    for n in names:
        out |= set(alias_norms.get(n, ()))
    return out


def _movie_local_copy_problem(movie, accept, year=None, alias_norms=None):
    """Why one library movie entry does NOT vouch for a real local copy of
    the film named by *accept* (normalized titles) and *year*, or None when
    it does — lock-free, so the Library page's guard and preference
    enforcement share it.

    Fails closed: the entry must be local or both and carry one of the
    accepted titles; a known *year* must match the entry's (±1, as for
    release years); its local folder must name the same film (another year
    — the bare-title merge — or another title is refused); and the folder,
    re-read now, must hold a real video file that isn't a link or an extra."""
    try:
        year = int(year) if year else None
    except (ValueError, TypeError):
        year = None
    names = _movie_names(movie, alias_norms or {})
    if movie.get('source') not in ('local', 'both') or not accept or not names & accept:
        return 'no local copy in the last library scan'
    try:
        m_year = int(movie.get('year') or 0)
    except (ValueError, TypeError):
        m_year = 0
    if year and m_year and not _same_film_year(m_year, year):
        return f'the local copy is of the {m_year} film'
    folder = movie.get('local_path') if movie.get('source') == 'both' else movie.get('path')
    if not folder:
        return 'no local copy in the last library scan'
    base = os.path.basename(folder.rstrip(os.sep))
    folder_title, folder_year = _parse_folder_name(base)
    film_year = year or m_year
    if folder_year and film_year and not _same_film_year(folder_year, film_year):
        return f'the local folder "{base}" is another year\'s film'
    if folder_title and _norm_for_matching(folder_title) not in {
            _norm_for_matching(n) for n in accept | names}:
        return f'the local folder "{base}" names another title'
    if not _has_real_media_file(folder):
        return "no real local video file (links and extras don't count)"
    return None


def _movie_real_local_copy(movie, accept, year=None, alias_norms=None):
    """``_movie_local_copy_problem`` is None."""
    return _movie_local_copy_problem(movie, accept, year, alias_norms) is None


_QUAL_YEAR_RE = re.compile(r'\d{4}\)')


def _norm_accepted(n, accept):
    """*n* is one of *accept*, or one of them qualified by a year — the
    reboot-family key "show (2007)".  Any other bracket ("show (us)") is a
    different show."""
    if n in accept:
        return True
    return any(n.startswith(a + ' (') and _QUAL_YEAR_RE.fullmatch(n[len(a) + 2:])
               for a in accept)


def _debrid_only_keys(accept, path_index, local_path_index):
    """(season, episode) of every indexed debrid episode under the accepted
    normalized titles (year-qualified "show (2007)" norms included) that has
    no REAL local copy — none at all, or only a symlink (audit finding #5).
    Lock-free; callers pass the indexes they hold."""
    out = set()
    for key in path_index:
        n, s, e = key
        if _norm_accepted(n, accept):
            lp = local_path_index.get(key)
            if not lp or os.path.islink(lp):
                out.add((s, e))
    return out


def _local_episodes(accept, local_path_index):
    """Every (season, episode) a REAL local file (not a link) covers right
    now under the accepted titles, by the file's own name: the index is as
    old as the last scan, lists a double episode under its first only, and
    reads "S01E100" as episode 10.  An unreadable name covers nothing."""
    from utils.library_dedup import parse_episode_numbers
    out = set()
    for (n, _s, _e), path in local_path_index.items():
        if (_norm_accepted(n, accept) and path and not os.path.islink(path)
                and os.path.isfile(path)):
            name = os.path.basename(path)
            if not re.search(r'E\d{4}', name, re.IGNORECASE):
                out.update(parse_episode_numbers(name))
    return out


def _dir_has_media_name(path):
    """True when *path* holds any media-named entry, resolving or not.

    Unlike ``LibraryScanner._has_media_files`` a broken link counts: it is
    the arr's copy during a mount outage, and linking beside it would make a
    duplicate once the mount returns.  A missing directory holds nothing; a
    folder that can't be read (stale NFS handle, I/O error) counts as
    holding media — unknown must never mean "safe to link".
    """
    try:
        with os.scandir(path) as it:
            return any(os.path.splitext(e.name)[1].lower() in MEDIA_EXTENSIONS
                       and not e.is_dir(follow_symlinks=False) for e in it)
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _sonarr_episode_has_file(client, series_id, cache):
    """``{(season, episode): hasFile}`` for one Sonarr series, or ``None``
    when Sonarr didn't answer.  *cache* is a dict scoped to one scan so a
    series is fetched at most once per scan (``None`` results are cached
    too — an unreachable Sonarr isn't re-asked for every show)."""
    if series_id in cache:
        return cache[series_id]
    try:
        episodes = client.get_episodes(series_id, strict=True)
        result = {(e.get('seasonNumber'), e.get('episodeNumber')): bool(e.get('hasFile'))
                  for e in episodes or []}
    except Exception as e:
        logger.warning("[library] Sonarr episode list for series %s unavailable: %s",
                       series_id, e)
        result = None
    cache[series_id] = result
    return result


def _sonarr_series_has_files(series):
    """True when Sonarr reports at least one episode file for the series."""
    # Per-season only: the series-level count includes specials (season 0).
    for sd in series.get('seasons') or []:
        snum = sd.get('seasonNumber')
        if snum is not None and snum > 0 and \
                ((sd.get('statistics') or {}).get('episodeFileCount') or 0) > 0:
            return True
    return False


def _sonarr_monitored_missing(series):
    """Monitored-aware missing-episode math for a single Sonarr series.

    Returns ``(missing, monitored_total, unmonitored_seasons)`` summed from
    the series' per-season ``statistics`` — aired monitored ``episodeCount``
    minus ``episodeFileCount`` — skipping specials (season 0) and seasons
    the user has unmonitored.  Shared by ``_apply_sonarr_monitored_filter``
    (rebasing real library shows) and ``_apply_sonarr_wanted_shows``
    (injecting fully-absent monitored series) so both agree on the same
    arithmetic.

    Note ``episodeFileCount`` counts files across ALL episodes in a season
    regardless of per-episode monitored flag, so in a mixed season it can
    exceed the monitored ``episodeCount``; the ``max(0, …)`` clamp keeps
    that from going negative (at the cost of hiding genuine gaps in such
    seasons — accepted, see the original call-site note).
    """
    missing = 0
    monitored_total = 0
    unmonitored_nums = []
    for sd in series.get('seasons') or []:
        snum = sd.get('seasonNumber')
        if snum is None or snum <= 0:
            continue  # skip specials
        if not sd.get('monitored'):
            unmonitored_nums.append(snum)
            continue
        stats = sd.get('statistics') or {}
        ep_count = stats.get('episodeCount', 0) or 0
        ep_file = stats.get('episodeFileCount', 0) or 0
        monitored_total += ep_count
        missing += max(0, ep_count - ep_file)
    return missing, monitored_total, sorted(unmonitored_nums)


def _original_language(entry):
    """A Sonarr series' / Radarr movie's original language name, or None."""
    lang = entry.get('originalLanguage')
    name = lang.get('name') if isinstance(lang, dict) else None
    return name or None


def _clear_untracked_missing(show):
    """A show Sonarr doesn't track has nothing "wanted": drop TMDB's count.

    Set to None (unknown), not 0: 0 reads as "fully satisfied" to the stuck
    list, which would drop a real stuck streak for a title we merely can't
    place.  None is uncounted by Wanted and recovery and draws no pill."""
    me = show.get('missing_episodes')
    if isinstance(me, int) and me > 0:
        show['missing_episodes'] = None


def _adopt_sonarr_identities(fixes):
    """Pin TMDB's cache to the show Sonarr says each folder is (see the
    filter's ``identity_fixes``); the library shows it from the next scan."""
    from utils.tmdb import adopt_show_identity
    seen = set()
    for key, tmdb_id, name in fixes or []:
        if (key, tmdb_id) in seen:
            continue
        seen.add((key, tmdb_id))
        try:
            if adopt_show_identity(key, tmdb_id) is True:
                logger.info(f"[library] '{key}' is Sonarr's '{name}' (TMDB {tmdb_id}), not "
                            f"what TMDB's title search returned — corrected, shown right "
                            f"from the next scan")
        except Exception as e:
            logger.warning(f"[library] Couldn't correct TMDB identity for '{key}': {e}")


def _apply_sonarr_monitored_filter(shows, degraded=None, identity_fixes=None):
    """Rebase show missing-episode counts against Sonarr's monitored view.

    The TMDB-only math in ``_enrich_with_tmdb_cache`` counts every aired
    TMDB episode that isn't on disk as "missing" — which inflates badly
    for long-running shows where the user has explicitly unmonitored
    older seasons in Sonarr (e.g. Grey's Anatomy S1–S15).  Sonarr already
    exposes the monitored-aware counts per season in one bulk endpoint:
    ``season.statistics.episodeCount`` is aired monitored episodes and
    ``episodeFileCount`` is those that have a file.  Summing
    ``max(0, episodeCount - episodeFileCount)`` across monitored seasons
    gives the "truly wanted, still missing" count.

    Matching cascade (TMDB ID first since it's the only unambiguous
    identifier): cached-TMDB-ID under either the parsed folder title or
    the enrichment-upgraded title → the show's IMDb ID against Sonarr's →
    exact lowercase title (year-qualified then plain) →
    ``_norm_for_matching`` fuzzy.  Collision-safe: if two
    Sonarr series share a lowercase or normalized title (common for
    reboots like "Magnum P.I." 1980 vs 2018, or international retitles),
    those title-level keys are marked ambiguous and skipped — TMDB ID
    remains the only reliable path for colliding titles.

    Side effects per matched show:
      * ``missing_episodes`` replaced with Sonarr's monitored-aware count.
      * ``unmonitored_seasons`` list attached so the UI can skip those
        seasons when rendering the TMDB-expected missing-episode table,
        and so gap-fill can short-circuit rather than round-tripping
        Sonarr once per unmonitored season.

    When Sonarr is unreachable or has no series at all, shows keep the
    TMDB-only calculation (nothing is known).  With a readable series
    list, a show Sonarr doesn't track — no match, or a title match whose
    IMDb id conflicts — has its missing count cleared: nobody asked for
    the rest of it (a misread folder such as "Pinguim" → Pororo showed
    119 missing).  Libraries run without Sonarr are untouched.

    Returns the set of Sonarr series ids that matched a real library show,
    so ``_apply_sonarr_wanted_shows`` can inject ghosts only for the
    monitored series that remain unmatched (no double-counting).  Returns
    an empty set on every early exit.

    ``degraded`` is an optional mutable set: when a *configured* Sonarr's
    series-list fetch fails (returns ``None`` — network/DNS error, not an
    empty library), ``'sonarr_series'`` is added so the scan payload can
    flag that wanted counts fell back to the inflated TMDB-only math.

    ``identity_fixes`` is an optional list that collects ``(cache key,
    Sonarr tmdbId, Sonarr title)`` for a show whose folder name IS a series
    Sonarr tracks but whose TMDB enrichment renamed it to another show (a
    yearless "Dark" searched to Dark Shadows), for ``_adopt_sonarr_identities``.
    """
    matched_ids = set()
    if not shows:
        return matched_ids
    # The marker is per scan: never honor one carried over on a reused dict.
    for show in shows:
        show.pop('_sonarr_series_id', None)
    try:
        from utils.arr_client import get_download_service
        client, svc = get_download_service('show')
    except Exception as e:
        logger.debug(f"[library] Sonarr unavailable for monitored filter: {e}")
        return matched_ids
    if not client or svc != 'sonarr':
        return matched_ids
    series_list = _get_sonarr_series_list(client)
    if series_list is None:
        if degraded is not None:
            degraded.add('sonarr_series')
        return matched_ids
    if not series_list:
        return matched_ids

    by_tmdb = {}
    by_imdb = {}
    by_norm = {}
    by_title = {}
    norm_collisions = set()
    title_collisions = set()
    for s in series_list:
        iid = s.get('imdbId')
        if iid:
            by_imdb.setdefault(iid, s)
        tid = s.get('tmdbId')
        if tid:
            # TMDB IDs are globally unique so a duplicate is a Sonarr
            # data bug, not a reboot collision — first-writer-wins is
            # the safest stance.
            by_tmdb.setdefault(tid, s)
        title = s.get('title', '')
        if not title:
            continue
        tk = title.lower()
        if tk in by_title and by_title[tk] is not s:
            title_collisions.add(tk)
        else:
            by_title[tk] = s
        nk = _norm_for_matching(title)
        if nk:
            if nk in by_norm and by_norm[nk] is not s:
                norm_collisions.add(nk)
            else:
                by_norm[nk] = s

    # Resolve TMDB IDs for library shows via the cached TMDB→ID map so
    # reboots/differently-titled entries match the same as the rest of
    # the scanner.
    try:
        from utils.tmdb import get_cached_tmdb_ids
        cached_show_ids = get_cached_tmdb_ids().get('shows', {})
    except Exception as e:
        logger.debug(f"[library] TMDB ID cache unavailable for monitored filter, skipping: {e}")
        cached_show_ids = {}

    def _lookup_tmdb_id(candidate, year):
        if not candidate:
            return None
        nt = _normalize_title(candidate)
        if not nt:
            return None
        return (cached_show_ids.get(f"{nt} ({year})") if year else None) or cached_show_ids.get(nt)

    def _title_match(candidate, year):
        if not candidate:
            return None
        if year:
            key = f"{candidate} ({year})".lower()
            if key in by_title and key not in title_collisions:
                return by_title[key]
        key = candidate.lower()
        if key in by_title and key not in title_collisions:
            return by_title[key]
        nk = _norm_for_matching(candidate)
        if nk and nk in by_norm and nk not in norm_collisions:
            return by_norm[nk]
        return None

    def _title_is_ambiguous(candidate, year):
        """True when *candidate* names several Sonarr series: the show may
        well be tracked, we just can't tell which series."""
        if not candidate:
            return False
        keys = [candidate.lower()]
        if year:
            keys.append(f"{candidate} ({year})".lower())
        nk = _norm_for_matching(candidate)
        return (any(k in title_collisions for k in keys)
                or bool(nk and nk in norm_collisions))

    for show in shows:
        # A release that could belong to either reboot sibling has no
        # identity to match — any series' counts would be a guess (it put a
        # second "Dark Matter — 3 missing" card in Wanted).
        if show.get('_ambiguous_reboot'):
            continue
        series = None
        title = show.get('title', '')
        parsed_title = show.get('_parsed_title') or ''
        year = show.get('year')

        # 1) TMDB ID match — try both the parsed-folder title and the
        # enrichment-upgraded display title, since the TMDB cache can be
        # keyed under either depending on what got scanned first.
        for candidate in (parsed_title, title):
            tmdb_id = _lookup_tmdb_id(candidate, year)
            if tmdb_id:
                series = by_tmdb.get(tmdb_id)
                if series:
                    break
        by_title_only = False

        # 1b) IMDb ID match — the same identity by another key, for a show
        # whose TMDB-id lookup missed or whose title differs from Sonarr's
        # (retitles, reboot siblings sharing a bare title).
        if not series and show.get('imdb_id'):
            series = by_imdb.get(show['imdb_id'])

        # 2/3) Title match (exact year-qualified → exact plain → fuzzy
        # norm), skipping any key shared by multiple Sonarr series.
        if not series:
            for candidate in (title, parsed_title):
                series = _title_match(candidate, year)
                if series:
                    by_title_only = True
                    break

        if not series:
            # Sonarr is the authority here: a show it doesn't track was never
            # asked for, so TMDB's whole-series episode count is not "wanted".
            # (Unless several series share its name: then we can't tell.)
            if not any(_title_is_ambiguous(c, year) for c in (title, parsed_title)):
                _clear_untracked_missing(show)
            continue

        sid = series.get('id')
        # A title match alone isn't identity: when both sides name an IMDb
        # id and they differ, the folder was read as a different show than
        # the series it shares a name with.  Such a show is not tracked, so
        # it takes nothing from that series — no marker, counts, profile or
        # language.  (An ID match that disagrees on IMDb is a data gap, not
        # a misread.)
        s_imdb, show_imdb = series.get('imdbId'), show.get('imdb_id')
        if by_title_only and s_imdb and show_imdb and s_imdb != show_imdb:
            s_name = _norm_for_matching(series.get('title') or '')
            if (series.get('tmdbId') and s_name
                    and _norm_for_matching(parsed_title) == s_name
                    and _norm_for_matching(title) != s_name
                    and (not year or year == series.get('year'))):
                # The files on disk ARE this series, TMDB just named them
                # something else: its wanted episodes are counted on the
                # series, not as a ghost, and TMDB gets corrected.
                if sid is not None:
                    matched_ids.add(sid)
                if identity_fixes is not None:
                    fix_norm = _normalize_title(parsed_title)
                    # Enrichment reads "<norm> (<year>)" before the bare key.
                    for key in ([fix_norm, f"{fix_norm} ({year})"] if year else [fix_norm]):
                        identity_fixes.append((key, series['tmdbId'], series.get('title')))
            _clear_untracked_missing(show)
            continue
        if sid is not None:
            matched_ids.add(sid)
        if sid is not None:
            # Marks the show as one Sonarr tracks; Wanted season recovery
            # buys nothing for a show without it.
            show['_sonarr_series_id'] = sid
            show['_arr_tmdb_id'] = series.get('tmdbId')
        if series.get('qualityProfileId'):
            # Wanted recovery only adds releases this profile allows.
            show['_profile_id'] = series['qualityProfileId']
        if _original_language(series):
            show['_original_language'] = _original_language(series)

        missing, monitored_total, unmonitored_nums = _sonarr_monitored_missing(series)
        show['missing_episodes'] = missing
        show['unmonitored_seasons'] = unmonitored_nums
        # ``monitored_episodes`` is the denominator the UI needs for a
        # progress bar that agrees with the "X missing" pill — otherwise
        # the bar stays red at a low TMDB-based ratio while the pill
        # reads "1 missing" for a show with large unmonitored back
        # catalogue.  Left off-payload when the show had no monitored
        # seasons (user paused all seasons) so the frontend falls back
        # to the TMDB total and doesn't draw a divide-by-zero bar.
        if monitored_total > 0:
            show['monitored_episodes'] = monitored_total

    return matched_ids


def _apply_sonarr_wanted_shows(shows, matched_ids, pending=None, degraded=None):
    """Inject Sonarr-monitored series with no on-disk episodes as "ghost"
    show entries so fully-absent wanted TV surfaces in the Wanted view and
    is counted by the recovery metric.

    This is the TV mirror of ``_apply_radarr_wanted_movies``.  The library
    scanner reads episodes from disk, so a monitored series you haven't
    downloaded *any* episode of is invisible to the rest of the pipeline —
    and, crucially, to the recovery denominator, which sums per-show
    ``missing_episodes``.  A show that's partially on disk already carries
    a Sonarr-aware ``missing_episodes`` (set by
    ``_apply_sonarr_monitored_filter``); this adds the missing half for
    series with zero matched episodes.

    ``matched_ids`` is the set of Sonarr series ids that already matched a
    real library show (the return value of the monitored filter); those
    are skipped so we never duplicate a card or double-count episodes.
    That shortcut alone is not sufficient: a partially-on-disk show whose
    title-match cascade the filter *missed* never lands in ``matched_ids``,
    so without a second guard its real entry (carrying a TMDB-based
    ``missing_episodes``) AND a Sonarr-based ghost would both count toward
    the recovery denominator — a double-count.  So we also dedup against
    the on-disk ``shows`` list by ``tmdb_id``, ``imdb_id``, and the
    ``(norm_title, year)`` pair, mirroring ``_apply_radarr_wanted_movies``.
    The later ``_dedup_shows_by_external_id`` pass can't be relied on here
    because it keys on ``imdb_id`` only, which TVDB-only series and cache
    misses frequently lack.

    Runs AFTER enrichment, so each ghost's ``missing_episodes`` comes from
    Sonarr's monitored season statistics (aired-monitored only — unaired
    episodes are excluded) rather than TMDB-total math.  A series is
    injected only when that count is > 0, so series Sonarr already
    considers satisfied never appear.

    Ghost entry shape mirrors the movie ghost: ``source='wanted'`` (outside
    the ``('local','debrid','both')`` set every effect path checks), empty
    ``_episodes`` / ``season_data`` so symlink, search, preference, and
    path-index loops naturally no-op.  ``imdb_id`` is carried from Sonarr
    so a later ``_dedup_shows_by_external_id`` pass collapses any ghost that
    collides with a real show whose title-match the filter happened to miss.

    Pending suppression mirrors the movie path: a series currently being
    downloaded is already represented by the pending bucket, so its ghost
    is skipped to avoid double-counting.

    Returns the count of ghost entries injected (for caller logging).

    ``degraded`` mirrors ``_apply_sonarr_monitored_filter``: a failed
    series-list fetch from a configured Sonarr adds ``'sonarr_series'``
    (here the failure *deflates* wanted — ghosts never get injected).
    """
    pending = pending or {}
    matched_ids = matched_ids or set()
    try:
        from utils.arr_client import get_download_service
        client, svc = get_download_service('show')
    except Exception as e:
        logger.debug(f"[library] Sonarr unavailable for wanted-shows: {e}")
        return 0
    if not client or svc != 'sonarr':
        return 0

    series_list = _get_sonarr_series_list(client)
    if series_list is None:
        if degraded is not None:
            degraded.add('sonarr_series')
        return 0
    if not series_list:
        return 0

    # Build dedup keys from the real on-disk shows. matched_ids only
    # captures title-cascade hits; these sets catch a real show the
    # cascade missed so we never inject a ghost beside it (double-count).
    existing_tmdb_ids = set()
    existing_imdb_ids = set()
    existing_keys = set()
    for sh in shows:
        if sh.get('source') == 'wanted':
            continue
        tid = sh.get('tmdb_id')
        if tid:
            existing_tmdb_ids.add(tid)
        iid = sh.get('imdb_id')
        if iid:
            existing_imdb_ids.add(iid)
        norm = _normalize_title(sh.get('title') or '')
        if norm:
            existing_keys.add((norm, sh.get('year')))

    injected = 0
    for s in series_list:
        if not isinstance(s, dict):
            continue
        if not s.get('monitored'):
            continue
        sid = s.get('id')
        if sid is not None and sid in matched_ids:
            continue
        title = s.get('title') or ''
        if not title:
            continue

        year = s.get('year')
        tmdb_id = s.get('tmdbId')
        imdb_id = s.get('imdbId')
        norm = _normalize_title(title)
        if tmdb_id and tmdb_id in existing_tmdb_ids:
            continue
        if imdb_id and imdb_id in existing_imdb_ids:
            continue
        if (norm, year) in existing_keys:
            continue

        # Radarr's ``hasFile`` equivalent: a series Sonarr already holds
        # files for isn't "fully absent".  Its files are on disk under some
        # card (possibly one TMDB named differently), so a ghost would be a
        # second card and send recovery to re-buy S01E01.
        if _sonarr_series_has_files(s):
            continue

        missing, monitored_total, unmonitored_nums = _sonarr_monitored_missing(s)
        if missing <= 0:
            continue

        # Pending suppression: a title (or any alias) currently downloading
        # is already counted under the pending bucket; skip its ghost.
        if pending:
            pe = pending.get(norm)
            if not pe and _scanner is not None:
                for alias in _scanner.aliases_for(norm):
                    pe = pending.get(alias)
                    if pe:
                        break
            if pe:
                continue

        ghost = {
            'title': title,
            'year': year,
            'type': 'show',
            'source': 'wanted',
            'size_bytes': 0,
            'path': '',
            'missing': True,
            'missing_episodes': missing,
            'unmonitored_seasons': unmonitored_nums,
            # Empty so downstream effect loops (symlinks, searches, prefs,
            # path-index) iterate zero episodes and naturally no-op.
            'season_data': [],
            '_episodes': {},
            '_sonarr_id': sid,
            '_sonarr_tmdb_id': tmdb_id,
            '_profile_id': s.get('qualityProfileId'),
            '_original_language': _original_language(s),
            '_added': _iso_epoch(s.get('added')),
        }
        if monitored_total > 0:
            ghost['monitored_episodes'] = monitored_total
        if imdb_id:
            ghost['imdb_id'] = imdb_id
        if tmdb_id:
            ghost['tmdb_id'] = tmdb_id
        shows.append(ghost)
        injected += 1
        # Update dedup keys so a duplicate Sonarr entry can't double-inject.
        if tmdb_id:
            existing_tmdb_ids.add(tmdb_id)
        if imdb_id:
            existing_imdb_ids.add(imdb_id)
        existing_keys.add((norm, year))

    return injected


def _dedup_shows_by_external_id(shows):
    """Collapse shows that share the same IMDb ID into a single entry.

    Three different debrid folder names for the same series (e.g.
    ``Your Friends And Neighbors``, ``Your Friends Neighbors``, and
    ``Your Friends and Neighbours``) survive ``_dedup_by_tmdb`` when
    the TMDB alias map doesn't carry all three normalized titles.
    ``_enrich_with_tmdb_cache`` then stamps the same ``imdb_id`` on
    each — at which point we have N library cards showing the SAME
    canonical title and external ID but different debrid paths.

    Keys by ``imdb_id`` only.  Enrichment currently does not stamp
    ``tmdb_id`` on shows, so a tmdb fallback would be dead code; if
    that changes (an enrichment refactor adds it), this helper can be
    extended without breaking callers.

    For each multi-entry group:
      * picks a survivor via ``_rank`` (source 'both' > 'local' > 'debrid',
        then year-populated, then more episodes)
      * unions ``_episodes`` with PER-EPISODE quality compare on
        collisions (larger ``size_bytes`` wins — preserves the better
        release rather than first-seen)
      * rebuilds ``season_data`` from the merged dict via
        ``_build_season_data`` so downstream consumers (composition
        card, prefs enforcer, gap-fill, search loops) see the full
        episode set, not just the survivor's
      * PRESERVES the survivor's Sonarr-aware ``missing_episodes`` /
        ``monitored_episodes`` from ``_apply_sonarr_monitored_filter``
        (which ran pre-merge) — naively recomputing against
        ``total_episodes`` would revert to TMDB-all math and inflate
        missing counts on shows with unmonitored seasons (Grey's
        Anatomy regression)
      * recomputes ``size_bytes`` from the merged ``_episodes`` so
        overlapping episode releases don't double-count
      * promotes ``source`` to ``'both'`` when any input is local-or-mixed

    Runs in place on the ``shows`` list. O(n).
    """
    if not shows or len(shows) < 2:
        return

    groups = {}  # imdb_id -> list of show dicts (preserves order)
    no_id = []
    for show in shows:
        imdb = show.get('imdb_id')
        # Identity-unknown reboot-family items carry whichever sibling's
        # imdb_id the bare TMDB cache key happened to resolve to — merging
        # by it would attribute their episodes to a show that episode-shape
        # resolution already declined to pick.
        if imdb and not show.get('_ambiguous_reboot'):
            groups.setdefault(imdb, []).append(show)
        else:
            no_id.append(show)

    if not any(len(g) > 1 for g in groups.values()):
        return  # no collisions, nothing to do

    def _has_sonarr_filter(s):
        # _apply_sonarr_monitored_filter writes monitored_episodes only
        # for shows whose title matched a Sonarr series.  Prefer those
        # as the survivor so the merged entry inherits the Sonarr-aware
        # counts (Grey's-Anatomy unmonitored-seasons math), not TMDB-all.
        return s.get('monitored_episodes') is not None

    def _rank(s):
        # Sonarr-filtered FIRST so a sibling with monitored counts wins
        # over a survivor that missed the title-match cascade.  Then
        # source 'both' > 'local' > 'debrid', year populated, most episodes.
        src = s.get('source', '')
        src_rank = {'both': 0, 'local': 1, 'debrid': 2}.get(src, 3)
        return (
            # A release placed under this show only by inference never
            # lends the card its folder or title over one of the show's own.
            1 if (s.get('source') != 'local' and _all_inferred(s)) else 0,
            0 if _has_sonarr_filter(s) else 1,
            src_rank,
            0 if s.get('year') else 1,
            -len(s.get('_episodes') or {}),
        )

    def _episode_size(info):
        # Best-effort size extraction — used for collision tie-breaking.
        # Falls back to 0 so missing-size entries lose ties to known-good
        # entries.  ``info`` is a per-episode dict from ``_episodes``.
        try:
            return int(info.get('size_bytes') or 0)
        except (TypeError, ValueError):
            return 0

    def _wins_slot(new, new_src, old):
        # Inferred-by-yearless copies (debrid only; local folders carry the
        # flag harmlessly) never hold a slot against the show's own;
        # otherwise the larger file wins.
        new_inf = bool(new.get('_attributed_yearless')) and new_src != 'local'
        old_inf = bool(old.get('_attributed_yearless')) and old.get('source') != 'local'
        if new_inf != old_inf:
            return old_inf
        return _episode_size(new) > _episode_size(old)

    def _resolve_merged_source(group):
        sources = {s.get('source') for s in group if s.get('source')}
        if 'both' in sources or ('local' in sources and 'debrid' in sources):
            return 'both'
        if 'local' in sources and 'debrid' not in sources:
            return 'local'
        return 'debrid'

    result = []
    for imdb_id, group in groups.items():
        if len(group) == 1:
            result.append(group[0])
            continue
        best = min(group, key=_rank)
        merged = dict(best)

        # Compute the merged source FIRST so the season_data rebuild sees
        # the right default_source.  Episodes from siblings often lack an
        # explicit 'source' key (FUSE/WebDAV scanners don't stamp one);
        # _build_season_data falls back to default_source for those, so
        # passing 'both' here would falsely tag debrid-only sibling
        # episodes as 'both' and surface bogus source badges in the UI.
        # Override only the show-level source; per-episode source labels
        # come from the survivor's explicit per-ep keys when present.
        merged_source = _resolve_merged_source(group)
        # The season_data rebuild uses a non-promoted default for the
        # episode fallback path so debrid-only sibling episodes stay
        # tagged 'debrid' rather than inheriting the show-level 'both'.
        episode_default_source = 'debrid' if 'debrid' in (s.get('source') for s in group) else merged_source

        # Union episodes with per-episode quality compare.  Per-episode
        # ``size_bytes`` proxies for quality (1080p AMZN WEB-DL > 720p
        # WEB cap, etc.).  On collision the larger-size info wins;
        # equal-size collisions keep first-seen (best's release) so
        # folder/blocklist tracking points at the survivor's release.
        # Episodes lacking a 'file' key (legacy list-of-tuples shape
        # from _normalize_episodes_for_merge produces empty info dicts)
        # are skipped — _build_season_data would crash on them.
        #
        # Each episode is stamped with a 'source' from its OWN sibling
        # (scanner episodes carry none): a local sibling's episodes come
        # out 'local', a debrid sibling's 'debrid'.  The old single
        # group-wide default ('debrid' whenever any sibling was debrid)
        # mislabelled the local sibling's episodes as cloud-sourced.  An
        # episode held by both a local and a debrid sibling combines to
        # 'both' while keeping the larger file's info.
        def _combine_ep_source(a, b):
            def _to_set(x):
                if x == 'both':
                    return {'local', 'debrid'}
                return {x} if x in ('local', 'debrid') else set()
            u = _to_set(a) | _to_set(b)
            if u == {'local', 'debrid'}:
                return 'both'
            return next(iter(u)) if u else 'debrid'

        merged_eps = {}
        for item in group:
            item_src = item.get('source')
            sibling_default = item_src if item_src in ('local', 'debrid') else 'debrid'
            for ep_key, ep_info in (item.get('_episodes') or {}).items():
                if not isinstance(ep_info, dict) or 'file' not in ep_info:
                    continue
                src = ep_info.get('source') or sibling_default
                existing = merged_eps.get(ep_key)
                if existing is None:
                    info = dict(ep_info)
                    info['source'] = src
                    merged_eps[ep_key] = info
                elif _wins_slot(ep_info, src, existing):
                    info = dict(ep_info)
                    info['source'] = _combine_ep_source(existing.get('source'), src)
                    merged_eps[ep_key] = info
                else:
                    # merged_eps values are always our own copies — safe to
                    # mutate in place.
                    existing['source'] = _combine_ep_source(existing.get('source'), src)
        merged['_episodes'] = merged_eps
        merged['seasons'] = len({ek[0] for ek in merged_eps})
        merged['episodes'] = len(merged_eps)

        # Rebuild season_data from the unioned episode dict — downstream
        # consumers (composition card sizes, prefs enforcer, gap-fill,
        # search loops) all iterate ``season_data`` not ``_episodes``.
        merged['season_data'] = _build_season_data(merged_eps, episode_default_source)

        # Recompute size_bytes from the merged per-episode sizes.  Summing
        # show.size_bytes across siblings would double-count overlapping
        # releases.  Fall back to the max sibling show-level size when
        # all merged episodes lack per-ep sizes (legacy scanner path)
        # so the composition card doesn't silently zero-out.
        per_episode_total = sum(_episode_size(info) for info in merged_eps.values())
        if per_episode_total > 0:
            merged['size_bytes'] = per_episode_total
        else:
            fallback_max = max((s.get('size_bytes') or 0 for s in group), default=0)
            merged['size_bytes'] = fallback_max

        # Preserve the survivor's Sonarr-aware missing_episodes /
        # monitored_episodes.  Because ``_rank`` now puts Sonarr-filtered
        # entries first, the survivor either HAS monitored math
        # (correct) or NONE of the siblings did (so survivor's TMDB-all
        # math is the best available).  Don't recompute against
        # total_episodes — would revert to TMDB-all math and re-inflate
        # missing on shows with unmonitored seasons.

        merged['source'] = merged_source

        # Carry debrid-provider identity across the merge.  The survivor
        # may be the LOCAL sibling (src_rank local < debrid), which never
        # carries source_debrid — without this, the merged 'both' item is
        # provider-less: no RD/TB badge, invisible to provider filters,
        # and its bytes vanish from the storage chips.  Collect every
        # provider seen across the group (best-ranked first, so the
        # survivor's own provider stays primary when it has one); a
        # second distinct provider becomes the alt, matching the
        # alt-mount merge semantics upstream.
        provs = []
        for s in sorted(group, key=_rank):
            p = s.get('source_debrid')
            if p and p not in provs:
                provs.append(p)
            ap = s.get('alt_source_debrid') if s.get('has_alt_source') else None
            if ap and ap not in provs:
                provs.append(ap)
        if provs:
            if not merged.get('source_debrid'):
                merged['source_debrid'] = provs[0]
            others = [p for p in provs if p != merged['source_debrid']]
            if others and not merged.get('has_alt_source'):
                merged['has_alt_source'] = True
                merged['alt_source_debrid'] = others[0]

        # Use the earliest date_added (skip zero = stat failure) — most
        # honest "when did this enter the user's library" timestamp.
        dates = [s.get('date_added', 0) for s in group if s.get('date_added', 0) > 0]
        if dates:
            merged['date_added'] = min(dates)

        logger.debug(
            "[library] external-id dedup: collapsed %d entries for imdb=%s "
            "(%r) — kept %r, dropped %d", len(group), imdb_id,
            merged.get('title'), best.get('path', ''), len(group) - 1
        )

        result.append(merged)

    shows[:] = result + no_id


def _strip_ghost_duplicates(movies):
    """Drop ghost entries whose post-enrichment ``(norm, year)`` collides
    with a real on-disk movie.

    The pre-enrichment dedup in ``_apply_radarr_wanted_movies`` uses
    parsed-folder norms, which is correct at injection time but doesn't
    survive enrichment: ``_enrich_with_tmdb_cache._maybe_rename`` can
    rewrite a real entry's ``title`` to its canonical TMDB spelling
    (e.g. ``"F1 The Movie"`` → ``"F1"``), which may now match a ghost
    we already injected. Without this pass, the library renders the
    same movie as two cards — one real (Available, green) and one ghost
    (Wanted, red).

    Real entries always win — they're on disk, the ghost was a synthetic
    placeholder. Runs in place on the ``movies`` list. O(n).
    """
    real_keys = set()
    for m in movies:
        if m.get('source') == 'wanted':
            continue
        norm = _normalize_title(m.get('title') or '')
        if norm:
            real_keys.add((norm, m.get('year')))
    if not real_keys:
        return
    movies[:] = [
        m for m in movies
        if m.get('source') != 'wanted'
        or (_normalize_title(m.get('title') or ''), m.get('year')) not in real_keys
    ]


# Radarr movie statuses before any release exists.
_RADARR_UNRELEASED_STATUSES = frozenset({'tba', 'announced'})


def _radarr_movie_out(rm):
    """Whether a Radarr movie can have real releases yet: Radarr's
    ``isAvailable``, and — when Radarr's status still reads "announced" —
    some evidence it is out after all.  ``isAvailable`` alone is True for an
    announced film whose minimum availability is "announced" (prod: Dune:
    Part Three weeks before its cinema date, Fast Forever two years out),
    which sent Wanted recovery searching and the Stuck list flagging
    "Torrentio has no releases" for films that aren't out.

    Fails open, since "not out" hides a film from Wanted recovery and the
    Stuck list: Radarr stores status at metadata refresh (a cinema date
    passed since reads "announced" for up to a day), and a film TMDB has
    no dates for stays "announced" for good — so a date already passed, or
    no dates at all with a year behind us, counts as out."""
    if not rm.get('isAvailable'):
        return False
    if rm.get('status') not in _RADARR_UNRELEASED_STATUSES:
        return True
    now = time.time()
    dates = [_iso_epoch(rm.get(k)) if rm.get(k) else None
             for k in ('inCinemas', 'digitalRelease', 'physicalRelease')]
    if any(d is not None and d <= now for d in dates):
        return True
    if all(d is None for d in dates):
        try:
            year = int(rm.get('year') or 0)
        except (TypeError, ValueError):
            year = 0
        return 0 < year < datetime.now(timezone.utc).year
    return False


def _apply_radarr_wanted_movies(movies, pending=None, degraded=None):
    """Inject Radarr-monitored movies with no file into the movie list as
    "ghost" entries so they surface in the Wanted view.

    The library scanner reads from disk (mount + local), so a movie that
    Radarr knows you want but hasn't downloaded yet is invisible to the
    rest of the pipeline. Without this function, the Wanted filter only
    works for shows (where ``missing_episodes > 0`` flags shows whose
    library entries exist but lack some episodes). This adds the missing
    half of that experience for movies.

    Ghost entry shape::

        {'title', 'year', 'source': 'wanted', 'size_bytes': 0,
         'path': '', 'missing': True, 'imdb_id': <str, when Radarr has one>,
         'is_available': <bool, see _radarr_movie_out>,
         '_radarr_id': <int>, '_radarr_tmdb_id': <int>, ...}

    Source is set to a new ``'wanted'`` label that is intentionally
    outside the ``('local', 'debrid', 'both')`` set used by everywhere
    else in the codebase. Existing source-conditional code paths
    (preference enforcement, symlink work, library stats bucketing) all
    use ``src in ('local', 'debrid', 'both')`` checks that naturally
    skip ghost entries — no defensive changes required at those sites.

    Dedup: a Radarr movie is suppressed when an existing library entry
    matches it via either the Radarr-supplied ``tmdbId`` OR the
    normalized title + year pair. TMDB ID is the unambiguous path;
    title+year fallback handles legacy library entries that pre-date
    TMDB enrichment.

    Pending suppression: a Radarr movie currently being downloaded is
    already counted under the 'pending' bucket via the existing
    ``pending_monitors`` mechanism; we skip the ghost so it doesn't
    double-count.

    Radarr-unavailable or movie-list-fetch-fails posture: log a debug
    note and return without injecting. The scan continues with whatever
    real movies it discovered.

    Returns the count of ghost entries injected (for caller logging).

    ``degraded`` mirrors the Sonarr helpers: a failed movie-list fetch
    from a configured Radarr adds ``'radarr_movies'`` (ghost movies never
    get injected, deflating the wanted denominator).
    """
    pending = pending or {}
    try:
        from utils.arr_client import get_download_service
        client, svc = get_download_service('movie')
    except Exception as e:
        logger.debug(f"[library] Radarr unavailable for wanted-movies: {e}")
        return 0
    if not client or svc != 'radarr':
        return 0

    radarr_movies = _get_radarr_movies_list(client)
    if radarr_movies is None:
        if degraded is not None:
            degraded.add('radarr_movies')
        return 0
    if not radarr_movies:
        return 0

    # Build dedup keys from the existing movies list. TMDB ID set is
    # authoritative; the (norm_title, year) fallback catches entries
    # without a tmdb_id (e.g. hand-imported libraries).
    existing_tmdb_ids = set()
    existing_keys = set()
    # Punctuation-blind twin of existing_keys: folder parsing drops the
    # colons/hyphens Radarr keeps ("Mission Impossible Dead Reckoning" vs
    # "Mission: Impossible - Dead Reckoning"), so a release the blackhole
    # just delivered — not imported yet, hasFile still False — would
    # otherwise also surface as a ghost the Wanted pass adds a second time.
    existing_match_keys = set()
    for m in movies:
        tid = m.get('tmdb_id')
        if tid:
            existing_tmdb_ids.add(tid)
        norm = _normalize_title(m.get('title') or '')
        if norm:
            existing_keys.add((norm, m.get('year')))
            mk = _norm_for_matching(norm)
            if mk:  # '' for an all non-Latin title — never a match key
                existing_match_keys.add((mk, m.get('year')))

    injected = 0
    for rm in radarr_movies:
        if not isinstance(rm, dict):
            continue
        if not rm.get('monitored'):
            continue
        if rm.get('hasFile'):
            continue
        title = rm.get('title') or ''
        if not title:
            continue
        year = rm.get('year')
        tmdb_id = rm.get('tmdbId')

        if tmdb_id and tmdb_id in existing_tmdb_ids:
            continue
        norm = _normalize_title(title)
        if (norm, year) in existing_keys:
            continue
        mk = _norm_for_matching(norm)
        if mk and (mk, year) in existing_match_keys:
            continue

        # Pending state suppression: if this title (or any alias) is in
        # the pending dict, the existing pending/unavailable buckets
        # already account for it.
        if pending:
            pe = pending.get(norm)
            if not pe and _scanner is not None:
                for alias in _scanner.aliases_for(norm):
                    pe = pending.get(alias)
                    if pe:
                        break
            if pe:
                continue

        ghost = {
            'title': title,
            'year': year,
            # ``type`` is load-bearing for the /api/library/metadata UI
            # call — without it, the JS sends ``type=undefined`` and the
            # server defaults to 'show', poisoning the TMDB cache with
            # show-shaped data under movie-style keys.
            'type': 'movie',
            'source': 'wanted',
            'size_bytes': 0,
            'path': '',
            'missing': True,
            # Radarr's "has reached minimum availability" flag, and never
            # for a film still announced (_radarr_movie_out).  Stamped so the
            # recovery metric excludes unreleased titles from its
            # denominator, Wanted recovery doesn't search them and the Stuck
            # list doesn't flag them; the Wanted UI view ignores it and still
            # shows every monitored-but-missing movie.
            'is_available': _radarr_movie_out(rm),
            '_radarr_id': rm.get('id'),
            # Radarr's other year for the film (its premiere year when the
            # main one is the wide release) — releases are often named by it.
            '_secondary_year': rm.get('secondaryYear'),
            '_radarr_tmdb_id': tmdb_id,
            '_profile_id': rm.get('qualityProfileId'),
            '_original_language': _original_language(rm),
            '_added': _iso_epoch(rm.get('added')),
        }
        if rm.get('imdbId'):
            ghost['imdb_id'] = rm['imdbId']
        movies.append(ghost)
        injected += 1
        # Update dedup keys so a duplicate Radarr entry (rare but
        # possible across reboots / data bugs) doesn't double-inject.
        if tmdb_id:
            existing_tmdb_ids.add(tmdb_id)
        existing_keys.add((norm, year))
        if mk:
            existing_match_keys.add((mk, year))

    return injected


def _normalize_title(title):
    t = title.lower()
    t = re.sub(r'\s*\(\d{4}\)\s*$', '', t)
    t = t.strip()
    return t


def _show_norm(item):
    """Grouping/index key for a show item.

    Reboot families (same normalized title, different-year siblings with
    distinct TMDB IDs — e.g. iCarly 2007 vs iCarly 2021) carry a
    year-qualified ``_norm_key`` stamped at scan time so the merge
    pipeline and path indexes never aggregate the siblings; every other
    item keys by plain ``_normalize_title``.
    """
    return item.get('_norm_key') or _normalize_title(item.get('title') or '')


def _norm_for_matching(title):
    """Normalize title for fuzzy matching across systems.

    Transliterates unicode to ASCII (e.g., Amélie → Amelie), replaces
    hyphens/underscores with spaces (so "Cover-Up" matches "Cover Up"),
    strips remaining punctuation but keeps digits for disambiguation.
    Titles like "(500) Days of Summer" and "500 Days of Summer" match,
    while "Flash (2014)" and "Flash (2023)" remain distinct.
    """
    t = title.lower()
    # Transliterate unicode to ASCII (é → e, ñ → n, etc.)
    t = unicodedata.normalize('NFKD', t).encode('ascii', 'ignore').decode('ascii')
    # Normalize common symbols to words before stripping
    t = t.replace('&', ' and ')
    # Replace word-separating punctuation with spaces before stripping
    t = t.replace('-', ' ').replace('_', ' ')
    # Strip remaining punctuation but keep alphanumeric and spaces
    t = re.sub(r'[^a-z0-9\s]', '', t)
    t = re.sub(r'\s+', ' ', t).strip()
    return t


_BARE_YEAR_RE = re.compile(r'\s*\(\d{4}\)\s*$')


_ANY_YEAR_RE = re.compile(r'(?<!\d)(?:19|20)\d{2}(?!\d)')

_LEADING_ARTICLES = ('the', 'a', 'an')


# A sequel marker right after a movie's title: "Rocky II", "Saw 3",
# "Dune Part Two", "Chapter 2" — the release is another entry of the series.
_SEQUEL_NUMBER = {'2', '3', '4', '5', '6', '7', '8', '9',
                  'ii', 'iii', 'iv', 'vi', 'vii', 'viii', 'ix'}
_SEQUEL_WORD = {'part', 'chapter', 'vol', 'volume'}
# After "part"/"chapter"/"vol": a number past one — "Dune Part One" and
# "Kill Bill Vol 1" are the first film itself.  "v"/"x" are left out of the
# numerals: as a bare token they are as often a word or a codec as a sequel.
_SEQUEL_WORD_NUMBER = _SEQUEL_NUMBER | {'two', 'three', 'four', 'five', 'six', 'seven',
                                        'eight', 'nine'}


# Roman numerals compared as digits: "Gladiator 2" is "Gladiator II".  No
# "v"/"x": as a lone word they are as often a title ("V") as a numeral.
_NUMERAL_TOKENS = {'ii': '2', 'iii': '3', 'iv': '4', 'vi': '6', 'vii': '7',
                   'viii': '8', 'ix': '9'}


# A title written as dotted/slashed letters ("E.T.", "V/H/S", "S.W.A.T.").
_DOTTED_TITLE_RE = re.compile(r'(?<![A-Za-z])[A-Za-z][./][A-Za-z](?![A-Za-z])')


def _title_tokens(text, join_letters=True):
    """Matching tokens of a title or release name: ``_norm_for_matching``
    words, a run of single letters joined when *join_letters* ("V.H.S" →
    "vhs", as the title "V/H/S" normalizes), a leading article dropped,
    Roman numerals as digits."""
    tokens, run = [], []
    for t in _norm_for_matching(text or '').split() + ['']:
        if join_letters and len(t) == 1 and t.isalpha():
            run.append(t)
            continue
        if run:
            tokens.append(''.join(run))
            run = []
        if t:
            tokens.append(t)
    if tokens and tokens[0] in _LEADING_ARTICLES:
        tokens = tokens[1:]
    return [_NUMERAL_TOKENS.get(t, t) for t in tokens]


def _is_sequel_tail(tail):
    """*tail* — the release's tokens after the movie title — opens with a
    sequel marker.  "5 1" / "2 0" / "4 0" right after the title is an audio
    layout ("Amelie.5.1.DTS"), not a sequel."""
    if not tail:
        return False
    first = tail[0]
    if first in _SEQUEL_NUMBER:
        return not (len(tail) > 1 and tail[1] in ('0', '1')
                    and first in ('2', '3', '4', '5', '6', '7'))
    return first in _SEQUEL_WORD and len(tail) > 1 and tail[1] in _SEQUEL_WORD_NUMBER


# Multi-film packs as Wanted recovery sees them: the blackhole's collection
# words plus other languages', a "Pack", "2in1", "Series 1-4".  Kept apart
# from blackhole._MOVIE_COLLECTION_RE, whose TB-alt like-for-like check
# compares a grab with its alternative and has no title to exempt words by.
_WANTED_PACK_RE = re.compile(
    r'(?<![a-z])(?:trilogy|duology|tetralogy|quadrilogy|pentalogy|hexalogy|anthology'
    r'|collection|complete[\s._-]saga|complete[\s._-]+(?:tv[\s._-]+)?series|box[\s._-]?set|\d+[\s._-]?(?:movies|films)'
    r'|trilogi[ae]|trilog[ií]a|trilogie|cole[cç][aã]o|colecci[oó]n|collezione|pack)(?![a-z])'
    r'|(?<![a-z\d])\d\s*in\s*1(?![a-z\d])'
    r'|(?<![a-z])(?:series|parts?|films?|movies?)[\s._-]*[1-9]\s*-\s*[1-9](?!\d)'
    r'|(?<!\d)(?:19|20)\d{2}\s*[-–]\s*(?:19|20)\d{2}(?!\d)',
    re.IGNORECASE)
# A single film's edition named "... Collection" — not a pack.
_EDITION_COLLECTION_RE = re.compile(
    r'(?<![a-z])(?:criterion|signature|diamond|platinum|anniversary|legacy|masters?|classic'
    r'|steelbook|extended|remastered|ultimate|special|deluxe|limited|collectors?)'
    r'[\s._-]+collection(?![a-z])'
    # a release group named "Collection"/"PACK" ("x264-Collection")
    r'|-(?:collection|pack)$', re.IGNORECASE)


def _is_movie_pack(release_title, media_title=''):
    """True when a release holds several films (a collection, or a
    multi-part "Series 1-4" pack) rather than one.  A pack word that is part
    of the film's own title ("The Pack", "Wolf Pack", "The Collection") is
    not evidence, nor is an edition's "Criterion Collection"."""
    from utils.blackhole import _is_multi_season_pack
    name = re.sub(r'\.(torrent|magnet)$', '', release_title or '', flags=re.IGNORECASE)
    if _is_multi_season_pack(name)[0]:
        return True
    name = _EDITION_COLLECTION_RE.sub(' ', name)
    title = f" {_norm_for_matching(media_title or '')} "
    for m in _WANTED_PACK_RE.finditer(name):
        word = _norm_for_matching(m.group(0))
        if word and f' {word} ' in title:
            continue
        return True
    return False


# "Saw Complete" — but "COMPLETE BLURAY" is one film's full disc.
_BARE_COMPLETE_RE = re.compile(
    r'(?<![a-z])complete(?![a-z])(?![\s._-]*(?:uhd|blu|bd|dvd|disc))', re.IGNORECASE)


_YEAR_SPAN_RE = re.compile(r'(?<!\d)((?:19|20)\d{2})\s*[-–]\s*((?:19|20)\d{2})(?!\d)')


def _is_film_pack(folder_name):
    """True when a movie's release folder names a pack of several films,
    judged by its own words (``_is_movie_pack``) — or by a bare "Complete"
    with no year to say which film it is."""
    title, year = _parse_folder_name(folder_name)
    title_words = set(_norm_for_matching(title or '').split())

    def not_a_span(m):
        # "Blade Runner 2049 - 2017", "1917 - 2019": the title's own year,
        # then the release year
        spaced = ' ' in m.group(0)
        return ' ' if m[1] > m[2] or (spaced and m[1] in title_words) else m.group(0)
    name = _YEAR_SPAN_RE.sub(not_a_span, folder_name)
    if year and str(year) in name:
        # after the film's year it is a label: "1940 Warner Archive Collection"
        cut = name.rindex(str(year))
        if not _YEAR_SPAN_RE.search(name):
            name = name[:cut] + re.sub('collection', ' ', name[cut:], flags=re.IGNORECASE)
    if _is_movie_pack(name, title):
        return True
    return (year is None and bool(_BARE_COMPLETE_RE.search(folder_name))
            and 'complete' not in title_words)


def _wanted_expect(media_type, season, episode, release_class=None, key=None):
    """What a Wanted add is for, for ``blackhole.wrong_content``: one film,
    or a season (a pack add) / an episode of a show — plus the Wanted
    target's *key*, under which a wrong delivery is remembered
    (``mark_wanted_wrong``)."""
    if media_type == 'movie':
        return {'kind': 'movie', 'key': key}
    if season is None:
        return None
    if media_type == 'season' and release_class == 'pack':
        return {'kind': 'tv', 'season': season, 'episode': None, 'key': key}
    return {'kind': 'tv', 'season': season, 'episode': episode, 'key': key}


def _wanted_wrong_ledger_key(target_key, info_hash):
    return f'wantedwrong:{target_key}:{(info_hash or "").strip().lower()}'


def mark_wanted_wrong(target_key, info_hash):
    """Remember that *info_hash* delivered the wrong content for the Wanted
    target *target_key*, so Wanted recovery never adds it for that target
    again — and only for that target: the hash is no worse than any other
    for the search page or another title (a trilogy pack is wrong for one
    film, right for the trilogy).  Restart-proof (attempt ledger, pruned
    after 30 idle days).  True when recorded."""
    if not target_key or not info_hash:
        return False
    try:
        from utils import attempt_ledger as _ledger
        return _ledger.bump(_wanted_wrong_ledger_key(target_key, info_hash)) > 0
    except Exception:
        return False


def is_wanted_wrong(target_key, info_hash):
    """``mark_wanted_wrong`` recorded *info_hash* for *target_key*.  A hit
    refreshes the mark, so one the recovery pass keeps meeting outlives the
    ledger's 30-day idle prune (it would otherwise expire and the same wrong
    release be re-added every month)."""
    if not target_key or not info_hash:
        return False
    try:
        from utils import attempt_ledger as _ledger
        k = _wanted_wrong_ledger_key(target_key, info_hash)
        if _ledger.get(k) > 0:
            _ledger.bump(k)
            return True
        return False
    except Exception:
        return False


# Countries scene names put after a show's title for its local version.
_COUNTRY_TAGS = {
    'uk': 'GB', 'us': 'US', 'usa': 'US', 'au': 'AU', 'aus': 'AU', 'australia': 'AU',
    'nz': 'NZ', 'new zealand': 'NZ', 'canada': 'CA', 'ireland': 'IE', 'india': 'IN',
    'south africa': 'ZA', 'france': 'FR', 'germany': 'DE', 'italy': 'IT', 'spain': 'ES',
    'netherlands': 'NL', 'belgium': 'BE', 'denmark': 'DK', 'sweden': 'SE', 'norway': 'NO',
    'finland': 'FI', 'poland': 'PL', 'brazil': 'BR', 'mexico': 'MX', 'japan': 'JP',
    'korea': 'KR',
}
# Where the title part of a TV release name ends.
_TITLE_END_RE = re.compile(r's\d{1,2}(?:e\d+)*|seasons?|series|complete|the'
                           r'|\d{3,4}p|4k|uhd|hdr|web|webrip|bluray|hdtv|dvdrip|repack|proper|multi')
_SERIES_WORD_RE = re.compile(r'\b(?:complete|series)\b', re.IGNORECASE)


def _country_tag(tail):
    """ISO code of the country *tail* names, or None.  *tail*: a TV
    release's tokens after the show's title ("uk s01 s02 720p"); only a
    country directly before the season counts ("US Marshals S01" doesn't)."""
    words = []
    for t in tail:
        if _TITLE_END_RE.fullmatch(t):
            break
        if not _ANY_YEAR_RE.fullmatch(t):
            words.append(t)
    return _COUNTRY_TAGS.get(' '.join(words))


def _is_other_countrys(tail, media_title, tmdb_id=None):
    """Whether a TV release is another country's version of the show: "Alone
    UK" for the US "Alone", but not "Shameless UK" for the British
    "Shameless".  The show's country is TMDB's; unknown counts as another,
    but without a TMDB key there is nothing to go by and nothing is refused."""
    country = _country_tag(tail)
    if not country:
        return False
    from utils.tmdb import get_cached_tmdb_ids, get_show_countries
    tmdb_id = tmdb_id or get_cached_tmdb_ids().get('shows', {}).get(_normalize_title(media_title))
    countries = get_show_countries(tmdb_id)
    return countries is not None and country not in countries


def _release_matches_title(release_title, media_title, media_year=None, alt_years=(),
                           movie=False, tmdb_id=None):
    """True when a torrent release name plausibly belongs to *media_title*.

    Torrentio stream lists are keyed by IMDb id but polluted with
    mislabeled uploads (e.g. a "Fight Club" release inside The Fountain's
    list), so auto-add paths must sanity-check the release name before
    adding.  Accepts an exact normalized match or the media title as a
    token-aligned prefix of the parsed release name ("F1" → "F1 The
    Movie") — never the reverse, so a short junk name can't claim a
    longer title.  A leading article is stripped on both sides (scene
    names routinely drop the "The" the arr keeps).  When *media_year*
    is known (or embedded as "(YYYY)" in the media title), a release
    whose years ALL sit >1 away is rejected — this catches sequels
    riding the prefix rule ("Dune Part Two 2024" claiming "Dune" 2021)
    and same-name remakes.  *alt_years* are the film's other known years
    (Radarr's ``secondaryYear``: "Paranormal Activity" is 2009 in Radarr
    but premiered — and is named in most releases — as 2007); a release
    near any of them passes.  With *movie*, a sequel marker right after
    the title ("Paranormal Activity 2", "Rocky II", "Dune Part Two")
    rejects the release whatever its year — a sequel a year later passes
    the year check.  Movie-only: anime and TV names carry bare numbers.
    A TV release named for another country's version ("Alone UK S01" for
    the US "Alone") is another show (``_is_other_countrys``; *tmdb_id* is the
    wanted show's).
    """
    from utils.blackhole import parse_release_name
    raw_release = str(release_title or '')
    parsed, _season, _is_tv = parse_release_name(raw_release)
    media_raw = str(media_title or '')
    media = _BARE_YEAR_RE.sub('', media_raw)
    # Letters are joined in the release only for a dotted title: "I.T." is
    # not "It".
    join = bool(_DOTTED_TITLE_RE.search(media_raw))
    rel_tokens = _title_tokens(parsed, join)
    media_tokens = _title_tokens(media)
    if not media_tokens:
        return False
    if not rel_tokens or rel_tokens[:len(media_tokens)] != media_tokens:
        # The parser cuts a name at its first four-digit number, which can
        # be part of the title ("Blade.Runner.2049.2017", "1923.S01E01") —
        # try the whole name.
        rel_tokens = _title_tokens(re.sub(r'[._]+', ' ', raw_release), join)
        if rel_tokens[:len(media_tokens)] != media_tokens:
            return False
    if not movie and (_detect_tv_marker(raw_release)
                      or _SERIES_WORD_RE.search(re.sub(r'[._]+', ' ', raw_release))):
        # The parser keeps words of some packs' names and cuts others; read
        # the tag on the whole name too, "U.K." as one word.
        whole = _title_tokens(re.sub(r'[._]+', ' ', raw_release))
        tails = [t[len(media_tokens):] for t in (rel_tokens, whole)
                 if t[:len(media_tokens)] == media_tokens]
        if any(_is_other_countrys(t, media, tmdb_id) for t in tails):
            return False
    if media_year is None:
        m = _BARE_YEAR_RE.search(media_raw)
        if m:
            media_year = int(re.search(r'\d{4}', m.group(0)).group(0))
    # The film's known years; a release's years that are part of the title
    # itself (e.g. "1917") don't count as release-year evidence.
    known = []
    for y in (media_year, *(alt_years or ())):
        try:
            if y:
                known.append(int(y))
        except (TypeError, ValueError):
            pass
    years = [int(y) for y in _ANY_YEAR_RE.findall(raw_release) if y not in media_tokens]
    if movie and _is_sequel_tail(rel_tokens[len(media_tokens):]):
        # A number right before the film's own (main) year IS the film
        # ("Scream.5.2022" for Radarr's "Scream" 2022); otherwise it's
        # another entry ("Death.Note.2.The.Last.Name.2006").  Read on the
        # whole name: the parser cuts it at the year.
        whole = _title_tokens(re.sub(r'[._]+', ' ', raw_release), join)
        tail = whole[len(media_tokens):] if whole[:len(media_tokens)] == media_tokens else []
        own = str(known[0]) if known and media_year else None
        if not (own and len(tail) > 1 and tail[1] == own):
            return False
    # ±1 tolerance for release-date vs production-year tagging.
    if known and years and all(abs(y - k) > 1 for y in years for k in known):
        return False
    return True


def _extract_tmdb_entry_year(entry):
    """Pull a 4-digit year from a TMDB cache entry. Movies use
    ``release_date``, shows use ``first_air_date``. Returns int or None.
    """
    for key in ('release_date', 'first_air_date'):
        date = entry.get(key, '') or ''
        if isinstance(date, str) and len(date) >= 4 and date[:4].isdigit():
            return int(date[:4])
    return None


def _find_canonical_tmdb_via_prefix(parsed_title, parsed_year, is_tv,
                                    _tmdb_cache=None):
    """Token-aligned prefix lookup against the TMDB cache.

    Recovers the canonical TMDB entry when the parsed title contains
    extra tokens (actor names, genre tags) appended before the year —
    e.g.  parsed ``"Gattaca Ethan Hawke Sci Fi"`` + 1997 resolves to the
    cache entry for ``"Gattaca"``.  Complements the existing direct
    ``cached_tmdb_*.get(_norm)`` cascade step which only does an exact
    key match.

    Strict to limit false positives:
    - Token-aligned prefix on the cache key (release names start with
      the title; we don't accept mid-string matches).
    - Year confirmation when both sides have a year.
    - Single-token candidates require year confirmation (defends
      against cache entries titled "The" / "It" prefixing every release).
    - Multi-token candidates fail-open on missing entry-year (legacy
      entries lack ``release_date`` / ``first_air_date``).
    - Longest-prefix wins.

    Args:
        parsed_title: parsed-from-folder title string.
        parsed_year: parsed year int, or None.
        is_tv: True for shows, False for movies.
        _tmdb_cache: optional pre-loaded cache dict (for tests).

    Returns:
        Dict with ``title`` (canonical str) and ``tmdb_id`` (int) on hit,
        or None.  Safe under all error paths — never raises.
    """
    if not parsed_title:
        return None
    if _tmdb_cache is None:
        try:
            from utils import tmdb as _tmdb
            with _tmdb._cache_lock:
                _tmdb_cache = _tmdb._load_cache()
        except Exception as e:
            logger.debug("[library] canonical lookup cache load failed: %s", e)
            return None

    section_key = 'shows' if is_tv else 'movies'
    section = _tmdb_cache.get(section_key, {})
    if not section or not isinstance(section, dict):
        return None

    parsed_tokens = _norm_for_matching(parsed_title).split()
    if not parsed_tokens:
        return None

    best = None
    best_token_count = 0
    for cache_key, entry in section.items():
        try:
            if not isinstance(entry, dict) or not isinstance(cache_key, str):
                continue
            bare_key = _BARE_YEAR_RE.sub('', cache_key)
            candidate_tokens = _norm_for_matching(bare_key).split()
            if not candidate_tokens or len(candidate_tokens) > len(parsed_tokens):
                continue
            if parsed_tokens[:len(candidate_tokens)] != candidate_tokens:
                continue
            # Single-word cache title prefixing a multi-word parse:
            # demand year confirmation (fail-closed).
            if len(candidate_tokens) == 1 and len(parsed_tokens) > 1:
                if parsed_year is None:
                    continue
                entry_year = _extract_tmdb_entry_year(entry)
                if entry_year != parsed_year:
                    continue
            elif parsed_year is not None:
                # Multi-token candidate: fail-open on missing entry year.
                entry_year = _extract_tmdb_entry_year(entry)
                if entry_year is not None and entry_year != parsed_year:
                    continue
            if len(candidate_tokens) > best_token_count:
                title_str = entry.get('title')
                tmdb_id = entry.get('tmdb_id')
                if (isinstance(title_str, str) and title_str.strip()
                        and tmdb_id):
                    best = {'title': title_str.strip(), 'tmdb_id': tmdb_id}
                    best_token_count = len(candidate_tokens)
        except Exception as e:
            logger.debug("[library] skipping malformed cache entry %r: %s",
                         cache_key, e)
            continue
    return best


def _local_is_canonical(canonical, key, year, entries):
    """Whether the local title *key* (of *year*) is the TMDB entry
    *canonical* a debrid title resolved to, not another one of the same
    name.  *entries*: the TMDB cache's shows or movies.  Unknown = yes."""
    entry = (entries.get(f"{key} ({year})") if year else None) or entries.get(key)
    known = entry.get('tmdb_id') if isinstance(entry, dict) else None
    return not known or known == canonical['tmdb_id']


def _match_arr_entry(title, year, parsed_title, arr_map, arr_map_norm,
                     arr_by_tmdb, cached_tmdb, is_tv, max_season=0,
                     _tmdb_cache=None, title_tmdb_id=None):
    """Resolve a library title to an arr library entry (Sonarr/Radarr).

    The single implementation of the title-match cascade documented in
    CLAUDE.md — used by movie/show symlink dir selection and movie/show
    post-symlink rescan triggers.  Order:

    1. Year-qualified exact match — disambiguates same-title
       different-year entries (e.g. "The Bridge" 2011 vs 2013).
    2. Bare exact match, then fuzzy ``_norm_for_matching`` match — by id
       instead when the display title came from a TMDB entry that isn't the
       matched one.
    3. TMDB-cache key lookup.  The cache is keyed by the parsed-folder
       norm — callers pass ``parsed_title`` (preserved when the display
       title was upgraded to canonical) so renamed items still resolve.
       For TV, a season-aware sub-step uses the item's max season to
       disambiguate reboots/revivals sharing a title.
    4. Token-aligned prefix match against the TMDB cache — recovers
       parsed titles with appended actor/genre tokens (e.g. "Gattaca
       Ethan Hawke Sci Fi" → "Gattaca").

    Args:
        title: display title of the library item.
        year: item year int, or None.
        parsed_title: parsed-from-folder title (falls back to ``title``
            when falsy).
        arr_map: {lowercase title: arr info} exact-match map.
        arr_map_norm: {_norm_for_matching key: arr info} fuzzy map.
        arr_by_tmdb: {tmdb_id: arr info} map.
        cached_tmdb: {normalized title: tmdb_id} section from
            ``get_cached_tmdb_ids()`` (movies or shows).
        is_tv: True for shows, False for movies.
        max_season: (TV only) max season number for the season-aware
            fallback; 0/None skips that sub-step.
        _tmdb_cache: pre-loaded full TMDB cache for the prefix-match
            step (avoids per-call disk reads).
        title_tmdb_id: TMDB id of the entry the display title was taken
            from, when enrichment renamed the item (``_title_tmdb_id``).

    Returns the arr info dict, or None if nothing matched.
    """
    if year:
        arr_info = arr_map.get(f"{title} ({year})".lower())
        if arr_info:
            return arr_info
    arr_info = arr_map.get(title.lower()) or arr_map_norm.get(_norm_for_matching(title))
    if arr_info:
        # A display title taken from TMDB is only as good as its TMDB id:
        # "Alone UK" is titled "Alone" there, but isn't the arr's "Alone".
        if (title_tmdb_id and arr_info.get('tmdb_id')
                and arr_info['tmdb_id'] != title_tmdb_id):
            return arr_by_tmdb.get(title_tmdb_id)
        return arr_info

    parsed = parsed_title or title
    norm = _normalize_title(parsed)
    tmdb_id = (cached_tmdb.get(f"{norm} ({year})") if year else None) or cached_tmdb.get(norm)
    if tmdb_id:
        arr_info = arr_by_tmdb.get(tmdb_id)
        if arr_info:
            return arr_info
    if is_tv and max_season:
        from utils.tmdb import find_show_tmdb_id_by_season
        alt_id = find_show_tmdb_id_by_season(norm, max_season, year)
        if alt_id and alt_id != tmdb_id:
            arr_info = arr_by_tmdb.get(alt_id)
            if arr_info:
                return arr_info

    canonical = _find_canonical_tmdb_via_prefix(
        parsed, year, is_tv=is_tv, _tmdb_cache=_tmdb_cache,
    )
    if canonical:
        return arr_by_tmdb.get(canonical['tmdb_id'])
    return None


# Public aliases for cross-module reuse (e.g., debrid_client title matching)
parse_folder_name = _parse_folder_name
normalize_title = _normalize_title
norm_for_matching = _norm_for_matching
release_matches_title = _release_matches_title


def _build_tmdb_aliases():
    """Build alias maps from TMDB cache for title cross-referencing.

    When different sources use different names for the same title
    (e.g. debrid "Star Wars Andor" vs Sonarr "Andor"), both resolve
    to the same TMDB ID in the cache.  This reads the cache (no API
    calls) and returns mappings so the merge phase can match them.

    Returns (show_aliases, movie_aliases) where each is a dict of
    {normalized_title: set of other normalized_titles with same TMDB ID}.
    """
    try:
        from utils.tmdb import get_cached_tmdb_ids
    except ImportError:
        return {}, {}

    try:
        cached_ids = get_cached_tmdb_ids()
    except Exception as e:
        logger.debug(f"[library] TMDB alias cache load failed, skipping: {e}")
        return {}, {}

    def _aliases_for_section(section):
        id_to_titles = {}
        for norm_title, tmdb_id in section.items():
            id_to_titles.setdefault(tmdb_id, set()).add(norm_title)
        aliases = {}
        for titles in id_to_titles.values():
            if len(titles) > 1:
                for t in titles:
                    aliases[t] = titles - {t}
        return aliases

    return (
        _aliases_for_section(cached_ids.get('shows', {})),
        _aliases_for_section(cached_ids.get('movies', {})),
    )


def _season_merge_conflict(norm_key, max_season, year=None):
    """True when season-aware TMDB resolution redirects *norm_key* to a
    different show than its direct cache entry.

    Guards the pre-enrichment alias merges: the TMDB cache maps each
    parsed title to exactly one show, so a bare reboot-family title
    (cache key "daredevil" → "Daredevil: Born Again") drags releases of
    the sibling show ("Marvel's Daredevil" S03) into the wrong entry.
    Once merged, the enrichment-time season guard can't recover — its
    word-subset search on the merged title never matches the sibling.
    Kept unmerged, the pipeline self-heals: enrichment renames the item
    via ``find_show_by_season`` and ``_dedup_shows_by_external_id``
    folds it into the right show.

    Fail-open: returns False when there is no season data, no direct
    cache entry, or no covering sibling — so a cache that merely lags
    the newest season keeps merging exactly as before.
    """
    if not max_season:
        return False
    try:
        from utils.tmdb import get_cached_tmdb_ids, find_show_tmdb_id_by_season
        show_ids = get_cached_tmdb_ids().get('shows', {})
        direct_id = ((show_ids.get(f"{norm_key} ({year})") if year else None)
                     or show_ids.get(norm_key))
        if not direct_id:
            return False
        alt_id = find_show_tmdb_id_by_season(norm_key, max_season, year)
    except Exception as e:
        logger.debug("[library] season merge-veto check failed for %r: %s",
                     norm_key, e)
        return False
    return bool(alt_id and alt_id != direct_id)


def _max_episode_season(item):
    """Highest season number present in an item's ``_episodes`` keys.

    Falls back to the ``seasons`` count when episode filenames didn't
    parse (``_count_show_content`` fallback path) so the season-aware
    merge veto isn't silently disabled for those shows.  The count is
    always ≤ the true max season number, so the proxy can only err in
    the fail-open direction.  Movies carry neither key → 0.
    """
    eps = item.get('_episodes') or {}
    if eps:
        return max((sn for sn, _en in eps), default=0)
    seasons = item.get('seasons')
    return seasons if isinstance(seasons, int) and seasons > 0 else 0


class _WebDAVUnsupportedError(RuntimeError):
    """Zurg does not honor recursive PROPFIND.

    Raised either on first detection (folders returned with no files) or on
    subsequent scans once `_webdav_unsupported` has been memoized, so the
    caller can log the memoized case at DEBUG instead of repeating INFO.
    """


# Re-validate the persisted Zurg capability flag after this many seconds.
# A new Zurg release could add recursive PROPFIND support, so we don't
# want a single detection to permanently block the WebDAV path.
_WEBDAV_CAPABILITY_TTL_S = 7 * 24 * 3600

# Hard upper bound on the capability cache file size.  The legitimate
# document is a fixed-shape JSON object well under 1 KB; anything larger
# is a tampered or corrupted file we refuse to parse.
_WEBDAV_CAPABILITY_MAX_BYTES = 4096


# Schema version for the persisted library cache (movies/shows + path
# indexes).  Bump on incompatible field renames so an upgrade
# automatically discards stale on-disk caches instead of mis-loading
# them; in-memory state is unaffected.
#
# IMPORTANT: this is now the SOLE format gate.  The old zurgarr_version
# equality check was removed when get_data() dropped its synchronous
# fallback — version is stored for diagnostics only, never validated
# (see _serialize_cache_state).  Consequence: a semantic change to a
# persisted field — even a same-type meaning change — MUST bump this
# constant, or upgraded containers will silently load stale-shaped data.
_LIBRARY_CACHE_SCHEMA = 1

# Hard upper bound on the persisted library cache file size.  At ~1840
# items with full metadata, expected payloads are 5–10 MB; the cap is
# generous enough for libraries 2–3× larger before the scanner refuses
# to load.
_LIBRARY_CACHE_MAX_BYTES = 16 * 1024 * 1024

# A persisted cache whose `ts` is more than this many seconds in the
# future is rejected as clock-skew / tampering.  Mirrors the capability
# cache's posture; one day is loose enough to absorb container clock
# drift without letting a forged record permanently shadow a real scan.
_LIBRARY_CACHE_FUTURE_TS_TOLERANCE_S = 86400


def _strict_int(x):
    """True only for canonical Python ints, not bools.

    ``bool`` is a subclass of ``int`` in Python, so a hand-edited cache
    with ``"season": true`` would pass a naive ``isinstance(x, int)``
    check.  Used by the strict cache loader to reject such values.
    """
    return isinstance(x, int) and not isinstance(x, bool)


def _strict_number(x):
    """True only for canonical numeric types, not bools."""
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _serialize_cache_state(cache, path_index, local_path_index, alias_norms):
    """Build the schema-1 envelope that ``library_cache.json`` stores.

    Tuple-keyed indexes serialize as lists of ``[norm, sn, en, path]``
    rows because JSON object keys must be strings.  Alias sets become
    sorted lists for deterministic round-trip.
    """
    from version import VERSION as _VERSION
    return {
        'schema': _LIBRARY_CACHE_SCHEMA,
        'ts': time.time(),
        'zurgarr_version': _VERSION,  # diagnostic only — never validated on load
        'cache': cache,
        'path_index': [
            [norm, sn, en, p] for (norm, sn, en), p in path_index.items()
        ],
        'local_path_index': [
            [norm, sn, en, p] for (norm, sn, en), p in local_path_index.items()
        ],
        'alias_norms': {k: sorted(v) for k, v in alias_norms.items()},
    }


def _deserialize_cache_state(envelope):
    """Validate and convert the persisted envelope back to live state.

    Returns ``(cache, path_index, local_path_index, alias_norms)`` on
    success or ``None`` on any failure.  Strict-types throughout: any
    field of the wrong shape — including the ``bool``-as-``int`` trap —
    rejects the whole envelope.
    """
    if not isinstance(envelope, dict):
        return None
    # ``schema`` must be a strict int (rejects ``bool`` as well — see
    # ``_strict_int``) that equals the current schema.
    schema = envelope.get('schema')
    if not _strict_int(schema) or schema != _LIBRARY_CACHE_SCHEMA:
        return None
    ts = envelope.get('ts')
    if not _strict_number(ts):
        return None
    if ts > time.time() + _LIBRARY_CACHE_FUTURE_TS_TOLERANCE_S:
        return None

    cache = envelope.get('cache')
    if not isinstance(cache, dict):
        return None
    if not isinstance(cache.get('movies'), list):
        return None
    if not isinstance(cache.get('shows'), list):
        return None
    # Inner cache fields used by downstream consumers — strict-validate
    # so a tampered file can't silently feed wrong types into the UI
    # render path or scan-effects loop.  ``preferences`` is allowed to
    # be missing (some old envelopes won't have it); when present it
    # must be a dict.
    if 'preferences' in cache and not isinstance(cache['preferences'], dict):
        return None
    if not isinstance(cache.get('last_scan'), str):
        return None
    if not _strict_int(cache.get('scan_duration_ms')):
        return None
    # ``arr_degraded`` is a per-scan runtime signal for the recovery
    # snapshot writer — a warm-started payload must never replay a
    # previous run's degradation flag.
    cache.pop('arr_degraded', None)

    raw_pi = envelope.get('path_index')
    raw_lpi = envelope.get('local_path_index')
    raw_an = envelope.get('alias_norms')
    if not isinstance(raw_pi, list) or not isinstance(raw_lpi, list):
        return None
    if not isinstance(raw_an, dict):
        return None

    def _to_index(rows):
        out = {}
        for row in rows:
            if not isinstance(row, list) or len(row) != 4:
                return None
            norm, sn, en, p = row
            if not isinstance(norm, str) or not isinstance(p, str):
                return None
            if not _strict_int(sn) or not _strict_int(en):
                return None
            out[(norm, sn, en)] = p
        return out

    path_index = _to_index(raw_pi)
    if path_index is None:
        return None
    local_path_index = _to_index(raw_lpi)
    if local_path_index is None:
        return None

    alias_norms = {}
    for k, v in raw_an.items():
        if not isinstance(k, str) or not isinstance(v, list):
            return None
        if not all(isinstance(x, str) for x in v):
            return None
        alias_norms[k] = set(v)

    return cache, path_index, local_path_index, alias_norms


def _empty_scan_payload():
    """Pre-first-scan placeholder served by ``get_data``.

    Key set MUST mirror ``_scan_read``'s return payload — the UI and
    ``/api/library`` consumers destructure these fields unconditionally.
    """
    return {
        'movies': [],
        'shows': [],
        'preferences': {},
        'last_scan': None,
        'scan_duration_ms': 0,
        'arr_degraded': [],
    }


def _mount_path_on_disk(path):
    """*path* as it exists on the debrid mount.  Enumeration (TorBox mylist
    API / Zurg WebDAV) reports names with '&', which TorBox's mount drops
    from every folder and file name — fall back to that spelling when the
    original doesn't exist and the '&'-free one does.  Paths without '&'
    cost no filesystem call."""
    if not path or '&' not in path or os.path.exists(path):
        return path
    alt = path.replace('&', '')
    return alt if os.path.exists(alt) else path


def _release_folder_of(debrid_path, mount_target_pairs):
    """Release folder (blocklist key) of an episode's debrid path: the first
    component under its debrid mount — derived from the mount prefix, not by
    climbing past Season-dir names (a flat torrent literally named "Season 3
    (BluRay)" at mount root would make the climb overshoot to the mount root
    and silently no-op the block).  The climb — past a Season folder or a
    same-show subfolder — is kept only as a fallback for paths under no
    known mount."""
    for mount, _base in mount_target_pairs:
        if debrid_path.startswith(mount + os.sep):
            return debrid_path[len(mount) + 1:].split(os.sep, 1)[0]
    parent = os.path.dirname(debrid_path)
    parent_name = os.path.basename(parent)
    grandparent_name = os.path.basename(os.path.dirname(parent))
    if _match_season_dir(parent_name):
        # Abort the climb when the grandparent is empty or itself
        # season-shaped — the parent is then likely a flat release.
        if grandparent_name and not _match_season_dir(grandparent_name):
            return grandparent_name
    elif _same_show_subdir(parent_name, grandparent_name):
        return grandparent_name
    return parent_name


_YEAR_SUFFIX_RE = re.compile(r'\s*\(\d{4}\)\s*$')


def _switch_title_key(title):
    """Loose title key for the switch guard: ``_norm_for_matching`` with any
    "(YYYY)" suffix and the word "and" dropped — TorBox's mount drops '&'
    ("Upstairs..Downstairs") where Sonarr spells it out."""
    norm = _norm_for_matching(_YEAR_SUFFIX_RE.sub('', title or ''))
    return ' '.join(w for w in norm.split() if w != 'and')


# Any 19xx/20xx token not glued to letters or digits — "EDGE2020" is a
# release group, not a year.
_SWITCH_RAW_YEAR_RE = re.compile(r'(?<![A-Za-z0-9])(?:19|20)\d{2}(?![0-9])')


def _switch_alt_keys(entry):
    """Usable alternate-title keys of an arr entry.  Skips titles whose
    transliteration loses letters ("SING/シング: ネクストステージ" would key
    as "sing", the base film), keys too short or all digits to identify a
    title, and Sonarr's season-scoped scene titles ("Dexter" for "Dexter:
    New Blood" S09)."""
    keys = set()
    for alt in entry.get('alternateTitles') or ():
        if not isinstance(alt, dict) or not alt.get('title'):
            continue
        if alt.get('sceneSeasonNumber') is not None or alt.get('seasonNumber') not in (None, -1):
            continue
        t = alt['title']
        if any(not c.isascii() and unicodedata.category(c).startswith('L')
               and not unicodedata.normalize('NFKD', c).encode('ascii', 'ignore')
               for c in t):
            continue
        key = _switch_title_key(t)
        if len(key) >= 4 and not key.replace(' ', '').isdigit():
            keys.add(key)
    return keys


def _switch_release_dir(path, mount):
    """The release folder holding *path* under *mount*: the file's folder,
    or the one above when that is a Season folder or a same-show subfolder
    (``_same_show_subdir``).  None at the mount root."""
    parent = os.path.dirname(path)
    grandparent = os.path.dirname(parent)
    if _match_season_dir(os.path.basename(parent)):
        parent = grandparent
    elif (grandparent.startswith(mount + os.sep)
          and _same_show_subdir(os.path.basename(parent), os.path.basename(grandparent))):
        parent = grandparent
    if not parent.startswith(mount + os.sep):
        return None
    return os.path.basename(parent)


def verify_switch_identity(local_path, debrid_path, local_root, media_type, mounts,
                           listed_debrid_path=None):
    """Whether a prefer-debrid swap trades *local_path* for the same title.

    The swap deletes the local file, so it must never rest on the library's
    title matching or the TMDB title cache: prod 2026-10-26, a poisoned
    ``lucky (2017)`` cache entry merged "Lucky" with "Logan Lucky" and the
    local film was replaced by the other one.  The Sonarr/Radarr entry that
    owns the local folder is the authority: the debrid release's own folder
    name must carry that entry's title (or one of its alternate titles), and
    its year, when it has one, must be within a year of the entry's.  A
    yearless movie release is refused, and so is a yearless show release
    unless it carries the entry's main title and no other Sonarr entry or
    TMDB reboot family shares it.  A file in a same-show subfolder is judged
    by that folder's name too, and both must pass: a "(1978) + (2004)" pack
    reads as the 1978 show while its "(2004) S01" folder holds the other.
    Anything unknown refuses, and the next pass retries.  Residual: a yearless show release of a same-named show
    that is in neither Sonarr nor the TMDB cache can still pass.

    mounts: debrid mount roots the release must sit under.
    listed_debrid_path: the path as the debrid API lists it, tried first —
    TorBox's mount drops '&' that the listed name keeps.

    Returns ``(ok, reason)``.
    """
    if media_type not in ('show', 'movie'):
        return False, f'unknown media type {media_type!r}'
    is_tv = media_type == 'show'
    if is_tv and any(_same_release_key(part) in _unchecked_releases
                     for p in (listed_debrid_path, debrid_path) for part in (p or '').split(os.sep)):
        return False, 'its episode numbers could not be checked against Sonarr'
    try:
        from utils.arr_client import get_download_service
        client, svc = get_download_service(media_type)
        if svc != ('sonarr' if is_tv else 'radarr'):
            return False, 'no Sonarr/Radarr to confirm the title'
        entries = (_get_sonarr_series_list(client) if is_tv
                   else _get_radarr_movies_list(client))
    except Exception as e:
        return False, f'Sonarr/Radarr lookup failed: {e}'
    if not entries:
        return False, 'Sonarr/Radarr unavailable (no titles returned)'

    top = os.path.relpath(local_path, local_root).split(os.sep, 1)[0]
    owners = [x for x in entries
              if os.path.basename((x.get('path') or '').rstrip('/')) == top]
    if len(owners) != 1:
        return False, f'no single Sonarr/Radarr entry owns "{top}"'
    owner = owners[0]
    main_key = _switch_title_key(owner.get('title'))
    owner_keys = ({main_key} | _switch_alt_keys(owner)) - {''}
    owner_year = owner.get('year') or None
    shared = set()
    for x in entries:
        if x is not owner:
            shared.add(_switch_title_key(x.get('title')))
            shared |= _switch_alt_keys(x)
    try:
        from utils.tmdb import get_yearless_collision_bases
        families = {_switch_title_key(b) for b in
                    get_yearless_collision_bases().get('shows' if is_tv else 'movies', ())}
    except Exception:
        families = set()

    # Each debrid path is judged by every folder naming it: its release,
    # and the same-show subfolder the file sits in when there is one — a
    # "(1978) + (2004)" pack reads as the 1978 show while its
    # "... (2004) S01" folder holds the other one, so the subfolder's
    # title and year must agree too.
    candidates = []
    for path in (listed_debrid_path, debrid_path):
        if not path:
            continue
        mount = next((m.rstrip(os.sep) for m in mounts
                      if m and path.startswith(m.rstrip(os.sep) + os.sep)), None)
        name = mount and _switch_release_dir(path, mount)
        if not name:
            continue
        names = [name]
        holder = os.path.basename(os.path.dirname(path))
        if holder != name and _loosely_same_show(holder, name):
            return False, f'"{name}" does not plainly say which show it holds'
        if holder != name and not _match_season_dir(holder):
            names.append(holder)
        if names not in candidates:
            candidates.append(names)
    if not candidates:
        return False, 'debrid file is under no known mount'

    owner_title = owner.get('title')
    reason = ''
    for names in candidates:
        why = next((w for w in (_switch_release_refusal(
            release, is_tv, owner_keys, owner_year, main_key, shared, families,
            owner_title)
            for release in names) if w), '')
        if not why:
            return True, ''
        reason = reason or why
    return False, reason


def _switch_release_refusal(release, is_tv, owner_keys, owner_year, main_key,
                            shared, families, name):
    """Why *release* (a debrid folder name) can't be the arr title *name*,
    or '' when it reads as that title (``verify_switch_identity``)."""
    if not is_tv and _is_extras_release(release):
        return f'release "{release}" holds only the film\'s extras'
    title, year = _parse_folder_name(release)
    key = _switch_title_key(title)
    if not key or key not in owner_keys:
        return f'release "{release}" reads as "{title}", not "{name}"'
    if not year:
        # The parser stops at the first quality word, so an edition word
        # hides a later year ("Dune.Extended.Edition.1984" -> no year).
        title_words = set(key.split())
        years = [int(m.group(0)) for m in _SWITCH_RAW_YEAR_RE.finditer(release)
                 if m.group(0) not in title_words]
        if years:
            year = next((y for y in years if owner_year and abs(y - int(owner_year)) <= 1),
                        years[0])
    if year:
        if not owner_year:
            return f'"{name}" has no year in Sonarr/Radarr to check {year} against'
        if abs(int(year) - int(owner_year)) > 1:
            return f'release "{release}" is from {year}, "{name}" from {owner_year}'
    elif not is_tv:
        return f'release "{release}" has no year to tell which "{title}" it is'
    elif key != main_key or key in shared or key in families:
        return (f'release "{release}" has no year and "{title}" '
                f'is the title of more than one show')
    return ''


# A handful of finished-but-not-present TorBox rows is normal (prod
# 2026-11-30: 24 expired / reported missing of 1,633).  _scan_torbox_via_api
# leaves those out, but distrusts the whole listing when there are more
# than this many AND they are over half of the finished rows — a reply to
# doubt, not a mass expiry.  At or below the floor they are always left out.
_TB_DEAD_ROWS_TRUST_FLOOR = 10


class LibraryScanner:
    # Guards the three Wanted-recovery memo dicts (_wanted_tb_cooldown,
    # _wanted_rd_miss, _wanted_no_results).  The scan-effects thread owns all
    # writes during a pass; HTTP threads read snapshots (/api/stuck) and clear
    # keys (retry action).  Bare membership checks on the effects thread stay
    # lock-free (GIL-atomic, no iteration); anything that iterates, copies,
    # rebinds, or mutates must hold this.  Class-level so test instances built
    # via __new__ (bypassing __init__) still have it.
    _wanted_memo_lock = threading.Lock()

    def __init__(self):
        self._mount_path = _discover_mount()
        self._local_movies_path = os.environ.get('BLACKHOLE_LOCAL_LIBRARY_MOVIES', '').strip() or None
        self._local_tv_path = os.environ.get('BLACKHOLE_LOCAL_LIBRARY_TV', '').strip() or None
        self._cache = None
        self._cache_time = 0
        self._ttl = 600
        # Set by _scan_mount when a walk is truncated (deadline hit or the
        # listing raised — e.g. a TorBox 429). _scan_read reads it right after
        # the (synchronous) TB scan to decide whether to fall back to the
        # last-known-good TB set instead of overwriting with partial data.
        self._last_scan_mount_truncated = False
        # Last COMPLETE TorBox scan results, kept in memory so an incomplete
        # scan doesn't drop TB titles to "Wanted". In-memory only — lost on
        # restart, repopulated by the first complete scan.
        self._last_tb_movies = None
        self._last_tb_shows = None
        self._lock = threading.Lock()
        self._scanning = False
        self._effects_running = False
        self._path_index = {}
        self._local_path_index = {}
        self._path_lock = threading.Lock()
        # {(norm, sn): timestamp} — suppress re-search for 1 hour.  No lock:
        # only touched from _search_for_missing_episodes, whose sole caller
        # (_scan_effects) is serialized by _effects_running under self._lock.
        self._search_cooldown = {}
        # {imdb_or_imdb:s:e: monotonic ts} — suppress re-probing a Wanted ghost
        # against Torrentio/TorBox for _WANTED_TB_RECOVERY_COOLDOWN after a miss
        # or a grab, so a deep backlog isn't re-walked every scan.
        self._wanted_tb_cooldown = {}
        # {imdb_or_imdb:s:e: monotonic ts} — titles whose RD probe-add came
        # back uncached (or filter-blocked).  Longer-lived than the TB
        # cooldown (_WANTED_RD_MISS_TTL) so the same title isn't add/delete
        # churned against RD every few hours; a miss usually means RD lacks
        # the content family, not just that one release.
        self._wanted_rd_miss = {}
        # {imdb_or_imdb:s:e: monotonic ts} — Torrentio returned no usable
        # results for the title.  Leg-independent (nothing for either leg to
        # add), so it gates the pass before the per-leg memos; expires on the
        # short TB cooldown TTL so newly-released content isn't held back.
        self._wanted_no_results = {}
        # Rehydrate the three memo dicts from the last persisted snapshot so
        # a container restart doesn't re-probe the whole Wanted backlog
        # through Torrentio + TB checkcached (observed live: a restart mid-
        # drain re-ground all ~135 titles, burning the very TB create budget
        # the memos exist to protect).
        self._load_wanted_memos()
        self._alias_norms = {}     # {norm_title: set of alias norm_titles}
        self._prefer_local_refusals_logged = set()   # (norm, reason) already logged
        self._prefer_local_kept = {}   # (norm, service, torrent id) -> when its release was refused
        try:
            self._debrid_unavailable_days = int(env_or_default('DEBRID_UNAVAILABLE_THRESHOLD_DAYS', '3'))
        except (ValueError, TypeError):
            self._debrid_unavailable_days = 3
        try:
            self._force_grab_max_attempts = int(os.environ.get('FORCE_GRAB_MAX_ATTEMPTS', '12'))
        except (ValueError, TypeError):
            self._force_grab_max_attempts = 12
        try:
            self._pending_warning_hours = int(env_or_default('PENDING_WARNING_HOURS', '24'))
        except (ValueError, TypeError):
            self._pending_warning_hours = 24
        self._last_had_local = None    # None=unknown, True=had local content
        self._local_drop_alerted = False
        self._local_empty_scans = 0    # consecutive scans with zero local items

        # Memoized capability: once we detect that Zurg does not honor
        # `Depth: infinity`, skip the doomed PROPFIND on every subsequent
        # scan and go straight to FUSE.  `_logged` tracks whether the
        # detection message has already been emitted at INFO so subsequent
        # fallbacks don't spam the log every cache TTL.  The flag is
        # persisted to `library_capabilities.json` so a container restart
        # doesn't re-pay the doomed PROPFIND cost on every cold scan; the
        # cache is re-validated after 7 days and on ZURG_VERSION change.
        self._webdav_unsupported = False
        self._webdav_unsupported_logged = False
        self._capabilities_path = os.path.join(
            os.environ.get('CONFIG_DIR', '/config'),
            'library_capabilities.json',
        )
        self._load_webdav_capability()

        # Persisted snapshot of the last successful scan — populated on
        # every scan completion and reloaded on startup so the Library
        # page renders the last-known-good list immediately instead of
        # waiting on a cold scan (51s on the user's instance, where
        # Zurg lacks recursive PROPFIND so the FUSE walk is the only
        # path).  Strict validation; any failure mode falls back to
        # current behavior (fresh scan).
        self._library_cache_path = os.path.join(
            os.environ.get('CONFIG_DIR', '/config'),
            'library_cache.json',
        )
        self._load_persisted_cache()

        # Per-title basename sets of previously-created debrid symlinks.
        # Used to classify new symlink_created events as "new import" vs
        # "upgrade (replaced prior file)" vs "state_init" (first scan after
        # restart, can't tell).  Persisted across restarts so a container
        # restart doesn't mis-label every existing symlink as an upgrade.
        self._scan_state_path = os.path.join(
            os.environ.get('CONFIG_DIR', '/config'),
            'library_scan_state.json',
        )
        self._last_symlinked_files = {}   # title -> set(basename)
        self._state_was_bootstrapped = not os.path.isfile(self._scan_state_path)
        if not self._state_was_bootstrapped:
            # Guard against a tampered/corrupt state file — the loader must
            # never take the scanner offline.  A 10 MB cap prevents a
            # malicious file from swallowing RAM; on any validation miss we
            # wipe state and treat the next scan as a fresh bootstrap.
            try:
                import json as _json
                try:
                    if os.path.getsize(self._scan_state_path) > 10 * 1024 * 1024:
                        raise ValueError('scan state file too large')
                except OSError:
                    pass
                with open(self._scan_state_path, 'r', encoding='utf-8') as fh:
                    raw = _json.load(fh)
                if not isinstance(raw, dict):
                    raise ValueError('scan state root is not an object')
                titles = raw.get('titles', {})
                if not isinstance(titles, dict):
                    raise ValueError('scan state "titles" is not an object')
                self._last_symlinked_files = {
                    t: {b for b in v if isinstance(b, str)}
                    for t, v in titles.items()
                    if isinstance(t, str) and isinstance(v, list)
                }
            except (OSError, ValueError, TypeError, AttributeError) as e:
                logger.warning(f"[library] Could not load scan state: {e}")
                self._last_symlinked_files = {}
                self._state_was_bootstrapped = True

        if self._mount_path:
            logger.info(f"[library] Mount path: {self._mount_path}")
        else:
            logger.warning("[library] No rclone mount discovered; debrid library will be empty")

        if self._local_movies_path:
            logger.info(f"[library] Local movies: {self._local_movies_path}")
        if self._local_tv_path:
            logger.info(f"[library] Local TV: {self._local_tv_path}")

    def is_scanning(self):
        with self._lock:
            return self._scanning

    def get_cached_stats(self):
        """Return composition stats from the current cache, or ``None``.

        Non-blocking and never triggers a scan — the status dashboard
        polls /api/status every few seconds and must not stall waiting
        on a fresh library scan.

        Snapshots the top-level ``movies``/``shows`` lists under
        ``_lock`` because ``_scan_effects._cleanup_disc_rips`` does an
        in-place ``movies[:] = [...]`` slice-assignment AFTER the cache
        has been published to readers (refresh() publishes before
        running effects).  Iterating that list without a snapshot can
        skip or double-count items mid-cleanup.
        """
        with self._lock:
            cache = self._cache
            if not cache:
                return None
            snapshot = {
                'movies': list(cache.get('movies') or []),
                'shows': list(cache.get('shows') or []),
                'last_scan': cache.get('last_scan'),
                'scan_duration_ms': cache.get('scan_duration_ms'),
            }
        try:
            return compute_library_stats(snapshot)
        except Exception:
            return None

    def _get_pref(self, norm, preferences):
        """Look up a preference by normalized title, checking aliases if needed.

        Year-qualified reboot-family norms (``icarly (2007)``) fall back to
        the bare base — the UI saves prefs under the bare title, and a
        title-level preference reasonably applies to every sibling.
        """
        pref = preferences.get(norm)
        if not pref:
            for alias in self._alias_norms.get(norm, ()):
                pref = preferences.get(alias)
                if pref:
                    break
        if not pref:
            m = re.match(r'^(.+)\s+\(\d{4}\)$', norm)
            if m:
                pref = preferences.get(m.group(1))
        return pref

    def _route_for(self, norm, preferences):
        """Map a stored preference to an ``ensure_and_search`` route selector.

        Returns True for prefer-debrid (force-grab debrid copies),
        False for prefer-local, and None when no preference is set
        (gap-fill only — Sonarr's own routing tag decides the destination).
        """
        pref = self._get_pref(norm, preferences)
        if pref == 'prefer-debrid':
            return True
        if pref == 'prefer-local':
            return False
        return None

    def _compute_missing_episodes(self, show):
        """Return ``[(season, episode), ...]`` of aired episodes that the
        scan did not find under any source.

        For a show Sonarr tracks, Sonarr's own monitored episodes are the
        ones expected: TMDB can number seasons differently (Sister Wives
        S02E12 is Sonarr's S03E01), and Sonarr is who gets asked for them.
        Its list is fetched only when TMDB or Sonarr's counts show a gap;
        ``[]`` when it can't be read.  Other shows go by TMDB's cache.

        Defends the "Lucky Hank E04" user story: an aired episode the TMDB
        cache expects but neither debrid nor local holds a file for.  Specials
        (season 0) and unaired episodes are excluded at the TMDB helper.
        Seasons listed in ``show['unmonitored_seasons']`` are also excluded
        — otherwise gap-fill would fan out a search per season only for
        ``ensure_and_search`` to short-circuit with "all unmonitored",
        which costs one Sonarr round-trip per skipped season.

        Returns ``[]`` when neither Sonarr nor TMDB's cache can say —
        an empty return must be treated as "don't know" so we never trigger
        a spurious search for a title we lack ground truth on.
        """
        from utils.tmdb import get_cached_episode_list
        norm = _normalize_title(show.get('title', ''))
        expected = get_cached_episode_list(norm, show.get('year'))
        series_id = show.get('_sonarr_series_id')
        if series_id is None:
            series_id = show.get('_sonarr_id')      # a fully missing show
        if not expected and not (series_id is not None and show.get('missing_episodes')):
            return []
        unmonitored = set(show.get('unmonitored_seasons') or ())
        present = set()
        for sd in show.get('season_data', []):
            sn = sd.get('number')
            if not sn:
                continue
            for ep in sd.get('episodes', []):
                en = ep.get('number')
                if en and ep.get('source') in ('debrid', 'local', 'both'):
                    present.add((sn, en))

        def absent(keys):
            return [k for k in keys if k[0] not in unmonitored and k not in present]

        missing = absent((ep['season'], ep['number']) for ep in expected)
        if series_id is None or not (missing or show.get('missing_episodes')):
            return missing
        return absent(self._sonarr_expected_episodes(series_id))

    @staticmethod
    def _sonarr_expected_episodes(series_id):
        """Sorted (season, episode) keys of a series' aired, monitored
        episodes Sonarr has no file for, specials left out; ``[]`` when
        Sonarr doesn't answer."""
        from utils.arr_client import _airs_later, get_download_service
        try:
            client, svc = get_download_service('show')
        except Exception:
            return []
        if not client or svc != 'sonarr':
            return []
        return sorted((e['seasonNumber'], e['episodeNumber'])
                      for e in _get_sonarr_episodes(client, series_id) or []
                      if e.get('seasonNumber') and e.get('episodeNumber')
                      and e.get('monitored') and not e.get('hasFile') and not _airs_later(e))

    @classmethod
    def _on_torbox_mounts(cls, path, tb_mount):
        """Whether *path* is on TorBox's mount or the TorBox fast lane's —
        either way a TorBox torrent, never one on Real-Debrid/AllDebrid."""
        if not tb_mount:
            return False
        p = os.path.abspath(path)
        return any(p.startswith(os.path.abspath(mount) + os.sep)
                   for mount in (tb_mount, cls._discover_fast_lane_mount(tb_mount)) if mount)

    @staticmethod
    def _discover_fast_lane_mount(tb_mount):
        """The TorBox fast lane's mount next to *tb_mount*, or None when the
        lane is off or its mount isn't up (links there would dangle)."""
        from utils.debrid_routing import TORBOX_FAST, fast_lane_enabled, mount_for_debrid
        if not tb_mount or not fast_lane_enabled():
            return None
        path = mount_for_debrid(TORBOX_FAST, rclone_mount_base=os.path.dirname(
            os.path.normpath(tb_mount)))
        return path if path and os.path.ismount(path) else None

    @classmethod
    def _debrid_mount_target_pairs(cls, real_mount, symlink_base):
        """Per-debrid (rclone mount, symlink target base) pairs: Zurg's first
        (the primary), then TorBox's and the TorBox fast lane's when their
        mounts are up — so episodes on each get links at their own base,
        keeping the RD/TB split Plex libraries depend on."""
        pairs = [(real_mount, symlink_base)]
        try:
            from utils.debrid_routing import TORBOX, TORBOX_FAST, symlink_target_base_for_debrid
            tb_mount = cls._discover_torbox_mount()
            if tb_mount:
                tb_base = symlink_target_base_for_debrid(TORBOX)
                if tb_base:
                    pairs.append((os.path.realpath(tb_mount), tb_base))
                fast_mount = cls._discover_fast_lane_mount(tb_mount)
                fast_base = symlink_target_base_for_debrid(TORBOX_FAST)
                if fast_mount and fast_base:
                    pairs.append((os.path.realpath(fast_mount), fast_base))
        except Exception as e:
            logger.debug(f"[library] TB symlink pair resolution failed: {e}")
        return pairs

    @staticmethod
    def _discover_torbox_mount():
        """Return the TorBox rclone-mount path inside the container, or
        ``None`` when TB isn't configured / hasn't come up yet.

        Plan 39 phase 4 — defers to ``utils.debrid_routing.mount_for_debrid``
        for the path computation so the per-debrid mount contract lives in
        one place (also used by blackhole.py and debrid_health.py).  The
        ``isdir`` check protects against the partial-config case where
        ``TORBOX_API_KEY`` is set but ``TORBOX_WEBDAV_USER/PASS`` is not
        — the mount doesn't come up, so scanning would just walk an empty
        bind-only dir.  Returning None there avoids logging confusing
        "no items on TB mount" messages.
        """
        from utils import boot_layout
        if not boot_layout.torbox_mount_started():   # the mount that's running
            return None
        try:
            from utils.debrid_routing import mount_for_debrid, TORBOX
        except Exception:
            return None
        path = mount_for_debrid(TORBOX)
        # Must be both a directory AND have at least one entry to be a
        # real mount (an empty bind dir would have no entries; a live
        # FUSE mount surfaces TB's category folders even when the
        # account has zero torrents — they appear as empty dirs).
        if not path or not os.path.isdir(path):
            return None
        try:
            # Accept the mount if listdir succeeds (even if empty).  We
            # don't require content — an empty TB account is a valid
            # state, just yields zero library items.
            os.listdir(path)
        except OSError:
            return None
        return path

    @staticmethod
    def _normalize_episodes_for_merge(eps):
        """Coerce an ``_episodes`` value into the dict-of-info-dicts shape.

        ``_scan_mount`` emits the dict shape (see library.py:4543).  The
        WebDAV path omits the field, and a few legacy tests still feed a
        list of ``(season, ep)`` tuples — both must merge cleanly into
        the dict-form output that downstream consumers expect.
        """
        if isinstance(eps, dict):
            return dict(eps)
        if not eps:
            return {}
        out = {}
        for e in eps:
            key = tuple(e) if isinstance(e, list) else e
            if isinstance(key, tuple) and len(key) == 2:
                out[key] = {}
        return out

    @staticmethod
    def _union_tb_items(last_good, partial):
        """Union two TorBox item lists, keyed by normalized title.

        Used to recover from an incomplete TB scan: ``last_good`` is the most
        recent COMPLETE scan, ``partial`` is the truncated current scan.
        Partial entries win on collision (fresh data), and titles present
        only in ``last_good`` are carried over so a rate-limited walk doesn't
        drop them to "Wanted". Movies and shows are unioned separately by the
        caller, so there's no cross-type key collision.

        Keyed by ``_show_norm`` to match the keying ``_scan_mount`` and
        ``_merge_alt_debrid_items`` already use — reboot-family shows carry
        a year-qualified ``_norm_key`` so siblings stay separate; same-title
        movies (e.g. ``Dune (1984)`` vs ``Dune (2021)``) still collapse to
        one entry inside a single scan, so the union introduces no new
        title-loss beyond that pre-existing pipeline limitation.
        """
        by_key = {}
        for it in (last_good or []):
            by_key[_show_norm(it)] = it
        for it in (partial or []):
            by_key[_show_norm(it)] = it
        return list(by_key.values())

    @staticmethod
    def _merge_alt_debrid_items(primary_movies, primary_shows,
                                alt_movies, alt_shows):
        """Merge alt-debrid items into the primary lists.

        Plan 39 phase 4 — items unique to the alt debrid are appended.
        Items present on BOTH debrids (matched by normalized title) keep
        the primary entry but gain ``has_alt_source=True`` and
        ``alt_source_debrid=<alt name>`` so the UI can render a
        "RD + TB" pair-badge instead of two cards.

        Match is by ``_show_norm`` — the same key the rest of the merge
        pipeline uses.  Reboot-family shows carry a year-qualified
        ``_norm_key`` so siblings stay separate; movies still key by bare
        normalized title, so same-title-different-year films (e.g.
        ``Dune (1984)`` vs ``Dune (2021)``) collapse into one card if
        both mounts have both.  That's a known limitation; in practice
        the cache rarely holds two films of the same title.
        """
        if not (alt_movies or alt_shows):
            return primary_movies, primary_shows

        def _key(item):
            return _show_norm(item)

        primary_movie_keys = {_key(m): m for m in primary_movies}
        primary_show_keys = {_key(s): s for s in primary_shows}

        for it in alt_movies:
            k = _key(it)
            if k and k in primary_movie_keys:
                primary_movie_keys[k]['has_alt_source'] = True
                primary_movie_keys[k]['alt_source_debrid'] = it.get('source_debrid')
                # The linker falls back to it when the primary copy holds
                # no film (broken torrent, extras-only release) — only for
                # the same film: movies merge by bare title, and Dune (1984)
                # must not stand in for Dune (2021).
                if it.get('path') and _same_film_year(primary_movie_keys[k].get('year'),
                                                      it.get('year')):
                    primary_movie_keys[k].setdefault('alt_path', it['path'])
            else:
                primary_movies.append(it)
                if k:
                    primary_movie_keys[k] = it

        for it in alt_shows:
            k = _key(it)
            if k and k in primary_show_keys:
                primary_show_keys[k]['has_alt_source'] = True
                primary_show_keys[k]['alt_source_debrid'] = it.get('source_debrid')
                # Merge episode sets so the season/episode counts reflect
                # the union — TB might have episodes RD doesn't.
                #
                # ``_scan_mount`` (library.py:4543) produces ``_episodes``
                # as a dict keyed by ``(season, ep)`` with episode-info
                # dict values; the WebDAV scan path leaves the field
                # absent.  We also defensively handle the legacy
                # list-of-tuples shape that earlier tests pinned, so a
                # mixed-shape merge (one side dict, one side list) still
                # works — but always emit the dict shape, since the rest
                # of the pipeline (e.g. ``_dedup_by_tmdb``,
                # episode-level cross-ref) expects dict keys + info
                # values.  Primary wins on dupes so the canonical path /
                # source-debrid badge stays consistent.
                p_eps = primary_show_keys[k].get('_episodes')
                a_eps = it.get('_episodes')

                merged_eps = LibraryScanner._normalize_episodes_for_merge(p_eps)
                a_norm = LibraryScanner._normalize_episodes_for_merge(a_eps)
                if a_norm:
                    for ek, ev in a_norm.items():
                        # Primary wins on dupes, except an inferred copy of
                        # the primary gives way to one of the show's own.
                        if ek not in merged_eps or (
                                merged_eps[ek].get('_attributed_yearless')
                                and not ev.get('_attributed_yearless')):
                            merged_eps[ek] = ev
                    primary_show_keys[k]['_episodes'] = merged_eps
                    prim = primary_show_keys[k]
                    if _all_inferred({'_episodes': p_eps}) and not _all_inferred(it):
                        # The primary only holds yearless inferred releases:
                        # the card's folder and source badge are the alt's.
                        alt_src = prim.get('source_debrid')
                        prim['path'] = it.get('path', prim.get('path'))
                        prim['source_debrid'] = it.get('source_debrid')
                        prim['alt_source_debrid'] = alt_src
                    unique_seasons = {s for s, _e in merged_eps} if merged_eps else set()
                    primary_show_keys[k]['seasons'] = len(unique_seasons)
                    primary_show_keys[k]['episodes'] = len(merged_eps)
            else:
                primary_shows.append(it)
                if k:
                    primary_show_keys[k] = it

        return primary_movies, primary_shows

    @staticmethod
    def _dedup_by_tmdb(items, aliases):
        """Merge items that share a TMDB ID but have different normalized titles.

        Torrents on the debrid mount may use different names for the same
        show (e.g. "Andor" vs "Star Wars Andor").  _scan_mount groups by
        normalized title, so they end up as separate entries.  This merges
        them using the TMDB alias map, combining episodes and preferring
        the title with a year or better capitalization.
        """
        if not aliases:
            logger.debug("[library] TMDB alias map empty, skipping debrid dedup")
            return items

        # Season-aware merge veto (shows only): the alias map trusts the
        # cache's one-show-per-title mapping, but a bare reboot-family
        # title can point at the wrong sibling for the seasons an item
        # actually holds (see _season_merge_conflict).  Precompute each
        # key's max season/year across its items so either side of a
        # candidate pairing can be checked.  Upstream (_scan_mount /
        # _merge_alt_debrid_items) already collapses same-normalized-key
        # items, so the max() aggregation below is defensive — if
        # duplicate keys ever leak in, over-approximating max_season
        # only errs toward keeping items separate.
        key_max_season = {}
        key_year = {}
        for item in items:
            k = _show_norm(item)
            if not aliases.get(k):
                continue
            mx = _max_episode_season(item)
            if mx > key_max_season.get(k, 0):
                key_max_season[k] = mx
            if k not in key_year and item.get('year'):
                key_year[k] = item['year']

        veto_memo = {}

        def _vetoed(k):
            if k not in veto_memo:
                conflict = _season_merge_conflict(
                    k, key_max_season.get(k, 0), key_year.get(k))
                if conflict:
                    logger.info(
                        "[library] season-aware dedup veto: %r S%02d resolves "
                        "to a different TMDB show than its cache entry — "
                        "kept as a separate item for enrichment to re-resolve",
                        k, key_max_season.get(k, 0))
                veto_memo[k] = conflict
            return veto_memo[k]

        # Keys held by identity-unknown reboot-family items.  Guarded in
        # BOTH directions: an ambiguous item must not hop into a sibling,
        # and an attributed sibling must not hop into the ambiguous item's
        # bare key (the bare cache entry shares a tmdb_id with one sibling,
        # making them aliases of each other).
        ambiguous_keys = {
            _show_norm(i) for i in items if i.get('_ambiguous_reboot')
        }

        # Map each norm key to its canonical (first-seen) key via aliases
        canon = {}  # norm_key -> canonical norm_key
        for item in items:
            key = _show_norm(item)
            if key in canon:
                continue
            # Identity-unknown reboot-family items must not alias-hop into
            # a year-qualified sibling — that would attribute their episodes
            # to a show that episode-shape resolution already declined to
            # pick.  They stay on their own (bare) key.
            if item.get('_ambiguous_reboot') or key in ambiguous_keys:
                canon[key] = key
                continue
            # Check if any existing canonical key is an alias of this key
            for alias in sorted(aliases.get(key, ())):
                if alias in canon:
                    if _vetoed(key) or _vetoed(alias):
                        continue
                    if alias in ambiguous_keys or canon[alias] in ambiguous_keys:
                        continue
                    canon[key] = canon[alias]
                    break
            if key not in canon:
                canon[key] = key

        # Group items by canonical key
        groups = {}  # canonical_key -> list of items
        for item in items:
            key = _show_norm(item)
            ckey = canon[key]
            groups.setdefault(ckey, []).append(item)

        # Merge each group
        result = []
        for ckey, group in groups.items():
            if len(group) == 1:
                result.append(group[0])
                continue

            # Pick the best title: prefer one with a year, then better caps
            # A film's own folder beats a release of its extras only.
            films = [item for item in group
                     if not _is_extras_release(os.path.basename(item.get('path') or ''))]
            films = films or group
            # A release placed under this show only by inference never
            # lends the card its title, year or folder when another item
            # of the show's own is there.
            films = [i for i in films
                     if i.get('_episodes') and not _all_inferred(i)] or films
            best = films[0]
            for item in films[1:]:
                if item.get('year') and not best.get('year'):
                    best = item
                elif not best.get('year'):
                    if item['title'][0:1].isupper() and not best['title'][0:1].isupper():
                        best = item

            merged = dict(best)
            if merged.get('type') == 'movie' and not merged.get('year'):
                # Same TMDB id: a year any copy carries is the film's.
                merged['year'] = next((i['year'] for i in group if i.get('year')), None)
            if merged.get('type') == 'movie' and not merged.get('alt_path'):
                # Another folder of the same film for the linker to fall back
                # to — same title only: alias merges can be wrong (Lucky /
                # Logan Lucky).
                same = [i for i in films if i is not best
                        and _normalize_title(i['title']) == _normalize_title(best['title'])]
                fallback = next((i.get('path') or i.get('alt_path') for i in same
                                 if i.get('path') or i.get('alt_path')), None)
                if fallback:
                    merged['alt_path'] = fallback

            # Use earliest date_added from the group (skip 0 = stat failure)
            dates = [item.get('date_added', 0) for item in group if item.get('date_added', 0) > 0]
            if dates:
                merged['date_added'] = min(dates)

            # Merge episodes from all items in the group (shows only)
            if any(item.get('_episodes') for item in group):
                merged_eps = dict(merged.get('_episodes', {}))
                for item in group:
                    if item is best:
                        continue
                    for ep_key, ep_info in item.get('_episodes', {}).items():
                        if ep_key not in merged_eps:
                            merged_eps[ep_key] = ep_info
                        elif _displaces_copy(ep_info, merged_eps[ep_key]):
                            merged_eps[ep_key] = ep_info
                merged['_episodes'] = merged_eps
                merged['seasons'] = len({ek[0] for ek in merged_eps})
                merged['episodes'] = len(merged_eps)

            merged_key = _show_norm(merged)
            for item in group:
                item_key = _show_norm(item)
                if item_key != merged_key:
                    logger.debug(
                        f"[library] TMDB dedup (debrid): '{item_key}' merged into '{merged_key}'"
                    )

            result.append(merged)

        return result

    def _scan_read(self):
        """Read-only scan: enumerate mount + local, merge, build indexes.

        Returns the library data dict without running any side effects
        (no preference enforcement, debrid searches, or symlink creation).
        """
        start = time.monotonic()
        _load_sonarr_titles()
        deadline = time.monotonic() + 30

        # Deferred mount discovery — status_server.setup() creates the scanner
        # before Zurg/rclone start, so the mount may not exist yet.
        if not self._mount_path:
            self._mount_path = _discover_mount()
            if self._mount_path:
                logger.info(f"[library] Mount path discovered (deferred): {self._mount_path}")

        debrid_movies = []
        debrid_shows = []

        if self._mount_path:
            # Try WebDAV PROPFIND directly to Zurg (bypasses FUSE/rclone)
            try:
                debrid_movies, debrid_shows = self._webdav_scan_mount(deadline)
                # Source-tag every item so the UI badge logic below can
                # distinguish RD/AD content from TB content.  WebDAV scan
                # paths don't go through _scan_mount, so the tagging
                # needs to happen here too.  Resolve the primary debrid
                # for the badge rather than hard-coding 'realdebrid' —
                # AD-only or TB-only setups need the correct provider tag.
                from utils.debrid_routing import resolve_primary
                primary_badge = resolve_primary() or 'realdebrid'
                for it in debrid_movies + debrid_shows:
                    it.setdefault('source_debrid', primary_badge)
                logger.debug("[library] WebDAV scan succeeded")
            except Exception as e:
                # Quiet down the recurring "using FUSE" log once the
                # capability is memoized — first detection at INFO, every
                # subsequent scan at DEBUG.  Other transient WebDAV failures
                # still log at INFO so they remain visible.
                is_unsupported = isinstance(e, _WebDAVUnsupportedError)
                if is_unsupported and self._webdav_unsupported_logged:
                    logger.debug(f"[library] WebDAV scan unavailable, using FUSE: {e}")
                else:
                    logger.info(f"[library] WebDAV scan unavailable, using FUSE: {e}")
                    if is_unsupported:
                        self._webdav_unsupported_logged = True
                try:
                    self._refresh_mount_categories()
                except Exception as e:
                    logger.debug(f"[library] RC refresh before FUSE scan failed: {e}")
                debrid_movies, debrid_shows = self._scan_mount(self._mount_path, deadline)

        # Plan 39 phase 4 — second-pass scan against the TorBox mount.
        # Adds items that live on TB only AND flags items present on
        # both mounts with ``has_alt_source=True`` so the UI can render
        # "available on RD + TB" without duplicating the card.
        tb_mount = self._discover_torbox_mount()
        if tb_mount:
            # TB enumeration goes through the mylist API, not a FUSE walk.
            # The old per-folder scandir/stat walk over the 5-tps rclone
            # mount (~450 folders) generated 429 storms that contended with
            # real content downloads — occasionally abandoning an in-flight
            # download.  The paged mylist listing returns the whole account with zero
            # FUSE ops.  The mount is still discovered above because it's
            # needed for symlink TARGETS (real file access), and the
            # synthesized item paths must match its layout.
            try:
                tb_movies, tb_shows = self._scan_torbox_via_api(tb_mount)
                tb_incomplete = self._last_scan_mount_truncated
            except Exception as e:
                logger.warning(f"[library] TB API scan failed: {e}")
                tb_movies, tb_shows, tb_incomplete = [], [], True

            # An incomplete TB walk (TorBox 429 / deadline) must not be
            # treated as the authoritative TB set — otherwise every truncated
            # scan drops the missing titles to "Wanted". Fall back to the last
            # COMPLETE scan, unioning the partial over it so newly-grabbed
            # content still appears. Only a complete scan becomes the new
            # baseline. Tradeoff: a title genuinely deleted from TB during a
            # run of truncated scans lingers as "available" until the next
            # complete scan re-promotes a fresh baseline — cheap next to
            # flipping the whole TB library to "Wanted" hourly.
            if tb_incomplete:
                if self._last_tb_movies is not None or self._last_tb_shows is not None:
                    # Deep-copy, as the complete-scan branch does: the stages
                    # below mutate items, and sharing the baseline dicts
                    # corrupted it (stripped episodes, stale Sonarr marker).
                    tb_movies = self._union_tb_items(
                        copy.deepcopy(self._last_tb_movies or []), tb_movies)
                    tb_shows = self._union_tb_items(
                        copy.deepcopy(self._last_tb_shows or []), tb_shows)
                    logger.warning(
                        "[library] TB scan incomplete (rate-limited/timeout) — "
                        "merged partial over last-good TB set (%d movies, %d shows) "
                        "to avoid dropping titles to 'Wanted'",
                        len(tb_movies), len(tb_shows),
                    )
                else:
                    logger.warning(
                        "[library] TB scan incomplete and no prior good TB scan "
                        "to fall back on; using partial result (%d movies, %d shows)",
                        len(tb_movies), len(tb_shows),
                    )
            else:
                # Deep-copy: the same dicts flow into _merge_alt_debrid_items
                # (sets has_alt_source/alt_source_debrid in place) and the
                # downstream dedup/enrichment stages, all of which mutate
                # items. A shallow list() copy would let those stages silently
                # corrupt the baseline, so a later truncated scan would carry
                # over polluted entries. Snapshot independent copies instead.
                self._last_tb_movies = copy.deepcopy(tb_movies)
                self._last_tb_shows = copy.deepcopy(tb_shows)

            debrid_movies, debrid_shows = self._merge_alt_debrid_items(
                debrid_movies, debrid_shows, tb_movies, tb_shows,
            )
            logger.debug(
                f"[library] TB scan: {len(tb_movies)} movies, "
                f"{len(tb_shows)} shows from {tb_mount}"
            )

        # TMDB-based alias maps: when different sources (or different
        # torrents) use different names for the same title (e.g. "Star
        # Wars Andor" vs "Andor"), both resolve to the same TMDB ID in
        # the cache.  Alias maps let us merge them.
        show_aliases, movie_aliases = _build_tmdb_aliases()

        # Deduplicate debrid entries that share a TMDB ID but have
        # different parsed titles (e.g. "Andor" and "Star Wars Andor"
        # both on the debrid mount as separate torrent groups).
        debrid_shows = self._dedup_by_tmdb(debrid_shows, show_aliases)
        debrid_movies = self._dedup_by_tmdb(debrid_movies, movie_aliases)

        # Pre-load the full TMDB cache once for the canonical-prefix
        # fallback used in the title-level merge step (and the enrichment
        # step further down).  Without this, every parser-junk-bearing
        # debrid item that fails the direct + alias merge match would
        # re-read /config/tmdb_cache.json from disk via the resolver.
        try:
            from utils import tmdb as _tmdb_mod
            with _tmdb_mod._cache_lock:
                _full_tmdb_cache = _tmdb_mod._load_cache()
        except Exception as e:
            logger.debug("[library] full TMDB cache load for merge failed: %s", e)
            _full_tmdb_cache = {}

        local_movies = self._scan_local_movies()
        local_shows = self._scan_local_shows()

        # Build normalized title index for cross-referencing
        debrid_movie_keys = {_normalize_title(m['title']): m for m in debrid_movies}
        debrid_show_keys = {_show_norm(s): s for s in debrid_shows}

        local_movie_keys = {_normalize_title(lm['title']) for lm in local_movies}
        local_movie_map = {_normalize_title(lm['title']): lm for lm in local_movies}

        # Seed alias_norms with all known TMDB aliases so preference
        # lookups work regardless of which name was used.  Each name maps
        # to the set of all its aliases (handles 3+ title groups correctly).
        # Build the map locally and atomically rebind self._alias_norms at
        # the end of _scan_read — readers (request threads) iterate the set
        # values, so mutating sets in-place mid-scan would race.
        alias_norms_local = {}
        for all_aliases in (show_aliases, movie_aliases):
            seen = set()
            for norm_key, alias_set in all_aliases.items():
                if norm_key in seen:
                    continue
                group = alias_set | {norm_key}
                seen.update(group)
                for name in group:
                    alias_norms_local[name] = group - {name}

        movies = []
        merged_local_movie_keys = set()
        # Merge debrid + local movies (title-level)
        for item in debrid_movies:
            key = _normalize_title(item['title'])
            matched_key = None
            if key in local_movie_keys:
                matched_key = key
            else:
                for alias in sorted(movie_aliases.get(key, ())):
                    if alias in local_movie_keys:
                        matched_key = alias
                        break
            if matched_key is None:
                # Final fallback: token-aligned prefix lookup against the
                # TMDB cache.  Bridges parser-junk debrid titles (e.g.
                # "Gattaca Ethan Hawke Sci Fi") to their canonical local
                # counterpart ("Gattaca").  Without this, debrid releases
                # whose folder name carries actor/genre tokens before the
                # year stay split into a separate library item from their
                # local copy — and the user sees two posters.
                parsed_t = item.get('_parsed_title') or item.get('title') or ''
                yr = item.get('year')
                canonical = _find_canonical_tmdb_via_prefix(
                    parsed_t, yr, is_tv=False, _tmdb_cache=_full_tmdb_cache,
                )
                if canonical:
                    canon_key = _normalize_title(canonical['title'])
                    # Self-loop guard: canon_key == key means the parsed
                    # title is already canonical and any alias would be a
                    # degenerate self-edge polluting alias_norms_local.
                    if (canon_key and canon_key != key
                            and canon_key in local_movie_keys
                            and _local_is_canonical(
                                canonical, canon_key, local_movie_map[canon_key].get('year'),
                                _full_tmdb_cache.get('movies') or {})):
                        matched_key = canon_key
                        logger.debug(
                            f"[library] TMDB prefix match (movie): debrid '{key}' "
                            f"→ canonical '{canon_key}'"
                        )
            if matched_key is not None:
                if matched_key != key:
                    logger.debug(
                        f"[library] alias-merge (movie): debrid '{key}' ↔ local '{matched_key}'"
                    )
                    # Single registration site for both alias-match and
                    # prefix-match paths.  Set semantics make this idempotent
                    # across rescans.
                    alias_norms_local.setdefault(key, set()).add(matched_key)
                    alias_norms_local.setdefault(matched_key, set()).add(key)
                item = dict(item)
                item['source'] = 'both'
                # Use earliest date_added from either source
                local_movie = local_movie_map.get(matched_key)
                if local_movie:
                    if local_movie.get('date_added'):
                        item['date_added'] = min(item.get('date_added', 0), local_movie['date_added'])
                    if local_movie.get('path'):
                        item['local_path'] = local_movie['path']
                merged_local_movie_keys.add(matched_key)
            movies.append(item)

        for lm in local_movies:
            key = _normalize_title(lm['title'])
            if key not in debrid_movie_keys and key not in merged_local_movie_keys:
                movies.append(lm)

        # Inject ghost entries for Radarr-monitored movies that have no
        # file yet, so they surface in the Wanted view. Done after the
        # debrid+local merge so dedup keys see the full real-movie set,
        # and before TMDB enrichment so ghost entries also pick up
        # posters/imdb_ids. Silently no-ops when Radarr is unavailable.
        try:
            from utils.library_prefs import get_all_pending as _gap
            _pending_snapshot = _gap() or {}
        except Exception:
            _pending_snapshot = {}
        # Tokens accumulated when a configured arr's bulk-list fetch fails
        # mid-scan (DNS blip, restart race).  The recovery snapshot writer
        # skips degraded scans so a transient failure can't poison the
        # daily wanted/on-disk time series.
        arr_degraded = set()
        ghosts_added = _apply_radarr_wanted_movies(
            movies, pending=_pending_snapshot, degraded=arr_degraded)
        if ghosts_added:
            logger.debug(f"[library] Injected {ghosts_added} Radarr wanted movie(s) as ghost entries")

        # Merge debrid + local shows with episode-level cross-referencing
        local_show_map = {_show_norm(ls): ls for ls in local_shows}

        shows = []
        merged_local_show_keys = set()
        # Memoized season-aware veto for the alias hops below — same
        # rationale as the _dedup_by_tmdb veto (a bare reboot-family
        # title must not drag its S-mismatched releases into the local
        # sibling entry).  Exact-key matches are never vetoed: identical
        # normalized titles are re-resolved together by enrichment.
        _local_veto_memo = {}

        def _local_merge_vetoed(nk, mx, yr):
            # Keyed by the full argument tuple: the same norm key can be
            # probed with different season contexts (alias hop uses the
            # local candidate's seasons, prefix hop uses the debrid
            # item's), and a first-wins memo would pin the wrong answer.
            memo_key = (nk, mx, yr)
            if memo_key not in _local_veto_memo:
                _local_veto_memo[memo_key] = _season_merge_conflict(nk, mx, yr)
            return _local_veto_memo[memo_key]

        for item in debrid_shows:
            key = _show_norm(item)
            local_key = None
            # Identity-unknown reboot-family items never alias/prefix hop
            # into a local sibling; only an exact bare-key match (another
            # identity-unknown item) may merge.
            _ambiguous = bool(item.get('_ambiguous_reboot'))
            if key in local_show_map:
                local_key = key
            elif not _ambiguous:
                for alias in sorted(show_aliases.get(key, ())):
                    if alias not in local_show_map:
                        continue
                    local_candidate = local_show_map[alias]
                    # Symmetric guard: an attributed sibling must not hop
                    # into an identity-unknown local item's bare key.
                    if local_candidate.get('_ambiguous_reboot'):
                        continue
                    if (_local_merge_vetoed(
                            key, _max_episode_season(item), item.get('year'))
                        or _local_merge_vetoed(
                            alias, _max_episode_season(local_candidate),
                            local_candidate.get('year'))):
                        logger.info(
                            "[library] season-aware merge veto: debrid %r "
                            "not merged into local %r — seasons resolve to "
                            "a different TMDB show", key, alias)
                        continue
                    local_key = alias
                    break
            if local_key is None and not _ambiguous:
                # Final fallback: token-aligned prefix lookup against the
                # TMDB cache — symmetric with the movies merge cascade.
                parsed_t = item.get('_parsed_title') or item.get('title') or ''
                yr = item.get('year')
                canonical = _find_canonical_tmdb_via_prefix(
                    parsed_t, yr, is_tv=True, _tmdb_cache=_full_tmdb_cache,
                )
                if canonical:
                    canon_key = _normalize_title(canonical['title'])
                    # Self-loop guard — see movies branch comment.
                    # Season-aware veto mirrors the alias hop above.
                    # Both sides are checked with the ITEM's seasons:
                    # the key side asks "does my own cache entry redirect
                    # me elsewhere?", the canon_key side asks "does the
                    # entry I'd merge into actually cover the seasons I
                    # carry?" — the latter matters when the parsed key
                    # has no direct cache entry (long junk titles), which
                    # would otherwise fail the key-side check open.
                    item_mx = _max_episode_season(item)
                    if (canon_key and canon_key != key
                            and canon_key in local_show_map
                            and _local_is_canonical(
                                canonical, canon_key, local_show_map[canon_key].get('year'),
                                _full_tmdb_cache.get('shows') or {})
                            # Symmetric guard — as in the alias hop above.
                            and not local_show_map[canon_key].get(
                                '_ambiguous_reboot')
                            and not _local_merge_vetoed(
                                key, item_mx, item.get('year'))
                            and not _local_merge_vetoed(
                                canon_key, item_mx, item.get('year'))):
                        local_key = canon_key
                        logger.debug(
                            f"[library] TMDB prefix match (show): debrid '{key}' "
                            f"→ canonical '{canon_key}'"
                        )
            if local_key is not None:
                if local_key != key:
                    logger.debug(
                        f"[library] alias-merge (show): debrid '{key}' ↔ local '{local_key}'"
                    )
                    alias_norms_local.setdefault(key, set()).add(local_key)
                    alias_norms_local.setdefault(local_key, set()).add(key)
                merged_local_show_keys.add(local_key)
                item = dict(item)
                local_item = local_show_map[local_key]
                debrid_eps = item.get('_episodes', {})
                local_eps = local_item.get('_episodes', {})

                # Merge at episode level
                merged = {}
                for ek, info in debrid_eps.items():
                    if ek in local_eps:
                        merged[ek] = dict(info, source='both',
                                          local_path=local_eps[ek].get('path', ''))
                    else:
                        merged[ek] = dict(info, source='debrid')
                for ek, info in local_eps.items():
                    if ek not in debrid_eps:
                        merged[ek] = dict(info, source='local')

                item['_episodes'] = merged

                # Roll up show-level source from episode sources
                sources = {ep.get('source') for ep in merged.values()}
                if len(sources) > 1 or 'both' in sources:
                    item['source'] = 'both'
                elif 'local' in sources:
                    item['source'] = 'local'
                else:
                    item['source'] = 'debrid'

                # Update counts from merged episodes
                item['seasons'] = len({ek[0] for ek in merged})
                item['episodes'] = len(merged)
                # Use earliest date_added from either source
                if local_item.get('date_added'):
                    item['date_added'] = min(item.get('date_added', 0), local_item['date_added'])
            shows.append(item)

        for ls in local_shows:
            key = _show_norm(ls)
            if key not in debrid_show_keys and key not in merged_local_show_keys:
                shows.append(ls)

        # Build season_data first so enrichment's season-aware TMDB fallback
        # has data to work with.  Don't pop _episodes yet — path_index still
        # needs it after the (possibly title-renaming) enrichment runs.
        for show in shows:
            eps = show.get('_episodes', {})
            show['season_data'] = _build_season_data(eps, show.get('source', 'debrid'))

        from utils.library_prefs import get_all_preferences

        preferences = get_all_preferences()
        # Enrichment may replace item['title'] with the canonical TMDB title
        # (e.g. multi-language torrent folders that bundle two titles).  Wire
        # the (old → new) normalized-title pairs into the local alias map so
        # prefs/pending entries saved under the old name still resolve.
        # Reuse the cache snapshot loaded for the merge step so both
        # phases see the same state (closes a transient-duplicate window
        # where a populate-cache write between two loads could leave an
        # item un-merged-then-renamed within a single scan).
        renames = _enrich_with_tmdb_cache(
            movies, shows, _shared_tmdb_cache=_full_tmdb_cache,
        ) or []
        for old_norm, new_norm in renames:
            if not old_norm or not new_norm:
                continue
            alias_norms_local.setdefault(new_norm, set()).add(old_norm)
            alias_norms_local.setdefault(old_norm, set()).add(new_norm)

        # Re-base ``missing_episodes`` against Sonarr's monitored view so
        # long-running shows like Grey's Anatomy (22 seasons, older ones
        # unmonitored) don't report 100s of "missing" episodes the user
        # never asked to track.  Also surfaces unmonitored season numbers
        # to the UI and to gap-fill so neither invents phantom work.
        identity_fixes = []
        matched_series_ids = _apply_sonarr_monitored_filter(
            shows, degraded=arr_degraded, identity_fixes=identity_fixes)
        _adopt_sonarr_identities(identity_fixes)

        # Inject ghost entries for Sonarr-monitored series with no episode
        # on disk yet — the TV mirror of the Radarr wanted-movie injection
        # above.  Skips series already matched to a real library show
        # (``matched_series_ids``) so we never double-count.  Reuses the
        # same pending snapshot as the movie path so in-flight downloads
        # don't double-count against the pending bucket.  Silently no-ops
        # when Sonarr is unavailable.
        show_ghosts = _apply_sonarr_wanted_shows(
            shows, matched_series_ids, pending=_pending_snapshot,
            degraded=arr_degraded,
        )
        if show_ghosts:
            logger.debug(f"[library] Injected {show_ghosts} Sonarr wanted show(s) as ghost entries")

        # Strip ghost movies that now duplicate a real entry. Enrichment
        # may have renamed a real movie to a canonical TMDB title that
        # matches a ghost we injected pre-enrichment (e.g. parsed
        # "F1 The Movie" → canonical "F1" collides with a Radarr ghost
        # titled "F1"). Pre-enrichment dedup couldn't see this collision.
        _strip_ghost_duplicates(movies)

        # Collapse show entries that share an IMDb ID post-enrichment.
        # The alias-map dedup in ``_dedup_by_tmdb`` runs pre-enrichment
        # off normalized parsed-folder titles, so three debrid folders
        # whose parsed names are "your friends and neighbors" /
        # "your friends neighbors" / "your friends and neighbours"
        # survive as three groups even though enrichment stamps the
        # same canonical title + imdb_id on all three.
        _dedup_shows_by_external_id(shows)

        # Build path indexes keyed by post-rename normalized titles.  When
        # two items collide on the same (norm, season, episode) — possible
        # when distinct shows share a canonical title and dedup didn't merge
        # them (no shared TMDB ID) — keep the first and warn so the bug is
        # diagnosable instead of silently linking the wrong file.
        path_index = {}
        local_path_index = {}
        for show in shows:
            eps = show.get('_episodes', {})
            norm = _show_norm(show)
            show_source = show.get('source', 'debrid')
            for (sn, en), info in eps.items():
                src = info.get('source', show_source)
                p = info.get('path', '')
                lp = info.get('local_path', '')
                if src in ('debrid', 'both') and p:
                    existing = path_index.get((norm, sn, en))
                    if existing and existing != p:
                        logger.warning(
                            "[library] path_index collision for %r S%02dE%02d — "
                            "keeping %r, dropping %r", norm, sn, en, existing, p,
                        )
                    else:
                        path_index[(norm, sn, en)] = p
                if src == 'local' and p:
                    existing_local = local_path_index.get((norm, sn, en))
                    if existing_local and existing_local != p:
                        logger.warning(
                            "[library] local_path_index collision for %r S%02dE%02d — "
                            "keeping %r, dropping %r", norm, sn, en, existing_local, p,
                        )
                    else:
                        local_path_index[(norm, sn, en)] = p
                if lp:
                    existing_local = local_path_index.get((norm, sn, en))
                    if existing_local and existing_local != lp:
                        logger.warning(
                            "[library] local_path_index collision for %r S%02dE%02d — "
                            "keeping %r, dropping %r", norm, sn, en, existing_local, lp,
                        )
                    else:
                        local_path_index[(norm, sn, en)] = lp

        with self._path_lock:
            self._path_index = path_index
            self._local_path_index = local_path_index
            # Atomically rebind the alias map so request threads iterating
            # the previous map's sets aren't disturbed mid-flight.
            self._alias_norms = alias_norms_local

        for show in shows:
            show.pop('_episodes', None)

        if arr_degraded:
            logger.warning(
                f"[library] Scan completed with degraded arr enrichment: "
                f"{', '.join(sorted(arr_degraded))} — wanted counts are "
                f"unreliable this scan")

        elapsed_ms = int((time.monotonic() - start) * 1000)
        return {
            'movies': movies,
            'shows': shows,
            'preferences': preferences,
            'last_scan': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'scan_duration_ms': elapsed_ms,
            'arr_degraded': sorted(arr_degraded),
        }

    def _scan_effects(self, data, force_enforce=False, read_started=None):
        """Run side effects: preference enforcement, searches, symlinks.

        These operations involve external API calls (Sonarr, Radarr, TMDB,
        debrid providers) and can take 30-60 seconds.  Separated from the
        read phase so refresh() can update the UI cache before running them.
        """
        # Defensive copies — data is shared with the cache that UI reads
        shows = list(data['shows'])
        movies = list(data['movies'])
        preferences = data.get('preferences', {})
        with self._path_lock:
            path_index = dict(self._path_index)
            local_path_index = dict(self._local_path_index)
        self._cleanup_disc_rips(movies)
        changed = self._enforce_preferences(shows, movies, preferences, path_index,
                                              local_path_index, force=force_enforce)
        self._search_for_missing_episodes(shows, movies, preferences)
        self._recover_wanted_via_debrid(shows, movies, preferences,
                                        read_started=read_started)
        self._recover_local_fallback_routing(shows, movies)
        self._clear_resolved_pending(shows, movies)
        self._escalate_stuck_pending()
        self._warn_stalled_pending()
        self._cleanup_broken_debrid_symlinks()
        self._create_debrid_symlinks(shows, movies, path_index)
        self._count_link_pass()        # reached only when linking ran to the end
        return changed

    def scan(self, force_enforce=False):
        read_started = time.monotonic()
        data = self._scan_read()
        self._last_scan_read_started = read_started
        self._last_scan_changed = False
        # Respect _effects_running to prevent concurrent _scan_effects
        # execution when refresh() is already running effects on another
        # thread.  Skipping (never waiting) keeps effects from acting on an
        # old read: prefer-local deletes from what the read saw.
        with self._lock:
            if self._effects_running:
                logger.info("[library] Another refresh is linking — skipping this scan's "
                            "effects (that run covers them)")
                return data
            self._effects_running = True
        try:
            changed = self._scan_effects(data, force_enforce, read_started=read_started)
            self._last_scan_changed = bool(changed)
            if changed:
                with self._lock:
                    self._cache_time = 0
        finally:
            with self._lock:
                self._effects_running = False
        return data

    _last_scan_read_started = float('-inf')
    _last_scan_changed = False
    # Mount files the scan linked recently: {realpath: monotonic}.  The
    # blackhole's late-arrival watch asks whether its folder got linked.
    _LINKED_KEEP_S = 3 * 3600
    _links_lock = threading.Lock()      # class-level: one scanner per process

    def _note_linked(self, source_realpath):
        now = time.monotonic()
        with self._links_lock:
            links = self.__dict__.setdefault('_recent_links', {})
            links[source_realpath] = now
            for k in [k for k, t in links.items() if now - t > self._LINKED_KEEP_S]:
                del links[k]

    def linked_from(self, folder, since=None):
        """True if a scan linked a file from *folder* (a mount path) within
        the last _LINKED_KEEP_S, and at or after monotonic *since* if given."""
        root = os.path.realpath(folder)
        prefix = root.rstrip(os.sep) + os.sep
        floor = time.monotonic() - self._LINKED_KEEP_S
        if since is not None:
            floor = max(floor, since)
        with self._links_lock:
            links = self.__dict__.get('_recent_links') or {}
            return any(t >= floor and (k == root or k.startswith(prefix))
                       for k, t in links.items())

    def _count_link_pass(self):
        with self._links_lock:
            self.__dict__['_link_passes'] = self.__dict__.get('_link_passes', 0) + 1

    def link_passes(self):
        """How many effects runs have finished their linking step."""
        with self._links_lock:
            return self.__dict__.get('_link_passes', 0)

    def effects_busy(self):
        """True while a scan or refresh is running its effects (linking)."""
        with self._lock:
            return self._effects_running

    def request_wanted_pass(self):
        """Let scans run Wanted recovery even if it ran less than a scan
        interval ago (a grab was just turned down as uncached), until one
        whose read started after this request has run it."""
        self._wanted_pass_requested_at = time.monotonic()

    def _wanted_pass_paced(self):
        """True when Wanted recovery ran within the last ~scan interval and
        no pass was requested — see ``_wanted_last_pass``.  Never paced when
        the library scan isn't scheduled."""
        if self._wanted_pass_requested_at is not None:
            return False
        try:
            from utils.task_scheduler import scheduler
            interval = (scheduler.get_task('library_scan') or {}).get('interval') or 0
        except Exception:
            interval = 0
        # 0.9: the scheduled scan an interval later must not land just short
        return bool(interval) and time.monotonic() - self._wanted_last_pass < 0.9 * interval

    def wanted_tb_gap_left(self):
        """Seconds until Wanted recovery runs again in a scan — it sits out
        scans within ``_WANTED_TB_MIN_GAP_S`` of a pass that added to
        TorBox; 0 when the next scan would run it."""
        return max(0.0, self._WANTED_TB_MIN_GAP_S
                   - (time.monotonic() - self._wanted_tb_last_add))

    def peek_data(self):
        """Return the cached scan payload without ever triggering a scan.

        Monitoring readers (/api/stuck) must not pay — or race — a
        synchronous library scan; stale-or-None is acceptable there.
        """
        with self._lock:
            return self._cache

    def get_data(self):
        """Return the library snapshot without ever blocking on a scan.

        Serves the in-memory cache at any age; a TTL-expired (or absent)
        cache triggers a background ``refresh()`` so the same HTTP
        response reports ``scanning`` and the UI's poll loop picks up
        fresh data when the scan lands.  ``refresh()`` is called outside
        ``self._lock`` — it acquires the same non-reentrant lock.
        """
        needs_refresh = False
        with self._lock:
            now = time.monotonic()
            ttl = self._ttl if self._mount_path else 10
            cache = self._cache
            if cache is not None and (now - self._cache_time) < ttl:
                return cache
            if not self._scanning:
                needs_refresh = True
        if needs_refresh:
            self.refresh()
        if cache is not None:
            return cache
        return _empty_scan_payload()

    def refresh(self, _rescan_depth=0):
        with self._lock:
            if self._scanning:
                return
            self._scanning = True

        def _run():
            data = None
            rescan_needed = False
            try:
                # Read phase — update cache immediately so UI gets data fast
                had_mount_before = self._mount_path is not None
                read_started = time.monotonic()
                data = self._scan_read()
                has_mount_now = self._mount_path is not None
                # Capture index snapshot before another scan can rebind.
                idx = self._snapshot_indexes_for_persist()
                with self._lock:
                    self._cache = data
                    if not self._mount_path:
                        self._cache_time = time.monotonic() - self._ttl + 10
                    else:
                        self._cache_time = time.monotonic()
                    logger.debug(
                        f"[library] Read scan complete: {len(data['movies'])} movies, "
                        f"{len(data['shows'])} shows in {data['scan_duration_ms']}ms"
                    )
                self._persist_cache(data, *idx)
                # Mount appeared mid-scan — the scan started before the mount
                # was available so debrid content is missing.  Schedule a
                # follow-up scan so it appears within seconds of startup.
                if not had_mount_before and has_mount_now and _rescan_depth < 1:
                    rescan_needed = True
            except Exception as e:
                logger.error(f"[library] Scan error: {e}")
            finally:
                with self._lock:
                    self._scanning = False

            # Effects phase — runs after _scanning cleared so UI polling
            # stops promptly.  _effects_running prevents overlapping effects.
            run_effects = False
            if data is not None:
                with self._lock:
                    if not self._effects_running:
                        self._effects_running = True
                        run_effects = True
            if run_effects:
                try:
                    changed = self._scan_effects(data, read_started=read_started)
                    if changed:
                        # Enforcement modified files — invalidate cache so next
                        # UI poll triggers a fresh read with correct source info
                        with self._lock:
                            self._cache_time = 0
                except Exception as e:
                    logger.error(f"[library] Scan effects error: {e}")
                finally:
                    with self._lock:
                        self._effects_running = False

            if rescan_needed:
                logger.info("[library] Mount discovered mid-scan, re-scanning for debrid content")
                self.refresh(_rescan_depth=_rescan_depth + 1)

        t = threading.Thread(target=_run, daemon=True)
        try:
            t.start()
        except Exception:
            # A failed thread start must not wedge _scanning=True forever —
            # get_data() has no synchronous fallback anymore, so a stuck
            # flag would silently freeze the library at its last snapshot.
            with self._lock:
                self._scanning = False
            raise

    def aliases_for(self, normalized_title):
        """Return the alias set for *normalized_title* (excluding itself).

        Thread-safe snapshot — copies the set under `_path_lock` so the
        caller can iterate without racing the next scan's atomic rebind.
        """
        with self._path_lock:
            return set(self._alias_norms.get(normalized_title, ()))

    def debrid_only_episodes(self, norm):
        """(season, episode) keys that exist on debrid with NO REAL local
        copy for a normalized title, aliases and year-qualified sibling
        norms ("show (2007)") included. Used to scope debrid deletion —
        an episode returned here must never lose its torrent. Errs toward
        returning MORE episodes (safe direction: more kept torrents).

        A debrid symlink recorded in `_local_path_index` does NOT count
        as a real local copy (audit finding #5) — treating it as one let
        the enforcement path's own switch-to-debrid symlinks make their
        backing torrent look safe to delete, leaving a broken symlink
        with no copy anywhere. This mirrors the explicit
        `not os.path.islink(local_p)` guard used by preference
        enforcement (~line 4138) — the two must agree on what "real
        local copy" means.

        `accept`/`_path_index` are read under a single `_path_lock` hold
        (audit finding #6) rather than via a separate `aliases_for()`
        call followed by a second lock acquisition — the previous
        two-lock version could pair an alias set from before a scan with
        a `_path_index` from after it, missing episodes reachable only
        through an alias introduced by that scan."""
        with self._path_lock:
            accept = {norm} | set(self._alias_norms.get(norm, ()))
            return _debrid_only_keys(accept, self._path_index, self._local_path_index)

    def show_in_index(self, norm):
        """Whether the last scan indexed any debrid episode under this
        normalized title (aliases and year-qualified norms included).  A
        title it doesn't know — a movie sent as a show, or a torrent not
        scanned yet — must not have its torrents treated as safe to delete."""
        if not norm:
            return False
        with self._path_lock:
            accept = {norm} | set(self._alias_norms.get(norm, ()))
            return any(_norm_accepted(n, accept) for n, _s, _e in self._path_index)

    def _release_folders(self, match, service, listings):
        """The folders on *service*'s mount that belong to the torrent
        *match* — [] when it has none there — or None when the mount can't be
        read.  *listings* caches the directory reads of one request."""
        if service == 'torbox':
            mount = self._discover_torbox_mount()
            roots = [mount]
            optional = self._discover_fast_lane_mount(mount)    # may well be empty
        else:
            mount = self._mount_path
            optional = None
            every = os.path.join(mount, '__all__') if mount else ''
            roots = [every] if os.path.isdir(every) else None
        if not mount:
            return None

        def names(path):
            if path not in listings:
                try:
                    listings[path] = os.listdir(path)
                except OSError:
                    listings[path] = []
            return listings[path]
        if roots is None:       # no "__all__": Zurg's category folders
            roots = [d for d in (os.path.join(mount, n) for n in names(mount)) if os.path.isdir(d)]
            if not any(names(d) for d in roots):
                return None
        elif not names(roots[0]):       # a mount that is down reads as empty
            return None
        keys = _release_keys(match)
        return [os.path.join(d, n) for d in roots + ([optional] if optional else [])
                for n in names(d) if _same_release_key(n) in keys]

    def _other_mount_paths(self, indexed):
        """*indexed* episodes again, at the other paths ``_release_folders``
        finds their releases under: Zurg shows a category's release in
        "__all__" too, and a TorBox release can be on the fast lane's mount
        and the normal one."""
        tb = self._discover_torbox_mount()
        fast = self._discover_fast_lane_mount(tb)
        out = []
        for key, path in indexed:
            for root, other in ((tb, fast), (fast, tb), (self._mount_path, None)):
                if not root or not path.startswith(root + os.sep):
                    continue
                rel = path[len(root) + 1:]
                if root != self._mount_path:
                    if other:
                        out.append((key, os.path.join(other, rel)))
                elif os.sep in rel:
                    out.append((key, os.path.join(root, '__all__', rel.split(os.sep, 1)[1])))
                break
        return out

    def split_uncovered_releases(self, norm, matches):
        """Split a show's torrents into ``(ok, kept)`` by looking into each
        one's folder (``_show_release_problem``).  One that can't be looked
        into is kept — also when it has no folder, since a new torrent shows
        on the mount only after a while."""
        with self._path_lock:
            accept = {norm} | set(self._alias_norms.get(norm, ()))
            indexed = [((s, e), p) for (n, s, e), p in self._path_index.items()
                       if _norm_accepted(n, accept)]
            local_index = dict(self._local_path_index)
        indexed += self._other_mount_paths(indexed)
        local = _local_episodes(accept, local_index)
        # The show folders' years ("Show (2004)/Season 01/..."): a dated
        # release the scan didn't list must be of one of them.
        local_years = {_parse_folder_name(os.path.basename(d))[1]
                       for (n, _s, _e), p in local_index.items() if p and _norm_accepted(n, accept)
                       for d in (os.path.dirname(p), os.path.dirname(os.path.dirname(p)))}

        def problem_with(folder):
            year = _parse_folder_name(os.path.basename(folder))[1]
            if year and year not in local_years and not _listed_paths(folder, indexed):
                return f'it is dated {year}, unlike the local copy'
            return _show_release_problem(folder, indexed, local)
        listings, ok, kept = {}, [], []
        for m in matches:
            folders = self._release_folders(m, m.get('service'), listings)
            problem = (_unseen_release_problem(folders)
                       or next(filter(None, map(problem_with, folders)), None))
            if problem:
                kept.append(dict(m, kept_reason=problem))
            else:
                ok.append(m)
        return ok, kept

    def split_film_releases(self, matches, service=None, strict=True):
        """Split a movie's torrents into ``(ok, kept)``: a release of several
        films, by its name or its files, is never removed on behalf of one.
        *strict* also keeps what can't be looked into; deleting the film
        altogether doesn't.  *service*: for matches that don't name theirs."""
        from utils.debrid_client import split_film_packs
        candidates, kept = split_film_packs(matches)
        listings, ok = {}, []
        for m in candidates:
            folders = self._release_folders(m, m.get('service') or service, listings)
            if strict:
                problem = (_unseen_release_problem(folders)
                           or next(filter(None, map(_movie_release_problem, folders)), None))
            else:
                problem = ('it holds more than one full-length video' if any(
                    _several_films(_release_videos(d, sizes=True) or [])
                    for d in folders or ()) else None)
            if problem:
                kept.append(dict(m, kept_reason=problem))
            else:
                ok.append(m)
        return ok, kept

    def movie_has_local_copy(self, norm, year=None):
        """``movie_local_copy_problem`` finds nothing wrong."""
        return self.movie_local_copy_problem(norm, year) is None

    def movie_local_copy_problem(self, norm, year=None):
        """Whether a movie has a REAL local copy right now — the movie
        counterpart of ``debrid_only_episodes``, used to refuse deleting a
        movie's only debrid copy.  The last scan says which local folder
        belongs to the title (aliases included; a known year must match);
        the folder is then re-read so a file removed since the scan, or a
        debrid symlink, never counts.  Returns None when a real local copy
        is there, else why not — no scan yet or no title included (fail
        closed)."""
        if not norm:
            return 'no title given'

        try:
            year = int(year) if year else None
        except (ValueError, TypeError):
            year = None
        with self._path_lock:
            alias_norms = dict(self._alias_norms)
        accept = {norm} | set(alias_norms.get(norm, ()))
        with self._lock:
            movies = list((self._cache or {}).get('movies') or ())
        named = [m for m in movies if _movie_names(m, alias_norms) & accept]
        if not named:
            return 'not in the last library scan'
        if not year and len(named) > 1:
            return 'films of different years share this title and no year was given'
        problems = [_movie_local_copy_problem(m, accept, year, alias_norms) for m in named]
        if None in problems:
            return None
        return problems[0]

    def _movie_prefer_local_ok(self, movie, norm):
        """Prefer-local may delete this movie's cloud copy: a real local copy
        of the same film is there now.  A refusal is logged once per title
        and reason (per process) — it otherwise repeats every scan."""
        alias_norms = self._alias_norms
        accept = {norm} | _movie_names(movie, alias_norms)
        problem = _movie_local_copy_problem(movie, accept, movie.get('year'), alias_norms)
        if problem is None:
            return True
        key = (norm, problem)
        if key not in self._prefer_local_refusals_logged:
            self._prefer_local_refusals_logged.add(key)
            logger.info("[library] prefer-local for %s: keeping its cloud copy — %s",
                        movie.get('title'), problem)
        return False

    def get_episode_path(self, normalized_title, season, episode):
        """Get debrid mount path for an episode."""
        with self._path_lock:
            result = self._path_index.get((normalized_title, season, episode))
            if not result:
                for alias in self._alias_norms.get(normalized_title, ()):
                    result = self._path_index.get((alias, season, episode))
                    if result:
                        break
            return result

    def get_local_episode_path(self, normalized_title, season, episode):
        """Get local library path for an episode."""
        with self._path_lock:
            result = self._local_path_index.get((normalized_title, season, episode))
            if not result:
                for alias in self._alias_norms.get(normalized_title, ()):
                    result = self._local_path_index.get((alias, season, episode))
                    if result:
                        break
            return result

    def _cleanup_disc_rips(self, movies):
        """Remove disc rips from debrid: blocklist hash, delete torrent, drop from list.

        Disc rips have mount folders with files but none matching MEDIA_EXTENSIONS,
        so the quality parser returns size_bytes == 0 (key must be present and
        explicitly zero; missing key is ignored).  Runs during _scan_effects()
        before preference enforcement so downstream effects don't process them.
        """
        if not movies:
            return 0
        # Quick filter: only debrid movies with no media files (size_bytes == 0)
        candidates = [
            m for m in movies
            if m.get('source') == 'debrid' and m.get('size_bytes', -1) == 0 and m.get('path')
        ]
        if not candidates:
            return 0

        # Verify each candidate has files but none in MEDIA_EXTENSIONS.
        # Check top-level AND one subdirectory deep (matches the show-demotion
        # pattern at _scan_mount line ~2486) to avoid false positives on releases
        # that nest the movie file inside a subdirectory.
        confirmed = []
        for m in candidates:
            try:
                entries = list(os.scandir(m['path']))
            except (OSError, PermissionError):
                continue
            if not entries:
                continue  # Empty folder — mount issue, not disc rip
            has_any_file = any(e.is_file(follow_symlinks=True) for e in entries)
            if not has_any_file:
                # No files at top level — check if subdirs exist (disc rips have BDMV/ etc.)
                if not any(e.is_dir() for e in entries):
                    continue
            has_media = any(
                os.path.splitext(e.name)[1].lower() in MEDIA_EXTENSIONS
                for e in entries if e.is_file(follow_symlinks=True)
            )
            if not has_media:
                # Check one level of subdirectories
                for e in entries:
                    if e.is_dir(follow_symlinks=False):
                        try:
                            with os.scandir(e.path) as sub_it:
                                for sf in sub_it:
                                    if sf.is_file(follow_symlinks=True):
                                        ext = os.path.splitext(sf.name)[1].lower()
                                        if ext in MEDIA_EXTENSIONS:
                                            has_media = True
                                            break
                        except OSError:
                            pass
                    if has_media:
                        break
            if not has_media:
                confirmed.append(m)

        if not confirmed:
            return 0

        cleaned = 0
        cleaned_paths = set()
        clients = {}

        def client_for(service):
            # One client per provider per run, its torrent list fetched once
            # (TorBox's is paged and rate-limited).
            if service not in clients:
                try:
                    from utils.debrid_client import get_debrid_client
                    client = get_debrid_client(service=service)[0]
                except Exception as e:
                    logger.warning(f"[library] Disc rip cleanup: debrid client unavailable: {e}")
                    client = None
                if client is not None and hasattr(client, 'list_torrents'):
                    listed = []
                    fetch = client.list_torrents

                    def cached_list(fetch=fetch, listed=listed):
                        if not listed:
                            listed.append(fetch())
                        return listed[0]
                    client.list_torrents = cached_list
                clients[service] = client
            return clients[service]

        tb_mount = self._discover_torbox_mount()
        unmatched = getattr(self, '_disc_rip_unmatched', None)
        if unmatched is None:
            unmatched = self._disc_rip_unmatched = {}

        for m in confirmed:
            title = m['title']
            year = m.get('year')
            # find_torrents_by_title parses raw debrid filenames — match
            # against the parsed folder norm, which equals item['title'] for
            # un-renamed items and is preserved on `_parsed_title` for items
            # whose display title was upgraded to the canonical TMDB name.
            parsed_norm = _normalize_title(m.get('_parsed_title') or title)
            accept_norms = {parsed_norm} | self.aliases_for(parsed_norm)
            bl_hash = ''
            deleted = 0

            # Only the disc rip's own torrent: every copy of the title matches
            # by name, and the good ones must stay.  The provider comes from
            # where the folder is — the TorBox mount, or the Zurg mount (RD /
            # AD) — never from the item's tag, which can be the configured
            # primary instead, and never across the two.
            folder = _same_release_key(os.path.basename(m['path'].rstrip('/')))
            on_tb = self._on_torbox_mounts(m['path'], tb_mount)
            if time.monotonic() - unmatched.get(m['path'], -1e9) < 86400:
                continue  # no torrent matched it within the day
            own, client = [], None
            for service in (('torbox',) if on_tb else ('realdebrid', 'alldebrid')):
                client = client_for(service)
                if not client:
                    continue
                try:
                    matches = client.find_torrents_by_title(accept_norms, target_year=year)
                except Exception as e:
                    logger.debug(f"[library] Disc rip lookup on {service} failed for {title}: {e}")
                    continue
                own = [x for x in matches if folder in _release_keys(x)]
                if own:
                    break
            if not own:
                unmatched[m['path']] = time.monotonic()
                logger.info(f"[library] Disc rip {title}: no debrid torrent named "
                            f"like its folder — nothing deleted (checked again tomorrow)")
            for match in own:
                if not bl_hash and match.get('hash'):
                    bl_hash = match['hash']
                if client.delete_torrent(str(match['id'])):
                    deleted += 1

            # Auto-blocklist
            if bl_hash and _blocklist and str(os.environ.get('BLOCKLIST_AUTO_ADD', 'true')).lower() == 'true':
                _blocklist.add(bl_hash, title, reason='disc rip (no usable media files)', source='auto')
                if _history:
                    _history.log_event('blocklist_added', title, source='library',
                                       detail='Auto-blocklisted: disc rip',
                                       meta={'cause': 'auto_blocklist_added',
                                             'blocklist_reason': 'disc rip',
                                             'info_hash': bl_hash})

            if deleted or bl_hash:
                logger.info(f"[library] Disc rip cleaned: {title} — "
                            f"deleted {deleted} torrent(s), blocklisted {'yes' if bl_hash else 'no'}")
                if _history:
                    _history.log_event('failed', title, source='library',
                                       detail=f'Disc rip removed ({deleted} torrent(s) deleted)',
                                       meta={'cause': 'disc_rip_rejected',
                                             'info_hash': bl_hash,
                                             'deleted_torrents': deleted})
                try:
                    from utils.notifications import notify
                    notify('download_error', 'Library: Disc Rip Removed',
                           f'{title} contains no recognized media files. '
                           f'Blocklisted and removed from debrid.')
                except Exception:
                    pass
                cleaned += 1
                cleaned_paths.add(m['path'])

        # Remove only successfully cleaned disc rips from the movies list —
        # a film whose other debrid holds a copy keeps that copy.
        if cleaned_paths:
            movies[:] = [
                {k: v for k, v in dict(m, path=m['alt_path']).items() if k != 'alt_path'}
                if m.get('path') in cleaned_paths and m.get('alt_path') else m
                for m in movies if m.get('path') not in cleaned_paths or m.get('alt_path')]

        return cleaned

    def _enforce_preferences(self, shows, movies, preferences, path_index, local_path_index,
                              force=False):
        """Auto-enforce source preferences after a scan.

        For prefer-debrid: if an episode has source=both (debrid copy arrived),
        replace the local file with a symlink to the debrid mount.

        Returns True if any enforcement action was taken (cache should be invalidated).

        For prefer-local: if an episode has source=both (local copy arrived),
        delete the debrid torrent via provider API.

        Only runs if LIBRARY_PREFERENCE_AUTO_ENFORCE is true, or force=True.
        """
        if not force:
            auto_enforce = os.environ.get('LIBRARY_PREFERENCE_AUTO_ENFORCE', 'false').lower() == 'true'
            if not auto_enforce:
                return False

        rclone_mount = os.environ.get('BLACKHOLE_RCLONE_MOUNT', '').strip()
        symlink_base = os.environ.get('BLACKHOLE_SYMLINK_TARGET_BASE', '').strip()

        if not preferences:
            return False

        from utils.library_prefs import replace_local_with_symlinks, clear_pending, get_all_pending

        unchecked = _unchecked_shows(path_index)
        if unchecked:
            logger.info("[library] Not switching %d show(s) this scan — their episode "
                        "numbers could not be checked against Sonarr", len(unchecked))
            shows = [s for s in shows if _show_norm(s) not in unchecked]

        # Track titles processed this scan to avoid redundant operations
        enforced_this_scan = set()

        # Load pending state to guard local-fallback episodes from symlink replacement
        all_pending = get_all_pending()

        # Enforce prefer-debrid: replace local files with symlinks for source=both episodes
        if rclone_mount and symlink_base and self._local_tv_path:
            for show in shows:
                norm = _show_norm(show)
                pref = self._get_pref(norm, preferences)
                if pref != 'prefer-debrid':
                    continue
                # Pending lives under the bare title, also for reboot-family
                # siblings (whose norm is year-qualified).
                pending_norm = _normalize_title(show.get('title') or '') or norm

                # Guard: don't replace local files for episodes downloaded via local-fallback
                fallback_guard = set()
                fb_entry = all_pending.get(pending_norm, {})
                if not fb_entry:
                    for alias in self._alias_norms.get(norm, ()):
                        fb_entry = all_pending.get(alias, {})
                        if fb_entry:
                            break
                if fb_entry.get('direction') == 'to-local-fallback':
                    fallback_guard = {
                        (e['season'], e['episode']) for e in fb_entry.get('episodes', [])
                    }

                to_switch = []
                for sd in show.get('season_data', []):
                    for ep in sd.get('episodes', []):
                        if ep.get('source') != 'both':
                            continue
                        sn, en = sd['number'], ep['number']
                        if (sn, en) in fallback_guard:
                            continue  # local-fallback episode — don't replace
                        local_p = local_path_index.get((norm, sn, en))
                        debrid_p = path_index.get((norm, sn, en))
                        if local_p and debrid_p and not os.path.islink(local_p):
                            to_switch.append({
                                'local_path': local_p,
                                'debrid_path': debrid_p,
                                'season': sn,
                                'episode': en,
                            })

                if to_switch:
                    result = replace_local_with_symlinks(
                        to_switch, self._local_tv_path, rclone_mount, symlink_base
                    )
                    if result.get('switched', 0) > 0:
                        logger.info(
                            f"[library] Auto-enforced prefer-debrid for {show['title']}: "
                            f"switched {result['switched']} episode(s) to symlinks"
                        )
                        enforced_this_scan.add(norm)
                        if _history:
                            _history.log_event('switched_source', show['title'], source='library',
                                               detail=f"Switched {result['switched']} episode(s) to debrid",
                                               meta={'cause': 'preference_source_switch',
                                                     'from': 'local',
                                                     'to': 'debrid',
                                                     'count': result['switched'],
                                                     'media_type': 'show'})
                        # Only clear pending for episodes that were actually switched
                        # (those whose local_path is now a symlink)
                        cleared = [
                            {'season': e['season'], 'episode': e['episode']}
                            for e in to_switch if os.path.islink(e['local_path'])
                        ]
                        if cleared:
                            clear_pending(pending_norm, cleared)
                        try:
                            from utils.notifications import notify
                            notify('library_refresh',
                                   f"Source switch: {show['title']}",
                                   f"Switched {result['switched']} episode(s) to cloud streaming")
                        except Exception:
                            pass

        # Enforce prefer-debrid for movies: replace local file with symlink
        if rclone_mount and symlink_base and self._local_movies_path:
            for movie in movies:
                norm = _normalize_title(movie['title'])
                if norm in enforced_this_scan:
                    continue
                pref = self._get_pref(norm, preferences)
                if pref != 'prefer-debrid':
                    continue
                if movie.get('source') != 'both':
                    continue

                # Guard: don't replace local files for movies downloaded via local-fallback
                fb_entry = all_pending.get(norm, {})
                if not fb_entry:
                    for alias in self._alias_norms.get(norm, ()):
                        fb_entry = all_pending.get(alias, {})
                        if fb_entry:
                            break
                if fb_entry.get('direction') == 'to-local-fallback':
                    continue

                local_dir = movie.get('local_path')
                debrid_dirs = [_mount_path_on_disk(d)
                               for d in _movie_debrid_dirs(movie, _blocklist)
                               if _film_folder(d, movie.get('year'),
                                               None if d == movie.get('path')
                                               else movie['title'])]
                if not local_dir or not debrid_dirs:
                    continue

                # Find largest media file in local dir
                local_file = None
                local_size = -1
                try:
                    for fname in os.listdir(local_dir):
                        ext = os.path.splitext(fname)[1].lower()
                        if ext in MEDIA_EXTENSIONS:
                            fpath = os.path.join(local_dir, fname)
                            if os.path.islink(fpath):
                                continue  # already a symlink
                            try:
                                sz = os.path.getsize(fpath)
                            except OSError:
                                sz = 0
                            if sz > local_size:
                                local_size = sz
                                local_file = fname
                except OSError:
                    continue
                if not local_file:
                    continue

                # Largest media file in the first debrid copy that has one
                debrid_file = None
                for debrid_dir in debrid_dirs:
                    debrid_size = -1
                    try:
                        for fname in os.listdir(debrid_dir):
                            ext = os.path.splitext(fname)[1].lower()
                            if ext in MEDIA_EXTENSIONS:
                                fpath = os.path.join(debrid_dir, fname)
                                try:
                                    sz = os.path.getsize(fpath)
                                except OSError:
                                    sz = 0
                                if sz > debrid_size:
                                    debrid_size = sz
                                    debrid_file = fname
                    except OSError:
                        continue
                    if debrid_file:
                        break
                if not debrid_file:
                    continue
                # Whatever the release is called, a "copy" a fraction of the
                # local film's size is a featurette or sample — never swap.
                if debrid_size < local_size // 4 and debrid_size < _MIN_SWAP_BYTES:
                    logger.warning(
                        "[library] Not enforcing prefer-debrid for movie %s: the debrid "
                        "file %s is far smaller than the local one", movie['title'], debrid_file)
                    continue

                local_fpath = os.path.join(local_dir, local_file)
                debrid_fpath = os.path.join(debrid_dir, debrid_file)

                to_switch = [{
                    'local_path': local_fpath,
                    'debrid_path': debrid_fpath,
                    'season': 0,
                    'episode': 0,
                }]
                result = replace_local_with_symlinks(
                    to_switch, self._local_movies_path, rclone_mount, symlink_base,
                    media_type='movie',
                )
                if result.get('switched', 0) > 0:
                    logger.info(
                        f"[library] Auto-enforced prefer-debrid for movie {movie['title']}: "
                        f"switched to symlink"
                    )
                    if _history:
                        _history.log_event('switched_source', movie['title'], source='library',
                                           detail="Switched movie to debrid",
                                           meta={'cause': 'preference_source_switch',
                                                 'from': 'local',
                                                 'to': 'debrid',
                                                 'media_type': 'movie'})
                    # Movie is atomic — one file switched means the whole title is done
                    clear_pending(norm)
                    enforced_this_scan.add(norm)
                    try:
                        from utils.notifications import notify
                        notify('library_refresh',
                               f"Source switch: {movie['title']}",
                               f"Switched movie to cloud streaming")
                    except Exception:
                        pass

        # Enforce prefer-local: delete debrid torrents ONLY when ALL debrid
        # episodes have local copies (source=both for every debrid episode).
        # This prevents deleting seasons/episodes that have no local backup.
        prefer_local_safe = {}
        for show in shows:
            norm = _show_norm(show)
            if self._get_pref(norm, preferences) != 'prefer-local':
                continue
            has_debrid_only = False
            has_both = False
            for sd in show.get('season_data', []):
                for ep in sd.get('episodes', []):
                    src = ep.get('source')
                    if src == 'debrid':
                        has_debrid_only = True
                    elif src == 'both':
                        has_both = True
            # Only safe to delete if there are both-source eps AND no debrid-only
            # eps — and no "local" copy is just a link (a show folder holding
            # real files can also hold zurgarr's debrid links, which the
            # merge counts as local; audit finding #5).
            if has_both and not has_debrid_only and not _debrid_only_keys(
                    {norm} | set(self._alias_norms.get(norm, ())),
                    path_index, local_path_index):
                indexed = [((s, e), p) for (n, s, e), p in path_index.items() if n == norm]
                prefer_local_safe[norm] = (
                    show, _debrid_release_dirs((p for _k, p in indexed), are_files=True),
                    lambda d, indexed=indexed, local=_local_episodes(
                        {norm} | set(self._alias_norms.get(norm, ())), local_path_index):
                    _show_release_problem(d, indexed, local))

        for movie in movies:
            norm = _normalize_title(movie['title'])
            # The cloud copy goes only when a real local copy of THIS film is
            # there now — not a link, not an extra, not a same-named film of
            # another year merged by bare title.
            if (self._get_pref(norm, preferences) == 'prefer-local'
                    and movie.get('source') == 'both'
                    and self._movie_prefer_local_ok(movie, norm)):
                prefer_local_safe[norm] = (
                    movie, _debrid_release_dirs(
                        (movie.get('path'), movie.get('alt_path')), are_files=False),
                    _movie_release_problem)

        if prefer_local_safe:
            try:
                from utils.debrid_client import get_debrid_client
                client, svc = get_debrid_client()
                if client:
                    for norm, (item, release_dirs, release_problem) in prefer_local_safe.items():
                        if norm in enforced_this_scan:
                            continue
                        seen = {}
                        for d in release_dirs:
                            seen.setdefault(_same_release_key(os.path.basename(d)), []).append(d)
                        year = item.get('year')
                        # Debrid filenames carry the parsed folder title.
                        # Match against the parsed norm (preserved by the
                        # canonical-title rename) so renamed items still hit.
                        parsed_norm = _normalize_title(
                            item.get('_parsed_title') or item['title']
                        )
                        matches = client.find_torrents_by_title(parsed_norm, target_year=year)
                        # Only torrents whose folder this scan's read saw are
                        # covered by local copies; one added since (a new
                        # season pack not yet on the TorBox mount) may be the
                        # only copy of what it holds.  Fail closed.
                        unseen = [m for m in matches if not (_release_keys(m) & seen.keys())]
                        if unseen:
                            logger.info(
                                f"[library] prefer-local for {item['title']}: keeping "
                                f"{len(unseen)} debrid torrent(s) this scan didn't see")
                        covered = []
                        for m in matches:
                            dirs = [d for k in _release_keys(m) & seen.keys() for d in seen[k]]
                            if not dirs:
                                continue
                            # A kept release isn't re-read every scan.
                            key = (norm, svc, m['id'])
                            if not force and time.monotonic() - self._prefer_local_kept.get(
                                    key, -1e9) < _PREFER_LOCAL_RECHECK_SECONDS:
                                continue
                            problem = next(filter(None, map(release_problem, dirs)), None)
                            if problem is None:
                                covered.append(m)
                                continue
                            self._prefer_local_kept[key] = time.monotonic()
                            logger.info("[library] prefer-local for %s: keeping %s — %s",
                                        item['title'], m.get('filename'), problem)
                        matches = covered
                        if matches:
                            deleted = 0
                            for m in matches:
                                if client.delete_torrent(m['id']):
                                    deleted += 1
                            if deleted:
                                logger.info(
                                    f"[library] Auto-enforced prefer-local for {item['title']}: "
                                    f"deleted {deleted} debrid torrent(s)"
                                )
                                if _history:
                                    _history.log_event('switched_source', item['title'], source='library',
                                                       detail=f"Removed {deleted} debrid torrent(s) — prefer-local",
                                                       meta={'cause': 'preference_source_switch',
                                                             'from': 'debrid',
                                                             'to': 'local',
                                                             'count': deleted})
                                clear_pending(norm)
                                enforced_this_scan.add(norm)
                                try:
                                    from utils.notifications import notify
                                    notify('library_refresh',
                                           f"Source switch: {item['title']}",
                                           f"Removed {deleted} debrid torrent(s) — now playing from local storage")
                                except Exception:
                                    pass
            except Exception as e:
                logger.error(f"[library] Auto-enforce prefer-local failed: {e}")

        return bool(enforced_this_scan)

    _SEARCH_BUDGET_SECONDS = 30
    _SEARCH_RETRY_HOURS = 6

    def _not_in_arr_recent(self, key):
        """Whether *key* came back "not in Sonarr/Radarr" within
        ``_SEARCH_RETRY_HOURS`` — such titles are left alone until then
        rather than re-touching (and holding back) a shared pending entry."""
        seen = getattr(self, '_not_in_arr', {}).get(key)
        return seen is not None and time.monotonic() - seen < self._SEARCH_RETRY_HOURS * 3600

    def _not_in_arr_mark(self, key):
        if not hasattr(self, '_not_in_arr'):
            self._not_in_arr = {}
        self._not_in_arr[key] = time.monotonic()
    # Wanted→TorBox recovery: cap Torrentio fan-out per title probed against
    # TB's cache, and how long a probed-and-missed (or just-grabbed) title is
    # skipped before being re-probed.  6h matches the arr-search retry window.
    _WANTED_TB_MAX_PROBES = 12
    _WANTED_TB_RECOVERY_COOLDOWN = 6 * 3600
    # Extra scans (a late TorBox arrival runs one at once) must not stack
    # Wanted→TB passes: TB arms its create cooldown on bursts.  A pass that
    # comes this soon after one that added to TorBox is skipped.
    _WANTED_TB_MIN_GAP_S = 600
    _wanted_tb_last_add = float('-inf')     # monotonic; per instance once set
    # Wanted recovery runs once per library-scan interval, not in every scan:
    # a TorBox arrival (blackhole late arrival, or a copy this pass added)
    # starts a scan to link it, and if that scan added more, their arrivals
    # would start more scans — TorBox adds snowballing into the bursts that
    # arm its create cooldown.  ``request_wanted_pass`` (a grab turned down
    # as uncached) lets the next scan run it anyway.
    _wanted_last_pass = float('-inf')       # monotonic; per instance once set
    _wanted_pass_requested_at = None        # monotonic ts of an open request
    # RD leg of the Wanted recovery pass.  The ready timeout is short on
    # purpose: cached content reaches ``downloaded`` within seconds of
    # selectFiles; anything still converting/downloading after 20s is an
    # uncached miss and the probe add is deleted.  The miss TTL is long
    # (7 days vs the 6h TB cooldown) because a miss usually means RD
    # doesn't have the content family cached at all — re-probing a
    # different release of the same title every 6h would just churn
    # add/delete cycles against RD's API.
    _WANTED_RD_READY_TIMEOUT = 20
    _WANTED_RD_POLL_INTERVAL = 2
    _WANTED_RD_MISS_TTL = 7 * 24 * 3600
    # RD's addMagnet hash-dedups: adding a hash already on the account
    # returns the PRE-EXISTING torrent's id.  Before any probe-cleanup
    # delete, the torrent's ``added`` timestamp is compared against the
    # probe start; anything older than this grace (clock-skew headroom
    # between RD's server and ours) was NOT created by the probe and
    # must never be deleted.  Kept small: too wide a window lets a torrent
    # the user added seconds before our probe read as "ours" and be
    # deleted — the exact data-loss we're guarding against.
    _WANTED_RD_PREEXISTING_GRACE = 30
    # Time budget for the whole Wanted recovery pass.  Wider than
    # _SEARCH_BUDGET_SECONDS (30s) because each uncached RD probe-add can
    # legitimately burn _WANTED_RD_READY_TIMEOUT seconds of polling — a
    # 30s ceiling would cap the pass at ~1 RD attempt per scan.
    _WANTED_RECOVERY_BUDGET_SECONDS = 120
    # Tautulli played-set memo TTL.  Covers repeated calls within one
    # scan cycle (and manual rescans landing close together); the hourly
    # library-scan cadence means at most ~2 Tautulli fetches per hour.
    _TAUTULLI_MEMO_TTL = 1800

    def _tautulli_played(self):
        """Memoized Tautulli played-titles fetch. None = no signal.

        Only successful fetches are memoized — a transient failure is
        retried on the next call rather than pinning "no signal" for the
        TTL.
        """
        from utils import tautulli
        now = time.monotonic()
        memo = getattr(self, '_tautulli_played_memo', None)
        if memo is not None and now - memo[0] < self._TAUTULLI_MEMO_TTL:
            return memo[1]
        try:
            played = tautulli.played_titles(tautulli.history_days())
        except Exception as e:
            logger.warning(f"[library] Tautulli history fetch failed: {type(e).__name__}")
            played = None
        if played is not None:
            self._tautulli_played_memo = (now, played)
        return played

    def _deprioritize_unplayed(self, targets):
        """Stable-sort wanted-recovery targets: played titles first.

        Ordering only — no target is dropped, so the give-up ledger,
        memos, and budget mechanics are untouched. Degrades to the
        original order (byte-identical behavior) when the toggle is off,
        Tautulli is unconfigured, or the history fetch failed.
        """
        if len(targets) < 2:
            return targets
        if not wanted_deprioritize_unplayed_enabled():
            return targets
        from utils import tautulli
        if not tautulli.is_tautulli_configured():
            return targets
        played = self._tautulli_played()
        if played is None:
            logger.debug("[library] Tautulli signal unavailable — wanted order unchanged")
            return targets
        flagged = [(target, _wanted_target_played(target, played))
                   for target in targets]
        unplayed = sum(1 for _, was_played in flagged if not was_played)
        if unplayed:
            logger.info(
                f"[library] Wanted recovery: {unplayed} of {len(targets)} "
                f"targets never played — queued last (Tautulli)")
        # sorted() is stable: existing order (movies → ghosts → seasons
        # by missing-count desc) is preserved within each band.
        return [t for t, _ in sorted(flagged, key=lambda f: 0 if f[1] else 1)]

    def _check_pending_freshness(self, norm, pending, direction, show_tag=None):
        """Resolve a title's pending entry and decide retry-vs-wait.

        Shared by the shows and movies paths of
        ``_search_for_missing_episodes`` (previously two copy-pasted blocks
        that had already drifted).

        Returns ``(pending_norm, verdict, pending_keys)``:
          * ``pending_norm`` — the key the entry actually lives under (the
            title's norm, or an alias norm).
          * ``verdict`` — one of:
              - ``'give-up'``: escalated to ``debrid-unavailable``; caller
                must skip the title entirely.
              - ``'retry'``: a same-direction entry exists but its last
                search is older than ``_SEARCH_RETRY_HOURS``; caller may
                re-search.
              - ``'wait'``: a fresh same-direction entry exists; a
                "Waiting for retry" status (with ``next_retry_at``) has
                already been recorded on it.  The shows caller filters
                ``pending_keys`` out of its candidates and falls through;
                the movies caller skips the title.
              - ``'none'``: no same-direction entry — either the title was
                never pending, or a stale-direction entry was just cleared
                (so ``touch_pending_searched``/``update_pending_error``
                can't mutate a wrong-direction entry that would zombify
                when the search loop errors out).
          * ``pending_keys`` — the entry's ``(season, episode)`` set; only
            populated for ``'wait'``.  Episodes tagged for another
            reboot-family sibling (``show`` != *show_tag*) are left out.
        """
        from utils.library_prefs import clear_pending, update_pending_error

        pending_entry = pending.get(norm)
        pending_norm = norm  # key under which the entry lives
        if not pending_entry:
            for _pa in self._alias_norms.get(norm, ()):
                pending_entry = pending.get(_pa)
                if pending_entry:
                    pending_norm = _pa
                    break
        pending_entry = pending_entry or {}
        pe_dir = pending_entry.get('direction', '')
        if pe_dir == 'debrid-unavailable':
            return pending_norm, 'give-up', set()
        if pe_dir and pe_dir != direction:
            # Direction changed (e.g., user flipped from prefer-debrid to
            # unset).  Clear the stale-direction entry.
            clear_pending(pending_norm)
            return pending_norm, 'none', set()
        if pe_dir != direction:
            return pending_norm, 'none', set()  # no entry for this direction

        # Same-direction entry: retry only if the last search is stale.
        last_ts = pending_entry.get('last_searched') or pending_entry.get('created')
        stale = True
        ls_dt = None
        age_hours = 0.0
        if last_ts:
            try:
                ls_dt = datetime.fromisoformat(last_ts)
                if ls_dt.tzinfo is None:
                    ls_dt = ls_dt.replace(tzinfo=timezone.utc)
                age_hours = (datetime.now(timezone.utc) - ls_dt).total_seconds() / 3600
                if age_hours < self._SEARCH_RETRY_HOURS:
                    stale = False
            except (ValueError, TypeError):
                pass
        if stale:
            return pending_norm, 'retry', set()

        # Fresh entry — record "waiting" status with next retry time.
        remaining_h = self._SEARCH_RETRY_HOURS - age_hours
        retry_dt = ls_dt + timedelta(hours=self._SEARCH_RETRY_HOURS)
        update_pending_error(
            pending_norm,
            f"Waiting for retry ({remaining_h:.1f}h remaining)",
            next_retry_at=retry_dt.isoformat(timespec='seconds'),
            increment_retry=False,
        )
        # Tolerate malformed persisted entries (legacy schema / hand edits):
        # a missing season/episode key must not abort the whole search loop.
        pending_keys = {
            (e['season'], e['episode'])
            for e in pending_entry.get('episodes', [])
            if isinstance(e, dict) and e.get('season') is not None and e.get('episode') is not None
            and e.get('show') in (None, show_tag)
        }
        return pending_norm, 'wait', pending_keys

    def _search_for_missing_episodes(self, shows, movies, preferences):
        """Unconditional episode-completeness reconcile.

        For every show and movie, issue arr searches for:
          * Missing-anywhere: aired TMDB episodes present in neither debrid
            nor local (the "Lucky Hank E04" case).  Runs regardless of
            source preference so any viewer hole gets filled.  Gated by
            ``GAP_FILL_ENABLED`` (default ``true``).
          * Local-only (``prefer-debrid`` only): episodes that exist
            locally but not on debrid — the original preference-enforcement
            behavior this function was built for.

        Route selection: ``prefer-debrid`` → True (force-grab debrid copies);
        ``prefer-local`` → False (route via local); unset → None (Sonarr's
        own tag decides).  All routes pass ``respect_monitored=True`` so an
        explicitly-unmonitored episode is never re-searched against the
        user's intent — prefer-debrid still force-grabs debrid copies, but
        only for episodes the user is actively monitoring.

        Pending direction is chosen per route: ``to-debrid`` / ``to-local``
        / ``to-any``.  ``to-any`` resolves on any source and is never
        escalated to ``debrid-unavailable``.

        Skips episodes on cooldown from a recent failed search.  Episodes
        with existing pending entries of the same direction are retried
        after ``_SEARCH_RETRY_HOURS`` to handle transient indexer failures.
        Respects a time budget to avoid blocking the scan thread too long.
        """
        gap_fill_on = gap_fill_enabled()

        from utils.library_prefs import get_all_pending, set_pending, touch_pending_searched, update_pending_error, mark_debrid_unavailable
        from utils.tmdb import search_show as tmdb_search_show, search_movie as tmdb_search_movie
        from utils import attempt_ledger

        # pending is a snapshot; set_pending calls below write new entries
        # that won't be visible in this snapshot — acceptable since each
        # title is processed at most once per scan.
        pending = get_all_pending()
        now = time.monotonic()
        deadline = now + self._SEARCH_BUDGET_SECONDS

        # Expire old cooldown entries (older than 1 hour)
        cooldown = getattr(self, '_search_cooldown', {})
        self._search_cooldown = {
            k: t for k, t in cooldown.items()
            if now - t < 3600
        }

        # --- Shows via Sonarr ---
        try:
            from utils.arr_client import get_download_service
            show_client, show_svc = get_download_service('show')
        except Exception:
            show_client, show_svc = None, None

        if show_client and show_svc == 'sonarr':
            for show in shows:
                if time.monotonic() > deadline:
                    logger.info("[library] Search budget exhausted, deferring remaining to next scan")
                    break
                # Ghost entries (source='wanted') are Sonarr's own
                # monitored-no-file series — Sonarr is ALREADY searching
                # for them. Their season_data is empty but
                # _compute_missing_episodes derives candidates from the
                # TMDB episode cache, so without this guard a fully-absent
                # ghost would (a) fire redundant Sonarr search commands and
                # (b) write a set_pending entry that suppresses the ghost on
                # the next scan — the same self-erase regression the movie
                # path guards against below.  This gate is also one half of
                # the inverse-gate invariant with _recover_wanted_via_debrid
                # (see the comment there) that prevents dual acquisition of
                # GHOSTS.  Partial-show seasons are a deliberate exception:
                # that pass's season targets probe TB packs for the same
                # missing episodes this pass searches the arr for — a
                # dual-path overlap that self-corrects at import time.
                if show.get('source') == 'wanted':
                    continue
                # Identity-unknown reboot-family items: missing-episode math
                # runs against whichever sibling's TMDB entry the bare cache
                # key resolved to, so derived searches would target an
                # arbitrary sibling in Sonarr.  Skip until attribution works.
                if show.get('_ambiguous_reboot'):
                    continue
                norm = _show_norm(show)
                route = self._route_for(norm, preferences)
                direction = {True: 'to-debrid', False: 'to-local', None: 'to-any'}[route]

                # Pending state is keyed by the BARE title norm, not the
                # year-qualified reboot-family key: the UI reads, shows and
                # cancels pending there.  A reboot-family sibling's episodes
                # are tagged with its own norm (``show``) instead, so the
                # resolver and the wait filter don't mix the siblings up —
                # untagged, Dark Matter (2015)'s S02E06 "resolved" the 2024
                # show's pending S02E06 every scan and gap-fill re-searched
                # it each pass.
                pending_key = _normalize_title(show.get('title') or '')
                show_tag = norm if show.get('_norm_key') else None

                # Check pending state — skip debrid-unavailable, allow retries
                # for stale entries whose direction matches the current route.
                # 'wait' deliberately falls through: candidates are filtered
                # by pending_keys below, so non-pending episodes of the same
                # show can still be searched.
                pending_norm, verdict, pending_keys = \
                    self._check_pending_freshness(pending_key, pending, direction,
                                                  show_tag=show_tag)
                if verdict == 'give-up':
                    continue  # escalated — stop retrying
                is_retry = verdict == 'retry'

                # Build the candidate set:
                #   - Missing-anywhere (aired TMDB episodes absent from all sources).
                #     Gated by GAP_FILL_ENABLED so operators can opt out.
                #   - Local-only (route=True only): legacy prefer-debrid behavior.
                candidates = set()
                if gap_fill_on:
                    for sn, en in self._compute_missing_episodes(show):
                        candidates.add((sn, en))
                missing_anywhere = set(candidates)
                if route is True:
                    for sd in show.get('season_data', []):
                        for ep in sd.get('episodes', []):
                            src = ep.get('source')
                            if src in ('debrid', 'both'):
                                continue  # already on debrid
                            candidates.add((sd['number'], ep['number']))

                if self._not_in_arr_recent((norm, show_tag)):
                    continue  # not in Sonarr; checked again later
                by_season = {}
                for sn, en in candidates:
                    if (sn, en) in pending_keys:
                        continue  # already searching
                    if (norm, sn) in self._search_cooldown:
                        continue  # recently attempted
                    by_season.setdefault(sn, []).append(en)

                if not by_season:
                    continue

                total = sum(len(eps) for eps in by_season.values())
                retry_tag = ' (retry)' if is_retry else ''
                route_tag = {True: 'debrid', False: 'local', None: 'any'}[route]
                logger.info(
                    f"[library] Gap-fill search{retry_tag} [{route_tag}] for {show['title']}: "
                    f"{total} episode(s) across {len(by_season)} season(s)"
                )

                # Touch last_searched immediately so overlapping scans
                # don't re-process the same title concurrently.  Safe no-op
                # when no entry exists; on direction change the final
                # set_pending() below resets the entry cleanly.
                touch_pending_searched(pending_norm)

                # Resolve TMDB ID for accurate Sonarr matching (only when
                # year is available for reliable disambiguation)
                show_tmdb_id = None
                if show.get('year'):
                    try:
                        tmdb_hit = tmdb_search_show(show['title'], show['year'])
                        if tmdb_hit:
                            show_tmdb_id = tmdb_hit['tmdb_id']
                    except Exception as e:
                        logger.debug(f"[library] TMDB lookup failed for {show['title']!r}, falling back to title search: {e}")

                respect_mon = True  # all routes honor Sonarr's monitored flag
                new_pending = []
                capped_count = 0
                for sn, ep_nums in by_season.items():
                    # Force-grab give-up gate: the prefer_debrid=True path
                    # re-grabs an already-present file to push it to debrid,
                    # which re-arms TorBox's abuse cooldown.  After
                    # FORCE_GRAB_MAX_ATTEMPTS futile grabs on a stuck title,
                    # stop poking debrid for this season.
                    fg_key = f"fg:{norm}:s{sn}"
                    if route is True and attempt_ledger.get(fg_key) >= self._force_grab_max_attempts:
                        logger.info(
                            f"[library] Force-grab give-up for {show['title']} S{sn:02d}: "
                            f"{self._force_grab_max_attempts} attempts exhausted, "
                            f"stopping debrid re-grab"
                        )
                        capped_count += 1
                        continue
                    # Why this search: an episode missing everywhere is a gap;
                    # one held only locally is searched for a debrid copy
                    # because the show is prefer-debrid.
                    search_cause = ('gap_fill_search'
                                    if all((sn, en) in missing_anywhere for en in ep_nums)
                                    else 'preference_enforce_search')
                    try:
                        result = show_client.ensure_and_search(
                            show['title'], show_tmdb_id, sn, ep_nums,
                            prefer_debrid=route, respect_monitored=respect_mon,
                            skip_has_file=route is not True, add_missing=False,
                            cause=search_cause, aired_only=True,
                        )
                        status = result.get('status', '')
                        if status in ('sent', 'pending'):
                            # Only what was searched — episodes Sonarr already
                            # has a file for were skipped, not "searching".
                            for en in result.get('searched_episodes') or ep_nums:
                                ep = {'season': sn, 'episode': en}
                                if show_tag:
                                    ep['show'] = show_tag
                                new_pending.append(ep)
                            if route is True and result.get('grabbed'):
                                fg_count = attempt_ledger.bump(fg_key)
                                # The >= cap gate above freezes the count at
                                # exactly the cap, so == fires once.
                                if fg_count == self._force_grab_max_attempts:
                                    try:
                                        from utils.notifications import notify
                                        notify('retry_giveup',
                                               f"Gave Up: {show['title']} S{sn:02d}",
                                               f'Force-grab retries exhausted ({fg_count} '
                                               f'attempts) — debrid never picked this up. '
                                               f'Use Retry on the Stuck tab to reset.',
                                               level='warning')
                                    except Exception:
                                        pass
                        elif status == 'not_in_arr':
                            # Never added from a background scan; not asked
                            # again for _SEARCH_RETRY_HOURS.  A same-name
                            # show's entry (show_tag) belongs to the sibling
                            # Sonarr has — don't write on it.
                            self._not_in_arr_mark((norm, show_tag))
                            if not show_tag:
                                update_pending_error(pending_norm, result.get('message', 'Not in Sonarr'),
                                                     increment_retry=False)
                            break
                        elif status == 'skipped':
                            # User-unmonitored episodes — respect intent, don't
                            # cooldown or error-log (would churn retry_count).
                            logger.debug(
                                f"[library] {show['title']} S{sn:02d}: "
                                f"{result.get('message', 'skipped (unmonitored)')}"
                            )
                            self._search_cooldown[(norm, sn)] = now
                        elif status == 'error':
                            err_msg = f"Sonarr: {result.get('message', 'unknown error')}"
                            logger.warning(
                                f"[library] Search failed for {show['title']} S{sn:02d}: "
                                f"{result.get('message', 'unknown error')}"
                            )
                            self._search_cooldown[(norm, sn)] = now
                            update_pending_error(pending_norm, err_msg)
                        else:
                            update_pending_error(pending_norm, "No search results found", increment_retry=False)
                    except Exception as e:
                        logger.error(f"[library] Search error for {show['title']} S{sn:02d}: {e}")
                        self._search_cooldown[(norm, sn)] = now
                        update_pending_error(pending_norm, f"Sonarr: {e}")

                if new_pending:
                    set_pending(pending_norm, new_pending, direction)
                elif capped_count and capped_count == len(by_season):
                    # EVERY actionable season hit the force-grab cap (none were
                    # sent and none errored transiently) — escalate the title to
                    # debrid-unavailable so the UI reflects give-up and the loop
                    # stops re-poking debrid.  A transient error on an un-capped
                    # season leaves capped_count < len(by_season), so the title
                    # keeps its to-debrid direction and retries next scan.
                    mark_debrid_unavailable(pending_norm)

        # --- Movies via Radarr ---
        try:
            movie_client, movie_svc = get_download_service('movie')
        except Exception:
            movie_client, movie_svc = None, None

        if movie_client and movie_svc == 'radarr':
            for movie in movies:
                if time.monotonic() > deadline:
                    logger.info("[library] Search budget exhausted, deferring remaining to next scan")
                    break
                # Ghost entries (source='wanted') are Radarr's own
                # monitored-no-file movies — Radarr is ALREADY searching
                # for them via its scheduled RSS sync. Triggering a
                # second pd_zurg search here would (a) hit Radarr with
                # redundant /command/MoviesSearch calls, (b) write a
                # set_pending entry which would suppress the ghost on
                # the next scan (the bug surfaced in the 071ba5d review:
                # Wanted view self-erases after one scan cycle).  Also one
                # half of the inverse-gate invariant with
                # _recover_wanted_via_debrid (see the comment there).
                if movie.get('source') == 'wanted':
                    continue
                norm = _normalize_title(movie['title'])
                if self._not_in_arr_recent((norm, 'movie')):
                    continue  # not in Radarr; checked again later
                route = self._route_for(norm, preferences)
                direction = {True: 'to-debrid', False: 'to-local', None: 'to-any'}[route]

                # Candidate check: route=True searches whenever debrid copy missing
                # (legacy prefer-debrid); other routes search only when missing from
                # every source.  Gap-fill gated by GAP_FILL_ENABLED.
                src = movie.get('source')
                if route is True:
                    if src in ('debrid', 'both'):
                        continue  # already on debrid
                else:
                    if not gap_fill_on:
                        continue
                    if src in ('debrid', 'local', 'both'):
                        continue  # already available somewhere

                # A movie has no per-episode granularity, so a fresh pending
                # entry ('wait') skips the whole title — unlike the shows
                # path, which falls through and filters by pending_keys.
                pending_norm, verdict, _ = \
                    self._check_pending_freshness(norm, pending, direction)
                if verdict == 'give-up':
                    continue  # escalated — stop retrying
                if verdict == 'wait':
                    continue  # recent search — skip
                movie_is_retry = verdict == 'retry'
                if (norm, 0) in self._search_cooldown:
                    continue  # recently attempted

                # Force-grab give-up gate (mirrors the shows path): after
                # FORCE_GRAB_MAX_ATTEMPTS futile debrid re-grabs on a stuck
                # movie, escalate to debrid-unavailable and stop poking debrid.
                fg_key = f"fg:{norm}"
                if route is True and attempt_ledger.get(fg_key) >= self._force_grab_max_attempts:
                    logger.info(
                        f"[library] Force-grab give-up for movie {movie['title']}: "
                        f"{self._force_grab_max_attempts} attempts exhausted, "
                        f"stopping debrid re-grab"
                    )
                    mark_debrid_unavailable(pending_norm)
                    continue

                retry_tag = ' (retry)' if movie_is_retry else ''
                route_tag = {True: 'debrid', False: 'local', None: 'any'}[route]
                logger.info(f"[library] Gap-fill search{retry_tag} [{route_tag}] for movie: {movie['title']}")

                # Touch immediately to prevent overlapping scans.  Safe no-op
                # when no entry exists; direction reset is handled by the
                # final set_pending() below.
                touch_pending_searched(pending_norm)

                movie_tmdb_id = None
                if movie.get('year'):
                    try:
                        tmdb_hit = tmdb_search_movie(movie['title'], movie['year'])
                        if tmdb_hit:
                            movie_tmdb_id = tmdb_hit['tmdb_id']
                    except Exception as e:
                        logger.debug(f"[library] TMDB lookup failed for {movie['title']!r}, falling back to title search: {e}")
                respect_mon = True  # all routes honor Radarr's monitored flag
                try:
                    result = movie_client.ensure_and_search(
                        movie['title'], movie_tmdb_id, prefer_debrid=route,
                        respect_monitored=respect_mon,
                        skip_has_file=route is not True, add_missing=False,
                        # Missing everywhere is a gap; otherwise prefer-debrid
                        # is asking for a debrid copy of a local film.
                        cause=('gap_fill_search' if src not in ('local',)
                               else 'preference_enforce_search'),
                    )
                    status = result.get('status', '')
                    if status in ('sent', 'pending'):
                        set_pending(pending_norm, [{'season': 0, 'episode': 0}], direction)
                        if route is True and result.get('grabbed'):
                            fg_count = attempt_ledger.bump(fg_key)
                            # The >= cap gate above freezes the count at
                            # exactly the cap, so == fires once.
                            if fg_count == self._force_grab_max_attempts:
                                try:
                                    from utils.notifications import notify
                                    notify('retry_giveup',
                                           f"Gave Up: {movie['title']}",
                                           f'Force-grab retries exhausted ({fg_count} '
                                           f'attempts) — debrid never picked this up. '
                                           f'Use Retry on the Stuck tab to reset.',
                                           level='warning')
                                except Exception:
                                    pass
                    elif status == 'not_in_arr':
                        self._not_in_arr_mark((norm, 'movie'))
                        update_pending_error(pending_norm, result.get('message', 'Not in Radarr'),
                                             increment_retry=False)
                    elif status == 'skipped':
                        # Respect_monitored short-circuit — user intentionally
                        # unmonitored; don't touch pending or retry_count.
                        logger.debug(
                            f"[library] Movie {movie['title']}: "
                            f"{result.get('message', 'skipped (unmonitored)')}"
                        )
                        self._search_cooldown[(norm, 0)] = now
                    elif status == 'error':
                        err_msg = f"Radarr: {result.get('message', 'unknown error')}"
                        logger.warning(
                            f"[library] Search failed for movie {movie['title']}: "
                            f"{result.get('message', 'unknown error')}"
                        )
                        self._search_cooldown[(norm, 0)] = now
                        update_pending_error(pending_norm, err_msg)
                    else:
                        update_pending_error(pending_norm, "No search results found", increment_retry=False)
                except Exception as e:
                    logger.error(f"[library] Search error for movie {movie['title']}: {e}")
                    self._search_cooldown[(norm, 0)] = now
                    update_pending_error(pending_norm, f"Radarr: {e}")

    @staticmethod
    def _drop_prerelease(results, media_title, source=''):
        """*results* without cinema captures / pre-release copies (see
        ``search.is_prerelease_source``), logging how many went — a title
        whose only releases are CAMs stays Wanted, and the log says why."""
        from utils import search as _search
        kept = [r for r in results or []
                if not _search.is_prerelease_source(r.get('title'))]
        if len(kept) < len(results or []):
            logger.info(
                f"[library] Wanted recovery dropped {len(results) - len(kept)}"
                f"/{len(results)} cinema-capture / pre-release {source}"
                f"result(s) for '{media_title}'")
        return kept

    # _profile_resolutions: the profile couldn't be read this time.
    _PROFILE_UNREADABLE = object()

    @classmethod
    def _profile_resolutions(cls, media_type, item, cache):
        """Resolutions the item's arr quality profile allows (e.g.
        ``{'1080p'}``); None when there is no profile to apply (then
        nothing is filtered); ``_PROFILE_UNREADABLE`` when the arr didn't
        answer (the caller skips the item this pass rather than add
        something the profile may rule out).  *cache* maps (service,
        profile id) -> result for one pass; failures aren't cached."""
        pid = item.get('_profile_id')
        if not pid:
            return None
        kind = 'movie' if media_type == 'movie' else 'show'
        want = 'radarr' if kind == 'movie' else 'sonarr'
        if (want, pid) in cache:
            return cache[(want, pid)]
        try:
            from utils.arr_client import get_download_service
            client, svc = get_download_service(kind)
            if not client or svc != want:
                return None
            if client.get_quality_profile(pid) is None:
                return cls._PROFILE_UNREADABLE
            allowed = set(client.get_tier_order(pid)) or None
        except Exception as e:
            logger.debug(f"[library] Could not read {want} profile {pid}: {e}")
            return cls._PROFILE_UNREADABLE
        cache[(want, pid)] = allowed
        return allowed

    @classmethod
    def _profile_language(cls, media_type, item, cache):
        """The audio language the item's arr profile asks for (``'English'``;
        a profile set to the original language gives the item's own), None
        when it asks for none or the original isn't known (nothing is
        filtered), ``_PROFILE_UNREADABLE`` when the arr didn't answer.
        *cache* as for ``_profile_resolutions``."""
        pid = item.get('_profile_id')
        if not pid:
            return None
        kind = 'movie' if media_type == 'movie' else 'show'
        want = 'radarr' if kind == 'movie' else 'sonarr'
        key = ('language', want, pid)
        if key not in cache:
            try:
                from utils.arr_client import get_download_service
                client, svc = get_download_service(kind)
                if not client or svc != want:
                    return None
                profile = client.get_quality_profile(pid)
                if profile is None:
                    return cls._PROFILE_UNREADABLE
                rule = cls._profile_language_rule(client, profile)
            except Exception as e:
                logger.debug(f"[library] Could not read {want} profile {pid}'s language: {e}")
                return cls._PROFILE_UNREADABLE
            if rule is cls._PROFILE_UNREADABLE:
                return rule
            cache[key] = rule
        rule = cache[key]
        return item.get('_original_language') if rule == 'Original' else rule

    @classmethod
    def _profile_language_rule(cls, client, profile):
        """A profile's language: Radarr's profile language (``'Any'`` sets
        none — whatever else the profile scores), else a custom format
        matching every release not in one language and scored below the
        profile's minimum — Sonarr's "Language: Not Original".
        ``'Original'`` for the title's own; None for no rule, including a
        format shape this doesn't understand."""
        if not isinstance(profile, dict):
            return None
        lang = profile.get('language')
        if isinstance(lang, dict) and lang.get('id') is not None:
            if lang.get('id') in (-1, 0):            # Any / Unknown
                return None
            return 'Original' if lang.get('id') == -2 else lang.get('name')
        floor = profile.get('minFormatScore') or 0
        low = {fi.get('format') for fi in profile.get('formatItems') or []
               if isinstance(fi, dict) and (fi.get('score') or 0) < floor}
        if not low:
            return None
        formats = client.get_custom_formats()
        if formats is None:
            return cls._PROFILE_UNREADABLE
        for cf in formats:
            if not isinstance(cf, dict) or cf.get('id') not in low:
                continue
            specs = cf.get('specifications')
            if not isinstance(specs, list) or len(specs) != 1 or not isinstance(specs[0], dict):
                continue
            spec = specs[0]
            fields = spec.get('fields')
            if spec.get('implementation') != 'LanguageSpecification' or not isinstance(fields, list):
                continue
            values = {f.get('name'): f.get('value') for f in fields if isinstance(f, dict)}
            # "not X": negated, or exceptLanguage (matches every language but
            # X) — both together are "is X", a rule against X, not for it
            if not (bool(spec.get('negate')) ^ bool(values.get('exceptLanguage'))):
                continue
            value = values.get('value')
            if value == -2:
                return 'Original'
            languages = client.get_languages()
            if languages is None:
                return cls._PROFILE_UNREADABLE
            return next((l.get('name') for l in languages
                         if isinstance(l, dict) and l.get('id') == value), None)
        return None

    @staticmethod
    def _drop_wrong_language(results, want, original, media_title, source=''):
        """*results* without dubs: a release is kept when it carries the
        profile's language (*want*) or the title's *original* one — or no
        language at all, or "multi" (both read as the original, as the arr
        reads them).  A Korean film on an English profile keeps its Korean
        copies (subtitles are the viewer's), never a Russian dub."""
        if not want:
            return results
        from utils.search import language_matches, release_languages
        ok = {want} | ({original} if original else set())
        kept = []
        for r in results or []:
            words, multi = release_languages(r.get('title'), media_title)
            langs = set(r.get('languages') or ()) | words
            if (not langs or multi or r.get('multi')
                    or any(language_matches(l, ok) for l in langs)):
                kept.append(r)
        if len(kept) < len(results or []):
            names = (f"in neither {want} nor {original}"
                     if original and original.lower() != want.lower() else f"not in {want}")
            logger.info(
                f"[library] Wanted recovery dropped {len(results) - len(kept)}"
                f"/{len(results)} {source}result(s) {names} for '{media_title}'")
        return kept

    @staticmethod
    def _drop_movie_packs(results, media_title, source=''):
        """*results* without multi-film packs: a movie target is one film,
        and a trilogy / "Pack" / "Series 1-4" release is never linked to it
        (the Portuguese "Paranormal Activity" trilogy sat unlinked for days)."""
        kept = [r for r in results or []
                if not _is_movie_pack(r.get('title') or '', media_title)]
        if len(kept) < len(results or []):
            logger.info(
                f"[library] Wanted recovery dropped {len(results) - len(kept)}"
                f"/{len(results)} {source}multi-film pack(s) for '{media_title}'")
        return kept

    @staticmethod
    def _drop_outside_profile(results, allowed, media_title, source=''):
        """*results* without releases above the arr profile's highest
        resolution — the arr would never grab one, and won't adopt it
        for an episode/movie that already has a file, so it spends a TorBox
        add on a file outside the profile.  Lower resolutions stay (the arr
        upgrades them later), as does a release with no resolution in its
        name; nothing is dropped for a profile whose resolutions release
        names don't carry (e.g. only 576p)."""
        from utils import search as _search
        scores = _search.RESOLUTION_SCORES
        ceiling = max((scores[a] for a in allowed or () if a in scores), default=None)
        if ceiling is None:
            return results
        kept = [r for r in results or []
                if scores.get((r.get('quality') or {}).get('label'), 0) <= ceiling]
        if len(kept) < len(results or []):
            logger.info(
                f"[library] Wanted recovery dropped {len(results) - len(kept)}"
                f"/{len(results)} {source}result(s) above the quality profile "
                f"({', '.join(sorted(allowed))}) for '{media_title}'")
        return kept

    # How long a delivered grab keeps its ghost out of Wanted recovery: past
    # the 2h TorBox late-arrival watch plus the arr's import.  Too short
    # re-adds a slow delivery; too long delays recovery when a delivered
    # release never imports.
    _WANTED_GRAB_HOLD_S = 6 * 3600

    @classmethod
    def _wanted_arr_busy(cls, movies, shows):
        """``(radarr movie ids, sonarr series ids)`` the arr already has a
        download for, for ghosts carrying that arr's id; None for an arr
        that can't be read.

        A release the blackhole just delivered is a ghost until the arr
        imports it — its folder title may not match the arr's ("F1 The
        Movie" vs "F1"), and the arr's queue only shows it once it polls
        its watch folder — so adding it again would make a second debrid
        copy that a later scan links beside the arr's import.  Busy means
        in the arr's queue, or grabbed in the last ``_WANTED_GRAB_HOLD_S``
        with a torrent zurgarr delivered (on a debrid account, or swapped
        for a TorBox alternative; every grabbed title when an account
        can't be listed).  A grab zurgarr rejected as uncached isn't busy —
        that's what recovery is for.  Empty when no ghost needs the check.
        """
        from utils.arr_client import get_download_service
        delivered = []  # lazily: [set of lowercase hashes] or [None]

        def _delivered():
            if not delivered:
                delivered.append(_delivered_hashes(time.time() - cls._WANTED_GRAB_HOLD_S))
            return delivered[0]

        def _read(kind, svc_name, id_key, grab_key, items, queued_ids):
            if not any(i.get('source') == 'wanted' and i.get(id_key) is not None
                       for i in items):
                return set()
            try:
                client, svc = get_download_service(kind)
                if not client or svc != svc_name:
                    return set()
                busy = set(queued_ids(client))
                grabs = client.recent_grabs_by_hash(time.time() - cls._WANTED_GRAB_HOLD_S)
                if grabs is None:
                    raise RuntimeError('grab history unreadable')
                if grabs:
                    # An account that can't be listed makes only the grabbed
                    # titles uncertain — hold those, not every ghost.
                    have = _delivered()
                    for h, recs in grabs.items():
                        if have is None or h.lower() in have:
                            busy.update(r.get(grab_key) for r in recs)
                return busy
            except Exception as e:
                logger.warning(f"[library] Wanted recovery: can't tell what {svc_name} "
                               f"is downloading ({e.__class__.__name__}: {e}) — its "
                               f"wanted titles wait for the next scan")
                return None

        return (
            _read('movie', 'radarr', '_radarr_id', 'movieId', movies,
                  lambda c: c.queued_movie_ids()),
            _read('show', 'sonarr', '_sonarr_id', 'seriesId', shows,
                  lambda c: {k[0] for k in c.queued_episodes()}),
        )

    def _recover_wanted_via_debrid(self, shows, movies, preferences, read_started=None):
        """Proactively grab debrid-cached copies of "Wanted" media.

        The arr searches its own indexer pool (Prowlarr/Torznab); zurgarr
        queries the Torrentio feed directly.  These are different populations,
        so a title can be cached on a debrid yet sit in "Wanted" forever
        because the arr's search never surfaces a grabbable release.
        Empirically ~93% of the live Wanted backlog is already cached on
        TorBox at full resolution — the gap to 100% recovery is this
        acquisition path, not supply.  This pass closes it, in two legs per
        Wanted ghost (movie or first missing episode of a show), both fed by
        a single Torrentio search per title:

        * **TB leg** (``WANTED_TB_RECOVERY_ENABLED``): probe candidates
          against TorBox's still-working cache endpoint and add the best
          cached release.  Runs FIRST and claims every TB-cached title
          exclusively — the RD leg never fires on one.  Bounded per scan
          (``WANTED_TB_RECOVERY_MAX_PER_SCAN``, default 2 — a trickle,
          because create-volume bursts arm TB Essential's ~24h abuse
          cooldown).  Enforcement backoff (an add failing while the
          account cooldown flag is set) disables only this leg — the RD
          leg keeps draining.
        * **RD leg** (``WANTED_RD_RECOVERY_ENABLED``): fallback for titles
          TorBox does NOT have cached (or can't answer for this pass) —
          measured live at ~8% hit rate vs TB's 93-97% cache coverage, so
          spending its add/delete churn on TB-cached titles is pure waste.
          RD's cache probe is dead, so the add IS the probe — add the top
          release, keep it if it goes instantly ready (cached), delete it
          otherwise.  RD has no create-volume cooldown, so this leg caps
          only on attempts per scan
          (``WANTED_RD_RECOVERY_MAX_PER_SCAN``).  Every attempt doubles as
          an RD cache-hit measurement (``wanted_rd_recovered`` vs
          ``wanted_rd_uncached`` history causes).

        Beyond whole-title ghosts, the pass also builds **season targets**
        (``WANTED_SEASON_RECOVERY_ENABLED``) for partially-present shows:
        each season with missing aired episodes is probed for a season
        pack covering it (single-episode releases for the first missing
        episode are the fallback).  Season targets are TB-only, share the
        TB budget with ghosts (ghosts first), and one cached pack add
        fills every gap in the season — the symlink phase skips episodes
        already on disk.

        The scanner's own symlink phase links recovered content on a
        subsequent scan, and Radarr/Sonarr import it from the mount.
        Per-title cooldowns keep a deep backlog from being re-probed every
        scan (6h for the TB leg, 7 days for RD misses — see
        ``_wanted_rd_miss``).
        """
        torrentio_ok = bool(os.environ.get('TORRENTIO_URL'))
        try:
            from utils.prowlarr import is_prowlarr_configured
            prowlarr_ok = is_prowlarr_configured()
        except Exception:
            prowlarr_ok = False
        if not torrentio_ok and not prowlarr_ok:
            return  # no search source configured

        from base import load_secret_or_env
        from utils import search as _search
        from utils import attempt_ledger as _ledger

        # --- TB leg availability -------------------------------------
        tb_key = load_secret_or_env('torbox_api_key')
        tb_ok = bool(tb_key) and wanted_tb_recovery_enabled()
        if tb_ok:
            # ``cooldown_until`` on /user/me is ADVISORY, not an enforcement
            # signal: on Pro plans organic creates succeed while the flag is
            # set, and organic traffic keeps re-arming it — gating the leg
            # on the flag self-starves recovery indefinitely (observed live:
            # "skipped — cooldown for 83693s" on every scan while 181
            # blackhole creates/week succeeded).  So the leg always attempts
            # its first add; ENFORCEMENT is detected from the add actually
            # failing while the cooldown flag is set, which disables the
            # leg for the rest of the pass (see the add-failure handler
            # below).  The pre-check remains purely informational.
            try:
                from utils.blackhole import _check_torbox_cooldown
                tb_cooldown = _check_torbox_cooldown(tb_key)
            except Exception:
                tb_cooldown = 0
            if tb_cooldown > 0:
                logger.info(
                    f"[library] Wanted→TB leg: TorBox cooldown flag set "
                    f"({int(tb_cooldown)}s) — proceeding anyway; an add "
                    f"failure will confirm enforcement and back off")

        # --- RD leg availability -------------------------------------
        rd_key = load_secret_or_env('rd_api_key')
        rd_ok = bool(rd_key) and wanted_rd_recovery_enabled()
        rd_client = None
        if rd_ok:
            try:
                from utils.debrid_client import get_debrid_client
                rd_client, _svc = get_debrid_client(
                    service='realdebrid', api_key=rd_key)
            except Exception as e:
                logger.warning(f"[library] Wanted→RD leg disabled — client "
                               f"init failed: {type(e).__name__}")
                rd_client = None
            if rd_client is None or not getattr(rd_client, 'configured', False):
                rd_ok = False

        if not tb_ok and not rd_ok:
            return
        if tb_ok and time.monotonic() - self._wanted_tb_last_add < self._WANTED_TB_MIN_GAP_S:
            # An extra scan (a late TorBox arrival runs one at once) right
            # after a pass that added: skip the whole pass, so neither leg
            # probes titles TorBox may already have cached.
            logger.debug("[library] Wanted recovery sits out this scan: the last pass "
                         "added to TorBox under 10 minutes ago")
            return
        if self._wanted_pass_paced():
            logger.info(f"[library] Wanted recovery ran "
                        f"{int((time.monotonic() - self._wanted_last_pass) // 60)} min ago — it "
                        f"runs once per scan interval (or right after a grab is turned down)")
            return
        # Only a read that started after the request can have the title the
        # turned-down grab was for (a refresh already reading can't).
        requested = self._wanted_pass_requested_at
        if requested is not None and (read_started is None or read_started >= requested):
            self._wanted_pass_requested_at = None
        self._wanted_last_pass = time.monotonic()

        now = time.monotonic()
        # Expire per-title cooldown/miss entries.
        with self._wanted_memo_lock:
            self._wanted_tb_cooldown = {
                k: t for k, t in self._wanted_tb_cooldown.items()
                if now - t < self._WANTED_TB_RECOVERY_COOLDOWN
            }
            self._wanted_rd_miss = {
                k: t for k, t in self._wanted_rd_miss.items()
                if now - t < self._WANTED_RD_MISS_TTL
            }
            self._wanted_no_results = {
                k: t for k, t in self._wanted_no_results.items()
                if now - t < self._WANTED_TB_RECOVERY_COOLDOWN
            }

        tb_budget = wanted_tb_recovery_max_per_scan()
        rd_budget = wanted_rd_recovery_max_per_scan()
        deadline = now + self._WANTED_RECOVERY_BUDGET_SECONDS
        tb_added = 0
        rd_added = 0
        rd_attempts = 0

        # Build the target list: released movie ghosts + show ghosts (probing
        # the first still-missing episode, defaulting to S01E01) + season
        # targets for partially-present shows (probing a season pack that
        # covers the season's missing episodes).
        #
        # INVARIANT (movies + ghost shows): this pass and
        # _search_for_missing_episodes have inverse source gates — that pass
        # skips source == 'wanted' items, this one's ghost targets are ONLY
        # them.  The complementary gates prevent the two acquisition paths
        # (arr search vs. direct TB add) from double-acquiring the same
        # title in one scan; if either gate changes, re-check the other.
        #
        # DELIBERATE EXCEPTION (season targets): partial-show seasons are
        # dual-path — gap-fill keeps firing arr searches for the same
        # missing episodes while this pass probes TB for a season pack.
        # The mechanisms differ (indexer grab → blackhole vs. direct
        # debrid add → symlink) and the overlap self-corrects: if both
        # succeed, the arr import simply replaces the symlinked file.
        # Season targets exist precisely because gap-fill's indexer pool
        # has been failing on these seasons.
        busy_movies, busy_series = self._wanted_arr_busy(movies, shows)
        targets = []  # (media_type, item, season, episode)
        for m in movies:
            if m.get('source') != 'wanted':
                continue
            if not m.get('is_available', True):
                continue  # unreleased — Torrentio won't have a real release
            if not m.get('imdb_id'):
                continue
            if _arr_downloading(m.get('_radarr_id'), busy_movies):
                continue
            targets.append(('movie', m, None, None))
        for s in shows:
            if s.get('source') != 'wanted':
                continue
            if not s.get('imdb_id'):
                continue
            if _arr_downloading(s.get('_sonarr_id'), busy_series):
                continue
            # A "wanted" show ghost is a Sonarr-monitored series with ZERO
            # on-disk episodes (_apply_sonarr_wanted_shows only injects
            # fully-absent series), so every episode is genuinely missing and
            # S01E01 is always a legitimate entry point.  We still prefer the
            # exact first missing episode when TMDB has the episode list —
            # _compute_missing_episodes returns [] both for "all present"
            # (impossible here — the ghost has nothing) and for "TMDB cache
            # miss / don't know", and in either case the S01E01 fallback is
            # correct for a fully-absent ghost rather than a blind guess.
            season, episode = 1, 1
            try:
                miss = self._compute_missing_episodes(s)
            except Exception:
                miss = []
            if miss:
                season, episode = miss[0]
            targets.append(('series', s, season, episode))

        # Season targets: partially-present shows whose seasons still have
        # missing aired episodes.  One cached pack add fills every gap in
        # the season via the symlink phase (which skips episodes already on
        # disk), so these drain scattered per-episode holes the arr's
        # indexers never close.  TB-only — probing a whole pack through
        # RD's add-poll-delete cycle is expensive at a measured ~8% hit
        # rate — and appended AFTER the ghost targets so whole-title
        # recovery keeps first claim on the shared TB budget.  Sorted by
        # missing-count descending so the biggest gaps drain first.
        if tb_ok and wanted_season_recovery_enabled():
            # With Sonarr managing shows, only a show it tracks may be
            # bought for.  A folder TMDB misread as another show (a
            # Portuguese "Pinguim" release of The Penguin became Pororo)
            # has no series, and its TMDB episode count is not something
            # anyone asked for.  Fail closed if Sonarr's state is unknown.
            try:
                from utils.arr_client import get_download_service
                sonarr_manages = get_download_service('show')[1] == 'sonarr'
            except Exception:
                sonarr_manages = True
            season_targets = []
            for s in shows:
                if s.get('source') == 'wanted':
                    continue  # ghosts are handled above
                if sonarr_manages and s.get('_sonarr_series_id') is None:
                    # not a series Sonarr tracks
                    if (isinstance(s.get('missing_episodes'), int)
                            and s['missing_episodes'] > 0 and s.get('imdb_id')):
                        logger.info(f"[library] Wanted recovery skips '{s.get('title')}': "
                                    f"Sonarr doesn't track it as this show")
                    continue
                if s.get('_ambiguous_reboot'):
                    continue  # imdb_id is a sibling guess — never probe on it
                if not s.get('imdb_id'):
                    continue
                me = s.get('missing_episodes')
                if not (isinstance(me, int) and me > 0):
                    continue
                try:
                    miss = self._compute_missing_episodes(s)
                except Exception:
                    miss = []
                if not miss:
                    continue  # [] = "don't know" — never probe blind
                by_season = {}
                for sn, en in miss:
                    by_season.setdefault(sn, []).append(en)
                for sn, eps in by_season.items():
                    season_targets.append(
                        (len(eps), ('season', s, sn, min(eps))))
            season_targets.sort(key=lambda t: t[0], reverse=True)
            targets.extend(t for _, t in season_targets)

        # Tautulli watch-correlation: never-played titles go to the back
        # of the queue so the per-scan budgets favor watched content.
        targets = _new_requests_first(self._deprioritize_unplayed(targets))

        try:
            from utils.blocklist import is_blocked as _is_blocked
        except ImportError:
            _is_blocked = None

        # One profile read per pass: get_download_service builds a fresh
        # client per call, so the client's own profile cache doesn't carry.
        profile_cache = {}
        for media_type, item, season, episode in targets:
            tb_active = tb_ok and tb_added < tb_budget
            rd_active = rd_ok and rd_attempts < rd_budget
            if not tb_active and not rd_active:
                break
            now_loop = time.monotonic()
            if now_loop > deadline:
                logger.info("[library] Wanted recovery time budget exhausted, "
                            "deferring remainder to next scan")
                break
            imdb = item['imdb_id']
            if media_type == 'movie':
                key = imdb
            elif media_type == 'season':
                # Distinct namespace from the per-episode ghost keys so a
                # pack probe and an episode probe of the same season never
                # share memo/ledger state.
                key = f"{imdb}:{season}:pack"
            else:
                key = f"{imdb}:{season}:{episode}"
            # Terminal give-up: this title's top releases are confirmed
            # doomed on BOTH providers (RD filter-blocked + TB uncached)
            # across WANTED_FILTER_GIVEUP_STRIKES passes.  Stop probing —
            # re-probing a filter-blocked release never changes.  The strike
            # is keyed per-probe (``key`` is the imdb for movies but
            # ``imdb:season:episode`` for shows), so one blocked episode
            # never abandons the whole series and per-episode strikes climb
            # independently — one bump per pass, not one per episode.  An
            # operator Retry (clear_retry_state) or the ledger prune sweep
            # clears the strike and gives the title a fresh chance.
            wb_strikes = _ledger.get(f'wantedblock:{key}') if imdb else 0
            prowlarr_rescue = False
            if wb_strikes >= WANTED_FILTER_GIVEUP_STRIKES:
                # One-shot Prowlarr rescue: the give-up verdict only
                # condemns Torrentio's top releases (RD filter-blocked +
                # TB uncached) — Prowlarr's indexer pool is a different
                # population, so a terminally given-up key gets exactly
                # one Prowlarr-only pass (fresh hashes, no doomed
                # Torrentio candidates).  The ledger key is pruned on the
                # same 30-day idle sweep as the strikes, so a long-stuck
                # title re-earns a shot roughly monthly.
                if (prowlarr_ok and imdb
                        and _ledger.get(f'prowlarrtried:{key}') == 0):
                    prowlarr_rescue = True     # spent when Prowlarr is asked, below
                else:
                    continue
            if key in self._wanted_no_results:
                continue
            # Per-leg gates — a TB cooldown must never suppress the RD leg
            # (or vice versa); each leg answers only to its own memo.
            # Season targets are TB-only (see the target-build comment).
            rd_try = (rd_active and media_type != 'season'
                      and key not in self._wanted_rd_miss)
            tb_try = tb_active and key not in self._wanted_tb_cooldown
            if not rd_try and not tb_try:
                continue

            media_title = item.get('title')
            try:
                # Rescue mode deliberately skips Torrentio: its top
                # releases for this key are already condemned, and
                # re-probing them would waste the TB probe budget.
                if torrentio_ok and not prowlarr_rescue:
                    results = _search.search_torrentio(
                        imdb,
                        media_type='series' if media_type == 'season'
                        else media_type,
                        season=season, episode=episode)
                else:
                    results = []
            except Exception:
                results = []
            # CAM/telesync/screener copies: this pass adds straight to a
            # debrid and the post-symlink disk rescan imports whatever lands,
            # so no arr quality profile ever filters them.
            results = self._drop_prerelease(results, media_title)
            # Blocklisted hashes were rejected for a reason (bad release,
            # prior filter block, ...) — never re-add them via this pass.
            if results and _is_blocked is not None:
                try:
                    results = [r for r in results
                               if not _is_blocked(r.get('info_hash', ''))]
                except Exception:
                    logger.warning("[library] Wanted recovery blocklist "
                                   "filter failed — using unfiltered results")
            # ...and so are releases that already delivered the wrong content
            # for this target — before the Prowlarr-fallback decision, which
            # reads an empty list as "Torrentio had nothing".
            if results:
                results = [r for r in results
                           if not is_wanted_wrong(key, r.get('info_hash'))]
            # Torrentio stream lists are imdb-keyed but polluted with
            # mislabeled uploads; without this check a 2160p "Fight Club"
            # junk entry outranks the real 1080p release and gets added
            # in the wrong title's slot.
            if results:
                if not media_title:
                    logger.warning(
                        f"[library] Wanted recovery: no title on ghost "
                        f"{key} — skipping title-match filter")
                else:
                    try:
                        alt_years = ((item.get('_secondary_year'),)
                                     if media_type == 'movie' else ())
                        arr_tmdb_id = item.get('_arr_tmdb_id') or item.get('_sonarr_tmdb_id')
                        kept = [r for r in results
                                if _release_matches_title(
                                    r.get('title') or '', media_title,
                                    media_year=item.get('year'),
                                    alt_years=alt_years,
                                    movie=media_type == 'movie',
                                    tmdb_id=arr_tmdb_id)]
                        dropped = len(results) - len(kept)
                        if dropped:
                            logger.info(
                                f"[library] Wanted recovery dropped {dropped}"
                                f"/{len(results)} title-mismatched result(s) "
                                f"for '{media_title}'")
                        results = kept
                    except Exception:
                        logger.warning(
                            "[library] Wanted recovery title-match filter "
                            "failed — using unfiltered results")
            # A movie target is one film: a trilogy / "Pack" / "2in1" /
            # "Series 1-4" release is never linked to it.
            if media_type == 'movie' and results:
                results = self._drop_movie_packs(results, media_title)
            # Season targets: keep only releases that actually cover the
            # target — a pack marking this season (or a range spanning it)
            # or an exact-episode release for the first missing episode.
            # Everything else (wrong season, wrong episode, no TV marker)
            # is junk from Torrentio's imdb-keyed result list.
            season_cls = {}
            if media_type == 'season' and results:
                kept = []
                for r in results:
                    ih = r.get('info_hash') or ''
                    cls = _release_covers_season(
                        r.get('title') or '', season, episode)
                    if ih and cls:
                        season_cls[ih] = cls
                        kept.append(r)
                if len(kept) < len(results):
                    logger.debug(
                        f"[library] Wanted season recovery dropped "
                        f"{len(results) - len(kept)}/{len(results)} "
                        f"non-covering result(s) for '{media_title}' "
                        f"S{season:02d}")
                results = kept

            # Before the fallback decision: Torrentio results the profile
            # rules out are as good as none.
            allowed = self._profile_resolutions(media_type, item, profile_cache)
            if allowed is self._PROFILE_UNREADABLE:
                logger.info(f"[library] Wanted recovery skipping '{media_title}' this "
                            f"pass: its quality profile couldn't be read")
                continue
            results = self._drop_outside_profile(results, allowed, media_title)
            # ...and so are dubs into a language nobody asked for
            want_lang = self._profile_language(media_type, item, profile_cache)
            if want_lang is self._PROFILE_UNREADABLE:
                logger.info(f"[library] Wanted recovery skipping '{media_title}' this "
                            f"pass: its profile's language couldn't be read")
                continue
            original = item.get('_original_language')
            results = self._drop_wrong_language(results, want_lang, original, media_title)

            # ---- Prowlarr fallback (acquisition breadth) -------------
            # Fires only when Torrentio produced nothing usable, or when
            # prior passes recorded give-up strikes for this key (its
            # Torrentio top releases are known-doomed on both providers).
            # Healthy Torrentio candidates keep indexer fan-out at zero.
            # Candidates come back title-verified and (for TV) episode/
            # season-targeted, so the downstream ranking → cache gate →
            # add → memo machinery runs on them unchanged.
            if not results or wb_strikes > 0:
                if prowlarr_rescue:
                    # the one shot is spent here, not by a pass that skipped
                    # the title before asking (an arr that didn't answer)
                    _ledger.bump(f'prowlarrtried:{key}')
                try:
                    fallback = self._prowlarr_fallback_candidates(
                        media_title, item.get('year'), media_type,
                        season, episode,
                        alt_years=((item.get('_secondary_year'),)
                                   if media_type == 'movie' else ()),
                        exclude_hashes={r['info_hash'] for r in results},
                        season_cls=season_cls,
                        is_blocked=_is_blocked,
                        tmdb_id=item.get('_arr_tmdb_id') or item.get('_sonarr_tmdb_id'))
                    if media_type == 'movie':
                        fallback = self._drop_movie_packs(fallback, media_title,
                                                          source='Prowlarr ')
                    results.extend(self._drop_wrong_language(
                        self._drop_outside_profile(
                            self._drop_prerelease(fallback, media_title, source='Prowlarr '),
                            allowed, media_title, source='Prowlarr '),
                        want_lang, original, media_title, source='Prowlarr '))
                except Exception:
                    logger.warning(
                        "[library] Prowlarr fallback failed — continuing "
                        "with Torrentio results", exc_info=True)

            # A release that already delivered the wrong content for this
            # target (a trilogy for one film) is never added for it again —
            # Prowlarr's candidates too.
            if results:
                results = [r for r in results
                           if not is_wanted_wrong(key, r.get('info_hash'))]

            if not results:
                self._memo_wanted(self._wanted_no_results, key)
                continue

            # Rank by quality score then seeds; cap the TB cache fan-out.
            results.sort(
                key=lambda r: ((r.get('quality') or {}).get('score', 0),
                               r.get('seeds', 0)),
                reverse=True,
            )
            if media_type == 'season':
                # Stable re-sort: packs before single-episode releases (one
                # pack add covers the whole season's gaps); the quality
                # order above is preserved within each class.
                results.sort(
                    key=lambda r: season_cls.get(
                        r.get('info_hash') or '') != 'pack')

            ep_str = (f"S{season:02d}E{episode:02d}"
                      if media_type in ('series', 'season') else None)
            if ep_str:
                # Already in the account, holding another episode under this
                # number: adding it again brings nothing.
                results = [r for r in results
                           if not _is_set_aside(r.get('title'), season, episode)]
                if not results:
                    self._memo_wanted(self._wanted_no_results, key)
                    continue

            # ---- TB leg first: cache probe + add ---------------------
            # TB gets first claim: ~93-97% of the live Wanted backlog is
            # TB-cached vs a measured ~8% RD probe hit rate, so the RD leg
            # is demoted to a fallback that only fires on titles TB does
            # NOT have cached (or whose cache state it can't answer for
            # this pass).
            tb_uncached = False  # TB probe ran cleanly and found nothing
            if tb_try:
                probe = results[:self._WANTED_TB_MAX_PROBES]
                hashes = [r['info_hash'] for r in probe]
                tb_probe_ok = True
                probe_stats = {}
                try:
                    cmap = _search.check_debrid_cache(
                        hashes, service='torbox', api_key=tb_key,
                        _stats=probe_stats)
                except Exception:
                    cmap = {}
                    tb_probe_ok = False
                if probe_stats.get('tb_not_probed'):
                    # The TB throttle/breaker declined to ask — all-None
                    # here is "never probed", NOT "confirmed uncached".
                    # Without this, a throttled pass mints false give-up
                    # strikes on evidence that was never collected.
                    tb_probe_ok = False
                cached_all = [r for r in probe if cmap.get(r['info_hash'])]
                if cached_all:
                    # A release whose only copy in the account TorBox expired
                    # (or reported missing) can't be re-added as a duplicate
                    # and never reaches the library: try the next cached one.
                    for cached in cached_all:
                        # season_cls is empty for non-season targets, so this
                        # collapses to ep_str everywhere else.
                        add_ep = (f"S{season:02d}"
                                  if season_cls.get(cached['info_hash']) == 'pack'
                                  else ep_str)
                        try:
                            result = _search.add_to_debrid(
                                cached['info_hash'],
                                title=cached.get('title') or media_title or '',
                                media_title=media_title,
                                episode=add_ep,
                                service='torbox',
                                api_key=tb_key,
                                cause='wanted_tb_recovered',
                                source='library',
                                expect=_wanted_expect(media_type, season, episode,
                                                      season_cls.get(cached['info_hash']),
                                                      key=key),
                            )
                        except Exception as e:
                            logger.error(
                                f"[library] Wanted→TB recovery add failed for "
                                f"{media_title!r}: {type(e).__name__}")
                            result = {}
                        if not result.get('dead_copy'):
                            break
                        logger.info(
                            f"[library] Wanted→TB: {media_title!r} {add_ep} — "
                            f"{(cached.get('title') or '')[:80]!r} is only an "
                            f"expired copy in the TB account"
                            + ("" if cached is cached_all[-1]
                               else "; trying the next cached release"))
                    # Cool the title down regardless of outcome: a success
                    # is added (no need to re-add), a duplicate is already
                    # present, and a transient failure shouldn't be retried
                    # until the window elapses.
                    self._memo_wanted(self._wanted_tb_cooldown, key)
                    if result.get('success'):
                        tb_added += 1
                        self._wanted_tb_last_add = time.monotonic()
                    elif result.get('dead_copy'):
                        logger.warning(
                            f"[library] Wanted recovery target {media_title!r}"
                            f" {add_ep}: every TB-cached release is only an"
                            f" expired copy in the TB account — remove those"
                            f" torrents from TorBox to let it add a fresh one")
                    elif result.get('duplicate'):
                        # The account already holds a release covering this
                        # target, yet the target is still "wanted" — the
                        # content exists but never materialized into the
                        # library. Usually a layout-parsing gap (e.g. a
                        # season-subdir naming the collector doesn't
                        # recognize), not a supply problem: surface it
                        # instead of silently re-cooling forever.
                        logger.warning(
                            f"[library] Wanted recovery target {media_title!r}"
                            f" {add_ep} is covered by a release already in the"
                            f" TB account ({(cached.get('title') or '')[:80]!r})"
                            f" but its files never reached the library —"
                            f" likely an unparsed folder layout")
                    elif result.get('transient'):
                        # TorBox never answered (timeout / network / 5xx /
                        # 429): no proof it's enforcing the cooldown flag,
                        # so no /user/me re-probe — but still pause the leg
                        # for this pass: tb_budget only counts successes,
                        # and carrying on would send a burst of creates at
                        # a struggling TorBox (a timed-out one may land).
                        logger.info(
                            f"[library] Wanted→TB add for {media_title!r} got "
                            f"no answer from TorBox; pausing the TB leg for "
                            f"this pass")
                        tb_ok = False
                    else:
                        # Enforcement check: a rejected add WHILE the account
                        # cooldown flag is set means TB is actually rejecting
                        # creates (HTTP 400 DOWNLOAD_SERVER_ERROR surfaces as
                        # a generic failure here) — stop burning the remaining
                        # TB budget this pass.  A failure with no cooldown
                        # flag is a transient error; keep going.
                        try:
                            from utils.blackhole import _check_torbox_cooldown
                            # force_refresh: the advisory pre-check may have
                            # cached 0 seconds ago; a cooldown armed by THIS
                            # add's rejection would be masked by that cache,
                            # so re-query /user/me.
                            tb_cooldown = _check_torbox_cooldown(
                                tb_key, force_refresh=True)
                        except Exception:
                            # Can't distinguish enforcement from a transient
                            # add failure — keep the leg alive (blast radius
                            # is the small remaining per-scan budget) but
                            # leave a trace for the operator.
                            logger.warning(
                                "[library] Wanted→TB leg: cooldown re-probe "
                                "failed after an add failure — cannot "
                                "confirm enforcement, leg stays active")
                            tb_cooldown = 0
                        if tb_cooldown > 0:
                            logger.info(
                                f"[library] Wanted→TB leg backing off — add "
                                f"failed with account cooldown active "
                                f"({int(tb_cooldown)}s); enforcement "
                                f"confirmed")
                            tb_ok = False
                    # TB-cached: the RD leg never fires on this title — even
                    # after a transient add failure the cached TB copy is the
                    # cheaper retry once the cooldown memo expires.
                    continue
                tb_uncached = tb_probe_ok

            # ---- RD leg: fallback for TB-uncached titles --------------
            # The probe needs a full poll window of headroom left in the
            # pass budget — starting with a clamped-short window would
            # misclassify cached titles as 7-day misses.  Checked HERE (not
            # at loop top) because the TB leg just consumed some of it.
            if rd_try and (deadline - time.monotonic()
                           < self._WANTED_RD_READY_TIMEOUT):
                rd_try = False
            rd_outcome = None
            if rd_try:
                top_hash = (results[0].get('info_hash') or '').lower()
                if top_hash and _ledger.get(f'rdblock:{top_hash}') > 0:
                    # RD's keyword filter already rejected this exact hash on
                    # a previous pass — the verdict is deterministic and
                    # persisted, so treat it as a confirmed filter block
                    # WITHOUT re-adding (the in-memory miss memo dies on
                    # restart, which was re-adding known-blocked hashes 6-7
                    # times per title across deploys).  Costs no API call and
                    # no budget; still pairs with the TB probe above so the
                    # ``wantedblock:`` give-up strike keeps accruing.
                    logger.debug(f"[library] Wanted→RD probe skipped for "
                                 f"{media_title!r} — hash {top_hash[:8]}… has "
                                 f"a persisted filter-block verdict")
                    rd_outcome = 'filter_blocked'
                else:
                    rd_outcome = self._wanted_rd_probe_add(
                        rd_client, rd_key, results[0],
                        media_title, ep_str, key,
                        expect=_wanted_expect(
                            media_type, season, episode,
                            season_cls.get(results[0].get('info_hash') or ''),
                            key=key))
                    if rd_outcome != 'skipped':
                        # Only real add attempts count against the budget —
                        # local skips (dedup hit, listing unavailable) cost
                        # no RD API adds.
                        rd_attempts += 1
                if rd_outcome == 'recovered':
                    rd_added += 1
                    self._memo_wanted(self._wanted_tb_cooldown, key)
                    continue

            # ---- combine the legs' verdicts ---------------------------
            if not tb_try:
                # The TB leg couldn't run this pass (disabled / budget spent
                # / per-title cooldown): the "uncached" half of the give-up
                # signature can't be confirmed, so don't accrue a strike.
                # Fall back to the 7-day RD-miss memo so a blocked release
                # isn't re-probed against RD every scan while TB is
                # unavailable.
                if rd_outcome == 'filter_blocked':
                    self._memo_wanted(self._wanted_rd_miss, key)
                continue
            if rd_outcome == 'filter_blocked' and imdb and tb_uncached:
                # Both providers confirmed failing THIS pass — accrue a
                # terminal give-up strike.  Deliberately DON'T cool the
                # title down: leaving both memos clear lets each leg
                # re-confirm on the next scan so the strike count can
                # climb to WANTED_FILTER_GIVEUP_STRIKES (a few passes),
                # after which the top-of-loop guard skips it for good.
                self._record_wanted_filter_giveup(
                    key, imdb, media_title, ep_str,
                    tmdb_id=(item.get('tmdb_id')
                             or item.get('_radarr_tmdb_id')
                             or item.get('_sonarr_tmdb_id')),
                    media_type=media_type)
            elif rd_outcome == 'filter_blocked' and imdb:
                # TB probe errored — can't confirm uncached, so no strike;
                # cool down + memo RD-miss to avoid re-probing the blocked
                # release every scan while TB's cache state is unknown.
                self._memo_wanted(self._wanted_tb_cooldown, key)
                self._memo_wanted(self._wanted_rd_miss, key)
            else:
                # Plain TB miss (RD didn't filter-block) — cool down so we
                # don't re-walk it before the window elapses.
                self._memo_wanted(self._wanted_tb_cooldown, key)

        if rd_added or tb_added:
            logger.info(f"[library] Wanted recovery added {rd_added} release(s) "
                        f"to RealDebrid and {tb_added} to TorBox")
        # Persist the memo state so a restart resumes the drain where it
        # left off instead of re-probing the whole backlog.
        self._persist_wanted_memos()

    def _prowlarr_fallback_candidates(self, media_title, media_year,
                                      media_type, season, episode,
                                      exclude_hashes=None, season_cls=None,
                                      is_blocked=None, alt_years=(), tmdb_id=None):
        """Fetch and gate Prowlarr candidates for one wanted-recovery target.

        Prowlarr's aggregated search is text-keyed (not imdb-keyed), so
        every result MUST pass ``_release_matches_title`` before it may
        enter the recovery pipeline — mislabeled uploads are even likelier
        here than in Torrentio's lists.  TV targets are additionally gated
        by ``_release_covers_season``: season targets keep packs and the
        exact first-missing episode (classifying each hash into
        *season_cls* so pack-vs-episode add metadata stays correct), while
        single-episode targets keep exact-episode releases only — a pack
        add there would carry SxxEyy metadata for a whole-season torrent.

        Returns a (possibly empty) list shaped like ``search_torrentio``
        output, deduped against *exclude_hashes*.  Never raises.
        """
        if not media_title:
            return []
        from utils.prowlarr import is_prowlarr_configured, search_prowlarr
        if not is_prowlarr_configured():
            return []
        try:
            # Single-episode targets scope the query with the SxxEyy tag;
            # season targets keep the plain title (packs don't carry
            # episode tags) and rely on the coverage filter below.
            found = search_prowlarr(
                media_title, year=media_year,
                media_type='movie' if media_type == 'movie' else 'series',
                season=season if media_type == 'series' else None,
                episode=episode if media_type == 'series' else None)
        except Exception:
            logger.warning("[library] Prowlarr fallback search failed for "
                           f"{media_title!r}", exc_info=True)
            return []

        exclude = set(exclude_hashes or ())
        kept = []
        for r in found:
            ih = r.get('info_hash') or ''
            if not ih or ih in exclude:
                continue
            if is_blocked is not None:
                try:
                    if is_blocked(ih):
                        continue
                except Exception:
                    pass
            release = r.get('title') or ''
            try:
                if not _release_matches_title(release, media_title,
                                              media_year=media_year,
                                              alt_years=alt_years,
                                              movie=media_type == 'movie',
                                              tmdb_id=tmdb_id):
                    continue
            except Exception:
                continue
            if media_type in ('series', 'season'):
                cls = _release_covers_season(release, season, episode)
                if media_type == 'season':
                    if not cls:
                        continue
                    if season_cls is not None:
                        season_cls[ih] = cls
                elif cls != 'episode':
                    continue
            exclude.add(ih)
            kept.append(r)
        if kept:
            logger.info(f"[library] Prowlarr fallback contributed "
                        f"{len(kept)}/{len(found)} candidate(s) for "
                        f"{media_title!r}")
        return kept

    def _record_wanted_filter_giveup(self, key, imdb, media_title, ep_str,
                                     tmdb_id=None, media_type=None):
        """Bump the persistent both-providers give-up strike for a Wanted
        ghost, logging the terminal event exactly once when the count first
        reaches ``WANTED_FILTER_GIVEUP_STRIKES`` (after which the loop's top
        guard skips the probe, so no further strikes accrue).

        ``key`` is the per-probe key (imdb for movies, ``imdb:season:episode``
        for shows) so a series accrues strikes per-episode and one blocked
        episode never terminates the whole show.

        ``tmdb_id``/``media_type`` feed the opt-in Seerr writeback: a
        terminal MOVIE give-up declines the matching request. TV give-ups
        are per-episode and never decline a whole request."""
        from utils import attempt_ledger as _ledger
        try:
            last = _ledger.last_seen_epoch(f'wantedblock:{key}')
            if last is not None and time.time() - last < WANTED_GIVEUP_STRIKE_SPACING_S:
                return
            strikes = _ledger.bump(f'wantedblock:{key}')
        except Exception:
            return
        if strikes != WANTED_FILTER_GIVEUP_STRIKES:
            # Below threshold: still accruing.  Once it equals the threshold
            # the top-of-loop guard skips the probe on every later pass, so the
            # count freezes here and this event fires exactly once — until the
            # prune sweep expires the key, after which it re-climbs from 1 and
            # re-crosses at ``==`` again (never ``>``).
            return
        logger.info(f"[library] Wanted recovery gave up on {media_title!r} "
                    f"({imdb}) — filter-blocked on RD and uncached on TorBox "
                    f"across {strikes} passes")
        try:
            from utils import history as _hist
            _hist.log_event(
                'debrid_add_failed', media_title or imdb,
                episode=ep_str,
                detail='Recovery gave up — filter-blocked on RealDebrid and '
                       'uncached on TorBox',
                source='library',
                media_title=media_title,
                meta={'cause': _hist.CAUSE_WANTED_FILTER_GIVEUP,
                      'imdb_id': imdb,
                      'strikes': strikes},
            )
        except Exception:
            pass
        try:
            from utils.notifications import notify
            label = media_title or imdb
            if ep_str:
                label = f'{label} {ep_str}'
            notify('retry_giveup', f'Gave Up: {label}',
                   f'Filter-blocked on RealDebrid and uncached on TorBox '
                   f'across {strikes} passes. Retry from the Stuck tab on '
                   f'the Activity page.',
                   level='warning')
        except Exception:
            pass
        # Opt-in Seerr writeback: decline the matching movie request so the
        # requester sees "not coming" instead of eternal processing.
        # Idempotent against ledger-prune re-fires (a declined request is
        # no longer in the approved list, so the lookup just misses).
        if media_type == 'movie' and tmdb_id:
            try:
                from utils import seerr_writeback
                if (seerr_writeback.writeback_enabled()
                        and seerr_writeback.is_seerr_configured()):
                    seerr_writeback.decline_movie_giveup(tmdb_id, media_title or imdb)
            except Exception as e:
                logger.warning(f"[library] Seerr give-up decline failed: {type(e).__name__}")

    def _wanted_rd_probe_add(self, rd_client, rd_key, release,
                             media_title, ep_str, key, expect=None):
        """RD leg of the Wanted recovery pass — the add IS the cache probe.

        Adds ``release`` to RD and polls briefly for ``downloaded``
        (instantly ready = cached).  On a hit the torrent is kept, verified
        against the May-2026 keyword filter via ``probe_file``, and a
        ``wanted_rd_recovered`` history event is logged.  On a genuine cache
        miss the probe add is deleted (by ``attempt_add_rescue``), the title
        is memoized in ``_wanted_rd_miss``, and a ``wanted_rd_uncached``
        event records the measurement.

        Returns a state string — the caller uses it for flow, budget
        accounting, and terminal give-up strike counting:

        * ``'recovered'`` — kept, filter-clean recovery; skip the TB leg.
        * ``'filter_blocked'`` — RD's keyword filter rejected this release
          (add-time 403/451, or an instant-ready add whose file 451s).
          Deterministic and permanent for this release, so — unlike a plain
          cache miss — it is NOT memoized here; the caller pairs it with the
          TB leg's result to bump the ``wantedblock:<imdb>`` give-up strike.
          Counts against the per-scan budget; falls through to the TB leg.
        * ``'attempted'`` — an RD add fired but didn't stick for a
          retry-worthy reason (genuine cache miss, add error, or — with
          *expect* — a delivery that isn't what it was for, which is
          blocklisted and removed when it is provably this probe's).
          Memoized in ``_wanted_rd_miss`` when it's a miss.  Counts against
          the budget; falls through to the TB leg.
        * ``'skipped'`` — no RD API add happened (no hash, dedup hit,
          account listing unavailable).  Free — doesn't burn budget.

        Never raises.
        """
        from utils import search as _search
        from utils.debrid_routing import attempt_add_rescue, make_preexisting_check
        from utils.debrid_client import RD_READY_STATES, RD_FAIL_STATES

        info_hash = (release.get('info_hash') or '').lower()
        title = release.get('title') or media_title or ''
        if not info_hash:
            return 'skipped'

        # Dedup against the RD account listing.  Two distinct outcomes:
        #
        # * Listing unavailable (API blip): bail without adding.  RD hands
        #   back the PRE-EXISTING torrent's id when the hash is already on
        #   the account, so an add we can't dedup risks polling a torrent
        #   we didn't create — and then deleting a user's in-flight
        #   download on "miss".  Transient, no memo.
        # * Hash already on the account (parked blocked entry, or content
        #   the mount has under a mismatched name): skip and memoize —
        #   re-adding won't change anything within the miss window.
        #
        # force_refresh bypasses the 30s dedup-cache TTL.  The staleness
        # window is CORRELATED, not random: the user manually adding a
        # popular release is exactly when the probe grabs the same hash —
        # a stale "not on account" answer here hands the probe the user's
        # own torrent id (RD hash-dedup) and the miss-cleanup delete
        # would destroy their in-flight download.
        try:
            existing = _search._existing_hashes('realdebrid', rd_key,
                                                force_refresh=True)
        except Exception:
            existing = None
        if existing is None:
            logger.info(f"[library] Wanted→RD probe skipped for "
                        f"{media_title!r} — RD account listing unavailable")
            return 'skipped'
        if info_hash in existing:
            logger.info(f"[library] Wanted→RD probe skipped for "
                        f"{media_title!r} — hash already on RD account")
            self._memo_wanted(self._wanted_rd_miss, key)
            return 'skipped'

        # Re-issue selectFiles (once) if the add's own selection fired
        # during magnet conversion and didn't stick — otherwise a cached
        # torrent can park in waiting_files_selection until the timeout.
        reselected = []

        def _status_fn(client, tid):
            st = (client.torrent_status(tid) or '').strip().lower()
            if st == 'waiting_files_selection' and not reselected:
                reselected.append(True)
                client.select_files(tid)
            return st

        # Last line of defense behind the force-refreshed dedup listing
        # above: the listing can still miss (RD truncates /torrents at
        # 2500 entries, dropping the OLDEST; or the user adds between
        # our listing and our add).  RD's addMagnet hash-dedup then
        # hands back the user's own torrent id, and every cleanup
        # delete on that id destroys THEIR torrent.  Anything whose
        # ``added`` timestamp predates the probe wasn't created by us.
        # Unknown (info fetch failed, timestamp missing/unparseable) →
        # treat as pre-existing: an orphaned probe entry beats
        # destroying user data.
        probe_start = time.time()
        # Narrowed to RD's field only: this leg always holds an RD client
        # (``created_at`` is TB's field, never present here).  The factory
        # default checks both — don't rely on it in case a future third
        # field would change precedence.
        _preexisting = make_preexisting_check(
            probe_start, grace=self._WANTED_RD_PREEXISTING_GRACE,
            timestamp_fields=('added',))

        core = attempt_add_rescue(
            info_hash, 'torbox',
            alt_debrid='realdebrid',
            # RD's cache endpoint is dead — bypass the probe; the add
            # itself (instant-ready or not) is the cache check.
            cache_probe=lambda *_: True,
            alt_client=rd_client,
            status_fn=_status_fn,
            ready_states=RD_READY_STATES,
            fail_states=RD_FAIL_STATES,
            ready_timeout=self._WANTED_RD_READY_TIMEOUT,
            poll_interval=self._WANTED_RD_POLL_INTERVAL,
            preexisting_check=_preexisting,
            logger_prefix='library.wanted_rd',
        )

        if not core.get('rescued'):
            reason = core.get('reason', 'error')
            if reason in ('never_ready', 'failed_state'):
                # Genuine cache miss — memoize + log the measurement.
                self._memo_wanted(self._wanted_rd_miss, key)
                self._log_wanted_rd_miss(
                    title, media_title, ep_str, info_hash,
                    reason=core.get('state') or reason)
            elif core.get('http_status') in (403, 451):
                # RD's keyword filter rejected at addMagnet time (HTTP
                # 451/403) — deterministic and permanent for this release.
                # Report it as a filter block (not a plain miss) so the
                # caller can pair it with the TB leg and bump the terminal
                # give-up strike; the 7-day _wanted_rd_miss memo is wrong
                # here (re-probing a filter-blocked release never changes).
                self._log_wanted_rd_miss(
                    title, media_title, ep_str, info_hash,
                    reason='infringing_add')
                self._persist_rd_filter_block(info_hash)
                return 'filter_blocked'
            # Other add_error/add_failed are transient RD-side failures —
            # no memo, the title gets another shot on a later scan.
            return 'attempted'

        tid = core.get('alt_torrent_id', '')

        # Add-time filter-block check: RD accepts and instantly "readies"
        # filter-gated content, then 451s the actual file.  Catch it now so
        # a blocked add is never counted as a recovery (and the TB leg gets
        # its chance immediately instead of after the next health sweep).
        try:
            probe = rd_client.probe_file(tid)
        except Exception:
            probe = {'status': 'unknown'}
        if probe.get('status') == 'blocked':
            # Same pre-existing guard as the miss-cleanup deletes: if
            # RD's hash-dedup handed us the user's own (blocked) torrent,
            # leave it in place — the filter verdict still stands.
            try:
                skip_delete = _preexisting(rd_client, tid)
            except Exception:
                skip_delete = True
            if skip_delete:
                logger.warning(
                    f"[library] Wanted→RD probe: torrent {tid} predates "
                    f"this probe (RD hash-dedup) — leaving the blocked "
                    f"entry in place"
                )
            else:
                try:
                    rd_client.delete_torrent(tid)
                except Exception:
                    pass
            # Same permanent-filter class as the add-time 403/451 branch —
            # report as a filter block (no _wanted_rd_miss memo) so the
            # caller can accrue the terminal give-up strike.
            probe_reason = probe.get('reason', 'blocked')
            self._log_wanted_rd_miss(
                title, media_title, ep_str, info_hash,
                reason=probe_reason)
            # Only persist a restart-surviving verdict for a genuine keyword
            # filter block (``infringing_file``).  ``probe_file`` also returns
            # status='blocked' for a bare HTTP 404 (``not_found`` — the file
            # is transiently unresolvable, e.g. RD hoster indexing lag on a
            # just-added torrent); persisting THAT would lock a possibly-cached
            # hash out of the RD leg for 30 idle days on a transient error.
            if probe_reason == 'infringing_file':
                self._persist_rd_filter_block(info_hash)
            return 'filter_blocked'
        # 'unknown' (network blip, 5xx) → keep the torrent; the health
        # sweep re-probes it on its own cycle.

        # What arrived must be what it was added for: a three-film pack for
        # one film is never linked, and would sit in the account for good.
        if expect:
            from utils.blackhole import files_with_sizes, wrong_content
            try:
                rd_info = rd_client.torrent_info(tid) or {}
            except Exception:
                rd_info = {}
            try:
                why = wrong_content(files_with_sizes(rd_info, 'realdebrid'), expect)
            except Exception:
                why = None
            if why:
                self._reject_wanted_wrong_content(
                    rd_client, tid, info_hash, title, media_title, ep_str, why,
                    _preexisting, key)
                return 'attempted'

        try:
            _search.remember_added_hash('realdebrid', info_hash)
        except Exception:
            pass
        try:
            from utils import history as _hist
            _hist.log_event(
                'debrid_add', title,
                episode=ep_str,
                detail='Recovered Wanted — instantly ready on realdebrid',
                source='library',
                media_title=media_title,
                meta={'cause': _hist.CAUSE_WANTED_RD_RECOVERED,
                      'info_hash': info_hash,
                      'service': 'realdebrid',
                      'torrent_id': tid},
            )
        except Exception:
            pass
        logger.info(f"[library] Wanted→RD recovery: {media_title!r} "
                    f"instantly ready on RealDebrid ({info_hash[:8]}…)")
        return 'recovered'

    @staticmethod
    def _reject_wanted_wrong_content(rd_client, tid, info_hash, title, media_title,
                                     ep_str, why, preexisting, target_key):
        """The RD leg's twin of ``BlackholeWatcher._reject_no_media(why=...)``:
        remember the hash as wrong for this Wanted target (never the global
        blocklist — it is only wrong for *target_key*), delete the torrent
        only when it is provably this probe's (*preexisting* says no), and
        record it.  Never raises."""
        reason = f'not what was wanted: {why}'
        marked = mark_wanted_wrong(target_key, info_hash)
        try:
            ours = not preexisting(rd_client, tid)
        except Exception:
            ours = False
        deleted = False
        if ours:
            try:
                deleted = bool(rd_client.delete_torrent(tid))
            except Exception:
                deleted = False
        fate = ('removed from Real-Debrid' if deleted
                else "couldn't be removed from Real-Debrid — delete it there by hand" if ours
                else 'kept on Real-Debrid (it may have been in the account before this add)')
        done = (f"won't be added for {media_title} again and " if marked else '') + fate
        logger.warning(f"[library] Wanted→RD: {title!r} for {media_title!r} is not what it "
                       f"was added for ({why}) — {done}")
        try:
            from utils.metrics import metrics
            metrics.inc('wanted_wrong_content_rejected')
        except Exception:
            pass
        try:
            from utils.notifications import notify
            notify('download_error', 'Wanted recovery: Wrong Content',
                   f'{title} is not what it was added for ({why}). '
                   f'{done[0].upper() + done[1:]}.', level='warning')
        except Exception:
            pass
        try:
            from utils import history as _hist
            _hist.log_event(
                'failed', title, episode=ep_str, source='library',
                detail=f'Rejected: {reason}', media_title=media_title,
                meta={'cause': _hist.CAUSE_WANTED_WRONG_CONTENT, 'reason': why,
                      'provider': 'realdebrid', 'torrent_id': tid,
                      'info_hash': info_hash})
        except Exception:
            pass

    @staticmethod
    def _persist_rd_filter_block(info_hash):
        """Persist RD's keyword-filter verdict for *info_hash*.

        The verdict is deterministic per hash (RD 451s the same release
        forever), but the in-memory ``_wanted_rd_miss`` memo dies on
        restart — observed live as 6-7 redundant probe adds of the same
        blocked hash per title across a multi-deploy weekend.  The
        ``rdblock:`` ledger key survives restarts; the recovery loop reads
        it to treat the hash as filter-blocked without re-adding.  Cleared
        by the ledger's idle-decay prune, which doubles as the safety
        valve in case RD ever unblocks a hash."""
        try:
            from utils import attempt_ledger as _ledger
            _ledger.bump(f'rdblock:{(info_hash or "").lower()}')
        except Exception:
            pass

    def _log_wanted_rd_miss(self, title, media_title, ep_str, info_hash,
                            reason):
        try:
            from utils import history as _hist
            _hist.log_event(
                'debrid_add_failed', title,
                episode=ep_str,
                detail=f'Wanted recovery probe — {reason}',
                source='library',
                media_title=media_title,
                meta={'cause': _hist.CAUSE_WANTED_RD_UNCACHED,
                      'info_hash': info_hash,
                      'service': 'realdebrid',
                      'reason': reason},
            )
        except Exception:
            pass

    def _memo_wanted(self, memo, key):
        """Stamp ``memo[key] = now`` under the memo lock (writer side)."""
        with self._wanted_memo_lock:
            memo[key] = time.monotonic()

    def wanted_recovery_snapshot(self):
        """Point-in-time copy of the Wanted-recovery memos for cross-thread
        readers (the /api/stuck collector).

        Keys are ``imdb`` (movies) or ``imdb:season:episode`` (shows).
        Values are converted from monotonic stamps to age-in-seconds so
        callers never have to compare against this process's monotonic
        clock themselves.
        """
        now = time.monotonic()
        with self._wanted_memo_lock:
            return {
                'no_results': {k: now - t for k, t in self._wanted_no_results.items()},
                'rd_miss': {k: now - t for k, t in self._wanted_rd_miss.items()},
                'tb_cooldown': {k: now - t for k, t in self._wanted_tb_cooldown.items()},
            }

    def clear_wanted_memos(self, imdb_id):
        """Drop every recovery memo for ``imdb_id`` (movie key or any
        ``imdb:s:e`` episode key) so the next scan's recovery pass retries
        the title immediately.  Returns the number of keys removed."""
        if not imdb_id:
            return 0
        prefix = f"{imdb_id}:"
        removed = 0
        with self._wanted_memo_lock:
            for d in (self._wanted_no_results, self._wanted_rd_miss,
                      self._wanted_tb_cooldown):
                for k in [k for k in d if k == imdb_id or k.startswith(prefix)]:
                    del d[k]
                    removed += 1
        if removed:
            # Rewrite the snapshot so a restart can't resurrect a memo the
            # operator just cleared via the Stuck-tab Retry action.
            self._persist_wanted_memos()
        return removed

    def reload_wanted_memos(self):
        """Merge the on-disk memo snapshot into the live dicts (used by
        backup restore).  ``_load_wanted_memos`` is additive and
        TTL-aware, so calling it on a running scanner is safe."""
        self._load_wanted_memos()

    @staticmethod
    def _wanted_memos_file():
        return os.path.join(
            os.environ.get('CONFIG_DIR', '/config'), 'wanted_memos.json')

    def _persist_wanted_memos(self):
        """Snapshot the three Wanted-recovery memo dicts to disk.

        One atomic write per recovery pass (plus one per operator Retry).
        Ages are stored in seconds (monotonic stamps are meaningless across
        restarts) together with a wall-clock ``saved_at`` so the loader can
        account for the downtime between save and reload.  Best-effort: a
        read-only or full ``/config`` must never break a scan.
        """
        payload = {
            'version': 1,
            'saved_at': time.time(),
            'memos': self.wanted_recovery_snapshot(),
        }
        try:
            import json as _json
            from utils.file_utils import atomic_write
            with atomic_write(self._wanted_memos_file()) as fh:
                _json.dump(payload, fh, separators=(',', ':'))
        except (OSError, ValueError, TypeError) as e:
            logger.debug(f"[library] Could not persist wanted memos: {e}")

    def _load_wanted_memos(self):
        """Rehydrate the memo dicts from the persisted snapshot (init-time).

        Each stored age is grown by the wall-clock downtime since
        ``saved_at``; entries already past their TTL are dropped rather than
        loaded.  Clock skew makes the ages approximate, which is fine — the
        memos are API-pressure hints, not correctness state (worst case a
        title is re-probed a little early or late).  Missing/corrupt file
        loads nothing.
        """
        import json as _json
        path = self._wanted_memos_file()
        try:
            with open(path, encoding='utf-8') as fh:
                payload = _json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        memos = payload.get('memos')
        saved_at = payload.get('saved_at')
        if not isinstance(memos, dict) or not isinstance(saved_at, (int, float)):
            return
        downtime = max(0.0, time.time() - saved_at)
        now = time.monotonic()
        ttls = {
            'no_results': self._WANTED_TB_RECOVERY_COOLDOWN,
            'rd_miss': self._WANTED_RD_MISS_TTL,
            'tb_cooldown': self._WANTED_TB_RECOVERY_COOLDOWN,
        }
        loaded = 0
        with self._wanted_memo_lock:
            for name, target in (('no_results', self._wanted_no_results),
                                 ('rd_miss', self._wanted_rd_miss),
                                 ('tb_cooldown', self._wanted_tb_cooldown)):
                stored = memos.get(name)
                if not isinstance(stored, dict):
                    continue
                ttl = ttls[name]
                for key, age in stored.items():
                    if not isinstance(key, str) or not isinstance(age, (int, float)):
                        continue
                    current_age = age + downtime
                    if current_age < 0 or current_age >= ttl:
                        continue
                    target[key] = now - current_age
                    loaded += 1
        if loaded:
            logger.info(f"[library] Restored {loaded} Wanted-recovery memo(s) "
                        f"from {path}")

    def _clear_resolved_pending(self, shows, movies):
        """Clear pending entries that are resolved or stale.

        Resolved: direction is 'to-debrid' and source is now 'debrid'/'both',
        or direction is 'to-local' and source is now 'local'/'both'.

        Stale: episode no longer exists in any source (deleted or never
        existed). Note: episodes whose source is the opposite of the goal
        (e.g., 'to-debrid' but still 'local') are legitimately in-progress
        and must NOT be cleared.

        Runs unconditionally on every scan.
        """
        from utils.library_prefs import get_all_pending, clear_pending
        from utils import attempt_ledger

        # Time-decay the give-up ledger once per scan: a title abandoned 30+
        # days ago gets a fresh budget if it ever flows back through a loop.
        attempt_ledger.prune(30 * 24 * 3600)

        pending = get_all_pending()
        if not pending:
            return

        # Build a source lookup: {norm_title: {(season, episode): source}}
        # Also register alias keys so pending entries stored under either
        # the debrid or local title can be resolved.
        source_map = {}
        # {norm_title: imdb_id} so resolution can also reset the imdb-keyed
        # tbalt: give-up counters (blackhole TB-alt recovery), not just fg:.
        imdb_map = {}

        def _reg_imdb(key, imdb):
            # Collision-safe registration: reboot-family siblings share the
            # bare norm but have distinct IMDb IDs — guessing would reset the
            # WRONG sibling's tbalt: strikes. On conflict, mark the key
            # ambiguous (None) so resolution skips the reset entirely.
            if key in imdb_map:
                if imdb_map[key] != imdb:
                    imdb_map[key] = None
            else:
                imdb_map[key] = imdb

        for show in shows:
            norm = _show_norm(show)
            ep_sources = {}
            for sd in show.get('season_data', []):
                for ep in sd.get('episodes', []):
                    ep_sources[(sd['number'], ep['number'])] = ep.get('source', '')
            # Merge (never overwrite): an ambiguous reboot-family item's
            # _show_norm IS the bare norm, so plain assignment would clobber
            # the bare-key dict an attributed sibling already registered
            # below — losing its episodes and leaving pending rows uncleared.
            merged_sources = source_map.setdefault(norm, {})
            merged_sources.update(ep_sources)
            show_imdb = show.get('imdb_id')
            if show_imdb:
                _reg_imdb(norm, show_imdb)
            # Reboot-family items carry a year-qualified norm, but pending
            # entries are keyed by the bare title norm — register it too,
            # merging siblings (matches pre-collision aggregated semantics).
            bare = _normalize_title(show.get('title') or '')
            if bare != norm:
                source_map.setdefault(bare, {}).update(ep_sources)
                if show_imdb:
                    _reg_imdb(bare, show_imdb)
            for alias in self._alias_norms.get(norm, ()):
                if alias not in source_map:
                    source_map[alias] = merged_sources
                if show_imdb:
                    _reg_imdb(alias, show_imdb)

        for movie in movies:
            norm = _normalize_title(movie['title'])
            movie_sources = {(0, 0): movie.get('source', '')}
            source_map[norm] = movie_sources
            movie_imdb = movie.get('imdb_id')
            if movie_imdb:
                _reg_imdb(norm, movie_imdb)
            for alias in self._alias_norms.get(norm, ()):
                if alias not in source_map:
                    source_map[alias] = movie_sources
                if movie_imdb:
                    _reg_imdb(alias, movie_imdb)

        # Snapshot pending; clear_pending re-reads under lock so concurrent writes are safe
        for norm_title, entry in list(pending.items()):
            direction = entry.get('direction', '')
            episodes = entry.get('episodes', [])
            sources = source_map.get(norm_title, {})
            resolved = []
            # If the title itself isn't in the library at all, clear everything
            title_exists = norm_title in source_map
            for ep in episodes:
                key = (ep.get('season', 0), ep.get('episode', 0))
                # A reboot-family sibling's episode is judged against that
                # sibling alone, not the bare key's merge of both shows.  A
                # tag whose sibling is no longer in the library is stale —
                # the survivor's episodes can't speak for it.
                tag = ep.get('show')
                if tag and tag not in source_map:
                    resolved.append(ep)
                    continue
                src = (source_map[tag] if tag else sources).get(key, '')
                if direction == 'to-debrid' and src in ('debrid', 'both'):
                    resolved.append(ep)
                elif direction == 'debrid-unavailable' and src in ('debrid', 'both'):
                    resolved.append(ep)  # content appeared on debrid after all
                elif direction in ('to-local', 'to-local-fallback') and src in ('local', 'both'):
                    resolved.append(ep)
                elif direction == 'to-any' and src in ('debrid', 'local', 'both'):
                    resolved.append(ep)  # gap-fill: any source satisfies the user story
                elif not src and not title_exists:
                    # Title gone from library entirely — stale
                    resolved.append(ep)
            if resolved:
                logger.debug(f"[library] Clearing {len(resolved)} pending episode(s) for "
                             f"{norm_title!r} (direction={direction!r})")
                clear_pending(norm_title, resolved)
                # Content landed on debrid — drop the force-grab give-up counter
                # so a future re-acquisition gets a fresh attempt budget. Reset
                # both key forms (movie `fg:{norm}` and per-season `fg:{norm}:sN`);
                # a missing key is a safe no-op. Same for the imdb-keyed
                # `tbalt:` give-up counters (blackhole TB-alt recovery) —
                # blackhole keys movies as `sNone` (parse_release_name returns
                # season=None for movies), so season-0 resolutions clear that
                # form too.  Episode grabs key per episode set (`s2e5`,
                # `s2e5e6` — blackhole `_scope_tag`); clear any whose set
                # includes a resolved episode.
                if direction in ('to-debrid', 'debrid-unavailable'):
                    attempt_ledger.reset(f"fg:{norm_title}")
                    imdb = imdb_map.get(norm_title)
                    ledger_keys = list(attempt_ledger.snapshot()) if imdb else []
                    for ep in resolved:
                        sn = ep.get('season', 0)
                        attempt_ledger.reset(f"fg:{norm_title}:s{sn}")
                        if imdb:
                            attempt_ledger.reset(f"tbalt:{imdb}:s{sn}")
                            if not sn:
                                attempt_ledger.reset(f"tbalt:{imdb}:sNone")
                            ep_prefix = f"tbalt:{imdb}:s{sn}e"
                            for k in ledger_keys:
                                if (k.startswith(ep_prefix)
                                        and str(ep.get('episode')) in k[len(ep_prefix):].split('e')):
                                    attempt_ledger.reset(k)

    def _escalate_stuck_pending(self):
        """Mark to-debrid entries as debrid-unavailable after threshold days.

        When debrid simply doesn't have the content, stop retrying and let
        the user decide to download locally.
        """
        from utils.library_prefs import get_all_pending, mark_debrid_unavailable

        pending = get_all_pending()
        if not pending:
            return

        now = datetime.now(timezone.utc)
        threshold_days = self._debrid_unavailable_days
        escalated = []

        for norm_title, entry in list(pending.items()):
            if entry.get('direction') != 'to-debrid':
                continue
            created = entry.get('created')
            if not created:
                continue
            try:
                created_dt = datetime.fromisoformat(created)
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=timezone.utc)
                age_days = (now - created_dt).days
                if age_days >= threshold_days:
                    mark_debrid_unavailable(norm_title)
                    escalated.append(norm_title)
                    logger.info(
                        f"[library] Marked {norm_title!r} as debrid-unavailable "
                        f"after {age_days} days"
                    )
            except (ValueError, TypeError):
                pass

        if escalated:
            if _history:
                from utils import retry_counter as _rc
                for t in escalated:
                    # Pick up the retry-cycle count from whichever arr has
                    # been searching for this title.  We don't know the id
                    # here, but the counter is keyed by (service, id);
                    # record the threshold itself as the meaningful datum.
                    meta = {'cause': 'debrid_unavailable_marked',
                            'age_days': threshold_days}
                    _history.log_event('debrid_unavailable', t, source='library',
                                       detail=f'Marked debrid-unavailable after {threshold_days}+ days',
                                       meta=meta)
            try:
                from utils.notifications import notify
                summary = ', '.join(escalated[:5])
                if len(escalated) > 5:
                    summary += f', +{len(escalated) - 5} more'
                notify('debrid_unavailable',
                       f'Debrid Unavailable ({len(escalated)})',
                       f'Content not found on debrid after {threshold_days} days — retries '
                       f'continue in arr: {summary}',
                       level='warning')
            except Exception as e:
                logger.warning(f"[library] Could not send debrid_unavailable notification: {e}")

    def _warn_stalled_pending(self):
        """Send notification for items pending > PENDING_WARNING_HOURS.

        Notifies once per item (tracks via 'warned_at' field on pending entry).
        Warns for 'to-debrid' AND 'to-any' directions — both represent items
        actively searching for content.  'to-any' entries are never escalated
        (never become 'debrid-unavailable') but still need a visibility signal
        for the user after the threshold so a long-standing gap doesn't go
        unnoticed.  Runs after _escalate_stuck_pending() so newly-escalated
        items are already direction='debrid-unavailable' and won't be warned.
        """
        from utils.library_prefs import get_all_pending, set_pending_warned

        threshold_hours = self._pending_warning_hours
        if threshold_hours <= 0:
            return  # disabled

        pending = get_all_pending()
        if not pending:
            return

        now = datetime.now(timezone.utc)
        warned = []

        for norm_title, entry in list(pending.items()):
            if entry.get('direction') not in ('to-debrid', 'to-any'):
                continue
            if entry.get('warned_at'):
                continue  # already warned
            created = entry.get('created')
            if not created:
                continue
            try:
                created_dt = datetime.fromisoformat(created)
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=timezone.utc)
                age_hours = (now - created_dt).total_seconds() / 3600
                if age_hours >= threshold_hours:
                    warned.append((norm_title, entry))
                    logger.info(
                        f"[library] Pending warning for {norm_title!r} "
                        f"after {age_hours:.0f} hours"
                    )
            except (ValueError, TypeError):
                pass

        if warned:
            try:
                from utils.notifications import notify
                lines = []
                for title, entry in warned[:5]:
                    err = entry.get('last_error', '')
                    line = title
                    if err:
                        line += f' ({err})'
                    lines.append(line)
                summary = ', '.join(lines)
                if len(warned) > 5:
                    summary += f', +{len(warned) - 5} more'
                notify('pending_warning',
                       f'Pending Warning ({len(warned)})',
                       f'Items stuck searching for {threshold_hours}+ hours: {summary}',
                       level='warning')
                for norm_title, _ in warned:
                    set_pending_warned(norm_title)
            except Exception as e:
                logger.warning(f"[library] Could not send pending_warning notification: {e}")

    def _recover_local_fallback_routing(self, shows, movies):
        """Re-route series/movies back to debrid after local-fallback downloads complete.

        When a local-fallback download completes (episode has source 'local'
        or 'both'), clear the pending entry.  If ALL local-fallback episodes
        for a title are resolved, re-route the series back to debrid.
        """
        from utils.library_prefs import get_all_pending, clear_pending

        pending = get_all_pending()
        if not pending:
            return

        # Build source map
        source_map = {}
        for show in shows:
            norm = _show_norm(show)
            ep_sources = {}
            for sd in show.get('season_data', []):
                for ep in sd.get('episodes', []):
                    ep_sources[(sd['number'], ep['number'])] = ep.get('source', '')
            # Merge (never overwrite): an ambiguous reboot-family item's
            # _show_norm IS the bare norm, so plain assignment would clobber
            # the bare-key dict an attributed sibling already registered
            # below — losing its episodes and leaving pending rows uncleared.
            merged_sources = source_map.setdefault(norm, {})
            merged_sources.update(ep_sources)
            # Reboot-family items carry a year-qualified norm, but pending
            # entries are keyed by the bare title norm — register it too,
            # merging siblings (matches pre-collision aggregated semantics).
            bare = _normalize_title(show.get('title') or '')
            if bare != norm:
                source_map.setdefault(bare, {}).update(ep_sources)
            for alias in self._alias_norms.get(norm, ()):
                if alias not in source_map:
                    source_map[alias] = merged_sources

        for movie in movies:
            norm = _normalize_title(movie['title'])
            source_map[norm] = {(0, 0): movie.get('source', '')}
            for alias in self._alias_norms.get(norm, ()):
                if alias not in source_map:
                    source_map[alias] = {(0, 0): movie.get('source', '')}

        titles_to_reroute = []

        for norm_title, entry in list(pending.items()):
            if entry.get('direction') != 'to-local-fallback':
                continue

            sources = source_map.get(norm_title, {})
            episodes = entry.get('episodes', [])
            resolved = []

            for ep in episodes:
                key = (ep.get('season', 0), ep.get('episode', 0))
                src = sources.get(key, '')
                if src in ('local', 'both'):
                    resolved.append(ep)

            if resolved:
                clear_pending(norm_title, resolved)
                logger.info(
                    f"[library] Local-fallback resolved for {norm_title!r}: "
                    f"{len(resolved)} episode(s)"
                )

            # All episodes resolved → re-route back to debrid
            if len(resolved) >= len(episodes):
                titles_to_reroute.append(norm_title)

        if not titles_to_reroute:
            return

        # Re-route resolved titles back to debrid
        from utils.arr_client import get_download_service

        try:
            show_client, show_svc = get_download_service('show')
        except Exception:
            show_client, show_svc = None, None
        try:
            movie_client, movie_svc = get_download_service('movie')
        except Exception:
            movie_client, movie_svc = None, None

        show_norms = {_show_norm(s): s for s in shows}
        # Pending entries are bare-keyed; register bare norms for
        # reboot-family items too (first sibling wins, matching the
        # pre-collision single-row semantics).
        for s in shows:
            show_norms.setdefault(_normalize_title(s.get('title') or ''), s)
        movie_norms = {_normalize_title(m['title']): m for m in movies}

        def _resolve_via_aliases(norm, mapping):
            """Look up *norm* in *mapping*, falling back through aliases.

            Pending entries written before a canonical-title rename are keyed
            by the parsed norm; current items are keyed by the canonical norm.
            The alias map bridges the two.
            """
            item = mapping.get(norm)
            if item is None:
                for alias in self._alias_norms.get(norm, ()):
                    item = mapping.get(alias)
                    if item is not None:
                        break
            return item

        for norm_title in titles_to_reroute:
            # Try as show
            show = _resolve_via_aliases(norm_title, show_norms)
            if show and show_client and show_svc == 'sonarr':
                try:
                    series = show_client.find_series_in_library(title=show['title'])
                    if series:
                        show_client._ensure_debrid_routing(series)
                        logger.info(
                            f"[library] Re-routed {show['title']!r} back to debrid "
                            f"after local-fallback completed"
                        )
                except Exception as e:
                    logger.warning(f"[library] Failed to re-route {norm_title!r}: {e}")

            # Try as movie
            movie = _resolve_via_aliases(norm_title, movie_norms)
            if movie and movie_client and movie_svc == 'radarr':
                try:
                    radarr_movie = movie_client.find_movie_in_library(title=movie['title'])
                    if radarr_movie:
                        movie_client._ensure_debrid_routing(radarr_movie)
                        logger.info(
                            f"[library] Re-routed {movie['title']!r} back to debrid "
                            f"after local-fallback completed"
                        )
                except Exception as e:
                    logger.warning(f"[library] Failed to re-route movie {norm_title!r}: {e}")

    _FAKE_PROBES_PER_SCAN = 20

    def _is_fake_video(self, path, listed_minutes, is_tv):
        """True when the scan must not link *path*: it is far shorter than the
        film/episode it is named after.  Only files small for their listed
        runtime are opened, at most ``_FAKE_PROBES_PER_SCAN`` per scan (the
        rest are linked as before), and a verdict is remembered."""
        from utils import media_check
        if not media_check.suspiciously_small(path, listed_minutes):
            return False
        # getattr: tests build the scanner without __init__
        seen = self.__dict__.setdefault('_fake_verdicts', {})
        try:
            key = (path, os.path.getsize(path))
        except OSError:
            return False
        if key not in seen:
            if self.__dict__.get('_fake_probes_left', self._FAKE_PROBES_PER_SCAN) <= 0:
                return False
            self._fake_probes_left = self.__dict__.get(
                '_fake_probes_left', self._FAKE_PROBES_PER_SCAN) - 1
            why = media_check.too_short(path, listed_minutes, is_tv)
            seen[key] = bool(why)
            if why:
                logger.warning("[library] Not linking %s — %s", path, why)
        return seen[key]

    def _cleanup_broken_debrid_symlinks(self):
        """Remove broken debrid symlinks from local library directories.

        When a debrid torrent is removed or replaced (e.g. user switches from
        a buffering 2160p to a 1080p), the symlinks created by
        ``_create_debrid_symlinks`` become broken.  This method detects those
        broken links and removes them so the next symlink-creation pass can
        lay down fresh links for replacement content.

        Walks all configured (debrid-target-prefix, rclone-mount) pairs so
        TorBox-routed symlinks under ``<RD_base>_torbox`` get cleanup too —
        otherwise broken TB symlinks accumulate on disk forever (plan 39
        dual-debrid gap).  Real files and non-debrid symlinks are never modified.

        Must run BEFORE ``_create_debrid_symlinks`` in the effects pipeline.
        """
        if not str(os.environ.get('BLACKHOLE_SYMLINK_ENABLED', '')).lower() == 'true':
            return
        rclone_mount = os.environ.get('BLACKHOLE_RCLONE_MOUNT', '').strip()
        symlink_base = os.environ.get('BLACKHOLE_SYMLINK_TARGET_BASE', '').strip()
        if not rclone_mount or not symlink_base:
            return

        rclone_real = os.path.realpath(rclone_mount)
        # Build (target-prefix, rclone-mount-real-path) pairs for every
        # configured debrid so the check-path translation step finds the
        # right mount per symlink.  RD is the primary pair; TB is appended
        # when its mount discovers cleanly.  Same pattern as
        # ``_create_debrid_symlinks::_mount_target_pairs``.
        debrid_pair_list = [(os.path.normpath(symlink_base).rstrip(os.sep) + os.sep, rclone_real)]
        tb_real = None
        try:
            from utils.debrid_routing import TORBOX, symlink_target_base_for_debrid
            tb_base = (symlink_target_base_for_debrid(TORBOX) or '').strip()
            tb_mount = self._discover_torbox_mount() if tb_base else None
            if tb_base and tb_mount:
                tb_real = os.path.realpath(tb_mount)
                tb_prefix = os.path.normpath(tb_base).rstrip(os.sep) + os.sep
                if (tb_prefix, tb_real) not in debrid_pair_list:
                    debrid_pair_list.append((tb_prefix, tb_real))
        except Exception as exc:
            logger.debug("[library] TB cleanup-pair resolution failed: %s", exc)
        from utils import fast_lane
        fast_pair = fast_lane.mount_pair()
        if fast_pair and fast_pair not in debrid_pair_list:
            debrid_pair_list.append(fast_pair)
        debrid_prefixes_only = tuple(p for p, _m in debrid_pair_list)

        # Per-mount health guard.  A missing or stalled/throttled FUSE mount
        # makes os.path.exists() return False for everything under it, which
        # would mass-delete valid symlinks.  Compute health PER MOUNT — RD and
        # TB fail independently (e.g. TB under a 429 read-throttle while RD is
        # fine), so a global "any mount up" check is not enough: the per-symlink
        # deletion below must skip symlinks routed to an unhealthy mount.  The
        # TB mount is flat (no category dirs); RD/Zurg is categorized.
        def _healthy(_m):
            if fast_pair and _m == fast_pair[1]:
                return fast_lane.mount_still_up(fast_pair)
            return _mount_has_content(_m, flat=(_m == tb_real))

        mount_health = {_m: _healthy(_m) for _p, _m in debrid_pair_list}
        if not any(mount_health.values()):
            logger.debug("[library] No debrid mount has content — "
                         "skipping broken symlink cleanup")
            return

        from utils.scheduled_tasks import (MASS_REMOVAL_ALERT, drop_unanswering,
                                           removable_links, report_mass_removal)
        removed = 0
        broken = []     # (link, target, mount, target on the mount)
        # Unique (release name, season, library folder) of deleted symlinks; fed to _attempt_arr_research
        # below so Sonarr/Radarr can re-search disappeared content.  Mirrors the
        # phase-3 step in scheduled_tasks.verify_symlinks — without this, the
        # library cleanup silently deletes broken symlinks and the arrs only
        # learn about it on their next disk scan.
        affected_releases = set()
        # Hoisted out of the per-symlink loop so an ImportError raises once and
        # loud instead of N times into a debug log.  Symmetric with the
        # post-loop _attempt_arr_research import below.
        try:
            from utils.scheduled_tasks import (_extract_release_info, library_owner,
                                               lost_season)
        except ImportError as exc:
            logger.warning(
                "[library] Could not import _extract_release_info — broken-symlink "
                "release tracking disabled this scan: %s", exc,
            )
            _extract_release_info = None

        for lib_path in (self._local_movies_path, self._local_tv_path):
            if not lib_path or not os.path.isdir(lib_path):
                continue
            try:
                with os.scandir(lib_path) as top:
                    for entry in top:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        # Walk into subdirectories (Season dirs for TV, flat for movies)
                        for root, _dirs, files in os.walk(entry.path):
                            for fname in files:
                                fpath = os.path.join(root, fname)
                                if not os.path.islink(fpath):
                                    continue
                                target = _absolute_target(fpath)
                                # Match the symlink target to one of the configured
                                # debrid (prefix, mount) pairs so RD and TB symlinks
                                # both get cleanup against the right mount.
                                if fast_lane.repair_stranded(fpath, target):
                                    continue    # in the lane, or repointed at TorBox
                                matched_prefix = None
                                matched_mount = None
                                for _p, _m in debrid_pair_list:
                                    if target.startswith(_p):
                                        matched_prefix = _p
                                        matched_mount = _m
                                        break
                                if matched_prefix is None:
                                    continue
                                # Translate arr-namespace target to the per-debrid
                                # rclone mount for existence check.
                                check_path = os.path.normpath(
                                    matched_mount + os.sep + target[len(matched_prefix):]
                                )
                                # Ensure translated path stays within the mount
                                if not check_path.startswith(matched_mount + os.sep):
                                    continue
                                # Skip deletion when this symlink's mount is not
                                # confirmed healthy — os.path.exists() returns
                                # False for everything on a throttled/stalled
                                # mount, so deleting here would tear down valid
                                # symlinks (the TB-throttle symlink-thrash bug).
                                if not mount_health.get(matched_mount, False):
                                    continue
                                if _target_missing(check_path):
                                    broken.append((fpath, target, matched_mount, check_path))
            except (PermissionError, OSError) as e:
                logger.debug("[library] Cannot scan %s for broken symlinks: %s", lib_path, e)

        broken = drop_unanswering('library', broken, lambda b: b[2], _healthy, mount_health)
        broken = removable_links('library', broken, debrid_prefixes_only,
                                 [p for p, m in debrid_pair_list if mount_health.get(m)])

        for fpath, target, matched_mount, check_path in broken:
            if not mount_health.get(matched_mount, False):
                continue
            # Asked again right before each removal: the mount can drop at any
            # point, which makes every target look missing.
            gone = link_target_gone(check_path, lambda: _healthy(matched_mount))
            if gone is None:
                # The mount dropped during this pass: keep the rest of its links.
                mount_health[matched_mount] = False
                logger.warning(
                    "[library] %s stopped answering during the broken-link "
                    "cleanup — keeping its links", matched_mount)
                continue
            # It may have been replaced or repointed since the walk.
            try:
                if (not gone or not os.path.islink(fpath)
                        or _absolute_target(fpath) != target):
                    continue
                os.unlink(fpath)
            except OSError as e:
                logger.debug("[library] Failed to remove broken symlink %s: %s", fpath, e)
                continue
            removed += 1
            # INFO, like verify_symlinks: a removal must be traceable afterwards
            logger.info("[library] Removed broken debrid symlink: %s -> %s", fpath, target)
            if removed == MASS_REMOVAL_ALERT:
                report_mass_removal('library', 'library_symlink_cleanup')
            # Record for re-search below.  WARNING (not debug) because a parse
            # failure here loses the reconcile signal — the symlink is gone but
            # the arr won't be told until verify_symlinks runs (≤6 h).
            if _extract_release_info is not None:
                try:
                    release_name, rel_file, _ = _extract_release_info(target, debrid_prefixes_only)
                except Exception as exc:
                    logger.warning(
                        "[library] Could not parse release name from %s — "
                        "arr re-search will be deferred to verify_symlinks: %s",
                        target, exc,
                    )
                    release_name = None
                if release_name:
                    owner = library_owner(fpath, self._local_tv_path, self._local_movies_path)
                    affected_releases.add(
                        (release_name, lost_season(fpath, owner, rel_file), owner))

        if not removed:
            return

        logger.info("[library] Cleaned up %d broken debrid symlink(s) from local library", removed)

        # Trigger arr re-search for disappeared content so Sonarr/Radarr stop
        # serving phantom file records.  Gated on gap_fill_enabled() to honor
        # the same opt-out as verify_symlinks.  _attempt_arr_research has its
        # own retrigger cooldown so frequent library scans don't stampede.
        searched = 0
        if affected_releases and gap_fill_enabled():
            try:
                from utils.scheduled_tasks import _attempt_arr_research
            except ImportError:
                _attempt_arr_research = None
            if _attempt_arr_research:
                for release_name, season, owner in affected_releases:
                    try:
                        if _attempt_arr_research(release_name, season=season, owner=owner):
                            searched += 1
                    except Exception as exc:
                        logger.warning(
                            "[library] Re-search failed for '%s': %s",
                            release_name, exc,
                        )

        if _history:
            try:
                _history.log_event(
                    'cleanup', 'Library Symlink Cleanup',
                    source='library_scan',
                    meta={
                        'cause': 'library_symlink_cleanup',
                        'deleted': removed,
                        'searched': searched,
                    },
                )
            except Exception as exc:
                logger.debug("[library] Failed to log cleanup event: %s", exc)

    _MISSING_FILE_RESCAN_INTERVAL = 24 * 3600
    # After a rescan for new links: check the arr lists them after each of
    # these waits and rescan again if not.  The arr's host has its own view
    # of the debrid mount (TorBox listing on its own clock) — a rescan that
    # lands before it lists the new folder finds a link to nothing.
    _RESCAN_FOLLOWUP_DELAYS = (60, 60, 120, 240)     # checks at 1, 2, 4, 8 min
    # Linked titles the arr still doesn't list get a rescan per scan at most
    # this often; after _UNLISTED_RESCAN_TRIES, once a day (the arr may be
    # rejecting the file for its own reasons).
    _UNLISTED_RESCAN_INTERVAL = 30 * 60
    _UNLISTED_RESCAN_TRIES = 3

    _unlisted_lock = threading.Lock()

    def _rescan_unlisted_claim(self, kind, arr_id):
        """Rate limit for the per-scan rescan of linked-but-unlisted titles:
        the attempt number (recorded) when one may be requested now, else 0.
        ``_unlisted_forget`` resets a title once the arr lists it."""
        now = time.monotonic()
        with self._unlisted_lock:
            stamps = self.__dict__.setdefault('_unlisted_rescans', {})
            for k in [k for k, (t, _n) in stamps.items()
                      if now - t > 2 * self._MISSING_FILE_RESCAN_INTERVAL]:
                del stamps[k]
            prev = stamps.get((kind, arr_id))
            last, tries = prev or (None, 0)
            wait = (self._UNLISTED_RESCAN_INTERVAL if tries < self._UNLISTED_RESCAN_TRIES
                    else self._MISSING_FILE_RESCAN_INTERVAL)
            if last is not None and now - last < wait:
                return 0
            stamps[(kind, arr_id)] = (now, tries + 1)
            self.__dict__.setdefault('_unlisted_prev', {})[(kind, arr_id)] = prev
            return tries + 1

    def _unlisted_forget(self, kind, arr_id, attempt=None):
        """Reset the rate limit for a title — the arr lists it now; or, with
        *attempt*, undo that claim (its rescan request failed)."""
        with self._unlisted_lock:
            stamps = self.__dict__.setdefault('_unlisted_rescans', {})
            prev = self.__dict__.setdefault('_unlisted_prev', {}).pop((kind, arr_id), None)
            if attempt is None:
                stamps.pop((kind, arr_id), None)
            elif stamps.get((kind, arr_id), (None, 0))[1] == attempt:
                if prev is None:
                    stamps.pop((kind, arr_id), None)
                else:
                    stamps[(kind, arr_id)] = prev      # as before the claim

    def _start_import_followup(self, items):
        """Check in the background that Sonarr/Radarr list what was just
        linked (see ``_follow_up_imports``)."""
        if not items:
            return
        t = threading.Thread(target=self._follow_up_imports, args=(list(items),),
                             daemon=True, name='arr-import-followup')
        self._last_import_followup = t
        t.start()

    def _follow_up_imports(self, items):
        """After each of ``_RESCAN_FOLLOWUP_DELAYS``: drop items the arr now
        lists (or whose links are gone), rescan the rest.  Each item is
        ``{'kind', 'client', 'id', 'title', 'eps', 'links'}`` — *eps* the
        (season, episode) pairs linked for a show."""
        pending = items
        for delay in self._RESCAN_FOLLOWUP_DELAYS:
            time.sleep(delay)
            still = []
            for it in pending:
                if not any(os.path.lexists(p) for p in it['links']):
                    continue
                try:
                    if it['kind'] == 'show':
                        hf = _sonarr_episode_has_file(it['client'], it['id'], {})
                        # Episodes Sonarr's list lacks (a pack's extra episode,
                        # other numbering) can never be listed — don't wait on them.
                        listed = None if hf is None else all(
                            hf[e] for e in it['eps'] if e in hf)
                    else:
                        movie = it['client'].get_movie(it['id'])
                        listed = bool(movie.get('hasFile')) if isinstance(movie, dict) else None
                except Exception as e:
                    logger.debug(f"[library] import check for {it['title']!r} failed: {e}")
                    listed = None
                if listed:
                    self._unlisted_forget(it['kind'], it['id'])
                    continue
                still.append(it)
                if listed is False and any(os.path.lexists(p) for p in it['links']):
                    # (None: the arr didn't answer — just look again)
                    try:
                        if it['kind'] == 'show':
                            it['client'].rescan_series(it['id'], media_title=it['title'],
                                                       cause='post_symlink_rescan')
                        else:
                            it['client'].rescan_movie(it['id'], media_title=it['title'],
                                                      cause='post_symlink_rescan')
                    except Exception as e:
                        logger.debug(f"[library] rescan for {it['title']!r} failed: {e}")
            pending = still
            if not pending:
                return
        for it in pending:
            logger.info(f"[library] {'Sonarr' if it['kind'] == 'show' else 'Radarr'} still "
                        f"doesn't list {it['title']!r} after its rescans — its view of the "
                        f"debrid mount may lag; a later scan asks again")

    def _rescan_for_missing_file(self, kind, arr_info, title):
        """Sonarr/Radarr list a file for an episode/movie whose folder holds
        no copy — typically the link was removed after its debrid torrent
        went away.  Linking a replacement is held back while the arr still
        counts the file (it could be a copy under a name we can't parse), so
        ask the arr to rescan: it then drops the record and the next scan
        links the debrid copy.  At most once a day per title."""
        stamps = getattr(self, '_missing_file_rescans', None)
        if stamps is None:
            stamps = self._missing_file_rescans = {}
        key = (kind, arr_info.get('id'))
        now = time.monotonic()
        if now - stamps.get(key, -self._MISSING_FILE_RESCAN_INTERVAL) < \
                self._MISSING_FILE_RESCAN_INTERVAL:
            return
        stamps[key] = now
        from utils.history import CAUSE_MISSING_FILE_RESCAN
        client = arr_info.get('client')
        try:
            if kind == 'show':
                client.rescan_series(arr_info['id'], media_title=title,
                                     cause=CAUSE_MISSING_FILE_RESCAN)
            else:
                client.rescan_movie(arr_info['id'], media_title=title,
                                    cause=CAUSE_MISSING_FILE_RESCAN)
            logger.info("[library] %r: %s lists a file its folder doesn't hold — rescan "
                        "requested", title, 'Sonarr' if kind == 'show' else 'Radarr')
        except Exception as e:
            logger.warning("[library] Rescan request for %r failed: %s", title, e)

    def _create_debrid_symlinks(self, shows, movies, path_index):
        """Create local library symlinks for debrid-only content.

        When Sonarr/Radarr have no file for an episode/movie that is on a
        debrid mount, link it into their own folder so they pick it up:
          TV:     {local_tv}/<Sonarr's folder>/Season XX/filename.mkv
          Movies: {local_movies}/<Radarr's folder>/filename.mkv

        Without Sonarr/Radarr the folders are named from the parsed title
        ("Show Name (Year)").

        Runs when BLACKHOLE_SYMLINK_ENABLED=true and the required paths are set.
        Idempotent — skips items that already have a local file or symlink.
        """
        if not str(os.environ.get('BLACKHOLE_SYMLINK_ENABLED', '')).lower() == 'true':
            return
        rclone_mount = os.environ.get('BLACKHOLE_RCLONE_MOUNT', '').strip()
        symlink_base = os.environ.get('BLACKHOLE_SYMLINK_TARGET_BASE', '').strip()
        if not rclone_mount or not symlink_base:
            return
        if not self._local_tv_path and not self._local_movies_path:
            return

        # Guard: if the local scan found zero local/both items, the network
        # mount is probably not ready.  Creating symlinks into an empty local
        # library would pollute it with debrid-only content and mask the real
        # local files once the mount recovers.
        has_local_movies = any(m.get('source') in ('local', 'both') for m in movies)
        has_local_shows = any(s.get('source') in ('local', 'both') for s in shows)
        if not has_local_movies and not has_local_shows:
            self._local_empty_scans += 1
            if self._last_had_local is True and not self._local_drop_alerted:
                logger.warning("[library] Local library content dropped to zero — "
                               "network mount may have failed")
                try:
                    from utils.notifications import notify
                    notify('health_error', 'Local Library Empty',
                           'Library scan found zero local content. '
                           'A network mount may have dropped.',
                           level='error')
                except Exception as exc:
                    logger.debug(f"[library] Failed to send mount-drop notification: {exc}")
                self._local_drop_alerted = True
            elif (self._last_had_local is None and not self._local_drop_alerted
                    and self._local_empty_scans >= _LOCAL_EMPTY_ALERT_SCANS):
                # Never seen local content this container lifetime: likely a
                # stale bind (host mounted the network share after the
                # container started) — the drop alert above can never fire.
                logger.warning(
                    "[library] Local library has shown no content since startup "
                    "(%d scans). If it should have content, the bind mount may "
                    "be stale — restart the container, or add :rslave "
                    "propagation to the local library binds.",
                    self._local_empty_scans)
                try:
                    from utils.notifications import notify
                    notify('health_error', 'Local Library Never Seen',
                           'The local library has shown no content since the '
                           'container started. If it should have content, the '
                           'host may have mounted the network share after the '
                           'container started (stale bind). Restart the '
                           'container, or add :rslave propagation to the '
                           'local library binds.',
                           level='warning')
                except Exception as exc:
                    logger.debug(f"[library] Failed to send stale-bind notification: {exc}")
                self._local_drop_alerted = True
            logger.info("[library] Skipping debrid symlink creation — local library appears empty "
                        "(network mount may not be ready)")
            return

        # Local content present — update baseline and reset alert state
        self._last_had_local = True
        self._local_drop_alerted = False
        self._local_empty_scans = 0

        real_mount = os.path.realpath(rclone_mount)

        # Per-debrid (rclone-mount, symlink-target-base) pairs.  RD/AD's
        # pair is always first (the primary).  When TorBox is configured
        # AND its mount is reachable, its pair is appended so episodes
        # that landed on the TB mount get symlinks pointing at the TB
        # target base — keeping the RD/TB split that Plex libraries
        # depend on.  Without this, the prefix-check below silently
        # skips every TB-source episode and only RD content ever gets
        # symlinked into the local arr library — the load-bearing
        # final step of plan 39 phase 4 that wasn't wired up.
        _mount_target_pairs = self._debrid_mount_target_pairs(real_mount, symlink_base)

        # Debrid files the blackhole handed to Sonarr/Radarr moments ago:
        # their queue may not list the download yet.
        fresh_handoffs = _fresh_blackhole_handoffs(_mount_target_pairs)

        def _resolve_symlink_target(real_debrid_path):
            """Return host-side symlink target for *real_debrid_path*.

            Searches per-debrid (mount, target_base) pairs in order and
            returns ``<base> + <suffix-under-that-mount>`` for the first
            match.  Returns ``None`` when the path is under no known
            debrid mount — caller should skip (don't create symlinks
            pointing at unmapped filesystems).
            """
            for _m, _b in _mount_target_pairs:
                if real_debrid_path.startswith(_m + os.sep) or real_debrid_path == _m:
                    return _b + real_debrid_path[len(_m):]
            return None

        def _link_plays(path):
            """True when *path* is a link to a debrid mount whose file is
            there (targets are in the arrs' namespace — translated back to
            the mount, the inverse of _resolve_symlink_target)."""
            try:
                if not os.path.islink(path):
                    return False
                target = os.readlink(path)
            except OSError:
                return False
            for _m, _b in _mount_target_pairs:
                base = _b.rstrip(os.sep)
                if target.startswith(base + os.sep) and \
                        os.path.exists(_m + target[len(base):]):
                    return True
            return False

        def _linked_files_that_play(folder):
            """Media links in *folder* that play (see _link_plays)."""
            try:
                names = [e.path for e in os.scandir(folder)
                         if os.path.splitext(e.name)[1].lower() in MEDIA_EXTENSIONS]
            except OSError:
                return []
            return [p for p in names if _link_plays(p)]

        # Rescans to follow up (see _follow_up_imports): linked this scan,
        # or linked earlier and still not listed by the arr.
        _followups = {}           # (kind, title) -> item
        _unlisted_movies = {}     # title -> (arr_info, links)
        _unlisted_shows = {}      # title -> (arr_info, eps, links)

        created = 0
        phantom_sources = 0
        symlinked_shows = set()   # titles that got new symlinks
        symlinked_movies = set()  # titles that got new symlinks
        self._fake_probes_left = self._FAKE_PROBES_PER_SCAN
        # Per-title details for the activity event: set of new basenames
        # linked this scan, their total size, and the best-guess "replaces"
        # filename pulled from the prior state.
        _symlink_new_files = {}   # title -> list[{'file', 'size'}]
        _symlink_replaces = {}    # title -> prior-basename (best guess)
        _symlink_is_upgrade = {}  # title -> bool (True iff prior state was non-empty)
        # Defensive getattr — tests bypass __init__ via LibraryScanner.__new__().
        _prior_symlinks = getattr(self, '_last_symlinked_files', None)
        if _prior_symlinks is None:
            _prior_symlinks = {}
            self._last_symlinked_files = _prior_symlinks
        # Reset the rescan-chain stash unconditionally so a previous scan's
        # event ids can never leak into this cycle's rescan calls — even
        # when this scan creates zero symlinks.
        self._pending_rescan_prior_ids = {}
        # NOTE: keyed by DISPLAY title, not _show_norm — if two reboot-family
        # siblings share a display title AND both symlink in the same scan,
        # the later one's year wins.  Rare and self-correcting (the rescan
        # match falls back to the TMDB-ID cascade level), so not re-keyed.
        _symlink_years = {}       # title -> parsed year (for year-aware rescan matching)
        # canonical title -> parsed-folder title (when display was upgraded
        # via TMDB rename).  Lets the rescan-trigger TMDB cache fallback use
        # the parsed-folder norm — TMDB cache is keyed by parsed norm.
        _symlink_parsed = {}
        _symlink_tmdb = {}      # (kind, title): a film and a show can share a title
        failed_titles = {}        # title -> last error string

        # Fetch arr libraries for canonical folder names and rescan IDs.
        # Index by both exact lowercase title and normalized title (stripped
        # of punctuation) so titles like "(500) Days of Summer" match
        # "500 Days of Summer" from the torrent folder name.
        sonarr_map = {}  # lowercase title -> info
        sonarr_map_norm = {}  # normalized title -> info
        radarr_map = {}
        radarr_map_norm = {}
        sonarr_by_tmdb = {}
        radarr_by_tmdb = {}
        from utils.arr_client import get_download_service
        sonarr_fetch_failed = False
        radarr_fetch_failed = False
        # Set when the arr is configured: it is then the authority on what
        # belongs in its library — nothing is linked for a title it doesn't
        # have, or for an episode/movie it already holds (a renamed import
        # never matches the raw debrid filename, so linking it again made a
        # duplicate Plex version).  Without the arr, the fallback folders
        # below are the only way a library gets built.
        sonarr_configured = False
        radarr_configured = False
        # What the arr is about to import (download done or in progress):
        # linking it too made a second, raw-named copy beside its import.
        # None = the queue couldn't be read → link nothing of that kind.
        sonarr_queued = set()
        radarr_queued = set()
        try:
            client, svc = get_download_service('show')
            if client and svc == 'sonarr':
                sonarr_configured = True
                # Share the series list with ``_apply_sonarr_monitored_filter``
                # via the scan-scoped TTL cache — one HTTP round-trip per
                # scan cycle instead of one per consumer.
                series_list = _get_sonarr_series_list(client)
                if series_list is None:
                    sonarr_fetch_failed = True
                else:
                    sonarr_map, sonarr_map_norm, sonarr_by_tmdb = arr_title_maps(
                        series_list, client, is_tv=True)
                    try:
                        sonarr_queued = client.queued_episodes()
                    except Exception as e:
                        sonarr_queued = None
                        logger.warning(f"[library] Could not read Sonarr's queue: {e}")
        except Exception as e:
            sonarr_fetch_failed = True
            logger.warning(f"[library] Could not fetch Sonarr library: {e}")
        try:
            client, svc = get_download_service('movie')
            if client and svc == 'radarr':
                radarr_configured = True
                # Share the movie list with _apply_radarr_wanted_movies
                # via the scan-scoped TTL cache — one HTTP round-trip
                # per scan cycle instead of one per consumer. Mirrors
                # the Sonarr pattern at line 3634.
                radarr_movies_list = _get_radarr_movies_list(client)
                if radarr_movies_list is None:
                    radarr_fetch_failed = True
                    radarr_movies_list = []
                else:
                    try:
                        radarr_queued = client.queued_movie_ids()
                    except Exception as e:
                        radarr_queued = None
                        logger.warning(f"[library] Could not read Radarr's queue: {e}")
                radarr_map, radarr_map_norm, radarr_by_tmdb = arr_title_maps(
                    radarr_movies_list, client, is_tv=False)
        except Exception as e:
            radarr_fetch_failed = True
            logger.warning(f"[library] Could not fetch Radarr library: {e}")

        # Load cached TMDB IDs so we can translate Zurgarr titles → TMDB IDs
        from utils.tmdb import get_cached_tmdb_ids
        cached_tmdb_ids = get_cached_tmdb_ids()
        cached_tmdb_movies = cached_tmdb_ids.get('movies', {})
        cached_tmdb_shows = cached_tmdb_ids.get('shows', {})

        # Pre-load the full TMDB cache once for the scan-scoped prefix-match
        # fallback (the new final cascade step in dir-selection / rescan).
        # Without this, each invocation of _find_canonical_tmdb_via_prefix
        # re-reads /config/tmdb_cache.json from disk and re-acquires
        # _tmdb._cache_lock — multiplied by up to 4 cascade sites × N
        # symlinked items, that's hundreds of redundant reads per scan and
        # widens the lock window for concurrent TMDB writers.
        from utils import tmdb as _tmdb_mod
        try:
            with _tmdb_mod._cache_lock:
                _tmdb_full_cache = _tmdb_mod._load_cache()
        except Exception as e:
            logger.debug("[library] full TMDB cache load for prefix-match failed: %s", e)
            _tmdb_full_cache = {}

        # Lazy import (module-level would re-form the library ↔ blackhole cycle)
        from utils.blackhole import is_obfuscated_name as _is_obfuscated_name

        # --- Movies ---
        if self._local_movies_path and radarr_fetch_failed:
            logger.warning("[library] Radarr movie list unavailable — linking no "
                           "movies this scan")
        elif self._local_movies_path:
            if radarr_queued is None:
                logger.warning("[library] Radarr queue unavailable — linking no movies "
                               "this scan")
            real_movies_root = os.path.realpath(self._local_movies_path)
            unmatched_movies = 0
            for movie in movies:
                if movie.get('source') not in ('debrid', 'both'):
                    continue
                title = movie['title']
                year = movie.get('year')

                # Anti-DMCA obfuscated payloads (hex name + tracker tag, e.g.
                # EZTV) parse into junk hex "movies" — never import them.
                # The blackhole monitor handles their real identity via the
                # .magnet-derived display name.
                candidates = _movie_debrid_dirs(movie, _blocklist)
                if not candidates or _is_obfuscated_name(title):
                    continue

                arr_info = _match_arr_entry(
                    title, year, movie.get('_parsed_title'),
                    radarr_map, radarr_map_norm, radarr_by_tmdb,
                    cached_tmdb_movies, is_tv=False,
                    _tmdb_cache=_tmdb_full_cache,
                    title_tmdb_id=movie.get('_title_tmdb_id'),
                )
                if arr_info and arr_info['folder']:
                    movie_dir = arr_info['folder']
                    if arr_info.get('has_file'):
                        self._unlisted_forget('movie', arr_info.get('id'))
                        # Radarr lists a file; if the folder has none (its
                        # link was cleaned up) ask Radarr to notice.
                        if not _dir_has_media_name(
                                os.path.join(self._local_movies_path, movie_dir)):
                            self._rescan_for_missing_file('movie', arr_info, title)
                        continue
                    if radarr_queued is None or arr_info.get('id') in radarr_queued:
                        logger.debug("[library] Not linking %r — Radarr is importing a "
                                     "download of it (or its queue is unreadable)", title)
                        continue
                elif radarr_configured:
                    unmatched_movies += 1
                    logger.debug("[library] Not linking %r — Radarr doesn't have it", title)
                    continue
                else:
                    movie_dir = f"{title} ({year})" if year else title

                # Only link into a folder with no media at all — any name,
                # broken links included (a renamed Radarr import never
                # matches the debrid filename, so a second link would be a
                # duplicate Plex version).
                if _dir_has_media_name(os.path.join(self._local_movies_path, movie_dir)):
                    if arr_info:
                        # Linked earlier but Radarr still lists no file (its
                        # rescan found the link before its host's view of the
                        # mount showed the file): ask it again.
                        links = _linked_files_that_play(
                            os.path.join(self._local_movies_path, movie_dir))
                        if links:
                            _unlisted_movies[title] = (arr_info, links)
                    continue

                # Find the largest media file in the torrent folder.  Searches
                # one level deep so nested-folder torrents (video tucked inside
                # a release-named subdir) still get symlinked — without this
                # they're detected as on-debrid but never linkable, showing
                # "available" in zurgarr yet "missing" in Radarr.
                # This debrid's copy, then the other's: the first that is the
                # film itself (not its extras, not another year) and plays.
                media_rel = None
                for listed_dir in candidates:
                    if not _film_folder(listed_dir, year,
                                        None if listed_dir == movie.get('path') else title):
                        continue
                    mount_dir = _mount_path_on_disk(listed_dir)
                    media_rel, media_size = _find_largest_movie_video(mount_dir)
                    if media_rel:
                        break
                    if '&' in listed_dir and not os.path.exists(mount_dir):
                        logger.debug("[library] Movie folder not on mount under "
                                     "either spelling: %r", listed_dir)
                if not media_rel:
                    continue
                # Local library uses a flat filename (the basename); the arr
                # re-imports by content, so the nesting need not be preserved.
                media_file = os.path.basename(media_rel)

                local_path = os.path.join(
                    self._local_movies_path, movie_dir, media_file
                )

                real_local_dir = os.path.realpath(
                    os.path.join(self._local_movies_path, movie_dir)
                )
                if not real_local_dir.startswith(real_movies_root + os.sep) and real_local_dir != real_movies_root:
                    logger.warning("[library] Refusing movie symlink outside local library: %r", local_path)
                    continue

                if os.path.islink(local_path) or os.path.exists(local_path):
                    continue

                real_debrid = os.path.realpath(os.path.join(mount_dir, media_rel))
                if real_debrid in fresh_handoffs:
                    continue   # Radarr is about to import the blackhole's hand-off
                if self._is_fake_video(real_debrid, (arr_info or {}).get('runtime'), False):
                    continue
                symlink_target = _resolve_symlink_target(real_debrid)
                if symlink_target is None:
                    continue

                try:
                    os.makedirs(os.path.dirname(local_path), exist_ok=True)
                    os.symlink(symlink_target, local_path)
                    created += 1
                    symlinked_movies.add(title)
                    self._note_linked(real_debrid)
                    _followups.setdefault(('movie', title), {'eps': set(), 'links': []}
                                          )['links'].append(local_path)
                    # Record the new basename + size for activity event meta.
                    prior = _prior_symlinks.get(title) or set()
                    if prior and media_file not in prior and title not in _symlink_replaces:
                        # Best guess for "replaced" filename: the one prior
                        # entry we saw last time (movies have a single file).
                        _symlink_replaces[title] = sorted(prior)[0]
                    if prior:
                        _symlink_is_upgrade[title] = True
                    entry = {'file': media_file}
                    if media_size and media_size > 0:
                        entry['size'] = media_size
                    _symlink_new_files.setdefault(title, []).append(entry)
                    if year:
                        _symlink_years[title] = year
                    parsed_t = movie.get('_parsed_title')
                    if parsed_t and parsed_t != title:
                        _symlink_parsed[title] = parsed_t
                        _symlink_tmdb[('movie', title)] = movie.get('_title_tmdb_id')
                except FileExistsError:
                    pass
                except OSError as e:
                    failed_titles[title] = str(e)
                    logger.warning(
                        "[library] Failed to create movie symlink for %r: %s",
                        title, e
                    )

            if unmatched_movies:
                logger.info("[library] Skipped linking %d movie(s) Radarr doesn't have",
                            unmatched_movies)

        # --- TV Shows ---
        # Pre-compute max season per title for season-aware TMDB fallback
        _show_max_season = {}
        for _s in shows:
            sdata = _s.get('season_data', [])
            if sdata:
                _show_max_season[_s['title']] = max(
                    (sd['number'] for sd in sdata if sd.get('number')), default=0,
                )

        if self._local_tv_path and sonarr_fetch_failed:
            logger.warning("[library] Sonarr series list unavailable — linking no "
                           "episodes this scan")
        elif self._local_tv_path:
            if sonarr_queued is None:
                logger.warning("[library] Sonarr queue unavailable — linking no episodes "
                               "this scan")
            real_tv_root = os.path.realpath(self._local_tv_path)
            from utils.episode_numbering import retag
            from utils.library_dedup import episode_index
            episode_file_cache = {}   # series id -> {(s, e): hasFile} | None
            unmatched_shows = 0

            for show in shows:
                norm = _show_norm(show)
                title = show['title']
                year = show.get('year')
                # Same obfuscated-payload guard as the movie loop above
                # (title AND mount folder, for Sonarr/Radarr parity).
                if _is_obfuscated_name(title) or _is_obfuscated_name(os.path.basename(show.get('path', ''))):
                    continue
                # Identity-unknown reboot-family item (same-title siblings
                # with distinct TMDB IDs, episode-shape attribution failed):
                # linking it could put content inside the wrong show's folder.
                if show.get('_ambiguous_reboot'):
                    logger.info(
                        "[library] Skipping symlinks for %r — reboot-family "
                        "identity is ambiguous (add a year to the release or "
                        "wait for episode-shape attribution)", title)
                    continue
                arr_info = _match_arr_entry(
                    title, year, show.get('_parsed_title'),
                    sonarr_map, sonarr_map_norm, sonarr_by_tmdb,
                    cached_tmdb_shows, is_tv=True,
                    max_season=_show_max_season.get(title, 0),
                    _tmdb_cache=_tmdb_full_cache,
                    title_tmdb_id=show.get('_title_tmdb_id'),
                )
                if arr_info and arr_info['folder']:
                    show_dir = arr_info['folder']
                elif sonarr_configured:
                    unmatched_shows += 1
                    logger.debug("[library] Not linking %r — Sonarr doesn't have it", title)
                    continue
                else:
                    show_dir = f"{title} ({year})" if year else title

                if not any(ep.get('source') == 'debrid'
                           for sd in show.get('season_data', [])
                           for ep in sd.get('episodes', [])):
                    continue
                # Episodes already in the folder under ANY name (a renamed
                # Sonarr import, or a link broken by a mount outage) and
                # episodes Sonarr holds a file for are never linked again.
                present = episode_index(os.path.join(self._local_tv_path, show_dir))
                if present is None:
                    logger.info("[library] Not linking %r this scan — its folder can't be read",
                                title)
                    continue
                has_file = {}
                missing_tracked = False
                if arr_info:
                    has_file = _sonarr_episode_has_file(
                        arr_info['client'], arr_info['id'], episode_file_cache)
                    if has_file is None:
                        logger.info("[library] Not linking %r this scan — Sonarr "
                                    "episode list unavailable", title)
                        continue
                    sonarr_titles = _sonarr_titles(arr_info['client'], arr_info['id'])
                    if sonarr_titles is None:
                        logger.info("[library] Not linking %r this scan — its episode "
                                    "titles are unavailable", title)
                        continue

                for sd in show.get('season_data', []):
                    snum = sd['number']
                    season_dir = f"Season {snum:02d}"
                    for ep in sd.get('episodes', []):
                        if ep.get('source') != 'debrid':
                            continue
                        enum = ep['number']
                        if (snum, enum) in present:
                            if (arr_info and has_file.get((snum, enum)) is False
                                    and sonarr_queued is not None
                                    and (arr_info['id'], snum, enum) not in sonarr_queued):
                                # this episode's own files only
                                links = [lp for lp in present.get((snum, enum)) or ()
                                         if _link_plays(lp)]
                                if links:
                                    _, eps_u, links_u = _unlisted_shows.setdefault(
                                        title, (arr_info, set(), set()))
                                    eps_u.add((snum, enum))
                                    links_u.update(links)
                            continue
                        if has_file.get((snum, enum)):
                            missing_tracked = True   # Sonarr lists a file the folder lacks
                            continue
                        if arr_info and (sonarr_queued is None
                                         or (arr_info['id'], snum, enum) in sonarr_queued):
                            continue   # Sonarr is importing a download of it (or can't tell)
                        raw_path = path_index.get((norm, snum, enum))
                        if not raw_path:
                            continue
                        # TorBox's mount drops '&' from names its API keeps;
                        # both spellings matter below (see _mount_path_on_disk).
                        spellings = [raw_path]
                        if '&' in raw_path:
                            spellings.append(raw_path.replace('&', ''))

                        # The link's name says Sonarr's number for the episode,
                        # whatever the pack calls it; a file with no place on
                        # Sonarr's episodes gets no link (_place_season_folder).
                        if retag(os.path.basename(raw_path), snum, enum) is None:
                            continue

                        # The scan may have had no titles to check the number by.
                        if (arr_info and snum and not _match_season_dir(
                                _release_folder_of(raw_path, _mount_target_pairs))
                                and _wrong_title(raw_path, (snum, enum), sonarr_titles,
                                                 arr_info.get('title') or title)):
                            if os.path.exists(_mount_path_on_disk(raw_path)):
                                _refused_files.add(raw_path)
                            continue

                        # Skip blocklisted items by release folder name.
                        # Only match on the release folder — not the parsed title — so
                        # that blocking one release doesn't block replacements.
                        # Blocklist entries carry the API/arr spelling ('&'), so
                        # both spellings are checked — blocked if either is.
                        if _blocklist and any(
                                _blocklist.is_blocked_title(name)
                                for p in spellings
                                for name in _block_names(p, _mount_target_pairs)):
                            continue

                        # Validate output stays within local library root
                        local_dir = os.path.join(self._local_tv_path, show_dir, season_dir)
                        real_local_dir = os.path.realpath(local_dir)
                        if not real_local_dir.startswith(real_tv_root + os.sep) and real_local_dir != real_tv_root:
                            logger.warning("[library] Refusing symlink outside local library: %r",
                                           os.path.join(local_dir, os.path.basename(raw_path)))
                            continue

                        # Already linked (under either spelling): no mount I/O.
                        if any(os.path.islink(lp) or os.path.exists(lp)
                               for lp in (os.path.join(
                                   local_dir, retag(os.path.basename(p), snum, enum))
                                   for p in spellings)):
                            continue

                        debrid_path = _mount_path_on_disk(raw_path)
                        filename = retag(os.path.basename(debrid_path), snum, enum)
                        local_path = os.path.join(local_dir, filename)

                        # Enumeration (TB mylist API / Zurg WebDAV) can report
                        # names the FUSE layer renames (TorBox's '&' drop is
                        # undone by _mount_path_on_disk above), so path_index
                        # may carry paths that don't exist on the mount. A symlink
                        # to such a path is born broken and churns
                        # create→cleanup every scan. The mount is ground
                        # truth: skip sources that don't resolve. (exists()
                        # also returns False on a dead/ENOTCONN mount —
                        # skipping there is benign: nothing is created or
                        # deleted, and the next healthy scan links normally.)
                        if not os.path.exists(debrid_path):
                            phantom_sources += 1
                            if phantom_sources <= 5:
                                logger.warning(
                                    "[library] Skipping symlink for %r S%02dE%02d: "
                                    "source does not exist on mount: %r",
                                    title, snum, enum, debrid_path,
                                )
                            continue

                        # Translate mount path to Sonarr/arr namespace
                        real_debrid = os.path.realpath(debrid_path)
                        if real_debrid in fresh_handoffs:
                            continue   # Sonarr is about to import the blackhole's hand-off
                        if snum and self._is_fake_video(
                                real_debrid, (arr_info or {}).get('runtime'), True):
                            continue
                        symlink_target = _resolve_symlink_target(real_debrid)
                        if symlink_target is None:
                            continue

                        try:
                            os.makedirs(os.path.dirname(local_path), exist_ok=True)
                            os.symlink(symlink_target, local_path)
                            created += 1
                            symlinked_shows.add(title)
                            self._note_linked(real_debrid)
                            _fu = _followups.setdefault(('show', title),
                                                        {'eps': set(), 'links': []})
                            _fu['eps'].add((snum, enum))
                            _fu['links'].append(local_path)
                            prior = _prior_symlinks.get(title) or set()
                            if prior and filename not in prior:
                                _symlink_is_upgrade[title] = True
                                if title not in _symlink_replaces:
                                    # First prior file we saw — used by the
                                    # "Upgraded: old.mkv → new.mkv" UI string.
                                    # Arbitrary but deterministic choice for
                                    # shows, where the prior set may contain
                                    # many episodes.
                                    _symlink_replaces[title] = sorted(prior)[0]
                            try:
                                ep_size = os.path.getsize(debrid_path)
                            except OSError:
                                ep_size = 0
                            entry = {'file': filename}
                            if ep_size > 0:
                                entry['size'] = ep_size
                            _symlink_new_files.setdefault(title, []).append(entry)
                            if year:
                                _symlink_years[title] = year
                            parsed_t = show.get('_parsed_title')
                            if parsed_t and parsed_t != title:
                                _symlink_parsed[title] = parsed_t
                                _symlink_tmdb[('show', title)] = show.get('_title_tmdb_id')
                        except FileExistsError:
                            pass
                        except OSError as e:
                            failed_titles[title] = str(e)
                            logger.warning(
                                "[library] Failed to create symlink for %r S%02dE%02d: %s",
                                title, snum, enum, e
                            )
                if missing_tracked:
                    self._rescan_for_missing_file('show', arr_info, title)
                if arr_info and title not in _unlisted_shows:
                    self._unlisted_forget('show', arr_info['id'])   # nothing unlisted now
            if unmatched_shows:
                logger.info("[library] Skipped linking %d show(s) Sonarr doesn't have",
                            unmatched_shows)

        if phantom_sources > 5:
            logger.warning(
                "[library] Skipped %d symlink(s) total whose enumerated "
                "source path does not exist on the mount",
                phantom_sources,
            )
        if created:
            logger.info(f"[library] Created {created} debrid symlink(s) in local library")
            # Cause picker: first-scan-after-restart bypasses upgrade heuristic
            # because we have no prior state to diff against — labeling those
            # symlinks as "upgrades" would mis-attribute every existing file
            # after a container restart.
            state_init = getattr(self, '_state_was_bootstrapped', False)
            symlink_event_ids = {}  # title -> event id (for rescan chaining)
            if _history:
                for t in sorted(symlinked_shows | symlinked_movies):
                    entries = _symlink_new_files.get(t, [])
                    is_show = t in symlinked_shows
                    total_size = sum(e.get('size', 0) for e in entries) or None
                    primary = entries[0] if entries else {}
                    if state_init:
                        cause = 'library_state_init'
                    elif _symlink_is_upgrade.get(t):
                        cause = 'library_upgrade_replaced'
                    else:
                        cause = 'library_new_import'
                    meta = {'cause': cause,
                            'count': len(entries),
                            'files': [e['file'] for e in entries[:10]]}
                    if primary.get('file'):
                        meta['file'] = primary['file']
                    if total_size:
                        meta['size_bytes'] = total_size
                    if _symlink_replaces.get(t):
                        meta['replaces'] = _symlink_replaces[t]
                    if is_show:
                        meta['media_type'] = 'show'
                    else:
                        meta['media_type'] = 'movie'
                    ev_id = _history.log_event('symlink_created', t, source='library',
                                               detail='Debrid symlink(s) created in local library',
                                               meta=meta)
                    if ev_id:
                        symlink_event_ids[t] = ev_id
            # Persist updated state so subsequent scans can diff.  Also
            # prune titles that no longer exist in the current debrid
            # library so the file doesn't grow unbounded over months of
            # additions and removals.  `current_titles` is the union of
            # every show/movie title the scanner just inspected.
            # Guard: a test scanner built via __new__() may not have a
            # state path configured — skip persistence in that case.
            state_path = getattr(self, '_scan_state_path', None)
            if state_path:
                try:
                    import json as _json
                    from utils import file_utils as _fu
                    for t, entries in _symlink_new_files.items():
                        _prior_symlinks.setdefault(t, set()).update(
                            e['file'] for e in entries if e.get('file')
                        )
                    current_titles = {s['title'] for s in shows} | {
                        m['title'] for m in movies
                    }
                    # Drop titles absent from the current scan — if the
                    # user removed the movie or it was never re-seen on
                    # the mount, the stored basenames can't help classify
                    # future upgrades for it.
                    for stale in [t for t in _prior_symlinks if t not in current_titles]:
                        _prior_symlinks.pop(stale, None)
                    payload = {
                        'titles': {t: sorted(s) for t, s in _prior_symlinks.items()},
                    }
                    with _fu.atomic_write(state_path) as fh:
                        fh.write(_json.dumps(payload, separators=(',', ':')))
                    self._state_was_bootstrapped = False
                except Exception as e:
                    logger.warning(f"[library] Failed to persist scan state: {e}")
            # Stash the event ids for rescan-trigger chaining (read by the
            # caller inside scan() — see _trigger_rescans).
            self._pending_rescan_prior_ids = symlink_event_ids
            # Batch notification for symlink_created
            try:
                from utils.notifications import notify
                all_titles = sorted(symlinked_shows | symlinked_movies)
                summary = ', '.join(all_titles[:5])
                if len(all_titles) > 5:
                    summary += f', +{len(all_titles) - 5} more'
                notify('symlink_created',
                       f'Debrid Symlinks Created ({created})',
                       f'Created {created} symlink(s): {summary}')
            except Exception:
                pass

        if failed_titles:
            if _history:
                for t, err in failed_titles.items():
                    _history.log_event('symlink_failed', t, source='library',
                                       detail=f'Symlink creation failed: {err}',
                                       meta={'cause': 'symlink_create_failed',
                                             'error': err})
            try:
                from utils.notifications import notify
                titles = sorted(failed_titles)[:5]
                summary = ', '.join(titles)
                if len(failed_titles) > 5:
                    summary += f', +{len(failed_titles) - 5} more'
                notify('symlink_failed',
                       f'Symlink Failed ({len(failed_titles)})',
                       f'Failed to create symlinks: {summary}',
                       level='warning')
            except Exception:
                pass

        if created:
            # Plan 41 phase B.2 — NFS attribute-cache race mitigation.
            # When Sonarr/Radarr lives on a different host from the symlink
            # target and reaches it via an NFS share, the arr's view of the
            # share is cached by the kernel (default 30-60s attribute TTL).
            # A rescan fired immediately after symlink creation walks the
            # directory before the cache refreshes, sees nothing new, and
            # completes without imports — the file only lands on the next
            # 1h library_scan cycle (which then re-triggers the rescan and
            # this time succeeds).  Sleeping briefly here lets NFS see the
            # new symlinks before the arr stat()s them.
            nfs_delay = _resolve_nfs_rescan_delay()
            # Only sleep when at least one arr is configured AND has matching
            # symlinks — otherwise the sleep stalls the scan loop with no
            # corresponding rescan fire (e.g. Radarr-only user just got show
            # symlinks and SONARR_URL is unset; the rescan loop would warn
            # and skip).  Reviewer feedback (code-reviewer Phase B LOW #2).
            will_rescan_shows = bool(symlinked_shows and os.environ.get('SONARR_URL'))
            will_rescan_movies = bool(symlinked_movies and os.environ.get('RADARR_URL'))
            if nfs_delay > 0 and (will_rescan_shows or will_rescan_movies):
                logger.info(
                    f"[library] Sleeping {nfs_delay}s before arr rescans to let "
                    f"NFS attribute cache invalidate (LIBRARY_RESCAN_NFS_DELAY)"
                )
                # NOTE: this sleep is NOT interruptible by SIGTERM — the
                # scanner runs in a daemon thread, so the worst case on
                # shutdown is the rescan trigger never fires for the
                # symlinks just created.  Next container startup's
                # library_scan cycle re-discovers them and triggers the
                # rescan properly; no data loss.  Adding cooperative
                # shutdown (via a ``_stop_event`` on ``LibraryScanner``)
                # is deferred to plan 40 since it requires broader
                # restructuring of the scanner threading model.
                time.sleep(nfs_delay)

            # Trigger arr rescans so Sonarr/Radarr discover the new files.
            # Exception safety: the stash was reset to {} at the top of this
            # method, so even if the rescan loop raises the next scan won't
            # pick up stale ids.  No finally clause needed.
            if symlinked_shows and not sonarr_map:
                if sonarr_fetch_failed:
                    logger.warning(
                        "[library] Created show symlinks but could not fetch Sonarr library "
                        "(API unreachable?) — rescans skipped"
                    )
                elif os.environ.get('SONARR_URL'):
                    logger.warning(
                        "[library] Created show symlinks but Sonarr library is empty — "
                        "rescans skipped"
                    )
                else:
                    logger.warning(
                        "[library] Created show symlinks but SONARR_URL is not configured — "
                        "Sonarr won't discover new files until its next scheduled disk scan. "
                        "Set SONARR_URL and SONARR_API_KEY for automatic rescans."
                    )
            for title in symlinked_shows:
                info = _match_arr_entry(
                    title, _symlink_years.get(title), _symlink_parsed.get(title),
                    sonarr_map, sonarr_map_norm, sonarr_by_tmdb,
                    cached_tmdb_shows, is_tv=True,
                    max_season=_show_max_season.get(title, 0),
                    _tmdb_cache=_tmdb_full_cache,
                    title_tmdb_id=_symlink_tmdb.get(('show', title)),
                )
                if info and info.get('id') and info.get('client'):
                    try:
                        prior = (getattr(self, '_pending_rescan_prior_ids', {}) or {}).get(title)
                        info['client'].rescan_series(info['id'], media_title=title,
                                                     cause='post_symlink_rescan',
                                                     prior_event_id=prior)
                        _fu = _followups.get(('show', title))
                        if _fu is not None:
                            _fu.update(kind='show', client=info['client'], id=info['id'],
                                       title=title)
                        # Successful symlink + rescan — drop any lingering
                        # retry-cycle counter so future searches don't show
                        # stale "retry #47" annotations for a satisfied item.
                        try:
                            from utils import retry_counter as _rc
                            _rc.reset('sonarr', info['id'])
                        except Exception as e:
                            logger.debug(f"[library] retry_counter reset failed for sonarr:{info['id']}: {e}")
                        logger.info(f"[library] Triggered Sonarr rescan for {title}")
                    except Exception as e:
                        logger.warning(f"[library] Sonarr rescan failed for {title}: {e}")
                elif sonarr_map:
                    logger.warning(f"[library] Could not match '{title}' to a Sonarr series — rescan skipped")
            if symlinked_movies and not radarr_map:
                if radarr_fetch_failed:
                    logger.warning(
                        "[library] Created movie symlinks but could not fetch Radarr library "
                        "(API unreachable?) — rescans skipped"
                    )
                elif os.environ.get('RADARR_URL'):
                    logger.warning(
                        "[library] Created movie symlinks but Radarr library is empty — "
                        "rescans skipped"
                    )
                else:
                    logger.warning(
                        "[library] Created movie symlinks but RADARR_URL is not configured — "
                        "Radarr won't discover new files until its next scheduled disk scan. "
                        "Set RADARR_URL and RADARR_API_KEY for automatic rescans."
                    )
            for title in symlinked_movies:
                info = _match_arr_entry(
                    title, _symlink_years.get(title), _symlink_parsed.get(title),
                    radarr_map, radarr_map_norm, radarr_by_tmdb,
                    cached_tmdb_movies, is_tv=False,
                    _tmdb_cache=_tmdb_full_cache,
                    title_tmdb_id=_symlink_tmdb.get(('movie', title)),
                )
                if info and info.get('id') and info.get('client'):
                    try:
                        prior = (getattr(self, '_pending_rescan_prior_ids', {}) or {}).get(title)
                        info['client'].rescan_movie(info['id'], media_title=title,
                                                    cause='post_symlink_rescan',
                                                    prior_event_id=prior)
                        _fu = _followups.get(('movie', title))
                        if _fu is not None:
                            _fu.update(kind='movie', client=info['client'], id=info['id'],
                                       title=title)
                        try:
                            from utils import retry_counter as _rc
                            _rc.reset('radarr', info['id'])
                        except Exception as e:
                            logger.debug(f"[library] retry_counter reset failed for radarr:{info['id']}: {e}")
                        logger.info(f"[library] Triggered Radarr rescan for {title}")
                    except Exception as e:
                        logger.warning(f"[library] Radarr rescan failed for {title}: {e}")
                elif radarr_map:
                    logger.warning(f"[library] Could not match '{title}' to a Radarr movie — rescan skipped")

            # Tell Plex to rescan the affected sections.  The arr rescans above
            # are disk rescans, not imports, so the arr's own Plex connection
            # never fires for scanner-delivered content; this is the trigger
            # that makes it visible in Plex without a manual scan.
            _maybe_refresh_plex(symlinked_shows, symlinked_movies)

            # Opt-in Seerr writeback: mark the matching requests available
            # for this scan's genuine new deliveries (same "the arr's own
            # webhook never fires here" gap as the Plex refresh above).
            # MUST use the state_init LOCAL captured before the event loop —
            # self._state_was_bootstrapped is reset to False when scan state
            # persists, so re-reading the attribute here would treat every
            # bootstrap replay as a genuine delivery. The outer try keeps
            # argument evaluation from ever raising into the scan loop.
            try:
                _maybe_writeback_seerr(_build_delivered_for_seerr(
                    symlinked_shows, symlinked_movies, shows, movies,
                    sonarr_map, radarr_map, _symlink_new_files,
                    _symlink_is_upgrade, state_init,
                    years=_symlink_years,
                    sonarr_map_norm=sonarr_map_norm,
                    radarr_map_norm=radarr_map_norm))
            except Exception as e:
                logger.warning(f"[library] Seerr writeback skipped: {type(e).__name__}")

        # Linked earlier, still not listed by the arr: rescan (rate-limited)
        # and follow those up too — whether or not this scan linked anything.
        unlisted = [('movie', title, info, set(), sorted(links))
                    for title, (info, links) in _unlisted_movies.items()]
        unlisted += [('show', title, info, eps, sorted(links))
                     for title, (info, eps, links) in _unlisted_shows.items()
                     if title not in symlinked_shows]
        for kind, title, info, eps, links in unlisted:
            attempt = self._rescan_unlisted_claim(kind, info['id'])
            if not attempt:
                continue
            arr = 'Sonarr' if kind == 'show' else 'Radarr'
            try:
                rescan = (info['client'].rescan_series if kind == 'show'
                          else info['client'].rescan_movie)
                ok = rescan(info['id'], media_title=title, cause='post_symlink_rescan')
            except Exception as e:
                ok = None
                logger.warning(f"[library] {arr} rescan failed for {title}: {e}")
            if not ok:
                self._unlisted_forget(kind, info['id'], attempt=attempt)
                continue
            (logger.info if attempt == 1 else logger.debug)(
                f"[library] {title!r} is linked but {arr} doesn't list it yet — "
                f"rescan requested")
            if attempt == 1:     # follow the first one up; later ones just recur
                _followups[(kind, title)] = {'kind': kind, 'client': info['client'],
                                             'id': info['id'], 'title': title,
                                             'eps': eps, 'links': links}
        self._start_import_followup(
            [it for it in _followups.values() if it.get('client') is not None])

    # Category names that indicate TV/show content
    _SHOW_CATEGORIES = {'shows', 'tv', 'anime', 'series', 'television'}
    @staticmethod
    def _is_internal_category(name):
        """Zurg virtual directories (``__all__``, ``__unplayable__``,
        v1.0.0's ``__downloads__``, ...) are dunder-named. They duplicate
        category content or aren't library content at all — and some 500
        on listing (``__downloads__``), which would flag every scan as
        truncated. Match the naming convention so new virtual dirs in
        future Zurg releases are skipped automatically."""
        return name.startswith('__') and name.endswith('__')

    def _refresh_mount_categories(self):
        """RC-refresh rclone's dir cache ahead of a FUSE scan.

        A recursive refresh of the mount root would walk into Zurg's
        virtual dirs too — and ``__downloads__`` (Zurg v1.0.0) 500s on
        listing, logging an rclone IO error + Zurg router errors every
        scan. Instead: refresh the root listing itself non-recursively
        (no virtual-dir contents are listed), then recurse only into the
        real categories. Mirrors ``_scan_mount``'s ``__all__`` fallback
        for category-less mounts. Skips the TorBox mount: it's enumerated
        via the mylist API, so a recursive PROPFIND walk over it is pure
        collateral and trips WebDAV listing rate-limits.
        """
        from utils.rclone_rc import refresh_dir
        from utils import boot_layout
        exclude = {boot_layout.torbox_mount_name()}
        refresh_dir('', recursive=False, exclude_mounts=exclude)
        try:
            with os.scandir(self._mount_path) as it:
                names = [e.name for e in it if e.is_dir(follow_symlinks=False)]
        except OSError:
            return
        cats = [n for n in names if not self._is_internal_category(n)]
        if not cats:
            cats = [n for n in names if n == '__all__']
        if cats:
            refresh_dir(sorted(cats), recursive=True, exclude_mounts=exclude)

    def _scan_mount(self, mount_path, deadline=None, source_debrid=None, flat_layout=False):
        """Scan all category directories on the mount and aggregate by title.

        Debrid mounts have one folder per torrent, so the same show appears
        many times (one per grabbed episode/season pack). This method collects
        episode IDs from every folder, then groups by normalized title so each
        show becomes a single entry with correct source_debrid badge.
        Movies are also deduplicated by title.

        ``source_debrid`` (plan 39 phase 4) tags every returned item with
        the provider name so the UI can distinguish RD from TB content.
        Defaults to the resolved primary debrid (AD-only and TB-only setups
        get the correct badge; pre-fix this was hard-coded to ``realdebrid``
        which mislabelled non-RD primaries).  The second pass over the alt
        mount explicitly passes ``source_debrid='torbox'``.

        ``flat_layout=True`` (plan 39 phase 4 follow-up) treats *mount_path*
        as a single category root — releases live directly under it with
        no ``shows/movies/anime/__all__`` subdivision.  This matches TorBox's
        WebDAV layout; Zurg-backed mounts (RD/AD) keep the categorized
        default.  Pre-fix this method assumed 2-level structure unconditionally,
        so TB scans iterated each release folder AS A CATEGORY and looked
        for sub-folders inside (finding only media files) — every TB show
        and movie except the few with internal subdirs was silently dropped.
        """
        if source_debrid is None:
            from utils.debrid_routing import resolve_primary
            source_debrid = resolve_primary() or 'realdebrid'
        from utils.blackhole import is_obfuscated_name as _is_obfuscated_name

        # Reset the per-scan truncation flag; set True below if the walk is
        # cut short (deadline or a listing error). The caller checks this to
        # avoid letting a partial scan drop titles.
        self._last_scan_mount_truncated = False

        if flat_layout:
            # Sentinel '' so the join below evaluates to ``mount_path`` itself.
            scan_dirs = ['']
            logger.debug(f"[library] Scanning flat mount root: {mount_path}")
        else:
            try:
                categories = []
                with os.scandir(mount_path) as it:
                    for entry in it:
                        if entry.is_dir(follow_symlinks=False):
                            categories.append(entry.name)
            except (PermissionError, OSError) as e:
                logger.warning(f"[library] Cannot list mount {mount_path}: {e}")
                self._last_scan_mount_truncated = True
                return [], []

            non_special = [c for c in categories if not self._is_internal_category(c)]
            scan_dirs = non_special if non_special else [c for c in categories if c == '__all__']

            if not scan_dirs:
                logger.warning("[library] No directories found on mount")
                return [], []

            logger.debug(f"[library] Scanning mount categories: {scan_dirs}")

        # Collect raw per-folder data
        show_groups = {}   # group key (normalized title, year-qualified for reboot families) -> {title, year, episodes, path}
        collision_bases = _show_collision_bases()
        movie_groups = {}  # normalized_title -> {title, year, path}
        timed_out = False

        for category in scan_dirs:
            cat_path = mount_path if flat_layout else os.path.join(mount_path, category)
            # Flat layout has no category hint; rely on per-folder episode
            # detection.  Categorized: 'shows'/'tv'/'anime' etc. pre-classify.
            category_is_shows = (not flat_layout) and category.lower() in self._SHOW_CATEGORIES
            try:
                with os.scandir(cat_path) as it:
                    for entry in it:
                        if deadline is not None and time.monotonic() > deadline:
                            logger.warning("[library] Timeout during mount scan")
                            timed_out = True
                            self._last_scan_mount_truncated = True
                            break
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        if entry.name.lower() in _SKIP_FOLDERS:
                            continue
                        if _is_obfuscated_name(entry.name):
                            logger.debug(
                                f"[library] Skipping obfuscated mount folder: {entry.name}"
                            )
                            continue
                        title, year = _parse_folder_name(entry.name)
                        if not title:
                            continue
                        title, year, episodes = _identify_release(
                            entry.name, title, year, _collect_episodes(entry.path))
                        is_show = len(episodes) > 0

                        # Plan 41 phase B.1 — folder-name TV-marker
                        # fallback.  On TB's flat layout the folder name
                        # often carries Sxx / Sxx-Syy / Season N markers
                        # without per-episode tags, and the files inside
                        # may not be cached yet (or got sanitised by the
                        # indexer to drop SxxExx).  ``_collect_episodes``
                        # returns empty in that case; without this
                        # fallback the entry buckets as a movie and
                        # cascades into wasted Radarr API calls + gap-
                        # fill searches that loop indefinitely.
                        #
                        # We flip ``is_show=True`` WITHOUT injecting
                        # synthetic episode entries — those would
                        # surface as "Episode 0" placeholders in the
                        # library UI's per-episode breakdown.  The
                        # show-entry bucket downstream gets a 0-episode
                        # show that the next scan cycle (after TB
                        # finishes caching) fills in with real
                        # ``SxxExx`` files; until then the Sonarr
                        # rescan trigger still fires correctly because
                        # it's keyed on title, not episode count.
                        if not is_show and _detect_tv_marker(entry.name):
                            is_show = True
                            logger.debug(
                                f"[library] Classifying {entry.name!r} as TV via "
                                f"folder-name marker (no SxxExx files found inside)"
                            )

                        if not is_show and category_is_shows:
                            # Zurg says show but no S##E## episodes found.
                            # Check top level AND immediate subdirs for
                            # recognized media extensions (.mkv, .mp4, etc.).
                            # Present → trust Zurg (anime/non-standard naming).
                            # Absent → demote to movie (BluRay disc rips have
                            # only .m2ts under BDMV/STREAM/, not in MEDIA_EXTENSIONS).
                            has_media = False
                            try:
                                with os.scandir(entry.path) as _it:
                                    for _f in _it:
                                        ext = os.path.splitext(_f.name)[1].lower()
                                        if ext in MEDIA_EXTENSIONS and (_f.is_file() or _f.is_symlink()):
                                            has_media = True
                                            break
                                        if not has_media and _f.is_dir(follow_symlinks=False):
                                            try:
                                                with os.scandir(_f.path) as _sub:
                                                    for _sf in _sub:
                                                        ext = os.path.splitext(_sf.name)[1].lower()
                                                        if ext in MEDIA_EXTENSIONS and (_sf.is_file() or _sf.is_symlink()):
                                                            has_media = True
                                                            break
                                            except OSError:
                                                pass
                                        if has_media:
                                            break
                            except OSError:
                                pass
                            if has_media:
                                is_show = True
                            else:
                                logger.debug("[library] Reclassifying '%s' as movie "
                                             "(Zurg shows/ but no recognizable media files)",
                                             entry.name)

                        if is_show:
                            # Tag episodes with per-season episode count so
                            # season packs are preferred over individual
                            # episode downloads. Per-season count ensures a
                            # high-quality S03 pack (20 eps) isn't beaten by
                            # a lower-quality S01-S08 mega-pack just because
                            # the mega-pack has more total files.
                            # On ties (equal per-season count), first-seen wins.
                            season_counts = {}
                            for ep_key in episodes:
                                season_counts[ep_key[0]] = season_counts.get(ep_key[0], 0) + 1
                            for ep_key in episodes:
                                episodes[ep_key]['_folder_ep_count'] = season_counts[ep_key[0]]

                            key, year = _show_group_key(
                                title, year, collision_bases, episodes)
                            _merge_show_group(show_groups, key, title, year, episodes, entry.path)
                        else:
                            key = _normalize_title(title)
                            if key not in movie_groups:
                                movie_groups[key] = {
                                    'title': title,
                                    'year': year,
                                    'path': entry.path,
                                }
                            elif _replaces_extras(movie_groups[key], entry.path):
                                movie_groups[key] = _extras_replacement(
                                    movie_groups[key], title, year, entry.path)
                            elif year and not movie_groups[key]['year']:
                                movie_groups[key]['year'] = year
                                movie_groups[key]['title'] = title
            except (PermissionError, OSError) as e:
                # A listing error mid-walk (e.g. a TorBox 429 surfacing as
                # 'couldn't list files') means the result is incomplete —
                # flag it so the caller doesn't treat partial data as the
                # full TB set and drop titles to "Wanted".
                #
                # Unlike the deadline branch this does NOT break: a categorized
                # (RD) mount may have several categories and a transient error
                # in one shouldn't abandon the others (best-effort scan). For
                # flat-layout (TB) there's a single category so continue vs.
                # break is moot, but the truncation flag still routes the TB
                # caller to the last-good fallback.
                logger.warning(f"[library] Cannot scan {cat_path}: {e}")
                self._last_scan_mount_truncated = True
            if timed_out:
                break

        # Convert aggregated groups to item lists
        movies = []
        for g in movie_groups.values():
            mq, msz = _get_movie_quality_from_folder(g['path'])
            movies.append({
                'title': g['title'],
                'year': g['year'],
                'source': 'debrid',
                'source_debrid': source_debrid,
                'type': 'movie',
                'seasons': 0,
                'episodes': 0,
                'path': g['path'],
                'quality': mq,
                'size_bytes': msz,
                'date_added': _get_folder_mtime(g['path']),
            })

        shows = []
        for key, g in show_groups.items():
            eps = g['episodes']
            unique_seasons = {s for s, _e in eps} if eps else set()
            item = {
                'title': g['title'],
                'year': g['year'],
                'source': 'debrid',
                'source_debrid': source_debrid,
                'type': 'show',
                'seasons': len(unique_seasons),
                'episodes': len(eps),
                '_episodes': eps,
                'path': g['path'],
                'date_added': _get_folder_mtime(g['path']),
            }
            _stamp_reboot_identity(item, key, collision_bases)
            shows.append(item)

        return movies, shows

    def _load_webdav_capability(self):
        """Pre-set `_webdav_unsupported` from the persisted capability cache.

        Skips the load (treats as fresh) on any of:
          * file missing or unreadable
          * size cap exceeded
          * not a valid JSON object
          * `webdav_unsupported` not truthy
          * `ts` missing, malformed, older than 7 days, or in the far future
            (clock skew safety: more than a day ahead is rejected)
          * `zurg_version` differs from the current `ZURG_VERSION` env var
        Any failure logs a warning but never takes the scanner offline —
        the worst-case is one extra Depth: infinity attempt next scan.
        """
        try:
            if not os.path.isfile(self._capabilities_path):
                return

            import json as _json
            # Open before sizing so the size check uses the same fd that
            # the read consumes — closes the TOCTOU window between
            # `getsize` and `open` and removes the prior `except OSError:
            # pass` fallthrough that could have allowed an unbounded read.
            # JSONDecodeError and UnicodeDecodeError both subclass
            # ValueError and are caught by the outer except.
            with open(self._capabilities_path, 'r', encoding='utf-8') as fh:
                size = os.fstat(fh.fileno()).st_size
                if size > _WEBDAV_CAPABILITY_MAX_BYTES:
                    logger.warning(
                        "[library] capability cache exceeds size cap, ignoring"
                    )
                    return
                raw = _json.load(fh)
            if not isinstance(raw, dict):
                return
            # Strict-bool: a hand-edited file containing the string "yes"
            # or "false" should NOT lock the scanner into FUSE mode.  Only
            # the canonical Python-bool True qualifies.
            if raw.get('webdav_unsupported') is not True:
                return
            ts = raw.get('ts')
            if not isinstance(ts, (int, float)):
                return
            age = time.time() - ts
            # Two distinct invalidation causes — split the messages so the
            # log surfaces clock-skew separately from genuine TTL expiry.
            if age > _WEBDAV_CAPABILITY_TTL_S:
                logger.info(
                    "[library] capability cache expired, re-evaluating Zurg PROPFIND support"
                )
                return
            if age < -86400:
                logger.warning(
                    "[library] capability cache has a future timestamp "
                    "(clock skew or tampering?), ignoring"
                )
                return
            recorded_version = raw.get('zurg_version')
            from utils import boot_layout   # the running Zurg's (applies at container start)
            current_version = boot_layout.setting_at_start('ZURG_VERSION') or None
            if recorded_version != current_version:
                logger.info(
                    f"[library] ZURG_VERSION changed ({recorded_version!r} -> "
                    f"{current_version!r}); invalidating capability cache"
                )
                return

            self._webdav_unsupported = True
            # Prior detection already surfaced the INFO message at the time
            # the cache was written; suppress a duplicate boot-time line.
            self._webdav_unsupported_logged = True
            logger.info(
                "[library] Loaded persisted Zurg capability: lacks recursive PROPFIND "
                "(skipping doomed Depth: infinity probes until cache expires)"
            )
        except (OSError, ValueError, TypeError) as e:
            logger.warning(f"[library] Could not load capability cache: {e}")

    def _persist_webdav_capability(self):
        """Atomic-write the capability cache after first detection.

        Best-effort: a write failure logs a warning and otherwise no-ops so
        a read-only `/config` (or quota-exhausted volume) can't fail the
        scan.  In-memory memoization still works for the rest of the
        process lifetime; the cost is one re-detection on next restart.
        """
        try:
            from utils.file_utils import atomic_write
            from utils import boot_layout   # the running Zurg's version
            import json as _json
            payload = {
                'webdav_unsupported': True,
                'ts': time.time(),
                'zurg_version': boot_layout.setting_at_start('ZURG_VERSION') or None,
            }
            with atomic_write(self._capabilities_path) as fh:
                _json.dump(payload, fh)
        except (OSError, ValueError, TypeError) as e:
            # Best-effort: filesystem errors (read-only /config, no
            # space, missing parent dir) and any future
            # serialization-shape change must not propagate out of the
            # detection path and turn a successful FUSE fallback into a
            # whole-scan failure.
            logger.warning(f"[library] Could not persist capability cache: {e}")

    def _load_persisted_cache(self):
        """Pre-populate ``_cache`` and the path indexes from disk.

        Mirrors ``_load_webdav_capability``'s posture: any validation
        failure leaves init state untouched (current behavior — fresh
        scan).  The size cap is checked via ``os.fstat`` on the open
        fd, not ``os.path.getsize``, to close the TOCTOU window between
        sizing and reading (carried forward from
        ``_load_webdav_capability``).

        On success ``_cache_time`` is set so the next ``get_data()``
        call still serves from the persisted cache, but a refresh is
        scheduled within roughly a minute to bring the on-disk
        snapshot up to date with the live mount.
        """
        try:
            if not os.path.isfile(self._library_cache_path):
                return

            import json as _json
            with open(self._library_cache_path, 'r', encoding='utf-8') as fh:
                size = os.fstat(fh.fileno()).st_size
                if size > _LIBRARY_CACHE_MAX_BYTES:
                    logger.warning(
                        "[library] cache file exceeds size cap, ignoring"
                    )
                    return
                envelope = _json.load(fh)

            result = _deserialize_cache_state(envelope)
            if result is None:
                logger.warning(
                    "[library] cache file failed validation, ignoring"
                )
                return

            cache, path_index, local_path_index, alias_norms = result
            unchecked = envelope.get('unchecked_releases')
            if isinstance(unchecked, list):
                _unchecked_releases.update(r for r in unchecked if isinstance(r, str))
            with self._lock:
                self._cache = cache
                # Mark the persisted view fresh so the first ``get_data()``
                # call after restart serves it immediately.  The scheduled
                # ``library_scan`` task triggers the next refresh on its
                # normal cadence; we don't need to pre-age cache_time to
                # force a sooner one (and the mount-absent branch's
                # ttl=10 makes any pre-aging fragile anyway).
                self._cache_time = time.monotonic()
            with self._path_lock:
                self._path_index = path_index
                self._local_path_index = local_path_index
                self._alias_norms = alias_norms

            logger.info(
                f"[library] Loaded persisted cache: "
                f"{len(cache.get('movies', []))} movies, "
                f"{len(cache.get('shows', []))} shows"
            )
        except (OSError, ValueError, TypeError) as e:
            logger.warning(f"[library] Could not load library cache: {e}")

    def _snapshot_indexes_for_persist(self):
        """Capture a coherent copy of the three index structures.

        Returned as ``(path_index, local_path_index, alias_norms)``
        snapshots — independent of any subsequent rebind by another
        scan thread.  Callers should invoke this *immediately* after
        ``_scan_read`` returns so the snapshot reflects the same scan
        whose ``data`` they are about to persist; the surrounding code
        is structured so concurrent scans rebind the live indexes via
        ``_path_lock`` without disturbing this captured view.
        """
        with self._path_lock:
            pi = dict(self._path_index)
            lpi = dict(self._local_path_index)
            an = {k: set(v) for k, v in self._alias_norms.items()}
        return pi, lpi, an

    def cloud_copy_unchecked(self, title, season=None, episodes=None):
        """Whether a cloud copy of the show's *episodes* (all when None) sits
        in a release whose numbers couldn't be checked: the local file may
        then be the only real copy."""
        norm = _normalize_title(title)
        with self._path_lock:
            norms = {norm} | set(self._alias_norms.get(norm, ()))
            index = {k: p for k, p in self._path_index.items()
                     if _norm_accepted(k[0], norms) and (episodes is None or (k[1] == season and k[2] in episodes))}
        return bool(_unchecked_shows(index))

    def _persist_cache(self, cache, path_index, local_path_index, alias_norms):
        """Atomic-write the library cache + indexes after a scan.

        ``path_index`` / ``local_path_index`` / ``alias_norms`` must be
        callee-owned snapshots — typically captured via
        ``_snapshot_indexes_for_persist`` immediately after the scan
        that produced ``cache``, so the on-disk envelope pairs the same
        scan's cache and indexes.  (A residual microsecond race exists
        between ``_scan_read`` returning and the snapshot-capture call;
        it can only mismatch when two scans complete in interleaved
        order, which is rare and bounded by the scheduler cadence
        refreshing the persisted view on every cycle.)

        Best-effort: a write failure logs a warning but never propagates
        out of the scan path (read-only ``/config``, quota exhaustion,
        or a future change adding a non-serializable field would
        otherwise turn a successful scan into a failed one).
        """
        # Tolerate partially-constructed instances (e.g. unit-test scanners
        # built via ``LibraryScanner.__new__``) that skipped __init__ and
        # therefore lack the path attribute.  No-op rather than raise.
        if not getattr(self, '_library_cache_path', None):
            return
        try:
            from utils.file_utils import atomic_write
            import json as _json
            envelope = _serialize_cache_state(
                cache, path_index, local_path_index, alias_norms
            )
            envelope['unchecked_releases'] = sorted(_unchecked_releases.copy())
            with atomic_write(self._library_cache_path) as fh:
                _json.dump(envelope, fh)
        except (OSError, ValueError, TypeError) as e:
            logger.warning(f"[library] Could not persist library cache: {e}")

    def _webdav_scan_mount(self, deadline=None):
        """Scan the debrid mount via WebDAV PROPFIND directly to Zurg.

        Bypasses FUSE/rclone to avoid hundreds of kernel round-trips.
        Returns (movies, shows) in the same format as _scan_mount().

        Raises Exception on any failure so the caller can fall back to FUSE.
        """
        # Memoized: Zurg already proved it doesn't honor Depth: infinity on a
        # prior scan.  Skip the PROPFIND round-trip entirely.
        if self._webdav_unsupported:
            raise _WebDAVUnsupportedError(
                "Zurg lacks recursive PROPFIND (memoized)"
            )

        from utils.webdav import propfind
        from utils.blackhole import is_obfuscated_name as _is_obfuscated_name

        zurg_url = _discover_zurg_url(self._mount_path)
        if not zurg_url:
            raise RuntimeError("Cannot discover Zurg URL for WebDAV scan")

        auth = _get_zurg_auth()
        base_dav = f"{zurg_url}/dav/"
        remaining = max(5, int(deadline - time.monotonic())) if deadline else 30

        # Step 1: List categories (mirrors _scan_mount's category selection)
        entries = propfind(base_dav, depth=1, auth=auth, timeout=min(remaining, 10))
        # Skip the root directory itself — its href may be '/', '/dav/', or empty
        _root_hrefs = {'/', '/dav/', '/dav', ''}
        all_cats = []
        for e in entries:
            if e['is_collection'] and e['name'] and e['href'].rstrip('/') not in _root_hrefs:
                all_cats.append(e['name'])

        non_special = [c for c in all_cats if not self._is_internal_category(c)]
        scan_cats = non_special if non_special else [c for c in all_cats if c == '__all__']
        if not scan_cats:
            logger.warning("[library] WebDAV: no scannable categories found")
            return [], []

        logger.debug(f"[library] WebDAV scanning categories: {scan_cats}")

        # Step 2: PROPFIND each category with depth infinity
        show_groups = {}
        movie_groups = {}
        collision_bases = _show_collision_bases()

        # Aggregate detection state — only conclude that Zurg lacks recursive
        # PROPFIND if EVERY category that returned folders returned zero
        # files.  A single quirky empty category (e.g. partial torrents,
        # zero-content folders) shouldn't tar a working Zurg instance into
        # a 7-day FUSE-only lockout.
        empty_categories = []         # [(name, folder_count), ...]
        any_files_seen = False
        scan_completed = True         # cleared if we break out on deadline

        for category in scan_cats:
            if deadline and time.monotonic() > deadline:
                logger.warning("[library] WebDAV: deadline reached, skipping remaining categories")
                scan_completed = False
                break

            cat_url = f"{zurg_url}/dav/{urllib_quote(category, safe='')}/"
            remaining = max(5, int(deadline - time.monotonic())) if deadline else 30
            cat_is_shows = category.lower() in self._SHOW_CATEGORIES

            try:
                cat_entries = propfind(cat_url, depth='infinity', auth=auth,
                                       timeout=min(remaining, 25))
            except Exception as e:
                logger.warning(f"[library] WebDAV PROPFIND failed for {category}, skipping: {e}")
                continue

            # Group entries by torrent folder.
            # Hrefs are already URL-decoded by webdav.propfind().
            # Zurg may return absolute (/dav/movies/...) or relative (folder/file)
            # hrefs — normalise both to a relative path below the category.
            cat_prefix = f"/dav/{category}/"
            cat_prefix_short = f"/{category}/"
            folders = {}

            for entry in cat_entries:
                href = entry['href']
                if href.startswith(cat_prefix):
                    rel = href[len(cat_prefix):]
                elif href.startswith(cat_prefix_short):
                    rel = href[len(cat_prefix_short):]
                elif not href.startswith('/'):
                    # Relative href (bare folder/file path)
                    rel = href
                else:
                    continue
                rel = rel.rstrip('/')
                if not rel:
                    continue  # category dir itself

                parts = rel.split('/')
                folder_name = parts[0]
                if folder_name.lower() in _SKIP_FOLDERS:
                    continue
                if _is_obfuscated_name(folder_name):
                    continue

                if folder_name not in folders:
                    folders[folder_name] = {'files': [], 'season_files': {}}

                if entry['is_collection']:
                    continue  # skip directory entries, we only need files

                mount_path = self._mount_path_for(category, rel)
                if not mount_path:
                    continue
                if len(parts) == 2:
                    # File directly in torrent folder: folder/file.mkv
                    folders[folder_name]['files'].append(
                        (parts[1], entry['size'], mount_path)
                    )
                elif len(parts) == 3:
                    # File in subfolder: folder/Season 1/S01E01.mkv
                    folders[folder_name]['season_files'].setdefault(parts[1], []).append(
                        (parts[2], entry['size'], mount_path)
                    )
                else:
                    _note_deep_media(folders[folder_name], parts[1:])

            cat_has_files = any(
                contents['files'] or contents['season_files']
                for contents in folders.values()
            )
            if folders and not cat_has_files:
                # This category looks like the "Zurg doesn't recurse"
                # signature, but defer the verdict until all categories
                # have been scanned.  Skip processing — empty folders
                # would mis-classify in the downstream loop (shows could
                # be reclassified as movies, etc.) and we have no real
                # data for them anyway.
                empty_categories.append((category, len(folders)))
                continue
            if cat_has_files:
                any_files_seen = True

            # Step 3: Process folders into show_groups / movie_groups
            for folder_name, contents in folders.items():
                title, year = _parse_folder_name(folder_name)
                if not title:
                    continue

                title, year, episodes = _identify_release(
                    folder_name, title, year,
                    self._collect_episodes_from_webdav(contents, folder_name))
                is_show = len(episodes) > 0
                if not is_show and cat_is_shows:
                    has_media = any(
                        os.path.splitext(fn)[1].lower() in MEDIA_EXTENSIONS
                        for fn, _sz, _p in contents.get('files', [])
                    ) or any(
                        os.path.splitext(fn)[1].lower() in MEDIA_EXTENSIONS
                        for files in contents.get('season_files', {}).values()
                        for fn, _sz, _p in files
                    )
                    if has_media:
                        is_show = True
                    else:
                        logger.debug("[library] Reclassifying '%s' as movie "
                                     "(Zurg shows/ but no recognizable media files)",
                                     folder_name)

                if is_show:
                    season_counts = {}
                    for ep_key in episodes:
                        season_counts[ep_key[0]] = season_counts.get(ep_key[0], 0) + 1
                    for ep_key in episodes:
                        episodes[ep_key]['_folder_ep_count'] = season_counts[ep_key[0]]

                    key, year = _show_group_key(
                        title, year, collision_bases, episodes)
                    _merge_show_group(
                        show_groups, key, title, year, episodes,
                        os.path.join(self._mount_path, category, folder_name),
                    )
                else:
                    key = _normalize_title(title)
                    path = os.path.join(self._mount_path, category, folder_name)
                    if key not in movie_groups:
                        movie_groups[key] = {
                            'title': title,
                            'year': year,
                            'path': path,
                            '_contents': contents,
                        }
                    elif _replaces_extras(movie_groups[key], path):
                        movie_groups[key] = dict(
                            _extras_replacement(movie_groups[key], title, year, path),
                            _contents=contents)
                    elif year and not movie_groups[key]['year']:
                        movie_groups[key]['year'] = year
                        movie_groups[key]['title'] = title

        # Post-loop verdict on Zurg's recursive-PROPFIND support.  Only
        # memoize "unsupported" if the scan completed AND no category
        # produced any files AND at least one category returned folders.
        # The scan-completed gate prevents a deadline-induced partial
        # scan from poisoning the memoization.
        if scan_completed and empty_categories and not any_files_seen:
            self._webdav_unsupported = True
            self._persist_webdav_capability()
            cat_summary = ', '.join(f'{c}({n})' for c, n in empty_categories)
            raise _WebDAVUnsupportedError(
                f"WebDAV depth-infinity returned folders but 0 files for [{cat_summary}] "
                f"— Zurg likely does not support recursive PROPFIND"
            )
        if empty_categories and any_files_seen:
            # Some categories work, others have folders but no files.
            # Likely a quirk in those categories (zero-content torrents,
            # mid-download placeholders) rather than a Zurg-wide
            # capability issue.  Log for diagnosability and continue
            # with the categories that did return data.
            cat_summary = ', '.join(f'{c}({n})' for c, n in empty_categories)
            logger.info(
                f"[library] WebDAV: skipped categories with folders-but-no-files "
                f"[{cat_summary}] (other categories returned files, so Zurg "
                f"recursion works — not memoizing as unsupported)"
            )

        # Convert to output format (same as _scan_mount)
        # Note: date_added is 0 for WebDAV-scanned items because calling
        # _get_folder_mtime() would issue FUSE stat calls, defeating the
        # purpose of the WebDAV bypass.  FUSE-based scans populate real
        # mtimes; WebDAV items fall back to sort-bottom for "Newest Added".
        movies = []
        for g in movie_groups.values():
            mq, msz = _get_movie_quality_from_webdav(g.get('_contents', {}))
            movies.append({
                'title': g['title'],
                'year': g['year'],
                'source': 'debrid',
                'type': 'movie',
                'seasons': 0,
                'episodes': 0,
                'path': g['path'],
                'quality': mq,
                'size_bytes': msz,
                'date_added': 0,
            })

        shows = []
        for key, g in show_groups.items():
            eps = g['episodes']
            unique_seasons = {s for s, _e in eps} if eps else set()
            item = {
                'title': g['title'],
                'year': g['year'],
                'source': 'debrid',
                'type': 'show',
                'seasons': len(unique_seasons),
                'episodes': len(eps),
                '_episodes': eps,
                'path': g['path'],
                'date_added': 0,
            }
            _stamp_reboot_identity(item, key, collision_bases)
            shows.append(item)

        return movies, shows

    def _mount_path_for(self, category, rel_path):
        """Translate a WebDAV relative path to a FUSE mount path."""
        result = os.path.normpath(os.path.join(self._mount_path, category, rel_path))
        # Guard against path traversal via ".." in crafted hrefs
        cat_root = os.path.normpath(os.path.join(self._mount_path, category))
        if not result.startswith(cat_root + os.sep) and result != cat_root:
            return None
        return result

    @staticmethod
    def _collect_episodes_from_webdav(contents, folder_name=''):
        """Extract episodes from WebDAV folder contents.

        Mirrors _collect_episodes() logic but works on pre-parsed WebDAV data
        instead of os.scandir, same-show subfolders and their blocking rules
        included (``_same_show_subdir_episodes``; ``deep_media`` is the
        bucket's flag for video nested too deep to bucket). `folder_name` is the release folder basename
        so each episode can be traced back to the torrent it came from (used
        by the per-episode block action to blocklist the source release).
        """
        episodes = {}

        # Check season subdirectories
        same_show = []
        foreign = bool(contents.get('deep_media'))
        for season_dir, files in contents.get('season_files', {}).items():
            season_match = _match_season_dir(season_dir)
            if not season_match:
                if _same_show_subdir(season_dir, folder_name):
                    same_show.append((season_dir, files))
                elif _foreign_subdir(season_dir, files):
                    foreign = True
                continue
            season_num = int(season_match.group(1))
            for fname, fsize, fpath in files:
                ext = os.path.splitext(fname)[1].lower()
                if ext not in MEDIA_EXTENSIONS:
                    continue
                ep_match = _EPISODE_ID_PATTERN.search(fname)
                if ep_match:
                    key = (int(ep_match.group(1)), int(ep_match.group(2)))
                else:
                    key = (season_num, len(episodes) + 1000)
                episodes[key] = {'file': fname, 'path': fpath, 'size_bytes': fsize, 'folder': folder_name}

        # Check flat files in folder root
        for fname, fsize, fpath in contents.get('files', []):
            ext = os.path.splitext(fname)[1].lower()
            if ext in MEDIA_EXTENSIONS:
                ep_match = _EPISODE_ID_PATTERN.search(fname)
                if ep_match:
                    key = (int(ep_match.group(1)), int(ep_match.group(2)))
                    episodes[key] = {'file': fname, 'path': fpath, 'size_bytes': fsize, 'folder': folder_name}

        if not foreign:
            for key, info in _same_show_subdir_episodes(same_show, folder_name).items():
                episodes.setdefault(key, info)
        return episodes

    def _scan_torbox_via_api(self, tb_mount):
        """Enumerate TorBox library content via the mylist API.

        Replaces the throttled per-folder FUSE walk (``_scan_mount(
        flat_layout=True)``): that walk issued thousands of scandir/stat
        calls over a 5-tps rclone mount and contended with real content
        downloads, producing 429 storms that occasionally abandoned an
        in-flight download.  ``mylist`` returns the whole account (folder
        names + per-file paths/sizes) in a few paged HTTP calls, so enumeration
        costs zero FUSE ops.  The FUSE mount is still required for symlink
        TARGETS (real file access) — only enumeration moves to the API.

        Returns ``(movies, shows)`` in ``_scan_mount`` output shape.  Sets
        ``self._last_scan_mount_truncated`` True (so the caller falls back
        to its last-good TB baseline instead of dropping titles to
        "Wanted") only when the API call FAILS — i.e. ``list_torbox_torrents``
        returns ``None``.  An empty account (``[]``) is a complete,
        authoritative zero-item scan and is NOT treated as incomplete.
        """
        self._last_scan_mount_truncated = False

        from base import load_secret_or_env
        from utils import search
        from utils.blackhole import is_obfuscated_name as _is_obfuscated_name

        api_key = load_secret_or_env('torbox_api_key')
        if not api_key:
            self._last_scan_mount_truncated = True
            return [], []

        # TORBOX_SCAN_TIMEOUT was the old FUSE-walk deadline; it now caps the
        # mylist calls instead, per page (read live from os.environ so a
        # SIGHUP-less UI change applies next scan).  Floor at 10s — a healthy
        # mylist responds in seconds, but a large account over a slow link
        # shouldn't spuriously fail and drop TB to the last-good fallback.
        try:
            tb_timeout = max(int(os.environ.get('TORBOX_SCAN_TIMEOUT', '180')), 10)
        except (ValueError, TypeError):
            tb_timeout = 180
        torrents = search.list_torbox_torrents(api_key, timeout=tb_timeout)
        if torrents is None:
            logger.warning("[library] TB mylist API call failed; treating "
                           "TB scan as incomplete (will fall back to last-good)")
            self._last_scan_mount_truncated = True
            return [], []

        # Build the per-folder structure _collect_episodes_from_webdav
        # expects: folder name -> {'files': [(fname, size, path)],
        # 'season_files': {subdir: [(fname, size, path)]}}.
        #
        # CRITICAL: the on-disk folder is the FIRST path component of each
        # file's mylist ``name`` — NOT the torrent-level ``name``.  rclone
        # lays files out at <mount>/<files[].name>, where files[].name is the
        # ORIGINAL torrent path (e.g. "Tulsa.King.S02.../ep.mkv").  The
        # entry-level ``name`` is a SANITIZED display string (spaces for dots,
        # truncated, & -> and) that matches the on-disk folder for only ~20%
        # of torrents (live: 102/490).  Keying paths off it would synthesize
        # non-existent targets for ~80% of TB content.  Deriving the folder
        # from the file path matches the live mount for 485/490 entries
        # (1717/1749 files); the handful of stragglers are unicode/special-
        # char folders rclone renames, which a FUSE walk wouldn't serve either.
        folders = {}
        folder_created = {}
        # Torrents in the TorBox fast lane (utils/fast_lane.py) are linked
        # through its mount, in TorBox's WebDAV spelling, until switch-back.
        fast_mount = self._discover_fast_lane_mount(tb_mount)
        fast_folders = {}
        if fast_mount:
            from utils import fast_lane

        def _folder_path(folder_name):
            fast = fast_folders.get(folder_name)
            return os.path.join(fast_mount, fast) if fast else os.path.join(tb_mount, folder_name)
        dead_rows = 0
        for t in torrents:
            # list_torbox_torrents normalizes its output, but guard defensively
            # so one malformed entry degrades to a skip rather than raising and
            # aborting the whole scan (which would lose all genuinely-new TB
            # content for the cycle by tripping the last-good fallback).
            if not isinstance(t, dict):
                continue
            # Finished but no longer present = TorBox expired it or it was
            # reported missing: still in mylist, gone from the mount.  Indexed,
            # its files could outrank a live copy of the same episode (a dead
            # season-sized torrent beats a live pack) and never link.  A row
            # still caching (not finished) stays: it lands on the mount soon.
            if t.get('download_finished') is True and t.get('download_present') is False:
                dead_rows += 1
                continue
            created = _parse_tb_timestamp(t.get('created_at'))
            files = t.get('files')
            if not isinstance(files, list):
                continue
            for f in files:
                if not isinstance(f, dict):
                    continue
                frel = f.get('name')
                if not isinstance(frel, str) or not frel:
                    continue
                # Split into clean path components: drop empties (so a "//"
                # can't reintroduce an absolute component that os.path.join
                # would treat as a new root and escape the mount) and reject
                # any ".." traversal. The synthesized path is rebuilt from the
                # cleaned components, so it always stays under <tb_mount> and
                # _resolve_symlink_target can map it back to the TB symlink
                # base; nothing can point outside the TB mount.
                parts = [p for p in frel.split('/') if p]
                if '..' in parts:
                    continue
                # A bare file at the mount root (no torrent folder) can't be
                # classified into a title dir; the old FUSE walk only
                # enumerated top-level DIRS, so skip to match its behavior.
                if len(parts) < 2:
                    continue
                folder_name = parts[0]
                if _is_obfuscated_name(folder_name):
                    logger.debug(
                        f"[library] Skipping obfuscated TB folder: {folder_name}"
                    )
                    continue
                subparts = parts[1:]
                size = f.get('size', 0)
                if not isinstance(size, int) or size < 0:
                    size = 0
                synth_path = os.path.join(tb_mount, *parts)
                if fast_mount:
                    if folder_name not in fast_folders:
                        fast_folders[folder_name] = fast_lane.registered_folder(folder_name)
                    if fast_folders[folder_name]:
                        synth_path = _fast_lane_synth_path(
                            fast_mount, fast_folders[folder_name], subparts)
                        if synth_path is None:
                            continue
                bucket = folders.setdefault(
                    folder_name, {'files': [], 'season_files': {}})
                folder_created[folder_name] = max(
                    folder_created.get(folder_name, 0), created)
                if len(subparts) == 1:
                    bucket['files'].append((subparts[0], size, synth_path))
                elif len(subparts) == 2:
                    bucket['season_files'].setdefault(subparts[0], []).append(
                        (subparts[1], size, synth_path)
                    )
                else:
                    # Deeper nesting isn't bucketed — mirrors
                    # _webdav_scan_mount, which only buckets 2- and 3-level
                    # paths — but is remembered (_note_deep_media).
                    _note_deep_media(bucket, subparts)

        if dead_rows:
            finished_rows = sum(1 for t in torrents if isinstance(t, dict)
                                and t.get('download_finished') is True)
            # A handful of expired torrents is normal (prod: 24 of 1,633).
            # Most of the account at once is a TorBox reply to distrust, not
            # a mass expiry: keep the last good listing rather than send
            # every TorBox title to Wanted.
            if dead_rows > _TB_DEAD_ROWS_TRUST_FLOOR and dead_rows * 2 > finished_rows:
                logger.warning(
                    f"[library] TB mylist says {dead_rows} of {finished_rows} finished "
                    f"torrents are no longer present; treating the TB scan as "
                    f"incomplete (will fall back to last-good)")
                self._last_scan_mount_truncated = True
                return [], []
            logger.info(f"[library] TB scan: left out {dead_rows} torrent(s) TorBox "
                        f"no longer holds (expired or reported missing)")

        show_groups = {}
        movie_groups = {}
        collision_bases = _show_collision_bases()
        for folder_name, contents in folders.items():
            title, year = _parse_folder_name(folder_name)
            if not title:
                continue
            title, year, episodes = _identify_release(
                folder_name, title, year,
                self._collect_episodes_from_webdav(contents, folder_name))
            is_show = len(episodes) > 0
            # Flat-layout TV-marker fallback (mirrors _scan_mount): a season
            # pack still caching on TB carries the marker in its folder name
            # but has no SxxExx files yet.  Flip to show WITHOUT injecting
            # synthetic episodes; the next scan fills in real files.
            if not is_show and _detect_tv_marker(folder_name):
                is_show = True
            created = folder_created.get(folder_name, 0)
            if is_show:
                season_counts = {}
                for ep_key in episodes:
                    season_counts[ep_key[0]] = season_counts.get(ep_key[0], 0) + 1
                for ep_key in episodes:
                    episodes[ep_key]['_folder_ep_count'] = season_counts[ep_key[0]]
                key, year = _show_group_key(
                    title, year, collision_bases, episodes)
                _merge_show_group(show_groups, key, title, year, episodes,
                                  _folder_path(folder_name))
                g = show_groups[key]
                if created > g.get('date_added', 0):
                    g['date_added'] = created
            else:
                key = _normalize_title(title)
                path = _folder_path(folder_name)
                if key not in movie_groups:
                    movie_groups[key] = {
                        'title': title,
                        'year': year,
                        'path': path,
                        'date_added': created,
                        '_contents': contents,
                    }
                elif _replaces_extras(movie_groups[key], path):
                    movie_groups[key] = dict(
                        _extras_replacement(movie_groups[key], title, year, path),
                        date_added=max(created, movie_groups[key].get('date_added', 0)),
                        _contents=contents)
                else:
                    if year and not movie_groups[key]['year']:
                        movie_groups[key]['year'] = year
                        movie_groups[key]['title'] = title
                    if created > movie_groups[key].get('date_added', 0):
                        movie_groups[key]['date_added'] = created

        movies = []
        for g in movie_groups.values():
            mq, msz = _get_movie_quality_from_webdav(g.get('_contents', {}))
            movies.append({
                'title': g['title'],
                'year': g['year'],
                'source': 'debrid',
                'source_debrid': 'torbox',
                'type': 'movie',
                'seasons': 0,
                'episodes': 0,
                'path': g['path'],
                'quality': mq,
                'size_bytes': msz,
                'date_added': g.get('date_added', 0),
            })

        shows = []
        for key, g in show_groups.items():
            eps = g['episodes']
            unique_seasons = {s for s, _e in eps} if eps else set()
            item = {
                'title': g['title'],
                'year': g['year'],
                'source': 'debrid',
                'source_debrid': 'torbox',
                'type': 'show',
                'seasons': len(unique_seasons),
                'episodes': len(eps),
                '_episodes': eps,
                'path': g['path'],
                'date_added': g.get('date_added', 0),
            }
            _stamp_reboot_identity(item, key, collision_bases)
            shows.append(item)

        logger.debug(
            f"[library] TB API scan: {len(torrents)} torrents → "
            f"{len(movies)} movies, {len(shows)} shows"
        )
        return movies, shows

    def _scan_local_movies(self):
        items = []
        if not self._local_movies_path:
            return items
        if not os.path.isdir(self._local_movies_path):
            logger.warning(f"[library] Local movies path not found: {self._local_movies_path}")
            return items
        symlink_prefixes = _all_debrid_symlink_prefixes()
        from utils.blackhole import is_obfuscated_name as _is_obfuscated_name
        try:
            with os.scandir(self._local_movies_path) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    # Skip known non-media folders before any I/O
                    if entry.name.lower() in _SKIP_FOLDERS:
                        continue
                    if _is_obfuscated_name(entry.name):
                        continue
                    # Skip folders that only contain debrid symlinks
                    if symlink_prefixes and self._is_debrid_symlink_dir(entry.path, symlink_prefixes):
                        continue
                    # Skip folders with no media files — these are either empty
                    # Radarr placeholders or dirs whose symlinks were deleted.
                    # Classifying them as local would block symlink recreation.
                    if not self._has_media_files(entry.path):
                        continue
                    title, year = _parse_folder_name(entry.name)
                    if not title:
                        continue
                    mq, msz = _get_movie_quality_from_folder(entry.path)
                    items.append({
                        'title': title,
                        'year': year,
                        'source': 'local',
                        'type': 'movie',
                        'seasons': 0,
                        'episodes': 0,
                        'path': entry.path,
                        'quality': mq,
                        'size_bytes': msz,
                        'date_added': _get_folder_mtime(entry.path),
                    })
        except (PermissionError, OSError) as e:
            logger.warning(f"[library] Cannot scan local movies: {e}")
        return items

    @staticmethod
    def _is_debrid_symlink_dir(path, symlink_prefixes):
        """Check if a directory contains only debrid symlinks (no real media files).

        ``symlink_prefixes`` is a tuple of trailing-``os.sep``-terminated
        prefixes — one per configured debrid target base.  A symlink whose
        target starts with ANY of them counts as a debrid symlink; a symlink
        targeting an unknown path counts as non-debrid and disqualifies the
        whole dir.  Plan 39: dual-debrid setups have a separate prefix for
        each provider; checking only one would misclassify the other.

        Only considers media-extension files. Non-media files (.nfo, .srt, .jpg)
        are ignored so Radarr metadata doesn't cause false local classification.
        Returns False for empty directories.
        """
        if not symlink_prefixes:
            return False
        has_debrid_symlink = False
        try:
            with os.scandir(path) as it:
                for f in it:
                    ext = os.path.splitext(f.name)[1].lower()
                    if ext not in MEDIA_EXTENSIONS:
                        continue
                    if f.is_symlink():
                        target = os.readlink(f.path)
                        if not any(target.startswith(p) for p in symlink_prefixes):
                            return False  # symlink to non-debrid location
                        has_debrid_symlink = True
                    elif f.is_file(follow_symlinks=False):
                        return False  # real media file = genuine local content
        except OSError:
            return False
        return has_debrid_symlink  # False for empty dirs

    @staticmethod
    def _has_media_files(path):
        """Check if a directory contains at least one *resolving* media file.

        Used to avoid classifying metadata-only directories (leftover .nfo/.jpg
        from Radarr after symlinks were deleted) as genuine local content.

        A symlink counts only if it RESOLVES: a dangling video symlink (target
        gone, or pointing outside every configured debrid base after a target-
        base rename) is morally identical to a deleted symlink — counting it as
        local would inflate the recovery metric and hide the title from
        "Wanted", blocking symlink recreation. Real files short-circuit before
        any deref so a live mount isn't stat'd unnecessarily.
        """
        try:
            with os.scandir(path) as it:
                for f in it:
                    ext = os.path.splitext(f.name)[1].lower()
                    if ext not in MEDIA_EXTENSIONS:
                        continue
                    if f.is_file(follow_symlinks=False):
                        return True
                    if f.is_symlink() and os.path.exists(f.path):
                        return True
        except OSError:
            pass
        return False

    @staticmethod
    def _is_debrid_symlink_only(path, symlink_prefixes):
        """Check if a show directory tree contains only debrid symlinks (no real media files).

        ``symlink_prefixes`` is a tuple of debrid-target prefixes (one per
        configured debrid).  See ``_is_debrid_symlink_dir`` for the dual-debrid
        rationale — the same single-prefix bug applied here, mis-bucketing
        TB-routed show folders as local TV (and, when the show name collided
        with a movie folder, surfacing as a movie card in the library UI).

        Walks into Season subdirectories to check episode files. Non-media files
        are ignored. Returns False for empty directories.
        """
        if not symlink_prefixes:
            return False
        has_any_media = False
        try:
            with os.scandir(path) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False):
                        # Check inside Season dirs
                        try:
                            with os.scandir(entry.path) as season_it:
                                for f in season_it:
                                    ext = os.path.splitext(f.name)[1].lower()
                                    if ext not in MEDIA_EXTENSIONS:
                                        continue
                                    has_any_media = True
                                    if f.is_symlink():
                                        target = os.readlink(f.path)
                                        if not any(target.startswith(p) for p in symlink_prefixes):
                                            return False
                                    elif f.is_file(follow_symlinks=False):
                                        return False  # real file
                        except OSError:
                            pass
                    elif entry.is_symlink():
                        ext = os.path.splitext(entry.name)[1].lower()
                        if ext in MEDIA_EXTENSIONS:
                            has_any_media = True
                            target = os.readlink(entry.path)
                            if not any(target.startswith(p) for p in symlink_prefixes):
                                return False
                    elif entry.is_file(follow_symlinks=False):
                        ext = os.path.splitext(entry.name)[1].lower()
                        if ext in MEDIA_EXTENSIONS:
                            return False  # real file
        except OSError:
            return False
        return has_any_media  # only True if we found media and all were debrid symlinks

    def _scan_local_shows(self):
        items = []
        if not self._local_tv_path:
            return items
        if not os.path.isdir(self._local_tv_path):
            logger.warning(f"[library] Local TV path not found: {self._local_tv_path}")
            return items
        symlink_prefixes = _all_debrid_symlink_prefixes()
        from utils.blackhole import is_obfuscated_name as _is_obfuscated_name
        collision_bases = _show_collision_bases()
        try:
            with os.scandir(self._local_tv_path) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    # Skip known non-media folders before any I/O
                    if entry.name.lower() in _SKIP_FOLDERS:
                        continue
                    if _is_obfuscated_name(entry.name):
                        continue
                    # Skip show folders that are entirely debrid symlinks
                    if symlink_prefixes and self._is_debrid_symlink_only(entry.path, symlink_prefixes):
                        continue
                    title, year = _parse_folder_name(entry.name)
                    if not title:
                        continue
                    eps = _by_own_numbers(_collect_episodes(entry.path))
                    if eps:
                        key, year = _show_group_key(
                            title, year, collision_bases, eps)
                        unique_seasons = {s for s, _e in eps}
                        item = {
                            'title': title,
                            'year': year,
                            'source': 'local',
                            'type': 'show',
                            'seasons': len(unique_seasons),
                            'episodes': len(eps),
                            '_episodes': eps,
                            'path': entry.path,
                            'date_added': _get_folder_mtime(entry.path),
                        }
                        _stamp_reboot_identity(item, key, collision_bases)
                        items.append(item)
                    else:
                        # Fallback for shows without parseable episode patterns
                        seasons, ep_count = _count_show_content(entry.path)
                        # Skip dirs with no media files — empty placeholders
                        # or dirs whose symlinks were deleted
                        if ep_count == 0:
                            continue
                        key, year = _show_group_key(
                            title, year, collision_bases, {})
                        item = {
                            'title': title,
                            'year': year,
                            'source': 'local',
                            'type': 'show',
                            'seasons': seasons,
                            'episodes': ep_count,
                            '_episodes': {},
                            'path': entry.path,
                            'date_added': _get_folder_mtime(entry.path),
                        }
                        _stamp_reboot_identity(item, key, collision_bases)
                        items.append(item)
        except (PermissionError, OSError) as e:
            logger.warning(f"[library] Cannot scan local TV: {e}")
        return items


def remove_title_symlinks(title, media_type, year=None):
    """Remove local library symlinks for a deleted title.

    Walks the appropriate local library directory (TV or movies), finds
    the folder whose parsed title matches *title* (normalized comparison),
    and removes it only if every file inside is a symlink (no real files).

    Also checks BLACKHOLE_COMPLETED_DIR for leftover release symlinks.

    Matching uses ``_normalize_title`` only (no ``_norm_for_matching`` or
    TMDB ID fallback) for safety — titles that only match via TMDB alias
    (e.g. debrid name differs from arr name) may leave orphaned dirs.

    Returns list of directory paths that were removed.
    """
    norm_target = _normalize_title(title)
    removed = []

    if media_type == 'show':
        lib_path = os.environ.get('BLACKHOLE_LOCAL_LIBRARY_TV', '').strip()
    else:
        lib_path = os.environ.get('BLACKHOLE_LOCAL_LIBRARY_MOVIES', '').strip()

    # Remove from local library
    if lib_path and os.path.isdir(lib_path):
        try:
            with os.scandir(lib_path) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    parsed_title, parsed_year = _parse_folder_name(entry.name)
                    if not parsed_title:
                        continue
                    if _normalize_title(parsed_title) != norm_target:
                        continue
                    # Year guard: if both sides have a year, they must agree
                    if year is not None and parsed_year is not None and year != parsed_year:
                        continue
                    # Safety: only remove if non-empty and all files are symlinks
                    if _dir_contains_only_symlinks(entry.path):
                        try:
                            shutil.rmtree(entry.path)
                            logger.info(f"[cleanup] Removed symlink directory: {entry.path}")
                            removed.append(entry.path)
                        except OSError as e:
                            logger.warning(f"[cleanup] Failed to remove {entry.path}: {e}")
                    else:
                        logger.info(f"[cleanup] Skipping {entry.path} — contains real files or is empty")
        except (PermissionError, OSError) as e:
            logger.warning(f"[cleanup] Cannot scan {lib_path}: {e}")

    # Remove from completed dir — handles both flat and labeled layouts
    # via iter_release_dirs. Under labeled mode, the same release title
    # may exist under multiple labels (e.g. sonarr/ and radarr/); we
    # remove it everywhere it matches.
    completed_dir = completed_dir_from_env()
    if completed_dir and os.path.isdir(completed_dir):
        try:
            from utils.blackhole import iter_release_dirs
            for _label, release_name, release_path in iter_release_dirs(completed_dir):
                parsed_title, parsed_year = _parse_folder_name(release_name)
                if not parsed_title:
                    continue
                if _normalize_title(parsed_title) != norm_target:
                    continue
                if year is not None and parsed_year is not None and year != parsed_year:
                    continue
                if _dir_contains_only_symlinks(release_path):
                    try:
                        shutil.rmtree(release_path)
                        logger.info(f"[cleanup] Removed completed symlink directory: {release_path}")
                        removed.append(release_path)
                    except OSError as e:
                        logger.warning(f"[cleanup] Failed to remove {release_path}: {e}")
        except (PermissionError, OSError) as e:
            logger.warning(f"[cleanup] Cannot scan {completed_dir}: {e}")

    return removed


def _dir_contains_only_symlinks(dirpath):
    """Return True if *dirpath* is non-empty and every file is a symlink."""
    has_files = False
    for root, dirs, files in os.walk(dirpath):
        for f in files:
            has_files = True
            fpath = os.path.join(root, f)
            if not os.path.islink(fpath):
                return False
    return has_files


_scanner = None


def setup():
    global _scanner
    _scanner = LibraryScanner()
    _scanner.refresh()


def get_scanner():
    return _scanner


def compute_library_stats(data):
    """Summarize a scan ``data`` payload into composition counts and sizes.

    Returns counts and bytes broken down by source label (``local``/
    ``debrid``/``both``) for movies, shows, and (for shows) episodes.
    Both top-level ``size_bytes`` (per-movie / per-show) and per-episode
    sizes are summed; shows whose source is ``both`` count once under
    ``both`` for the show row, while their episodes are bucketed by the
    episode-level source so the user can see how a mixed library is
    actually distributed across providers.
    """
    sources = ('local', 'debrid', 'both')
    movies_by_src = {s: 0 for s in sources}
    movies_size_by_src = {s: 0 for s in sources}
    shows_by_src = {s: 0 for s in sources}
    shows_size_by_src = {s: 0 for s in sources}
    episodes_by_src = {s: 0 for s in sources}
    episodes_size_by_src = {s: 0 for s in sources}

    for movie in data.get('movies', []) or []:
        # Ghost entries from _apply_radarr_wanted_movies (source='wanted')
        # are Radarr-monitored-but-not-downloaded items. They aren't part
        # of the on-disk library, so they MUST NOT count toward local /
        # debrid / both buckets — otherwise the Library Composition card
        # would inflate the totals with content that doesn't exist yet.
        src = movie.get('source') or 'debrid'
        if src == 'wanted':
            continue
        if src not in movies_by_src:
            src = 'debrid'
        movies_by_src[src] += 1
        try:
            sz = int(movie.get('size_bytes') or 0)
        except (TypeError, ValueError):
            sz = 0
        if sz > 0:
            movies_size_by_src[src] += sz

    for show in data.get('shows', []) or []:
        show_src = show.get('source') or 'debrid'
        # Ghost shows from _apply_sonarr_wanted_shows (source='wanted') are
        # Sonarr-monitored-but-not-downloaded series. Like ghost movies,
        # they aren't on-disk library and MUST NOT count toward the
        # local/debrid/both buckets — otherwise the Composition card
        # inflates with content that doesn't exist yet.
        if show_src == 'wanted':
            continue
        if show_src not in shows_by_src:
            show_src = 'debrid'
        shows_by_src[show_src] += 1
        for season in show.get('season_data', []) or []:
            for ep in season.get('episodes', []) or []:
                esrc = ep.get('source') or show_src
                if esrc not in episodes_by_src:
                    esrc = 'debrid'
                episodes_by_src[esrc] += 1
                try:
                    esz = int(ep.get('size_bytes') or 0)
                except (TypeError, ValueError):
                    esz = 0
                if esz > 0:
                    episodes_size_by_src[esrc] += esz
                    shows_size_by_src[show_src] += esz

    movies_total_size = sum(movies_size_by_src.values())
    shows_total_size = sum(shows_size_by_src.values())

    return {
        'movies': {
            'total': sum(movies_by_src.values()),
            'by_source': movies_by_src,
            'size_bytes': movies_total_size,
            'size_by_source': movies_size_by_src,
        },
        'shows': {
            'total': sum(shows_by_src.values()),
            'by_source': shows_by_src,
            'episodes': {
                'total': sum(episodes_by_src.values()),
                'by_source': episodes_by_src,
                'size_bytes': sum(episodes_size_by_src.values()),
                'size_by_source': episodes_size_by_src,
            },
            'size_bytes': shows_total_size,
            'size_by_source': shows_size_by_src,
        },
        'totals': {
            'items': sum(movies_by_src.values()) + sum(shows_by_src.values()),
            'size_bytes': movies_total_size + shows_total_size,
        },
        'last_scan': data.get('last_scan'),
        'scan_duration_ms': data.get('scan_duration_ms'),
    }


def get_wanted_counts(data, pending=None):
    """Count items needing attention from library data.

    Returns dict with keys: missing, unavailable, pending, fallback.
    Each value is the number of items (shows/movies) matching that filter.
    """
    pending = pending or {}
    counts = {'missing': 0, 'unavailable': 0, 'pending': 0, 'fallback': 0}

    # Pending entries may be keyed by the parsed-folder norm even when the
    # display title was upgraded to canonical via TMDB rename.  Resolve via
    # scanner aliases so renamed items still match their pending entry.
    scanner = _scanner

    def _pending_for(title):
        norm = _normalize_title(title or '')
        if not norm:
            return {}
        pe = pending.get(norm)
        if not pe and scanner is not None:
            for alias in scanner.aliases_for(norm):
                pe = pending.get(alias)
                if pe:
                    break
        return pe or {}

    for show in data.get('shows', []):
        # Missing: TMDB enrichment sets missing_episodes = total - have.
        # season_data from the scan only contains episodes WITH files,
        # so we use the pre-computed count instead of iterating episodes.
        me = show.get('missing_episodes')
        if me is not None and me > 0:
            counts['missing'] += 1

        pe = _pending_for(show.get('title', ''))
        direction = pe.get('direction', '')
        if direction == 'debrid-unavailable':
            counts['unavailable'] += 1
        if direction in ('to-local', 'to-debrid', 'to-local-fallback'):
            counts['pending'] += 1
        if direction == 'to-local-fallback':
            counts['fallback'] += 1

    for movie in data.get('movies', []):
        # Ghost entries from _apply_radarr_wanted_movies carry
        # ``missing=True``; real entries don't have this key. The old
        # ``missing_episodes`` check here was always False for movies
        # (the field is only assigned by show enrichment), so the
        # 'missing' bucket effectively excluded movies entirely until
        # this fix landed.
        if movie.get('missing'):
            counts['missing'] += 1

        pe = _pending_for(movie.get('title', ''))
        direction = pe.get('direction', '')
        if direction == 'debrid-unavailable':
            counts['unavailable'] += 1
        if direction in ('to-local', 'to-debrid', 'to-local-fallback'):
            counts['pending'] += 1
        if direction == 'to-local-fallback':
            counts['fallback'] += 1

    return counts
