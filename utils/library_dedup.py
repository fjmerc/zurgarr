"""Duplicate debrid-link detection and removal for the local library.

Sonarr/Radarr rename what they import, so a debrid link zurgarr made under the
raw release name sat beside the arr's own renamed link for the same episode —
Plex showed both as separate versions.  This module finds those extra links
(the arr's tracked file is always the one kept), removes them with a
write-ahead manifest that can be undone, and reconciles Plex afterwards.

Used by the opt-in scheduled tidy (``scheduled_tasks.library_duplicate_tidy``)
and the one-time clean-up script (``scripts/dedup_library.py``).
"""

import csv
import os
import re
import shutil
import time
import unicodedata
from dataclasses import dataclass, replace

from utils.logger import get_logger

logger = get_logger()

# S01E05, S01.E05, S02E18E19, S01E01-E02, S01E01-02.  The look-behind keeps "xS01E01"
# tokens from matching mid-word; the range tail must end the token, so
# "E01-2645" and "E01-720p" are not ranges.
_EPISODE_RE = re.compile(
    r'(?<![A-Za-z0-9])S(\d{1,2})(?:(?<=S\d\d)[ ._])?E(\d{1,3})((?:E\d{1,3})+|-E?\d{1,3}(?![A-Za-z0-9]))?',
    re.IGNORECASE)
_EXTRA_EP_RE = re.compile(r'E(\d{1,3})', re.IGNORECASE)
# Further episodes after the first group: "S01E01-S01E02", "S01E01.E02",
# "S01E01 & E02", "S01E01,E02", "S01E01~E02" — and Sonarr's "extend" style
# "S01E01-02-03" (a bare "-NN" that is the next episode).
_MORE_EPISODES_RE = re.compile(r'[\s._+,&~-]*(?:S(\d{1,2})(?:(?<=S\d\d)[ ._])?)?E(\d{1,3})(?!\d)', re.IGNORECASE)
_EXTEND_EPISODE_RE = re.compile(r'-(\d{1,3})(?![A-Za-z0-9])')
# A range tail only counts when it moves forward by at most this many
# episodes — "S01E01 1080p-264" style tails must never read as a range.
_MAX_RANGE_SPAN = 5
# A link younger than this is never planned for removal: Sonarr/Radarr put
# a new import on disk moments before their database records it, and in
# that window it would look like an untracked duplicate of the old file.
MIN_LINK_AGE = 15 * 60


def parse_episode_numbers(filename):
    """Return every ``(season, episode)`` a filename claims, in order.

    Handles the multi-episode styles Sonarr writes (``S02E18E19``,
    ``S01E01-E02``, ``S01E01-02``, ``S01E01-02-03``, ``S01E01.S01E02``) and
    common release forms (``S01E01 & E02``, ``S01E01.E02``).  A name we can't
    read for sure — a backwards or very long range, a second season, a
    repeated or backwards episode — returns ``[]``: unknown, so it is never
    treated as a duplicate of only some of its episodes.
    """
    m = _EPISODE_RE.search(filename)
    if not m:
        return []
    season = int(m.group(1))
    first = int(m.group(2))
    episodes = [first]
    tail = m.group(3)
    if tail:
        if tail.startswith('-'):
            last = int(tail.lstrip('-').lstrip('Ee'))
            if not 0 < last - first <= _MAX_RANGE_SPAN:
                return []
            episodes.extend(range(first + 1, last + 1))
        else:
            for e in (int(x) for x in _EXTRA_EP_RE.findall(tail)):
                if e <= episodes[-1]:
                    return []
                episodes.append(e)
    pos = m.end()
    while True:
        more = _MORE_EPISODES_RE.match(filename, pos)
        if more:
            if more.group(1) and int(more.group(1)) != season:
                return []
            ep = int(more.group(2))
            if ep <= episodes[-1]:
                return []
            episodes.append(ep)
            pos = more.end()
            continue
        ext = _EXTEND_EPISODE_RE.match(filename, pos)
        if ext and int(ext.group(1)) == episodes[-1] + 1:
            episodes.append(int(ext.group(1)))
            pos = ext.end()
            continue
        break
    if len(episodes) > 1 and episodes[0] == episodes[1]:
        return []
    return [(season, e) for e in episodes]


def _is_media_name(name):
    from utils.library import MEDIA_EXTENSIONS
    return os.path.splitext(name)[1].lower() in MEDIA_EXTENSIONS


def episode_index(series_dir):
    """Map ``(season, episode)`` → media paths found under *series_dir*.

    Scans the series dir and its direct subdirectories (season folders).
    Uses directory entries only, never ``exists`` — a broken symlink still
    counts as present (after a mount outage the arr's links are broken but
    the episode is not missing).  A missing *series_dir* yields ``{}``; any
    other read error (stale NFS handle, I/O error) yields ``None`` — unknown,
    callers must not act on it.
    """
    index = {}
    dirs = [series_dir]
    try:
        with os.scandir(series_dir) as it:
            for entry in it:
                if entry.is_dir(follow_symlinks=False):
                    dirs.append(entry.path)
    except FileNotFoundError:
        return index
    except OSError:
        return None
    for d in dirs:
        try:
            with os.scandir(d) as it:
                names = [(e.name, e.path) for e in it
                         if not e.is_dir(follow_symlinks=False)]
        except FileNotFoundError:
            continue
        except OSError:
            return None
        for name, path in names:
            if not _is_media_name(name):
                continue
            for key in parse_episode_numbers(name):
                index.setdefault(key, []).append(path)
    return index


def target_mount_pairs():
    """``[(symlink-target prefix + '/', real mount path)]`` for each debrid.

    Library links point at ``BLACKHOLE_SYMLINK_TARGET_BASE*`` — the path the
    arr/Plex containers see — which usually doesn't exist inside zurgarr.
    These pairs translate a link target back to the zurgarr-side mount so it
    can be checked (same mapping as ``scheduled_tasks.verify_symlinks``).
    The TorBox pair is included only when its mount is up.
    """
    from utils.env import env_or_default
    pairs = []
    rd_base = os.environ.get('BLACKHOLE_SYMLINK_TARGET_BASE', '').strip()
    if rd_base:
        rd_mount = os.path.realpath(env_or_default('BLACKHOLE_RCLONE_MOUNT', '/data'))
        pairs.append((os.path.normpath(rd_base) + '/', rd_mount))
    try:
        from utils.debrid_routing import TORBOX, symlink_target_base_for_debrid
        from utils.library import LibraryScanner
        tb_base = (symlink_target_base_for_debrid(TORBOX) or '').strip()
        tb_mount = LibraryScanner._discover_torbox_mount()
        if tb_base and tb_mount:
            pairs.append((os.path.normpath(tb_base) + '/', os.path.realpath(tb_mount)))
    except Exception as e:
        logger.debug("[dedup] TorBox target/mount pair unavailable: %s", e)
    try:
        from utils import fast_lane
        fast_pair = fast_lane.mount_pair()
        if fast_pair:
            pairs.append(fast_pair)
    except Exception as e:
        logger.debug("[dedup] fast lane target/mount pair unavailable: %s", e)
    return pairs


def resolve_link_target(link_path, pairs):
    """Zurgarr-side mount path a library symlink points at, or ``None``.

    ``None`` when *link_path* is not a symlink or its target is under no
    known debrid prefix — callers must treat that as "unknown", never as
    "missing".
    """
    try:
        target = os.readlink(link_path)
    except OSError:
        return None
    for prefix, mount in pairs:
        if target.startswith(prefix):
            real = os.path.normpath(os.path.join(mount, target[len(prefix):]))
            if real != mount and not real.startswith(mount.rstrip(os.sep) + os.sep):
                return None
            return real
    return None


def link_resolves(link_path, pairs):
    """True/False whether the link's debrid file exists on the mount;
    ``None`` when the target is unknown (see ``resolve_link_target``)."""
    real = resolve_link_target(link_path, pairs)
    if real is None:
        return None
    return os.path.exists(real)


@dataclass(frozen=True)
class Removal:
    """One planned removal.  ``target`` is the ``os.readlink`` value (''
    for a sidecar); ``keep`` is the tracked copy this one duplicates — for a
    ``no-arr-title`` row, an arr folder's link to the same file, if any."""
    path: str
    target: str
    kind: str          # 'tv' | 'movie'
    rule: str          # 'arr-folder-untracked' | 'foreign-folder' | 'foreign-folder-review'
                       # | 'no-arr-title' | 'empty-folder' | 'sidecar'
    keep: str
    title: str
    owner: str = ''    # sidecars: the video removal they belong to
    keeps: tuple = ()  # every kept copy this one duplicates (one per episode)


