# Claude Token Tracker

A macOS menu bar app that tracks your Claude Code token usage in real time — with a live activity ring icon, colour-coded warnings, a web dashboard, and optional **multi-device sync** so you can see usage across all your machines in one place.

![Safe](https://img.shields.io/badge/status-safe-3fb950) ![Warning](https://img.shields.io/badge/status-warning-d29922) ![Danger](https://img.shields.io/badge/status-danger-f85149)

![Ring states](ring_preview.png)

![Dashboard screenshot](screenshot.png)

---

## Quick start

```bash
git clone https://github.com/neharathig/claude-token-tracker.git
cd claude-token-tracker
python3 -m venv .venv && .venv/bin/pip install rumps Pillow
bash install.sh
```

That's it — the menu bar app launches automatically and starts tracking. Open **http://localhost:8765** to see the dashboard.

> First time? Run `/usage` in a Claude Code session to find your token limits, then paste them into the dashboard's Window Limits section.

See [Installation](#installation) for the full setup including the statusLine hook (needed for live % from Anthropic).

---

## Why I built this

I kept hitting Claude Code rate limits mid-session with no warning — Claude would just stop responding. There's no native way to see your token usage in real time. So I built this: a lightweight menu bar app that hooks into Claude Code's own status feed, shows a live activity ring, and alerts you before you hit the wall.

---

## What it does

- **Menu bar ring icon** — fills as you consume your 5-hour token budget. White when safe, warm yellow at your warning threshold, red when over your stop threshold.
- **Live percentages** — reads official rate-limit data directly from Claude Code's status feed on every prompt, so the number is always current.
- **Web dashboard** at `http://localhost:8765` — shows all four windows (5h, 24h, 7d, 30d) with used / limit counts, a reset countdown for the 5-hour window, and the day number within your 7-day billing cycle.
- **7-day graphs** — two side-by-side charts: a daily usage curve showing how heavy each individual day was, and a cumulative burn curve that climbs toward the 7-day limit so you can see your burn pace at a glance. Hover either chart for per-day details.
- **Auto-calibrating limits** — the 7-day, 24-hour, and 30-day limits are back-calculated from Anthropic's official percentage and your actual token counts, so they stay accurate without manual configuration.
- **Threshold alerts** — macOS notifications + sound when you cross your warning or stop thresholds.
- **Multi-device sync** *(optional)* — aggregate token usage from multiple machines into one dashboard using GitHub Gists as a lightweight sync layer.

---

## Requirements

- macOS (menu bar app — does not run on Linux or Windows)
- Python 3.9+ (3.15 recommended)
- [Claude Code](https://claude.ai/code) CLI installed and authenticated

---

## Installation

### 1. Clone the repo

```bash
git clone https://github.com/neharathig/claude-token-tracker.git
cd claude-token-tracker
```

### 2. Create a virtual environment and install dependencies

```bash
python3 -m venv .venv
.venv/bin/pip install rumps Pillow
```

### 3. Run the installer

```bash
bash install.sh
```

The installer:
- Registers the **Stop hook** in `~/.claude/settings.json` so `hook.py` fires after every Claude response
- Creates and loads a **LaunchAgent** (`~/Library/LaunchAgents/com.saurav.claudetracker.plist`) so the menu bar app starts automatically on login

### 4. Register the status line hook

Add this to `~/.claude/settings.json` under the `statusLine` key:

```json
"statusLine": {
  "type": "command",
  "command": "/path/to/claude-token-tracker/.venv/bin/python3 /path/to/claude-token-tracker/statusline_hook.py",
  "padding": 1
}
```

Replace `/path/to/claude-token-tracker` with the absolute path to this folder.

Also create `~/.claude/statusline.sh`:

```bash
#!/bin/bash
exec /path/to/claude-token-tracker/.venv/bin/python3 \
     /path/to/claude-token-tracker/statusline_hook.py
```

```bash
chmod +x ~/.claude/statusline.sh
```

---

## How it works

Three independent components, each owning a separate file:

```
Claude Code prompt
       │
       ├─► statusline_hook.py  ──► rate_state.json   (official %, reset times — every prompt)
       │
       └─► hook.py             ──► state.json        (token counts from JSONL scan — on Stop)

app.py  ──► merges both files ──► menu bar + dashboard
```

| File | Trigger | Writes | Contains |
|------|---------|--------|----------|
| `statusline_hook.py` | Every prompt (statusLine) | `rate_state.json` | Official 5h %, 7d %, reset timestamps, computed limits |
| `hook.py` | Every Stop event | `state.json`, `state_<hostname>.json` | Rolling token counts for all 4 windows, per-day buckets for 7-day graphs, file parse cache |
| `app.py` | Runs continuously | — | Menu bar icon, web dashboard on port 8765 |

In multi-device mode, `hook.py` additionally pushes `state_<hostname>.json` to a private GitHub Gist and registers the device in a shared registry Gist. `app.py` fetches all remote Gists in the background and merges them into the dashboard graphs.

---

## Dashboard

Open **http://localhost:8765** or click **⚡ Open Dashboard** in the menu bar.

| Section | What it shows |
|---------|--------------|
| Primary card | 5-hour usage %, token count, reset countdown, status badge |
| All Windows | 5h · 24h · 7d · 30d bars with used / limit and sub-labels (reset time, day number) |
| Daily Usage graph | Smooth area curve — each day's token count for the past 7 days; hover for per-day breakdown |
| 7-Day Burn graph | Cumulative line curve climbing toward the 7-day limit; y-axis shows 0–100% of budget; hover for running total |
| Thresholds | Sliders to set your warning and stop percentages |
| Window Limits | Auto-populated from Anthropic's data; override manually if needed |

---

## Configuration (`config.json`)

| Key | Default | Description |
|-----|---------|-------------|
| `warn_at` | `50` | warning threshold — icon turns warm yellow and a notification fires |
| `stop_at` | `60` | stop threshold — icon turns red and a second notification fires |
| `limit_h5` | auto-calibrated | Your 5-hour token limit — set this once from `/usage` in Claude Code |
| `limit_h24` | auto-computed | Derived as `limit_d7 ÷ 7` |
| `limit_d7` | auto-computed | Back-calculated from official 7d % × actual token count |
| `limit_d30` | auto-computed | Derived as `limit_d7 × 30/7` |
| `multi_user` | `false` | Enable multi-device sync via GitHub Gists |
| `github_pat` | `""` | GitHub Personal Access Token (needs `gist` scope) |
| `devices` | `{}` | Map of `hostname → display label` for each device |
| `gists` | `{}` | Auto-populated: `hostname → gist_id` for each device's state |
| `registry_gist_id` | `""` | Auto-populated: shared registry Gist ID |

> **Note:** `limit_h5` is intentionally not auto-computed. The 5-hour billing window resets at a fixed time, while `hook.py` uses a rolling window — dividing them produces an inflated value. Set `limit_h5` once from `/usage` in Claude Code and it stays correct.

---

## Multi-device sync

The app supports aggregating token usage across multiple machines into a single dashboard. When enabled, the 7-day graphs show stacked bars per device so you can see which machine consumed what.

### How it works

Each device pushes its own `state.json` to a **private GitHub Gist** after every Claude Stop event. A shared **registry Gist** maps hostnames to their individual Gist IDs. The dashboard on any device fetches all other devices' Gists in the background (every 5 minutes) and merges them into the graph.

```
Device A (Work Mac)       Device B (Home Mac)
    │                           │
    └── hook.py ─► Gist A       └── hook.py ─► Gist B
                     │                           │
                     └──── Registry Gist ────────┘
                                  │
                          app.py on any device
                          fetches all Gists ──► merged dashboard
```

### Setup (single device — default)

No setup needed. The app runs in single-device mode by default (`multi_user: false`). The 7-day graphs show only your local machine's usage.

### Setup (multi-device)

**Step 1 — Create a GitHub Personal Access Token**

Go to [GitHub → Settings → Developer settings → Personal access tokens](https://github.com/settings/tokens) and create a token with the **`gist`** scope. Copy it.

**Step 2 — Enable multi-device sync in the dashboard**

Open the dashboard at `http://localhost:8765`, scroll to **Multi-Device Sync**, toggle it on, and paste your PAT. Click **Save**.

**Step 3 — Set a device label (optional)**

The app uses your machine's hostname by default. To give it a friendlier name (e.g. "Work Mac"), add an entry in `config.json`:

```json
"devices": {
  "Sauravs-MacBook-Pro.local": "Work Mac"
}
```

**Step 4 — Repeat on each device**

Install the app on every machine you want to track. Each device needs the same `github_pat` in `config.json` (or entered via the dashboard). The first time `hook.py` fires on a new device, it creates its Gist and registers itself in the shared registry automatically. No manual Gist setup needed.

**Step 5 — View combined usage**

Once all devices are registered, the dashboard on any machine shows stacked usage by device in the 7-day graphs. Data refreshes every 5 minutes in the background.

> **Privacy:** Gists are created as **secret** (not public, not searchable), but anyone with the URL can read them. Do not share your PAT or registry Gist URL with untrusted parties.

> **Rate limits:** The sync uses the GitHub Gists API, which has a generous rate limit (5,000 requests/hour per PAT) and is well within the 5-minute polling interval even with many devices.

---

## Finding your limits

Run `/usage` inside a Claude Code session when you are at a known usage level. The output shows your current 5-hour and 7-day percentages and token counts, from which you can calculate the limits and enter them in the dashboard settings.

---

## File structure

```
claude-token-tracker/
├── app.py               # Menu bar app + web dashboard (runs continuously)
├── hook.py              # Stop hook — scans JSONL files, writes state.json
├── statusline_hook.py   # statusLine hook — reads official %, writes rate_state.json
├── install.sh           # One-time setup script
├── config.json          # User settings (auto-updated with computed limits)
├── state.json           # Token window counts + file parse cache (written by hook.py)
├── rate_state.json      # Official rate-limit data (written by statusline_hook.py)
├── hook_captures/       # Raw hook JSON captures for debugging
│   ├── post_tool.jsonl
│   └── stop.jsonl
├── hook_debug.log       # hook.py debug log (auto-truncated at 500 KB)
├── _icon_a.png          # Ping-pong icon slots for atomic menu bar updates
└── _icon_b.png
```

In multi-device mode, `hook.py` also creates a device-specific state file:

```
state_<hostname>.json    # Per-device state file pushed to GitHub Gist
```

---

## Troubleshooting

**Ring icon not showing (plain text bar instead)**
```bash
.venv/bin/python3 -c "from PIL import Image; print('OK')"
# If it fails:
.venv/bin/pip install Pillow
```
Then restart: `launchctl unload ~/Library/LaunchAgents/com.saurav.claudetracker.plist && launchctl load ~/Library/LaunchAgents/com.saurav.claudetracker.plist`

**Percentage not updating**
Check that `statusline.sh` points to the correct path and is executable:
```bash
cat ~/.claude/statusline.sh
bash ~/.claude/statusline.sh < /dev/null
```

**Dashboard shows stale data**
`hook.py` only runs on Claude Stop events. The percentage updates on every prompt via `statusline_hook.py`. Token counts in the All Windows card update when Claude finishes a response.

**App not starting on login**
```bash
launchctl list | grep claudetracker
launchctl load ~/Library/LaunchAgents/com.saurav.claudetracker.plist
```

---

## Security note

`app.py` binds an HTTP server to `localhost:8765` with no authentication. Any process running on your machine — including JavaScript in an open browser tab — can call endpoints like `/api/quit` or `/api/reset`. This is acceptable for a local personal tool but worth being aware of. Do not expose port 8765 beyond localhost.

---

## Design decisions

A few non-obvious choices worth calling out:

**Ping-pong icon slots (`_icon_a.png` / `_icon_b.png`)**
macOS caches menu bar icons by file path, not by content. Writing a new PNG to the same path doesn't always trigger a redraw. Alternating between two slots forces a path change on every update, so the icon always reflects current state without needing to restart the app.

**`limit_h5` is not auto-computed**
Every other limit is back-calculated from Anthropic's official percentage and your actual token counts. `limit_h5` is intentionally excluded: Claude Code's JSONL files use a rolling 5-hour window, while Anthropic's billing uses a fixed reset time. Dividing them produces an inflated, wrong value. You set `limit_h5` once from `/usage` and it stays correct.

**Two separate state files, no locks**
`state.json` (token counts from JSONL) and `rate_state.json` (official % from Anthropic) are written by two different hooks on different triggers. Keeping them separate means no file locking, no race conditions, and `app.py` can merge them on read with a simple dict merge.

**`official_pct > 0` fallback**
At the start of a fresh 5-hour window, Anthropic reports 0.0%. If taken at face value, the UI would show 0% even when JSONL counts show real usage. The app treats `official_pct == 0` as "not yet available" and falls back to the calculated percentage — avoiding a misleading blank display.

**Stale `official_pct` at session start**
`rate_state.json` persists across sessions. If the 5-hour window has reset since the last session (i.e., `now > resets_at`), the saved `official_pct` is from the old window and would show an incorrectly high number. The app discards it and falls back to the JSONL token count until the first hook fires with fresh data.

**GitHub Gists as a sync layer (multi-device)**
The multi-device sync deliberately avoids a central server or database. Each device owns its own private Gist and writes to it independently. A shared "registry" Gist maps hostnames to their Gist IDs, so any device can discover all others without hardcoding IDs. This means no server costs, no auth infrastructure, and no single point of failure — the sync degrades gracefully if a device is offline or a Gist is unreachable. The trade-off is a 5-minute polling interval rather than real-time push; for token usage this is more than precise enough.

---

## License

MIT

---

## Feedback & contributions

This is a personal tool that grew into something shareable. If you use it, hit a bug, or have an idea — open an issue or reach out directly. Especially interested in:

- Support for other platforms (Linux, Windows)
- Ideas for additional windows or alert types
- Anything that felt confusing to set up

PRs welcome.

---

## Built by

**[Neha Rathi](https://github.com/neharathig)** — Senior Software Engineer
&nbsp;·&nbsp; [GitHub](https://github.com/neharathig) &nbsp;·&nbsp; [LinkedIn](https://www.linkedin.com/in/neharathig/)
