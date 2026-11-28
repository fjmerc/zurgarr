"""Settings: Save & Apply first shows what is about to change."""

import json
import re
import shutil
import subprocess

import pytest

from utils import settings_page

HTML = settings_page._SETTINGS_HTML
node = pytest.mark.skipif(shutil.which('node') is None, reason='node not installed')


def _between(start, end):
    return HTML[HTML.index(start):HTML.index(end)]


@node
def test_page_scripts_parse():
    scripts = re.findall(r'<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>', HTML, re.S)
    assert scripts
    for body in scripts:
        r = subprocess.run(['node', '--check', '-'], input=body, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[:800]


def _rows(fields):
    src = _between('function _settingShown(type, v) {', 'function describeEnvChanges() {')
    out = subprocess.run(['node', '-e', src + ';process.stdout.write(JSON.stringify(envChangeRows(' + json.dumps(fields) + ')))'],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


@node
def test_plain_values_show_old_and_new():
    rows = _rows([{'key': 'PLEX_ADDRESS', 'label': 'Plex address', 'type': 'url',
                   'current': 'http://plex:32400', 'saved': '', 'clear': False},
                  {'key': 'PD_ENABLED', 'label': 'plex_debrid', 'type': 'boolean',
                   'current': 'true', 'saved': '', 'clear': False},
                  {'key': 'LOG_LEVEL', 'label': '', 'type': 'select', 'current': 'DEBUG', 'saved': 'INFO', 'clear': False}])
    assert rows == [
        {'key': 'PLEX_ADDRESS', 'label': 'Plex address', 'from': '(empty)', 'to': 'http://plex:32400'},
        {'key': 'PD_ENABLED', 'label': 'plex_debrid', 'from': 'off', 'to': 'on'},
        {'key': 'LOG_LEVEL', 'label': 'LOG_LEVEL', 'from': 'INFO', 'to': 'DEBUG'},
    ]


@node
@pytest.mark.parametrize('saved,current,clear,want', [
    ('old-secret-value', 'new-secret-value', False, ('(set)', '(changed, hidden)')),
    ('', 'new-secret-value', False, ('(empty)', '(set, hidden)')),
    ('old-secret-value', '', False, ('(set)', '(empty)')),
    ('old-secret-value', 'old-secret-value', True, ('(set)', '(default)')),
])
def test_a_secret_value_is_never_shown(saved, current, clear, want):
    rows = _rows([{'key': 'RD_API_KEY', 'label': 'Real-Debrid key', 'type': 'secret',
                   'current': current, 'saved': saved, 'clear': clear}])
    assert (rows[0]['from'], rows[0]['to']) == want
    assert 'secret-value' not in json.dumps(rows)


@node
def test_pending_clear_and_long_values():
    rows = _rows([{'key': 'A', 'label': 'A', 'type': 'string', 'current': 'x', 'saved': 'kept', 'clear': True},
                  {'key': 'B', 'label': 'B', 'type': 'string', 'current': 'y' * 200, 'saved': '', 'clear': False}])
    assert (rows[0]['from'], rows[0]['to']) == ('kept', '(default)')
    assert len(rows[1]['to']) == 78 and rows[1]['to'].endswith('…')


def test_save_asks_before_posting_and_can_be_cancelled():
    fn = _between('async function envSave() {', 'function envReset()')
    ask = fn.index('if (pending.length && !(await confirmEnvChanges(pending))) return;')
    assert fn.index('const pending = describeEnvChanges();') < ask < fn.index("fetch('/api/settings/env'")
    assert ask < fn.index("setButtonLoading('btn-env-save', true")     # a cancel leaves the button untouched


def test_dialog_never_parses_values_as_html():
    dlg = _between('function confirmEnvChanges(rows) {', 'async function envSave() {')
    for field in ('r.label', 'r.key', 'r.from', 'r.to'):
        assert '.textContent = ' + field in dlg
    # the only innerHTML is the static skeleton
    assert dlg.count('innerHTML') == 1 and 'rows' not in dlg[dlg.index('innerHTML'):dlg.index('document.body.appendChild(dlg)')]
    assert "aria-labelledby', 'env-diff-title'" in dlg and 'dlg.showModal()' in dlg


@node
@pytest.mark.parametrize('key,ftype,value', [
    ('NOTIFICATION_URL', 'string', 'discord://123456/abcdef-token-value'),
    ('TORRENTIO_URL', 'url', 'https://user:hunter2-token-value@torrentio.example/'),
    ('SOME_URL', 'url', 'https://example.org/feed?apikey=abc-token-value'),
])
def test_values_that_carry_credentials_are_hidden_too(key, ftype, value):
    rows = _rows([{'key': key, 'label': key, 'type': ftype, 'current': value, 'saved': '', 'clear': False},
                  {'key': key, 'label': key, 'type': ftype, 'current': 'x', 'saved': value, 'clear': True}])
    assert 'token-value' not in json.dumps(rows)
    assert rows[0]['to'] == '(set, hidden)' and (rows[1]['from'], rows[1]['to']) == ('(set)', '(default)')


@node
def test_an_ordinary_url_is_shown():
    rows = _rows([{'key': 'PLEX_ADDRESS', 'label': 'Plex', 'type': 'url', 'current': 'http://plex:32400', 'saved': 'http://old:32400', 'clear': False}])
    assert (rows[0]['from'], rows[0]['to']) == ('http://old:32400', 'http://plex:32400')


def test_save_ignores_a_second_call_while_the_dialog_is_open():
    fn = _between('async function envSave() {', 'function envReset()')
    guard = fn.index("if (document.querySelector('#env-diff-dialog[open]')) return;")
    assert guard < fn.index('const pending = describeEnvChanges();')


def test_shared_confirm_dialog_resets_its_answer_before_opening():
    """A close by Escape keeps the dialog's previous returnValue: without the
    reset, Escape after an earlier confirm would count as a yes."""
    from utils import ui_common
    src = next(v for v in vars(ui_common).values() if isinstance(v, str) and 'function showConfirm(' in v)
    fn = src[src.index('function showConfirm('):]
    assert fn.index("dlg.returnValue='';") < fn.index('dlg.showModal();')
