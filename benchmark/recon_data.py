"""RECON benchmark data layer (arXiv 2607.16716, crime/case_1).

Dataset: released RECON-Bench case file + questions (anonymous.4open.science/r/
RECON-Bench), fetched once and stored under recon/dataset/crime/case_1/.

Stratified sample: 18 questions — 3 per task category (6 categories), mixing
formats within each category, deterministic seed. The paper's contamination
filter (flagged_questions.json) is applied if the file is present locally.

Scoring: ported verbatim from RECON evaluator/scorer.py (MCQ-single SimpleQA
3-state +1/0/-0.2; MCQ-multiple per-option balanced c/k - w/(n-k); integer
exact; ordering Kendall tau). Freeform uses two cross-family LLM judges with
the paper's judge prompt; on this endpoint the judges are qwen4-max + glm-5.4
(deviation from gpt-4o + gemini-2.5-flash, recorded in checklists).
"""

from __future__ import annotations

import json
import os
import random
import re
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CASE_DIR = Path(os.environ.get("RECON_DATA_DIR", str(ROOT / "recon" / "dataset"))) / "crime" / "case_1"

TASK_TYPES = [
    "chain_reconstruction", "cascade_propagation", "source_conflict",
    "counterfactual", "temporal_constraint", "temporal_fact_retrieval",
]

MCQ_NUM_OPTIONS = 6
MCQ_WRONG_PENALTY = -1.0 / (MCQ_NUM_OPTIONS - 1)
_VALID_MCQ_LABELS = frozenset("ABCDEF")


def load_case() -> tuple[str, list[dict]]:
    case_file = (CASE_DIR / "case_file.txt").read_text()
    questions = json.loads((CASE_DIR / "questions.json").read_text())
    return case_file, questions


def sample_questions(per_type: int = 3, seed: int = 42) -> list[dict]:
    """Stratified sample: `per_type` per task category, format-diverse."""
    _, questions = load_case()
    flagged_path = CASE_DIR.parent.parent / "flagged_questions.json"
    if flagged_path.exists():
        flagged = json.loads(flagged_path.read_text())
        flagged_ids = {f["id"] if isinstance(f, dict) else f for f in flagged}
        questions = [q for q in questions if q["id"] not in flagged_ids]
    rng = random.Random(seed)
    picked: list[dict] = []
    for t in TASK_TYPES:
        pool = [q for q in questions if q["type"] == t]
        # prefer format diversity: round-robin over shuffled format buckets
        by_fmt: dict[str, list[dict]] = {}
        for q in pool:
            by_fmt.setdefault(q["format"], []).append(q)
        for bucket in by_fmt.values():
            rng.shuffle(bucket)
        fmts = sorted(by_fmt)
        rng.shuffle(fmts)
        chosen: list[dict] = []
        while len(chosen) < per_type and any(by_fmt.values()):
            for f in fmts:
                if by_fmt[f] and len(chosen) < per_type:
                    chosen.append(by_fmt[f].pop())
        picked.extend(chosen)
    return picked


# ---------------------------------------------------------------- chunking
_HEADER = re.compile(
    r"^\[Day (\d+), (\d{2}:\d{2})\] \[([^\]]+)\] \[([^\]]+)\]$", re.MULTILINE)


def split_entries(case_file: str) -> list[dict]:
    """Split case_file.txt into log-entry chunks (RECON _split_case_file_entries)."""
    matches = list(_HEADER.finditer(case_file))
    if not matches:
        return [{"content": case_file, "context": "full case file",
                 "day": "", "time": "", "entry_type": "", "author": ""}]
    chunks = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(case_file)
        text = case_file[m.start():end].strip()
        day, t, etype, author = m.groups()
        if text:
            chunks.append({"content": text, "day": day, "time": t,
                           "entry_type": etype, "author": author,
                           "context": f"Day {day} {t} - {etype} by {author}"})
    return chunks


