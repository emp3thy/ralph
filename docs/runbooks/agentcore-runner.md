# AgentCore runner runbook

How to build, deploy and operate the remote runner that executes ralph's
Claude sessions on AWS Bedrock AgentCore Runtime. Installing ralph
itself and the full config reference are in
[`ralph-setup.md`](ralph-setup.md).

Commands are bash. Replace every `<placeholder>`. Text marked
**unverified** has not been run against AWS as written; check it against
the AWS documentation if it fails.

## 1. What the runner is

With `claude_execution = "agentcore"`, ralph sends each Claude session to
a container on AgentCore Runtime instead of running `claude -p` locally.
Ralph keeps everything else: the queue, claiming, attempt counting, the
PR lookup and the sweep.

For one session the runner:

1. clones the target repository and checks out the PBI's branch;
2. runs Claude Code on Bedrock with ralph's prompt and the PBI files;
3. pushes the branch if Claude did not, and returns the PBI files.

Ralph then writes the PBI files into the queue, fast-forwards its local
worktree and stops the session.

The container is ARM64, speaks the AgentCore HTTP protocol on port 8080
(`GET /ping`, `POST /invocations`) and answers `HealthyBusy` on `/ping`
while a job runs, which stops the platform recycling a busy session. The
source is in [`runner/`](../../runner/).

Limits:

- GitHub repositories only.
- The image has git, `gh`, Python and Node. A repository that needs
  another toolchain to build or test will not work.
- One job per session.
- The PBI directory must hold UTF-8 text only, 1 MB at most.

### What you will create

| Resource | Purpose |
|---|---|
| ECR repository | Holds the runner image |
| CodeBuild project (ARM64) and its role | Builds the image; no local Docker needed |
| Secrets Manager secret | The GitHub token the runner uses |
| Runtime role | What the container is allowed to do |
| AgentCore runtime | Runs the image |

Set these once in the shell you use for the commands below:

```bash
export AWS_REGION=<region>
export ACCOUNT_ID=<account-id>
export REPO=ralph-runner
```

## 2. The GitHub token secret

Create a fine-grained personal access token with **Contents: read and
write** and **Pull requests: read and write** on the target
repositories.

Create it from the **same GitHub account ralph uses locally**. The sweep
recognises ralph's own PR comments by their author; comments made by a
different account can be mistaken for a human's.

Store the token as a plain string. This form keeps it out of your shell
history:

```bash
read -rs TOKEN
aws secretsmanager create-secret --region "$AWS_REGION" \
    --name <secret-name> --secret-string "$TOKEN"
unset TOKEN
```

Correct result: JSON with an `ARN` and the `Name`. The name goes in
`agentcore_git_token_secret`. Ralph never reads the secret; only the
runtime role needs to.

## 3. IAM roles

The policy documents here are **unverified** as written. Save each as a
file, then create the role:

```bash
aws iam create-role --role-name <role-name> \
    --assume-role-policy-document file://trust.json
aws iam put-role-policy --role-name <role-name> \
    --policy-name <role-name> --policy-document file://policy.json
```

Correct result: `create-role` prints the role ARN; `put-role-policy`
prints nothing.

### Build role (used by CodeBuild)

`trust.json`:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {"Service": "codebuild.amazonaws.com"},
    "Action": "sts:AssumeRole"
  }]
}
```

`policy.json`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
      "Resource": "arn:aws:logs:<region>:<account-id>:log-group:/aws/codebuild/*"
    },
    {"Effect": "Allow", "Action": "ecr:GetAuthorizationToken", "Resource": "*"},
    {
      "Effect": "Allow",
      "Action": [
        "ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload",
        "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage",
        "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"
      ],
      "Resource": "arn:aws:ecr:<region>:<account-id>:repository/ralph-runner"
    }
  ]
}
```

### Runtime role (used by the container)

