"""Project-scoped diagnosis jobs for feedback-driven business-rule proposals."""
from __future__ import annotations

from difflib import unified_diff
import hashlib
import hmac
import json
import secrets
import uuid
from typing import Any

try:
    from .access_control import AccessControlError, BOOTSTRAP_SUBJECT_ID
    from .diagnostics import DiagnosticError, _safe_text
    from .evaluations import EvaluationStore, identifier
    from .knowledge import RuleStore
    from .evolution_test_api import apply_rule, snapshot_digest
    from .project import ProjectError
except ImportError:  # pragma: no cover - direct module loading
    from access_control import AccessControlError, BOOTSTRAP_SUBJECT_ID
    from diagnostics import DiagnosticError, _safe_text
    from evaluations import EvaluationStore, identifier
    from knowledge import RuleStore
    from evolution_test_api import apply_rule, snapshot_digest
    from project import ProjectError

BASE = "/api/v1/evolution"
_KIND = "evolution_jobs"
_AUTO_KIND = "evolution_settings"
_LEASE_SECONDS = 240
_MAX_ATTEMPTS = 3
_ROOT_CAUSES = {
    "rule_missing", "rule_not_retrieved", "rule_not_applied",
    "one_off_requirement", "other", "insufficient_evidence",
}
_CASE_GROUPS = {"original", "variant", "protection"}


def _error(message: str, status: int = 400) -> None:
    raise DiagnosticError("INVALID_EVOLUTION", message, status=status)


