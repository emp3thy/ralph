"""The loop when the remote runner cannot be reached: outcome, pacing, give-up."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from ralph_executor import autobug, iteration
from ralph_executor.claude_spawn import ClaudeOutcome
from ralph_executor.config import ExecutorConfig
from ralph_executor.iteration import (
    REMOTE_UNAVAILABLE_LIMIT,
    IterationOutcome,
    IterationResult,
    iterate_once,
    run_loop,
)
from ralph_executor.remote.client import RemoteGaveUp, RemoteUnavailable
from ralph_executor.safety.attempts import read_attempts
from tests.executor.conftest import _git

SLEEP_SECONDS = 12.5

Script = Callable[..., None]


@pytest.fixture
def cfg(cfg_for_repo: ExecutorConfig) -> ExecutorConfig:
    return replace(cfg_for_repo, iteration_sleep_seconds=SLEEP_SECONDS)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr("ralph_executor.iteration.time.sleep", recorded.append)
    return recorded


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> Script:
    """Make ``iterate_once`` return the given outcomes, each with a numbered detail."""

    def _install(*outcomes: IterationOutcome) -> None:
        results: Iterator[IterationResult] = iter(
            [
                IterationResult(outcome=outcome, pbi_id="WI-1", detail=f"error {n}")
                for n, outcome in enumerate(outcomes, start=1)
            ]
        )
        monkeypatch.setattr(iteration, "iterate_once", lambda _cfg: next(results))

    return _install


def test_execute_current_downgrades_remote_unavailable(
    cfg_for_repo: ExecutorConfig,
    fake_repo: Path,
    sample_pbi: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert iterate_once(cfg_for_repo).outcome == "claimed"
    current = fake_repo / ".ralph" / "current" / sample_pbi.name
    attempts = read_attempts(current)
    head = _git(fake_repo, "rev-parse", "HEAD")
    crashes: list[BaseException] = []
    monkeypatch.setattr(autobug, "detect_python_crash", lambda exc, *_, **__: crashes.append(exc))

    def _unreachable(*_: object, **__: object) -> ClaudeOutcome:
        raise RemoteUnavailable("ExpiredToken")

    monkeypatch.setattr(iteration, "spawn_claude_p", _unreachable)

    result = iterate_once(cfg_for_repo)

    assert result == IterationResult(
        outcome="remote_unavailable", pbi_id=sample_pbi.name, detail="ExpiredToken"
    )
    assert current.is_dir()
    assert read_attempts(current) == attempts
    assert _git(fake_repo, "rev-parse", "HEAD") == head
    assert crashes == []
    assert any(
        r.levelname == "WARNING" and "ExpiredToken" in r.getMessage() for r in caplog.records
    )


def test_run_loop_sleeps_after_remote_unavailable(
    cfg: ExecutorConfig, script: Script, sleeps: list[float]
) -> None:
    script("remote_unavailable", "remote_unavailable", "ran_partial", "idle", "idle")
    seen: list[tuple[str, int]] = []

    for result in run_loop(cfg):
        seen.append((result.outcome, len(sleeps)))

    # Sleeps completed by the time each round's result came out.
    assert seen == [
        ("remote_unavailable", 0),
        ("remote_unavailable", 1),
        ("ran_partial", 2),
        ("idle", 2),
        ("idle", 3),
    ]
    assert set(sleeps) == {SLEEP_SECONDS}


@pytest.mark.parametrize("watch_mode", [False, True])
def test_run_loop_gives_up_after_five_in_a_row(
    cfg: ExecutorConfig, script: Script, sleeps: list[float], watch_mode: bool
) -> None:
    assert REMOTE_UNAVAILABLE_LIMIT == 5
    script(*["remote_unavailable"] * 6)
    seen: list[IterationResult] = []

    with pytest.raises(RemoteGaveUp) as excinfo:
        for result in run_loop(replace(cfg, watch_mode=watch_mode)):
            seen.append(result)

    assert str(excinfo.value) == ("runner unreachable for 5 rounds in a row; last error: error 5")
    assert len(seen) == 5
    assert len(sleeps) == 4


def test_max_iterations_comes_before_giving_up(
    cfg: ExecutorConfig, script: Script, sleeps: list[float]
) -> None:
    script(*["remote_unavailable"] * 5)

    assert len(list(run_loop(cfg, max_iterations=5))) == 5


@pytest.mark.parametrize("other", ["ran_partial", "idle"])
def test_other_outcome_resets_the_count(
    cfg: ExecutorConfig, script: Script, sleeps: list[float], other: IterationOutcome
) -> None:
    script(*["remote_unavailable"] * 4, other, *["remote_unavailable"] * 4, "ran_partial")

    # One round more than the nine scripted around the reset, so the
    # max_iterations return cannot hide a give-up on the ninth.
    assert len(list(run_loop(cfg, max_iterations=10))) == 10
