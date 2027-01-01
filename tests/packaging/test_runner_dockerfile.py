"""Static tests for ``runner/Dockerfile``; the image is not built."""

import io
import json
import re
from pathlib import Path

import pytest
from dockerfile_parse import DockerfileParser

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "runner" / "Dockerfile"

Structure = list[tuple[str, str]]


@pytest.fixture(scope="module")
def instructions() -> Structure:
    assert DOCKERFILE.exists(), f"missing {DOCKERFILE}"
    parser = DockerfileParser(fileobj=io.StringIO(DOCKERFILE.read_text(encoding="utf-8")))
    return [
        (s["instruction"], s["value"]) for s in parser.structure if s["instruction"] != "COMMENT"
    ]


def values(instructions: Structure, name: str) -> list[str]:
    return [value for instruction, value in instructions if instruction == name]


def copies(instructions: Structure) -> list[list[str]]:
    """Return the source and destination words of every COPY and ADD."""
    return [
        [word for word in value.split() if not word.startswith("--")]
        for instruction, value in instructions
        if instruction in ("COPY", "ADD")
    ]


def test_base_image_is_node_22_slim(instructions: Structure) -> None:
    assert values(instructions, "FROM") == ["public.ecr.aws/docker/library/node:22-bookworm-slim"]


def test_runs_as_non_root_user(instructions: Structure) -> None:
    names = [instruction for instruction, _ in instructions]
    last_user = len(names) - 1 - names[::-1].index("USER")
    assert instructions[last_user][1].split(":")[0] not in ("root", "0")
    assert "RUN" not in names[last_user:]
    assert "--uid 10001" in " ".join(values(instructions, "RUN"))


def test_claude_code_is_pinned_by_build_arg(instructions: Structure) -> None:
    assert "CLAUDE_CODE_VERSION=2.1.358" in values(instructions, "ARG")
    assert any(
        "npm install -g @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" in run
        for run in values(instructions, "RUN")
    )


def test_git_host_arg_selects_pr_skill(instructions: Structure) -> None:
    assert "RALPH_GIT_HOST=github" in values(instructions, "ARG")
    assert ["skills/pr-${RALPH_GIT_HOST}/", "/home/ralph/.claude/skills/pr/"] in copies(
        instructions
    )


def test_exposes_8080_and_runs_the_server(instructions: Structure) -> None:
    assert values(instructions, "EXPOSE") == ["8080"]
    assert json.loads(values(instructions, "CMD")[-1]) == ["python3", "-m", "ralph_runner.server"]
    assert ["runner/ralph_runner/", "/opt/ralph-runner/ralph_runner/"] in copies(instructions)
    assert "PYTHONPATH=/opt/ralph-runner" in " ".join(values(instructions, "ENV"))


def test_no_ralph_executor_in_image(instructions: Structure) -> None:
    for words in copies(instructions):
        for source in words[:-1]:
            assert not source.startswith("ralph_executor")
            assert source not in (".", "./")


def test_no_secrets_or_aws_keys(instructions: Structure) -> None:
    for value in values(instructions, "ENV") + values(instructions, "ARG"):
        for name in re.findall(r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=?", value):
            assert not re.search("TOKEN|SECRET|AWS_ACCESS_KEY_ID", name.upper()), name
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "AWS_ACCESS_KEY_ID" not in text and "AWS_SECRET_ACCESS_KEY" not in text


def test_installs_git_gh_boto3_requests(instructions: Structure) -> None:
    runs = " ".join(values(instructions, "RUN"))
    for package in ("python3", "python3-boto3", "python3-requests", "git", "ca-certificates"):
        assert re.search(rf"\s{package}\s", runs), package
    assert re.search(r"\sprocps\s", runs)


def test_gh_archive_is_checked_before_it_is_unpacked(instructions: Structure) -> None:
    args = values(instructions, "ARG")
    assert "GH_VERSION=2.63.2" in args
    assert "GH_SHA256=0f31e2a8549c64b5c1679f0b99ce5e0dac7c91da9e86f6246adb8805b0f0b4bb" in args
    assert values(instructions, "ADD") == [
        "https://github.com/cli/cli/releases/download/v${GH_VERSION}/"
        "gh_${GH_VERSION}_linux_arm64.tar.gz /tmp/gh.tar.gz"
    ]
    (run,) = [run for run in values(instructions, "RUN") if "/tmp/gh.tar.gz" in run]
    steps = [step.strip() for step in run.split("&&")]
    assert steps[0] == 'echo "${GH_SHA256}  /tmp/gh.tar.gz" | sha256sum -c -'
    assert steps[1].startswith("tar -xzf /tmp/gh.tar.gz")
    assert "gh_${GH_VERSION}_linux_arm64/bin/gh" in run


def test_no_dockerfile_frontend_is_pulled() -> None:
    """A ``# syntax=`` line makes the build fetch a frontend image from Docker Hub."""
    assert "syntax=" not in DOCKERFILE.read_text(encoding="utf-8")


def test_build_context_keeps_what_the_image_copies() -> None:
    ignored = {
        line.strip().strip("/")
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert not ignored & {"runner", "runner/**", "skills", "skills/**", "*", "**"}
