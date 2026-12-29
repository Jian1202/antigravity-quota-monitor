<p align="center">
  <img src="assets/logo.svg" width="88" height="88" alt="Quota Monitor Logo" />
</p>

<h1 align="center">antigravity-quota-monitor</h1>

<p align="center">
  Bridges the official <code>agy usage --json</code> CLI into Antigravity so the agent can monitor its own <strong>5-hour</strong> and <strong>weekly</strong> limits and enforce automatic soft/hard stops.
</p>

<p align="center">
  <a href="https://github.com/Jian1202/antigravity-quota-monitor/actions/workflows/ci.yml"><img src="https://github.com/Jian1202/antigravity-quota-monitor/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT" /></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3776AB.svg" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/dependencies-zero-22C55E.svg" alt="Zero Dependencies" />
</p>

<p align="center">
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

---

## Background

Antigravity has no built-in tool or local JSON quota file for the agent to inspect its own remaining 5-hour or weekly quota. This plugin pulls live quota data from the official `agy usage --json` CLI command, caches it locally as JSON, and feeds it back to the agent through lifecycle hooks so it can monitor usage and stop before running out.

## Features

- Pulls live 5-hour and weekly quota via `agy usage --json` (sanitized subprocess env, zero token cost) and records local JSON cache and burn-rate history (`data/cache.json`, `data/history.jsonl`).
- Auto-matches the active model's quota group, evaluates the stricter of 5-hour vs. weekly limits, and skips `disabled` buckets.
- Integrates `SessionStart` and `PreInvocation` lifecycle hooks for three-tier stop control: **WARN**, **SOFT_STOP**, and **HARD_STOP** (with `[override-quota]` single-turn bypass).
- Computes `resume_wait_seconds` (reset countdown + configurable buffer) on `SOFT_STOP` so tasks can pause and auto-resume via Antigravity's native `schedule` tool.
- Zero third-party dependencies (Python 3.10+ stdlib), cross-platform (Windows / macOS / Linux), and fails open if `agy` is unavailable.

## How It Works

```mermaid
flowchart LR
    A["agy usage --json"] --> B["Local cache & history<br/>(data/*.json, *.jsonl)"]
    B --> C["Active model group match<br/>& stricter of 5h / weekly"]
    C --> D["SessionStart / PreInvocation<br/>lifecycle hooks"]
    D --> E["OK / WARN / SOFT_STOP / HARD_STOP"]
```

| Status | Default `5h` | Default `weekly` | Exit Code | Hook Action |
| :--- | :---: | :---: | :---: | :--- |
| `OK` | `> 25%` | `> 20%` | `0` | Silent on `PreInvocation`; summary on `SessionStart` |
| `WARN` | `<= 25%` | `<= 20%` | `10` | Debounced reminder to stay concise |
| `SOFT_STOP` | `<= 10%` | `<= 5%` | `20` | Tells agent to summarize progress and stop |
| `HARD_STOP` | `<= 3%` | `<= 2%` | `30` | Terminates turn unless prompt includes `[override-quota]` |

> `SOFT_STOP` includes `resume_wait_seconds` (reset countdown + `resumeBufferSeconds`) for Antigravity's native `schedule` tool so tasks can pause and auto-resume after quota resets (enable **Keep computer awake** and **Run in background** in App Settings).

## Quick Start

### 1. Install and sign in to `agy`

**Windows PowerShell:**
```powershell
irm https://antigravity.google/cli/install.ps1 | iex
# Open a new PowerShell window, then:
agy login
```

**macOS / Linux:**
```bash
curl -fsSL https://antigravity.google/cli/install.sh | bash
agy login
```

### 2. Install the plugin

**Windows PowerShell:**
```powershell
git clone https://github.com/Jian1202/antigravity-quota-monitor.git
cd antigravity-quota-monitor
.\install.ps1
```

**macOS / Linux:**
```bash
git clone https://github.com/Jian1202/antigravity-quota-monitor.git
cd antigravity-quota-monitor
chmod +x install.sh && ./install.sh
```

The installer copies the plugin to `~/.gemini/config/plugins/quota-monitor/` (Windows: `%USERPROFILE%\.gemini\config\plugins\quota-monitor\`), preserves any existing `data/` directory, and runs `doctor`.

## Commands & Config

Replace `<script>` with `~/.gemini/config/plugins/quota-monitor/scripts/quota_monitor.py` (Windows: `$env:USERPROFILE\.gemini\config\plugins\quota-monitor\scripts\quota_monitor.py`):

```bash
python -X utf8 <script> check --refresh                                 # Live check (all groups)
python -X utf8 <script> check --model "Orchestrator (Neon)"             # Auto-match model group
python -X utf8 <script> history --limit 20 --hours 24                   # Local history & burn rate
python -X utf8 <script> doctor                                          # Diagnose env & agy CLI
python -X utf8 <script> config --show                                   # Show config
python -X utf8 <script> config --set 5h.warn=30 5h.soft_stop=15 5h.hard_stop=5 weekly.warn=25 weekly.soft_stop=10 weekly.hard_stop=3
python -X utf8 <script> config --set hardStopEnabled=false              # Downgrade HARD_STOP to soft
python -X utf8 <script> config --set resumeBufferSeconds=120            # Buffer seconds added to reset countdown
python -X utf8 scripts/quota_monitor.py check --mock-file examples/mock_usage.json  # Offline demo
```

## License

[MIT](LICENSE)
