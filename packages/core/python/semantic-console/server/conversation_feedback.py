"""Register the shared MCP tool for a user's correction of a prior answer."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field


def register_conversation_feedback(
    server: FastMCP,
    submit: Callable[[Mapping[str, Any]], Awaitable[dict[str, Any]]],
) -> None:
    """Expose the same correction workflow over both MCP transports."""

    @server.tool(annotations=ToolAnnotations(
        title="Record SemaRail answer correction",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ))
    async def semarail_record_correction(
        query_id: Annotated[str, Field(min_length=1, max_length=128)],
        user_excerpt: Annotated[str, Field(min_length=1, max_length=8000)],
        expected_behavior: Annotated[str, Field(min_length=1, max_length=8000)] | None = None,
        original_question: Annotated[str, Field(min_length=1, max_length=8000)] | None = None,
        original_semantic_sql: Annotated[str, Field(min_length=1, max_length=8000)] | None = None,
    ) -> dict[str, Any]:
        """Record explicit negative feedback about a previous SemaRail answer.

        Call when the latest user message explicitly rejects a previous result
        or corrects its metric definition, filters, or other business logic.
        Examples: "这个人数算错了，离职员工不应该计入" or "这个结果不对".
        A new request ("换成上个月"), a question ("包含离职员工吗？"), or a
        quoted complaint about something else is outside this tool's scope.

        Use the queryId from the earlier semarail_governed_query result that
        supported the disputed answer. Skip recording when that query cannot
        be identified unambiguously. Copy only the relevant words from the
        current user's message into user_excerpt. Set expected_behavior
        only to a correction the user supplied. Omit it for plain rejection.
        If visible, copy original_question and original_semantic_sql verbatim
        from the earlier governed query call. These are evidence for replay.
        Continue the conversation after recording. Apply an explicit
        correction to a new query when appropriate, or ask what was wrong.
        """
        reference = query_id.strip()
        excerpt = user_excerpt.strip()
        identity = json.dumps([reference, excerpt], ensure_ascii=False, separators=(",", ":"))
        key = f"conversation-{hashlib.sha256(identity.encode('utf-8')).hexdigest()}"
        return await submit({
            "reference": reference,
            "idempotencyKey": key,
            "category": "other",
            "description": excerpt,
            "evidenceSource": "conversation",
            **({"question": original_question} if original_question is not None else {}),
            **({"semanticSql": original_semantic_sql} if original_semantic_sql is not None else {}),
            **({"expectedBehavior": expected_behavior} if expected_behavior is not None else {}),
        })
