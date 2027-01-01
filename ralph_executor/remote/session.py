"""One Claude session on the remote runner, from pre-flight guard to worktree sync.

The result has the same shape a local session produces. Only
``RemoteUnavailable`` (the job never started) and ``KeyboardInterrupt``
escape; every other failure, including a reply the runner should never
send, becomes an ordinary error result.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ralph_executor.config import ExecutorConfig
from ralph_executor.git_ops import (
    GitCommandError,
    _run_git,
    current_branch,
    fetch,
    is_branch_remote,
)
from ralph_executor.outcome import SessionResult
from ralph_executor.remote.client import (
    AgentCoreClient,
    RemoteCallFailed,
    RemoteJobRejected,
    RunnerClient,
    new_session_id,
)
from ralph_executor.remote.work_package import (
    WorkPackageError,
    apply_pbi_files,
    build_job,
    job_branch,
    read_pbi_files,
)
from ralph_executor.types import PBI

log = logging.getLogger(__name__)

# Time the runner needs around Claude itself: clone, push, collect files.
SESSION_ALLOWANCE_SECONDS = 180.0
MAX_CONSECUTIVE_POLL_FAILURES = 3

_IDENT_RE = re.compile(r"(?P<name>.+) <(?P<email>[^<>]+)> \d+ [+-]\d{4}")


class _SessionLost(Exception):
    """The job started but its result can no longer be obtained."""


@dataclass(frozen=True)
class _Verdict:
    """How a session ended, before it is dressed up as a ``SessionResult``."""

    exit_code: int
    stderr: str
    claude_failed: bool = False


def _refuse_unpushed_commits(worktree: Path) -> None:
    """The runner clones from origin, so commits that exist only here would be lost."""
    count = _run_git(
        worktree, "rev-list", "--count", "HEAD", "--not", "--remotes=origin"
    ).stdout.strip()
    if count != "0":
        raise WorkPackageError(f"{count} local commit(s) in {worktree} are on no origin ref")


def _git_identity(worktree: Path) -> tuple[str, str]:
    """Return the (name, email) git would put on a commit made in ``worktree``."""
    try:
        ident = _run_git(worktree, "var", "GIT_AUTHOR_IDENT").stdout.strip()
    except GitCommandError as exc:
        raise WorkPackageError(f"no git identity: {exc}") from exc
    match = _IDENT_RE.fullmatch(ident)
    if match is None:
        raise WorkPackageError(f"no git identity: cannot parse {ident!r}")
    return match["name"], match["email"]


def _wait_for_result(
    client: RunnerClient,
    job_id: str,
    *,
    progress: list[str],
    interval: float,
    time_limit: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> dict[str, Any] | None:
    """Poll until the job is done, collecting its progress lines in ``progress``."""
    deadline = monotonic() + time_limit
    cursor = 0
    failures = 0
    while True:
        try:
            reply = client.poll(job_id, cursor)
        except RemoteCallFailed as exc:
            failures += 1
            log.warning("poll %d of remote job %s failed: %s", failures, job_id, exc)
            if failures >= MAX_CONSECUTIVE_POLL_FAILURES:
                raise _SessionLost(f"{failures} polls in a row failed, last: {exc}") from exc
        else:
            failures = 0
            cursor = reply.next_cursor
            for line in reply.events:
                log.info("[claude] %s", line)
            progress.extend(reply.events)
            if reply.state == "done":
                return reply.result
            if reply.state == "unknown":
                raise _SessionLost(f"the runner does not know job {job_id}")
        if monotonic() >= deadline:
            raise _SessionLost(f"no result within {time_limit:g}s")
        sleep(interval)


def _find_malformation(result: Mapping[str, Any] | None) -> str | None:
    """Return what makes ``result`` unusable, or None when it can be acted on."""
    if result is None:
        return "no result"
    error = result.get("runner_error")
    if error is None:
        claude = result.get("claude")
        # ``type(...) is int``: a bool is an int too.
        if not isinstance(claude, dict) or type(claude.get("exit_code")) is not int:
            return f"claude={claude!r}"
    elif not (
        isinstance(error, dict)
        and isinstance(error.get("stage"), str)
        and isinstance(error.get("message"), str)
    ):
        return f"runner_error={error!r}"
    files = result.get("pbi_files")
    if files is not None and not (
        isinstance(files, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in files.items())
    ):
        return "pbi_files is not a mapping of text to text"
    return None


def _judge(result: Mapping[str, Any], *, session_timeout: int) -> _Verdict:
    """Map a well-formed runner result onto an exit code and stderr."""
    claude = result.get("claude")
    tail = claude.get("stderr_tail") if isinstance(claude, dict) else None
    stderr = tail if isinstance(tail, str) else ""
    error = result.get("runner_error")
    if error is not None:
        return _Verdict(
            1, _append(stderr, f"runner failed at {error['stage']}: {error['message']}")
        )
    assert isinstance(claude, dict)  # guaranteed by _find_malformation
    if claude.get("killed") == "timeout":
        notice = f"[ralph] claude session exceeded {session_timeout}s and was killed"
        return _Verdict(-1, _append(stderr, notice), claude_failed=True)
    exit_code: int = claude["exit_code"]
    return _Verdict(exit_code, stderr, claude_failed=exit_code != 0)


def _append(text: str, line: str) -> str:
    return f"{text}\n{line}" if text else line


def _log_session_facts(pbi: PBI, result: Mapping[str, Any]) -> None:
    """Log what the runner reports about the session; nothing is decided from it."""
    claude = result.get("claude")
    if isinstance(claude, dict):
        log.info(
            "remote session for PBI %s: turns=%s cost_usd=%s compactions=%s",
            pbi.id,
            claude.get("num_turns"),
            claude.get("cost_usd"),
            claude.get("compactions"),
        )
    git = result.get("git")
    if not isinstance(git, dict):
        return
    if uncommitted := git.get("uncommitted"):
        log.warning("remote session for PBI %s left uncommitted files: %s", pbi.id, uncommitted)
    if stray_head := git.get("stray_head"):
        log.warning(
            "remote session for PBI %s ended with HEAD at %s, not at the tip of the job branch; "
            "the runner did not push commits that are only there",
            pbi.id,
            stray_head,
        )


def _take_result(
    cfg: ExecutorConfig,
    pbi: PBI,
    *,
    pbi_dir: Path,
    sent: Mapping[str, str],
    result: Mapping[str, Any] | None,
) -> _Verdict:
    """Check the runner's result, write the PBI files back and judge the session."""
    problem = _find_malformation(result)
    if result is None or problem is not None:
        return _Verdict(1, f"malformed result from the runner: {problem}"[:1000])
    _log_session_facts(pbi, result)
    verdict = _judge(result, session_timeout=cfg.claude_session_timeout_seconds)
    returned = result.get("pbi_files")
    if returned is None:
        log.warning("remote session for PBI %s returned no PBI files", pbi.id)
        return verdict
    try:
        apply_pbi_files(pbi_dir, sent=sent, returned=returned)
    except WorkPackageError as exc:
        return _Verdict(1, _append(verdict.stderr, str(exc)))
    return verdict