_NAME_YEAR_RE = re.compile(r'(?<!\d)(19\d\d|20\d\d)(?!\d)')


def _target_names(path):
    """``(file, folder)`` names of *path*'s link target — what a copy really
    is, which an arr's rename never touches; ``('', '')`` for a real file or
    an unreadable link."""
    try:
        target = os.readlink(path) if os.path.islink(path) else ''
    except OSError:
        target = ''
    if not target:
        return '', ''
    return os.path.basename(target), os.path.basename(os.path.dirname(target))


_SEASON_DIR_RE = re.compile(r'^(?:season|series|s)[\s._-]*\d{1,2}$|^specials$', re.IGNORECASE)


def _release_folder(path):
    """Name of the release folder *path*'s link target sits in — one level
    up when its own folder is just "Season 1" / "S01" / "Specials" (a nested
    pack: "Dark.Matter.2015.Complete/Season 1/…").  '' for a real file."""
    try:
        target = os.readlink(path) if os.path.islink(path) else ''
    except OSError:
        target = ''
    parent = os.path.dirname(target)
    if _SEASON_DIR_RE.match(os.path.basename(parent)):
        parent = os.path.dirname(parent)
    return os.path.basename(parent)


def _copy_years(path):
    """Every 19xx/20xx year that says what a copy really is: from its link
    target's file name, else its folder (a collection folder's "1937-2026"
    must not vouch for a file named 2016), else its local name.
    Resolutions like 2160 don't match."""
    for name in _target_names(path):
        years = set(_NAME_YEAR_RE.findall(name))
        if years:
            return years
    return set(_NAME_YEAR_RE.findall(os.path.basename(path or '')))


def years_conflict(path, keep):
    """True when the extra copy and the kept copy carry different years — the
    arr may hold the wrong title ("Obsession (2026)" tracking "Obsession
    2025"), so the extra copy could be the right one.  All years are
    compared, so one in the title ("1984") can't hide the release year."""
    a, b = _copy_years(path), _copy_years(keep)
    return bool(a and b and a != b)


_SITE_PREFIX_RE = re.compile(r'^(?:www\.)?[\w-]+\.(?:org|com|net|to|cc|tv)\s*-\s*', re.IGNORECASE)
_SHOW_STOPWORDS = {'the', 'a', 'an', 'and'}
# a trailing country tag tells same-name remakes apart (Ghosts US / AU)
_COUNTRY_TAGS = {'us', 'uk', 'au', 'ca', 'nz'}
# letters NFKD doesn't decompose to ASCII
_TRANSLIT = str.maketrans({'ø': 'o', 'Ø': 'O', 'ß': 'ss', 'æ': 'ae', 'Æ': 'AE', 'œ': 'oe',
                           'Œ': 'OE', 'đ': 'd', 'Đ': 'D', 'ł': 'l', 'Ł': 'L', 'þ': 'th'})
# where a season pack's folder name stops naming the show, with and without its year
_PACK_SHOW_END_RE = re.compile(r'[\s._(\[-]+(?:(?:19|20)\d\d|S\d{1,2}(?!\d)|Season|Complete)',
                               re.IGNORECASE)
_PACK_SEASON_RE = re.compile(r'[\s._(\[-]+(?:S\d{1,2}(?!\d)|Season|Complete)', re.IGNORECASE)


def _show_tokens(text):
    """Normalised words of a series title, years and filler dropped (accents
    folded, "&"/"and" ignored, so "Shōgun" / "Shogun" and "Law & Order" /
    "Law.Order" read the same).  A title that is only a year ("1923") keeps
    its first year.  Country tags stay: ``_show_ident`` compares them."""
    text = unicodedata.normalize('NFKD', text.translate(_TRANSLIT).replace('&', ' '))
    text = text.encode('ascii', 'ignore').decode().lower().replace("'", '').replace('’', '')
    title_years = _NAME_YEAR_RE.findall(text)
    text = _NAME_YEAR_RE.sub(' ', text)
    words, run = [], []
    for t in [t for t in re.split(r'[^a-z0-9]+', text) if t] + ['']:
        if len(t) == 1:
            run.append(t)      # spelled-out letters: "M*A*S*H", "S.H.I.E.L.D."
            continue
        if len(run) > 1:
            words.append(''.join(run))
        else:
            words.extend(run)
        run = []
        if t:
            words.append(t)
    words = tuple(t for t in words if t not in _SHOW_STOPWORDS)
    return words or tuple(title_years[:1])


def _show_ident(tokens):
    """``(key, country)`` of show tokens: the words as one string ("S.H.I.E.L.D."
    and "SHIELD", "M*A*S*H" and "MASH" read the same) and a trailing country
    tag, or None."""
    tokens = tuple(tokens or ())
    country = None
    if len(tokens) > 1 and tokens[-1] in _COUNTRY_TAGS:
        tokens, country = tokens[:-1], tokens[-1]
    return ''.join(tokens), country


def _named_for(tokens, names):
    """True when show *tokens* name one of *names* (``series_names``): the
    same words, and no two different country tags ("Ghosts (US)" is not
    "Ghosts AU"; an untagged "Ghosts" may be either)."""
    key, country = _show_ident(tokens)
    return any(key == k and (country is None or c is None or country == c) for k, c in names)


def _show_text(path, local=True, end_re=_PACK_SHOW_END_RE):
    """The text a TV copy names its show with: before the SxxEyy of its link
    target's file, else — a season pack whose files start at SxxEyy — its
    target folder's name up to *end_re*'s marker, else (*local*) before the
    SxxEyy of its local name.  None when none of them names a show."""
    file, folder = _target_names(path)
    m = _EPISODE_RE.search(file) if file else None
    if m and m.start() > 0:
        return _SITE_PREFIX_RE.sub('', file[:m.start()])
    folder = _SITE_PREFIX_RE.sub('', folder)
    m = end_re.search(folder) if folder else None
    if m and m.start() > 0 and _show_tokens(folder[:m.start()]):
        return folder[:m.start()]
    name = os.path.basename(path or '') if local else ''
    m = _EPISODE_RE.search(name) if name else None
    if m and m.start() > 0:
        return _SITE_PREFIX_RE.sub('', name[:m.start()])
    return None


def _copy_show(path, local=True):
    """Series words a TV copy is named for (``_show_text``), or None.  With
    *local* False only the link target counts — for a kept copy, whose local
    name is the arr's own rename and would always agree with the arr."""
    text = _show_text(path, local)
    return _show_tokens(text) if text is not None else None


_EP_TITLE_STOP_RE = re.compile(
    r'^(?:\d{3,4}p|4k|uhd|hdr|dv|web|webrip|webdl|web-dl|bluray|bdrip|brrip|hdtv|remux|'
    r'x264|x265|h264|h265|hevc|avc|av1|repack\d?|proper|internal|multi|ita|eng|dual|'
    r'dsnp|amzn|atvp|nf|hmax|max|pcok|hulu|pmtp|ddp5|ddp|dd5|dd|aac|ac3|eac3|atmos|'
    r'10bit|mkv|mp4|avi|m4v|ts|'
    r'german|french|truefrench|spanish|italian|dutch|vostfr|vost|dl|ml|dubbed|subbed|'
    r'extended|uncut|unrated|remastered|complete)$', re.IGNORECASE)


def _episode_title(path, local=True):
    """Words of the episode title after the SxxEyy marker (link target's
    file, then its folder, then — with *local* — the local name), stopping
    at the first quality/source tag; () if none."""
    names = list(_target_names(path)) + ([os.path.basename(path or '')] if local else [])
    for name in names:
        m = _EPISODE_RE.search(name) if name else None
        if not m:
            continue
        rest = re.split(r'[\[(]', name[m.end():], maxsplit=1)[0]
        words = []
        for w in re.split(r'[^A-Za-z0-9]+', rest.replace("'", '').replace('’', '')):
            if not w:
                continue
            if _EP_TITLE_STOP_RE.match(w):
                break
            words.append(w.lower())
        if words:
            return tuple(words)
    return ()


