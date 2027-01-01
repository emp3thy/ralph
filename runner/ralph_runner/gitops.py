"""Git for one job: the environment, the clone, the job branch, the push.

The token reaches git through the askpass script's environment only; it is
never part of a URL, a command line, or git config.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

TOKEN_ENV_NAME = "RALPH_GIT_TOKEN"

_ASKPASS_SCRIPT = f"""#!/bin/sh
case "$1" in
  Username*) echo x-access-token ;;
  *) echo "${TOKEN_ENV_NAME}" ;;
esac
"""
_TRANSFER_TIMEOUT_SECONDS = 300
_QUERY_TIMEOUT_SECONDS = 60
_ERROR_MAX_CHARS = 2000


class GitError(Exception):
    """A git command failed; the message is already free of the token."""


def redact(text: str, token: str) -> str:
    """Return ``text`` with the token replaced.

    Call it before shortening a text: a token cut in half no longer matches.
    """
    if not token:
        return text
    # The second form is the token as it appears inside a JSON document.
    for form in (token, json.dumps(token)[1:-1]):
        text = text.replace(form, "***")
    return text


def git_env(
    base: Mapping[str, str],
    *,
    token: str,
    author_name: str,
    author_email: str,
    askpass_path: Path,
) -> dict[str, str]:
    """Write the askpass script and return the environment for git, ``gh`` and Claude."""
    # Bytes: a carriage return would break the script.
    askpass_path.write_bytes(_ASKPASS_SCRIPT.encode("ascii"))
    askpass_path.chmod(0o700)
    return {
        **base,
        "GIT_ASKPASS": str(askpass_path),
        TOKEN_ENV_NAME: token,
        "GH_TOKEN": token,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
    }


def _git(
    *args: str, cwd: Path, env: Mapping[str, str], timeout: int = _QUERY_TIMEOUT_SECONDS
) -> str:
    """Run git and return its standard output, or raise :class:`GitError`."""
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise GitError(f"git {args[0]} did not finish within {timeout}s") from None
    if done.returncode != 0:
        output = redact((done.stderr + done.stdout).strip(), env.get(TOKEN_ENV_NAME, ""))
        raise GitError(f"git {args[0]} exited {done.returncode}: {output[-_ERROR_MAX_CHARS:]}")
    return done.stdout


def clone_base(url: str, *, base_branch: str, clone: Path, env: Mapping[str, str]) -> None:
    _git(
        *("clone", "--depth", "1", "--branch", base_branch, url, str(clone)),
        cwd=clone.parent,
        env=env,
        timeout=_TRANSFER_TIMEOUT_SECONDS,
    )


def remote_sha(clone: Path, branch: str, *, env: Mapping[str, str]) -> str | None:
    """Return the commit ``branch`` has on the origin, or None when it does not exist."""
    ref = f"refs/heads/{branch}"
    # ls-remote matches the tail of a ref name, so other branches can be listed too.
    for line in _git("ls-remote", "--heads", "origin", ref, cwd=clone, env=env).splitlines():
        sha, _, name = line.partition("\t")
        if name == ref:
            return sha
    return None


def checkout_job_branch(clone: Path, branch: str, *, env: Mapping[str, str]) -> bool:
    """Put the job branch in place; return whether it came from the origin."""
    if remote_sha(clone, branch, env=env) is None:
        _git("checkout", "-b", branch, cwd=clone, env=env)
        return False
    _git(
        *("fetch", "--depth", "1", "origin", _same_ref(branch)),
        cwd=clone,
        env=env,
        timeout=_TRANSFER_TIMEOUT_SECONDS,
    )
    _git("checkout", branch, "--", cwd=clone, env=env)
    return True


def branch_sha(clone: Path, branch: str, *, env: Mapping[str, str]) -> str:
    return _git("rev-parse", "--verify", f"refs/heads/{branch}", cwd=clone, env=env).strip()


def origin_contains(
    clone: Path, branch: str, tip: str, sha: str, *, env: Mapping[str, str]
) -> bool:
    """Return whether ``tip``, the origin's commit for ``branch``, includes ``sha``.

    False also when git cannot tell; the push that follows then decides.
    """
    if tip == sha:
        return True
    if _is_ancestor(clone, tip, sha, env=env):
        # The ordinary case, new local commits: no reason to fetch anything.
        return False
    # The clone is shallow: a plain fetch is normally enough, but two shallow
    # tips look unrelated until the history between them is there.
    for depth in ((), ("--unshallow",)):
        try:
            _git(
                *("fetch", "--no-tags", *depth, "origin", f"refs/heads/{branch}"),
                cwd=clone,
                env=env,
                timeout=_TRANSFER_TIMEOUT_SECONDS,
            )
        except GitError:
            return False
        if _is_ancestor(clone, sha, tip, env=env):
            return True
    return False


def _is_ancestor(clone: Path, older: str, newer: str, *, env: Mapping[str, str]) -> bool:
    """Return whether the local history shows it; False when a commit is missing."""
    try:
        _git("merge-base", "--is-ancestor", older, newer, cwd=clone, env=env)
    except GitError:
        return False
    return True


def push_branch(clone: Path, branch: str, *, env: Mapping[str, str]) -> None:
    _git(
        *("push", "-u", "origin", _same_ref(branch)),
        cwd=clone,
        env=env,
        timeout=_TRANSFER_TIMEOUT_SECONDS,
    )


def commits_since(clone: Path, start: str, end: str, *, env: Mapping[str, str]) -> list[str]:
    """Return one line per commit in ``start..end``, newest first."""
    return _git("log", "--oneline", f"{start}..{end}", cwd=clone, env=env).splitlines()


def head_sha(clone: Path, *, env: Mapping[str, str]) -> str:
    return _git("rev-parse", "--verify", "HEAD", cwd=clone, env=env).strip()


def count_commits_missing_from(
    clone: Path, sha: str, tips: Sequence[str], *, env: Mapping[str, str]
) -> int:
    """Return how many commits of ``sha`` are in none of ``tips`` and on no origin ref."""
    # --ignore-missing: the origin's tip may never have been fetched.
    # --remotes=origin: in a shallow clone the tips need not lead to the origin's
    # main, so its commits have to be excluded by name.
    args = ("rev-list", "--ignore-missing", "--count", sha, "--not", *tips, "--remotes=origin")
    return int(_git(*args, cwd=clone, env=env))


def uncommitted_files(clone: Path, *, env: Mapping[str, str]) -> list[str]:
    """Return ``git status --porcelain`` lines (two status letters, then the path)."""
    return _git("status", "--porcelain", cwd=clone, env=env).splitlines()


def _same_ref(branch: str) -> str:
    """Spell the refspec out, so a branch called ``refs/heads/main`` is not main."""
    return f"refs/heads/{branch}:refs/heads/{branch}"
