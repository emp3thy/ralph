"""The HTTP server and its one-job manager, with a fake ``run``."""

from __future__ import annotations

import http.client
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from ralph_runner import server as server_module
from ralph_runner.contract import Job, validate_job
from ralph_runner.secrets import read_git_token
from ralph_runner.server import (
    MAX_EVENTS_PER_POLL,
    JobManager,
    handle,
    make_run,
    make_server,
)
from tests.runner.conftest import TOKEN, raw_job

URL = "https://github.com/example/widgets"
RESULT = {"x": 1}


def job_request(**overrides: object) -> dict[str, Any]:
    return raw_job(URL) | overrides


class Blocking:
    """A ``run`` that emits ``events``, then waits to be released."""

    def __init__(self, events: tuple[str, ...] = (), error: BaseException | None = None) -> None:
        self.events = events
        self.error = error
        self.emitted = threading.Event()
        self.release = threading.Event()
        self.jobs: list[Job] = []

    def __call__(self, job: Job, on_event: Callable[[str], None]) -> dict[str, Any]:
        self.jobs.append(job)
        for event in self.events:
            on_event(event)
        self.emitted.set()
        assert self.release.wait(10)
        if self.error is not None:
            raise self.error
        return RESULT


def wait_until_idle(manager: JobManager) -> None:
    deadline = time.monotonic() + 10
    while manager.busy():
        assert time.monotonic() < deadline, "the job never finished"
        time.sleep(0.01)


def started(run: Blocking, **overrides: object) -> tuple[JobManager, str]:
    manager = JobManager(run)
    reply = manager.start(job_request(**overrides))
    assert run.emitted.wait(10)
    return manager, reply["job_id"]


@pytest.fixture
def run() -> Iterator[Blocking]:
    blocking = Blocking()
    yield blocking
    blocking.release.set()


def test_start_returns_job_id_and_becomes_busy(run: Blocking) -> None:
    manager = JobManager(run)
    assert not manager.busy()

    reply = manager.start(job_request())

    assert set(reply) == {"job_id"}
    assert isinstance(reply["job_id"], str) and reply["job_id"]
    assert manager.busy()
    assert run.emitted.wait(10)
    assert run.jobs == [validate_job(job_request())]


def test_invalid_job_is_rejected_with_code(run: Blocking) -> None:
    manager = JobManager(run)

    reply = manager.start(job_request(git_host="gitlab"))

    assert reply["error"]["code"] == "invalid_job"
    assert "git_host" in reply["error"]["message"]
    assert not manager.busy()


def test_local_repositories_are_refused(run: Blocking, tmp_path: Path) -> None:
    reply = JobManager(run).start(job_request(target_repo_url=tmp_path.as_uri()))
    assert reply["error"]["code"] == "invalid_job"


def test_second_start_while_running_is_busy(run: Blocking) -> None:
    manager, _ = started(run)
    assert manager.start(job_request(pbi_id="WI-2"))["error"]["code"] == "busy"
    assert len(run.jobs) == 1


def test_repeated_identical_start_returns_the_same_job(run: Blocking) -> None:
    manager, job_id = started(run)
    assert manager.start(job_request()) == {"job_id": job_id}

    run.release.set()
    wait_until_idle(manager)

    assert manager.start(job_request()) == {"job_id": job_id}
    assert len(run.jobs) == 1


def test_a_finished_session_takes_no_other_job(run: Blocking) -> None:
    manager, _ = started(run)
    run.release.set()
    wait_until_idle(manager)

    assert manager.start(job_request(pbi_id="WI-2"))["error"]["code"] == "busy"
    assert not manager.busy()


def test_poll_returns_events_after_cursor() -> None:
    run = Blocking(events=("a", "b", "c"))
    manager, job_id = started(run)

    assert manager.poll(job_id, 0) == {
        "state": "running",
        "events": ["a", "b", "c"],
        "next": 3,
        "result": None,
    }
    assert manager.poll(job_id, 1)["events"] == ["b", "c"]
    assert manager.poll(job_id, 3) == {"state": "running", "events": [], "next": 3, "result": None}
    run.release.set()


