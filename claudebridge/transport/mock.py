"""Mock transport used by the offline test suite and by ``--mock``.

It understands the bridge tool protocol, so tests can exercise Claude Code's
tool loop end-to-end without touching claude.ai.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass
from typing import Any, AsyncIterator

from ..transcript import estimate_tokens
from .base import ChatEvent, ModelInfo, ModelTarget, TransportError
from ..toolproto import format_tool_calls, ToolCall


@dataclass(slots=True)
class MockScenario:
    matcher: re.Pattern[str]
    response: Any  # str | list[str|ToolCall|dict] | callable(prompt, state) -> response


class MockTransport:
    name = "mock"

    def __init__(self, scenarios: list[MockScenario] | None = None) -> None:
        self.scenarios = scenarios or []
        self.calls: list[dict[str, Any]] = []
        self._models = [
            ModelInfo("claude-sonnet-4-5-20250929", "Sonnet 4.5 (mock)", "sonnet", source="mock"),
            ModelInfo("claude-opus-4-5-20251101", "Opus 4.5 (mock)", "opus", source="mock"),
            ModelInfo("claude-haiku-4-5-20251001", "Haiku 4.5 (mock)", "haiku", source="mock"),
        ]
        self._quota_remaining: dict[str, int] = {}
        self._fail_next: dict[str, str] = {}  # account -> kind
        self._conv_counter = 0

    # -- configuration ----------------------------------------------------
    def add(self, pattern: str, response: Any) -> "MockTransport":
        self.scenarios.append(MockScenario(re.compile(pattern, re.I | re.S), response))
        return self

    def set_quota(self, account_id: str, remaining: int) -> None:
        self._quota_remaining[account_id] = remaining

    def fail_next(self, account_id: str, kind: str = "http") -> None:
        self._fail_next[account_id] = kind

    # -- transport --------------------------------------------------------
    async def models(self, account_id: str) -> list[ModelInfo]:
        return list(self._models)

    async def send(
        self,
        account_id: str,
        prompt: str,
        *,
        model: str = "",
        conversation: dict[str, Any] | None = None,
        new_conversation: bool = False,
        timeout: float = 300.0,
    ) -> AsyncIterator[ChatEvent]:
        self.calls.append(
            {
                "account_id": account_id,
                "prompt": prompt,
                "model": ModelTarget.from_any(model).id,
                "conversation": dict(conversation or {}),
                "new_conversation": new_conversation,
            }
        )

        if account_id in self._fail_next:
            kind = self._fail_next.pop(account_id)
            if kind == "quota":
                yield ChatEvent("limit", data={"reset_at": 0.0, "reason": "quota"})
                return
            if kind == "login":
                raise TransportError("session expired", kind="login", retryable=False)
            raise TransportError("mock failure", kind=kind)

        remaining = self._quota_remaining.get(account_id)
        if remaining is not None:
            if remaining <= 0:
                yield ChatEvent("limit", data={"reset_at": 0.0, "reason": "quota exhausted"})
                return
            self._quota_remaining[account_id] = remaining - 1

        if new_conversation or not (conversation or {}).get("conversation_id"):
            self._conv_counter += 1
            conv_id = f"mock-conv-{self._conv_counter}"
        else:
            conv_id = str(conversation.get("conversation_id"))
        yield ChatEvent("meta", data={"conversation_id": conv_id, "new_conversation": new_conversation})

        if os.environ.get("CLAUDEBRIDGE_DUMP_PROMPTS"):
            from pathlib import Path as _Path

            out = _Path(os.environ["CLAUDEBRIDGE_DUMP_PROMPTS"])
            out.mkdir(parents=True, exist_ok=True)
            (out / f"prompt-{len(self.calls):02d}.txt").write_text(prompt, "utf-8")
        response = self._resolve(prompt)
        chunks = self._render(response, prompt)
        for chunk in chunks:
            await asyncio.sleep(0)  # exercise the async path
            if isinstance(chunk, ChatEvent):
                yield chunk
            else:
                yield ChatEvent("text", text=str(chunk))
        yield ChatEvent("done", data={"conversation_id": conv_id})

    async def aclose(self) -> None:
        return None

    # -- resolution -------------------------------------------------------
    def _resolve(self, prompt: str) -> Any:
        for scenario in reversed(self.scenarios):
            if scenario.matcher.search(prompt):
                response = scenario.response
                if callable(response):
                    return response(prompt, {"calls": list(self.calls)})
                return response
        return self._default(prompt)

    def _default(self, prompt: str) -> str:
        """Deterministic, conservative defaults for offline testing."""
        last = _last_user_text(prompt)
        if "<tool_result " in last:
            body = last.split("<tool_result ", 1)[1]
            body = body.split(">", 1)[1] if ">" in body else ""
            body = body.split("</tool_result>", 1)[0].strip()
            return f"The tool returned: {body[:160]}" if body else "The tool ran successfully."
        directive = _extract_directive(last)
        if directive:
            blob = directive.strip()
            for candidate in (blob, f"[{blob}]", blob + "]", f"[{blob}]]"):
                try:
                    data = json.loads(candidate)
                except Exception:
                    continue
                items = data if isinstance(data, list) else [data]
                calls = [
                    ToolCall(str(item["name"]), item.get("input") or {})
                    for item in items
                    if isinstance(item, dict) and item.get("name")
                ]
                if calls:
                    return calls if len(calls) > 1 else calls[0]
        if "2+2" in last or "2 + 2" in last:
            return "4"
        lines = [line.strip() for line in last.splitlines() if line.strip()]
        tail = lines[-1] if lines else ""
        if tail.lower() in ("hello", "hi"):
            return "hello"
        return f"echo: {tail[:200]}"

    def _render(self, response: Any, prompt: str) -> list[str | ChatEvent]:
        if isinstance(response, ChatEvent):
            return [response]
        if isinstance(response, str):
            return self._chunk(response)
        if isinstance(response, ToolCall):
            return self._chunk(format_tool_calls([response]))
        if isinstance(response, dict) and "name" in response:
            return self._chunk(format_tool_calls([ToolCall(response["name"], response.get("input", {}))]))
        if isinstance(response, list):
            calls: list[ToolCall] = []
            text_parts: list[str] = []
            events: list[str | ChatEvent] = []
            for item in response:
                if isinstance(item, ChatEvent):
                    events.append(item)
                elif isinstance(item, ToolCall):
                    calls.append(item)
                elif isinstance(item, dict) and "name" in item:
                    calls.append(ToolCall(item["name"], item.get("input", {})))
                elif isinstance(item, str):
                    text_parts.append(item)
                else:
                    text_parts.append(str(item))
            out: list[str | ChatEvent] = []
            for part in text_parts:
                out.extend(self._chunk(part))
            if calls:
                out.extend(self._chunk(("\n" if text_parts else "") + format_tool_calls(calls)))
            out.extend(events)
            return out
        return self._chunk(str(response))

    @staticmethod
    def _chunk(text: str, n: int = 37) -> list[str]:
        return [text[i : i + n] for i in range(0, len(text), n)] or [""]


def _extract_directive(text: str) -> str:
    """Return the JSON blob of the last ``[[tool:...]]`` directive in *text*."""
    marker = "[[tool:"
    start = text.rfind(marker)
    if start < 0:
        return ""
    blob = text[start + len(marker) :]
    depth = 0
    in_string = False
    escape = False
    for index, char in enumerate(blob):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
            if depth == 0:
                return blob[: index + 1]
    return blob


def _last_user_text(prompt: str) -> str:
    matches = re.findall(r"<user_turn>\s*(.*?)\s*</user_turn>", prompt, re.S)
    if matches:
        return matches[-1].strip()
    # plain string (no transcript tags)
    lines = [l for l in prompt.strip().splitlines() if l.strip()]
    return lines[-1] if lines else prompt.strip()
