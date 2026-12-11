"""Observability middleware for subagents: LangSmith + Langfuse tracing.

Attach to each SUBAGENT graph (nothing is attached to the main agent).

LangSmith
    LangChain runs are traced automatically when tracing is enabled
    (`LANGSMITH_TRACING=true` + `LANGSMITH_API_KEY`). This middleware adds
    per-run identity (agent name, task thread, parent thread, run id) as
    trace tags/metadata via the LangChain tracing context, and can force
    tracing on for this agent's runs even when the ambient env is off
    (`enable_langsmith=True`). When the launch carried the parent's
    distributed-trace headers (`langsmith-trace` dotted order — deepagents
    sends them for same-deployment launches), the child's trace nests under
    the main agent's trace via `tracing_context(parent=headers)`.

Langfuse
    Langfuse's LangChain integration is callback-based
    (`langfuse.langchain.CallbackHandler`, v3/v4). The middleware injects a
    handler into the run's callback context and sets trace attributes via
    config metadata:
      - `langfuse_session_id` = the PARENT thread id, so all sibling tasks of
        one mission group into a single Langfuse session (scope="task" gives
        each task its own session);
      - `langfuse_tags` = [agent name, "peer-comm"];
      - `langfuse_metadata` = task_id / parent_thread_id / run_id / agent.
    If `langfuse` is not installed or keys are missing, Langfuse is silently
    skipped (LangSmith / JSONL logging still work).

Mechanism: the wrap hooks set the `var_child_runnable_config` ContextVar to
a traced copy of the run config (callbacks/metadata merged in) for the
duration of the wrapped execution. The model and tools invoked by the
handler pick these up through `ensure_config`, without touching the graph's
own config. All tracing is best-effort: failures never break a run.
"""

from __future__ import annotations

import logging
import os
from contextlib import ExitStack
from typing import Any

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ContextT,
    ResponseT,
    TracePolicy,
    omit_payload,
)
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import ensure_config, var_child_runnable_config
from langgraph.config import get_config
from langgraph.runtime import Runtime

from deepagents.middleware.async_subagents import _launching_agent

logger = logging.getLogger(__name__)


