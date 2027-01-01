# Remote Claude Execution on AgentCore — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A config flag that makes ralph run each Claude session on a thin runner hosted on AWS Bedrock AgentCore Runtime instead of a local `claude -p` subprocess, with the runner and its image living in this repository.

**Architecture:** `spawn_claude_p` keeps its signature and becomes a composer: run the session (local subprocess or remote job), then one shared finish step (PR lookup, check waiting, `classify_outcome`, autobug). The remote side is three leaf modules under `ralph_executor/remote/` (job format, AgentCore client, session loop). The runner is a separate package under `runner/` (standard library plus `boto3`) that never imports `ralph_executor`; contract tests feed each side's output to the other.

**Tech Stack:** Python 3.12, pytest, mypy strict, ruff, `boto3[crt]` (optional extra), AgentCore Runtime (HTTP protocol, ARM64 container), Node 22 + Claude Code in the runner image.

**Spec:** `docs/superpowers/specs/2027-01-01-agentcore-remote-execution-design.md`

**Reference code:** `docs/superpowers/plans/2027-01-01-agentcore-spike-runner-reference.py.txt` — the single-file spike runner every measurement in the spec was taken against. Tasks 8 and 9 restructure it; Task 10 deletes it.

## Global Constraints

- Default is `claude_execution = "local"`; with the flag unset nothing changes. Every existing test passes unmodified unless a task says otherwise.
- `ralph_executor.iteration.spawn_claude_p` and `ralph_executor.claude_spawn._query_open_pr_via_gh` / `._wait_for_pr_checks` stay patchable under those names.
- Ralph's required runtime dependencies stay `pyyaml` and `requests`. `boto3` is imported only inside `ralph_executor/remote/client.py` and `runner/ralph_runner/secrets.py`, inside functions.
- `runner/` never imports `ralph_executor`; `ralph_executor` never imports `ralph_runner`. Only tests import both.
- New `ralph_executor` modules are leaf-level: no imports of `iteration`, `cli` or `sweep`.
- Text subprocess calls in `ralph_executor` go through `run_text` / `popen_text` (`tests/executor/test_subprocess_encoding_audit.py` enforces it).
- After every task: `uv run --frozen pytest -q`, `uv run --frozen mypy`, `uv run --frozen ruff check .` and `uv run --frozen ruff format --check .` are green.
- The job never carries the host environment, a token, or any secret. Only the env names `BASH_MAX_TIMEOUT_MS`, `RALPH_AUTOBUG_DEPTH`, `BETTER_MEMORY_PROJECT` travel.
- This repository is public. Do not write the AWS account id, a runtime ARN, or any token into a committed file; docs use placeholders such as `<account-id>`.
- This machine has no git identity in config. Do not write git config. Before each commit, in the same shell:
  ```bash
  SHA=$(git log --format='%H %cn' -40 | awk '$2!="GitHub"{print $1; exit}')
  export GIT_AUTHOR_NAME="$(git log -1 --format='%an' "$SHA")" GIT_AUTHOR_EMAIL="$(git log -1 --format='%ae' "$SHA")"
  export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
  ```
- Commit by path (`git add -- <paths>`); `.claude/settings.json`, `tests/packaging/test_settings_json.py`, `reports/` and `research_notes/` are the owner's uncommitted work and are never staged.
- Nothing is pushed and no AWS resource is changed before Task 10, and Task 10 only with the owner's go-ahead. AWS spend above $15 needs explicit approval.

## Review Focus

1. **Windows line endings.** A PBI file with CRLF endings must come back byte-identical; Python's text mode would rewrite them. Expected: files are read and written as bytes. Test in Task 3.
2. **A runner reply that is not what ralph expects** (missing fields, wrong types, version skew). Expected: the iteration ends as an ordinary `error`; an unhandled exception would reach the autobug fuse in `iterate_once` and file a bug PBI. Test in Task 5.
3. **Ctrl-C while ralph is polling.** Expected: the remote session is stopped and `KeyboardInterrupt` propagates. Test in Task 5.
4. **Stopping the session fails** (credentials expired mid-run). Expected: a warning is logged and the session's result is still returned. Test in Task 5.
5. **PBI ids and instance ids that are long or contain characters AgentCore rejects in a session id.** Expected: `new_session_id` always returns 33–128 characters from `[A-Za-z0-9_-]`. Test in Task 4.

---

## File Structure

| File | Responsibility |
|---|---|
| `ralph_executor/config.py` (modify) | Seven new fields, their resolver and validation |
| `ralph_executor/outcome.py` (modify) | `SessionResult`: what a session runner hands to the finish step |
| `ralph_executor/claude_spawn.py` (modify) | Composer; local session helper; remote dispatch; finish step |
| `ralph_executor/remote/__init__.py` (create) | Package marker, docstring only |
| `ralph_executor/remote/work_package.py` (create) | Read PBI files, build the job, choose the branch, write files back. Pure |
| `ralph_executor/remote/client.py` (create) | `RunnerClient` protocol, exceptions, `AgentCoreClient` (only `boto3` user), session ids |
| `ralph_executor/remote/session.py` (create) | One remote session from guard to worktree sync |
| `ralph_executor/iteration.py` (modify) | `remote_unavailable` outcome, loop pacing and give-up |
| `ralph_executor/cli.py` (modify) | Exit code 3 when the loop gives up |
| `runner/ralph_runner/contract.py` (create) | Validate a raw job into a `Job` |
| `runner/ralph_runner/gitops.py` (create) | Git environment, clone, branch, push |
| `runner/ralph_runner/claude_run.py` (create) | Run Claude, summarise the stream, timeout kill |
| `runner/ralph_runner/job.py` (create) | One job end to end; builds the result |
| `runner/ralph_runner/secrets.py` (create) | Read the git token from Secrets Manager |
| `runner/ralph_runner/server.py` (create) | `/ping`, `/invocations`, single-job manager |
| `runner/Dockerfile`, `runner/README.md` (create) | Image and a pointer to the runbook |
| `docs/runbooks/agentcore-runner.md` (create), `docs/runbooks/ralph-setup.md` (modify) | Operator docs |
| `pyproject.toml`, `uv.lock` (modify) | Optional extra; test and type-check paths for `runner/` |

---

### Task 1: Configuration

**Confidence:** 95%

**Files:**
- Modify: `ralph_executor/config.py`, `pyproject.toml`, `uv.lock`, `docs/runbooks/ralph-setup.md`
- Modify: `tests/executor/test_config_toml.py`, `tests/executor/test_config.py` (add the new env names to their `delenv` lists)
- Test: `tests/executor/test_config_agentcore.py`

**Interfaces:**
- Produces, on `ExecutorConfig` (all with defaults, placed after the existing defaulted fields):
  - `claude_execution: str = "local"` — env `RALPH_CLAUDE_EXECUTION`; valid values `local`, `agentcore`
  - `agentcore_runtime_arn: str = ""` — `RALPH_AGENTCORE_RUNTIME_ARN`
  - `agentcore_qualifier: str = "DEFAULT"` — `RALPH_AGENTCORE_QUALIFIER`
  - `agentcore_git_token_secret: str = ""` — `RALPH_AGENTCORE_GIT_TOKEN_SECRET`
  - `agentcore_model: str = ""` — `RALPH_AGENTCORE_MODEL`
  - `agentcore_small_model: str = ""` — `RALPH_AGENTCORE_SMALL_MODEL`
  - `agentcore_poll_interval_seconds: float = 5.0` — `RALPH_AGENTCORE_POLL_INTERVAL_SECONDS`
- Produces in `pyproject.toml`: `[project.optional-dependencies] agentcore = ["boto3[crt]>=1.45"]`.

- [ ] **Step 1: Write the failing tests** in `tests/executor/test_config_agentcore.py`, following the set-up pattern of `tests/executor/test_config_toml.py` (it shows how the user config path and env are isolated).

