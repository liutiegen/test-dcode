"""Worker-side middleware: peer-to-peer communication for async subagents.

CONSTRAINT: the main agent is fixed — no custom middleware may be attached to
it. Everything here runs on the SUBAGENT graphs only, and the routing logic
lives in the subagents themselves, using only the stock main-agent machinery:

    - `AsyncSubAgentMiddleware` (main): delivers a child's run-end notification
      into the main conversation, and pulls task statuses before model calls.
    - `_ParentNotifierMiddleware` (child): wakes the idle main agent with the
      child's final answer when a run ends.
    - The main agent's model: sees our notification text and follows the
      embedded relay instructions using its EXISTING `update_async_task` tool.
      The main LLM is the router; no main-side code is added.

Protocol (all state lives on the children's threads / the shared Store):

    1. Roster: at run start each child reads the parent's thread state via the
       LangGraph SDK (`threads.get` on `parent_thread_id`) to list sibling
       tasks, and registers itself in the shared Store. The roster is injected
       into the system prompt — "told about the other agents at startup".
    2. Request: the child calls `request_peer_comm(target_task_id, question)`.
       The middleware ends the run deterministically (`jump_to="end"`) with a
       final message containing a `<peer-comm-request>` block AND explicit
       relay instructions for the main agent's model. The run ends → container
       freed → stock `_ParentNotifierMiddleware` notifies the main agent.
    3. Relay out: the main model, following the instructions, calls its stock
       `update_async_task(target_task_id, <peer-comm-query>...)`. The target
       child receives the query on its own thread (history preserved).
    4. Answer: the target answers directly as its final answer; the worker
       middleware wraps it in a `<peer-comm-answer>` block naming the
       requester, with instructions to relay it back via `update_async_task`.
    5. Resume: the requester receives `<peer-comm-reply>` on its thread and
       continues its original task with full history.

Deadlock avoidance: a child never blocks waiting — requesting or answering
always ENDS its run and yields the container. The main agent (LLM + stock
tools) is the single scheduler, so simultaneous cross-requests cannot form a
wait-for cycle. A per-task request budget bounds ping-pong loops.

Works with LangGraph Platform / self-hosted Agent Servers (async path). The
shared Store is optional: without it, the roster falls back to the parent
thread's `async_tasks` only.
"""

from __future__ import annotations

import logging
import os
from typing import Any, NotRequired, TypedDict

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ContextT,
    ResponseT,
    TracePolicy,
    hook_config,
    omit_payload,
)
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.config import get_config
from langgraph.runtime import Runtime
from langgraph.types import Command
from langgraph_sdk import get_client
from pydantic import BaseModel, Field

from deepagents.middleware._utils import append_to_system_message
from deepagents.middleware.async_subagents import _launching_agent

from ._protocol import (
    PEER_ANSWER_TAG,
    PEER_QUERY_TAG,
    PEER_REPLY_TAG,
    PEER_REQUEST_TAG,
    PEER_ROSTER_TAG,
    encode_block,
    extract_block,
    message_text,
)

logger = logging.getLogger(__name__)

_STORE_NAMESPACE = ("deepagents_peer_comm", "peers")
"""Shared Store namespace where children register {parent_thread_id -> {task_id: info}}."""

PEER_WORKER_SYSTEM_PROMPT = """## Peer communication

You are one of several sibling agents working under a coordinator agent. A
`<peer-roster>` block below (when present) lists the other agents
(task_id, agent_name, status).

If your task requires information or a decision from a sibling:
1. Call `request_peer_comm` with the sibling's `task_id` (from the roster) and a
   precise `question`. Your run then ends immediately — this is expected, not a
   failure. The coordinator relays the question and delivers the reply to you as
   a new message; your conversation history is preserved, and you continue afterwards.
2. Never wait or poll for a reply inside a run, and never try to contact a sibling
   directly. Yielding your run is what keeps the system deadlock-free.

If you receive a `<peer-comm-query>` message, a sibling is asking you something:
answer it directly and concisely as your final answer, then end the run. Do not
call `request_peer_comm` while answering a peer query.

A `<peer-comm-reply>` message is the answer to your earlier request: use it and
continue your original task."""


class RequestPeerCommSchema(BaseModel):
    """Input schema for the `request_peer_comm` tool."""

    target_task_id: str = Field(
        description="task_id of the sibling agent to contact, exactly as listed in your <peer-roster> block."
    )
    question: str = Field(
        description="The precise question or information request for the sibling agent. Include all context it needs."
    )


