"""Unit tests for the golden multi-agent benchmark suite and regression gate."""
from __future__ import annotations

from collections import Counter
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import eval_team_golden as golden


EXPECTED_CATEGORY_COUNTS = {
    "fast_track": 2,
    "parallel_cow_write": 2,
    "parallel_cow_conflict": 1,
    "dag_streaming": 2,
    "escalation_handoff": 2,
    "context_isolation": 2,
    "safe_recovery": 2,
    "quality_gate": 2,
}


class GoldenEvalFixtureTests(unittest.TestCase):
    def test_fixture_schema_and_category_distribution(self):
        tasks = golden.load_golden_tasks()
        self.assertEqual(len(tasks), 15)
        ids = [t["id"] for t in tasks]
        self.assertEqual(len(set(ids)), 15)
        self.assertEqual(Counter(t["category"] for t in tasks), Counter(EXPECTED_CATEGORY_COUNTS))
        for task in tasks:
            for field in golden.REQUIRED_TASK_FIELDS:
                self.assertIn(field, task)
            self.assertIsInstance(task["assertions"], list)
            self.assertGreater(len(task["assertions"]), 0)
            bm = task["baseline_metrics"]
            for key in ("duration_ms", "rework_count", "defect_escaped", "scarce_tokens"):
                self.assertIn(key, bm)


class GoldenEvalMockRunTests(unittest.TestCase):
    def test_mock_mode_runs_all_15_real_scenarios(self):
        report = golden.run_mock_evaluation()
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["mode"], "mock")
        summary = report["summary"]
        self.assertEqual(summary["total_tasks"], 15)
        self.assertEqual(summary["passed_tasks"], 15)
        self.assertEqual(summary["failed_tasks"], 0)
        self.assertEqual(summary["pass_rate"], 1.0)
        self.assertEqual(summary["defect_escape_rate"], 0.0)
        self.assertGreater(summary["p50_duration_ms"], 0.0)
        self.assertGreaterEqual(summary["p90_duration_ms"], summary["p50_duration_ms"])
        self.assertGreater(summary["avg_scarce_tokens"], 0.0)

        fixtures = {t["id"]: t for t in golden.load_golden_tasks()}
        for item in report["tasks"]:
            self.assertTrue(item["passed"], f"Task {item['id']} failed: {item['checks']}")
            self.assertGreater(item["duration_ms"], 0.0)
            self.assertGreater(item["scarce_tokens"], 0)
            check_names = [c["name"] for c in item["checks"]]
            for expected_assertion in fixtures[item["id"]]["assertions"]:
                self.assertIn(expected_assertion, check_names)

    def test_category_filter_selects_subset(self):
        report = golden.run_mock_evaluation(category="dag_streaming")
        self.assertEqual(report["summary"]["total_tasks"], 2)
        self.assertEqual(report["summary"]["passed_tasks"], 2)
        self.assertTrue(all(t["category"] == "dag_streaming" for t in report["tasks"]))

    def test_core_sample_selects_five_deterministic_core_scenarios(self):
        tasks = golden.load_golden_tasks(sample="core")
        self.assertEqual([t["id"] for t in tasks], list(golden.CORE_SAMPLE_TASK_IDS))
        self.assertEqual(len(tasks), 5)
        categories = {t["category"] for t in tasks}
        self.assertTrue(
            {"parallel_cow_write", "dag_streaming", "context_isolation", "quality_gate"}.issubset(categories)
        )

        report = golden.run_mock_evaluation(sample="core")
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["sample"], "core")
        self.assertEqual(report["summary"]["total_tasks"], 5)
        self.assertEqual(report["summary"]["passed_tasks"], 5)
        self.assertEqual([t["id"] for t in report["tasks"]], list(golden.CORE_SAMPLE_TASK_IDS))

        with self.assertRaises(ValueError):
            golden.load_golden_tasks(sample="invalid_subset")

    def test_invalid_category_raises_value_error(self):
        for bad_category in ("nonexistent_category", "", "   "):
            with self.subTest(category=bad_category):
                with self.assertRaises(ValueError):
                    golden.load_golden_tasks(category=bad_category)
                with self.assertRaises(ValueError):
                    golden.run_mock_evaluation(category=bad_category)

    def test_empty_task_list_fails_closed_in_mock_eval(self):
        original_loader = golden.load_golden_tasks
        golden.load_golden_tasks = lambda *args, **kwargs: []
        try:
            report = golden.run_mock_evaluation()
        finally:
            golden.load_golden_tasks = original_loader
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["summary"]["total_tasks"], 0)

    def test_live_mode_without_server_explicitly_skips(self):
        report = golden.run_live_evaluation(base_url=None)
        self.assertEqual(report["status"], "skipped_no_live_server")
        self.assertEqual(report["mode"], "live")
        self.assertIsNone(report["summary"])
        self.assertEqual(report["tasks"], [])