# words that don't make an episode title specific ("Episode 1", "Part Two")
_GENERIC_TITLE_WORDS = {'episode', 'ep', 'part', 'chapter', 'folge', 'capitulo', 'episodio',
                        'pilot', 'finale', 'one', 'two', 'three', 'four', 'five', 'six', 'seven',
                        'eight', 'nine', 'ten', 'eleven', 'twelve'}


def _same_episode_title(a, b):
    """True when extra copy *a* and kept copy *b* name the same episode
    title with two or more specific words — "Pilot", "Episode 1", "Part
    Two" or "The End" are too common to vouch for a copy.  *b*'s title is read from its
    link target only: its local name is the arr's rename."""
    ta, tb = (_episode_title(a) if a else ()), (_episode_title(b, local=False) if b else ())
    specific = [w for w in ta if not w.isdigit() and w not in _GENERIC_TITLE_WORDS
                and w not in _SHOW_STOPWORDS]
    return bool(ta and ta == tb and len(specific) >= 2)


def show_conflict(path, keep, series_title, aliases=()):
    """True when the extra copy is named for the series (*series_title* or
    one of its *aliases*), the kept copy is named for another show, and their
    episode titles don't show them to be the same episode — the arr may
    track another show's file (Daredevil: Born Again S01E05 tracking the
    2015 "Daredevil S01E05 World on Fire"), so the extra copy could be the
    right one.  The same episode under another show name ("Marvels
    Daredevil … In the Blood" / "Daredevil … In the Blood") is not a
    conflict."""
    names = series_names(series_title, aliases)
    a, b = _copy_show(path), _kept_show(keep)
    if not (names and a and _named_for(a, names) and b and not _named_for(b, names)):
        return False
    return not _same_episode_title(path, keep)


def _year_of(value):
    """Year of an arr date ('1943-01-15T00:00:00Z'), or None."""
    m = re.match(r'(\d{4})-', str(value or ''))
    return int(m.group(1)) if m else None


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def movie_years(movie):
    """Years a copy of Radarr's film may carry: its year and secondary year,
    plus cinema and digital release years up to its year (a streaming
    original's real date — Hamilton is 2025 by its cinema re-release, 2020
    on streaming).  A later release year doesn't count: a December film's
    next-year digital release would let the one-year-apart remake pass.
    Physical releases run decades late, so they don't count either."""
    year = _int(movie.get('year'))
    years = {year, _int(movie.get('secondaryYear'))}
    for key in ('inCinemas', 'digitalRelease'):
        y = _year_of(movie.get(key))
        if y and (not year or y <= year):
            years.add(y)
    return {y for y in years if y}


def movie_file_mismatch(keep, years):
    """Why the kept copy looks like another film than Radarr's — its name
    carries years and none is one of *years* — or None.  Exact: remakes can
    be a year apart (Obsession 2025 / 2026), and *years* already holds every
    date Radarr knows the film by.  Nothing to compare on either side is not
    a mismatch."""
    found = {int(y) for y in _copy_years(keep)}
    if not years or not found or found & set(years):
        return None
    # a release folder naming one year vouches for a file in it misnamed by
    # a year ("…State.1998…/…state.1997…"); not for a distant year (a bonus
    # film: "Scarface.1983…/Scarface.1932…"), nor a collection's "1937-2026"
    folder_years = {int(y) for y in _NAME_YEAR_RE.findall(_target_names(keep)[1])}
    if (len(folder_years) == 1 and folder_years & set(years)
            and all(abs(f - y) <= 1 for f in found for y in folder_years)):
        return None
    return "Radarr's file is from %s, the film from %s" % (
        '/'.join(map(str, sorted(found))), '/'.join(map(str, sorted(years))))


def series_years(series, aliases=None):
    """Years a copy of Sonarr's series may name: its year, first-aired year,
    and any year that is part of its title or an alias ("1923").  *aliases*
    defaults to ``series_aliases(series)``."""
    years = {_int(series.get('year')), _year_of(series.get('firstAired'))}
    aliases = series_aliases(series) if aliases is None else aliases
    for t in (series.get('title') or '', *aliases):
        years |= {int(y) for y in _NAME_YEAR_RE.findall(t)}
    return {y for y in years if y}


def series_names(title, aliases=()):
    """Show idents (``_show_ident``) Sonarr knows the series by: its title
    and aliases."""
    return {i for i in (_show_ident(_show_tokens(x or '')) for x in (title, *aliases)) if i[0]}


def _named_years(keep):
    """Years a kept copy's link target names its show with: in its file
    name before the SxxEyy, else in its release folder's name before the
    season marker ("Dark.Matter.2015.S01…/Dark.Matter.S01E01…" is the 2015
    show).  The file's years win — a "1978-2009 Complete" folder must not
    vouch for a file named 2004."""
    file = _target_names(keep)[0]
    m = _EPISODE_RE.search(file)
    if m and m.start() > 0:
        years = {int(y) for y in _NAME_YEAR_RE.findall(_SITE_PREFIX_RE.sub('', file[:m.start()]))}
        if years:
            return years
    folder = _SITE_PREFIX_RE.sub('', _release_folder(keep))
    m = _PACK_SEASON_RE.search(folder) or _EPISODE_RE.search(folder)
    if m and m.start() > 0:
        return {int(y) for y in _NAME_YEAR_RE.findall(folder[:m.start()])}
    return set()


def _kept_show(keep):
    """Show words of a kept copy, from its link target only (``_copy_show``),
    taking the release folder's country tag when the file has the same show
    name without one ("Ghosts.AU.S01…/Ghosts.S01E01…" is Ghosts AU)."""
    show = _copy_show(keep, local=False)
    if not show or _show_ident(show)[1]:
        return show
    folder = _SITE_PREFIX_RE.sub('', _release_folder(keep))
    m = _PACK_SHOW_END_RE.search(folder)
    if m and m.start() > 0:
        tagged = _show_tokens(folder[:m.start()])
        key, country = _show_ident(tagged)
        if country and key == _show_ident(show)[0]:
            return tagged
    return show


def _scene_numbered(eps, ep):
    """True when the file's episodes are plausibly Sonarr's *ep* under scene
    numbering (S02E01 mapped to S01E13): another regular season and another
    episode number.  Specials (season 0) are never renumbered that way."""
    return all(s and ep[0] and s != ep[0] and e != ep[1] for s, e in eps)


def _ep_label(ep):
    return 'S%02dE%02d' % ep


def _renumbered_link(link, file, ep):
    """*link* is zurgarr's own link to a pack numbered differently from
    Sonarr: named like its target *file* but for the SxxEyy."""
    from utils.episode_numbering import retag
    return os.path.basename(link) == retag(file, *ep)


def episode_file_mismatch(keep, ep, names, extra=None, years=()):
    """Why the kept copy of *ep* looks like another episode or show than
    Sonarr's, or None.  Read from the link target (an arr's rename can't
    change it): it names other episodes (iCarly S05E08 tracking a file that
    is only S05E07), or another show than the series' title and aliases —
    unless it has the same episode title as *extra*, the copy it would
    replace ("Daredevil … In the Blood" for Marvel's Daredevil).  A name
    without an episode marker or show text is not a mismatch, and neither is
    one in another regular season with another number (scene numbering:
    Sonarr can map S02E01 to its S01E13).  A year in the show-name part must be one of the series'
    *years* (``series_years``): a reboot's file ("Dark Matter 2015" for
    the 2024 series).  Only the link target is read — the local name is
    Sonarr's own rename — so a real file (no link) can't be checked."""
    file, folder = _target_names(keep)
    if not file:
        return None
    eps = parse_episode_numbers(file) or parse_episode_numbers(folder)
    if (eps and ep not in eps and not _scene_numbered(eps, ep)
            and not _renumbered_link(keep, file, ep)):
        return "Sonarr's file for %s holds %s" % (_ep_label(ep), ', '.join(map(_ep_label, eps)))
    named = _named_years(keep)
    if years and named and not named & set(years):
        return "Sonarr's file for %s is from %s, the series from %s" % (
            _ep_label(ep), '/'.join(map(str, sorted(named))), '/'.join(map(str, sorted(years))))
    show = _kept_show(keep)
    if show and names and not _named_for(show, names):
        if _same_episode_title(extra, keep):
            return None
        return "Sonarr's file for %s is named for %r" % (_ep_label(ep), ' '.join(show))
    return None


