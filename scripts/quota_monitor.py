#!/usr/bin/env python3
"""Self-monitoring quota CLI and Antigravity lifecycle hook engine."""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import shutil
import subprocess
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
MAX_HISTORY_LINES = 2000
HISTORY_MIN_INTERVAL_SECONDS = 60
ERROR_CACHE_TTL_SECONDS = 30
HOOK_STATE_RETENTION_DAYS = 7

SEVERITY_OK = 0
SEVERITY_WARN = 1
SEVERITY_SOFT_STOP = 2
SEVERITY_HARD_STOP = 3

STATUS_BY_SEVERITY = {
    SEVERITY_OK: "OK",
    SEVERITY_WARN: "WARN",
    SEVERITY_SOFT_STOP: "SOFT_STOP",
    SEVERITY_HARD_STOP: "HARD_STOP",
}

EXIT_CODE_BY_STATUS = {
    "OK": 0,
    "WARN": 10,
    "SOFT_STOP": 20,
    "HARD_STOP": 30,
    "UNAVAILABLE": 2,
}

EFFORT_SUFFIX_RE = re.compile(r"\s*\((?:none|low|medium|high|xhigh|extra|max)\)\s*$", re.IGNORECASE)
THIRD_PARTY_KEYWORDS = ("claude", "gpt", "anthropic", "openai", "opus", "sonnet", "haiku", "o1", "o3", "o4")
GEMINI_KEYWORDS = ("gemini", "neon", "carbon", "helium", "hydrogen", "orchestrator", "flash", "pro", "auto")

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "cacheTtlSeconds": 180,
    "commandTimeoutSeconds": 20,
    "resumeBufferSeconds": 120,
    "modelGroupFilter": "auto",
    "agyBin": "",
    "injectOnSessionStart": True,
    "hardStopEnabled": True,
    "overrideKeyword": "[override-quota]",
    "thresholds": {
        "5h": {"warn": 25.0, "soft_stop": 10.0, "hard_stop": 3.0},
        "weekly": {"warn": 20.0, "soft_stop": 5.0, "hard_stop": 2.0},
    },
}


