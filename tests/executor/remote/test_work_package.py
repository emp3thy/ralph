"""Tests for the job format ralph sends to the remote runner."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ralph_executor.config import ExecutorConfig
from ralph_executor.remote.work_package import (
    ALLOWED_ENV_NAMES,
    CONTRACT_VERSION,
    MAX_PBI_FILES_BYTES,
    PROTECTED_PBI_FILES,
    WorkPackageError,
    apply_pbi_files,
    build_job,
    job_branch,
    read_pbi_files,
)
from ralph_executor.types import PBI, PBIType
from ralph_executor.url_utils import TargetRepoInfo
from tests.executor.conftest import _build_minimal_cfg


@pytest.fixture
def pbi_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "WI-1"
    directory.mkdir()
    return directory


@pytest.fixture
def cfg(tmp_path: Path) -> ExecutorConfig:
    return replace(
        _build_minimal_cfg(tmp_path),
        agentcore_git_token_secret="ralph/git-token",
        agentcore_model="example-model",
        claude_session_timeout_seconds=1234,
        claude_permission_mode="acceptEdits",
        main_branch="trunk",
    )


def _pbi(
    path: Path,
    *,
    pbi_type: PBIType = "feature",
    target_info: TargetRepoInfo | None = None,
) -> PBI:
    when = datetime(2027, 1, 1, tzinfo=UTC)
    return PBI(
        id="WI-1",
        type=pbi_type,
        status="current",
        severity="normal",
        attempts=0,
        created_at=when,
        updated_at=when,
        path=path,
        target_info=target_info,
    )


@pytest.fixture
def pbi(pbi_dir: Path) -> PBI:
    return _pbi(pbi_dir, target_info=TargetRepoInfo("github.com", "example", "widgets"))


def _write(directory: Path, name: str, data: bytes) -> None:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _build(cfg: ExecutorConfig, pbi: PBI, job_env: Mapping[str, str]) -> dict[str, Any]:
    return build_job(
        cfg,
        pbi,
        branch="ralph/WI-1",
        standing_prompt="P",
        pbi_files={"PBI.md": "x"},
        job_env=job_env,
        git_author_name="N",
        git_author_email="e@x",
    )


def test_constants() -> None:
    assert CONTRACT_VERSION == 1
    assert frozenset({"CLAIM.json", ".ralph-state.json"}) == PROTECTED_PBI_FILES
    assert MAX_PBI_FILES_BYTES == 1_000_000
    assert (
        frozenset({"BASH_MAX_TIMEOUT_MS", "RALPH_AUTOBUG_DEPTH", "BETTER_MEMORY_PROJECT"})
        == ALLOWED_ENV_NAMES
    )


def test_read_skips_protected_and_uses_posix_relative_paths(pbi_dir: Path) -> None:
    _write(pbi_dir, "PBI.md", b"pbi")
    _write(pbi_dir, "HISTORY.md", b"history")
    _write(pbi_dir, "CLAIM.json", b"{}")
    _write(pbi_dir, ".ralph-state.json", b"{}")
    _write(pbi_dir, "notes/extra.md", b"extra")

    assert read_pbi_files(pbi_dir) == {
        "PBI.md": "pbi",
        "HISTORY.md": "history",
        "notes/extra.md": "extra",
    }


def test_read_rejects_non_utf8(pbi_dir: Path) -> None:
    _write(pbi_dir, "blob.bin", b"\xff\xfe\x00")

    with pytest.raises(WorkPackageError, match="blob.bin"):
        read_pbi_files(pbi_dir)


def test_read_rejects_over_one_megabyte(pbi_dir: Path) -> None:
    _write(pbi_dir, "a.md", b"a" * 600_000)
    _write(pbi_dir, "b.md", b"b" * 500_000)

    with pytest.raises(WorkPackageError, match="1000000"):
        read_pbi_files(pbi_dir)


def test_read_allows_exactly_one_megabyte(pbi_dir: Path) -> None:
    _write(pbi_dir, "a.md", b"a" * 1_000_000)

    assert len(read_pbi_files(pbi_dir)["a.md"]) == 1_000_000


def test_read_missing_directory_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(WorkPackageError, match="gone"):
        read_pbi_files(tmp_path / "gone")


def test_crlf_round_trips_byte_identical(pbi_dir: Path) -> None:
    _write(pbi_dir, "PBI.md", b"line one\r\nline two\r\n")

    files = read_pbi_files(pbi_dir)
    assert files["PBI.md"] == "line one\r\nline two\r\n"

    apply_pbi_files(pbi_dir, sent=files, returned=files)

    assert (pbi_dir / "PBI.md").read_bytes() == b"line one\r\nline two\r\n"


@pytest.mark.parametrize("pbi_type", ["feature", "bug"])
def test_branch_is_ralph_slash_id_for_feature_and_bug(pbi_dir: Path, pbi_type: PBIType) -> None:
    _write(pbi_dir, "PR-LINK.md", b"- **Branch:** ralph/WI-1234\n")

    assert job_branch(_pbi(pbi_dir, pbi_type=pbi_type), pbi_dir) == "ralph/WI-1"


@pytest.mark.parametrize(
    "content",
    [
        b"# PR link\n\n- **PR ID:** 7\n- **Branch:** ralph/WI-1234\n- **Target branch:** main\n",
        b"# PR link\r\n\r\n- **Branch:** ralph/WI-1234\r\n- **Target branch:** main\r\n",
        # The shape ``sweep.feedback_pbi`` writes.
        b"# PR link\n\n- **Source branch:** ralph/WI-1234\n- **Target branch:** main\n",
    ],
)
def test_pr_feedback_branch_comes_from_pr_link(pbi_dir: Path, content: bytes) -> None:
    _write(pbi_dir, "PR-LINK.md", content)

    assert job_branch(_pbi(pbi_dir, pbi_type="pr-feedback"), pbi_dir) == "ralph/WI-1234"


def test_pr_feedback_without_pr_link_falls_back(pbi_dir: Path) -> None:
    assert job_branch(_pbi(pbi_dir, pbi_type="pr-feedback"), pbi_dir) == "ralph/WI-1"


def test_pr_feedback_without_branch_line_falls_back(pbi_dir: Path) -> None:
    _write(pbi_dir, "PR-LINK.md", b"- **Target branch:** main\n")

    assert job_branch(_pbi(pbi_dir, pbi_type="pr-feedback"), pbi_dir) == "ralph/WI-1"


def test_pr_feedback_unreadable_pr_link_is_an_error(pbi_dir: Path) -> None:
    _write(pbi_dir, "PR-LINK.md", b"\xff\xfe\x00")

    with pytest.raises(WorkPackageError, match="PR-LINK.md"):
        job_branch(_pbi(pbi_dir, pbi_type="pr-feedback"), pbi_dir)


def test_build_job_fields(cfg: ExecutorConfig, pbi: PBI) -> None:
    job = _build(cfg, pbi, {"BASH_MAX_TIMEOUT_MS": "900000"})

    assert job == {
        "contract_version": 1,
        "pbi_id": "WI-1",
        "pbi_type": "feature",
        "git_host": "github",
        "target_repo_url": "https://github.com/example/widgets.git",
        "base_branch": "trunk",
        "branch": "ralph/WI-1",
        "git_token_secret": "ralph/git-token",
        "gh_owner": "example",
        "git_author_name": "N",
        "git_author_email": "e@x",
        "model": "example-model",
        "small_model": None,
        "session_timeout_seconds": 1234,
        "permission_mode": "acceptEdits",
        "env": {"BASH_MAX_TIMEOUT_MS": "900000"},
        "standing_prompt": "P",
        "pbi_files": {"PBI.md": "x"},
    }


def test_build_job_passes_small_model(cfg: ExecutorConfig, pbi: PBI) -> None:
    job = _build(replace(cfg, agentcore_small_model="small"), pbi, {})

    assert job["small_model"] == "small"


def test_build_job_rejects_env_outside_allowlist(cfg: ExecutorConfig, pbi: PBI) -> None:
    with pytest.raises(WorkPackageError, match="PATH"):
        _build(cfg, pbi, {"PATH": "x"})


def test_build_job_rejects_non_github_host(cfg: ExecutorConfig, pbi_dir: Path) -> None:
    ado = _pbi(pbi_dir, target_info=TargetRepoInfo("dev.azure.com", "example", "widgets"))

    with pytest.raises(WorkPackageError, match="dev.azure.com"):
        _build(cfg, ado, {})


def test_build_job_requires_target_info(cfg: ExecutorConfig, pbi_dir: Path) -> None:
    with pytest.raises(WorkPackageError, match="WI-1"):
        _build(cfg, _pbi(pbi_dir), {})


def test_apply_writes_creates_and_deletes(pbi_dir: Path) -> None:
    _write(pbi_dir, "PBI.md", b"old")
    _write(pbi_dir, "STUCK.md", b"stuck")

    apply_pbi_files(
        pbi_dir,
        sent={"PBI.md": "old", "STUCK.md": "stuck"},
        returned={"PBI.md": "new", "HISTORY.md": "h", "notes/extra.md": "e"},
    )

    assert _snapshot(pbi_dir) == {"PBI.md": b"new", "HISTORY.md": b"h", "notes/extra.md": b"e"}


def test_apply_tolerates_a_file_already_deleted(pbi_dir: Path) -> None:
    apply_pbi_files(pbi_dir, sent={"STUCK.md": "stuck"}, returned={})

    assert _snapshot(pbi_dir) == {}


@pytest.mark.parametrize("name", ["CLAIM.json", "claim.json", ".ralph-state.json"])
def test_apply_never_touches_protected(pbi_dir: Path, name: str) -> None:
    _write(pbi_dir, "CLAIM.json", b"claim")
    _write(pbi_dir, ".ralph-state.json", b"state")

    apply_pbi_files(pbi_dir, sent={"CLAIM.json": "claim"}, returned={name: "overwritten"})

    assert _snapshot(pbi_dir) == {"CLAIM.json": b"claim", ".ralph-state.json": b"state"}


@pytest.mark.parametrize(
    "bad",
    [
        "../x.md",
        "/abs.md",
        "a/../../x.md",
        "C:\\x.md",
        "C:/x.md",
        "a\\b.md",
        "",
        "a//b.md",
        "./x.md",
        "CLAIM.json.",
        "CLAIM.json ",
        "CLAIM.json::$DATA",
        "bad-\udcff.md",  # how Linux shows a file name that is not UTF-8
        "x\0.md",
    ],
)
def test_apply_rejects_paths_outside_the_pbi_dir(pbi_dir: Path, bad: str) -> None:
    _write(pbi_dir, "PBI.md", b"old")
    _write(pbi_dir, "STUCK.md", b"stuck")
    before = _snapshot(pbi_dir.parent)

    with pytest.raises(WorkPackageError):
        apply_pbi_files(
            pbi_dir,
            sent={"PBI.md": "old", "STUCK.md": "stuck"},
            returned={"PBI.md": "new", bad: "evil"},
        )

    assert _snapshot(pbi_dir.parent) == before


def _short_name(path: Path) -> str:
    """Return the 8.3 alias of ``path``'s name, or skip when it has none."""
    if sys.platform != "win32":
        pytest.skip("8.3 short names exist only on Windows")
    else:
        import ctypes

        buffer = ctypes.create_unicode_buffer(1024)
        length = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
        short = Path(buffer.value).name if 0 < length < len(buffer) else ""
        if not short or short.casefold() == path.name.casefold():
            pytest.skip("this volume has no 8.3 short name for the file")
        return short


