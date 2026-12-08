"""Bind a proposed rule to real Evaluation Center runs in a separate test project."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import yaml

try:
    from .access_control import AccessControlError, BOOTSTRAP_SUBJECT_ID
    from .diagnostics import DiagnosticError
    from .evaluations import identifier
    from .evolution_replay import compare_rule_replay
    from .knowledge import RuleStore
    from .project import ProjectError
except ImportError:  # pragma: no cover - direct module loading
    from access_control import AccessControlError, BOOTSTRAP_SUBJECT_ID
    from diagnostics import DiagnosticError
    from evaluations import identifier
    from evolution_replay import compare_rule_replay
    from knowledge import RuleStore
    from project import ProjectError

_BASE = "/api/v1/evolution/test-replays"
_ROUTE = re.compile(_BASE + r"(?:/([^/]+)/(compare|restore|sync))?\Z")
_KIND = "evolution_jobs"
_PENDING = _BASE + "/pending"


def snapshot_digest(project: Any) -> str:
    """Compare semantic copies across project names without exporting file contents."""
    entries = []
    for item in project.published_files():
        path = item["path"]
        if path == "wren_project.yml":
            config = yaml.safe_load(project.read_published_file(path)["content"])
            if not isinstance(config, dict):
                raise DiagnosticError("INVALID_REPLAY", "the project configuration is invalid")
            config.pop("name", None)
            entries.append((path, _hash(config)))
        elif path == "semantic-console/rules-index.json":
            index = json.loads(project.read_published_file(path)["content"])
            for rule in index.get("rules", []):
                rule.pop("createdAt", None)
                rule.pop("updatedAt", None)
            entries.append((path, _hash(index)))
        else:
            entries.append((path, item["sha256"]))
    return _hash(entries)


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _rule_body(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n").strip()


def _error(message: str, status: int = 409) -> None:
    raise DiagnosticError("INVALID_REPLAY", message, status=status)


def _ids(body: Any, allowed: set[str]) -> dict[str, str]:
    if not isinstance(body, dict) or set(body) != allowed:
        _error("test-replay request fields are invalid", 400)
    result = {key: identifier(value) for key, value in body.items() if key != "sourceProjectId"}
    source = body.get("sourceProjectId")
    if not isinstance(source, str) or not source.strip() or len(source) > 200:
        _error("source project identifier is invalid", 400)
    return {**result, "sourceProjectId": source}


def apply_rule(project: Any, rule: dict[str, Any], job_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply a scoped rule against an unchanged baseline under the caller's project lock."""
    rules = RuleStore(project)
    target = rule.get("ruleId")
    update = {"title": rule["title"], "content": rule["content"], "expectedRevision": project.published_revision}
    if target:
        before = rules.get(target)
        if _hash(_rule_body(before["content"])) != rule["baseContentDigest"]:
            _error("the published rule differs from the proposal baseline")
    else:
        update["slug"] = "evolution-" + job_id.removeprefix("evo_")[:20]
    try:
        applied = rules.save(target, update) if target else rules.create(update)
        return applied, project.publish(label="evolution:" + job_id)
    except Exception:
        # Both callers enter with an empty draft and hold the project lock.
        project.drafts.clear()
        raise


