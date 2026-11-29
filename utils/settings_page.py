"""HTML template for the web-based settings editor.

Generates a single-page settings form with two tabs (Zurgarr env vars
and plex_debrid settings.json). Communicates with /api/settings/* endpoints.
"""

import json


def get_settings_html(env_schema, pd_schema):
    """Return the complete settings editor HTML page with shared CSS and nav.

    Args:
        env_schema: The env var schema dict from get_env_schema()
        pd_schema: The plex_debrid schema dict from get_plex_debrid_schema()
    """
    from utils.ui_common import (get_base_head, get_nav_html, THEME_TOGGLE_JS,
                                 WANTED_BADGE_JS, KEYBOARD_JS, TOAST_JS)
    # Escape </ to prevent script tag breakout in JSON-in-HTML context
    env_json = json.dumps(env_schema).replace('</', '<\\/')
    pd_json = json.dumps(pd_schema).replace('</', '<\\/')
    html = _SETTINGS_HTML
    html = html.replace('__BASE_HEAD__', get_base_head('Zurgarr Settings'))
    html = html.replace('__NAV_HTML__', get_nav_html('settings'))
    html = html.replace('__THEME_TOGGLE_JS__', THEME_TOGGLE_JS + KEYBOARD_JS + TOAST_JS)
    html = html.replace('__WANTED_BADGE_JS__', WANTED_BADGE_JS)
    html = html.replace('__ENV_SCHEMA_JSON__', env_json)
    html = html.replace('__PD_SCHEMA_JSON__', pd_json)
    return html


