"""Authenticated diagnostics and feedback HTTP routes."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

try:
    from .access_control import AccessControlError, AccessControlStore, AuthContext, BOOTSTRAP_SUBJECT_ID
    from .authorization import PolicyEngine
    from .diagnostics import DiagnosticError, DiagnosticStore
    from .trace_analysis import compare_traces, diagnose_trace
except ImportError:  # pragma: no cover
    from access_control import AccessControlError, AccessControlStore, AuthContext, BOOTSTRAP_SUBJECT_ID  # type: ignore[no-redef]
    from authorization import PolicyEngine  # type: ignore[no-redef]
    from diagnostics import DiagnosticError, DiagnosticStore  # type: ignore[no-redef]
    from trace_analysis import compare_traces, diagnose_trace  # type: ignore[no-redef]


_FEEDBACK_DETAIL = re.compile(r"/api/v1/diagnostics/feedback/([^/]+)\Z")
_CORE_DIAGNOSTIC = re.compile(r"/api/v1/diagnostics/core/([^/]+)\Z")
_REGRESSION_CREATE = re.compile(r"/api/v1/diagnostics/feedback/([^/]+)/regression-cases\Z")
_RETRIEVAL_DETAIL = re.compile(r"/api/v1/diagnostics/retrievals/([^/]+)\Z")
_TRACE_DETAIL = re.compile(r"/api/v1/traces/([^/]+)\Z")
_TRACE_CORE_DETAIL = re.compile(r"/api/v1/traces/by-core/([^/]+)\Z")
_TRACE_DIAGNOSIS = re.compile(r"/api/v1/traces/([^/]+)/diagnosis\Z")


class DiagnosticsApi:
    def __init__(
        self,
        store: DiagnosticStore | None,
        access_control: AccessControlStore,
        policy_engine: PolicyEngine,
        *,
        project_id: str,
    ) -> None:
        self.store = store
        self.access_control = access_control
        self.policy_engine = policy_engine
        self.project_id = project_id

    def dispatch(
        self,
        method: str,
        path: str,
        query: Mapping[str, Any],
        body: Any,
        authorization: str | None,
    ) -> tuple[int, dict[str, Any]] | None:
        if path != "/api/v1/feedback" and not path.startswith("/api/v1/diagnostics/") and not path.startswith("/api/v1/traces"):
            return None
        if self.store is None:
            return 503, {
                "code": "DIAGNOSTIC_STORE_UNAVAILABLE",
                "message": "diagnostic storage is unavailable; retry feedback later with the same idempotency key",
            }
        try:
            auth = self.access_control.authenticate(authorization)
            if method == "POST" and path == "/api/v1/feedback":
                return 201, self._submit(auth, body)
            if method == "POST" and path == "/api/v1/traces/events":
                self._require_trace_write(auth)
                payload = self._body(body, {"schemaVersion", "source", "sourceSessionId", "sourceTurnId", "events"})
                if type(payload.get("schemaVersion")) is not int or payload["schemaVersion"] != 1 or payload.get("source") != "codex":
                    raise DiagnosticError("INVALID_TRACE", "trace schema or source is invalid")
                return 201, self.store.record_trace_events(
                    auth=auth, project_id=self.project_id,
                    source_session_id=payload.get("sourceSessionId"),
                    source_turn_id=payload.get("sourceTurnId"), events=payload.get("events"),
                )
            if method == "POST" and path == "/api/v1/traces/collector-status":
                self._require_trace_write(auth)
                collector_fields = {
                    "schemaVersion", "collectorId", "observedAt", "pendingCount", "retryCount",
                    "droppedCount", "pausedCount", "quarantinedCount", "lastSuccessAt", "dropReasons",
                }
                payload = self._body(body, collector_fields)
                if set(payload) != collector_fields:
                    raise DiagnosticError("INVALID_COLLECTOR_STATUS", "collector status fields are incomplete")
                if type(payload.get("schemaVersion")) is not int or payload["schemaVersion"] != 1:
                    raise DiagnosticError("INVALID_COLLECTOR_STATUS", "collector schema version is invalid")
                return 201, self.store.record_collector_status(
                    auth=auth, project_id=self.project_id, payload=payload,
                )
            self._require_admin(auth, path)
            core_diagnostic = _CORE_DIAGNOSTIC.fullmatch(path)
            if core_diagnostic and method == "GET":
                return 200, self.store.core_diagnostic(
                    core_diagnostic.group(1),
                    organization_id=auth.subject.organization_id,
                    project_id=self.project_id,
                )
            if method == "GET" and path == "/api/v1/traces":
                return 200, self.store.list_traces(
                    organization_id=auth.subject.organization_id, project_id=self.project_id,
                    limit=self._limit(query.get("limit", 50)), cursor=self._optional(query.get("cursor")),
                    source_session_id=self._optional(query.get("sourceSessionId")),
                    subject_id=self._optional(query.get("subjectId")),
                    created_after=self._optional(query.get("createdAfter")),
                    created_before=self._optional(query.get("createdBefore")),
                    status=self._optional(query.get("status")),
                    has_issues=self._boolean(query.get("hasIssues")),
                )
            if method == "GET" and path == "/api/v1/traces/collector-status":
                return 200, self.store.list_collector_statuses(
                    organization_id=auth.subject.organization_id, project_id=self.project_id,
                )
            if method == "GET" and path == "/api/v1/traces/compare":
                left_id = self._optional(query.get("leftTraceId"))
                right_id = self._optional(query.get("rightTraceId"))
                if left_id is None or right_id is None:
                    raise DiagnosticError("INVALID_FILTER", "both trace IDs are required")
                left = self.store.trace_detail(
                    left_id, organization_id=auth.subject.organization_id,
                    project_id=self.project_id,
                )
                right = self.store.trace_detail(
                    right_id, organization_id=auth.subject.organization_id,
                    project_id=self.project_id,
                )
                return 200, compare_traces(left, right)
            diagnosis = _TRACE_DIAGNOSIS.fullmatch(path)
            if diagnosis and method == "GET":
                trace = self.store.trace_detail(
                    diagnosis.group(1), organization_id=auth.subject.organization_id,
                    project_id=self.project_id,
                )
                return 200, diagnose_trace(trace)
            core_trace = _TRACE_CORE_DETAIL.fullmatch(path)
            if core_trace and method == "GET":
                return 200, self.store.trace_for_core(
                    core_trace.group(1), organization_id=auth.subject.organization_id,
                    project_id=self.project_id,
                )
            trace = _TRACE_DETAIL.fullmatch(path)
            if trace and method == "GET":
                return 200, self.store.trace_detail(
                    trace.group(1), organization_id=auth.subject.organization_id,
                    project_id=self.project_id,
                )
            if method == "GET" and path == "/api/v1/diagnostics/feedback":
                return 200, self.store.list_feedback(
                    organization_id=auth.subject.organization_id,
                    project_id=self.project_id,
                    limit=self._limit(query.get("limit", 50)),
                    cursor=self._optional(query.get("cursor")),
                    category=self._optional(query.get("category")),
                    status=self._optional(query.get("status")),
                    source=self._optional(query.get("source")),
                    evidence_source=self._optional(query.get("evidenceSource")),
                    datasource_id=self._optional(query.get("datasourceId")),
                    reason_code=self._optional(query.get("reasonCode")),
                    created_after=self._optional(query.get("createdAfter")),
                    created_before=self._optional(query.get("createdBefore")),
                )
            detail = _FEEDBACK_DETAIL.fullmatch(path)
            if detail and method == "GET":
                return 200, self.store.feedback_detail(
                    detail.group(1),
                    organization_id=auth.subject.organization_id,
                    project_id=self.project_id,
                )
            if detail and method == "PUT":
                payload = self._body(body, {"status", "category", "duplicateOf", "note"})
                return 200, self.store.update_feedback(
                    detail.group(1),
                    auth=auth,
                    project_id=self.project_id,
                    status=payload.get("status"),
                    category=payload.get("category"),
                    duplicate_of=payload.get("duplicateOf"),
                    note=payload.get("note"),
                )
            regression = _REGRESSION_CREATE.fullmatch(path)
            if regression and method == "POST":
                payload = self._body(body, {"case", "enable"})
                case = payload.get("case")
                if not isinstance(case, Mapping) or type(payload.get("enable", False)) is not bool:
                    raise DiagnosticError("INVALID_REGRESSION_CASE", "regression case is invalid")
                return 201, self.store.create_regression_case(
                    auth=auth,
                    project_id=self.project_id,
                    feedback_id=regression.group(1),
                    case=case,
                    enable=payload.get("enable", False),
                )
            if method == "GET" and path == "/api/v1/diagnostics/regression-cases/export":
                return 200, self.store.export_regression_cases(
                    organization_id=auth.subject.organization_id,
                    project_id=self.project_id,
                )
            retrieval = _RETRIEVAL_DETAIL.fullmatch(path)
            if retrieval and method == "GET":
                return 200, self.store.retrieval_explanation(
                    retrieval.group(1),
                    organization_id=auth.subject.organization_id,
                    project_id=self.project_id,
                )
            return 404, {"code": "NOT_FOUND", "message": "diagnostic endpoint was not found"}
        except (AccessControlError, DiagnosticError) as exc:
            return exc.status, {"code": exc.code, "message": exc.safe_message}

    def _submit(self, auth: AuthContext, body: Any) -> dict[str, Any]:
        payload = self._body(
            body,
            {
                "reference", "idempotencyKey", "category", "description",
                "expectedBehavior", "question", "semanticSql", "nativeSql", "evidenceSource",
            },
        )
        return self.store.submit_feedback(
            auth=auth,
            project_id=self.project_id,
            reference=payload.get("reference"),
            idempotency_key=payload.get("idempotencyKey"),
            category=payload.get("category"),
            description=payload.get("description"),
            expected_behavior=payload.get("expectedBehavior"),
            question=payload.get("question"),
            semantic_sql=payload.get("semanticSql"),
            native_sql=payload.get("nativeSql"),
            evidence_source=payload.get("evidenceSource", "client"),
        )

    def _require_trace_write(self, auth: AuthContext) -> None:
        if auth.subject.id == BOOTSTRAP_SUBJECT_ID:
            raise AccessControlError("FORBIDDEN", "managed trace credential required", status=403)
        policies = self.access_control.policies_for_subject(auth.subject.id)
        decision = self.policy_engine.authorize_scope(
            auth.subject, "trace:write", policies, project_id=self.project_id,
        )
        if not decision.allowed:
            raise AccessControlError("FORBIDDEN", "trace write permission is required", status=403)

    def _require_admin(self, auth: AuthContext, resource: str) -> None:
        policies = (
            [] if auth.subject.id == BOOTSTRAP_SUBJECT_ID
            else self.access_control.policies_for_subject(auth.subject.id)
        )
        decision = self.policy_engine.authorize_scope(
            auth.subject, "console:admin", policies, project_id=self.project_id
        )
        if not decision.allowed:
            raise AccessControlError(
                "FORBIDDEN", "console administrator permission is required", status=403
            )
        # Metadata-only governance event; diagnostic evidence remains solely in
        # the diagnostics tables.
        self.access_control.record_audit(
            action="diagnostics.admin", decision="allowed", auth=auth, resource=resource
        )

    @staticmethod
    def _body(body: Any, allowed: set[str]) -> dict[str, Any]:
        if not isinstance(body, Mapping) or set(body) - allowed:
            raise DiagnosticError("INVALID_REQUEST", "request body is invalid")
        return dict(body)

    @staticmethod
    def _limit(value: Any) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise DiagnosticError("INVALID_FILTER", "limit is invalid") from exc
        if not 1 <= parsed <= 100:
            raise DiagnosticError("INVALID_FILTER", "limit is invalid")
        return parsed

    @staticmethod
    def _optional(value: Any) -> str | None:
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _boolean(value: Any) -> bool | None:
        if value is None or value == "":
            return None
        if value is True or value == "true":
            return True
        if value is False or value == "false":
            return False
        raise DiagnosticError("INVALID_FILTER", "trace issue filter is invalid")


__all__ = ["DiagnosticsApi"]
