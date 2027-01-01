# Remote Claude execution on AgentCore — design

Date: 2027-01-01
Status: approved by the owner, 2027-01-01

## Intent

Ralph runs every Claude session as a local `claude -p` subprocess
(`spawn_claude_p`, `ralph_executor/claude_spawn.py`). This change adds a
second way to run that one step: ralph sends the work to a small runner
hosted on AWS Bedrock AgentCore Runtime, waits for it, and carries on as
if a local session had just finished. A config flag picks which.

Ralph stays where it is and keeps every responsibility it has today: the
queue, claiming, attempt counting, stuck handling, the sweep, autobug.
The runner receives one work package, runs Claude Code, cleans up after
it (pushes the branch, collects the PBI files) and reports back.

Why (my reading, not stated by the owner): so Claude sessions can run on
governed infrastructure instead of the machine ralph runs on, as a step
towards running ralph this way at work.

## Goals

- One config flag switches the Claude step between local and remote.
  Default is local; with the flag unset nothing changes.
- A feature or bug PBI can go from `inbox/` to an open PR with every
  Claude session run remotely, across as many iterations as it needs.
- The runner and its image live in this repository, tested, so the job
  format has one home.
- Remote failures are told apart: "could not reach the runner" must not
  burn a PBI's attempts or file autobugs.

## Non-goals

- Azure DevOps targets. The first version clones and pushes GitHub
  repositories only. The job names its git host so ADO can be added.
- The LiteLLM route. The runner talks to Bedrock directly.
- A different image per technology. The image carries git, `gh`, Python
  and Node only; a target that needs another toolchain to build or test
  is out of scope. (Different ralph instances can already point at
  different runtimes through config.)
- Several jobs at once. Ralph runs one iteration at a time.
- better-memory inside the container. Sessions run without it.
- Stopping a session on context compaction. The runner counts
  compactions and reports the number; acting on it needs a decision
  about how a stopped session counts against attempts.
- Infrastructure as code or CI for the runner image. A runbook documents
  the AWS steps.