class GoldenRegressionGateTests(unittest.TestCase):
    def setUp(self):
        self.base = {
            "pass_rate": 1.0,
            "p50_duration_ms": 100.0,
            "p90_duration_ms": 200.0,
            "avg_scarce_tokens": 400.0,
            "defect_escape_rate": 0.0,
        }

    def test_within_tolerance_passes(self):
        boundary = {
            "pass_rate": 1.0,
            "p50_duration_ms": 105.0,
            "p90_duration_ms": 210.0,
            "avg_scarce_tokens": 420.0,
            "defect_escape_rate": 0.01,
        }
        gate = golden.evaluate_golden_regression(self.base, boundary)
        self.assertTrue(gate["gate_passed"])
        self.assertEqual(gate["regressions"], [])

    def test_pass_rate_drop_blocked(self):
        cand = dict(self.base, pass_rate=14 / 15)
        gate = golden.evaluate_golden_regression(self.base, cand)
        self.assertFalse(gate["gate_passed"])
        metrics = {r["metric"] for r in gate["regressions"]}
        self.assertIn("pass_rate", metrics)

    def test_duration_growth_8_percent_blocked(self):
        cand = dict(self.base, p50_duration_ms=108.0, p90_duration_ms=216.0)
        gate = golden.evaluate_golden_regression(self.base, cand)
        self.assertFalse(gate["gate_passed"])
        metrics = {r["metric"] for r in gate["regressions"]}
        self.assertIn("p50_duration_ms", metrics)
        self.assertIn("p90_duration_ms", metrics)

    def test_scarce_tokens_growth_10_percent_blocked(self):
        cand = dict(self.base, avg_scarce_tokens=440.0)
        gate = golden.evaluate_golden_regression(self.base, cand)
        self.assertFalse(gate["gate_passed"])
        metrics = {r["metric"] for r in gate["regressions"]}
        self.assertIn("avg_scarce_tokens", metrics)

    def test_defect_escape_growth_2_percent_blocked(self):
        cand = dict(self.base, defect_escape_rate=0.02)
        gate = golden.evaluate_golden_regression(self.base, cand)
        self.assertFalse(gate["gate_passed"])
        metrics = {r["metric"] for r in gate["regressions"]}
        self.assertIn("defect_escape_rate", metrics)

    def test_missing_or_invalid_metrics_fail_closed(self):
        for bad in (
            {},
            dict(self.base, pass_rate=None),
            dict(self.base, p90_duration_ms=float("nan")),
            dict(self.base, avg_scarce_tokens=True),
        ):
            gate = golden.evaluate_golden_regression(self.base, bad)
            self.assertFalse(gate["gate_passed"], f"Expected fail-closed for {bad}")


