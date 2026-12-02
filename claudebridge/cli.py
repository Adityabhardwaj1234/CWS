"""Command line interface: serve, accounts, models, doctor, selftest."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path

from . import __version__
from .accounts import AccountStore
from .browser import BrowserManager
from .config import CLAUDE_AI_BASE, Settings
from .models import ModelCatalog
from .transport import MockTransport, build_transport
from .transport.base import TransportError
from .transcript import build_prompt, estimate_tokens
from .toolproto import ToolCall, format_tool_calls


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _cookies_from_file(path: Path) -> dict:
    text = path.read_text("utf-8", errors="replace").strip()
    if text.startswith("{") or text.startswith("["):
        data = json.loads(text)
        if isinstance(data, dict) and "cookies" in data:
            return data
        pairs: dict[str, str] = {}
        if isinstance(data, dict):
            for key, value in data.items():
                pairs[key] = str(value)
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("name"):
                    pairs[item["name"]] = str(item.get("value", ""))
        return {"cookies": _cookie_list(pairs), "origins": []}

    # Netscape cookies.txt
    pairs = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            pairs[parts[5]] = parts[6]
    return {"cookies": _cookie_list(pairs), "origins": []}


def _cookie_list(pairs: dict[str, str]) -> list[dict]:
    now = int(time.time())
    out = []
    for name, value in pairs.items():
        out.append(
            {
                "name": name,
                "value": value,
                "domain": ".claude.ai",
                "path": "/",
                "expires": now + 30 * 86400,
                "httpOnly": name in ("sessionKey", "cf_clearance"),
                "secure": True,
                "sameSite": "None",
            }
        )
    return out


def _install_state(settings: Settings, account_id: str, src: Path) -> Path:
    dest = settings.state_path(account_id)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dest)
    except OSError:
        shutil.copyfile(src, dest)
        try:
            src.unlink()
        except OSError:
            pass
    return dest


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------


async def cmd_serve(args, settings: Settings) -> int:
    import uvicorn

    from .server import create_app

    if args.port:
        settings.port = args.port
    if args.backend:
        settings.backend = args.backend
    if args.headless is not None:
        settings.headless = args.headless
    if args.token:
        settings.auth_token = args.token
    settings.validate()
    if args.token:
        # remember it so `install` can pick it up without a flag
        try:
            _token_file().parent.mkdir(parents=True, exist_ok=True)
            _token_file().write_text(settings.auth_token, "utf-8")
        except Exception:
            pass

    if not _port_free(settings.host, settings.port):
        print(f"  port {settings.port} is already in use.")
        print("  if it is an old bridge, stop it with: taskkill /F /PID <pid>")
        print(f"  or start on another port: python -m claudebridge serve --port {settings.port + 1}")
        return 1

    app = create_app(settings)
    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=settings.log_requests,
        timeout_keep_alive=75,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    print(f"\n  claudebridge {__version__}  ->  http://{settings.host}:{settings.port}")
    print(f"  admin:  http://{settings.host}:{settings.port}/admin")
    print(f"  claude code env (python -m claudebridge install writes these):")
    print(f"    ANTHROPIC_BASE_URL=http://{settings.host}:{settings.port}")
    print(f"    ANTHROPIC_AUTH_TOKEN={settings.auth_token or 'not-required'}\n")
    await server.serve()
    return 0


async def cmd_accounts_add(args, settings: Settings) -> int:
    settings.ensure_dirs()
    store = AccountStore(settings.accounts_file, quota_cooldown=settings.quota_cooldown)
    browser = BrowserManager(settings)
    name = args.name or f"account-{len(store) + 1}"
    try:
        info = await browser.interactive_login(name, timeout=args.timeout)
    except Exception as exc:  # noqa: BLE001
        print(f"login failed: {exc}")
        return 1
    finally:
        await browser.stop()

    account = await store.add(
        name,
        email=info.get("email", ""),
        plan=info.get("plan", ""),
        meta={"org": info.get("org", ""), "cookies": info.get("cookie_count", 0)},
    )
    dest = _install_state(settings, account.id, Path(info["state_path"]))
    await store.update(account.id, state_path=str(dest))
    print(f"added {account.name} ({account.id}) -> {dest}")
    if account.email:
        print(f"  email: {account.email}")
    return 0


async def cmd_accounts_import(args, settings: Settings) -> int:
    settings.ensure_dirs()
    store = AccountStore(settings.accounts_file, quota_cooldown=settings.quota_cooldown)
    src = Path(args.file)
    if not src.exists():
        print(f"no such file: {src}")
        return 1
    state = _cookies_from_file(src)
    session = [c for c in state["cookies"] if c["name"] == "sessionKey"]
    if not session:
        print("warning: no sessionKey cookie found - the account may not work")
    staging = settings.accounts_dir / "pending"
    staging.mkdir(parents=True, exist_ok=True)
    tmp = staging / f"import-{int(time.time())}.json"
    tmp.write_text(json.dumps(state, indent=1), "utf-8")
    account = await store.add(args.name or src.stem, meta={"imported": True})
    dest = _install_state(settings, account.id, tmp)
    await store.update(account.id, state_path=str(dest))
    print(f"imported {account.name} ({account.id}) -> {dest}")
    print("run `python -m claudebridge accounts verify` to check it")
    return 0


async def cmd_accounts_list(args, settings: Settings) -> int:
    store = AccountStore(settings.accounts_file, quota_cooldown=settings.quota_cooldown)
    accounts = store.all()
    if not accounts:
        print("no accounts. add one with: python -m claudebridge accounts add")
        return 0
    print(f"{'id':<16} {'name':<18} {'status':<12} {'req':>5} {'cool':>7}  note")
    for acct in accounts:
        cool = f"{int(acct.cooldown_left()/60)}m" if acct.cooldown_left() else "-"
        print(
            f"{acct.id:<16} {acct.name[:18]:<18} {acct.status:<12} {acct.requests:>5} {cool:>7}  "
            f"{acct.reason[:40]}"
        )
    return 0


async def cmd_usage(args, settings: Settings) -> int:
    from .quota import QuotaSnapshot

    store = AccountStore(settings.accounts_file, quota_cooldown=settings.quota_cooldown)
    accounts = store.all()
    if not accounts:
        print("no accounts. add one with: python -m claudebridge accounts add")
        return 0
    for acct in accounts:
        quota = acct.meta.get("quota") if isinstance(acct.meta, dict) else None
        line = f"{acct.name:<18} {acct.status:<12}"
        if quota:
            snap = QuotaSnapshot.from_dict(quota)
            line += f" {snap.describe()}"
            for window in snap.windows.values():
                line += f"\n  {window.label:<8} {window.utilization * 100:5.1f}% used"
        else:
            line += " no quota data yet"
        print(line)
    print("\nfree plans allow ~30 messages per 5 hours; add more accounts to spread load")
    return 0


async def cmd_accounts_remove(args, settings: Settings) -> int:
    store = AccountStore(settings.accounts_file, quota_cooldown=settings.quota_cooldown)
    account = store.by_name(args.name)
    if account is None:
        print(f"no account named {args.name}")
        return 1
    await store.remove(account.id)
    if account.state_path and Path(account.state_path).exists():
        Path(account.state_path).unlink()
    print(f"removed {account.name}")
    return 0


async def cmd_accounts_verify(args, settings: Settings) -> int:
    store = AccountStore(settings.accounts_file, quota_cooldown=settings.quota_cooldown)
    accounts = store.all()
    if not accounts:
        print("no accounts to verify")
        return 1
    browser = BrowserManager(settings)
    failures = 0
    try:
        await browser.start()
        for account in accounts:
            if not account.state_path or not Path(account.state_path).exists():
                print(f"{account.name}: missing state file")
                failures += 1
                continue
            try:
                holder = await browser.page(account.id, account.state_path)
                await browser.open_chat(holder, fresh=False)
                res = await browser.fetch_json(holder.page, "/api/organizations")
                if res.get("status") == 200 and res.get("data"):
                    org = res["data"][0] if isinstance(res["data"], list) else {}
                    org_uuid = org.get("uuid", "") if isinstance(org, dict) else ""
                    await store.update(
                        account.id, status="ok", reason="", reset_at=0.0,
                        meta={**account.meta, "org": org_uuid},
                    )
                    caps = org.get("capabilities") if isinstance(org, dict) else None
                    print(f"{account.name}: OK  org={org_uuid[:8]}...  caps={caps}")
                else:
                    await store.mark_needs_login(account.id, f"status {res.get('status')}")
                    print(f"{account.name}: NEEDS LOGIN ({res.get('status')})")
                    failures += 1
            except Exception as exc:  # noqa: BLE001
                await store.mark_needs_login(account.id, str(exc))
                print(f"{account.name}: ERROR {exc}")
                failures += 1
            finally:
                await browser.drop(account.id)
    finally:
        await browser.stop()
    return 0 if failures == 0 else 1


async def cmd_models(args, settings: Settings) -> int:
    catalog = ModelCatalog(settings.models_cache_file, default_model=settings.default_model)
    store = AccountStore(settings.accounts_file, quota_cooldown=settings.quota_cooldown)
    if args.refresh:
        # a cooling-down account can still list models
        everything = store.all()
        accounts = ([a for a in everything if a.usable] or everything)[:3]
        if accounts:
            browser = BrowserManager(settings)
            try:
                await browser.start()
                transport = build_transport(
                    "api" if settings.backend in ("auto", "mock") else settings.backend,
                    browser=browser, store=store, settings=settings, catalog=catalog,
                )
                await catalog.refresh_from(transport, [a.id for a in accounts])
            finally:
                await browser.stop()
    default = catalog.default()
    print(f"default: {default.display_name if default else '(none)'}  live={catalog.is_live()}")
    for model in catalog.all():
        mark = "*" if default and model.id == default.id else " "
        print(f" {mark} {model.id:<34} {model.display_name:<22} {model.source}")
    return 0


async def cmd_doctor(args, settings: Settings) -> int:
    problems = 0
    print(f"claudebridge {__version__}")
    print(f"python      {sys.version.split()[0]}")
    print(f"data dir    {settings.data_dir.resolve()}")
    print(f"backend     {settings.backend}   headless={settings.headless} (--headless=new)")
    print(f"user agent  {settings.user_agent or 'auto (matches the bundled chromium)'}")

    try:
        from playwright.async_api import async_playwright  # noqa: F401

        print("playwright  ok")
    except Exception as exc:  # noqa: BLE001
        print(f"playwright  MISSING ({exc})")
        problems += 1

    store = AccountStore(settings.accounts_file, quota_cooldown=settings.quota_cooldown)
    summary = store.summary()
    print(f"accounts    {summary['total']} total / {summary['usable']} ready")
    for account in store.all():
        quota = account.meta.get("quota") if isinstance(account.meta, dict) else None
        if quota and quota.get("exhausted"):
            wait = int(max(0.0, float(quota.get("reset_in") or 0)) // 60)
            print(f"            {account.name}: {quota.get('window')} limit, resets in {wait}m")
    if summary["total"] == 0:
        print("            -> add one: python -m claudebridge accounts add")
        problems += 1

    if not args.no_browser:
        browser = BrowserManager(settings)
        try:
            await browser.start()
            accounts = store.all()
            if accounts:
                holder = await browser.page(accounts[0].id, accounts[0].state_path or "")
                page = holder.page
            else:
                page = await browser._browser.new_page()  # type: ignore[union-attr]
            cleared = await browser.navigate(page, f"{CLAUDE_AI_BASE}/new")
            title = await page.title()
            url = page.url
            print(f"chromium    ok  ({url})")
            if "/login" in url:
                print("            claude.ai reachable, browser not logged in (expected)")
            warm = await browser.warm_api(page, timeout=10.0)
            res = await browser.fetch_json(page, "/api/organizations")
            print(f"/api/organizations  status={res.get('status')}  title={title[:40]!r}  warmed={warm}")
            if res.get("status") == 403:
                if not cleared:
                    print("            Cloudflare interstitial - retry, or run --headed once")
                else:
                    print("            Cloudflare challenge - try: python -m claudebridge selftest \"hi\"")
            elif res.get("status") == 200:
                print("            browser + API reachable, cookies valid")
        except Exception as exc:  # noqa: BLE001
            print(f"chromium    FAILED: {exc}")
            problems += 1
        finally:
            await browser.stop()

    if store.all():
        failures = await cmd_accounts_verify(args, settings)
        problems += failures

    for account in store.all():
        if account.state_path and not Path(account.state_path).exists():
            print(f"missing state for {account.name}: {account.state_path}")
            problems += 1

    print(f"\n{'OK' if problems == 0 else str(problems) + ' problem(s)'}")
    return 0 if problems == 0 else 1


async def cmd_selftest(args, settings: Settings) -> int:
    settings.ensure_dirs()
    if args.mock:
        settings.backend = "mock"
        transport = MockTransport()
    else:
        transport = None

    from .server import Bridge

    # Bridge owns the browser (single chromium instance)
    bridge = Bridge(settings, transport)
    await bridge.start()
    try:
        tool_schema = [
            {
                "name": "Read",
                "description": "Read a file",
                "input_schema": {
                    "type": "object",
                    "properties": {"file_path": {"type": "string"}},
                    "required": ["file_path"],
                },
            }
        ]
        messages = [{"role": "user", "content": args.prompt}]
        print(f"backend={settings.backend} prompt={args.prompt!r}\n---")
        started = time.time()
        async for event in bridge.engine.complete(messages=messages, tools=tool_schema):
            if event.kind == "text":
                print(event.text, end="", flush=True)
            elif event.kind == "tool":
                print(f"\n[tool] {event.tool.name} {event.tool.input}", flush=True)
            elif event.kind == "error":
                print(f"\n[error] {event.data}", flush=True)
                return 1
        print(f"\n---\n{time.time() - started:.1f}s")
        return 0
    finally:
        await bridge.stop()


def _port_free(host: str, port: int) -> bool:
    import socket

    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1" if host in ("0.0.0.0", "") else host, port))
            return True
        except OSError:
            return False


def _token_file() -> Path:
    return Path(Settings.from_env().data_dir) / "token.txt"


def _saved_token() -> str:
    try:
        return _token_file().read_text("utf-8").strip()
    except Exception:
        return ""


def _claude_settings_path() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(override) if override else Path.home() / ".claude"
    return base / "settings.json"


def _model_choice(settings: Settings, family: str) -> str:
    catalog = ModelCatalog(settings.models_cache_file, default_model=settings.default_model)
    model = catalog.resolve(family)
    if model is None:
        return ""
    if model.available is False:
        better = next((m for m in catalog.all() if m.family == family and m.available), None)
        if better:
            return better.id
    return model.id


async def cmd_install(args, settings: Settings) -> int:
    """Point Claude Code at this bridge by default (user-level settings.json)."""
    path = _claude_settings_path()
    if args.remove:
        if not path.exists():
            print(f"nothing to remove ({path} does not exist)")
            return 0
        data = json.loads(path.read_text("utf-8"))
        env = data.get("env") or {}
        for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL",
                    "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"):
            env.pop(key, None)
        if env:
            data["env"] = env
        else:
            data.pop("env", None)
        path.write_text(json.dumps(data, indent=2), "utf-8")
        print(f"removed claudebridge env from {path}")
        return 0

    base_url = args.base_url or f"http://{settings.host}:{settings.port}"
    model = args.model or _model_choice(settings, "sonnet") or "claude-sonnet-4-5-20250929"
    small = args.small_model or _model_choice(settings, "haiku") or "claude-haiku-4-5-20251001"
    token = args.token or settings.auth_token or _saved_token() or "claudebridge"

    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {}
    if path.exists():
        try:
            data = json.loads(path.read_text("utf-8"))
        except Exception:
            backup = path.with_suffix(".json.bak")
            path.replace(backup)
            print(f"existing settings.json was invalid - backed up to {backup}")
            data = {}
    env = data.setdefault("env", {})
    env.update(
        {
            "ANTHROPIC_BASE_URL": base_url,
            "ANTHROPIC_AUTH_TOKEN": token,
            "ANTHROPIC_MODEL": model,
            "ANTHROPIC_SMALL_FAST_MODEL": small,
        }
    )
    path.write_text(json.dumps(data, indent=2), "utf-8")
    print(f"claude code -> {base_url}")
    print(f"  settings: {path}")
    print(f"  model:    {model}")
    print(f"  fast:     {small}")
    print("start the bridge with: python -m claudebridge serve")
    return 0


async def cmd_protocol(args, settings: Settings) -> int:
    """Offline check that the tool protocol round-trips."""
    prompt = build_prompt(
        messages=[{"role": "user", "content": "read a.txt"}],
        system="be brief",
        tools=[{"name": "Read", "description": "read", "input_schema": {"type": "object"}}],
    )
    print(f"prompt chars={len(prompt)} tokens~{estimate_tokens(prompt)}")
    payload = format_tool_calls([ToolCall("Read", {"file_path": "a.txt"})])
    print(f"protocol round-trip: {payload[:120]}")
    return 0


# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="claudebridge", description="claude.ai -> Anthropic API bridge")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="run the API server")
    serve.add_argument("--port", type=int)
    serve.add_argument("--backend", choices=["auto", "api", "dom", "mock"])
    serve.add_argument("--headless", dest="headless", action="store_true", default=None)
    serve.add_argument("--headed", dest="headless", action="store_false")
    serve.add_argument("--token")
    serve.set_defaults(func=cmd_serve)

    accounts = sub.add_parser("accounts", help="manage claude.ai logins")
    accounts_sub = accounts.add_subparsers(dest="accounts_command")
    add = accounts_sub.add_parser("add", help="open a browser and log in")
    add.add_argument("--name")
    add.add_argument("--timeout", type=float, default=300.0)
    add.set_defaults(func=cmd_accounts_add)

    imp = accounts_sub.add_parser("import", help="import cookies (json or netscape txt)")
    imp.add_argument("file")
    imp.add_argument("--name")
    imp.set_defaults(func=cmd_accounts_import)

    listing = accounts_sub.add_parser("list", help="list accounts")
    listing.set_defaults(func=cmd_accounts_list)

    verify = accounts_sub.add_parser("verify", help="check every account still works")
    verify.set_defaults(func=cmd_accounts_verify)

    remove = accounts_sub.add_parser("remove", help="remove an account")
    remove.add_argument("name")
    remove.set_defaults(func=cmd_accounts_remove)

    usage_cmd = sub.add_parser("usage", help="show free-plan quota for every account")
    usage_cmd.set_defaults(func=cmd_usage)

    models = sub.add_parser("models", help="show the model catalog")
    models.add_argument("--refresh", action="store_true")
    models.set_defaults(func=cmd_models)

    doctor = sub.add_parser("doctor", help="environment + account diagnostics")
    doctor.add_argument("--no-browser", action="store_true")
    doctor.set_defaults(func=cmd_doctor)

    selftest = sub.add_parser("selftest", help="send one prompt through the bridge")
    selftest.add_argument("prompt", nargs="?", default="Say hello in exactly three words.")
    selftest.add_argument("--mock", action="store_true", help="use the offline mock backend")
    selftest.set_defaults(func=cmd_selftest)

    install = sub.add_parser("install", help="point Claude Code at the bridge (settings.json)")
    install.add_argument("--base-url")
    install.add_argument("--token", help="API token the server runs with")
    install.add_argument("--model")
    install.add_argument("--small-model")
    install.add_argument("--remove", action="store_true")
    install.set_defaults(func=cmd_install)

    protocol = sub.add_parser("protocol", help="print the rendered tool protocol prompt")
    protocol.set_defaults(func=cmd_protocol)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    _setup_logging(settings.log_level)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    return asyncio.run(args.func(args, settings))


if __name__ == "__main__":
    raise SystemExit(main())