"""RECON experiment runner: 3 methods on the same stratified question sample.

Arms
----
rag       — RECON-style RAG (entry-level chunks, dense embeddings top-k=50,
            single structured LLM call per question). No agents.
nop       — multi-agent WITHOUT peer communication: coder + researcher run as
            async subagents under the stock dcode coordinator; workers have NO
            request_peer_comm tool (PEER_COMM_ENABLED=0). Cross-agent info can
            only travel via run-end callbacks relayed by the coordinator.
peer      — the designed fine-grained peer-communication multi-agent system
            (PEER_COMM_ENABLED=1): workers exchange <peer-comm-*> blocks
            mid-task via the coordinator's stock update_async_task relay.

For the two multi-agent arms, EACH question is one mission: the coordinator
launches researcher (evidence gathering over the case file) and coder
(evidence synthesis + final answer) concurrently. The case file is available
to both workers as a read-only shared path (shell), mirroring a shared
document store; what differs between arms is ONLY the communication channel.

Scoring: benchmark.recon_data (ported RECON scorer; freeform = 2 LLM judges).

Usage (inside the cloud pod):
    python -m benchmark.recon_runner --arms rag,nop,peer \
        --out /data/out/runs/<stamp>/recon_results.json \
        --results-dir /data/out/runs/<stamp>/recon_runs
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT.parent))

from benchmark import recon_data as rd  # noqa: E402
from benchmark.runner import (  # noqa: E402
    DCODE, PORT, _collect_metrics, _load_env, _start_server, _stop_server,
    _write_dcode_config,
)

CASE_PATH = Path(os.environ.get("RECON_CASE_FILE", str(rd.CASE_DIR / "case_file.txt")))

_ANSWER_SCHEMA_HINT = """Answer format (CRITICAL): your FINAL message must end with a single JSON object on its own line:
- mcq_single:   {"abstain": false, "answer": "B"}          (letter A-F; or {"abstain": true})
- mcq_multiple: {"abstain": false, "answers": ["A","C"]}   (or {"abstain": true})
- integer:      {"abstain": false, "answer": 7}            (or {"abstain": true})
- ordering:     {"abstain": false, "order": ["B","A","C"]} (or {"abstain": true})
- freeform:     {"abstain": false, "answer": "2-3 sentences"} (or {"abstain": true})
Abstain ONLY if the evidence genuinely does not determine the answer."""

_RESEARCHER_PROMPT = """You are the evidence researcher on a RECON investigation-case question.

The full case file (550 timestamped log entries, ~480KB) is at the shared read-only path:
  {case_path}
Read it with your shell tools (grep/sed/python via execute). Do NOT copy it into your workspace.

QUESTION (type={qtype}, format={qfmt}):
{question}

Your job: locate and extract the evidence entries needed to answer this question.
- Search for the entities, timestamps and evidence IDs mentioned in the question/options.
- Trace dependencies ACROSS entries: conclusions cite earlier evidence; invalidations
  void downstream conclusions unless independently supported; check ALL relevant days.
- Write your findings to evidence.md in YOUR workspace: for each relevant entry give its
  exact header [Day X, HH:MM] [TYPE] [AUTHOR], a verbatim key excerpt, and why it matters.
  Include contradicting/invalidating entries and independent corroborations when present.
{peer_hint}
Finish with a one-paragraph summary of the evidence you established."""

_CODER_PROMPT = """You are the analyst on a RECON investigation-case question. Produce the FINAL ANSWER.

The full case file is at the shared read-only path:
  {case_path}
You may verify details against it with shell tools, but the researcher is gathering the
evidence for this question in parallel — coordinate to obtain their findings.

QUESTION (type={qtype}, format={qfmt}):
{question}

{peer_instruction}

Reason carefully over the evidence (multi-hop chains, invalidations and what survives them,
source conflicts and independent corroboration, counterfactual timelines, temporal windows).
Write your reasoning to analysis.md in your workspace.

{schema_hint}

Your FINAL message must contain the reasoning summary and end with the JSON answer object."""

_PEER_RESEARCHER_HINT = """The coder (analyst) is working on the same question in parallel and may ask you
for evidence via a peer query — answer precisely, citing entry headers and verbatim excerpts.
You may also proactively request_peer_comm to the coder if you need to know which aspect
they are stuck on. Check your peer roster for their task_id."""

_NOP_RESEARCHER_HINT = """You have NO direct channel to the coder. If the coordinator forwards a question
from the coder, answer it precisely from the case file, citing entry headers."""

_PEER_CODER_INSTRUCTION = """Use request_peer_comm to ask the researcher for the evidence they have gathered
(check the peer roster for their task_id). Ask EARLY — do not end your run just to wait;
the reply is delivered to your thread and you continue with full history. You can ask
follow-up peer queries if the first answer is insufficient. Base your final answer on the
combined evidence (their findings + your own verification against the case file)."""

_NOP_CODER_INSTRUCTION = """You have NO direct channel to the researcher. To obtain their findings: end your
run with a clear, specific request stating exactly what evidence you need (the coordinator
will forward it to the researcher and relay the answer back to you as a new message).
Alternatively, gather the evidence yourself from the case file. Base your final answer on
the evidence available to you."""

MISSION_TEMPLATE = """You are the coordinator of a RECON benchmark mission (one question, two workers).

