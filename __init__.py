"""Peer-to-peer communication for deepagents async subagents — subagent-side only.

The main agent is stock and untouched (no custom middleware). Routing uses the
main agent's existing machinery: its model reads the relay instructions embedded
in child notifications and forwards messages with the stock `update_async_task`
tool. Children never block waiting: requesting or answering a peer always ends
their run and yields the container, so cross-requests cannot deadlock.

- ``PeerCommWorkerMiddleware`` — attach to each SUBAGENT graph. Roster discovery
  (shared Store + parent thread), `request_peer_comm` tool, deterministic run
  termination on request, answer wrapping for relay back.
- ``TrajectoryLogMiddleware`` — attach to each SUBAGENT graph. Per-thread JSONL
  decision trail (model responses, tool calls, run start/end).
"""

from .observability import TracingMiddleware
from .trajectory import TrajectoryLogMiddleware
from .worker import PEER_WORKER_SYSTEM_PROMPT, PeerCommWorkerMiddleware, PeerWorkerState

__all__ = [
    "PEER_WORKER_SYSTEM_PROMPT",
    "PeerCommWorkerMiddleware",
    "PeerWorkerState",
    "TracingMiddleware",
    "TrajectoryLogMiddleware",
]
