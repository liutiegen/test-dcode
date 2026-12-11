"""Coordinator-side middleware: lets async subagents talk to each other, routed by the parent.

Design (no direct child-to-child calls, no waiting inside a child):

    1. At launch, every child receives a roster of its sibling agents
       (task_id / name / description / status), injected by this middleware
       wrapping the ``start_async_task`` tool call.
    2. A child that needs a peer calls ``request_peer_comm`` and finishes its
       own run (see ``worker.py``). Its final answer carries a
       ``<peer-comm-request>`` block; the existing ``_ParentNotifierMiddleware``
       callback delivers it to the parent as a normal task notification. The
       child's thread is now idle and holds its full conversation history.
    3. This middleware recognises the block in ``abefore_model`` (which runs
       after ``AsyncSubAgentMiddleware``'s task pull, so fresh notifications
       are already in state), relays the question to the target task with a
       queued follow-up run (``update_async_task`` semantics: a new run on the
       same thread), and records the exchange in ``peer_comm`` state.
    4. When the target's run ends, its notification is picked up the same way
       (task pull, or a notification run that woke the idle parent). The
       answer is relayed back to the requester on its own thread, optionally
       followed by a "continue your original task" nudge to the target.
    5. The requester resumes with the answer in its history and continues.

Deadlock avoidance: a child never blocks waiting for a reply — it terminates
its run and yields its container; the parent is the only scheduler, so two
children asking each other simultaneously are both routed instead of holding
their containers hostage. Exchange caps (``max_rounds``) and rejection of
self / unknown / cancelled targets bound the protocol.

Requires the async path (Agent Server / ``ainvoke``) and subagents on the same
deployment (no ``url``), matching ``AsyncSubAgentMiddleware``'s notification
requirements. Install AFTER ``AsyncSubAgentMiddleware`` in the middleware list
so ``abefore_model`` sees the task records and notifications it produced.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Annotated, Any, NotRequired, TypedDict, cast

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ContextT,
    ResponseT,
    ToolCallRequest,
    TracePolicy,
    omit_payload,
)
from langchain_core.messages import BaseMessage, ToolMessage
from langgraph.config import get_config
from langgraph.runtime import Runtime
from langgraph.types import Command
from langgraph_sdk.schema import Run

from deepagents.middleware._utils import append_to_system_message
from deepagents.middleware.async_subagents import (
    AsyncSubAgent,
    AsyncTask,
    _ClientCache,
    _notification_event,
    _run_options,
    _superseded_after_update,
)

from ._protocol import (
    PEER_QUERY_TAG,
    PEER_REPLY_TAG,
    PEER_REQUEST_TAG,
    PEER_ROSTER_TAG,
    encode_block,
    extract_block,
    result_text,
)

logger = logging.getLogger(__name__)

PEER_COMM_SYSTEM_PROMPT = """## Peer communication between async subagents

Your async subagents can exchange information with each other, routed through you:
- Each subagent is launched with a roster of its sibling tasks (task_id, name, status).
- A subagent that needs a peer ends its own run with status `success` and a
  `<peer-comm-request>` payload. The peer-communication middleware relays the question
  to the target task and later relays the answer back automatically; both children keep
  their full conversation history on their threads.
- You do not need to forward these messages yourself. Only intervene if a relay fails
  (you will see a failure notification) or a child misuses the protocol.
- Children never wait inside their runs: a communication request always yields the
  container, so concurrent cross-requests cannot deadlock."""


class PeerExchange(TypedDict):
    """One routed question/answer exchange, persisted in agent state."""

    exchange_id: str
    """`{requester_task_id}:{requester_run_id}` — unique per requesting run, so re-scanned notifications are idempotent."""

    requester_task_id: str
    target_task_id: str
    question: str
    status: str
    """`querying` (question relayed, awaiting target), `relayed`, `rejected`, or `failed`."""

    query_run_id: NotRequired[str]
    """The follow-up run started on the target's thread; its completion notification carries the answer."""

    created_at: str


def _exchange_reducer(
    existing: dict[str, PeerExchange] | None,
    update: dict[str, PeerExchange],
) -> dict[str, PeerExchange]:
    merged = dict(existing or {})
    merged.update(update)
    return merged