_SETTINGS_HTML = r'''<!DOCTYPE html>
<html lang="en">
<head>
__BASE_HEAD__
</head>
<body>
__NAV_HTML__
<main class="main-content">
<style>
.main-content{max-width:900px}

/* Tabs */
.tabs{display:flex;gap:0;margin-bottom:16px;border-bottom:2px solid var(--border)}
.tab{padding:10px 20px;cursor:pointer;color:var(--text2);font-size:.9em;font-weight:500;border-bottom:2px solid transparent;margin-bottom:-2px;transition:color .15s,border-color .15s;user-select:none}
.tab:hover{color:var(--text)}
.tab.active{color:var(--blue);border-bottom-color:var(--blue)}
.tab.dirty::after{content:' *';color:var(--yellow);font-weight:700}
.tab-content{display:none}
.tab-content.active{display:block}

/* Search filter */
.search-bar{margin-bottom:14px}
.search-bar input{width:100%;background:var(--input-bg);border:1px solid var(--input-border);border-radius:6px;padding:9px 12px 9px 34px;color:var(--text);font-size:.85em;outline:none;transition:border-color .15s;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' fill='%23636e7b' viewBox='0 0 16 16'%3E%3Cpath d='M11.742 10.344a6.5 6.5 0 1 0-1.397 1.398l3.85 3.85a1 1 0 0 0 1.415-1.414l-3.85-3.85zm-5.242.156a5 5 0 1 1 0-10 5 5 0 0 1 0 10z'/%3E%3C/svg%3E");background-repeat:no-repeat;background-position:10px center}
.search-bar input:focus{border-color:var(--input-focus)}
.search-bar .search-count{font-size:.75em;color:var(--text2);margin-top:4px}

/* Category sections */
.category{background:var(--card);border:1px solid var(--border);border-radius:8px;margin-bottom:12px;overflow:hidden}
.cat-header{display:flex;justify-content:space-between;align-items:center;padding:14px 16px;cursor:pointer;user-select:none;transition:background .15s}
.cat-header:hover{background:#1c2129}
.cat-header h2{font-size:.9em;font-weight:600;color:var(--text);display:flex;align-items:center;gap:8px}
.cat-header .desc{font-size:.8em;color:var(--text2);font-weight:400}
.cat-header .arrow{color:var(--text3);font-size:.8em;transition:transform .2s}
.cat-header.open .arrow{transform:rotate(180deg)}
.cat-body{padding:0 16px 16px;display:none}
.cat-body.open{display:block}

/* Hidden fields toggle */
.advanced-toggle{font-size:.8em;color:var(--text3);cursor:pointer;padding:8px 0 4px;border-top:1px solid var(--border2);margin-top:8px;user-select:none}
.advanced-toggle:hover{color:var(--blue)}
.advanced-fields{display:none}
.advanced-fields.open{display:block}

/* Form fields */
.field{display:grid;grid-template-columns:200px 1fr;gap:8px 16px;align-items:start;padding:10px 0;border-bottom:1px solid var(--border2)}
.field:last-child{border-bottom:none}
.field-label{font-size:.85em;color:var(--text);padding-top:6px;display:flex;flex-direction:column;gap:3px}
.field-label .key{font-family:monospace;font-size:.75em;color:var(--text3)}
.field-label .required{color:var(--red);margin-left:2px}
.field-help{font-size:.75em;color:var(--text2);margin-top:4px}
.field-input{display:flex;flex-direction:column;gap:4px}
.field-error{font-size:.75em;color:var(--red);display:none}
.field-error.show{display:block}

input[type="text"],input[type="password"],input[type="number"],input[type="url"],select,textarea{
  width:100%;background:var(--input-bg);border:1px solid var(--input-border);border-radius:6px;padding:8px 10px;color:var(--text);font-size:.85em;font-family:inherit;outline:none;transition:border-color .15s
}
input:focus,select:focus,textarea:focus{border-color:var(--input-focus)}
input.invalid,select.invalid,textarea.invalid{border-color:var(--red)}
select{cursor:pointer;appearance:auto}
textarea{min-height:120px;resize:vertical;font-family:monospace;font-size:.8em;line-height:1.5}

/* Checkbox / toggle */
.toggle-wrap{display:flex;align-items:center;gap:8px;padding-top:4px}
.toggle{position:relative;width:40px;height:22px;flex-shrink:0}
.toggle input{position:absolute;opacity:0;width:0;height:0;pointer-events:none}
.toggle .slider{position:absolute;inset:0;background:var(--border);border-radius:22px;cursor:pointer;transition:.2s}
.toggle .slider:before{content:'';position:absolute;height:16px;width:16px;left:3px;bottom:3px;background:var(--text2);border-radius:50%;transition:.2s}
.toggle input:checked+.slider{background:var(--green)}
.toggle input:checked+.slider:before{transform:translateX(18px);background:#fff}

/* Checkbox/radio groups */
.check-group{display:flex;flex-wrap:wrap;gap:6px;padding-top:4px}
.check-item{display:flex;align-items:center;gap:6px;padding:5px 10px;background:var(--bg);border:1px solid var(--border2);border-radius:6px;font-size:.83em;cursor:pointer;transition:border-color .15s}
.check-item:hover{border-color:var(--blue)}
.check-item input{accent-color:var(--blue)}
.check-item.checked{border-color:var(--green);background:#3fb9500d}

/* Password field with toggle */
#env-diff-dialog{max-width:min(560px,calc(100vw - 32px));width:100%}
#env-diff-list{list-style:none;margin:0 0 20px;padding:0;max-height:min(50vh,420px);overflow-y:auto}
#env-diff-list li{padding:8px 0;border-bottom:1px solid var(--border2)}
#env-diff-list li:last-child{border-bottom:none}
.env-diff-name{font-size:.9em;color:var(--text)}
.env-diff-key{margin-left:8px;font-family:monospace;font-size:.8em;color:var(--text3)}
.env-diff-val{margin-top:3px;font-size:.85em;overflow-wrap:anywhere}
.env-diff-from{color:var(--text2);text-decoration:line-through}
.env-diff-to{color:var(--text);font-weight:600}
.secret-wrap{display:flex;gap:6px;flex-wrap:wrap}
.secret-wrap input{flex:1;min-width:200px}
.secret-wrap .btn.copied{color:var(--green);border-color:var(--green)}

/* List inputs */
.list-container{display:flex;flex-direction:column;gap:6px}
.list-row{display:flex;gap:6px;align-items:center}
.list-row input{flex:1}
.list-row .pair-input{display:flex;gap:6px;flex:1}
.list-row .pair-input input{flex:1}
.list-row .btn-icon:hover{border-color:var(--red);color:var(--red)}
.btn-icon.add{color:var(--green)}
.btn-icon.add:hover{border-color:var(--green);color:var(--green)}
.list-labels{display:flex;gap:6px;font-size:.75em;color:var(--text3);margin-bottom:2px}
.list-labels span{flex:1}
.list-labels .spacer{width:28px;flex-shrink:0}

/* Buttons */
.actions{display:flex;gap:10px;margin-top:20px;flex-wrap:wrap}

/* Responsive */
@media(max-width:768px){
  .field{grid-template-columns:1fr;gap:4px}
  .field-label{padding-top:0}
  .tabs{overflow-x:auto}
}
@media(max-width:600px){
  /* Default flex min-width is content-sized, so a long URL/path in a .list-row
     input keeps the row from shrinking and pushes the delete button offscreen.
     Zero it out so the input can compress to the available flex track. */
  .list-row input,.list-row .pair-input input{min-width:0}
  .list-row .pair-input{min-width:0;flex-wrap:wrap}
  /* 9-char OAuth device codes can overflow at 1.8em + .15em letter-spacing. */
  .oauth-panel .oauth-code{font-size:1.3em;letter-spacing:.1em;word-break:break-all}
}

/* Settings spinner has margin-right for inline use */
.spinner{margin-right:6px}

/* Init-time "Loading settings…" placeholder shown while the
   /api/settings/{env,plex-debrid} fetches resolve. */
.loading-state{display:flex;align-items:center;justify-content:center;padding:40px 16px;color:var(--text3);font-size:.95em}

/* inlineConfirm modal — replaces blocking browser confirm() dialogs with
   an in-page overlay that can render rich content and match the app's
   style. Promise-returning; no state kept outside the overlay DOM. */
.confirm-overlay{position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:10000;display:flex;align-items:center;justify-content:center;padding:20px;backdrop-filter:blur(2px)}
.confirm-dialog{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:20px 22px;max-width:520px;width:100%;box-shadow:0 20px 50px rgba(0,0,0,.4);animation:confirm-fade-in .12s ease-out}
.confirm-title{margin:0 0 10px;font-size:1.1em}
.confirm-message{color:var(--text2);margin-bottom:18px;line-height:1.45;font-size:.95em}
.confirm-message strong{color:var(--text)}
.confirm-actions{display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap}
@keyframes confirm-fade-in{from{opacity:0;transform:translateY(-4px)}to{opacity:1;transform:translateY(0)}}

/* OAuth panel */
.oauth-panel{background:var(--bg);border:1px solid var(--blue);border-radius:8px;padding:16px;margin-top:8px}
.oauth-panel .oauth-code{font-size:1.8em;font-weight:700;color:var(--blue);letter-spacing:.15em;font-family:monospace;margin:10px 0}
.oauth-panel .oauth-url{font-size:.85em}
.oauth-panel .oauth-url a{color:var(--blue)}
.oauth-panel .oauth-status{font-size:.8em;color:var(--text2);margin-top:8px}
.btn-oauth{border-color:var(--blue);color:var(--blue);font-size:.8em;margin-top:6px}
.btn-oauth:hover{background:#58a6ff1a}
.btn-cancel{border-color:var(--red);color:var(--red)}
.btn-cancel:hover{background:#f851491a}

/* Version/Quality profile editor */
.preset-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:8px;margin-bottom:12px}
.preset-card{background:var(--bg);border:1px solid var(--border2);border-radius:8px;padding:10px 12px;cursor:pointer;transition:border-color .15s,background .15s}
.preset-card:hover{border-color:var(--blue);background:#58a6ff08}
.preset-card .preset-name{font-size:.85em;font-weight:600;color:var(--text);margin-bottom:3px}
.preset-card .preset-desc{font-size:.72em;color:var(--text2);line-height:1.4}
.profile-list{display:flex;flex-direction:column;gap:8px}
.profile-card{background:var(--bg);border:1px solid var(--border2);border-radius:8px;padding:12px;transition:border-color .15s}
.profile-card.expanded{border-color:var(--blue)}
.profile-header{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.profile-header input[type="text"]{flex:1;min-width:120px;max-width:250px;font-weight:600}
.profile-header .toggle{flex-shrink:0}
.profile-summary{font-size:.75em;color:var(--text2);margin-top:6px;line-height:1.5}
.profile-actions{display:flex;gap:6px;margin-left:auto}
.profile-rules{margin-top:10px;padding-top:10px;border-top:1px solid var(--border2)}
.rule-row{display:flex;gap:6px;align-items:center;margin-bottom:6px;flex-wrap:wrap}
.rule-row select,.rule-row input{font-size:.8em;padding:5px 8px}
.rule-row select{min-width:100px;max-width:150px}
.rule-row input[type="text"]{flex:1;min-width:80px}
.rule-section-label{font-size:.72em;color:var(--text3);text-transform:uppercase;letter-spacing:.05em;margin:8px 0 4px;font-weight:600}
.profile-json{margin-top:10px}
.profile-json textarea{font-size:.75em}
.versions-toolbar{display:flex;gap:8px;margin-top:10px;align-items:center}

/* "Modified from default" chip — appears next to the field label when the
   current saved value differs from the application default. Visually
   distinct from the .field.changed unsaved-edits indicator: that one is a
   yellow highlight on the row; this is a small teal pill on the label. */
.field-modified-chip{display:none;align-items:center;font-size:.68em;font-weight:600;color:var(--teal,#27aabc);background:rgba(39,170,188,.12);border:1px solid rgba(39,170,188,.35);border-radius:3px;padding:1px 5px;margin-left:5px;white-space:nowrap;vertical-align:middle;line-height:1.4}
.field.is-nondefault .field-modified-chip{display:inline-flex}
.cat-group-label{font-size:.72em;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--text2);margin:22px 0 8px;padding-top:12px;border-top:1px solid var(--border)}
.link-btn{background:none;border:0;padding:2px 4px;margin-left:4px;color:var(--blue);font:inherit;text-decoration:underline;cursor:pointer;min-height:24px}
.deep-link-flash{outline:2px solid var(--blue);outline-offset:4px;border-radius:6px}
.gated-fields{display:none}
.gated-fields.open{display:block}
.gate-note{font-size:.82em;color:var(--text2);padding:8px 0 2px}
.category.essentials{border-color:var(--blue)}
.ess-group{font-size:.72em;font-weight:600;letter-spacing:.04em;text-transform:uppercase;color:var(--text2);padding:12px 0 2px}
.ess-group:first-child{padding-top:2px}
.src-badge{display:inline-flex;align-items:center;font-size:.72em;font-weight:600;border-radius:3px;padding:1px 5px;margin-left:6px;white-space:nowrap;vertical-align:middle;line-height:1.4;border:1px solid currentColor}
.src-badge.src-auto{color:var(--teal)}
.src-badge.src-locked,.src-badge.src-secret{color:var(--amber)}
.field-src-note{font-size:.75em;color:var(--text2);margin-top:3px}
.field.is-locked input[readonly]{background:var(--bg);border-style:dashed;cursor:default}
.field.is-locked select:disabled{background:var(--bg);border-style:dashed;cursor:not-allowed}
.field.is-locked .toggle .slider{opacity:.5;cursor:not-allowed}
button.advanced-toggle{display:block;width:100%;text-align:left;background:none;border:0;border-top:1px solid var(--border2);min-height:32px;font:inherit;font-size:.82em}
button.advanced-toggle:focus-visible{outline:2px solid var(--input-focus);outline-offset:2px}
[data-theme="light"] .field-modified-chip{color:#0e7a88;background:rgba(14,122,136,.1);border-color:rgba(14,122,136,.3)}

/* "Show only modified" toggle button in the env toolbar */
.modified-filter-wrap{display:flex;align-items:center;gap:6px;font-size:.82em;color:var(--text2)}
.modified-filter-wrap input[type="checkbox"]{accent-color:var(--teal,#27aabc);width:14px;height:14px;cursor:pointer;flex-shrink:0}
.modified-filter-wrap label{cursor:pointer;user-select:none}
.modified-filter-wrap .modified-count{font-size:.75em;color:var(--text3);white-space:nowrap}

/* Tab toolbar */
.tab-toolbar{display:flex;gap:8px;margin-bottom:12px;justify-content:flex-end;flex-wrap:wrap;align-items:center}
[data-theme="light"] .cat-header:hover{background:#f0f3f6}
[data-theme="light"] .toggle .slider{background:var(--border)}
[data-theme="light"] .toggle .slider:before{background:#fff}
[data-theme="light"] .preset-card:hover{background:#0969da08}

/* 4a: Sticky save bar */
.save-bar{position:fixed;bottom:0;left:0;right:0;background:var(--card);border-top:1px solid var(--border);padding:10px 20px;display:flex;align-items:center;gap:12px;z-index:20;box-shadow:0 -4px 12px rgba(0,0,0,.2);justify-content:center;transform:translateY(100%);transition:transform .3s ease,opacity .3s ease;pointer-events:none;opacity:0}
.save-bar.visible{transform:translateY(0);pointer-events:auto;opacity:1}
.save-bar .change-count{font-size:.85em;font-weight:600;color:var(--yellow);white-space:nowrap}
body.has-save-bar{padding-bottom:72px}
body.has-save-bar .footer{margin-bottom:48px}
[data-theme="light"] .save-bar{box-shadow:0 -4px 12px rgba(0,0,0,.08)}

/* 4b: Category modification indicators */
.cat-dirty{display:none;align-items:center;gap:6px;margin-left:auto;margin-right:8px}
.cat-header.has-changes .cat-dirty{display:flex}
.cat-dirty-dot{width:8px;height:8px;border-radius:50%;background:var(--yellow);flex-shrink:0}
.cat-dirty-count{font-size:.72em;color:var(--yellow);font-weight:500;white-space:nowrap}

/* 4c: Search result highlighting */
mark{background:var(--yellow);color:#0d1117;border-radius:2px;padding:0 1px}
[data-theme="light"] mark{background:#fff3bf;color:var(--text)}

/* 4d: Per-field reset */
.field-reset{display:none;align-self:start;align-items:center;justify-content:center;width:28px;height:28px;min-width:28px;border:1px solid var(--border2);border-radius:6px;background:transparent;color:var(--text3);cursor:pointer;font-size:1em;flex-shrink:0;transition:color .15s,border-color .15s;margin-top:4px;padding:0;line-height:1}
.field-reset:hover{color:var(--yellow);border-color:var(--yellow)}
.field.changed .field-reset{display:inline-flex}
.field.changed{background:rgba(210,153,34,.04);border-radius:4px;margin:0 -6px;padding:10px 6px}

/* Backup & Restore bar (spans both tabs) */
.backup-bar{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:10px 14px;margin-bottom:12px;display:flex;align-items:center;flex-wrap:wrap;gap:10px}
.backup-bar .backup-label{font-size:.85em;font-weight:600;color:var(--text);margin-right:6px}
.backup-bar .backup-hint{font-size:.75em;color:var(--text3);flex-basis:100%;margin-top:2px}
.backup-bar-toggle{margin-left:auto;font-size:.78em;color:var(--text2);cursor:pointer;user-select:none;padding:4px 8px;border-radius:4px;transition:color .15s}
.backup-bar-toggle:hover{color:var(--blue)}
.backup-bar-toggle .arrow{display:inline-block;transition:transform .2s;margin-right:4px}
.backup-bar-toggle.open .arrow{transform:rotate(180deg)}
.backup-list{flex-basis:100%;display:none;margin-top:6px;border-top:1px solid var(--border2);padding-top:10px}
.backup-list.open{display:block}
.backup-list .empty{font-size:.8em;color:var(--text2);text-align:center;padding:8px 0}
.backup-row{display:flex;align-items:center;gap:10px;padding:6px 0;border-bottom:1px solid var(--border2);font-size:.82em}
.backup-row:last-child{border-bottom:none}
.backup-row .b-name{flex:1;font-family:monospace;font-size:.8em;color:var(--text2);word-break:break-all}
.backup-row .b-meta{font-size:.72em;color:var(--text3);white-space:nowrap}
.backup-row .b-actions{display:flex;gap:6px;flex-shrink:0}
.backup-section-head{font-size:.72em;font-weight:600;text-transform:uppercase;letter-spacing:.05em;color:var(--text3);padding:8px 0 4px;border-bottom:1px solid var(--border2);margin-bottom:2px}
.backup-section-head:not(:first-child){margin-top:10px}
.btn-danger-ghost{color:var(--red,#e76f51)}
.btn-danger-ghost:hover{background:rgba(231,111,81,.12)}
</style>

<div class="backup-bar">
  <span class="backup-label">Backup &amp; Restore</span>
  <a class="btn btn-ghost btn-sm" href="/api/settings/backup" download>Download backup</a>
  <label class="btn btn-ghost btn-sm" style="cursor:pointer">Restore from file<input type="file" accept=".tar.gz,.tgz,application/gzip" style="display:none" onchange="configRestoreUpload(this)"></label>
  <span class="backup-bar-toggle" id="backup-toggle" onclick="toggleRecentBackups()"><span class="arrow">▾</span>Recent backups</span>
  <div class="backup-hint">Archive contains .env, settings.json, library_prefs.json, blocklist.json. A pre-restore snapshot is saved to /config/backups/ before replacement.</div>
  <div class="backup-list" id="backup-list"><div class="empty">Loading…</div></div>
</div>

<div class="tabs" role="tablist">
  <div class="tab active" role="tab" tabindex="0" aria-selected="true" aria-controls="tab-env" data-kb="tab-1" onclick="switchTab('env')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();switchTab('env')}">Zurgarr</div>
  <div class="tab" role="tab" tabindex="0" aria-selected="false" aria-controls="tab-pd" data-kb="tab-2" onclick="switchTab('pd')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();switchTab('pd')}">Watchlist (plex_debrid)</div>
</div>

<div class="banner" id="banner" role="status" aria-live="polite"></div>

<!-- Zurgarr env vars tab -->
<div class="tab-content active" id="tab-env" role="tabpanel">
  <div class="tab-toolbar">
    <span class="modified-filter-wrap">
      <input type="checkbox" id="modified-only-toggle" onchange="toggleModifiedFilter()">
      <label for="modified-only-toggle">Show only modified</label>
      <span class="modified-count" id="modified-count"></span>
    </span>
    <a class="btn btn-ghost btn-sm" href="/api/settings/export/env" download=".env">Export .env</a>
    <label class="btn btn-ghost btn-sm" style="cursor:pointer">Import .env<input type="file" accept=".env,text/plain" style="display:none" onchange="envImport(this)"></label>
    <button type="button" class="btn btn-ghost btn-sm" onclick="envResetDefaults()">Reset All to Defaults</button>
  </div>
  <div class="search-bar"><input type="text" id="search-env" data-kb="search" placeholder="Filter settings... (/)" oninput="filterSettings('env',this.value)"><div class="search-count" id="search-env-count"></div></div>
  <div id="env-categories"></div>
  <div class="actions">
    <button type="button" class="btn btn-primary" id="btn-env-save" onclick="envSave()">Save &amp; Apply</button>
    <button type="button" class="btn btn-ghost" id="btn-env-validate" onclick="envValidate()">Validate</button>
    <button type="button" class="btn btn-ghost" onclick="envReset()">Undo Changes</button>
  </div>
</div>

<!-- plex_debrid settings tab -->
<div class="tab-content" id="tab-pd" role="tabpanel">
  <div class="tab-toolbar">
    <a class="btn btn-ghost btn-sm" href="/api/settings/export/plex-debrid" download="settings.json">Export settings.json</a>
    <label class="btn btn-ghost btn-sm" style="cursor:pointer">Import settings.json<input type="file" accept=".json,application/json" style="display:none" onchange="pdImport(this)"></label>
    <button type="button" class="btn btn-ghost btn-sm" onclick="pdResetDefaults()">Reset to Defaults</button>
  </div>
  <div class="search-bar"><input type="text" id="search-pd" data-kb="search" placeholder="Filter settings... (/)" oninput="filterSettings('pd',this.value)"><div class="search-count" id="search-pd-count"></div></div>
  <div id="pd-categories"></div>
  <div class="actions">
    <button type="button" class="btn btn-primary" id="btn-pd-save" onclick="pdSave()">Save &amp; Restart plex_debrid</button>
    <button type="button" class="btn btn-ghost" id="btn-pd-validate" onclick="pdValidate()">Validate</button>
    <button type="button" class="btn btn-ghost" onclick="pdReset()">Undo Changes</button>
  </div>
</div>

<div class="footer">Zurgarr changes apply via SIGHUP reload. plex_debrid changes trigger a service restart.</div>

<div class="save-bar" id="save-bar" role="status" aria-live="polite">
  <span class="change-count" id="save-bar-count"></span>
  <button type="button" class="btn btn-primary btn-sm" id="save-bar-btn" onclick="saveBarSave()">Save &amp; Apply</button>
  <button type="button" class="btn btn-ghost btn-sm" onclick="saveBarDiscard()">Discard</button>
</div>

<script>
__THEME_TOGGLE_JS__

const ENV_SCHEMA = __ENV_SCHEMA_JSON__;
const PD_SCHEMA = __PD_SCHEMA_JSON__;
let envValues = {};
let envDefaults = {};  // application defaults from /api/settings/reset/env
let envSources = {};  // key -> {source, reason} from /api/settings/env/sources
const _ENV_FIELD_BY_KEY = {};
ENV_SCHEMA.categories.forEach(c => c.fields.forEach(f => { _ENV_FIELD_BY_KEY[f.key] = f; }));
const _GATE_KEYS = new Set(ENV_SCHEMA.categories.filter(c => c.gate).map(c => c.gate.key));

async function refreshEnvSources() {
  try {
    const resp = await fetch('/api/settings/env/sources');
    const body = resp.ok ? await resp.json() : null;
    envSources = (body && typeof body === 'object' && !Array.isArray(body)) ? body : {};
  } catch (_) {
    envSources = {};   // badges just don't render; page still works
  }
}

// Badge only the exceptions: plain defaults and your own edits stay quiet
// (the "modified" chip already marks changes).
const _SRC_LABEL = {auto: 'auto', locked: 'docker-compose', secret: 'Docker secret'};
let pdValues = {};
let isDirty = false;  // combined flag for beforeunload
let envDirty = false;
let pdDirty = false;

/* Keyboard shortcut: Escape handler for this page */
window.onKbEscape = function() {
  var envTab = document.getElementById('tab-env');
  var id = envTab && envTab.classList.contains('active') ? 'search-env' : 'search-pd';
  var si = document.getElementById(id);
  if (si && si.value) { si.value = ''; filterSettings(id === 'search-env' ? 'env' : 'pd', ''); }
};

// -----------------------------------------------------------------------
// Shared helpers
// -----------------------------------------------------------------------
// Escapes for HTML text *and* attribute values (quotes included — the old
// text-node trick left " unescaped, truncating values like pa"ss in value="").
function esc(s) {
  return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function escJs(s) { return String(s ?? '').replace(/\\/g,'\\\\').replace(/'/g,"\\'"); }

let _bannerTimer = null;
function showBanner(type, html) {
  const b = document.getElementById('banner');
  b.className = 'banner ' + type;
  b.innerHTML = html;
  b.scrollIntoView({behavior: 'smooth', block: 'nearest'});
  if (_bannerTimer) clearTimeout(_bannerTimer);
  if (type === 'success') { _bannerTimer = setTimeout(hideBanner, 8000); }
}

function hideBanner() {
  document.getElementById('banner').className = 'banner';
}

// Promise-returning inline confirmation dialog, replacement for window.confirm().
// Resolves to true on Confirm, false on Cancel / Escape / click-outside. The
// `message` is injected as HTML so callers can include <strong>, lists, etc —
// pass trusted content (escape untrusted pieces with esc()).
//
//   const ok = await inlineConfirm({title:'Delete?', message:'This cannot be undone.',
//     confirmText:'Delete', danger:true});
function inlineConfirm(opts) {
  const {
    title = 'Confirm',
    message = '',
    confirmText = 'Confirm',
    cancelText = 'Cancel',
    danger = false,
  } = opts || {};
  return new Promise(resolve => {
    // If a previous overlay is still open (rapid double-click), resolve
    // its Promise as "cancelled" before removing the DOM. Otherwise the
    // old Promise orphans forever, its keydown listener leaks at
    // capture:true, and Enter/Escape start swallowing keys site-wide.
    document.querySelectorAll('.confirm-overlay').forEach(o => {
      if (typeof o._confirmResolve === 'function') {
        try { o._confirmResolve(false); } catch (_) {}
      } else {
        o.remove();
      }
    });

    const overlay = document.createElement('div');
    overlay.className = 'confirm-overlay';
    const confirmClass = danger ? 'btn btn-danger filled' : 'btn btn-primary';
    overlay.innerHTML = `
      <div class="confirm-dialog" role="dialog" aria-modal="true" aria-labelledby="confirm-title">
        <h3 id="confirm-title" class="confirm-title">${esc(title)}</h3>
        <div class="confirm-message">${message}</div>
        <div class="confirm-actions">
          <button type="button" class="btn btn-ghost" data-confirm-action="cancel">${esc(cancelText)}</button>
          <button type="button" class="${confirmClass}" data-confirm-action="confirm">${esc(confirmText)}</button>
        </div>
      </div>`;

    const prevFocused = document.activeElement;
    let settled = false;
    const cleanup = (result) => {
      if (settled) return;
      settled = true;
      document.removeEventListener('keydown', onKeyDown, true);
      overlay.remove();
      if (prevFocused && typeof prevFocused.focus === 'function') {
        try { prevFocused.focus(); } catch (_) { /* element may be detached */ }
      }
      resolve(result);
    };
    // Expose the resolver so a subsequent inlineConfirm() call can
    // cancel us instead of orphaning our Promise.
    overlay._confirmResolve = cleanup;

    const confirmBtn = () => overlay.querySelector('[data-confirm-action="confirm"]');
    const onKeyDown = (e) => {
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); cleanup(false); }
      else if (e.key === 'Enter') {
        // Only confirm on Enter when focus is explicitly on the Confirm
        // button — any other target (backdrop, dialog body, tabbed-away
        // document.body) is a no-op so a destructive action can't fire
        // unintentionally from stray keystrokes.
        if (document.activeElement === confirmBtn()) {
          e.preventDefault(); cleanup(true);
        }
      }
    };
    overlay.addEventListener('click', (e) => {
      if (e.target === overlay) return cleanup(false);
      const action = e.target.closest('[data-confirm-action]');
      if (action) cleanup(action.dataset.confirmAction === 'confirm');
    });
    document.addEventListener('keydown', onKeyDown, true);
    document.body.appendChild(overlay);
    const btn = confirmBtn();
    if (btn) btn.focus();
  });
}

let _switchInFlight = false;
async function switchTab(name) {
  // Reentrancy guard: switchTab is called from inline onclick / onkeydown
  // which discards the returned Promise. Rapid clicks would otherwise
  // stack confirm dialogs and race on the final class-toggle step; the
  // guard ignores the second call while the first is awaiting its
  // confirm modal. inlineConfirm still resolves a superseded overlay
  // cleanly, so this is belt-and-suspenders against double-run races.
  if (_switchInFlight) return;
  _switchInFlight = true;
  try {
    const curDirty = (activeTabName() === 'env' ? getEnvChangedFields() : getPdChangedFields()).size > 0;
    if (curDirty) {
      const ok = await inlineConfirm({
        title: 'Discard unsaved changes?',
        message: 'The current tab has unsaved edits. Switching tabs will not lose them, but the save bar tracks per-tab state, so you may lose sight of what changed.',
        confirmText: 'Switch anyway',
        cancelText: 'Stay here',
      });
      if (!ok) return;
    }
    _switchTabUi(name);
  } finally {
    _switchInFlight = false;
  }
}

function _switchTabUi(name) {
  document.querySelectorAll('.tab').forEach(t => { t.classList.remove('active'); t.setAttribute('aria-selected', 'false'); });
  document.querySelectorAll('.tab-content').forEach(t => { t.classList.remove('active'); });
  if (name === 'env') {
    const tab = document.querySelector('.tab:nth-child(1)');
    tab.classList.add('active'); tab.setAttribute('aria-selected', 'true');
    document.getElementById('tab-env').classList.add('active');
  } else {
    const tab = document.querySelector('.tab:nth-child(2)');
    tab.classList.add('active'); tab.setAttribute('aria-selected', 'true');
    document.getElementById('tab-pd').classList.add('active');
  }
  hideBanner();
  updateDirtyUI();
}

function toggleCategory(header) {
  header.classList.toggle('open');
  header.nextElementSibling.classList.toggle('open');
  header.setAttribute('aria-expanded', header.classList.contains('open'));
}

// Pick the secret input out of a .secret-wrap. The data-type filter keeps
// us from grabbing an unrelated sibling input if the renderer ever adds
// one (e.g. a "confirm" or OAuth name field) — the old
// querySelector('input') would have returned the first element in
// document order, which is not guaranteed to be the secret.
function _secretInputFor(btn) {
  return btn.parentElement.querySelector(
    'input[data-type="secret"], input[data-pdtype="secret"]'
  );
}

// Track the visibility state via data-secret-revealed on the input instead
// of parsing the button's textContent — the button label was fragile to
// re-render and to any future localization.
function toggleSecret(btn) {
  const input = _secretInputFor(btn);
  if (!input) return;
  const revealed = input.type === 'text';
  input.type = revealed ? 'password' : 'text';
  input.dataset.secretRevealed = revealed ? 'false' : 'true';
  btn.textContent = revealed ? 'Show' : 'Hide';
}

// Copy the current value of a secret field to the clipboard. Flashes the
// button to "Copied" for 1.2s as visual confirmation. Safe to call on a
// masked input since we read .value (browsers don't gate clipboard access
// on the input's type).
async function copySecret(btn) {
  const input = _secretInputFor(btn);
  if (!input || !input.value) return;
  try {
    await navigator.clipboard.writeText(input.value);
    const prev = btn.textContent;
    btn.textContent = 'Copied';
    btn.classList.add('copied');
    setTimeout(() => {
      btn.textContent = prev;
      btn.classList.remove('copied');
    }, 1200);
  } catch (_) {
    // Clipboard API unavailable (older browser, insecure context) —
    // fall back to selecting the input so the user can Ctrl+C. The
    // type-flip is guarded by try/finally so the input can't be left
    // revealed if `select()` or `execCommand` throws (iOS Safari has
    // been known to throw on select() for password-typed inputs).
    const wasPassword = input.type === 'password';
    let copied = false;
    if (wasPassword) input.type = 'text';
    try {
      input.select();
      try { copied = document.execCommand('copy'); } catch (__) { copied = false; }
    } finally {
      if (wasPassword) input.type = 'password';
    }
    if (!copied && typeof showToast === 'function') {
      showToast('Copy failed — select the value and press Ctrl+C', 'warning');
    }
  }
}

function toggleAdvanced(el) {
  const fields = el.nextElementSibling;
  fields.classList.toggle('open');
  const open = fields.classList.contains('open');
  el.textContent = open ? 'Hide advanced settings' : 'Show advanced settings';
  el.setAttribute('aria-expanded', open);
}

function setButtonLoading(id, loading, text) {
  const btn = document.getElementById(id);
  if (!btn) return;
  btn.disabled = loading;
  btn.innerHTML = loading ? '<span class="spinner"></span>' + esc(text || 'Working...') : (text || btn.textContent);
}

// -----------------------------------------------------------------------
// "Modified from default" chip helpers
// -----------------------------------------------------------------------

// Returns true when `value` differs from the application default for `key`.
//
// Secret-typed fields: the server delivers masked values (e.g. '****') for
// secrets that are set, so we cannot compare them byte-for-byte against the
// default. We side-step this by only marking a secret as "modified" when the
// current value is non-empty and the default is empty (set-vs-unset).
// Comparing against an empty default is reliable even for masked values
// because an empty default never masks to '****'.
function isNonDefault(key, value, fieldType) {
  // Defaults unknown (fetch failed): don't guess. Comparing against '' would
  // spuriously flag every server-pre-filled true-default (the booleans/
  // numerics read_env_values resolves from _ENV_DEFAULTS) as modified.
  if (Object.keys(envDefaults).length === 0) return false;
  // An automatic value is the app's own choice, not a change from default —
  // unless the user has edited the field away from it.
  const autoSrc = envSources[key];
  if (autoSrc && autoSrc.source === 'auto') {
    const norm = v => fieldType === 'boolean' ? (String(v).toLowerCase() === 'true' ? 'true' : 'false') : String(v ?? '');
    if (norm(value) === norm(envValues[key] ?? '')) return false;
  }
  const dflt = String(envDefaults[key] !== undefined ? envDefaults[key] : '');
  const cur = String(value !== undefined ? value : '');
  if (fieldType === 'secret') {
    // Masked: only reliable signal is set-vs-unset (empty default → user set it)
    return dflt === '' && cur !== '';
  }
  if (fieldType === 'boolean') {
    // An empty side means OFF: an unset toggle runs as false at runtime,
    // and a default of '' means the feature is off out of the box.
    const norm = v => (v === '' ? 'false' : v).toLowerCase();
    return norm(cur) !== norm(dflt);
  }
  // An unset/empty field always runs at the application default
  if (cur === '') return false;
  return cur !== dflt;
}

// Recompute the .is-nondefault class on every env field row, then refresh
// the modified count display. Called after render and after each input event.
function updateModifiedChips() {
  const container = document.getElementById('env-categories');
  if (!container) return;
  let modifiedCount = 0;
  let totalCount = 0;
  container.querySelectorAll('.field[data-field-key]').forEach(row => {
    const key = row.dataset.fieldKey;
    // Find the input for this field
    const input = document.getElementById('env-' + key);
    if (!input) return;
    totalCount++;
    // Determine the field type from the data-type attribute
    const ftype = input.dataset.type || 'string';
    const curVal = ftype === 'boolean' ? (input.checked ? 'true' : 'false') : input.value;
    const nonDefault = isNonDefault(key, curVal, ftype);
    row.classList.toggle('is-nondefault', nonDefault);
    if (nonDefault) modifiedCount++;
  });
  // Update the count badge in the toolbar. Blank (not "0 of N") when the
  // defaults fetch failed — we don't know the modified count, so don't lie.
  const countEl = document.getElementById('modified-count');
  if (countEl) {
    countEl.textContent = (totalCount > 0 && Object.keys(envDefaults).length > 0)
      ? modifiedCount + ' changed from default'
      : '';
  }
}

// Called by the "Show only modified" checkbox
function toggleModifiedFilter() {
  const searchInput = document.getElementById('search-env');
  filterSettings('env', searchInput ? searchInput.value : '');
}

// -----------------------------------------------------------------------
// Zurgarr env var tab
// -----------------------------------------------------------------------
function renderEnvField(field, value) {
  const id = 'env-' + field.key;
  const src = envSources[field.key] || {};
  const isLocked = src.source === 'locked' || src.source === 'secret';
  // A locked value comes from the container, never from whatever this
  // render was handed (Reset All to Defaults / Import .env) — it can't be
  // edited, so a different value here would make every save fail.
  if (isLocked) value = envValues[field.key] ?? '';
  let inputHtml = '';

  if (field.type === 'boolean') {
    const isTrue = String(value).toLowerCase() === 'true';
    const checked = isTrue ? ' checked' : '';
    inputHtml = `<div class="toggle-wrap"><label class="toggle"><input type="checkbox" id="${id}" data-key="${esc(field.key)}" data-type="boolean"${checked} aria-label="${esc(field.label)}"><span class="slider"></span></label></div>`;
  } else if (field.type === 'secret') {
    inputHtml = `<div class="secret-wrap"><input type="password" id="${id}" data-key="${esc(field.key)}" data-type="secret" data-secret-revealed="false" value="${esc(value || '')}"><button type="button" class="btn btn-ghost btn-sm" onclick="toggleSecret(this)">Show</button><button type="button" class="btn btn-ghost btn-sm" onclick="copySecret(this)" title="Copy to clipboard">Copy</button></div>`;
  } else if (field.type.startsWith('select:')) {
    const options = field.type.slice(7).split(',');
    let opts = '<option value="">— select —</option>';
    options.forEach(o => {
      const sel = (value || '').toLowerCase() === o.toLowerCase() ? ' selected' : '';
      opts += `<option value="${esc(o)}"${sel}>${esc(o)}</option>`;
    });
    inputHtml = `<select id="${id}" data-key="${esc(field.key)}" data-type="select">${opts}</select>`;
  } else if (field.type.startsWith('number:')) {
    const range = field.type.slice(7).split('-');
    // No HTML min/max — out-of-range numerics are server-side *warnings*,
    // not hard errors, and letting the browser's constraint-validation
    // outline paint the field red before the user even hits Save makes
    // that distinction invisible. Range hint is surfaced via placeholder.
    inputHtml = `<input type="number" id="${id}" data-key="${esc(field.key)}" data-type="number" value="${esc(value || '')}" placeholder="${range[0]}-${range[1]}">`;
  } else if (field.type === 'url') {
    inputHtml = `<input type="url" id="${id}" data-key="${esc(field.key)}" data-type="url" value="${esc(value || '')}" placeholder="http://...">`;
  } else {
    inputHtml = `<input type="text" id="${id}" data-key="${esc(field.key)}" data-type="string" value="${esc(value || '')}">`;
  }

  const noteId = 'src-' + field.key;
  if (isLocked) {
    // Text-like inputs stay readable/copyable (readonly); toggles and
    // selects have no readonly, so they're disabled.  A secret-sourced
    // field has no value here, so its Show/Copy buttons would be dead.
    const described = ` aria-describedby="${esc(noteId)}"`;
    inputHtml = inputHtml
      .replace(/<select\b/g, '<select disabled' + described)
      .replace(/<input(?=[^>]*type="checkbox")/g, '<input disabled' + described)
      .replace(/<input(?![^>]*type="checkbox")/g, '<input readonly' + described);
    if (src.source === 'secret') {
      inputHtml = inputHtml.replace(/<button\b[^>]*>[^<]*<\/button>/g, '')
        .replace('type="password"', `type="password" placeholder="Loaded from /run/secrets"`);
    }
  }
  const srcBadge = _SRC_LABEL[src.source]
    ? `<span class="src-badge src-${esc(src.source)}" title="${esc(src.reason || '')}"><span class="sr-only">Source: </span>${esc(_SRC_LABEL[src.source])}</span>` : '';
  const srcNote = (src.reason && (src.source === 'auto' || isLocked))
    ? `<div class="field-src-note" id="${esc(noteId)}">${esc(src.source === 'auto' ? 'Automatic: ' : '')}${esc(src.reason)}${src.source === 'locked' ? ' — edit it there, then recreate the container' : ''}</div>` : '';
  const helpHtml = field.help ? `<div class="field-help">${esc(field.help)}</div>` : '';
  const reqMark = field.required ? '<span class="required">*</span>' : '';
  const resetBtn = (isLocked ? '' : `<button type="button" class="field-reset" onclick="resetField('env','${escJs(field.key)}')" title="Undo change">↺</button>`)
    + (field.auto_capable && src.source === 'set'
      ? `<button type="button" class="btn btn-ghost btn-sm use-auto" onclick="useAutomatic('${escJs(field.key)}')" title="Remove your setting and let Zurgarr decide">Use automatic</button>` : '');
  // "modified" chip \u2014 always present in the DOM; visibility driven by
  // .is-nondefault on the parent .field row (set by updateModifiedChips).
  const modChip = `<span class="field-modified-chip" aria-label="modified from default">modified</span>`;

  // Compute initial is-nondefault class at render time so the chip is
  // visible immediately on page load without waiting for an input event.
  // Same type vocabulary as the inputs' data-type attribute, so this call
  // and updateModifiedChips() can never diverge on a future type branch.
  const ftype = field.type === 'boolean' ? 'boolean'
    : (field.type === 'secret' ? 'secret'
    : (field.type.startsWith('select:') ? 'select'
    : (field.type.startsWith('number:') ? 'number'
    : (field.type === 'url' ? 'url' : 'string'))));
  const initNonDefault = isNonDefault(field.key, value, ftype);
  const nonDefaultClass = initNonDefault ? ' is-nondefault' : '';

  return `<div class="field${nonDefaultClass}${isLocked ? ' is-locked' : ''}" id="row-${field.key}" data-field-key="${esc(field.key)}"><div class="field-label"><span><span class="label-text">${esc(field.label)}</span>${reqMark}${modChip}${srcBadge}</span><span class="key">${esc(field.key)}</span></div><div class="field-input"><div style="display:flex;gap:6px;align-items:start">${inputHtml}${resetBtn}</div>${helpHtml}${srcNote}<div class="field-error" id="err-${field.key}"></div></div></div>`;
}

function _gateOn(key, values) {
  const v = String(values[key] ?? '').trim();
  const f = _ENV_FIELD_BY_KEY[key];
  return f && f.type === 'boolean' ? v.toLowerCase() === 'true' : v !== '';
}

function _catHeader(name, desc, open) {
  return `<div class="cat-header${open ? ' open' : ''}" role="button" tabindex="0" aria-expanded="${open}" onclick="toggleCategory(this)" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();toggleCategory(this)}"><h2><span class="cat-name">${esc(name)}</span> <span class="desc">— ${esc(desc)}</span></h2><span class="cat-dirty"><span class="cat-dirty-dot"></span><span class="cat-dirty-count"></span></span><span class="arrow" aria-hidden="true">&#9660;</span></div>`;
}

function renderEnvCategories(values) {
  const container = document.getElementById('env-categories');
  let html = '';

  // Essentials card: the few values most setups need, in pipeline order
  // with group labels, always first + open.
  let essHtml = '';
  (ENV_SCHEMA.essentials || []).forEach(group => {
    let groupHtml = '';
    group.keys.forEach(k => {
      const f = _ENV_FIELD_BY_KEY[k];
      if (f) groupHtml += renderEnvField(f, values[k] || '');
    });
    if (groupHtml) essHtml += `<div class="ess-group">${esc(group.label)}</div>${groupHtml}`;
  });
  if (essHtml) {
    html += `<div class="category essentials" data-tab="env">${_catHeader('Essentials', 'the settings most setups need', true)}<div class="cat-body open">${essHtml}</div></div>`;
  }

  const advSection = adv => adv
    ? `<button type="button" class="advanced-toggle" aria-expanded="false" onclick="toggleAdvanced(this)">Show advanced settings</button><div class="advanced-fields">${adv}</div>` : '';

  let tuningHtml = '';
  ENV_SCHEMA.categories.forEach((cat, i) => {
    const gate = cat.gate;
    let gateField = '', main = '', adv = '', freeMain = '', freeAdv = '';
    cat.fields.forEach(f => {
      if (f.tier === 'essential') return;
      const rendered = renderEnvField(f, values[f.key] || '');
      if (gate && f.key === gate.key) gateField = rendered;   // the switch stays visible
      else if (gate && f.ungated) { if (f.tier === 'feature') freeMain += rendered; else freeAdv += rendered; }
      else if (f.tier === 'feature') main += rendered;
      else adv += rendered;
    });
    if (!gateField && !main && !adv && !freeMain && !freeAdv) return;   // all moved to Essentials

    let bodyHtml;
    const tuningOnly = !gate && !main;
    if (tuningOnly) {
      // Nothing but tuning here: opening the section already says "show me".
      bodyHtml = adv;
    } else if (!gate) {
      bodyHtml = main + advSection(adv);
    } else {
      const open = _gateOn(gate.key, values);
      const gateSrc = envSources[gate.key] || {};
      const note = gate.note + (gateSrc.source === 'locked' ? ' (The switch is set in docker-compose — change it there.)' : '');
      // The switch lives in another section: offer a jump to it.
      const homeCat = gateField ? null : ENV_SCHEMA.categories.find(c => c.fields.some(f => f.key === gate.key));
      const goTo = homeCat ? ` <button type="button" class="link-btn" onclick="goToField('${escJs(gate.key)}')">Go to the ${esc(homeCat.name)} switch</button>` : '';
      const gatedWrap = inner => `<div class="gated-fields${open ? ' open' : ''}" data-gate="${esc(gate.key)}">${inner}</div>`;
      // One "Show advanced" per section: switch-dependent tuning nests inside
      // the always-available one when both exist.
      const advHtml = freeAdv ? advSection(freeAdv + (adv ? gatedWrap(adv) : '')) : '';
      bodyHtml = `${gateField}${freeMain}<div class="gate-note" data-gate-note="${esc(gate.key)}"${open ? ' hidden' : ''}>${esc(note)}${goTo}</div>${gatedWrap(main + (freeAdv ? '' : advSection(adv)))}${advHtml}`;
    }
    const catHtml = `<div class="category" data-cat-idx="${i}" data-tab="env">${_catHeader(cat.name, cat.description, false)}<div class="cat-body">${bodyHtml}</div></div>`;
    if (tuningOnly) tuningHtml += catHtml; else html += catHtml;
  });
  if (tuningHtml) html += `<div class="cat-group-label">Tuning &amp; maintenance</div>${tuningHtml}`;

  container.innerHTML = html;
  updateModifiedChips();
  const modToggle = document.getElementById('modified-only-toggle');
  if (modToggle && modToggle.checked) {
    const searchInput = document.getElementById('search-env');
    filterSettings('env', searchInput ? searchInput.value : '');
  }
}

// Expand/collapse every section gated on `key` from the live input value
// (no re-render, so other unsaved edits survive).
function applyGate(key) {
  const el = document.getElementById('env-' + key);
  if (!el) return;
  const values = {};
  values[key] = el.dataset.type === 'boolean' ? (el.checked ? 'true' : 'false') : el.value;
  const open = _gateOn(key, values);
  document.querySelectorAll(`.gated-fields[data-gate="${key}"]`).forEach(g => g.classList.toggle('open', open));
  document.querySelectorAll(`.gate-note[data-gate-note="${key}"]`).forEach(n => { n.hidden = open; });
}

// Jump to a field on this page (same path as a /settings#KEY deep link).
function goToField(key) {
  if (location.hash === '#' + key) openFieldFromHash();
  else location.hash = key;
}

// /settings#KEY (from the Status page's Setup check): open the field's
// section, reveal it if a gate or "Show advanced" hides it, then focus it.
async function openFieldFromHash() {
  const key = decodeURIComponent((location.hash || '').slice(1));
  if (!key || !/^[A-Z0-9_]+$/.test(key)) return;
  const row = document.getElementById('row-' + key);
  if (!row) return;
  // A link from the Status page must land even if this page was left on
  // the other tab or with a search / "only modified" filter active.
  if (activeTabName() !== 'env') await switchTab('env');
  const search = document.getElementById('search-env');
  const modOnly = document.getElementById('modified-only-toggle');
  if ((search && search.value) || (modOnly && modOnly.checked)) {
    if (search) search.value = '';
    if (modOnly) modOnly.checked = false;
    filterSettings('env', '');
  }
  const cat = row.closest('.category');
  if (cat) {
    const header = cat.querySelector('.cat-header'), body = cat.querySelector('.cat-body');
    if (header) { header.classList.add('open'); header.setAttribute('aria-expanded', 'true'); }
    if (body) body.classList.add('open');
  }
  const adv = row.closest('.advanced-fields');
  if (adv && !adv.classList.contains('open')) {
    adv.classList.add('open');
    const t = adv.previousElementSibling;
    if (t && t.classList.contains('advanced-toggle')) { t.textContent = 'Hide advanced settings'; t.setAttribute('aria-expanded', 'true'); }
  }
  const gated = row.closest('.gated-fields');
  if (gated) gated.classList.add('open');
  row.scrollIntoView({block: 'center'});
  const input = document.getElementById('env-' + key);
  if (input && !input.disabled) input.focus({preventScroll: true});
  row.classList.add('deep-link-flash');
  setTimeout(() => row.classList.remove('deep-link-flash'), 2500);
}
window.addEventListener('hashchange', openFieldFromHash);

document.addEventListener('input', e => {
  const k = e.target && e.target.dataset ? e.target.dataset.key : null;
  if (k && _GATE_KEYS.has(k)) applyGate(k);
});
document.addEventListener('change', e => {
  const k = e.target && e.target.dataset ? e.target.dataset.key : null;
  if (k && _GATE_KEYS.has(k)) applyGate(k);
});

// The values the form shows (ignores pending clears) — for snapshots.
function renderedEnvData() {
  const data = {};
  document.querySelectorAll('#tab-env [data-key]').forEach(el => {
    data[el.dataset.key] = el.dataset.type === 'boolean' ? (el.checked ? 'true' : 'false') : el.value;
  });
  return data;
}

function collectEnvData() {
  const data = {};
  document.querySelectorAll('#tab-env [data-key]').forEach(el => {
    // data-clear: post '' so the server removes the key from config/.env
    // (back to default / automatic) — set by Reset All and "Use automatic".
    data[el.dataset.key] = el.dataset.clear === '1' ? ''
      : (el.dataset.type === 'boolean' ? (el.checked ? 'true' : 'false') : el.value);
  });
  return data;
}

// After a save whose re-render was skipped (you were typing elsewhere):
// a field that was cleared now holds its default / automatic value — show
// that, so the form doesn't keep the old one and re-save it later.
function syncClearedFrom(values) {
  document.querySelectorAll('#tab-env [data-clear]').forEach(el => {
    const k = el.dataset.key, v = values[k];
    if (v === undefined) return;
    if (el.dataset.type === 'boolean') el.checked = String(v).toLowerCase() === 'true';
    else el.value = v;
    if (_GATE_KEYS.has(k)) applyGate(k);   // open/close the section it gates
  });
  updateModifiedChips();
}

// Drop a pending clear and put back the field's original note.
function cancelClear(el) {
  delete el.dataset.clear;
  const note = document.getElementById('src-' + el.dataset.key);
  if (!note) return;
  if (note.dataset.inserted === '1') note.remove();
  else if (note.dataset.orig !== undefined) { note.textContent = note.dataset.orig; delete note.dataset.orig; }
}

// Any real edit to a field cancels a pending clear on it.
['input', 'change'].forEach(ev => document.addEventListener(ev, e => {
  if (e.isTrusted && e.target && e.target.dataset && e.target.dataset.clear === '1') cancelClear(e.target);
}, true));

function useAutomatic(key) {
  const el = document.getElementById('env-' + key);
  if (!el) return;
  el.dataset.clear = '1';
  const note = document.getElementById('src-' + key);
  const msg = 'Switches back to automatic when you save.';
  if (note) { if (note.dataset.orig === undefined) note.dataset.orig = note.textContent; note.textContent = msg; }
  else el.closest('.field-input').insertAdjacentHTML('beforeend', `<div class="field-src-note" id="src-${esc(key)}" data-inserted="1">${msg}</div>`);
  updateDirtyUI();
}

// Reset All to Defaults: show the defaults AND mark every editable field to
// be cleared on save, so the saved file drops back to "nothing set" instead
// of pinning today's defaults.
function applyResetToDefaults(defaults) {
  // An automatic setting has no fixed default — after the reset it stays
  // automatic, so preview the value it will actually have.
  const preview = Object.assign({}, defaults);
  Object.keys(envSources).forEach(k => { if (envSources[k].source === 'auto') preview[k] = envValues[k]; });
  renderEnvCategories(preview);
  document.querySelectorAll('#tab-env [data-key]').forEach(el => {
    const key = el.dataset.key;
    const f = _ENV_FIELD_BY_KEY[key] || {};
    // Connection settings (API keys, usernames, server addresses, the
    // dashboard login) are kept: a reset must never lock you out or
    // disconnect your accounts.
    const keepCurrent = () => {
      const v = envValues[key];
      if (v !== undefined) { if (el.dataset.type === 'boolean') el.checked = String(v).toLowerCase() === 'true'; else el.value = v; }
    };
    if (f.connection) { keepCurrent(); return; }
    if (el.disabled || el.readOnly) return;
    // A setting you pinned that can be automatic goes back to automatic;
    // its current value shows until the save works it out.
    if (f.auto_capable && (envSources[key] || {}).source === 'set') { keepCurrent(); useAutomatic(key); return; }
    el.dataset.clear = '1';
  });
  updateModifiedChips();
  updateDirtyUI();
}

function clearFieldErrors(container) {
  (container || document).querySelectorAll('.field-error').forEach(el => { el.className = 'field-error'; el.textContent = ''; });
  (container || document).querySelectorAll('.invalid').forEach(el => { el.classList.remove('invalid'); });
}

// Set of every env key the schema knows about, used by highlightErrors to
// reject false-positive regex captures on messages that happen to lead with
// an uppercase word (e.g. "HTTP 500 …").
const _ENV_KEY_SET = (() => {
  const s = new Set();
  ENV_SCHEMA.categories.forEach(c => c.fields.forEach(f => s.add(f.key)));
  return s;
})();

function highlightErrors(errors) {
  errors.forEach(msg => {
    // Match the first ALL_CAPS token at the start, not just the key=value /
    // key:value shape the old regex required. Validator messages like
    // "STATUS_UI_AUTH format is invalid" were previously dropped on the
    // floor because the key was followed by a space. The captured token is
    // cross-checked against the schema's known key set so stray English
    // words ("Invalid", "HTTP") never light up a wrong field.
    const match = msg.match(/^["']?([A-Z][A-Z0-9_]*)\b/);
    if (match && _ENV_KEY_SET.has(match[1])) {
      const errEl = document.getElementById('err-' + match[1]);
      if (errEl) { errEl.textContent = msg; errEl.className = 'field-error show'; }
      const input = document.getElementById('env-' + match[1]);
      if (input) input.classList.add('invalid');
    }
  });
}

async function envValidate() {
  const tab = document.getElementById('tab-env');
  clearFieldErrors(tab);
  hideBanner();
  setButtonLoading('btn-env-validate', true, 'Validating...');
  try {
    const resp = await fetch('/api/settings/validate', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(collectEnvData()) });
    const result = await resp.json();
    if (result.errors && result.errors.length) {
      showBanner('error', '<strong>Validation failed:</strong><br>' + result.errors.map(e => '&bull; ' + esc(e)).join('<br>') + (result.warnings && result.warnings.length ? '<br><br><strong>Warnings:</strong><br>' + result.warnings.map(w => '&bull; ' + esc(w)).join('<br>') : ''));
      highlightErrors(result.errors);
    } else if (result.warnings && result.warnings.length) {
      showBanner('warning', '<strong>Passed with warnings:</strong><br>' + result.warnings.map(w => '&bull; ' + esc(w)).join('<br>'));
    } else {
      showBanner('success', 'Validation passed');
    }
  } catch (e) { showBanner('error', 'Failed: ' + esc(e.message)); }
  finally { setButtonLoading('btn-env-validate', false, 'Validate'); }
}

// -----------------------------------------------------------------------
// What Save & Apply is about to change — shown for confirmation first
// -----------------------------------------------------------------------
// One display row per changed field.  Pure (no DOM) so it can be tested:
// fields = [{key, label, type, current, saved, clear}], with the same
// current/saved normalisation getEnvChangedFields() uses.  A secret's
// value is never put in a row — only whether it is set, changed or cleared.
function _settingShown(type, v) {
  v = String(v == null ? '' : v);
  if (type === 'boolean') return v.toLowerCase() === 'true' ? 'on' : 'off';
  if (v === '') return '(empty)';
  return v.length > 80 ? v.slice(0, 77) + '…' : v;
}
// Values that can carry a credential without being a secret field: Apprise
// notification URLs (the token is part of the URL), any URL with a
// user:password@ part or a key/token query parameter.
function _settingIsSensitive(f) {
  if (f.type === 'secret' || f.key === 'NOTIFICATION_URL') return true;
  const both = String(f.saved || '') + ' ' + String(f.current || '');
  return /:\/\/[^\/\s@]+@/.test(both) || /[?&](api_?key|token|key|password|secret)=/i.test(both);
}
function envChangeRows(fields) {
  return fields.map(f => {
    const row = {key: f.key, label: f.label || f.key};
    const hidden = _settingIsSensitive(f);
    if (f.clear) {
      row.from = hidden ? '(set)' : _settingShown(f.type, f.saved);
      row.to = '(default)';
    } else if (hidden) {
      row.from = f.saved ? '(set)' : '(empty)';
      row.to = f.current ? (f.saved ? '(changed, hidden)' : '(set, hidden)') : '(empty)';
    } else {
      row.from = _settingShown(f.type, f.saved);
      row.to = _settingShown(f.type, f.current);
    }
    return row;
  });
}
function describeEnvChanges() {
  const changed = getEnvChangedFields();
  const fields = [];
  document.querySelectorAll('#tab-env [data-key]').forEach(el => {
    const key = el.dataset.key;
    if (!changed.has(key) || fields.some(f => f.key === key)) return;
    const labelEl = document.querySelector('#row-' + CSS.escape(key) + ' .label-text');
    fields.push({
      key: key, label: labelEl ? labelEl.textContent : key, type: el.dataset.type || 'string',
      current: el.dataset.type === 'boolean' ? (el.checked ? 'true' : 'false') : el.value,
      saved: envValues[key] !== undefined ? String(envValues[key]) : '',
      clear: el.dataset.clear === '1',
    });
  });
  return envChangeRows(fields);
}
// Resolves true to save, false to go back.  Built with DOM nodes and
// textContent only: setting values are never parsed as HTML.
function confirmEnvChanges(rows) {
  return new Promise(resolve => {
    let dlg = document.getElementById('env-diff-dialog');
    if (!dlg) {
      dlg = document.createElement('dialog');
      dlg.id = 'env-diff-dialog';
      dlg.setAttribute('aria-labelledby', 'env-diff-title');
      dlg.innerHTML = '<h3 id="env-diff-title"></h3><ul id="env-diff-list"></ul><div class="dlg-actions">'
        + '<button type="button" class="dlg-btn dlg-cancel" id="env-diff-cancel">Go back</button>'
        + '<button type="button" class="dlg-btn dlg-confirm" id="env-diff-ok">Save &amp; Apply</button></div>';
      document.body.appendChild(dlg);
    }
    document.getElementById('env-diff-title').textContent =
      'Save ' + rows.length + ' change' + (rows.length === 1 ? '' : 's') + '?';
    const list = document.getElementById('env-diff-list');
    list.textContent = '';
    rows.forEach(r => {
      const li = document.createElement('li');
      const name = document.createElement('div');
      name.className = 'env-diff-name';
      name.textContent = r.label;
      const key = document.createElement('span');
      key.className = 'env-diff-key';
      key.textContent = r.key;
      name.appendChild(key);
      const val = document.createElement('div');
      val.className = 'env-diff-val';
      const from = document.createElement('span');
      from.className = 'env-diff-from';
      from.textContent = r.from;
      const arrow = document.createElement('span');
      arrow.className = 'env-diff-arrow';
      arrow.textContent = ' → ';
      arrow.setAttribute('aria-label', ' changes to ');
      const to = document.createElement('span');
      to.className = 'env-diff-to';
      to.textContent = r.to;
      val.append(from, arrow, to);
      li.append(name, val);
      list.appendChild(li);
    });
    document.getElementById('env-diff-ok').onclick = () => dlg.close('ok');
    document.getElementById('env-diff-cancel').onclick = () => dlg.close('cancel');
    dlg.onclose = () => resolve(dlg.returnValue === 'ok');
    dlg.returnValue = '';
    dlg.showModal();
  });
}

async function envSave() {
  const tab = document.getElementById('tab-env');
  // Show what is about to change and let the user back out.  Nothing
  // changed (the button was pressed anyway): save as before, no dialog.
  // Already asking (Ctrl+S or a second click while the dialog is up): a
  // second dialog would replace the first one's close handler and leave its
  // caller waiting forever.
  if (document.querySelector('#env-diff-dialog[open]')) return;
  const pending = describeEnvChanges();
  if (pending.length && !(await confirmEnvChanges(pending))) return;
  clearFieldErrors(tab);
  hideBanner();
  setButtonLoading('btn-env-save', true, 'Saving...');
  try {
    const resp = await fetch('/api/settings/env', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(collectEnvData()) });
    const result = await resp.json();
    if (result.status === 'error') {
      showBanner('error', '<strong>Save failed:</strong><br>' + result.errors.map(e => '&bull; ' + esc(e)).join('<br>'));
      highlightErrors(result.errors);
      showToast('Save failed: ' + result.errors.length + ' error(s)', 'error');
    } else if (result.status === 'saved') {
      let html = '<strong>Settings saved and applied!</strong>';
      if (result.restarted && result.restarted.length) html += '<br>Services restarting: ' + result.restarted.map(s => esc(s)).join(', ');
      if (result.warnings && result.warnings.length) html += '<br><br><strong>Warnings:</strong><br>' + result.warnings.map(w => '&bull; ' + esc(w)).join('<br>');
      showBanner('success', html);   // the banner carries the confirmation (no duplicate toast)
      // Re-fetch canonical values so the form reflects server-side
      // sanitization (trailing-whitespace strip, etc). Three guards:
      //   (1) skip the re-render if the user is already typing into a
      //       tab-env input — clobbering DOM with innerHTML would drop
      //       the focused element and the keystrokes queued behind it.
      //   (2) verify the GET body is a plain object — a reverse-proxy
      //       misconfig returning HTML or an array would otherwise get
      //       assigned to envValues and desync dirty detection.
      //   (3) fall back to collectEnvData on any failure so the envValues
      //       snapshot at least matches what's in the DOM.
      try {
        const fresh = await fetch('/api/settings/env');
        if (fresh.ok) {
          const body = await fresh.json();
          await refreshEnvSources();   // before the focus check below
          const isPlainObject = body && typeof body === 'object' && !Array.isArray(body);
          const activeEl = document.activeElement;
          const userEditing = activeEl && activeEl !== document.body
            && activeEl.closest && activeEl.closest('#tab-env')
            && !activeEl.matches('button');
          if (isPlainObject) {
            envValues = body;
            if (!userEditing) renderEnvCategories(envValues);
            else syncClearedFrom(body);   // the re-render was skipped
          } else {
            envValues = renderedEnvData();
          }
        } else {
          envValues = renderedEnvData();
        }
      } catch (_) {
        envValues = renderedEnvData();
      }
      // Saved: no field keeps a pending clear (a skipped re-render — the
      // user was typing — would otherwise re-post '' on every later save).
      document.querySelectorAll('#tab-env [data-clear]').forEach(cancelClear);
      envDirty = false;
      updateDirtyUI();
    } else {
      showBanner('warning', '<strong>Saved</strong> (reload failed \u2014 restart container to apply)');
      showToast('Saved (reload failed \u2014 restart container)', 'warning');
    }
  } catch (e) { showBanner('error', 'Failed: ' + esc(e.message)); showToast('Save failed', 'error'); }
  finally { setButtonLoading('btn-env-save', false, 'Save & Apply'); }
}

function envReset() { clearFieldErrors(document.getElementById('tab-env')); hideBanner(); renderEnvCategories(envValues); updateDirtyUI(); }

// -----------------------------------------------------------------------
// plex_debrid settings tab
// -----------------------------------------------------------------------

function pdFieldId(key) { return 'pd-' + key.replace(/[^a-zA-Z0-9]/g, '_'); }

function renderPdField(field, value) {
  const id = pdFieldId(field.key);
  let inputHtml = '';

  switch (field.type) {
    case 'multiselect': {
      const selected = Array.isArray(value) ? value : [];
      let items = '';
      (field.options || []).forEach(opt => {
        const chk = selected.includes(opt) ? ' checked' : '';
        const cls = selected.includes(opt) ? ' checked' : '';
        items += `<label class="check-item${cls}"><input type="checkbox" data-pdkey="${esc(field.key)}" data-pdtype="multiselect" value="${esc(opt)}"${chk}>${esc(opt)}</label>`;
      });
      inputHtml = `<div class="check-group" id="${id}">${items}</div>`;
      break;
    }
    case 'radio': {
      const selected = Array.isArray(value) && value.length ? value[0] : '';
      let items = '';
      (field.options || []).forEach(opt => {
        const chk = selected === opt ? ' checked' : '';
        const cls = selected === opt ? ' checked' : '';
        items += `<label class="check-item${cls}"><input type="radio" name="${id}" data-pdkey="${esc(field.key)}" data-pdtype="radio" value="${esc(opt)}"${chk}>${esc(opt)}</label>`;
      });
      inputHtml = `<div class="check-group" id="${id}">${items}</div>`;
      break;
    }
    case 'boolean_str': {
      const isTrue = String(value).toLowerCase() === 'true';
      const checked = isTrue ? ' checked' : '';
      inputHtml = `<div class="toggle-wrap"><label class="toggle"><input type="checkbox" id="${id}" data-pdkey="${esc(field.key)}" data-pdtype="boolean_str"${checked} aria-label="${esc(field.label)}"><span class="slider"></span></label></div>`;
      break;
    }
    case 'secret': {
      inputHtml = `<div class="secret-wrap"><input type="password" id="${id}" data-pdkey="${esc(field.key)}" data-pdtype="secret" data-secret-revealed="false" value="${esc(value || '')}"><button type="button" class="btn btn-ghost btn-sm" onclick="toggleSecret(this)">Show</button><button type="button" class="btn btn-ghost btn-sm" onclick="copySecret(this)" title="Copy to clipboard">Copy</button></div>`;
      if (field.oauth) {
        inputHtml += `<button type="button" class="btn btn-ghost btn-oauth" onclick="oauthConnect('${esc(field.oauth)}','${id}')" id="oauth-btn-${id}">Connect ${esc(field.label.replace(' API Key','').replace(' Key',''))}</button><div id="oauth-panel-${id}"></div>`;
      }
      break;
    }
    case 'select': {
      let opts = '<option value="">— select —</option>';
      (field.options || []).forEach(o => {
        const sel = (value || '').toLowerCase() === o.toLowerCase() ? ' selected' : '';
        opts += `<option value="${esc(o)}"${sel}>${esc(o)}</option>`;
      });
      inputHtml = `<select id="${id}" data-pdkey="${esc(field.key)}" data-pdtype="select">${opts}</select>`;
      break;
    }
    case 'list_strings': {
      const items = Array.isArray(value) ? value : [];
      let rows = '';
      items.forEach((v, i) => {
        rows += `<div class="list-row"><input type="text" value="${esc(v)}" data-pdkey="${esc(field.key)}" data-pdtype="list_strings"><button type="button" class="btn btn-ghost btn-icon" onclick="removeListRow(this)" title="Remove">&times;</button></div>`;
      });
      inputHtml = `<div class="list-container" id="${id}">${rows}<button type="button" class="btn btn-ghost btn-icon add" onclick="addListStringRow(this.parentElement,'${esc(field.key)}')" title="Add">+</button></div>`;
      break;
    }
    case 'list_pairs': {
      const items = Array.isArray(value) ? value : [];
      const cols = field.options || ['Column 1', 'Column 2'];
      let labels = `<div class="list-labels"><span>${esc(cols[0])}</span><span>${esc(cols[1])}</span><span class="spacer"></span></div>`;
      let rows = '';
      items.forEach((pair, i) => {
        const a = Array.isArray(pair) ? (pair[0] || '') : '';
        const b = Array.isArray(pair) ? (pair[1] || '') : '';
        rows += `<div class="list-row"><div class="pair-input"><input type="text" value="${esc(a)}" placeholder="${esc(cols[0])}"><input type="text" value="${esc(b)}" placeholder="${esc(cols[1])}"></div><button type="button" class="btn btn-ghost btn-icon" onclick="removeListRow(this)" title="Remove">&times;</button></div>`;
      });
      inputHtml = `<div class="list-container" id="${id}" data-pdkey="${esc(field.key)}" data-pdtype="list_pairs" data-cols="${esc(JSON.stringify(cols))}">${labels}${rows}<button type="button" class="btn btn-ghost btn-icon add" onclick="addListPairRow(this.parentElement)" title="Add">+</button></div>`;
      if (field.oauth) {
        inputHtml += `<button type="button" class="btn btn-ghost btn-oauth" onclick="oauthConnectPair('${esc(field.oauth)}','${id}')" id="oauth-btn-${id}">Connect via OAuth</button><div id="oauth-panel-${id}"></div>`;
      }
      break;
    }
    case 'json': {
      if (field.key === 'Versions') {
        // Render the visual quality profile editor
        inputHtml = renderVersionsEditor(id, field.key, value);
      } else {
        const jsonStr = typeof value === 'string' ? value : JSON.stringify(value, null, 2);
        inputHtml = `<textarea id="${id}" data-pdkey="${esc(field.key)}" data-pdtype="json" rows="8">${esc(jsonStr)}</textarea>`;
      }
      break;
    }
    case 'hidden':
      return ''; // Don't render hidden fields
    default: {
      inputHtml = `<input type="text" id="${id}" data-pdkey="${esc(field.key)}" data-pdtype="string" value="${esc(value || '')}">`;
    }
  }

  const helpHtml = field.help ? `<div class="field-help">${esc(field.help)}</div>` : '';
  const resetBtn = `<button type="button" class="field-reset" onclick="resetField('pd','${escJs(field.key)}')" title="Undo change">\u21BA</button>`;

  return `<div class="field" id="pdrow-${id}" data-field-key="${esc(field.key)}"><div class="field-label"><span><span class="label-text">${esc(field.label)}</span></span><span class="key">${esc(field.key)}</span></div><div class="field-input"><div style="display:flex;gap:6px;align-items:start">${inputHtml}${resetBtn}</div>${helpHtml}<div class="field-error" id="pderr-${id}"></div></div></div>`;
}

function renderPdCategories(values) {
  const container = document.getElementById('pd-categories');
  let html = '';
  PD_SCHEMA.categories.forEach((cat, i) => {
    let mainFields = '';
    let advFields = '';
    let hasAdvanced = false;

    cat.fields.forEach(f => {
      const rendered = renderPdField(f, values[f.key]);
      if (!rendered) return;
      if (f.hidden) {
        advFields += rendered;
        hasAdvanced = true;
      } else {
        mainFields += rendered;
      }
    });

    let advHtml = '';
    if (hasAdvanced) {
      advHtml = `<button type="button" class="advanced-toggle" aria-expanded="false" onclick="toggleAdvanced(this)">Show advanced settings</button><div class="advanced-fields">${advFields}</div>`;
    }

    html += `<div class="category" data-cat-idx="${i}" data-tab="pd"><div class="cat-header" role="button" tabindex="0" aria-expanded="false" onclick="toggleCategory(this)" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();toggleCategory(this)}"><h2><span class="cat-name">${esc(cat.name)}</span> <span class="desc">\u2014 ${esc(cat.description)}</span></h2><span class="cat-dirty"><span class="cat-dirty-dot"></span><span class="cat-dirty-count"></span></span><span class="arrow" aria-hidden="true">&#9660;</span></div><div class="cat-body">${mainFields}${advHtml}</div></div>`;
  });
  container.innerHTML = html;

  // Wire up checkbox/radio styling
  container.querySelectorAll('.check-item input').forEach(inp => {
    inp.addEventListener('change', function() {
      if (this.type === 'radio') {
        this.closest('.check-group').querySelectorAll('.check-item').forEach(ci => ci.classList.remove('checked'));
      }
      this.closest('.check-item').classList.toggle('checked', this.checked);
    });
  });
}

// List manipulation
function addListStringRow(container, key) {
  const addBtn = container.querySelector('.btn-icon.add');
  const row = document.createElement('div');
  row.className = 'list-row';
  row.innerHTML = `<input type="text" value="" data-pdkey="${esc(key)}" data-pdtype="list_strings"><button type="button" class="btn btn-ghost btn-icon" onclick="removeListRow(this)" title="Remove">&times;</button>`;
  container.insertBefore(row, addBtn);
  row.querySelector('input').focus();
}

function addListPairRow(container) {
  const addBtn = container.querySelector('.btn-icon.add');
  const cols = JSON.parse(container.dataset.cols || '["",""]');
  const row = document.createElement('div');
  row.className = 'list-row';
  row.innerHTML = `<div class="pair-input"><input type="text" value="" placeholder="${esc(cols[0])}"><input type="text" value="" placeholder="${esc(cols[1])}"></div><button type="button" class="btn btn-ghost btn-icon" onclick="removeListRow(this)" title="Remove">&times;</button>`;
  container.insertBefore(row, addBtn);
  row.querySelector('input').focus();
}

function removeListRow(btn) {
  btn.closest('.list-row').remove();
}

// -----------------------------------------------------------------------
// Versions / Quality Profile Editor
// -----------------------------------------------------------------------
let _versionsData = []; // Current profiles array, kept in sync
let _expandedProfile = -1; // Which profile has rules visible (-1 = none)

const _ruleFields = PD_SCHEMA.version_editor ? PD_SCHEMA.version_editor.rule_fields : {};
const _ruleWeights = PD_SCHEMA.version_editor ? PD_SCHEMA.version_editor.rule_weights : [];
const _condFields = PD_SCHEMA.version_editor ? PD_SCHEMA.version_editor.condition_fields : {};
const _presets = PD_SCHEMA.version_presets || {};

function summarizeProfile(profile) {
  if (!Array.isArray(profile) || profile.length < 4) return 'Invalid profile';
  const conditions = profile[1] || [];
  const rules = profile[3] || [];
  const parts = [];
  // Summarize conditions
  conditions.forEach(c => {
    if (c[0] === 'media type' && c[1] !== 'all') parts.push(c[1]);
  });
  // Summarize rules
  rules.forEach(r => {
    if (r[0] === 'resolution' && r[1] === 'requirement' && (r[2] === '<=' || r[2] === '=='))
      parts.push('Up to ' + r[3] + 'p');
    if (r[0] === 'cache status' && r[1] === 'requirement' && r[2] === 'cached')
      parts.push('Cached');
    if (r[0] === 'bitrate' && r[1] === 'requirement')
      parts.push('Bitrate ' + r[2] + ' ' + r[3] + ' Mbit/s');
    if (r[0] === 'size' && r[1] === 'requirement' && r[2] === '<=')
      parts.push('Max ' + r[3] + 'GB');
    if (r[0] === 'title' && r[1] === 'requirement' && r[2] === 'exclude') {
      if (r[3].includes('CAM')) parts.push('No CAM/TS');
      else if (r[3].includes('HDR')) parts.push('No HDR');
      else if (r[3].includes('DV') || r[3].includes('DOVI')) parts.push('No DV');
    }
    if (r[0] === 'title' && r[1] === 'preference' && r[2] === 'include') {
      if (r[3].includes('HDR')) parts.push('Prefer HDR/DV');
      else if (r[3].toLowerCase().includes('x265') || r[3].toLowerCase().includes('hevc')) parts.push('Prefer x265');
    }
  });
  if (!parts.length) parts.push(rules.length + ' rules');
  return parts.join(', ');
}

function renderRuleRow(rule, idx, profileIdx) {
  const field = rule[0] || '';
  const weight = rule[1] || 'requirement';
  const op = rule[2] || '';
  const val = rule[3] || '';

  let fieldOpts = '';
  Object.keys(_ruleFields).forEach(f => {
    fieldOpts += `<option value="${esc(f)}"${f===field?' selected':''}>${esc(f)}</option>`;
  });

  let weightOpts = '';
  _ruleWeights.forEach(w => {
    weightOpts += `<option value="${esc(w)}"${w===weight?' selected':''}>${esc(w)}</option>`;
  });

  const fieldMeta = _ruleFields[field] || {operators:[], has_value:true};
  let opOpts = '';
  fieldMeta.operators.forEach(o => {
    opOpts += `<option value="${esc(o)}"${o===op?' selected':''}>${esc(o)}</option>`;
  });

  const valInput = fieldMeta.has_value !== false
    ? `<input type="text" value="${esc(val)}" placeholder="${esc(fieldMeta.unit||fieldMeta.value_type||'value')}" onchange="updateRule(${profileIdx},${idx},this.closest('.rule-row'))">`
    : '';

  return `<div class="rule-row" data-ridx="${idx}">
    <select onchange="ruleFieldChanged(${profileIdx},${idx},this)">${fieldOpts}</select>
    <select onchange="updateRule(${profileIdx},${idx},this.closest('.rule-row'))">${weightOpts}</select>
    <select onchange="updateRule(${profileIdx},${idx},this.closest('.rule-row'))">${opOpts}</select>
    ${valInput}
    <button type="button" class="btn btn-ghost btn-icon" onclick="deleteRule(${profileIdx},${idx})" title="Remove">&times;</button>
  </div>`;
}

function renderConditionRow(cond, idx, profileIdx) {
  const field = cond[0] || '';
  const op = cond[1] || '';
  const val = cond[2] || '';

  let fieldOpts = '';
  Object.keys(_condFields).forEach(f => {
    fieldOpts += `<option value="${esc(f)}"${f===field?' selected':''}>${esc(f)}</option>`;
  });

  const meta = _condFields[field] || {operators:[], has_value:true};
  let opOpts = '';
  meta.operators.forEach(o => {
    opOpts += `<option value="${esc(o)}"${o===op?' selected':''}>${esc(o)}</option>`;
  });

  const valInput = meta.has_value !== false
    ? `<input type="text" value="${esc(val)}" placeholder="value" onchange="updateCondition(${profileIdx},${idx},this.closest('.rule-row'))">`
    : '';

  return `<div class="rule-row" data-cidx="${idx}">
    <select onchange="condFieldChanged(${profileIdx},${idx},this)">${fieldOpts}</select>
    <select onchange="updateCondition(${profileIdx},${idx},this.closest('.rule-row'))">${opOpts}</select>
    ${valInput}
    <button type="button" class="btn btn-ghost btn-icon" onclick="deleteCondition(${profileIdx},${idx})" title="Remove">&times;</button>
  </div>`;
}

function renderProfileCard(profile, idx) {
  const name = profile[0] || 'Unnamed';
  const lang = profile[2] || 'en';
  const summary = summarizeProfile(profile);
  const conditions = profile[1] || [];
  const rules = profile[3] || [];

  let condHtml = '';
  conditions.forEach((c, ci) => { condHtml += renderConditionRow(c, ci, idx); });

  let rulesHtml = '';
  rules.forEach((r, ri) => { rulesHtml += renderRuleRow(r, ri, idx); });

  // Language options
  const langs = ['en','de','fr','es','it','pt','nl','pl','ru','ja','ko','zh','ar','hi',''];
  let langOpts = '';
  langs.forEach(l => {
    const label = l || 'any';
    langOpts += `<option value="${esc(l)}"${l===lang?' selected':''}>${esc(label)}</option>`;
  });

  return `<div class="profile-card" id="profile-${idx}">
    <div class="profile-header">
      <input type="text" value="${esc(name)}" onchange="_versionsData[${idx}][0]=this.value" placeholder="Profile name">
      <select style="max-width:70px;font-size:.8em" onchange="_versionsData[${idx}][2]=this.value" title="Language">${langOpts}</select>
      <div class="profile-actions">
        <button type="button" class="btn btn-ghost btn-sm" id="profile-edit-btn-${idx}" onclick="toggleProfileRules(${idx})">${_expandedProfile===idx?'Close':'Edit'}</button>
        <button type="button" class="btn btn-ghost btn-sm" onclick="duplicateProfile(${idx})">Duplicate</button>
        <button type="button" class="btn btn-ghost btn-icon" onclick="deleteProfile(${idx})" title="Delete profile">&times;</button>
      </div>
    </div>
    <div class="profile-summary">${esc(summary)}</div>
    <div class="profile-rules" id="profile-rules-${idx}" style="display:${_expandedProfile===idx?'block':'none'}">
      <div class="rule-section-label">Conditions (${conditions.length})</div>
      ${condHtml}
      <button type="button" class="btn btn-ghost btn-sm" onclick="addCondition(${idx})" style="margin-top:4px;color:var(--green);border-color:var(--green)">+ Add Condition</button>
      <div class="rule-section-label" style="margin-top:12px">Rules (${rules.length})</div>
      ${rulesHtml}
      <button type="button" class="btn btn-ghost btn-sm" onclick="addRule(${idx})" style="margin-top:4px;color:var(--green);border-color:var(--green)">+ Add Rule</button>
    </div>
  </div>`;
}

function renderVersionsEditor(id, key, value) {
  _versionsData = Array.isArray(value) ? JSON.parse(JSON.stringify(value)) : [];

  // Preset buttons
  let presetsHtml = '<div class="preset-grid">';
  Object.keys(_presets).forEach(k => {
    const p = _presets[k];
    presetsHtml += `<div class="preset-card" onclick="addPreset('${esc(k)}')"><div class="preset-name">${esc(p.name)}</div><div class="preset-desc">${esc(p.description)}</div></div>`;
  });
  presetsHtml += '</div>';

  // Profile cards
  let profilesHtml = '<div class="profile-list" id="versions-profiles">';
  _versionsData.forEach((p, i) => { profilesHtml += renderProfileCard(p, i); });
  profilesHtml += '</div>';

  // Toolbar
  const toolbarHtml = `<div class="versions-toolbar">
    <button type="button" class="btn btn-ghost btn-sm" onclick="addEmptyProfile()" style="color:var(--green);border-color:var(--green)">+ New Profile</button>
    <button type="button" class="btn btn-ghost btn-sm" id="versions-json-btn" onclick="toggleVersionsJson()">Edit as JSON</button>
  </div>
  <div id="versions-json-editor" style="display:none;margin-top:8px">
    <textarea id="versions-json-textarea" data-pdkey="${esc(key)}" data-pdtype="json" rows="12">${esc(JSON.stringify(_versionsData, null, 2))}</textarea>
    <button type="button" class="btn btn-ghost btn-sm" onclick="applyVersionsJson()" style="margin-top:4px">Apply JSON</button>
  </div>`;

  return `<div id="${id}" data-pdkey="${esc(key)}" data-pdtype="versions">
    <div style="font-size:.8em;color:var(--text2);margin-bottom:8px">Add a preset or build your own profile:</div>
    ${presetsHtml}${profilesHtml}${toolbarHtml}
  </div>`;
}

function refreshVersionsUI() {
  const container = document.getElementById('versions-profiles');
  if (!container) return;
  let h = '';
  _versionsData.forEach((p, i) => { h += renderProfileCard(p, i); });
  container.innerHTML = h;
  // Update JSON textarea if visible
  const ta = document.getElementById('versions-json-textarea');
  if (ta) ta.value = JSON.stringify(_versionsData, null, 2);
  updateDirtyUI();
}

function addPreset(key) {
  const preset = _presets[key];
  if (!preset) return;
  // Deep clone the preset profile
  _versionsData.push(JSON.parse(JSON.stringify(preset.profile)));
  refreshVersionsUI();
}

function addEmptyProfile() {
  _versionsData.push([
    'New Profile',
    [['retries', '<=', '48'], ['media type', 'all', '']],
    'en',
    [['cache status', 'requirement', 'cached', '']]
  ]);
  _expandedProfile = _versionsData.length - 1;
  refreshVersionsUI();
}

async function deleteProfile(idx) {
  const name = _versionsData[idx]?.[0] || 'this profile';
  const ok = await inlineConfirm({
    title: 'Delete profile?',
    message: `Delete <strong>${esc(name)}</strong>? Any of its rules will be removed from the editor. You'll still need to click <strong>Save & Restart</strong> to persist the change to <code>settings.json</code>.`,
    confirmText: 'Delete profile',
    danger: true,
  });
  if (!ok) return;
  _versionsData.splice(idx, 1);
  refreshVersionsUI();
}

function toggleProfileRules(idx) {
  const el = document.getElementById('profile-rules-' + idx);
  const card = document.getElementById('profile-' + idx);
  const btn = document.getElementById('profile-edit-btn-' + idx);
  if (!el) return;
  const show = el.style.display === 'none';
  el.style.display = show ? 'block' : 'none';
  if (card) card.classList.toggle('expanded', show);
  if (btn) btn.textContent = show ? 'Close' : 'Edit';
  _expandedProfile = show ? idx : -1;
}

function addRule(profileIdx) {
  _versionsData[profileIdx][3].push(['resolution', 'requirement', '<=', '1080']);
  _expandedProfile = profileIdx;
  refreshVersionsUI();
}

function deleteRule(profileIdx, ruleIdx) {
  _versionsData[profileIdx][3].splice(ruleIdx, 1);
  _expandedProfile = profileIdx;
  refreshVersionsUI();
}

function updateRule(profileIdx, ruleIdx, row) {
  const selects = row.querySelectorAll('select');
  const input = row.querySelector('input[type="text"]');
  const field = selects[0]?.value || '';
  const weight = selects[1]?.value || '';
  const op = selects[2]?.value || '';
  const val = input?.value || '';
  _versionsData[profileIdx][3][ruleIdx] = [field, weight, op, val];
  updateDirtyUI();
}

function ruleFieldChanged(profileIdx, ruleIdx, select) {
  const field = select.value;
  const meta = _ruleFields[field] || {operators:[]};
  _versionsData[profileIdx][3][ruleIdx] = [field, 'requirement', meta.operators[0] || '', ''];
  _expandedProfile = profileIdx;
  refreshVersionsUI();
}

// Condition manipulation
function addCondition(profileIdx) {
  _versionsData[profileIdx][1].push(['media type', 'all', '']);
  _expandedProfile = profileIdx;
  refreshVersionsUI();
}

function deleteCondition(profileIdx, condIdx) {
  _versionsData[profileIdx][1].splice(condIdx, 1);
  _expandedProfile = profileIdx;
  refreshVersionsUI();
}

function updateCondition(profileIdx, condIdx, row) {
  const selects = row.querySelectorAll('select');
  const input = row.querySelector('input[type="text"]');
  _versionsData[profileIdx][1][condIdx] = [
    selects[0]?.value || '',
    selects[1]?.value || '',
    input?.value || ''
  ];
  updateDirtyUI();
}

function condFieldChanged(profileIdx, condIdx, select) {
  const field = select.value;
  const meta = _condFields[field] || {operators:[]};
  _versionsData[profileIdx][1][condIdx] = [field, meta.operators[0] || '', ''];
  _expandedProfile = profileIdx;
  refreshVersionsUI();
  const el = document.getElementById('profile-rules-' + profileIdx);
  if (el) { el.style.display = 'block'; document.getElementById('profile-' + profileIdx)?.classList.add('expanded'); }
}

function duplicateProfile(idx) {
  const copy = JSON.parse(JSON.stringify(_versionsData[idx]));
  copy[0] = copy[0] + ' (copy)';
  _versionsData.splice(idx + 1, 0, copy);
  refreshVersionsUI();
}

function toggleVersionsJson() {
  const el = document.getElementById('versions-json-editor');
  const btn = document.getElementById('versions-json-btn');
  if (!el) return;
  const show = el.style.display === 'none';
  el.style.display = show ? 'block' : 'none';
  if (btn) btn.textContent = show ? 'Close JSON' : 'Edit as JSON';
  if (show) {
    document.getElementById('versions-json-textarea').value = JSON.stringify(_versionsData, null, 2);
  }
}

function applyVersionsJson() {
  const ta = document.getElementById('versions-json-textarea');
  try {
    const parsed = JSON.parse(ta.value);
    if (!Array.isArray(parsed)) { showToast('Versions must be a JSON array', 'error'); return; }
    _versionsData = parsed;
    refreshVersionsUI();
    showBanner('success', 'JSON applied to profile editor');
  } catch (e) {
    showToast('Invalid JSON: ' + e.message, 'error');
  }
}

function collectPdData() {
  const data = {};
  // Multiselect
  const multiKeys = new Set();
  document.querySelectorAll('#tab-pd [data-pdtype="multiselect"]').forEach(inp => {
    const key = inp.dataset.pdkey;
    if (!multiKeys.has(key)) { multiKeys.add(key); data[key] = []; }
    if (inp.checked) data[key].push(inp.value);
  });
  // Radio
  document.querySelectorAll('#tab-pd [data-pdtype="radio"]:checked').forEach(inp => {
    data[inp.dataset.pdkey] = [inp.value];
  });
  // Ensure radio keys exist even if nothing selected
  document.querySelectorAll('#tab-pd [data-pdtype="radio"]').forEach(inp => {
    if (!(inp.dataset.pdkey in data)) data[inp.dataset.pdkey] = [];
  });
  // Boolean string
  document.querySelectorAll('#tab-pd [data-pdtype="boolean_str"]').forEach(inp => {
    data[inp.dataset.pdkey] = inp.checked ? 'true' : 'false';
  });
  // String, secret, select
  document.querySelectorAll('#tab-pd [data-pdtype="string"], #tab-pd [data-pdtype="secret"], #tab-pd [data-pdtype="select"]').forEach(inp => {
    data[inp.dataset.pdkey] = inp.value;
  });
  // List of strings
  const listKeys = new Set();
  document.querySelectorAll('#tab-pd [data-pdtype="list_strings"]').forEach(inp => {
    const key = inp.dataset.pdkey;
    if (!listKeys.has(key)) { listKeys.add(key); data[key] = []; }
    if (inp.value.trim()) data[key].push(inp.value.trim());
  });
  // List of pairs — skip wholly-blank rows (mirrors list_strings behavior)
  // so a freshly-added unfilled row doesn't flag the tab as dirty or land
  // a ["", ""] entry in the saved settings.
  document.querySelectorAll('#tab-pd [data-pdtype="list_pairs"]').forEach(container => {
    const key = container.dataset.pdkey;
    data[key] = [];
    container.querySelectorAll('.list-row').forEach(row => {
      const inputs = row.querySelectorAll('input');
      if (inputs.length >= 2) {
        const a = inputs[0].value;
        const b = inputs[1].value;
        if (a.trim() || b.trim()) data[key].push([a, b]);
      }
    });
  });
  // Versions (visual editor)
  document.querySelectorAll('#tab-pd [data-pdtype="versions"]').forEach(el => {
    data[el.dataset.pdkey] = JSON.parse(JSON.stringify(_versionsData));
  });
  // JSON (other json fields, excluding versions textarea)
  document.querySelectorAll('#tab-pd [data-pdtype="json"]').forEach(ta => {
    if (ta.id === 'versions-json-textarea') return; // Handled above
    try {
      data[ta.dataset.pdkey] = JSON.parse(ta.value);
    } catch (e) {
      data[ta.dataset.pdkey] = ta.value; // Will fail validation
    }
  });
  // Preserve hidden/version fields from original values
  if (pdValues.version !== undefined && !('version' in data)) {
    data.version = pdValues.version;
  }
  // Preserve Watchlist loop interval if not collected (it's a string field)
  return data;
}

async function pdValidate() {
  clearFieldErrors(document.getElementById('tab-pd'));
  hideBanner();
  setButtonLoading('btn-pd-validate', true, 'Validating...');
  try {
    const data = collectPdData();
    // Client-side type checks first
    let errors = []; let warnings = [];
    PD_SCHEMA.categories.forEach(cat => cat.fields.forEach(f => {
      const v = data[f.key];
      if (f.type === 'multiselect' || f.type === 'radio' || f.type === 'list_strings' || f.type === 'list_pairs') {
        if (v !== undefined && !Array.isArray(v)) errors.push(`"${f.key}" must be a list`);
      }
      if (f.type === 'json' && f.key === 'Versions' && v !== undefined && !Array.isArray(v)) errors.push('"Versions" must be a list');
    }));
    if (errors.length) {
      showBanner('error', '<strong>Validation failed:</strong><br>' + errors.map(e => '&bull; ' + esc(e)).join('<br>'));
    } else {
      showBanner('success', 'Validation passed \u2014 no structural errors found');
    }
  } catch (e) { showBanner('error', 'Validation error: ' + esc(e.message)); }
  finally { setButtonLoading('btn-pd-validate', false, 'Validate'); }
}

async function pdSave() {
  const ok = await inlineConfirm({
    title: 'Save and restart plex_debrid?',
    message: 'This writes <code>settings.json</code> and restarts the plex_debrid service so the new config takes effect. <strong>Any active downloads or watchlist scans will be interrupted.</strong>',
    confirmText: 'Save & Restart',
    cancelText: 'Cancel',
  });
  if (!ok) return;
  clearFieldErrors(document.getElementById('tab-pd'));
  hideBanner();
  setButtonLoading('btn-pd-save', true, 'Saving...');
  try {
    const data = collectPdData();
    const resp = await fetch('/api/settings/plex-debrid', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
    const result = await resp.json();
    if (result.status === 'error') {
      showBanner('error', '<strong>Save failed:</strong><br>' + result.errors.map(e => '&bull; ' + esc(e)).join('<br>'));
      showToast('Save failed: ' + result.errors.length + ' error(s)', 'error');
    } else if (result.status === 'saved') {
      let html = '<strong>plex_debrid settings saved!</strong>';
      if (result.restarted) html += ' Service is restarting.';
      if (result.warnings && result.warnings.length) html += '<br><br><strong>Warnings:</strong><br>' + result.warnings.map(w => '&bull; ' + esc(w)).join('<br>');
      showBanner('success', html);
      showToast('plex_debrid settings saved!', 'success');
      pdValues = data;
      pdDirty = false;
      updateDirtyUI();
    } else {
      showBanner('warning', '<strong>Saved</strong> (restart failed \u2014 restart container manually)');
      showToast('Saved (restart failed)', 'warning');
    }
  } catch (e) { showBanner('error', 'Failed: ' + esc(e.message)); showToast('Save failed', 'error'); }
  finally { setButtonLoading('btn-pd-save', false, 'Save & Restart plex_debrid'); }
}

function pdReset() { clearFieldErrors(document.getElementById('tab-pd')); hideBanner(); renderPdCategories(pdValues); updateDirtyUI(); }

// -----------------------------------------------------------------------
// OAuth
// -----------------------------------------------------------------------
let oauthPollers = {};

async function oauthConnect(service, fieldId) {
  const btn = document.getElementById('oauth-btn-' + fieldId);
  const panelEl = document.getElementById('oauth-panel-' + fieldId);
  if (!btn || !panelEl) return;

  btn.disabled = true;
  btn.textContent = 'Connecting...';
  panelEl.innerHTML = '';

  try {
    const resp = await fetch('/api/settings/oauth/start', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({service})
    });
    const result = await resp.json();

    if (result.error) {
      panelEl.innerHTML = `<div class="oauth-panel" style="border-color:var(--red)"><div style="color:var(--red)">${esc(result.error)}</div></div>`;
      btn.disabled = false;
      btn.textContent = 'Retry';
      return;
    }

    panelEl.innerHTML = `<div class="oauth-panel">
      <div class="oauth-url">Visit <a href="${esc(result.verification_url)}" target="_blank" rel="noopener">${esc(result.verification_url)}</a> and enter this code:</div>
      <div class="oauth-code">${esc(result.user_code)}</div>
      <div class="oauth-status"><span class="spinner"></span>Waiting for authorization...</div>
      <button type="button" class="btn btn-ghost btn-oauth btn-cancel" onclick="oauthCancel('${esc(service)}','${fieldId}')">Cancel</button>
    </div>`;

    // Start polling
    const interval = (result.interval || 5) * 1000;
    oauthPollers[fieldId] = setInterval(async () => {
      try {
        const pr = await fetch('/api/settings/oauth/poll', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({service, device_code: result.device_code})
        });
        const poll = await pr.json();

        if (poll.error) {
          oauthCancel(service, fieldId);
          panelEl.innerHTML = `<div class="oauth-panel" style="border-color:var(--red)"><div style="color:var(--red)">${esc(poll.error)}</div></div>`;
          return;
        }

        if (poll.status === 'complete' && poll.token) {
          oauthCancel(service, fieldId);
          // Fill the input field and sync the Show/Hide button label so
          // the two don't drift — previously OAuth revealed the input
          // (type=text) but the button still read "Show", leaving the
          // user unsure whether it was revealed.
          const input = document.getElementById(fieldId);
          if (input) {
            input.value = poll.token;
            if (input.type === 'password') {
              input.type = 'text';
              input.dataset.secretRevealed = 'true';
              const showBtn = input.parentElement && input.parentElement.querySelector('button[onclick*="toggleSecret"]');
              if (showBtn) showBtn.textContent = 'Hide';
            }
            // Fire input event so the dirty-state tracker picks up the
            // token assignment — setting .value programmatically doesn't.
            input.dispatchEvent(new Event('input', { bubbles: true }));
          }
          panelEl.innerHTML = `<div class="oauth-panel" style="border-color:var(--green)"><div style="color:var(--green)">Connected! Token received.</div></div>`;
          setTimeout(() => { panelEl.innerHTML = ''; }, 5000);
        }
      } catch (e) { /* keep polling */ }
    }, interval);

  } catch (e) {
    panelEl.innerHTML = `<div class="oauth-panel" style="border-color:var(--red)"><div style="color:var(--red)">${esc(e.message)}</div></div>`;
    btn.disabled = false;
    btn.textContent = 'Retry';
  }
}

function oauthConnectPair(service, containerId) {
  // For list_pairs (e.g., Trakt users): render an inline name-entry form
  // instead of the blocking browser prompt() dialog. The user can type
  // the name, press Enter or click "Start OAuth" to begin, or Cancel.
  const btn = document.getElementById('oauth-btn-' + containerId);
  const panelEl = document.getElementById('oauth-panel-' + containerId);
  if (!btn || !panelEl) return;
  const nameInputId = 'oauth-name-' + containerId;
  // containerId comes from pdFieldId() which restricts to [a-zA-Z0-9_],
  // so an injection-breaking character can't land here through the
  // current schema — but we still route it through esc() to keep the
  // escaping invariant consistent with `service` and bulletproof against
  // any future caller that hands in a raw string.
  const cidEsc = esc(containerId);
  panelEl.innerHTML = `<div class="oauth-panel">
    <label for="${esc(nameInputId)}" style="font-size:.9em;color:var(--text2);display:block;margin-bottom:6px">Enter a name for this user:</label>
    <div style="display:flex;gap:6px">
      <input type="text" id="${esc(nameInputId)}" placeholder="username" style="flex:1" autofocus>
      <button type="button" class="btn btn-primary btn-sm" onclick="_oauthPairStart('${esc(service)}','${cidEsc}')">Start OAuth</button>
      <button type="button" class="btn btn-ghost btn-sm" onclick="document.getElementById('oauth-panel-${cidEsc}').innerHTML=''">Cancel</button>
    </div>
  </div>`;
  const nameEl = document.getElementById(nameInputId);
  if (nameEl) {
    nameEl.focus();
    nameEl.addEventListener('keydown', e => {
      if (e.key === 'Enter') { e.preventDefault(); _oauthPairStart(service, containerId); }
    });
  }
}

async function _oauthPairStart(service, containerId) {
  const nameEl = document.getElementById('oauth-name-' + containerId);
  const name = nameEl ? nameEl.value.trim() : '';
  if (!name) { if (nameEl) nameEl.focus(); return; }

  const btn = document.getElementById('oauth-btn-' + containerId);
  const panelEl = document.getElementById('oauth-panel-' + containerId);
  if (!btn || !panelEl) return;

  btn.disabled = true;
  btn.textContent = 'Connecting...';

  try {
    const resp = await fetch('/api/settings/oauth/start', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({service})
    });
    const result = await resp.json();

    if (result.error) {
      panelEl.innerHTML = `<div class="oauth-panel" style="border-color:var(--red)"><div style="color:var(--red)">${esc(result.error)}</div></div>`;
      btn.disabled = false;
      btn.textContent = 'Connect via OAuth';
      return;
    }

    panelEl.innerHTML = `<div class="oauth-panel">
      <div class="oauth-url">Visit <a href="${esc(result.verification_url)}" target="_blank" rel="noopener">${esc(result.verification_url)}</a> and enter this code:</div>
      <div class="oauth-code">${esc(result.user_code)}</div>
      <div class="oauth-status"><span class="spinner"></span>Waiting for authorization...</div>
      <button type="button" class="btn btn-ghost btn-oauth btn-cancel" onclick="oauthCancel('${esc(service)}','${containerId}')">Cancel</button>
    </div>`;

    const interval = (result.interval || 5) * 1000;
    oauthPollers[containerId] = setInterval(async () => {
      try {
        const pr = await fetch('/api/settings/oauth/poll', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({service, device_code: result.device_code})
        });
        const poll = await pr.json();

        if (poll.error) {
          oauthCancel(service, containerId);
          panelEl.innerHTML = `<div class="oauth-panel" style="border-color:var(--red)"><div style="color:var(--red)">${esc(poll.error)}</div></div>`;
          return;
        }

        if (poll.status === 'complete' && poll.token) {
          oauthCancel(service, containerId);
          // Add a new pair row with [name, token]
          const container = document.getElementById(containerId);
          if (container) {
            const addBtn = container.querySelector('.btn-icon.add');
            const cols = JSON.parse(container.dataset.cols || '["",""]');
            const row = document.createElement('div');
            row.className = 'list-row';
            row.innerHTML = `<div class="pair-input"><input type="text" value="${esc(name)}" placeholder="${esc(cols[0])}"><input type="text" value="${esc(poll.token)}" placeholder="${esc(cols[1])}"></div><button type="button" class="btn btn-ghost btn-icon" onclick="removeListRow(this)" title="Remove">&times;</button>`;
            container.insertBefore(row, addBtn);
          }
          panelEl.innerHTML = `<div class="oauth-panel" style="border-color:var(--green)"><div style="color:var(--green)">Connected! User "${esc(name)}" added.</div></div>`;
          setTimeout(() => { panelEl.innerHTML = ''; }, 5000);
        }
      } catch (e) { /* keep polling */ }
    }, interval);

  } catch (e) {
    panelEl.innerHTML = `<div class="oauth-panel" style="border-color:var(--red)"><div style="color:var(--red)">${esc(e.message)}</div></div>`;
    btn.disabled = false;
    btn.textContent = 'Connect via OAuth';
  }
}

function oauthCancel(service, fieldId) {
  if (oauthPollers[fieldId]) {
    clearInterval(oauthPollers[fieldId]);
    delete oauthPollers[fieldId];
  }
  const btn = document.getElementById('oauth-btn-' + fieldId);
  if (btn) {
    btn.disabled = false;
    const isList = btn.textContent.includes('OAuth');
    btn.textContent = isList ? 'Connect via OAuth' : 'Connect';
  }
}

// -----------------------------------------------------------------------
// Import / Export / Reset
// -----------------------------------------------------------------------
async function envResetDefaults() {
  const ok = await inlineConfirm({
    title: 'Reset Zurgarr form to defaults?',
    message: 'This clears every setting back to its default (connection settings — API keys, usernames, server addresses and the dashboard login — are kept) — nothing is written to disk yet. You still need to click <strong>Save &amp; Apply</strong> afterwards to persist. Click Cancel to keep the current form values.',
    confirmText: 'Reset form',
    danger: true,
  });
  if (!ok) return;
  try {
    const resp = await fetch('/api/settings/reset/env', {method: 'POST'});
    const defaults = await resp.json();
    applyResetToDefaults(defaults);
    showBanner('info', 'Form reset to defaults. Click <strong>Save &amp; Apply</strong> to write changes.');
  } catch (e) { showBanner('error', 'Reset failed: ' + esc(e.message)); }
}

async function pdResetDefaults() {
  const ok = await inlineConfirm({
    title: 'Reset plex_debrid form to defaults?',
    message: 'This clears every plex_debrid field back to its schema default — nothing is written to <code>settings.json</code> yet. You still need to click <strong>Save &amp; Restart plex_debrid</strong> afterwards to persist. Click Cancel to keep the current form values.',
    confirmText: 'Reset form',
    danger: true,
  });
  if (!ok) return;
  try {
    const resp = await fetch('/api/settings/reset/plex-debrid', {method: 'POST'});
    const defaults = await resp.json();
    renderPdCategories(defaults);
    updateDirtyUI();
    showBanner('info', 'Form reset to defaults. Click <strong>Save &amp; Restart plex_debrid</strong> to write changes.');
  } catch (e) { showBanner('error', 'Reset failed: ' + esc(e.message)); }
}

function envImport(input) {
  const file = input.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = function(e) {
    const lines = e.target.result.split('\n');
    const imported = {};
    lines.forEach(line => {
      line = line.trim();
      if (!line || line.startsWith('#')) return;
      // Accept `export KEY=value` shell-style exports (common in .env files
      // pasted from shell sessions) — strip the prefix if present.
      if (/^export\s+/i.test(line)) line = line.replace(/^export\s+/i, '');
      const eq = line.indexOf('=');
      if (eq < 1) return;
      let key = line.substring(0, eq).trim();
      let val = line.substring(eq + 1).trim();
      // Strip surrounding quotes
      if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
        val = val.slice(1, -1);
      }
      imported[key] = val;
    });
    if (!Object.keys(imported).length) {
      showBanner('error', 'No valid settings found in file');
      return;
    }
    // Split imported keys into known (will be applied) vs unknown (ignored
    // on save because write_env_values filters to _ALL_KEYS) so the banner
    // tells the user exactly what's going to land in the form.
    const matched = [];
    const unknown = [];
    Object.keys(imported).forEach(k => {
      _ENV_KEY_SET.has(k) ? matched.push(k) : unknown.push(k);
    });
    if (!matched.length) {
      const sample = unknown.slice(0, 5).join(', ') + (unknown.length > 5 ? ', …' : '');
      showBanner('error', 'No recognized settings found in file. Unknown keys ignored: ' + esc(sample));
      return;
    }
    // Merge only known keys into the form — unknown ones would get
    // filtered on save anyway, and rendering them would imply they work.
    const merged = Object.assign({}, envValues);
    matched.forEach(k => { merged[k] = imported[k]; });
    renderEnvCategories(merged);
    updateDirtyUI();
    let msg = 'Imported ' + matched.length + ' setting' + (matched.length === 1 ? '' : 's') + ' into form.';
    if (unknown.length) {
      const sample = unknown.slice(0, 5).join(', ') + (unknown.length > 5 ? ', …' : '');
      msg += ' ' + unknown.length + ' unknown key' + (unknown.length === 1 ? '' : 's') + ' skipped: ' + esc(sample);
    }
    msg += ' Review and click <strong>Save &amp; Apply</strong> to write changes.';
    showBanner('info', msg);
  };
  reader.readAsText(file);
  input.value = '';
}

function pdImport(input) {
  const file = input.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = function(e) {
    try {
      const imported = JSON.parse(e.target.result);
      if (typeof imported !== 'object' || Array.isArray(imported)) {
        showBanner('error', 'Invalid settings file: must be a JSON object');
        return;
      }
      renderPdCategories(imported);
      updateDirtyUI();
      showBanner('info', 'Settings imported into form. Review and click <strong>Save &amp; Restart plex_debrid</strong> to apply.');
    } catch (err) {
      showBanner('error', 'Failed to parse JSON: ' + esc(err.message));
    }
  };
  reader.readAsText(file);
  input.value = ''; // Allow re-importing same file
}

// -----------------------------------------------------------------------
// Backup & Restore
// -----------------------------------------------------------------------
function toggleRecentBackups() {
  const list = document.getElementById('backup-list');
  const toggle = document.getElementById('backup-toggle');
  const opening = !list.classList.contains('open');
  list.classList.toggle('open');
  toggle.classList.toggle('open');
  if (opening) loadRecentBackups();
}

function _fmtKb(bytes) {
  return (bytes / 1024).toFixed(1) + ' KB';
}

function _fmtWhen(iso) {
  return esc(iso.replace('T', ' ').replace('Z', ' UTC'));
}

function loadRecentBackups() {
  const list = document.getElementById('backup-list');
  list.innerHTML = '<div class="empty">Loading…</div>';
  fetch('/api/settings/backups')
    .then(r => r.json())
    .then(data => {
      const backups = (data && data.backups) || [];
      const snapshots = (data && data.snapshots) || [];
      if (!backups.length && !snapshots.length) {
        list.innerHTML = '<div class="empty">No saved backups yet. Scheduled backups land here (default every 24h) — or click <strong>Download backup</strong> above to create one now.</div>';
        return;
      }
      const parts = [];
      if (backups.length) {
        parts.push(`<div class="backup-section-head">Archives (${backups.length})</div>`);
        parts.push(backups.map(b => {
          const name = esc(b.name);
          const jsName = escJs(b.name);
          return `<div class="backup-row">
            <span class="b-name">${name}</span>
            <span class="b-meta">${_fmtWhen(b.created_at)} · ${_fmtKb(b.size)}</span>
            <span class="b-actions">
              <a class="btn btn-ghost btn-sm" href="/api/settings/backup/${encodeURIComponent(b.name)}" download>Download</a>
              <button type="button" class="btn btn-ghost btn-sm" onclick="configRestoreFromSaved('${jsName}')">Restore</button>
              <button type="button" class="btn btn-ghost btn-sm btn-danger-ghost" onclick="configDeleteBackup('${jsName}')">Delete</button>
            </span>
          </div>`;
        }).join(''));
      }
      if (snapshots.length) {
        parts.push(`<div class="backup-section-head">Pre-restore snapshots (${snapshots.length})</div>`);
        parts.push(snapshots.map(s => {
          const name = esc(s.name);
          const jsName = escJs(s.name);
          const fileMeta = (s.file_count || 0) + ' file' + (s.file_count === 1 ? '' : 's');
          return `<div class="backup-row">
            <span class="b-name">${name}</span>
            <span class="b-meta">${_fmtWhen(s.created_at)} · ${fileMeta} · ${_fmtKb(s.size)}</span>
            <span class="b-actions">
              <button type="button" class="btn btn-ghost btn-sm btn-danger-ghost" onclick="configDeleteSnapshot('${jsName}')">Delete</button>
            </span>
          </div>`;
        }).join(''));
      }
      list.innerHTML = parts.join('');
    })
    .catch(err => {
      list.innerHTML = '<div class="empty">Failed to load backups: ' + esc(err.message) + '</div>';
    });
}

async function configDeleteBackup(filename) {
  const ok = await inlineConfirm({
    title: 'Delete backup archive?',
    message: `Permanently delete <code>${esc(filename)}</code>? This cannot be undone.`,
    confirmText: 'Delete',
    danger: true,
  });
  if (!ok) return;
  try {
    const resp = await fetch('/api/settings/backup/' + encodeURIComponent(filename), {method: 'DELETE'});
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      showBanner('error', 'Delete failed: ' + esc(data.error || resp.statusText));
      return;
    }
    showBanner('info', 'Deleted ' + esc(filename));
    loadRecentBackups();
  } catch (err) {
    showBanner('error', 'Delete failed: ' + esc(err.message));
  }
}

async function configDeleteSnapshot(dirname) {
  const ok = await inlineConfirm({
    title: 'Delete pre-restore snapshot?',
    message: `Permanently delete the snapshot directory <code>${esc(dirname)}</code> and its contents? This cannot be undone, and the snapshot will no longer be available for rollback inspection.`,
    confirmText: 'Delete',
    danger: true,
  });
  if (!ok) return;
  try {
    const resp = await fetch('/api/settings/snapshot/' + encodeURIComponent(dirname), {method: 'DELETE'});
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      showBanner('error', 'Delete failed: ' + esc(data.error || resp.statusText));
      return;
    }
    showBanner('info', 'Deleted ' + esc(dirname));
    loadRecentBackups();
  } catch (err) {
    showBanner('error', 'Delete failed: ' + esc(err.message));
  }
}

function _restoreConfirmText(source) {
  return `Restore config from <strong>${esc(source)}</strong>? Current <code>.env</code>, <code>settings.json</code>, <code>library_prefs.json</code>, and <code>blocklist.json</code> will be snapshotted to <code>/config/backups/</code> before being replaced. The page will reload with the restored values.`;
}

function _confirmRestore(source) {
  return inlineConfirm({
    title: 'Restore configuration?',
    message: _restoreConfirmText(source),
    confirmText: 'Restore',
    danger: true,
  });
}

function _applyRestoreResponse(resp) {
  return resp.json().then(data => ({ok: resp.ok, data}));
}

function _handleRestoreResult({ok, data}) {
  if (!ok || data.status !== 'success') {
    const msg = (data && (data.error || (data.errors && data.errors.join('; ')))) || 'unknown error';
    showBanner('error', 'Restore failed: ' + esc(msg));
    return;
  }
  const restored = (data.restored || []).join(', ');
  const snap = esc(data.snapshot_dir || '');
  const warn = (data.warnings && data.warnings.length)
    ? ' <em>(' + esc(data.warnings.join('; ')) + ')</em>' : '';
  showBanner('info', `Restored ${esc(restored)}. Snapshot: ${snap}.${warn} Reloading…`);
  setTimeout(() => location.reload(), 1500);
}

async function configRestoreUpload(input) {
  const file = input.files[0];
  if (!file) return;
  // Reset the input now — if the user cancels we don't want the same file
  // to re-trigger a change event, and if they confirm we've already
  // captured the File reference locally.
  input.value = '';
  if (!(await _confirmRestore(file.name))) return;
  try {
    const resp = await fetch('/api/settings/restore', {
      method: 'POST',
      headers: {'Content-Type': 'application/gzip'},
      body: file,
    });
    _handleRestoreResult(await _applyRestoreResponse(resp));
  } catch (err) {
    showBanner('error', 'Restore failed: ' + esc(err.message));
  }
}

async function configRestoreFromSaved(filename) {
  if (!(await _confirmRestore(filename))) return;
  try {
    const resp = await fetch('/api/settings/restore/' + encodeURIComponent(filename), {method: 'POST'});
    _handleRestoreResult(await _applyRestoreResponse(resp));
  } catch (err) {
    showBanner('error', 'Restore failed: ' + esc(err.message));
  }
}

// -----------------------------------------------------------------------
// Settings search/filter
// -----------------------------------------------------------------------
function clearHighlights(container) {
  container.querySelectorAll('mark').forEach(m => {
    const parent = m.parentNode;
    parent.replaceChild(document.createTextNode(m.textContent), m);
    parent.normalize();
  });
}

function highlightText(el, query) {
  if (!el || !query) return;
  const text = el.textContent;
  const lc = text.toLowerCase();
  const frag = document.createDocumentFragment();
  let pos = 0, idx;
  while ((idx = lc.indexOf(query, pos)) !== -1) {
    if (idx > pos) frag.appendChild(document.createTextNode(text.substring(pos, idx)));
    const mark = document.createElement('mark');
    mark.textContent = text.substring(idx, idx + query.length);
    frag.appendChild(mark);
    pos = idx + query.length;
  }
  if (pos === 0) return;
  if (pos < text.length) frag.appendChild(document.createTextNode(text.substring(pos)));
  el.textContent = '';
  el.appendChild(frag);
}

function filterSettings(tab, query) {
  const container = document.getElementById(tab === 'env' ? 'env-categories' : 'pd-categories');
  const q = query.toLowerCase().trim();
  const countEl = document.getElementById('search-' + tab + '-count');
  let total = 0, shown = 0;

  // "Show only modified" toggle — only active on the env tab
  const modToggle = tab === 'env' ? document.getElementById('modified-only-toggle') : null;
  const modifiedOnly = modToggle ? modToggle.checked : false;
  // Any active filter (text search OR modified-only) triggers auto-expand
  const anyFilter = q || modifiedOnly;

  // Clear previous highlights
  clearHighlights(container);

  container.querySelectorAll('.category').forEach(cat => {
    const body = cat.querySelector('.cat-body');
    const header = cat.querySelector('.cat-header');
    const catName = cat.querySelector('.cat-name');
    let catVisible = 0;

    // Check both regular and advanced fields. Match against label *and*
    // help text so a search for "timeout" also surfaces fields whose
    // label doesn't contain the word but whose help text explains it.
    // Both filters AND together: a field must pass the text search (if
    // active) AND be non-default (if modified-only is active).
    cat.querySelectorAll('.field').forEach(field => {
      total++;
      const label = (field.querySelector('.field-label') || {}).textContent || '';
      const help = (field.querySelector('.field-help') || {}).textContent || '';
      const haystack = (label + ' ' + help).toLowerCase();
      const passesText = !q || haystack.includes(q);
      const passesModified = !modifiedOnly || field.classList.contains('is-nondefault');
      if (passesText && passesModified) {
        field.style.display = '';
        shown++;
        catVisible++;
        // Highlight matching text in label and help
        if (q) {
          const labelText = field.querySelector('.label-text');
          const helpText = field.querySelector('.field-help');
          highlightText(labelText, q);
          highlightText(helpText, q);
        }
      } else {
        field.style.display = 'none';
      }
    });

    if (anyFilter && catVisible > 0) {
      // Highlight category name if it matches a text query and has visible fields
      if (q && catName) highlightText(catName, q);
      // Auto-expand categories with matches
      header.classList.add('open');
      body.classList.add('open');
      // Also expand advanced section if it has matches. Count visible
      // fields by walking them — the old `[style*="display"]` selector
      // was fragile: when a field is shown back via `style.display = ''`
      // the attribute may still carry a stale `display` token in some
      // browsers, and the `display: none` serialization varies.
      const adv = body.querySelector('.advanced-fields');
      if (adv) {
        let advVisible = 0;
        adv.querySelectorAll('.field').forEach(f => {
          if (f.style.display !== 'none') advVisible++;
        });
        if (advVisible > 0) { adv.classList.add('open'); }
      }
      body.querySelectorAll('.gated-fields').forEach(g => {
        let gVisible = 0;
        g.querySelectorAll('.field').forEach(f => { if (f.style.display !== 'none') gVisible++; });
        if (gVisible > 0) {
          g.classList.add('open');
          // Only the main gated block replaces the note; a match nested in
          // "Show advanced" leaves the note (main block stays closed).
          const note = g.parentElement === body ? body.querySelector(`.gate-note[data-gate-note="${g.dataset.gate}"]`) : null;
          if (note) note.hidden = true;
        }
      });
    }

    cat.style.display = (anyFilter && catVisible === 0) ? 'none' : '';
  });

  countEl.textContent = q ? (shown + ' of ' + total + ' settings') : '';
  // Hide the "Tuning & maintenance" heading when a filter empties its group.
  const groupLabel = container.querySelector('.cat-group-label');
  if (groupLabel) {
    let anyTuning = false, n = groupLabel.nextElementSibling;
    while (n) { if (n.classList.contains('category') && n.style.display !== 'none') anyTuning = true; n = n.nextElementSibling; }
    groupLabel.style.display = anyTuning ? '' : 'none';
  }
  // Filters cleared: sections a search force-opened go back to their gate state.
  if (tab === 'env' && !anyFilter) _GATE_KEYS.forEach(applyGate);
}

// -----------------------------------------------------------------------
// Change detection & dirty state UI
// -----------------------------------------------------------------------
function activeTabName() {
  return document.getElementById('tab-env').classList.contains('active') ? 'env' : 'pd';
}

function getEnvChangedFields() {
  const changes = new Set();
  document.querySelectorAll('#tab-env [data-key]').forEach(el => {
    const key = el.dataset.key;
    const current = el.dataset.type === 'boolean' ? (el.checked ? 'true' : 'false') : el.value;
    let saved = envValues[key] !== undefined ? String(envValues[key]) : '';
    // A blank boolean runs as off — don't report the rendered 'false' as an edit.
    if (el.dataset.type === 'boolean') saved = saved.toLowerCase() === 'true' ? 'true' : 'false';
    // Selects match options case-insensitively when rendering; compare the same way.
    if (el.dataset.type === 'select' ? current.toLowerCase() !== saved.toLowerCase() : current !== saved) changes.add(key);
    else if (el.dataset.clear === '1' && (envSources[key] || {}).source === 'set') changes.add(key);   // pending clear
  });
  return changes;
}

// Empty value for a given plex_debrid schema field. Matches what
// collectPdData() emits when the DOM has no user-supplied value, so
// fields missing from the saved settings.json (or saved as []) don't
// appear falsely dirty on first render. Versions is keyed explicitly
// because collectPdData emits _versionsData ([] by default) for it.
function pdEmptyForField(field) {
  switch (field.type) {
    case 'multiselect':
    case 'radio':
    case 'list_strings':
    case 'list_pairs':
      return [];
    case 'boolean_str':
      return 'false';
    case 'string':
    case 'secret':
    case 'select':
      return '';
    case 'json':
      return field.key === 'Versions' ? [] : null;
    default:
      return null;
  }
}

function getPdChangedFields() {
  const changes = new Set();
  try {
    const current = collectPdData();
    PD_SCHEMA.categories.forEach(cat => cat.fields.forEach(f => {
      if (f.type === 'hidden') return;
      const empty = pdEmptyForField(f);
      const rawA = f.key in current ? current[f.key] : undefined;
      const rawB = f.key in pdValues ? pdValues[f.key] : undefined;
      const a = (rawA === undefined || rawA === null) ? empty : rawA;
      const b = (rawB === undefined || rawB === null) ? empty : rawB;
      if (JSON.stringify(a) !== JSON.stringify(b)) {
        changes.add(f.key);
      }
    }));
  } catch(e) { /* form not ready yet */ }
  return changes;
}

let _dirtyRaf = 0;
function markDirty() {
  if (!_dirtyRaf) {
    _dirtyRaf = requestAnimationFrame(() => {
      _dirtyRaf = 0;
      updateDirtyUI();
      // Keep the modified chips current as the user edits env fields.
      // Only worth running when the env tab is active (pd tab has no chips).
      if (activeTabName() === 'env') updateModifiedChips();
    });
  }
}

function updateDirtyUI() {
  const envChanges = getEnvChangedFields();
  const pdChanges = getPdChangedFields();
  envDirty = envChanges.size > 0;
  pdDirty = pdChanges.size > 0;
  isDirty = envDirty || pdDirty;

  // Tab dirty indicators
  const envTab = document.querySelector('.tab:nth-child(1)');
  const pdTab = document.querySelector('.tab:nth-child(2)');
  envTab.classList.toggle('dirty', envDirty);
  pdTab.classList.toggle('dirty', pdDirty);
  document.getElementById('btn-env-save').classList.toggle('dirty', envDirty);
  document.getElementById('btn-pd-save').classList.toggle('dirty', pdDirty);

  // Save bar
  const activeTab = activeTabName();
  const activeChanges = activeTab === 'env' ? envChanges : pdChanges;
  const bar = document.getElementById('save-bar');
  const countEl = document.getElementById('save-bar-count');
  const saveBtn = document.getElementById('save-bar-btn');
  if (activeChanges.size > 0) {
    countEl.textContent = activeChanges.size + ' unsaved change' + (activeChanges.size !== 1 ? 's' : '');
    saveBtn.textContent = activeTab === 'env' ? 'Save & Apply' : 'Save & Restart';
    bar.classList.add('visible');
    document.body.classList.add('has-save-bar');
  } else {
    bar.classList.remove('visible');
    document.body.classList.remove('has-save-bar');
  }

  // Per-field changed class + category indicators
  updateFieldAndCategoryIndicators('env', envChanges, ENV_SCHEMA);
  updateFieldAndCategoryIndicators('pd', pdChanges, PD_SCHEMA);
}

function updateFieldAndCategoryIndicators(tab, changes, schema) {
  const containerId = tab === 'env' ? 'env-categories' : 'pd-categories';
  const container = document.getElementById(containerId);
  if (!container) return;

  // Per-field changed class
  container.querySelectorAll('.field[data-field-key]').forEach(field => {
    field.classList.toggle('changed', changes.has(field.dataset.fieldKey));
  });

  // Category indicators — count the fields rendered inside each category
  // (Essentials pulls fields out of their schema category).
  container.querySelectorAll('.category').forEach(catEl => {
    let count = 0;
    catEl.querySelectorAll('.field[data-field-key]').forEach(f => { if (changes.has(f.dataset.fieldKey)) count++; });
    const header = catEl.querySelector('.cat-header');
    const countSpan = catEl.querySelector('.cat-dirty-count');
    if (header) header.classList.toggle('has-changes', count > 0);
    if (countSpan) countSpan.textContent = count > 0 ? count + ' changed' : '';
  });
}

// Save bar actions
function saveBarSave() {
  const btn = document.getElementById('save-bar-btn');
  if (btn) btn.disabled = true;
  const done = () => { if (btn) btn.disabled = false; };
  (activeTabName() === 'env' ? envSave() : pdSave()).finally(done);
}
function saveBarDiscard() {
  if (activeTabName() === 'env') envReset(); else pdReset();
}

// Per-field reset
function resetField(tab, key) {
  if (tab === 'env') {
    const el = document.getElementById('env-' + key);
    if (!el) return;
    const saved = envValues[key] !== undefined ? String(envValues[key]) : '';
    if (el.dataset.type === 'boolean') {
      el.checked = saved.toLowerCase() === 'true';
    } else {
      el.value = saved;
    }
    // Clear the "invalid" outline and any inline error that was pinned to
    // this field — otherwise a user-triggered reset leaves the red state
    // in place even though the value now matches the validated saved value.
    el.classList.remove('invalid');
    const errEl = document.getElementById('err-' + key);
    if (errEl) { errEl.textContent = ''; errEl.className = 'field-error'; }
    // Programmatic value/checked assignment fires no input event, so the
    // document-level markDirty listener never refreshes the chip — do it
    // here, and re-apply the modified-only filter so a row reset back to
    // its default drops out of the filtered view immediately.
    cancelClear(el);   // ↺ also undoes Reset All / "Use automatic" on this field
    updateModifiedChips();
    if (_GATE_KEYS.has(key)) applyGate(key);   // no input event fired
    const modToggle = document.getElementById('modified-only-toggle');
    if (modToggle && modToggle.checked) toggleModifiedFilter();
  } else {
    // Fast path for simple pd field types — set value directly
    const saved = pdValues[key];
    let handled = false;
    const simpleEl = document.querySelector('#tab-pd [data-pdkey="' + CSS.escape(key) + '"]');
    if (simpleEl) {
      const t = simpleEl.dataset.pdtype;
      if (t === 'string' || t === 'secret' || t === 'select') {
        simpleEl.value = saved !== undefined ? String(saved) : '';
        handled = true;
      } else if (t === 'boolean_str') {
        simpleEl.checked = String(saved).toLowerCase() === 'true';
        handled = true;
      }
    }
    if (!handled) {
      // Complex types (lists, versions, json): re-render with this key reverted
      const current = collectPdData();
      current[key] = saved !== undefined ? JSON.parse(JSON.stringify(saved)) : '';
      renderPdCategories(current);
      // Reapply active search filter if present
      const searchInput = document.getElementById('search-pd');
      if (searchInput && searchInput.value.trim()) filterSettings('pd', searchInput.value);
    }
    // Parity with the env branch: clear .invalid outline and inline error
    // on the reset field so a prior validation failure doesn't leave the
    // field painted red after the user reverted to the saved value.
    const rowEl = document.getElementById('pdrow-' + pdFieldId(key));
    if (rowEl) {
      rowEl.querySelectorAll('.invalid').forEach(el => el.classList.remove('invalid'));
      const errEl = rowEl.querySelector('.field-error');
      if (errEl) { errEl.textContent = ''; errEl.className = 'field-error'; }
    }
  }
  updateDirtyUI();
}

// -----------------------------------------------------------------------
// Init
// -----------------------------------------------------------------------
async function init() {
  // Placeholder "Loading…" state so the page doesn't look frozen while
  // the fetches resolve. Wiped by the render calls below.
  const envCats = document.getElementById('env-categories');
  const pdCats = document.getElementById('pd-categories');
  const loadingHtml = '<div class="loading-state"><span class="spinner"></span>Loading settings…</div>';
  if (envCats) envCats.innerHTML = loadingHtml;
  if (pdCats) pdCats.innerHTML = loadingHtml;

  // Fetch env values, application defaults, and plex_debrid values in
  // parallel — they're independent, so we don't need to serialize them.
  // Defaults are fetched alongside current values so the "modified from
  // default" chips are available on the first render without a second
  // round-trip.
  const envFetch = fetch('/api/settings/env')
    .then(async resp => {
      if (resp.ok) envValues = await resp.json();
      else showBanner('error', 'Failed to load Zurgarr settings (HTTP ' + resp.status + '). Check authentication.');
    })
    .catch(e => showBanner('error', 'Failed to load Zurgarr settings: ' + esc(e.message)));

  // POST /api/settings/reset/env is a pure read despite the name — it
  // returns the defaults map without mutating anything (same call the
  // reset flow uses before applying client-side).
  const defaultsFetch = fetch('/api/settings/reset/env', {method: 'POST'})
    .then(async resp => {
      if (resp.ok) {
        const body = await resp.json();
        if (body && typeof body === 'object' && !Array.isArray(body)) envDefaults = body;
      }
      // Silently ignore failures — chips just won't appear, which is safe
    })
    .catch(() => {});

  const pdFetch = fetch('/api/settings/plex-debrid')
    .then(async resp => {
      if (resp.ok) pdValues = await resp.json();
      else if (resp.status !== 404) showBanner('error', 'Failed to load plex_debrid settings (HTTP ' + resp.status + ')');
    })
    .catch(e => showBanner('error', 'Failed to load plex_debrid settings: ' + esc(e.message)));

  await Promise.all([envFetch, defaultsFetch, pdFetch, refreshEnvSources()]);
  renderEnvCategories(envValues);
  renderPdCategories(pdValues);
  openFieldFromHash();
}

init();

// Track dirty state per tab
document.addEventListener('input', markDirty);
document.addEventListener('change', markDirty);
window.addEventListener('beforeunload', (e) => {
  if (isDirty) { e.preventDefault(); e.returnValue = ''; }
});

// Keyboard shortcut: Ctrl+S / Cmd+S to save active tab
document.addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === 's') {
    e.preventDefault();
    const envActive = document.getElementById('tab-env').classList.contains('active');
    if (envActive) envSave();
    else pdSave();
  }
});
__WANTED_BADGE_JS__
</script>
</main>
</body>
</html>'''
