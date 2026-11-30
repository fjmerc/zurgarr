import functools
import os

VERSION = '2.21.0'

_SHA_CHARS = frozenset('0123456789abcdef')
_SHORT = 7   # one length for image stamps and checkouts alike


def _read(path):
    with open(path, encoding='utf-8') as f:
        return f.read().strip()


def _git_head_sha(root):
    """The commit a source checkout at *root* has checked out, read from
    ``.git`` directly (no git binary, no subprocess); None when there is no
    readable checkout (the image excludes ``.git`` from its build context).
    A worktree's ``.git`` file ("gitdir: ...") is followed, with branch refs
    read from the main repository (its ``commondir``)."""
    git_dir = os.path.join(root, '.git')
    try:
        if os.path.isfile(git_dir):
            pointer = _read(git_dir)
            if not pointer.startswith('gitdir: '):
                return None
            git_dir = os.path.join(root, pointer[8:].strip())
        refs_dir = git_dir
        if os.path.isfile(os.path.join(git_dir, 'commondir')):
            refs_dir = os.path.join(git_dir, _read(os.path.join(git_dir, 'commondir')))
        head = _read(os.path.join(git_dir, 'HEAD'))
        if head.startswith('ref: '):
            ref = head[5:].strip()
            ref_path = os.path.join(refs_dir, *ref.split('/'))
            if os.path.isfile(ref_path):
                head = _read(ref_path)
            else:
                head = ''
                with open(os.path.join(refs_dir, 'packed-refs'), encoding='utf-8') as f:
                    for line in f:
                        parts = line.split()
                        if len(parts) == 2 and parts[1] == ref:
                            head = parts[0]
                            break
    except OSError:
        return None
    head = head.lower()
    return head if len(head) == 40 and set(head) <= _SHA_CHARS else None


@functools.lru_cache(maxsize=1)
def build_commit():
    """Short commit this build came from, or None when unknown.

    The image gets it from the ``ZURGARR_COMMIT`` build argument
    (``docker build --build-arg ZURGARR_COMMIT=$(git rev-parse --short HEAD)``),
    baked in as an env var; a source checkout reads its own ``.git``.  So the
    status page and the startup log say exactly which code is running —
    VERSION alone stays the same across every commit between releases.
    """
    stamped = (os.environ.get('ZURGARR_COMMIT') or '').strip().lower()
    if len(stamped) >= 7 and set(stamped) <= _SHA_CHARS:
        return stamped[:_SHORT]
    sha = _git_head_sha(os.path.dirname(os.path.abspath(__file__)))
    return sha[:_SHORT] if sha else None


def version_label():
    """"2.21.0 (6fbc5fa)", or just "2.21.0" when the build commit is unknown."""
    commit = build_commit()
    return f'{VERSION} ({commit})' if commit else VERSION
