"""The job ralph sends to the remote runner, and the PBI files that come back.

PBI files are read and written as bytes: text mode would translate line
endings on Windows and the round trip would not be byte-identical.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from ralph_executor.config import ExecutorConfig
from ralph_executor.types import PBI

CONTRACT_VERSION = 1
PROTECTED_PBI_FILES = frozenset({"CLAIM.json", ".ralph-state.json"})
MAX_PBI_FILES_BYTES = 1_000_000
ALLOWED_ENV_NAMES = frozenset(
    {"BASH_MAX_TIMEOUT_MS", "RALPH_AUTOBUG_DEPTH", "BETTER_MEMORY_PROJECT"}
)

# Casefolded: on Windows ``claim.json`` opens ``CLAIM.json``.
_PROTECTED_NAMES = frozenset(name.casefold() for name in PROTECTED_PBI_FILES)
# The sweep writes ``Source branch``; ``samples/`` uses ``Branch``.
_PR_BRANCH_RE = re.compile(r"^- \*\*(?:Source )?[Bb]ranch:\*\*\s*(\S+)\s*$", re.MULTILINE)


class WorkPackageError(Exception):
    """The job cannot be built, or the returned files cannot be applied."""


def _is_protected(relative: str) -> bool:
    return PurePosixPath(relative).name.casefold() in _PROTECTED_NAMES


def _read_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkPackageError(f"cannot read {path} as UTF-8: {exc}") from exc


def read_pbi_files(pbi_dir: Path) -> dict[str, str]:
    """Return ``{posix relative path: content}`` for the unprotected PBI files."""
    if not pbi_dir.is_dir():
        raise WorkPackageError(f"PBI directory {pbi_dir} does not exist")
    files: dict[str, str] = {}
    total = 0
    for path in sorted(pbi_dir.rglob("*")):
        relative = path.relative_to(pbi_dir).as_posix()
        if not path.is_file() or _is_protected(relative):
            continue
        content = _read_text(path)
        total += len(content.encode("utf-8"))
        if total > MAX_PBI_FILES_BYTES:
            raise WorkPackageError(
                f"PBI files in {pbi_dir} exceed the limit of {MAX_PBI_FILES_BYTES} bytes"
            )
        files[relative] = content
    return files


def job_branch(pbi: PBI, pbi_dir: Path) -> str:
    """Return the branch the runner works on.

    A PR-feedback PBI pushes to the branch of the PR it answers, named in
    ``PR-LINK.md``; every other PBI (and one without that line) uses
    ``ralph/<id>``.
    """
    pr_link = pbi_dir / "PR-LINK.md"
    if pbi.type == "pr-feedback" and pr_link.is_file():
        match = _PR_BRANCH_RE.search(_read_text(pr_link))
        if match:
            return match.group(1)
    return f"ralph/{pbi.id}"


def build_job(
    cfg: ExecutorConfig,
    pbi: PBI,
    *,
    branch: str,
    standing_prompt: str,
    pbi_files: Mapping[str, str],
    job_env: Mapping[str, str],
    git_author_name: str,
    git_author_email: str,
) -> dict[str, Any]:
    """Return the JSON-serialisable job for one remote session."""
    refused = sorted(set(job_env) - ALLOWED_ENV_NAMES)
    if refused:
        raise WorkPackageError(f"environment variables may not travel in a job: {refused}")
    target = pbi.target_info
    if target is None:
        raise WorkPackageError(f"PBI {pbi.id} has no parsed target_repo")
    if target.host != "github.com":
        raise WorkPackageError(f"remote execution supports github.com only, not {target.host!r}")
    return {
        "contract_version": CONTRACT_VERSION,
        "pbi_id": pbi.id,
        "pbi_type": pbi.type,
        "git_host": "github",
        "target_repo_url": target.clone_url,
        "base_branch": cfg.main_branch,
        "branch": branch,
        "git_token_secret": cfg.agentcore_git_token_secret,
        "gh_owner": target.owner,
        "git_author_name": git_author_name,
        "git_author_email": git_author_email,
        "model": cfg.agentcore_model,
        "small_model": cfg.agentcore_small_model or None,
        "session_timeout_seconds": cfg.claude_session_timeout_seconds,
        "permission_mode": cfg.claude_permission_mode,
        "env": dict(job_env),
        "standing_prompt": standing_prompt,
        "pbi_files": dict(pbi_files),
    }


def _check_returned_path(relative: str) -> None:
    """Reject any path that could name something other than a file in the PBI dir.

    ``:`` covers drive letters and NTFS streams; a trailing dot or space is
    dropped by Windows, which would let ``CLAIM.json.`` open ``CLAIM.json``.
    A Linux file name that is not UTF-8 arrives with lone surrogates, which
    the filesystem calls below would refuse with a ``UnicodeEncodeError``.
    """
    try:
        relative.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise WorkPackageError(f"PBI file path {relative!r} is not valid UTF-8") from exc
    if any(char in relative for char in "\\:\0") or any(
        part in ("", ".", "..") or part.endswith((".", " ")) for part in relative.split("/")
    ):
        raise WorkPackageError(f"unsafe PBI file path {relative!r}")


def _check_returned_target(pbi_dir: Path, relative: str) -> None:
    """Reject a path that the filesystem maps somewhere its name does not show.

    Resolving follows links and expands 8.3 short names, so ``CLAIM~1.JSO``
    is seen as ``CLAIM.json``. A literally protected name passes here: the
    write-back skips it.
    """
    if _is_protected(relative):
        return
    try:
        root = pbi_dir.resolve()
        target = (pbi_dir / relative).resolve()
    except (OSError, RuntimeError) as exc:
        raise WorkPackageError(f"cannot resolve PBI file path {relative!r}: {exc}") from exc
    if root not in target.parents:
        raise WorkPackageError(f"PBI file path {relative!r} resolves outside {pbi_dir}")
    if _is_protected(target.name):
        raise WorkPackageError(f"PBI file path {relative!r} names a protected file")


def apply_pbi_files(pbi_dir: Path, *, sent: Mapping[str, str], returned: Mapping[str, str]) -> None:
    """Make ``pbi_dir`` match what the runner returned.

    Returned files are written; files that were sent but not returned are
    deleted. Protected files are never touched. Every path and content is
    checked before the first change.
    """
    encoded: dict[str, bytes] = {}
    for relative, content in returned.items():
        _check_returned_path(relative)
        _check_returned_target(pbi_dir, relative)
        try:
            encoded[relative] = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise WorkPackageError(f"content of {relative!r} is not valid UTF-8: {exc}") from exc
    try:
        # Deletions first, so a case-only rename survives on Windows.
        for relative in sent.keys() - returned.keys():
            if not _is_protected(relative):
                (pbi_dir / relative).unlink(missing_ok=True)
        for relative, data in encoded.items():
            if not _is_protected(relative):
                path = pbi_dir / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
    except OSError as exc:
        raise WorkPackageError(f"cannot write PBI files in {pbi_dir}: {exc}") from exc