def kept_copy_ok(path, pairs):
    """True when the copy we'd keep actually plays: a real file, or a link
    whose debrid file exists on the mount.  Anything else — broken link,
    unknown target, missing path — is not good enough to delete beside."""
    if not path:
        return False
    if os.path.islink(path):
        return link_resolves(path, pairs) is True
    return os.path.isfile(path)


def _media_entries(folder):
    """``[(name, path)]`` of media-named non-directories in *folder* and its
    direct subdirectories (season folders).  A missing folder holds nothing;
    any other read error raises ``OSError`` — unreadable is not empty."""
    out = []
    dirs = [folder]
    try:
        with os.scandir(folder) as it:
            dirs += [e.path for e in it if e.is_dir(follow_symlinks=False)]
    except FileNotFoundError:
        return out
    for d in dirs:
        try:
            with os.scandir(d) as it:
                out += [(e.name, e.path) for e in it
                        if not e.is_dir(follow_symlinks=False) and _is_media_name(e.name)]
        except FileNotFoundError:
            continue
    return out


def _removable_link(path, pairs):
    """The readlink target when *path* is a debrid symlink we may remove:
    known debrid target, and older than ``MIN_LINK_AGE``."""
    if not os.path.islink(path) or resolve_link_target(path, pairs) is None:
        return None
    try:
        if time.time() - os.lstat(path).st_mtime < MIN_LINK_AGE:
            return None
        target = os.readlink(path)
        from utils import fast_lane
        return None if fast_lane.protected(target) else target
    except OSError:
        return None


def _srt_owner_stem(name, stems):
    """The video stem a subtitle file belongs to: the longest stem it is
    named for (``<stem>.srt`` or ``<stem>.<tags>.srt``), or None."""
    owners = [st for st in stems if name == st + '.srt' or name.startswith(st + '.')]
    return max(owners, key=len) if owners else None


def sidecars_for(removals, kept_paths=()):
    """Subtitle sidecars of removed videos.  A subtitle belongs to the video
    whose name it carries most specifically ("x.proper.en.srt" belongs to
    "x.proper.mkv", not "x.mkv"); it is planned only when that video is one
    being removed.  *kept_paths* is accepted for callers' clarity — every
    video in the folder is considered either way."""
    out, seen = [], set()
    removed_by_dir = {}
    for r in removals:
        removed_by_dir.setdefault(os.path.dirname(r.path), {})[
            os.path.splitext(os.path.basename(r.path))[0]] = r
    for d, removed in removed_by_dir.items():
        try:
            names = os.listdir(d)
        except OSError:
            continue
        stems = {os.path.splitext(n)[0] for n in names if _is_media_name(n)} | set(removed)
        for name in sorted(names):
            if not name.lower().endswith('.srt'):
                continue
            owner = _srt_owner_stem(name, stems)
            r = removed.get(owner) if owner else None
            if r is None:
                continue
            # Same stem, other extension (x.mkv removed, x.mp4 stays): ambiguous.
            if any(os.path.splitext(n)[0] == owner and _is_media_name(n)
                   and os.path.join(d, n) != r.path for n in names):
                continue
            p = os.path.join(d, name)
            if p not in seen:
                seen.add(p)
                out.append(Removal(p, '', r.kind, 'sidecar', r.keep, r.title, owner=r.path))
    return out


def plan_series_duplicates(series_dir, tracked, pairs, title, skipped=None, aliases=(),
                           years=()):
    """Extra links in a Sonarr series folder: untracked debrid symlinks whose
    every claimed episode has a tracked copy that plays.  *tracked* maps
    ``(season, episode)`` → local path of Sonarr's tracked file; *aliases*
    are the series' alternate titles, *years* its ``series_years``."""
    tracked_paths = {os.path.normpath(p) for p in tracked.values() if p}
    names = series_names(title, aliases)
    years = years or {int(y) for y in _NAME_YEAR_RE.findall(title or '')}
    removals, mismatched = [], []
    try:
        entries = _media_entries(series_dir)
    except OSError as e:
        logger.warning("[dedup] %r can't be read — skipped: %s", series_dir, e)
        return []
    for name, path in entries:
        if os.path.normpath(path) in tracked_paths:
            continue
        target = _removable_link(path, pairs)
        if target is None:
            continue
        eps = parse_episode_numbers(name)
        if not eps or not all(kept_copy_ok(tracked.get(ep), pairs) for ep in eps):
            continue
        reason = next((r for r in (episode_file_mismatch(tracked[ep], ep, names, path, years)
                                   for ep in eps) if r), None)
        if reason:
            mismatched.append(reason)
            if skipped is not None:
                skipped.append((path, tracked[eps[0]], reason))
            continue
        if any(years_conflict(path, tracked[ep])
               or show_conflict(path, tracked[ep], title, aliases)
               for ep in eps):
            logger.info("[dedup] Keeping %r — the tracked copy looks like another title", path)
            if skipped is not None:
                skipped.append((path, tracked[eps[0]]))
            continue
        removals.append(Removal(path, target, 'tv', 'arr-folder-untracked',
                                tracked[eps[0]], title,
                                keeps=tuple(sorted({tracked[ep] for ep in eps}))))
    _warn_mismatch(title, mismatched, 'Sonarr')
    return removals + sidecars_for(removals, tracked_paths)


# (arr, title, reasons) already warned about — later runs log it at DEBUG
_WARNED_MISMATCH = set()


def _warn_mismatch(title, reasons, arr):
    """Warn once per title (per container start, until its reasons change)
    that the arr's own file looks like another title, so its extra copies
    stay (they may be the right one); repeats go to DEBUG."""
    if not reasons:
        return
    shown = sorted(set(reasons))[:3]
    key = (arr, title, tuple(shown))
    log = logger.debug if key in _WARNED_MISMATCH else logger.warning
    _WARNED_MISMATCH.add(key)
    log("[dedup] Not removing %d extra cop%s of %r — %s; %s may hold the wrong file "
        "(check it there)", len(reasons), 'y' if len(reasons) == 1 else 'ies', title,
        '; '.join(shown), arr)


def plan_movie_duplicates(movie_dir, tracked_path, pairs, title, skipped=None, years=None):
    """Extra debrid symlinks in a Radarr movie folder, when Radarr's own
    tracked file plays and its name fits the film's *years*
    (``movie_years``)."""
    if not kept_copy_ok(tracked_path, pairs):
        return []
    keep = os.path.normpath(tracked_path)
    reason = movie_file_mismatch(tracked_path, years)
    removals, mismatched = [], []
    try:
        entries = _media_entries(movie_dir)
    except OSError as e:
        logger.warning("[dedup] %r can't be read — skipped: %s", movie_dir, e)
        return []
    for _name, path in entries:
        if os.path.normpath(path) == keep:
            continue
        target = _removable_link(path, pairs)
        if target is None:
            continue
        if reason:
            mismatched.append(reason)
            if skipped is not None:
                skipped.append((path, tracked_path, reason))
            continue
        if years_conflict(path, tracked_path):
            logger.info("[dedup] Keeping %r — its year differs from the tracked copy's", path)
            if skipped is not None:
                skipped.append((path, tracked_path))
            continue
        removals.append(Removal(path, target, 'movie', 'arr-folder-untracked', tracked_path, title))
    _warn_mismatch(title, mismatched, 'Radarr')
    return removals + sidecars_for(removals, [tracked_path])


def _empty_tree(folder, protected=frozenset()):
    """*folder* and every folder below it, deepest first, when none of them
    holds a file or a link and none is *protected*; None otherwise."""
    def fail(err):
        raise err
    dirs = []
    for dirpath, dirnames, files in os.walk(folder, topdown=False, onerror=fail):
        if (files or any(os.path.islink(os.path.join(dirpath, d)) for d in dirnames)
                or os.path.realpath(dirpath) in protected):
            return None
        dirs.append(dirpath)
    return dirs


def _walk_files(folder):
    """``[(name, path)]`` of every non-directory under *folder*; raises
    ``OSError`` when part of it can't be read (unreadable is not empty)."""
    out = []

    def fail(err):
        raise err
    for dirpath, _dirs, files in os.walk(folder, onerror=fail):
        out += [(f, os.path.join(dirpath, f)) for f in files]
    return out


