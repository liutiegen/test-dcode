"""Offline tests for the subagent-side peer-communication middleware.

No LLM, no server. The main agent is stock and untested here (we add nothing
to it); what we verify is everything the SUBAGENT middleware does:
  - protocol roundtrip through deepagents' HTML-escaped notification pipeline
  - request tool: guards (self/query-in-progress/budget) and state recording
  - abefore_model: deterministic run end + relay instructions for the main model
  - aafter_agent: answer wrapping with relay-back instructions
  - roster: store registration + parent-thread discovery (fake store/SDK)
  - real create_agent loops with a scripted fake model
  - trajectory JSONL logging

Run: /root/.venv/bin/python /root/deepagents_peer_comm/tests_peer_comm.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, "/root")

from langchain.agents import create_agent
from langchain.tools import ToolRuntime
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver

from deepagents.middleware.async_subagents import _labeled, _notification_body
from deepagents_peer_comm import PeerCommWorkerMiddleware, TrajectoryLogMiddleware
from deepagents_peer_comm._protocol import (
    PEER_ANSWER_TAG,
    PEER_QUERY_TAG,
    PEER_REPLY_TAG,
    PEER_REQUEST_TAG,
    PEER_ROSTER_TAG,
    encode_block,
    extract_block,
    result_text,
)
from deepagents_peer_comm.worker import _STORE_NAMESPACE


class ToolBindableFakeModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


PASS = 0


def ok(name: str, cond: bool, detail: str = "") -> None:
    global PASS
    assert cond, f"FAILED: {name} {detail}"
    PASS += 1
    print(f"  ok: {name}")


# ---------------------------------------------------------------- helpers

PARENT_CONFIG = {
    "configurable": {"thread_id": "t-child", "checkpoint_ns": ""},
    "metadata": {"subagent_name": "coder", "run_id": "r-1"},
}
PARENT_REF = {"configurable": {"deepagents_parent": {"thread_id": "t-main", "assistant_id": "main"}}}


def child_config() -> dict:
    return {**PARENT_CONFIG, "configurable": {**PARENT_CONFIG["configurable"], **PARENT_REF["configurable"]}}


def query_message(from_task: str = "t-req", question: str = "which API?") -> HumanMessage:
    return HumanMessage(encode_block(PEER_QUERY_TAG, {"from_task_id": from_task, "question": question}))


def tool_runtime(state: dict, tool_call_id: str = "c1") -> ToolRuntime:
    return ToolRuntime(state=state, context=None, config={}, stream_writer=lambda *_: None,
                       tool_call_id=tool_call_id, store=None)


@dataclass
class FakeStore:
    data: dict = field(default_factory=dict)

    async def aput(self, ns, key, value):
        self.data[(ns, key)] = value

    async def asearch(self, ns):
        @dataclass
        class Item:
            value: dict
        return [Item(v) for (n, k), v in self.data.items() if n == ns]


@dataclass
class FakeThreads:
    values: dict

    async def get(self, thread_id):
        return {"thread_id": thread_id, "values": self.values}


@dataclass
class FakeClient:
    threads: FakeThreads


# ---------------------------------------------------------------- tests

def test_protocol_roundtrip() -> None:
    import html
    payload = {"target_task_id": "t-2", "question": 'what is <b> & "x"?'}
    escaped = html.escape(encode_block(PEER_REQUEST_TAG, payload), quote=False)
    event = {"task_id": "t-1", "agent_name": "coder", "status": "success", "run_id": "r-1"}
    note = _labeled(_notification_body({**event, "result": [{"type": "text", "text": escaped}]}), event)
    got = extract_block(result_text(note), PEER_REQUEST_TAG)
    ok("protocol roundtrip through escaped notification", got == payload, str(got))


def test_request_tool_guards() -> None:
    mw = PeerCommWorkerMiddleware(max_rounds=2)
    tool = mw.tools[0]
    with patch("deepagents_peer_comm.worker.get_config", return_value=child_config()):
        out = tool.func(target_task_id="t-2", question="q", runtime=tool_runtime({"messages": [query_message()]}))
        ok("request forbidden while answering a query", isinstance(out, str) and "Not allowed" in out)

        out = tool.func(target_task_id="t-child", question="q", runtime=tool_runtime({"messages": []}))
        ok("self-request rejected", isinstance(out, str) and "itself" in out)

        out = tool.func(target_task_id="t-2", question="", runtime=tool_runtime({"messages": []}))
        ok("empty question rejected", isinstance(out, str) and "required" in out)

        out = tool.func(target_task_id="t-2", question="q",
                        runtime=tool_runtime({"messages": [], "peer_request_count": 2}))
        ok("budget enforced", isinstance(out, str) and "limit" in out)

        out = tool.func(target_task_id="t-2", question="which API?", runtime=tool_runtime({"messages": []}))
        ok("valid request recorded in state", hasattr(out, "update")
           and out.update["peer_request"]["target_task_id"] == "t-2"
           and out.update["peer_request_count"] == 1)


async def test_run_end_with_relay_instructions() -> None:
    mw = PeerCommWorkerMiddleware()
    state = {"messages": [], "peer_request": {"target_task_id": "t-2", "question": "which API?", "tool_call_id": "c1"}}
    with patch("deepagents_peer_comm.worker.get_config", return_value=child_config()):
        update = await mw.abefore_model(state, runtime=None)
    ok("run ends deterministically", update["jump_to"] == "end" and update["peer_request"] is None)
    final = update["messages"][0]
    ok("final message is AIMessage without tool calls", isinstance(final, AIMessage) and not final.tool_calls)
    req = extract_block(final.content, PEER_REQUEST_TAG)
    ok("request block present", req == {"target_task_id": "t-2", "question": "which API?"})
    ok("relay instruction names stock tool + target", "update_async_task" in final.content and "`t-2`" in final.content)
    q = extract_block(final.content, PEER_QUERY_TAG)
    ok("query block carries sender + question", q["from_task_id"] == "t-child" and q["question"] == "which API?")

    # the notification the main model would read still parses after escaping
    event = {"task_id": "t-child", "agent_name": "coder", "status": "success", "run_id": "r-1"}
    note = _labeled(_notification_body({**event, "result": [{"type": "text", "text": final.content}]}), event)
    q2 = extract_block(result_text(note), PEER_QUERY_TAG)
    ok("relay payload survives notification escaping", q2 == q)


async def test_answer_wrapping() -> None:
    mw = PeerCommWorkerMiddleware()
    answer = AIMessage(content="Use API v2, endpoint /foo.")
    state = {"messages": [query_message("t-req"), answer]}
    with patch("deepagents_peer_comm.worker.get_config", return_value=child_config()):
        update = await mw.aafter_agent(state, runtime=None)
    wrapped = update["messages"][0]
    ok("answer wrapped in answer block", extract_block(wrapped.content, PEER_ANSWER_TAG)["to_task_id"] == "t-req")
    reply = extract_block(wrapped.content, PEER_REPLY_TAG)
    ok("reply block carries answer + sender", reply["answer"] == "Use API v2, endpoint /foo."
       and reply["from_task_id"] == "t-child")
    ok("relay-back instruction names requester", "update_async_task" in wrapped.content and "`t-req`" in wrapped.content)
    ok("wrapped message keeps id (replaces in state)", wrapped.id == answer.id)

    # idempotent: already wrapped -> no update
    state2 = {"messages": [query_message("t-req"), wrapped]}
    with patch("deepagents_peer_comm.worker.get_config", return_value=child_config()):
        again = await mw.aafter_agent(state2, runtime=None)
    ok("wrapping idempotent", again is None)

    # normal run (no query) -> untouched
    with patch("deepagents_peer_comm.worker.get_config", return_value=child_config()):
        none = await mw.aafter_agent({"messages": [HumanMessage("do X"), answer]}, runtime=None)
    ok("normal final answer untouched", none is None)


async def test_roster_discovery() -> None:
    mw = PeerCommWorkerMiddleware(agent_name="coder")
    store = FakeStore()
    # a sibling registered earlier
    await store.aput((*_STORE_NAMESPACE, "t-main"), "t-sib", {"task_id": "t-sib", "agent_name": "researcher"})
    client = FakeClient(FakeThreads({"async_tasks": {
        "t-child": {"task_id": "t-child", "agent_name": "coder", "status": "running"},
        "t-sib": {"task_id": "t-sib", "agent_name": "researcher", "status": "success"},
    }}))

    @dataclass
    class RT:
        store: Any

    import os
    with patch("deepagents_peer_comm.worker.get_config", return_value=child_config()), \
         patch("deepagents_peer_comm.worker.get_client", return_value=client), \
         patch.dict(os.environ, {"PEER_PARENT_SERVER_URL": "http://parent.test"}):
        await mw.abefore_agent({"messages": []}, runtime=RT(store))
    ok("self registered in shared store",
       store.data[((*_STORE_NAMESPACE, "t-main"), "t-child")]["agent_name"] == "coder")
    ok("roster excludes self, includes sibling", len(mw._roster) == 1 and mw._roster[0]["task_id"] == "t-sib")
    ok("roster merges live status from parent thread", mw._roster[0]["status"] == "success")

    @dataclass
    class Req:
        state: dict
        system_message: Any = None
        def override(self, **kw):
            return Req(state=self.state, system_message=kw.get("system_message"))

    seen = {}
    async def handler(req):
        seen["sys"] = req.system_message
        return "resp"
    await mw.awrap_model_call(Req(state={"messages": []}), handler)
    text = seen["sys"].content if not isinstance(seen["sys"].content, str) else seen["sys"].content
    text = json.dumps(text, default=str) if not isinstance(text, str) else text
    ok("roster injected into system prompt", "t-sib" in text and PEER_ROSTER_TAG in text)


async def test_worker_agent_loop() -> None:
    """Real create_agent loop: request tool -> run ends with tagged final answer."""
    model = ToolBindableFakeModel(messages=iter([
        AIMessage(content="", tool_calls=[{
            "name": "request_peer_comm",
            "args": {"target_task_id": "t-2", "question": "which API?"},
            "id": "call-1",
        }]),
        AIMessage(content="should never be reached"),
    ]))
    agent = create_agent(model, tools=[], middleware=[PeerCommWorkerMiddleware(discover_peers=False)],
                         checkpointer=InMemorySaver())
    cfg = {"configurable": {"thread_id": "worker-1"}}
    result = await agent.ainvoke({"messages": [HumanMessage("do X")]}, cfg)
    last = result["messages"][-1]
    ok("worker run ended with tagged final AIMessage", isinstance(last, AIMessage) and not last.tool_calls)
    req = extract_block(str(last.content), PEER_REQUEST_TAG)
    ok("final answer carries the request", req == {"target_task_id": "t-2", "question": "which API?"})
    ok("no extra model call after request", result["messages"][-2].type == "tool")
    ok("pending request cleared", result.get("peer_request") is None)

    # resume: reply arrives as new user message on the same thread
    model = ToolBindableFakeModel(messages=iter([AIMessage(content="Continuing with API v2. Done.")]))
    agent2 = create_agent(model, tools=[], middleware=[PeerCommWorkerMiddleware(discover_peers=False)],
                          checkpointer=InMemorySaver())
    reply = encode_block(PEER_REPLY_TAG, {"from_task_id": "t-2", "status": "relayed", "answer": "API v2"})
    r2 = await agent2.ainvoke({"messages": [HumanMessage(reply)]}, cfg)
    ok("resumed run produces normal answer", r2["messages"][-1].content == "Continuing with API v2. Done.")


async def test_answer_loop() -> None:
    """Real loop: incoming peer query -> model answers -> aafter_agent wraps for relay."""
    model = ToolBindableFakeModel(messages=iter([AIMessage(content="API v2, endpoint /foo.")]))
    agent = create_agent(model, tools=[], middleware=[PeerCommWorkerMiddleware(discover_peers=False)],
                         checkpointer=InMemorySaver())
    result = await agent.ainvoke({"messages": [query_message("t-req")]},
                                 {"configurable": {"thread_id": "answerer"}})
    last = result["messages"][-1]
    ans = extract_block(str(last.content), PEER_ANSWER_TAG)
    ok("answer auto-wrapped for relay back", ans is not None and ans["to_task_id"] == "t-req"
       and ans["answer"] == "API v2, endpoint /foo.")
    ok("relay-back instructions in final message", "update_async_task" in str(last.content))


async def test_trajectory_logging() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        model = ToolBindableFakeModel(messages=iter([
            AIMessage(content="", tool_calls=[{
                "name": "request_peer_comm",
                "args": {"target_task_id": "t-2", "question": "which API?"},
                "id": "call-1",
            }]),
        ]))
        agent = create_agent(
            model, tools=[],
            middleware=[TrajectoryLogMiddleware(log_dir=tmp, agent_label="coder"),
                        PeerCommWorkerMiddleware(discover_peers=False)],
            checkpointer=InMemorySaver(),
        )
        await agent.ainvoke({"messages": [HumanMessage("do X")]},
                            {"configurable": {"thread_id": "traj-worker"}})
        path = Path(tmp) / "traj-worker.jsonl"
        ok("trajectory file written per thread", path.exists())
        events = [json.loads(line) for line in path.read_text().splitlines()]
        kinds = [e["event"] for e in events]
        ok("run_start + model_response + tool_call + run_end recorded",
           kinds[0] == "run_start" and "model_response" in kinds and "tool_call" in kinds and kinds[-1] == "run_end",
           str(kinds))
        tc = next(e for e in events if e["event"] == "tool_call")
        ok("tool_call records name/args/state_update",
           tc["tool"] == "request_peer_comm" and tc["args"]["target_task_id"] == "t-2"
           and tc["state_update"]["peer_request"]["question"] == "which API?")
        end = events[-1]
        ok("run_end records tagged final answer",
           extract_block(end["final_answer"]["content"], PEER_REQUEST_TAG) is not None)
        ok("agent label + thread_id on every event",
           all(e["agent"] == "coder" and e["thread_id"] == "traj-worker" and e["ts"] for e in events))


async def test_tracing_middleware() -> None:
    """TracingMiddleware: Langfuse callback injection + LangSmith context, via fakes."""
    import os
    import types
    from unittest.mock import MagicMock

    from langchain_core.runnables.config import ensure_config

    from deepagents_peer_comm.observability import TracingMiddleware

    cfg = child_config()

    # 1. No langfuse package / no keys -> silently skipped, run unaffected
    mw = TracingMiddleware(agent_name="coder")
    seen = {}
    async def handler(req):
        seen["cfg"] = ensure_config()
        return "resp"
    with patch("deepagents_peer_comm.observability.ensure_config", return_value=cfg):
        out = await mw.awrap_model_call(MagicMock(), handler)
    ok("no langfuse -> run unaffected", out == "resp")
    ok("no langfuse -> no langfuse callback injected",
       not any(type(cb).__module__.startswith("langfuse") for cb in (seen["cfg"].get("callbacks") or [])))

    # 2. Fake langfuse module + keys -> handler injected into callback context
    fake_mod = types.ModuleType("langfuse.langchain")
    class FakeLangfuseHandler:
        pass
    fake_mod.CallbackHandler = FakeLangfuseHandler
    fake_pkg = types.ModuleType("langfuse"); fake_pkg.langchain = fake_mod
    env = {"LANGFUSE_PUBLIC_KEY": "pk-test", "LANGFUSE_SECRET_KEY": "sk-test"}
    mw2 = TracingMiddleware(agent_name="coder")
    with patch.dict(sys.modules, {"langfuse": fake_pkg, "langfuse.langchain": fake_mod}), \
         patch.dict(os.environ, env), \
         patch("deepagents_peer_comm.observability.ensure_config", return_value=cfg):
        await mw2.awrap_model_call(MagicMock(), handler)
    inner = seen["cfg"]
    ok("langfuse callback injected into run context",
       any(isinstance(cb, FakeLangfuseHandler) for cb in inner["callbacks"]))
    ok("langfuse session = parent thread (siblings grouped)",
       inner["metadata"]["langfuse_session_id"] == "t-main")
    ok("langfuse metadata carries task identity",
       inner["metadata"]["langfuse_metadata"]["task_id"] == "t-child"
       and inner["metadata"]["langfuse_metadata"]["agent"] == "coder")
    ok("trace tags include agent name", "coder" in inner["tags"] and "peer-comm" in inner["tags"])

    # 3. task scope -> session = own thread
    mw3 = TracingMiddleware(agent_name="coder", langfuse_session_scope="task")
    with patch.dict(sys.modules, {"langfuse": fake_pkg, "langfuse.langchain": fake_mod}), \
         patch.dict(os.environ, env), \
         patch("deepagents_peer_comm.observability.ensure_config", return_value=cfg):
        await mw3.awrap_model_call(MagicMock(), handler)
    ok("task-scoped session = own thread", seen["cfg"]["metadata"]["langfuse_session_id"] == "t-child")

    # 4. LangSmith: parent headers -> tracing_context(parent=headers); force-enable
    captured = {}
    from contextlib import contextmanager
    @contextmanager
    def fake_tracing_context(**kwargs):
        captured.update(kwargs)
        yield
    fake_ls = types.ModuleType("langsmith"); fake_ls.tracing_context = fake_tracing_context
    cfg_headers = {**cfg, "metadata": {**cfg["metadata"], "langsmith-trace": "20260101T000000Zabc"}}
    mw4 = TracingMiddleware(agent_name="coder", langfuse=False, enable_langsmith=True)
    with patch.dict(sys.modules, {"langsmith": fake_ls}), \
         patch("deepagents_peer_comm.observability.ensure_config", return_value=cfg_headers):
        await mw4.awrap_model_call(MagicMock(), handler)
    ok("langsmith nests under parent trace headers",
       captured.get("parent") == {"langsmith-trace": "20260101T000000Zabc"})
    ok("langsmith force-enabled", captured.get("enabled") is True)
    ok("langsmith metadata carries identity", captured["metadata"]["task_id"] == "t-child")

    # 5. tool calls also enter the traced context
    mw5 = TracingMiddleware(agent_name="coder")
    tool_seen = {}
    async def tool_handler(req):
        tool_seen["cfg"] = ensure_config()
        return "tool-result"
    with patch.dict(sys.modules, {"langfuse": fake_pkg, "langfuse.langchain": fake_mod}), \
         patch.dict(os.environ, env), \
         patch("deepagents_peer_comm.observability.ensure_config", return_value=cfg):
        out = await mw5.awrap_tool_call(MagicMock(), tool_handler)
    ok("tool execution traced too", out == "tool-result"
       and any(isinstance(cb, FakeLangfuseHandler) for cb in tool_seen["cfg"]["callbacks"]))


async def test_shell_workspaces() -> None:
    """Real shell per worker, private workspaces, no cross-agent file conflicts."""
    from deepagents.backends import LocalShellBackend
    from deepagents.middleware.filesystem import FilesystemMiddleware

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def worker(label: str, answer: str):
            backend = LocalShellBackend(root_dir=root / label, virtual_mode=True, inherit_env=True)
            (root / label).mkdir(parents=True, exist_ok=True)
            model = ToolBindableFakeModel(messages=iter([
                AIMessage(content="", tool_calls=[{
                    "name": "execute",
                    "args": {"command": "pwd && echo shared > note.txt && cat note.txt"},
                    "id": "s1",
                }]),
                AIMessage(content=answer),
            ]))
            return create_agent(model, tools=[],
                                middleware=[FilesystemMiddleware(backend=backend),
                                            PeerCommWorkerMiddleware(discover_peers=False)],
                                checkpointer=InMemorySaver())

        r1 = await worker("coder", "coder done").ainvoke(
            {"messages": [HumanMessage("work")]}, {"configurable": {"thread_id": "ws-coder"}})
        r2 = await worker("researcher", "researcher done").ainvoke(
            {"messages": [HumanMessage("work")]}, {"configurable": {"thread_id": "ws-researcher"}})

        def exec_result(result):
            return next(m for m in result["messages"] if getattr(m, "name", None) == "execute")

        t1, t2 = exec_result(r1), exec_result(r2)
        ok("execute tool ran a real shell command", "shared" in str(t1.content) and "shared" in str(t2.content))
        ok("shell cwd = own workspace (coder)", str(root / "coder") in str(t1.content))
        ok("shell cwd = own workspace (researcher)", str(root / "researcher") in str(t2.content))
        ok("same relative filename lands in separate workspaces",
           (root / "coder" / "note.txt").exists() and (root / "researcher" / "note.txt").exists())

        # file tools confined to the workspace: traversal blocked
        b = LocalShellBackend(root_dir=root / "coder", virtual_mode=True)
        try:
            res = b.write("../researcher/evil.txt", "x")
            blocked = res.error is not None
        except ValueError:
            blocked = True
        ok("file-tool traversal into sibling workspace blocked",
           blocked and not (root / "researcher" / "evil.txt").exists())

        # execute tool visible to the model, no subagent tools (leaf preserved)
        mw = FilesystemMiddleware(backend=LocalShellBackend(root_dir=root / "coder"))
        names = {getattr(t, "name", None) for t in mw.tools}
        ok("execute exposed; no task/start_async_task tools",
           "execute" in names and "task" not in names and "start_async_task" not in names)


async def test_provenance_report() -> None:
    """End-to-end provenance: worker trajectories + peer blocks -> joined report."""
    from deepagents_peer_comm.provenance import build_report, load_threads, to_markdown

    with tempfile.TemporaryDirectory() as tmp:
        # coder thread: requests a peer, then resumes with the reply and concludes
        coder_req = ToolBindableFakeModel(messages=iter([
            AIMessage(content="", tool_calls=[{
                "name": "request_peer_comm",
                "args": {"target_task_id": "t-researcher", "question": "which API?"},
                "id": "c1",
            }]),
        ]))
        agent = create_agent(coder_req, tools=[],
                             middleware=[TrajectoryLogMiddleware(log_dir=tmp, agent_label="coder"),
                                         PeerCommWorkerMiddleware(discover_peers=False)],
                             checkpointer=InMemorySaver())
        cfg = {"configurable": {"thread_id": "t-coder"}}
        await agent.ainvoke({"messages": [HumanMessage("implement X")]}, cfg)

        coder_done = ToolBindableFakeModel(messages=iter([AIMessage(content="Implemented X with API v2. DONE.")]))
        agent2 = create_agent(coder_done, tools=[],
                              middleware=[TrajectoryLogMiddleware(log_dir=tmp, agent_label="coder"),
                                          PeerCommWorkerMiddleware(discover_peers=False)],
                              checkpointer=InMemorySaver())
        reply = encode_block(PEER_REPLY_TAG, {"from_task_id": "t-researcher", "status": "relayed", "answer": "API v2"})
        await agent2.ainvoke({"messages": [HumanMessage(reply)]}, cfg)

        # researcher thread: answers the peer query
        researcher = ToolBindableFakeModel(messages=iter([AIMessage(content="API v2, endpoint /foo.")]))
        agent3 = create_agent(researcher, tools=[],
                              middleware=[TrajectoryLogMiddleware(log_dir=tmp, agent_label="researcher"),
                                          PeerCommWorkerMiddleware(discover_peers=False)],
                              checkpointer=InMemorySaver())
        await agent3.ainvoke({"messages": [query_message("t-coder")]},
                             {"configurable": {"thread_id": "t-researcher"}})

        report = build_report(load_threads(Path(tmp)))
        ok("both threads in report", set(report["threads"]) == {"t-coder", "t-researcher"})
        kinds = {(e["type"], e.get("from_thread") or e.get("from_task"), e.get("to_task") or e.get("to_thread"))
                 for e in report["peer_edges"]}
        ok("request edge coder->researcher", (PEER_REQUEST_TAG, "t-coder", "t-researcher") in kinds)
        ok("query edge researcher<-coder", (PEER_QUERY_TAG, "t-coder", "t-researcher") in kinds)
        ok("answer edge researcher->coder", (PEER_ANSWER_TAG, "t-researcher", "t-coder") in kinds)
        ok("reply edge coder<-researcher", (PEER_REPLY_TAG, "t-researcher", "t-coder") in kinds)
        coder_runs = report["threads"]["t-coder"]["runs"]
        ok("final conclusion traced to resumed run",
           any("DONE" in (r.get("final_answer") or "") for r in coder_runs))
        md = to_markdown(report)
        ok("markdown timeline mentions both agents + conclusion",
           "coder" in md and "researcher" in md and "DONE" in md and "Peer communication edges" in md)


async def main() -> None:
    print("protocol:"); test_protocol_roundtrip()
    print("request tool guards:"); test_request_tool_guards()
    print("run end + relay instructions:"); await test_run_end_with_relay_instructions()
    print("answer wrapping:"); await test_answer_wrapping()
    print("roster discovery:"); await test_roster_discovery()
    print("worker agent loop:"); await test_worker_agent_loop()
    print("answer loop:"); await test_answer_loop()
    print("trajectory logging:"); await test_trajectory_logging()
    print("tracing middleware:"); await test_tracing_middleware()
    print("shell workspaces:"); await test_shell_workspaces()
    print("provenance report:"); await test_provenance_report()
    print(f"\nALL {PASS} CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