`trust.json`:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
    "Action": "sts:AssumeRole",
    "Condition": {
      "StringEquals": {"aws:SourceAccount": "<account-id>"},
      "ArnLike": {"aws:SourceArn": "arn:aws:bedrock-agentcore:<region>:<account-id>:*"}
    }
  }]
}
```

`policy.json`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "ecr:GetAuthorizationToken", "Resource": "*"},
    {
      "Effect": "Allow",
      "Action": ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      "Resource": "arn:aws:ecr:<region>:<account-id>:repository/ralph-runner"
    },
    {
      "Effect": "Allow",
      "Action": [
        "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
        "logs:DescribeLogStreams", "logs:DescribeLogGroups"
      ],
      "Resource": "arn:aws:logs:<region>:<account-id>:log-group:*"
    },
    {
      "Effect": "Allow",
      "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
      "Resource": [
        "arn:aws:bedrock:*::foundation-model/anthropic.*",
        "arn:aws:bedrock:<region>:<account-id>:inference-profile/*anthropic.*"
      ]
    },
    {
      "Effect": "Allow",
      "Action": "secretsmanager:GetSecretValue",
      "Resource": "arn:aws:secretsmanager:<region>:<account-id>:secret:<secret-name>-??????"
    }
  ]
}
```

The foundation-model line has a `*` region because a cross-region
inference profile calls the model in other regions.

## 4. Bedrock model access and quota

Choose the Bedrock model or inference-profile id the sessions will use,
for example `eu.anthropic.claude-sonnet-4-6` in a European region. Check
two things before the first run:

- **Use-case form.** Older Anthropic models need a one-time use-case form
  in the Bedrock console.
- **Quota.** A tokens-per-minute quota of 0 appears as the model being
  "not available for this account". Request an increase in Service
  Quotas; the use-case form does not fix it.

## 5. Build the image

Create the ECR repository once:

```bash
aws ecr create-repository --region "$AWS_REGION" --repository-name "$REPO"
```

Correct result: JSON containing `repositoryUri`.

Save this as `buildspec.yml`, with every `<placeholder>` replaced.
`<image-uri>` is
`<account-id>.dkr.ecr.<region>.amazonaws.com/ralph-runner` and `<tag>` is
new for each release. It clones a branch of the repository, builds
`runner/Dockerfile` from the repository root, checks the tools in the
image and pushes it:

```yaml
version: 0.2
phases:
  pre_build:
    commands:
      - aws ecr get-login-password --region <region> | docker login --username AWS --password-stdin <account-id>.dkr.ecr.<region>.amazonaws.com
      - git clone --depth 1 --branch <branch> https://github.com/<owner>/<repo>.git src
      - git -C src rev-parse HEAD
  build:
    commands:
      - docker build -f src/runner/Dockerfile -t <image-uri>:<tag> src
      - docker run --rm <image-uri>:<tag> sh -c "gh --version | head -1; claude --version; python3 --version; python3 -c 'import boto3, ralph_runner.server, ralph_runner.job; print(boto3.__version__)'; id -un"
  post_build:
    commands:
      - test "$CODEBUILD_BUILD_SUCCEEDING" = 1 && docker push <image-uri>:<tag>
```

A private repository also needs credentials for the clone.

Create the project once. It must use an ARM64 environment with privileged
mode on, so that Docker can run:

```bash
SOURCE=$(python -c 'import json; print(json.dumps({"type": "NO_SOURCE", "buildspec": open("buildspec.yml").read()}))')
aws codebuild create-project --region "$AWS_REGION" --name ralph-runner-build \
    --source "$SOURCE" \
    --artifacts type=NO_ARTIFACTS \
    --environment type=ARM_CONTAINER,computeType=BUILD_GENERAL1_SMALL,image=aws/codebuild/amazonlinux-aarch64-standard:3.0,privilegedMode=true \
    --service-role arn:aws:iam::"$ACCOUNT_ID":role/<build-role>
```

Build, once per release: put the new tag (and the branch) in
`buildspec.yml`, then pass the file to the build (passing it with
`--buildspec-override` is **unverified**). `IMAGE_REPO` and `IMAGE_TAG`
are the same `<image-uri>` and `<tag>`; section 6 uses them.

```bash
export IMAGE_REPO="$ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com/$REPO"
export IMAGE_TAG=<tag>
aws codebuild start-build --region "$AWS_REGION" --project-name ralph-runner-build \
    --buildspec-override file://buildspec.yml
aws codebuild batch-get-builds --region "$AWS_REGION" --ids <build-id> \
    --query 'builds[0].buildStatus'
```

Correct result: `start-build` prints a build `id`; the second command
eventually prints `"SUCCEEDED"`. The build itself takes under a minute
and the image is about 340 MB.

The image takes four build arguments: `CLAUDE_CODE_VERSION`,
`RALPH_GIT_HOST` (keep `github`), and `GH_VERSION` with `GH_SHA256`, which
change together. A digest that does not match the `gh` download fails the
build.

## 6. Create the runtime

Lifecycle settings:

