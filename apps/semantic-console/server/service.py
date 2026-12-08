"""Application service for the SemaRail Semantic Console REST API."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from secrets import token_urlsafe
from typing import Any, Callable
from urllib.parse import urlsplit

import yaml

try:
    from .drivers import DriverError, datasource_types, driver_for
    from .models import DatasourceRecord, is_sensitive_key, utc_now
    from .knowledge import RuleStore, SqlCandidateStore, sql_markdown, validate_review_sql, SQL_ROOT, _assert_safe_knowledge_text, _safe_slug
    from .project import ProjectError, ProjectStore
    from .semantic_models import SemanticModelStore
    from .cubes import CubeStore
    from .views import ViewStore
    from .view_preview import ViewPreviewError, ViewPreviewService
except ImportError:  # Direct module loading in a lightweight smoke test.
    from drivers import DriverError, datasource_types, driver_for  # type: ignore[no-redef]
    from models import DatasourceRecord, is_sensitive_key, utc_now  # type: ignore[no-redef]
    from knowledge import RuleStore, SqlCandidateStore, sql_markdown, validate_review_sql, SQL_ROOT, _assert_safe_knowledge_text, _safe_slug  # type: ignore[no-redef]
    from project import ProjectError, ProjectStore  # type: ignore[no-redef]
    from semantic_models import SemanticModelStore  # type: ignore[no-redef]
    from cubes import CubeStore  # type: ignore[no-redef]
    from views import ViewStore  # type: ignore[no-redef]
    from view_preview import ViewPreviewError, ViewPreviewService  # type: ignore[no-redef]


class ApiServiceError(RuntimeError):
    """A safe error from request validation or a service operation."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.safe_message = message
        self.details = details
        self.status = status


_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$-]*$")
_DEFAULT_REMOTE_MCP_URL = "http://127.0.0.1:48764/mcp"


def _required_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ApiServiceError("INVALID_PARAMS", f"{name} is required")
    return value.strip()


def _safe_identifier(value: Any, name: str) -> str:
    text = _required_string(value, name)
    if len(text) > 255 or not _IDENTIFIER.fullmatch(text):
        raise ApiServiceError("INVALID_PARAMS", f"{name} is not a valid identifier")
    return text


def _configured_datasource_type(value: Any) -> str:
    """Normalize a datasource type and reject unavailable runtime drivers."""

    kind = str(value).strip().lower()
    if kind == "postgresql":
        kind = "postgres"
    if kind not in {item.get("type") for item in datasource_types()}:
        raise ApiServiceError("UNSUPPORTED_DATASOURCE", "datasource type is not configured in this runtime")
    return kind


def _public_error(exc: Exception) -> ApiServiceError:
    if isinstance(exc, ApiServiceError):
        return exc
    if isinstance(exc, ViewPreviewError):
        return ApiServiceError(exc.code, exc.safe_message, exc.details, exc.status)
    if isinstance(exc, ProjectError):
        status = 409 if exc.code in {"REVISION_CONFLICT", "FILE_EXISTS", "NAME_CONFLICT", "VIEW_IN_USE"} else 400
        if exc.code == "VIEW_NOT_FOUND":
            status = 404
        return ApiServiceError(exc.code, exc.safe_message, exc.details, status)
    if isinstance(exc, DriverError):
        status = 503 if exc.code in {"DRIVER_UNAVAILABLE", "CONNECTION_FAILED"} else 400
        return ApiServiceError(exc.code, exc.safe_message, None, status)
    return ApiServiceError("INTERNAL_ERROR", "semantic console operation failed", status=500)


