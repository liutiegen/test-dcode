"""Benchmark runner: drive coder+researcher missions through the MAIN agent.

Two arms per task:
  peer     — workers expose `request_peer_comm` (PEER_COMM_ENABLED=1)
  baseline — no peer tool (PEER_COMM_ENABLED=0); cross-agent information must
             travel through the coordinator's ordinary task messages.

For each (task, arm):
  1. Restart the subagent server (`langgraph dev`) with the arm's env.
  2. Launch the stock main agent headlessly:
         dcode -n "<mission>" -S all --max-turns ... --timeout ... -q
     The mission text forces the main agent to keep polling until both tasks
     are terminal and to relay peer-comm blocks verbatim.
  3. Collect metrics from the trajectory JSONL files written by
     TrajectoryLogMiddleware (wall time, runs, model calls, tool calls,
     tokens, peer exchanges) and run the task's deterministic checks against
     the coder/researcher workspaces and final answers.

Usage:
    python -m benchmark.runner --arms peer,baseline --tasks all \
        --out artifacts/benchmark_results.json

Runs from the project root. Requires OPENAI_API_KEY etc. in .env (loaded).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT.parent))

from benchmark.tasks import TASKS  # noqa: E402

from deepagents_peer_comm._protocol import (  # noqa: E402
    PEER_ANSWER_TAG,
    PEER_QUERY_TAG,
    PEER_REPLY_TAG,
    PEER_REQUEST_TAG,
    extract_block,
)

def _find_bin(name: str) -> str:
    """Local dev venv, container venvs, or PATH — first hit wins."""
    candidates = [
        ROOT / ".venv" / "bin" / name,
        Path("/root/.venv/bin") / name,
        Path("/opt/venv314/bin") / name,
        Path("/opt/venv312/bin") / name,
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"{name} not found (looked in {candidates} and PATH)")
    return found


DCODE = _find_bin("dcode")
LANGGRAPH = _find_bin("langgraph")
PORT = int(os.environ.get("BENCH_PORT", "2024"))


def _load_env() -> dict[str, str]:
    env = dict(os.environ)
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def _server_up(timeout: float = 90.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/ok", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(1)
    return False


def _write_dcode_config(env: dict[str, str]) -> None:
    """Point dcode's [async_subagents.*] at this run's local server port.

    dcode reads ~/.deepagents/config.toml; each mission gets its own server
    instance, so rewrite the url fields before launching the main agent.
    Other config sections (models/startup/shell) are preserved.
    """
    cfg = Path(env.get("HOME", str(Path.home()))) / ".deepagents" / "config.toml"
    text = cfg.read_text() if cfg.exists() else ""
    url = f"http://127.0.0.1:{PORT}"
    if not os.access(cfg, os.W_OK):
        # e.g. configMap-mounted config.toml (read-only): copy the profile to
        # a writable LOCAL path. Must not be on ossfs — sqlite state files
        # need real POSIX semantics (an ossfs profile makes dcode 500).
        writable = Path("/root/bench_dcode_home")
        (writable / ".deepagents").mkdir(parents=True, exist_ok=True)
        src_dir = cfg.parent
        if src_dir.exists():
            for item in src_dir.iterdir():
                if item.is_file():
                    shutil.copy2(item, writable / ".deepagents" / item.name)
        cfg = writable / ".deepagents" / "config.toml"
        env["HOME"] = str(writable)
        env["DEEPAGENTS_HOME"] = str(writable / ".deepagents")
    if os.environ.get("BENCH_SUITE") == "recon":
        descs = {
            "coder": "Analyst agent: reasons over investigation-case evidence and produces the final structured answer. Coordinates with the researcher for evidence.",
            "researcher": "Evidence researcher: searches the investigation case file (shell grep/python), extracts relevant log entries and dependency chains, writes evidence.md.",
        }
    else:
        descs = {
            "coder": "Coding agent: implements, refactors, and tests code with its execute/file tools. Can ask the researcher for facts via peer communication.",
            "researcher": "Research agent: gathers facts, API specs, and design references (web search + curl). Can ask the coder about implementation details.",
        }
    for name, desc in descs.items():
        section = (
            f"[async_subagents.{name}]\n"
            f'description = "{desc}"\n'
            f'graph_id = "{name}"\n'
            f'url = "{url}"\n'
        )
        pattern = rf"^\[async_subagents\.{name}\]\n(?:(?!\[).*\n?)*"
        if re.search(pattern, text, re.MULTILINE):
            text = re.sub(pattern, section, text, flags=re.MULTILINE)
        else:
            text = text.rstrip() + "\n\n" + section
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(text)


def _start_server(env: dict[str, str], log_path: Path) -> subprocess.Popen:
    proc = subprocess.Popen(
        [LANGGRAPH, "dev", "--host", "127.0.0.1",
         "--port", str(PORT), "--no-browser"],
        cwd=ROOT, env=env,
        stdout=log_path.open("w"), stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    if not _server_up():
        _stop_server(proc)
        raise RuntimeError(f"subagent server failed to start; see {log_path}")
    return proc


def _stop_server(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)


MISSION_TEMPLATE = """You are the coordinator of a two-agent benchmark mission.

