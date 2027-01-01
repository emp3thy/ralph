"""``spawn_claude_p`` split: the local session runner and the shared finish step."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ralph_executor import claude_spawn
from ralph_executor.config import ExecutorConfig
from ralph_executor.outcome import SessionResult
from ralph_executor.queue.filesystem import parse_pbi_directory
from ralph_executor.types import PBI
from tests.executor.conftest import write_claude_script, write_sample_pbi


class _CrashRecorder:
    """Stand-in for ``autobug.detect_subprocess_crash`` that records its kwargs."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


@pytest.fixture
def pbi(fake_repo: Path) -> PBI:
    pbi_dir = write_sample_pbi(fake_repo, where="current")
    return parse_pbi_directory(pbi_dir, status="current")


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> _CrashRecorder:
    """Record autobug calls, and keep the finish step away from the real ``gh``."""
    crash_recorder = _CrashRecorder()
    monkeypatch.setattr("ralph_executor.autobug.detect_subprocess_crash", crash_recorder)
    monkeypatch.setattr(
        "ralph_executor.claude_spawn._query_open_pr_via_gh", lambda *_args, **_kwargs: None
    )
    return crash_recorder


def _failed_session(*, claude_failed: bool) -> SessionResult:
    return SessionResult(
        stdout="",
        stderr="runner failed at clone: x",
        exit_code=1,
        duration_seconds=1.0,
        claude_failed=claude_failed,
        command=["agentcore"],
        env={"SESSION_MARKER": "from-session"},
    )


def test_finish_session_skips_autobug_when_claude_did_not_fail(
    cfg_for_repo: ExecutorConfig,
    fake_repo: Path,
    pbi: PBI,
    recorder: _CrashRecorder,
) -> None:
    session = _failed_session(claude_failed=False)
    outcome = claude_spawn._finish_session(cfg_for_repo, pbi, fake_repo, pbi.path, session)
    assert outcome.kind == "error"
    assert outcome.stderr == "runner failed at clone: x"
    assert recorder.calls == []


def test_finish_session_calls_autobug_when_claude_failed(
    cfg_for_repo: ExecutorConfig,
    fake_repo: Path,
    pbi: PBI,
    recorder: _CrashRecorder,
) -> None:
    session = _failed_session(claude_failed=True)
    outcome = claude_spawn._finish_session(cfg_for_repo, pbi, fake_repo, pbi.path, session)
    assert outcome.kind == "error"
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["exit_code"] == 1
    assert call["stderr"] == session.stderr
    assert call["command"] == session.command
    assert call["ctx"].env == session.env


def test_local_session_marks_claude_failed_on_nonzero_exit(
    cfg_for_repo: ExecutorConfig,
    fake_repo: Path,
    fake_claude_binary: Path,
    pbi: PBI,
) -> None:
    write_claude_script(
        fake_claude_binary,
        "import sys\nprint('out')\nprint('err', file=sys.stderr)\nsys.exit(3)\n",
    )
    session = claude_spawn._run_local_session(cfg_for_repo, pbi, fake_repo, pbi.path)
    assert session.claude_failed is True
    assert session.exit_code == 3
    assert session.stdout == "out\n"
    assert session.stderr == "err\n"
    assert session.command[0] == str(fake_claude_binary)
    assert session.env["RALPH_PBI_DIR"] == str(pbi.path)


def test_local_session_success_is_not_claude_failed(
    cfg_for_repo: ExecutorConfig,
    fake_repo: Path,
    pbi: PBI,
) -> None:
    session = claude_spawn._run_local_session(cfg_for_repo, pbi, fake_repo, pbi.path)
    assert session.claude_failed is False
    assert session.exit_code == 0
