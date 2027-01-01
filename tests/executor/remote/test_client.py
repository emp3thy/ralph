"""Tests for the AgentCore runner client. No test here calls AWS."""

from __future__ import annotations

import io
import json
import re
import sys
from types import ModuleType
from typing import Any

import pytest

from ralph_executor.remote.client import (
    AgentCoreClient,
    PollResult,
    RemoteCallFailed,
    RemoteJobRejected,
    RemoteUnavailable,
    new_session_id,
    region_from_arn,
)

ARN = "arn:aws:bedrock-agentcore:eu-west-2:123456789012:runtime/x"
SESSION_ID = "ralph-test-session-" + "0" * 32
TARGET = {"agentRuntimeArn": ARN, "runtimeSessionId": SESSION_ID, "qualifier": "DEFAULT"}
JOB = {"pbi_id": "PBI-1", "branch": "ralph/PBI-1"}


class _FakeClientError(Exception):
    """Same attribute shape as ``botocore.exceptions.ClientError``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.response = {"Error": {"Code": code, "Message": message}}


class _FakeBoto:
    """Records calls; answers ``invoke_agent_runtime`` with ``body`` or raises."""

    def __init__(self, body: object = None, error: BaseException | None = None) -> None:
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.error = error
        self.invocations: list[dict[str, Any]] = []
        self.stops: list[dict[str, Any]] = []

    def invoke_agent_runtime(self, **kwargs: Any) -> dict[str, Any]:
        self.invocations.append(kwargs)
        if self.error is not None:
            raise self.error
        return {"response": io.BytesIO(self.body)}

    def stop_runtime_session(self, **kwargs: Any) -> dict[str, Any]:
        self.stops.append(kwargs)
        return {}


def _client(fake: _FakeBoto) -> AgentCoreClient:
    return AgentCoreClient(
        runtime_arn=ARN, qualifier="DEFAULT", session_id=SESSION_ID, boto_client=fake
    )


def _sent_body(fake: _FakeBoto) -> Any:
    (call,) = fake.invocations
    assert isinstance(call["payload"], bytes)
    assert call["contentType"] == "application/json"
    assert call["accept"] == "application/json"
    assert {key: call[key] for key in TARGET} == TARGET
    return json.loads(call["payload"])


def _poll_reply(**changes: object) -> dict[str, object]:
    reply: dict[str, object] = {"state": "running", "events": [], "next": 0, "result": None}
    reply.update(changes)
    return reply


# --- session ids and region ---------------------------------------------------


@pytest.mark.parametrize(
    ("instance_id", "pbi_id"),
    [
        ("my instance/01", "PR-feedback-" + "x" * 300 + "-r2"),
        ("", ""),
        ("h\u00f4te.local:1", "PBI #7"),
    ],
)
def test_session_id_shape(instance_id: str, pbi_id: str) -> None:
    sid = new_session_id(instance_id, pbi_id)
    assert 33 <= len(sid) <= 128
    assert re.fullmatch(r"[A-Za-z0-9_-]+", sid)
    assert sid.startswith("ralph-")


def test_session_id_is_unique_and_names_its_owner() -> None:
    first = new_session_id("host-1", "PBI-7")
    assert first.startswith("ralph-host-1-PBI-7-")
    assert first != new_session_id("host-1", "PBI-7")


def test_long_session_id_keeps_the_random_suffix() -> None:
    first = new_session_id("host", "x" * 300)
    assert len(first) == 128
    assert first != new_session_id("host", "x" * 300)


def test_region_from_arn() -> None:
    assert region_from_arn(ARN) == "eu-west-2"


# --- start --------------------------------------------------------------------


def test_start_returns_job_id_and_sends_the_job() -> None:
    fake = _FakeBoto({"job_id": "abc"})
    assert _client(fake).start(JOB) == "abc"
    assert _sent_body(fake) == {"action": "start", "job": JOB}


def test_start_failure_is_remote_unavailable() -> None:
    fake = _FakeBoto(error=RuntimeError("ExpiredToken"))
    with pytest.raises(RemoteUnavailable, match="ExpiredToken"):
        _client(fake).start(JOB)


def test_start_failure_names_the_aws_error_code() -> None:
    fake = _FakeBoto(error=_FakeClientError("ThrottlingException", "slow down"))
    with pytest.raises(RemoteUnavailable, match="ThrottlingException: slow down"):
        _client(fake).start(JOB)


@pytest.mark.parametrize("code", ["invalid_job", "busy"])
def test_start_rejection_is_remote_job_rejected(code: str) -> None:
    fake = _FakeBoto({"error": {"code": code, "message": "bad branch"}})
    with pytest.raises(RemoteJobRejected, match=f"{code}: bad branch"):
        _client(fake).start(JOB)


@pytest.mark.parametrize(
    "body",
    [
        b"<html>",
        b"",
        b"\xff\xfe\x00",
        b"[1]",
        b'"abc"',
        b"{}",
        b'{"job_id": 7}',
        b'{"job_id": ""}',
        b'{"error": "unknown action"}',
    ],
)
def test_start_with_unreadable_reply_is_remote_unavailable(body: bytes) -> None:
    with pytest.raises(RemoteUnavailable):
        _client(_FakeBoto(body)).start(JOB)


def test_start_does_not_swallow_keyboard_interrupt() -> None:
    with pytest.raises(KeyboardInterrupt):
        _client(_FakeBoto(error=KeyboardInterrupt())).start(JOB)


# --- poll ---------------------------------------------------------------------


def test_poll_maps_reply() -> None:
    fake = _FakeBoto(_poll_reply(events=["1s text:hi"], next=1))
    assert _client(fake).poll("abc", 0) == PollResult("running", ["1s text:hi"], 1, None)
    assert _sent_body(fake) == {"action": "poll", "job_id": "abc", "since": 0}


def test_poll_maps_done_and_unknown_replies() -> None:
    done = _FakeBoto(_poll_reply(state="done", next=3, result={"claude": {}}))
    assert _client(done).poll("abc", 3) == PollResult("done", [], 3, {"claude": {}})
    unknown = _FakeBoto(_poll_reply(state="unknown"))
    assert _client(unknown).poll("abc", 0).state == "unknown"


def test_poll_failure_is_remote_call_failed() -> None:
    fake = _FakeBoto(error=_FakeClientError("RuntimeClientError", "container restarting"))
    with pytest.raises(RemoteCallFailed, match="RuntimeClientError: container restarting"):
        _client(fake).poll("abc", 0)


@pytest.mark.parametrize(
    "reply",
    [
        b"<html>",
        b"null",
        {"error": {"code": "busy", "message": "no"}},
        {"events": [], "next": 0, "result": None},
        {"state": "running", "next": 0, "result": None},
        {"state": "running", "events": [], "result": None},
        {"state": "done", "events": [], "next": 0},
        _poll_reply(state="paused"),
        _poll_reply(state=["running"]),
        _poll_reply(events="1s text:hi"),
        _poll_reply(events=[1]),
        _poll_reply(next="1"),
        _poll_reply(next=True),
        _poll_reply(next=None),
        _poll_reply(result="ok"),
        _poll_reply(result=[]),
    ],
)
def test_poll_with_bad_reply_is_remote_call_failed(reply: object) -> None:
    with pytest.raises(RemoteCallFailed):
        _client(_FakeBoto(reply)).poll("abc", 0)


# --- stop and construction ----------------------------------------------------


def test_stop_calls_stop_runtime_session_with_the_same_session() -> None:
    fake = _FakeBoto({"job_id": "abc"})
    client = _client(fake)
    client.start(JOB)
    client.stop()
    assert fake.stops == [TARGET]
    assert fake.invocations[0]["runtimeSessionId"] == TARGET["runtimeSessionId"]


def test_default_boto_client_uses_the_arn_region_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    built = _FakeBoto({"job_id": "abc"})

    class _Session:
        def __init__(self, **kwargs: Any) -> None:
            seen["session"] = kwargs

        def client(self, service: str, **kwargs: Any) -> _FakeBoto:
            seen["service"] = service
            seen["config"] = kwargs["config"]
            return built

    class _Config:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    boto3 = ModuleType("boto3")
    boto3.__dict__["Session"] = _Session
    botocore = ModuleType("botocore")
    config = ModuleType("botocore.config")
    config.__dict__["Config"] = _Config
    botocore.__dict__["config"] = config
    for name, module in (("boto3", boto3), ("botocore", botocore), ("botocore.config", config)):
        monkeypatch.setitem(sys.modules, name, module)

    client = AgentCoreClient(runtime_arn=ARN, qualifier="DEFAULT", session_id=SESSION_ID)

    assert client.start(JOB) == "abc"
    assert seen["session"] == {"region_name": "eu-west-2"}
    assert seen["service"] == "bedrock-agentcore"
    assert seen["config"].kwargs == {"retries": {"max_attempts": 4, "mode": "standard"}}


class _ProfileNotFound(Exception):
    """Stand-in for ``botocore.exceptions.ProfileNotFound``."""


@pytest.mark.parametrize("failing_step", ["import", "session", "client"])
def test_construction_failure_is_remote_unavailable(
    monkeypatch: pytest.MonkeyPatch, failing_step: str
) -> None:
    error = _ProfileNotFound("The config profile (nope) could not be found")

    class _Session:
        def __init__(self, **kwargs: Any) -> None:
            if failing_step == "session":
                raise error

        def client(self, service: str, **kwargs: Any) -> None:
            raise error

    boto3 = ModuleType("boto3")
    boto3.__dict__["Session"] = _Session
    botocore = ModuleType("botocore")
    config = ModuleType("botocore.config")
    config.__dict__["Config"] = dict
    botocore.__dict__["config"] = config
    for name, module in (("boto3", boto3), ("botocore", botocore), ("botocore.config", config)):
        monkeypatch.setitem(sys.modules, name, module)
    expected = "_ProfileNotFound: The config profile"
    if failing_step == "import":
        monkeypatch.setitem(sys.modules, "boto3", None)  # makes ``import boto3`` fail
        expected = "ModuleNotFoundError: .*boto3"

    with pytest.raises(RemoteUnavailable, match=expected):
        AgentCoreClient(runtime_arn=ARN, qualifier="DEFAULT", session_id=SESSION_ID)
