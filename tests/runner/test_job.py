"""One job end to end against a local origin and a fake Claude."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ralph_runner import gitops
from ralph_runner import job as job_module
from ralph_runner.contract import Job
from ralph_runner.gitops import git_env
from ralph_runner.job import run_job
from tests.runner.conftest import TOKEN, Origin, git

MakeJob = Callable[..., Job]
FakeClaude = Callable[[str], list[str]]
Run = Callable[..., dict[str, Any]]

BRANCH = "ralph/WI-1"
RESULT_KEYS = {"claude", "git", "pbi_files", "runner_error"}


@pytest.fixture
def work_root(tmp_path: Path) -> Path:
    return tmp_path / "work"


@pytest.fixture
def run(make_job: MakeJob, fake_claude: FakeClaude, work_root: Path) -> Run:
    """Run a job with a fake Claude; check what holds for every result."""

    def _run(
        body: str, *, job: Job | None = None, on_event: Callable[[str], None] | None = None
    ) -> dict[str, Any]:
        result = run_job(
            job or make_job(),
            token=TOKEN,
            work_root=work_root,
            claude_command=fake_claude(body),
            on_event=on_event or (lambda _line: None),
        )
        assert set(result) == RESULT_KEYS
        assert TOKEN not in json.dumps(result)
        assert list(work_root.iterdir()) == []
        return result

    return _run


def _reject_pushes(origin: Origin) -> None:
    hook = origin.path / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_bytes(b"#!/bin/sh\necho no thanks >&2\nexit 1\n")
    hook.chmod(0o755)


def test_new_branch_runner_pushes(origin: Origin, run: Run) -> None:
    main = origin.sha("main")
    r = run('commit("README.md"); finish()')

    assert r["runner_error"] is None
    assert r["git"]["pushed_by"] == "runner"
    assert r["git"]["resumed"] is False
    assert r["git"]["branch"] == BRANCH
    assert r["git"]["start_sha"] == main
    assert r["git"]["head_sha"] == r["git"]["remote_sha"] == origin.sha(BRANCH) != main
    assert len(r["git"]["commits"]) == 1 and r["git"]["commits"][0].endswith("change README.md")
    assert r["git"]["uncommitted"] == []
    assert r["claude"]["exit_code"] == 0
    assert r["claude"]["killed"] is None
    assert r["claude"]["num_turns"] == 3
    assert r["claude"]["cost_usd"] == 0.01
    assert r["claude"]["compactions"] == 0
    assert origin.sha("main") == main


def test_claude_pushes_itself(origin: Origin, run: Run) -> None:
    r = run(f'commit("a.md"); git("push", "-q", "-u", "origin", "{BRANCH}"); finish()')
    assert r["runner_error"] is None
    assert r["git"]["pushed_by"] == "claude"
    assert r["git"]["remote_sha"] == r["git"]["head_sha"] == origin.sha(BRANCH)


def test_no_commit_nothing_to_push(origin: Origin, run: Run) -> None:
    r = run("finish()")
    assert r["runner_error"] is None
    assert r["git"]["pushed_by"] == "nothing to push"
    assert r["git"]["remote_sha"] is None
    assert r["git"]["commits"] == []
    assert origin.sha(BRANCH) is None


def test_existing_remote_branch_is_resumed(origin: Origin, run: Run) -> None:
    origin.add_branch(BRANCH, "step1.md")
    start = origin.sha(BRANCH)
    r = run('assert os.path.exists("step1.md"); commit("step2.md"); finish()')

    assert r["claude"]["exit_code"] == 0, r["claude"]["stderr_tail"]
    assert r["git"]["resumed"] is True
    assert r["git"]["start_sha"] == start
    assert r["git"]["pushed_by"] == "runner"
    assert {"step1.md", "step2.md"} <= set(origin.files(BRANCH))


def test_branch_that_only_ends_in_the_job_branch_is_not_resumed(origin: Origin, run: Run) -> None:
    """``git ls-remote`` matches a pattern against the tail of a ref name."""
    origin.add_branch(f"other/{BRANCH}", "step1.md")
    r = run('assert not os.path.exists("step1.md"); commit("step2.md"); finish()')
    assert r["claude"]["exit_code"] == 0, r["claude"]["stderr_tail"]
    assert r["git"]["resumed"] is False
    assert r["git"]["pushed_by"] == "runner"


def test_commits_are_pushed_when_claude_leaves_another_branch_checked_out(
    origin: Origin, run: Run
) -> None:
    r = run('commit("a.md"); git("checkout", "-q", "main"); finish()')
    assert r["git"]["pushed_by"] == "runner"
    assert r["git"]["head_sha"] == origin.sha(BRANCH)
    assert "a.md" in origin.files(BRANCH)


STRAY = "not at the tip"


@pytest.mark.parametrize("target", ["--detach", "-b other"])
def test_commits_off_the_job_branch_are_reported_not_pushed(
    origin: Origin, run: Run, target: str
) -> None:
    events: list[str] = []
    r = run(
        'commit("a.md"); ' + f'git("checkout", "-q", *"{target}".split()); '
        'commit("b.md"); commit("c.md"); '
        'sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(); '
        '(pbi / "sha").write_text(sha); finish()',
        on_event=events.append,
    )
    stray = r["pbi_files"]["sha"]
    assert r["runner_error"] is None
    assert r["git"]["stray_head"] == stray
    assert r["git"]["pushed_by"] == "runner"
    (line,) = [event for event in events if STRAY in event]
    assert stray[:7] in line and stray not in line
    assert "2 commit(s)" in line
    assert "a.md" in origin.files(BRANCH) and "b.md" not in origin.files(BRANCH)
    assert origin.sha("other") is None


def test_stray_commits_are_reported_when_the_job_branch_has_none(run: Run) -> None:
    r = run('git("checkout", "-q", "--detach"); commit("a.md"); finish()')
    assert r["git"]["pushed_by"] == "nothing to push"
    assert r["git"]["stray_head"]


def test_stray_commits_are_reported_when_the_job_branch_is_gone(run: Run) -> None:
    events: list[str] = []
    r = run('commit("a.md"); git("branch", "-m", "renamed"); finish()', on_event=events.append)
    assert r["runner_error"]["stage"] == "push"
    assert r["git"]["stray_head"]
    assert any(STRAY in event and "1 commit(s)" in event for event in events)


@pytest.mark.parametrize(
    "body",
    [
        "finish()",
        'commit("a.md"); finish()',
        # On another branch, with nothing there that the job branch lacks.
        'commit("a.md"); git("checkout", "-q", "main"); finish()',
        'git("checkout", "-q", "main"); finish()',
        # Detached, but what it holds is the job branch on the origin.
        'git("checkout", "-q", "--detach"); commit("a.md"); '
        f'git("push", "-q", "origin", "HEAD:refs/heads/{BRANCH}"); finish()',
    ],
)
def test_head_with_nothing_to_lose_is_not_stray(run: Run, body: str) -> None:
    events: list[str] = []
    r = run(body, on_event=events.append)
    assert r["git"]["stray_head"] is None
    assert not [event for event in events if STRAY in event]


@pytest.mark.parametrize(
    "body",
    [
        # Nothing happens on the job branch; main is as the origin has it.
        'git("checkout", "-q", "main"); finish()',
        # Work goes to the job branch first, then main is checked out.
        'commit("step2.md"); git("checkout", "-q", "main"); finish()',
    ],
)
def test_resumed_job_left_on_main_is_not_stray(origin: Origin, run: Run, body: str) -> None:
    origin.add_branch(BRANCH, "step1.md")
    events: list[str] = []
    r = run(body, on_event=events.append)
    assert r["claude"]["exit_code"] == 0, r["claude"]["stderr_tail"]
    assert r["git"]["resumed"] is True
    assert r["git"]["stray_head"] is None
    assert not [event for event in events if STRAY in event]


@pytest.mark.parametrize(
    "move", ['git("checkout", "-q", "--detach"); ', 'git("checkout", "-q", "main"); ']
)
def test_resumed_job_still_reports_commits_off_the_job_branch(
    origin: Origin, run: Run, move: str
) -> None:
    origin.add_branch(BRANCH, "step1.md")
    events: list[str] = []
    r = run(move + 'commit("a.md"); finish()', on_event=events.append)
    assert r["claude"]["exit_code"] == 0, r["claude"]["stderr_tail"]
    assert r["git"]["resumed"] is True
    assert r["git"]["stray_head"]
    (line,) = [event for event in events if STRAY in event]
    assert "1 commit(s)" in line


def test_pbi_files_round_trip(make_job: MakeJob, run: Run) -> None:
    files = {"PBI.md": "a\r\nb\né", "HISTORY.md": "h", "notes/deep/n.md": "n", "GONE.md": "g"}
    r = run(
        """
        assert (pbi / "PBI.md").read_bytes() == b"a\\r\\nb\\n\\xc3\\xa9"
        assert (pbi / "notes/deep/n.md").read_bytes() == b"n"
        with open(pbi / "HISTORY.md", "ab") as handle:
            handle.write(b"+more\\r\\n")
        (pbi / "STUCK.md").write_bytes(b"stuck")
        (pbi / "blob.bin").write_bytes(b"\\xff")
        (pbi / "GONE.md").unlink()
        finish()
        """,
        job=make_job(pbi_files=files),
    )
    assert r["claude"]["exit_code"] == 0, r["claude"]["stderr_tail"]
    assert r["pbi_files"] == {
        "PBI.md": files["PBI.md"],
        "HISTORY.md": "h+more\r\n",
        "notes/deep/n.md": "n",
        "STUCK.md": "stuck",
        "blob.bin": "\ufffd",
    }


def test_claude_sees_the_expected_environment_and_arguments(
    make_job: MakeJob, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A value inherited from the image must not win over the job's model.
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "inherited")
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-9")
    job = make_job()
    r = run(
        f"        TOKEN = {TOKEN!r}"
        """
        prompt = sys.argv[sys.argv.index("-p") + 1]
        standing = prompt.removeprefix("Read ").split(" for your standing instructions")[0]
        seen = {
            "argv": sys.argv[1:],
            # Not all of it: a failing assertion would print the host's environment.
            "env": {
                name: value
                for name, value in os.environ.items()
                if name.startswith(("ANTHROPIC_", "AWS_REGION", "CLAUDE_CODE_USE", "GH_OWNER",
                                    "GIT_", "BASH_MAX", "RALPH_PBI_DIR"))
            },
            "standing_path": standing,
            "standing": pathlib.Path(standing).read_bytes().decode("utf-8"),
            "pbi_is_dir": pbi.is_dir(),
            "pbi_outside_clone": pathlib.Path.cwd() not in pbi.resolve().parents,
            "token_matches": os.environ["GH_TOKEN"] == TOKEN,
            "stdin": sys.stdin.read(),
        }
        (pbi / "seen.json").write_text(json.dumps(seen), encoding="utf-8")
        finish()
        """,
        job=job,
    )
    assert r["claude"]["exit_code"] == 0, r["claude"]["stderr_tail"]
    seen = json.loads(r["pbi_files"]["seen.json"])
    env = seen["env"]
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert env["ANTHROPIC_MODEL"] == job.model
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == job.model
    assert env["AWS_REGION"] == "eu-west-9"
    assert env["GH_OWNER"] == job.gh_owner
    assert seen["token_matches"]
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_AUTHOR_NAME"] == env["GIT_COMMITTER_NAME"] == job.git_author_name
    assert env["GIT_AUTHOR_EMAIL"] == env["GIT_COMMITTER_EMAIL"] == job.git_author_email
    assert env["BASH_MAX_TIMEOUT_MS"] == job.env["BASH_MAX_TIMEOUT_MS"]
    assert seen["pbi_is_dir"] and seen["pbi_outside_clone"]
    assert seen["argv"] == [
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        job.permission_mode,
        "-p",
        f"Read {seen['standing_path']} for your standing instructions, "
        f"then work the PBI in {env['RALPH_PBI_DIR']}.",
    ]
    assert seen["standing"] == job.standing_prompt
    assert seen["stdin"] == ""


def test_claude_is_not_started_without_a_region(
    make_job: MakeJob, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AWS_REGION")
    events: list[str] = []
    job = make_job()
    r = run('text("ran"); finish()', job=job, on_event=events.append)
    assert r["runner_error"]["stage"] == "internal"
    assert "AWS_REGION" in r["runner_error"]["message"]
    assert r["claude"] is None
    assert r["pbi_files"] == job.pbi_files
    assert events == []


def test_small_model_travels_by_environment(make_job: MakeJob, run: Run) -> None:
    r = run(
        'assert os.environ["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "small-1"; '
        'assert "small-1" not in " ".join(sys.argv); finish()',
        job=make_job(small_model="small-1"),
    )
    assert r["claude"]["exit_code"] == 0, r["claude"]["stderr_tail"]


def test_commit_uses_the_job_identity(origin: Origin, make_job: MakeJob, run: Run) -> None:
    job = make_job()
    run('commit("a.md"); finish()')
    identity = git("log", "-1", "--format=%an/%ae/%cn/%ce", BRANCH, cwd=origin.path)
    name, email = job.git_author_name, job.git_author_email
    assert identity == f"{name}/{email}/{name}/{email}"


def test_nonzero_exit_is_reported_not_raised(origin: Origin, run: Run) -> None:
    r = run('commit("a.md"); sys.stderr.write("it broke"); finish(4)')
    assert r["claude"]["exit_code"] == 4
    assert r["claude"]["stderr_tail"] == "it broke"
    assert r["runner_error"] is None
    assert r["git"]["pushed_by"] == "runner"
    assert origin.sha(BRANCH) == r["git"]["head_sha"]
    assert r["pbi_files"] == {"PBI.md": "body\r\n"}


def test_timeout_still_pushes_and_returns_the_pbi_files(
    origin: Origin, make_job: MakeJob, run: Run
) -> None:
    r = run(
        'commit("a.md"); (pbi / "STUCK.md").write_bytes(b"s"); text("ready"); time.sleep(30)',
        job=make_job(session_timeout_seconds=3),
    )
    assert r["claude"]["killed"] == "timeout"
    assert type(r["claude"]["exit_code"]) is int and r["claude"]["exit_code"] != 0
    assert r["runner_error"] is None
    assert origin.sha(BRANCH) == r["git"]["head_sha"]
    assert "STUCK.md" in r["pbi_files"]


def test_clone_failure_is_a_runner_error(tmp_path: Path, make_job: MakeJob, run: Run) -> None:
    job = make_job(target_repo_url=(tmp_path / "missing.git").as_uri())
    r = run("finish()", job=job)
    assert r["runner_error"]["stage"] == "clone"
    assert r["runner_error"]["message"]
    assert r["claude"] is None
    assert r["git"] is None
    assert r["pbi_files"] == job.pbi_files


def test_checkout_failure_is_a_runner_error(make_job: MakeJob, run: Run) -> None:
    # Valid for the contract, refused by git.
    job = make_job(branch="ralph/WI-1.lock")
    r = run('commit("a.md"); finish()', job=job)
    assert r["runner_error"]["stage"] == "checkout"
    assert r["claude"] is None
    assert r["git"]["branch"] == job.branch
    assert r["pbi_files"] == job.pbi_files


def test_job_branch_equal_to_the_base_branch_is_refused(
    origin: Origin, make_job: MakeJob, run: Run
) -> None:
    main = origin.sha("main")
    events: list[str] = []
    job = make_job(branch="main")
    r = run('text("ran"); commit("a.md"); finish()', job=job, on_event=events.append)
    assert r["runner_error"]["stage"] == "checkout"
    assert "base branch" in r["runner_error"]["message"]
    assert r["claude"] is None
    assert r["pbi_files"] == job.pbi_files
    assert events == []
    assert origin.sha("main") == main


def test_branch_spelled_as_a_full_ref_does_not_reach_the_base_branch(
    origin: Origin, make_job: MakeJob, run: Run
) -> None:
    main = origin.sha("main")
    r = run(
        'commit("a.md"); git("branch", "-f", "main"); finish()',
        job=make_job(branch="refs/heads/main"),
    )
    assert origin.sha("main") == main
    assert r["git"]["pushed_by"] == "runner"


def test_push_failure_is_a_runner_error(origin: Origin, run: Run) -> None:
    _reject_pushes(origin)
    r = run('commit("a.md"); (pbi / "STUCK.md").write_bytes(b"s"); finish()')
    assert r["runner_error"]["stage"] == "push"
    assert "no thanks" in r["runner_error"]["message"]
    assert r["claude"]["exit_code"] == 0
    assert r["git"]["pushed_by"] is None
    assert r["git"]["head_sha"] != r["git"]["start_sha"]
    assert len(r["git"]["commits"]) == 1
    assert "STUCK.md" in r["pbi_files"]


def test_uncommitted_files_are_listed_not_committed(origin: Origin, run: Run) -> None:
    r = run(
        'commit("a.md"); open("README.md", "a").write("x"); open("scratch.txt", "w").close(); '
        "finish()"
    )
    assert r["git"]["uncommitted"] == [" M README.md", "?? scratch.txt"]
    assert "scratch.txt" not in origin.files(BRANCH)


def test_token_never_appears_in_the_result(run: Run) -> None:
    events: list[str] = []
    r = run(
        """
        token = os.environ["GH_TOKEN"]
        text("token " + token)
        # Cut by the summary's length limit: a prefix of the token must not survive.
        text("x" * 130 + token)
        emit("not json " + token)
        emit("y" * 190 + token)
        sys.stderr.write(token + "z" * 3990)
        with open(pbi / "HISTORY.md", "a") as handle:
            handle.write(token)
        open("scratch-" + token, "w").close()
        finish()
        """,
        on_event=events.append,
    )
    everything = json.dumps(r) + "\n".join(events)
    assert len(events) == 5
    assert TOKEN[:6] not in everything
    assert TOKEN[-6:] not in everything
    assert r["pbi_files"]["HISTORY.md"] == "***"


def test_token_is_not_written_to_git_config(run: Run) -> None:
    r = run(
        """
        config = pathlib.Path(".git/config").read_text()
        (pbi / "leaked").write_text(str(os.environ["GH_TOKEN"] in config))
        finish()
        """
    )
    assert r["pbi_files"]["leaked"] == "False"


def test_read_only_files_do_not_keep_the_work_directory(run: Run) -> None:
    # The ``run`` fixture asserts that the work root is empty afterwards.
    run(
        """
        os.mkdir("cache")
        open("cache/module", "w").close()
        os.chmod("cache/module", 0o400)
        os.chmod("cache", 0o500)
        finish()
        """
    )


def test_unexpected_failure_before_the_clone_is_an_internal_error(
    make_job: MakeJob, run: Run
) -> None:
    # A NUL passes validation; the OS refuses it in an environment variable.
    r = run("finish()", job=replace(make_job(), git_author_name="a\0b"))
    assert r["runner_error"]["stage"] == "internal"
    assert r["claude"] is None and r["git"] is None


def test_unwritable_pbi_file_is_an_internal_error(make_job: MakeJob, run: Run) -> None:
    # "a" cannot be both a file and a directory.
    r = run("finish()", job=make_job(pbi_files={"a": "", "a/b": ""}))
    assert r["runner_error"]["stage"] == "internal"
    assert r["pbi_files"] is None


def test_failing_event_callback_is_an_internal_error(run: Run) -> None:
    def broken(_line: str) -> None:
        raise RuntimeError(f"callback saw {TOKEN}")

    r = run('text("hi"); time.sleep(30)', on_event=broken)
    assert r["runner_error"] == {
        "stage": "internal",
        "message": "RuntimeError: callback saw ***",
    }


def test_deleted_pbi_directory_is_not_reported_as_empty(run: Run) -> None:
    """Ralph deletes every file it sent that is missing from ``pbi_files``."""
    r = run("import shutil; shutil.rmtree(pbi); finish()")
    assert r["runner_error"]["stage"] == "internal"
    assert r["pbi_files"] is None
    assert r["claude"]["exit_code"] == 0


def test_keyboard_interrupt_propagates_and_cleans_up(
    make_job: MakeJob, work_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(job_module, "run_claude", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run_job(make_job(), token=TOKEN, work_root=work_root)
    assert list(work_root.iterdir()) == []


def test_git_gets_the_token_from_the_askpass_script(tmp_path: Path) -> None:
    """The other tests use ``file://``, which never asks for credentials."""
    env = git_env(
        os.environ,
        token=TOKEN,
        author_name="N",
        author_email="e@example.invalid",
        askpass_path=tmp_path / "askpass.sh",
    )
    done = subprocess.run(
        # No helper: one configured on this machine would answer first.
        ["git", "-c", "credential.helper=", "credential", "fill"],
        input="protocol=https\nhost=git.example.invalid\n\n",
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    assert "username=x-access-token" in done.stdout.splitlines()
    assert f"password={TOKEN}" in done.stdout.splitlines()
    assert TOKEN not in (tmp_path / "askpass.sh").read_text(encoding="utf-8")


def test_failing_status_does_not_stop_the_push(origin: Origin, run: Run) -> None:
    r = run('commit("a.md"); open(".git/index", "wb").write(b"damaged"); finish()')
    assert origin.sha(BRANCH) == r["git"]["head_sha"] != r["git"]["start_sha"]
    assert r["runner_error"] is None
    assert r["git"]["pushed_by"] == "runner"
    assert len(r["git"]["commits"]) == 1
    # None, not []: the runner does not know whether anything was left uncommitted.
    assert r["git"]["uncommitted"] is None


def test_failing_status_does_not_mask_a_push_failure(origin: Origin, run: Run) -> None:
    _reject_pushes(origin)
    r = run('commit("a.md"); open(".git/index", "wb").write(b"damaged"); finish()')
    assert r["runner_error"]["stage"] == "push"
    assert "no thanks" in r["runner_error"]["message"]


def test_claude_pushes_from_another_local_branch(origin: Origin, run: Run) -> None:
    r = run(
        'git("checkout", "-q", "-b", "mywork"); commit("a.md"); commit("b.md"); '
        f'git("push", "-q", "origin", "mywork:{BRANCH}"); finish()'
    )
    assert r["runner_error"] is None
    assert r["git"]["pushed_by"] == "claude"
    assert r["git"]["head_sha"] == r["git"]["start_sha"]
    assert r["git"]["remote_sha"] == origin.sha(BRANCH) != r["git"]["head_sha"]
    assert [line.split(" ", 1)[1] for line in r["git"]["commits"]] == [
        "change b.md",
        "change a.md",
    ]


def test_local_branch_behind_the_origin_after_claude_pushed(origin: Origin, run: Run) -> None:
    r = run(
        f'commit("a.md"); commit("b.md"); git("push", "-q", "origin", "{BRANCH}"); '
        'git("reset", "-q", "--hard", "HEAD~1"); finish()'
    )
    assert r["runner_error"] is None
    assert r["git"]["pushed_by"] == "claude"
    assert {"a.md", "b.md"} <= set(origin.files(BRANCH))


def test_commit_added_on_the_origin_side_is_not_a_failure(
    origin: Origin, run: Run, tmp_path: Path
) -> None:
    """The clone does not have the origin's commit yet and must fetch it."""
    other = str(tmp_path / "other")
    r = run(
        f"""
        commit("a.md")
        git("push", "-q", "origin", "{BRANCH}")
        git("clone", "-q", "--branch", "{BRANCH}", "{origin.url}", {other!r})
        os.chdir({other!r})
        commit("b.md")
        git("push", "-q", "origin", "{BRANCH}")
        finish()
        """
    )
    assert r["claude"]["exit_code"] == 0, r["claude"]["stderr_tail"]
    assert r["runner_error"] is None
    assert r["git"]["pushed_by"] == "claude"
    assert r["git"]["remote_sha"] == origin.sha(BRANCH) != r["git"]["head_sha"]


def test_resumed_branch_moved_back_to_the_base(origin: Origin, run: Run) -> None:
    """Both tips are shallow, so their relation shows only with more history."""
    origin.add_branch(BRANCH, "step1.md")
    before = origin.sha(BRANCH)
    r = run(f'git("checkout", "-q", "-B", "{BRANCH}", "origin/main"); finish()')
    assert r["claude"]["exit_code"] == 0, r["claude"]["stderr_tail"]
    assert r["runner_error"] is None
    assert r["git"]["pushed_by"] == "claude"
    assert origin.sha(BRANCH) == before


def test_diverged_origin_branch_is_a_push_failure(origin: Origin, run: Run) -> None:
    r = run(
        f'commit("a.md"); git("push", "-q", "origin", "{BRANCH}"); '
        'git("commit", "-q", "--amend", "-m", "rewritten"); finish()'
    )
    assert r["runner_error"]["stage"] == "push"
    assert "rejected" in r["runner_error"]["message"]
    assert r["git"]["pushed_by"] is None
    assert origin.sha(BRANCH) == r["git"]["remote_sha"] != r["git"]["head_sha"]


def test_keyboard_interrupt_propagates_without_a_pbi_directory(run: Run, work_root: Path) -> None:
    def interrupted(_line: str) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(
            'import shutil; shutil.rmtree(pbi); text("gone"); time.sleep(30)',
            on_event=interrupted,
        )
    assert list(work_root.iterdir()) == []


def test_stage_error_is_kept_without_a_pbi_directory(origin: Origin, run: Run) -> None:
    _reject_pushes(origin)
    r = run('import shutil; commit("a.md"); shutil.rmtree(pbi); finish()')
    assert r["runner_error"]["stage"] == "push"
    assert "no thanks" in r["runner_error"]["message"]
    assert r["pbi_files"] is None


def test_ordinary_push_to_a_resumed_branch_does_not_fetch_the_history(
    origin: Origin, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin.add_branch(BRANCH, "step1.md")
    commands: list[tuple[str, ...]] = []
    real_git = gitops._git

    def recording_git(*args: str, **kwargs: Any) -> str:
        commands.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(gitops, "_git", recording_git)
    r = run('commit("step2.md"); finish()')
    assert r["git"]["pushed_by"] == "runner"
    # One fetch, to resume the branch.
    assert [args[:3] for args in commands if args[0] == "fetch"] == [("fetch", "--depth", "1")]


def test_cleanup_works_on_the_image_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The image's apt python3 is 3.11, where ``rmtree`` has no ``onexc``."""
    remove = shutil.rmtree

    def rmtree_3_11(path: Path, ignore_errors: bool = False, onerror: object = None) -> None:
        remove(path)

    monkeypatch.setattr("ralph_runner.job.sys.version_info", (3, 11, 2))
    monkeypatch.setattr("ralph_runner.job.shutil.rmtree", rmtree_3_11)
    root = tmp_path / "job"
    root.mkdir()

    job_module._remove_tree(root)

    assert not root.exists()
