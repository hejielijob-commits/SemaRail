"""Authenticated SemaRail MCP over stateless Streamable HTTP."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.server import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse

try:
    from .access_control import AccessControlError, AccessControlStore, BOOTSTRAP_SUBJECT_ID
    from .artifact_store import ArtifactDownload, ArtifactError
    from .conversation_feedback import register_conversation_feedback
    from .project import ProjectStore
    from .runtime_rpc import RuntimeRpcGateway
except ImportError:  # pragma: no cover - direct module loading
    from access_control import AccessControlError, AccessControlStore, BOOTSTRAP_SUBJECT_ID  # type: ignore[no-redef]
    from artifact_store import ArtifactDownload, ArtifactError  # type: ignore[no-redef]
    from conversation_feedback import register_conversation_feedback  # type: ignore[no-redef]
    from project import ProjectStore  # type: ignore[no-redef]
    from runtime_rpc import RuntimeRpcGateway  # type: ignore[no-redef]


DEFAULT_REMOTE_MCP_HOST = "127.0.0.1"
DEFAULT_REMOTE_MCP_PORT = 48764


class _CoreResult(dict[str, Any]):
    """Keep Core correlation separate from MCP's structured tool result."""

    def __init__(self, result: Mapping[str, Any], trace_id: str) -> None:
        super().__init__(result)
        self.trace_id = trace_id


class _CoreToolError(ToolError):
    def __init__(self, error: Mapping[str, Any], trace_id: str) -> None:
        super().__init__(json.dumps(dict(error), ensure_ascii=False, separators=(",", ":")))
        self.trace_id = trace_id
        self.query_id: str | None = None


def _mcp_result(result: Mapping[str, Any]) -> CallToolResult:
    data = dict(result)
    trace_id = getattr(result, "trace_id", None)
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False, indent=2))],
        structuredContent=data,
        **({"_meta": {"traceId": trace_id}} if isinstance(trace_id, str) else {}),
    )


def _mcp_failure(error: _CoreToolError) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=str(error))],
        isError=True,
        _meta={"traceId": error.trace_id, **({"queryId": error.query_id} if getattr(error, "query_id", None) else {})},
    )


class SemaRailTokenVerifier:
    """Adapt the control-plane API keys to the MCP SDK bearer boundary."""

    def __init__(self, store: AccessControlStore) -> None:
        self.store = store

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            auth = self.store.authenticate(f"Bearer {token}")
        except AccessControlError:
            return None
        # The bootstrap credential exists only for loopback administration and
        # must never become a reusable bearer credential on a network-facing
        # MCP endpoint. Remote MCP accepts managed, revocable identities only.
        if auth.subject.id == BOOTSTRAP_SUBJECT_ID:
            return None
        return AccessToken(
            token=token,
            client_id=auth.subject.id,
            subject=auth.subject.id,
            scopes=["semarail"],
            claims={
                "organizationId": auth.subject.organization_id,
                "subjectType": auth.subject.kind,
                **({"credentialId": auth.credential_id} if auth.credential_id else {}),
            },
        )


