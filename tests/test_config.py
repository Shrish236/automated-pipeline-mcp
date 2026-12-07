import pytest

from conftest import MCP_SECRET, env
from sitestack_pipeline.config import ConfigError, load_settings


def base(**overrides: str) -> dict[str, str]:
    values = env("/tmp/unused.sqlite3", dry_run=True)
    values.update(overrides)
    return values


def test_dry_run_is_the_default() -> None:
    values = base()
    del values["DRY_RUN"]
    assert load_settings(values).dry_run is True


def test_dry_run_needs_no_routine_secrets() -> None:
    values = {k: v for k, v in base().items() if not k.startswith("ROUTINE_")}
    assert load_settings(values).routines == {}


@pytest.mark.parametrize("missing", ["ROUTINE_IMPLEMENT_URL", "ROUTINE_MERGE_CHECK_TOKEN"])
def test_a_live_run_needs_every_routine(missing: str) -> None:
    values = base(DRY_RUN="false")
    del values[missing]
    with pytest.raises(ConfigError, match=missing):
        load_settings(values)


@pytest.mark.parametrize("name", ["JIRA_EMAIL", "JIRA_API_TOKEN", "MCP_AUTH_SECRET"])
def test_required_settings(name: str) -> None:
    values = base()
    del values[name]
    with pytest.raises(ConfigError, match=name):
        load_settings(values)


def test_short_mcp_secret_is_refused() -> None:
    with pytest.raises(ConfigError, match="at least 32"):
        load_settings(base(MCP_AUTH_SECRET="short"))


@pytest.mark.parametrize("url", ["http://routines.test/fire", "ftp://x/fire", "routines.test/fire"])
def test_routine_urls_must_be_https(url: str) -> None:
    with pytest.raises(ConfigError, match="https"):
        load_settings(base(DRY_RUN="false", ROUTINE_IMPLEMENT_URL=url))


def test_poll_interval_has_a_floor() -> None:
    with pytest.raises(ConfigError, match="at least 10"):
        load_settings(base(POLL_INTERVAL_SECONDS="5"))


def test_secrets_never_appear_in_repr() -> None:
    text = repr(load_settings(base(DRY_RUN="false")))
    assert MCP_SECRET not in text
    assert "routine-token" not in text
    assert "jira-token" not in text
