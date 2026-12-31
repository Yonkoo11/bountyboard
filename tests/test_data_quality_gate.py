import unittest
from datetime import datetime, timedelta, timezone

from scripts.data_quality_gate import decide, evaluate, findings


class DataQualityGateTests(unittest.TestCase):
    def healthy_manifest(self):
        return {
            "source_counts": {
                "ethglobal": 20,
                "devpost": 50,
                "devfolio": 5,
                "hacklist": 30,
                "dorahacks": 10,
                "gitcoin": 0,
                "solana": 8,
                "twitter": 0,
                "exa": 0,
            }
        }

    def test_healthy_core_sources_pass_with_optional_warnings(self):
        failures, warnings = evaluate(self.healthy_manifest(), {})
        self.assertEqual(failures, [])
        self.assertIn("optional source exa returned zero results", warnings)

    def test_zero_optional_source_warns_without_blocking(self):
        manifest = self.healthy_manifest()
        manifest["source_counts"]["solana"] = 0
        failures, warnings = evaluate(manifest, {})
        self.assertEqual(failures, [])
        self.assertIn("optional source solana returned zero results", warnings)

    def test_zero_devfolio_blocks_green_run(self):
        manifest = self.healthy_manifest()
        manifest["source_counts"]["devfolio"] = 0
        failures, _ = evaluate(manifest, {})
        self.assertIn("expected source devfolio returned zero results", failures)

    def test_zero_hacklist_crosscheck_blocks_green_run(self):
        manifest = self.healthy_manifest()
        manifest["source_counts"]["hacklist"] = 0
        failures, _ = evaluate(manifest, {})
        self.assertIn("expected source hacklist returned zero results", failures)

    def test_historical_source_collapse_blocks_green_run(self):
        manifest = self.healthy_manifest()
        manifest["source_counts"]["devpost"] = 2
        health = {"devpost": {"history": [50, 52, 48, 2]}}
        failures, _ = evaluate(manifest, health)
        self.assertTrue(any("devpost collapsed" in failure for failure in failures))

    def test_missing_source_is_not_silently_ignored(self):
        manifest = self.healthy_manifest()
        del manifest["source_counts"]["ethglobal"]
        failures, _ = evaluate(manifest, {})
        self.assertTrue(any("did not report" in failure for failure in failures))

    def test_partial_source_error_blocks_green_run(self):
        manifest = self.healthy_manifest()
        manifest["source_errors"] = ["devpost: 1 request failure(s)"]
        failures, _ = evaluate(manifest, {})
        self.assertIn("source error: devpost: 1 request failure(s)", failures)

    def test_retired_source_error_is_a_warning_for_old_manifests(self):
        manifest = self.healthy_manifest()
        manifest["source_errors"] = ["gitcoin: 4 request failure(s)"]
        failures, warnings = evaluate(manifest, {})
        self.assertEqual(failures, [])
        self.assertIn("source error: gitcoin: 4 request failure(s)", warnings)

    NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)

    def decide_with(self, hours_broken=None, **counts):
        manifest = self.healthy_manifest()
        manifest["source_counts"].update(counts)
        since = {}
        if hours_broken is not None:
            since = {source: (self.NOW - timedelta(hours=hours_broken)).isoformat() for source in counts}
        return decide(findings(manifest, {}), since, self.NOW)

    def test_healthy_scan_is_ok_and_forgets_old_trouble(self):
        self.assertEqual(self.decide_with(hours_broken=90, solana=0), ("ok", {}))

    def test_one_source_down_is_watched_first_and_alerts_after_a_day(self):
        self.assertEqual(self.decide_with(hacklist=0), ("watching", {"hacklist": self.NOW.isoformat()}))
        self.assertEqual(self.decide_with(hours_broken=23, hacklist=0)[0], "watching")
        self.assertEqual(self.decide_with(hours_broken=24, hacklist=0)[0], "alert")

    def test_both_core_sources_down_alerts_at_once(self):
        self.assertEqual(self.decide_with(ethglobal=0, devpost=0)[0], "alert")

    def test_nearly_empty_scan_alerts_at_once(self):
        found = findings({"source_counts": {"ethglobal": 1, "devpost": 1, "devfolio": 1, "hacklist": 1}}, {})
        self.assertEqual(decide(found, {}, self.NOW)[0], "alert")


if __name__ == "__main__":
    unittest.main()
