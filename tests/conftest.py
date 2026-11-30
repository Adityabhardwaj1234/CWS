import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from claudebridge.config import Settings  # noqa: E402
from claudebridge.transport.base import ChatEvent, ModelInfo, TransportError  # noqa: E402


@pytest.fixture
def settings(tmp_path):
    s = Settings(
        data_dir=tmp_path / "data",
        backend="mock",
        headless=True,
        first_token_timeout=5.0,
        request_timeout=10.0,
        max_attempts=3,
        session_ttl=3600,
    )
    s.ensure_dirs()
    return s


class FakeTransport:
    """Scriptable transport used by engine/server tests."""

    name = "fake"

    def __init__(self, script=None, models=None):
        self.script = list(script or [])
        self.calls = []
        self.models_list = models or [
            ModelInfo("claude-sonnet-4-5-20250929", "Sonnet 4.5", "sonnet"),
            ModelInfo("claude-opus-4-5-20251101", "Opus 4.5", "opus"),
        ]
        self.closed = False

    async def models(self, account_id):
        return list(self.models_list)

    async def aclose(self):
        self.closed = True

    async def send(self, account_id, prompt, *, model="", conversation=None,
                   new_conversation=False, timeout=300.0):
        self.calls.append(
            {
                "account_id": account_id,
                "prompt": prompt,
                "model": model,
                "conversation": dict(conversation or {}),
                "new_conversation": new_conversation,
            }
        )
        step = self.script.pop(0) if self.script else ["ok"]
        if isinstance(step, BaseException):
            raise step
        done = False
        for item in step:
            if isinstance(item, ChatEvent):
                yield item
                if item.kind == "done":
                    done = True
            elif isinstance(item, TransportError):
                raise item
            elif isinstance(item, str):
                yield ChatEvent("text", text=item)
        if not done:
            yield ChatEvent("done")


@pytest.fixture
def fake_transport():
    return FakeTransport


async def collect(agen):
    out = []
    async for item in agen:
        out.append(item)
    return out


def sse_events(raw: str):
    """Parse an Anthropic SSE string into (event_name, payload) tuples."""
    events = []
    for frame in raw.strip().split("\n\n"):
        if not frame.strip():
            continue
        name = None
        data = None
        for line in frame.splitlines():
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
        events.append((name, data))
    return events
