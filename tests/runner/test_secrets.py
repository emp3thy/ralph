"""Reading the git token, with a fake ``boto3``."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from ralph_runner.secrets import read_git_token


def install_boto3(monkeypatch: pytest.MonkeyPatch, secret: str) -> list[Any]:
    calls: list[Any] = []

    class Client:
        def get_secret_value(self, **kwargs: str) -> dict[str, str]:
            calls.append(kwargs)
            return {"SecretString": secret}

    def client(service: str, region_name: str | None = None) -> Client:
        calls.append((service, region_name))
        return Client()

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=client))
    return calls


@pytest.mark.parametrize(
    "secret", ["ghp_abc\n", '{"token": "ghp_abc", "other": "no"}', ' {"any": " ghp_abc "} ']
)
def test_reads_plain_text_or_the_first_json_value(
    monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    monkeypatch.setenv("AWS_REGION", "eu-north-1")
    calls = install_boto3(monkeypatch, secret)

    assert read_git_token("ralph/git-token") == "ghp_abc"
    assert calls == [("secretsmanager", "eu-north-1"), {"SecretId": "ralph/git-token"}]


@pytest.mark.parametrize("secret", ["", "  \n", "{}", '{"token": ""}', '{"token": {"a": "b"}}'])
def test_a_secret_without_a_token_is_an_error(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    install_boto3(monkeypatch, secret)
    with pytest.raises(ValueError, match="secret"):
        read_git_token("ralph/git-token")
