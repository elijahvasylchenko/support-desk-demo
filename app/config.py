"""Settings from environment variables, with a minimal .env loader (no extra dependency)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Load KEY=VALUE lines into os.environ without overriding variables that are already set."""
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if value and key not in os.environ:
            os.environ[key] = value


_load_dotenv(ROOT / ".env")


def _env(key: str, default: str):
    return field(default_factory=lambda: os.environ.get(key, default))


@dataclass(frozen=True)
class Settings:
    """Read from the environment when instantiated (not at import), so tests can override it."""

    database_url: str = _env("DATABASE_URL", "postgresql://desk:desk@localhost:5433/desk")
    admin_password: str = _env("ADMIN_PASSWORD", "change-me")
    ticket_budget_usd: float = field(default_factory=lambda: float(os.environ.get("TICKET_BUDGET_USD", "0.50")))
    ticket_token_budget: int = field(default_factory=lambda: int(os.environ.get("TICKET_TOKEN_BUDGET", "200000")))
    daily_token_budget: int = field(default_factory=lambda: int(os.environ.get("DAILY_TOKEN_BUDGET", "20000000")))
    agents_dir: Path = ROOT / "agents"
    rules_path: Path = ROOT / "approval_rules.yaml"
    data_dir: Path = ROOT / "data"
    # Fixed business clock so the 14/30-day policy windows in the seed data stay valid forever.
    store_clock: datetime = field(default_factory=lambda: datetime.fromisoformat(
        os.environ.get("STORE_CLOCK", "2026-11-20T12:00:00+00:00")))


settings = Settings()


def claude_auth_env() -> dict[str, str]:
    """Environment passed to the Claude Code CLI. The API key wins; the subscription token is a fallback."""
    if key := os.environ.get("ANTHROPIC_API_KEY"):
        return {"ANTHROPIC_API_KEY": key}
    if token := os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return {"CLAUDE_CODE_OAUTH_TOKEN": token}
    return {}
