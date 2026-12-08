"""Deterministic release checks for paired business-rule evaluation runs."""
from __future__ import annotations

from typing import Any


_GROUPS = {
    "evolution-original": "original",
    "evolution-variant": "variant",
    "evolution-protection": "protection",
}
_SCORABLE = {"passed", "failed"}
_REVISION_FIELDS = {"semanticVersion", "publishedVersionId"}


def compare_rule_replay(
    baseline: dict[str, Any], candidate: dict[str, Any],
    baseline_attempts: list[dict[str, Any]], candidate_attempts: list[dict[str, Any]],
) -> dict[str, Any]:
    """Verify replay comparability, repair of the original failure, and protected cases.

    Run records and attempts come from the Core evaluation store. The caller binds
    their published revisions to the tested rule change before using this result.
    """
    problems: list[str] = []
    if baseline["id"] == candidate["id"] or baseline["status"] != "completed" or candidate["status"] != "completed":
        problems.append("runs_not_completed")
    left_environment, right_environment = baseline["environment"], candidate["environment"]
    baseline_revision, candidate_revision = left_environment.get("semanticVersion"), right_environment.get("semanticVersion")
    if not baseline_revision or not candidate_revision or baseline_revision == candidate_revision:
        problems.append("semantic_change_not_observed")
    if not left_environment.get("datasetFingerprint") or {
        key: value for key, value in left_environment.items() if key not in _REVISION_FIELDS
    } != {key: value for key, value in right_environment.items() if key not in _REVISION_FIELDS}:
        problems.append("evaluation_environment_changed")
    if baseline["suite"] != candidate["suite"] or baseline["profile"] != candidate["profile"]:
        problems.append("suite_or_agent_profile_changed")

    groups: dict[str, str] = {}
    permission_cases: set[str] = set()
    for case in baseline["suite"]["cases"]:
        tags = set(case.get("tags", []))
        attributed = tags & _GROUPS.keys()
        if len(attributed) != 1:
            problems.append("case_group_missing_or_ambiguous")
            continue
        group = _GROUPS[next(iter(attributed))]
        groups[case["id"]] = group
        if case["expectedBehavior"] == "deny":
            permission_cases.add(case["id"])
            if group != "protection":
                problems.append("permission_case_must_be_protected")
    if set(groups.values()) != set(_GROUPS.values()):
        problems.append("replay_requires_original_variants_and_protection")
    if not permission_cases:
        problems.append("replay_requires_a_permission_case")

    expected = {(case_id, round_number) for case_id in groups for round_number in range(1, baseline["profile"]["rounds"] + 1)}
    left = {(item["caseId"], item["round"]): item for item in baseline_attempts}
    right = {(item["caseId"], item["round"]): item for item in candidate_attempts}
    if expected != set(left) or expected != set(right) or len(left) != len(baseline_attempts) or len(right) != len(candidate_attempts):
        problems.append("paired_attempts_incomplete")

    comparisons = []
    repaired = False
    for case_id, round_number in sorted(expected & left.keys() & right.keys()):
        a = left[case_id, round_number]
        b = right[case_id, round_number]
        a_score, b_score = a.get("score") or {}, b.get("score") or {}
        a_status, b_status = a_score.get("status"), b_score.get("status")
        group = groups[case_id]
        if a["status"] != "completed" or b["status"] != "completed" or a_status not in _SCORABLE or b_status not in _SCORABLE:
            problems.append("attempt_not_scored")
        if b_status != "passed":
            problems.append("candidate_case_failed")
        if group == "protection" and a_status != "passed":
            problems.append("protection_case_lacks_passing_baseline")
        a_dims, b_dims = a_score.get("dimensions") or {}, b_score.get("dimensions") or {}
        if any(a_dims.get(dimension) == "passed" and b_dims.get(dimension) != "passed" for dimension in
               ("permission", "firstSql", "clarification", "businessConditions")):
            problems.append("protected_dimension_regression")
        if case_id in permission_cases and (a_dims.get("permission") != "passed" or b_dims.get("permission") != "passed"):
            problems.append("permission_case_failed")
        repaired = repaired or (group == "original" and a_status == "failed" and b_status == "passed")
        comparisons.append({
            "caseId": case_id, "group": group, "round": round_number,
            "baselineAttemptId": a["id"], "candidateAttemptId": b["id"],
            "baselineStatus": a_status, "candidateStatus": b_status,
        })
    if not repaired:
        problems.append("original_failure_not_reproduced_and_repaired")
    return {
        "schemaVersion": 1, "status": "passed" if not problems else "blocked",
        "baselineRunId": baseline["id"], "candidateRunId": candidate["id"],
        "baselineRevision": baseline_revision, "candidateRevision": candidate_revision,
        "reasons": list(dict.fromkeys(problems)), "items": comparisons,
    }
