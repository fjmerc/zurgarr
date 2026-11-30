"""Every dashboard page's inline JavaScript must parse.

The pages are Python strings holding JS; a stray apostrophe inside a
single-quoted JS string (prod near-miss: "TorBox's" in the System page's
expiry note) kills the page's whole script while every Python test still
passes.  Each <script> block is syntax-checked with node; skipped when node
isn't installed.
"""
import os
import re
import shutil
import subprocess

import pytest

NODE = shutil.which('node')

pytestmark = pytest.mark.skipif(NODE is None, reason='node not installed')


def _pages():
    from utils.system_page import get_system_html
    from utils.library_page import get_library_html
    from utils.activity_page import get_activity_html
    from utils.how_it_works import get_how_it_works_html
    from utils.status_server import get_dashboard_html
    from utils.settings_page import get_settings_html
    from utils.settings_api import get_env_schema, get_plex_debrid_schema
    return {
        'status': get_dashboard_html,
        'system': get_system_html,
        'library': get_library_html,
        'activity': get_activity_html,
        'how_it_works': get_how_it_works_html,
        'settings': lambda: get_settings_html(get_env_schema(), get_plex_debrid_schema()),
    }


@pytest.mark.parametrize('page', ['status', 'system', 'library', 'activity',
                                  'how_it_works', 'settings'])
def test_inline_scripts_parse(page, tmp_path):
    html = _pages()[page]()
    blocks = [js for attrs, js in re.findall(
        r'<script(?![^>]*\bsrc=)([^>]*)>(.*?)</script>', html, re.S | re.I)
        # data blocks (type="application/json") aren't scripts
        if not re.search(r'\btype\s*=\s*["\']?(?!text/javascript|module)', attrs, re.I)]
    assert blocks, f'{page}: no inline scripts found'
    for i, js in enumerate(blocks):
        f = tmp_path / f'{page}_{i}.js'
        f.write_text(js, encoding='utf-8')
        r = subprocess.run([NODE, '--check', str(f)], capture_output=True, text=True)
        assert r.returncode == 0, f'{page} script #{i}:\n{r.stderr[:800]}'
