"""Talking to the remote runner through AgentCore's InvokeAgentRuntime API.

``boto3`` is an optional extra, so it is imported only when a real client
has to be built. AWS errors are recognised by their shape, not their class.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

_SESSION_ID_MAX_LENGTH = 128
_SESSION_ID_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_-]")
_CONTENT_TYPE = "application/json"


class RemoteUnavailable(Exception):
    """The job could not be started."""


class RemoteJobRejected(Exception):
    """The runner refused the job."""


class RemoteCallFailed(Exception):
    """A poll call failed."""


class RemoteGaveUp(Exception):
    """The runner stayed unreachable for too many rounds in a row."""


@dataclass(frozen=True)
class PollResult:
    state: Literal["running", "done", "unknown"]
    events: list[str]
    next_cursor: int
    result: dict[str, Any] | None


class RunnerClient(Protocol):
    def start(self, job: Mapping[str, Any]) -> str: ...
    def poll(self, job_id: str, since: int) -> PollResult: ...
    def stop(self) -> None: ...


def new_session_id(instance_id: str, pbi_id: str) -> str:
    """Return a fresh runtime session id naming the instance and PBI.

    AgentCore wants at least 33 characters; the random suffix alone gives 32
    and the ``ralph-`` prefix covers the rest.
    """
    suffix = uuid.uuid4().hex
    room = _SESSION_ID_MAX_LENGTH - len(f"ralph--{suffix}")
    owner = _SESSION_ID_UNSAFE_RE.sub("-", f"{instance_id}-{pbi_id}")[:room]
    return f"ralph-{owner}-{suffix}"


def region_from_arn(runtime_arn: str) -> str:
    return runtime_arn.split(":")[3]


def _describe(exc: Exception) -> str:
    """Return the error text, led by the AWS error code when there is one."""
    response = getattr(exc, "response", None)
    error = response.get("Error") if isinstance(response, dict) else None
    code = error.get("Code") if isinstance(error, dict) else None
    prefix = code if isinstance(code, str) else type(exc).__name__
    return f"{prefix}: {exc}"


def _parse_poll_reply(reply: Mapping[str, Any]) -> PollResult:
    state = reply["state"]
    events = reply["events"]
    next_cursor = reply["next"]
    result = reply["result"]
    if (
        state not in ("running", "done", "unknown")
        or not isinstance(events, list)
        or not all(isinstance(event, str) for event in events)
        or type(next_cursor) is not int
        or not (result is None or isinstance(result, dict))
    ):
        raise ValueError(f"unexpected poll reply: {str(reply)[:500]}")
    return PollResult(state, events, next_cursor, result)


class AgentCoreClient:
    """A :class:`RunnerClient` bound to one AgentCore runtime session."""

    def __init__(
        self,
        *,
        runtime_arn: str,
        qualifier: str,
        session_id: str,
        boto_client: Any | None = None,
    ) -> None:
        if boto_client is None:
            try:
                import boto3
                import botocore.config

                boto_client = boto3.Session(region_name=region_from_arn(runtime_arn)).client(
                    "bedrock-agentcore",
                    config=botocore.config.Config(retries={"max_attempts": 4, "mode": "standard"}),
                )
            except Exception as exc:
                raise RemoteUnavailable(_describe(exc)) from exc
        self._boto = boto_client
        self._target = {
            "agentRuntimeArn": runtime_arn,
            "runtimeSessionId": session_id,
            "qualifier": qualifier,
        }

    def start(self, job: Mapping[str, Any]) -> str:
        try:
            reply = self._invoke({"action": "start", "job": dict(job)})
            error = reply.get("error")
            if not isinstance(error, dict):
                job_id = reply.get("job_id")
                if not isinstance(job_id, str) or not job_id:
                    raise ValueError(f"unexpected start reply: {str(reply)[:500]}")
                return job_id
        except Exception as exc:
            raise RemoteUnavailable(_describe(exc)) from exc
        raise RemoteJobRejected(f"{error.get('code')}: {error.get('message')}")

    def poll(self, job_id: str, since: int) -> PollResult:
        try:
            return _parse_poll_reply(
                self._invoke({"action": "poll", "job_id": job_id, "since": since})
            )
        except Exception as exc:
            raise RemoteCallFailed(_describe(exc)) from exc

    def stop(self) -> None:
        self._boto.stop_runtime_session(**self._target)

    def _invoke(self, body: Mapping[str, Any]) -> dict[str, Any]:
        response = self._boto.invoke_agent_runtime(
            **self._target,
            contentType=_CONTENT_TYPE,
            accept=_CONTENT_TYPE,
            payload=json.dumps(body).encode("utf-8"),
        )
        reply = json.loads(response["response"].read())
        if not isinstance(reply, dict):
            raise ValueError(f"reply is not a JSON object: {str(reply)[:500]}")
        return reply
