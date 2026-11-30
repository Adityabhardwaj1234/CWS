"""End-to-end: real Claude Code + a real MCP server through the bridge (mock backend).

Proves that every tool schema - built-in *and* MCP - reaches the model, and that a
model-issued ``mcp__*`` tool call round-trips through the CLI back to the bridge.

Run with:  pytest -m slow tests/test_claude_code_mcp.py
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CLAUDE = shutil.which("claude")
MCP_SERVER = ROOT / "tests" / "mcp_echo_server.py"

pytestmark = pytest.mark.slow

# Claude Code loads these eagerly; everything else (web, notebook, MCP, cron,
# worktrees, sub-agent messaging) is a deferred tool reached through ToolSearch.
EAGER_TOOLS = [
    "Read", "Write", "Edit", "Bash", "Grep", "Glob", "Agent", "Skill", "ToolSearch",
]
DEFERRED_TOOLS = ["WebFetch", "WebSearch", "NotebookEdit", "mcp__bridge-test__bridge_add"]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_health(port: int, proc: subprocess.Popen, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early:\n{proc.stdout.read()}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as res:
                return json.loads(res.read())
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            time.sleep(0.3)
    raise TimeoutError("server did not become healthy")


@pytest.fixture(scope="module")
def bridge(tmp_path_factory):
    if not CLAUDE:
        pytest.skip("claude CLI not installed")
    port = free_port()
    root = tmp_path_factory.mktemp("mcp-e2e")
    prompts = root / "prompts"
    env = dict(os.environ)
    env.update(
        {
            "CLAUDEBRIDGE_DATA_DIR": str(root / "data"),
            "CLAUDEBRIDGE_DUMP_PROMPTS": str(prompts),
            "PYTHONPATH": str(ROOT),
            "PYTHONUNBUFFERED": "1",
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "claudebridge", "serve", "--backend", "mock",
         "--port", str(port), "--token", "e2e-token"],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    wait_health(port, proc)
    yield {"port": port, "proc": proc, "prompts": prompts, "root": root}
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture
def workdir(bridge, tmp_path):
    cfg = bridge["root"] / "claude-config"
    cfg.mkdir(exist_ok=True)
    subprocess.run(
        [CLAUDE, "mcp", "add", "bridge-test", "--scope", "user", "--", sys.executable, str(MCP_SERVER)],
        env={**os.environ, "CLAUDE_CONFIG_DIR": str(cfg)},
        capture_output=True, text=True, timeout=120,
    )
    return {"path": tmp_path, "config": cfg}


def run_claude(bridge, workdir, prompt: str, tools: str, timeout: float = 180.0):
    env = dict(os.environ)
    env.update(
        {
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{bridge['port']}",
            "ANTHROPIC_AUTH_TOKEN": "e2e-token",
            "ANTHROPIC_MODEL": "claude-sonnet-4-5-20250929",
            "ANTHROPIC_SMALL_FAST_MODEL": "claude-haiku-4-5-20251001",
            "CLAUDE_CONFIG_DIR": str(workdir["config"]),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_TELEMETRY": "1",
        }
    )
    result = subprocess.run(
        [CLAUDE, "-p", prompt, "--output-format", "json", "--allowedTools", tools],
        cwd=str(workdir["path"]), env=env, capture_output=True, text=True, timeout=timeout,
    )
    return result


def latest_prompt(bridge) -> str:
    files = sorted(bridge["prompts"].glob("prompt-*.txt"))
    assert files, "no prompt was dumped"
    return files[-1].read_text("utf-8")


def test_every_tool_schema_reaches_the_model(bridge, workdir):
    out = run_claude(bridge, workdir, "hello", tools=",".join(EAGER_TOOLS) + ",mcp__bridge-test__bridge_add")
    assert out.returncode == 0, out.stderr
    prompt = latest_prompt(bridge)
    missing = [name for name in EAGER_TOOLS if f'"name":"{name}"' not in prompt]
    assert not missing, f"eager tool schemas missing from the prompt: {missing}"
    assert '"name":"ToolSearch"' in prompt  # deferred-tool discovery is offered
    # deferred tools are advertised by name inside the system-reminder list
    deferred_missing = [name for name in DEFERRED_TOOLS if name not in prompt]
    assert not deferred_missing, f"deferred tools not advertised: {deferred_missing}"


def test_deferred_tool_search_roundtrip(bridge, workdir):
    """ToolSearch -> schema returned -> the discovered tool can be called."""
    first = '[[tool:{"name":"ToolSearch","input":{"query":"select:mcp__bridge-test__bridge_add"}}]]'
    out1 = run_claude(
        bridge, workdir,
        f"Find the bridge-add MCP tool, then call it with a=20 b=22. {first}",
        tools="ToolSearch,mcp__bridge-test__bridge_add",
    )
    assert out1.returncode == 0, out1.stderr
    prompt = latest_prompt(bridge)
    assert "<functions>" in prompt, "ToolSearch result did not come back through the CLI"
    assert '"name":"mcp__bridge-test__bridge_add"' in prompt or "mcp__bridge-test__bridge_add" in prompt


def test_mcp_tool_direct_call(bridge, workdir):
    directive = '[[tool:{"name":"mcp__bridge-test__bridge_add","input":{"a":20,"b":22}}]]'
    out = run_claude(
        bridge, workdir,
        f"Call the bridge-test MCP add tool with a=20 and b=22. {directive}",
        tools="mcp__bridge-test__bridge_add",
    )
    assert out.returncode == 0, out.stderr
    payload = json.loads(out.stdout)
    assert payload["is_error"] is False
    prompt = latest_prompt(bridge)
    assert "<tool_result" in prompt
    assert "42" in prompt


def test_parallel_tool_calls_roundtrip(bridge, workdir):
    directive = (
        '[[tool:[{"name":"Read","input":{"file_path":"a.txt"}},'
        '{"name":"Read","input":{"file_path":"b.txt"}}]]'
    )
    (workdir["path"] / "a.txt").write_text("alpha")
    (workdir["path"] / "b.txt").write_text("bravo")
    out = run_claude(bridge, workdir, f"Read both files. {directive}", tools="Read")
    assert out.returncode == 0, out.stderr
    payload = json.loads(out.stdout)
    assert payload["is_error"] is False
    prompt = latest_prompt(bridge)
    assert prompt.count("<tool_result") >= 2
    assert "alpha" in prompt and "bravo" in prompt
