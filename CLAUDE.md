# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the app

```bash
# Start the menu bar app manually
.venv/bin/python3 app.py

# Run a hook script manually (simulate a Stop event)
echo '{"session_id":"test"}' | .venv/bin/python3 hook.py

# Run the statusLine hook manually (simulate a prompt event)
echo '{"rate_limits":{"five_hour":{"used_percentage":42.5,"resets_at":1234567890}}}' | .venv/bin/python3 statusline_hook.py

# Restart the LaunchAgent (after code changes)
for p in ~/Library/LaunchAgents/com.*.claudetracker.plist; do launchctl unload "$p"; launchctl load "$p"; done

# Check LaunchAgent logs
tail -f /tmp/claude_tracker_err.log
tail -f hook_debug.log
```

## Dependencies

```bash
python3 -m venv .venv
.venv/bin/pip install rumps Pillow
# pyobjc / AppKit are already bundled in .venv for native icon rendering
```

## Architecture

Three independent components, each owning a separate file:

```
Claude Code prompt
       │
       ├─► statusline_hook.py  ──► rate_state.json   (official %, reset times — every prompt)
       │
       └─► hook.py             ──► state.json        (token counts from JSONL scan — on Stop)

app.py  ──► merges both files ──► menu bar + dashboard (http://localhost:8765)
```

**`app.py`** — The only long-running process: the `rumps` menu bar. Every 3 seconds (`_tick`) it merges the state files, draws the ring and fires notifications. It starts the dashboard server on port 8765 in a daemon thread.

| Module | Holds |
|--------|-------|
| `tracker_data.py` | paths, defaults, reading `config.json` and the state files |
| `dashboard_server.py` | the web server; the page itself is `dashboard.html`, read once at startup |
| `remote_devices.py` | other devices' usage, fetched from their gists |
| `ring_icon.py` | the menu bar ring |
| `limits.py` | `Window`, `Limit` and `Device` |
| `gist_client.py` | the only code that talks to GitHub |

**`hook.py`** — Runs on every Claude Stop event (registered via `~/.claude/settings.json`). Walks all JSONL files under `~/.claude/projects/`, counts `input_tokens + cache_creation_input_tokens + output_tokens` per assistant message, deduplicates within the same second, and buckets into 5h/24h/7d/30d rolling windows. Uses an mtime cache inside `state.json` to skip unchanged files. Writes atomically via `tempfile` + `os.replace`. Never reads or writes `rate_state.json`.

**`statusline_hook.py`** — Runs on every prompt (registered as Claude Code's `statusLine` command). Reads official rate-limit percentages and reset timestamps from Claude Code's JSON payload, back-calculates token limits from the 7-day percentage + actual counts, and auto-updates `config.json` with the computed limits. Writes only `rate_state.json`. Never writes `state.json`.

## Key design constraints

**`config.json` has several writers** — change it only through `config_store.update`, which locks, re-reads and replaces the file.

**Two separate state files, no locks** — `state.json` is owned by `hook.py`; `rate_state.json` is owned by `statusline_hook.py`. `app.py` merges them with a dict merge on read. Keeping them separate avoids file-locking races between the two hook processes.

**`limit_h5` is not auto-computed** — The 5h billing window uses a fixed reset time, while `hook.py` uses a rolling window. Dividing them produces an inflated value. Set `limit_h5` once from `/usage` in Claude Code; all other limits are back-calculated automatically from `seven_day_pct`.

**Ping-pong icon slots** — macOS caches menu bar icons by file path. `_icon_a.png` / `_icon_b.png` alternate on every update to force a path change and guarantee a redraw.

**Stale `official_pct` guard** — At session start, if `resets_at` is in the past, `official_pct` from `rate_state.json` is discarded and `app.py` falls back to JSONL token counts. This prevents showing yesterday's high percentage at the start of a fresh window.

**`official_pct == 0` fallback** — At the very start of a fresh 5h window, Anthropic reports 0.0%. The app treats this as "not yet available" and falls back to the JSONL-calculated percentage.

## Runtime files (not committed)

| File | Owner | Contents |
|------|-------|----------|
| `state.json` | `hook.py` | Rolling token counts for all 4 windows + mtime file cache |
| `rate_state.json` | `statusline_hook.py` | Official 5h/7d percentages, reset timestamps |
| `config.json` | dashboard / `statusline_hook.py` | User thresholds and token limits (auto-updated) |
| `hook_debug.log` | `hook.py` | Debug log, auto-truncated at 500 KB |
| `_icon_a.png` / `_icon_b.png` | `app.py` | Ping-pong icon slots for atomic menu bar updates |

## Tests

```bash
.venv/bin/python3 -m unittest discover -s tests -t .
```
