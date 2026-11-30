"""HTTP layer: Anthropic-compatible API + admin dashboard."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from . import __version__
from .accounts import AccountStore
from .admin_ui import ADMIN_HTML
from .browser import BrowserManager
from .config import Settings
from .engine import Engine
from .models import ModelCatalog
from .schema import MessageRequest
from .transcript import build_prompt, estimate_tokens
from .transport import build_transport
from .wire import MessageStream, error_body, sse

log = logging.getLogger("claudebridge.server")

PING_INTERVAL = 12.0


# --------------------------------------------------------------------------
# login jobs (visible browser -> saved storage state)
# --------------------------------------------------------------------------


class LoginJobs:
    def __init__(self, bridge: "Bridge") -> None:
        self.bridge = bridge
        self.jobs: dict[str, dict[str, Any]] = {}

    def start(self, name: str) -> str:
        job_id = "job_" + uuid.uuid4().hex[:8]
        self.jobs[job_id] = {"id": job_id, "name": name, "status": "running", "started": time.time()}
        asyncio.create_task(self._run(job_id, name))
        return job_id

    async def _run(self, job_id: str, name: str) -> None:
        job = self.jobs[job_id]
        try:
            settings = self.bridge.settings
            browser = self.bridge.browser or BrowserManager(settings)
            own_browser = self.bridge.browser is None
            info = await browser.interactive_login(name)
            if own_browser:
                await browser.stop()
            account = await self.bridge.store.add(
                name,
                state_path=None,
                email=info.get("email", ""),
                plan=info.get("plan", ""),
                meta={"org": info.get("org", ""), "cookies": info.get("cookie_count", 0)},
            )
            dest = settings.state_path(account.id)
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(info["state_path"], dest)
            except OSError:
                shutil.copyfile(info["state_path"], dest)
            await self.bridge.store.update(account.id, state_path=str(dest))
            job.update(status="done", account_id=account.id)
            log.info("account %s added (%s)", account.name, account.id)
            try:
                await self.bridge.refresh_models()
            except Exception:
                pass
        except Exception as exc:  # noqa: BLE001
            log.warning("login job failed: %s", exc)
            job.update(status="error", error=str(exc))

    def status(self, job_id: str) -> dict[str, Any] | None:
        return self.jobs.get(job_id)


# --------------------------------------------------------------------------
# bridge container
# --------------------------------------------------------------------------


class Bridge:
    def __init__(self, settings: Settings, transport=None) -> None:
        self.settings = settings
        settings.ensure_dirs()
        self.store = AccountStore(
            settings.accounts_file,
            quota_cooldown=settings.quota_cooldown,
            error_cooldown=settings.error_cooldown,
            max_consecutive_failures=settings.max_consecutive_failures,
            login_recheck=settings.login_recheck,
        )
        self.catalog = ModelCatalog(settings.models_cache_file, default_model=settings.default_model)
        self.browser: BrowserManager | None = None
        self.transport = transport
        self.engine: Engine | None = None
        self.login_jobs: LoginJobs | None = None

    async def start(self) -> None:
        needs_browser = self.transport is None and self.settings.backend != "mock"
        if needs_browser:
            self.browser = BrowserManager(self.settings)
            try:
                await self.browser.start()
            except Exception as exc:  # noqa: BLE001
                log.error("chromium failed to start: %s", exc)
                log.error("install it with: python -m playwright install chromium")
        if self.transport is None:
            self.transport = build_transport(
                self.settings.backend,
                browser=self.browser,
                store=self.store,
                settings=self.settings,
                catalog=self.catalog,
            )
        self.engine = Engine(self.settings, self.store, self.browser, self.catalog, self.transport)
        self.login_jobs = LoginJobs(self)
        if self.settings.backend == "mock" and len(self.store) == 0:
            mock_account = await self.store.add("mock")
            await self.store.update(mock_account.id, status="ok")
        if self.settings.backend == "mock":
            self.catalog.merge(self.transport._models if hasattr(self.transport, "_models") else [])
        elif self.store.any_usable():
            # never block startup on the network: models warm up in the background
            self._warm_task = asyncio.create_task(self._warm_models())

    async def _warm_models(self) -> None:
        try:
            await asyncio.wait_for(self.refresh_models(), timeout=120)
            log.info("model catalog warmed (%d models)", len(self.catalog.all()))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("background model discovery failed: %s", exc)

    async def stop(self) -> None:
        task = getattr(self, "_warm_task", None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self.engine is not None:
            await self.engine.aclose()

    async def refresh_models(self) -> list[dict[str, Any]]:
        everything = self.store.all()
        # a cooling-down account can still list models
        accounts = [a.id for a in ([a for a in everything if a.usable] or everything)][:3]
        if accounts:
            await self.catalog.refresh_from(self.transport, accounts)
        return self.catalog.public()

    def state(self) -> dict[str, Any]:
        accounts = self.store.all()
        default = self.catalog.default()
        return {
            "version": __version__,
            "backend": getattr(self.transport, "name", "?"),
            "accounts": {
                "summary": self.store.summary(),
                "items": [{**a.public(), "quota": a.meta.get("quota")} for a in accounts],
            },
            "models": {
                "items": self.catalog.public(),
                "live": self.catalog.is_live(),
                "default_id": default.id if default else "",
            },
            "stats": self.engine.stats.public() if self.engine else {},
            "recent": self.engine.recent if self.engine else [],
            "sessions": len(self.engine.sessions) if self.engine else 0,
        }


# --------------------------------------------------------------------------
# app factory
# --------------------------------------------------------------------------


def create_app(settings: Settings | None = None, *, transport=None, bridge: Bridge | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        b = bridge or Bridge(settings, transport)
        await b.start()
        app.state.bridge = b
        log.info("claudebridge %s ready on http://%s:%s (backend=%s)",
                 __version__, settings.host, settings.port, settings.backend)
        try:
            yield
        finally:
            await b.stop()

    app = FastAPI(title="claudebridge", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["anthropic-ratelimit-*", "retry-after", "request-id"],
    )

    # -- helpers ---------------------------------------------------------
    def get_bridge(request: Request) -> Bridge:
        return request.app.state.bridge

    def auth_error(request: Request | None = None) -> JSONResponse:
        if request is not None:
            headers = {
                k: (v[:8] + "..." if k.lower().endswith("key") or k.lower() == "authorization" else v)
                for k, v in request.headers.items()
                if k.lower() in ("x-api-key", "authorization", "anthropic-version", "user-agent")
            }
            log.warning("401 for %s %s headers=%s", request.method, request.url.path, headers)
        return JSONResponse(error_body("invalid x-api-key", "authentication_error"), status_code=401)

    def authorized(request: Request) -> bool:
        token = settings.auth_token
        if not token:
            return True
        # Claude Code sends both a bearer token and a placeholder x-api-key, so
        # either matching is enough
        candidates: list[str] = []
        header = request.headers.get("authorization") or ""
        if header.lower().startswith("bearer "):
            candidates.append(header[7:].strip())
        api_key = request.headers.get("x-api-key") or ""
        if api_key:
            candidates.append(api_key)
        return any(candidate == token for candidate in candidates)

    # -- meta ------------------------------------------------------------
    @app.get("/")
    async def root():
        return RedirectResponse("/admin")

    @app.api_route("/api/hello", methods=["GET", "HEAD"])
    async def hello():
        """Connectivity probe some Claude Code builds send before anything else."""
        return {"status": "ok", "version": __version__}

    @app.get("/health")
    async def health(request: Request):
        b = get_bridge(request)
        summary = b.store.summary()
        return {
            "status": "ok" if summary["usable"] or b.settings.backend == "mock" else "degraded",
            "version": __version__,
            "backend": getattr(b.transport, "name", "?"),
            "accounts": summary,
            "models": len(b.catalog.all()),
        }

    # -- models ----------------------------------------------------------
    @app.get("/usage")
    async def usage(request: Request):
        if not authorized(request):
            return auth_error(request)
        return {"accounts": get_bridge(request).store.usage()}

    @app.get("/v1/models")
    async def list_models(request: Request):
        if not authorized(request):
            return auth_error(request)
        b = get_bridge(request)
        default = b.catalog.default()
        data = []
        for model in b.catalog.all():
            data.append(
                {
                    "type": "model",
                    "id": model.id,
                    "display_name": model.display_name,
                    "created_at": "2025-01-01T00:00:00Z",
                    "description": model.description,
                }
            )
        return {
            "data": data,
            "has_more": False,
            "first_id": data[0]["id"] if data else None,
            "last_id": data[-1]["id"] if data else None,
            "default_model": default.display_name if default else None,
        }

    @app.get("/v1/models/{model_id:path}")
    async def get_model(model_id: str, request: Request):
        if not authorized(request):
            return auth_error(request)
        b = get_bridge(request)
        model = b.catalog.resolve(model_id)
        if model is None:
            return JSONResponse(error_body(f"model {model_id} not found", "not_found_error"), 404)
        return {
            "type": "model",
            "id": model.id,
            "display_name": model.display_name,
            "created_at": "2025-01-01T00:00:00Z",
            "description": model.description,
        }

    # -- count tokens ------------------------------------------------------
    @app.post("/v1/messages/count_tokens")
    async def count_tokens(request: Request):
        if not authorized(request):
            return auth_error(request)
        body = await request.json()
        b = get_bridge(request)
        prompt = build_prompt(
            messages=body.get("messages") or [],
            system=body.get("system"),
            tools=body.get("tools"),
            max_history_chars=b.settings.max_history_chars,
            max_tool_result_chars=b.settings.max_tool_result_chars,
            max_tool_description=b.settings.max_tool_description,
        )
        return {"input_tokens": estimate_tokens(prompt)}

    @app.get("/v1/models/{model_id}")
    async def get_model(request: Request, model_id: str):
        if not authorized(request):
            return auth_error(request)
        b = get_bridge(request)
        target = b.catalog.resolve(model_id)
        if target is None:
            return JSONResponse(error_body(f"unknown model: {model_id}", "not_found_error"), 404)
        return {"type": "model", **target.public()}

    # -- messages ----------------------------------------------------------
    @app.post("/v1/messages")
    async def messages(request: Request):
        if not authorized(request):
            return auth_error(request)
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(error_body("invalid JSON body"), 400)
        try:
            req = MessageRequest.model_validate(payload)
        except Exception as exc:
            return JSONResponse(error_body(f"invalid request: {exc}"), 400)
        if not req.messages:
            return JSONResponse(error_body("messages: field required and must not be empty"), 400)

        b = get_bridge(request)
        b.engine.prune_sessions()
        header_session = request.headers.get("x-session-id") or request.headers.get("x-claude-session-id")
        target = b.catalog.resolve(req.model)
        model_label = req.model or (target.display_name if target else "claude-web")

        kwargs = dict(
            messages=req.messages,
            system=req.system,
            tools=req.tools,
            model=req.model,
            metadata=req.metadata,
            header_session=header_session,
            max_tokens=req.max_tokens,
            stop_sequences=req.stop_sequences,
            tool_choice=req.tool_choice,
        )

        if req.stream:
            b.engine.stats.streamed += 1
            return StreamingResponse(
                _sse_body(b.engine, model_label, kwargs),
                media_type="text/event-stream",
                headers={
                    "cache-control": "no-cache",
                    "connection": "keep-alive",
                    "x-accel-buffering": "no",
                    "anthropic-version": "2023-06-01",
                },
            )

        stream = MessageStream(model_label)
        failed: str | None = None
        try:
            async for event in b.engine.complete(**kwargs):
                if event.kind == "meta":
                    stream.input_tokens = int(event.data.get("input_tokens") or 0)
                elif event.kind == "text":
                    stream.text(event.text)
                elif event.kind == "tool" and event.tool is not None:
                    stream.tool(event.tool)
                elif event.kind == "stop":
                    stream.finish(event.data.get("stop_reason"))
                elif event.kind == "error":
                    failed = str(event.data.get("message") or "bridge error")
        except Exception as exc:  # noqa: BLE001
            log.exception("non-stream request failed")
            return JSONResponse(error_body(str(exc)), 500)

        if failed is not None and not stream.blocks:
            quota = next(
                (a.meta.get("quota") for a in b.store.all() if isinstance(a.meta.get("quota"), dict)),
                None,
            )
            if isinstance(quota, dict) and quota.get("exhausted"):
                minutes = int(max(0.0, float(quota.get("reset_in") or 0)) // 60)
                headers = {"retry-after": str(max(60, minutes * 60))}
                return JSONResponse(
                    error_body(f"claude.ai quota exhausted - retry in {minutes}m", "rate_limit_error"),
                    429,
                    headers=headers,
                )
            error_type = "overloaded_error" if "cooling down" in failed or "login" in failed else "api_error"
            return JSONResponse(error_body(failed, error_type), 529)
        return JSONResponse(stream.message())

    # -- admin ------------------------------------------------------------
    @app.get("/admin", response_class=HTMLResponse)
    async def admin(request: Request):
        b = get_bridge(request)
        default = b.catalog.default()
        html = (
            ADMIN_HTML.replace("__PORT__", str(b.settings.port))
            .replace("__TOKEN__", b.settings.auth_token or "not-required")
            .replace("__MODEL__", default.id if default else "claude-sonnet-4-5")
        )
        return HTMLResponse(html)

    @app.get("/admin/api/state")
    async def admin_state(request: Request):
        return get_bridge(request).state()

    @app.post("/admin/api/accounts/login")
    async def admin_login(request: Request):
        b = get_bridge(request)
        body = await request.json() if await request.body() else {}
        name = str(body.get("name") or f"account-{int(time.time())}")
        if b.login_jobs is None:
            return JSONResponse({"error": "not ready"}, 503)
        job_id = b.login_jobs.start(name)
        return {"job_id": job_id, "status": "running"}

    @app.get("/admin/api/accounts/login/{job_id}")
    async def admin_login_status(job_id: str, request: Request):
        b = get_bridge(request)
        job = b.login_jobs.status(job_id) if b.login_jobs else None
        if job is None:
            return JSONResponse({"error": "unknown job"}, 404)
        return job

    @app.post("/admin/api/accounts/{account_id}/verify")
    async def admin_verify(account_id: str, request: Request):
        b = get_bridge(request)
        account = b.store.get(account_id)
        if account is None:
            return JSONResponse({"error": "unknown account"}, 404)
        if b.browser is None or b.settings.backend == "mock":
            await b.store.update(account_id, status="ok", reason="")
            return {"status": "ok", "message": "mock backend"}
        try:
            holder = await b.browser.page(account_id, account.state_path)
            await b.browser.open_chat(holder, fresh=False)
            res = await b.browser.fetch_json(holder.page, "/api/organizations")
            if res.get("status") == 200 and res.get("data"):
                org = res["data"][0] if isinstance(res["data"], list) else {}
                await b.store.update(
                    account_id, status="ok", reason="", reset_at=0.0,
                    meta={**account.meta, "org": org.get("uuid", account.meta.get("org", ""))},
                )
                return {"status": "ok", "message": "logged in"}
            await b.store.mark_needs_login(account_id, "no organizations returned")
            return {"status": "needs_login", "message": "claude.ai session expired"}
        except Exception as exc:  # noqa: BLE001
            await b.store.mark_needs_login(account_id, str(exc))
            return {"status": "needs_login", "message": str(exc)}

    @app.post("/admin/api/accounts/{account_id}/disabled")
    async def admin_disable(account_id: str, request: Request):
        b = get_bridge(request)
        body = await request.json()
        disabled = bool(body.get("disabled"))
        account = await b.store.update(account_id, disabled=disabled)
        if account is None:
            return JSONResponse({"error": "unknown account"}, 404)
        return {"ok": True, "disabled": disabled}

    @app.delete("/admin/api/accounts/{account_id}")
    async def admin_remove(account_id: str, request: Request):
        b = get_bridge(request)
        account = b.store.get(account_id)
        if account is None:
            return JSONResponse({"error": "unknown account"}, 404)
        if b.browser is not None:
            await b.browser.drop(account_id)
        state = Path(account.state_path) if account.state_path else None
        await b.store.remove(account_id)
        if state and state.exists():
            try:
                state.unlink()
            except OSError:
                pass
        return {"ok": True}

    @app.post("/admin/api/models/refresh")
    async def admin_refresh_models(request: Request):
        b = get_bridge(request)
        try:
            models = await asyncio.wait_for(b.refresh_models(), timeout=90)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": str(exc)}, 500)
        return {"models": models}

    @app.post("/admin/api/backend")
    async def admin_backend(request: Request):
        b = get_bridge(request)
        body = await request.json()
        name = str(body.get("backend") or "").lower()
        if name not in ("api", "dom", "mock"):
            return JSONResponse({"error": "backend must be api|dom|mock"}, 400)
        if b.engine is None:
            return JSONResponse({"error": "not ready"}, 503)
        try:
            await b.engine.transport.aclose()
        except Exception:
            pass
        b.settings.backend = name
        b.engine.transport = build_transport(
            name, browser=b.browser, store=b.store, settings=b.settings, catalog=b.catalog
        )
        return {"ok": True, "backend": name}

    return app


# --------------------------------------------------------------------------
# SSE plumbing
# --------------------------------------------------------------------------


async def _sse_body(engine: Engine, model_label: str, kwargs: dict[str, Any]) -> AsyncIterator[str]:
    stream = MessageStream(model_label)
    queue: asyncio.Queue = asyncio.Queue()
    done = object()

    async def pump() -> None:
        try:
            async for event in engine.complete(**kwargs):
                await queue.put(event)
        except Exception as exc:  # noqa: BLE001
            log.exception("stream failed")
            await queue.put({"kind": "__exception__", "message": str(exc)})
        finally:
            await queue.put(done)

    task = asyncio.create_task(pump())
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), PING_INTERVAL)
            except asyncio.TimeoutError:
                yield sse("ping", {"type": "ping"})
                continue
            if item is done:
                break
            if isinstance(item, dict) and item.get("kind") == "__exception__":
                for frame in stream.error(str(item.get("message"))):
                    yield frame
                return
            event = item
            if event.kind == "meta":
                stream.input_tokens = int(event.data.get("input_tokens") or 0)
                continue
            if event.kind == "text":
                for frame in stream.text(event.text):
                    yield frame
            elif event.kind == "tool" and event.tool is not None:
                for frame in stream.tool(event.tool):
                    yield frame
            elif event.kind == "stop":
                for frame in stream.finish(event.data.get("stop_reason")):
                    yield frame
            elif event.kind == "error":
                message = str(event.data.get("message") or "bridge error")
                detail = event.data.get("detail")
                quota = event.data.get("quota")
                error_type = "api_error"
                if isinstance(quota, dict) and quota.get("exhausted"):
                    minutes = int(max(0.0, float(quota.get("reset_in") or 0)) // 60)
                    message = f"claude.ai quota exhausted - retry in {minutes}m"
                    error_type = "rate_limit_error"
                elif "cooling down" in message:
                    error_type = "overloaded_error"
                if detail:
                    message = f"{message} :: {'; '.join(map(str, detail))[:400]}"
                for frame in stream.error(message, error_type):
                    yield frame
                return
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