class EvolutionTestApi:
    """An administrator operates on one explicitly enabled, separate test project."""

    def __init__(self, gateway: Any, evaluation_api: Any, regression_api: Any) -> None:
        self.gateway, self.store, self.regressions = gateway, evaluation_api.store, regression_api

    def dispatch(self, method: str, path: str, body: Any, authorization: str | None) -> tuple[int, dict[str, Any]] | None:
        match = _ROUTE.fullmatch(path)
        pending = path == _PENDING
        if not match and not pending:
            return None
        if method != "POST":
            return 405, {"code": "METHOD_NOT_ALLOWED", "message": "test replay requires POST"}
        if not self.store:
            return 503, {"code": "EVOLUTION_UNAVAILABLE", "message": "evolution storage is unavailable"}
        action = match.group(2) if match else None
        try:
            fields = {"sourceProjectId"}
            if action == "compare":
                fields.add("candidateRunId")
            elif not pending and action not in {"restore", "sync"}:
                fields |= {"jobId", "baselineRunId"}
            payload = _ids(body, fields)
            auth = self.gateway.access_control.authenticate(authorization)
            target = str(self.gateway.project.overview().get("name") or "")
            source = payload["sourceProjectId"]
            if source == target:
                _error("select a separate test project")
            policies = [] if auth.subject.id == BOOTSTRAP_SUBJECT_ID else self.gateway.access_control.policies_for_subject(auth.subject.id)
            can_write_test = self.gateway.policy_engine.authorize_scope(auth.subject, "console:admin", policies, project_id=target).allowed
            can_read_source = any(self.gateway.policy_engine.authorize_scope(
                auth.subject, action, policies, project_id=source
            ).allowed for action in ("console:admin", "evolution:replay"))
            if not can_write_test or not can_read_source:
                raise AccessControlError("FORBIDDEN", "test administration and source replay permissions are required", status=403)
            source_scope, test_scope = (auth.subject.organization_id, source), (auth.subject.organization_id, target)
            if pending:
                with self.store.transaction() as connection:
                    self._test_only(connection, test_scope)
                    jobs = self.store.items(connection, source_scope, _KIND)
                    eligible = [job for job in jobs if (job.get("proposal") or {}).get("rule") and (
                        (not job.get("replay") and (job.get("replayIntent") or {}).get("testProjectId", target) == target)
                        or (job.get("replay") and job["replay"]["testProjectId"] == target and not job["replay"].get("testRestoredAt"))
                    )]
                    eligible.sort(key=lambda job: (not bool(job.get("replay") or job.get("replayIntent")), job["createdAt"], job["id"]))
                    return 200, {"job": next(({
                        "id": job["id"], "baseAssets": job["baseAssets"], "replay": job.get("replay"),
                        "replayIntent": job.get("replayIntent"),
                    } for job in eligible), None), "testAssets": snapshot_digest(self.gateway.project)}
            if action == "compare":
                return 200, self._compare(source_scope, test_scope, identifier(match.group(1)), payload["candidateRunId"])
            if action == "restore":
                return 200, self._restore(auth, source_scope, test_scope, identifier(match.group(1)))
            if action == "sync":
                return 200, self._sync_test_baseline(auth, source_scope, test_scope, identifier(match.group(1)))
            return 201, self._stage(auth, source_scope, test_scope, payload)
        except (DiagnosticError, AccessControlError) as exc:
            return exc.status, {"code": exc.code, "message": exc.safe_message}
        except (ProjectError, yaml.YAMLError):
            return 409, {"code": "EVOLUTION_TEST_EDIT_FAILED", "message": "the candidate rule could not be staged in the test project"}

    def _test_only(self, connection: Any, scope: tuple[str, str]) -> None:
        settings = self.store.get(connection, scope, "settings", "settings")
        if not settings.get("enabled") or not settings.get("testDataOnly"):
            _error("enable evaluations on a test-data-only project")

    def _stage(self, auth: Any, source: tuple[str, str], test: tuple[str, str], payload: dict[str, str]) -> dict[str, Any]:
        project = self.gateway.project
        job_id, baseline_id = payload["jobId"], payload["baselineRunId"]
        pending = {"testProjectId": test[1], "baselineRunId": baseline_id}
        guard = self.regressions.acquire_configuration_guard(auth, test[1])
        try:
            with project._lock:
                with self.store.transaction() as connection:
                    self._test_only(connection, test)
                    job = self.store.get(connection, source, _KIND, job_id)
                    previous = job.get("replay") or job.get("replayIntent")
                    if previous and any(previous[key] != value for key, value in pending.items()):
                        _error("this proposal already has a different bound replay")
                    if job.get("replay"):
                        return job["replay"]
                    rule = (job.get("proposal") or {}).get("rule")
                    if job["status"] != "diagnosed" or not rule:
                        _error("a diagnosed business-rule proposal is required")
                    baseline = self.store.get(connection, test, "runs", baseline_id)
                    attempts = self.store.attempts(connection, test, baseline_id)
                    if not attempts or any(attempt["status"] != "completed" for attempt in attempts):
                        _error("finish the baseline evaluation before applying a candidate")
                    if not previous:
                        baseline_version = project.published_version_id
                        revision = project.published_revision
                        if not baseline_version or baseline_version.startswith("unversioned:"):
                            _error("publish the isolated baseline before replay")
                        if baseline["environment"].get("semanticVersion") != revision or project.drafts:
                            _error("the test project must match the baseline run and have an empty draft")
                        if snapshot_digest(project) != job["baseAssets"]:
                            _error("the test project must mirror the source semantic baseline")
                        previous = {**pending, "testBaselineRevision": revision, "testBaselineVersionId": baseline_version}
                        job["replayIntent"] = previous
                        self.store.put(connection, source, _KIND, job)
                if project.drafts:
                    _error("the isolated test project has a pending draft")
                head = next(iter(project.versions()), None)
                if head and head.get("label") == "evolution:" + job_id and project.published_version_id == head["id"]:
                    rule_id = rule.get("ruleId")
                    created = next((item for item in RuleStore(project).list_published()["rules"] if (
                        item["id"] == rule_id if rule_id else item["sourcePath"] == "knowledge/rules/evolution-" + job_id.removeprefix("evo_")[:20] + ".md"
                    )), None)
                    if not created or _rule_body(created["content"]) != _rule_body(rule["content"]):
                        _error("the published test candidate cannot be recovered")
                    version, asset_path = head, created["sourcePath"]
                else:
                    if (project.published_version_id != previous["testBaselineVersionId"]
                        or project.published_revision != previous["testBaselineRevision"]
                        or snapshot_digest(project) != job["baseAssets"]):
                        _error("the test project changed after the baseline evaluation")
                    applied, published = apply_rule(project, rule, job_id)
                    version, asset_path = published["version"], applied["rule"]["sourcePath"]
                replay = {
                    **previous, "schemaVersion": 1, "status": "candidate_published", "sourceProjectId": source[1],
                    "jobId": job_id, "testCandidateRevision": version["revision"], "testCandidateVersionId": version["id"],
                    "assetPath": asset_path, "testCandidateAssets": snapshot_digest(project),
                }
                with self.store.transaction() as connection:
                    job = self.store.get(connection, source, _KIND, job_id)
                    job["replay"] = replay
                    job.pop("replayIntent", None)
                    job["updatedAt"] = self.store.now()
                    self.store.put(connection, source, _KIND, job)
                return replay
        finally:
            guard.release()

    def _compare(self, source: tuple[str, str], test: tuple[str, str], job_id: str, candidate_id: str) -> dict[str, Any]:
        with self.store.transaction() as connection:
            self._test_only(connection, test)
            job = self.store.get(connection, source, _KIND, job_id)
            replay = job.get("replay")
            if not replay or replay["testProjectId"] != test[1]:
                _error("there is no candidate published in this test project")
            existing = replay.get("comparison")
            if existing and existing["candidateRunId"] == candidate_id and replay.get("testRestoredAt"):
                return replay
            if job.get("promotion") or job.get("promotionIntent"):
                _error("the approved replay is immutable")
            baseline_id = replay["baselineRunId"]
            baseline = self.store.summarize(connection, test, self.store.get(connection, test, "runs", baseline_id))
            candidate = self.store.summarize(connection, test, self.store.get(connection, test, "runs", candidate_id))
            if (candidate["environment"].get("semanticVersion") != replay["testCandidateRevision"]
                or baseline["environment"].get("semanticVersion") != replay["testBaselineRevision"]):
                _error("the evaluation runs must use the bound baseline and candidate")
            result = compare_rule_replay(baseline, candidate, baseline["attempts"], candidate["attempts"])
            replay["comparison"] = result
            replay["status"] = "passed" if result["status"] == "passed" else "blocked"
            job["updatedAt"] = self.store.now()
            self.store.put(connection, source, _KIND, job)
            return replay

    def _restore(self, auth: Any, source: tuple[str, str], test: tuple[str, str], job_id: str) -> dict[str, Any]:
        project = self.gateway.project
        guard = self.regressions.acquire_configuration_guard(auth, test[1])
        try:
            with self.store.transaction() as connection:
                self._test_only(connection, test)
                job = self.store.get(connection, source, _KIND, job_id)
                replay = job.get("replay")
                if not replay or replay["testProjectId"] != test[1] or replay["status"] not in {"passed", "blocked"}:
                    _error("only a completed test replay can restore its baseline")
                if replay.get("testRestoredAt"):
                    return replay
                with project._lock:
                    live_assets = snapshot_digest(project)
                    if project.drafts:
                        _error("test project has user drafts, restore the baseline in version history")
                    if live_assets != job["baseAssets"]:
                        if project.published_version_id != replay["testCandidateVersionId"] or live_assets != replay["testCandidateAssets"]:
                            _error("test project changed after replay, restore the baseline in version history")
                        project.rollback(replay["testBaselineVersionId"])
                    if snapshot_digest(project) != job["baseAssets"]:
                        _error("restored test baseline differs from source snapshot")
                replay["testRestoredAt"] = self.store.now()
                job["updatedAt"] = self.store.now()
                self.store.put(connection, source, _KIND, job)
                return replay
        finally:
            guard.release()

    def _sync_test_baseline(self, auth: Any, source: tuple[str, str], test: tuple[str, str], job_id: str) -> dict[str, Any]:
        """Advance a restored fixture only to a candidate already approved at the source."""
        project = self.gateway.project
        guard = self.regressions.acquire_configuration_guard(auth, test[1])
        try:
            with project._lock, self.store.transaction() as connection:
                self._test_only(connection, test)
                job = self.store.get(connection, source, _KIND, job_id)
                live_assets = snapshot_digest(project)
                if live_assets == job["baseAssets"]:
                    return {"status": "synchronized", "semanticRevision": project.published_revision}
                if project.drafts or job.get("replay") or job.get("replayIntent"):
                    _error("the isolated test project already has drafts or a bound replay")
                eligible = next((item for item in self.store.items(connection, source, _KIND) if item.get("promotion")
                    and (item.get("replay") or {}).get("testProjectId") == test[1]
                    and item["replay"].get("testRestoredAt")
                    and item["replay"]["testCandidateAssets"] == job["baseAssets"]
                    and item["baseAssets"] == live_assets), None)
                previous = project.published_version_id
                if not eligible or not previous or previous.startswith("unversioned:"):
                    _error("the isolated test project requires a refreshed mirror of the source baseline")
                project.rollback(eligible["replay"]["testCandidateVersionId"])
                if snapshot_digest(project) != job["baseAssets"]:
                    project.rollback(previous)
                    _error("the retained candidate does not match the new source baseline")
                return {"status": "synchronized", "semanticRevision": project.published_revision}
        finally:
            guard.release()