```python
def test_defaults_are_local(...):
    cfg = load_config()
    assert cfg.claude_execution == "local"
    assert cfg.agentcore_qualifier == "DEFAULT"
    assert cfg.agentcore_poll_interval_seconds == 5.0
    assert cfg.agentcore_runtime_arn == cfg.agentcore_git_token_secret == cfg.agentcore_model == ""

def test_env_overrides_toml(...):            # TOML says local, env says agentcore (+ the three required values)
    assert cfg.claude_execution == "agentcore"

def test_invalid_execution_value_is_config_error(...):
    # RALPH_CLAUDE_EXECUTION=remote -> ConfigError, message contains "claude_execution" and "agentcore"

@pytest.mark.parametrize("missing", ["agentcore_runtime_arn", "agentcore_git_token_secret", "agentcore_model"])
def test_agentcore_requires(missing, ...):
    # agentcore mode with that one value empty -> ConfigError whose message contains `missing`

def test_agentcore_requires_aws_library(monkeypatch, ...):
    # monkeypatch ralph_executor.config._aws_library_available to return False
    # -> ConfigError whose message contains "ralph[agentcore]"

def test_runtime_arn_must_look_like_an_arn(...):
    # "not-an-arn" -> ConfigError; "arn:aws:bedrock-agentcore:eu-west-2:123456789012:runtime/x-AbC" is accepted

def test_poll_interval_must_be_positive(...):   # 0 -> ConfigError

def test_local_mode_ignores_agentcore_fields(...):
    # local mode with empty agentcore values and no AWS library -> loads fine
```

- [ ] **Step 2: Run them** — `uv run --frozen pytest -q tests/executor/test_config_agentcore.py` — expect failures on the missing attributes.

- [ ] **Step 3: Implement.** Follow the existing wiring exactly: default constants, entries in `_TOML_KNOWN_KEYS`, dataclass fields, a `_RemoteSettings(NamedTuple)` with `_resolve_remote(toml_overrides, source_label) -> _RemoteSettings`, and the unpack plus constructor arguments in `load_config`. The cross-field checks live in `_resolve_remote`. Add `_aws_library_available() -> bool` (`importlib.util.find_spec("boto3") is not None`). The ARN check is the regex `^arn:aws[a-z-]*:bedrock-agentcore:[a-z0-9-]+:\d{12}:runtime/[A-Za-z0-9_-]+$`.

- [ ] **Step 4: Add the optional extra and refresh the lock.** Add the `agentcore` extra to `pyproject.toml`, add `[[tool.mypy.overrides]] module = ["boto3.*", "botocore.*"]` with `ignore_missing_imports = true`, then run `uv lock`. Verify the default install is unchanged: `uv sync --frozen` succeeds and `uv run --frozen python -c "import boto3"` fails with `ModuleNotFoundError` (this also settles spec assumption 12 for the local install).

- [ ] **Step 5: Document** the seven fields in the config table of `docs/runbooks/ralph-setup.md`, and add their env names to the `delenv` lists in the two existing config test files.

- [ ] **Step 6: Run the full gate** (Global Constraints) and commit: `feat(config): claude_execution flag and agentcore settings`.

---

### Task 2: `spawn_claude_p` becomes a composer (local behaviour unchanged)

**Confidence:** 92%

**Files:**
- Modify: `ralph_executor/outcome.py`, `ralph_executor/claude_spawn.py`
- Test: `tests/executor/test_claude_spawn_composer.py`; all of `tests/executor/test_claude_spawn*.py` must pass untouched

**Interfaces:**
- Produces in `ralph_executor/outcome.py`:
  ```python
  @dataclass(frozen=True)
  class SessionResult:
      stdout: str
      stderr: str
      exit_code: int
      duration_seconds: float
      claude_failed: bool          # Claude itself exited non-zero or was killed at the timeout
      command: list[str]           # what autobug records as the crashed command
      env: dict[str, str]          # what autobug records as the environment
  ```
- Produces in `ralph_executor/claude_spawn.py`:
  - `_run_local_session(cfg: ExecutorConfig, pbi: PBI, effective_cwd: Path, effective_pbi_dir: Path) -> SessionResult`
  - `_finish_session(cfg: ExecutorConfig, pbi: PBI, effective_cwd: Path, effective_pbi_dir: Path, session: SessionResult) -> ClaudeOutcome`
  - `spawn_claude_p` unchanged in signature: `_resolve_spawn_paths` → `_run_local_session` → `_finish_session`.

- [ ] **Step 1: Write the failing tests.**

```python
def test_finish_session_skips_autobug_when_claude_did_not_fail(monkeypatch, cfg_for_repo, ...):
    # session = SessionResult(stdout="", stderr="runner failed at clone: x", exit_code=1,
    #                         duration_seconds=1.0, claude_failed=False, command=["agentcore"], env={})
    # patch ralph_executor.autobug.detect_subprocess_crash with a recorder
    outcome = claude_spawn._finish_session(cfg, pbi, cwd, pbi_dir, session)
    assert outcome.kind == "error" and recorder.calls == []

def test_finish_session_calls_autobug_when_claude_failed(...):
    # same but claude_failed=True -> recorder called once with exit_code=1 and command == session.command

def test_local_session_marks_claude_failed_on_nonzero_exit(fake_claude_binary, ...):
    # fake claude exits 3 -> _run_local_session(...).claude_failed is True and .exit_code == 3

def test_local_session_success_is_not_claude_failed(...):   # exit 0 -> claude_failed is False
```

- [ ] **Step 2: Run them** — expect `AttributeError` on `_finish_session`.

- [ ] **Step 3: Refactor.** Move the body of `spawn_claude_p` from `_build_argv` through the computation of `stdout_text`, `stderr_text` and `duration` into `_run_local_session` (returning `claude_failed = returncode != 0`, `command = argv`, `env = env`). Move everything from the PR lookup to `return outcome` into `_finish_session`, changing the autobug condition to `outcome.kind == "error" and session.claude_failed and getattr(cfg, "autobug_enabled", True)` and reading `exit_code`, `stderr`, `command`, `env` from `session`. No behaviour changes for a local session: a local error always has `claude_failed=True`.

- [ ] **Step 4: Run** `uv run --frozen pytest -q tests/executor` — every existing test passes without edits, plus the four new ones.

- [ ] **Step 5: Full gate and commit:** `refactor(claude_spawn): split session from finish step`.

---

### Task 3: The job format on ralph's side

**Confidence:** 95%

**Files:**
- Create: `ralph_executor/remote/__init__.py`, `ralph_executor/remote/work_package.py`
- Test: `tests/executor/remote/__init__.py`, `tests/executor/remote/test_work_package.py`

**Interfaces:**
- Produces:
  ```python
  CONTRACT_VERSION = 1
  PROTECTED_PBI_FILES = frozenset({"CLAIM.json", ".ralph-state.json"})
  MAX_PBI_FILES_BYTES = 1_000_000
  ALLOWED_ENV_NAMES = frozenset({"BASH_MAX_TIMEOUT_MS", "RALPH_AUTOBUG_DEPTH", "BETTER_MEMORY_PROJECT"})

  class WorkPackageError(Exception): ...

  def read_pbi_files(pbi_dir: Path) -> dict[str, str]
  def job_branch(pbi: PBI, pbi_dir: Path) -> str
  def build_job(cfg: ExecutorConfig, pbi: PBI, *, branch: str, standing_prompt: str,
                pbi_files: Mapping[str, str], job_env: Mapping[str, str],
                git_author_name: str, git_author_email: str) -> dict[str, Any]
  def apply_pbi_files(pbi_dir: Path, *, sent: Mapping[str, str], returned: Mapping[str, str]) -> None
  ```
