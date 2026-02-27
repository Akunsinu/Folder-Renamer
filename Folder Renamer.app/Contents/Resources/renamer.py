#!/usr/bin/env python3
"""
Folder Renamer - A standalone macOS batch renaming tool with a web-based UI.
Uses only Python standard library (no external dependencies).
"""

import os
import re
import json
import html
import signal
import socket
import sys
import threading
import webbrowser
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
HISTORY_DIR = os.path.join(os.path.expanduser("~"), ".folder_renamer")
HISTORY_FILE = os.path.join(HISTORY_DIR, "history.json")
MAX_HISTORY = 50

# ---------------------------------------------------------------------------
# History persistence
# ---------------------------------------------------------------------------

def _ensure_history_dir():
    os.makedirs(HISTORY_DIR, exist_ok=True)


def _load_history():
    _ensure_history_dir()
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def _save_history(history):
    _ensure_history_dir()
    with open(HISTORY_FILE, "w") as f:
        json.dump(history[-MAX_HISTORY:], f, indent=2)


# ---------------------------------------------------------------------------
# Renaming logic
# ---------------------------------------------------------------------------

def collect_rename_pairs(directory, find_text, replace_text, use_regex,
                         case_sensitive, recursive, rename_files,
                         rename_folders, extension_filter):
    pairs = []
    if not find_text:
        return pairs

    flags = 0 if case_sensitive else re.IGNORECASE
    if use_regex:
        try:
            pattern = re.compile(find_text, flags)
        except re.error as e:
            return {"error": str(e)}
    else:
        pattern = re.compile(re.escape(find_text), flags)

    ext_set = set()
    if extension_filter.strip():
        for ext in extension_filter.split(","):
            ext = ext.strip().lower()
            if ext and not ext.startswith("."):
                ext = "." + ext
            if ext:
                ext_set.add(ext)

    if recursive:
        entries = []
        for root, dirs, files in os.walk(directory, topdown=False):
            if rename_folders:
                for d in dirs:
                    entries.append(os.path.join(root, d))
            if rename_files:
                for f in files:
                    entries.append(os.path.join(root, f))
    else:
        entries = []
        try:
            for item in sorted(os.scandir(directory), key=lambda e: e.name.lower()):
                if item.is_file() and rename_files:
                    entries.append(item.path)
                elif item.is_dir() and rename_folders:
                    entries.append(item.path)
        except PermissionError:
            pass

    for path in entries:
        name = os.path.basename(path)
        if ext_set and os.path.isfile(path):
            _, file_ext = os.path.splitext(name)
            if file_ext.lower() not in ext_set:
                continue

        new_name = pattern.sub(replace_text, name)
        if new_name != name:
            parent = os.path.dirname(path)
            new_path = os.path.join(parent, new_name)
            pairs.append((path, new_path))

    return pairs


def execute_renames(pairs):
    done, errors = [], []
    for old, new in pairs:
        try:
            os.rename(old, new)
            done.append([old, new])
        except Exception as e:
            errors.append({"old": old, "new": new, "error": str(e)})
    return done, errors


def undo_renames(pairs):
    done, errors = [], []
    for old, new in reversed(pairs):
        try:
            os.rename(new, old)
            done.append([new, old])
        except Exception as e:
            errors.append({"old": new, "new": old, "error": str(e)})
    return done, errors


# ---------------------------------------------------------------------------
# HTTP request handler
# ---------------------------------------------------------------------------