- Fixing existing problems found on the way (listed under "Found, not
  fixed").

## Anti-goals

- Ralph's state leaking into the runner: no queue access, no attempt
  counting, no outcome classification there.
- Secrets in the job, the image or runtime environment variables. Ralph
  never holds the git token.
- A remote outage that blocks every PBI in the queue or floods it with
  autobug PBIs.

## Constraints

- AgentCore Runtime contract: ARM64 container, port 8080, `GET /ping`,
  `POST /invocations`. A session is kept alive past its idle timeout
  only while `/ping` answers `HealthyBusy`.
- Ralph's runtime dependencies are `pyyaml` and `requests`. Anything
  AWS-specific must not be required for local mode.
- Iteration tests patch `ralph_executor.iteration.spawn_claude_p`; that
  name stays the single entry point.
- Repo rules: mypy strict, ruff, text subprocess calls through
  `run_text` / `popen_text`, new modules stay leaf-level (no imports of
  the loop or sweep).
- Spend on the owner's AWS account stays small; anything above $15
  needs explicit approval.

## Starting point

The runner is not written from scratch. Five spikes on 2027-01-01 ran a
single-file runner on AgentCore Runtime in the owner's personal AWS
account (region `eu-west-2`, every resource prefixed `ralph-spike-`):
an ECR repository, a CodeBuild project that builds the ARM64 image (no
local Docker is needed), a runtime with a `DEFAULT` endpoint, a runtime
role, and a Secrets Manager secret holding a GitHub token for
`emp3thy/ralph`. The measurements under Assumptions were taken against
that runner.

Its source is not in the repository. It lives in the CodeBuild project's
inline buildspec, and a copy is in the session scratchpad
(`spike-runner/server.py`, `spike-runner/Dockerfile`). The
implementation plan must carry that code forward into `runner/`,
restructured and tested, keeping the behaviours that were measured:

- Claude Code 2.1.358 from npm on `node:22-bookworm-slim`, run as a
  non-root user.
- Bedrock selected with `CLAUDE_CODE_USE_BEDROCK=1`, `ANTHROPIC_MODEL`,
  `ANTHROPIC_DEFAULT_HAIKU_MODEL`, and `AWS_REGION` from the runtime;
  credentials are the runtime role's, with no key variables.
- Git and `gh` authentication through `GIT_ASKPASS` (a script that
  answers `x-access-token` for the user name and the token otherwise),
  `GH_TOKEN`, and `GIT_TERMINAL_PROMPT=0`; commit identity through the
  `GIT_AUTHOR_*` / `GIT_COMMITTER_*` variables.
- A compaction is a stream line of type `system` whose `status` is
  `compacting` or whose `subtype` is `compact_boundary`.
- The PR skill's scripts are run by Claude as
  `python3 ~/.claude/skills/pr/scripts/<name>.py`; they need `requests`,
  `GH_TOKEN` and `GH_OWNER`.

The same AWS resources are reused for this work: the image is rebuilt
from the repository's `runner/` through the CodeBuild project and the
runtime is updated to it. No new kinds of resource are needed. Sessions
so far ran on `eu.anthropic.claude-sonnet-4-6`; the model is config.

The uncommitted changes to `.claude/settings.json` and
`tests/packaging/test_settings_json.py` in the working tree pre-date
this work and are not part of it. The runner image carries no Claude
settings file.

## Approaches

1. **Flag inside `spawn_claude_p` (chosen).** `spawn_claude_p` keeps its
   signature. Its body splits into "run the session" and "finish"
   (PR lookup, check waiting, `classify_outcome`, autobug). The local
   session runner is today's subprocess code; a new remote session
   runner sends the job and writes the returned files back. Both return
   the same small result and share the finish step. Smallest change to
   ralph, and everything after the session behaves identically.
2. **Ralph side only, calling the spike runner as deployed.** Rejected by
   the owner: the job format would live in two places, one of them
   throwaway and untested.
3. **A general executor plug-in interface** (registry of backends).
   Rejected: there are two backends and no third in sight; the flag
   value already leaves room to add one.
4. **Run the whole ralph executor in the container.** Rejected earlier
   by the owner: ralph manages state and sends jobs.

The owner chose approach 1 with the runner brought into the repository.

## Design

### Configuration

New fields on `ExecutorConfig`, all with defaults so existing
construction sites keep working. Precedence is the existing env > TOML >
default.

| Field | Env var | Default | Meaning |
|---|---|---|---|
| `claude_execution` | `RALPH_CLAUDE_EXECUTION` | `local` | `local` or `agentcore` |
| `agentcore_runtime_arn` | `RALPH_AGENTCORE_RUNTIME_ARN` | empty | Runtime to invoke; the region is read from the ARN |
| `agentcore_qualifier` | `RALPH_AGENTCORE_QUALIFIER` | `DEFAULT` | Runtime endpoint name |
| `agentcore_git_token_secret` | `RALPH_AGENTCORE_GIT_TOKEN_SECRET` | empty | Secrets Manager id the runner reads the git token from |
| `agentcore_model` | `RALPH_AGENTCORE_MODEL` | empty | Bedrock model or inference-profile id for the session |
| `agentcore_small_model` | `RALPH_AGENTCORE_SMALL_MODEL` | empty | Optional id for Claude Code's small/fast model |
| `agentcore_poll_interval_seconds` | `RALPH_AGENTCORE_POLL_INTERVAL_SECONDS` | `5.0` | Gap between polls |

With `claude_execution = "agentcore"`, the ARN, the secret id and the
model are required, and the AWS library must be importable; otherwise
`load_config` raises `ConfigError` naming what is missing. In local mode
the `agentcore_*` fields are ignored.

The AWS library is an optional extra (`ralph[agentcore]` →
`boto3[crt]`), imported only in remote mode. The `[crt]` part is
required for `aws login` sign-ins. Credentials come from the standard
AWS chain; ralph's identity needs `bedrock-agentcore:InvokeAgentRuntime`
and `bedrock-agentcore:StopRuntimeSession` on the runtime.

### Ralph side

`spawn_claude_p(cfg, pbi, *, cwd, pbi_dir)` becomes a composer:

1. Run the session, locally or remotely, and get back
   `(stdout, stderr, exit_code, duration, transport_failed)`.
2. Finish exactly as today: look up the PR with `gh`, wait for checks,
   `classify_outcome`, then the autobug hook.

The remote session, in order:

1. Compose the standing prompt with `compose_prompt`, as local mode does
   (a `PromptComposeError` propagates to the existing handler).
2. Refuse to send if the local branch holds commits that are on no
   `origin` ref. The runner starts from the pushed branch and would lose
   them. This ends the iteration as an `error` with a message saying so.
3. Build the job (below) from the PBI directory.
4. Start a new runtime session (one job per session; the session id
   carries the ralph instance id, the PBI id and a random suffix) and
   send the job.
5. Poll until the job is done, logging each new progress line with the
   `[claude]` prefix local mode uses. Ralph's own deadline is the
   session timeout plus a fixed allowance for cloning and clean-up; past
   it the job is treated as lost.
6. Write the returned PBI files into the queue's PBI directory (rules
   below).