class RuntimeMcpBridge:
    """Translate stable MCP tools into the authenticated Core RPC contract."""

    def __init__(self, gateway: RuntimeRpcGateway, *, artifact_base_url: str | None = None) -> None:
        self.gateway = gateway
        self.artifact_base_url = artifact_base_url

    async def call(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        access = get_access_token()
        if access is None or not access.token:
            raise ToolError("authentication is required")
        request_id = f"remote-mcp-{uuid.uuid4().hex}"
        status, response = await asyncio.to_thread(
            self.gateway.dispatch,
            {
                "protocolVersion": "3",
                "id": request_id,
                "method": method,
                "params": dict(params),
            },
            f"Bearer {access.token}",
            transport="remote-mcp",
            artifact_base_url=self.artifact_base_url,
        )
        if status != 200 or response.get("ok") is not True:
            error = response.get("error")
            safe = error if isinstance(error, Mapping) else {
                "code": "INTERNAL_ERROR",
                "phase": "remote-mcp",
                "message": "SemaRail operation failed",
                "retryable": False,
            }
            trace_id = response.get("traceId")
            if isinstance(trace_id, str) and trace_id.startswith("trace-"):
                raise _CoreToolError(safe, trace_id)
            raise ToolError(json.dumps(dict(safe), ensure_ascii=False, separators=(",", ":")))
        result = response.get("result")
        if not isinstance(result, Mapping):
            raise ToolError("SemaRail operation returned an invalid result")
        trace_id = response.get("traceId")
        if not isinstance(trace_id, str) or not trace_id.startswith("trace-"):
            raise ToolError("SemaRail operation returned an invalid trace identifier")
        return _CoreResult(result, trace_id)

    async def submit_feedback(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        access = get_access_token()
        if access is None or not access.token:
            raise ToolError("authentication is required")
        status, response = await asyncio.to_thread(
            self.gateway.submit_feedback, dict(payload), f"Bearer {access.token}"
        )
        if status != 201:
            safe = {
                "code": response.get("code", "FEEDBACK_SUBMISSION_FAILED"),
                "message": response.get("message", "feedback could not be saved"),
            }
            raise ToolError(json.dumps(safe, ensure_ascii=False, separators=(",", ":")))
        return response


def _readonly(title: str, *, idempotent: bool = True) -> ToolAnnotations:
    return ToolAnnotations(
        title=title,
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=idempotent,
        openWorldHint=False,
    )


def _write(title: str) -> ToolAnnotations:
    return ToolAnnotations(
        title=title,
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )


def _stateful(title: str) -> ToolAnnotations:
    return ToolAnnotations(title=title, readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


def create_remote_mcp_server(
    *,
    project: str | Path,
    state_dir: str | Path | None = None,
    host: str = DEFAULT_REMOTE_MCP_HOST,
    port: int = DEFAULT_REMOTE_MCP_PORT,
    allowed_hosts: Sequence[str] | None = None,
    gateway: RuntimeRpcGateway | None = None,
    artifact_base_url: str | None = None,
) -> FastMCP:
    """Create one authenticated, stateless Streamable HTTP MCP server."""

    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65_535:
        raise ValueError("remote MCP port is invalid")
    project_store = gateway.project if gateway is not None else ProjectStore(project, state_dir=state_dir)
    runtime = gateway or RuntimeRpcGateway(project_store)
    verifier = SemaRailTokenVerifier(runtime.access_control)
    defaults = [f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"]
    safe_hosts = list(allowed_hosts) if allowed_hosts is not None else defaults
    if not safe_hosts or any(not isinstance(item, str) or not item.strip() for item in safe_hosts):
        raise ValueError("at least one allowed Host header is required")
    issuer_host = "localhost" if host in {"127.0.0.1", "::1"} else host
    trusted_artifact_base_url = artifact_base_url
    if trusted_artifact_base_url is None:
        artifact_host = "localhost" if host in {"127.0.0.1", "::1"} else host
        authority = f"[{artifact_host}]" if ":" in artifact_host and not artifact_host.startswith("[") else artifact_host
        trusted_artifact_base_url = f"http://{authority}:{port}"
    # RuntimeRpcGateway performs strict HTTP(S)/authority validation.  Do it
    # once at server construction, before any tool can emit a URL.
    trusted_artifact_base_url = runtime._validate_artifact_base_url(trusted_artifact_base_url)  # noqa: SLF001
    bridge = RuntimeMcpBridge(runtime, artifact_base_url=trusted_artifact_base_url)
    server = FastMCP(
        "semarail",
        instructions=(
            "Use SemaRail context and planning before governed execution. "
            "Every operation is authorized against the current service-account or employee policy."
        ),
        host=host,
        port=port,
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        token_verifier=verifier,
        auth=AuthSettings(
            issuer_url=f"http://{issuer_host}:{port}",
            resource_server_url=None,
            required_scopes=[],
        ),
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=safe_hosts,
            allowed_origins=[],
        ),
        log_level="WARNING",
    )

    @server.custom_route(
        "/api/v1/artifacts/{artifact_id}/download",
        methods=["GET"],
        name="semarail_artifact_download",
        include_in_schema=False,
    )
    async def semarail_artifact_download(request: Request) -> StreamingResponse | JSONResponse:
        """Stream a Core-owned artifact; custom routes do not redirect."""

        artifact_id = request.path_params.get("artifact_id", "")
        token = request.query_params.get("token", "")
        try:
            download = await asyncio.to_thread(
                runtime.download_artifact,
                artifact_id,
                token,
                request.headers.get("authorization"),
                transport="remote-mcp",
            )
        except (ArtifactError, AccessControlError) as exc:
            return JSONResponse(
                {"code": exc.code, "message": exc.safe_message},
                status_code=exc.status,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
        if not isinstance(download, ArtifactDownload):  # pragma: no cover - gateway contract guard
            return JSONResponse(
                {"code": "ARTIFACT_UNAVAILABLE", "message": "artifact is unavailable"},
                status_code=404,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )

        async def chunks() -> Any:
            try:
                with download.path.open("rb") as stream:
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        yield chunk
            except OSError:
                return

        metadata = download.metadata
        return StreamingResponse(
            chunks(),
            media_type=metadata.content_type.split(";", 1)[0],
            headers={
                "Content-Disposition": f'attachment; filename="{metadata.filename}"',
                "Cache-Control": "no-store",
                "Pragma": "no-cache",
                "Content-Length": str(metadata.size or 0),
                "X-Content-Type-Options": "nosniff",
            },
        )

    @server.tool(annotations=_readonly("Validate the SemaRail semantic project"))
    async def semarail_validate_project() -> CallToolResult:
        return _mcp_result(await bridge.call("project.validate", {}))

    @server.tool(annotations=_readonly("List SemaRail semantic models"))
    async def semarail_list_models() -> CallToolResult:
        return _mcp_result(await bridge.call("project.describe", {}))

    @server.tool(annotations=_readonly("Get SemaRail semantic context"))
    async def semarail_get_context(
        question: str,
        context_version: int | None = None,
        budgets: dict[str, Any] | None = None,
        include_retrieval_trace: bool = False,
    ) -> CallToolResult:
        """Return bounded context with explicit evidence roles.

        Treat v2 schema/relationships/metrics as published facts, mandatory
        rules as constraints, other rules as guidance, and SQL examples only
        as references to adapt and re-plan. Retrieval trace is diagnostic
        selection evidence and must not become query or answer content.
        """
        params: dict[str, Any] = {"question": question}
        if context_version is not None:
            params["contextVersion"] = context_version
        if budgets is not None:
            params["budgets"] = budgets
        result = await bridge.call("context.ask", params)
        if include_retrieval_trace:
            return _mcp_result(result)
        agent_context = _CoreResult(result, result.trace_id)
        agent_context.pop("retrievalTrace", None)
        agent_context.pop("retrievalSummary", None)
        return _mcp_result(agent_context)

    @server.tool(annotations=_readonly("Plan a SemaRail semantic query"))
    async def semarail_plan_query(semantic_sql: str) -> CallToolResult:
        return _mcp_result(await bridge.call("query.dryPlan", {"semanticSql": semantic_sql}))

    @server.tool(annotations=_stateful("Prepare and confirm a SemaRail query"))
    async def semarail_prepare_query(
        question: str,
        semantic_sql: str,
        conditions: dict[str, Any] | None = None,
        confirmed_conditions: list[str] | None = None,
    ) -> CallToolResult:
        return _mcp_result(await bridge.call(
            "query.prepare",
            {
                "question": question,
                "semanticSql": semantic_sql,
                "conditions": conditions or {},
                "confirmedConditions": confirmed_conditions or [],
            },
        ))

    # All stateless HTTP requests share this server-owned execution registry.
    # A cancellation notification can arrive in a different MCP session, so
    # callers may preallocate a correlation ID and cancel via the same runtime.
    active_queries: dict[str, str] = {}

    @server.tool(annotations=_readonly("Run a governed SemaRail query", idempotent=False))
    async def semarail_governed_query(
        question: str,
        semantic_sql: str,
        chart_intent: Literal["auto", "table", "line", "bar", "pie"] = "auto",
        preparation_id: str | None = None,
        query_id: str | None = None,
    ) -> CallToolResult:
        """Run a query with an optional caller-owned cancellation correlation ID."""
        if query_id is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", query_id):
            raise ToolError("query_id must be a bounded query identifier")
        query_id = query_id or f"remote-mcp-query-{uuid.uuid4().hex}"
        access = get_access_token()
        if access is None or not access.client_id:
            raise ToolError("authentication is required")
        if query_id in active_queries:
            raise ToolError("query identifier is already active")
        active_queries[query_id] = access.client_id
        try:
            return _mcp_result(await bridge.call(
                "query.run",
                {
                    "question": question,
                    "semanticSql": semantic_sql,
                    "chartIntent": chart_intent,
                    "queryId": query_id,
                    **({"preparationId": preparation_id} if preparation_id is not None else {}),
                },
            ))
        except _CoreToolError as error:
            # Keep a denied/blocked query addressable by the independent evidence tool.
            error.query_id = query_id
            raise
        except asyncio.CancelledError:
            try:
                await asyncio.shield(bridge.call("query.cancel", {"queryId": query_id}))
            except Exception:
                pass
            raise
        finally:
            active_queries.pop(query_id, None)

    @server.tool(annotations=_write("Cancel the caller's active SemaRail query"))
    async def semarail_cancel_query(query_id: str) -> CallToolResult:
        """Best-effort cancellation in the originating MCP runtime and identity."""
        access = get_access_token()
        if access is None or active_queries.get(query_id) != access.client_id:
            raise ToolError("query is not active for this identity")
        return _mcp_result(await bridge.call("query.cancel", {"queryId": query_id}))

    @server.tool(annotations=_readonly("Read Core-generated business query evidence"))
    async def semarail_get_query_evidence(query_id: str) -> CallToolResult:
        """Read the original caller's current-permission-checked evidence; no result rows."""
        return _mcp_result(await bridge.call("query.evidence", {"queryId": query_id}))

    @server.tool(annotations=_write("Submit SemaRail query feedback"))
    async def semarail_submit_feedback(
        reference: str,
        idempotency_key: str,
        category: Literal[
            "ambiguity", "knowledge_gap", "agent_understanding", "sql_generation",
            "permission_configuration", "runtime_failure", "evaluation", "other",
        ],
        description: str,
        expected_behavior: str | None = None,
        question: str | None = None,
        semantic_sql: str | None = None,
        native_sql: str | None = None,
    ) -> dict[str, Any]:
        """Persist explicit user feedback for a caller-owned query or trace."""

        return await bridge.submit_feedback(
            {
                "reference": reference,
                "idempotencyKey": idempotency_key,
                "category": category,
                "description": description,
                **({"expectedBehavior": expected_behavior} if expected_behavior is not None else {}),
                **({"question": question} if question is not None else {}),
                **({"semanticSql": semantic_sql} if semantic_sql is not None else {}),
                **({"nativeSql": native_sql} if native_sql is not None else {}),
            }
        )

    # MCP 1.28's compatibility mode otherwise ignores unknown arguments.
    # Reject them so a caller cannot believe it supplied a Subject, policy,
    # datasource, project path, or credential override that Core did not use.
    for tool in server._tool_manager.list_tools():  # noqa: SLF001 - pinned MCP 1.28 contract
        tool.parameters["additionalProperties"] = False
        tool.fn_metadata.arg_model.model_config["extra"] = "forbid"
        tool.fn_metadata.arg_model.model_rebuild(force=True)
        original = tool.fn

        async def with_core_error_meta(*args: Any, _original: Any = original, **kwargs: Any) -> Any:
            try:
                return await _original(*args, **kwargs)
            except _CoreToolError as exc:
                return _mcp_failure(exc)

        tool.fn = with_core_error_meta

    register_conversation_feedback(server, bridge.submit_feedback)

    return server


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve SemaRail over authenticated MCP Streamable HTTP")
    parser.add_argument("--project", required=True, help="fixed semantic project directory")
    parser.add_argument("--state-dir", help="shared SemaRail control-plane state directory")
    parser.add_argument("--host", default=DEFAULT_REMOTE_MCP_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_REMOTE_MCP_PORT)
    parser.add_argument(
        "--allowed-host",
        action="append",
        dest="allowed_hosts",
        help="allowed HTTP Host header, repeat for multiple public hostnames",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.host not in {"127.0.0.1", "localhost", "::1"} and not args.allowed_hosts:
        parser.error("non-loopback remote MCP requires at least one --allowed-host")
    try:
        server = create_remote_mcp_server(
            project=args.project,
            state_dir=args.state_dir,
            host=args.host,
            port=args.port,
            allowed_hosts=args.allowed_hosts,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    server.run(transport="streamable-http")
    return 0


__all__ = [
    "DEFAULT_REMOTE_MCP_HOST",
    "DEFAULT_REMOTE_MCP_PORT",
    "RuntimeMcpBridge",
    "SemaRailTokenVerifier",
    "create_remote_mcp_server",
    "main",
]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
