"""Place a release's files on Sonarr's episode numbers.

Sonarr (TheTVDB) and TMDB can split a show's seasons differently: TMDB's
Sister Wives season 2 has 23 episodes, Sonarr's seasons 2 and 3 share them.
A pack may follow either, so its own numbers can't be trusted to be
Sonarr's.  Pure functions: no Sonarr, TMDB or disk access.
"""

import re
import unicodedata

from utils.library_dedup import _GENERIC_TITLE_WORDS, _SHOW_STOPWORDS, parse_episode_numbers
from utils.tmdb import _TAG_WORDS, _TITLE_MIN_CHARS, _name_tokens, _title_window

# Placeholder episode numbers: files with no SxxEyy get 1000+N from the
# scanner; a tagged file we can't place on Sonarr's numbers gets this plus
# its own number.  Both read as "not a real episode number" (>= 1000).
UNPLACED = 2000

# Titles made only of these ("Episode 3", "Season Finale") fit any season.
_GENERIC = _GENERIC_TITLE_WORDS | _SHOW_STOPWORDS | {
    'season', 'series', 'premiere', 'special', 'of'}

# "S02E01", or "S02.E01" written apart.
_TAG = re.compile(r'S\d{1,2}(?:(?<=S\d\d)[ ._])?E\d{1,2}', re.IGNORECASE)
# What may follow the episode title in a file name.  Anything else means the
# name goes on, i.e. it is a longer title ("The Price" / "The Price Of ...").
_AFTER_TITLE = re.compile(
    r'\d{3,4}[pi]|4k|uhd|web|webdl|hdtv|pdtv|sdtv|dvd|dvdrip|bdrip|brrip|hdrip|amzn|nf|dsnp'
    r'|hulu|max|hmax|atvp|pcok|aac\w*|ac3|dd[p5]?\w*|dts|[xh]26[45]|[xh]|hevc|xvid|divx|avc'
    r'|mkv|mp4|avi|m4v|mov|wmv|flv|ts|webm')


def _title_match(own, name, episodes, show_tokens):
    """The Sonarr number whose episode title follows the file's tag, or None.
    The longest title wins; a title several episodes share says nothing
    unless one of them is the file's own number."""
    window = _title_window(_name_tokens(name))
    best, hits = 0, []
    for ep in episodes:
        t = _name_tokens(ep.get('title'))
        if (all(w.isdigit() or w in _GENERIC for w in t)
                or len(''.join(t)) < _TITLE_MIN_CHARS or set(t) <= (_TAG_WORDS | show_tokens)
                or window[:len(t)] != t):
            continue
        after = window[len(t):]
        if after and after[0] not in _TAG_WORDS and not _AFTER_TITLE.fullmatch(after[0]):
            continue
        key = (ep['seasonNumber'], ep['episodeNumber'])
        if len(t) > best:
            best, hits = len(t), [key]
        elif len(t) == best:
            hits.append(key)
    if len(hits) == 1:
        return hits[0]
    return own if own in hits else None


def _by_air_date(episodes, tmdb_episodes):
    """``{TMDB number: Sonarr number}`` for episodes that are the only one
    of their day in both lists."""
    def only_one_a_day(pairs):
        days = {}
        for day, key in pairs:
            if day:
                days.setdefault(day, []).append(key)
        return {day: keys[0] for day, keys in days.items() if len(keys) == 1}
    ours = only_one_a_day((e.get('airDate'), (e['seasonNumber'], e['episodeNumber']))
                          for e in episodes)
    theirs = only_one_a_day((e.get('air_date'), (e['season'], e['number']))
                            for e in tmdb_episodes)
    return {key: ours[day] for day, key in theirs.items() if day in ours}


def place_on_sonarr(files, sonarr_episodes, tmdb_episodes, show_title):
    """``{file's own (season, episode): Sonarr's (season, episode)}``.

    *files* maps each file's own number to its name.  A file is placed by its
    episode title.  Without one, by the numbering the release follows —
    Sonarr's own, or TMDB's translated through air dates: a numbering that
    contradicts any title is out, Sonarr's is also out when the release has a
    number Sonarr doesn't, and while both remain they must agree on the file
    (so an untitled pack waits until TMDB's dates are known).  Files that
    can't be placed clearly (specials included) are left out.
    """
    episodes = [e for e in sonarr_episodes or ()
                if e.get('seasonNumber') and e.get('episodeNumber')]
    numbers = {(e['seasonNumber'], e['episodeNumber']) for e in episodes}
    show_tokens = set(_name_tokens(show_title))
    regular = {k: n for k, n in files.items() if k[0] and k[1]}

    by_title = {}
    for key, name in regular.items():
        hit = _title_match(key, name, episodes, show_tokens)
        if hit:
            by_title[key] = hit
    dated = _by_air_date(episodes, tmdb_episodes or ())
    own_ok = set(regular) <= numbers and all(k == v for k, v in by_title.items())
    dated_ok = all(dated.get(k, v) == v for k, v in by_title.items())

    placed = {}
    for key, name in regular.items():
        target = by_title.get(key)
        if target is None:
            if own_ok and not dated_ok:
                target = key
            elif dated_ok and (not own_ok or dated.get(key) == key):
                target = dated.get(key)
        # Only a plain single-episode name can be given another number, and
        # only one the scanner can read back (two digits).
        if target and (target == key or (max(target) < 100
                                         and parse_episode_numbers(name) == [key])):
            placed[key] = target
    targets = list(placed.values())
    return {k: v for k, v in placed.items() if targets.count(v) == 1}


