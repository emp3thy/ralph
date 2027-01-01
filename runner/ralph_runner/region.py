"""The AWS region the runner works in, which its environment has to name."""

from __future__ import annotations

from collections.abc import Mapping


class RegionNotSet(RuntimeError):
    """Neither region variable is set; no region is assumed."""


def aws_region(env: Mapping[str, str]) -> str:
    region = env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION")
    if not region:
        raise RegionNotSet("no AWS region: set AWS_REGION in the runtime's environment")
    return region
