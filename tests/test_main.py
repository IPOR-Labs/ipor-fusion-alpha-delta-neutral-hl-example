"""The alpha bot's startup refusals: logged as one event and exit status 1,
never a traceback, and never after connecting to a node it refuses."""

from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs
from structlog.typing import EventDict

from delta_neutral_alpha import config, main
from delta_neutral_alpha.config import ConfigError
from delta_neutral_alpha.core_venue import CoreVenueError
from tests.test_config import MAINNET_NODE, env


def never(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("refused before this point")


@pytest.fixture(autouse=True)
def startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """`main` up to its first network call, with no `.env` and no logging
    setup of its own."""
    monkeypatch.setattr(main, "load_dotenv", lambda **_kwargs: None)
    monkeypatch.setattr(main, "configure_logging", lambda: None)
    for name, value in env().items():
        monkeypatch.setenv(name, value)


def run_main() -> EventDict:
    with capture_logs() as logs, pytest.raises(SystemExit) as exited:
        main.main()
    assert exited.value.code == 1
    [entry] = logs
    return entry


def test_a_fork_is_refused_before_connecting(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PROVIDER_URL", "http://127.0.0.1:8545")
    monkeypatch.setattr(config, "node_identity", never)
    monkeypatch.setattr(main, "Web3Context", SimpleNamespace(from_url=never))
    entry = run_main()
    assert entry["event"] == "configuration error"
    assert "local node" in entry["error"]


def test_an_unreadable_core_is_a_venue_error(monkeypatch: pytest.MonkeyPatch):
    def unreadable(*_args: Any) -> Any:
        raise CoreVenueError("Hyper Core read failed (Info(meta))")

    monkeypatch.setattr(config, "node_identity", lambda _url: MAINNET_NODE)
    monkeypatch.setattr(main, "Web3Context", SimpleNamespace(from_url=lambda **_: 0))
    monkeypatch.setattr(main, "core_venue_from_config", unreadable)
    entry = run_main()
    assert entry["event"] == "venue error"
    assert "Info(meta)" in entry["error"]


def test_a_node_that_does_not_answer_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
):
    def unreachable(_url: str) -> Any:
        raise ConfigError("PROVIDER_URL (rpc.example) did not answer: ConnectionError")

    monkeypatch.setenv("PROVIDER_URL", "https://rpc.example/evm")
    monkeypatch.setattr(config, "node_identity", unreachable)
    monkeypatch.setattr(main, "Web3Context", SimpleNamespace(from_url=never))
    entry = run_main()
    assert entry["event"] == "configuration error"
    assert "did not answer" in entry["error"]