def _body(value: Any, fields: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        _error("evolution request fields are invalid")
    return value


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _ids(value: Any, *, maximum: int, required: bool = True) -> list[str]:
    if not isinstance(value, list) or len(value) > maximum or (required and not value):
        _error("identifier list is out of range")
    items = [identifier(item) for item in value]
    if len(items) != len(set(items)):
        _error("identifier list contains duplicates")
    return items


def _correction_signature(sql: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """Group triaged corrections only when they refer to the same models and aggregations."""
    from sqlglot import exp, parse
    from sqlglot.errors import SqlglotError

    try:
        statements = parse(sql, read="postgres")
    except SqlglotError:
        return None
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return None
    select = statements[0]
    models = tuple(sorted(table.sql(dialect="postgres").split(" AS ")[0].casefold() for table in select.find_all(exp.Table)))
    measures = tuple(sorted(aggregate.sql(dialect="postgres").casefold() for aggregate in select.find_all(exp.AggFunc)))
    return (models, measures) if models and measures else None


class EvolutionApi:
    """Keep review in Core and lease bounded evidence to a separate model worker."""

    def __init__(self, gateway: Any, store: EvaluationStore | None, regressions: Any) -> None:
        self.gateway, self.store, self.regressions = gateway, store, regressions

    def dispatch(self, method: str, path: str, query: dict[str, Any], body: Any, authorization: str | None) -> tuple[int, dict[str, Any]] | None:
        if not path.startswith(BASE + "/"):
            return None
        if self.store is None:
            return 503, {"code": "EVOLUTION_UNAVAILABLE", "message": "evolution storage is unavailable"}
        route = path[len(BASE) + 1:].split("/")
        worker = route[0] == "worker"
        try:
            auth = self.gateway.access_control.authenticate(authorization)
            project_id = str(self.gateway.project.overview().get("name") or "")
            scope = auth.subject.organization_id, project_id
            action = "evolution:worker" if worker else "console:admin"
            policies = [] if auth.subject.id == BOOTSTRAP_SUBJECT_ID else self.gateway.access_control.policies_for_subject(auth.subject.id)
            if (worker and auth.subject.id == BOOTSTRAP_SUBJECT_ID) or not self.gateway.policy_engine.authorize_scope(
                auth.subject, action, policies, project_id=project_id
            ).allowed:
                raise AccessControlError("FORBIDDEN", "evolution permission required", status=403)
            if method == "POST" and route == ["jobs"]:
                return 202, self._create(scope, auth, body)
            if method == "POST" and len(route) == 3 and route[0] == "jobs" and route[2] == "publish":
                return 200, self._publish(scope, auth, identifier(route[1]), body)
            if method == "POST" and route == ["worker", "claim"]:
                _body(body, set())
                with self.store.transaction() as connection:
                    self._recover(connection, scope)
                    job = self._claim(connection, scope, auth.subject.id)
                if not job and self._enqueue_related_feedback(scope, auth):
                    with self.store.transaction() as connection:
                        job = self._claim(connection, scope, auth.subject.id)
                return 200, {"job": job}
            with self.store.transaction() as connection:
                self._recover(connection, scope)
                if route == ["auto-settings"] and method in {"GET", "PUT"}:
                    return 200, self._auto_settings(connection, scope, body, method)
                if method == "GET" and route == ["jobs"]:
                    feedback_id = identifier(query["feedbackId"]) if "feedbackId" in query else None
                    records = self.store.items(connection, scope, _KIND)
                    records.sort(key=lambda row: (row["createdAt"], row["id"]), reverse=True)
                    return 200, {"items": [self._public(row) for row in records if not feedback_id or feedback_id in row["feedbackIds"]][:50]}
                if method == "GET" and len(route) == 2 and route[0] == "jobs":
                    return 200, self._public(self.store.get(connection, scope, _KIND, identifier(route[1])))
                if method == "POST" and len(route) == 3 and route[:2] == ["worker", "complete"]:
                    return 200, self._complete(connection, scope, auth.subject.id, route[2], body)
            return 404, {"code": "NOT_FOUND", "message": "evolution endpoint was not found"}
        except (AccessControlError, DiagnosticError) as exc:
            return exc.status, {"code": exc.code, "message": exc.safe_message}
        except ProjectError:
            return 409, {"code": "EVOLUTION_PROJECT_UNAVAILABLE", "message": "the published project snapshot could not be read"}
        except (TypeError, ValueError, KeyError):
            return 400, {"code": "INVALID_EVOLUTION", "message": "evolution payload is invalid"}

    @staticmethod
    def _public(record: dict[str, Any]) -> dict[str, Any]:
        keys = ("schemaVersion", "id", "status", "feedbackIds", "baseRevision", "baseVersionId",
                "createdAt", "createdBy", "updatedAt", "attempts", "proposal", "error", "replay", "promotion", "ruleBasis")
        return {key: record[key] for key in keys if key in record}

    def _create(self, scope: tuple[str, str], auth: Any, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            _error("evolution request fields are invalid")
        fields = {"schemaVersion", "feedbackIds", "ruleIds", "requestId"}
        _body({key: value for key, value in body.items() if key != "ruleBasis"}, fields)
        basis = None
        if "ruleBasis" in body:
            confirmed = _body(body["ruleBasis"], {"definition", "source"})
            basis = {"definition": _safe_text(confirmed["definition"], required=True, limit=4000),
                     "source": _safe_text(confirmed["source"], required=True, limit=1000)}
        if type(body["schemaVersion"]) is not int or body["schemaVersion"] != 1:
            _error("unknown evolution schema version")
        feedback_ids = _ids(body["feedbackIds"], maximum=12)
        rule_ids = _ids(body["ruleIds"], maximum=12, required=False)
        request_id = identifier(body["requestId"])
        request_digest = _digest([sorted(feedback_ids), sorted(rule_ids), *([basis] if basis else [])])
        job_id = "evo_" + _digest([auth.subject.id, request_id])[:40]
        with self.store.transaction() as connection:
            previous = self._replay(connection, scope, job_id, request_digest)
            if previous:
                return previous
        project = self.gateway.project
        base_revision, base_version = project.published_revision, project.published_version_id
        if not base_revision or not base_version or base_version.startswith("unversioned:"):
            _error("publish the project before creating an improvement proposal", 409)
        inputs = [self._feedback_input(scope, auth, feedback_id) for feedback_id in feedback_ids]
        if len({item["traceId"] for item in inputs}) != len(inputs):
            _error("select one feedback record per originating trace")
        rule_index = RuleStore(project).list_published()
        base_assets = snapshot_digest(project)
        if rule_index["revision"] != base_revision or base_version != project.published_version_id:
            _error("the published project changed while collecting evidence", 409)
        enabled = {item["id"]: item for item in rule_index["rules"] if item["enabled"] and not item.get("missing")}
        if any(rule_id not in enabled for rule_id in rule_ids):
            _error("a selected business rule is unavailable in the published project", 409)
        effective = set(rule_ids)
        for item in inputs:
            effective.update(ref["ruleId"] for ref in (item.get("businessEvidence") or {}).get("references", []))
        selected = [key for key in dict.fromkeys([*rule_ids, *sorted(effective)]) if key in enabled][:24]
        rule_bodies = [{
            "id": key,
            "title": _safe_text(enabled[key]["title"][:1000]),
            "content": _safe_text(enabled[key]["content"][:8000].replace("\r\n", "\n").replace("\r", "\n")),
            "contentComplete": len(enabled[key]["content"]) <= 8000,
        } for key in selected]
        snapshot = {
            "schemaVersion": 1, "baseRevision": base_revision, "feedback": inputs, "rules": rule_bodies,
            "ruleCatalog": [{"id": key, "title": _safe_text(item["title"][:250])} for key, item in list(enabled.items())[:100]],
            "ruleCatalogComplete": len(enabled) <= 100,
            **({"ruleBasis": basis} if basis else {}),
        }
        with self.store.transaction() as connection:
            previous = self._replay(connection, scope, job_id, request_digest)
            if previous:
                return previous
            now = self.store.now()
            job = {
                "schemaVersion": 1, "id": job_id, "status": "queued", "feedbackIds": feedback_ids,
                "baseRevision": base_revision, "baseVersionId": base_version, "baseAssets": base_assets, "requestDigest": request_digest,
                "createdAt": now, "createdBy": auth.subject.id, "updatedAt": now, "expiresAt": self.store.expires(86400),
                "attempts": 0, "snapshot": snapshot, **({"ruleBasis": basis} if basis else {}),
            }
            return self._public(self.store.put(connection, scope, _KIND, job))

    def _publish(self, scope: tuple[str, str], auth: Any, job_id: str, body: Any) -> dict[str, Any]:
        body = _body(body, {"baselineRunId", "candidateRunId"})
        baseline_id, candidate_id = identifier(body["baselineRunId"]), identifier(body["candidateRunId"])
        project = self.gateway.project
        guard = self.regressions.acquire_configuration_guard(auth, scope[1])
        try:
            with project._lock:
                with self.store.transaction() as connection:
                    job = self.store.get(connection, scope, _KIND, job_id)
                    decision = job.get("promotion") or job.get("promotionIntent")
                    if decision and (decision["baselineRunId"] != baseline_id or decision["candidateRunId"] != candidate_id):
                        _error("the proposal is already bound to different replay evidence", 409)
                    if job.get("promotion"):
                        return self._public(job)
                    replay = job.get("replay") or {}
                    verdict = replay.get("comparison") or {}
                    rule = (job.get("proposal") or {}).get("rule")
                    if (not rule or verdict.get("status") != "passed" or
                        verdict.get("baselineRunId") != baseline_id or verdict.get("candidateRunId") != candidate_id):
                        _error("publish requires the displayed passing paired replay", 409)
                    if not decision:
                        self._check_source_baseline(project, job)
                        decision = {
                            "baselineRunId": baseline_id, "candidateRunId": candidate_id,
                            "reviewer": auth.subject.id, "reviewedAt": self.store.now(),
                            "previousVersionId": job["baseVersionId"], "testAssets": replay["testCandidateAssets"],
                        }
                        job["promotionIntent"] = decision
                        self.store.put(connection, scope, _KIND, job)
                version = next(iter(project.versions()), None)
                live_assets = snapshot_digest(project)
                if not (version and version.get("label") == "evolution:" + job_id
                        and project.published_version_id == version["id"] and live_assets == decision["testAssets"]):
                    self._check_source_baseline(project, job)
                    applied, published = apply_rule(project, rule, job_id)
                    version, asset_path = published["version"], applied["rule"]["sourcePath"]
                    if snapshot_digest(project) != decision["testAssets"]:
                        project.rollback(decision["previousVersionId"])
                        _error("the published change did not match the validated test candidate", 409)
                else:
                    asset_path = replay["assetPath"]
                with self.store.transaction() as connection:
                    job = self.store.get(connection, scope, _KIND, job_id)
                    job["promotion"] = {
                        "baselineRunId": baseline_id, "candidateRunId": candidate_id,
                        "reviewer": decision["reviewer"], "reviewedAt": decision["reviewedAt"],
                        "publishedAt": version["createdAt"], "previousVersionId": decision["previousVersionId"],
                        "versionId": version["id"], "semanticRevision": version["revision"], "assetPath": asset_path,
                    }
                    job.pop("promotionIntent", None)
                    job["updatedAt"] = self.store.now()
                    return self._public(self.store.put(connection, scope, _KIND, job))
        finally:
            guard.release()

    @staticmethod
    def _check_source_baseline(project: Any, job: dict[str, Any]) -> None:
        if (project.published_revision != job["baseRevision"] or project.published_version_id != job["baseVersionId"]
            or snapshot_digest(project) != job["baseAssets"] or project.drafts):
            _error("the published baseline or draft changed, rerun from the current source baseline", 409)

    def _auto_settings(self, connection: Any, scope: tuple[str, str], payload: Any, method: str) -> dict[str, Any]:
        items = self.store.items(connection, scope, _AUTO_KIND)
        settings = items[0] if items else {"id": "settings", "enabled": False, "minimumSupport": 3}
        if method == "PUT":
            payload = _body(payload, {"enabled", "minimumSupport"})
            if type(payload["enabled"]) is not bool or type(payload["minimumSupport"]) is not int or not 2 <= payload["minimumSupport"] <= 12:
                _error("choose a support threshold between 2 and 12")
            settings.update(payload)
            settings.pop("nextScanAt", None)
            self.store.put(connection, scope, _AUTO_KIND, settings)
        return {key: settings[key] for key in ("enabled", "minimumSupport")}

    def _enqueue_related_feedback(self, scope: tuple[str, str], auth: Any) -> bool:
        with self.store.transaction() as connection:
            settings = next(iter(self.store.items(connection, scope, _AUTO_KIND)), None)
            if not settings or not settings["enabled"] or settings.get("nextScanAt", "") > self.store.now():
                return False
            settings["nextScanAt"] = self.store.expires(300)
            self.store.put(connection, scope, _AUTO_KIND, settings)
            covered = {item for record in self.store.items(connection, scope, _KIND) for item in record["feedbackIds"]}
        grouped: dict[tuple[Any, ...], list[tuple[str, str, str]]] = {}
        revision = self.gateway.project.published_revision
        for status in ("classified", "located"):
            records = self.gateway.diagnostics.list_feedback(
                organization_id=scope[0], project_id=scope[1], limit=100, status=status,
                category="knowledge_gap", evidence_source="conversation",
            )["items"]
            for item in records:
                if item["id"] in covered or item["duplicateOf"] or item["semanticVersion"] != revision:
                    continue
                evidence = item["evidence"]
                if evidence["contentPurgedAt"] or not evidence["question"] or not evidence["semanticSql"] or not item["expectedBehavior"]:
                    continue
                signature = _correction_signature(evidence["semanticSql"])
                if signature is None:
                    continue
                expectation = " ".join(item["expectedBehavior"].casefold().split())
                question = " ".join(evidence["question"].casefold().split())
                key = item["datasourceId"], signature, expectation
                group = grouped.setdefault(key, [])
                if not any(old_question == question or trace == item["traceId"] for _, old_question, trace in group):
                    group.append((item["id"], question, item["traceId"]))
        threshold = settings["minimumSupport"]
        ready = sorted((group for group in grouped.values() if len(group) >= threshold), key=lambda group: (-len(group), group[0][0]))
        if not ready:
            return False
        ids = sorted(item for item, _, _ in ready[0][:12])
        try:
            self._create(scope, auth, {"schemaVersion": 1, "feedbackIds": ids, "ruleIds": [], "requestId": "auto-" + _digest(ids)[:40]})
        except DiagnosticError as error:
            if error.status not in {404, 409}:
                raise
            return False
        return True

    def _replay(self, connection: Any, scope: tuple[str, str], job_id: str, digest: str) -> dict[str, Any] | None:
        try:
            existing = self.store.get(connection, scope, _KIND, job_id)
        except DiagnosticError as exc:
            if exc.status == 404:
                return None
            raise
        if existing["requestDigest"] != digest:
            _error("request identifier is already bound to another feedback selection", 409)
        return self._public(existing)

    def _feedback_input(self, scope: tuple[str, str], auth: Any, feedback_id: str) -> dict[str, Any]:
        diagnostics = self.gateway.diagnostics
        item = diagnostics.feedback_detail(feedback_id, organization_id=scope[0], project_id=scope[1])
        evidence = item["evidence"]
        query_id, retrieval_id = item.get("queryId"), item.get("retrievalTraceId")
        business, retrieval = None, None
        if query_id and not evidence["contentPurgedAt"]:
            try:
                observed = self.gateway.read_query_evidence(auth, scope[1], query_id, administrator=True)
                business = {
                    **{key: observed[key] for key in ("projectRevision", "outcome", "time") if key in observed},
                    **{key: observed[key][:24] for key in ("references", "checks", "metrics", "models") if isinstance(observed.get(key), list)},
                }
            except DiagnosticError as error:
                if error.status not in {403, 404, 503}:
                    raise
        if retrieval_id and not evidence["contentPurgedAt"]:
            try:
                observation = diagnostics.retrieval_explanation(retrieval_id, organization_id=scope[0], project_id=scope[1])
                detail = observation.get("explanation") or {}
                retrieval = {
                    "projectRevision": detail.get("projectRevision"), "anomalies": detail.get("anomalies", []),
                    "items": [
                        {key: value[:250] if isinstance(value, str) else value
                         for key, value in entry.items() if key in {"documentId", "reasonCode", "retrievalType", "selected"}
                         and isinstance(value, (str, bool))}
                        for entry in detail.get("retrievalTrace", []) if not entry.get("authorizationFiltered")
                    ][:30],
                }
            except DiagnosticError as error:
                if error.status != 404:
                    raise
        return {
            "id": feedback_id, "traceId": item["traceId"], "queryId": query_id,
            "semanticVersion": item["semanticVersion"], "source": evidence["source"],
            "description": _safe_text(item["description"][:4000]),
            "expectedBehavior": _safe_text((item.get("expectedBehavior") or "")[:4000]) or None,
            "question": None if evidence["contentPurgedAt"] else _safe_text((evidence.get("question") or "")[:4000]) or None,
            "semanticSql": None if evidence["contentPurgedAt"] else _safe_text((evidence.get("semanticSql") or "")[:8000]) or None,
            "businessEvidence": business, "retrieval": retrieval,
            "evidenceExpired": bool(evidence["contentPurgedAt"]),
        }

    def _recover(self, connection: Any, scope: tuple[str, str]) -> None:
        now = self.store.now()
        for job in self.store.items(connection, scope, _KIND):
            if job["status"] not in {"queued", "running"}:
                continue
            timed_out = job["status"] == "running" and job["leaseUntil"] <= now
            if job["expiresAt"] <= now or (timed_out and job["attempts"] >= _MAX_ATTEMPTS):
                job.update(status="failed", updatedAt=now, error="diagnosis_expired")
                job.pop("snapshot", None)
            elif timed_out:
                job.update(status="queued", updatedAt=now)
            else:
                continue
            job.pop("lease", None)
            self.store.put(connection, scope, _KIND, job)

    def _claim(self, connection: Any, scope: tuple[str, str], worker_id: str) -> dict[str, Any] | None:
        queued = [record for record in self.store.items(connection, scope, _KIND) if record["status"] == "queued"]
        if not queued:
            return None
        job = min(queued, key=lambda record: (record["createdAt"], record["id"]))
        token = secrets.token_urlsafe(32)
        job.update(status="running", worker=worker_id, lease=_digest(token), leaseUntil=self.store.expires(_LEASE_SECONDS),
                   updatedAt=self.store.now(), attempts=job["attempts"] + 1)
        self.store.put(connection, scope, _KIND, job)
        return {"id": job["id"], "leaseToken": token, "input": job["snapshot"]}

    def _complete(self, connection: Any, scope: tuple[str, str], worker_id: str, job_id: str, body: Any) -> dict[str, Any]:
        body = _body(body, {"leaseToken", "result", "error"})
        lease = _safe_text(body["leaseToken"], required=True, limit=128)
        job = self.store.get(connection, scope, _KIND, identifier(job_id))
        if job.get("worker") != worker_id or not hmac.compare_digest(job.get("lease", ""), _digest(lease)):
            _error("the diagnosis lease is invalid", 409)
        digest = _digest([body["result"], body["error"]])
        if job["status"] in {"diagnosed", "failed"} and job.get("completionDigest") == digest:
            return self._public(job)
        if job["status"] != "running":
            _error("the diagnosis lease is no longer active", 409)
        error = body["error"]
        if error is None:
            proposal = self._proposal(job["snapshot"], body["result"])
            job.update(status="diagnosed", proposal=proposal)
        elif isinstance(error, str) and error in {"model_unavailable", "model_timeout", "invalid_model_output", "worker_interrupted"} and body["result"] is None:
            job.update(status="failed", error=error)
        else:
            _error("diagnosis completion is invalid")
        job.update(updatedAt=self.store.now(), completionDigest=digest)
        job.pop("snapshot", None)
        return self._public(self.store.put(connection, scope, _KIND, job))

    @staticmethod
    def _proposal(snapshot: dict[str, Any], result: Any) -> dict[str, Any]:
        fields = {"schemaVersion", "rootCause", "summary", "evidenceIds", "missingEvidence", "rule", "suggestedCases"}
        result = _body(result, fields)
        if type(result["schemaVersion"]) is not int or result["schemaVersion"] != 1 or result["rootCause"] not in _ROOT_CAUSES:
            _error("unknown diagnosis version or root cause")
        eligible = {item["id"]: item for item in snapshot["feedback"]}
        evidence_ids = _ids(result["evidenceIds"], maximum=12, required=False)
        if any(key not in eligible for key in evidence_ids):
            _error("diagnosis referenced feedback outside the job")
        if not evidence_ids and result["rootCause"] != "insufficient_evidence":
            _error("a diagnosis requires at least one feedback reference")
        missing = result["missingEvidence"]
        if not isinstance(missing, list) or len(missing) > 12:
            _error("missing evidence must be a bounded list")
        suggestions = result["suggestedCases"]
        if not isinstance(suggestions, list) or len(suggestions) > 12:
            _error("suggested cases must be a bounded list")
        cases = []
        for item in suggestions:
            case = _body(item, {"group", "question", "expectedBehavior"})
            if case["group"] not in _CASE_GROUPS:
                _error("unknown case group")
            cases.append({
                "group": case["group"], "question": _safe_text(case["question"], required=True, limit=2000),
                "expectedBehavior": _safe_text(case["expectedBehavior"], required=True, limit=2000),
            })
        change = result["rule"]
        candidate = None
        if change is not None:
            change = _body(change, {"ruleId", "title", "content", "rationale"})
            reproducible = any(
                eligible[key]["semanticVersion"] == snapshot["baseRevision"] and not eligible[key]["evidenceExpired"]
                and (eligible[key]["businessEvidence"] or eligible[key]["question"] and eligible[key]["semanticSql"])
                for key in evidence_ids
            )
            if result["rootCause"] != "rule_missing" or not reproducible:
                _error("a rule proposal requires missing guidance and replay evidence from the baseline")
            rule_id = identifier(change["ruleId"]) if change["ruleId"] is not None else None
            old = next((rule for rule in snapshot["rules"] if rule["id"] == rule_id), None)
            if rule_id and (not old or not old["contentComplete"]):
                _error("a rule replacement must target a complete published rule supplied to the job")
            content = _safe_text(change["content"], required=True, limit=8000)
            baseline = (old or {}).get("content") or ""
            if content == baseline.strip():
                _error("the proposed rule has no changes")
            candidate = {
                "ruleId": rule_id, "title": _safe_text(change["title"], required=True, limit=160),
                "content": content, "rationale": _safe_text(change["rationale"], required=True, limit=2000),
                "baseContentDigest": _digest(baseline.strip()), "target": "business_rule",
                "diff": "\n".join(unified_diff(baseline.splitlines(), content.splitlines(),
                    fromfile=rule_id or "/dev/null", tofile=rule_id or "new-business-rule", lineterm="")),
            }
        return {
            "schemaVersion": 1, "rootCause": result["rootCause"], "evidenceIds": evidence_ids, "rule": candidate,
            "summary": _safe_text(result["summary"], required=True, limit=4000),
            "missingEvidence": [_safe_text(entry, required=True, limit=1000) for entry in missing],
            "suggestedCases": cases,
        }