def _stop(client: RunnerClient) -> None:
    """Stop the runtime session without letting a failure hide how the session ended."""
    try:
        client.stop()
    except Exception as exc:
        log.warning("could not stop the remote session: %s: %s", type(exc).__name__, exc)


def _sync_worktree(worktree: Path, branch: str) -> None:
    """Fast-forward ``worktree`` to what the runner pushed, if it is on that branch."""
    try:
        fetch(worktree)
        if current_branch(worktree) == branch and is_branch_remote(worktree, branch):
            _run_git(worktree, "merge", "--ff-only", f"origin/{branch}")
    except (GitCommandError, OSError) as exc:
        log.warning("could not fast-forward %s to origin/%s: %s", worktree, branch, exc)


def run_remote_session(
    cfg: ExecutorConfig,
    pbi: PBI,
    *,
    worktree: Path,
    pbi_dir: Path,
    standing_prompt: str,
    job_env: Mapping[str, str],
    client: RunnerClient | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> SessionResult:
    """Run one Claude session for ``pbi`` on the remote runner.

    Raises ``RemoteUnavailable`` when the job could not be started. Once a
    client exists its session is stopped however this function ends.
    """
    started = monotonic()
    progress: list[str] = []

    def finish(verdict: _Verdict) -> SessionResult:
        if verdict.exit_code != 0:
            log.warning(
                "remote session for PBI %s ended with exit code %d: %s",
                pbi.id,
                verdict.exit_code,
                verdict.stderr,
            )
        return SessionResult(
            stdout="\n".join(progress),
            stderr=verdict.stderr,
            exit_code=verdict.exit_code,
            duration_seconds=monotonic() - started,
            claude_failed=verdict.claude_failed,
            # No ARN: autobug can publish what is here, and it names the account.
            command=["agentcore", pbi.id],
            # The job's values win, as they do in a local session's environment.
            env={**os.environ, **job_env},
        )

    try:
        _refuse_unpushed_commits(worktree)
        author_name, author_email = _git_identity(worktree)
        sent = read_pbi_files(pbi_dir)
        branch = job_branch(pbi, pbi_dir)
        job = build_job(
            cfg,
            pbi,
            branch=branch,
            standing_prompt=standing_prompt,
            pbi_files=sent,
            job_env=job_env,
            git_author_name=author_name,
            git_author_email=author_email,
        )
    except (WorkPackageError, GitCommandError, OSError) as exc:
        return finish(_Verdict(1, str(exc)))

    if client is None:
        client = AgentCoreClient(
            runtime_arn=cfg.agentcore_runtime_arn,
            qualifier=cfg.agentcore_qualifier,
            session_id=new_session_id(cfg.instance_id, pbi.id),
        )
    try:
        job_id = client.start(job)
        log.info("remote job %s started for PBI %s on branch %s", job_id, pbi.id, branch)
        result = _wait_for_result(
            client,
            job_id,
            progress=progress,
            interval=cfg.agentcore_poll_interval_seconds,
            time_limit=cfg.claude_session_timeout_seconds + SESSION_ALLOWANCE_SECONDS,
            sleep=sleep,
            monotonic=monotonic,
        )
        verdict = _take_result(cfg, pbi, pbi_dir=pbi_dir, sent=sent, result=result)
    except RemoteJobRejected as exc:
        return finish(_Verdict(1, f"the runner rejected the job: {exc}"))
    except _SessionLost as exc:
        verdict = _Verdict(1, f"remote session lost: {exc}")
    finally:
        _stop(client)
    # A lost session may still have pushed, so it is synced too.
    _sync_worktree(worktree, branch)
    return finish(verdict)
