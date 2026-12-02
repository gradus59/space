"""Small local LLM calls for the space, routed through pi so they land in the agent journal.

    ask_json(system, user) -> LlmResult(data=dict|None, text=str, ms=int, error=str|None)

How a call runs:
  1. for space/* models: make sure the LM Studio server is up (`lms server start`);
  2. run pi non-interactively: no tools, no session, no context files, cwd = empty sandbox
     dir in space-data (the model can neither touch the project nor leave files), thinking off
     and temperature 0 for the space provider (set in the provider's request hook);
  3. the global agentlog extension records the prompt and the answer (agent=pi, model=...).

The model is any pi agent id "provider/model" (e.g. space/gemma-4-e4b-it-qat, zai/glm-4.7),
chosen per task in the AI settings (space-data/settings.json).

pi is started through node + its cli.js (not pi.cmd), so prompts never pass through cmd.exe quoting.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import space_config as cfg

HERE = Path(__file__).resolve().parent
PROVIDER_EXT = HERE / "pi-provider.ts"
AGENTLOG_EXT = HERE.parent / "agentlog" / "pi"  # journal; loaded explicitly because -ne skips settings
DEFAULT_MODEL = os.environ.get("SPACE_LLM_MODEL", "space/gemma-4-e4b-it-qat")
LMS_PORT = int(os.environ.get("SPACE_LLM_PORT", "1234"))
LMS_EXE = Path(os.environ.get("LMS_EXE") or Path.home() / ".lmstudio" / "bin" / "lms.exe")
TIMEOUT_S = 120
SANDBOX_DIR = cfg.data_dir("ai-sandbox")  # empty cwd for pi runs: no access to the project

FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)
OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


@dataclass
class LlmResult:
    data: dict | None
    text: str
    ms: int
    error: str | None = None


def _pi_cli() -> list[str]:
    """[node, .../pi-coding-agent/dist/bundle/cli.js] resolved from the installed pi."""
    node = shutil.which("node")
    shim = shutil.which("pi") or shutil.which("pi.cmd")
    if not node or not shim:
        raise RuntimeError("node or pi not found in PATH")
    cli = Path(shim).parent / "node_modules" / "@earendil-works" / "pi-coding-agent" / "dist" / "bundle" / "cli.js"
    if not cli.exists():
        raise RuntimeError(f"pi cli.js not found at {cli}")
    return [node, str(cli)]


def _port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def ensure_server() -> None:
    """Start the LM Studio server if it is not listening yet."""
    if _port_open(LMS_PORT):
        return
    if not LMS_EXE.exists():
        raise RuntimeError(f"LM Studio CLI not found: {LMS_EXE}")
    subprocess.run([str(LMS_EXE), "server", "start", "--port", str(LMS_PORT)],
                   capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    for _ in range(30):
        if _port_open(LMS_PORT):
            return
        time.sleep(0.5)
    raise RuntimeError("LM Studio server did not start")


def parse_json(text: str) -> dict | None:
    """First JSON object in the answer, tolerating ```json fences and surrounding prose."""
    cleaned = FENCE_RE.sub("", text.strip())
    m = OBJECT_RE.search(cleaned)
    if not m:
        return None
    try:
        value = json.loads(m.group(0))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def ask(system: str, user: str, model: str = DEFAULT_MODEL, cwd: Path | None = None,
        timeout_s: int | None = None) -> tuple[str, int]:
    """Plain text answer and elapsed milliseconds. One retry on transient connection errors.
    Remote models must answer in 60 s, space/* gets 180 s (LM Studio cold start included)."""
    timeout = timeout_s or (180 if model.startswith("space/") else 60)
    if model.startswith("space/"):
        ensure_server()
    else:
        # one-line answers: remote models with default thinking can hang for minutes on them,
        # "Film: Title" needs no reasoning. An explicit suffix in the model id wins.
        if ":" not in model.split("/", 1)[-1]:
            model = f"{model}:off"
    cmd = [*_pi_cli(), "-p", "--no-session", "--no-tools", "--no-skills", "--no-context-files",
           "-ne", "-e", str(AGENTLOG_EXT), "-e", str(PROVIDER_EXT), "--model", model, "--system-prompt", system, user]
    started = time.monotonic()
    env = {**os.environ, "SPACE_LLM_CALL": "1"}  # pi-provider.ts: thinking off, temperature 0
    last_err = ""
    for attempt in (1, 2):
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout, cwd=cwd or SANDBOX_DIR,
                                  env=env, creationflags=subprocess.CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"модель не ответила за {timeout} с — можно повторить или поискать как введено")
        out = proc.stdout.decode("utf-8", "replace").strip()
        if proc.returncode == 0:
            ms = int((time.monotonic() - started) * 1000)
            return out, ms
        last_err = proc.stderr.decode("utf-8", "replace").strip() or out
        if attempt == 1 and "connection" in last_err.lower():
            time.sleep(1.5)  # network blips: one quiet retry before giving up
            continue
        break
    raise RuntimeError(f"pi exited with {proc.returncode}: {last_err[:200]}")


def ask_json(system: str, user: str, model: str = DEFAULT_MODEL) -> LlmResult:
    try:
        text, ms = ask(system, user, model)
    except Exception as e:  # the caller decides how to degrade (e.g. "search as typed")
        return LlmResult(None, "", 0, str(e))
    data = parse_json(text)
    return LlmResult(data, text, ms, None if data is not None else "answer is not JSON")
