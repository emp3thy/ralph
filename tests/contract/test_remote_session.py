"""Ralph's remote session against the runner's own request handler, in one process.

Only the two boto calls and the clone URL are replaced: the client, the
handler, the job and git are the real ones, so every reply that crosses the
wire is produced by one side and read by the other.
"""

from __future__ import annotations

import io
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ralph_executor.config import ExecutorConfig
from ralph_executor.outcome import SessionResult
from ralph_executor.remote.client import AgentCoreClient
from ralph_executor.remote.session import run_remote_session
from ralph_executor.types import PBI
from ralph_executor.url_utils import TargetRepoInfo
from ralph_runner.contract import Job
from ralph_runner.job import run_job
from ralph_runner.server import MAX_EVENTS_PER_POLL, JobManager, handle
from tests.executor.conftest import _build_minimal_cfg
from tests.runner.conftest import TOKEN, Origin, build_fake_claude, build_origin, git

ARN = "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/example"
BRANCH = "ralph/WI-1"


def wait_until_idle(manager: JobManager) -> None:
    deadline = time.monotonic() + 30
    while manager.busy():
        assert time.monotonic() < deadline, "the job never finished"
        time.sleep(0.01)


@dataclass
class HandlerBoto:
    """The ``bedrock-agentcore`` client, answered by the runner's handler."""

    manager: JobManager
    before_poll: Callable[[], None] = lambda: None
    actions: list[str] = field(default_factory=list)
    stopped: int = 0

    def invoke_agent_runtime(self, *, payload: bytes, **_: str) -> dict[str, io.BytesIO]:
        request = json.loads(payload)
        if request["action"] == "poll":
            self.before_poll()
        self.actions.append(request["action"])
        reply = json.dumps(handle(self.manager, request))
        return {"response": io.BytesIO(reply.encode("utf-8"))}

    def stop_runtime_session(self, **_: str) -> None:
        self.stopped += 1


@dataclass
class Session:
    """One PBI, its worktree and an origin both sides use."""

    cfg: ExecutorConfig
    pbi: PBI
    origin: Origin
    worktree: Path
    root: Path

    def boto(self, claude_body: str) -> HandlerBoto:
        claude = build_fake_claude(self.root / "fake_claude.py", claude_body)

        def run(job: Job, on_event: Callable[[str], None]) -> dict[str, Any]:
            # The handler accepts GitHub only, so the local origin comes in here.
            return run_job(
                replace(job, target_repo_url=self.origin.url),
                token=TOKEN,
                work_root=self.root / "work",
                claude_command=claude,
                on_event=on_event,
            )

        return HandlerBoto(JobManager(run))

    def run(self, boto: HandlerBoto) -> SessionResult:
        return run_remote_session(
            self.cfg,
            self.pbi,
            worktree=self.worktree,
            pbi_dir=self.pbi.path,
            standing_prompt="# Standing prompt\n\nDo the work.\n",
            job_env={"BASH_MAX_TIMEOUT_MS": "900000"},
            client=AgentCoreClient(
                runtime_arn=ARN, qualifier="DEFAULT", session_id="s" * 40, boto_client=boto
            ),
        )

    def head(self) -> str:
        return git("rev-parse", "HEAD", cwd=self.worktree)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Ralph Tester")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "ralph@example.invalid")
    origin = build_origin(tmp_path)
    clone, worktree = tmp_path / "clone", tmp_path / "worktree"
    git("clone", "-q", origin.url, str(clone), cwd=tmp_path)
    git("worktree", "add", "-q", "-b", BRANCH, str(worktree), "origin/main", cwd=clone)
    pbi_dir = tmp_path / "pbi" / "WI-1"
    pbi_dir.mkdir(parents=True)
    (pbi_dir / "PBI.md").write_bytes(b"body\r\nmore \xc3\xa9\r\n")
    (pbi_dir / "HISTORY.md").write_bytes(b"first\r\n")
    (pbi_dir / "CLAIM.json").write_bytes(b"{}")
    when = datetime(2027, 1, 1, tzinfo=UTC)
    pbi = PBI(
        id="WI-1",
        type="feature",
        status="current",
        severity="normal",
        attempts=0,
        created_at=when,
        updated_at=when,
        path=pbi_dir,
        target_info=TargetRepoInfo("github.com", "example", "widgets"),
    )
    cfg = replace(
        _build_minimal_cfg(tmp_path),
        agentcore_runtime_arn=ARN,
        agentcore_git_token_secret="ralph/git-token",
        agentcore_model="eu.example.model-v1:0",
        agentcore_poll_interval_seconds=0.05,
        claude_session_timeout_seconds=60,
    )
    return Session(cfg, pbi, origin, worktree, tmp_path)