# Words release names put near the title that are no part of one, on top of
# _TAG_WORDS.
_NOT_TITLE = {'dual', 'final', 'cut', 'audio', 'version', 'edition', 'and', 'pt', 'part'}
# "-KILLERS.mkv", "-NTb[rartv].mkv": the release group.
_GROUP_RE = re.compile(r'-[a-z0-9]+(?:\[[^\]]*\])?(?=\.\w{2,4}$)', re.IGNORECASE)
_NO_TITLE = {'tba', 'tbd'}


def _title_words(text):
    """``_name_tokens`` with accents folded ("Tiburón" / "Tiburon"), "Pt"
    read as "Part" and "and" dropped (names may write "&")."""
    text = unicodedata.normalize('NFKD', text or '')
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return ['part' if w == 'pt' else w for w in _name_tokens(text) if w != 'and']


def _telling_words(words, show_words):
    """The words of a title that can tell it from another episode's."""
    return {w for w in words if len(w) > 2 and not w.isdigit() and w not in _GENERIC
            and w not in _TAG_WORDS and w not in _NOT_TITLE and w not in show_words}


def _said_title(words):
    """``(title part, everything)`` after the episode tag in a name's words."""
    window = _title_window(words)
    end = next((i for i, w in enumerate(window)
                if w in _TAG_WORDS or _AFTER_TITLE.fullmatch(w)), len(window))
    return window[:end], window


def _alike(words, others):
    """True when a word of each begins the same: "Nights" / "Night"."""
    return any(a[:4] == b[:4] for a in words for b in others)


def title_confirms(name, title, show_title):
    """True when every word of an episode *title* is in the file *name*, in
    whatever order ("Survivorman Bigfoot: Mystery of Bigfoot Mountain" in
    "Survivorman-Bigfoot.S02E03.Mystery.of.Bigfoot.Mountain").  At least two
    of them must not be the show's own, and the file must hold one episode."""
    words = _title_words(title)
    if (len(_telling_words(words, set(_title_words(show_title)))) < 2
            or len(parse_episode_numbers(name)) != 1):
        return False
    said_in = _title_words(name)
    said, window = _said_title(said_in)
    before = said_in[:len(said_in) - len(window)]
    return set(words) <= set(before) | set(said)


def title_says_other(key, name, episodes, show_title):
    """The episodes of the same season that the title in a file's *name*
    fits instead of the one its number *key* gives; empty when nothing
    speaks against the number.  Only a reason to doubt it: a release can
    also carry the right episode under a wrong title.

    The file's title must have nothing of its own episode's title, and
    either be another's or share a long word with one ("Mexican Desert
    Island" / "Tiburón Island Coast").  Or another's whole title (two words
    or more) is in the name and says more than what fits its own.  Names of
    several episodes and episodes Sonarr has no title for yet say nothing.
    """
    if len(parse_episode_numbers(name)) != 1:
        return []
    show = set(_title_words(show_title))
    titles = {(e['seasonNumber'], e['episodeNumber']): _telling_words(
        _title_words(e.get('title')), show) - _NO_TITLE
        for e in episodes or () if e.get('seasonNumber') and e.get('episodeNumber')}
    own = titles.get(key)
    if not own:
        return []
    title, window = _said_title(_title_words(_GROUP_RE.sub('', name)))
    said, whole = _telling_words(title, show), _telling_words(window, show)
    if own <= whole:
        return []

    def fits(words):
        if len(words) > 1 and words <= whole and len(words) > len(own & whole):
            return True
        return bool(said) and not _alike(own, said) and (
            said == words or (len(said) > 1 and any(len(w) > 4 for w in words & said)))
    return sorted(k for k, words in titles.items()
                  if k != key and k[0] == key[0] and words and fits(words))


def retag(filename, season, episode):
    """*filename* with its SxxEyy tag saying (*season*, *episode*), so Sonarr
    reads the link as the episode it is; None for a tagged file that has no
    real number (``UNPLACED``).  A tag written apart ("S02.E01") is closed up,
    so every reader of the link understands it.  Untagged names are returned
    as they are."""
    m = _TAG.search(filename)
    if not m:
        return filename
    own = tuple(int(n) for n in re.findall(r'\d+', m.group(0)))
    if own == (season, episode) and re.fullmatch(r'S\d+E\d+', m.group(0), re.IGNORECASE):
        return filename
    if episode >= 1000:
        return None
    return f'{filename[:m.start()]}S{season:02d}E{episode:02d}{filename[m.end():]}'
