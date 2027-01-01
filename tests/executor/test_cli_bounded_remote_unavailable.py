"""Bounded runs (``--once``, ``--iterations N``, ``RALPH_RUN_ONCE``) and an unreachable runner."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

import pytest

from ralph_executor import cli
from ralph_executor.config import ExecutorConfig
from ralph_executor.iteration import IterationOutcome, IterationResult

SLEEP_SECONDS = 12.5


@dataclass
class BoundedRun:
    """Runs ``cli.main`` over scripted outcomes, recording rounds and sleeps in order."""

    outcomes: list[IterationOutcome] = field(default_factory=list)
    trace: list[str | float] = field(default_factory=list)

    def iterate_once(self, _cfg: ExecutorConfig) -> IterationResult:
        outcome = self.outcomes[len(self.rounds)]
        self.trace.append(outcome)
        return IterationResult(outcome=outcome, pbi_id="WI-1", detail=f"error {len(self.rounds)}")

    @property
    def rounds(self) -> list[str | float]:
        return [entry for entry in self.trace if isinstance(entry, str)]

    def __call__(self, argv: Sequence[str], *outcomes: IterationOutcome) -> int:
        self.outcomes = list(outcomes)
        return cli.main(argv)


@pytest.fixture
def run(cfg_for_repo: ExecutorConfig, monkeypatch: pytest.MonkeyPatch) -> BoundedRun:
    bounded = BoundedRun()
    cfg = replace(cfg_for_repo, iteration_sleep_seconds=SLEEP_SECONDS)
    monkeypatch.delenv("RALPH_RUN_ONCE", raising=False)
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    # The real one replaces the root handlers, caplog's included.
    monkeypatch.setattr(cli, "_configure_logging", lambda _level: None)
    monkeypatch.setattr(cli, "prepare_host_environment", lambda **_: "github")
    monkeypatch.setattr(cli, "iterate_once", bounded.iterate_once)
    monkeypatch.setattr("time.sleep", bounded.trace.append)
    return bounded


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]


def test_once_exits_3_without_sleeping(run: BoundedRun, caplog: pytest.LogCaptureFixture) -> None:
    assert run(["--once"], "remote_unavailable") == 3
    assert run.trace == ["remote_unavailable"]
    assert _errors(caplog) == [
        "giving up on the remote runner: runner unreachable for 1 round in a row; "
        "last error: error 1"
    ]


def test_run_once_env_exits_3(run: BoundedRun, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RALPH_RUN_ONCE", "1")

    assert run([], "remote_unavailable") == 3
    assert run.trace == ["remote_unavailable"]


def test_iterations_stop_at_the_limit(run: BoundedRun, caplog: pytest.LogCaptureFixture) -> None:
    unavailable: list[IterationOutcome] = ["remote_unavailable"] * 6

    assert run(["--iterations", "6"], *unavailable) == 3
    assert run.trace == ["remote_unavailable", SLEEP_SECONDS] * 4 + ["remote_unavailable"]
    assert _errors(caplog) == [
        "giving up on the remote runner: runner unreachable for 5 rounds in a row; "
        "last error: error 5"
    ]


def test_last_round_unavailable_exits_3(run: BoundedRun, caplog: pytest.LogCaptureFixture) -> None:
    code = run(["--iterations", "3"], "remote_unavailable", "ran_partial", "remote_unavailable")

    assert code == 3
    assert run.trace == ["remote_unavailable", SLEEP_SECONDS, "ran_partial", "remote_unavailable"]
    # "1 round": ran_partial reset the count.
    assert _errors(caplog) == [
        "giving up on the remote runner: runner unreachable for 1 round in a row; "
        "last error: error 3"
    ]


def test_other_outcome_resets_the_count(run: BoundedRun) -> None:
    unavailable: list[IterationOutcome] = ["remote_unavailable"] * 4

    assert run(["--iterations", "9"], *unavailable, "ran_error", *unavailable) == 3
    assert len(run.rounds) == 9


def test_recovered_run_exits_0(run: BoundedRun, caplog: pytest.LogCaptureFixture) -> None:
    assert run(["--iterations", "2"], "remote_unavailable", "ran_partial") == 0
    assert run.trace == ["remote_unavailable", SLEEP_SECONDS, "ran_partial"]
    assert _errors(caplog) == []


def test_halted_after_unavailable_still_exits_0(run: BoundedRun) -> None:
    assert run(["--iterations", "3"], "remote_unavailable", "halted") == 0


def test_no_sleep_after_other_outcomes(run: BoundedRun) -> None:
    assert run(["--iterations", "3"], "idle", "ran_error", "idle") == 0
    assert run.trace == ["idle", "ran_error", "idle"]