Delegate BOTH subtasks now with start_async_task (they are independent launches):
1. start_async_task agent_name=researcher with description:
---
{researcher_prompt}
---
2. start_async_task agent_name=coder with description:
---
{coder_prompt}
---

Coordination rules (CRITICAL):
- While any task is running/pending, KEEP TAKING TURNS: alternate `execute` with
  `sleep 20` and list_async_tasks / check_async_task. Never end the conversation
  while a task is unfinished.
- Task notifications may contain [COORDINATION REQUEST ...] blocks asking you to
  relay a <peer-comm-query> or <peer-comm-reply> message to another task with
  update_async_task. Follow those instructions EXACTLY and verbatim (copy the
  tagged block character for character). Do not answer the questions yourself.
- If a worker ends its run saying it needs information from its sibling and there
  is no tagged block (baseline mode), forward the request yourself: send the
  question to the sibling with update_async_task, then relay the sibling's answer
  back to the requester with update_async_task. Prefix relayed questions with
  "From your sibling agent:" so the receiver knows to answer it.
- When BOTH tasks reached success/error/cancelled, write a mission summary to
  mission_summary.md (file tool) listing each task's final status and one-line
  result, then give your final answer: MISSION COMPLETE plus the two statuses.
"""


def _run_mission(task: dict, arm: str, out_dir: Path, timeout: int, max_turns: int) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    env = _load_env()
    env["PEER_COMM_ENABLED"] = "1" if arm == "peer" else "0"
    env["TRAJECTORY_DIR"] = str(out_dir / "trajectories")
    env["PEER_WORKSPACE_ROOT"] = str(out_dir / "workspaces")
    env["PEER_SUBAGENT_SERVER_URL"] = f"http://127.0.0.1:{PORT}"
    env.pop("PEER_PARENT_SERVER_URL", None)
    # Keep the arm's Langfuse sessions distinguishable.
    env["LANGFUSE_SESSION_PREFIX"] = f"{task['id']}_{arm}"

    _write_dcode_config(env)
    server_log = out_dir / "server.log"
    server = _start_server(env, server_log)
    started = time.time()
    try:
        mission = MISSION_TEMPLATE.format(
            researcher_prompt=task["researcher_prompt"],
            coder_prompt=task["coder_prompt"],
        )
        cmd = [str(DCODE), "-n", mission, "-S", "all",
               "--max-turns", str(max_turns), "--timeout", str(timeout), "-q"]
        dcode_log = out_dir / "dcode.log"
        with dcode_log.open("w") as f:
            run = subprocess.run(cmd, cwd=out_dir, env=env, stdout=f,
                                 stderr=subprocess.STDOUT, timeout=timeout + 120)
        rc = run.returncode
        final_text = dcode_log.read_text(errors="replace")[-4000:]
    except subprocess.TimeoutExpired:
        rc = 124
        final_text = "runner timeout"
    finally:
        _stop_server(server)
    wall = time.time() - started
    return {
        "task_id": task["id"], "arm": arm, "exit_code": rc,
        "wall_seconds": round(wall, 1),
        "main_agent_tail": final_text,
        "out_dir": str(out_dir),
    }


def _collect_metrics(out_dir: Path) -> dict:
    traj_dir = out_dir / "trajectories"
    per_agent: dict[str, dict] = {}
    peer_events = {t: 0 for t in (PEER_REQUEST_TAG, PEER_QUERY_TAG, PEER_REPLY_TAG, PEER_ANSWER_TAG)}
    for path in sorted(traj_dir.glob("*.jsonl")):
        for line in path.read_text().splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            agent = ev.get("agent", "?")
            a = per_agent.setdefault(agent, {
                "runs": 0, "model_calls": 0, "tool_calls": 0,
                "input_tokens": 0, "output_tokens": 0, "thread_ids": set(),
            })
            a["thread_ids"].add(ev.get("thread_id"))
            kind = ev.get("event")
            if kind == "run_start":
                a["runs"] += 1
            elif kind == "model_calls" or kind == "model_response":
                a["model_calls"] += 1
                usage = (ev.get("message") or {}).get("usage") or {}
                a["input_tokens"] += int(usage.get("input_tokens") or 0)
                a["output_tokens"] += int(usage.get("output_tokens") or 0)
            elif kind == "tool_call":
                a["tool_calls"] += 1
            text = json.dumps(ev, ensure_ascii=False)
            for tag in peer_events:
                peer_events[tag] += len(re.findall(rf"<{tag}>", text))
    for a in per_agent.values():
        a["thread_ids"] = sorted(x for x in a["thread_ids"] if x)
    return {"agents": per_agent, "peer_block_occurrences": peer_events}


def _final_answer(out_dir: Path, agent: str) -> str:
    """Concatenated run_end final answers for an agent (all its threads)."""
    texts = []
    for path in sorted((out_dir / "trajectories").glob("*.jsonl")):
        for line in path.read_text().splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("event") == "run_end" and ev.get("agent") == agent:
                final = ev.get("final_answer") or {}
                content = final.get("content", "")
                texts.append(content if isinstance(content, str) else json.dumps(content))
    return "\n".join(texts)


def _locate(ws: Path, rel: str) -> Path:
    """Find a workspace file, tolerating virtual-mode re-rooting.

    Workers occasionally pass the host absolute workspace path to a virtual
    file tool, which nests it under the workspace root. Accept the file at
    its canonical location first, else the unique nested copy.
    """
    direct = ws / rel
    if direct.exists():
        return direct
    matches = sorted(ws.rglob(Path(rel).name))
    return matches[0] if len(matches) == 1 else direct


def _run_checks(task: dict, out_dir: Path) -> list[dict]:
    results = []
    ws_root = out_dir / "workspaces"
    for check in task["checks"]:
        agent = check["agent"]
        ws = ws_root / agent
        ok, detail = False, ""
        try:
            if check["kind"] == "file_contains":
                p = _locate(ws, check["path"])
                ok = p.exists() and check["needle"] in p.read_text(errors="replace")
                detail = f"{p} exists={p.exists()}"
            elif check["kind"] == "answer_contains":
                ok = check["needle"].lower() in _final_answer(out_dir, agent).lower()
                detail = "needle in final answers"
            elif check["kind"] == "exec_python":
                code_path = _locate(ws, check["path"])
                if not code_path.exists():
                    detail = f"{code_path} missing"
                else:
                    probe = subprocess.run(
                        [sys.executable, "-c", check["code"]],
                        cwd=code_path.parent, capture_output=True, text=True, timeout=60,
                    )
                    ok = probe.returncode == 0
                    detail = (probe.stdout + probe.stderr)[-500:]
        except Exception as e:
            detail = f"{type(e).__name__}: {e}"
        results.append({"check": check, "passed": ok, "detail": detail})
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--arms", default="peer,baseline")
    ap.add_argument("--tasks", default="all")
    ap.add_argument("--timeout", type=int, default=1500, help="per-mission dcode timeout (s)")
    ap.add_argument("--max-turns", type=int, default=200)
    ap.add_argument("--out", default=str(ROOT / "artifacts" / "benchmark_results.json"))
    ap.add_argument("--results-dir", default=str(ROOT / "artifacts" / "benchmark_runs"))
    args = ap.parse_args()

    arms = args.arms.split(",")
    tasks = TASKS if args.tasks == "all" else [t for t in TASKS if t["id"] in args.tasks.split(",")]
    stamp = datetime.now(UTC).strftime("%m%d%H%M")
    all_results = []
    for task in tasks:
        for arm in arms:
            out_dir = Path(args.results_dir) / f"{stamp}_{task['id']}_{arm}"
            print(f"=== {task['id']} / {arm} -> {out_dir}", flush=True)
            result = _run_mission(task, arm, out_dir, args.timeout, args.max_turns)
            result["metrics"] = _collect_metrics(out_dir)
            result["checks"] = _run_checks(task, out_dir)
            result["checks_passed"] = sum(c["passed"] for c in result["checks"])
            result["checks_total"] = len(result["checks"])
            all_results.append(result)
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(json.dumps(all_results, ensure_ascii=False, indent=2))
            print(f"    exit={result['exit_code']} wall={result['wall_seconds']}s "
                  f"checks={result['checks_passed']}/{result['checks_total']}", flush=True)

    # Summary table
    print("\n| task | arm | exit | wall(s) | checks | peer requests | runs(c/r) | tokens(c/r) |")
    print("|---|---|---|---|---|---|---|---|")
    for r in all_results:
        agents = r["metrics"]["agents"]
        c, h = agents.get("coder", {}), agents.get("researcher", {})
        print(f"| {r['task_id']} | {r['arm']} | {r['exit_code']} | {r['wall_seconds']} "
              f"| {r['checks_passed']}/{r['checks_total']} "
              f"| {r['metrics']['peer_block_occurrences'][PEER_REQUEST_TAG]} "
              f"| {c.get('runs', 0)}/{h.get('runs', 0)} "
              f"| {c.get('input_tokens', 0) + c.get('output_tokens', 0)}"
              f"/{h.get('input_tokens', 0) + h.get('output_tokens', 0)} |")


if __name__ == "__main__":
    main()