"""Build the full provenance (traceability) report for a finished mission.

Sources, joined by thread/task ids:
  1. Trajectory JSONL files ({trajectory_dir}/{thread_id}.jsonl) — one per
     agent thread: model decisions, tool calls, run boundaries, parent links.
  2. Peer-comm blocks inside the recorded messages — every request / query /
     answer / reply, with sender and target task ids.
  3. (Optional) LangSmith runs — with LANGSMITH_API_KEY set, fetches the run
     tree for the mission's trace ids so each step also links to its trace URL.

Output: a single JSON document + a human-readable Markdown timeline, showing
for every conclusion: which agent produced it, in which run, triggered by
which task/peer message, down to the tool calls that produced the evidence.

CLI:
    python provenance.py --dir ./trajectories --root <main_thread_id> \
        [--out report.json] [--md report.md]

Without --root, every thread file in the directory is included and grouped
by parent_thread_id.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from ._protocol import (
    PEER_ANSWER_TAG,
    PEER_QUERY_TAG,
    PEER_REPLY_TAG,
    PEER_REQUEST_TAG,
    extract_block,
)

_TAGS = (PEER_REQUEST_TAG, PEER_QUERY_TAG, PEER_ANSWER_TAG, PEER_REPLY_TAG)


def _blocks_in(text: str) -> list[dict[str, Any]]:
    found = []
    for tag in _TAGS:
        payload = extract_block(text, tag)
        if payload is not None:
            found.append({"kind": tag, **payload})
    return found


def _content_text(record: dict[str, Any]) -> str:
    content = record.get("content", "")
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


def load_threads(directory: Path) -> dict[str, list[dict[str, Any]]]:
    threads: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(directory.glob("*.jsonl")):
        events = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        if events:
            threads[path.stem] = events
    return threads


def build_report(threads: dict[str, list[dict[str, Any]]], root: str | None = None) -> dict[str, Any]:
    """Join per-thread trajectories into one provenance document."""
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    timeline: list[dict[str, Any]] = []

    for thread_id, events in threads.items():
        parent = None
        agent = None
        runs: dict[str, dict[str, Any]] = {}
        for event in events:
            agent = event.get("agent") or agent
            kind = event.get("event")
            run_id = event.get("run_id", "")
            run = runs.setdefault(run_id, {"run_id": run_id, "steps": []})
            if kind == "run_start":
                run["started_at"] = event.get("ts")
                if notification := event.get("notification"):
                    run["triggered_by"] = notification
                    edges.append({
                        "type": "task-notification",
                        "from_task": notification.get("task_id"),
                        "to_thread": thread_id,
                        "status": notification.get("status"),
                        "ts": event.get("ts"),
                    })
                for block in _blocks_in(_content_text(event.get("input_tail") or {})):
                    run.setdefault("incoming_peer_messages", []).append(block)
                    edges.append({
                        "type": block["kind"],
                        "from_task": block.get("from_task_id"),
                        "to_thread": thread_id,
                        "ts": event.get("ts"),
                        "detail": {k: v for k, v in block.items() if k not in ("kind",)},
                    })
            elif kind == "model_response":
                msg = event.get("message") or {}
                step = {"ts": event.get("ts"), "type": "model", "content": _content_text(msg)}
                if calls := msg.get("tool_calls"):
                    step["tool_calls"] = calls
                run["steps"].append(step)
            elif kind == "tool_call":
                run["steps"].append({
                    "ts": event.get("ts"), "type": "tool", "tool": event.get("tool"),
                    "args": event.get("args"), "state_update": event.get("state_update"),
                })
            elif kind == "run_end":
                run["ended_at"] = event.get("ts")
                final = event.get("final_answer") or {}
                run["final_answer"] = _content_text(final)
                parent = (event.get("parent") or {}).get("thread_id") or parent
                for block in _blocks_in(_content_text(final)):
                    run.setdefault("outgoing_peer_messages", []).append(block)
                    target = block.get("target_task_id") or block.get("to_task_id")
                    edges.append({
                        "type": block["kind"],
                        "from_thread": thread_id,
                        "to_task": target,
                        "ts": event.get("ts"),
                        "detail": {k: v for k, v in block.items() if k not in ("kind",)},
                    })
            timeline.append({"ts": event.get("ts"), "thread": thread_id, "run": run_id, "event": kind})
        nodes[thread_id] = {"agent": agent, "parent_thread_id": parent, "runs": list(runs.values())}

    if root is not None:
        keep = {root}
        changed = True
        while changed:
            changed = False
            for tid, node in nodes.items():
                if tid not in keep and node.get("parent_thread_id") in keep:
                    keep.add(tid)
                    changed = True
        nodes = {tid: n for tid, n in nodes.items() if tid in keep}
        timeline = [t for t in timeline if t["thread"] in keep]

    timeline.sort(key=lambda t: t["ts"] or "")
    return {"root": root, "threads": nodes, "peer_edges": edges, "timeline": timeline}


def to_markdown(report: dict[str, Any]) -> str:
    lines = ["# Mission provenance report", ""]
    for tid, node in report["threads"].items():
        lines.append(f"## Thread `{tid}` — agent **{node['agent']}**")
        if node.get("parent_thread_id"):
            lines.append(f"Parent thread: `{node['parent_thread_id']}`")
        for run in node["runs"]:
            lines.append(f"\n### Run `{run['run_id']}` ({run.get('started_at', '?')} → {run.get('ended_at', '?')})")
            if trig := run.get("triggered_by"):
                lines.append(f"- Triggered by task notification: `{trig.get('task_id')}` ({trig.get('status')})")
            for block in run.get("incoming_peer_messages", []):
                lines.append(f"- Incoming `{block['kind']}` from `{block.get('from_task_id', '?')}`")
            for step in run["steps"]:
                if step["type"] == "tool":
                    lines.append(f"- {step['ts']} tool **{step['tool']}** args={json.dumps(step.get('args'), ensure_ascii=False)}")
                else:
                    calls = ", ".join(c["name"] for c in step.get("tool_calls", []))
                    suffix = f" → calls: {calls}" if calls else ""
                    text = re.sub(r"\s+", " ", step.get("content", ""))[:200]
                    lines.append(f"- {step['ts']} model: {text}{suffix}")
            for block in run.get("outgoing_peer_messages", []):
                target = block.get("target_task_id") or block.get("to_task_id")
                lines.append(f"- Outgoing `{block['kind']}` to `{target}`")
            if final := run.get("final_answer"):
                text = re.sub(r"\s+", " ", final)[:300]
                lines.append(f"- **Final answer**: {text}")
        lines.append("")
    lines.append("## Peer communication edges")
    for edge in report["peer_edges"]:
        src = edge.get("from_thread") or edge.get("from_task") or "?"
        dst = edge.get("to_task") or edge.get("to_thread") or "?"
        lines.append(f"- {edge['ts']} `{edge['type']}`: `{src}` → `{dst}`")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", default="./trajectories")
    parser.add_argument("--root", default=None, help="Main agent thread id; filters to its mission tree")
    parser.add_argument("--out", default=None)
    parser.add_argument("--md", default=None)
    args = parser.parse_args()
    report = build_report(load_threads(Path(args.dir)), args.root)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        print(text)
    if args.md:
        Path(args.md).write_text(to_markdown(report), encoding="utf-8")


if __name__ == "__main__":
    main()
