---
name: quota-monitor
description: >-
  Monitor Antigravity's own 5-hour and weekly quota limits, inspect burn rate and
  reset countdowns, diagnose agy CLI connectivity, and configure soft-stop /
  hard-stop thresholds. Use when checking remaining quota/usage/limits,
  deciding whether to pause or stop work to save quota, or when the user asks
  in Chinese or English about 5小时限额, 周限额, 额度监控, 剩余额度, 消耗速率,
  or 自动停止阈值.
---

# Quota Monitor

Self-monitoring CLI and lifecycle hook engine backed by the official `agy` CLI (`agy usage --json`, fallback `agy -p /usage --output-format json`).

Portable script path:
- **macOS / Linux**: `~/.gemini/config/plugins/quota-monitor/scripts/quota_monitor.py`
- **Windows PowerShell**: `$env:USERPROFILE\.gemini\config\plugins\quota-monitor\scripts\quota_monitor.py`

## Commands

Run with `python -X utf8` (or `python3 -X utf8` on systems without `python`):

- **Check live/cached quota**:
  - Windows: `python -X utf8 "$env:USERPROFILE\.gemini\config\plugins\quota-monitor\scripts\quota_monitor.py" check [--refresh] [--json] [--group <substr>]`
  - macOS / Linux: `python3 -X utf8 ~/.gemini/config/plugins/quota-monitor/scripts/quota_monitor.py check [--refresh] [--json] [--group <substr>]`
  - Exit codes: `0` (`OK`), `10` (`WARN`), `20` (`SOFT_STOP`), `30` (`HARD_STOP`), `2` (`UNAVAILABLE`).
- **Inspect history & burn rate**:
  `... quota_monitor.py history [--limit 20] [--hours 24] [--json]`
- **View or update config/thresholds**:
  `... quota_monitor.py config --show`
  `... quota_monitor.py config --set 5h.warn=30 5h.soft_stop=15 5h.hard_stop=5 weekly.warn=25 weekly.soft_stop=10 weekly.hard_stop=3`
  `... quota_monitor.py config --set hardStopEnabled=false cacheTtlSeconds=60 resumeBufferSeconds=180 modelGroupFilter=Gemini`
  `... quota_monitor.py config --reset`
- **Diagnose environment & `agy` login**:
  `... quota_monitor.py doctor [--json]`

## Three-Tier Stop Rules

1. **`WARN`** (default `5h <= 25%`, `weekly <= 20%`): Reduce token overhead, skip optional subagents, keep reads/tests targeted.
2. **`SOFT_STOP`** (default `5h <= 10%`, `weekly <= 5%`): Stop launching new tasks; summarize current state, remaining quota, and reset countdown, then stop.
3. **`HARD_STOP`** (default `5h <= 3%`, `weekly <= 2%`): The `PreInvocation` hook terminates the turn unless the user's message includes `[override-quota]` or `hardStopEnabled=false`.

## Auto-Schedule Resume (on SOFT_STOP)

When the user wants unattended continuation after quota resets, let **`SOFT_STOP`** (not `HARD_STOP`) trigger the pause so the agent still has budget to save progress and set a timer:

1. Summarize/save current progress and read `resume_wait_seconds` (countdown + `resumeBufferSeconds`, default `120`s) from `check --json` or the injected `SOFT_STOP` message.
2. Call Antigravity's native `schedule(DurationSeconds=<resume_wait_seconds>, Prompt="...")` tool, then end the turn so waiting consumes zero quota.
3. On wakeup, run `check --refresh` to confirm quota has recovered before continuing the task.

> Desktop prerequisites: enable **Settings > App Settings > Keep computer awake** and **Run in background**. For multi-day weekly resets where the app/PC may restart, prefer `/automation` instead of an in-turn timer.

## Watch Out for the 5h vs. Weekly Hybrid Trap

A rolling 5-hour bucket can read `100%` while the weekly cap is at `0%–4%`. Always use the stricter bucket (highest severity, then lowest remaining percentage) as reported by `limiting_bucket`.
