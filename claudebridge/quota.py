"""claude.ai free-plan quota payloads.

The web API answers an over-limit completion with HTTP 429 and a JSON body whose
``error.message`` is *itself* JSON::

    {"type": "exceeded_limit", "resetsAt": 1796044800, "remaining": null,
     "representativeClaim": "five_hour",
     "windows": {"5h": {"status": "exceeded_limit", "resets_at": ...,
                        "utilization": 1.01},
                 "7d": {"status": "within_limit",  "resets_at": ...,
                        "utilization": 0.04}}}

Parsing it lets the bridge report a precise reset time instead of guessing.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

# window names -> human wording
_WINDOW_LABEL = {"5h": "5-hour", "7d": "7-day"}


@dataclass(slots=True)
class QuotaWindow:
    name: str
    status: str
    resets_at: float
    utilization: float

    @property
    def label(self) -> str:
        return _WINDOW_LABEL.get(self.name, self.name)

    @property
    def exhausted(self) -> bool:
        return self.status in ("exceeded_limit", "over_limit") or self.utilization >= 1.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "window": self.name,
            "status": self.status,
            "resets_at": self.resets_at,
            "reset_in": max(0.0, self.resets_at - time.time()),
            "utilization": self.utilization,
        }


@dataclass(slots=True)
class QuotaSnapshot:
    """One parsed quota report from claude.ai."""

    exhausted: bool = False
    window: str = ""
    resets_at: float = 0.0
    remaining: int | None = None
    windows: dict[str, QuotaWindow] = field(default_factory=dict)
    captured_at: float = 0.0

    @property
    def label(self) -> str:
        return _WINDOW_LABEL.get(self.window, self.window or "usage")

    def as_dict(self) -> dict[str, Any]:
        return {
            "exhausted": self.exhausted,
            "window": self.window,
            "resets_at": self.resets_at,
            "reset_in": max(0.0, self.resets_at - time.time()),
            "remaining": self.remaining,
            "captured_at": self.captured_at,
            "windows": [w.as_dict() for w in self.windows.values()],
        }

    @property
    def expired(self) -> bool:
        return bool(self.resets_at) and self.resets_at <= time.time()

    def describe(self) -> str:
        if not self.exhausted:
            return "usage available"
        if self.expired:
            return f"{self.label} window has reset"
        wait = max(0.0, self.resets_at - time.time())
        hours, minutes = divmod(int(wait // 60), 60)
        when = f"{hours}h{minutes:02d}m" if hours else f"{minutes}m"
        return f"{self.label} limit reached - resets in {when}"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "QuotaSnapshot":
        windows = {
            w.get("window", ""): QuotaWindow(
                w.get("window", ""),
                str(w.get("status", "")),
                float(w.get("resets_at") or 0.0),
                float(w.get("utilization") or 0.0),
            )
            for w in data.get("windows") or []
            if isinstance(w, dict)
        }
        return cls(
            exhausted=bool(data.get("exhausted")),
            window=str(data.get("window") or ""),
            resets_at=float(data.get("resets_at") or 0.0),
            remaining=data.get("remaining"),
            windows=windows,
            captured_at=float(data.get("captured_at") or 0.0),
        )


def _decode_layers(value: Any, depth: int = 0) -> Any:
    """Unwrap ``{"type": "error", "error": {"message": "<json>"}}`` chains."""
    if depth > 3:
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("{"):
            try:
                return _decode_layers(json.loads(text), depth + 1)
            except Exception:
                return value
        return value
    if isinstance(value, dict):
        if "windows" in value or "resetsAt" in value:
            return value
        for key in ("error", "message", "detail"):
            if key in value:
                inner = _decode_layers(value[key], depth + 1)
                if isinstance(inner, dict):
                    return inner
    return value


def parse_quota(body: str | dict[str, Any] | None) -> QuotaSnapshot | None:
    """Return a snapshot if *body* (or its headers-derived text) is a quota report."""
    if not body:
        return None
    data: Any = body
    if isinstance(body, str):
        text = body.strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except Exception:
            if "exceeded_limit" not in text and "resetsAt" not in text:
                return None
            data = text
    if isinstance(data, str):
        return None
    data = _decode_layers(data)
    if not isinstance(data, dict):
        return None
    raw_windows = data.get("windows")
    if not isinstance(raw_windows, dict) or not raw_windows:
        return None

    windows: dict[str, QuotaWindow] = {}
    for name, info in raw_windows.items():
        if not isinstance(info, dict):
            continue
        windows[str(name)] = QuotaWindow(
            name=str(name),
            status=str(info.get("status") or ""),
            resets_at=_as_float(info.get("resets_at")),
            utilization=_as_float(info.get("utilization")),
        )

    exhausted_windows = [w for w in windows.values() if w.exhausted]
    representative = str(data.get("representativeClaim") or "")
    if representative:
        representative = representative.replace("five_hour", "5h").replace("seven_day", "7d")
    chosen = (
        windows.get(representative)
        or (exhausted_windows[0] if exhausted_windows else None)
        or next(iter(windows.values()), None)
    )
    resets_at = _as_float(data.get("resetsAt")) or (chosen.resets_at if chosen else 0.0)
    remaining = data.get("remaining")
    return QuotaSnapshot(
        exhausted=bool(exhausted_windows) or str(data.get("type")) == "exceeded_limit",
        window=chosen.name if chosen else representative,
        resets_at=resets_at,
        remaining=remaining if isinstance(remaining, int) else None,
        windows=windows,
        captured_at=time.time(),
    )


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0