Delegate BOTH subtasks now with start_async_task (independent launches):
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
  is no tagged block, forward the request yourself: send the question to the
  sibling with update_async_task, then relay the sibling's answer back to the
  requester with update_async_task. Prefix relayed questions with
  "From your sibling agent:" so the receiver knows to answer it.
- Do NOT answer the investigation question yourself and do NOT read the case file.
- When BOTH tasks reached success/error/cancelled, give your final answer:
  MISSION COMPLETE plus the two statuses and the coder's final JSON answer object
  copied verbatim.
"""


def _mission_prompts(q: dict, arm: str) -> tuple[str, str]:
    qtext = rd.format_question_prompt(q)
    if arm == "peer":
        r_hint, c_instr = _PEER_RESEARCHER_HINT, _PEER_CODER_INSTRUCTION
    else:
        r_hint, c_instr = _NOP_RESEARCHER_HINT, _NOP_CODER_INSTRUCTION
    researcher = _RESEARCHER_PROMPT.format(
        case_path=CASE_PATH, qtype=q["type"], qfmt=q["format"],
        question=qtext, peer_hint=r_hint)
    coder = _CODER_PROMPT.format(
        case_path=CASE_PATH, qtype=q["type"], qfmt=q["format"],
        question=qtext, peer_instruction=c_instr, schema_hint=_ANSWER_SCHEMA_HINT)
    return researcher, coder


def _final_answers(out_dir: Path, agent: str) -> list[str]:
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
    return texts


def _extract_final_json(text: str) -> str | None:
    """Last JSON object containing an answer/answers/order/abstain key.

    Handles fenced blocks and nested braces (freeform answers may contain
    quoted JSON like {"retry_after_ms": ...} inside the answer string).
    """
    best = None
    for m in re.finditer(r"\{", text):
        depth = 0
        in_str = False
        esc = False
        for i in range(m.start(), len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    s = text[m.start():i + 1]
                    try:
                        obj = json.loads(s)
                    except json.JSONDecodeError:
                        break
                    if isinstance(obj, dict) and any(
                            k in obj for k in ("answer", "answers", "order", "abstain")):
                        best = s
                    break
    return best


def _run_agent_mission(q: dict, arm: str, out_dir: Path, timeout: int, max_turns: int) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    env = _load_env()
    env["PEER_COMM_ENABLED"] = "1" if arm == "peer" else "0"
    env["TRAJECTORY_DIR"] = str(out_dir / "trajectories")
    env["PEER_WORKSPACE_ROOT"] = str(out_dir / "workspaces")
    env["PEER_SUBAGENT_SERVER_URL"] = f"http://127.0.0.1:{PORT}"
    env.pop("PEER_PARENT_SERVER_URL", None)
    env["LANGFUSE_SESSION_PREFIX"] = f"recon_{q['id']}_{arm}"
    env["BENCH_SUITE"] = "recon"
    _write_dcode_config(env)
    server = _start_server(env, out_dir / "server.log")
    started = time.time()
    try:
        r_prompt, c_prompt = _mission_prompts(q, arm)
        mission = MISSION_TEMPLATE.format(researcher_prompt=r_prompt, coder_prompt=c_prompt)
        cmd = [str(DCODE), "-n", mission, "-S", "all",
               "--max-turns", str(max_turns), "--timeout", str(timeout), "-q"]
        with (out_dir / "dcode.log").open("w") as f:
            run = subprocess.run(cmd, cwd=out_dir, env=env, stdout=f,
                                 stderr=subprocess.STDOUT, timeout=timeout + 120)
        rc = run.returncode
    except subprocess.TimeoutExpired:
        rc = 124
    finally:
        _stop_server(server)
    wall = time.time() - started
    answers = _final_answers(out_dir, "coder")
    raw = answers[-1] if answers else ""
    js = _extract_final_json(raw)
    parsed = rd.parse_answer(js if js else raw, q["format"])
    return {"exit_code": rc, "wall_seconds": round(wall, 1),
            "raw_final": raw[-3000:], "parsed_answer": parsed,
            "metrics": _collect_metrics(out_dir)}


def _run_rag_question(q: dict, index: dict, out_dir: Path, top_k: int) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    query = q["question"]
    if q.get("options"):
        query += " " + " ".join(f"{o['label']}) {o['text']}" for o in q["options"])
    chunks = rd.retrieve(index, query, top_k=top_k)
    context = "\n\n---\n\n".join(c["content"] for c in chunks)
    system = ("You are an expert detective analyst. You have been given retrieved excerpts "
              "from a criminal investigation case file. Answer the question based ONLY on "
              "the provided context. Be precise and concise.\n\n"
              "--- RETRIEVED CONTEXT ---\n" + context)
    user = rd.format_question_prompt(q) + "\n\n" + _ANSWER_SCHEMA_HINT + \
        "\nRespond with ONLY the JSON object."
    raw, usage = rd._chat(os.environ.get("MODEL_NAME", "qwen4-max"), system, user,
                          max_tokens=4000)
    parsed = rd.parse_answer(raw, q["format"])
    (out_dir / "rag_response.json").write_text(json.dumps(
        {"raw": raw, "usage": usage, "parsed": parsed,
         "retrieved_headers": [c["context"] for c in chunks]}, ensure_ascii=False, indent=1))
    return {"exit_code": 0, "wall_seconds": round(time.time() - started, 1),
            "raw_final": raw, "parsed_answer": parsed,
            "metrics": {"rag_usage": usage, "top_k": top_k}}


def _score(q: dict, parsed) -> dict:
    if q["format"] == "freeform":
        return rd.judge_freeform(q, parsed if isinstance(parsed, str) else str(parsed))
    return rd.score_question(q, parsed)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--arms", default="rag,nop,peer")
    ap.add_argument("--per-type", type=int, default=3)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("--max-turns", type=int, default=200)
    ap.add_argument("--top-k", type=int, default=50)
    ap.add_argument("--out", default=str(ROOT / "artifacts" / "recon_results.json"))
    ap.add_argument("--results-dir", default=str(ROOT / "artifacts" / "recon_runs"))
    args = ap.parse_args()

    questions = rd.sample_questions(per_type=args.per_type, seed=args.seed)
    print(f"RECON sample: {len(questions)} questions (seed={args.seed})", flush=True)
    stamp = datetime.now(UTC).strftime("%m%d%H%M")
    arms = args.arms.split(",")
    index = None
    if "rag" in arms:
        case_file, _ = rd.load_case()
        cache = Path(args.results_dir) / f"rag_index_{rd.EMBED_MODEL}.json"
        print("building RAG index...", flush=True)
        index = rd.build_index(case_file, cache)
        print(f"index ready: {len(index['chunks'])} chunks", flush=True)

    all_results = []
    for q in questions:
        for arm in arms:
            out_dir = Path(args.results_dir) / f"{stamp}_{q['id']}_{arm}"
            print(f"=== {q['id']} [{q['type']}/{q['format']}] / {arm}", flush=True)
            if arm == "rag":
                res = _run_rag_question(q, index, out_dir, args.top_k)
            else:
                res = _run_agent_mission(q, arm, out_dir, args.timeout, args.max_turns)
            res.update(question_id=q["id"], task_type=q["type"], qformat=q["format"],
                       arm=arm, out_dir=str(out_dir))
            try:
                res["score"] = _score(q, res["parsed_answer"])
            except Exception as e:  # noqa: BLE001
                res["score"] = {"correct": False, "score": 0.0, "status": "error",
                                "error": str(e)}
            all_results.append(res)
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(json.dumps(all_results, ensure_ascii=False, indent=1))
            s = res["score"]
            print(f"    exit={res['exit_code']} wall={res['wall_seconds']}s "
                  f"score={s.get('score')} status={s.get('status')}", flush=True)

    # summary
    print("\n| arm | n | mean score | accuracy | abstain% | wall(s) |")
    print("|---|---|---|---|---|---|")
    for arm in arms:
        rs = [r for r in all_results if r["arm"] == arm]
        if not rs:
            continue
        n = len(rs)
        mean = sum(r["score"].get("score", 0.0) for r in rs) / n
        acc = sum(1 for r in rs if r["score"].get("correct")) / n
        abst = sum(1 for r in rs if r["score"].get("status") == "unanswered") / n
        wall = sum(r["wall_seconds"] for r in rs)
        print(f"| {arm} | {n} | {mean:.3f} | {acc:.1%} | {abst:.1%} | {wall:.0f} |")


if __name__ == "__main__":
    main()