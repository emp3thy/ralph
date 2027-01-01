"""Running Claude: stream summaries, compaction count, timeout."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ralph_runner import claude_run
from ralph_runner.claude_run import ClaudeRun, run_claude, summarise
from ralph_runner.contract import validate_job
from tests.runner.conftest import build_fake_claude, raw_job

Start = Callable[..., ClaudeRun]


@pytest.fixture
def start(tmp_path: Path) -> Start:
    """Run a fake Claude in an empty directory; no repository is needed."""

    def _start(
        body: str, *, timeout: int = 60, on_event: Callable[[str], None] = lambda _line: None
    ) -> ClaudeRun:
        pbi_dir = tmp_path / "pbi"
        pbi_dir.mkdir()
        raw = raw_job("https://github.com/example/widgets", session_timeout_seconds=timeout)
        return run_claude(
            validate_job(raw),
            clone=tmp_path,
            pbi_dir=pbi_dir,
            standing_path=tmp_path / "standing.md",
            env=os.environ,
            claude_command=build_fake_claude(tmp_path / "fake_claude.py", body),
            on_event=on_event,
        )

    return _start


def _assistant(*content: object) -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": list(content)}}


def test_summarise_assistant_tool_use_and_text() -> None:
    bash = {"type": "tool_use", "name": "Bash", "input": {"command": "git status"}}
    text = {"type": "text", "text": " hello "}
    assert summarise(_assistant(bash)) == "tool:Bash git status"
    assert summarise(_assistant(text)) == "text:hello"
    assert summarise(_assistant(bash, text)) == "tool:Bash git status | text:hello"


@pytest.mark.parametrize(
    "event,expected",
    [
        ({"type": "system", "subtype": "init"}, "system:init"),
        (
            {"type": "system", "subtype": "status", "status": "compacting"},
            "system:status compacting",
        ),
        (
            {"type": "result", "subtype": "success", "num_turns": 3, "total_cost_usd": 0.5},
            "result:success turns=3 cost=0.5",
        ),
        ({"type": "user", "message": {"content": []}}, None),
        ({}, None),
        # Shapes another Claude version might send.
        ({"type": "assistant", "message": None}, None),
        ({"type": "assistant", "message": {"content": "plain"}}, None),
        (_assistant("loose", {"type": "text", "text": None}), None),
        (_assistant({"type": "tool_use", "name": "X", "input": ["a"]}), "tool:X"),
    ],
)
def test_summarise_other_events(event: dict[str, Any], expected: str | None) -> None:
    assert summarise(event) == expected


def test_compactions_are_counted(start: Start) -> None:
    run = start(
        """
        emit({"type": "system", "subtype": "compact_boundary"})
        emit({"type": "system", "status": "compacting"})
        emit({"type": "system", "subtype": "init"})
        finish()
        """
    )
    assert run.compactions == 2
    assert run.killed is None
    assert run.exit_code == 0


def test_non_json_lines_become_raw_events(start: Start) -> None:
    events: list[str] = []
    start('emit("plain wörds"); emit(""); emit("[1]"); finish()', on_event=events.append)
    assert [event.split(" ", 1)[1] for event in events] == [
        "raw:plain wörds",
        "raw:[1]",
        "result:success turns=3 cost=0.01",
    ]
    assert all(event.split(" ", 1)[0].removesuffix("s").isdigit() for event in events)


def test_missing_or_malformed_result_event(start: Start) -> None:
    run = start('emit({"type": "result", "num_turns": "3", "total_cost_usd": None})')
    assert (run.num_turns, run.cost_usd) == (None, None)


def test_stderr_tail_is_the_last_4000_characters(start: Start) -> None:
    run = start('sys.stderr.write("a" * 9000 + "b" * 3999 + "c"); finish()')
    assert run.stderr_tail == "b" * 3999 + "c"


def test_timeout_kills_and_reports(start: Start) -> None:
    run = start("time.sleep(30)", timeout=1)
    assert run.killed == "timeout"
    assert run.exit_code != 0
    assert run.duration_seconds < 10


@pytest.mark.parametrize("timed_out", [True, False])
def test_surviving_child_holding_the_output_does_not_block(
    start: Start, monkeypatch: pytest.MonkeyPatch, timed_out: bool
) -> None:
    """A grandchild in its own process group outlives the kill and keeps stdout open."""
    monkeypatch.setattr(claude_run, "_DRAIN_SECONDS", 0.5)
    began = time.monotonic()
    run = start(
        'subprocess.Popen([sys.executable, "-c", "import time; time.sleep(12)"], '
        "start_new_session=True); " + ("time.sleep(30)" if timed_out else "finish()"),
        timeout=2 if timed_out else 60,
    )
    assert time.monotonic() - began < 9
    assert run.killed == ("timeout" if timed_out else None)
    assert run.num_turns == (None if timed_out else 3)


def test_events_are_delivered_as_they_arrive(start: Start, tmp_path: Path) -> None:
    seen = tmp_path / "seen"

    def on_event(line: str) -> None:
        if line.endswith("text:first"):
            seen.touch()

    # Without delivery while Claude runs, the fake never sees the file and exits 9.
    run = start(
        """
        text("first")
        deadline = time.monotonic() + 10
        while not os.path.exists("seen"):
            if time.monotonic() > deadline:
                sys.exit(9)
            time.sleep(0.02)
        finish()
        """,
        on_event=on_event,
    )
    assert run.exit_code == 0
