"""Model discovery, aliasing and the dynamic picker.

Claude Code asks for ids such as ``claude-sonnet-4-5-20250929`` or the aliases
``sonnet`` / ``opus`` / ``haiku``. The web account exposes whatever it can use,
so ids are resolved against the *live* model list scraped from that account,
falling back to family matching (so a future ``claude-sonnet-9`` still works).
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Iterable

from .transport.base import ModelInfo

FAMILIES = ("fable", "opus", "sonnet", "haiku")
FAMILY_RANK = {"fable": 0, "opus": 1, "sonnet": 2, "haiku": 3}


def sort_key(model: "ModelInfo") -> tuple:
    """Newest version first, then most capable family first."""
    return (version_of(model.display_name or model.id), -FAMILY_RANK.get(model.family, 9))

FALLBACK_MODELS: list[ModelInfo] = [
    ModelInfo("claude-opus-4-5-20251101", "Opus 4.5", "opus", "Most capable", source="fallback"),
    ModelInfo("claude-sonnet-4-5-20250929", "Sonnet 4.5", "sonnet", "Best balance", source="fallback"),
    ModelInfo("claude-haiku-4-5-20251001", "Haiku 4.5", "haiku", "Fastest", source="fallback"),
    ModelInfo("claude-opus-4-1-20250805", "Opus 4.1", "opus", "", source="fallback"),
    ModelInfo("claude-sonnet-4-20250514", "Sonnet 4", "sonnet", "", source="fallback"),
]


def family_of(text: str) -> str:
    lowered = (text or "").lower()
    for family in FAMILIES:
        if family in lowered:
            return family
    return ""


def version_of(text: str) -> tuple[int, int]:
    lowered = (text or "").lower()
    # 4.5 / 4-5 / 3.7 style version next to a family name
    match = re.search(rf"{family_of(lowered)}[\s\-_]*v?(\d+)(?:[.\-_](\d+))?", lowered)
    if not match:
        match = re.search(r"(\d+)[.\-_](\d+)", lowered)
        if match:
            return (int(match.group(1)), int(match.group(2)))
        match = re.search(r"(\d+)", lowered)
        return (int(match.group(1)), 0) if match else (0, 0)
    return (int(match.group(1)), int(match.group(2) or 0))


def _looks_like_id(value: str) -> bool:
    return bool(value) and " " not in value and len(value) > 3


def normalize_models(raw: Any, *, source: str = "api") -> list[ModelInfo]:
    """Convert any of claude.ai's model payload shapes into ModelInfo list."""
    items: list[Any] = []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        for key in ("models", "data", "items", "available_models"):
            value = raw.get(key)
            if isinstance(value, list):
                items = value
                break
        if not items and isinstance(raw.get("account"), dict):
            inner = raw["account"].get("models")
            if isinstance(inner, list):
                items = inner

    out: list[ModelInfo] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            display = item
            model_id = item.lower().replace(" ", "-")
            desc = ""
        elif isinstance(item, dict):
            display = str(
                item.get("display_name")
                or item.get("name")
                or item.get("label")
                or item.get("title")
                or item.get("model")
                or ""
            ).strip()
            model_id = str(
                item.get("uuid")
                or item.get("id")
                or item.get("model")
                or item.get("api_name")
                or item.get("slug")
                or ""
            ).strip()
            desc = str(item.get("description") or item.get("summary") or "")
        else:
            continue
        if not display and not model_id:
            continue
        if not model_id:
            model_id = re.sub(r"[^a-z0-9]+", "-", display.lower()).strip("-")
        family = family_of(display) or family_of(model_id)
        if not family and "claude" not in model_id.lower():
            continue
        if model_id in seen:
            continue
        seen.add(model_id)
        out.append(
            ModelInfo(
                id=model_id,
                display_name=display or model_id,
                family=family,
                description=desc,
                selector=display or model_id,
                source=source,
            )
        )
    out.sort(key=sort_key, reverse=True)
    return out


