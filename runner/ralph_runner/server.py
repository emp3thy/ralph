"""The HTTP surface AgentCore talks to, and the session's one background job.

``GET /ping`` and ``POST /invocations``. Nothing from a job (prompt, files,
token) is logged.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ralph_runner.contract import Job, JobRejected, validate_job
from ralph_runner.gitops import redact
from ralph_runner.job import run_job
from ralph_runner.secrets import read_git_token

log = logging.getLogger(__name__)

MAX_EVENTS_PER_POLL = 200
# Ralph sends up to 1 MB of PBI files plus the prompt, and JSON escaping can
# multiply that; the platform allows 100 MB.
_MAX_REQUEST_BYTES = 8_000_000
_SOCKET_TIMEOUT_SECONDS = 60
_SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"

Run = Callable[[Job, Callable[[str], None]], dict[str, Any]]


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _internal_failure(message: str) -> dict[str, Any]:
    """Return the result of a job that ended without one of its own."""
    return {
        "claude": None,
        "git": None,
        "pbi_files": None,
        "runner_error": {"stage": "internal", "message": message},
    }


class JobManager:
    """The one job of a runtime session.

    Handler threads and the job thread share the state, so it is read and
    written only under ``_lock``, which is never held while the job runs.
    """

    def __init__(self, run: Run) -> None:
        self._run = run
        self._lock = threading.Lock()
        self._job: Job | None = None
        self._job_id: str | None = None
        self._events: list[str] = []
        self._result: dict[str, Any] | None = None

    def start(self, raw_job: object) -> dict[str, Any]:
        try:
            job = validate_job(raw_job)
        except JobRejected as exc:
            return _error("invalid_job", str(exc))
        with self._lock:
            if self._job_id is not None:
                # AWS retries a call whose reply was lost.
                if job == self._job:
                    return {"job_id": self._job_id}
                return _error("busy", "this session already has a job")
            job_id = uuid.uuid4().hex
            self._job, self._job_id = job, job_id
        log.info("job %s accepted", job_id)
        try:
            threading.Thread(target=self._work, args=(job,), daemon=True).start()
        except Exception as exc:
            self._finish(_internal_failure(f"{type(exc).__name__}: {exc}"))
        return {"job_id": job_id}

    def poll(self, job_id: str, since: int) -> dict[str, Any]:
        """Return the events from ``since`` on; both arguments are untrusted.

        The caller stops at ``done``, so a finished job stays ``running``
        until the batch reaches the last event.
        """
        with self._lock:
            if self._job_id is None or job_id != self._job_id:
                cursor = since if type(since) is int else 0
                return {"state": "unknown", "events": [], "next": cursor, "result": None}
            # ``type(...) is int``: a bool is an int too.
            if type(since) is not int or since < 0:
                return _error("bad_request", "since must be a non-negative integer")
            events = self._events[since : since + MAX_EVENTS_PER_POLL]
            cursor = since + len(events)
            done = self._result is not None and cursor >= len(self._events)
            return {
                "state": "done" if done else "running",
                "events": events,
                "next": cursor,
                "result": self._result if done else None,
            }

    def busy(self) -> bool:
        with self._lock:
            return self._job_id is not None and self._result is None

    def _work(self, job: Job) -> None:
        # BaseException: a thread that ends without a result leaves the job running for ever.
        try:
            result = self._run(job, self._add_event)
        except BaseException as exc:
            result = _internal_failure(f"{type(exc).__name__}: {exc}")
        self._finish(result)

    def _add_event(self, line: str) -> None:
        with self._lock:
            self._events.append(line)

    def _finish(self, result: dict[str, Any]) -> None:
        with self._lock:
            self._result = result
        error = result.get("runner_error")
        log.info("job finished, failed stage: %s", error["stage"] if error else "none")


def handle(manager: JobManager, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Answer one ``/invocations`` request."""
    action = payload.get("action")
    if action == "start":
        return manager.start(payload.get("job"))
    if action == "poll":
        # Untrusted: poll checks both.
        job_id: Any = payload.get("job_id")
        since: Any = payload.get("since")
        return manager.poll(job_id, since)
    return _error("unknown_action", "action must be 'start' or 'poll'")


def make_run(
    token_reader: Callable[[str], str],
    work_root: Path,
    claude_command: Sequence[str] = ("claude",),
) -> Run:
    """Return the ``run`` that reads the job's token and calls :func:`run_job`."""

    def run(job: Job, on_event: Callable[[str], None]) -> dict[str, Any]:
        try:
            token = token_reader(job.git_token_secret)
        except Exception as exc:
            return _internal_failure(f"could not read the git token: {type(exc).__name__}: {exc}")
        try:
            return run_job(
                job,
                token=token,
                work_root=work_root,
                claude_command=claude_command,
                on_event=on_event,
            )
        except BaseException as exc:
            # Redacted here: only this function knows the token.
            return _internal_failure(redact(f"{type(exc).__name__}: {exc}", token))

    return run


def make_server(
    manager: JobManager, host: str = "0.0.0.0", port: int = 8080
) -> ThreadingHTTPServer:
    """Return a server for ``manager``, bound and not yet serving."""

    class Handler(BaseHTTPRequestHandler):
        timeout = _SOCKET_TIMEOUT_SECONDS

        def do_GET(self) -> None:
            if self.path != "/ping":
                self._refuse(404, "not found")
                return
            self._send(200, {"status": "HealthyBusy" if manager.busy() else "Healthy"})

        def do_POST(self) -> None:
            body = self._read_body()
            if body is None:
                return
            if self.path != "/invocations":
                self._refuse(404, "not found")
                return
            try:
                payload = json.loads(body or b"{}")
            except (ValueError, RecursionError):
                self._refuse(400, "the body is not JSON")
                return
            if not isinstance(payload, dict):
                self._refuse(400, "the body must be a JSON object")
                return
            log.info("invocation session=%.140r", self.headers.get(_SESSION_HEADER))
            try:
                reply = handle(manager, payload)
            except Exception as exc:
                log.error("invocation failed: %s", type(exc).__name__)
                self._send(500, _error("internal", f"{type(exc).__name__}: {exc}"))
                return
            self._send(200, reply)

        def _read_body(self) -> bytes | None:
            """Return the request body, or None when the request was refused."""
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0:
                self._refuse(400, "bad Content-Length")
                return None
            if length > _MAX_REQUEST_BYTES:
                # Read it all first: closing on unread data can reset the
                # connection before the caller sees the reply.
                while length > 0 and (chunk := self.rfile.read(min(length, 65536))):
                    length -= len(chunk)
                self._refuse(413, "request too large")
                return None
            return self.rfile.read(length)

        def send_error(
            self, code: int, message: str | None = None, explain: str | None = None
        ) -> None:
            """Replace the HTML error page the base class sends."""
            self._refuse(code, message or "bad request")

        def _refuse(self, status: int, message: str) -> None:
            self._send(status, _error("bad_request", message))

        def _send(self, status: int, reply: Mapping[str, Any]) -> None:
            data = json.dumps(reply).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:
            """Log nothing per request: /ping arrives every few seconds."""

    return ThreadingHTTPServer((host, port), Handler)


def _on_sigterm(signum: int, frame: object) -> None:
    log.info("SIGTERM received; exiting")
    os._exit(0)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s %(message)s", stream=sys.stdout
    )
    signal.signal(signal.SIGTERM, _on_sigterm)
    server = make_server(JobManager(make_run(read_git_token, Path("/tmp"))))
    log.info("listening on port 8080")
    server.serve_forever()


if __name__ == "__main__":
    main()