- `maxLifetime` must be at least `claude_session_timeout_seconds + 180`.
  With the default timeout of 1200 that is 1380; 3600 leaves headroom.
  The runner refuses a session timeout above 28800.
- `idleRuntimeSessionTimeout` 300. A session with a running job is not
  idle.

The runner takes its region from `AWS_REGION`, then `AWS_DEFAULT_REGION`,
and ends every job with an error when neither is set. Set `AWS_REGION`
explicitly in the runtime's environment variables, as the create and update
commands here do. Setting it on an update works; passing it at create time
is **unverified**. Whether the platform provides it by itself has not been
tested.

A single synchronous request is limited to 15 minutes. Ralph starts the
job and then polls, so a session can run longer than that.

```bash
aws bedrock-agentcore-control create-agent-runtime --region "$AWS_REGION" \
    --agent-runtime-name ralph_runner \
    --agent-runtime-artifact "containerConfiguration={containerUri=$IMAGE_REPO:$IMAGE_TAG}" \
    --role-arn arn:aws:iam::"$ACCOUNT_ID":role/<runtime-role> \
    --network-configuration networkMode=PUBLIC \
    --protocol-configuration serverProtocol=HTTP \
    --lifecycle-configuration idleRuntimeSessionTimeout=300,maxLifetime=3600 \
    --environment-variables AWS_REGION="$AWS_REGION"
```

`--environment-variables` on this create command is **unverified**.

Correct result: JSON with `agentRuntimeArn` and `agentRuntimeId`. Keep
both. Then wait for the `DEFAULT` endpoint:

```bash
aws bedrock-agentcore-control get-agent-runtime-endpoint --region "$AWS_REGION" \
    --agent-runtime-id <runtime-id> --endpoint-name DEFAULT
```

Correct result: `status` is `READY` and there is a `liveVersion`.

### Update to a new image

Build with a new tag, then update. The update needs the image, role,
network, protocol, lifecycle and environment variable settings again, not
only the image:

```bash
aws bedrock-agentcore-control update-agent-runtime --region "$AWS_REGION" \
    --agent-runtime-id <runtime-id> \
    --agent-runtime-artifact "containerConfiguration={containerUri=$IMAGE_REPO:$IMAGE_TAG}" \
    --role-arn arn:aws:iam::"$ACCOUNT_ID":role/<runtime-role> \
    --network-configuration networkMode=PUBLIC \
    --protocol-configuration serverProtocol=HTTP \
    --lifecycle-configuration idleRuntimeSessionTimeout=300,maxLifetime=3600 \
    --environment-variables AWS_REGION="$AWS_REGION"
```

Correct result: JSON with a higher `agentRuntimeVersion`. It takes 2 to 3.5
minutes to go live. Repeat `get-agent-runtime-endpoint`: `status` is
`UPDATING`, with the old `liveVersion`, until it turns `READY` and
`liveVersion` equals the new version.

## 7. Permissions for ralph

The identity ralph runs as needs two actions on the runtime. This policy
is **unverified**, both the resource forms and that nothing else is
needed:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": [
      "bedrock-agentcore:InvokeAgentRuntime",
      "bedrock-agentcore:StopRuntimeSession"
    ],
    "Resource": ["<runtime-arn>", "<runtime-arn>/*"]
  }]
}
```

Credentials come from the standard AWS chain, including `aws login`.

## 8. Configure ralph

Install the optional AWS library from the ralph checkout:

```bash
uv sync --extra agentcore
```

It installs `boto3[crt]`. The `crt` part is required for `aws login`
sign-ins; plain `boto3` fails with them.

Add to `~/.ralph/config.toml` (or use the environment variables listed in
[`ralph-setup.md`](ralph-setup.md#6-config-reference-operational-knobs-in-ralphconfigtoml)):

```toml
claude_execution = "agentcore"
agentcore_runtime_arn = "<runtime-arn>"
agentcore_git_token_secret = "<secret-name>"
agentcore_model = "<model-or-inference-profile-id>"
# Optional:
# agentcore_qualifier = "DEFAULT"
# agentcore_small_model = "<small-model-id>"
# agentcore_poll_interval_seconds = 5.0
```

The first three `agentcore_*` values above are required. If one is
missing, or the AWS library is not installed, ralph exits at start-up
with a message naming the problem.

Ralph still needs what local mode needs on its own machine: a target on
GitHub, an authenticated `gh`, and in the shell that runs ralph:

- `GH_TOKEN`;
- a git identity, from `user.name` and `user.email` in git config or from
  `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and
  `GIT_COMMITTER_EMAIL`. Ralph makes its queue commits with it and sends
  it with the job, so remote commits carry it.