class RenamerHandler(BaseHTTPRequestHandler):
    """Handles API requests and serves the single-page UI."""

    def log_message(self, format, *args):
        pass  # Silence default logging

    def _send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length)) if length else {}

    # ---- routing ----
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self._serve_html()
        elif path == "/api/history":
            self._send_json(_load_history())
        elif path == "/api/ping":
            self._send_json({"ok": True})
        else:
            self.send_error(404)

    def do_POST(self):
        path = urlparse(self.path).path
        body = self._read_body()

        if path == "/api/preview":
            self._handle_preview(body)
        elif path == "/api/rename":
            self._handle_rename(body)
        elif path == "/api/undo":
            self._handle_undo()
        elif path == "/api/clear-history":
            _save_history([])
            self._send_json({"ok": True})
        elif path == "/api/browse":
            self._handle_browse(body)
        elif path == "/api/shutdown":
            self._send_json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
        else:
            self.send_error(404)

    # ---- API handlers ----
    def _handle_browse(self, body):
        """Use osascript to open a native folder picker."""
        start = body.get("start", "")
        script = 'tell application "System Events"\n'
        if start and os.path.isdir(start):
            script += f'  set f to POSIX path of (choose folder with prompt "Select a directory" default location POSIX file "{start}")\n'
        else:
            script += '  set f to POSIX path of (choose folder with prompt "Select a directory")\n'
        script += '  return f\nend tell'
        import subprocess
        try:
            result = subprocess.run(["osascript", "-e", script],
                                    capture_output=True, text=True, timeout=120)
            if result.returncode == 0 and result.stdout.strip():
                chosen = result.stdout.strip()
                if chosen.endswith("/"):
                    chosen = chosen[:-1]
                self._send_json({"path": chosen})
            else:
                self._send_json({"path": ""})
        except Exception:
            self._send_json({"path": ""})

    def _handle_preview(self, body):
        directory = body.get("directory", "")
        if not directory or not os.path.isdir(directory):
            self._send_json({"error": "Invalid directory", "pairs": []})
            return

        result = collect_rename_pairs(
            directory=directory,
            find_text=body.get("find", ""),
            replace_text=body.get("replace", ""),
            use_regex=body.get("regex", False),
            case_sensitive=body.get("caseSensitive", True),
            recursive=body.get("recursive", False),
            rename_files=body.get("files", True),
            rename_folders=body.get("folders", True),
            extension_filter=body.get("extensions", ""),
        )

        if isinstance(result, dict):
            self._send_json(result)
            return

        # Build preview data with conflict detection
        target_count = {}
        for _, new in result:
            target_count[new] = target_count.get(new, 0) + 1

        preview = []
        for old, new in result:
            conflict = target_count[new] > 1 or (os.path.exists(new) and new != old)
            is_dir = os.path.isdir(old)
            rel_old = os.path.relpath(old, directory)
            rel_new = os.path.relpath(new, directory)
            preview.append({
                "oldPath": rel_old,
                "newPath": rel_new,
                "oldName": os.path.basename(old),
                "newName": os.path.basename(new),
                "conflict": conflict,
                "isDir": is_dir,
            })

        self._send_json({"pairs": preview, "total": len(preview)})

    def _handle_rename(self, body):
        directory = body.get("directory", "")
        result = collect_rename_pairs(
            directory=directory,
            find_text=body.get("find", ""),
            replace_text=body.get("replace", ""),
            use_regex=body.get("regex", False),
            case_sensitive=body.get("caseSensitive", True),
            recursive=body.get("recursive", False),
            rename_files=body.get("files", True),
            rename_folders=body.get("folders", True),
            extension_filter=body.get("extensions", ""),
        )

        if isinstance(result, dict):
            self._send_json(result)
            return

        done, errors = execute_renames(result)

        if done:
            history = _load_history()
            history.append({
                "timestamp": datetime.now().isoformat(),
                "directory": directory,
                "count": len(done),
                "pairs": done,
            })
            _save_history(history)

        self._send_json({
            "renamed": len(done),
            "errors": errors,
            "hasHistory": len(_load_history()) > 0,
        })

    def _handle_undo(self):
        history = _load_history()
        if not history:
            self._send_json({"error": "Nothing to undo"})
            return

        last = history.pop()
        done, errors = undo_renames(last["pairs"])
        _save_history(history)

        self._send_json({
            "undone": len(done),
            "errors": errors,
            "entry": {
                "timestamp": last["timestamp"],
                "count": last.get("count", len(last["pairs"])),
                "directory": last.get("directory", ""),
            },
            "hasHistory": len(history) > 0,
        })

    # ---- HTML ----
    def _serve_html(self):
        body = HTML_PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# ---------------------------------------------------------------------------