class PeerCommState(AgentState):
    """State extension for routed peer exchanges."""

    peer_comm: Annotated[NotRequired[dict[str, PeerExchange]], _exchange_reducer]


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _followup_task_record(tracked: AsyncTask, run: Run) -> AsyncTask:
    """Track a queued follow-up run exactly like `update_async_task` does, so the
    async middleware's superseded-run handling stays consistent."""
    return {
        **tracked,
        "run_id": run["run_id"],
        "status": run["status"],
        "superseded_run_ids": _superseded_after_update(tracked),
        "last_updated_at": _now(),
    }


class PeerCommCoordinatorMiddleware(AgentMiddleware[PeerCommState, ContextT, ResponseT]):
    """Routes peer-to-peer messages between async subagents on the parent agent.

    Args:
        async_subagents: The same specs passed to ``AsyncSubAgentMiddleware``.
        max_rounds: Maximum peer requests one task may make over its lifetime.
        resume_target: After relaying an answer, nudge the target to continue
            its own original task (it paused that work to answer the peer).
        system_prompt: Extra instructions appended to the parent's system
            prompt; ``None`` uses ``PEER_COMM_SYSTEM_PROMPT``.
    """

    trace_policy = TracePolicy(process_inputs=omit_payload)

    state_schema = PeerCommState

    def __init__(
        self,
        *,
        async_subagents: list[AsyncSubAgent],
        max_rounds: int = 8,
        resume_target: bool = True,
        system_prompt: str | None = None,
    ) -> None:
        super().__init__()
        self._agent_map: dict[str, AsyncSubAgent] = {a["name"]: a for a in async_subagents}
        self._clients = _ClientCache(self._agent_map)
        self._max_rounds = max_rounds
        self._resume_target = resume_target
        self.system_prompt = PEER_COMM_SYSTEM_PROMPT if system_prompt is None else system_prompt

    # ------------------------------------------------------------------
    # Roster injection at launch
    # ------------------------------------------------------------------

    def _roster_block(self, state: dict[str, Any], exclude_task_id: str | None = None) -> str:
        """Summary info about the other agents, as a tagged JSON block."""
        tasks: dict[str, AsyncTask] = state.get("async_tasks") or {}
        entries = []
        for task in tasks.values():
            if task["task_id"] == exclude_task_id:
                continue
            spec = self._agent_map.get(task["agent_name"], {})
            entries.append(
                {
                    "task_id": task["task_id"],
                    "agent_name": task["agent_name"],
                    "description": spec.get("description", ""),
                    "status": task["status"],
                }
            )
        return encode_block(PEER_ROSTER_TAG, {"peers": entries})

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Any,
    ) -> ToolMessage | Command:
        """Append the sibling roster to every `start_async_task` description."""
        if request.tool_call["name"] != "start_async_task":
            return await handler(request)
        args = dict(request.tool_call["args"])
        description = str(args.get("description", ""))
        args["description"] = (
            description
            + "\n\n"
            + self._roster_block(request.state)
            + "\n[The block above lists your sibling agents. If your task needs information "
            "from one of them, use the `request_peer_comm` tool: your run will end and the "
            "coordinator will route the question and bring the answer back to you.]"
        )
        modified = request.override(tool_call={**request.tool_call, "args": args})
        return await handler(modified)

    # ------------------------------------------------------------------
    # Notification routing
    # ------------------------------------------------------------------

    async def abefore_model(
        self,
        state: PeerCommState,
        runtime: Runtime[ContextT],  # noqa: ARG002  # signature set by AgentMiddleware
    ) -> dict[str, Any] | None:
        """Scan task notifications; route peer requests out and peer answers back.

        Runs after ``AsyncSubAgentMiddleware.abefore_model`` (list order), so
        notifications from its task pull are already in ``state["messages"]``.
        Idempotent: requests are keyed by (task_id, run_id) and answers only
        match exchanges still in `querying` with the exact query run.
        """
        tasks: dict[str, AsyncTask] = dict(state.get("async_tasks") or {})
        exchanges: dict[str, PeerExchange] = dict(state.get("peer_comm") or {})
        task_updates: dict[str, AsyncTask] = {}
        exchange_updates: dict[str, PeerExchange] = {}

        for message in state.get("messages") or []:
            event = _notification_event(message)
            if event is None:
                continue
            outcome = await self._route(event, message, tasks, exchanges)
            if outcome is None:
                continue
            new_tasks, new_exchanges = outcome
            tasks.update(new_tasks)
            exchanges.update(new_exchanges)
            task_updates.update(new_tasks)
            exchange_updates.update(new_exchanges)

        if not task_updates and not exchange_updates:
            return None
        update: dict[str, Any] = {}
        if task_updates:
            update["async_tasks"] = task_updates
        if exchange_updates:
            update["peer_comm"] = exchange_updates
        return update

    async def _route(
        self,
        event: dict[str, Any],
        message: BaseMessage,
        tasks: dict[str, AsyncTask],
        exchanges: dict[str, PeerExchange],
    ) -> tuple[dict[str, AsyncTask], dict[str, PeerExchange]] | None:
        """Handle one task notification: a new peer request, or an answer to a pending one."""
        task_id, status = event["task_id"], event["status"]
        run_id = event.get("run_id", "")

        # 1. An answer (or failure) from the target of a pending exchange.
        pending = next(
            (
                ex
                for ex in exchanges.values()
                if ex["status"] == "querying"
                and ex["target_task_id"] == task_id
                and ex.get("query_run_id") == run_id
            ),
            None,
        )
        if pending is not None:
            if status == "success":
                answer = result_text(message)
                return await self._relay_answer(pending, answer, tasks)
            return await self._relay_answer(
                pending,
                f"[Peer communication failed: the target task ended with status `{status}`. "
                "Continue without the peer's input, or request a different peer.]",
                tasks,
                final_status="failed",
            )

        # 2. A new peer request from a child that ended its own run.
        if status != "success" or task_id not in tasks:
            return None
        request = extract_block(result_text(message), PEER_REQUEST_TAG)
        if request is None:
            return None
        exchange_id = f"{task_id}:{run_id}"
        if exchange_id in exchanges:
            return None
        return await self._relay_question(exchange_id, task_id, request, tasks, exchanges)

    async def _relay_question(
        self,
        exchange_id: str,
        requester_task_id: str,
        request: dict[str, Any],
        tasks: dict[str, AsyncTask],
        exchanges: dict[str, PeerExchange],
    ) -> tuple[dict[str, AsyncTask], dict[str, PeerExchange]]:
        target_id = str(request.get("target_task_id", "")).strip()
        question = str(request.get("question", "")).strip()
        exchange: PeerExchange = {
            "exchange_id": exchange_id,
            "requester_task_id": requester_task_id,
            "target_task_id": target_id,
            "question": question,
            "status": "querying",
            "created_at": _now(),
        }

        rejection = self._validate_target(requester_task_id, target_id, question, tasks, exchanges)
        if rejection is not None:
            return await self._relay_answer(
                {**exchange, "status": "querying"},
                f"[Peer communication rejected: {rejection}]",
                tasks,
                final_status="rejected",
            )

        requester = tasks[requester_task_id]
        target = tasks[target_id]
        query = (
            encode_block(
                PEER_QUERY_TAG,
                {
                    "exchange_id": exchange_id,
                    "from_task_id": requester_task_id,
                    "from_agent": requester["agent_name"],
                    "question": question,
                },
            )
            + "\n[A sibling agent asks you the question above. Answer it directly and concisely "
            "as your final answer, then end this run. Do not start new peer requests while "
            "answering. Your own original task will resume afterwards.]"
        )
        try:
            run = await self._send_followup(target, query)
        except Exception as e:  # noqa: BLE001  # LangGraph SDK raises untyped errors
            logger.warning("Peer query relay to %s failed", target_id, exc_info=True)
            return await self._relay_answer(
                exchange,
                f"[Peer communication failed: could not reach the target task ({type(e).__name__}). "
                "Continue without the peer's input.]",
                tasks,
                final_status="failed",
            )
        exchange["query_run_id"] = run["run_id"]
        return ({target_id: _followup_task_record(target, run)}, {exchange_id: exchange})

    def _validate_target(
        self,
        requester_task_id: str,
        target_id: str,
        question: str,
        tasks: dict[str, AsyncTask],
        exchanges: dict[str, PeerExchange],
    ) -> str | None:
        if not question:
            return "the request carried no question."
        if not target_id or target_id not in tasks:
            return f"unknown target task_id `{target_id}`; use a task_id from your peer roster."
        if target_id == requester_task_id:
            return "a task cannot request communication with itself."
        if tasks[target_id]["status"] == "cancelled":
            return f"target task `{target_id}` was cancelled."
        rounds = sum(1 for ex in exchanges.values() if ex["requester_task_id"] == requester_task_id)
        if rounds >= self._max_rounds:
            return f"this task has reached its peer-communication limit ({self._max_rounds} requests)."
        return None

    async def _relay_answer(
        self,
        exchange: PeerExchange,
        answer: str,
        tasks: dict[str, AsyncTask],
        final_status: str = "relayed",
    ) -> tuple[dict[str, AsyncTask], dict[str, PeerExchange]]:
        """Send the answer (or rejection/failure note) back to the requester's thread."""
        requester_id = exchange["requester_task_id"]
        requester = tasks.get(requester_id)
        done: PeerExchange = {**exchange, "status": final_status}  # type: ignore[typeddict-item]
        if requester is None or requester["status"] == "cancelled":
            return ({}, {exchange["exchange_id"]: {**done, "status": "failed"}})  # type: ignore[typeddict-item]

        target = tasks.get(exchange["target_task_id"])
        reply = encode_block(
            PEER_REPLY_TAG,
            {
                "exchange_id": exchange["exchange_id"],
                "from_task_id": exchange["target_task_id"],
                "from_agent": target["agent_name"] if target else "",
                "status": final_status,
                "answer": answer,
            },
        ) + "\n[This is the reply to your earlier peer request. Use it and continue your original task.]"
        try:
            run = await self._send_followup(requester, reply)
        except Exception as e:  # noqa: BLE001  # LangGraph SDK raises untyped errors
            logger.warning("Peer reply relay to %s failed", requester_id, exc_info=True)
            return ({}, {exchange["exchange_id"]: {**done, "status": "failed"}})  # type: ignore[typeddict-item]
        task_updates = {requester_id: _followup_task_record(requester, run)}

        # The target paused its own work to answer; nudge it to continue.
        if (
            final_status == "relayed"
            and self._resume_target
            and target is not None
            and target["status"] != "cancelled"
        ):
            try:
                nudge = await self._send_followup(
                    target,
                    "[Peer exchange complete. Continue your own original task from where you left off.]",
                )
                task_updates[exchange["target_task_id"]] = _followup_task_record(
                    {**target, **task_updates.get(exchange["target_task_id"], {})}, nudge
                )
            except Exception:  # noqa: BLE001  # a failed nudge must not lose the relayed answer
                logger.warning("Peer resume nudge to %s failed", exchange["target_task_id"], exc_info=True)
        return (task_updates, {exchange["exchange_id"]: done})

    async def _send_followup(self, task: AsyncTask, content: str) -> Run:
        """Queue a follow-up run on a task's thread, preserving its history.

        `enqueue` never interrupts the target's current run: if it is busy, the
        message waits; if it is idle (the usual case — a child that requested or
        answered communication ended its run), the follow-up starts at once.
        """
        spec = self._agent_map[task["agent_name"]]
        client = self._clients.get_async(task["agent_name"])
        # `_run_options` only reads `.context` and `.config`; a hook has no ToolRuntime.
        shim = SimpleNamespace(context=None, config=get_config())
        return await client.runs.create(
            thread_id=task["thread_id"],
            assistant_id=spec["graph_id"],
            input={"messages": [{"role": "user", "content": content}]},
            multitask_strategy="enqueue",
            **_run_options(spec, cast("Any", shim)),
        )

    # ------------------------------------------------------------------
    # System prompt
    # ------------------------------------------------------------------

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        if self.system_prompt:
            new_system = append_to_system_message(request.system_message, self.system_prompt)
            return handler(request.override(system_message=new_system))
        return handler(request)

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        if self.system_prompt:
            new_system = append_to_system_message(request.system_message, self.system_prompt)
            return await handler(request.override(system_message=new_system))
        return await handler(request)
