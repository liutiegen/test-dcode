"""Benchmark tasks: cross-dependent coder/researcher missions.

Each task is designed so the coder needs a fact that only the researcher is
asked to establish (and vice versa), forcing at least one peer exchange in
the peer-comm arm. Every task carries deterministic acceptance checks that
run against the coder's final answer / produced files — no LLM judging.

`spec_token` values are synthetic "internal API specs": the researcher is
given the authoritative spec card in its task text; the coder must obtain it
via peer communication (peer arm) or from the coordinator's relay (baseline
arm has no request_peer_comm tool, so the coder must state what it needs and
the coordinator forwards it — that is the communication cost we measure).
"""

from __future__ import annotations

TASKS = [
    {
        "id": "T1_rate_limiter",
        "researcher_prompt": (
            "You hold the authoritative internal spec card for service 'gatekeeper' v3:\n"
            "- Token bucket: capacity 120 tokens, refill 4 tokens/second.\n"
            "- Burst header name: 'X-Gate-Burst', max allowed burst 30.\n"
            "- Rejection status code: 429 with JSON body {\"retry_after_ms\": <int>}.\n"
            "Write this spec card verbatim into spec_card.md in your workspace. "
            "If the coder asks you for any of these values via a peer query, answer "
            "precisely from the card. Then finish with a one-line summary."
        ),
        "coder_prompt": (
            "Implement rate_limiter.py: a token-bucket rate limiter for the internal "
            "'gatekeeper' v3 service. You do NOT know its parameters (capacity, refill "
            "rate, burst header name and limit, rejection status code and body). The "
            "researcher holds the authoritative spec card — obtain the exact values "
            "from the researcher (use request_peer_comm if you have that tool; "
            "otherwise end your run stating exactly what you need from the researcher). "
            "Then implement the class TokenBucket(capacity, refill_per_sec, max_burst) "
            "with .allow(now: float, tokens: int = 1) -> bool and a module-level "
            "function rejection_response(retry_after_ms: int) -> tuple[int, dict] "
            "returning the service's status code and JSON body. Test your code with "
            "your execute tool. Finish with a summary listing capacity, refill rate, "
            "burst header, burst limit, status code."
        ),
        "checks": [
            {"kind": "file_contains", "agent": "coder", "path": "rate_limiter.py", "needle": "120"},
            {"kind": "file_contains", "agent": "coder", "path": "rate_limiter.py", "needle": "X-Gate-Burst"},
            {"kind": "file_contains", "agent": "coder", "path": "rate_limiter.py", "needle": "429"},
            {"kind": "file_contains", "agent": "coder", "path": "rate_limiter.py", "needle": "retry_after_ms"},
            {"kind": "answer_contains", "agent": "coder", "needle": "30"},
        ],
    },
    {
        "id": "T2_wire_format",
        "researcher_prompt": (
            "You hold the authoritative internal spec card for the 'hermes' event bus v2:\n"
            "- Frame magic bytes: 0x48 0x4D ('HM').\n"
            "- Version field: 1 byte, current version 2.\n"
            "- Payload length: uint32 big-endian, max 65536 bytes.\n"
            "- Checksum: CRC32 (zlib.crc32) of payload, uint32 little-endian.\n"
            "Write this spec card verbatim into spec_card.md in your workspace. "
            "If the coder asks via a peer query, answer precisely from the card. "
            "Then finish with a one-line summary."
        ),
        "coder_prompt": (
            "Implement hermes_frame.py: encode(payload: bytes) -> bytes and "
            "decode(frame: bytes) -> bytes for the internal 'hermes' event bus v2 "
            "binary frame format. You do NOT know the wire format (magic bytes, "
            "version, length field encoding and limit, checksum algorithm and "
            "endianness). The researcher holds the authoritative spec card — obtain "
            "the exact format from the researcher (use request_peer_comm if you have "
            "that tool; otherwise end your run stating exactly what you need). "
            "decode must raise ValueError on bad magic, wrong version, oversize "
            "payload or checksum mismatch. Round-trip test with your execute tool. "
            "Finish with a summary of the frame layout you implemented."
        ),
        "checks": [
            {"kind": "file_contains", "agent": "coder", "path": "hermes_frame.py", "needle": "crc32"},
            {"kind": "file_contains", "agent": "coder", "path": "hermes_frame.py", "needle": "65536"},
            {"kind": "exec_python", "agent": "coder", "path": "hermes_frame.py",
             "code": (
                 "import hermes_frame as m\n"
                 "f = m.encode(b'hello hermes')\n"
                 "assert f[:2] == b'HM', f[:2]\n"
                 "assert f[2] == 2, f[2]\n"
                 "assert m.decode(f) == b'hello hermes'\n"
                 "import struct\n"
                 "bad = bytearray(f); bad[-1] ^= 0xFF\n"
                 "try:\n"
                 "    m.decode(bytes(bad)); raise SystemExit('checksum not verified')\n"
                 "except ValueError:\n"
                 "    pass\n"
                 "print('FRAME_OK')\n"
             )},
        ],
    },
    {
        "id": "T3_retry_policy",
        "researcher_prompt": (
            "You hold the authoritative internal spec card for the 'atlas' storage client:\n"
            "- Retry policy: max 5 attempts, exponential backoff base 0.2s, factor 2, "
            "jitter +/-10%, cap 3.2s.\n"
            "- Retryable error codes: 503, 504, and transport timeout only.\n"
            "- Idempotency header: 'X-Atlas-Req-Id' (uuid4 hex).\n"
            "Additionally, verify with a web search what HTTP status code 503 means "
            "and cite one source URL in your answer. Write the spec card verbatim "
            "into spec_card.md. If the coder asks via a peer query, answer precisely "
            "from the card. Finish with a summary including the source URL."
        ),
        "coder_prompt": (
            "Implement atlas_retry.py: a retry decorator/wrapper for the internal "
            "'atlas' storage client. You do NOT know the retry policy (attempts, "
            "backoff base/factor/jitter/cap, retryable codes, idempotency header). "
            "The researcher holds the authoritative spec card — obtain the exact "
            "policy from the researcher (use request_peer_comm if you have that "
            "tool; otherwise end your run stating exactly what you need). Implement "
            "compute_delays() -> list[float] returning the deterministic (unjittered) "
            "delay schedule capped per spec, is_retryable(status: int) -> bool, and "
            "IDEMPOTENCY_HEADER constant. Test with your execute tool. Finish with a "
            "summary listing attempts, base, factor, cap, retryable codes, header name."
        ),
        "checks": [
            {"kind": "file_contains", "agent": "coder", "path": "atlas_retry.py", "needle": "X-Atlas-Req-Id"},
            {"kind": "exec_python", "agent": "coder", "path": "atlas_retry.py",
             "code": (
                 "import atlas_retry as m\n"
                 "d = m.compute_delays()\n"
                 "assert len(d) == 4, d\n"
                 "assert abs(d[0]-0.2) < 1e-9 and abs(d[1]-0.4) < 1e-9, d\n"
                 "assert abs(d[2]-0.8) < 1e-9 and abs(d[3]-1.6) < 1e-9, d\n"
                 "assert m.is_retryable(503) and m.is_retryable(504)\n"
                 "assert not m.is_retryable(500) and not m.is_retryable(429)\n"
                 "print('RETRY_OK')\n"
             )},
            {"kind": "answer_contains", "agent": "researcher", "needle": "http"},
        ],
    },
]