# Single-page HTML/CSS/JS application
# ---------------------------------------------------------------------------

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Folder Renamer</title>
<style>
  :root {
    --bg: #fafafa;
    --surface: #ffffff;
    --border: #e0e0e0;
    --text: #1a1a1a;
    --text2: #666;
    --accent: #2563eb;
    --accent-hover: #1d4ed8;
    --danger: #dc2626;
    --danger-hover: #b91c1c;
    --success: #16a34a;
    --conflict-bg: #fef2f2;
    --conflict-border: #fecaca;
    --ok-bg: #f0fdf4;
    --ok-border: #bbf7d0;
    --radius: 10px;
    --shadow: 0 1px 3px rgba(0,0,0,.08), 0 1px 2px rgba(0,0,0,.06);
    --shadow-lg: 0 4px 12px rgba(0,0,0,.1);
  }

  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #111111;
      --surface: #1c1c1e;
      --border: #333;
      --text: #f0f0f0;
      --text2: #999;
      --accent: #3b82f6;
      --accent-hover: #60a5fa;
      --conflict-bg: #2a1515;
      --conflict-border: #5c2020;
      --ok-bg: #152015;
      --ok-border: #1e3a1e;
      --shadow: 0 1px 3px rgba(0,0,0,.3);
      --shadow-lg: 0 4px 12px rgba(0,0,0,.4);
    }
  }

  * { box-sizing: border-box; margin: 0; padding: 0; }

  body {
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Helvetica Neue", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
    min-height: 100vh;
    -webkit-font-smoothing: antialiased;
  }

  .container {
    max-width: 1000px;
    margin: 0 auto;
    padding: 24px 20px;
  }

  /* Header */
  .header { margin-bottom: 24px; }
  .header h1 {
    font-size: 28px;
    font-weight: 700;
    letter-spacing: -0.5px;
  }
  .header p {
    color: var(--text2);
    font-size: 14px;
    margin-top: 2px;
  }

  /* Card */
  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 20px;
    margin-bottom: 16px;
    box-shadow: var(--shadow);
  }

  /* Form elements */
  label {
    display: block;
    font-size: 13px;
    font-weight: 600;
    color: var(--text2);
    margin-bottom: 4px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
  }

  input[type="text"] {
    width: 100%;
    padding: 10px 12px;
    border: 1px solid var(--border);
    border-radius: 8px;
    font-size: 15px;
    font-family: "SF Mono", "Menlo", monospace;
    background: var(--bg);
    color: var(--text);
    outline: none;
    transition: border-color .15s, box-shadow .15s;
  }
  input[type="text"]:focus {
    border-color: var(--accent);
    box-shadow: 0 0 0 3px rgba(37,99,235,.15);
  }
  input[type="text"]::placeholder { color: var(--text2); opacity: 0.6; }

  .dir-row {
    display: flex;
    gap: 8px;
    align-items: flex-end;
  }
  .dir-row .field { flex: 1; }

  .find-replace-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
    margin-top: 16px;
  }

  /* Buttons */
  .btn {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 9px 16px;
    border: 1px solid var(--border);
    border-radius: 8px;
    font-size: 14px;
    font-weight: 500;
    cursor: pointer;
    background: var(--surface);
    color: var(--text);
    transition: all .15s;
    white-space: nowrap;
  }
  .btn:hover { background: var(--bg); border-color: var(--text2); }
  .btn:active { transform: scale(0.98); }

  .btn-primary {
    background: var(--accent);
    color: #fff;
    border-color: var(--accent);
  }
  .btn-primary:hover { background: var(--accent-hover); border-color: var(--accent-hover); }
  .btn-primary:disabled { opacity: 0.5; cursor: not-allowed; }

  .btn-danger {
    color: var(--danger);
    border-color: var(--danger);
  }
  .btn-danger:hover {
    background: var(--danger);
    color: #fff;
  }

  .btn-sm { padding: 6px 12px; font-size: 13px; }

  /* Toggle chips */
  .options-row {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-top: 16px;
    align-items: center;
  }

  .chip {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 6px 12px;
    border: 1px solid var(--border);
    border-radius: 20px;
    font-size: 13px;
    cursor: pointer;
    user-select: none;
    transition: all .15s;
    background: var(--surface);
    color: var(--text2);
  }
  .chip:hover { border-color: var(--accent); color: var(--text); }
  .chip.active {
    background: var(--accent);
    color: #fff;
    border-color: var(--accent);
  }

  .chip input { display: none; }

  .ext-field {
    display: flex;
    align-items: center;
    gap: 6px;
    margin-left: auto;
  }
  .ext-field label {
    margin: 0;
    text-transform: none;
    font-weight: 500;
    font-size: 13px;
    white-space: nowrap;
  }
  .ext-field input[type="text"] {
    width: 140px;
    padding: 6px 10px;
    font-size: 13px;
    font-family: "SF Mono", "Menlo", monospace;
  }

  /* Separator */
  .sep { margin: 0 4px; color: var(--border); }

  /* Preview section */
  .preview-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 12px;
  }
  .preview-header h2 {
    font-size: 18px;
    font-weight: 600;
  }
  .badge {
    display: inline-flex;
    align-items: center;
    padding: 2px 10px;
    border-radius: 12px;
    font-size: 12px;
    font-weight: 600;
    background: var(--accent);
    color: #fff;
    margin-left: 8px;
  }
  .badge.warn { background: var(--danger); }

  /* Table */
  .table-wrap {
    overflow: auto;
    max-height: 50vh;
    border: 1px solid var(--border);
    border-radius: 8px;
  }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 14px;
  }
  thead { position: sticky; top: 0; z-index: 1; }
  th {
    background: var(--bg);
    font-weight: 600;
    text-align: left;
    padding: 10px 14px;
    border-bottom: 1px solid var(--border);
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    color: var(--text2);
  }
  td {
    padding: 8px 14px;
    border-bottom: 1px solid var(--border);
    font-family: "SF Mono", "Menlo", monospace;
    font-size: 13px;
    word-break: break-all;
  }
  tr:last-child td { border-bottom: none; }
  tr.conflict { background: var(--conflict-bg); }
  tr.conflict td:first-child { color: var(--danger); font-weight: 600; }
  tr.ok { background: var(--ok-bg); }

  .icon-cell { width: 32px; text-align: center; font-size: 15px; }
  .arrow { color: var(--text2); padding: 0 4px; }

  /* Empty state */
  .empty {
    text-align: center;
    padding: 48px 20px;
    color: var(--text2);
  }
  .empty .icon { font-size: 40px; margin-bottom: 12px; opacity: 0.3; }
  .empty p { font-size: 14px; }

  /* Action bar */
  .action-bar {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    margin-top: 16px;
    flex-wrap: wrap;
  }
  .action-bar .left { display: flex; gap: 8px; }
  .action-bar .right { display: flex; gap: 8px; }

  /* Status toast */
  .toast {
    position: fixed;
    bottom: 24px;
    right: 24px;
    padding: 12px 20px;
    border-radius: 10px;
    font-size: 14px;
    font-weight: 500;
    box-shadow: var(--shadow-lg);
    transform: translateY(100px);
    opacity: 0;
    transition: all .3s ease;
    z-index: 100;
    max-width: 400px;
  }
  .toast.show { transform: translateY(0); opacity: 1; }
  .toast.success { background: var(--success); color: #fff; }
  .toast.error { background: var(--danger); color: #fff; }
  .toast.info { background: var(--accent); color: #fff; }

  /* Highlight matched text */
  .match { background: rgba(37,99,235,.2); border-radius: 2px; padding: 0 1px; }
  .new-match { background: rgba(22,163,74,.2); border-radius: 2px; padding: 0 1px; }

  /* Responsive */
  @media (max-width: 640px) {
    .find-replace-grid { grid-template-columns: 1fr; }
    .ext-field { margin-left: 0; margin-top: 8px; width: 100%; }
    .action-bar { flex-direction: column; }
    .action-bar .left, .action-bar .right { width: 100%; justify-content: stretch; }
    .action-bar .btn { flex: 1; justify-content: center; }
  }

  /* Loading spinner */
  .spinner {
    display: inline-block;
    width: 16px; height: 16px;
    border: 2px solid rgba(255,255,255,.3);
    border-top-color: #fff;
    border-radius: 50%;
    animation: spin .6s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
</style>
</head>
<body>

<div class="container">
  <!-- Header -->
  <div class="header">
    <h1>Folder Renamer</h1>
    <p>Batch rename files and folders with live preview</p>
  </div>

  <!-- Settings Card -->
  <div class="card">
    <!-- Directory -->
    <div class="dir-row">
      <div class="field">
        <label for="directory">Directory</label>
        <input type="text" id="directory" placeholder="/path/to/folder" spellcheck="false">
      </div>
      <button class="btn" onclick="browseDir()" style="margin-bottom:1px;">Browse&hellip;</button>
    </div>

    <!-- Find / Replace -->
    <div class="find-replace-grid">
      <div>
        <label for="find">Find</label>
        <input type="text" id="find" placeholder="Text to find" spellcheck="false">
      </div>
      <div>
        <label for="replace">Replace with</label>
        <input type="text" id="replace" placeholder="Replacement text" spellcheck="false">
      </div>
    </div>

    <!-- Options -->
    <div class="options-row">
      <label class="chip" data-option="regex">
        <input type="checkbox" id="opt-regex"><span>.*</span> Regex
      </label>
      <label class="chip active" data-option="caseSensitive">
        <input type="checkbox" id="opt-case" checked><span>Aa</span> Case-sensitive
      </label>
      <label class="chip" data-option="recursive">
        <input type="checkbox" id="opt-recursive"> Recursive
      </label>
      <span class="sep">|</span>
      <label class="chip active" data-option="files">
        <input type="checkbox" id="opt-files" checked> Files
      </label>
      <label class="chip active" data-option="folders">
        <input type="checkbox" id="opt-folders" checked> Folders
      </label>

      <div class="ext-field">
        <label for="extensions">Filter ext:</label>
        <input type="text" id="extensions" placeholder="jpg, png, txt">
      </div>
    </div>
  </div>

  <!-- Preview Card -->
  <div class="card" id="preview-card">
    <div class="preview-header">
      <div style="display:flex;align-items:center;">
        <h2>Preview</h2>
        <span class="badge" id="count-badge" style="display:none;">0</span>
        <span class="badge warn" id="conflict-badge" style="display:none;">0 conflicts</span>
      </div>
    </div>

    <div class="table-wrap" id="table-wrap">
      <div class="empty" id="empty-state">
        <div class="icon">&#128193;</div>
        <p>Select a directory and enter text to find.<br>Changes will appear here.</p>
      </div>
      <table id="preview-table" style="display:none;">
        <thead>
          <tr>
            <th class="icon-cell"></th>
            <th>Original</th>
            <th style="width:30px;"></th>
            <th>Renamed</th>
          </tr>
        </thead>
        <tbody id="preview-body"></tbody>
      </table>
    </div>

    <!-- Action bar -->
    <div class="action-bar">
      <div class="left">
        <button class="btn btn-sm" id="undo-btn" onclick="undoLast()" disabled>Undo Last</button>
        <button class="btn btn-sm" id="clear-btn" onclick="clearHistory()" disabled>Clear History</button>
      </div>
      <div class="right">
        <button class="btn btn-primary" id="apply-btn" onclick="applyRenames()" disabled>
          Apply Renames
        </button>
      </div>
    </div>
  </div>
</div>

<!-- Toast -->
<div class="toast" id="toast"></div>

<script>
// ── State ──
let debounceTimer = null;
let currentPairs = [];

// ── Elements ──
const $dir = document.getElementById('directory');
const $find = document.getElementById('find');
const $replace = document.getElementById('replace');
const $ext = document.getElementById('extensions');
const $tbody = document.getElementById('preview-body');
const $table = document.getElementById('preview-table');
const $empty = document.getElementById('empty-state');
const $countBadge = document.getElementById('count-badge');
const $conflictBadge = document.getElementById('conflict-badge');
const $applyBtn = document.getElementById('apply-btn');
const $undoBtn = document.getElementById('undo-btn');
const $clearBtn = document.getElementById('clear-btn');
const $toast = document.getElementById('toast');

// ── Chip toggles ──
document.querySelectorAll('.chip').forEach(chip => {
  const cb = chip.querySelector('input');
  if (cb) {
    chip.addEventListener('click', () => {
      // Toggle happens via label/input binding
      setTimeout(() => {
        chip.classList.toggle('active', cb.checked);
        schedulePreview();
      }, 0);
    });
  }
});

// ── Input listeners ──
[$dir, $find, $replace, $ext].forEach(el => {
  el.addEventListener('input', schedulePreview);
});

// Also update preview on Enter key in directory field
$dir.addEventListener('keydown', e => {
  if (e.key === 'Enter') { e.preventDefault(); refreshPreview(); }
});

// ── API helpers ──
async function api(path, body) {
  const opts = body !== undefined
    ? { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) }
    : {};
  const res = await fetch(path, opts);
  return res.json();
}

function getOptions() {
  return {
    directory: $dir.value,
    find: $find.value,
    replace: $replace.value,
    regex: document.getElementById('opt-regex').checked,
    caseSensitive: document.getElementById('opt-case').checked,
    recursive: document.getElementById('opt-recursive').checked,
    files: document.getElementById('opt-files').checked,
    folders: document.getElementById('opt-folders').checked,
    extensions: $ext.value,
  };
}

// ── Browse ──
async function browseDir() {
  const data = await api('/api/browse', { start: $dir.value });
  if (data.path) {
    $dir.value = data.path;
    refreshPreview();
  }
}

// ── Preview ──
function schedulePreview() {
  clearTimeout(debounceTimer);
  debounceTimer = setTimeout(refreshPreview, 250);
}

async function refreshPreview() {
  const opts = getOptions();
  if (!opts.directory || !opts.find) {
    showEmpty();
    return;
  }

  try {
    const data = await api('/api/preview', opts);
    if (data.error) {
      showEmpty('Invalid regex: ' + data.error);
      return;
    }
    renderPreview(data, opts);
  } catch (e) {
    showEmpty('Error fetching preview');
  }
}

function showEmpty(msg) {
  $table.style.display = 'none';
  $empty.style.display = '';
  $empty.querySelector('p').innerHTML = msg || 'Select a directory and enter text to find.<br>Changes will appear here.';
  $countBadge.style.display = 'none';
  $conflictBadge.style.display = 'none';
  $applyBtn.disabled = true;
  currentPairs = [];
}

function escapeHtml(s) {
  return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function highlightDiff(oldName, newName) {
  // Simple highlighting: find the changed portion
  // We'll highlight the replacement in the new name
  const opts = getOptions();
  const find = opts.find;
  const replace = opts.replace;

  if (!find) return { oldH: escapeHtml(oldName), newH: escapeHtml(newName) };

  let flags = opts.caseSensitive ? 'g' : 'gi';
  let pattern;
  try {
    pattern = opts.regex ? new RegExp(find, flags) : new RegExp(find.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), flags);
  } catch {
    return { oldH: escapeHtml(oldName), newH: escapeHtml(newName) };
  }

  // Highlight matches in original
  let oldH = '';
  let lastIdx = 0;
  let match;
  const re1 = new RegExp(pattern.source, pattern.flags);
  while ((match = re1.exec(oldName)) !== null) {
    oldH += escapeHtml(oldName.slice(lastIdx, match.index));
    oldH += '<span class="match">' + escapeHtml(match[0]) + '</span>';
    lastIdx = match.index + match[0].length;
    if (!match[0].length) break;
  }
  oldH += escapeHtml(oldName.slice(lastIdx));

  // Highlight replacements in new name
  let newH = '';
  lastIdx = 0;
  const re2 = new RegExp(pattern.source, pattern.flags);
  // Find where replacements are in new name by replaying
  let pieces = oldName.split(pattern);
  let matches = oldName.match(pattern) || [];
  for (let i = 0; i < pieces.length; i++) {
    newH += escapeHtml(pieces[i]);
    if (i < matches.length) {
      let replaced;
      try {
        replaced = matches[i].replace(new RegExp(pattern.source, pattern.flags.replace('g','')), replace);
      } catch {
        replaced = replace;
      }
      if (replaced) {
        newH += '<span class="new-match">' + escapeHtml(replaced) + '</span>';
      }
    }
  }

  return { oldH, newH };
}

function renderPreview(data, opts) {
  currentPairs = data.pairs || [];
  const total = currentPairs.length;

  if (total === 0) {
    showEmpty('No matches found for "<b>' + escapeHtml(opts.find) + '</b>"');
    return;
  }

  $empty.style.display = 'none';
  $table.style.display = '';

  const conflicts = currentPairs.filter(p => p.conflict).length;
  $countBadge.textContent = total + ' change' + (total !== 1 ? 's' : '');
  $countBadge.style.display = '';
  $countBadge.className = 'badge';

  if (conflicts > 0) {
    $conflictBadge.textContent = conflicts + ' conflict' + (conflicts !== 1 ? 's' : '');
    $conflictBadge.style.display = '';
  } else {
    $conflictBadge.style.display = 'none';
  }

  $applyBtn.disabled = false;

  // Render rows
  let html = '';
  for (const p of currentPairs) {
    const cls = p.conflict ? 'conflict' : 'ok';
    const icon = p.isDir ? '&#128193;' : '&#128196;';
    const display = opts.recursive ? p.oldPath : p.oldName;
    const displayNew = opts.recursive ? p.newPath : p.newName;
    const { oldH, newH } = highlightDiff(display, displayNew);

    html += '<tr class="' + cls + '">' +
      '<td class="icon-cell">' + (p.conflict ? '&#9888;' : icon) + '</td>' +
      '<td>' + oldH + '</td>' +
      '<td class="arrow">&rarr;</td>' +
      '<td>' + newH + '</td>' +
      '</tr>';
  }
  $tbody.innerHTML = html;
}

// ── Apply ──
async function applyRenames() {
  if (!currentPairs.length) return;

  const conflicts = currentPairs.filter(p => p.conflict).length;
  const msg = conflicts > 0
    ? `Rename ${currentPairs.length} items? (${conflicts} conflict${conflicts>1?'s':''} detected)`
    : `Rename ${currentPairs.length} item${currentPairs.length>1?'s':''}?`;

  if (!confirm(msg + '\n\nThis can be undone.')) return;

  $applyBtn.disabled = true;
  $applyBtn.innerHTML = '<span class="spinner"></span> Renaming...';

  try {
    const data = await api('/api/rename', getOptions());
    if (data.error) {
      showToast(data.error, 'error');
    } else {
      const msg = `Renamed ${data.renamed} item${data.renamed !== 1 ? 's' : ''}`;
      if (data.errors && data.errors.length > 0) {
        showToast(msg + ` (${data.errors.length} errors)`, 'error');
      } else {
        showToast(msg, 'success');
      }
      $undoBtn.disabled = !data.hasHistory;
      $clearBtn.disabled = !data.hasHistory;
    }
  } catch (e) {
    showToast('Network error', 'error');
  }

  $applyBtn.innerHTML = 'Apply Renames';
  refreshPreview();
}

// ── Undo ──
async function undoLast() {
  if (!confirm('Undo the last rename operation?')) return;

  $undoBtn.disabled = true;
  try {
    const data = await api('/api/undo');
    if (data.error) {
      showToast(data.error, 'error');
    } else {
      showToast(`Undid ${data.undone} rename${data.undone !== 1 ? 's' : ''}`, 'success');
      $undoBtn.disabled = !data.hasHistory;
      $clearBtn.disabled = !data.hasHistory;
    }
  } catch (e) {
    showToast('Network error', 'error');
  }
  refreshPreview();
}

// ── Clear History ──
async function clearHistory() {
  if (!confirm('Clear all undo history?')) return;
  await api('/api/clear-history');
  $undoBtn.disabled = true;
  $clearBtn.disabled = true;
  showToast('History cleared', 'info');
}

// ── Toast ──
function showToast(message, type) {
  $toast.textContent = message;
  $toast.className = 'toast ' + type + ' show';
  clearTimeout($toast._timer);
  $toast._timer = setTimeout(() => {
    $toast.className = 'toast';
  }, 3500);
}

// ── Init: check for undo history ──
(async () => {
  try {
    const hist = await api('/api/history');
    $undoBtn.disabled = !hist.length;
    $clearBtn.disabled = !hist.length;
  } catch {}
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Server startup
# ---------------------------------------------------------------------------

def find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main():
    port = find_free_port()
    server = HTTPServer(("127.0.0.1", port), RenamerHandler)
    url = f"http://127.0.0.1:{port}"

    print(f"Folder Renamer running at {url}")
    print("Press Ctrl+C to stop.\n")

    # Open browser
    webbrowser.open(url)

    # Handle Ctrl+C gracefully
    signal.signal(signal.SIGINT, lambda *_: (server.shutdown(), sys.exit(0)))
    signal.signal(signal.SIGTERM, lambda *_: (server.shutdown(), sys.exit(0)))

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        print("\nServer stopped.")


if __name__ == "__main__":
    main()