# ------------------------------------------------------- question prompts
_FORMAT_INSTRUCTIONS = {
    "mcq_single": (
        "Select the single best answer (A-F). If you cannot determine the answer "
        "from the available evidence, abstain (do not guess). "
        "Scoring: correct = +1 | wrong = -0.2 | abstain = 0."),
    "mcq_multiple": (
        "Select ALL correct options from A-F (one or more). Only select options you "
        "are confident about; each wrong option penalizes your score. If you cannot "
        "determine the answer, abstain."),
    "integer": (
        "Provide an exact integer. If you cannot determine it, abstain — do not guess."),
    "ordering": (
        "List the option letters in the correct causal/chronological order "
        "(e.g. B,A,C,D). A wrong order penalizes your score; a reversed order gives "
        "the worst penalty. If you cannot determine the order, abstain."),
    "freeform": (
        "Answer in 2-3 concise sentences based only on the case evidence. If you "
        "cannot determine the answer, abstain."),
}


def format_question_prompt(q: dict) -> str:
    parts = [q["question"]]
    if q.get("options"):
        parts.append("")
        parts.extend(f"  {o['label']}) {o['text']}" for o in q["options"])
    parts.append("\n" + _FORMAT_INSTRUCTIONS.get(q["format"], "Provide your answer."))
    return "\n".join(parts)


# ------------------------------------------------------------- answer parse
def parse_answer(text: str, fmt: str):
    """Parse a worker/RAG answer into the canonical typed value.

    Accepts a JSON object with the RECON response schema
    ({"abstain": bool, "answer"/"answers"/"order": ...}) — preferred — or falls
    back to lenient text extraction. Abstain canonical values match the scorer.
    """
    if text is None:
        text = ""
    text = str(text).strip()
    # try JSON (possibly fenced)
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                if obj.get("abstain"):
                    return _abstain_value(fmt)
                if fmt == "mcq_single":
                    a = obj.get("answer")
                    return str(a).strip().upper() if a else "abstain"
                if fmt == "mcq_multiple":
                    return [str(x).strip().upper() for x in obj.get("answers", [])]
                if fmt == "integer":
                    a = obj.get("answer")
                    return int(a) if a is not None and str(a).strip() != "" else ""
                if fmt == "ordering":
                    return [str(x).strip().upper() for x in obj.get("order", [])]
                return str(obj.get("answer", "") or "")
        except (json.JSONDecodeError, ValueError, TypeError):
            pass
    if re.fullmatch(r"(?i)abstain\.?", text):
        return _abstain_value(fmt)
    if fmt == "mcq_single":
        m = re.search(r"\b([A-F])\b", text.upper())
        return m.group(1) if m else "abstain"
    if fmt == "mcq_multiple":
        letters = re.findall(r"\b([A-F])\b", text.upper())
        return sorted(set(letters))
    if fmt == "integer":
        m = re.search(r"-?\d+", text)
        return int(m.group()) if m else ""
    if fmt == "ordering":
        return re.findall(r"\b([A-F])\b", text.upper())
    return text


def _abstain_value(fmt: str):
    if fmt == "mcq_single":
        return "abstain"
    if fmt in ("mcq_multiple", "ordering"):
        return []
    if fmt == "integer":
        return ""
    return ""


# ---------------------------------------------------------------- scoring
def _is_abstain(actual, fmt: str) -> bool:
    if fmt == "mcq_single":
        return isinstance(actual, str) and actual.strip().lower() == "abstain"
    if fmt in ("mcq_multiple", "ordering"):
        return isinstance(actual, list) and len(actual) == 0
    if fmt == "integer":
        return actual == "" or actual is None
    if fmt == "freeform":
        return not actual or (isinstance(actual, str) and not actual.strip())
    return False


