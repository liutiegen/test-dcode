"""Agent construction — subagents only, leaf agents.

Constraints honored here:
  - The MAIN agent is fixed; nothing custom is attached to it.
  - Subagents carry NO subagent-related middleware: no `SubAgentMiddleware`
    (task tool / general-purpose subagent), no `AsyncSubAgentMiddleware`.
    They cannot spawn agents of their own; all communication goes through
    the peer protocol, routed by the main agent's stock tools.

To keep the stock subagent machinery out, the workers are built with
langchain's `create_agent` plus the standard deep-agent middleware stack
MINUS SubAgentMiddleware, and PLUS the stock `_ParentNotifierMiddleware`
(which `create_deep_agent` normally adds — required so a finished run wakes
the main agent). Everything else mirrors create_deep_agent's core stack.

Shell execution + conflict avoidance:
    Each worker gets a REAL shell via LocalShellBackend (the `execute` tool)
    rooted in its OWN workspace directory: {PEER_WORKSPACE_ROOT}/{label}.
    File tools run in virtual mode inside that root (traversal blocked), and
    shell commands start with cwd = the workspace, so coder and researcher
    never touch each other's files by default. Workspaces are per-AGENT and
    persistent across that agent's task threads; sibling tasks of the same
    agent are serialized by the Agent Server (one run per thread), and peer
    relays use interrupt (checkpointed resume), so no two runs of one agent
    execute concurrently either. NOTE: LocalShellBackend is not a security
    sandbox — commands can still reach host paths; isolation here is by
    convention (separate roots) + prompt guidance. For hard isolation, swap
    in a container-backed SandboxBackend per agent.

Graphs exported for langgraph.json:
    coder      — leaf worker (shell + peer comm + trajectory logging)
    researcher — leaf worker (shell + peer comm + trajectory logging)

The main agent (stock dcode) references these graphs via
~/.deepagents/config.toml `[async_subagents.coder]` / `[async_subagents.researcher]`
(description / graph_id / url — see launch.py).

NOTE on update_strategy: dcode's config loader does not expose it, so relays
use the stock default `interrupt`: a relayed peer message interrupts the
target's current run (its progress is checkpointed and it resumes with the
message in history). If you build your own main agent with
`create_deep_agent`, pass AsyncSubAgent specs with `update_strategy="enqueue"`
instead — then a relay queues behind the target's current run and never
interrupts it.

Requires OPENAI_API_KEY (optionally OPENAI_BASE_URL / MODEL_NAME).
"""

from __future__ import annotations

import os
from pathlib import Path

from deepagents.backends import LocalShellBackend
from deepagents.middleware._parent_notifier import _ParentNotifierMiddleware
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.summarization import create_summarization_middleware
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langchain.agents import create_agent
from langchain.chat_models import init_chat_model

from deepagents_peer_comm import PeerCommWorkerMiddleware, TracingMiddleware
from deepagents_peer_comm.trajectory import TrajectoryLogMiddleware

TRAJECTORY_DIR = os.environ.get("TRAJECTORY_DIR", "./trajectories")
WORKSPACE_ROOT = os.environ.get("PEER_WORKSPACE_ROOT", "./workspaces")

_WORKSPACE_PROMPT = """## Workspace & shell

Your `execute` tool runs real shell commands with the working directory set
to your private workspace. All your file tools are rooted in the same
workspace, in VIRTUAL mode: a path like `/rate_limiter.py` or `rate_limiter.py`
means a file at the TOP of your workspace.

CRITICAL path rule: in file tools (write_file / read_file / edit_file / ls)
ALWAYS use short relative paths (`rate_limiter.py`, `subdir/x.py`). NEVER pass
a host absolute path (starting with the workspace's real directory) to a file
tool — it would be re-rooted and create a nested duplicate directory. The real
workspace directory shown by `execute` (pwd) is ONLY for shell commands.

Rules to avoid conflicts with sibling agents:
- Do ALL your work inside your own workspace.
- Never read, write, or run commands against a sibling's workspace or any
  shared host path unless the coordinator explicitly instructed it.
- If you need something a sibling produced, ask via `request_peer_comm`
  instead of touching their files.
- Long-running commands: pass a `timeout` to `execute`; never leave
  background servers running after your task ends."""


def _backend(label: str) -> LocalShellBackend:
    """Per-agent shell backend rooted in a private, persistent workspace.

    virtual_mode=True confines FILE tools to the workspace; shell cwd is the
    workspace too. Different agents get different roots — no shared files.
    """
    root = Path(WORKSPACE_ROOT).resolve() / label
    root.mkdir(parents=True, exist_ok=True)
    return LocalShellBackend(root_dir=root, virtual_mode=True, inherit_env=True)


def _model():
    return init_chat_model(
        os.environ.get("MODEL_NAME", "qwen4-max"),
        model_provider="openai",
        base_url=os.environ.get(
            "OPENAI_BASE_URL",
            "https://llm-dnrau7jbwsz0h5hg.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        ),
        api_key=os.environ["OPENAI_API_KEY"],
    )


def _peer_comm_enabled() -> bool:
    """Benchmark toggle: PEER_COMM_ENABLED=0 serves baseline graphs (no peer tool)."""
    return os.environ.get("PEER_COMM_ENABLED", "1") not in ("0", "false", "no")


def _worker(system_prompt: str, label: str, tools=None):
    model = _model()
    backend = _backend(label)
    workspace_prompt = _WORKSPACE_PROMPT
    peer_middleware = (
        [PeerCommWorkerMiddleware(agent_name=label)] if _peer_comm_enabled() else []
    )
    return create_agent(
        model,
        system_prompt=system_prompt + "\n\n" + workspace_prompt,
        tools=tools or [],
        middleware=[
            # Standard deep-agent core stack, WITHOUT SubAgentMiddleware /
            # AsyncSubAgentMiddleware — leaf agents, no `task` tool.
            FilesystemMiddleware(backend=backend),
            _ParentNotifierMiddleware(),  # stock run-end callback to the main agent
            create_summarization_middleware(model, backend),
            PatchToolCallsMiddleware(),
            # Our additions (subagent-side only).
            # Trajectory BEFORE Peer in the list: the after_agent chain runs
            # in REVERSE list order, so Peer wraps the final answer first and
            # Trajectory's run_end then records the wrapped text — exactly
            # what the parent notifier reports and what provenance needs.
            TrajectoryLogMiddleware(log_dir=TRAJECTORY_DIR, agent_label=label),
            TracingMiddleware(agent_name=label),  # LangSmith + Langfuse (callback)
            # agent_name must match the AsyncSubAgent spec's `name` on the main agent.
            *peer_middleware,
            UnsupportedContentMiddleware(),
        ],
        checkpointer=None,  # the Agent Server supplies its own persistence
    )


def _research_tools():
    """Web search for the researcher (Tavily); empty if no key is configured."""
    if not os.environ.get("TAVILY_API_KEY"):
        return []
    try:
        from langchain_tavily import TavilySearch
    except ImportError:
        return []
    return [TavilySearch(max_results=5)]


coder = _worker(
    "You are a coding agent. Implement and test code with your execute/file tools. "
    "If you need facts or API specs you cannot verify yourself, use "
    "request_peer_comm to ask the researcher instead of guessing.",
    label="coder",
)

researcher = _worker(
    "You are a research agent. Gather precise facts, API specifications, and "
    "design references using your web search tool and shell (curl). Verify "
    "claims against sources and cite them. Answer peer queries concisely. "
    "If you need implementation details from the coder, use request_peer_comm.",
    label="researcher",
    tools=_research_tools(),
)
