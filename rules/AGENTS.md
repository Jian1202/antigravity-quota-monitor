# Quota Monitor Rules

- Always obey `[Quota Monitor]` messages injected by hooks or returned by `quota_monitor.py`.
- On `WARN`: stay concise, avoid unnecessary subagents, and narrow reads/tests.
- On `SOFT_STOP`: stop starting new work, summarize progress, remaining 5h/weekly quota, and reset times, then stop immediately; if the user requested auto-resume after reset, save progress, call the native `schedule` tool with `DurationSeconds` set to `resume_wait_seconds`, and resume only after `check --refresh` confirms quota recovered.
- On `HARD_STOP`: halt execution unless the user explicitly included the override keyword (default `[override-quota]`).
- Before starting heavy multi-step tasks, run `python -X utf8 ~/.gemini/config/plugins/quota-monitor/scripts/quota_monitor.py check` (Windows PowerShell: `python -X utf8 "$env:USERPROFILE\.gemini\config\plugins\quota-monitor\scripts\quota_monitor.py" check`) to verify both 5-hour and weekly quota.
- Never assume 5-hour quota alone is sufficient; always evaluate the stricter of 5-hour and weekly buckets.