7. Always stop the runtime session — on success, failure, and
   `KeyboardInterrupt`. This is also what removes stray processes (see
   Assumptions).
8. `git fetch origin` in the local target clone and fast-forward the
   local worktree to the pushed branch, when the job's branch is the
   worktree's branch. After this the local checkout matches what a local
   session would have left, so the changed-files diff in
   `_handle_pr_created`, the `gh` calls, and a later switch back to
   local mode all work unchanged. If the fast-forward fails it is logged
   as a warning and the iteration continues.

How results map onto the existing outcome machinery:

| What happened | Exit code given to `classify_outcome` | Attempts | Autobug |
|---|---|---|---|
| Claude exited 0 | 0 | as today (`partial` / `pr_created` / `stuck`) | no |
| Claude exited non-zero | Claude's code | bumped | yes, as today |
| Runner killed Claude at the session timeout | -1, with the same "exceeded … and was killed" line local mode writes | bumped | yes, as today |
| Runner failed at clone, checkout or push | 1, with the runner's message | bumped | no |
| Session lost mid-job, or ralph's deadline passed | 1, "remote session lost" | bumped | no |
| Job could not be started (credentials, throttling after retries, runtime missing) | — | **not bumped** | no |

The last row is new behaviour: the iteration ends with a new
`IterationOutcome`, `remote_unavailable`. The PBI stays in `current/`
and the loop tries again next round, as it does for `push_conflict`,
with two differences, because `run_loop` sleeps only after an `idle`
round and would otherwise spin against expired credentials:

- the loop sleeps `cfg.iteration_sleep_seconds` after a
  `remote_unavailable` round;
- after 5 consecutive `remote_unavailable` rounds the loop stops and the
  process exits non-zero with a message naming the last AWS error. A
  round with any other outcome resets the count.

The other rows reuse existing paths.

A lost session does not raise: AgentCore quietly starts a fresh session
for the same id, so ralph recognises it by the runner not knowing the
job id.

### The job

One JSON document. `contract_version` is 1; the runner rejects any other
value.