class PendingPeerRequest(TypedDict):
    """A peer request the model made this run, awaiting run termination."""

    target_task_id: str
    question: str
    tool_call_id: str


class PeerWorkerState(AgentState):
    """State extension holding the pending peer request of the current run."""

    peer_request: NotRequired[PendingPeerRequest | None]
    peer_request_count: NotRequired[int]


def _last_human_text(messages: list[BaseMessage]) -> str:
    for message in reversed(messages):
        if message.type == "human":
            return message_text(message)
    return ""


def _incoming_peer_query(messages: list[BaseMessage]) -> dict[str, Any] | None:
    """The relayed peer query this run must answer, if the newest human message is one."""
    return extract_block(_last_human_text(messages), PEER_QUERY_TAG)


def _own_task_id() -> str:
    try:
        config = get_config()
    except RuntimeError:
        return ""
    return str((config.get("configurable") or {}).get("thread_id", ""))


def _server_client() -> Any:
    """LangGraph SDK client for THIS server.

    Inside a `langgraph dev` process, `get_client()` uses in-process ASGI
    transport to the server that hosts this graph — the SUBAGENT server, not
    the main agent's (dcode runs its own internal server). Parent-thread
    reads must go there; peer runs on sibling threads stay in-process.
    """
    url = os.environ.get("PEER_SUBAGENT_SERVER_URL")
    return get_client(url=url) if url else get_client()


async def _register_self(runtime: Runtime, agent_name: str) -> None:
    """Publish this task's identity so siblings can discover it.

    Prefers the shared Store; falls back to a metadata marker on this task's
    own thread (`peer_comm` key), readable by siblings via `threads.search`
    metadata filter — works on any Agent Server without a shared store.
    """
    try:
        config = get_config()
    except RuntimeError:
        return
    parent = _launching_agent(config) or {}
    if "thread_id" not in parent:
        return
    own_id = _own_task_id()
    if not own_id:
        return
    info = {"task_id": own_id, "agent_name": agent_name, "parent_thread_id": parent["thread_id"]}
    store = getattr(runtime, "store", None)
    if store is not None:
        try:
            await store.aput((*_STORE_NAMESPACE, parent["thread_id"]), own_id, info)
            return
        except Exception:  # noqa: BLE001
            logger.debug("Peer store registration failed", exc_info=True)
    try:
        await _server_client().threads.update(own_id, metadata={"peer_comm": info})
    except Exception:  # noqa: BLE001
        logger.debug("Peer thread-metadata registration failed", exc_info=True)


async def _discover_via_thread_metadata(parent_thread: str, own_id: str) -> list[dict[str, Any]]:
    """Siblings that marked their threads with `peer_comm` metadata."""
    try:
        found = await _server_client().threads.search(
            metadata={"peer_comm.parent_thread_id": parent_thread}, limit=50
        )
        peers = []
        for thread in found:
            info = (thread.get("metadata") or {}).get("peer_comm") or {}
            if info.get("task_id") and info["task_id"] != own_id:
                peers.append(dict(info))
        return peers
    except Exception:  # noqa: BLE001
        logger.debug("Peer metadata discovery failed", exc_info=True)
        return []


async def _fetch_roster(runtime: Runtime) -> list[dict[str, Any]]:
    """Sibling info: shared Store, thread-metadata markers, parent's async_tasks.

    Best-effort: any failure yields whatever partial info was gathered; an
    empty roster simply means the model can't request peers this run.
    """
    own_id = _own_task_id()
    peers: dict[str, dict[str, Any]] = {}
    try:
        config = get_config()
    except RuntimeError:
        return []
    parent = _launching_agent(config) or {}
    parent_thread = parent.get("thread_id")
    if not parent_thread:
        return []

    # 1. Shared Store registrations.
    store = getattr(runtime, "store", None)
    if store is not None:
        try:
            items = await store.asearch((*_STORE_NAMESPACE, parent_thread))
            for item in items:
                info = dict(item.value)
                if info.get("task_id") and info["task_id"] != own_id:
                    peers[info["task_id"]] = info
        except Exception:  # noqa: BLE001
            logger.debug("Peer store lookup failed", exc_info=True)

    # 2. Thread-metadata markers on this server (no shared store needed).
    for info in await _discover_via_thread_metadata(parent_thread, own_id):
        peers.setdefault(info["task_id"], info)

    # 3. Parent thread's task registry (authoritative names/statuses).
    #    The parent (dcode) runs on its own server; PEER_PARENT_SERVER_URL
    #    points there. Without it, this lookup is skipped (the child's own
    #    server doesn't host the parent thread).
    if parent_url := os.environ.get("PEER_PARENT_SERVER_URL"):
        try:
            client = get_client(url=parent_url)
            thread = await client.threads.get(parent_thread)
            tasks = (thread.get("values") or {}).get("async_tasks") or {}
            for task_id, task in tasks.items():
                if task_id == own_id:
                    continue
                entry = peers.setdefault(task_id, {"task_id": task_id})
                entry.setdefault("agent_name", task.get("agent_name", ""))
                entry["status"] = task.get("status", "")
        except Exception:  # noqa: BLE001
            logger.debug("Parent thread roster lookup failed", exc_info=True)
    return list(peers.values())