def _keep_for_episode(ep, tracked, arr_index, pairs):
    """A copy of *ep* that plays: Sonarr's tracked file, else any copy in
    Sonarr's folder (the arr hasn't accepted one yet — it still plays)."""
    p = tracked.get(ep)
    if kept_copy_ok(p, pairs):
        return p
    for cand in arr_index.get(ep, []):
        if kept_copy_ok(cand, pairs):
            return cand
    return None


def plan_foreign_folders(root, kind, owned, maps, tracked_by_entry, pairs,
                         cached_tmdb=None, tmdb_cache=None, exclude=frozenset(),
                         arr_record=None):
    """Plan removals in top-level folders of *root* that no arr entry owns.

    *maps* is ``library.arr_title_maps(...)``; the folder name is resolved
    with ``library._match_arr_entry`` (the single title-match cascade).
    *tracked_by_entry(info)* returns the tracked local path(s) for a matched
    entry: ``{(s, e): path}`` for TV, a path (or None) for movies.

    *exclude* holds link paths already planned for removal (``plan_arr_*``);
    they are never chosen as a kept copy.  *arr_record(info)* returns the
    arr's full record for a matched entry (its years / alternate titles,
    to check the kept copy against); without it the match's title and year
    are used.

    Returns ``(removals, report_rows)``; report rows are dicts with
    ``kind``, ``folder``, ``rule`` and ``detail``.  A folder holding any real
    media file is never touched.
    """
    from utils.library import (_PAREN_YEAR_SUFFIX, _SKIP_FOLDERS, _match_arr_entry,
                               _norm_for_matching, _parse_folder_name)
    is_tv = kind == 'tv'
    by_title, by_norm, by_tmdb = maps
    removals, report = [], []
    owned_links = None   # link target -> a link to it in an arr folder (built on demand)
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return removals, report
    for name in names:
        folder = os.path.join(root, name)
        if (name in owned or name.startswith('.') or name.lower() in _SKIP_FOLDERS
                or not os.path.isdir(folder) or os.path.islink(folder)):
            continue
        try:
            files = _walk_files(folder)
        except OSError as e:
            report.append({'kind': kind, 'folder': name, 'rule': 'arr-error',
                           'detail': f"folder can't be read: {e}"})
            continue
        media = [(n, p) for n, p in files if _is_media_name(n)]
        real_media = [n for n, p in media if not os.path.islink(p)]
        row = {'kind': kind, 'folder': name}
        if real_media:
            report.append(dict(row, rule='has-real-files', detail=', '.join(real_media)))
            continue
        if not media:
            if any(not os.path.islink(p) for _n, p in files):
                report.append(dict(row, rule='has-real-files',
                                   detail=', '.join(n for n, _p in files)))
                continue
            targets = [(p, _removable_link(p, pairs)) for _n, p in files]
            if any(t is None for _p, t in targets):
                report.append(dict(row, rule='has-other-links',
                                   detail=', '.join(n for n, _p in files)))
                continue
            removals += [Removal(p, t, kind, 'empty-folder', '', name) for p, t in targets]
            removals.append(Removal(folder, '', kind, 'empty-folder', '', name))
            report.append(dict(row, rule='empty-folder', detail=''))
            continue

        title, year = _parse_folder_name(name)
        eps_of = {p: parse_episode_numbers(n) for n, p in media}
        info = None
        if title:
            max_season = max((s for eps in eps_of.values() for s, _e in eps), default=0)
            info = _match_arr_entry(title, year, None, by_title, by_norm, by_tmdb,
                                    cached_tmdb or {}, is_tv=is_tv, max_season=max_season,
                                    _tmdb_cache=tmdb_cache or {})
        if not info or not info.get('folder'):
            # A link to the very file an arr folder links (the title is there
            # under another name) keeps that copy: Plex may hold the item under
            # either path, and must move it rather than drop it.
            removable = [(p, os.readlink(p)) for _n, p in media
                         if _removable_link(p, pairs) is not None]
            if removable and owned_links is None:
                try:
                    owned_links = _links_by_target(root, owned)
                except OSError as e:
                    owned_links = e
            if removable and isinstance(owned_links, OSError):
                report.append(dict(row, rule='arr-error',
                                   detail=f"an arr folder can't be read ({owned_links}) — "
                                          f"can't tell whether these links share its files"))
                continue
            planned, held = [], []
            for p, target in removable:
                shared = owned_links.get(os.path.normpath(target), [])
                keeps = [k for k in shared if k not in exclude]
                if shared and not keeps:
                    held.append(os.path.basename(p))
                    continue
                planned.append(Removal(p, target, kind, 'no-arr-title',
                                       keeps[0] if keeps else '', name))
            if held:
                report.append(dict(row, rule='no-arr-title',
                                   detail="left for now — the arr folder's link to the same "
                                          "file is being removed this run (re-plan): "
                                          + ', '.join(held)))
            removals += planned + sidecars_for(planned, [])
            report.append(dict(row, rule='no-arr-title',
                               detail=', '.join(n for n, _p in media)))
            continue

        arr_folder = os.path.join(root, info['folder'])
        if os.path.realpath(folder) == os.path.realpath(arr_folder):
            continue
        arr_year = info.get('year')
        if year and arr_year and int(year) != int(arr_year):
            report.append(dict(row, rule='year-mismatch',
                               detail=f"matched {info['folder']!r} — different year, left alone"))
            continue
        # Removal straight from the plan only for an unambiguous match: the
        # same title (year aside), and a year — or no same-name sibling in
        # the arr.  Anything else (prefix/TMDB-alias match, yearless folder
        # in a reboot family) is listed for review and removed only on request.
        arr_title = _norm_for_matching(_PAREN_YEAR_SUFFIX.sub('', info.get('title', '')))
        strict = (_norm_for_matching(title or '') == arr_title
                  and (bool(year) or info.get('family', 1) <= 1))
        rule = 'foreign-folder' if strict else 'foreign-folder-review'
        try:
            tracked = tracked_by_entry(info)
            record = (arr_record(info) if arr_record else None) or {}
        except Exception as e:
            report.append(dict(row, rule='arr-error', detail=str(e)))
            continue
        planned, uncovered, conflicts, mismatched = [], [], [], []
        if is_tv:
            tracked = tracked or {}
            arr_index = episode_index(arr_folder)
            if arr_index is None:
                report.append(dict(row, rule='arr-error',
                                   detail=f"{info['folder']!r} can't be read"))
                continue
            aliases = series_aliases(record, _other_title_idents(by_title.values(), info))
            show_names = series_names(info.get('title'), aliases)
            years = series_years(record, aliases) if record else {
                y for y in (_int(info.get('year')),) if y}
            for n, p in media:
                eps = eps_of[p]
                keeps = [_keep_for_episode(ep, tracked, arr_index, pairs) for ep in eps]
                covered = bool(eps) and all(keeps)
                removable = _removable_link(p, pairs) is not None
                reason = None
                if covered and removable:
                    reason = next((r for r in (episode_file_mismatch(k, ep, show_names, p, years)
                                               for k, ep in zip(keeps, eps)) if r), None)
                if reason:
                    mismatched.append((n, reason))
                    continue
                if covered and any(years_conflict(p, k)
                                   or show_conflict(p, k, info.get('title'), aliases)
                                   for k in keeps):
                    conflicts.append(n)
                    continue
                if (covered and removable
                        and not any(os.path.normpath(k) == os.path.normpath(p) for k in keeps)):
                    planned.append(Removal(p, os.readlink(p), kind, rule,
                                           keeps[0], info['folder'],
                                           keeps=tuple(sorted(set(keeps)))))
                else:
                    uncovered.append((n, p))
        else:
            ok = kept_copy_ok(tracked, pairs)
            years = movie_years(record) if record else {y for y in (_int(info.get('year')),) if y}
            reason = movie_file_mismatch(tracked, years) if ok else None
            for n, p in media:
                if (reason and _removable_link(p, pairs) is not None
                        and os.path.normpath(tracked) != os.path.normpath(p)):
                    mismatched.append((n, reason))
                    continue
                if ok and years_conflict(p, tracked):
                    conflicts.append(n)
                    continue
                if (ok and _removable_link(p, pairs) is not None
                        and os.path.normpath(tracked) != os.path.normpath(p)):
                    planned.append(Removal(p, os.readlink(p), kind, rule,
                                           tracked, info['folder']))
                else:
                    uncovered.append((n, p))
        removals += planned + sidecars_for(planned, [p for _n, p in uncovered])
        if mismatched:
            report.append(dict(row, rule='arr-file-mismatch', detail='%d kept (%s — the arr may '
                               'hold the wrong file, check it there): %s' % (
                                   len(mismatched), '; '.join(sorted({r for _n, r in mismatched})[:3]),
                                   ', '.join(n for n, _r in mismatched[:5]))))
        if conflicts:
            report.append(dict(row, rule='year-conflict', detail='%d kept (year or show differs '
                               "from %s's copy — the arr may hold another title): %s" % (
                                   len(conflicts), info['folder'], ', '.join(conflicts[:5]))))
        if uncovered:
            report.append(dict(row, rule='not-covered',
                               detail='%d kept (arr has no playable copy): %s' % (
                                   len(uncovered), ', '.join(n for n, _p in uncovered[:5]))))
    return removals, report