| Field | Content |
|---|---|
| `contract_version` | `1` |
| `pbi_id`, `pbi_type` | From the PBI |
| `git_host` | `github` (only value accepted) |
| `target_repo_url` | HTTPS URL from the PBI's `target_repo` |
| `base_branch` | `cfg.main_branch` |
| `branch` | `ralph/<pbi-id>`; for a PR-feedback PBI, the branch named in `PR-LINK.md` |
| `git_token_secret` | The configured secret id |
| `gh_owner` | Same value local mode puts in `GH_OWNER` |
| `git_author_name`, `git_author_email` | The identity git itself would use in the local worktree, read with `git var GIT_AUTHOR_IDENT` (which honours both git config and the `GIT_AUTHOR_*` variables), so remote commits carry the identity local commits would. If git reports none the iteration is an `error` before anything is sent. (Amended 2027-01-01 after approval: the first wording read git config only, and this machine has no identity in config.) |
| `model`, `small_model` | From config |
| `session_timeout_seconds` | `cfg.claude_session_timeout_seconds` |
| `permission_mode` | `cfg.claude_permission_mode` |
| `env` | Only `BASH_MAX_TIMEOUT_MS`, `RALPH_AUTOBUG_DEPTH`, `BETTER_MEMORY_PROJECT`, with the values local mode would set |
| `standing_prompt` | The composed prompt text |
| `pbi_files` | Relative path → text for the files in the PBI directory |

`pbi_files` carries every UTF-8 text file in the PBI directory except
`CLAIM.json` and `.ralph-state.json`. A file that is not UTF-8, or a
total above 1 MB, ends the iteration as an `error` before anything is
sent.

The host environment is never sent. The runner accepts only the three
`env` names above.

### The result

Polling returns the job state, progress lines after a cursor, and, when
done, the result:

| Field | Content |
|---|---|
| `claude` | `exit_code`, `killed` (`null` or `timeout`), `duration_seconds`, `num_turns`, `cost_usd`, `compactions`, `stderr_tail` |
| `git` | `branch`, `resumed`, `start_sha`, `head_sha`, `remote_sha`, `pushed_by` (`claude`, `runner`, `nothing to push`), `commits`, `uncommitted` |
| `pbi_files` | Relative path → text, as they are after the session |
| `runner_error` | `null`, or `stage` and `message` |

Progress lines are one-line summaries of Claude's stream events, made by
the runner. Ralph logs them and joins them into `outcome.stdout`;
`outcome.stderr` is the `stderr_tail` plus any runner message. Nothing
downstream parses either.

Ralph logs turns, cost, compactions, and a warning listing any
uncommitted files. It makes no decisions from them.

Writing files back:

- Each returned file is written to the PBI directory. New files
  (`STUCK.md`) are created.
- A file that was sent and is missing from the result is deleted, so a
  removed `STUCK.md` stays removed.
- `CLAIM.json` and `.ralph-state.json` are never written or deleted.
- A path that is absolute, contains `..`, or resolves outside the PBI
  directory fails the write-back and the iteration is an `error`.
- Write-back happens before classification, because `classify_outcome`
  reads `STUCK.md` from disk.

### The runner

A second small Python package in the repository, standard library plus
`boto3`. It never imports `ralph_executor`, and the image contains no
ralph code.

HTTP surface:

- `GET /ping` → `HealthyBusy` while a job is running, else `Healthy`.
- `POST /invocations` with `{"action": "start", "job": {...}}` →
  validates the job, starts it on a background thread, returns a job id.
  A second `start` while one is running is refused.
- `POST /invocations` with `{"action": "poll", "job_id", "since"}` →
  state, progress lines after `since`, and the result when done. An
  unknown job id is answered as such, not as an error status.

A job, in order:

1. Validate every field (id and branch patterns, `git_host`, URL host,
   `env` names, file paths). A bad job is rejected at `start`.
2. Read the git token from Secrets Manager with the runtime's role.
3. Shallow-clone the base branch. If the job's branch exists on the
   remote, fetch and check it out; otherwise create it from the base.
4. Write the PBI files and the standing prompt to a job directory
   outside the clone.