@pytest.mark.parametrize("name", ["CLAIM.json", ".ralph-state.json"])
def test_apply_rejects_short_name_of_a_protected_file(pbi_dir: Path, name: str) -> None:
    _write(pbi_dir, name, b"protected")
    _write(pbi_dir, "PBI.md", b"old")
    alias = _short_name(pbi_dir / name)

    with pytest.raises(WorkPackageError, match="protected"):
        apply_pbi_files(
            pbi_dir,
            sent={"PBI.md": "old"},
            returned={"new.md": "n", alias: "evil"},
        )

    assert _snapshot(pbi_dir) == {name: b"protected", "PBI.md": b"old"}


def _link_directory(link: Path, target: Path) -> None:
    """A junction on Windows, which unlike a symlink needs no privilege."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_apply_rejects_a_path_that_resolves_outside(pbi_dir: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    _link_directory(pbi_dir / "link", outside)
    _write(pbi_dir, "PBI.md", b"old")

    with pytest.raises(WorkPackageError, match="outside"):
        apply_pbi_files(
            pbi_dir,
            sent={"PBI.md": "old"},
            returned={"new.md": "n", "link/x.md": "evil"},
        )

    assert list(outside.iterdir()) == []
    assert (pbi_dir / "PBI.md").read_bytes() == b"old"
    assert not (pbi_dir / "new.md").exists()


def test_apply_rejects_unencodable_text_before_writing(pbi_dir: Path) -> None:
    _write(pbi_dir, "PBI.md", b"old")

    with pytest.raises(WorkPackageError, match="bad.md"):
        apply_pbi_files(
            pbi_dir,
            sent={"PBI.md": "old"},
            returned={"PBI.md": "new", "bad.md": "\ud800"},
        )

    assert _snapshot(pbi_dir) == {"PBI.md": b"old"}


def test_apply_reports_a_write_failure_as_work_package_error(pbi_dir: Path) -> None:
    _write(pbi_dir, "PBI.md", b"old")

    with pytest.raises(WorkPackageError, match="PBI.md"):
        apply_pbi_files(
            pbi_dir,
            sent={"PBI.md": "old"},
            returned={"PBI.md": "old", "PBI.md/child.md": "x"},
        )
