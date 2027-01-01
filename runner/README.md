# ralph runner

The container that runs ralph's Claude sessions on AWS Bedrock AgentCore
Runtime when `claude_execution = "agentcore"`. `ralph_runner` uses the
standard library and `boto3`, and shares no code with `ralph_executor`.

- Building, deploying and operating it: `docs/runbooks/agentcore-runner.md`.
- The job format is held in step with ralph by `tests/contract/`.
- Tests: `uv run --frozen pytest tests/runner tests/contract tests/packaging`.
- The image's `python3` is 3.11 (Debian bookworm), older than the version the
  tests run on by default; CI also runs the runner and contract tests on 3.11.