5. Run `claude -p` with the same arguments local mode builds: stream-json
   output, the job's permission mode, the prompt pointing at the standing
   prompt file and the PBI directory. Working directory is the clone;
   `RALPH_PBI_DIR` is set; Bedrock is selected by environment; git and
   `gh` authenticate through an askpass helper and `GH_TOKEN`.
6. Read the stream, recording progress lines and counting compactions. A
   timer kills the process group at the session timeout.
7. Clean up: if the branch head is not on the remote, push it. List
   uncommitted files; do not commit them. Read the PBI files back.
8. Delete the job directory and the clone. Remove the token from
   everything returned.

The token is held in memory and in the process environment of git, `gh`
and Claude only. It is never written to git config or logs.

Image (`runner/Dockerfile`): Node 22 slim, git, `gh`, Python with `boto3`
and `requests`, Claude Code pinned by a build argument, non-root user,
and the host's PR skill copied to `~/.claude/skills/pr` using the same
build argument the existing image uses (`RALPH_GIT_HOST`).

### Layout

- `ralph_executor/claude_spawn.py` — composer; local session code moves
  behind a helper, unchanged in behaviour.
- `ralph_executor/remote/` — the job builder and write-back (pure
  functions), the AgentCore client (the only module that imports
  `boto3`), and the remote session runner that ties them together with
  an injectable client.
- `runner/` — the runner package, `Dockerfile`, and a README.
- `tests/executor/…`, `tests/runner/…` — see Testing.
- `docs/runbooks/agentcore-runner.md` — building the image, the two IAM
  roles, creating and updating the runtime (lifetime at least the
  session timeout plus the allowance; idle timeout a few minutes), the
  secret, ralph's config, and teardown.
- `docs/runbooks/ralph-setup.md` — the new config fields.

### Testing

- Job builder and write-back: unit tests over temporary PBI directories,
  including deletions, protected files and hostile paths.
- Remote session: unit tests with a fake client covering each row of the
  outcome table, progress logging, the deadline, the unknown-job-id
  case, and that the session is stopped on every exit path.
- `spawn_claude_p`: the existing local tests pass unchanged; new tests
  show the flag dispatches and that both modes reach the same finish
  step.
- Config: defaults, each env var, and each "required in agentcore mode"
  error.
- Runner: job validation; a full job against a local bare repository and
  the existing fake-`claude` script (new branch, resumed branch,
  Claude pushes, runner pushes, timeout, clone failure, token never in
  the result). Tests that need POSIX process groups are skipped on
  Windows.
- Contract: a test that builds a job with ralph's builder and feeds it to
  the runner's validator, and one that feeds a runner result to ralph's
  write-back, so the two sides cannot drift.
- Packaging: assertions on `runner/Dockerfile` in the style of
  `tests/packaging/test_dockerfile.py`.
- Acceptance, live, once: a docs-only feature PBI with a multi-step plan
  run by `ralph-executor` in `agentcore` mode until it reports
  `ran_pr_created`. Proposed environment: target `emp3thy/ralph`; a
  throwaway queue branch in the same repository, created with the
  existing queue set-up script and deleted afterwards; the runner image
  rebuilt from the branch under test. `ran_pr_created` needs the
  target's required checks to pass on the PR. This pushes to a public
  repository and needs the owner's go-ahead at the time. Expected spend
  is under $2.

## Decisions made by the designer (not the owner)

Each is open to correction.

1. **GitHub only** in this version.
2. **The PR skill is baked into the image**, not sent with each job as
   first proposed. With the image built from this repository the skill
   is already at hand, the job stays small, and no code travels at run
   time.
3. **"Could not start the job" does not bump attempts**; it gets its own
   retry-next-round outcome.
4. **Autobug is called only when Claude itself failed**, not for runner
   or transport failures.
5. **Uncommitted files are reported, not committed.** Locally they would
   survive in the worktree until the next iteration; remotely they are
   lost. The standing prompt already requires a commit per iteration.
6. **Ralph fast-forwards the local worktree** after each remote session.
7. **The AWS library is an optional extra.**
8. **The runner summarises stream events**; ralph does not receive raw
   stream-json.
