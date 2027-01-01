import logging
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ralph_executor.autobug import detect_python_crash, detect_subprocess_crash, emit
from ralph_executor.autobug.compose import (
    _safe,
    _section,
    build_bug_md,
    build_frontmatter,
    build_reproduce_md,
)
from ralph_executor.autobug.fuses import RateLimitConfig
from ralph_executor.autobug.types import Context


def test_safe_returns_value_when_fn_succeeds() -> None:
    assert _safe(lambda: "ok", "fallback") == "ok"


def test_safe_returns_fallback_when_fn_raises(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="ralph_executor.autobug.compose")
    out = _safe(lambda: str(1 / 0), "fallback")
    assert out == "fallback"
    assert any("autobug.compose section failed" in r.getMessage() for r in caplog.records)


def test_section_renders_heading_and_body() -> None:
    out = _section("Stacktrace", "boom")
    assert "## Stacktrace" in out
    assert "boom" in out


def _ctx(tmp_path: Path) -> Context:
    return Context(
        queue_root=tmp_path / "queue",
        state_dir=tmp_path / "queue" / ".ralph" / "state",
        env={},
        now=datetime(2026, 5, 31, 14, 23, 1, tzinfo=UTC),
        ralph_sha="51cc97a",
        bot_author_email="bot@example.com",
        triggering_pbi_id="WI-247",
        queue_branch="ralph-queue",
    )


