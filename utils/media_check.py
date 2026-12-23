"""Is a video plausibly the film or episode it claims to be?

Fake releases carry a real, playable video — a clip of a couple of minutes
named like the episode — so names and extensions can't tell them apart.
Their length can: it is compared with the runtime Sonarr/Radarr lists.

Every "don't know" (no runtime, ffprobe failed or timed out) counts as fine:
a slow mount must never get a good release rejected.
"""

import os
import subprocess

from utils.logger import get_logger

logger = get_logger()

# Shorter than this share of the listed runtime = not the real thing.  Sonarr
# lists one runtime per series and it can be off by a lot (a 22-minute show
# listed at 60), so episodes get far more slack than films.
MIN_SHARE_EPISODE = 0.25
MIN_SHARE_MOVIE = 0.5

# Below this size per listed minute a file is worth opening.  Lets the library
# scan check only the suspicious few instead of reading every file it links.
SUSPICIOUS_BYTES_PER_MIN = 12 * 1024 * 1024

_PROBE_TIMEOUT_SEC = 20


def probe_minutes(path, timeout=_PROBE_TIMEOUT_SEC):
    """Length of the video at *path* in minutes, or None when unknown."""
    try:
        proc = subprocess.Popen(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=nw=1:nk=1', path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as e:
        logger.debug(f"[media_check] ffprobe not started: {e}")
        return None
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Killed but not waited for: a read stuck on a dead mount can't be
        # interrupted, and waiting would hang the caller with it.
        proc.kill()
        logger.debug(f"[media_check] ffprobe timed out on {path}")
        return None
    try:
        minutes = float(out.decode('ascii', 'ignore').strip()) / 60
    except ValueError:
        return None
    return minutes if minutes > 0 else None


def too_short(path, listed_minutes, is_tv):
    """Why the video at *path* can't be the real thing, or None."""
    try:
        listed = float(listed_minutes or 0)
    except (TypeError, ValueError):
        return None
    if listed <= 0:
        return None
    minutes = probe_minutes(path)
    if minutes is None:
        return None
    if minutes >= listed * (MIN_SHARE_EPISODE if is_tv else MIN_SHARE_MOVIE):
        return None
    return f'video runs {minutes:.1f} min, expected about {listed:.0f}'


def suspiciously_small(path, listed_minutes):
    """True when *path* is small enough for its listed runtime to be worth probing."""
    try:
        return bool(listed_minutes) and os.path.getsize(path) < float(listed_minutes) * SUSPICIOUS_BYTES_PER_MIN
    except (OSError, TypeError, ValueError):
        return False
