"""Transport contract shared by the API, DOM and mock backends."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Protocol, runtime_checkable


class TransportError(Exception):
    """Raised when a transport fails.

    ``kind`` is one of: ``login`` (session expired), ``quota`` (message limit),
    ``network``, ``http``, ``timeout``, ``protocol``.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str = "network",
        status: int | None = None,
        retryable: bool = True,
        reset_at: float | None = None,
        quota: Any = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retryable = retryable
        self.reset_at = reset_at
        self.quota = quota


@dataclass(slots=True)
class ChatEvent:
    kind: str  # text | limit | done | meta
    text: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ModelInfo:
    id: str
    display_name: str
    family: str = ""
    description: str = ""
    selector: str = ""  # how to find it in the web UI
    available: bool = True
    source: str = "api"

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "family": self.family,
            "description": self.description,
            "source": self.source,
            "available": self.available,
        }


@dataclass(slots=True)
class ModelTarget:
    """What to ask for: the JSON transports want the id, the DOM wants the label."""

    id: str = ""
    display_name: str = ""

    @classmethod
    def from_any(cls, value: Any) -> "ModelTarget":
        if isinstance(value, ModelTarget):
            return value
        if isinstance(value, ModelInfo):
            return cls(value.id, value.display_name or value.id)
        text = str(value or "")
        return cls(text, text)

    @property
    def label(self) -> str:
        return self.display_name or self.id


def detect_limit(text: str) -> tuple[bool, float | None]:
    """Look for claude.ai usage-limit wording in streamed text."""
    lowered = text.lower()
    patterns = (
        "out of free messages",
        "out of messages",
        "out of credits",
        "message limit",
        "reached your limit",
        "usage limit",
        "limit will reset",
        "limit resets",
        "you've hit your limit",
        "you have hit your limit",
        "upgrade to continue",
    )
    if not any(p in lowered for p in patterns):
        return False, None
    reset_at = None
    import re

    match = re.search(r"(?:resets?|reset in|again in)[^.\n]{0,40}?(\d{1,2})\s*(am|pm)", lowered)
    if match:
        hour = int(match.group(1)) % 12
        if match.group(2) == "pm":
            hour += 12
        now = time.localtime()
        target = time.mktime(
            (now.tm_year, now.tm_mon, now.tm_mday, hour, 0, 0, 0, 0, -1)
        )
        if target <= time.time():
            target += 86400
        reset_at = target
    else:
        minutes = re.search(r"(\d{1,3})\s*(?:minutes|mins)", lowered)
        hours = re.search(r"(\d{1,2})\s*(?:hours|hrs)", lowered)
        if minutes or hours:
            delta = int(minutes.group(1)) * 60 if minutes else 0
            delta += int(hours.group(1)) * 3600 if hours else 0
            reset_at = time.time() + delta
    return True, reset_at


@runtime_checkable
class Transport(Protocol):
    name: str

    async def models(self, account_id: str) -> list[ModelInfo]: ...

    def send(
        self,
        account_id: str,
        prompt: str,
        *,
        model: Any = "",
        conversation: dict[str, Any] | None = None,
        new_conversation: bool = False,
        timeout: float = 300.0,
    ) -> AsyncIterator[ChatEvent]: ...

    async def aclose(self) -> None: ...