9. **No stop-on-compaction** in this version.
10. **One job per session**, and ralph always stops the session.
11. **Commits carry the local git identity**, sent in the job.
12. **Five consecutive "could not start" rounds stop the loop** with a
    non-zero exit, and each such round sleeps first.
13. **Acceptance runs against `emp3thy/ralph`** with a throwaway queue
    branch.

## Found, not fixed

- PR-feedback PBIs: the PR lookup uses `ralph/<feedback-id>` while the
  work is pushed to the original PR branch, so such a PBI does not look
  able to reach `pr_created` in either mode (inferred from reading, not
  run). Remote mode sends the right branch to the runner and leaves the
  lookup alone.
- The shipping prompt names an `ado-pr` skill; the staged skill is `pr`.
- `AttemptCounter` reads `RALPH_MAX_ATTEMPTS` (default 3) and ignores
  `cfg.max_attempts` (default 20).
- The existing `Dockerfile` installs no `gh`.
- The sweep recognises ralph's own PR comments by comparing the author
  with `bot_author_email`. If the token in the secret belongs to a
  different account from the one ralph uses locally, comments made
  remotely may be taken for a human's. The runbook says to use the same
  account.
- The PR skill's `SKILL.md` gives `uv run python skills/pr-github/...`
  paths, which exist only when the target is ralph itself. In the
  container Claude tried `uv`, found none, and ran the staged script
  with `python3`.
- If ralph dies without stopping the session, the runner still pushes
  the branch, but the updated PBI files never reach the queue. The next
  session sees the code ahead of `PLAN.md`.

## Left to the builder

- Module and function names inside `ralph_executor/remote/` and
  `runner/`, and how the runner package is put on the test path.
- The size of the clone-and-clean-up allowance and the retry policy for
  poll calls.
- How progress lines are capped per poll.
- Where the "AWS library missing" check sits.

## Assumptions