- Job keys, exactly: `contract_version`, `pbi_id`, `pbi_type`, `git_host`, `target_repo_url`, `base_branch`, `branch`, `git_token_secret`, `gh_owner`, `git_author_name`, `git_author_email`, `model`, `small_model` (`None` when the config value is empty), `session_timeout_seconds`, `permission_mode`, `env`, `standing_prompt`, `pbi_files`.

- [ ] **Step 1: Write the failing tests.**

```python
def test_read_skips_protected_and_uses_posix_relative_paths(tmp_path):
    # files: PBI.md, HISTORY.md, CLAIM.json, .ralph-state.json, notes/extra.md
    assert read_pbi_files(d) == {"PBI.md": ..., "HISTORY.md": ..., "notes/extra.md": ...}

def test_read_rejects_non_utf8(tmp_path):            # a file with b"\xff\xfe\x00" -> WorkPackageError naming the file
def test_read_rejects_over_one_megabyte(tmp_path):   # 600_000 + 500_000 bytes -> WorkPackageError containing "1000000"

def test_crlf_round_trips_byte_identical(tmp_path):  # Review Focus 1
    (d / "PBI.md").write_bytes(b"line one\r\nline two\r\n")
    files = read_pbi_files(d)
    assert files["PBI.md"] == "line one\r\nline two\r\n"
    apply_pbi_files(d, sent=files, returned=files)
    assert (d / "PBI.md").read_bytes() == b"line one\r\nline two\r\n"

def test_branch_is_ralph_slash_id_for_feature_and_bug(...):
    assert job_branch(feature_pbi, d) == "ralph/WI-1"

def test_pr_feedback_branch_comes_from_pr_link(tmp_path):
    # PR-LINK.md containing "- **Branch:** ralph/WI-1234" and pbi.type == "pr-feedback"
    assert job_branch(pbi, d) == "ralph/WI-1234"

def test_pr_feedback_without_pr_link_falls_back(tmp_path):
    assert job_branch(pbi, d) == f"ralph/{pbi.id}"

def test_build_job_fields(cfg, pbi):
    job = build_job(cfg, pbi, branch="ralph/WI-1", standing_prompt="P", pbi_files={"PBI.md": "x"},
                    job_env={"BASH_MAX_TIMEOUT_MS": "900000"}, git_author_name="N", git_author_email="e@x")
    assert job["contract_version"] == 1 and job["git_host"] == "github"
    assert job["target_repo_url"] == pbi.target_info.clone_url and job["gh_owner"] == pbi.target_info.owner
    assert job["base_branch"] == cfg.main_branch
    assert job["session_timeout_seconds"] == cfg.claude_session_timeout_seconds
    assert job["permission_mode"] == cfg.claude_permission_mode
    assert job["git_token_secret"] == cfg.agentcore_git_token_secret and job["model"] == cfg.agentcore_model
    assert job["small_model"] is None                      # empty config value
    assert set(job) == {...the eighteen keys listed under Interfaces...}

def test_build_job_rejects_env_outside_allowlist(...):     # job_env={"PATH": "x"} -> WorkPackageError
def test_build_job_rejects_non_github_host(...):           # target_info.host == "dev.azure.com" -> WorkPackageError
def test_build_job_requires_target_info(...):              # pbi.target_info is None -> WorkPackageError

def test_apply_writes_creates_and_deletes(tmp_path):
    # sent {"PBI.md","STUCK.md"}; returned {"PBI.md": new, "HISTORY.md": h}
    # -> PBI.md rewritten, HISTORY.md created, STUCK.md deleted

def test_apply_never_touches_protected(tmp_path):
    # returned contains "CLAIM.json"; CLAIM.json on disk is unchanged; a CLAIM.json absent from `returned` is not deleted

@pytest.mark.parametrize("bad", ["../x.md", "/abs.md", "a/../../x.md", "C:\\x.md", "a\\b.md", ""])
def test_apply_rejects_paths_outside_the_pbi_dir(tmp_path, bad):
    # WorkPackageError, and no file was written or deleted
```

- [ ] **Step 2: Run them** — expect import errors.

- [ ] **Step 3: Implement.** Read and write bytes (`read_bytes().decode("utf-8")`, `write_bytes(text.encode("utf-8"))`). The size cap is on the sum of encoded byte lengths. `apply_pbi_files` validates every path in `returned` before writing anything. `git_host` is `"github"` when `pbi.target_info.host == "github.com"`. The `PR-LINK.md` branch line is matched with `^- \*\*Branch:\*\*\s*(\S+)\s*$` (multiline).

- [ ] **Step 4: Run** the new tests, then the full gate. **Commit:** `feat(remote): work package builder and write-back`.

---

### Task 4: The AgentCore client

**Confidence:** 92%

**Files:**
- Create: `ralph_executor/remote/client.py`
- Test: `tests/executor/remote/test_client.py`

**Interfaces:**
- Produces:
  ```python
  class RemoteUnavailable(Exception): ...    # the job could not be started
  class RemoteJobRejected(Exception): ...    # the runner refused the job
  class RemoteCallFailed(Exception): ...     # a poll call failed
  class RemoteGaveUp(Exception): ...         # raised by run_loop (Task 6)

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

  def new_session_id(instance_id: str, pbi_id: str) -> str
  def region_from_arn(runtime_arn: str) -> str
  class AgentCoreClient:                      # implements RunnerClient
      def __init__(self, *, runtime_arn: str, qualifier: str, session_id: str, boto_client: Any | None = None) -> None
  ```
- Wire format, verified against the deployed runtime on 2027-01-01:
  - `boto_client.invoke_agent_runtime(agentRuntimeArn=..., runtimeSessionId=..., qualifier=..., contentType="application/json", accept="application/json", payload=<bytes>)`; the reply body is `response["response"].read()` (JSON bytes).
  - `boto_client.stop_runtime_session(agentRuntimeArn=..., runtimeSessionId=..., qualifier=...)`.
  - Request bodies: `{"action": "start", "job": {...}}` and `{"action": "poll", "job_id": ..., "since": ...}`.
  - Replies: `{"job_id": "..."}`, or `{"error": {"code": "invalid_job" | "busy", "message": "..."}}`; poll replies `{"state", "events", "next", "result"}`.

- [ ] **Step 1: Write the failing tests** with a hand-written fake boto client (records calls; returns `{"response": io.BytesIO(json_bytes)}` or raises).

```python
def test_session_id_shape():                       # Review Focus 5
    sid = new_session_id("my instance/01", "PR-feedback-" + "x" * 300 + "-r2")
    assert 33 <= len(sid) <= 128 and re.fullmatch(r"[A-Za-z0-9_-]+", sid)
    assert sid.startswith("ralph-")
    assert new_session_id("a", "b") != new_session_id("a", "b")

def test_region_from_arn():
    assert region_from_arn("arn:aws:bedrock-agentcore:eu-west-2:123456789012:runtime/x") == "eu-west-2"

def test_start_returns_job_id_and_sends_the_job(fake):
    # reply {"job_id": "abc"} -> "abc"; the payload sent decodes to {"action": "start", "job": job}

def test_start_failure_is_remote_unavailable(fake):
    # fake raises RuntimeError("ExpiredToken") -> RemoteUnavailable whose str contains "ExpiredToken"

def test_start_rejection_is_remote_job_rejected(fake):
    # reply {"error": {"code": "invalid_job", "message": "bad branch"}} -> RemoteJobRejected containing "bad branch"

def test_start_with_unreadable_reply_is_remote_unavailable(fake):   # body b"<html>" -> RemoteUnavailable

def test_poll_maps_reply(fake):
    # {"state": "running", "events": ["1s text:hi"], "next": 1, "result": None}
    # -> PollResult("running", ["1s text:hi"], 1, None)

def test_poll_failure_is_remote_call_failed(fake):  # raises, or reply lacks "state" -> RemoteCallFailed
def test_stop_calls_stop_runtime_session_with_the_same_session(fake): ...
```

