"""Settings, read once from environment variables. Secrets never appear in repr or logs."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .domain import Stage

DEFAULT_SKIP_LABELS = ("manual", "needs-user", "spike")
DEFAULT_SKIP_TYPES = ("epic", "analysis & design")
MIN_AUTH_SECRET_LENGTH = 32


class ConfigError(ValueError):
    """A required setting is missing or malformed. The message names the variable only."""


@dataclass(frozen=True)
class Routine:
    url: str = field(repr=False)
    token: str = field(repr=False)


@dataclass(frozen=True)
class Settings:
    jira_base_url: str
    jira_email: str = field(repr=False)
    jira_api_token: str = field(repr=False)
    mcp_auth_secret: str = field(repr=False)
    routines: Mapping[Stage, Routine] = field(repr=False)
    dry_run: bool = True
    db_path: str = "data/pipeline.sqlite3"
    poll_interval_seconds: int = 300
    max_fires_per_poll: int = 3
    max_retries: int = 2
    skip_labels: frozenset[str] = frozenset(DEFAULT_SKIP_LABELS)
    skip_types: frozenset[str] = frozenset(DEFAULT_SKIP_TYPES)
    http_timeout_seconds: float = 20.0

    @property
    def max_attempts(self) -> int:
        return 1 + self.max_retries

    @property
    def secrets(self) -> tuple[str, ...]:
        """Every value the log filter must mask."""
        values = [self.jira_email, self.jira_api_token, self.mcp_auth_secret]
        for routine in self.routines.values():
            values += [routine.url, routine.token]
        return tuple(v for v in values if v)


def _parse_bool(name: str, raw: str) -> bool:
    value = raw.strip().casefold()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false")


def _parse_int(name: str, raw: str, minimum: int) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer") from None
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}")
    return value


def _csv(raw: str) -> frozenset[str]:
    return frozenset(part.strip().casefold() for part in raw.split(",") if part.strip())


def _require_https(name: str, url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        raise ConfigError(f"{name} must be an https URL")


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Build settings from the environment. DRY_RUN defaults to true."""
    source = os.environ if env is None else env

    def get(name: str) -> str:
        return source.get(name, "").strip()

    def need(name: str) -> str:
        value = get(name)
        if not value:
            raise ConfigError(f"{name} is required")
        return value

    dry_run = _parse_bool("DRY_RUN", get("DRY_RUN") or "true")

    routines: dict[Stage, Routine] = {}
    for stage in Stage:
        url_name = f"ROUTINE_{stage.name}_URL"
        token_name = f"ROUTINE_{stage.name}_TOKEN"
        url, token = get(url_name), get(token_name)
        if dry_run and not (url and token):
            continue  # a dry run never calls a routine, so it needs no routine secrets
        if not url:
            raise ConfigError(f"{url_name} is required when DRY_RUN is false")
        if not token:
            raise ConfigError(f"{token_name} is required when DRY_RUN is false")
        _require_https(url_name, url)
        routines[stage] = Routine(url=url, token=token)

    base_url = get("JIRA_BASE_URL") or "https://sitestackdev.atlassian.net"
    _require_https("JIRA_BASE_URL", base_url)

    mcp_secret = need("MCP_AUTH_SECRET")
    if len(mcp_secret) < MIN_AUTH_SECRET_LENGTH:
        raise ConfigError(f"MCP_AUTH_SECRET must be at least {MIN_AUTH_SECRET_LENGTH} characters")

    return Settings(
        jira_base_url=base_url.rstrip("/"),
        jira_email=need("JIRA_EMAIL"),
        jira_api_token=need("JIRA_API_TOKEN"),
        mcp_auth_secret=mcp_secret,
        routines=routines,
        dry_run=dry_run,
        db_path=get("PIPELINE_DB_PATH") or "data/pipeline.sqlite3",
        poll_interval_seconds=_parse_int(
            "POLL_INTERVAL_SECONDS", get("POLL_INTERVAL_SECONDS") or "300", 10
        ),
        skip_labels=_csv(get("SKIP_LABELS")) or frozenset(DEFAULT_SKIP_LABELS),
        skip_types=_csv(get("SKIP_TYPES")) or frozenset(DEFAULT_SKIP_TYPES),
    )