def test_build_frontmatter_includes_required_fields(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    fm = build_frontmatter(
        pbi_id="autobug-a3f2c9-001",
        signature="a3f2c9d8" + "0" * 56,
        trigger_kind="python_crash",
        severity="critical",
        ctx=ctx,
        target_repo="https://github.com/emp3thy/ralph",
    )
    assert "id: autobug-a3f2c9-001" in fm
    assert "type: bug" in fm
    assert "severity: critical" in fm
    assert "status: inbox" in fm
    assert "attempts: 0" in fm
    assert "created_at: 2026-05-31T14:23:01+00:00" in fm
    assert "updated_at: 2026-05-31T14:23:01+00:00" in fm
    assert "target_repo: https://github.com/emp3thy/ralph" in fm
    assert "signature: a3f2c9d8" + "0" * 56 in fm
    assert "trigger_kind: python_crash" in fm
    assert "occurrences: 1" in fm
    assert "first_seen: 2026-05-31T14:23:01+00:00" in fm
    assert "last_seen: 2026-05-31T14:23:01+00:00" in fm
    assert "triggering_pbi: WI-247" in fm
    assert "ralph_sha: 51cc97a" in fm
    assert fm.startswith("---\n")
    assert fm.endswith("---\n")


def test_build_frontmatter_regression_of_optional(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    fm = build_frontmatter(
        pbi_id="autobug-a3f2c9-002",
        signature="a" * 64,
        trigger_kind="python_crash",
        severity="critical",
        ctx=ctx,
        target_repo="https://github.com/emp3thy/ralph",
        regression_of="autobug-a3f2c9-001",
    )
    assert "regression_of: autobug-a3f2c9-001" in fm


def test_build_bug_md_contains_all_sections(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        raise RuntimeError("test boom")
    except RuntimeError as exc:
        body = build_bug_md(exc, ctx)
    assert "## Stacktrace" in body
    assert "## Environment" in body
    assert "## Triggering PBI" in body
    assert "RuntimeError" in body
    assert "test boom" in body


def test_build_bug_md_survives_broken_env(tmp_path: Path) -> None:
    """Composer must not raise when env-snapshot section fails."""
    ctx = Context(
        queue_root=tmp_path,
        state_dir=tmp_path / "state",
        env={},
        now=datetime(2026, 5, 31, tzinfo=UTC),
        ralph_sha="sha",
        bot_author_email="b@e.com",
        triggering_pbi_id=None,
        queue_branch="ralph-queue",
    )
    try:
        raise RuntimeError("ok")
    except RuntimeError as exc:
        body = build_bug_md(exc, ctx)
    assert "## Stacktrace" in body


def test_build_reproduce_md_marks_starting_point(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    try:
        raise RuntimeError("boom")
    except RuntimeError as exc:
        body = build_reproduce_md(
            "autobug-abc-001",
            trigger_kind="python_crash",
            exc=exc,
            stderr=None,
            exit_code=None,
            ctx=ctx,
        )
    assert "AUTOBUG NOTE" in body
    assert "starting point" in body.lower()
    assert "python_crash" in body


def test_build_reproduce_md_subprocess_includes_exit_code(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    body = build_reproduce_md(
        "autobug-abc-002",
        trigger_kind="subprocess_crash",
        exc=None,
        stderr="Killed",
        exit_code=137,
        ctx=ctx,
    )
    assert "Exit code: 137" in body
    assert "Killed" in body


def _documents(ctx: Context) -> str:
    """Both files an autobug commits to the queue repository."""
    return build_bug_md(RuntimeError("boom"), ctx) + build_reproduce_md(
        "autobug-abc-003",
        trigger_kind="subprocess_crash",
        exc=None,
        stderr=None,
        exit_code=1,
        ctx=ctx,
    )


@pytest.mark.parametrize(
    "name,value",
    [
        ("RALPH_GIT_TOKEN", "hidden"),
        ("RALPH_API_KEY", "hidden"),
        ("RALPH_WEBHOOK_SECRET", "hidden"),
        ("RALPH_TOPIC_ARN", "hidden"),
        ("RALPH_AGENTCORE_MODEL", "hidden"),
        ("RALPH_OTHER", "arn:aws-cn:s3:::hidden"),
        ("RALPH_OTHER", "hidden-123456789012-hidden"),
        ("GH_OWNER", "arn:aws:iam::hidden"),
    ],
)
def test_env_snapshot_redacts_identifying_values(tmp_path: Path, name: str, value: str) -> None:
    body = _documents(replace(_ctx(tmp_path), env={name: value}))
    assert body.count(f"- {name}: <redacted>") == 2
    assert "hidden" not in body


def test_env_snapshot_shows_ordinary_values(tmp_path: Path) -> None:
    env = {"RALPH_LOG_LEVEL": "DEBUG", "RALPH_BUILD": "12345678901", "GH_OWNER": "example"}
    body = _documents(replace(_ctx(tmp_path), env=env))
    for name, value in env.items():
        assert body.count(f"- {name}: {value}") == 2


ROLE_ARN = "arn:aws:sts::123456789012:assumed-role/hidden-role/hidden-session"
DENIED = f'User: {ROLE_ARN} is not authorized on "arn:aws:bedrock:x::hidden/m" (403)'
DENIED_SCRUBBED = 'User: <redacted> is not authorized on "<redacted>" (403)'


def _crash_documents(tmp_path: Path, kind: str, text: str) -> tuple[str, str]:
    """BUG.md and REPRODUCE.md as written for a crash whose output is ``text``."""
    ctx = replace(_ctx(tmp_path), queue_root=tmp_path, env={})
    rate_cfg = RateLimitConfig()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(emit, "_commit_and_push", lambda *_, **__: None)
        if kind == "subprocess":
            detect_subprocess_crash(
                1,
                f"first line\n{text}\n",
                ["claude"],
                ctx,
                target_repo="https://github.com/example/queue",
                severity="high",
                rate_cfg=rate_cfg,
            )
        else:
            try:
                try:
                    raise ValueError(text)
                except ValueError as inner:
                    raise RuntimeError(text) from inner
            except RuntimeError as exc:
                detect_python_crash(
                    exc,
                    ctx,
                    target_repo="https://github.com/example/queue",
                    severity="critical",
                    rate_cfg=rate_cfg,
                )
    (pbi_dir,) = (tmp_path / ".ralph" / "inbox").iterdir()
    bug, reproduce = (
        (pbi_dir / name).read_text(encoding="utf-8") for name in ("BUG.md", "REPRODUCE.md")
    )
    return bug, reproduce


@pytest.mark.parametrize("kind", ["subprocess", "python"])
@pytest.mark.parametrize(
    "text,expected",
    [
        (DENIED, DENIED_SCRUBBED),
        ("account 123456789012 is suspended", "account <redacted> is suspended"),
        ("request 1234567890123 failed", "request 1234567890123 failed"),
        ("ordinary text: exit 7, learn more", "ordinary text: exit 7, learn more"),
    ],
)
def test_crash_text_is_scrubbed(tmp_path: Path, kind: str, text: str, expected: str) -> None:
    for document in _crash_documents(tmp_path, kind, text):
        assert expected in document
        assert "hidden" not in document
        assert (text in document) == (text == expected)


def test_title_is_scrubbed_before_it_is_shortened(tmp_path: Path) -> None:
    """Cut first, an account id would lose digits and no longer be recognised."""
    title = build_bug_md(RuntimeError("x" * 70 + " 123456789012"), _ctx(tmp_path)).splitlines()[0]
    assert "1234" not in title


def test_repeat_crash_trace_is_scrubbed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emit, "_commit_and_push", lambda *_, **__: None)
    bug = tmp_path / ".ralph" / "inbox" / "autobug-abc-001" / "BUG.md"
    bug.parent.mkdir(parents=True)
    bug.write_text("---\noccurrences: 1\n---\n", encoding="utf-8")
    emit.bump("autobug-abc-001", RuntimeError(DENIED), replace(_ctx(tmp_path), queue_root=tmp_path))
    text = bug.read_text(encoding="utf-8")
    assert DENIED_SCRUBBED in text and "hidden" not in text