- [ ] **Step 2: Run them** — expect import errors.

- [ ] **Step 3: Implement.** When `boto_client` is `None`, build it inside `__init__`: `boto3.Session(region_name=region_from_arn(runtime_arn)).client("bedrock-agentcore", config=botocore.config.Config(retries={"max_attempts": 4, "mode": "standard"}))`, with both imports inside the method. `start` and `poll` catch `Exception` (not `BaseException`) around the call and the decode. `new_session_id` is `ralph-<instance>-<pbi>-<uuid4 hex>` with characters outside `[A-Za-z0-9_-]` replaced by `-` and the `<instance>-<pbi>` part cut so the whole is at most 128 characters.

- [ ] **Step 4: Run** the new tests and the full gate. **Commit:** `feat(remote): AgentCore runner client`.

---

### Task 5: One remote session

**Confidence:** 92%

**Files:**
- Create: `ralph_executor/remote/session.py`
- Test: `tests/executor/remote/test_session.py`

**Interfaces:**
- Consumes: Task 3's four functions and `WorkPackageError`; Task 4's `RunnerClient`, `PollResult`, exceptions, `AgentCoreClient`, `new_session_id`; `SessionResult` from Task 2.
- Produces:
  ```python
  SESSION_ALLOWANCE_SECONDS = 180.0
  MAX_CONSECUTIVE_POLL_FAILURES = 3

  def run_remote_session(
      cfg: ExecutorConfig, pbi: PBI, *, worktree: Path, pbi_dir: Path,
      standing_prompt: str, job_env: Mapping[str, str],
      client: RunnerClient | None = None,
      sleep: Callable[[float], None] = time.sleep,
      monotonic: Callable[[], float] = time.monotonic,
  ) -> SessionResult
  ```
- Raises `RemoteUnavailable` (only from `client.start`) and `KeyboardInterrupt`. Everything else becomes a `SessionResult`.
- Result mapping (spec, "How results map"):

  | Condition | `exit_code` | `claude_failed` | `stderr` contains |
  |---|---|---|---|
  | `claude.exit_code == 0`, no `runner_error` | 0 | False | `stderr_tail` |
  | `claude.killed == "timeout"` | -1 | True | `[ralph] claude session exceeded <N>s and was killed` |
  | `claude.exit_code != 0` | that code | True | `stderr_tail` |
  | `runner_error` set | 1 | False | `runner failed at <stage>: <message>` |
  | job unknown, deadline passed, or 3 poll failures in a row | 1 | False | `remote session lost` |
  | `RemoteJobRejected`, `WorkPackageError`, unpushed local commits, no git identity, malformed result | 1 | False | the reason |

  `stdout` is the progress lines joined with newlines. `command` is `["agentcore", cfg.agentcore_runtime_arn, pbi.id]`. `env` is `dict(os.environ)`.

- [ ] **Step 1: Write the failing tests.** Use a scripted fake client (a list of `PollResult`s or exceptions to return in order; records `start`, `poll` and `stop` calls), a real git worktree made with the existing `fake_repo` fixture plus a bare `origin`, a fake `sleep` that advances a fake clock, and a helper `done(claude=..., git=..., pbi_files=..., runner_error=None)` that builds a result dict.

```python
def test_success_writes_files_back_and_returns_zero(...):
    # result pbi_files adds HISTORY.md text and a STUCK.md
    assert r.exit_code == 0 and r.claude_failed is False
    assert (pbi_dir / "STUCK.md").exists() and fake.stopped == 1
    assert "1s text:hello" in r.stdout

def test_progress_lines_are_logged_with_claude_prefix(caplog, ...):   # "[claude] 1s text:hello" in caplog.text
def test_poll_cursor_advances(...):                                   # since values seen by the fake: 0, 2, 5

def test_claude_nonzero_exit(...):        # exit_code 2 -> r.exit_code == 2, r.claude_failed is True
def test_timeout_kill(...):               # killed "timeout" -> exit -1, claude_failed True,
                                          # f"exceeded {cfg.claude_session_timeout_seconds}s and was killed" in r.stderr
def test_runner_error(...):               # {"stage": "clone", "message": "boom"} -> exit 1, claude_failed False,
                                          # "runner failed at clone: boom" in r.stderr; PBI files still written back
def test_unknown_job_is_session_lost(...):        # PollResult("unknown", [], 0, None) -> exit 1, "remote session lost"
def test_deadline_is_session_lost(...):           # always "running"; fake clock passes timeout + 180 -> lost, stopped once
def test_three_poll_failures_is_session_lost(...):
def test_two_poll_failures_then_success_recovers(...):

def test_start_unavailable_propagates_and_stops(...):
    with pytest.raises(RemoteUnavailable): run_remote_session(...)
    assert fake.stopped == 1

def test_job_rejected_is_an_error_result(...):    # RemoteJobRejected("bad branch") -> exit 1, "bad branch" in r.stderr

def test_unpushed_local_commits_refuse_to_send(...):
    # commit in the worktree that is on no origin ref -> exit 1, "on no origin ref" in r.stderr, fake.started == 0

def test_missing_git_identity_refuses_to_send(monkeypatch, ...):
    # patch session._git_identity to raise WorkPackageError("no git identity") -> exit 1, fake.started == 0

def test_job_carries_identity_branch_and_files(...):
    # the job the fake received has git_author_name/email from the worktree's identity,
    # branch == "ralph/<id>", pbi_files without CLAIM.json

def test_malformed_result_is_an_error_not_a_crash(...):     # Review Focus 2
    # PollResult("done", [], 0, {"claude": "nope"}) and PollResult("done", [], 0, None)
    # -> exit 1, "malformed" in r.stderr, no exception

def test_hostile_returned_path_is_an_error(...):            # pbi_files {"../evil": "x"} -> exit 1, nothing written

def test_keyboard_interrupt_stops_the_session(...):          # Review Focus 3
    # fake.poll raises KeyboardInterrupt -> propagates, fake.stopped == 1

def test_stop_failure_is_logged_not_raised(caplog, ...):     # Review Focus 4
    # fake.stop raises RuntimeError -> result still returned with exit 0, warning in caplog

def test_worktree_is_fast_forwarded_after_the_session(...):
    # before returning "done", the fake pushes a commit to origin ralph/<id> from a second clone
    # -> worktree HEAD == that commit afterwards

def test_fast_forward_failure_warns_and_continues(caplog, ...):
    # origin branch diverged from the worktree -> exit code unaffected, warning logged

def test_sync_skipped_when_job_branch_is_not_the_worktree_branch(...):   # pr-feedback case: no merge attempted
```

- [ ] **Step 2: Run them** — expect import errors.

- [ ] **Step 3: Implement** in this order inside `run_remote_session`: guard (`git rev-list --count HEAD --not --remotes=origin` in the worktree must print `0`) → identity (`git var GIT_AUTHOR_IDENT`, parsed as `<name> <<email>> <timestamp> <tz>`) → `read_pbi_files` → `job_branch` → `build_job` → create the client when none was injected (`AgentCoreClient(runtime_arn=cfg.agentcore_runtime_arn, qualifier=cfg.agentcore_qualifier, session_id=new_session_id(cfg.instance_id, pbi.id))`) → `try: start; poll loop; apply_pbi_files; finally: stop` (stop wrapped so its own failure only logs) → worktree sync. Poll every `cfg.agentcore_poll_interval_seconds`; deadline is `cfg.claude_session_timeout_seconds + SESSION_ALLOWANCE_SECONDS` from a successful start. Sync is `git fetch origin` then, when `git rev-parse --abbrev-ref HEAD` equals the job's branch and `origin/<branch>` exists, `git merge --ff-only origin/<branch>`. All git calls use `run_text` with `cwd=worktree`. Log turns, cost, compactions and any `uncommitted` list (warning) from the result; decide nothing from them.

