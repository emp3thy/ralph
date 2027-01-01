"""``spawn_claude_p`` in agentcore mode: dispatch, shared finish step, job environment."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ralph_executor import autobug, claude_spawn
from ralph_executor.claude_spawn import spawn_claude_p
from ralph_executor.config import ExecutorConfig
from ralph_executor.outcome import PrCheckState, SessionResult
from ralph_executor.prompt_composer import compose_prompt
from ralph_executor.queue.filesystem import parse_pbi_directory
from ralph_executor.remote import session as remote_session
from ralph_executor.remote.client import PollResult, RemoteUnavailable
from ralph_executor.types import PBI
from ralph_executor.url_utils import TargetRepoInfo
from tests.executor.conftest import _git, write_claude_script, write_sample_pbi

PR_URL = "https://github.com/test/repo/pull/7"


def _session(exit_code: int = 0, *, claude_failed: bool = False) -> SessionResult:
    return SessionResult(
        stdout="",
        stderr="",
        exit_code=exit_code,
        duration_seconds=1.0,
        claude_failed=claude_failed,
        command=["agentcore"],
        env={},
    )


class RemoteRecorder:
    """Stands in for ``run_remote_session``."""

    def __init__(self) -> None:
        self.reply: SessionResult | Exception = _session()
        self.calls: list[dict[str, Any]] = []

    def __call__(self, cfg: ExecutorConfig, pbi: PBI, **kwargs: Any) -> SessionResult:
        self.calls.append({"cfg": cfg, "pbi": pbi, **kwargs})
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.fixture
def remote(monkeypatch: pytest.MonkeyPatch) -> RemoteRecorder:
    recorder = RemoteRecorder()
    monkeypatch.setattr(claude_spawn, "run_remote_session", recorder)
    return recorder


@pytest.fixture
def crashes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every crash reported to autobug."""
    reported: list[dict[str, Any]] = []
    monkeypatch.setattr(autobug, "detect_subprocess_crash", lambda **kw: reported.append(kw))
    return reported


@pytest.fixture(autouse=True)
def _no_open_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_spawn, "_query_open_pr_via_gh", lambda *_: None)


@pytest.fixture
def remote_cfg(cfg_for_repo: ExecutorConfig) -> ExecutorConfig:
    return replace(cfg_for_repo, claude_execution="agentcore")


@pytest.fixture
def pbi(fake_repo: Path, tmp_path: Path) -> PBI:
    pbi_dir = write_sample_pbi(fake_repo, where="current")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    return replace(
        parse_pbi_directory(pbi_dir, status="current"),
        work_worktree=worktree,
        target_info=TargetRepoInfo(host="github.com", owner="test", name="repo"),
    )


def _mark_as_autobug(pbi: PBI) -> None:
    entry = pbi.path / "PBI.md"
    text = entry.read_text(encoding="utf-8")
    entry.write_text(text.replace("type: feature", "type: feature\nsignature: abc123"), "utf-8")


def test_agentcore_mode_dispatches_to_remote(
    remote_cfg: ExecutorConfig, pbi: PBI, remote: RemoteRecorder, tmp_path: Path, fake_repo: Path
) -> None:
    pbi_dir = tmp_path / "pbi-elsewhere"
    pbi_dir.mkdir()

    outcome = spawn_claude_p(remote_cfg, pbi, pbi_dir=pbi_dir)

    assert outcome.kind == "partial"
    assert remote.calls == [
        {
            "cfg": remote_cfg,
            "pbi": pbi,
            "worktree": pbi.work_worktree,
            "pbi_dir": pbi_dir,
            "standing_prompt": compose_prompt(fake_repo / "prompt", pbi.type),
            "job_env": {
                "BASH_MAX_TIMEOUT_MS": str(remote_cfg.bash_max_timeout_ms),
                "BETTER_MEMORY_PROJECT": "repo",
            },
        }
    ]


def test_local_mode_never_calls_remote(
    cfg_for_repo: ExecutorConfig, pbi: PBI, remote: RemoteRecorder, fake_claude_binary: Path
) -> None:
    write_claude_script(fake_claude_binary, "print('ran locally')\n")

    outcome = spawn_claude_p(cfg_for_repo, pbi)

    assert "ran locally" in outcome.stdout
    assert remote.calls == []