def _relay_instructions(target_task_id: str, query_block: str) -> str:
    """Instructions the MAIN agent's model reads in the task notification.

    The main agent has no custom middleware; its stock `update_async_task`
    tool is the relay transport, and these instructions tell the model to use it.
    """
    return (
        "\n\n[COORDINATION REQUEST — action needed from you, the coordinator. "
        f"This subagent paused its own task to ask a sibling. Call `update_async_task` with "
        f"task_id `{target_task_id}` and EXACTLY the following message (verbatim, including the tags):\n"
        f"{query_block}\n"
        "Do not answer the question yourself and do not modify the message. "
        "After sending it, continue your other work; the sibling's answer will be "
        "routed back automatically.]"
    )


def _build_request_tool(max_rounds: int) -> StructuredTool:
    """Build the `request_peer_comm` tool.

    The tool only records the request; ``abefore_model`` ends the run right
    after the tool node, so the model never gets to keep working (or wait).
    """

    def request_peer_comm(
        target_task_id: str,
        question: str,
        runtime: ToolRuntime,
    ) -> str | Command:
        messages = runtime.state.get("messages") or []
        if _incoming_peer_query(messages) is not None:
            return (
                "Not allowed: you are currently answering a peer query. Answer it as your final "
                "answer instead; you can request peers again when your own task resumes."
            )
        if not target_task_id.strip() or not question.strip():
            return "Both target_task_id and question are required."
        if target_task_id.strip() == _own_task_id():
            return "A task cannot request communication with itself; pick a sibling's task_id."
        count = int(runtime.state.get("peer_request_count") or 0)
        if count >= max_rounds:
            return (
                f"Peer-communication limit reached ({max_rounds} requests for this task). "
                "Continue your task with the information you already have."
            )
        pending: PendingPeerRequest = {
            "target_task_id": target_task_id.strip(),
            "question": question.strip(),
            "tool_call_id": runtime.tool_call_id,
        }
        return Command(
            update={
                "messages": [
                    ToolMessage(
                        "Peer communication requested. Your run will now end; the coordinator "
                        "will route the question and deliver the reply to this thread.",
                        tool_call_id=runtime.tool_call_id,
                    )
                ],
                "peer_request": pending,
                "peer_request_count": count + 1,
            }
        )

    return StructuredTool.from_function(
        name="request_peer_comm",
        func=request_peer_comm,
        description=(
            "Request information from a sibling agent listed in your <peer-roster>. "
            "Calling this ends your current run; the coordinator routes the question to the "
            "target and sends its reply back to you as a new message, after which you continue "
            "your task with full history. Use it whenever your task depends on a sibling's "
            "knowledge or output. Never wait for a reply inside a run."
        ),
        infer_schema=False,
        args_schema=RequestPeerCommSchema,
    )