- [ ] **Step 4: Run** the new tests and the full gate. **Commit:** `feat(remote): remote session loop`.

---

### Task 6: Wire the flag into ralph

**Confidence:** 91%

**Files:**
- Modify: `ralph_executor/claude_spawn.py`, `ralph_executor/iteration.py`, `ralph_executor/cli.py`
- Test: `tests/executor/test_claude_spawn_remote.py`, `tests/executor/test_iteration_remote_unavailable.py`, `tests/executor/test_cli_remote_gave_up.py`

**Interfaces:**
- Consumes: `run_remote_session`, `RemoteUnavailable`, `RemoteGaveUp`.
- Produces:
  - `claude_spawn._remote_job_env(cfg: ExecutorConfig, pbi: PBI) -> dict[str, str]` — `BASH_MAX_TIMEOUT_MS` always; `BETTER_MEMORY_PROJECT` when `pbi.target_info` is set; `RALPH_AUTOBUG_DEPTH="1"` when `_pbi_frontmatter_has_signature(pbi)`. Same values `_build_subprocess_env` sets.
  - `claude_spawn._run_remote_session(cfg, pbi, effective_cwd, effective_pbi_dir) -> SessionResult` — composes the prompt with `compose_prompt(_queue_repo_root_for_spawn(cfg) / "prompt", pbi.type)` and calls `run_remote_session`.
  - `spawn_claude_p` dispatches on `cfg.claude_execution == "agentcore"`.
  - `iteration.IterationOutcome` gains `"remote_unavailable"`; `IterationResult` gains `detail: str | None = None`; `iteration.REMOTE_UNAVAILABLE_LIMIT = 5`.
  - `cli.run_loop_with_autobug` returns `3` on `RemoteGaveUp`.

- [ ] **Step 1: Write the failing tests.**

```python
# test_claude_spawn_remote.py
def test_agentcore_mode_dispatches_to_remote(monkeypatch, cfg_for_repo, ...):
    # cfg with claude_execution="agentcore"; patch claude_spawn.run_remote_session with a recorder returning
    # SessionResult(exit_code=0, ...); patch _query_open_pr_via_gh -> None
    outcome = spawn_claude_p(cfg, pbi, pbi_dir=pbi_dir)
    assert outcome.kind == "partial"
    assert recorder.kwargs["standing_prompt"] == compose_prompt(queue_root / "prompt", pbi.type)
    assert recorder.kwargs["job_env"]["BASH_MAX_TIMEOUT_MS"] == str(cfg.bash_max_timeout_ms)
    assert recorder.kwargs["worktree"] == pbi.work_worktree

def test_local_mode_never_calls_remote(...):                 # recorder not called; fake claude binary ran
def test_remote_uses_the_same_finish_step(...):              # _query_open_pr_via_gh returns a URL, checks pass -> "pr_created"
def test_remote_runner_failure_does_not_call_autobug(...):   # SessionResult(exit_code=1, claude_failed=False) -> "error", no autobug
def test_remote_unavailable_propagates(...):                 # run_remote_session raises -> spawn_claude_p raises RemoteUnavailable
def test_remote_job_env_matches_local_env(...):
    # for each key in _remote_job_env(cfg, pbi): value == _build_subprocess_env(cfg, pbi, pbi_dir)[key]

# test_iteration_remote_unavailable.py
def test_execute_current_downgrades_remote_unavailable(monkeypatch, ...):
    # patch iteration.spawn_claude_p to raise RemoteUnavailable("ExpiredToken")
    assert result.outcome == "remote_unavailable" and result.detail == "ExpiredToken"
    # attempts frontmatter unchanged; PBI still in current/; autobug detect_python_crash not called

def test_run_loop_sleeps_after_remote_unavailable(monkeypatch, ...):
    # iterate_once yields remote_unavailable twice then idle...; time.sleep recorded
    # with cfg.iteration_sleep_seconds after each remote_unavailable round

def test_run_loop_gives_up_after_five_in_a_row(monkeypatch, ...):
    # five remote_unavailable results are yielded, then RemoteGaveUp is raised; str contains the last detail

def test_other_outcome_resets_the_count(monkeypatch, ...):
    # 4 x remote_unavailable, ran_partial, 4 x remote_unavailable -> no RemoteGaveUp (bounded by max_iterations=9)

# test_cli_remote_gave_up.py
def test_run_loop_with_autobug_returns_3_and_files_no_bug(monkeypatch, ...):
    # run_loop raises RemoteGaveUp("ExpiredToken") -> return value 3; autobug.detect_python_crash not called;
    # an ERROR log line contains "ExpiredToken"
```

- [ ] **Step 2: Run them** — expect failures.

- [ ] **Step 3: Implement.**
  - `claude_spawn.py`: import `run_remote_session` at module level (so tests can patch `claude_spawn.run_remote_session`); add the two helpers; dispatch in `spawn_claude_p`.
  - `iteration.py`: in `_execute_current`, add `except RemoteUnavailable as exc:` beside the existing `PushRebaseConflict` clause around `_run_ralph`, log a warning, and return `IterationResult(outcome="remote_unavailable", pbi_id=current.id, detail=str(exc))` without persisting. In `run_loop`, keep a `consecutive_remote_unavailable` counter next to `consecutive_idle`; after yielding, a `remote_unavailable` result increments it, any other outcome zeroes it; at `REMOTE_UNAVAILABLE_LIMIT` raise `RemoteGaveUp(f"runner unreachable for {n} rounds in a row; last error: {detail}")`; otherwise sleep `cfg.iteration_sleep_seconds` after a `remote_unavailable` round. The `max_iterations` return still comes first.
  - `cli.py`: add `except RemoteGaveUp as exc:` before the `except BaseException` clause in `run_loop_with_autobug`; log at error level; `return 3`.

- [ ] **Step 4: Run** `uv run --frozen pytest -q tests/executor` and the full gate. **Commit:** `feat: agentcore execution mode behind claude_execution flag`.

---

### Task 7: Runner job validation and the ralph→runner contract test

**Confidence:** 94%

**Files:**
- Create: `runner/ralph_runner/__init__.py`, `runner/ralph_runner/contract.py`
- Modify: `pyproject.toml` — `[tool.pytest.ini_options] pythonpath = ["runner"]`; `[tool.mypy] mypy_path = "runner"` and `"runner/ralph_runner"` added to `files`
- Test: `tests/runner/__init__.py`, `tests/runner/test_contract.py`, `tests/contract/__init__.py`, `tests/contract/test_job_contract.py`

**Interfaces:**
- Produces:
  ```python
  CONTRACT_VERSION = 1
  ALLOWED_ENV_NAMES = frozenset({"BASH_MAX_TIMEOUT_MS", "RALPH_AUTOBUG_DEPTH", "BETTER_MEMORY_PROJECT"})
  PERMISSION_MODES = frozenset({"acceptEdits", "auto", "bypassPermissions", "default", "dontAsk", "plan"})

  class JobRejected(ValueError): ...

  @dataclass(frozen=True)
  class Job:
      pbi_id: str; pbi_type: str; git_host: str; target_repo_url: str; base_branch: str; branch: str
      git_token_secret: str; gh_owner: str; git_author_name: str; git_author_email: str
      model: str; small_model: str | None; session_timeout_seconds: int; permission_mode: str
      env: dict[str, str]; standing_prompt: str; pbi_files: dict[str, str]

  def validate_job(raw: object, *, allow_local_repo: bool = False) -> Job
  ```