MANIFEST_COLUMNS = ('ts', 'action', 'rule', 'kind', 'title', 'path', 'target', 'keep', 'keeps')


def _append_manifest(manifest_path, removal, action):
    """Write one manifest row and fsync it — called BEFORE the removal, so a
    crash mid-run never loses the record needed to undo it."""
    new = not os.path.exists(manifest_path) or os.path.getsize(manifest_path) == 0
    with open(manifest_path, 'a', newline='') as f:
        w = csv.writer(f, delimiter='\t', lineterminator='\n')
        if new:
            w.writerow(MANIFEST_COLUMNS)
        w.writerow((time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), action,
                    removal.rule, removal.kind, removal.title, removal.path,
                    removal.target, removal.keep, '|'.join(removal.keeps)))
        f.flush()
        os.fsync(f.fileno())


def _prune_empty_parents(path, library_root, protected):
    """``rmdir`` now-empty parents of *path*, stopping at the library root or
    any protected (arr-owned) folder.  ``rmdir`` fails on a non-empty dir,
    which ends the walk harmlessly."""
    root = os.path.realpath(library_root)
    d = os.path.dirname(path)
    while True:
        real = os.path.realpath(d)
        if real == root or not real.startswith(root + os.sep) or real in protected:
            return
        try:
            os.rmdir(d)
        except OSError:
            return
        d = os.path.dirname(d)


def _quarantine_path(manifest_path, library_root, path):
    """Where a removed sidecar subtitle is kept (beside the manifest) so
    ``undo_manifest`` can put it back — real files are never deleted."""
    return os.path.join(manifest_path + '.quarantine', os.path.relpath(path, library_root))


def apply_removals(removals, manifest_path, library_root, protected, pairs=None):
    """Carry out planned removals; return the ones actually done.

    Each item is re-checked right before acting (a link must still be a
    link to the same target; a regular file is only ever removed as a
    subtitle sidecar), and its manifest row is written first.  *protected*
    holds real paths of arr-owned folders, which are never removed even
    when they end up empty — the arr fails when its folder disappears.
    With *pairs*, every kept copy a row duplicates must still play right
    now (plans can be minutes or days old).  Sidecar subtitles — real files
    — are moved to a quarantine folder beside the manifest, not deleted.
    An ``empty-folder`` row removes its whole all-empty tree: one manifest
    row per folder (deepest first) but one entry in the result.
    """
    done = []
    removed_videos = set()
    root = os.path.realpath(library_root)
    for r in removals:
        if r.rule == 'empty-folder' and not r.target:
            real = os.path.realpath(r.path)
            if (not os.path.isdir(r.path) or os.path.islink(r.path)
                    or real in protected or real == root):
                continue
            try:
                dirs = _empty_tree(r.path, protected)
                if dirs is None:
                    logger.info("[dedup] Not removing %r — it holds a file, a link or an arr "
                                "folder", r.path)
                    continue
                for d in dirs:   # deepest first; each recorded so undo recreates it
                    _append_manifest(manifest_path, replace(r, path=d), 'rmdir')
                    os.rmdir(d)
            except OSError as e:
                logger.warning("[dedup] Could not remove folder %r: %s", r.path, e)
                continue
            done.append(r)
            continue
        if r.rule == 'sidecar':
            # Only once its own video is gone (this call), and never while
            # another video with that stem remains beside it.
            if (r.owner not in removed_videos or os.path.islink(r.path)
                    or not os.path.isfile(r.path) or not r.path.lower().endswith('.srt')
                    or _srt_has_other_video(r.path)):
                continue
            dest = _quarantine_path(manifest_path, library_root, r.path)
            n = 1
            while os.path.lexists(dest):          # never overwrite an earlier one
                dest = f'{_quarantine_path(manifest_path, library_root, r.path)}.{n}'
                n += 1
            try:
                _append_manifest(manifest_path, Removal(
                    r.path, dest, r.kind, r.rule, r.keep, r.title), 'quarantine')
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.move(r.path, dest)
            except OSError as e:
                logger.warning("[dedup] Could not move subtitle %r aside: %s", r.path, e)
                continue
            done.append(r)
            _prune_empty_parents(r.path, library_root, protected)
            continue
        try:
            if not os.path.islink(r.path) or os.readlink(r.path) != r.target:
                continue
        except OSError:
            continue
        if pairs is not None and r.keep and not all(
                kept_copy_ok(k, pairs) for k in (r.keeps or (r.keep,))):
            logger.info("[dedup] Kept copy for %r no longer plays — not removing it", r.path)
            continue
        try:
            _append_manifest(manifest_path, r, 'remove')
            os.unlink(r.path)
        except OSError as e:
            logger.warning("[dedup] Could not remove %r: %s", r.path, e)
            continue
        done.append(r)
        if r.rule != 'sidecar':
            removed_videos.add(r.path)
        _prune_empty_parents(r.path, library_root, protected)
    return done


def _srt_has_other_video(srt_path):
    """True when a video still beside *srt_path* could own it (the subtitle
    is named for that video's stem) — then it isn't ours to move."""
    d, name = os.path.split(srt_path)
    try:
        return any(_is_media_name(n) and (name == os.path.splitext(n)[0] + '.srt'
                                          or name.startswith(os.path.splitext(n)[0] + '.'))
                   for n in os.listdir(d))
    except OSError:
        return True


def restore_removals(done):
    """Recreate the links in *done* (removed by ``apply_removals``) where
    nothing sits at their path now — best effort per link.  Quarantined
    subtitles come back with ``undo_manifest``.  Returns links restored."""
    restored = 0
    for r in done:
        if not r.target or r.rule == 'sidecar' or os.path.lexists(r.path):
            continue
        try:
            os.makedirs(os.path.dirname(r.path), exist_ok=True)
            os.symlink(r.target, r.path)
            restored += 1
        except OSError as e:
            logger.warning("[dedup] Could not put back %r: %s", r.path, e)
    return restored


def manifest_removals(manifest_path, kind):
    """The link removals a manifest recorded for *kind* that are still
    removed (a link put back by ``undo`` or a restore is left out)."""
    with open(manifest_path, newline='') as f:
        rows = list(csv.DictReader(f, delimiter='\t'))
    return [Removal(r['path'], r['target'], r['kind'], r['rule'], r['keep'], r['title'],
                    keeps=tuple(k for k in (r.get('keeps') or '').split('|') if k))
            for r in rows
            if r['action'] == 'remove' and r['kind'] == kind and r['target']
            and not os.path.lexists(r['path'])]


def undo_manifest(manifest_path):
    """Put back everything a manifest recorded: removed links (where nothing
    sits at their path now), removed folders, and quarantined subtitles.
    Best effort per row — a row that can't be restored is logged and the
    rest still are.  Returns links restored."""
    restored = failed = 0
    with open(manifest_path, newline='') as f:
        rows = list(csv.DictReader(f, delimiter='\t'))
    for row in rows:
        path, target, action = row['path'], row['target'], row['action']
        try:
            if action == 'rmdir':
                os.makedirs(path, exist_ok=True)
            elif action == 'quarantine':
                if not os.path.lexists(path) and os.path.exists(target):
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    shutil.move(target, path)
            elif action == 'remove' and target and not os.path.lexists(path):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                os.symlink(target, path)
                restored += 1
        except OSError as e:
            failed += 1
            logger.warning("[dedup] Undo: could not restore %r: %s", path, e)
    if failed:
        logger.warning("[dedup] Undo: %d row(s) could not be restored", failed)
    return restored