class GoldenEvalCliTests(unittest.TestCase):
    def test_cli_out_writes_valid_json_and_baseline_gate(self):
        with tempfile.TemporaryDirectory(prefix="tower-golden-cli-") as tmp:
            out_path = Path(tmp) / "report.json"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = golden.main(["--mode", "mock", "--out", str(out_path)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_path.exists())
            parsed = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["summary"]["total_tasks"], 15)
            self.assertEqual(parsed["summary"]["passed_tasks"], 15)

            # Passing a stricter baseline with impossibly tiny duration triggers gate failure (exit 1).
            strict_base = Path(tmp) / "strict_baseline.json"
            strict_base.write_text(
                json.dumps({
                    "summary": {
                        "pass_rate": 1.0,
                        "p50_duration_ms": 0.0001,
                        "p90_duration_ms": 0.0001,
                        "avg_scarce_tokens": 1.0,
                        "defect_escape_rate": 0.0,
                    }
                }),
                encoding="utf-8",
            )
            out_fail = Path(tmp) / "report_fail.json"
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = golden.main(["--mode", "mock", "--baseline", str(strict_base), "--out", str(out_fail)])
            self.assertEqual(rc2, 1)
            parsed_fail = json.loads(out_fail.read_text(encoding="utf-8"))
            self.assertFalse(parsed_fail["regression_gate"]["gate_passed"])

    def test_cli_invalid_category_returns_nonzero(self):
        with tempfile.TemporaryDirectory(prefix="tower-golden-cli-badcat-") as tmp:
            out_path = Path(tmp) / "bad_cat.json"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = golden.main(["--mode", "mock", "--category", "does_not_exist", "--out", str(out_path)])
            self.assertNotEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["status"], "failed")
            self.assertEqual(parsed["summary"]["total_tasks"], 0)
            self.assertIn("does_not_exist", parsed["error"])
            self.assertTrue(out_path.exists())

    def test_cli_save_baseline_and_regression_loop(self):
        with tempfile.TemporaryDirectory(prefix="tower-golden-save-base-") as tmp:
            baseline_path = Path(tmp) / "baselines" / "core_baseline.json"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = golden.main([
                    "--mode", "mock",
                    "--sample", "core",
                    "--save-baseline", str(baseline_path),
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(baseline_path.exists())
            saved = json.loads(baseline_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["sample"], "core")
            self.assertEqual(saved["summary"]["total_tasks"], 5)
            self.assertEqual(saved["summary"]["passed_tasks"], 5)
            # No leftover temp files from atomic write
            leftovers = [p for p in baseline_path.parent.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

            # Identical baseline vs candidate passes gate deterministically
            gate_same = golden.evaluate_golden_regression(saved, saved)
            self.assertTrue(gate_same["gate_passed"])

            # End-to-end CLI --baseline pass using generously padded durations derived from saved baseline
            padded = json.loads(json.dumps(saved))
            padded["summary"]["p50_duration_ms"] = max(10000.0, saved["summary"]["p50_duration_ms"] * 100.0)
            padded["summary"]["p90_duration_ms"] = max(10000.0, saved["summary"]["p90_duration_ms"] * 100.0)
            padded_path = Path(tmp) / "baselines" / "padded_baseline.json"
            padded_path.write_text(json.dumps(padded), encoding="utf-8")

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = golden.main([
                    "--mode", "mock",
                    "--sample", "core",
                    "--baseline", str(padded_path),
                ])
            self.assertEqual(rc2, 0)
            report2 = json.loads(buf2.getvalue())
            self.assertTrue(report2["regression_gate"]["gate_passed"])

    def test_cli_record_latest_atomic_and_opt_in_only(self):
        with tempfile.TemporaryDirectory(prefix="tower-golden-record-latest-") as tmp:
            data_dir = Path(tmp) / "user_data"
            latest_file = data_dir / "orchestration_baselines" / "golden_latest.json"

            # Without --record-latest, data_dir must remain untouched (read-only safety)
            buf_ro = io.StringIO()
            with contextlib.redirect_stdout(buf_ro):
                rc_ro = golden.main(["--mode", "mock", "--sample", "core", "--data-dir", str(data_dir)])
            self.assertEqual(rc_ro, 0)
            self.assertFalse(data_dir.exists())
            self.assertFalse(latest_file.exists())

            # With --record-latest, compact latest baseline summary is atomically written
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = golden.main([
                    "--mode", "mock",
                    "--sample", "core",
                    "--record-latest",
                    "--data-dir", str(data_dir),
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(latest_file.exists())
            leftovers = [p for p in latest_file.parent.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

            record = json.loads(latest_file.read_text(encoding="utf-8"))
            expected_keys = {
                "mode",
                "sample",
                "updated_at",
                "pass_rate",
                "passed_tasks",
                "total_tasks",
                "defect_escape_rate",
                "p50_duration_ms",
                "p90_duration_ms",
                "avg_scarce_tokens",
                "gate_passed",
            }
            self.assertEqual(set(record.keys()), expected_keys)
            self.assertEqual(record["mode"], "mock")
            self.assertEqual(record["sample"], "core")
            self.assertEqual(record["passed_tasks"], 5)
            self.assertEqual(record["total_tasks"], 5)
            self.assertEqual(record["pass_rate"], 1.0)
            self.assertEqual(record["defect_escape_rate"], 0.0)
            self.assertGreater(record["updated_at"], 0)
            self.assertGreater(record["p50_duration_ms"], 0.0)
            self.assertGreaterEqual(record["p90_duration_ms"], record["p50_duration_ms"])
            self.assertGreater(record["avg_scarce_tokens"], 0.0)
            self.assertTrue(record["gate_passed"])


if __name__ == "__main__":
    unittest.main()
