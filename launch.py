"""One-command launcher for the full setup.

    python launch.py            # start subagent server, configure dcode, print next step
    python launch.py --port 2024

What it does:
  1. Starts `langgraph dev` serving THIS directory's langgraph.json
     (coder + researcher leaf workers with peer-comm / trajectory / tracing
     middleware) on 127.0.0.1:<port>.
  2. Writes the [async_subagents.*] sections into ~/.deepagents/config.toml
     so deepagents_code (dcode) exposes them as async subagent tools.
     Existing sections for these names are replaced; other config is kept.
  3. Prints the dcode command to run. dcode itself is the MAIN agent —
     stock, unmodified; it starts its own internal server and drives the
     subagents via start_async_task / update_async_task.

Tracing env (export before running, or put in this directory's .env):
    LANGSMITH_TRACING=true  LANGSMITH_API_KEY=...  LANGSMITH_PROJECT=peer-comm
    LANGFUSE_PUBLIC_KEY=... LANGFUSE_SECRET_KEY=... LANGFUSE_HOST=...
    OPENAI_API_KEY=...      (subagent model)
    TRAJECTORY_DIR=/abs/path/trajectories   (shared dir for JSONL provenance)

The subagent server URL is also written into the workers' environment via
.env (PEER_SUBAGENT_SERVER_URL) so their roster discovery reads their own
server even when dcode's env differs.

Optional: pass --parent-port N if you run dcode's server on a known port.
It is written into .env as PEER_PARENT_SERVER_URL so workers can merge the
parent's authoritative task registry (names + live statuses) into their
roster. dcode normally picks an ephemeral port; without this, roster
discovery still works via sibling thread-metadata markers on the workers'
own server — only live status refresh from the parent is skipped.

Known limitation (stock dcode): its config loader has no update_strategy
field, so peer relays use the default `interrupt` strategy — a relayed
message interrupts the target's current run (checkpointed; it resumes with
the message). Requesters always end their own run first, so no deadlock.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = Path.home() / ".deepagents" / "config.toml"

SUBAGENTS = {
    "coder": "Coding agent: implements, refactors, and tests code. Can ask the researcher for facts via peer communication.",
    "researcher": "Research agent: gathers facts, API specs, and design references. Can ask the coder about implementation details.",
}


def _server_up(url: str, timeout: float = 60.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/ok", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
    return False


def _write_env(port: int, parent_port: int | None = None) -> None:
    """Ensure .env exists with the worker-side settings (keeps existing keys)."""
    env_path = HERE / ".env"
    existing = env_path.read_text() if env_path.exists() else ""
    updates = {
        "PEER_SUBAGENT_SERVER_URL": f"http://127.0.0.1:{port}",
        "TRAJECTORY_DIR": str(HERE / "trajectories"),
        "PEER_WORKSPACE_ROOT": str(HERE / "workspaces"),
    }
    if parent_port is not None:
        updates["PEER_PARENT_SERVER_URL"] = f"http://127.0.0.1:{parent_port}"
    for key, value in updates.items():
        if re.search(rf"^{key}=", existing, re.MULTILINE):
            existing = re.sub(rf"^{key}=.*$", f"{key}={value}", existing, flags=re.MULTILINE)
        else:
            existing += f"\n{key}={value}"
    env_path.write_text(existing.lstrip("\n") + "\n")


def _configure_dcode(port: int) -> None:
    """Add/replace [async_subagents.<name>] sections in dcode's config.toml."""
    text = CONFIG_PATH.read_text() if CONFIG_PATH.exists() else ""
    for name, description in SUBAGENTS.items():
        section = (
            f"[async_subagents.{name}]\n"
            f'description = "{description}"\n'
            f'graph_id = "{name}"\n'
            f'url = "http://127.0.0.1:{port}"\n'
        )
        pattern = rf"^\[async_subagents\.{name}\]\n(?:(?!\[).*\n?)*"
        if re.search(pattern, text, re.MULTILINE):
            text = re.sub(pattern, section, text, flags=re.MULTILINE)
        else:
            text = text.rstrip() + "\n\n" + section
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(text)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=2024)
    parser.add_argument("--no-server", action="store_true", help="Only write config; assume the server is already running")
    parser.add_argument("--parent-port", type=int, default=None,
                        help="dcode server port, if known (enables live roster status from the parent)")
    args = parser.parse_args()
    url = f"http://127.0.0.1:{args.port}"

    _write_env(args.port, args.parent_port)
    _configure_dcode(args.port)
    print(f"dcode config updated: {CONFIG_PATH}")

    proc = None
    if not args.no_server:
        langgraph = Path(sys.executable).parent / "langgraph"
        cmd = [str(langgraph), "dev", "--host", "127.0.0.1", "--port", str(args.port), "--no-browser"]
        print("Starting subagent server:", " ".join(cmd))
        proc = subprocess.Popen(cmd, cwd=HERE)
        if not _server_up(url):
            proc.terminate()
            sys.exit("Subagent server did not come up; check the log above.")
        print(f"Subagent server ready at {url} (graphs: {', '.join(SUBAGENTS)})")

    print("\nNext: start the MAIN agent with deepagents_code:")
    print("    dcode")
    print("Then delegate, e.g.: 'start_async_task researcher 调研X; start_async_task coder 实现Y'")
    print(f"Trajectories: {HERE / 'trajectories'}")
    print(f"Provenance report: python {HERE / 'provenance.py'} --dir {HERE / 'trajectories'} --md report.md")

    if proc is not None:
        try:
            proc.wait()
        except KeyboardInterrupt:
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=10)


if __name__ == "__main__":
    main()
