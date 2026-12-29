import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))

import quota_monitor as qm  # noqa: E402


def make_payload(five_h_frac: float, weekly_frac: float, group_name: str = "Gemini Models",
                 five_h_reset: str = "2026-12-30T00:00:00Z", weekly_reset: str = "2027-01-03T00:00:00Z") -> dict:
    return {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": group_name,
                        "description": "Models within this group: Gemini Neon, Gemini Carbon, Gemini Helium, Gemini Hydrogen, Orchestrator (Neon), Orchestrator (Carbon)",
                        "buckets": [
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": five_h_frac,
                                "reset_time": five_h_reset,
                            },
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": weekly_frac,
                                "reset_time": weekly_reset,
                            },
                        ],
                    }
                ]
            },
        },
    }


def make_multi_group_payload() -> dict:
    return {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini Neon, Gemini Carbon, Gemini Helium, Gemini Hydrogen, Orchestrator (Neon), Orchestrator (Carbon)",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.58,
                                "reset_time": "2026-12-31T07:50:36Z",
                            },
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": 0.37,
                                "reset_time": "2026-12-29T19:31:35Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.0,
                                "reset_time": "2026-12-31T18:11:50Z",
                            },
                            {
                                "id": "3p-5h",
                                "window": "5h",
                                "disabled": True,
                                "remaining_fraction": 1.0,
                            },
                        ],
                    },
                ]
            },
        },
    }


class QuotaMonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.env_patch = mock.patch.dict(os.environ, {"QUOTA_MONITOR_DATA_DIR": str(self.data_dir)}, clear=False)
        self.env_patch.start()
        self.now = datetime(2026, 12, 29, 20, 0, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def write_mock(self, payload: dict) -> str:
        path = self.data_dir / "mock_usage.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def run_hook(self, event: str, hook_input: dict, mock_file: str | None = None) -> dict:
        buf = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(hook_input))), redirect_stdout(buf):
            rc = qm.handle_hook(event, mock_file=mock_file)
        self.assertEqual(rc, 0)
        raw = buf.getvalue().strip()
        self.assertTrue(raw.isascii(), "Hook JSON output must be ASCII-safe for Windows protojson")
        return json.loads(raw)

    def test_parse_payload_variants(self) -> None:
        p1 = make_payload(0.5, 0.8)
        r1 = qm.parse_usage_payload(p1, self.now)
        self.assertTrue(r1["ok"])
        self.assertEqual(len(r1["groups"][0]["buckets"]), 2)

        p2 = {
            "groups": [
                {
                    "name": "Partner",
                    "buckets": [
                        {"id": "five_hour_limit", "remainingFraction": 0.42, "resetTime": "2026-12-30T01:00:00Z"},
                        {"id": "7d_cap", "remainingPercent": 15.5, "resetTime": "2027-01-02T00:00:00Z"},
                    ],
                }
            ]
        }
        r2 = qm.parse_usage_payload(p2, self.now)
        self.assertTrue(r2["ok"])
        windows = {b["window"]: b["remaining_percent"] for b in r2["groups"][0]["buckets"]}
        self.assertEqual(windows, {"5h": 42.0, "weekly": 15.5})

        p3 = {"buckets": [{"id": "weekly", "window": "week", "remaining_fraction": 0.9}]}
        r3 = qm.parse_usage_payload(p3, self.now)
        self.assertTrue(r3["ok"])
        self.assertEqual(r3["groups"][0]["name"], "Default")

        r4 = qm.parse_usage_payload({"status": "SUCCESS", "data": {"plan": "API_KEY"}}, self.now)
        self.assertFalse(r4["ok"])

    def test_disabled_bucket_and_display(self) -> None:
        cfg = qm.load_config()
        parsed = qm.parse_usage_payload(make_multi_group_payload(), self.now)
        state_3p = qm.evaluate_quota_state(parsed, cfg, self.now, source="mock", model_name="Claude Sonnet 5.5")
        self.assertEqual(state_3p["status"], "HARD_STOP")
        self.assertEqual(state_3p["limiting_bucket"]["window"], "weekly")
        buckets_by_window = {b["window"]: b for b in state_3p["groups"][0]["buckets"]}
        self.assertTrue(buckets_by_window["5h"]["disabled"])
        self.assertEqual(buckets_by_window["5h"]["status"], "DISABLED")
        summary = qm.format_bucket_summary(state_3p)
        self.assertIn("5h=disabled", summary)
        self.assertNotIn("100.0%", summary)
        report = qm.format_human_report(state_3p)
        self.assertIn("disabled [DISABLED]", report)

    def test_auto_model_group_matching(self) -> None:
        cfg = qm.load_config()
        parsed = qm.parse_usage_payload(make_multi_group_payload(), self.now)

        s_orch = qm.evaluate_quota_state(parsed, cfg, self.now, source="mock", model_name="Orchestrator (Neon)")
        self.assertEqual(s_orch["status"], "OK")
        self.assertEqual(len(s_orch["groups"]), 1)
        self.assertEqual(s_orch["groups"][0]["name"], "Gemini Models")

        s_gemini = qm.evaluate_quota_state(parsed, cfg, self.now, source="mock", model_name="Gemini Neon (High)")
        self.assertEqual(s_gemini["status"], "OK")
        self.assertEqual(s_gemini["groups"][0]["name"], "Gemini Models")

        s_claude = qm.evaluate_quota_state(parsed, cfg, self.now, source="mock", model_name="Claude Sonnet 5.5")
        self.assertEqual(s_claude["status"], "HARD_STOP")
        self.assertEqual(s_claude["groups"][0]["name"], "Claude and GPT models")

        # Hook with Orchestrator (Neon) must NOT be blocked by Claude 0%.
        mf_multi = self.write_mock(make_multi_group_payload())
        qm.get_quota_snapshot(cfg, refresh=True, mock_file=mf_multi)
        pre_ok = self.run_hook(
            "PreInvocation",
            {"conversationId": "c-auto", "invocationNum": 0, "modelName": "Orchestrator (Neon)"},
            mock_file=mf_multi,
        )
        self.assertEqual(pre_ok, {})

        pre_block = self.run_hook(
            "PreInvocation",
            {"conversationId": "c-auto-3p", "invocationNum": 0, "modelName": "Claude Sonnet 5.5"},
            mock_file=mf_multi,
        )
        self.assertEqual(pre_block.get("terminationBehavior"), "terminate")

    def test_run_agy_command_strips_antigravity_env(self) -> None:
        fake_proc = mock.Mock(returncode=0, stdout="{}", stderr="")
        with mock.patch.dict(
            os.environ,
            {"ANTIGRAVITY_LS_ADDRESS": "localhost:9999", "AGY_TEST_FLAG": "1", "KEEP_ME": "yes"},
            clear=False,
        ), mock.patch.object(subprocess, "run", return_value=fake_proc) as mocked_run:
            rc, out, _ = qm.run_agy_command(["agy", "usage", "--json"], 15)
        self.assertEqual(rc, 0)
        self.assertEqual(out, "{}")
        kwargs = mocked_run.call_args.kwargs
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        passed_env = kwargs["env"]
        self.assertNotIn("ANTIGRAVITY_LS_ADDRESS", passed_env)
        self.assertNotIn("AGY_TEST_FLAG", passed_env)
        self.assertEqual(passed_env.get("KEEP_ME"), "yes")

    def test_hybrid_trap_weekly_limits_even_when_5h_is_full(self) -> None:
        cfg = qm.load_config()
        parsed = qm.parse_usage_payload(make_payload(1.0, 0.04), self.now)
        state = qm.evaluate_quota_state(parsed, cfg, self.now, source="mock")
        self.assertEqual(state["status"], "SOFT_STOP")
        self.assertEqual(state["limiting_bucket"]["window"], "weekly")
        self.assertEqual(state["limiting_bucket"]["remaining_percent"], 4.0)

        parsed_hard = qm.parse_usage_payload(make_payload(1.0, 0.015), self.now)
        state_hard = qm.evaluate_quota_state(parsed_hard, cfg, self.now, source="mock")
        self.assertEqual(state_hard["status"], "HARD_STOP")
        self.assertEqual(state_hard["limiting_bucket"]["window"], "weekly")

    def test_burn_rate_calculation_same_reset_window(self) -> None:
        cfg = qm.load_config()
        entries = [
            {
                "timestamp": qm.format_iso(self.now - timedelta(hours=2)),
                "buckets": {
                    "Gemini Models:gemini-5h": {
                        "group": "Gemini Models",
                        "id": "gemini-5h",
                        "window": "5h",
                        "remaining_percent": 60.0,
                        "reset_time": "2026-12-30T00:00:00Z",
                    }
                },
            },
            {
                "timestamp": qm.format_iso(self.now - timedelta(hours=3)),
                "buckets": {
                    "Gemini Models:gemini-5h": {
                        "group": "Gemini Models",
                        "id": "gemini-5h",
                        "window": "5h",
                        "remaining_percent": 10.0,
                        "reset_time": "2026-12-29T19:00:00Z",
                    }
                },
            },
        ]
        parsed = qm.parse_usage_payload(make_payload(0.40, 0.80), self.now)
        rates = qm.compute_burn_rates(parsed["groups"], cfg, self.now, entries=entries)
        info = rates["Gemini Models:gemini-5h"]
        self.assertEqual(info["burn_rate_pct_per_hour"], 10.0)
        self.assertEqual(info["eta_soft_stop_hours"], 3.0)
        self.assertEqual(info["eta_zero_hours"], 4.0)

    def test_cache_ttl_refresh_and_error_preservation(self) -> None:
        cfg = qm.load_config()
        mock_file = self.write_mock(make_payload(0.80, 0.90))
        s1 = qm.get_quota_snapshot(cfg, refresh=True, mock_file=mock_file, now=self.now)
        self.assertFalse(s1["from_cache"])
        self.assertEqual(s1["status"], "OK")

        self.write_mock(make_payload(0.05, 0.90))
        s2 = qm.get_quota_snapshot(cfg, refresh=False, mock_file=mock_file, now=self.now + timedelta(seconds=30))
        self.assertTrue(s2["from_cache"])
        self.assertEqual(s2["limiting_bucket"]["remaining_percent"], 80.0)

        # Transient failure on --refresh must not wipe good cache.
        with mock.patch.object(qm, "fetch_raw_usage", return_value=(None, "mock", "boom")):
            s_err = qm.get_quota_snapshot(cfg, refresh=True, mock_file=mock_file, now=self.now + timedelta(seconds=40))
        self.assertEqual(s_err["status"], "UNAVAILABLE")
        s_still_good = qm.get_quota_snapshot(cfg, refresh=False, mock_file=mock_file, now=self.now + timedelta(seconds=50))
        self.assertTrue(s_still_good["from_cache"])
        self.assertEqual(s_still_good["limiting_bucket"]["remaining_percent"], 80.0)

        s3 = qm.get_quota_snapshot(cfg, refresh=False, mock_file=mock_file, now=self.now + timedelta(seconds=220))
        self.assertFalse(s3["from_cache"])
        self.assertEqual(s3["status"], "SOFT_STOP")

    def test_hook_session_start_and_pre_invocation_tiers(self) -> None:
        mf_ok = self.write_mock(make_payload(0.85, 0.75))
        ss = self.run_hook("SessionStart", {"conversationId": "c-ok"}, mock_file=mf_ok)
        self.assertIn("injectSteps", ss)
        self.assertIn("OK", ss["injectSteps"][0]["systemMessage"]["systemMessage"])
        pre_ok = self.run_hook("PreInvocation", {"conversationId": "c-ok", "invocationNum": 0}, mock_file=mf_ok)
        self.assertEqual(pre_ok, {})

        mf_warn = self.write_mock(make_payload(0.20, 0.70))
        qm.get_quota_snapshot(qm.load_config(), refresh=True, mock_file=mf_warn)
        w1 = self.run_hook("PreInvocation", {"conversationId": "c-warn", "invocationNum": 0}, mock_file=mf_warn)
        self.assertIn("WARN", w1["injectSteps"][0]["systemMessage"]["systemMessage"])
        w2 = self.run_hook("PreInvocation", {"conversationId": "c-warn", "invocationNum": 1}, mock_file=mf_warn)
        self.assertEqual(w2, {})

        mf_soft = self.write_mock(make_payload(0.08, 0.50))
        qm.get_quota_snapshot(qm.load_config(), refresh=True, mock_file=mf_soft)
        sf1 = self.run_hook("PreInvocation", {"conversationId": "c-soft", "invocationNum": 0}, mock_file=mf_soft)
        self.assertIn("SOFT_STOP", sf1["injectSteps"][0]["systemMessage"]["systemMessage"])
        sf2 = self.run_hook("PreInvocation", {"conversationId": "c-soft", "invocationNum": 1}, mock_file=mf_soft)
        self.assertEqual(sf2, {})
        sf3 = self.run_hook("PreInvocation", {"conversationId": "c-soft", "invocationNum": 0}, mock_file=mf_soft)
        self.assertIn("SOFT_STOP", sf3["injectSteps"][0]["systemMessage"]["systemMessage"])

        mf_hard = self.write_mock(make_payload(0.01, 0.50))
        qm.get_quota_snapshot(qm.load_config(), refresh=True, mock_file=mf_hard)
        hs = self.run_hook("PreInvocation", {"conversationId": "c-hard", "invocationNum": 0}, mock_file=mf_hard)
        self.assertEqual(hs.get("terminationBehavior"), "terminate")
        self.assertIn("errorMessage", hs["injectSteps"][0])

        hs_ov = self.run_hook(
            "PreInvocation",
            {"conversationId": "c-hard", "invocationNum": 0, "lastUserInput": "please continue [override-quota]"},
            mock_file=mf_hard,
        )
        self.assertNotIn("terminationBehavior", hs_ov)
        self.assertIn("OVERRIDE", hs_ov["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_hook_missing_agy_fails_open(self) -> None:
        with mock.patch.object(qm, "discover_agy_bin", return_value=None):
            ss1 = self.run_hook("SessionStart", {"conversationId": "c-miss"})
            self.assertIn("UNAVAILABLE", ss1["injectSteps"][0]["systemMessage"]["systemMessage"])
            ss2 = self.run_hook("SessionStart", {"conversationId": "c-miss"})
            self.assertEqual(ss2, {})
            pre = self.run_hook("PreInvocation", {"conversationId": "c-miss", "invocationNum": 0})
            self.assertEqual(pre, {})

    def test_config_updates(self) -> None:
        rc = qm.main(["config", "--set", "5h.warn=35", "weekly.hard_stop=4", "hardStopEnabled=false", "cacheTtlSeconds=45", "resumeBufferSeconds=180"])
        self.assertEqual(rc, 0)
        cfg = qm.load_config()
        self.assertEqual(cfg["thresholds"]["5h"]["warn"], 35.0)
        self.assertEqual(cfg["thresholds"]["weekly"]["hard_stop"], 4.0)
        self.assertFalse(cfg["hardStopEnabled"])
        self.assertEqual(cfg["cacheTtlSeconds"], 45)
        self.assertEqual(cfg["resumeBufferSeconds"], 180)

    def test_resume_wait_seconds_and_soft_stop_schedule_guidance(self) -> None:
        cfg = qm.load_config()
        # Future reset_time (+4h) -> 14400 + 120 = 14520s
        parsed = qm.parse_usage_payload(make_payload(0.08, 0.50, five_h_reset="2026-12-30T00:00:00Z"), self.now)
        state = qm.evaluate_quota_state(parsed, cfg, self.now, source="mock")
        self.assertEqual(state["status"], "SOFT_STOP")
        self.assertEqual(state["limiting_bucket"]["reset_seconds"], 14400)
        self.assertEqual(state["limiting_bucket"]["resume_wait_seconds"], 14520)
        self.assertEqual(state["resume_wait_seconds"], 14520)
        self.assertIn("resume_wait=14520s", qm.format_human_report(state))

        # Past reset_time -> 0 + 120 = 120s
        parsed_past = qm.parse_usage_payload(make_payload(0.08, 0.50, five_h_reset="2026-12-29T19:00:00Z"), self.now)
        state_past = qm.evaluate_quota_state(parsed_past, cfg, self.now, source="mock")
        self.assertEqual(state_past["limiting_bucket"]["reset_seconds"], 0)
        self.assertEqual(state_past["resume_wait_seconds"], 120)

        # Disabled bucket -> None
        parsed_multi = qm.parse_usage_payload(make_multi_group_payload(), self.now)
        state_3p = qm.evaluate_quota_state(parsed_multi, cfg, self.now, source="mock", model_name="Claude Sonnet 5.5")
        b_map = {b["window"]: b for b in state_3p["groups"][0]["buckets"]}
        self.assertIsNone(b_map["5h"]["reset_seconds"])
        self.assertIsNone(b_map["5h"]["resume_wait_seconds"])

        # Missing reset_time -> None, hook degrades gracefully without DurationSeconds placeholder
        parsed_none = qm.parse_usage_payload(make_payload(0.08, 0.50, five_h_reset="", weekly_reset=""), self.now)
        state_none = qm.evaluate_quota_state(parsed_none, cfg, self.now, source="mock")
        self.assertIsNone(state_none["resume_wait_seconds"])
        mf_none = self.write_mock(make_payload(0.08, 0.50, five_h_reset="", weekly_reset=""))
        qm.get_quota_snapshot(cfg, refresh=True, mock_file=mf_none, now=self.now)
        hook_none = self.run_hook("PreInvocation", {"conversationId": "c-sched-none", "invocationNum": 0}, mock_file=mf_none)
        msg_none = hook_none["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("SOFT_STOP", msg_none)
        self.assertNotIn("DurationSeconds=", msg_none)

        # Custom buffer + future reset_time -> hook includes DurationSeconds and schedule guidance
        qm.main(["config", "--set", "resumeBufferSeconds=180"])
        future_reset = qm.format_iso(qm.utc_now() + timedelta(seconds=600))
        mf_sched = self.write_mock(make_payload(0.08, 0.50, five_h_reset=future_reset))
        qm.get_quota_snapshot(qm.load_config(), refresh=True, mock_file=mf_sched)
        hook_sched = self.run_hook("PreInvocation", {"conversationId": "c-sched", "invocationNum": 0}, mock_file=mf_sched)
        msg_sched = hook_sched["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("schedule", msg_sched)
        self.assertIn("DurationSeconds=", msg_sched)
        self.assertIn("180s", msg_sched)


if __name__ == "__main__":
    unittest.main()