class PeerCommWorkerMiddleware(AgentMiddleware[PeerWorkerState, ContextT, ResponseT]):
    """Subagent-side peer communication. Nothing is attached to the main agent.

    Args:
        agent_name: This subagent's name as the main agent knows it (the
            ``AsyncSubAgent`` spec's ``name``); used for roster registration.
            Defaults to the run's ``subagent_name`` metadata.
        max_rounds: Maximum peer requests per task lifetime.
        discover_peers: Fetch the sibling roster from the Store / parent thread
            at run start. Disable if the SDK endpoint is unreachable from the
            child; the roster then comes only from launch-message blocks.
        system_prompt: Override the injected instructions.
    """

    trace_policy = TracePolicy(process_inputs=omit_payload)

    state_schema = PeerWorkerState

    def __init__(
        self,
        *,
        agent_name: str | None = None,
        max_rounds: int = 8,
        discover_peers: bool = True,
        system_prompt: str | None = None,
    ) -> None:
        super().__init__()
        self.tools = [_build_request_tool(max_rounds)]
        self._agent_name = agent_name
        self._discover = discover_peers
        self.system_prompt = PEER_WORKER_SYSTEM_PROMPT if system_prompt is None else system_prompt
        self._roster: list[dict[str, Any]] = []

    async def abefore_agent(self, state: PeerWorkerState, runtime: Runtime[ContextT]) -> dict[str, Any] | None:
        """Register in the shared Store and fetch the sibling roster at run start."""
        if not self._discover:
            return None
        try:
            config = get_config()
        except RuntimeError:
            return None
        name = self._agent_name or str((config.get("metadata") or {}).get("subagent_name") or "subagent")
        await _register_self(runtime, name)
        self._roster = await _fetch_roster(runtime)
        return None

    @hook_config(can_jump_to=["end"])
    async def abefore_model(
        self,
        state: PeerWorkerState,
        runtime: Runtime[ContextT],  # noqa: ARG002  # signature set by AgentMiddleware
    ) -> dict[str, Any] | None:
        """If a peer request was made this run, end the run with relay instructions.

        The final message carries the `<peer-comm-request>` block (machine
        readable) plus explicit instructions for the main agent's model to
        relay the query with its stock `update_async_task` tool. The run ends
        as `success`; the stock `_ParentNotifierMiddleware` delivers it.
        """
        pending = state.get("peer_request")
        if not pending:
            return None
        query_block = encode_block(
            PEER_QUERY_TAG,
            {
                "from_task_id": _own_task_id(),
                "question": pending["question"],
                "instructions": "Answer the question directly and concisely as your final answer, then end this run.",
            },
        )
        final = AIMessage(
            content=(
                "Pausing my task to request peer communication.\n"
                + encode_block(
                    PEER_REQUEST_TAG,
                    {"target_task_id": pending["target_task_id"], "question": pending["question"]},
                )
                + _relay_instructions(pending["target_task_id"], query_block)
            )
        )
        return {"messages": [final], "peer_request": None, "jump_to": "end"}

    async def aafter_agent(self, state: PeerWorkerState, runtime: Runtime[ContextT]) -> dict[str, Any] | None:  # noqa: ARG002
        """When this run answered a peer query, wrap the answer for relay back.

        Runs BEFORE the stock `_ParentNotifierMiddleware` in the after_agent
        chain when this middleware is listed after it (create_deep_agent puts
        the notifier in the core stack, custom middleware after — and the
        after_agent chain runs in reverse list order, so custom hooks run
        first). The rewritten final message is what the notifier reports.
        """
        messages = state.get("messages") or []
        query = _incoming_peer_query(messages)
        if query is None or not messages:
            return None
        last = messages[-1]
        if not isinstance(last, AIMessage) or last.tool_calls:
            return None
        if extract_block(message_text(last), PEER_ANSWER_TAG) is not None:
            return None  # already wrapped
        requester = str(query.get("from_task_id", ""))
        answer_text = message_text(last)
        wrapped = AIMessage(
            content=(
                answer_text
                + "\n"
                + encode_block(
                    PEER_ANSWER_TAG,
                    {"to_task_id": requester, "answer": answer_text},
                )
                + (
                    "\n\n[COORDINATION REQUEST — action needed from you, the coordinator. "
                    "This subagent answered a sibling's question. Call `update_async_task` with "
                    f"task_id `{requester}` and EXACTLY the following message (verbatim):\n"
                    + encode_block(
                        PEER_REPLY_TAG,
                        {"from_task_id": _own_task_id(), "status": "relayed", "answer": answer_text},
                    )
                    + "\nThen continue your other work.]"
                )
            ),
            id=last.id,
        )
        # Replace the last message in state so the notifier reports the wrapped answer.
        return {"messages": [wrapped]}

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        new_system = append_to_system_message(request.system_message, self._prompt(request))
        return handler(request.override(system_message=new_system))

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        new_system = append_to_system_message(request.system_message, self._prompt(request))
        return await handler(request.override(system_message=new_system))

    def _prompt(self, request: Any) -> str:
        prompt = self.system_prompt or ""
        roster = self._roster
        if not roster:
            # Fall back to a roster block embedded in the launch message, if any.
            for message in request.state.get("messages") or []:
                if message.type != "human":
                    continue
                found = extract_block(message_text(message), PEER_ROSTER_TAG)
                if found is not None:
                    roster = found.get("peers") or []
                    break
        if roster:
            prompt += "\n\nCurrent peer roster:\n" + encode_block(PEER_ROSTER_TAG, {"peers": roster})
        return prompt