def rel_to_root(path, library_root):
    """*path* relative to the local library root — the same relative path
    Plex records under its section root (both see the same tree)."""
    return os.path.relpath(path, library_root)


def _safe_touch(path):
    """Bump a kept folder's mtime; a folder that's gone (renamed since) is
    not a reason to hold up the rest."""
    try:
        _touch_dir(path)
    except OSError as e:
        logger.info("[dedup] Could not touch %r: %s", path, e)


def _touch_dir(path):
    from utils.plex_versions import touch_dir
    touch_dir(path)


class PlexSnapshot(dict):
    """``{rel_path: [PartRef, ...]}`` plus ``ambiguous``: paths that appear in
    more than one Plex section, which can't be reconciled."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.ambiguous = set()


def _refs(value):
    """Snapshot values are lists; a bare PartRef is accepted too."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def snapshot_plex(plex, kind, rel_paths):
    """Plex parts for the given paths — taken BEFORE removing, so each
    item's ratingKey and date added are known even after Plex moves or
    drops the part.  One path can belong to several items of a section (a
    multi-episode file is one part on each episode); a path in more than
    one *section* is left out and listed in ``.ambiguous``."""
    from utils.plex_versions import section_type
    wanted = set(rel_paths)
    snap = PlexSnapshot()
    for p in plex.list_parts(section_type(kind)):
        if p.rel_path in wanted:
            refs = snap.setdefault(p.rel_path, [])
            if all(r.rating_key != p.rating_key for r in refs):
                refs.append(p)
    for rel in [rel for rel, refs in snap.items() if len({r.section for r in refs}) > 1]:
        logger.warning("[dedup] %r is in more than one Plex section — not reconciled", rel)
        snap.ambiguous.add(rel)
        del snap[rel]
    return snap


def unreconcilable(snapshot, removals, library_root):
    """Removals whose path Plex holds in an ambiguous way — removing them
    would leave a version Plex can't be told about, so callers skip them."""
    amb = getattr(snapshot, 'ambiguous', set())
    return {(r.kind, r.title) for r in removals
            if r.rule != 'sidecar' and rel_to_root(r.path, library_root) in amb}


def split_titles(snapshot, removals, library_root):
    """``{(kind, title)}`` whose removed copy and a kept copy are on
    DIFFERENT Plex items (the "Chinatown" case): removing would leave the
    item that carries the restored date added with nothing to play."""
    out = set()
    for r in removals:
        if r.rule == 'sidecar' or not r.keep:
            continue
        a = {x.rating_key for x in _refs(snapshot.get(rel_to_root(r.path, library_root)))}
        for k in (r.keeps or (r.keep,)):
            b = {x.rating_key for x in _refs(snapshot.get(rel_to_root(k, library_root)))}
            if a and b and not a & b:
                out.add((r.kind, r.title))
    return out


def _links_by_target(root, folder_names):
    """``{normalised link target: [link paths]}`` for the links inside
    *root*'s folders named *folder_names*.  Raises ``OSError`` when one of
    them can't be read (a folder that doesn't exist yet is skipped)."""
    def fail(err):
        raise err
    out = {}
    for name in sorted(folder_names):
        top = os.path.join(root, name)
        if not os.path.lexists(top):
            continue
        for dirpath, dirs, files in os.walk(top, onerror=fail):
            dirs.sort()
            for f in sorted(files):
                path = os.path.join(dirpath, f)
                if os.path.islink(path):
                    out.setdefault(os.path.normpath(os.readlink(path)), []).append(path)
    return out


def plex_items(removed, snapshot, library_root):
    """Plex items affected by *removed* links, as JSON-safe dicts (so a run
    can persist the ones it couldn't finish and retry them later)."""
    items = {}
    for r in removed:
        if r.rule == 'sidecar' or not r.target:
            continue
        rel = rel_to_root(r.path, library_root)
        for ref in _refs(snapshot.get(rel)):
            _add_item(items, ref, r, rel, library_root)
    return list(items.values())


def _add_item(items, ref, r, rel, library_root):
    it = items.setdefault(ref.rating_key, {
        'rating_key': ref.rating_key, 'section': ref.section, 'added_at': ref.added_at,
        'removed': [], 'keep': [], 'keep_dirs': [], 'drop_ok': True,
        'same_target': False})
    keeps = [k for k in (r.keeps or (r.keep,)) if k]
    for k in keeps:
        try:
            if (os.path.islink(k)
                    and os.path.normpath(os.readlink(k)) == os.path.normpath(r.target)):
                # Plex keeps ONE part for two links to one file — maybe only
                # under the removed path; the kept path must show up in Plex
                # before anything of this item is deleted.
                it['same_target'] = True
        except OSError:
            it['same_target'] = True
    it['removed'] = sorted(set(it['removed']) | {rel})
    it['keep'] = sorted(set(it['keep']) | {rel_to_root(k, library_root) for k in keeps})
    it['keep_dirs'] = sorted(set(it['keep_dirs']) | {os.path.dirname(k) for k in keeps})
    if r.rule != 'no-arr-title' or keeps:
        it['drop_ok'] = False


RECONCILE_BUCKETS = ('deleted', 'renamed', 'stranded', 'date_fixed', 'date_failed', 'keep_lost',
                     'delete_skipped',
                     'deletion_disabled', 'timeout', 'failed')


def reconcile_plex(plex, kind, removed, snapshot, library_root, touch, wait=300):
    """Bring Plex in line after *removed* links are gone — see
    ``reconcile_items``."""
    return reconcile_items(plex, kind, plex_items(removed, snapshot, library_root),
                           library_root, touch, wait=wait)


def reconcile_items(plex, kind, items, library_root, touch, wait=300):
    """Per affected item: rescan the touched folders; delete a removed
    copy's now-unavailable version only when the item keeps a version that
    plays (titles Sonarr/Radarr don't have — rule ``no-arr-title`` — may
    lose their last one: the owner chose to drop them — unless the link
    shares its file with a copy in an arr folder); if the removed copy
    was its last playable version, wait for Plex to move it to the kept path
    (Plex matches files by content), bumping the kept folder's mtime first
    when *touch*; otherwise report it stranded.  Finally put back a changed
    date added.

    Returns the buckets in ``RECONCILE_BUCKETS`` (rating keys) plus
    ``retry``: items not finished because Plex timed out or errored.  A
    section whose scan doesn't finish within *wait* seconds gets no
    deletions this time.
    """
    out = {k: [] for k in RECONCILE_BUCKETS}
    out['retry'] = []
    state = {'wait': wait}
    by_section = {}
    for it in items:
        by_section.setdefault(it['section'], []).append(it)
    sections = sorted(by_section.items())
    for n, (section, its) in enumerate(sections):
        # Kept copies as they are before anything here can touch them —
        # the section rescan included — to see one go missing on the way.
        kept_by_rk = {it['rating_key']: [k for k in _keep_paths(it, library_root)
                                         if os.path.lexists(k)] for it in its}
        try:
            if touch:
                for d in sorted({d for it in its if it.get('same_target')
                                 for d in it['keep_dirs']}):
                    _safe_touch(d)
            for rel_dir in sorted({os.path.dirname(rel) for it in its
                                   for rel in it['removed'] + it['keep']}):
                plex.scan_path(section, rel_dir)
            idle = plex.wait_idle(section, timeout=wait)
        except Exception as e:
            logger.warning("[dedup] Plex scan of section %s failed: %s", section, e)
            idle = False
        if not idle:
            for it in its:
                out['timeout'].append(it['rating_key'])
                out['retry'].append(it)
            continue
        for i, it in enumerate(its):
            try:
                _reconcile_item(plex, kind, it, library_root, touch, out, state)
            except Exception as e:
                logger.warning("[dedup] Plex item %s not reconciled: %s", it['rating_key'], e)
                out['failed'].append(it['rating_key'])
                out['retry'].append(it)
            lost = [k for k in kept_by_rk[it['rating_key']] if not os.path.lexists(k)]
            if lost:
                # Never routine (prod 10-27: 11 kept High Potential links
                # vanished after a run) — stop before touching anything else;
                # what wasn't reached is kept for a later retry.
                logger.error("[dedup] Kept copy gone after the Plex follow-up of item %s: %s — "
                             "stopping", it['rating_key'], ', '.join(lost))
                out['keep_lost'].append(it['rating_key'])
                out['retry'] += its[i + 1:] + [x for _s, rest in sections[n + 1:] for x in rest]
                return out
    return out