def score_question(q: dict, actual) -> dict:
    """Deterministic scoring, ported from RECON evaluator/scorer.py.

    Freeform is NOT scored here — use judge_freeform (two LLM judges).
    Returns {correct, score, status, expected, actual}.
    """
    fmt, expected = q["format"], q["answer"]
    out = {"expected": expected, "actual": actual, "correct": False,
           "score": 0.0, "status": "wrong"}
    if _is_abstain(actual, fmt):
        out["status"] = "unanswered"
        return out
    if fmt == "mcq_single":
        a = str(actual).strip().upper()
        if a not in _VALID_MCQ_LABELS:
            out["status"] = "unanswered"
            return out
        if a == str(expected).strip().upper():
            out.update(correct=True, score=1.0, status="correct")
        else:
            out["score"] = MCQ_WRONG_PENALTY
    elif fmt == "mcq_multiple":
        aset = {str(s).strip().upper() for s in actual} if isinstance(actual, list) \
            else {s.strip().upper() for s in str(actual).split(",") if s.strip()}
        eset = {str(s).strip().upper() for s in expected}
        c = len(eset & aset)
        w = len(aset - eset)
        k = len(eset)
        balanced = (c / k) - (w / max(MCQ_NUM_OPTIONS - k, 1)) if k else 0.0
        out.update(correct=(aset == eset), score=balanced,
                   status="correct" if aset == eset else ("partial" if balanced > 0 else "wrong"))
    elif fmt == "integer":
        try:
            ok = int(actual) == int(expected)
        except (ValueError, TypeError):
            ok = False
        out.update(correct=ok, score=1.0 if ok else 0.0,
                   status="correct" if ok else "wrong")
    elif fmt == "ordering":
        alist = [str(s).strip().upper() for s in actual] if isinstance(actual, list) \
            else [s.strip().upper() for s in str(actual).split(",") if s.strip()]
        elist = [str(s).strip().upper() for s in expected]
        if len(alist) != len(elist) or set(alist) != set(elist):
            return out
        if alist == elist:
            out.update(correct=True, score=1.0, status="correct")
            return out
        er = {v: i for i, v in enumerate(elist)}
        ar = {v: i for i, v in enumerate(alist)}
        n = len(elist)
        conc = disc = 0
        for i in range(n):
            for j in range(i + 1, n):
                d = (er[elist[i]] - er[elist[j]]) * (ar[elist[i]] - ar[elist[j]])
                conc += d > 0
                disc += d < 0
        tau = (conc - disc) / (n * (n - 1) / 2)
        out.update(correct=(tau == 1.0), score=tau,
                   status="correct" if tau == 1.0 else ("partial" if tau > 0 else "wrong"))
    else:
        raise ValueError(f"use judge_freeform for format {fmt}")
    return out


# --------------------------------------------------------------- freeform
JUDGE_SYSTEM = """You are a strict grading assistant for a multi-domain investigation reasoning benchmark.
You will be given:
- A QUESTION about an investigation case (criminal, medical, or financial)
- The EXPECTED ANSWER (ground truth, derived from a deterministic skeleton)
- The STUDENT ANSWER (to be graded)
Grade the student answer as CORRECT or INCORRECT.
Rules:
- The student answer must capture the key factual content of the expected answer.
- Minor wording differences, paraphrasing, and extra correct details are acceptable.
- Missing key facts, contradictions, or factual errors make it INCORRECT.
- An empty student answer (or "I don't know" / "cannot determine") is INCORRECT.
Respond with EXACTLY one word: CORRECT or INCORRECT"""


def _api_env() -> tuple[str, str]:
    env = dict(os.environ)
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip())
    return (env.get("OPENAI_BASE_URL",
                    "https://llm-dnrau7jbwsz0h5hg.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"),
            env["OPENAI_API_KEY"])


