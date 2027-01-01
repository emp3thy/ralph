"""Fixtures for the runner tests: a local origin, a valid job, a fake Claude.

``tests/contract`` imports the helpers too, so they are plain functions
where a fixture would not add anything.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ralph_runner.contract import Job, validate_job

TOKEN = "ghs_0123456789abcdefghijklmnopqrstuvwxyz"

_SETUP_IDENTITY = {
    "GIT_AUTHOR_NAME": "Setup",
    "GIT_AUTHOR_EMAIL": "setup@example.invalid",
    "GIT_COMMITTER_NAME": "Setup",
    "GIT_COMMITTER_EMAIL": "setup@example.invalid",
}

# What every fake can use. ``emit`` writes UTF-8 whatever the locale is.
_FAKE_PRELUDE = """\
import json, os, pathlib, subprocess, sys, time

def emit(event):
    line = event if isinstance(event, str) else json.dumps(event)
    sys.stdout.buffer.write(line.encode("utf-8") + b"\\n")
    sys.stdout.buffer.flush()

def text(message):
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": message}]}})

def git(*args):
    subprocess.run(["git", *args], check=True, stdout=subprocess.DEVNULL)

def commit(path, content="x\\n"):
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(content)
    git("add", "--", path)
    git("commit", "-q", "-m", "change " + path)

def finish(code=0):
    emit({"type": "result", "subtype": "success", "num_turns": 3, "total_cost_usd": 0.01})
    sys.exit(code)

pbi = pathlib.Path(os.environ["RALPH_PBI_DIR"])
"""


def git(*args: str, cwd: Path) -> str:
    """Run git in a test repository and return its stripped output."""
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **_SETUP_IDENTITY},
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    return done.stdout.strip()


@dataclass(frozen=True)
class Origin:
    """A bare repository with one commit on ``main``."""

    path: Path
    seed: Path

    @property
    def url(self) -> str:
        return self.path.as_uri()

    def sha(self, branch: str) -> str | None:
        """Return the commit ``branch`` points at, or None when it does not exist."""
        return (
            git("for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}", cwd=self.path)
            or None
        )

    def files(self, branch: str) -> list[str]:
        return git("ls-tree", "-r", "--name-only", branch, cwd=self.path).splitlines()

    def add_branch(self, branch: str, filename: str) -> None:
        """Push ``branch``, cut from main, with one extra file."""
        git("checkout", "-q", "-B", "work", "main", cwd=self.seed)
        (self.seed / filename).write_text("one\n", encoding="utf-8")
        git("add", "--", filename, cwd=self.seed)
        git("commit", "-q", "-m", filename, cwd=self.seed)
        git("push", "-q", "origin", f"work:refs/heads/{branch}", cwd=self.seed)


def build_origin(root: Path) -> Origin:
    origin = Origin(path=root / "origin.git", seed=root / "seed")
    git("init", "-q", "--bare", "-b", "main", str(origin.path), cwd=root)
    git("init", "-q", "-b", "main", str(origin.seed), cwd=root)
    (origin.seed / "README.md").write_text("hello\n", encoding="utf-8")
    git("add", "--", "README.md", cwd=origin.seed)
    git("commit", "-q", "-m", "first", cwd=origin.seed)
    git("remote", "add", "origin", origin.url, cwd=origin.seed)
    git("push", "-q", "origin", "main", cwd=origin.seed)
    return origin


def build_fake_claude(path: Path, body: str) -> list[str]:
    path.write_text(_FAKE_PRELUDE + textwrap.dedent(body), encoding="utf-8")
    return [sys.executable, str(path)]


def raw_job(target_repo_url: str, **overrides: object) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "contract_version": 1,
        "pbi_id": "WI-1",
        "pbi_type": "feature",
        "git_host": "github",
        "target_repo_url": target_repo_url,
        "base_branch": "main",
        "branch": "ralph/WI-1",
        "git_token_secret": "ralph/git-token",
        "gh_owner": "example",
        "git_author_name": "Jöb Author",
        "git_author_email": "job@example.invalid",
        "model": "eu.example.model-v1:0",
        "small_model": None,
        "session_timeout_seconds": 60,
        "permission_mode": "acceptEdits",
        "env": {"BASH_MAX_TIMEOUT_MS": "123456"},
        "standing_prompt": "# Standing prompt\r\n\nDo it — well.\n",
        "pbi_files": {"PBI.md": "body\r\n"},
    }
    raw.update(overrides)
    return raw


@pytest.fixture(autouse=True)
def _aws_region(monkeypatch: pytest.MonkeyPatch) -> None:
    """The region the runtime gives the container; no test contacts AWS."""
    monkeypatch.setenv("AWS_REGION", "eu-north-1")
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)


@pytest.fixture
def origin(tmp_path: Path) -> Origin:
    return build_origin(tmp_path)


@pytest.fixture
def make_job(origin: Origin) -> Callable[..., Job]:
    def make(**overrides: object) -> Job:
        raw = raw_job(origin.url) | overrides
        return validate_job(raw, allow_local_repo=True)

    return make


@pytest.fixture
def fake_claude(tmp_path: Path) -> Callable[[str], list[str]]:
    return lambda body: build_fake_claude(tmp_path / "fake_claude.py", body)