class SemanticConsoleService:
    """Stateful API facade.

    ``ProjectStore`` is injectable so focused tests can use a temporary
    directory and fake Wren/DB adapters without touching a user's project.
    """

    def __init__(
        self,
        project: ProjectStore | None = None,
        *,
        connection_factory: Callable[..., Any] | None = None,
        view_preview: ViewPreviewService | None = None,
    ) -> None:
        self.project = project or ProjectStore()
        self.connection_factory = connection_factory
        self.datasources = self.project.datasource_records()
        self.semantic_models = SemanticModelStore(self.project)
        self.rules = RuleStore(self.project)
        self.sql_candidates = SqlCandidateStore(self.project)
        self.cubes = CubeStore(self.project)
        self.views = ViewStore(self.project)
        self.view_preview = view_preview or ViewPreviewService(self.project)

    # ---- simple resources -----------------------------------------------

    def health(self) -> dict[str, Any]:
        wren = self.project.validator.health()
        return {
            "status": "ok",
            "service": "semantic-console",
            "apiVersion": "1",
            "wren": wren,
            "project": self.project.overview(),
            "datasourceCount": len(self.datasources),
        }

    def project_overview(self) -> dict[str, Any]:
        return self.project.overview()

    def mcp_integration(self) -> dict[str, Any]:
        """Describe the authenticated remote MCP boundary without secrets.

        This response is safe to render or copy: it never includes the server's
        project path, datasource credentials, or a bearer token.  Readiness is
        configuration readiness and does not claim that the separately hosted
        Streamable HTTP process is currently reachable.
        """

        overview = self.project.overview()
        project_exists = bool(overview.get("projectExists"))
        wren = overview.get("wren") if isinstance(overview.get("wren"), Mapping) else {}
        active = overview.get("activeDatasource") if isinstance(overview.get("activeDatasource"), Mapping) else {}
        datasource_type = str(active.get("type", "")).strip().lower()
        if datasource_type == "postgresql":
            datasource_type = "postgres"

        semantic_ready = project_exists and bool(wren.get("available"))
        governed_ready = semantic_ready and datasource_type == "postgres"
        configured_endpoint = os.environ.get("SEMARAIL_REMOTE_MCP_URL", "").strip()
        endpoint_url = configured_endpoint or _DEFAULT_REMOTE_MCP_URL
        try:
            parsed_endpoint = urlsplit(endpoint_url)
            endpoint_port = parsed_endpoint.port
            loopback = parsed_endpoint.hostname in {"127.0.0.1", "localhost", "::1"}
            endpoint_valid = (
                parsed_endpoint.scheme in {"http", "https"}
                and bool(parsed_endpoint.netloc)
                and (parsed_endpoint.scheme == "https" or loopback)
                and parsed_endpoint.username is None
                and parsed_endpoint.password is None
                and (endpoint_port is None or 1 <= endpoint_port <= 65_535)
                and not parsed_endpoint.query
                and not parsed_endpoint.fragment
            )
        except ValueError:
            endpoint_valid = False
        if not endpoint_valid:
            endpoint_url = _DEFAULT_REMOTE_MCP_URL
        client_config = {
            "mcpServers": {
                "semarail": {
                    "url": endpoint_url,
                    "transport": "streamable-http",
                    "headers": {"Authorization": "Bearer ${SEMARAIL_TOKEN}"},
                }
            }
        }
        return {
            "schemaVersion": 2,
            "transport": "streamable-http",
            "endpoint": {
                "url": endpoint_url,
                "authentication": "bearer",
            },
            "authentication": {
                "type": "bearer",
                "acceptedCredentials": ["service_account_key", "employee_session"],
                "tokenPlacement": "authorization_header",
            },
            "readiness": {
                "status": "ready" if semantic_ready and governed_ready else "setup_required",
                "semanticContext": "ready" if semantic_ready else "setup_required",
                "governedQuery": "ready" if governed_ready else "setup_required",
                "datasourceType": datasource_type or None,
                "endpointConfiguration": "ready" if configured_endpoint and endpoint_valid else "defaulted",
            },
            "tools": [
                "semarail_validate_project",
                "semarail_list_models",
                "semarail_get_context",
                "semarail_plan_query",
                "semarail_prepare_query",
                "semarail_governed_query",
                "semarail_get_query_evidence",
                "semarail_submit_feedback",
                "semarail_record_correction",
            ],
            "clientConfig": client_config,
            "trustedLocalOperator": {
                "status": "compatibility_only",
                "transport": "stdio",
                "audience": "trusted_local_operator",
                "userIsolation": False,
            },
        }

    def datasource_type_list(self) -> list[dict[str, Any]]:
        return datasource_types()

    # ---- datasource CRUD -------------------------------------------------

    def list_datasources(self) -> list[dict[str, Any]]:
        return [record.public() for record in self.datasources.values()]

    def get_datasource(self, datasource_id: str) -> dict[str, Any]:
        return self._record(datasource_id).public()

    def create_datasource(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise ApiServiceError("INVALID_PARAMS", "request body must be an object")
        kind = _configured_datasource_type(payload.get("type", payload.get("datasource", "")))
        name = str(payload.get("name", kind.title())).strip()
        if not name or len(name) > 120:
            raise ApiServiceError("INVALID_PARAMS", "datasource name is required")
        connection = self._connection_payload(payload)
        record = DatasourceRecord(token_urlsafe(12), name, kind, connection)
        with self.project.binding_mutation():
            self.datasources[record.id] = record
            if self.project.active_datasource_id is None:
                self.project.active_datasource_id = record.id
            self.project.save_datasources()
        return record.public()

    def update_datasource(self, datasource_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise ApiServiceError("INVALID_PARAMS", "request body must be an object")
        incoming = self._connection_payload(payload)
        with self.project.binding_mutation():
            record = self._record(datasource_id)
            if "name" in payload:
                name = _required_string(payload.get("name"), "name")
                if len(name) > 120:
                    raise ApiServiceError("INVALID_PARAMS", "datasource name is too long")
                record.name = name
            if "type" in payload or "datasource" in payload:
                record.type = _configured_datasource_type(payload.get("type", payload.get("datasource", record.type)))
            # Updates are patch-like. Omitted password means "keep existing" and
            # omitted host/database/etc. preserve the prior profile; a null value
            # explicitly clears it. No response path ever emits a secret value.
            merged = dict(record.connection)
            merged.update(incoming)
            record.connection = merged
            record.updated_at = utc_now()
            self.project.save_datasources()
        return record.public()

    def delete_datasource(self, datasource_id: str) -> dict[str, Any]:
        with self.project.binding_mutation():
            self._record(datasource_id)
            del self.datasources[datasource_id]
            if self.project.active_datasource_id == datasource_id:
                self.project.active_datasource_id = next(iter(self.datasources), None)
            self.project.save_datasources()
        return {"id": datasource_id, "deleted": True}

    def activate_datasource(self, datasource_id: str) -> dict[str, Any]:
        with self.project.binding_mutation():
            record = self._record(datasource_id)
            self.project.active_datasource_id = record.id
            self.project.save_datasources()
            return {"activeDatasource": record.public(), "project": self.project.overview()}

    def test_datasource(self, datasource_id: str) -> dict[str, Any]:
        record = self._record(datasource_id)
        try:
            driver = driver_for(record.type, self.connection_factory)
            result = driver.test_connection(record.connection)
        except Exception as exc:
            error = _public_error(exc)
            result = {"ok": False, "code": error.code, "message": error.safe_message}
        record.last_test = {"ok": bool(result.get("ok")), "at": utc_now(), **({"latencyMs": result["latencyMs"]} if "latencyMs" in result else {})}
        record.updated_at = utc_now()
        self.project.save_datasources()
        return result

    def datasource_schemas(self, datasource_id: str) -> list[dict[str, Any]]:
        record = self._record(datasource_id)
        try:
            return driver_for(record.type, self.connection_factory).schemas(record.connection)
        except Exception as exc:
            raise _public_error(exc) from exc

    def datasource_tables(self, datasource_id: str, schema: Any) -> list[dict[str, Any]]:
        record = self._record(datasource_id)
        schema_name = _safe_identifier(schema, "schema")
        try:
            return driver_for(record.type, self.connection_factory).tables(record.connection, schema_name)
        except Exception as exc:
            raise _public_error(exc) from exc

    def datasource_columns(self, datasource_id: str, schema: Any, table: Any) -> list[dict[str, Any]]:
        record = self._record(datasource_id)
        schema_name = _safe_identifier(schema, "schema")
        table_name = _safe_identifier(table, "table")
        try:
            return driver_for(record.type, self.connection_factory).columns(record.connection, schema_name, table_name)
        except Exception as exc:
            raise _public_error(exc) from exc

    def generate_model(self, datasource_id: str, schema: Any, table: Any, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        record = self._record(datasource_id)
        schema_name = _safe_identifier(schema, "schema")
        table_name = _safe_identifier(table, "table")
        try:
            columns = driver_for(record.type, self.connection_factory).columns(record.connection, schema_name, table_name)
        except Exception as exc:
            raise _public_error(exc) from exc
        payload = payload if isinstance(payload, Mapping) else {}
        requested_name = payload.get("name", table_name)
        model_name = _safe_model_name(requested_name)
        metadata_path = f"models/{model_name}/metadata.yml"
        if any(item.get("path") == metadata_path for item in self.project.files()) and not bool(payload.get("overwrite")):
            raise ApiServiceError("FILE_EXISTS", "model already exists; pass overwrite=true to replace it", status=409)
        primary = next((item["name"] for item in columns if item.get("primaryKey")), None)
        model_columns: list[dict[str, Any]] = []
        for column in columns:
            item: dict[str, Any] = {"name": column["name"], "type": _wren_type(column.get("type") or column.get("dataType"))}
            if column.get("primaryKey"):
                item["is_primary_key"] = True
            if column.get("nullable") is False:
                item["not_null"] = True
            model_columns.append(item)
        model: dict[str, Any] = {
            "name": model_name,
            "table_reference": {"schema": schema_name, "table": table_name},
            "columns": model_columns,
        }
        if primary:
            model["primary_key"] = primary
        content = yaml.safe_dump(model, allow_unicode=True, sort_keys=False)
        draft = self.project.put_file(metadata_path, content)
        return {"model": model, "file": metadata_path, "draft": True, "revision": draft["revision"]}

    # ---- project files and lifecycle ------------------------------------

    def import_project(self, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        payload = payload if isinstance(payload, Mapping) else {}
        source = payload.get("path") or payload.get("projectDir")
        files = payload.get("files")
        if files is not None and not isinstance(files, list):
            raise ApiServiceError("INVALID_IMPORT", "files must be a list")
        try:
            return self.project.import_project(source, files)
        except Exception as exc:
            raise _public_error(exc) from exc

    def files(self) -> list[dict[str, Any]]:
        return self.project.files()

    def read_file(self, path: Any) -> dict[str, Any]:
        try:
            return self.project.read_file(_required_string(path, "path"))
        except Exception as exc:
            raise _public_error(exc) from exc

    def diff_file(self, path: Any) -> dict[str, Any]:
        try:
            return self.project.diff_file(_required_string(path, "path"))
        except Exception as exc:
            raise _public_error(exc) from exc

    def semantic_project(self) -> dict[str, Any]:
        try:
            return self.semantic_models.snapshot()
        except Exception as exc:
            raise _public_error(exc) from exc

    def save_semantic_model(self, model_name: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.semantic_models.save_model(model_name, payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def save_relationships(self, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.semantic_models.save_relationships(payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    # ---- knowledge governance ------------------------------------------

    def list_rules(self) -> dict[str, Any]:
        try:
            return self.rules.list()
        except Exception as exc:
            raise _public_error(exc) from exc

    def get_rule(self, rule_id: str) -> dict[str, Any]:
        try:
            return self.rules.get(rule_id)
        except Exception as exc:
            raise _public_error(exc) from exc

    def create_rule(self, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.rules.create(payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def update_rule(self, rule_id: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.rules.save(rule_id, payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def set_rule_enabled(self, rule_id: str, enabled: bool, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self.rules.set_enabled(rule_id, enabled, payload)
        except Exception as exc:
            raise _public_error(exc) from exc

    def delete_rule(self, rule_id: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self.rules.delete(rule_id, payload)
        except Exception as exc:
            raise _public_error(exc) from exc

    def list_sql_candidates(self, status: Any = None) -> dict[str, Any]:
        try:
            return self.sql_candidates.list(status if status is not None else None)
        except Exception as exc:
            raise _public_error(exc) from exc

    def get_sql_candidate(self, candidate_id: str) -> dict[str, Any]:
        try:
            return self.sql_candidates.get(candidate_id)
        except Exception as exc:
            raise _public_error(exc) from exc

    def submit_sql_candidate(self, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.sql_candidates.submit(payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def update_sql_candidate(self, candidate_id: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self.sql_candidates.update_pending(candidate_id, payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def reject_sql_candidate(self, candidate_id: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        payload = payload if isinstance(payload, Mapping) else {}
        try:
            return self.sql_candidates.mark_review(
                candidate_id,
                "rejected",
                note=payload.get("reviewNote", payload.get("note")),
                reviewer=payload.get("reviewer", payload.get("reviewedBy")),
                extra=payload,
            )
        except Exception as exc:
            raise _public_error(exc) from exc

    def resubmit_sql_candidate(self, candidate_id: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self.sql_candidates.reset_rejected(candidate_id, payload)
        except Exception as exc:
            raise _public_error(exc) from exc

    def validate_sql_candidate(self, candidate_id: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        try:
            candidate = self.sql_candidates.get(candidate_id)
            body = payload if isinstance(payload, Mapping) else {}
            return validate_review_sql(body.get("sql", candidate.get("sql")))
        except Exception as exc:
            raise _public_error(exc) from exc

    def approve_sql_candidate(self, candidate_id: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Approve a candidate and create its SQL example as one draft step.

        The project draft is applied before the private queue state changes.
        If persisting the queue fails, the exact previous draft entries are
        restored, so an approval can never report success with a half-written
        SQL file.
        """

        body = payload if isinstance(payload, Mapping) else {}
        try:
            candidate = self.sql_candidates.get(candidate_id)
            if candidate.get("status") not in {"pending", "approved"}:
                raise ProjectError("SQL_CANDIDATE_STATE", "only pending SQL candidates can be approved")
            already_approved = candidate.get("status") == "approved"
            slug = body.get("slug", candidate.get("slug"))
            # A candidate generated by this service always has a validated
            # slug.  A reviewer may supply a replacement, but it remains a
            # single component; this explicitly rejects ``../`` paths.
            slug = _safe_slug(slug, name="slug")
            if already_approved:
                approved_path = candidate.get("approvedPath")
                if not isinstance(approved_path, str):
                    raise ProjectError("INVALID_KNOWLEDGE_STATE", "approved candidate has no safe output path")
                approved_parts = approved_path.split("/")
                if len(approved_parts) != 3 or approved_parts[:2] != SQL_ROOT.split("/") or not approved_parts[2].endswith(".md"):
                    raise ProjectError("INVALID_PATH", "approved SQL output path is invalid")
                approved_slug = _safe_slug(approved_parts[2][:-3], name="slug")
                if slug != approved_slug:
                    raise ProjectError("SQL_CANDIDATE_LOCKED", "approved SQL candidates cannot be moved")
                relative = approved_path
                # Approval is idempotent for a durable queue record, but the
                # approved SQL itself is immutable.
                if any(key in body for key in ("question", "nl", "sql")):
                    raise ProjectError("SQL_CANDIDATE_LOCKED", "approved SQL candidates cannot be edited")
            else:
                relative = f"{SQL_ROOT}/{slug}.md"
            question = body.get("question", body.get("nl", candidate.get("question", "")))
            if not isinstance(question, str) or not question.strip():
                raise ApiServiceError("INVALID_KNOWLEDGE", "question must be a non-empty string")
            _assert_safe_knowledge_text(question, "SQL candidate")
            edited_sql = body.get("sql", candidate.get("sql", ""))
            if not isinstance(edited_sql, str) or not edited_sql.strip():
                raise ApiServiceError("INVALID_KNOWLEDGE", "sql must be a non-empty string")
            _assert_safe_knowledge_text(edited_sql, "SQL candidate")
            validate_review_sql(edited_sql)
            note = body.get("note", candidate.get("reviewNote") if already_approved else None)
            if note is not None:
                if not isinstance(note, str):
                    raise ApiServiceError("INVALID_KNOWLEDGE", "note must be a string")
                _assert_safe_knowledge_text(note, "SQL review note")
            rendered = sql_markdown(
                question,
                edited_sql,
                note=note,
            )
            existing = None
            try:
                existing = self.project.read_file(relative)["content"]
            except ProjectError as exc:
                if exc.code != "FILE_NOT_FOUND":
                    raise
            if existing is not None and existing != rendered:
                raise ApiServiceError("FILE_EXISTS", "an SQL example already exists at this path", status=409)

            # ``put_files`` is the project transaction primitive.  Keep the
            # prior draft entry so queue persistence failure can roll it back.
            with self.project._lock:  # type: ignore[attr-defined]
                had_previous = relative in self.project.drafts
                previous = self.project.drafts.get(relative)
                self.project.put_file(relative, rendered)
                try:
                    reviewed = self.sql_candidates.set_approved(
                        candidate_id,
                        relative,
                        reviewer=body.get("reviewer", body.get("reviewedBy")) if isinstance(body.get("reviewer", body.get("reviewedBy")), str) else None,
                        note=body.get("reviewNote", body.get("note")) if isinstance(body.get("reviewNote", body.get("note")), str) else None,
                        updates={
                            **({"question": question} if question != candidate.get("question") else {}),
                            **({"sql": edited_sql} if edited_sql != candidate.get("sql") else {}),
                            **({"slug": slug} if slug != candidate.get("slug") else {}),
                        },
                    )
                except Exception:
                    if had_previous:
                        self.project.drafts[relative] = previous  # type: ignore[assignment]
                    else:
                        self.project.drafts.pop(relative, None)
                    raise
            return {"candidate": reviewed, "approved": True, "path": relative, "draft": True, "needsPublish": True, **({"duplicate": True} if already_approved else {})}
        except Exception as exc:
            raise _public_error(exc) from exc

    # ---- cube metadata --------------------------------------------------

    def cubes_snapshot(self) -> dict[str, Any]:
        try:
            return self.cubes.snapshot()
        except Exception as exc:
            raise _public_error(exc) from exc

    def get_cube(self, cube_name: str) -> dict[str, Any]:
        try:
            return self.cubes.get_cube(cube_name)
        except Exception as exc:
            raise _public_error(exc) from exc

    def create_cube(self, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.cubes.create_cube(payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def validate_cube(self, cube_name: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.cubes.validate(cube_name, payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def save_cube(self, cube_name: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.cubes.save_cube(cube_name, payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def delete_cube(self, cube_name: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.cubes.delete_cube(cube_name, payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    # ---- view metadata --------------------------------------------------

    def views_snapshot(self) -> dict[str, Any]:
        try:
            return self.views.snapshot()
        except Exception as exc:
            raise _public_error(exc) from exc

    def get_view(self, view_name: str) -> dict[str, Any]:
        try:
            return self.views.get_view(view_name)
        except Exception as exc:
            raise _public_error(exc) from exc

    def create_view(self, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.views.create_view(payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def validate_view(self, view_name: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.views.validate(view_name, payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def save_view(self, view_name: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.views.save_view(view_name, payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def delete_view(self, view_name: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self.views.delete_view(view_name, payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def preview_view(self, view_name: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            # Preserve VIEW_NOT_FOUND semantics before invoking Wren. The
            # preview SQL itself is generated server-side from this record.
            view = self.views.get_view(view_name)
            return self.view_preview.run(str(view["name"]), payload if isinstance(payload, Mapping) else {})
        except Exception as exc:
            raise _public_error(exc) from exc

    def put_file(self, path: Any, payload: Mapping[str, Any] | str | None) -> dict[str, Any]:
        path = _required_string(path, "path")
        if isinstance(payload, str):
            content = payload
            delete = False
            expected = None
        elif isinstance(payload, Mapping):
            content = payload.get("content")
            delete = bool(payload.get("delete", False))
            expected = payload.get("expectedRevision")
            if expected is not None and not isinstance(expected, str):
                raise ApiServiceError("INVALID_PARAMS", "expectedRevision must be a string")
        elif payload is None:
            content = None
            delete = False
            expected = None
        else:
            raise ApiServiceError("INVALID_PARAMS", "request body must be an object")
        try:
            return self.project.put_file(path, content, delete=delete, expected_revision=expected)
        except Exception as exc:
            raise _public_error(exc) from exc

    def validate_project(self) -> dict[str, Any]:
        try:
            return self.project.validate()
        except Exception as exc:
            raise _public_error(exc) from exc

    def publish_project(self, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        payload = payload if isinstance(payload, Mapping) else {}
        label = payload.get("label")
        if label is not None and (not isinstance(label, str) or len(label) > 120):
            raise ApiServiceError("INVALID_PARAMS", "label must be a short string")
        try:
            return self.project.publish(label=label)
        except Exception as exc:
            raise _public_error(exc) from exc

    def versions(self) -> list[dict[str, Any]]:
        return self.project.versions()

    def rollback(self, version_id: str) -> dict[str, Any]:
        try:
            return self.project.rollback(_required_string(version_id, "versionId"))
        except Exception as exc:
            raise _public_error(exc) from exc

    def semantic_index_status(self) -> dict[str, Any]:
        try:
            return self.project.semantic_index_status()
        except Exception as exc:
            raise _public_error(exc) from exc

    def rebuild_semantic_index(self) -> dict[str, Any]:
        try:
            return self.project.rebuild_semantic_index()
        except Exception as exc:
            raise _public_error(exc) from exc

    # ---- request dispatch ------------------------------------------------

    def dispatch(self, method: str, path: str, query: Mapping[str, Any] | None = None, body: Any = None) -> tuple[int, dict[str, Any]]:
        # Regression readers pin Console configuration without blocking Core
        # cancellation or current-state authorization. Every Console mutation
        # uses the same project lock for its check and write.
        if method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            with self.project._lock:
                if getattr(self.project, "_regression_readers", 0):
                    return 409, {"__error__": {"code": "REGRESSION_ENVIRONMENT_BUSY", "message": "configuration cannot change during a regression batch"}}
                return self._dispatch_unlocked(method, path, query, body)
        return self._dispatch_unlocked(method, path, query, body)

    def _dispatch_unlocked(self, method: str, path: str, query: Mapping[str, Any] | None = None, body: Any = None) -> tuple[int, dict[str, Any]]:
        """Dispatch one REST request and return ``(status, data)``.

        The HTTP adapter serializes this direct resource/error shape; keeping
        dispatch pure makes endpoint tests fast and avoids requiring an HTTP
        client library.
        """

        query = query or {}
        clean_path = path.rstrip("/") or "/"
        try:
            if method == "GET" and clean_path == "/api/health":
                return 200, self.health()
            if method == "GET" and clean_path == "/api/project":
                return 200, self.project_overview()
            if method == "GET" and clean_path == "/api/mcp-integration":
                return 200, self.mcp_integration()
            if method == "GET" and clean_path == "/api/datasource-types":
                return 200, self.datasource_type_list()
            if method == "GET" and clean_path == "/api/datasources":
                return 200, self.list_datasources()
            if method == "POST" and clean_path == "/api/datasources":
                return 201, self.create_datasource(body if isinstance(body, Mapping) else {})
            match = re.fullmatch(r"/api/datasources/([^/]+)", clean_path)
            if match:
                datasource_id = match.group(1)
                if method == "GET":
                    return 200, self.get_datasource(datasource_id)
                if method == "PUT":
                    return 200, self.update_datasource(datasource_id, body if isinstance(body, Mapping) else {})
                if method == "DELETE":
                    return 200, self.delete_datasource(datasource_id)
            match = re.fullmatch(r"/api/datasources/([^/]+)/test", clean_path)
            if match and method == "POST":
                return 200, self.test_datasource(match.group(1))
            match = re.fullmatch(r"/api/datasources/([^/]+)/activate", clean_path)
            if match and method == "POST":
                return 200, self.activate_datasource(match.group(1))
            match = re.fullmatch(r"/api/datasources/([^/]+)/schemas", clean_path)
            if match and method == "GET":
                return 200, self.datasource_schemas(match.group(1))
            match = re.fullmatch(r"/api/datasources/([^/]+)/tables", clean_path)
            if match and method == "GET":
                return 200, self.datasource_tables(match.group(1), query.get("schema"))
            match = re.fullmatch(r"/api/datasources/([^/]+)/columns", clean_path)
            if match and method == "GET":
                return 200, self.datasource_columns(match.group(1), query.get("schema"), query.get("table"))
            match = re.fullmatch(r"/api/datasources/([^/]+)/(?:models|generate-model)", clean_path)
            if match and method == "POST":
                return 201, self.generate_model(match.group(1), query.get("schema") or (body or {}).get("schema") if isinstance(body, Mapping) else query.get("schema"), query.get("table") or (body or {}).get("table") if isinstance(body, Mapping) else query.get("table"), body if isinstance(body, Mapping) else {})
            if method == "POST" and clean_path in {"/api/project/model", "/api/project/models"}:
                if not isinstance(body, Mapping):
                    raise ApiServiceError("INVALID_PARAMS", "request body must be an object")
                datasource_id = body.get("datasourceId") or body.get("dataSourceId")
                return 201, self.generate_model(datasource_id, body.get("schema"), body.get("table"), body)
            if method == "POST" and clean_path == "/api/project/import":
                return 200, self.import_project(body if isinstance(body, Mapping) else {})
            if method == "GET" and clean_path == "/api/project/files":
                return 200, self.files()
            if method == "GET" and clean_path == "/api/semantic-project":
                return 200, self.semantic_project()
            match = re.fullmatch(r"/api/semantic-models/([^/]+)", clean_path)
            if match and method == "PUT":
                return 200, self.save_semantic_model(match.group(1), body if isinstance(body, Mapping) else {})
            if method == "PUT" and clean_path == "/api/semantic-relationships":
                return 200, self.save_relationships(body if isinstance(body, Mapping) else {})
            if method == "GET" and clean_path in {"/api/knowledge/rules", "/api/rules"}:
                result = self.list_rules()
                return 200, result
            if method == "POST" and clean_path in {"/api/knowledge/rules", "/api/rules"}:
                result = self.create_rule(body if isinstance(body, Mapping) else {})
                return 201, result
            match = re.fullmatch(r"/api/(?:knowledge/)?rules/([^/]+)", clean_path)
            if match:
                rule_id = match.group(1)
                if method == "GET":
                    return 200, self.get_rule(rule_id)
                if method == "PUT":
                    return 200, self.update_rule(rule_id, body if isinstance(body, Mapping) else {})
                if method == "DELETE":
                    return 200, self.delete_rule(rule_id, body if isinstance(body, Mapping) else {})
            match = re.fullmatch(r"/api/(?:knowledge/)?rules/([^/]+)/(enable|disable|toggle)", clean_path)
            if match and method == "POST":
                action = match.group(2)
                if action == "toggle":
                    current = self.get_rule(match.group(1))
                    enabled = not bool(current.get("enabled", True))
                else:
                    enabled = action == "enable"
                return 200, self.set_rule_enabled(match.group(1), enabled, body if isinstance(body, Mapping) else {})
            if method == "GET" and clean_path in {
                "/api/knowledge/sql-candidates",
                "/api/sql-candidates",
                "/api/knowledge/sql/review",
            }:
                return 200, self.list_sql_candidates(query.get("status"))
            if method == "POST" and clean_path in {
                "/api/knowledge/sql-candidates",
                "/api/sql-candidates",
            }:
                result = self.submit_sql_candidate(body if isinstance(body, Mapping) else {})
                return (201 if result.get("created") else 200), result
            match = re.fullmatch(r"/api/(?:knowledge/)?sql-candidates/([^/]+)", clean_path)
            if match:
                if method == "GET":
                    return 200, self.get_sql_candidate(match.group(1))
                if method == "PUT":
                    return 200, {"candidate": self.update_sql_candidate(match.group(1), body if isinstance(body, Mapping) else {})}
            match = re.fullmatch(r"/api/(?:knowledge/)?sql-candidates/([^/]+)/(validate|approve|reject|resubmit)", clean_path)
            if match and method == "POST":
                candidate_id, action = match.groups()
                payload = body if isinstance(body, Mapping) else {}
                if action == "validate":
                    return 200, self.validate_sql_candidate(candidate_id, payload)
                if action == "approve":
                    return 200, self.approve_sql_candidate(candidate_id, payload)
                if action == "reject":
                    return 200, {"candidate": self.reject_sql_candidate(candidate_id, payload), "rejected": True}
                return 200, {"candidate": self.resubmit_sql_candidate(candidate_id, payload), "resubmitted": True}
            if method == "GET" and clean_path == "/api/cubes":
                return 200, self.cubes_snapshot()
            if method == "POST" and clean_path == "/api/cubes":
                return 201, self.create_cube(body if isinstance(body, Mapping) else {})
            match = re.fullmatch(r"/api/cubes/([^/]+)/validate", clean_path)
            if match and method == "POST":
                return 200, self.validate_cube(match.group(1), body if isinstance(body, Mapping) else {})
            match = re.fullmatch(r"/api/cubes/([^/]+)", clean_path)
            if match:
                if method == "GET":
                    return 200, self.get_cube(match.group(1))
                if method == "PUT":
                    return 200, self.save_cube(match.group(1), body if isinstance(body, Mapping) else {})
                if method == "DELETE":
                    return 200, self.delete_cube(match.group(1), body if isinstance(body, Mapping) else {})
            if method == "GET" and clean_path == "/api/views":
                return 200, self.views_snapshot()
            if method == "POST" and clean_path == "/api/views":
                return 201, self.create_view(body if isinstance(body, Mapping) else {})
            match = re.fullmatch(r"/api/views/([^/]+)/validate", clean_path)
            if match and method == "POST":
                return 200, self.validate_view(match.group(1), body if isinstance(body, Mapping) else {})
            match = re.fullmatch(r"/api/views/([^/]+)/preview", clean_path)
            if match and method == "POST":
                return 200, self.preview_view(match.group(1), body if isinstance(body, Mapping) else {})
            match = re.fullmatch(r"/api/views/([^/]+)", clean_path)
            if match:
                if method == "GET":
                    return 200, self.get_view(match.group(1))
                if method == "PUT":
                    return 200, self.save_view(match.group(1), body if isinstance(body, Mapping) else {})
                if method == "DELETE":
                    return 200, self.delete_view(match.group(1), body if isinstance(body, Mapping) else {})
            if method == "GET" and clean_path == "/api/project/file":
                return 200, self.read_file(query.get("path"))
            if method == "GET" and clean_path == "/api/project/diff":
                return 200, self.diff_file(query.get("path"))
            if method == "PUT" and clean_path == "/api/project/file":
                return 200, self.put_file(query.get("path"), body)
            if method == "POST" and clean_path == "/api/project/validate":
                return 200, self.validate_project()
            if method == "POST" and clean_path == "/api/project/publish":
                return 200, self.publish_project(body if isinstance(body, Mapping) else {})
            if method == "GET" and clean_path == "/api/project/semantic-index":
                return 200, self.semantic_index_status()
            if method == "POST" and clean_path == "/api/project/semantic-index/rebuild":
                return 200, self.rebuild_semantic_index()
            if method == "GET" and clean_path == "/api/versions":
                return 200, self.versions()
            match = re.fullmatch(r"/api/versions/([^/]+)/rollback", clean_path)
            if match and method == "POST":
                return 200, self.rollback(match.group(1))
            raise ApiServiceError("NOT_FOUND", "API route was not found", status=404)
        except Exception as exc:
            error = _public_error(exc)
            return error.status, {"__error__": {"code": error.code, "message": error.safe_message, **({"details": error.details} if error.details else {})}}

    def _record(self, datasource_id: str) -> DatasourceRecord:
        if not isinstance(datasource_id, str) or datasource_id not in self.datasources:
            raise ApiServiceError("DATASOURCE_NOT_FOUND", "datasource was not found", status=404)
        return self.datasources[datasource_id]

    @staticmethod
    def _connection_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
        nested = payload.get("connection")
        source: Mapping[str, Any] = nested if isinstance(nested, Mapping) else payload
        result: dict[str, Any] = {}
        for key, value in source.items():
            if key in {"id", "name", "type", "datasource", "connection"}:
                continue
            if is_sensitive_key(key) or key in {"host", "port", "database", "user", "sslmode", "ssl_mode", "connectionUrl", "connectionURL", "connection_url", "dsn", "bigquery_type"}:
                # Credentials are accepted in the private record but never
                # copied to a public payload or project file.
                result[key] = value
            elif isinstance(value, (str, int, float, bool)) or value is None:
                result[key] = value
        return result


def _safe_model_name(value: Any) -> str:
    name = _required_string(value, "name")
    if not _IDENTIFIER.fullmatch(name):
        name = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_") or "model"
    if name[0].isdigit():
        name = "model_" + name
    return name[:120]


def _wren_type(value: Any) -> str:
    raw = str(value or "UNKNOWN").upper()
    if any(token in raw for token in ("INT", "SERIAL")):
        return "INTEGER"
    if any(token in raw for token in ("DECIMAL", "NUMERIC", "MONEY", "REAL", "DOUBLE", "FLOAT")):
        return "DECIMAL"
    if any(token in raw for token in ("DATE", "TIME", "TIMESTAMP")):
        return "TIMESTAMP" if "TIME" in raw else "DATE"
    if any(token in raw for token in ("BOOL",)):
        return "BOOLEAN"
    if any(token in raw for token in ("JSON", "XML")):
        return "JSON"
    return "VARCHAR"


__all__ = ["ApiServiceError", "SemanticConsoleService"]