def reconfigure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def get_data_dir() -> Path:
    override = os.environ.get("QUOTA_MONITOR_DATA_DIR", "").strip()
    data_dir = Path(override) if override else (PLUGIN_ROOT / "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def config_path() -> Path:
    return get_data_dir() / "config.json"


def cache_path() -> Path:
    return get_data_dir() / "cache.json"


def history_path() -> Path:
    return get_data_dir() / "history.jsonl"


def hook_state_path() -> Path:
    return get_data_dir() / "hook_state.json"


def hook_error_log_path() -> Path:
    return get_data_dir() / "hook_errors.log"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_reset_seconds(reset_time: str | None, now: datetime | None = None) -> int | None:
    dt = parse_iso(reset_time)
    if dt is None:
        return None
    ref = now or utc_now()
    return max(0, int(math.ceil((dt - ref).total_seconds())))


def format_countdown(reset_time: str | None, now: datetime | None = None) -> str:
    dt = parse_iso(reset_time)
    if dt is None:
        return "unknown"
    ref = now or utc_now()
    seconds = int((dt - ref).total_seconds())
    if seconds <= 0:
        return "resetting"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    if minutes > 0:
        return f"{minutes}m"
    return f"{seconds}s"


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def read_json_file(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json_file(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_config() -> dict[str, Any]:
    stored = read_json_file(config_path(), {})
    if not isinstance(stored, dict):
        stored = {}
    return deep_merge(DEFAULT_CONFIG, stored)


def save_config(cfg: dict[str, Any]) -> None:
    write_json_file(config_path(), cfg)


def parse_typed_value(raw: str) -> Any:
    lowered = raw.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    try:
        if "." in raw:
            return float(raw)
        return int(raw)
    except ValueError:
        return raw


def set_config_key(cfg: dict[str, Any], key: str, raw_value: str) -> tuple[bool, str]:
    value = parse_typed_value(raw_value)
    if key in ("5h.warn", "5h.soft_stop", "5h.hard_stop", "weekly.warn", "weekly.soft_stop", "weekly.hard_stop"):
        window, level = key.split(".", 1)
        try:
            num = float(value)
        except (TypeError, ValueError):
            return False, f"{key} must be a number between 0 and 100"
        if not (0.0 <= num <= 100.0):
            return False, f"{key} must be between 0 and 100"
        cfg.setdefault("thresholds", {}).setdefault(window, {})[level] = num
        return True, f"{key} = {num}"

    if key in (
        "thresholds.5h.warn",
        "thresholds.5h.soft_stop",
        "thresholds.5h.hard_stop",
        "thresholds.weekly.warn",
        "thresholds.weekly.soft_stop",
        "thresholds.weekly.hard_stop",
    ):
        _, window, level = key.split(".", 2)
        return set_config_key(cfg, f"{window}.{level}", raw_value)

    if key in ("enabled", "injectOnSessionStart", "hardStopEnabled"):
        if not isinstance(value, bool):
            return False, f"{key} must be true or false"
        cfg[key] = value
        return True, f"{key} = {value}"

    if key in ("cacheTtlSeconds", "commandTimeoutSeconds"):
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            return False, f"{key} must be a positive integer"
        cfg[key] = value
        return True, f"{key} = {value}"

    if key == "resumeBufferSeconds":
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return False, f"{key} must be a non-negative integer"
        cfg[key] = value
        return True, f"{key} = {value}"

    if key in ("modelGroupFilter", "agyBin", "overrideKeyword"):
        cfg[key] = str(raw_value)
        return True, f"{key} = {cfg[key]!r}"

    return False, f"Unknown config key: {key}"


def install_steps_for_platform() -> list[str]:
    if os.name == "nt":
        return [
            "irm https://antigravity.google/cli/install.ps1 | iex",
            "agy login",
        ]
    return [
        "curl -fsSL https://antigravity.google/cli/install.sh | bash",
        "agy login",
    ]


def discover_agy_bin(cfg: dict[str, Any]) -> str | None:
    candidates: list[str] = []
    cfg_bin = str(cfg.get("agyBin") or "").strip()
    if cfg_bin:
        candidates.append(cfg_bin)
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    which_bin = shutil.which("agy")
    if which_bin:
        candidates.append(which_bin)

    home = Path.home()
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        user_profile = os.environ.get("USERPROFILE", "")
        if local_app_data:
            candidates.append(str(Path(local_app_data) / "agy" / "bin" / "agy.exe"))
            candidates.append(str(Path(local_app_data) / "agy" / "bin" / "agy.cmd"))
        if user_profile:
            candidates.append(str(Path(user_profile) / ".local" / "bin" / "agy.exe"))
    else:
        candidates.extend(
            [
                str(home / ".local" / "bin" / "agy"),
                str(home / ".agy" / "bin" / "agy"),
                "/usr/local/bin/agy",
                "/opt/homebrew/bin/agy",
            ]
        )

    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        if Path(cand).is_file():
            return cand
    return None


def extract_json_object(text: str) -> dict[str, Any] | None:
    stripped = (text or "").strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(stripped[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def normalize_window(raw_window: Any, bucket_id: Any) -> str | None:
    for source in (raw_window, bucket_id):
        if not source or not isinstance(source, str):
            continue
        s = source.strip().lower()
        if s in ("5h", "five_hour", "5_hour", "five-hour", "5-hour", "5hr", "5_hours"):
            return "5h"
        if s in ("weekly", "7d", "week", "seven_day", "7_day", "7-day"):
            return "weekly"
    for source in (raw_window, bucket_id):
        if not source or not isinstance(source, str):
            continue
        s = source.strip().lower()
        if "5h" in s or "five_hour" in s or "5_hour" in s or "5-hour" in s or "5hr" in s:
            return "5h"
        if "week" in s or "7d" in s or "7_day" in s or "7-day" in s:
            return "weekly"
    return None


def parse_remaining_percent(bucket: dict[str, Any]) -> float | None:
    for key in ("remaining_fraction", "remainingFraction"):
        if key in bucket and bucket[key] is not None:
            try:
                val = float(bucket[key])
            except (TypeError, ValueError):
                return None
            return max(0.0, min(100.0, val * 100.0))
    for key in ("remaining_percent", "remainingPercent", "remaining_pct"):
        if key in bucket and bucket[key] is not None:
            try:
                val = float(bucket[key])
            except (TypeError, ValueError):
                return None
            return max(0.0, min(100.0, val))
    return None


def parse_usage_payload(payload: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    ref_now = now or utc_now()
    if not isinstance(payload, dict):
        return {"ok": False, "reason": "Usage payload is not a JSON object", "groups": []}

    raw_status = payload.get("status")
    if isinstance(raw_status, str) and raw_status.upper() not in ("SUCCESS", "OK", ""):
        err_msg = payload.get("error") or payload.get("message") or f"agy returned status {raw_status}"
        return {"ok": False, "reason": str(err_msg), "groups": []}

    raw_groups: Any = None
    cmd = payload.get("command")
    if isinstance(cmd, dict) and isinstance(cmd.get("data"), dict) and isinstance(cmd["data"].get("groups"), list):
        raw_groups = cmd["data"]["groups"]
    elif isinstance(payload.get("data"), dict) and isinstance(payload["data"].get("groups"), list):
        raw_groups = payload["data"]["groups"]
    elif isinstance(payload.get("groups"), list):
        raw_groups = payload["groups"]
    elif isinstance(payload.get("buckets"), list):
        raw_groups = [{"name": "Default", "buckets": payload["buckets"]}]

    if not isinstance(raw_groups, list):
        return {
            "ok": False,
            "reason": "No quota groups/buckets found (account may use API key or Workspace shared quota without 5h/weekly buckets).",
            "groups": [],
        }

    parsed_groups: list[dict[str, Any]] = []
    for grp in raw_groups:
        if not isinstance(grp, dict):
            continue
        group_name = str(grp.get("name") or grp.get("id") or "Default")
        group_desc = str(grp.get("description") or "")
        raw_buckets = grp.get("buckets")
        if not isinstance(raw_buckets, list):
            continue
        buckets: list[dict[str, Any]] = []
        for b in raw_buckets:
            if not isinstance(b, dict):
                continue
            bucket_id = str(b.get("id") or b.get("name") or "")
            window = normalize_window(b.get("window"), bucket_id)
            disabled = bool(b.get("disabled", False))
            percent = parse_remaining_percent(b)
            if window is None:
                continue
            if percent is None and not disabled:
                continue
            reset_time = b.get("reset_time") or b.get("resetTime")
            reset_str = str(reset_time) if reset_time else None
            buckets.append(
                {
                    "id": bucket_id or f"{group_name}-{window}",
                    "window": window,
                    "disabled": disabled,
                    "remaining_percent": round(percent, 2) if percent is not None else 0.0,
                    "reset_time": reset_str,
                    "reset_in": format_countdown(reset_str, ref_now) if not disabled else "disabled",
                }
            )
        if buckets:
            parsed_groups.append({"name": group_name, "description": group_desc, "buckets": buckets})

    if not parsed_groups:
        return {
            "ok": False,
            "reason": "No 5h or weekly quota buckets found (may be API key mode or Workspace shared quota).",
            "groups": [],
        }

    return {"ok": True, "reason": "", "groups": parsed_groups}


def build_clean_agy_env() -> dict[str, str]:
    """Strip inherited ANTIGRAVITY_*/AGY_* vars so child agy CLI does not hang."""
    return {k: v for k, v in os.environ.items() if not k.startswith(("ANTIGRAVITY_", "AGY_"))}


def run_agy_command(args: list[str], timeout: int) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            env=build_clean_agy_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return -1, "", f"Command timed out after {timeout}s"
    except OSError as exc:
        return -1, "", str(exc)


def fetch_raw_usage(cfg: dict[str, Any], mock_file: str | None = None) -> tuple[dict[str, Any] | None, str, str]:
    """Return (payload, source, error_reason)."""
    effective_mock = mock_file or os.environ.get("QUOTA_MONITOR_MOCK_FILE", "").strip()
    if effective_mock:
        p = Path(effective_mock)
        if not p.is_file():
            return None, "mock", f"Mock file not found: {effective_mock}"
        payload = extract_json_object(p.read_text(encoding="utf-8", errors="replace"))
        if payload is None:
            return None, "mock", f"Invalid JSON in mock file: {effective_mock}"
        return payload, "mock", ""

    agy_bin = discover_agy_bin(cfg)
    if not agy_bin:
        steps = "; then run: ".join(install_steps_for_platform())
        return None, "live", f"agy CLI not found. Install via: {steps}"

    timeout = int(cfg.get("commandTimeoutSeconds", 20))
    rc, out, err = run_agy_command([agy_bin, "usage", "--json"], timeout)
    payload = extract_json_object(out) if rc == 0 else None
    if payload is not None:
        return payload, "live", ""

    first_err = (err or out).strip() or f"exit code {rc}"
    rc2, out2, err2 = run_agy_command([agy_bin, "-p", "/usage", "--output-format", "json"], timeout)
    payload2 = extract_json_object(out2) if rc2 == 0 else None
    if payload2 is not None:
        return payload2, "live", ""

    second_err = (err2 or out2).strip() or f"exit code {rc2}"
    return None, "live", f"agy usage failed ({first_err}); fallback /usage failed ({second_err})"


def match_groups_for_model(groups: list[dict[str, Any]], model_name: str) -> list[dict[str, Any]]:
    raw = (model_name or "").strip()
    if not raw:
        return groups

    full_norm = re.sub(r"\s+", " ", raw.lower()).strip()
    base_norm = EFFORT_SUFFIX_RE.sub("", full_norm).strip()
    candidates = [full_norm]
    if base_norm and base_norm != full_norm:
        candidates.append(base_norm)

    # 1. Direct match against group description or name.
    direct = []
    for g in groups:
        haystack = f"{g.get('name', '')} {g.get('description', '')}".lower()
        if any(len(c) >= 3 and c in haystack for c in candidates):
            direct.append(g)
    if direct:
        return direct

    # 2. Family keyword fallback.
    if any(kw in full_norm for kw in THIRD_PARTY_KEYWORDS):
        matched = [
            g for g in groups
            if "claude" in f"{g.get('name', '')} {g.get('description', '')}".lower()
            or "gpt" in f"{g.get('name', '')} {g.get('description', '')}".lower()
        ]
        if matched:
            return matched
    if any(kw in full_norm for kw in GEMINI_KEYWORDS):
        matched = [
            g for g in groups
            if "gemini" in f"{g.get('name', '')} {g.get('description', '')}".lower()
        ]
        if matched:
            return matched

    # 3. Fallback to all groups.
    return groups


def filter_groups(
    groups: list[dict[str, Any]],
    cfg: dict[str, Any],
    group_filter: str | None = None,
    model_name: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Return (matched_groups, filter_description)."""
    cli_filter = (group_filter or "").strip()
    if cli_filter:
        if cli_filter.lower() == "all":
            return groups, "all"
        lowered = cli_filter.lower()
        matched = [
            g for g in groups
            if lowered in f"{g.get('name', '')} {g.get('description', '')}".lower()
        ]
        return matched, cli_filter

    cfg_filter = str(cfg.get("modelGroupFilter") or "").strip()
    cfg_lower = cfg_filter.lower()
    if cfg_lower == "all":
        return groups, "all"

    if cfg_lower in ("", "auto"):
        if model_name and model_name.strip():
            return match_groups_for_model(groups, model_name), f"auto:{model_name.strip()}"
        return groups, "all"

    matched = [
        g for g in groups
        if cfg_lower in f"{g.get('name', '')} {g.get('description', '')}".lower()
    ]
    return matched, cfg_filter


def evaluate_bucket_severity(window: str, remaining_percent: float, cfg: dict[str, Any]) -> int:
    thresholds = cfg.get("thresholds", {}).get(window, {})
    hard_stop = float(thresholds.get("hard_stop", 0.0))
    soft_stop = float(thresholds.get("soft_stop", 0.0))
    warn = float(thresholds.get("warn", 0.0))
    if remaining_percent <= hard_stop:
        return SEVERITY_HARD_STOP
    if remaining_percent <= soft_stop:
        return SEVERITY_SOFT_STOP
    if remaining_percent <= warn:
        return SEVERITY_WARN
    return SEVERITY_OK


def load_history_entries() -> list[dict[str, Any]]:
    path = history_path()
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    entries.append(obj)
            except json.JSONDecodeError:
                continue
    except Exception:
        return []
    return entries


def bucket_snapshot_map(groups: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    mapping: dict[str, dict[str, Any]] = {}
    for g in groups:
        for b in g.get("buckets", []):
            key = f"{g['name']}:{b['id']}"
            mapping[key] = {
                "group": g["name"],
                "id": b["id"],
                "window": b["window"],
                "disabled": bool(b.get("disabled", False)),
                "remaining_percent": b["remaining_percent"],
                "reset_time": b.get("reset_time"),
            }
    return mapping


def append_history_snapshot(groups: list[dict[str, Any]], now: datetime, source: str) -> None:
    if source == "mock":
        return
    snap_buckets = bucket_snapshot_map(groups)
    entries = load_history_entries()
    if entries:
        last = entries[-1]
        last_ts = parse_iso(last.get("timestamp"))
        elapsed = (now - last_ts).total_seconds() if last_ts else HISTORY_MIN_INTERVAL_SECONDS
        last_buckets = last.get("buckets") or {}
        changed = any(
            last_buckets.get(k, {}).get("remaining_percent") != v["remaining_percent"]
            or bool(last_buckets.get(k, {}).get("disabled", False)) != bool(v["disabled"])
            for k, v in snap_buckets.items()
        ) or (set(last_buckets.keys()) != set(snap_buckets.keys()))
        if elapsed < HISTORY_MIN_INTERVAL_SECONDS and not changed:
            return

    new_entry = {
        "timestamp": format_iso(now),
        "buckets": snap_buckets,
    }
    entries.append(new_entry)
    if len(entries) > MAX_HISTORY_LINES:
        entries = entries[-MAX_HISTORY_LINES:]
    path = history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")
    tmp.replace(path)


def compute_burn_rates(
    groups: list[dict[str, Any]],
    cfg: dict[str, Any],
    now: datetime,
    entries: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    hist = entries if entries is not None else load_history_entries()
    rates: dict[str, dict[str, Any]] = {}
    for g in groups:
        for b in g.get("buckets", []):
            key = f"{g['name']}:{b['id']}"
            if b.get("disabled"):
                rates[key] = {"burn_rate_pct_per_hour": None, "eta_soft_stop_hours": None, "eta_zero_hours": None}
                continue
            cur_pct = float(b["remaining_percent"])
            cur_reset = b.get("reset_time")
            same_window: list[tuple[datetime, float]] = []
            for entry in hist:
                ts = parse_iso(entry.get("timestamp"))
                eb = (entry.get("buckets") or {}).get(key)
                if ts is None or not isinstance(eb, dict) or eb.get("disabled"):
                    continue
                if eb.get("reset_time") != cur_reset:
                    continue
                if ts >= now:
                    continue
                same_window.append((ts, float(eb.get("remaining_percent", cur_pct))))

            if not same_window:
                rates[key] = {"burn_rate_pct_per_hour": None, "eta_soft_stop_hours": None, "eta_zero_hours": None}
                continue

            ten_min_points = [(ts, pct) for ts, pct in same_window if (now - ts).total_seconds() >= 600]
            base_ts, base_pct = ten_min_points[0] if ten_min_points else same_window[0]
            hours = (now - base_ts).total_seconds() / 3600.0
            if hours <= 0:
                rates[key] = {"burn_rate_pct_per_hour": None, "eta_soft_stop_hours": None, "eta_zero_hours": None}
                continue

            consumed = base_pct - cur_pct
            rate = consumed / hours if consumed > 0 else 0.0
            soft_stop = float(cfg.get("thresholds", {}).get(b["window"], {}).get("soft_stop", 0.0))
            eta_soft: float | None = None
            eta_zero: float | None = None
            if rate > 0:
                if cur_pct > soft_stop:
                    eta_soft = round((cur_pct - soft_stop) / rate, 2)
                else:
                    eta_soft = 0.0
                eta_zero = round(max(0.0, cur_pct) / rate, 2)
            rates[key] = {
                "burn_rate_pct_per_hour": round(rate, 2),
                "eta_soft_stop_hours": eta_soft,
                "eta_zero_hours": eta_zero,
            }
    return rates


def evaluate_quota_state(
    parsed: dict[str, Any],
    cfg: dict[str, Any],
    now: datetime,
    source: str,
    group_filter: str | None = None,
    model_name: str | None = None,
    fetched_at: datetime | None = None,
    from_cache: bool = False,
) -> dict[str, Any]:
    ts = fetched_at or now
    if not parsed.get("ok"):
        return {
            "status": "UNAVAILABLE",
            "severity": -1,
            "reason": parsed.get("reason", "Quota unavailable"),
            "source": source,
            "from_cache": from_cache,
            "fetched_at": format_iso(ts),
            "filter": "",
            "groups": [],
            "limiting_bucket": None,
            "resume_wait_seconds": None,
        }

    buf = int(cfg.get("resumeBufferSeconds", 120))
    groups = copy.deepcopy(parsed["groups"])
    for g in groups:
        for b in g["buckets"]:
            if b.get("disabled"):
                b["reset_in"] = "disabled"
                b["reset_seconds"] = None
                b["resume_wait_seconds"] = None
            else:
                b["reset_in"] = format_countdown(b.get("reset_time"), now)
                rs = compute_reset_seconds(b.get("reset_time"), now)
                b["reset_seconds"] = rs
                b["resume_wait_seconds"] = (rs + buf) if rs is not None else None

    matched_groups, filter_desc = filter_groups(groups, cfg, group_filter=group_filter, model_name=model_name)
    if not matched_groups:
        return {
            "status": "UNAVAILABLE",
            "severity": -1,
            "reason": f"No model groups matched filter {filter_desc!r}",
            "source": source,
            "from_cache": from_cache,
            "fetched_at": format_iso(ts),
            "filter": filter_desc,
            "groups": groups,
            "limiting_bucket": None,
            "resume_wait_seconds": None,
        }

    burn_rates = compute_burn_rates(matched_groups, cfg, now)
    worst_severity = SEVERITY_OK
    limiting: dict[str, Any] | None = None
    limiting_sort_key: tuple[int, float] = (-1, 101.0)

    for g in matched_groups:
        for b in g["buckets"]:
            rate_key = f"{g['name']}:{b['id']}"
            b.update(burn_rates.get(rate_key, {}))
            if b.get("disabled"):
                b["status"] = "DISABLED"
                b["severity"] = -1
                continue
            sev = evaluate_bucket_severity(b["window"], b["remaining_percent"], cfg)
            b["status"] = STATUS_BY_SEVERITY[sev]
            b["severity"] = sev
            if sev > worst_severity:
                worst_severity = sev
            sort_key = (sev, -float(b["remaining_percent"]))
            if sort_key > limiting_sort_key:
                limiting_sort_key = sort_key
                limiting = {
                    "group": g["name"],
                    "id": b["id"],
                    "window": b["window"],
                    "remaining_percent": b["remaining_percent"],
                    "reset_time": b.get("reset_time"),
                    "reset_in": b.get("reset_in"),
                    "reset_seconds": b.get("reset_seconds"),
                    "resume_wait_seconds": b.get("resume_wait_seconds"),
                    "status": b["status"],
                    "severity": sev,
                    "burn_rate_pct_per_hour": b.get("burn_rate_pct_per_hour"),
                    "eta_soft_stop_hours": b.get("eta_soft_stop_hours"),
                    "eta_zero_hours": b.get("eta_zero_hours"),
                }

    return {
        "status": STATUS_BY_SEVERITY[worst_severity],
        "severity": worst_severity,
        "reason": "",
        "source": source,
        "from_cache": from_cache,
        "fetched_at": format_iso(ts),
        "filter": filter_desc,
        "groups": matched_groups,
        "limiting_bucket": limiting,
        "resume_wait_seconds": limiting.get("resume_wait_seconds") if limiting else None,
    }


def get_quota_snapshot(
    cfg: dict[str, Any],
    refresh: bool = False,
    group_filter: str | None = None,
    model_name: str | None = None,
    mock_file: str | None = None,
    now: datetime | None = None,
    allow_live_fetch: bool = True,
) -> dict[str, Any]:
    ref_now = now or utc_now()
    ttl = int(cfg.get("cacheTtlSeconds", 180))
    effective_mock = mock_file or os.environ.get("QUOTA_MONITOR_MOCK_FILE", "").strip()
    mode = "mock" if effective_mock else "live"

    cached = read_json_file(cache_path())
    has_good_cache = isinstance(cached, dict) and cached.get("mode") == mode and isinstance(cached.get("parsed"), dict) and bool(cached["parsed"].get("ok"))

    if not refresh and isinstance(cached, dict) and cached.get("mode") == mode:
        fetched_at = parse_iso(cached.get("fetched_at"))
        parsed_cached = cached.get("parsed")
        is_error_cache = bool(cached.get("is_error")) or not (isinstance(parsed_cached, dict) and parsed_cached.get("ok"))
        effective_ttl = min(ttl, ERROR_CACHE_TTL_SECONDS) if is_error_cache else ttl
        age = (ref_now - fetched_at).total_seconds() if fetched_at else effective_ttl + 1
        if age < effective_ttl or not allow_live_fetch:
            if isinstance(parsed_cached, dict):
                return evaluate_quota_state(
                    parsed_cached,
                    cfg,
                    ref_now,
                    source=mode,
                    group_filter=group_filter,
                    model_name=model_name,
                    fetched_at=fetched_at or ref_now,
                    from_cache=True,
                )

    raw, source, err = fetch_raw_usage(cfg, mock_file=mock_file)
    if raw is None:
        parsed = {"ok": False, "reason": err, "groups": []}
        # Preserve an existing good cache on explicit --refresh failures.
        if not (refresh and has_good_cache):
            write_json_file(
                cache_path(),
                {
                    "mode": source,
                    "fetched_at": format_iso(ref_now),
                    "is_error": True,
                    "parsed": parsed,
                },
            )
    else:
        parsed = parse_usage_payload(raw, ref_now)
        is_err = not parsed.get("ok")
        if not (is_err and refresh and has_good_cache):
            write_json_file(
                cache_path(),
                {
                    "mode": source,
                    "fetched_at": format_iso(ref_now),
                    "is_error": is_err,
                    "parsed": parsed,
                },
            )
        if not is_err:
            append_history_snapshot(parsed["groups"], ref_now, source)

    return evaluate_quota_state(
        parsed,
        cfg,
        ref_now,
        source=source,
        group_filter=group_filter,
        model_name=model_name,
        fetched_at=ref_now,
        from_cache=False,
    )


def format_bucket_summary(state: dict[str, Any]) -> str:
    parts: list[str] = []
    for g in state.get("groups", []):
        bucket_strs = []
        for b in g.get("buckets", []):
            if b.get("disabled"):
                bucket_strs.append(f"{b['window']}=disabled")
            else:
                bucket_strs.append(f"{b['window']}={b['remaining_percent']:.1f}% (reset {b['reset_in']})")
        if bucket_strs:
            parts.append(f"{g['name']}: {', '.join(bucket_strs)}")
    return " | ".join(parts)


def format_human_report(state: dict[str, Any]) -> str:
    status = state.get("status", "UNAVAILABLE")
    lines = [f"[Quota Monitor] Status: {status}"]
    if state.get("from_cache"):
        lines[0] += f" (cached @ {state.get('fetched_at')})"
    if state.get("filter") and state["filter"] != "all":
        lines.append(f"Filter: {state['filter']}")
    if status == "UNAVAILABLE":
        lines.append(f"Reason: {state.get('reason', 'unknown')}")
        return "\n".join(lines)

    for g in state.get("groups", []):
        lines.append(f"Group: {g['name']}")
        for b in g.get("buckets", []):
            if b.get("disabled"):
                lines.append(f"  - {b['window']:6s}: disabled [DISABLED]")
                continue
            rate = b.get("burn_rate_pct_per_hour")
            rate_str = f", burn={rate:.2f}%/h" if rate is not None else ""
            eta = b.get("eta_zero_hours")
            eta_str = f", ETA0={eta:.1f}h" if eta is not None else ""
            lines.append(
                f"  - {b['window']:6s}: {b['remaining_percent']:6.2f}% [{b.get('status', 'OK')}] "
                f"reset in {b.get('reset_in', 'unknown')}{rate_str}{eta_str}"
            )
    lim = state.get("limiting_bucket")
    if lim:
        wait_sec = lim.get("resume_wait_seconds")
        wait_str = f", resume_wait={wait_sec}s" if wait_sec is not None else ""
        lines.append(
            f"Limiting bucket: {lim['group']} / {lim['window']} ({lim['remaining_percent']:.2f}%, {lim['status']}){wait_str}"
        )
    return "\n".join(lines)


def load_hook_state(now: datetime) -> dict[str, Any]:
    raw = read_json_file(hook_state_path(), {})
    if not isinstance(raw, dict):
        return {}
    cutoff = now - timedelta(days=HOOK_STATE_RETENTION_DAYS)
    pruned: dict[str, Any] = {}
    for cid, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        updated = parse_iso(entry.get("updatedAt"))
        if updated is None or updated >= cutoff:
            pruned[cid] = entry
    return pruned


def save_hook_state(state_map: dict[str, Any]) -> None:
    write_json_file(hook_state_path(), state_map)


def emit_hook_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def handle_hook(event: str, mock_file: str | None = None) -> int:
    try:
        raw_stdin = sys.stdin.read()
        hook_input = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(hook_input, dict):
            hook_input = {}
    except Exception:
        emit_hook_json({})
        return 0

    cfg = load_config()
    if not cfg.get("enabled", True):
        emit_hook_json({})
        return 0

    now = utc_now()
    conv_id = str(hook_input.get("conversationId") or "default")
    invocation_num = int(hook_input.get("invocationNum", 0) or 0)
    last_user_input = str(hook_input.get("lastUserInput") or "")
    model_name = str(hook_input.get("modelName") or "")

    state = get_quota_snapshot(
        cfg,
        refresh=False,
        model_name=model_name,
        mock_file=mock_file,
        now=now,
        allow_live_fetch=True,
    )
    status = state["status"]
    severity = state["severity"]

    all_hook_state = load_hook_state(now)
    conv_state = dict(all_hook_state.get(conv_id) or {})

    if status == "UNAVAILABLE":
        if event == "SessionStart" and not conv_state.get("unavailableNotified"):
            conv_state["unavailableNotified"] = True
            conv_state["updatedAt"] = format_iso(now)
            all_hook_state[conv_id] = conv_state
            save_hook_state(all_hook_state)
            doctor_cmd = f"python -X utf8 {PLUGIN_ROOT / 'scripts' / 'quota_monitor.py'} doctor"
            msg = (
                "[Quota Monitor | UNAVAILABLE] 未检测到可用的 agy CLI 额度数据，"
                f"当前已 fail-open 放行。请运行 `{doctor_cmd}` 查看安装与登录步骤。"
            )
            emit_hook_json({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]})
            return 0
        emit_hook_json({})
        return 0

    summary = format_bucket_summary(state)
    lim = state.get("limiting_bucket") or {}
    limiting_key = f"{lim.get('group', '')}:{lim.get('window', '')}:{lim.get('status', '')}"
    prev_sev = int(conv_state.get("lastSeverity", -1))

    if event == "SessionStart":
        if not cfg.get("injectOnSessionStart", True):
            emit_hook_json({})
            return 0
        guidance = ""
        if severity == SEVERITY_HARD_STOP:
            guidance = " 已触发硬停止阈值，继续执行前需用户授权。"
        elif severity == SEVERITY_SOFT_STOP:
            guidance = " 已触发软停止阈值，请不要开启新任务，先汇报进度并停止。"
        elif severity == SEVERITY_WARN:
            guidance = " 额度偏低，请精简操作并避免不必要的子智能体。"
        msg = f"[Quota Monitor | {status}] {summary}.{guidance}"
        conv_state["lastSeverity"] = severity
        conv_state["lastLimitingKey"] = limiting_key
        conv_state["sessionStartSent"] = True
        conv_state["updatedAt"] = format_iso(now)
        all_hook_state[conv_id] = conv_state
        save_hook_state(all_hook_state)
        emit_hook_json({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]})
        return 0

    if event == "PreInvocation":
        override_kw = str(cfg.get("overrideKeyword") or "[override-quota]")
        has_override = bool(override_kw and override_kw in last_user_input)

        if severity == SEVERITY_OK:
            if prev_sev > SEVERITY_OK:
                conv_state["lastSeverity"] = SEVERITY_OK
                conv_state["lastLimitingKey"] = limiting_key
                conv_state["updatedAt"] = format_iso(now)
                all_hook_state[conv_id] = conv_state
                save_hook_state(all_hook_state)
            emit_hook_json({})
            return 0

        if severity == SEVERITY_HARD_STOP and cfg.get("hardStopEnabled", True):
            if has_override:
                if invocation_num == 0:
                    conv_state["lastSeverity"] = severity
                    conv_state["lastLimitingKey"] = limiting_key
                    conv_state["updatedAt"] = format_iso(now)
                    all_hook_state[conv_id] = conv_state
                    save_hook_state(all_hook_state)
                    msg = f"[Quota Monitor | HARD_STOP OVERRIDE] {summary}. 检测到 {override_kw}，已放行本轮。"
                    emit_hook_json({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]})
                    return 0
                emit_hook_json({})
                return 0

            conv_state["lastSeverity"] = severity
            conv_state["lastLimitingKey"] = limiting_key
            conv_state["updatedAt"] = format_iso(now)
            all_hook_state[conv_id] = conv_state
            save_hook_state(all_hook_state)
            user_msg = (
                f"[Quota Monitor | HARD_STOP] 额度已达硬停止阈值，已自动终止本轮调用。\n"
                f"当前额度: {summary}\n"
                f"受限分组/窗口: {lim.get('group', '')} / {lim.get('window', '')} ({lim.get('remaining_percent', 0):.1f}%，重置倒计时 {lim.get('reset_in', 'unknown')})\n"
                f"如需放行，请在消息中加入 `{override_kw}`，或运行 `config --set modelGroupFilter=Gemini` / `config --set hardStopEnabled=false`。"
            )
            emit_hook_json(
                {
                    "injectSteps": [{"errorMessage": {"userMessage": user_msg}}],
                    "terminationBehavior": "terminate",
                }
            )
            return 0

        if severity == SEVERITY_SOFT_STOP or (severity == SEVERITY_HARD_STOP and not cfg.get("hardStopEnabled", True)):
            should_inject = (severity > prev_sev) or (invocation_num == 0)
            if should_inject:
                conv_state["lastSeverity"] = severity
                conv_state["lastLimitingKey"] = limiting_key
                conv_state["updatedAt"] = format_iso(now)
                all_hook_state[conv_id] = conv_state
                save_hook_state(all_hook_state)
                label = "SOFT_STOP" if severity == SEVERITY_SOFT_STOP else "HARD_STOP(soft)"
                wait_sec = state.get("resume_wait_seconds")
                buf = int(cfg.get("resumeBufferSeconds", 120))
                if wait_sec is not None:
                    msg = (
                        f"[Quota Monitor | {label}] {summary}. "
                        f"立即停止开启新任务，总结当前进度并向用户汇报后停止；"
                        f"若用户要求额度恢复后自动续跑，请先保存进度再调用 schedule 工具"
                        f"（DurationSeconds={wait_sec}，含 {buf}s 缓冲），"
                        f"唤醒后先执行 check --refresh 确认恢复再继续。"
                    )
                else:
                    msg = (
                        f"[Quota Monitor | {label}] {summary}. "
                        "立即停止开启新任务，总结当前进度与剩余额度并向用户汇报后停止执行。"
                    )
                emit_hook_json({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]})
                return 0
            emit_hook_json({})
            return 0

        if severity == SEVERITY_WARN:
            if prev_sev < SEVERITY_WARN or conv_state.get("lastLimitingKey") != limiting_key:
                conv_state["lastSeverity"] = severity
                conv_state["lastLimitingKey"] = limiting_key
                conv_state["updatedAt"] = format_iso(now)
                all_hook_state[conv_id] = conv_state
                save_hook_state(all_hook_state)
                msg = (
                    f"[Quota Monitor | WARN] {summary}. "
                    "请精简操作、避免不必要的子智能体或大范围读取。"
                )
                emit_hook_json({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]})
                return 0
            emit_hook_json({})
            return 0

    emit_hook_json({})
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config()
    state = get_quota_snapshot(
        cfg,
        refresh=bool(args.refresh),
        group_filter=args.group,
        model_name=args.model,
        mock_file=args.mock_file,
    )
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print(format_human_report(state))
    return EXIT_CODE_BY_STATUS.get(state["status"], 2)


def cmd_history(args: argparse.Namespace) -> int:
    now = utc_now()
    entries = load_history_entries()
    if args.hours and args.hours > 0:
        cutoff = now - timedelta(hours=args.hours)
        entries = [e for e in entries if (parse_iso(e.get("timestamp")) or now) >= cutoff]
    if args.limit and args.limit > 0:
        entries = entries[-args.limit :]

    if args.json:
        print(json.dumps({"count": len(entries), "entries": entries}, ensure_ascii=False, indent=2))
        return 0

    if not entries:
        print("No quota history snapshots recorded yet.")
        return 0
    for e in entries:
        ts = e.get("timestamp", "")
        bmap = e.get("buckets") or {}
        parts = [
            f"{v.get('group')}/{v.get('window')}={'disabled' if v.get('disabled') else str(v.get('remaining_percent')) + '%'}"
            for v in bmap.values()
        ]
        print(f"{ts}  |  {', '.join(parts)}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    if args.reset:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        save_config(cfg)
        print("Config reset to defaults.")
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return 0

    cfg = load_config()
    if args.set:
        errors: list[str] = []
        changes: list[str] = []
        for pair in args.set:
            if "=" not in pair:
                errors.append(f"Expected key=value, got: {pair}")
                continue
            k, v = pair.split("=", 1)
            ok, msg = set_config_key(cfg, k.strip(), v.strip())
            if ok:
                changes.append(msg)
            else:
                errors.append(msg)
        if errors:
            for err in errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        save_config(cfg)
        for ch in changes:
            print(f"Updated: {ch}")
        return 0

    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config()
    data_dir = get_data_dir()
    steps = install_steps_for_platform()
    shell_label = "PowerShell" if os.name == "nt" else "Shell"
    checks: dict[str, Any] = {
        "python": {
            "ok": sys.version_info >= (3, 10),
            "version": sys.version.split()[0],
            "executable": sys.executable,
        },
        "dataDir": {"path": str(data_dir), "ok": False},
        "hooksJson": {"path": str(PLUGIN_ROOT / "hooks.json"), "ok": False},
        "agyCli": {"path": None, "ok": False, "version": None},
        "liveUsage": {"ok": False, "status": "UNAVAILABLE", "reason": ""},
        "installSteps": steps,
    }

    try:
        probe = data_dir / ".doctor_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        checks["dataDir"]["ok"] = True
    except Exception as exc:
        checks["dataDir"]["error"] = str(exc)

    hooks_file = PLUGIN_ROOT / "hooks.json"
    hooks_obj = read_json_file(hooks_file)
    if isinstance(hooks_obj, dict) and "quota-monitor" in hooks_obj:
        checks["hooksJson"]["ok"] = True
    else:
        checks["hooksJson"]["error"] = "hooks.json missing or invalid"

    agy_bin = discover_agy_bin(cfg)
    if agy_bin:
        checks["agyCli"]["path"] = agy_bin
        rc, out, err = run_agy_command([agy_bin, "--version"], int(cfg.get("commandTimeoutSeconds", 20)))
        checks["agyCli"]["ok"] = rc == 0
        checks["agyCli"]["version"] = (out or err).strip()
        state = get_quota_snapshot(cfg, refresh=True, group_filter="all")
        checks["liveUsage"] = {
            "ok": state["status"] != "UNAVAILABLE",
            "status": state["status"],
            "reason": state.get("reason", ""),
        }
    else:
        checks["agyCli"]["error"] = "agy executable not found"
        checks["liveUsage"]["reason"] = "agy CLI not installed"

    if args.json:
        print(json.dumps(checks, ensure_ascii=False, indent=2))
    else:
        print(f"Python     : {'OK' if checks['python']['ok'] else 'FAIL'} ({checks['python']['version']})")
        print(f"Data dir   : {'OK' if checks['dataDir']['ok'] else 'FAIL'} ({checks['dataDir']['path']})")
        print(f"hooks.json : {'OK' if checks['hooksJson']['ok'] else 'FAIL'} ({checks['hooksJson']['path']})")
        if checks["agyCli"]["ok"]:
            print(f"agy CLI    : OK ({checks['agyCli']['path']} / {checks['agyCli']['version']})")
            print(f"Live usage : {'OK' if checks['liveUsage']['ok'] else 'FAIL'} ({checks['liveUsage']['status']}) {checks['liveUsage']['reason']}".rstrip())
        else:
            print(f"agy CLI    : MISSING ({checks['agyCli'].get('error', 'not found')})")
            print(f"Install & sign in steps ({shell_label}):")
            for step in checks["installSteps"]:
                print(f"  {step}")
    return 0 if (checks["python"]["ok"] and checks["dataDir"]["ok"] and checks["hooksJson"]["ok"] and checks["liveUsage"]["ok"]) else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="quota_monitor", description="Antigravity self-quota monitor")
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Check 5h and weekly quota status")
    p_check.add_argument("--refresh", action="store_true", help="Bypass cache and query agy live")
    p_check.add_argument("--json", action="store_true", help="Output structured JSON")
    p_check.add_argument("--group", default=None, help="Case-insensitive model group filter (or 'all')")
    p_check.add_argument("--model", default=None, help="Model name for auto group matching")
    p_check.add_argument("--mock-file", default=None, help="Read mock usage JSON from file")

    p_hist = sub.add_parser("history", help="Show local quota snapshot history")
    p_hist.add_argument("--limit", type=int, default=20, help="Max entries to display")
    p_hist.add_argument("--hours", type=float, default=24, help="Lookback window in hours (0 for all)")
    p_hist.add_argument("--json", action="store_true", help="Output JSON")

    p_cfg = sub.add_parser("config", help="Show or update configuration")
    p_cfg.add_argument("--show", action="store_true", help="Show current configuration")
    p_cfg.add_argument("--set", nargs="+", metavar="KEY=VAL", help="Set one or more config values")
    p_cfg.add_argument("--reset", action="store_true", help="Reset config to defaults")

    p_doc = sub.add_parser("doctor", help="Diagnose environment and agy CLI status")
    p_doc.add_argument("--json", action="store_true", help="Output JSON")

    p_hook = sub.add_parser("hook", help="Handle Antigravity lifecycle hook")
    p_hook.add_argument("--event", required=True, choices=["SessionStart", "PreInvocation"])
    p_hook.add_argument("--mock-file", default=None, help="Read mock usage JSON from file")

    return parser


def main(argv: list[str] | None = None) -> int:
    reconfigure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "hook":
        try:
            return handle_hook(args.event, mock_file=args.mock_file)
        except Exception:
            try:
                with hook_error_log_path().open("a", encoding="utf-8") as fh:
                    fh.write(f"\n[{format_iso(utc_now())}] {args.event}\n{traceback.format_exc()}\n")
            except Exception:
                pass
            emit_hook_json({})
            return 0

    if args.command == "check":
        return cmd_check(args)
    if args.command == "history":
        return cmd_history(args)
    if args.command == "config":
        return cmd_config(args)
    if args.command == "doctor":
        return cmd_doctor(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
