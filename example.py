"""Wiring example (not meant to be executed here).

The main agent is STOCK — defined by whoever owns it, with no custom
middleware. It only needs AsyncSubAgent specs pointing at our subagent
graphs. All peer-communication logic lives in the subagents.
"""

from deepagents.backends import LocalShellBackend
from deepagents.middleware._parent_notifier import _ParentNotifierMiddleware
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.summarization import create_summarization_middleware
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langchain.agents import create_agent
from langchain.chat_models import init_chat_model

from deepagents_peer_comm import PeerCommWorkerMiddleware, TracingMiddleware, TrajectoryLogMiddleware

# --- Subagent graphs (ours; registered as "researcher" / "coder") ---
# Leaf agents: built with create_agent + the standard deep-agent stack MINUS
# SubAgentMiddleware/AsyncSubAgentMiddleware (no `task` tool, cannot spawn
# agents), PLUS the stock _ParentNotifierMiddleware for the run-end callback.


def worker(system_prompt: str, label: str):
    model = init_chat_model("anthropic:claude-sonnet-4-6")
    # Per-agent private workspace: real shell (`execute`) + file tools rooted
    # in ./workspaces/{label}; siblings never share files (see agents.py).
    backend = LocalShellBackend(root_dir=f"./workspaces/{label}", virtual_mode=True, inherit_env=True)
    return create_agent(
        model,
        system_prompt=system_prompt,
        middleware=[
            FilesystemMiddleware(backend=backend),
            _ParentNotifierMiddleware(),
            create_summarization_middleware(model, backend),
            PatchToolCallsMiddleware(),
            # Trajectory BEFORE Peer: after_agent hooks run in reverse list
            # order, so Peer wraps the final answer first and Trajectory's
            # run_end records the wrapped text (the provenance source).
            TrajectoryLogMiddleware(log_dir="./trajectories", agent_label=label),
            TracingMiddleware(agent_name=label),  # LangSmith + Langfuse (callback)
            PeerCommWorkerMiddleware(agent_name=label),
            UnsupportedContentMiddleware(),
        ],
    )


researcher = worker("You are a research agent.", "researcher")
coder = worker("You are a coding agent.", "coder")

# --- Main agent (NOT ours — shown only to document the expected stock setup) ---
# Its owner passes AsyncSubAgent specs via `subagents`; create_deep_agent then
# attaches the stock AsyncSubAgentMiddleware. No custom middleware anywhere.
#
# ASYNC_SUBAGENTS: list[AsyncSubAgent] = [
#     {"name": "researcher", "description": "...", "graph_id": "researcher",
#      "update_strategy": "enqueue"},
#     {"name": "coder", "description": "...", "graph_id": "coder",
#      "update_strategy": "enqueue"},
# ]
# main_agent = create_deep_agent(model=..., subagents=ASYNC_SUBAGENTS)

# Flow (main agent runs only stock code; its MODEL does the routing):
# 1. main model: start_async_task(coder, "implement X").
# 2. coder needs an API spec -> request_peer_comm(researcher_task_id, "...?").
#    coder's run ENDS (container freed). Its final message contains the request
#    block + explicit instructions: "call update_async_task(researcher_task_id,
#    <peer-comm-query>...)". Stock _ParentNotifierMiddleware delivers it to main.
# 3. main model follows the instructions -> stock update_async_task queues the
#    query on researcher's thread (enqueue: never interrupts).
# 4. researcher answers as its final answer; worker middleware wraps it in
#    <peer-comm-answer> + instructions to relay back to coder via update_async_task.
#    Run ends -> notification to main.
# 5. main model relays <peer-comm-reply> to coder's thread.
# 6. coder resumes with full history + the answer. researcher continues its own task.
