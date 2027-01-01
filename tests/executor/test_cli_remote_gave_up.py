"""``run_loop_with_autobug`` when the loop gives up on the remote runner."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from ralph_executor import autobug, cli
from ralph_executor.config import ExecutorConfig
from ralph_executor.iteration import IterationResult
from ralph_executor.remote.client import RemoteGaveUp
from tests.executor.test_cli_validate_startup import _minimal_cfg


def test_run_loop_with_autobug_returns_3_and_files_no_bug(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    crashes: list[BaseException] = []
    monkeypatch.setattr(autobug, "detect_python_crash", lambda exc, *_, **__: crashes.append(exc))

    def _gives_up(_cfg: ExecutorConfig) -> Iterator[IterationResult]:
        yield IterationResult(outcome="remote_unavailable", pbi_id="WI-1", detail="ExpiredToken")
        raise RemoteGaveUp("ExpiredToken")

    monkeypatch.setattr(cli, "run_loop", _gives_up)

    assert cli.run_loop_with_autobug(_minimal_cfg(bot_email="bot@e.com")) == 3
    assert crashes == []
    assert any(
        r.levelno == logging.ERROR and "ExpiredToken" in r.getMessage() for r in caplog.records
    )