- Rules: `contract_version == 1`; `pbi_id` matches `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`; `pbi_type` in `feature|bug|pr-feedback`; `git_host == "github"`; `target_repo_url` matches `^https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+?(\.git)?$` (with `allow_local_repo=True`, a `file://` URL is also accepted — tests only); `base_branch` and `branch` match `^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$` and contain no `..`; `session_timeout_seconds` is an `int` in 1..28800; `permission_mode` in `PERMISSION_MODES`; `model` (and `small_model` when not `None`) match `^[A-Za-z0-9._:/-]+$`; `env` keys within `ALLOWED_ENV_NAMES`, values strings; `pbi_files` keys are relative POSIX paths with no empty, `.` or `..` segment, no backslash, no drive or leading slash; `standing_prompt`, `git_token_secret`, `gh_owner`, `git_author_name`, `git_author_email` are non-empty strings with no newline. Unknown keys are rejected.

- [ ] **Step 1: Write the failing tests.**

```python
# tests/runner/test_contract.py
def test_valid_job_is_accepted():            # a full valid dict -> Job with the same values
def test_small_model_may_be_null(): ...
@pytest.mark.parametrize("field,value", [
    ("contract_version", 2), ("pbi_id", "../x"), ("pbi_id", "a b"), ("pbi_type", "chore"),
    ("git_host", "ado"), ("target_repo_url", "https://evil.example/x/y"),
    ("target_repo_url", "https://github.com/a/b/../../c"), ("target_repo_url", "file:///tmp/x"),
    ("branch", "-x"), ("branch", "a..b"), ("branch", "a b"), ("base_branch", ""),
    ("session_timeout_seconds", 0), ("session_timeout_seconds", "60"), ("session_timeout_seconds", True),
    ("permission_mode", "yolo"), ("model", "a b"), ("env", {"PATH": "/x"}), ("env", {"BASH_MAX_TIMEOUT_MS": 5}),
    ("pbi_files", {"../x": "y"}), ("pbi_files", {"/abs": "y"}), ("pbi_files", {"a\\b": "y"}),
    ("pbi_files", {"PBI.md": 5}), ("standing_prompt", ""), ("git_author_name", "a\nb"),
])
def test_rejections(field, value):           # JobRejected whose message contains the field name
def test_unknown_key_is_rejected():          # extra key "shell" -> JobRejected
def test_missing_key_is_rejected(): ...
def test_non_object_is_rejected():           # validate_job([]) and validate_job(None) -> JobRejected
def test_local_repo_only_when_allowed():     # file:// URL accepted only with allow_local_repo=True

# tests/contract/test_job_contract.py
def test_ralph_job_passes_runner_validation(cfg, pbi, tmp_path):
    job = build_job(cfg, pbi, branch=job_branch(pbi, pbi_dir), standing_prompt="P",
                    pbi_files=read_pbi_files(pbi_dir), job_env={"BASH_MAX_TIMEOUT_MS": "900000"},
                    git_author_name="N", git_author_email="e@x")
    parsed = validate_job(json.loads(json.dumps(job)))
    assert parsed.pbi_id == pbi.id and parsed.pbi_files == job["pbi_files"]

def test_constants_agree():
    assert work_package.CONTRACT_VERSION == contract.CONTRACT_VERSION
    assert work_package.ALLOWED_ENV_NAMES == contract.ALLOWED_ENV_NAMES
    assert contract.PERMISSION_MODES == config._VALID_CLAUDE_PERMISSION_MODES
```

- [ ] **Step 2: Run them** — expect import errors.
- [ ] **Step 3: Implement** `validate_job`; standard library only.
- [ ] **Step 4: Run** `uv run --frozen pytest -q tests/runner tests/contract`, then the full gate (mypy now also checks `runner/ralph_runner`). **Commit:** `feat(runner): job validation and contract test`.

---

### Task 8: The runner's job execution

**Confidence:** 90%

**Files:**
- Create: `runner/ralph_runner/gitops.py`, `runner/ralph_runner/claude_run.py`, `runner/ralph_runner/job.py`
- Test: `tests/runner/conftest.py`, `tests/runner/test_job.py`, `tests/runner/test_claude_run.py`; extend `tests/contract/test_job_contract.py`

**Interfaces:**
- Consumes: `Job` from Task 7.
- Produces:
  ```python
  # gitops.py
  def git_env(base: Mapping[str, str], *, token: str, author_name: str, author_email: str, askpass_path: Path) -> dict[str, str]
  # claude_run.py
  @dataclass(frozen=True)
  class ClaudeRun:
      exit_code: int; killed: str | None; duration_seconds: float
      num_turns: int | None; cost_usd: float | None; compactions: int; stderr_tail: str
  def summarise(event: Mapping[str, Any]) -> str | None
  def run_claude(job: Job, *, clone: Path, pbi_dir: Path, standing_path: Path, env: Mapping[str, str],
                 claude_command: Sequence[str], on_event: Callable[[str], None]) -> ClaudeRun
  # job.py
  def run_job(job: Job, *, token: str, work_root: Path,
              claude_command: Sequence[str] = ("claude",),
              on_event: Callable[[str], None] = lambda _line: None) -> dict[str, Any]
  ```
- `run_job` never raises for job failures; it returns the result dict from the spec:
  - `claude`: `exit_code`, `killed`, `duration_seconds`, `num_turns`, `cost_usd`, `compactions`, `stderr_tail` — or `None` when Claude never ran
  - `git`: `branch`, `resumed`, `start_sha`, `head_sha`, `remote_sha`, `pushed_by` (`claude` | `runner` | `nothing to push`), `commits`, `uncommitted` — or `None` when the clone failed
  - `pbi_files`: the job's files as they are afterwards (the job's own files when Claude never ran)
  - `runner_error`: `None` or `{"stage": "clone" | "checkout" | "push" | "internal", "message": str}`

- [ ] **Step 1: Write the test fixtures** in `tests/runner/conftest.py`: `origin` (a bare repository with one commit on `main`, addressed by a `file://` URL), `make_job(**overrides)` (a valid `Job` via `validate_job(..., allow_local_repo=True)`), and `fake_claude(body: str) -> list[str]` returning `[sys.executable, <script path>]` for a script that reads its own argv and environment. Each fake prints stream-json lines, including a final `{"type": "result", "subtype": "success", "num_turns": 3, "total_cost_usd": 0.01}`.

- [ ] **Step 2: Write the failing tests.**