def test_remote_uses_the_same_finish_step(
    remote_cfg: ExecutorConfig, pbi: PBI, remote: RemoteRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    looked_up: list[tuple[Path, str]] = []

    def _open_pr(cwd: Path, branch: str) -> str:
        looked_up.append((cwd, branch))
        return PR_URL

    def _checks_pass(*_: object, **__: object) -> tuple[PrCheckState, list[str]]:
        return "pass", []

    monkeypatch.setattr(claude_spawn, "_query_open_pr_via_gh", _open_pr)
    monkeypatch.setattr(claude_spawn, "_wait_for_pr_checks", _checks_pass)

    outcome = spawn_claude_p(remote_cfg, pbi)

    assert (outcome.kind, outcome.pr_url) == ("pr_created", PR_URL)
    assert looked_up == [(pbi.work_worktree, f"ralph/{pbi.id}")]


def test_remote_runner_failure_does_not_call_autobug(
    remote_cfg: ExecutorConfig, pbi: PBI, remote: RemoteRecorder, crashes: list[dict[str, Any]]
) -> None:
    remote.reply = _session(1, claude_failed=False)

    assert spawn_claude_p(remote_cfg, pbi).kind == "error"
    assert crashes == []


def test_remote_claude_crash_calls_autobug(
    remote_cfg: ExecutorConfig, pbi: PBI, remote: RemoteRecorder, crashes: list[dict[str, Any]]
) -> None:
    remote.reply = _session(3, claude_failed=True)

    assert spawn_claude_p(remote_cfg, pbi).kind == "error"
    assert [crash["exit_code"] for crash in crashes] == [3]


def test_remote_unavailable_propagates(
    remote_cfg: ExecutorConfig, pbi: PBI, remote: RemoteRecorder, crashes: list[dict[str, Any]]
) -> None:
    remote.reply = RemoteUnavailable("ExpiredToken")

    with pytest.raises(RemoteUnavailable, match="ExpiredToken"):
        spawn_claude_p(remote_cfg, pbi)
    assert crashes == []


@pytest.mark.parametrize("has_target", [True, False])
@pytest.mark.parametrize("is_autobug", [True, False])
def test_remote_job_env_matches_local_env(
    remote_cfg: ExecutorConfig,
    pbi: PBI,
    monkeypatch: pytest.MonkeyPatch,
    has_target: bool,
    is_autobug: bool,
) -> None:
    for name in ("BASH_MAX_TIMEOUT_MS", "BETTER_MEMORY_PROJECT"):
        monkeypatch.setenv(name, "from-the-host")
    monkeypatch.delenv("RALPH_AUTOBUG_DEPTH", raising=False)
    if not has_target:
        pbi = replace(pbi, target_info=None)
    if is_autobug:
        _mark_as_autobug(pbi)

    job_env = claude_spawn._remote_job_env(remote_cfg, pbi)

    local_env = claude_spawn._build_subprocess_env(remote_cfg, pbi, pbi.path)
    names = ("BASH_MAX_TIMEOUT_MS", "BETTER_MEMORY_PROJECT", "RALPH_AUTOBUG_DEPTH")
    assert job_env == {name: local_env[name] for name in names if name in local_env}
    assert ("BETTER_MEMORY_PROJECT" in job_env) is has_target
    assert ("RALPH_AUTOBUG_DEPTH" in job_env) is is_autobug


def test_remote_job_env_ignores_the_host_environment(
    remote_cfg: ExecutorConfig, pbi: PBI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RALPH_AUTOBUG_DEPTH", "1")

    assert "RALPH_AUTOBUG_DEPTH" not in claude_spawn._remote_job_env(remote_cfg, pbi)


class CrashingRunner:
    """Stands in for ``AgentCoreClient``: Claude exits 3 in every job."""

    def __init__(self, **_: object) -> None:
        pass

    def start(self, job: Mapping[str, Any]) -> str:
        return "job-1"

    def poll(self, job_id: str, since: int) -> PollResult:
        claude = {"exit_code": 3, "stderr_tail": "boom"}
        result = {"claude": claude, "git": None, "pbi_files": None, "runner_error": None}
        return PollResult("done", [], 0, result)

    def stop(self) -> None:
        pass


@pytest.mark.parametrize("is_autobug", [True, False])
def test_remote_crash_on_an_autobug_pbi_files_no_second_autobug(
    remote_cfg: ExecutorConfig,
    pbi: PBI,
    fake_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    is_autobug: bool,
) -> None:
    monkeypatch.delenv("RALPH_AUTOBUG_DEPTH", raising=False)
    monkeypatch.setattr(remote_session, "AgentCoreClient", CrashingRunner)
    assert pbi.work_worktree is not None
    _git(fake_repo, "push", "origin", "main")
    _git(fake_repo, "worktree", "add", "-b", f"ralph/{pbi.id}", str(pbi.work_worktree))
    if is_autobug:
        _mark_as_autobug(pbi)

    outcome = spawn_claude_p(replace(remote_cfg, bot_author_email="bot@example.com"), pbi)

    assert (outcome.kind, outcome.exit_code) == ("error", 3)
    filed = list((fake_repo / ".ralph" / "inbox").glob("autobug-*"))
    assert len(filed) == (0 if is_autobug else 1)
