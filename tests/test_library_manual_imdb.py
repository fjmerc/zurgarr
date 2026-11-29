"""Library detail: titles with no IMDb match still get the torrent search —
the first click asks for the IMDb id (typed or pasted as an imdb.com link)."""

import json
import re
import shutil
import subprocess

import pytest

from utils import library_page

HTML = library_page._LIBRARY_HTML
node = pytest.mark.skipif(shutil.which('node') is None, reason='node not installed')


def _between(start, end):
    return HTML[HTML.index(start):HTML.index(end)]


def _run(js):
    return subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout


@node
def test_page_scripts_parse():
    """Every inline <script> of the page is valid JavaScript."""
    scripts = re.findall(r'<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>', HTML, re.S)
    assert scripts
    for body in scripts:
        if '{{' in body and '}}' in body and 'function' not in body:
            continue
        r = subprocess.run(['node', '--check', '-'], input=body, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[:800]


@node
@pytest.mark.parametrize('text,want', [
    ('tt0133093', 'tt0133093'),
    ('  TT0133093 ', 'tt0133093'),
    ('tt12345678', 'tt12345678'),
    ('https://www.imdb.com/title/tt0133093/?ref_=fn_al_tt_1', 'tt0133093'),
    ('imdb.com/title/tt12345678', 'tt12345678'),
    ('', ''), ('0133093', ''), ('tt123456', ''), ('tt123456789', ''), ('matt1234567', ''),
    ('the matrix', ''), ('<script>tt0133093</script>', 'tt0133093'),
])
def test_parse_imdb_id(text, want):
    fn = _between('function _parseImdbId(text) {', 'function openSearchFromBtn(btn) {')
    out = _run(fn + ';process.stdout.write(_parseImdbId(' + json.dumps(text) + '))')
    assert out == want


HARNESS = r'''
var opened = [], asked = [], answer = %s;
function openSearchModal(id, type, season, episode) { opened.push([id, type, season, episode]); }
function askImdbId(title) { asked.push(title); return Promise.resolve(answer); }
function btn(attrs) { return {getAttribute: function(k) { return k in attrs ? attrs[k] : null; }}; }
%s
(async function() {
  %s
  await new Promise(function(r) { setTimeout(r, 0); });
  process.stdout.write(JSON.stringify({opened: opened, asked: asked}));
})();
'''


def _flow(answer, steps):
    src = _between('var _manualImdb = {};', '// Small dialog asking for an IMDb id')
    return json.loads(_run(HARNESS % (json.dumps(answer), src, steps)))


def test_a_typed_id_can_be_changed_from_the_search_modal():
    assert "onclick=\"changeManualImdb()\"" in HTML
    fn = _between('function changeManualImdb() {', '// Small dialog asking for an IMDb id')
    assert 'delete _manualImdb[' in fn and 'closeSearchModal();' in fn and 'openSearchFromBtn(btn);' in fn


SHOW = "{'data-imdb': '', 'data-mtype': 'series', 'data-media-title': 'The Show', 'data-year': '2020', 'data-label': 'The Show'}"
EP = "{'data-imdb': '', 'data-mtype': 'series', 'data-media-title': 'The Show', 'data-year': '2020', 'data-season': '0', 'data-episode': '3'}"


@node
def test_known_id_never_asks():
    r = _flow('tt9999999', "openSearchFromBtn(btn({'data-imdb': 'tt0133093', 'data-mtype': 'movie'}));")
    assert r == {'opened': [['tt0133093', 'movie', None, None]], 'asked': []}


@node
def test_missing_id_asks_once_and_is_remembered_for_the_title():
    r = _flow('tt7654321', f"openSearchFromBtn(btn({SHOW})); await new Promise(function(r){{setTimeout(r,0)}});"
                           f"openSearchFromBtn(btn({EP}));")
    assert r['asked'] == ['The Show']                       # the episode button did not ask again
    assert r['opened'] == [['tt7654321', 'series', None, None], ['tt7654321', 'series', 0, 3]]


@node
def test_cancel_opens_nothing_and_remembers_nothing():
    r = _flow('', f"openSearchFromBtn(btn({SHOW})); await new Promise(function(r){{setTimeout(r,0)}});"
                  f"openSearchFromBtn(btn({SHOW}));")
    assert r == {'opened': [], 'asked': ['The Show', 'The Show']}


@node
def test_remembered_id_is_per_title_type_and_year():
    other = SHOW.replace("'2020'", "'1999'")
    movie = SHOW.replace("'series'", "'movie'")
    r = _flow('tt7654321', f"openSearchFromBtn(btn({SHOW})); await new Promise(function(r){{setTimeout(r,0)}});"
                           f"openSearchFromBtn(btn({other})); openSearchFromBtn(btn({movie}));")
    assert len(r['asked']) == 3


def test_search_buttons_render_without_an_imdb_id():
    assert '_searchEnabled && movie.imdb_id' not in HTML
    assert '_searchEnabled && show.imdb_id' not in HTML
    assert '_detailItem && _detailItem.imdb_id' not in HTML
    assert HTML.count("data-imdb=\"' + escAttr(movie.imdb_id || '')") == 1
    assert HTML.count("data-imdb=\"' + escAttr(show.imdb_id || '')") == 1
    assert HTML.count("data-imdb=\"' + escAttr(_detailItem.imdb_id || '')") == 1


def test_prompt_dialog_is_labelled_and_escapes_the_title():
    dlg = _between('function askImdbId(title) {', 'function openSearchModal(')
    assert "esc(title || 'this title')" in dlg
    assert 'role="dialog" aria-modal="true" aria-labelledby="imdb-ask-title"' in dlg
    assert '<label for="imdb-ask-input"' in dlg and 'role="alert"' in dlg
    assert '_modalA11yOpen(overlay, input)' in dlg and '_modalA11yClose()' in dlg


def test_global_escape_shortcut_leaves_open_modals_alone():
    """The site-wide Escape handler runs before any modal's own (it is
    registered first): it must not run the page shortcut or preventDefault
    while a modal is open."""
    from utils import ui_common
    src = next(v for v in vars(ui_common).values()
               if isinstance(v, str) and "if(e.key==='Escape'){" in v and 'onKbEscape' in v)
    esc_block = src[src.index("if(e.key==='Escape'){"):src.index("if(editable)return;")]
    guard = esc_block.index("if(document.querySelector('dialog[open],.search-overlay,#confirm-delete-btn'))return;")
    assert guard < esc_block.index('document.activeElement.blur()') < esc_block.index('window.onKbEscape()')
