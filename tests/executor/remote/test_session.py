"""Tests for one remote session, from the pre-flight guard to the worktree sync."""

from __future__ import annotations

import itertools
import logging
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ralph_executor.config import ExecutorConfig
from ralph_executor.outcome import SessionResult
from ralph_executor.remote import session
from ralph_executor.remote.client import (
    PollResult,
    RemoteCallFailed,
    RemoteJobRejected,
    RemoteUnavailable,
)
from ralph_executor.remote.work_package import WorkPackageError
from ralph_executor.types import PBI
from ralph_executor.url_utils import TargetRepoInfo
from tests.executor.conftest import _build_minimal_cfg, _git

ARN = "arn:aws:bedrock-agentcore:us-east-1:000000000000:runtime/example"
BRANCH = "ralph/WI-1"
RUNNING = PollResult("running", [], 0, None)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeClient:
    """Plays back scripted poll replies; an exception in the script is raised."""

    def __init__(
        self,
        script: Iterable[PollResult | BaseException] = (),
        *,
        start_error: BaseException | None = None,
        stop_error: Exception | None = None,
    ) -> None:
        self._script = iter(script)
        self._start_error = start_error
        self._stop_error = stop_error
        self.jobs: list[Mapping[str, Any]] = []
        self.polls: list[tuple[str, int]] = []
        self.stopped = 0

    def start(self, job: Mapping[str, Any]) -> str:
        self.jobs.append(job)
        if self._start_error is not None:
            raise self._start_error
        return "job-1"

    def poll(self, job_id: str, since: int) -> PollResult:
        self.polls.append((job_id, since))
        reply = next(self._script)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def stop(self) -> None:
        self.stopped += 1
        if self._stop_error is not None:
            raise self._stop_error


def claude(**overrides: Any) -> dict[str, Any]:
    return {
        "exit_code": 0,
        "killed": None,
        "duration_seconds": 5.0,
        "num_turns": 3,
        "cost_usd": 0.25,
        "compactions": 1,
        "stderr_tail": "",
        **overrides,
    }


def done(events: list[str] | None = None, **overrides: Any) -> PollResult:
    result: dict[str, Any] = {
        "claude": claude(),
        "git": {"branch": BRANCH, "uncommitted": []},
        "pbi_files": {"PBI.md": "body\n", "HISTORY.md": ""},
        "runner_error": None,
        **overrides,
    }
    return PollResult("done", events or [], 0, result)


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Ralph Tester")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "ralph@example.com")
    caplog.set_level(logging.INFO)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def cfg(tmp_path: Path) -> ExecutorConfig:
    return replace(
        _build_minimal_cfg(tmp_path),
        agentcore_runtime_arn=ARN,
        agentcore_qualifier="live",
        agentcore_git_token_secret="ralph/git-token",
        agentcore_model="example-model",
        agentcore_poll_interval_seconds=10.0,
        claude_session_timeout_seconds=600,
    )


@pytest.fixture
def pbi_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "pbi" / "WI-1"
    directory.mkdir(parents=True)
    (directory / "PBI.md").write_bytes(b"body\n")
    (directory / "HISTORY.md").write_bytes(b"")
    (directory / "CLAIM.json").write_bytes(b"{}")
    return directory


