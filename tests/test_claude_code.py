"""End-to-end: the real Claude Code CLI talks to the bridge (mock backend).

These tests prove the protocol works with the actual client, including a full
tool round-trip (tool_use -> CLI executes -> tool_result -> final answer).
Run with:  pytest -m slow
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

pytestmark = pytest.mark.slow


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
def bridge_server(tmp_path_factory):
    port = free_port()
    data = tmp_path_factory.mktemp("bridge-data")
    env = dict(os.environ)
    env["CLAUDEBRIDGE_DATA_DIR"] = str(data)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONPATH"] = str(ROOT)
    proc = subprocess.Popen(
        [sys.executable, "-m", "claudebridge", "serve", "--backend", "mock",
         "--port", str(port), "--token", "e2e-token"],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    health = wait_health(port, proc)
    assert health["backend"] == "mock"
    yield {"port": port, "proc": proc}
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture
def workdir(tmp_path):
    return tmp_path


def run_claude(bridge_server, workdir: Path, prompt: str, tools: str = "Write", timeout: float = 180.0):
    if not CLAUDE:
        pytest.skip("claude CLI not installed")
    env = dict(os.environ)
    cfg = workdir / ".claude-config"
    cfg.mkdir(exist_ok=True)
    env.update(
        {
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{bridge_server['port']}",
            "ANTHROPIC_AUTH_TOKEN": "e2e-token",
            "ANTHROPIC_MODEL": "claude-sonnet-4-5-20250929",
            "ANTHROPIC_SMALL_FAST_MODEL": "claude-haiku-4-5-20251001",
            "CLAUDE_CONFIG_DIR": str(cfg),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
        }
    )
    cmd = [CLAUDE, "-p", prompt, "--output-format", "json", "--allowedTools", tools]
    started = time.time()
    result = subprocess.run(
        cmd, cwd=str(workdir), env=env, capture_output=True, text=True, timeout=timeout
    )
    return {
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "elapsed": time.time() - started,
    }


def test_health_reports_mock_backend(bridge_server):
    with urllib.request.urlopen(
        f"http://127.0.0.1:{bridge_server['port']}/health", timeout=5
    ) as res:
        body = json.loads(res.read())
    assert body["status"] == "ok"
    assert body["backend"] == "mock"


def test_claude_code_plain_answer(bridge_server, workdir):
    out = run_claude(bridge_server, workdir, "hello", tools="")
    assert out["returncode"] == 0, out["stderr"]
    payload = json.loads(out["stdout"])
    assert "hello" in payload["result"].lower()
    assert payload["is_error"] is False


def test_claude_code_tool_roundtrip_writes_file(bridge_server, workdir):
    directive = '[[tool:{"name":"Write","input":{"file_path":"hello.txt","content":"hi"}}]]'
    out = run_claude(bridge_server, workdir, f"Create hello.txt with content hi. {directive}")
    assert out["returncode"] == 0, out["stderr"]
    target = workdir / "hello.txt"
    assert target.exists(), f"file not created; stdout={out['stdout']} stderr={out['stderr']}"
    assert target.read_text() == "hi"
    payload = json.loads(out["stdout"])
    assert payload["is_error"] is False


def test_claude_code_tool_roundtrip_reads_file(bridge_server, workdir):
    (workdir / "data.txt").write_text("the secret is 42")
    directive = '[[tool:{"name":"Read","input":{"file_path":"data.txt"}}]]'
    out = run_claude(
        bridge_server, workdir, f"Read data.txt and tell me. {directive}", tools="Read"
    )
    assert out["returncode"] == 0, out["stderr"]
    payload = json.loads(out["stdout"])
    assert payload["is_error"] is False


def test_claude_code_streams_multiple_turns(bridge_server, workdir):
    """A second invocation in the same directory must also work."""
    out1 = run_claude(bridge_server, workdir, "hello", tools="")
    out2 = run_claude(bridge_server, workdir, "hello again", tools="")
    assert out1["returncode"] == 0
    assert out2["returncode"] == 0
