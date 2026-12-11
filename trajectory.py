"""Trajectory-logging middleware: persist the full decision trail of a task to JSONL.

Attach to the main agent AND every subagent graph. Each agent appends events
to ``{log_dir}/{thread_id}.jsonl`` — one file per task thread, so a whole
task's trajectory (main agent decisions, peer exchanges, subagent work) is
recoverable by reading the main thread's file plus the subagent thread files
it references.

Events (one JSON object per line):
    run_start      run began; input tail, and the TaskEvent if a notification woke it
    model_response every model answer: content, tool_calls, token usage
    tool_call      every tool execution: name, args, result (clipped)
    run_end        final answer, status, and snapshots of async_tasks / peer_comm
                   (the coordinator's routing decisions and outcomes)

All writes are best-effort: a logging failure never breaks the agent run.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ContextT,
    ResponseT,
    TracePolicy,
    omit_payload,
)
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langgraph.config import get_config
from langgraph.runtime import Runtime
from langgraph.types import Command

from deepagents.middleware.async_subagents import _launching_agent, _notification_event

logger = logging.getLogger(__name__)

_MAX_FIELD_CHARS = 4000


def _clip(text: str) -> str:
    if len(text) <= _MAX_FIELD_CHARS:
        return text
    return text[:_MAX_FIELD_CHARS] + f"... [clipped, {len(text)} chars total]"


def _message_record(message: BaseMessage) -> dict[str, Any]:
    """A message as a compact JSON-safe record."""
    record: dict[str, Any] = {"type": message.type, "id": message.id}
    content = message.content
    if isinstance(content, str):
        record["content"] = _clip(content)
    else:
        record["content"] = _clip(json.dumps(content, ensure_ascii=False, default=str))
    if isinstance(message, AIMessage):
        if message.tool_calls:
            record["tool_calls"] = [
                {"name": c["name"], "args": _clip(json.dumps(c["args"], ensure_ascii=False, default=str)), "id": c["id"]}
                for c in message.tool_calls
            ]
        if message.usage_metadata:
            record["usage"] = dict(message.usage_metadata)
    if isinstance(message, ToolMessage):
        record["tool_call_id"] = message.tool_call_id
        record["status"] = message.status
    return record


class TrajectoryLogMiddleware(AgentMiddleware[AgentState, ContextT, ResponseT]):
    """Append the agent's full trajectory to a per-thread JSONL file.

    Args:
        log_dir: Directory for trajectory files (created on first write).
        agent_label: Name recorded in each event; defaults to the run's
            ``subagent_name`` / ``graph_id`` metadata, else ``"main"``.
        log_tool_args: Set False to omit tool arguments (e.g. sensitive payloads).
    """

    trace_policy = TracePolicy(process_inputs=omit_payload)

    def __init__(self, *, log_dir: str = "./trajectories", agent_label: str | None = None, log_tool_args: bool = True) -> None:
        super().__init__()
        self._log_dir = Path(log_dir)
        self._label = agent_label
        self._log_tool_args = log_tool_args

    # ------------------------------------------------------------------
    # Event sink
    # ------------------------------------------------------------------

    def _event_base(self) -> dict[str, Any]:
        try:
            config = get_config()
        except RuntimeError:  # outside a graph (unit tests)
            config = {}
        configurable = config.get("configurable") or {}
        metadata = config.get("metadata") or {}
        return {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "thread_id": str(configurable.get("thread_id", "unknown")),
            "run_id": str(metadata.get("run_id", "")),
            "agent": self._label or str(metadata.get("subagent_name") or metadata.get("graph_id") or "main"),
            "checkpoint_ns": str(configurable.get("checkpoint_ns", "")),
        }

    async def _emit(self, event: str, **payload: Any) -> None:
        try:
            base = self._event_base()
            record = {"event": event, **base, **payload}
            line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
            path = self._log_dir / f"{base['thread_id']}.jsonl"
            await asyncio.to_thread(self._append, path, line)
        except Exception:  # noqa: BLE001  # logging must never break the run
            logger.warning("Trajectory logging failed (%s)", event, exc_info=True)

    def _append(self, path: Path, line: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(line)

    # ------------------------------------------------------------------
    # Hooks
    # ------------------------------------------------------------------

    async def abefore_agent(self, state: AgentState, runtime: Runtime[ContextT]) -> dict[str, Any] | None:  # noqa: ARG002
        messages = state.get("messages") or []
        tail = messages[-1] if messages else None
        payload: dict[str, Any] = {"n_messages": len(messages)}
        if tail is not None:
            payload["input_tail"] = _message_record(tail)
            if (event := _notification_event(tail)) is not None:
                payload["notification"] = dict(event)
        await self._emit("run_start", **payload)
        return None

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        response = await handler(request)
        for message in getattr(response, "result", []) or []:
            if isinstance(message, AIMessage):
                await self._emit("model_response", message=_message_record(message))
        return response

    async def awrap_tool_call(self, request: Any, handler: Any) -> ToolMessage | Command:
        call = request.tool_call
        payload: dict[str, Any] = {"tool": call["name"], "tool_call_id": call["id"]}
        if self._log_tool_args:
            payload["args"] = json.loads(json.dumps(call["args"], default=str))
        try:
            result = await handler(request)
        except Exception as e:
            await self._emit("tool_call", **payload, error=f"{type(e).__name__}: {e}")
            raise
        if isinstance(result, ToolMessage):
            payload["result"] = _message_record(result)
        elif isinstance(result, Command):
            update = result.update or {}
            msgs = update.get("messages") or [] if isinstance(update, dict) else []
            payload["result"] = [_message_record(m) for m in msgs if isinstance(m, BaseMessage)]
            # State-changing tools (start_async_task, request_peer_comm, ...) are
            # the trajectory's decision points: record their non-message updates.
            payload["state_update"] = json.loads(
                json.dumps({k: v for k, v in update.items() if k != "messages"}, default=str)
            ) if isinstance(update, dict) else None
        await self._emit("tool_call", **payload)
        return result

    async def aafter_agent(self, state: AgentState, runtime: Runtime[ContextT]) -> dict[str, Any] | None:  # noqa: ARG002
        messages = state.get("messages") or []
        final = messages[-1] if messages else None
        payload: dict[str, Any] = {"n_messages": len(messages)}
        if final is not None:
            payload["final_answer"] = _message_record(final)
        # Coordinator trajectory: task registry + every routed peer exchange.
        if tasks := state.get("async_tasks"):
            payload["async_tasks"] = json.loads(json.dumps(tasks, default=str))
        if exchanges := state.get("peer_comm"):
            payload["peer_comm"] = json.loads(json.dumps(exchanges, default=str))
        self._add_provenance(payload)
        await self._emit("run_end", **payload)
        return None

    def _add_provenance(self, payload: dict[str, Any]) -> None:
        """Provenance chain: which parent thread / mission this task belongs to."""
        try:
            config = get_config()
        except RuntimeError:
            return
        if parent := _launching_agent(config):
            payload["parent"] = dict(parent)
        metadata = config.get("metadata") or {}
        if name := metadata.get("subagent_name"):
            payload["subagent_name"] = str(name)
