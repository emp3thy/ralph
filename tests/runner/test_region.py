"""Which AWS region the runner works in."""

from __future__ import annotations

import pytest

from ralph_runner.region import RegionNotSet, aws_region


@pytest.mark.parametrize(
    "env,expected",
    [
        ({"AWS_REGION": "eu-north-1", "AWS_DEFAULT_REGION": "us-east-1"}, "eu-north-1"),
        ({"AWS_DEFAULT_REGION": "us-east-1"}, "us-east-1"),
        ({"AWS_REGION": "", "AWS_DEFAULT_REGION": "us-east-1"}, "us-east-1"),
    ],
)
def test_region_comes_from_the_environment(env: dict[str, str], expected: str) -> None:
    assert aws_region(env) == expected


@pytest.mark.parametrize("env", [{}, {"AWS_REGION": ""}])
def test_no_region_is_an_error_naming_the_variable(env: dict[str, str]) -> None:
    with pytest.raises(RegionNotSet, match="AWS_REGION"):
        aws_region(env)