def _keep_paths(it, library_root):
    """Absolute paths of the copies an item's removals kept."""
    return [os.path.join(library_root, k) for k in it.get('keep', ())]


def _split_status(status, removed):
    # A version is "gone" only when ALL its parts were removed: deleting a
    # stacked version (cd1/cd2) would also delete its surviving part.
    gone = [m for m in status if m.rel_paths and set(m.rel_paths) <= removed and not m.exists]
    still = [m for m in status if set(m.rel_paths) & removed and m.exists]
    playing = [m for m in status if m.exists and not set(m.rel_paths) & removed]
    return gone, still, playing


def _reconcile_item(plex, kind, it, library_root, touch, out, state):
    from utils.plex_versions import item_type_code
    rk, section = it['rating_key'], it['section']
    removed, keep = set(it['removed']), set(it['keep'])
    status = plex.media_status(rk)
    gone, still, playing = _split_status(status, removed)
    renamed = False
    if gone and not playing and not it['drop_ok']:
        if touch and it['keep_dirs']:
            for d in it['keep_dirs']:
                _safe_touch(d)
                plex.scan_path(section, rel_to_root(d, library_root))
            if not plex.wait_idle(section, timeout=state.get('wait', 300)):
                out['timeout'].append(rk)
                out['retry'].append(it)
                return
            status = plex.media_status(rk)
            gone, still, playing = _split_status(status, removed)
        renamed = any(set(m.rel_paths) & keep for m in playing)
        if not playing:
            out['stranded'].append(rk)
    elif not gone and not still:
        renamed = any(set(m.rel_paths) & keep for m in playing)
    if renamed:
        out['renamed'].append(rk)
    if (gone and it.get('same_target') and not it['drop_ok']
            and not any(set(m.rel_paths) & keep for m in playing)):
        if rk not in out['stranded']:
            out['stranded'].append(rk)
        return
    if gone and (playing or it['drop_ok']):
        if 'deletion_allowed' not in state:
            state['deletion_allowed'] = plex.media_deletion_allowed()
        if not state['deletion_allowed']:
            out['deletion_disabled'].append(rk)
        else:
            # Re-read right before deleting: Plex may have re-pointed a
            # version since the check (two links to one file) — delete only a
            # version still naming exactly removed links, never a kept path.
            fresh = {m.media_id: m for m in plex.media_status(rk)}
            deleted = skipped = False
            for m in gone:
                now_m = fresh.get(m.media_id)
                if now_m is None:
                    continue   # already gone from Plex
                if (now_m.exists or not now_m.rel_paths or not set(now_m.rel_paths) <= removed
                        or set(now_m.rel_paths) & keep):
                    logger.info("[dedup] Not deleting Plex version %s of item %s — it now "
                                "names %s", m.media_id, rk, ', '.join(now_m.rel_paths))
                    skipped = True
                    continue
                plex.delete_media(rk, m.media_id)
                deleted = True
            if deleted:
                out['deleted'].append(rk)
            if skipped:
                out['delete_skipped'].append(rk)
    if playing and it['added_at']:
        now = plex.get_added_at(rk)
        if now and now != it['added_at']:
            plex.set_added_at(section, rk, item_type_code(kind), it['added_at'])
            ok = plex.get_added_at(rk) == it['added_at']
            out['date_fixed' if ok else 'date_failed'].append(rk)


def _protect(folder, protected):
    """Add an arr-owned folder and its direct subfolders (season dirs) —
    whether or not they exist yet — to *protected* (real paths)."""
    protected.add(os.path.realpath(folder))
    try:
        with os.scandir(folder) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False):
                    protected.add(os.path.realpath(e.path))
    except OSError:
        pass


def _local_path(arr_path, arr_root, local_root):
    """Rebase an arr-side file path onto the local library folder; None when
    the file isn't inside the arr's folder (it can't be the copy here)."""
    rel = os.path.relpath(arr_path, arr_root)
    if rel == '.' or rel.startswith('..'):
        return None
    return os.path.join(local_root, rel)


def arr_folder_name(arr_path):
    """Basename of an arr folder path ('' for a root-like path)."""
    name = os.path.basename(os.path.normpath(arr_path or ''))
    return '' if name in ('', '.', '..') else name


def sonarr_tracked(client, series, local_dir):
    """``{(season, episode): local path of Sonarr's tracked file}`` for one
    series.  Raises when Sonarr doesn't answer (strict calls)."""
    files = {f['id']: f.get('path', '')
             for f in client.get_episode_files(series['id'], strict=True) or []}
    tracked = {}
    for e in client.get_episodes(series['id'], strict=True) or []:
        path = files.get(e.get('episodeFileId'))
        local = _local_path(path, series['path'], local_dir) if path else None
        if local:
            tracked[(e.get('seasonNumber'), e.get('episodeNumber'))] = local
    return tracked


def series_aliases(series, taken=frozenset()):
    """Sonarr's alternate titles for a series record, minus any whose words
    name one of *taken* — other series' title idents, country tags aside
    (Daredevil: Born Again listed as "Daredevil" must not pass the 2015
    show's files as its own, nor "Ghosts (US)" listed as "Ghosts" those of
    "Ghosts (AU)")."""
    taken_keys = {k for k, _c in taken}
    out = []
    for a in series.get('alternateTitles') or ():
        t = a.get('title') if isinstance(a, dict) else None
        if t and _show_ident(_show_tokens(t))[0] not in taken_keys:
            out.append(t)
    return tuple(out)


def _other_title_idents(entries, own):
    """Title idents of every entry but *own* (matched on ``id``)."""
    return frozenset(_show_ident(_show_tokens(e.get('title') or '')) for e in entries
                     if e.get('id') != own.get('id'))


def radarr_tracked(movie, local_dir):
    """Local path of Radarr's tracked file for one movie, or None."""
    path = (movie.get('movieFile') or {}).get('path')
    if not movie.get('hasFile') or not path:
        return None
    return _local_path(path, movie['path'], local_dir)


def plan_arr_tv(client, local_tv, pairs, skipped=None):
    """Plan duplicate removals across every Sonarr series folder.

    Returns ``(removals, protected)`` — *protected* holds every Sonarr
    folder and season dir.  Sonarr is only asked about series whose folder
    holds more than one copy of some episode; a series Sonarr doesn't
    answer for is skipped.  ``get_all_series`` failing raises.
    """
    removals, protected = [], set()
    series = client.get_all_series(strict=True) or []
    for s in series:
        folder = arr_folder_name(s.get('path'))
        if not folder:
            continue
        local_dir = os.path.join(local_tv, folder)
        _protect(local_dir, protected)
        index = episode_index(local_dir)
        if index is None:
            logger.warning("[dedup] Skipping %r — its folder can't be read", s.get('title'))
            continue
        if not any(len(paths) > 1 for paths in index.values()):
            continue
        try:
            tracked = sonarr_tracked(client, s, local_dir)
        except Exception as e:
            logger.warning("[dedup] Skipping %r — Sonarr episode data unavailable: %s",
                           s.get('title'), e)
            continue
        aliases = series_aliases(s, _other_title_idents(series, s))
        removals += plan_series_duplicates(local_dir, tracked, pairs, s.get('title', ''),
                                           skipped=skipped, aliases=aliases,
                                           years=series_years(s, aliases))
    return removals, protected


def plan_arr_movies(client, local_movies, pairs, skipped=None):
    """Radarr counterpart of ``plan_arr_tv``."""
    removals, protected = [], set()
    for m in client.get_all_movies(strict=True) or []:
        folder = arr_folder_name(m.get('path'))
        if not folder:
            continue
        local_dir = os.path.join(local_movies, folder)
        _protect(local_dir, protected)
        try:
            if len(_media_entries(local_dir)) < 2:
                continue
        except OSError as e:
            logger.warning("[dedup] Skipping %r — its folder can't be read: %s", m.get('title'), e)
            continue
        removals += plan_movie_duplicates(local_dir, radarr_tracked(m, local_dir),
                                          pairs, m.get('title', ''), skipped=skipped,
                                          years=movie_years(m))
    return removals, protected