class ModelCatalog:
    """Live model list with alias resolution + on-disk cache."""

    def __init__(self, cache_file=None, default_model: str = "") -> None:
        self.cache_file = cache_file
        self.default_model = default_model
        self._models: list[ModelInfo] = []
        self._fetched_at: float = 0.0
        self._per_account: dict[str, list[ModelInfo]] = {}
        self._load_cache()

    # -- persistence -----------------------------------------------------
    def _load_cache(self) -> None:
        if not self.cache_file:
            return
        try:
            raw = json.loads(self.cache_file.read_text("utf-8"))
        except Exception:
            return
        models = normalize_models(raw.get("models"), source="cache")
        if models:
            self._models = models
            self._fetched_at = float(raw.get("fetched_at") or 0)

    def _save_cache(self) -> None:
        if not self.cache_file:
            return
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            self.cache_file.write_text(
                json.dumps(
                    {
                        "fetched_at": self._fetched_at,
                        "models": [
                            {
                                "uuid": m.id,
                                "display_name": m.display_name,
                                "description": m.description,
                                "source": m.source,
                            }
                            for m in self._models
                        ],
                    },
                    indent=1,
                ),
                "utf-8",
            )
        except Exception:
            pass

    # -- list --------------------------------------------------------------
    def all(self) -> list[ModelInfo]:
        return list(self._models) if self._models else list(FALLBACK_MODELS)

    def is_live(self) -> bool:
        return bool(self._models)

    def age(self) -> float:
        return time.time() - self._fetched_at if self._fetched_at else float("inf")

    def public(self) -> list[dict[str, Any]]:
        return [m.public() for m in self.all()]

    def merge(self, models: Iterable[ModelInfo], *, source: str = "api") -> int:
        models = [m for m in models if m.id]
        if not models:
            return 0
        # the same model can appear with a derived id ("opus-5-5") and the real
        # one ("claude-opus-5-5"); the display name is the identity that matters
        incoming_names = {(m.display_name or "").lower() for m in models}
        incoming_names.discard("")
        previous_ids = {m.id for m in self._models}
        self._models = [
            m for m in self._models if (m.display_name or "").lower() not in incoming_names
        ]
        known = {m.id for m in self._models}
        added = 0
        for model in models:
            if model.id not in known:
                self._models.append(model)
                known.add(model.id)
                if model.id not in previous_ids:
                    added += 1
        self._models.sort(key=sort_key, reverse=True)
        self._fetched_at = time.time()
        self._save_cache()
        return added

    async def refresh_from(self, transport, account_ids: list[str]) -> list[ModelInfo]:
        """Ask every account for its model list; first success wins, rest merge."""
        collected: list[ModelInfo] = []
        live = getattr(transport, "name", "") != "mock"
        for account_id in account_ids:
            try:
                models = await transport.models(account_id)
            except Exception:
                continue
            if models:
                self._per_account[account_id] = models
                collected.extend(models)
        if collected:
            if live:
                # a successful live read is the whole truth: drop cached leftovers
                self._models = []
            self.merge(collected, source="live")
        return self.all()

    def account_models(self, account_id: str) -> list[ModelInfo] | None:
        return self._per_account.get(account_id)

    # -- resolution ----------------------------------------------------------
    def resolve(self, requested: str | None) -> ModelInfo | None:
        """Map an arbitrary requested id/alias to a concrete web-chat model."""
        models = self.all()
        if not models:
            return None
        wanted = (requested or self.default_model or "").strip()
        if not wanted:
            return self._preferred(models, "sonnet") or models[0]

        lowered = wanted.lower()
        # 1. exact id (case-insensitive)
        for model in models:
            if model.id.lower() == lowered:
                return model
        # 2. exact display name
        for model in models:
            if model.display_name.lower() == lowered:
                return model
        # 3. alias -> family
        family = family_of(lowered)
        if family:
            return self._preferred(models, family)
        # 4. "claude-3-5-haiku-20241022" style with family somewhere inside
        return self._preferred(models, "sonnet") or models[0]

    @staticmethod
    def _preferred(models: list[ModelInfo], family: str) -> ModelInfo | None:
        candidates = [m for m in models if m.family == family]
        if not candidates:
            return None
        candidates.sort(key=lambda m: version_of(m.display_name or m.id), reverse=True)
        return candidates[0]

    def default(self) -> ModelInfo | None:
        return self.resolve(self.default_model or "")

    def display_name(self, requested: str | None) -> str:
        model = self.resolve(requested)
        return model.display_name if model else (requested or "")
