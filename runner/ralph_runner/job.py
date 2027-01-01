"""Run one validated job from clone to clean-up and build its result."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ralph_runner import gitops
from ralph_runner.claude_run import run_claude
from ralph_runner.contract import Job
from ralph_runner.gitops import GitError, redact

log = logging.getLogger(__name__)


class _StageFailed(Exception):
    """A named stage of the job failed."""

    def __init__(self, stage: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage


def run_job(
    job: Job,
    *,
    token: str,
    work_root: Path,
    claude_command: Sequence[str] = ("claude",),
    on_event: Callable[[str], None] = lambda _line: None,
) -> dict[str, Any]:
    """Run ``job`` and return its result; a failed job is a result, not an exception.

    The result always has the keys ``claude``, ``git``, ``pbi_files`` and
    ``runner_error``; a part the job did not reach is None.
    """
    result: dict[str, Any] = {"claude": None, "git": None, "pbi_files": None, "runner_error": None}
    job_dir: Path | None = None
    try:
        work_root.mkdir(parents=True, exist_ok=True)
        # Absolute: git and Claude run in another working directory.
        job_dir = Path(tempfile.mkdtemp(prefix="job-", dir=work_root.resolve()))
        _execute(job, result, job_dir, token, claude_command, on_event)
    except _StageFailed as exc:
        result["runner_error"] = {"stage": exc.stage, "message": str(exc)}
    except Exception as exc:
        result["runner_error"] = {"stage": "internal", "message": f"{type(exc).__name__}: {exc}"}
    finally:
        if job_dir is not None:
            _remove_tree(job_dir)
    redacted: dict[str, Any] = _redact_all(result, token)
    return redacted


def _execute(
    job: Job,
    result: dict[str, Any],
    job_dir: Path,
    token: str,
    claude_command: Sequence[str],
    on_event: Callable[[str], None],
) -> None:
    """Fill ``result`` step by step, so a failure keeps what came before it."""
    pbi_dir = job_dir / "pbi" / job.pbi_id
    standing_path = job_dir / f"standing-prompt-{job.pbi_id}.md"
    _write_pbi_files(pbi_dir, job.pbi_files)
    try:
        standing_path.write_bytes(job.standing_prompt.encode("utf-8"))
        _run_session(job, result, job_dir, pbi_dir, standing_path, token, claude_command, on_event)
    except Exception:
        # The failure in flight matters more than one while reading the files.
        with contextlib.suppress(Exception):
            result["pbi_files"] = _read_pbi_files(pbi_dir)
        raise
    result["pbi_files"] = _read_pbi_files(pbi_dir)


def _run_session(
    job: Job,
    result: dict[str, Any],
    job_dir: Path,
    pbi_dir: Path,
    standing_path: Path,
    token: str,
    claude_command: Sequence[str],
    on_event: Callable[[str], None],
) -> None:
    if job.branch == job.base_branch:
        raise _StageFailed("checkout", f"the job branch equals the base branch {job.base_branch!r}")
    clone = job_dir / "repo"
    env = gitops.git_env(
        os.environ,
        token=token,
        author_name=job.git_author_name,
        author_email=job.git_author_email,
        askpass_path=job_dir / "askpass.sh",
    )

    try:
        gitops.clone_base(job.target_repo_url, base_branch=job.base_branch, clone=clone, env=env)
    except GitError as exc:
        raise _StageFailed("clone", str(exc)) from exc
    report: dict[str, Any] = {
        "branch": job.branch,
        "resumed": False,
        "start_sha": None,
        "head_sha": None,
        "remote_sha": None,
        "pushed_by": None,
        "commits": [],
        "uncommitted": [],
        "stray_head": None,
    }
    result["git"] = report

    try:
        report["resumed"] = gitops.checkout_job_branch(clone, job.branch, env=env)
        report["start_sha"] = gitops.branch_sha(clone, job.branch, env=env)
    except GitError as exc:
        raise _StageFailed("checkout", str(exc)) from exc

    run = run_claude(
        job,
        clone=clone,
        pbi_dir=pbi_dir,
        standing_path=standing_path,
        env=env,
        claude_command=claude_command,
        on_event=on_event,
    )
    result["claude"] = asdict(run)

    try:
        _push_what_is_left(job.branch, report, clone, env)
    except GitError as exc:
        _list_changes(report, clone, env)
        _report_stray_head(report, clone, env, on_event)
        raise _StageFailed("push", str(exc)) from exc
    _list_changes(report, clone, env)
    _report_stray_head(report, clone, env, on_event)


def _push_what_is_left(
    branch: str, report: dict[str, Any], clone: Path, env: dict[str, str]
) -> None:
    """Make sure the job branch's commits are on the origin."""
    head = report["head_sha"] = gitops.branch_sha(clone, branch, env=env)
    remote = report["remote_sha"] = gitops.remote_sha(clone, branch, env=env)
    if remote is None and head == report["start_sha"]:
        report["pushed_by"] = "nothing to push"
    elif remote is not None and gitops.origin_contains(clone, branch, remote, head, env=env):
        report["pushed_by"] = "claude"
    else:
        gitops.push_branch(clone, branch, env=env)
        report["pushed_by"] = "runner"
        report["remote_sha"] = head


