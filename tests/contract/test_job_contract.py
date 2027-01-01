"""The job ralph builds is accepted by the runner's validator."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ralph_executor import config
from ralph_executor.config import ExecutorConfig
from ralph_executor.remote import work_package
from ralph_executor.remote.work_package import build_job, job_branch, read_pbi_files
from ralph_executor.types import PBI, PBIType
from ralph_executor.url_utils import TargetRepoInfo
from ralph_runner import contract
from ralph_runner.contract import validate_job
from ralph_runner.job import run_job
from tests.executor.conftest import _build_minimal_cfg
from tests.runner.conftest import TOKEN, build_fake_claude, build_origin, raw_job

STANDING_PROMPT = "# Ralph\n\nWork one PBI.\n\n- Read `PBI.md`.\n- Commit your work.\n"


@pytest.fixture(autouse=True)
def _aws_region(monkeypatch: pytest.MonkeyPatch) -> None:
    """The region the runtime gives the container; no test contacts AWS."""
    monkeypatch.setenv("AWS_REGION", "eu-north-1")


@pytest.fixture
def cfg(tmp_path: Path) -> ExecutorConfig:
    return replace(
        _build_minimal_cfg(tmp_path),
        agentcore_git_token_secret="ralph/git-token",
        agentcore_model="eu.example.model-v1:0",
    )


@pytest.mark.parametrize(
    "pbi_type,small_model,branch",
    [
        ("feature", "", "ralph/WI-1"),
        ("bug", "example-small", "ralph/WI-1"),
        ("pr-feedback", "", "ralph/WI-0"),
    ],
)
def test_ralph_job_passes_runner_validation(
    cfg: ExecutorConfig, tmp_path: Path, pbi_type: PBIType, small_model: str, branch: str
) -> None:
    pbi_dir = tmp_path / "WI-1"
    pbi_dir.mkdir()
    (pbi_dir / "PBI.md").write_bytes(b"body\r\n")
    (pbi_dir / "PR-LINK.md").write_bytes(b"- **Source branch:** ralph/WI-0\n")
    when = datetime(2027, 1, 1, tzinfo=UTC)
    pbi = PBI(
        id="WI-1",
        type=pbi_type,
        status="current",
        severity="normal",
        attempts=0,
        created_at=when,
        updated_at=when,
        path=pbi_dir,
        target_info=TargetRepoInfo("github.com", "example", "widgets"),
    )

    job = build_job(
        replace(cfg, agentcore_small_model=small_model),
        pbi,
        branch=job_branch(pbi, pbi_dir),
        standing_prompt=STANDING_PROMPT,
        pbi_files=read_pbi_files(pbi_dir),
        job_env={name: "1" for name in work_package.ALLOWED_ENV_NAMES},
        git_author_name="N",
        git_author_email="e@x",
    )
    parsed = validate_job(json.loads(json.dumps(job)))

    assert parsed.pbi_id == pbi.id
    assert parsed.branch == branch
    assert parsed.small_model == (small_model or None)
    assert parsed.standing_prompt == STANDING_PROMPT
    assert parsed.pbi_files == job["pbi_files"]
    assert parsed.env == job["env"]


def test_constants_agree() -> None:
    assert work_package.CONTRACT_VERSION == contract.CONTRACT_VERSION
    assert work_package.ALLOWED_ENV_NAMES == contract.ALLOWED_ENV_NAMES
    assert contract.PERMISSION_MODES == config._VALID_CLAUDE_PERMISSION_MODES
    assert contract._MAX_SESSION_TIMEOUT_SECONDS == config.MAX_AGENTCORE_SESSION_TIMEOUT_SECONDS
    assert contract._MODEL_RE.pattern == config._AGENTCORE_MODEL_RE.pattern


def test_runner_result_applies_to_ralph_pbi_dir(tmp_path: Path) -> None:
    pbi_dir = tmp_path / "WI-1"
    (pbi_dir / "notes").mkdir(parents=True)
    (pbi_dir / "PBI.md").write_bytes(b"body\r\n")
    (pbi_dir / "HISTORY.md").write_bytes(b"first\r\n")
    (pbi_dir / "notes" / "old.md").write_bytes(b"old")
    (pbi_dir / "CLAIM.json").write_bytes(b"{}")
    origin = build_origin(tmp_path)
    job = validate_job(
        raw_job(origin.url, pbi_files=read_pbi_files(pbi_dir)), allow_local_repo=True
    )
    fake = build_fake_claude(
        tmp_path / "fake_claude.py",
        """
        with open(pbi / "HISTORY.md", "ab") as handle:
            handle.write(b"second")
        (pbi / "STUCK.md").write_bytes(b"stuck")
        (pbi / "notes" / "old.md").unlink()
        finish()
        """,
    )

    result = run_job(job, token=TOKEN, work_root=tmp_path / "work", claude_command=fake)
    returned = json.loads(json.dumps(result))["pbi_files"]
    work_package.apply_pbi_files(pbi_dir, sent=job.pbi_files, returned=returned)

    assert read_pbi_files(pbi_dir) == returned
    assert returned == {"PBI.md": "body\r\n", "HISTORY.md": "first\r\nsecond", "STUCK.md": "stuck"}
    assert (pbi_dir / "CLAIM.json").read_bytes() == b"{}"