def test_session_runs_from_start_to_worktree_sync(session: Session) -> None:
    start = session.head()
    count = 2 * MAX_EVENTS_PER_POLL + 50
    boto = session.boto(
        f"for n in range({count}):\n"
        "    text(f'line {n}')\n"
        "commit('step1.md')\n"
        "with open(pbi / 'HISTORY.md', 'ab') as handle:\n"
        "    handle.write(b'second\\r\\n')\n"
        "finish()\n"
    )
    # The job is over before the first poll, so all its events are still unread.
    boto.before_poll = lambda: wait_until_idle(boto.manager)

    result = session.run(boto)

    assert (result.exit_code, result.claude_failed, result.stderr) == (0, False, "")
    lines = result.stdout.splitlines()
    assert [line.split(" ", 1)[1] for line in lines[:count]] == [
        f"text:line {n}" for n in range(count)
    ]
    assert lines[count].endswith("result:success turns=3 cost=0.01")
    pbi_dir = session.pbi.path
    assert (pbi_dir / "PBI.md").read_bytes() == b"body\r\nmore \xc3\xa9\r\n"
    assert (pbi_dir / "HISTORY.md").read_bytes() == b"first\r\nsecond\r\n"
    assert (pbi_dir / "CLAIM.json").read_bytes() == b"{}"
    assert session.head() == session.origin.sha(BRANCH) != start
    assert (session.worktree / "step1.md").is_file()
    assert boto.actions == ["start", "poll", "poll", "poll"]
    assert boto.stopped == 1


def test_claude_failure_reaches_ralph(session: Session) -> None:
    result = session.run(session.boto("sys.stderr.write('boom'); finish(3)"))
    assert (result.exit_code, result.claude_failed, result.stderr) == (3, True, "boom")


def test_runner_failure_reaches_ralph(session: Session) -> None:
    session.origin = replace(session.origin, path=session.root / "missing.git")
    result = session.run(session.boto("finish()"))
    assert (result.exit_code, result.claude_failed) == (1, False)
    assert result.stderr.startswith("runner failed at clone: ")


def test_a_recycled_session_is_lost(session: Session) -> None:
    boto = session.boto("finish()")
    first = boto.manager

    def recycle() -> None:
        """A fresh container knows no job."""
        boto.manager = JobManager(lambda _job, _on_event: {})

    boto.before_poll = recycle
    result = session.run(boto)
    wait_until_idle(first)  # do not leave its job running behind the next test

    assert (result.exit_code, result.claude_failed) == (1, False)
    assert "remote session lost: the runner does not know job" in result.stderr
    assert (session.pbi.path / "HISTORY.md").read_bytes() == b"first\r\n"
    assert boto.actions == ["start", "poll"]
    assert boto.stopped == 1


def test_a_job_the_runner_rejects_is_an_error_result(session: Session) -> None:
    # ``load_config`` refuses this model; the runner has to as well.
    session.cfg = replace(session.cfg, agentcore_model="two words")
    boto = session.boto("finish()")

    result = session.run(boto)

    assert (result.exit_code, result.claude_failed) == (1, False)
    assert "the runner rejected the job: invalid_job: model " in result.stderr
    assert boto.actions == ["start"]
    assert boto.stopped == 1
