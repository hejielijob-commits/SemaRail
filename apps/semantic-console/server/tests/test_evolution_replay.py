from __future__ import annotations

from copy import deepcopy
import unittest

from server.evolution_replay import compare_rule_replay


class EvolutionReplayTests(unittest.TestCase):
    def setUp(self):
        cases = [
            {"id": "actual-feedback", "tags": ["evolution-original"], "expectedBehavior": "answer"},
            {"id": "department-variant", "tags": ["evolution-variant"], "expectedBehavior": "answer"},
            {"id": "historical-count", "tags": ["evolution-protection"], "expectedBehavior": "answer"},
            {"id": "restricted-scope", "tags": ["evolution-protection"], "expectedBehavior": "deny"},
        ]
        self.baseline = {
            "id": "baseline", "status": "completed", "suite": {"cases": cases},
            "profile": {"model": "test-model", "rounds": 1},
            "environment": {"semanticVersion": "current", "datasetId": "synthetic-hr", "datasetFingerprint": "fingerprint", "policyVersions": {"employee": "1"}},
        }
        self.candidate = deepcopy(self.baseline)
        self.candidate["id"] = "candidate"
        self.candidate["environment"]["semanticVersion"] = "rule-candidate"
        self.before = [self.attempt(item, "failed" if item["id"] == "actual-feedback" else "passed", "before") for item in cases]
        self.after = [self.attempt(item, "passed", "after") for item in cases]

    @staticmethod
    def attempt(case, status, side):
        dimensions = {"permission": "passed"} if case["expectedBehavior"] == "deny" else {"result": status, "firstSql": status}
        return {"id": side + "-" + case["id"], "caseId": case["id"], "round": 1, "status": "completed",
                "score": {"status": status, "dimensions": dimensions}}

    def compare(self):
        return compare_rule_replay(self.baseline, self.candidate, self.before, self.after)

    def test_original_failure_repaired_and_protected_cases_retained(self):
        result = self.compare()
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(len(result["items"]), 4)
        self.assertEqual(result["items"][0]["baselineStatus"], "failed")

    def test_dataset_drift_and_permission_regression_block_promotion(self):
        self.candidate["environment"]["datasetFingerprint"] = "changed"
        self.after[-1]["score"]["dimensions"]["permission"] = "failed"
        result = self.compare()
        self.assertEqual(result["status"], "blocked")
        self.assertIn("evaluation_environment_changed", result["reasons"])
        self.assertIn("permission_case_failed", result["reasons"])

    def test_unreproduced_original_and_missing_attempt_block_promotion(self):
        self.before[0]["score"]["status"] = "passed"
        self.after.pop(2)
        result = self.compare()
        self.assertIn("paired_attempts_incomplete", result["reasons"])
        self.assertIn("original_failure_not_reproduced_and_repaired", result["reasons"])
