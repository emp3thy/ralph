"""Tests for the runner's validation of the job a remote caller sends."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

import pytest

from ralph_runner.contract import JobRejected, validate_job


def _job(**overrides: object) -> dict[str, Any]:
    job: dict[str, Any] = {
        "contract_version": 1,
        "pbi_id": "WI-1",
        "pbi_type": "feature",
        "git_host": "github",
        "target_repo_url": "https://github.com/example/widgets.git",
        "base_branch": "main",
        "branch": "ralph/WI-1",
        "git_token_secret": "ralph/git-token",
        "gh_owner": "example",
        "git_author_name": "Ralph Runner",
        "git_author_email": "ralph@example.invalid",
        "model": "eu.example.model-v1:0",
        "small_model": "example-small",
        "session_timeout_seconds": 3600,
        "permission_mode": "acceptEdits",
        "env": {"BASH_MAX_TIMEOUT_MS": "900000"},
        "standing_prompt": "# Standing prompt",
        "pbi_files": {"PBI.md": "body\r\n", "notes/a.md": ""},
    }
    job.update(overrides)
    return job


def test_valid_job_is_accepted() -> None:
    raw = _job()
    expected = {key: value for key, value in raw.items() if key != "contract_version"}
    assert asdict(validate_job(raw)) == expected


def test_small_model_may_be_null() -> None:
    assert validate_job(_job(small_model=None)).small_model is None


def test_multi_line_standing_prompt_is_accepted() -> None:
    prompt = "# Ralph\r\n\n- one\n- two\n" * 500
    assert validate_job(_job(standing_prompt=prompt)).standing_prompt == prompt


@pytest.mark.parametrize(
    "field,value",
    [
        ("pbi_type", "bug"),
        ("pbi_type", "pr-feedback"),
        ("branch", "feature/other-than-the-pbi-id"),
        ("target_repo_url", "https://github.com/a.b/c_d-e"),
        ("session_timeout_seconds", 1),
        ("session_timeout_seconds", 28800),
        ("env", {}),
    ],
)
def test_allowed_variants(field: str, value: object) -> None:
    assert getattr(validate_job(_job(**{field: value})), field) == value


@pytest.mark.parametrize(
    "field,value",
    [
        ("contract_version", 2),
        ("contract_version", True),
        ("contract_version", 1.0),
        ("contract_version", "1"),
        ("pbi_id", "../x"),
        ("pbi_id", "a b"),
        ("pbi_id", "WI-1\n"),
        ("pbi_id", "a" * 129),
        ("pbi_id", 5),
        ("pbi_type", "chore"),
        ("pbi_type", ["feature"]),
        ("git_host", "ado"),
        ("git_host", None),
        ("target_repo_url", "https://evil.example/x/y"),
        ("target_repo_url", "https://github.com/a/b/../../c"),
        ("target_repo_url", "https://github.com/a/.."),
        ("target_repo_url", "https://github.com/../b"),
        ("target_repo_url", "https://github.com/a/b\n"),
        ("target_repo_url", "file:///tmp/x"),
        ("target_repo_url", None),
        ("branch", "-x"),
        ("branch", "a..b"),
        ("branch", "a b"),
        ("branch", "a\n"),
        ("branch", 5),
        ("base_branch", ""),
        ("session_timeout_seconds", 0),
        ("session_timeout_seconds", 28801),
        ("session_timeout_seconds", "60"),
        ("session_timeout_seconds", True),
        ("session_timeout_seconds", 60.0),
        ("permission_mode", "yolo"),
        ("permission_mode", {}),
        ("model", "a b"),
        ("model", None),
        ("small_model", ""),
        ("small_model", 5),
        ("env", {"PATH": "/x"}),
        ("env", {"BASH_MAX_TIMEOUT_MS": 5}),
        ("env", {5: "x"}),
        ("env", []),
        ("pbi_files", {"../x": "y"}),
        ("pbi_files", {"/abs": "y"}),
        ("pbi_files", {"a\\b": "y"}),
        ("pbi_files", {"C:/x": "y"}),
        ("pbi_files", {"c:x": "y"}),
        ("pbi_files", {"a//b": "y"}),
        ("pbi_files", {"a/": "y"}),
        ("pbi_files", {"./a": "y"}),
        ("pbi_files", {"": "y"}),
        ("pbi_files", {"a\0b": "y"}),
        ("pbi_files", {5: "y"}),
        ("pbi_files", {"PBI.md": 5}),
        ("pbi_files", None),
        ("standing_prompt", ""),
        ("standing_prompt", 5),
        ("git_token_secret", "a\nb"),
        ("gh_owner", "a\rb"),
        ("git_author_name", "a\nb"),
        ("git_author_email", ""),
        ("git_author_email", b"e@x"),
    ],
)
def test_rejections(field: str, value: object) -> None:
    with pytest.raises(JobRejected, match=field):
        validate_job(_job(**{field: value}))


def test_unknown_key_is_rejected() -> None:
    with pytest.raises(JobRejected, match="shell"):
        validate_job(_job(shell="sh"))


def test_unknown_keys_of_mixed_types_are_rejected() -> None:
    raw: dict[object, object] = {key: value for key, value in _job().items()}
    raw.update({"shell": "sh", 5: "x"})
    with pytest.raises(JobRejected, match="shell"):
        validate_job(raw)


@pytest.mark.parametrize("field", sorted(_job()))
def test_missing_key_is_rejected(field: str) -> None:
    raw = _job()
    del raw[field]
    with pytest.raises(JobRejected, match=field):
        validate_job(raw)


@pytest.mark.parametrize("raw", [[], None, "job", 5])
def test_non_object_is_rejected(raw: object) -> None:
    with pytest.raises(JobRejected, match="object"):
        validate_job(raw)


def test_local_repo_only_when_allowed() -> None:
    raw = _job(target_repo_url="file:///tmp/remote.git")
    with pytest.raises(JobRejected, match="target_repo_url"):
        validate_job(raw)
    assert validate_job(raw, allow_local_repo=True).target_repo_url == "file:///tmp/remote.git"
    with pytest.raises(JobRejected, match="target_repo_url"):
        validate_job(_job(target_repo_url="ssh://host/x"), allow_local_repo=True)