```python
# test_job.py
def test_new_branch_runner_pushes(origin, ...):
    # fake claude: append a line to README.md, `git commit`, no push
    assert r["runner_error"] is None and r["git"]["pushed_by"] == "runner" and r["git"]["resumed"] is False
    assert <origin has branch ralph/WI-1 at r["git"]["head_sha"]>
    assert r["claude"]["exit_code"] == 0 and r["claude"]["num_turns"] == 3 and r["claude"]["cost_usd"] == 0.01

def test_claude_pushes_itself(...):          # fake commits and pushes -> pushed_by == "claude"
def test_no_commit_nothing_to_push(...):     # fake exits 0 without committing -> "nothing to push"; origin has no such branch
def test_existing_remote_branch_is_resumed(origin, ...):
    # origin already has ralph/WI-1 with a file step1.md; the fake asserts step1.md exists, then commits step2.md
    assert r["git"]["resumed"] is True and <origin branch contains both files>

def test_pbi_files_round_trip(...):
    # job.pbi_files {"PBI.md": "a", "HISTORY.md": "h"}; fake reads $RALPH_PBI_DIR/PBI.md, appends to HISTORY.md, writes STUCK.md
    assert r["pbi_files"]["HISTORY.md"].startswith("h") and "STUCK.md" in r["pbi_files"] and r["pbi_files"]["PBI.md"] == "a"

def test_claude_sees_the_expected_environment_and_arguments(...):
    # the fake dumps selected env and argv to a file under $RALPH_PBI_DIR
    # env: CLAUDE_CODE_USE_BEDROCK == "1", ANTHROPIC_MODEL == job.model, GH_OWNER == job.gh_owner, GH_TOKEN == token,
    #      GIT_TERMINAL_PROMPT == "0", GIT_AUTHOR_NAME == job.git_author_name, BASH_MAX_TIMEOUT_MS from job.env,
    #      RALPH_PBI_DIR is an existing directory outside the clone
    # argv contains "--output-format", "stream-json", "--verbose", "--permission-mode", job.permission_mode, "-p"
    # and the -p text reads "Read <standing path> for your standing instructions, then work the PBI in <pbi dir>."
    # the standing prompt file's content == job.standing_prompt
    # ANTHROPIC_DEFAULT_HAIKU_MODEL is absent when job.small_model is None

def test_commit_uses_the_job_identity(...):  # `git log -1 --format=%an/%ae` on origin's branch == job identity
def test_nonzero_exit_is_reported_not_raised(...):   # fake exits 4 -> claude.exit_code == 4, runner_error is None; commits still pushed
def test_clone_failure_is_a_runner_error(...):
    # target_repo_url -> a missing path -> runner_error["stage"] == "clone", claude is None, git is None,
    # pbi_files == job.pbi_files
def test_push_failure_is_a_runner_error(origin, ...):
    # origin gets a pre-receive hook that rejects -> runner_error["stage"] == "push"; pbi_files still returned
def test_uncommitted_files_are_listed_not_committed(...):  # fake leaves scratch.txt -> "scratch.txt" in one of git.uncommitted
def test_token_never_appears_in_the_result(...):
    # fake prints $GH_TOKEN in a text event and writes it into HISTORY.md
    assert token not in json.dumps(r) and token not in "\n".join(events)
def test_work_directory_is_removed(...):     # work_root is empty afterwards, on success and on clone failure
def test_token_is_not_written_to_git_config(...):  # the fake copies .git/config into $RALPH_PBI_DIR; token not in it

# test_claude_run.py
def test_summarise_assistant_tool_use_and_text(): ...   # "tool:Bash git status", "text:hello"; None for unknown types
def test_compactions_are_counted(...):       # stream has {"type":"system","subtype":"compact_boundary"} and
                                             # {"type":"system","status":"compacting"} -> compactions == 2
def test_non_json_lines_become_raw_events(...):
def test_timeout_kills_and_reports(...):     # job.session_timeout_seconds == 1; fake sleeps 30
    assert run.killed == "timeout" and run.exit_code != 0 and run.duration_seconds < 10
def test_events_are_delivered_as_they_arrive(...):   # on_event called before the process exits (fake prints, then waits on a file)

# tests/contract/test_job_contract.py (add)
def test_runner_result_applies_to_ralph_pbi_dir(tmp_path, ...):
    # run_job with a fake claude that edits HISTORY.md and adds STUCK.md
    # -> work_package.apply_pbi_files(pbi_dir, sent=job.pbi_files, returned=result["pbi_files"]) succeeds
    # and the PBI dir matches result["pbi_files"]
```

- [ ] **Step 3: Run them** — expect import errors.

- [ ] **Step 4: Implement**, carrying these behaviours over from the reference file (they were measured; do not redesign them):
  - `git_env`: the askpass script body, `GIT_ASKPASS`, `RALPH_GIT_TOKEN`, `GH_TOKEN`, `GIT_TERMINAL_PROMPT=0`, plus `GIT_AUTHOR_*` / `GIT_COMMITTER_*` from the job.
  - Clone: `git clone --depth 1 --branch <base> <url> <clone>`; resume when `git ls-remote --heads origin <branch>` is non-empty (`git fetch --depth 1 origin <branch>:<branch>` then `git checkout <branch>`), else `git checkout -b <branch>`.
  - Claude's environment and argv as in the reference's step 3, with `--permission-mode` from the job, `ANTHROPIC_DEFAULT_HAIKU_MODEL` only when `small_model` is set, and the job's `env` entries added.
  - `summarise` as in the reference. Event lines are `"<seconds>s <summary>"`.
  - Compaction detection: `type == "system"` and (`status == "compacting"` or `subtype == "compact_boundary"`). Count only; never kill.
  - Timeout: a `threading.Timer`; kill with `os.killpg(pid, SIGKILL)` where `os.killpg` exists, else `proc.kill()`. Start Claude with `start_new_session=True`.
  - Clean-up decision: `head == start and not remote_sha` → `nothing to push`; `remote_sha == head` → `claude`; otherwise `git push -u origin <branch>` → `runner`, or `runner_error` stage `push`.
  - Differences from the reference: stderr is captured separately (last 4,000 characters become `stderr_tail`); no `gh pr list`; no outcome classification; PBI file paths may contain subdirectories; files are read and written as bytes; the token is replaced by `***` in every event line and in the serialised result.
  - The job directory is `work_root / "job-<random>"` with `repo/`, `pbi/<pbi_id>/` and the standing prompt file; it is removed in a `finally`.

- [ ] **Step 5: Run** `uv run --frozen pytest -q tests/runner tests/contract` and the full gate. **Commit:** `feat(runner): job execution`.

---

### Task 9: The runner's server and image

**Confidence:** 90%

**Files:**
- Create: `runner/ralph_runner/secrets.py`, `runner/ralph_runner/server.py`, `runner/Dockerfile`, `runner/README.md`
- Modify: `.dockerignore` only if it would exclude `runner/` or `skills/` (it does not today)
- Test: `tests/runner/test_server.py`, `tests/packaging/test_runner_dockerfile.py`

**Interfaces:**
- Consumes: `validate_job`, `JobRejected`, `run_job`.
- Produces:
  ```python
  # secrets.py
  def read_git_token(secret_id: str) -> str      # plain text, or the first value of a JSON object
  # server.py
  MAX_EVENTS_PER_POLL = 200
  class JobManager:
      def __init__(self, run: Callable[[Job, Callable[[str], None]], dict[str, Any]]) -> None
      def start(self, raw_job: object) -> dict[str, Any]
      def poll(self, job_id: str, since: int) -> dict[str, Any]
      def busy(self) -> bool
  def handle(manager: JobManager, payload: Mapping[str, Any]) -> dict[str, Any]
  def make_run(token_reader: Callable[[str], str], work_root: Path,
               claude_command: Sequence[str] = ("claude",)) -> Callable[[Job, Callable[[str], None]], dict[str, Any]]
  def make_server(manager: JobManager, host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer
  def main() -> None
  ```
- Replies: `start` → `{"job_id": ...}` or `{"error": {"code": "invalid_job" | "busy", "message": ...}}`; `poll` → `{"state": "running" | "done" | "unknown", "events": [...], "next": <int>, "result": <dict or None>}`; any other action → `{"error": {"code": "unknown_action", "message": ...}}`.

- [ ] **Step 1: Write the failing tests.**

