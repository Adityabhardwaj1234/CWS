"""Account pool: many claude.ai logins, health tracking and rotation."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

STATUS_OK = "ok"
STATUS_LIMITED = "limited"
STATUS_ERROR = "error"
STATUS_NEEDS_LOGIN = "needs_login"
STATUS_DISABLED = "disabled"


@dataclass
class Account:
    id: str
    name: str
    created: float = field(default_factory=time.time)
    state_path: str = ""
    email: str = ""
    plan: str = ""
    status: str = STATUS_OK
    reason: str = ""
    reset_at: float = 0.0
    last_used: float = 0.0
    last_ok: float = 0.0
    requests: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    messages: int = 0
    disabled: bool = False
    model_override: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    # -- state helpers ----------------------------------------------------
    def refresh(self, now: float | None = None) -> bool:
        """Clear an expired cooldown. Returns True when the account changed."""
        now = time.time() if now is None else now
        if self.status in (STATUS_LIMITED, STATUS_ERROR) and self.reset_at and now >= self.reset_at:
            self.status = STATUS_OK
            self.reason = ""
            self.reset_at = 0.0
            return True
        return False

    @property
    def usable(self) -> bool:
        if self.disabled or self.status == STATUS_NEEDS_LOGIN:
            return False
        if self.status == STATUS_OK:
            return True
        # a cooldown that has run out is no longer a reason to skip the account
        return self.cooldown_left() <= 0

    def cooldown_left(self, now: float | None = None) -> float:
        now = time.time() if now is None else now
        return max(0.0, self.reset_at - now)

    def public(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("state_path", None)
        data["cooldown_left"] = round(self.cooldown_left(), 1)
        data["has_state"] = bool(self.state_path) and Path(self.state_path).exists()
        return data


class AccountStore:
    def __init__(self, path: Path, *, quota_cooldown: float = 5 * 3600,
                 error_cooldown: float = 45.0, max_consecutive_failures: int = 3,
                 login_recheck: float = 180.0) -> None:
        self.path = Path(path)
        self.quota_cooldown = quota_cooldown
        self.error_cooldown = error_cooldown
        self.max_consecutive_failures = max_consecutive_failures
        self.login_recheck = login_recheck
        self._accounts: dict[str, Account] = {}
        self._lock = asyncio.Lock()
        self._load()

    # -- persistence ------------------------------------------------------
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text("utf-8"))
        except Exception:
            return
        for item in raw.get("accounts", []):
            try:
                acct = Account(**{k: v for k, v in item.items() if k in Account.__dataclass_fields__})
            except TypeError:
                continue
            acct.refresh()
            self._accounts[acct.id] = acct

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "accounts": [asdict(a) for a in self._accounts.values()]}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), "utf-8")
        os.replace(tmp, self.path)

    # -- queries ------------------------------------------------------------
    def all(self) -> list[Account]:
        self._expire()
        return sorted(self._accounts.values(), key=lambda a: a.created)

    def get(self, account_id: str) -> Account | None:
        acct = self._accounts.get(account_id)
        if acct:
            acct.refresh()
        return acct

    def by_name(self, name: str) -> Account | None:
        for acct in self._accounts.values():
            if acct.name == name or acct.id == name:
                return acct
        return None

    def __len__(self) -> int:
        return len(self._accounts)

    def _expire(self) -> None:
        """Promote accounts whose cooldown has run out (persisted once)."""
        if any(acct.refresh() for acct in self._accounts.values()):
            self._save()

    def summary(self) -> dict[str, Any]:
        self._expire()
        accounts = self.all()
        usable = [a for a in accounts if a.usable]
        return {
            "total": len(accounts),
            "usable": len(usable),
            "limited": sum(1 for a in accounts if a.status == STATUS_LIMITED),
            "needs_login": sum(1 for a in accounts if a.status == STATUS_NEEDS_LOGIN),
            "next_reset_in": min((a.cooldown_left() for a in accounts if a.status == STATUS_LIMITED),
                                 default=0.0),
        }

    def usage(self) -> list[dict[str, Any]]:
        """Per-account quota report (last observed windows + reset countdown)."""
        self._expire()
        out: list[dict[str, Any]] = []
        for acct in self.all():
            quota = acct.meta.get("quota") if isinstance(acct.meta, dict) else None
            out.append(
                {
                    "id": acct.id,
                    "name": acct.name,
                    "email": acct.email,
                    "status": acct.status,
                    "reason": acct.reason,
                    "reset_in": acct.cooldown_left(),
                    "quota": quota,
                }
            )
        return out

    async def set_quota(self, account_id: str, quota: dict[str, Any] | None) -> None:
        async with self._lock:
            acct = self._accounts.get(account_id)
            if not acct:
                return
            acct.meta["quota"] = quota
            self._save()

    # -- mutations ----------------------------------------------------------
    async def add(self, name: str | None = None, state_path: str | Path | None = None,
                  *, email: str = "", plan: str = "", meta: dict | None = None) -> Account:
        async with self._lock:
            account_id = "acct_" + uuid.uuid4().hex[:10]
            display = name or f"account-{len(self._accounts) + 1}"
            # make names unique
            existing = {a.name for a in self._accounts.values()}
            if display in existing:
                i = 2
                while f"{display}-{i}" in existing:
                    i += 1
                display = f"{display}-{i}"
            acct = Account(
                id=account_id,
                name=display,
                state_path=str(state_path or ""),
                email=email,
                plan=plan,
                meta=meta or {},
            )
            self._accounts[account_id] = acct
            self._save()
            return acct

    async def remove(self, account_id: str) -> bool:
        async with self._lock:
            acct = self._accounts.pop(account_id, None)
            if not acct:
                return False
            self._save()
            return True

    async def update(self, account_id: str, **fields: Any) -> Account | None:
        async with self._lock:
            acct = self._accounts.get(account_id)
            if not acct:
                return None
            for key, value in fields.items():
                if hasattr(acct, key):
                    setattr(acct, key, value)
            self._save()
            return acct

    async def mark_used(self, account_id: str) -> None:
        async with self._lock:
            acct = self._accounts.get(account_id)
            if acct:
                acct.last_used = time.time()
                acct.requests += 1
                self._save()

    async def mark_ok(self, account_id: str, *, input_tokens: int = 0, output_tokens: int = 0) -> None:
        async with self._lock:
            acct = self._accounts.get(account_id)
            if not acct:
                return
            acct.last_ok = time.time()
            acct.consecutive_failures = 0
            acct.failures = 0
            acct.input_tokens += int(input_tokens)
            acct.output_tokens += int(output_tokens)
            acct.messages += 1
            if acct.status == STATUS_ERROR:
                acct.status = STATUS_OK
                acct.reason = ""
                acct.reset_at = 0.0
            self._save()

    async def mark_limited(self, account_id: str, reset_at: float | None = None,
                           reason: str = "usage limit reached") -> None:
        async with self._lock:
            acct = self._accounts.get(account_id)
            if not acct:
                return
            acct.status = STATUS_LIMITED
            acct.reason = reason
            acct.reset_at = reset_at or (time.time() + self.quota_cooldown)
            self._save()

    async def mark_failure(self, account_id: str, reason: str) -> str:
        async with self._lock:
            acct = self._accounts.get(account_id)
            if not acct:
                return STATUS_OK
            acct.failures += 1
            acct.consecutive_failures += 1
            if acct.consecutive_failures >= self.max_consecutive_failures:
                acct.status = STATUS_ERROR
                acct.reset_at = time.time() + self.error_cooldown
            acct.reason = reason[:300]
            self._save()
            return acct.status

    async def mark_needs_login(self, account_id: str, reason: str = "session expired") -> None:
        async with self._lock:
            acct = self._accounts.get(account_id)
            if not acct:
                return
            acct.status = STATUS_NEEDS_LOGIN
            acct.reason = reason[:300]
            # transient auth/Cloudflare errors heal themselves after a while
            acct.reset_at = time.time() + self.login_recheck
            self._save()

    # -- rotation ------------------------------------------------------------
    def pick(
        self,
        *,
        exclude: Iterable[str] = (),
        prefer: str | None = None,
        model: str = "",
    ) -> Account | None:
        """Choose the next account: sticky first, then least-used healthy."""
        exclude = set(exclude)
        accounts = [a for a in self.all() if a.id not in exclude]
        healthy = [a for a in accounts if a.usable]
        if model:
            matching = [a for a in healthy if not a.model_override or a.model_override == model]
            if matching:
                healthy = matching
        if not healthy:
            return None
        if prefer:
            for acct in healthy:
                if acct.id == prefer:
                    return acct
        healthy.sort(key=lambda a: (a.requests, a.last_used))
        return healthy[0]

    def any_usable(self) -> bool:
        return any(a.usable for a in self.all())