def test_poll_caps_events() -> None:
    lines = tuple(str(number) for number in range(450))
    run = Blocking(events=lines)
    manager, job_id = started(run)

    seen: list[str] = []
    cursor = 0
    sizes = []
    for _ in range(3):
        reply = manager.poll(job_id, cursor)
        sizes.append(len(reply["events"]))
        seen += reply["events"]
        cursor = reply["next"]

    assert MAX_EVENTS_PER_POLL == 200
    assert sizes == [200, 200, 50]
    assert seen == list(lines)
    run.release.set()


def test_poll_done_carries_result(run: Blocking) -> None:
    manager, job_id = started(run)
    run.release.set()
    wait_until_idle(manager)

    assert manager.poll(job_id, 0) == {"state": "done", "events": [], "next": 0, "result": RESULT}
    assert not manager.busy()


def test_done_waits_until_every_event_is_read() -> None:
    lines = tuple(str(number) for number in range(2 * MAX_EVENTS_PER_POLL + 51))
    run = Blocking(events=lines)
    manager, job_id = started(run)
    run.release.set()
    wait_until_idle(manager)

    seen: list[str] = []
    replies: list[dict[str, Any]] = []
    while not replies or replies[-1]["state"] == "running":
        replies.append(manager.poll(job_id, len(seen)))
        seen += replies[-1]["events"]

    assert seen == list(lines)
    assert [(reply["state"], reply["result"]) for reply in replies] == [
        ("running", None),
        ("running", None),
        ("done", RESULT),
    ]
    # The last reply was lost: asking again gives it again.
    assert manager.poll(job_id, 2 * MAX_EVENTS_PER_POLL) == replies[-1]


def test_a_batch_that_ends_the_list_exactly_is_done() -> None:
    run = Blocking(events=("x",) * MAX_EVENTS_PER_POLL)
    manager, job_id = started(run)
    run.release.set()
    wait_until_idle(manager)

    assert manager.poll(job_id, 0)["state"] == "done"


@pytest.mark.parametrize("since,cursor", [(0, 0), (7, 7), ("7", 0), (True, 0), (None, 0)])
def test_poll_unknown_job(run: Blocking, since: Any, cursor: int) -> None:
    expected = {"state": "unknown", "events": [], "next": cursor, "result": None}
    reply = JobManager(run).poll("nope", since)
    assert reply == expected
    assert type(reply["next"]) is int

    manager, _ = started(run)
    assert manager.poll("nope", since) == expected


@pytest.mark.parametrize("since", [-1, "0", 1.0, True, None])
def test_poll_with_a_bad_cursor_is_a_bad_request(run: Blocking, since: Any) -> None:
    manager, job_id = started(run)
    assert manager.poll(job_id, since)["error"]["code"] == "bad_request"


@pytest.mark.parametrize("error", [RuntimeError("boom"), SystemExit("boom")])
def test_run_raising_becomes_internal_runner_error(error: BaseException) -> None:
    run = Blocking(error=error)
    manager, job_id = started(run)
    run.release.set()
    wait_until_idle(manager)

    reply = manager.poll(job_id, 0)

    assert reply["state"] == "done"
    result = reply["result"]
    assert set(result) == {"claude", "git", "pbi_files", "runner_error"}
    assert result["claude"] is result["git"] is result["pbi_files"] is None
    assert result["runner_error"]["stage"] == "internal"
    assert "boom" in result["runner_error"]["message"]