## 9. Check the deployment

This asks the runner about a job that does not exist, then stops the
session:

```bash
uv run python - <<'EOF'
from ralph_executor.remote.client import AgentCoreClient, new_session_id

client = AgentCoreClient(
    runtime_arn="<runtime-arn>",
    qualifier="DEFAULT",
    session_id=new_session_id("check", "deployment"),
)
try:
    reply = client.poll("no-such-job", 0)
    print(reply.state, reply.events, reply.result)
finally:
    client.stop()
EOF
```

Correct result: `unknown [] None`, after a few seconds (state `unknown`,
no events, no result). An error names the AWS problem (credentials,
permissions or ARN).

Then run a PBI. With the PBI still in `inbox/`, the first iteration only
claims it and the second starts the remote job, so run two (`--once` is
enough for a PBI that is already in `current/`):

```bash
uv run ralph-executor --iterations 2
```

Correct result: in the second iteration the log shows `remote job <id>
started for PBI <pbi-id> on branch <branch>`, then `[claude]` progress
lines, then `remote session for PBI <pbi-id>: turns=... cost_usd=...`. The
first call of a session takes about 2 to 5 seconds; later calls take a fraction
of a second.

## 10. When it goes wrong

The runner's own log is in CloudWatch Logs (log group name under
`/aws/bedrock-agentcore/runtimes/`, **unverified**). It records only job
start and finish; the detail is in ralph's log.

| In ralph's log | Meaning | Attempts |
|---|---|---|
| `remote runner unavailable for <pbi-id>` | The job could not be started: credentials, permissions, throttling, missing runtime | not used |
| `giving up on the remote runner` (exit code 3) | Five such rounds in a row, or the last round of `--once` / `--iterations N` | not used |
| `the runner rejected the job` | The job failed the runner's checks; the message names the field | used |
| `runner failed at clone` / `checkout` / `push` | Usually the token, its repository access, or the branch names | used |
| `runner failed at internal: could not read the git token` | Secret name wrong, the runtime role cannot read it, or the message names `AWS_REGION` (see section 6) | used |
| `claude session exceeded <n>s and was killed` | The session timeout was reached | used |
| `remote session lost` | The session went away, three polls failed in a row, or no result within the timeout plus 180 s | used |
| `local commit(s) in <path> are on no origin ref` | Push or discard those commits; the runner starts from the pushed branch | used |

A stopped or recycled session does not raise an AWS error: the next call
with the same session id reaches a fresh container that does not know the
job, and ralph reports the session as lost.

If ralph dies mid-session without stopping it, the runner still pushes
the branch, but the updated PBI files never reach the queue.

## 11. What is lost compared with local mode

- **Uncommitted files.** Files Claude leaves uncommitted are listed in a
  warning in ralph's log and then lost with the container.
- **Commits off the job branch.** The runner pushes the job branch only.
  When Claude ends on a detached `HEAD` or another branch with commits
  that the job branch does not have, they are lost; a warning in ralph's
  log gives the last one.
- **better-memory.** Sessions run without the better-memory server.
- **Your machine's tools and Claude setup.** There is no `uv` and none of
  your local Claude settings or skills. The PR skill is built into the
  image and run with `python3`.
- **The target repository's allow rules.** The container's clone is not a
  trusted workspace, so Claude Code ignores `permissions.allow` entries in
  the repository's `.claude/settings.json` and says so on stderr. The
  notice is harmless: the runner passes the permission mode explicitly.

## 12. Teardown

First switch ralph back by removing `claude_execution` from
`~/.ralph/config.toml` (or setting it to `local`). Then:

```bash
aws bedrock-agentcore-control delete-agent-runtime --region "$AWS_REGION" \
    --agent-runtime-id <runtime-id>
aws codebuild delete-project --region "$AWS_REGION" --name ralph-runner-build
aws ecr delete-repository --region "$AWS_REGION" --repository-name "$REPO" --force
aws secretsmanager delete-secret --region "$AWS_REGION" --secret-id <secret-name>
aws iam delete-role-policy --role-name <role-name> --policy-name <role-name>
aws iam delete-role --role-name <role-name>
```

Run the last two for each of the two roles. Also delete the CloudWatch
log groups, and revoke the GitHub token in GitHub. The secret is
scheduled for deletion, not removed at once.
