"""Wire format shared by the peer-communication middlewares.

Peer messages travel inside ordinary task notifications / task descriptions,
as tagged JSON blocks. The async-subagent notification pipeline HTML-escapes
result text (`_escape` in `deepagents.middleware.async_subagents`), so every
reader here unescapes before parsing.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

from langchain_core.messages import BaseMessage

PEER_REQUEST_TAG = "peer-comm-request"
"""Child -> parent: the child ended its run to ask a peer something."""

PEER_QUERY_TAG = "peer-comm-query"
"""Parent -> target child: a peer's question, relayed by the coordinator."""

PEER_REPLY_TAG = "peer-comm-reply"
"""Coordinator -> requesting child: the peer's answer (relayed via update_async_task)."""

PEER_ANSWER_TAG = "peer-comm-answer"
"""Answering child -> coordinator: the answer, tagged with the requester's task_id."""

PEER_ROSTER_TAG = "peer-roster"
"""Parent -> child at launch: summary info about the other agents."""


def encode_block(tag: str, payload: dict[str, Any]) -> str:
    """A payload as a tagged JSON block."""
    return f"<{tag}>{json.dumps(payload, ensure_ascii=False)}</{tag}>"


def extract_block(text: str, tag: str) -> dict[str, Any] | None:
    """The first tagged JSON payload in `text`, or None. Unescapes HTML first."""
    match = re.search(rf"<{tag}>(.*?)</{tag}>", html.unescape(text), re.DOTALL)
    if match is None:
        return None
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def message_text(message: BaseMessage) -> str:
    """All text of a message, joined. Non-text blocks are skipped."""
    content = message.content
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "\n".join(parts)


def result_text(message: BaseMessage) -> str:
    """The `<result>` section of a task notification, unescaped; falls back to the full text.

    Notification bodies wrap the subagent's answer in `<result>...</result>`
    (see `_notification_body`); the header/note around it is coordinator noise.
    """
    text = html.unescape(message_text(message))
    match = re.search(r"<result>\n(.*?)\n</result>", text, re.DOTALL)
    return match.group(1) if match else text