def test_a_thread_that_cannot_start_ends_the_job(
    run: Blocking, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", refuse)
    manager = JobManager(run)

    job_id = manager.start(job_request())["job_id"]

    assert not manager.busy()
    assert manager.poll(job_id, 0)["result"]["runner_error"]["stage"] == "internal"


def test_unknown_action(run: Blocking) -> None:
    manager = JobManager(run)
    for payload in ({}, {"action": "info"}, {"action": ["start"]}):
        assert handle(manager, payload)["error"]["code"] == "unknown_action"


def test_poll_without_arguments_is_an_unknown_job(run: Blocking) -> None:
    assert handle(JobManager(run), {"action": "poll"}) == {
        "state": "unknown",
        "events": [],
        "next": 0,
        "result": None,
    }


def test_start_without_a_job_is_invalid(run: Blocking) -> None:
    assert handle(JobManager(run), {"action": "start"})["error"]["code"] == "invalid_job"


# --- over HTTP -------------------------------------------------------------


@pytest.fixture
def served(run: Blocking) -> Iterator[tuple[ThreadingHTTPServer, JobManager]]:
    manager = JobManager(run)
    server = make_server(manager, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    yield server, manager
    server.shutdown()
    server.server_close()
    thread.join(10)


def request(
    server: ThreadingHTTPServer,
    method: str,
    path: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        assert response.getheader("Content-Type") == "application/json"
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def invoke(server: ThreadingHTTPServer, payload: object) -> tuple[int, dict[str, Any]]:
    return request(server, "POST", "/invocations", json.dumps(payload).encode())


def test_ping_reflects_busy(served: tuple[ThreadingHTTPServer, JobManager], run: Blocking) -> None:
    server, manager = served
    assert request(server, "GET", "/ping") == (200, {"status": "Healthy"})

    status, reply = invoke(server, {"action": "start", "job": job_request()})
    assert status == 200 and reply["job_id"]
    assert request(server, "GET", "/ping") == (200, {"status": "HealthyBusy"})

    run.release.set()
    wait_until_idle(manager)
    assert request(server, "GET", "/ping") == (200, {"status": "Healthy"})


def test_invocations_round_trip(served: tuple[ThreadingHTTPServer, JobManager]) -> None:
    server, _ = served
    status, reply = invoke(server, {"action": "poll", "job_id": "nope", "since": 0})
    assert status == 200
    assert reply == {"state": "unknown", "events": [], "next": 0, "result": None}


@pytest.mark.parametrize(
    "body",
    [b"{", b"[1]", b'"poll"', b"\xff\xfe\x00", b"[" * 100_000],
    ids=["truncated", "array", "string", "not-utf8", "too-deep"],
)
def test_bad_json_is_400(served: tuple[ThreadingHTTPServer, JobManager], body: bytes) -> None:
    status, reply = request(served[0], "POST", "/invocations", body)
    assert status == 400
    assert reply["error"]["code"] == "bad_request"


@pytest.mark.parametrize("method,path", [("GET", "/"), ("GET", "/invocations"), ("POST", "/ping")])
def test_other_paths_are_404(
    served: tuple[ThreadingHTTPServer, JobManager], method: str, path: str
) -> None:
    status, reply = request(served[0], method, path, b"{}" if method == "POST" else None)
    assert status == 404
    assert reply["error"]["code"] == "bad_request"


def test_other_methods_get_a_json_reply(served: tuple[ThreadingHTTPServer, JobManager]) -> None:
    status, reply = request(served[0], "PUT", "/invocations")
    assert status == 501
    assert reply["error"]["code"] == "bad_request"


def test_the_largest_job_ralph_sends_is_accepted(
    served: tuple[ThreadingHTTPServer, JobManager], run: Blocking
) -> None:
    # 1 MB of UTF-8; the client's ASCII escaping makes it three times as long.
    text = "\u00e9" * 500_000
    body = json.dumps({"action": "start", "job": job_request(pbi_files={"PBI.md": text})}).encode()
    assert len(body) > 3_000_000

    status, reply = request(served[0], "POST", "/invocations", body)

    assert status == 200 and reply["job_id"]
    assert run.emitted.wait(10)
    assert run.jobs[0].pbi_files == {"PBI.md": text}


def test_request_over_the_limit_is_413(served: tuple[ThreadingHTTPServer, JobManager]) -> None:
    status, reply = request(served[0], "POST", "/invocations", b" " * 8_000_001)
    assert status == 413
    assert reply["error"]["code"] == "bad_request"


@pytest.mark.parametrize("length", ["-1", "many"])
def test_bad_content_length_is_400(
    served: tuple[ThreadingHTTPServer, JobManager], length: str
) -> None:
    status, reply = request(served[0], "POST", "/invocations", headers={"Content-Length": length})
    assert status == 400
    assert reply["error"]["code"] == "bad_request"


def test_a_failing_handler_still_replies(
    served: tuple[ThreadingHTTPServer, JobManager], monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(manager: JobManager, payload: object) -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(server_module, "handle", explode)
    status, reply = invoke(served[0], {"action": "poll"})
    assert status == 500
    assert reply["error"]["code"] == "internal"


def test_logs_hold_nothing_from_the_job(
    served: tuple[ThreadingHTTPServer, JobManager],
    run: Blocking,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server, manager = served
    caplog.set_level(logging.DEBUG)
    run.error = RuntimeError(f"bad {TOKEN}")
    job = job_request(standing_prompt="SECRET-PROMPT", pbi_files={"PBI.md": "SECRET-BODY"})

    invoke(server, {"action": "start", "job": job})
    run.release.set()
    wait_until_idle(manager)
    invoke(server, {"action": "SECRET-ACTION"})

    assert "job" in caplog.text
    for needle in (TOKEN, "SECRET-"):
        assert needle not in caplog.text


# --- make_run --------------------------------------------------------------


def assert_internal(result: dict[str, Any]) -> str:
    assert set(result) == {"claude", "git", "pbi_files", "runner_error"}
    assert result["claude"] is result["git"] is result["pbi_files"] is None
    assert result["runner_error"]["stage"] == "internal"
    message: str = result["runner_error"]["message"]
    return message


def test_secret_token_failure_becomes_runner_error(tmp_path: Path) -> None:
    def denied(secret_id: str) -> str:
        raise RuntimeError("denied")

    result = make_run(denied, tmp_path)(validate_job(job_request()), lambda _line: None)

    assert "denied" in assert_internal(result)
    assert "git token" in result["runner_error"]["message"]


def test_a_token_read_without_a_region_is_an_internal_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AWS_REGION")
    result = make_run(read_git_token, tmp_path)(validate_job(job_request()), lambda _line: None)
    assert "AWS_REGION" in assert_internal(result)


def test_make_run_passes_the_job_to_run_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Job, dict[str, Any]]] = []
    secrets: list[str] = []

    def fake_run_job(job: Job, **kwargs: Any) -> dict[str, Any]:
        calls.append((job, kwargs))
        return RESULT

    def reader(secret_id: str) -> str:
        secrets.append(secret_id)
        return TOKEN

    monkeypatch.setattr(server_module, "run_job", fake_run_job)
    job = validate_job(job_request())

    def on_event(line: str) -> None:
        pass

    assert make_run(reader, tmp_path, ("fake",))(job, on_event) == RESULT
    assert secrets == [job.git_token_secret]
    assert calls == [
        (
            job,
            {
                "token": TOKEN,
                "work_root": tmp_path,
                "claude_command": ("fake",),
                "on_event": on_event,
            },
        )
    ]


def test_an_escaping_error_is_redacted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run_job(job: Job, **kwargs: Any) -> dict[str, Any]:
        raise KeyboardInterrupt(f"stopped with {TOKEN}")

    monkeypatch.setattr(server_module, "run_job", fake_run_job)
    run = make_run(lambda _secret: TOKEN, tmp_path)

    message = assert_internal(run(validate_job(job_request()), lambda _line: None))

    assert "***" in message and TOKEN not in message