```python
# test_server.py  (JobManager with an injected `run` that blocks on a threading.Event)
def test_start_returns_job_id_and_becomes_busy(): ...
def test_invalid_job_is_rejected_with_code():       # {"error": {"code": "invalid_job", ...}}; not busy
def test_second_start_while_running_is_busy():      # code "busy"
def test_poll_returns_events_after_cursor():
    # run() emits "a","b","c" -> poll(id, 0) gives all three and next == 3; poll(id, 3) gives [] and next == 3
def test_poll_caps_events():                        # 450 events -> 200 per poll; three polls drain them
def test_poll_done_carries_result():                # after run() returns {"x": 1}: state "done", result == {"x": 1}; not busy
def test_poll_unknown_job():                        # {"state": "unknown", "events": [], "next": 0, "result": None}
def test_run_raising_becomes_internal_runner_error():
    # run() raises RuntimeError("boom") -> state "done", result["runner_error"] == {"stage": "internal", "message": <contains "boom">}
def test_ping_reflects_busy():                      # real server on port 0: GET /ping -> {"status": "HealthyBusy"} while
                                                    # running, {"status": "Healthy"} otherwise
def test_invocations_round_trip():                  # POST /invocations {"action":"poll","job_id":"nope","since":0} -> 200, state "unknown"
def test_bad_json_is_400_and_other_paths_404(): ...
def test_secret_token_failure_becomes_runner_error():
    # make_run(token_reader=<raises RuntimeError("denied")>, work_root=tmp_path)(job, on_event)
    # -> result["runner_error"] == {"stage": "token", "message": <contains "denied">}, claude is None, git is None,
    #    pbi_files == job.pbi_files

# test_runner_dockerfile.py  (same parser and style as tests/packaging/test_dockerfile.py)
def test_base_image_is_node_22_slim(): ...
def test_runs_as_non_root_user(): ...               # a USER instruction that is not root/0, after the last RUN
def test_claude_code_is_pinned_by_build_arg():      # ARG CLAUDE_CODE_VERSION=2.1.358 and the npm install uses it
def test_git_host_arg_selects_pr_skill():           # ARG RALPH_GIT_HOST=github; COPY skills/pr-${RALPH_GIT_HOST} -> /home/ralph/.claude/skills/pr
def test_exposes_8080_and_runs_the_server():        # EXPOSE 8080; CMD runs module ralph_runner.server
def test_no_ralph_executor_in_image():              # no COPY whose source starts with "ralph_executor"
def test_no_secrets_or_aws_keys():                  # no ENV/ARG named like *TOKEN*, *SECRET*, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY
def test_installs_git_gh_boto3_requests(): ...
```

- [ ] **Step 2: Run them** — expect failures.

- [ ] **Step 3: Implement** the server from the reference's `Handler`, `handle` and `/ping`, restructured around `JobManager` (one job at a time, a lock around its state, the job on a daemon thread). `make_run` returns a `run` that reads the token with `token_reader(job.git_token_secret)` (failure → `runner_error` stage `token`) and calls `run_job(job, token=token, work_root=work_root, claude_command=claude_command, on_event=on_event)`; `main()` uses `make_run(read_git_token, Path("/tmp"))`. `read_git_token` imports `boto3` inside the function and uses the region from `AWS_REGION`. Keep the reference's `SIGTERM` handler and the 2 MB request limit.

- [ ] **Step 4: Write `runner/Dockerfile`** (build context is the repository root) from the reference Dockerfile at the top of the spec's "Starting point": `public.ecr.aws/docker/library/node:22-bookworm-slim`; apt `python3 python3-boto3 python3-requests git ca-certificates procps`; `gh` 2.63.2 for `linux_arm64` as in the spike; `ARG CLAUDE_CODE_VERSION=2.1.358` and `npm install -g @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}`; user `ralph` uid 10001; `ARG RALPH_GIT_HOST=github`; `COPY --chown=ralph:ralph skills/pr-${RALPH_GIT_HOST}/ /home/ralph/.claude/skills/pr/`; `COPY runner/ralph_runner/ /opt/ralph-runner/ralph_runner/`; `ENV PYTHONPATH=/opt/ralph-runner PYTHONUNBUFFERED=1`; `EXPOSE 8080`; `CMD ["python3", "-m", "ralph_runner.server"]`. `runner/README.md` is a short pointer to the runbook and to the contract tests.

- [ ] **Step 5: Run** `uv run --frozen pytest -q tests/runner tests/packaging` and the full gate. **Commit:** `feat(runner): HTTP server and image`.

---

### Task 10: Runbook, deployment and the live acceptance run

**Confidence:** 85% — ralph has never been run on this machine (there is no `~/.ralph/config.toml`), so local set-up surprises are possible, and the only way to remove that doubt is a run that pushes to GitHub, which needs the owner's go-ahead. Step 3 is that run in local mode before anything remote is tried. Everything remote-specific in this task was verified by spike on 2027-01-01.

**Files:**
- Create: `docs/runbooks/agentcore-runner.md`
- Delete: `docs/superpowers/plans/2027-01-01-agentcore-spike-runner-reference.py.txt`

**Interfaces:**
- Consumes: everything above. Produces no code.

- [ ] **Step 1: Write the runbook.** Sections: what the runner is; the two IAM roles (build role; runtime role with ECR pull, logs, `bedrock:InvokeModel` and `InvokeModelWithResponseStream` on Anthropic models and inference profiles, and `secretsmanager:GetSecretValue` on the one secret; trust policy for `bedrock-agentcore.amazonaws.com` with source-account and source-ARN conditions); building the ARM64 image with CodeBuild from a branch of the repository; creating the runtime (HTTP protocol, `maxLifetime` at least `claude_session_timeout_seconds + 180`, idle timeout 300 s) and updating it to a new image tag; the Secrets Manager secret and which GitHub account its token should belong to (the same one ralph uses locally, per the spec's "Found, not fixed"); what ralph's own identity needs (`bedrock-agentcore:InvokeAgentRuntime`, `bedrock-agentcore:StopRuntimeSession`); installing `ralph[agentcore]` and the seven config fields; Bedrock model access and quota notes (use-case form for older Anthropic models; a tokens-per-minute quota of 0 shows as "not available for this account"); what is lost compared with local mode (uncommitted files, better-memory); teardown. Use placeholders for account ids and ARNs. **Commit:** `docs(runbook): AgentCore runner`.

- [ ] **Step 2: STOP and ask the owner.** List exactly what the rest of this task will do and wait for a yes: push the feature branch to `emp3thy/ralph`; create and later delete a queue branch `ralph-acceptance-queue` there; create `~/.ralph/config.toml` (removed afterwards) if flags and environment variables cannot carry the settings; rebuild the image and update the existing `ralph-spike-` runtime; open one more spike PR and branch on the public repository; spend under $2.

- [ ] **Step 3: Local pre-flight.** Create the queue branch from `main` with the `.ralph/` status folders and one docs-only feature PBI with a three-step plan in `.ralph/inbox/` (model it on `samples/feature-WI-1234/`; `target_repo: https://github.com/emp3thy/ralph`). Run `ralph-executor --queue-branch ralph-acceptance-queue --once` in **local** mode and confirm the PBI is claimed into `current/`. This proves ralph itself works here before remote mode is involved. If it fails, fix the set-up (not the product) and record what was needed in the runbook.

- [ ] **Step 4: Deploy.** Point the CodeBuild project at the pushed branch (clone it in the buildspec, `docker build -f runner/Dockerfile .`), push a new image tag, update the runtime, wait for the endpoint to report the new version. Verify with one `poll` for an unknown job id from the ralph host: reply `state == "unknown"`.

- [ ] **Step 5: Acceptance.** Set `claude_execution = "agentcore"` and the three required values, then run `ralph-executor --queue-branch ralph-acceptance-queue --iterations 6`. Pass criteria, all of them:
  - the log shows `[claude]` progress lines and, per session, turns and cost;
  - iterations end `ran_partial`, `ran_partial`, then `ran_pr_created` (three plan steps);
  - the PR exists on GitHub, its required check passed, and its commits carry the local git identity;
  - the PBI is in `pending-pr/` on the queue branch with `PLAN.md` fully ticked and `HISTORY.md` holding three iteration records;
  - the local worktree branch equals the pushed branch after each iteration;
  - no runtime session is left running.

  Then two failure checks: with AWS credentials made unavailable (`AWS_PROFILE` set to a profile that does not exist), `ralph-executor --iterations 8` exits with code 3 after five `remote_unavailable` rounds and the PBI's `attempts` is unchanged; with `claude_session_timeout_seconds = 20`, one iteration ends `ran_error` with the "exceeded 20s and was killed" line and `attempts` goes up by one.

- [ ] **Step 6: Record and clean up.** Update the spec's Assumptions table (rows 10, 12, 13 and any others the run touched) with what was observed. Close the acceptance PR, delete its branch and the queue branch, remove any config file created in Step 3, delete the reference file. Report the spend. **Commit:** `docs: acceptance results for AgentCore execution; drop spike reference`.
