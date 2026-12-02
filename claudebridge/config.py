"""Runtime configuration for claudebridge.

Everything can be overridden with ``CLAUDEBRIDGE_*`` environment variables so the
server can be launched from a .bat file / shell script without editing code.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# "" means "use the browser's own user agent" - critical: a UA that disagrees
# with the real Chromium version (and its client hints) is a Cloudflare bot signal
DEFAULT_UA = ""

VALID_BACKENDS = ("auto", "mock", "api", "dom")
VALID_SESSION_MODES = ("hybrid", "sticky", "stateless")


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on", "y")


def _int(value: str | None, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _token_from_file(data_dir: Path) -> str:
    """`data/token.txt` is the shared source of truth for the API token."""
    try:
        return (Path(data_dir) / "token.txt").read_text("utf-8").strip()
    except Exception:
        return ""


def _float(value: str | None, default: float) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


@dataclass(slots=True)
class Settings:
    # --- server ---------------------------------------------------------
    host: str = "127.0.0.1"
    port: int = 8787
    auth_token: str = ""  # optional bearer/x-api-key required from clients
    log_level: str = "INFO"
    log_requests: bool = True

    # --- storage --------------------------------------------------------
    data_dir: Path = field(default_factory=lambda: Path("data"))

    # --- backend --------------------------------------------------------
    backend: str = "auto"  # auto | api | dom | mock
    headless: bool = True  # modern headless Chrome: no window, real fingerprints
    offscreen: bool = True  # keep the (non-headless) window off-screen so nobody sees it
    browser_channel: str = ""  # "" -> bundled chromium, "msedge"/"chrome" -> system
    user_agent: str = DEFAULT_UA
    locale: str = "en-US"
    viewport_w: int = 1280
    viewport_h: int = 900
    block_assets: bool = False  # skip images/media/fonts (lighter, but can raise bot score)
    page_load_timeout: float = 60.0

    # --- conversation handling -------------------------------------------
    session_mode: str = "hybrid"  # hybrid | sticky | stateless
    max_history_chars: int = 180_000
    max_tool_description: int = 900
    max_tool_result_chars: int = 12_000
    session_ttl: float = 3600.0

    # --- timeouts / retries ----------------------------------------------
    request_timeout: float = 300.0
    first_token_timeout: float = 120.0
    max_attempts: int = 3
    max_tool_calls_per_turn: int = 16

    # --- accounts ---------------------------------------------------------
    quota_cooldown: float = 5 * 3600
    wait_quota: float = 240.0  # wait out a quota reset this close instead of returning 429
    error_cooldown: float = 45.0
    login_recheck: float = 180.0  # retry a "needs_login" account after this long
    max_consecutive_failures: int = 3
    idle_account_ttl: float = 1800.0

    # --- models -----------------------------------------------------------
    default_model: str = ""  # "" -> best available from the web UI
    models_cache_ttl: float = 900.0

    @property
    def accounts_file(self) -> Path:
        return self.data_dir / "accounts.json"

    @property
    def accounts_dir(self) -> Path:
        return self.data_dir / "accounts"

    @property
    def models_cache_file(self) -> Path:
        return self.data_dir / "models.json"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    def state_path(self, account_id: str) -> Path:
        return self.accounts_dir / account_id / "state.json"

    def token(self) -> str:
        """Required client token: env/session value, else ``data/token.txt``."""
        return self.auth_token or _token_from_file(self.data_dir)

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.accounts_dir, self.log_dir):
            path.mkdir(parents=True, exist_ok=True)

    def validate(self) -> None:
        if self.backend not in VALID_BACKENDS:
            raise ValueError(f"backend must be one of {VALID_BACKENDS}, got {self.backend!r}")
        if self.session_mode not in VALID_SESSION_MODES:
            raise ValueError(
                f"session_mode must be one of {VALID_SESSION_MODES}, got {self.session_mode!r}"
            )
        if not (1 <= self.port <= 65535):
            raise ValueError(f"invalid port: {self.port}")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        s = cls()
        g = env.get

        s.host = g("CLAUDEBRIDGE_HOST") or s.host
        s.port = _int(g("CLAUDEBRIDGE_PORT"), s.port)
        s.auth_token = g("CLAUDEBRIDGE_AUTH_TOKEN") or s.auth_token
        s.log_level = (g("CLAUDEBRIDGE_LOG_LEVEL") or s.log_level).upper()
        s.log_requests = _bool(g("CLAUDEBRIDGE_LOG_REQUESTS"), s.log_requests)

        if g("CLAUDEBRIDGE_DATA_DIR"):
            s.data_dir = Path(g("CLAUDEBRIDGE_DATA_DIR")).expanduser()

        s.backend = (g("CLAUDEBRIDGE_BACKEND") or s.backend).lower()
        s.headless = _bool(g("CLAUDEBRIDGE_HEADLESS"), s.headless)
        s.offscreen = _bool(g("CLAUDEBRIDGE_OFFSCREEN"), s.offscreen)
        s.browser_channel = g("CLAUDEBRIDGE_BROWSER_CHANNEL") or s.browser_channel
        s.user_agent = g("CLAUDEBRIDGE_USER_AGENT") or s.user_agent
        s.locale = g("CLAUDEBRIDGE_LOCALE") or s.locale
        s.viewport_w = _int(g("CLAUDEBRIDGE_VIEWPORT_W"), s.viewport_w)
        s.viewport_h = _int(g("CLAUDEBRIDGE_VIEWPORT_H"), s.viewport_h)
        s.block_assets = _bool(g("CLAUDEBRIDGE_BLOCK_ASSETS"), s.block_assets)
        s.page_load_timeout = _float(g("CLAUDEBRIDGE_PAGE_TIMEOUT"), s.page_load_timeout)

        s.session_mode = (g("CLAUDEBRIDGE_SESSION_MODE") or s.session_mode).lower()
        s.max_history_chars = _int(g("CLAUDEBRIDGE_MAX_HISTORY_CHARS"), s.max_history_chars)
        s.max_tool_result_chars = _int(g("CLAUDEBRIDGE_MAX_TOOL_RESULT_CHARS"), s.max_tool_result_chars)
        s.session_ttl = _float(g("CLAUDEBRIDGE_SESSION_TTL"), s.session_ttl)

        s.request_timeout = _float(g("CLAUDEBRIDGE_REQUEST_TIMEOUT"), s.request_timeout)
        s.first_token_timeout = _float(g("CLAUDEBRIDGE_FIRST_TOKEN_TIMEOUT"), s.first_token_timeout)
        s.max_attempts = _int(g("CLAUDEBRIDGE_MAX_ATTEMPTS"), s.max_attempts)

        s.quota_cooldown = _float(g("CLAUDEBRIDGE_QUOTA_COOLDOWN"), s.quota_cooldown)
        s.wait_quota = _float(g("CLAUDEBRIDGE_WAIT_QUOTA"), s.wait_quota)
        s.error_cooldown = _float(g("CLAUDEBRIDGE_ERROR_COOLDOWN"), s.error_cooldown)
        s.login_recheck = _float(g("CLAUDEBRIDGE_LOGIN_RECHECK"), s.login_recheck)
        s.idle_account_ttl = _float(g("CLAUDEBRIDGE_IDLE_ACCOUNT_TTL"), s.idle_account_ttl)

        s.default_model = g("CLAUDEBRIDGE_DEFAULT_MODEL") or s.default_model
        s.validate()
        return s


CLAUDE_AI_BASE = "https://claude.ai"