| # | Assumption | Status | Cost if wrong |
|---|---|---|---|
| 1 | Python on the ralph host can call the runtime using an `aws login` sign-in, given `boto3[crt]` | Verified 2027-01-01 (first call of a session 5.2 s, later calls 0.1–0.2 s). Acceptance run 2027-01-01, with ralph's own client and `boto3` from `uv sync --frozen --extra agentcore`: the `aws login` sign-in worked, first call 1.8 s | Remote mode needs another credential route |
| 2 | A busy session outlives the idle timeout for as long as a ralph session can run (default 1200 s) | Measured: 21.7 min busy against a 300 s idle timeout; an idle control was recycled at 6.8 min | Long sessions would be cut off |
| 3 | The runner's timeout kill returns a clean result | Measured 2027-01-01: killed at 25 s, `error:timeout`, PBI files returned, job directory gone. A child `sleep` outlived the process-group kill, so strays are possible. Acceptance run 2027-01-01 with a 20 s timeout: Claude was killed, ralph ended `ran_error`, and the result came back about 26 s after the job started | Covered by always stopping the session |
| 4 | A recycled session shows up as an unknown job id, not an exception | Verified 2027-01-01 | Lost sessions would hang until the deadline |
| 5 | The invocation payload limit is far above a job's size (jobs so far: 15 KB) | Verified 2027-01-01 in the AgentCore quotas page: 100 MB payload, 15-minute limit on a single synchronous request (every call here returns in under a second), 8 hours for an asynchronous job on a microVM | — |
| 6 | The prompt text arrives byte-identical | Verified by hash | — |
| 7 | With ralph's real standing prompt and no hints in the PBI, Claude in the container completes a step and ships a PR using the baked `pr` skill, without better-memory | Verified 2027-01-01 on a test image with the skill baked in: the last step of a three-step PBI, real prompt, no hints. Claude committed, pushed, opened the PR with the staged skill's `create_pr.py`, recorded it in `HISTORY.md`, and skipped the memory steps without comment. 22 turns, 59 s, $0.38. Acceptance run 2027-01-01, image built from the repository: the PR was opened from the container with the baked `pr` skill | — |
| 8 | A fresh container continues a multi-step PBI from the pushed branch | Measured: step 2 built on step 1 across two sessions. Acceptance run 2027-01-01: iterations 2 and 3 each resumed the branch in a fresh container | — |
| 9 | After `git fetch origin` the local clone has `origin/ralph/<id>`, and the worktree can fast-forward to it | Verified 2027-01-01: `target_clone.py` makes a full clone with the default refspec; a local run (bare origin, ralph-style clone and worktree, a shallow second clone pushing the branch) fetched the ref, fast-forwarded the worktree, and `main...ralph/<id>` then listed the changed file. The unpushed-commit guard (`git rev-list --count <branch> --not --remotes=origin`) read 0 before and 1 after a local-only commit. Acceptance run 2027-01-01: the local branch equalled the pushed branch (same commit, checked at the end) | — |
| 10 | `gh pr list` run locally finds a PR opened by the runner | Verified 2027-01-01 end to end: Claude in the container opened the PR, and ralph's local lookup classified that iteration `ran_pr_created` | PRs would classify as `partial` |
| 11 | PBI directories hold small UTF-8 text only | Verified for `samples/` (largest about 3 KB, no binaries) | Such a PBI fails fast with a clear error |
| 12 | Adding an optional extra does not disturb `uv sync --frozen` in the existing image build | Partly verified 2027-01-01: `uv sync --frozen` with the new lock works on the ralph host and in the repository's CI. Not verified: the existing repository-root image build with its pinned `uv` was not run | Lock file or Dockerfile adjustment |
| 13 | A least-privilege identity needs only the two actions named under Configuration | Not verified. The acceptance run's calls were also made as the account root, so neither the two-action policy nor the runbook's IAM policy documents have been tried as written | Runbook correction |

### Acceptance run, 2027-01-01

A docs-only work item with a three-step plan, run with
`claude_execution = "agentcore"` and `--iterations 6`, on an image built
from commit `8e3079c`. Exit code 0: three working iterations, then three
`idle` ones.

| Iteration | Outcome | Turns | Cost (USD) |
|---|---|---|---|
| 1 | `ran_partial` | 14 | 0.22 |
| 2 | `ran_partial` | 13 | 0.16 |
| 3 | `ran_pr_created` | 21 | 0.29 |

Each session took about 40 seconds from job start to result, with no
compactions. The PR changed only the one docs file, its commits carried
the ralph host's git identity and its checks passed. The PBI ended in
`pending-pr/` with every plan step ticked and three `HISTORY.md` records.
The write-back of the returned PBI files worked on a Windows ralph host.
No "uncommitted", "stray HEAD" or "remote session lost" line appeared. No
`PR-LINK.md` was written because the sweep was off for the run, which is
the same as in local mode.

Failure checks:

- **AWS credentials unavailable** (`AWS_PROFILE` naming a profile that
  does not exist, `--iterations 8`): one `claimed` round, then five
  `remote_unavailable` rounds, then ralph gave up with exit code 3. The
  PBI's `attempts` stayed 0.
- **Session timeout** (`claude_session_timeout_seconds = 20`, `--once`):
  `ran_error`, exit code -1, the line "claude session exceeded 20s and
  was killed", and `attempts` went from 0 to 1.

Not verified by this run:

- Assumption 12: `uv sync --frozen` inside the existing repository-root
  image build with its pinned `uv`.
- Assumption 13 and the IAM policy documents.
- How AgentCore surfaces a non-200 reply from the runner.
- Bedrock access or quota failures inside a session.
- A session long enough to approach the runtime's maximum lifetime.
- The log group prefix.
- Whether the platform provides `AWS_REGION` by itself.
