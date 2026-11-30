"""Transport implementations."""

from __future__ import annotations

import logging
from typing import Any, AsyncIterator

from .base import ChatEvent, ModelInfo, ModelTarget, TransportError, detect_limit
from .mock import MockTransport

log = logging.getLogger("claudebridge.transport")

__all__ = [
    "ChatEvent",
    "ModelInfo",
    "ModelTarget",
    "TransportError",
    "detect_limit",
    "MockTransport",
    "AutoTransport",
    "build_transport",
]


class AutoTransport:
    """Prefer the fast JSON endpoint, fall back to real UI automation.

    A couple of protocol-level failures (endpoints moved, fetch blocked) trip a
    breaker and the bridge keeps working through the DOM instead.
    """

    name = "auto"

    def __init__(self, api, dom, threshold: int = 2) -> None:
        self.api = api
        self.dom = dom
        self.threshold = threshold
        self.failures = 0
        self.mode = "api"

    async def models(self, account_id: str) -> list[ModelInfo]:
        if self.mode == "api":
            try:
                found = await self.api.models(account_id)
                if found:
                    return found
            except Exception as exc:  # noqa: BLE001
                log.debug("api model discovery failed: %s", exc)
        return await self.dom.models(account_id)

    async def send(
        self,
        account_id: str,
        prompt: str,
        *,
        model: Any = "",
        conversation: dict[str, Any] | None = None,
        new_conversation: bool = False,
        timeout: float = 300.0,
    ) -> AsyncIterator[ChatEvent]:
        if self.mode == "dom":
            async for event in self.dom.send(
                account_id, prompt, model=model, conversation=conversation,
                new_conversation=new_conversation, timeout=timeout,
            ):
                yield event
            return

        pending: list[ChatEvent] = []
        committed = False
        try:
            async for event in self.api.send(
                account_id, prompt, model=model, conversation=conversation,
                new_conversation=new_conversation, timeout=timeout,
            ):
                if not committed:
                    if event.kind in ("text", "limit", "done"):
                        for buffered in pending:
                            yield buffered
                        pending.clear()
                        committed = True
                    else:
                        pending.append(event)
                        continue
                yield event
            if not committed:
                for buffered in pending:
                    yield buffered
                committed = True
            return
        except TransportError as exc:
            if committed or exc.kind not in ("protocol", "http", "network"):
                raise
            self.failures += 1
            log.info("api transport failed (%s: %s) - trying DOM", exc.kind, exc)
            if self.failures >= self.threshold:
                self.mode = "dom"
                log.warning("switching to DOM transport permanently for this run")
            async for event in self.dom.send(
                account_id, prompt, model=model, conversation=conversation,
                new_conversation=new_conversation, timeout=timeout,
            ):
                yield event

    async def aclose(self) -> None:
        for impl in (self.api, self.dom):
            try:
                await impl.aclose()
            except Exception:
                pass


def build_transport(name: str, *, browser, store, settings, catalog=None):
    """Create the transport for a backend name."""
    if name == "mock":
        return MockTransport()
    if name == "api":
        from .api import ApiTransport

        return ApiTransport(browser, store, settings)
    if name == "dom":
        from .dom import DomTransport

        return DomTransport(browser, store, settings, catalog)
    if name == "auto":
        from .api import ApiTransport
        from .dom import DomTransport

        return AutoTransport(
            ApiTransport(browser, store, settings),
            DomTransport(browser, store, settings, catalog),
        )
    raise ValueError(f"unknown transport {name!r}")