def _langfuse_enabled() -> bool:
    """Whether Langfuse credentials are present (public + secret key)."""
    return bool(os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"))


def _make_langfuse_handler() -> Any | None:
    try:
        from langfuse.langchain import CallbackHandler  # langfuse v3/v4
    except ImportError:
        logger.debug("langfuse not installed; skipping Langfuse tracing")
        return None
    try:
        return CallbackHandler()
    except Exception:  # noqa: BLE001  # missing keys / init failure must not break the run
        logger.warning("Langfuse CallbackHandler init failed", exc_info=True)
        return None


def _langsmith_parent_headers(config: RunnableConfig) -> dict[str, str] | None:
    """Distributed-trace headers the launch carried, if any.

    deepagents' `_trace_headers` sends `langsmith-trace` (dotted order) and
    `baggage` for same-deployment launches. Look for them in run metadata or
    configurable (where an adopting server/app may surface them).
    """
    for source in (config.get("metadata") or {}, config.get("configurable") or {}):
        headers = source.get("langsmith_headers")
        if isinstance(headers, dict) and headers.get("langsmith-trace"):
            return {k: str(v) for k, v in headers.items()}
        dotted = source.get("langsmith-trace") or source.get("langsmith_trace")
        if dotted:
            return {"langsmith-trace": str(dotted)}
    return None


class TracingMiddleware(AgentMiddleware[AgentState, ContextT, ResponseT]):
    """LangSmith + Langfuse trajectory tracing for a subagent.

    Args:
        agent_name: This subagent's name (the AsyncSubAgent spec's ``name``);
            defaults to the run's ``subagent_name`` metadata.
        langsmith: Enable LangSmith tagging/nesting.
        enable_langsmith: Force LangSmith tracing on for this agent's runs
            even when the environment has it off.
        langfuse: Inject the Langfuse CallbackHandler when the package and
            keys are available.
        langfuse_session_scope: ``"parent"`` (default) groups all sibling
            tasks under the parent thread's session; ``"task"`` gives each
            task thread its own session.
    """

    trace_policy = TracePolicy(process_inputs=omit_payload)

    def __init__(
        self,
        *,
        agent_name: str | None = None,
        langsmith: bool = True,
        enable_langsmith: bool = False,
        langfuse: bool = True,
        langfuse_session_scope: str = "parent",
    ) -> None:
        super().__init__()
        if langfuse_session_scope not in ("parent", "task"):
            msg = f"langfuse_session_scope must be 'parent' or 'task', got {langfuse_session_scope!r}"
            raise ValueError(msg)
        self._agent_name = agent_name
        self._langsmith = langsmith
        self._force_langsmith = enable_langsmith
        self._langfuse = langfuse
        self._session_scope = langfuse_session_scope
        self._handler: Any | None = None
        self._handler_ready = False

    # ------------------------------------------------------------------

    def _identity(self, config: RunnableConfig) -> dict[str, str]:
        configurable = config.get("configurable") or {}
        metadata = config.get("metadata") or {}
        parent = _launching_agent(config) or {}
        return {
            "agent": self._agent_name or str(metadata.get("subagent_name") or metadata.get("graph_id") or "subagent"),
            "task_id": str(configurable.get("thread_id", "")),
            "run_id": str(metadata.get("run_id", "")),
            "parent_thread_id": str(parent.get("thread_id", "")),
        }

    def _get_handler(self) -> Any | None:
        if not self._langfuse:
            return None
        if not self._handler_ready:
            self._handler = _make_langfuse_handler() if _langfuse_enabled() else None
            self._handler_ready = True
        return self._handler

    def _traced_config(self, config: RunnableConfig) -> RunnableConfig:
        """The run config with Langfuse callback + trace metadata merged in."""
        identity = self._identity(config)
        new: dict[str, Any] = dict(config)
        metadata = dict(new.get("metadata") or {})
        metadata.update({f"peer_comm_{k}": v for k, v in identity.items() if v})
        tags = list(new.get("tags") or [])
        for tag in (identity["agent"], "peer-comm"):
            if tag and tag not in tags:
                tags.append(tag)
        new["metadata"], new["tags"] = metadata, tags

        handler = self._get_handler()
        if handler is not None:
            callbacks = new.get("callbacks")
            handlers = list(getattr(callbacks, "handlers", callbacks or []) or [])
            if not any(type(cb).__module__.startswith("langfuse") for cb in handlers):
                handlers.append(handler)
            new["callbacks"] = handlers
            session = identity["parent_thread_id"] if self._session_scope == "parent" else identity["task_id"]
            session = session or identity["task_id"]
            prefix = os.environ.get("LANGFUSE_SESSION_PREFIX")
            if prefix:
                session = f"{prefix}_{session}"
            metadata.setdefault("langfuse_session_id", session)
            metadata.setdefault("langfuse_tags", [identity["agent"], "peer-comm"])
            metadata.setdefault("langfuse_metadata", {k: v for k, v in identity.items() if v})
        return new  # type: ignore[return-value]

    def _enter_tracing(self, stack: ExitStack, config: RunnableConfig) -> None:
        """Push the traced config + LangSmith context for the wrapped execution.

        Sets the child-runnable-config ContextVar directly (and resets it on
        exit); model/tool invocations inside the handler pick it up through
        `ensure_config`.
        """
        traced = self._traced_config(config)
        token = var_child_runnable_config.set(traced)
        stack.callback(var_child_runnable_config.reset, token)
        if not self._langsmith:
            return
        try:
            from langsmith import tracing_context
        except ImportError:
            return
        kwargs: dict[str, Any] = {}
        if self._force_langsmith:
            kwargs["enabled"] = True
        if headers := _langsmith_parent_headers(config):
            kwargs["parent"] = headers
        identity = self._identity(config)
        kwargs["metadata"] = {k: v for k, v in identity.items() if v}
        kwargs["tags"] = [identity["agent"], "peer-comm"]
        try:
            stack.enter_context(tracing_context(**kwargs))
        except Exception:  # noqa: BLE001  # tracing must never break the run
            logger.warning("LangSmith tracing_context failed", exc_info=True)

    # ------------------------------------------------------------------
    # Hooks
    # ------------------------------------------------------------------

    async def abefore_agent(self, state: AgentState, runtime: Runtime[ContextT]) -> dict[str, Any] | None:  # noqa: ARG002
        """Resolve the Langfuse handler once per run and log the tracing setup."""
        try:
            config = get_config()
        except RuntimeError:
            return None
        identity = self._identity(config)
        logger.info(
            "Tracing for %s task=%s parent=%s langsmith=%s langfuse=%s parent_trace=%s",
            identity["agent"], identity["task_id"], identity["parent_thread_id"],
            self._langsmith, self._get_handler() is not None,
            bool(_langsmith_parent_headers(config)) if self._langsmith else False,
        )
        return None

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        """Run the model call inside the traced context (Langfuse callbacks,
        LangSmith tags/metadata/parent nesting)."""
        try:
            config = ensure_config()
        except Exception:  # noqa: BLE001
            return await handler(request)
        with ExitStack() as stack:
            self._enter_tracing(stack, config)
            return await handler(request)

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        """Run tool execution inside the traced context, so tool spans reach
        Langfuse too (the callback handler records tool runs)."""
        try:
            config = ensure_config()
        except Exception:  # noqa: BLE001
            return await handler(request)
        with ExitStack() as stack:
            self._enter_tracing(stack, config)
            return await handler(request)
