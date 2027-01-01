"""Validate the job a remote caller sends before the runner acts on it.

Every value is untrusted: its type is checked before anything else, and a
pattern must match the whole string (``$`` alone would allow a trailing
newline).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields

CONTRACT_VERSION = 1
ALLOWED_ENV_NAMES = frozenset(
    {"BASH_MAX_TIMEOUT_MS", "RALPH_AUTOBUG_DEPTH", "BETTER_MEMORY_PROJECT"}
)
PERMISSION_MODES = frozenset(
    {"acceptEdits", "auto", "bypassPermissions", "default", "dontAsk", "plan"}
)

_PBI_TYPES = frozenset({"feature", "bug", "pr-feedback"})
_GIT_HOSTS = frozenset({"github"})
_MAX_SESSION_TIMEOUT_SECONDS = 28800

_PBI_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# The lookaheads refuse ``.`` and ``..`` as owner or repository name.
_GITHUB_URL_RE = re.compile(
    r"https://github\.com/(?!\.\.?/)[A-Za-z0-9._-]+/(?!\.\.?(?:\.git)?\Z)[A-Za-z0-9._-]+?(\.git)?"
)
_LOCAL_URL_RE = re.compile(r"file://[^\r\n\0]+")
_BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_MODEL_RE = re.compile(r"[A-Za-z0-9._:/-]+")
_DRIVE_RE = re.compile(r"[A-Za-z]:")


class JobRejected(ValueError):
    """The job does not satisfy the contract; the message names the field."""


@dataclass(frozen=True)
class Job:
    """A validated job."""

    pbi_id: str
    pbi_type: str
    git_host: str
    target_repo_url: str
    base_branch: str
    branch: str
    git_token_secret: str
    gh_owner: str
    git_author_name: str
    git_author_email: str
    model: str
    small_model: str | None
    session_timeout_seconds: int
    permission_mode: str
    env: dict[str, str]
    standing_prompt: str
    pbi_files: dict[str, str]


_KEYS = frozenset({"contract_version"} | {field.name for field in fields(Job)})


def _string(raw: dict[object, object], name: str) -> str:
    value = raw[name]
    if not isinstance(value, str) or not value:
        raise JobRejected(f"{name} must be a non-empty string")
    return value


def _single_line(raw: dict[object, object], name: str) -> str:
    value = _string(raw, name)
    if "\n" in value or "\r" in value:
        raise JobRejected(f"{name} must not contain a newline")
    return value


def _matching(raw: dict[object, object], name: str, pattern: re.Pattern[str]) -> str:
    value = _string(raw, name)
    if not pattern.fullmatch(value):
        raise JobRejected(f"{name} is not in the allowed form")
    return value


def _one_of(raw: dict[object, object], name: str, allowed: frozenset[str]) -> str:
    value = _string(raw, name)
    if value not in allowed:
        raise JobRejected(f"{name} must be one of {sorted(allowed)}")
    return value


def _integer(raw: dict[object, object], name: str, low: int, high: int) -> int:
    value = raw[name]
    # bool is a subclass of int.
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise JobRejected(f"{name} must be an integer from {low} to {high}")
    return value


def _branch(raw: dict[object, object], name: str) -> str:
    value = _matching(raw, name, _BRANCH_RE)
    if ".." in value:
        raise JobRejected(f"{name} must not contain '..'")
    return value


def _repo_url(raw: dict[object, object], name: str, *, allow_local_repo: bool) -> str:
    value = _string(raw, name)
    if _GITHUB_URL_RE.fullmatch(value):
        return value
    if allow_local_repo and _LOCAL_URL_RE.fullmatch(value):
        return value
    raise JobRejected(f"{name} must be an https://github.com/<owner>/<repo> URL")


def _string_map(raw: dict[object, object], name: str) -> dict[str, str]:
    value = raw[name]
    if not isinstance(value, dict):
        raise JobRejected(f"{name} must be an object")
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise JobRejected(f"{name} must map strings to strings (entry {key!r})")
        result[key] = item
    return result


def _env(raw: dict[object, object], name: str) -> dict[str, str]:
    env = _string_map(raw, name)
    refused = sorted(set(env) - ALLOWED_ENV_NAMES)
    if refused:
        raise JobRejected(f"{name} may not set {refused}")
    return env


def _pbi_files(raw: dict[object, object], name: str) -> dict[str, str]:
    files = _string_map(raw, name)
    for path in files:
        # An empty segment also covers a leading slash and an empty path.
        if (
            "\\" in path
            or "\0" in path
            or _DRIVE_RE.match(path)
            or any(part in ("", ".", "..") for part in path.split("/"))
        ):
            raise JobRejected(f"{name} has an unsafe path {path!r}")
    return files


def validate_job(raw: object, *, allow_local_repo: bool = False) -> Job:
    """Return the :class:`Job` for ``raw``, or raise :class:`JobRejected`.

    ``allow_local_repo`` also accepts a ``file://`` repository; tests only.
    """
    if not isinstance(raw, dict):
        raise JobRejected("the job must be a JSON object")
    unknown = sorted(repr(key) for key in raw.keys() - _KEYS)
    if unknown:
        raise JobRejected(f"unknown keys: {', '.join(unknown)}")
    missing = sorted(_KEYS - raw.keys())
    if missing:
        raise JobRejected(f"missing keys: {', '.join(missing)}")

    _integer(raw, "contract_version", CONTRACT_VERSION, CONTRACT_VERSION)
    return Job(
        pbi_id=_matching(raw, "pbi_id", _PBI_ID_RE),
        pbi_type=_one_of(raw, "pbi_type", _PBI_TYPES),
        git_host=_one_of(raw, "git_host", _GIT_HOSTS),
        target_repo_url=_repo_url(raw, "target_repo_url", allow_local_repo=allow_local_repo),
        base_branch=_branch(raw, "base_branch"),
        branch=_branch(raw, "branch"),
        git_token_secret=_single_line(raw, "git_token_secret"),
        gh_owner=_single_line(raw, "gh_owner"),
        git_author_name=_single_line(raw, "git_author_name"),
        git_author_email=_single_line(raw, "git_author_email"),
        model=_matching(raw, "model", _MODEL_RE),
        small_model=(
            None if raw["small_model"] is None else _matching(raw, "small_model", _MODEL_RE)
        ),
        session_timeout_seconds=_integer(
            raw, "session_timeout_seconds", 1, _MAX_SESSION_TIMEOUT_SECONDS
        ),
        permission_mode=_one_of(raw, "permission_mode", PERMISSION_MODES),
        env=_env(raw, "env"),
        standing_prompt=_string(raw, "standing_prompt"),
        pbi_files=_pbi_files(raw, "pbi_files"),
    )
