"""Run one Claude session and summarise its event stream."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from ralph_runner.contract import Job
from ralph_runner.gitops import TOKEN_ENV_NAME, redact

_DEFAULT_REGION = "eu-west-2"
_STDERR_TAIL_CHARS = 4000
# Read more than the tail: redaction shortens the text.
_STDERR_READ_BYTES = 1_000_000
# How long to keep reading once Claude has exited. A process it left behind
# can hold the pipe open for as long as it likes.
_DRAIN_SECONDS = 5.0


@dataclass(frozen=True)
class ClaudeRun:
    """How one Claude session went."""

    exit_code: int
    killed: str | None
    duration_seconds: float
    num_turns: int | None
    cost_usd: float | None
    compactions: int
    stderr_tail: str


def summarise(event: Mapping[str, Any]) -> str | None:
    """Return a one-line summary of a stream-json event, or None to skip it."""
    kind = event.get("type")
    if kind == "assistant":
        return _summarise_assistant(event) or None
    if kind == "system":
        return f"system:{event.get('subtype')} {event.get('status') or ''}".strip()
    if kind == "result":
        return (
            f"result:{event.get('subtype')} turns={event.get('num_turns')} "
            f"cost={event.get('total_cost_usd')}"
        )
    return None


def _summarise_assistant(event: Mapping[str, Any]) -> str:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    parts = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            tool_input = block.get("input")
            hint = ""
            if isinstance(tool_input, dict):
                names = ("command", "file_path", "pattern", "skill")
                hint = str(next((tool_input[n] for n in names if tool_input.get(n)), ""))
            parts.append(f"tool:{block.get('name')} {hint[:110]}".rstrip())
        elif block.get("type") == "text":
            text = str(block.get("text") or "").strip()
            if text:
                parts.append(f"text:{text[:140]}")
    return " | ".join(parts)


def _is_compaction(event: Mapping[str, Any]) -> bool:
    return event.get("type") == "system" and (
        event.get("status") == "compacting" or event.get("subtype") == "compact_boundary"
    )


def _claude_env(job: Job, *, pbi_dir: Path, base: Mapping[str, str]) -> dict[str, str]:
    env = {
        **base,
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "ANTHROPIC_MODEL": job.model,
        "RALPH_PBI_DIR": str(pbi_dir),
        "GH_OWNER": job.gh_owner,
        **job.env,
    }
    env.setdefault("AWS_REGION", env.get("AWS_DEFAULT_REGION", _DEFAULT_REGION))
    env.pop("ANTHROPIC_DEFAULT_HAIKU_MODEL", None)
    if job.small_model is not None:
        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = job.small_model
    return env


def _kill_group(proc: subprocess.Popen[str]) -> None:
    """Kill Claude and, where process groups exist, what it started in its group."""
    if sys.platform == "win32":
        proc.kill()
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


def _pump(stream: IO[str], lines: queue.SimpleQueue[str | None]) -> None:
    with stream:
        for line in stream:
            lines.put(line)
    lines.put(None)


def _stdout_lines(proc: subprocess.Popen[str]) -> Iterator[str]:
    """Yield lines as they arrive, until the end of the stream.

    The pipe is read on a thread, so that a process which outlives Claude
    and keeps the pipe open delays the end by ``_DRAIN_SECONDS`` at most.
    """
    assert proc.stdout is not None
    lines: queue.SimpleQueue[str | None] = queue.SimpleQueue()
    threading.Thread(target=_pump, args=(proc.stdout, lines), daemon=True).start()
    drain_until: float | None = None
    while drain_until is None or time.monotonic() < drain_until:
        if drain_until is None and proc.poll() is not None:
            drain_until = time.monotonic() + _DRAIN_SECONDS
        try:
            line = lines.get(timeout=0.1)
        except queue.Empty:
            continue
        if line is None:
            return
        yield line


def _stderr_tail(stderr: IO[bytes], token: str) -> str:
    size = stderr.seek(0, os.SEEK_END)
    stderr.seek(max(0, size - _STDERR_READ_BYTES))
    text = stderr.read().decode("utf-8", errors="replace")
    return redact(text, token)[-_STDERR_TAIL_CHARS:]


def run_claude(
    job: Job,
    *,
    clone: Path,
    pbi_dir: Path,
    standing_path: Path,
    env: Mapping[str, str],
    claude_command: Sequence[str],
    on_event: Callable[[str], None],
) -> ClaudeRun:
    """Run Claude in ``clone`` until it exits or the session timeout kills it.

    ``env`` is the git environment; the token in it is removed from every
    event and from ``stderr_tail``.
    """
    token = env.get(TOKEN_ENV_NAME, "")
    argv = [
        *claude_command,
        *("--output-format", "stream-json", "--verbose"),
        *("--permission-mode", job.permission_mode),
        "-p",
        f"Read {standing_path} for your standing instructions, then work the PBI in {pbi_dir}.",
    ]
    killed: str | None = None
    compactions = 0
    final: dict[str, Any] = {}

    # A file, not a pipe: nobody has to read it while Claude runs.
    with tempfile.TemporaryFile() as stderr:
        started = time.monotonic()
        proc = subprocess.Popen(
            argv,
            cwd=clone,
            env=_claude_env(job, pbi_dir=pbi_dir, base=env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )

        def on_timeout() -> None:
            nonlocal killed
            if proc.poll() is None:
                killed = "timeout"
                _kill_group(proc)

        timer = threading.Timer(job.session_timeout_seconds, on_timeout)
        timer.daemon = True
        timer.start()
        try:
            for line in _stdout_lines(proc):
                # Before parsing and shortening, which could cut the token.
                line = redact(line.strip(), token)
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    event = None
                if isinstance(event, dict):
                    summary = summarise(event)
                    compactions += _is_compaction(event)
                    if event.get("type") == "result":
                        final = event
                else:
                    summary = f"raw:{line[:200]}"
                if summary:
                    on_event(f"{round(time.monotonic() - started)}s {summary}")
            exit_code = proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                _kill_group(proc)
                proc.wait()
        duration = round(time.monotonic() - started, 1)
        stderr_tail = _stderr_tail(stderr, token)

    if killed and exit_code == 0:
        exit_code = -1
    turns, cost = final.get("num_turns"), final.get("total_cost_usd")
    return ClaudeRun(
        exit_code=exit_code,
        killed=killed,
        duration_seconds=duration,
        num_turns=turns if isinstance(turns, int) else None,
        cost_usd=float(cost) if isinstance(cost, int | float) else None,
        compactions=compactions,
        stderr_tail=stderr_tail,
    )