@pytest.fixture
def pbi(pbi_dir: Path) -> PBI:
    when = datetime(2027, 1, 1, tzinfo=UTC)
    return PBI(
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


@pytest.fixture
def worktree(fake_repo: Path, tmp_path: Path) -> Path:
    path = tmp_path / "worktree"
    _git(fake_repo, "worktree", "add", "-b", BRANCH, str(path), "origin/main")
    return path


class Runner:
    """Calls ``run_remote_session`` with the fixtures filled in."""

    def __init__(
        self, cfg: ExecutorConfig, pbi: PBI, worktree: Path, pbi_dir: Path, clock: FakeClock
    ) -> None:
        self.cfg = cfg
        self.pbi = pbi
        self.worktree = worktree
        self.pbi_dir = pbi_dir
        self.clock = clock

    def __call__(self, client: FakeClient | None) -> SessionResult:
        return session.run_remote_session(
            self.cfg,
            self.pbi,
            worktree=self.worktree,
            pbi_dir=self.pbi_dir,
            standing_prompt="do the work",
            job_env={"RALPH_AUTOBUG_DEPTH": "1"},
            client=client,
            sleep=self.clock.sleep,
            monotonic=self.clock.monotonic,
        )


@pytest.fixture
def run(cfg: ExecutorConfig, pbi: PBI, worktree: Path, pbi_dir: Path, clock: FakeClock) -> Runner:
    return Runner(cfg, pbi, worktree, pbi_dir, clock)


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text("x\n", encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-m", f"add {name}")
    return _git(repo, "rev-parse", "HEAD").strip()


def _push_from_second_clone(tmp_path: Path, branch: str = BRANCH) -> str:
    """Push one new commit on ``branch`` to origin, as the runner would."""
    clone = tmp_path / "second"
    _git(tmp_path, "clone", str(tmp_path / "queue.git"), str(clone))
    _git(clone, "checkout", "-b", branch)
    sha = _commit(clone, "remote.txt")
    _git(clone, "push", "origin", branch)
    return sha


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").strip()


def _warnings(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)


# --- outcome of the session -------------------------------------------------


def test_success_writes_files_back_and_returns_zero(
    run: Runner, pbi_dir: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOME_HOST_VARIABLE", "here")
    monkeypatch.delenv("RALPH_AUTOBUG_DEPTH", raising=False)
    fake = FakeClient(
        [
            PollResult("running", ["1s text:hello"], 1, None),
            done(
                ["9s result"],
                claude=claude(stderr_tail="a note"),
                pbi_files={"PBI.md": "body\n", "HISTORY.md": "line\r\n", "STUCK.md": "why\n"},
            ),
        ]
    )

    r = run(fake)

    assert (r.exit_code, r.claude_failed, r.stderr) == (0, False, "a note")
    assert r.stdout == "1s text:hello\n9s result"
    assert r.command == ["agentcore", "WI-1"]
    # Autobug's recursion guard reads the depth from here.
    assert r.env["RALPH_AUTOBUG_DEPTH"] == "1"
    assert r.env["SOME_HOST_VARIABLE"] == "here"
    assert r.duration_seconds == 10.0
    assert clock.sleeps == [10.0]
    assert (pbi_dir / "STUCK.md").read_bytes() == b"why\n"
    assert (pbi_dir / "HISTORY.md").read_bytes() == b"line\r\n"
    assert (pbi_dir / "CLAIM.json").exists()
    assert fake.stopped == 1


def test_file_the_runner_removed_is_deleted(run: Runner, pbi_dir: Path) -> None:
    (pbi_dir / "STUCK.md").write_bytes(b"old\n")
    run(FakeClient([done()]))
    assert not (pbi_dir / "STUCK.md").exists()


def test_progress_lines_are_logged_with_claude_prefix(
    run: Runner, caplog: pytest.LogCaptureFixture
) -> None:
    run(FakeClient([done(["1s text:hello"])]))
    assert "[claude] 1s text:hello" in caplog.text


def test_usage_and_uncommitted_files_are_logged(
    run: Runner, caplog: pytest.LogCaptureFixture
) -> None:
    run(FakeClient([done(git={"uncommitted": ["?? scratch.txt"]})]))
    assert "turns=3 cost_usd=0.25 compactions=1" in caplog.text
    assert "?? scratch.txt" in _warnings(caplog)


def test_commits_off_the_job_branch_are_a_warning(
    run: Runner, caplog: pytest.LogCaptureFixture
) -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    assert run(FakeClient([done(git={"stray_head": sha})])).exit_code == 0
    assert sha in _warnings(caplog)


@pytest.mark.parametrize("git", [None, {}, {"stray_head": None}])
def test_no_stray_head_is_not_a_warning(
    run: Runner, caplog: pytest.LogCaptureFixture, git: dict[str, Any] | None
) -> None:
    run(FakeClient([done(git=git)]))
    assert _warnings(caplog) == ""


def test_poll_cursor_advances(run: Runner) -> None:
    fake = FakeClient(
        [
            PollResult("running", ["a", "b"], 2, None),
            PollResult("running", ["c", "d", "e"], 5, None),
            done(),
        ]
    )
    run(fake)
    assert fake.polls == [("job-1", 0), ("job-1", 2), ("job-1", 5)]


def test_claude_nonzero_exit(run: Runner) -> None:
    r = run(FakeClient([done(claude=claude(exit_code=2, stderr_tail="bad flag"))]))
    assert (r.exit_code, r.claude_failed, r.stderr) == (2, True, "bad flag")


def test_timeout_kill(run: Runner) -> None:
    killed = claude(exit_code=-9, killed="timeout", stderr_tail="last words")
    r = run(FakeClient([done(claude=killed)]))
    assert (r.exit_code, r.claude_failed) == (-1, True)
    assert "[ralph] claude session exceeded 600s and was killed" in r.stderr
    assert "last words" in r.stderr


def test_runner_error_still_writes_files_back(run: Runner, pbi_dir: Path) -> None:
    fake = FakeClient(
        [
            done(
                claude=None,
                git=None,
                pbi_files={"PBI.md": "changed\n"},
                runner_error={"stage": "clone", "message": "boom"},
            )
        ]
    )
    r = run(fake)
    assert (r.exit_code, r.claude_failed) == (1, False)
    assert "runner failed at clone: boom" in r.stderr
    assert (pbi_dir / "PBI.md").read_bytes() == b"changed\n"


def test_runner_error_wins_over_claude_exit_code(run: Runner) -> None:
    error = {"stage": "push", "message": "refused"}
    r = run(FakeClient([done(claude=claude(exit_code=2, stderr_tail="tail"), runner_error=error)]))
    assert (r.exit_code, r.claude_failed) == (1, False)
    assert "runner failed at push: refused" in r.stderr
    assert "tail" in r.stderr


def test_internal_runner_error_without_files_leaves_the_pbi_alone(
    run: Runner, pbi_dir: Path
) -> None:
    error = {"stage": "internal", "message": "boom"}
    r = run(FakeClient([done(claude=None, git=None, pbi_files=None, runner_error=error)]))
    assert r.exit_code == 1
    assert "runner failed at internal: boom" in r.stderr
    assert (pbi_dir / "PBI.md").read_bytes() == b"body\n"


# --- a lost session ---------------------------------------------------------


def test_unknown_job_is_session_lost(run: Runner) -> None:
    fake = FakeClient(
        [PollResult("running", ["1s hi"], 1, None), PollResult("unknown", [], 0, None)]
    )
    r = run(fake)
    assert (r.exit_code, r.claude_failed, r.stdout) == (1, False, "1s hi")
    assert "remote session lost" in r.stderr
    assert fake.stopped == 1


def test_deadline_is_session_lost(run: Runner, clock: FakeClock) -> None:
    fake = FakeClient(itertools.repeat(RUNNING))
    r = run(fake)
    assert (r.exit_code, r.claude_failed) == (1, False)
    assert "remote session lost" in r.stderr
    assert sum(clock.sleeps) == 600 + session.SESSION_ALLOWANCE_SECONDS
    assert fake.stopped == 1


def test_three_poll_failures_is_session_lost(run: Runner) -> None:
    fake = FakeClient([RemoteCallFailed(f"throttled {n}") for n in range(3)])
    r = run(fake)
    assert (r.exit_code, r.claude_failed) == (1, False)
    assert "remote session lost" in r.stderr
    assert "throttled 2" in r.stderr
    assert fake.stopped == 1


def test_two_poll_failures_then_success_recovers(run: Runner) -> None:
    failure = RemoteCallFailed("throttled")
    fake = FakeClient([failure, failure, RUNNING, failure, failure, done()])
    assert run(fake).exit_code == 0


# --- starting ---------------------------------------------------------------


def test_start_unavailable_propagates_and_stops(run: Runner) -> None:
    fake = FakeClient(start_error=RemoteUnavailable("ExpiredToken"))
    with pytest.raises(RemoteUnavailable, match="ExpiredToken"):
        run(fake)
    assert fake.stopped == 1


def test_job_rejected_is_an_error_result(run: Runner) -> None:
    fake = FakeClient(start_error=RemoteJobRejected("bad branch"))
    r = run(fake)
    assert (r.exit_code, r.claude_failed) == (1, False)
    assert "bad branch" in r.stderr
    assert fake.stopped == 1


def test_client_is_built_from_the_config(run: Runner, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeClient([done()])
    built: list[dict[str, Any]] = []

    def build(**kwargs: Any) -> FakeClient:
        built.append(kwargs)
        return fake

    monkeypatch.setattr(session, "AgentCoreClient", build)
    assert run(None).exit_code == 0
    assert built[0]["runtime_arn"] == ARN
    assert built[0]["qualifier"] == "live"
    assert built[0]["session_id"].startswith("ralph-test-ralph-WI-1-")
    assert fake.stopped == 1


def test_client_construction_failure_propagates(
    run: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def build(**kwargs: Any) -> FakeClient:
        raise RemoteUnavailable("ProfileNotFound")

    monkeypatch.setattr(session, "AgentCoreClient", build)
    with pytest.raises(RemoteUnavailable, match="ProfileNotFound"):
        run(None)


def test_unpushed_local_commits_refuse_to_send(run: Runner, worktree: Path) -> None:
    _commit(worktree, "local.txt")
    fake = FakeClient()
    r = run(fake)
    assert (r.exit_code, r.claude_failed) == (1, False)
    assert "on no origin ref" in r.stderr
    assert fake.jobs == []


def test_unusable_worktree_refuses_to_send(run: Runner, tmp_path: Path) -> None:
    run.worktree = tmp_path / "missing"
    fake = FakeClient()
    r = run(fake)
    assert (r.exit_code, r.claude_failed) == (1, False)
    assert r.stderr
    assert fake.jobs == []


def test_missing_git_identity_refuses_to_send(run: Runner, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_identity(worktree: Path) -> tuple[str, str]:
        raise WorkPackageError("no git identity")

    monkeypatch.setattr(session, "_git_identity", no_identity)
    fake = FakeClient()
    r = run(fake)
    assert (r.exit_code, r.claude_failed) == (1, False)
    assert "no git identity" in r.stderr
    assert fake.jobs == []


def test_git_reporting_no_identity_is_a_work_package_error(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_AUTHOR_NAME", "<>")  # git refuses such a name
    with pytest.raises(WorkPackageError, match="no git identity"):
        session._git_identity(worktree)


def test_job_carries_identity_branch_and_files(run: Runner) -> None:
    fake = FakeClient([done()])
    run(fake)
    (job,) = fake.jobs
    assert job["git_author_name"] == "Ralph Tester"
    assert job["git_author_email"] == "ralph@example.com"
    assert job["branch"] == BRANCH
    assert job["pbi_files"] == {"PBI.md": "body\n", "HISTORY.md": ""}
    assert job["standing_prompt"] == "do the work"
    assert job["env"] == {"RALPH_AUTOBUG_DEPTH": "1"}


# --- replies that are not what ralph expects --------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        PollResult("done", [], 0, None),
        PollResult("done", [], 0, {}),
        PollResult("done", [], 0, {"claude": "nope"}),
        done(claude=None),
        done(claude={}),
        done(claude=claude(exit_code="0")),
        done(claude=claude(exit_code=True)),
        done(pbi_files=["PBI.md"]),
        done(pbi_files={"PBI.md": 1}),
        done(runner_error="boom"),
        done(runner_error={"stage": "clone"}),
        done(runner_error={"stage": 1, "message": "boom"}),
        done(pbi_files="x", runner_error={"stage": "clone", "message": "boom"}),
    ],
)
def test_malformed_result_is_an_error_not_a_crash(
    run: Runner, pbi_dir: Path, reply: PollResult
) -> None:
    fake = FakeClient([reply])
    r = run(fake)
    assert (r.exit_code, r.claude_failed) == (1, False)
    assert "malformed" in r.stderr
    assert (pbi_dir / "PBI.md").read_bytes() == b"body\n"
    assert fake.stopped == 1


def test_odd_informational_fields_do_not_matter(run: Runner) -> None:
    reply = done(claude={"exit_code": 0, "stderr_tail": 7, "killed": []}, git="nope")
    r = run(FakeClient([reply]))
    assert (r.exit_code, r.stderr) == (0, "")


def test_hostile_returned_path_is_an_error(run: Runner, pbi_dir: Path) -> None:
    fake = FakeClient([done(pbi_files={"PBI.md": "changed\n", "../evil": "x"})])
    r = run(fake)
    assert (r.exit_code, r.claude_failed) == (1, False)
    assert "../evil" in r.stderr
    assert not (pbi_dir.parent / "evil").exists()
    assert (pbi_dir / "PBI.md").read_bytes() == b"body\n"
    assert fake.stopped == 1


def test_returned_path_that_is_not_utf8_is_an_error(run: Runner, pbi_dir: Path) -> None:
    r = run(FakeClient([done(pbi_files={"PBI.md": "changed\n", "bad-\udcff.md": "x"})]))
    assert (r.exit_code, r.claude_failed) == (1, False)
    assert "udcff" in r.stderr
    r.stderr.encode("utf-8")
    assert (pbi_dir / "PBI.md").read_bytes() == b"body\n"


# --- stopping ---------------------------------------------------------------


@pytest.mark.parametrize("stop_error", [None, RuntimeError("expired")])
def test_keyboard_interrupt_stops_the_session(run: Runner, stop_error: Exception | None) -> None:
    fake = FakeClient([RUNNING, KeyboardInterrupt()], stop_error=stop_error)
    with pytest.raises(KeyboardInterrupt):
        run(fake)
    assert fake.stopped == 1


def test_stop_failure_is_logged_not_raised(run: Runner, caplog: pytest.LogCaptureFixture) -> None:
    r = run(FakeClient([done()], stop_error=RuntimeError("credentials expired")))
    assert r.exit_code == 0
    assert "credentials expired" in _warnings(caplog)


# --- worktree sync ----------------------------------------------------------


def test_worktree_is_fast_forwarded_after_the_session(
    run: Runner, worktree: Path, tmp_path: Path
) -> None:
    pushed: list[str] = []

    def script() -> Iterator[PollResult]:
        pushed.append(_push_from_second_clone(tmp_path))
        yield done()

    assert run(FakeClient(script())).exit_code == 0
    assert [_head(worktree)] == pushed


def test_fast_forward_failure_warns_and_continues(
    run: Runner, worktree: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    diverged: list[str] = []

    def script() -> Iterator[PollResult]:
        _push_from_second_clone(tmp_path)
        diverged.append(_commit(worktree, "local.txt"))
        yield done()

    assert run(FakeClient(script())).exit_code == 0
    assert [_head(worktree)] == diverged
    assert "fast-forward" in _warnings(caplog)


def test_branch_never_pushed_is_not_a_warning(
    run: Runner, worktree: Path, caplog: pytest.LogCaptureFixture
) -> None:
    before = _head(worktree)
    assert run(FakeClient([done()])).exit_code == 0
    assert _head(worktree) == before
    assert _warnings(caplog) == ""


def test_sync_skipped_when_job_branch_is_not_the_worktree_branch(
    run: Runner,
    worktree: Path,
    pbi_dir: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    run.pbi = replace(run.pbi, type="pr-feedback")
    link = "- **Source branch:** ralph/WI-0\n"
    (pbi_dir / "PR-LINK.md").write_bytes(link.encode())
    before = _head(worktree)

    def script() -> Iterator[PollResult]:
        _push_from_second_clone(tmp_path, "ralph/WI-0")
        yield done()

    fake = FakeClient(script())
    assert run(fake).exit_code == 0
    assert fake.jobs[0]["branch"] == "ralph/WI-0"
    assert _head(worktree) == before
    assert _warnings(caplog) == ""
