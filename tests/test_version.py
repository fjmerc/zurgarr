"""version.build_commit: which commit is running, shown beside VERSION."""
import pytest

import version

SHA = '6fbc5fa0123456789abcdef0123456789abcdef0'


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv('ZURGARR_COMMIT', raising=False)
    version.build_commit.cache_clear()
    yield
    version.build_commit.cache_clear()


def _checkout(tmp_path, head, refs=None, packed=None):
    git = tmp_path / '.git'
    git.mkdir()
    (git / 'HEAD').write_text(head + '\n')
    for ref, sha in (refs or {}).items():
        p = git.joinpath(*ref.split('/'))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(sha + '\n')
    if packed:
        (git / 'packed-refs').write_text('# pack-refs with: peeled fully-peeled sorted\n'
                                         + ''.join(f'{s} {r}\n' for r, s in packed.items()))
    return str(tmp_path)


def test_stamped_image_commit_wins(monkeypatch):
    monkeypatch.setenv('ZURGARR_COMMIT', '6FBC5FA0123')   # long stamps are cut to 7
    assert version.build_commit() == '6fbc5fa'
    assert version.version_label() == f'{version.VERSION} (6fbc5fa)'


@pytest.mark.parametrize('junk', ['unknown', '', 'not-a-sha', '$(rm -rf /)', 'abc'])
def test_unusable_stamp_falls_back(monkeypatch, junk):
    monkeypatch.setenv('ZURGARR_COMMIT', junk)
    monkeypatch.setattr(version, '_git_head_sha', lambda root: None)
    assert version.build_commit() is None
    assert version.version_label() == version.VERSION


def test_checkout_branch_ref(tmp_path):
    root = _checkout(tmp_path, 'ref: refs/heads/master', refs={'refs/heads/master': SHA})
    assert version._git_head_sha(root) == SHA


def test_checkout_packed_ref(tmp_path):
    root = _checkout(tmp_path, 'ref: refs/heads/master', packed={'refs/heads/master': SHA})
    assert version._git_head_sha(root) == SHA


def test_detached_head(tmp_path):
    assert version._git_head_sha(_checkout(tmp_path, SHA)) == SHA


@pytest.mark.parametrize('head', ['ref: refs/heads/gone', 'garbage'])
def test_unreadable_checkout_is_unknown(tmp_path, head):
    assert version._git_head_sha(_checkout(tmp_path, head)) is None


def test_no_checkout_is_unknown(tmp_path):
    assert version._git_head_sha(str(tmp_path)) is None


def test_worktree_gitdir_file(tmp_path):
    """A worktree's .git is a file pointing at its gitdir; branch refs live
    in the main repository (commondir)."""
    main = tmp_path / 'main' / '.git'
    (main / 'refs' / 'heads').mkdir(parents=True)
    (main / 'refs' / 'heads' / 'feature').write_text(SHA + '\n')
    wt_git = main / 'worktrees' / 'wt'
    wt_git.mkdir(parents=True)
    (wt_git / 'HEAD').write_text('ref: refs/heads/feature\n')
    (wt_git / 'commondir').write_text('../..\n')
    wt = tmp_path / 'wt'
    wt.mkdir()
    (wt / '.git').write_text(f'gitdir: {wt_git}\n')
    assert version._git_head_sha(str(wt)) == SHA
