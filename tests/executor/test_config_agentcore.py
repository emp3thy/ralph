"""Tests for the ``claude_execution`` flag and the ``agentcore_*`` settings."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from ralph_executor import config
from ralph_executor.config import ConfigError, load_config

QUEUE_REPO_URL = "https://github.com/example/queue"
RUNTIME_ARN = "arn:aws:bedrock-agentcore:eu-west-2:123456789012:runtime/x-AbC"

ENV_NAMES = (
    "RALPH_CLAUDE_EXECUTION",
    "RALPH_AGENTCORE_RUNTIME_ARN",
    "RALPH_AGENTCORE_QUALIFIER",
    "RALPH_AGENTCORE_GIT_TOKEN_SECRET",
    "RALPH_AGENTCORE_MODEL",
    "RALPH_AGENTCORE_SMALL_MODEL",
    "RALPH_AGENTCORE_POLL_INTERVAL_SECONDS",
)

REQUIRED = {
    "agentcore_runtime_arn": RUNTIME_ARN,
    "agentcore_git_token_secret": "ralph/git-token",
    "agentcore_model": "example-model",
}


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Isolated HOME with only queue_repo configured and no agentcore env."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for var in (*ENV_NAMES, "RALPH_WORKSPACE", "RALPH_INSTANCE_ID"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / ".ralph").mkdir()
    _write_toml(tmp_path, {})
    return tmp_path


@pytest.fixture
def aws_library(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend the optional AWS library is installed."""
    monkeypatch.setattr(config, "_aws_library_available", lambda: True)


def _write_toml(home: Path, values: dict[str, str]) -> None:
    lines = [f"queue_repo = '{QUEUE_REPO_URL}'"]
    lines += [f"{key} = '{value}'" for key, value in values.items()]
    (home / ".ralph" / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_defaults_are_local(home: Path) -> None:
    cfg = load_config()
    assert cfg.claude_execution == "local"
    assert cfg.agentcore_qualifier == "DEFAULT"
    assert cfg.agentcore_poll_interval_seconds == 5.0
    assert cfg.agentcore_runtime_arn == ""
    assert cfg.agentcore_git_token_secret == ""
    assert cfg.agentcore_model == ""
    assert cfg.agentcore_small_model == ""


def test_toml_sets_every_agentcore_field(
    home: Path, aws_library: None, caplog: pytest.LogCaptureFixture
) -> None:
    _write_toml(
        home,
        {
            "claude_execution": "agentcore",
            **REQUIRED,
            "agentcore_qualifier": "prod",
            "agentcore_small_model": "example-small-model",
        },
    )
    with (home / ".ralph" / "config.toml").open("a", encoding="utf-8") as fh:
        fh.write("agentcore_poll_interval_seconds = 2\n")
    with caplog.at_level(logging.WARNING, logger="ralph_executor.config"):
        cfg = load_config()
    assert cfg.claude_execution == "agentcore"
    assert cfg.agentcore_runtime_arn == RUNTIME_ARN
    assert cfg.agentcore_qualifier == "prod"
    assert cfg.agentcore_git_token_secret == "ralph/git-token"
    assert cfg.agentcore_model == "example-model"
    assert cfg.agentcore_small_model == "example-small-model"
    assert cfg.agentcore_poll_interval_seconds == 2.0
    assert "unknown key" not in caplog.text


def test_env_overrides_toml(home: Path, aws_library: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_toml(home, {"claude_execution": "local", "agentcore_model": "toml-model"})
    monkeypatch.setenv("RALPH_CLAUDE_EXECUTION", "agentcore")
    monkeypatch.setenv("RALPH_AGENTCORE_RUNTIME_ARN", RUNTIME_ARN)
    monkeypatch.setenv("RALPH_AGENTCORE_QUALIFIER", "env-qualifier")
    monkeypatch.setenv("RALPH_AGENTCORE_GIT_TOKEN_SECRET", "env-secret")
    monkeypatch.setenv("RALPH_AGENTCORE_MODEL", "env-model")
    monkeypatch.setenv("RALPH_AGENTCORE_SMALL_MODEL", "env-small-model")
    monkeypatch.setenv("RALPH_AGENTCORE_POLL_INTERVAL_SECONDS", "0.5")
    cfg = load_config()
    assert cfg.claude_execution == "agentcore"
    assert cfg.agentcore_runtime_arn == RUNTIME_ARN
    assert cfg.agentcore_qualifier == "env-qualifier"
    assert cfg.agentcore_git_token_secret == "env-secret"
    assert cfg.agentcore_model == "env-model"
    assert cfg.agentcore_small_model == "env-small-model"
    assert cfg.agentcore_poll_interval_seconds == 0.5


def test_invalid_execution_value_is_config_error(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RALPH_CLAUDE_EXECUTION", "remote")
    with pytest.raises(ConfigError) as excinfo:
        load_config()
    assert "claude_execution" in str(excinfo.value)
    assert "agentcore" in str(excinfo.value)


@pytest.mark.parametrize("missing", sorted(REQUIRED))
def test_agentcore_requires(missing: str, home: Path, aws_library: None) -> None:
    values = {"claude_execution": "agentcore", **REQUIRED}
    del values[missing]
    _write_toml(home, values)
    with pytest.raises(ConfigError, match=missing):
        load_config()


def test_agentcore_requires_aws_library(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "_aws_library_available", lambda: False)
    _write_toml(home, {"claude_execution": "agentcore", **REQUIRED})
    with pytest.raises(ConfigError, match=r"ralph\[agentcore\]"):
        load_config()


@pytest.mark.parametrize(
    "arn",
    [
        "not-an-arn",
        "arn:aws:lambda:eu-west-2:123456789012:function:x",
        "arn:aws:bedrock-agentcore:eu-west-2:1234:runtime/x-AbC",
        RUNTIME_ARN + "/extra",
    ],
)
def test_runtime_arn_must_look_like_an_arn(arn: str, home: Path, aws_library: None) -> None:
    _write_toml(home, {"claude_execution": "agentcore", **REQUIRED, "agentcore_runtime_arn": arn})
    with pytest.raises(ConfigError, match="agentcore_runtime_arn"):
        load_config()


def test_well_formed_runtime_arn_is_accepted(home: Path, aws_library: None) -> None:
    _write_toml(home, {"claude_execution": "agentcore", **REQUIRED})
    assert load_config().agentcore_runtime_arn == RUNTIME_ARN


@pytest.mark.parametrize("interval", ["0", "-1", "nan"])
def test_poll_interval_must_be_positive(
    interval: str, home: Path, aws_library: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_toml(home, {"claude_execution": "agentcore", **REQUIRED})
    monkeypatch.setenv("RALPH_AGENTCORE_POLL_INTERVAL_SECONDS", interval)
    with pytest.raises(ConfigError, match="agentcore_poll_interval_seconds"):
        load_config()


def test_local_mode_ignores_agentcore_fields(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "_aws_library_available", lambda: False)
    _write_toml(home, {"claude_execution": "local", "agentcore_runtime_arn": "not-an-arn"})
    assert load_config().claude_execution == "local"