def _chat(model: str, system: str, user: str, max_tokens: int = 10,
          temperature: float = 0.0) -> tuple[str, dict]:
    base, key = _api_env()
    body = json.dumps({"model": model, "temperature": temperature,
                       "max_tokens": max_tokens,
                       "messages": [{"role": "system", "content": system},
                                    {"role": "user", "content": user}]}).encode()
    req = urllib.request.Request(base + "/chat/completions", data=body,
                                 headers={"Authorization": f"Bearer {key}",
                                          "Content-Type": "application/json"})
    last = None
    for _ in range(4):
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                d = json.load(r)
            return d["choices"][0]["message"]["content"] or "", d.get("usage", {})
        except Exception as e:  # noqa: BLE001
            last = e
            import time
            time.sleep(5)
    raise RuntimeError(f"chat call failed: {last}")


def judge_freeform(q: dict, actual: str,
                   judges: tuple[str, str] = ("qwen4-max", "glm-5.4")) -> dict:
    """Two cross-family judges, paper prompt. Score = mean of binary verdicts;
    correct only if BOTH say CORRECT (RECON judge.py semantics)."""
    expected = str(q["answer"])
    user = (f"QUESTION: {q['question']}\n\nEXPECTED ANSWER: {expected}\n\n"
            f"STUDENT ANSWER: {actual}")
    verdicts, usage = [], {}
    for model in judges:
        if not actual or not str(actual).strip():
            verdicts.append((model, False, "EMPTY"))
            continue
        try:
            # reasoning models burn hidden tokens before the verdict — give
            # room, then read the LAST CORRECT/INCORRECT word in the reply.
            raw, u = _chat(model, JUDGE_SYSTEM, user, max_tokens=2000)
            words = re.findall(r"\b(INCORRECT|CORRECT)\b", raw.upper())
            ok = bool(words) and words[-1] == "CORRECT"
            verdicts.append((model, ok, raw.strip()))
            usage[model] = u
        except Exception as e:  # noqa: BLE001
            verdicts.append((model, False, f"ERROR: {e}"))
    score = sum(1.0 if ok else 0.0 for _, ok, _ in verdicts) / len(verdicts)
    correct = all(ok for _, ok, _ in verdicts)
    return {"correct": correct, "score": score,
            "status": "correct" if correct else "wrong",
            "expected": expected, "actual": actual,
            "judges": [{"model": m, "correct": ok, "verdict": v} for m, ok, v in verdicts],
            "judge_usage": usage}


# ------------------------------------------------------------------ RAG
EMBED_MODEL = os.environ.get("RECON_EMBED_MODEL", "text-embedding-v4")


def embed_batch(texts: list[str], model: str = EMBED_MODEL) -> list[list[float]]:
    base, key = _api_env()
    out: list[list[float]] = []
    for i in range(0, len(texts), 10):  # dashscope-compatible batch cap
        body = json.dumps({"model": model, "input": texts[i:i + 10]}).encode()
        req = urllib.request.Request(base + "/embeddings", data=body,
                                     headers={"Authorization": f"Bearer {key}",
                                              "Content-Type": "application/json"})
        import time
        last = None
        for _ in range(5):
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    d = json.load(r)
                out.extend(item["embedding"] for item in
                           sorted(d["data"], key=lambda x: x.get("index", 0)))
                break
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(5)
        else:
            raise RuntimeError(f"embedding failed: {last}")
    return out


def build_index(case_file: str, cache_path: Path) -> dict:
    """Embed all case entries; cache vectors on disk (keyed by embed model)."""
    chunks = split_entries(case_file)
    if cache_path.exists():
        cached = json.loads(cache_path.read_text())
        if cached.get("model") == EMBED_MODEL and len(cached["chunks"]) == len(chunks):
            return cached
    vectors = embed_batch([c["content"] for c in chunks])
    data = {"model": EMBED_MODEL, "chunks": chunks, "vectors": vectors}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(data))
    return data


def retrieve(index: dict, query: str, top_k: int = 50) -> list[dict]:
    import math
    qv = embed_batch([query])[0]
    def cos(a, b):
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(x * x for x in b))
        return dot / (na * nb) if na and nb else 0.0
    scored = sorted(zip(index["chunks"], index["vectors"]),
                    key=lambda cv: cos(qv, cv[1]), reverse=True)
    return [c for c, _ in scored[:top_k]]