def _list_changes(report: dict[str, Any], clone: Path, env: dict[str, str]) -> None:
    """Add the commit and uncommitted-file lists; one that git cannot give is None.

    They only inform, so a failure here is logged and changes nothing else.
    """
    # The origin can be ahead of the local branch when Claude did the pushing.
    end = report["remote_sha"] if report["pushed_by"] == "claude" else report["head_sha"]
    report["commits"] = report["uncommitted"] = None
    try:
        if end is not None:
            report["commits"] = gitops.commits_since(clone, report["start_sha"], end, env=env)
    except (GitError, OSError) as exc:
        log.warning("could not list the commits: %s", exc)
    try:
        report["uncommitted"] = gitops.uncommitted_files(clone, env=env)
    except (GitError, OSError) as exc:
        log.warning("could not list the uncommitted files: %s", exc)


def _report_stray_head(
    report: dict[str, Any], clone: Path, env: dict[str, str], on_event: Callable[[str], None]
) -> None:
    """Say so when Claude ended off the job branch: what it committed there is not pushed.

    The job branch's tip is the local one or the origin's, since Claude can
    push without moving the local branch. This only informs, like
    :func:`_list_changes`.
    """
    try:
        head = gitops.head_sha(clone, env=env)
        if head in (report["head_sha"], report["remote_sha"]):
            return
        report["stray_head"] = head
        tips = [report[name] for name in ("start_sha", "head_sha", "remote_sha") if report[name]]
        count = gitops.count_commits_missing_from(clone, head, tips, env=env)
    except (GitError, OSError) as exc:
        log.warning("could not compare HEAD with the job branch: %s", exc)
        return
    on_event(
        f"runner: HEAD is at {head[:7]}, not at the tip of {report['branch']}; "
        f"{count} commit(s) there are not on the job branch and are not pushed"
    )


def _write_pbi_files(pbi_dir: Path, files: dict[str, str]) -> None:
    """Write bytes: text mode could change line endings."""
    pbi_dir.mkdir(parents=True)
    for relative, content in files.items():
        path = pbi_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))


def _read_pbi_files(pbi_dir: Path) -> dict[str, str]:
    """Return the regular files below ``pbi_dir``; links are not followed.

    A missing directory is an error: an empty answer would make the caller
    delete its own copies.
    """
    if not pbi_dir.is_dir():
        raise FileNotFoundError("the PBI directory no longer exists")
    return {
        path.relative_to(pbi_dir).as_posix(): path.read_bytes().decode("utf-8", errors="replace")
        for path in sorted(pbi_dir.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


def _redact_all(value: Any, token: str) -> Any:
    if isinstance(value, str):
        return redact(value, token)
    if isinstance(value, list):
        return [_redact_all(item, token) for item in value]
    if isinstance(value, dict):
        return {_redact_all(key, token): _redact_all(item, token) for key, item in value.items()}
    return value


def _remove_tree(root: Path) -> None:
    """Delete ``root``, read-only files and directories included."""

    def make_writable_and_retry(
        function: Callable[..., Any], path: str, error: BaseException
    ) -> None:
        if function not in (os.unlink, os.rmdir):
            return
        try:
            os.chmod(os.path.dirname(path), 0o700)
            if not os.path.islink(path):
                os.chmod(path, 0o700)
            function(path)
        except OSError as exc:
            log.warning("could not remove %s: %s", path, exc)

    # The image's python3 is 3.11, which has only ``onerror``.
    if sys.version_info >= (3, 12):  # noqa: UP036
        shutil.rmtree(root, onexc=make_writable_and_retry)
    else:
        shutil.rmtree(
            root,
            onerror=lambda function, path, info: make_writable_and_retry(function, path, info[1]),
        )
