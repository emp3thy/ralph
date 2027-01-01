# syntax=docker/dockerfile:1.7

# The runner that executes ralph's Claude sessions on AgentCore Runtime.
# AgentCore runs ARM64 containers. The build context is the repository root:
#   docker build --platform linux/arm64 -f runner/Dockerfile .
FROM public.ecr.aws/docker/library/node:22-bookworm-slim

ARG CLAUDE_CODE_VERSION=2.1.358
# Selects the PR skill baked into the image.
ARG RALPH_GIT_HOST=github

# python3 here is 3.11; the runner must stay able to run on it.
RUN apt-get update \
 && apt-get install --no-install-recommends -y \
        python3 \
        python3-boto3 \
        python3-requests \
        git \
        ca-certificates \
        procps \
 && rm -rf /var/lib/apt/lists/*

ADD https://github.com/cli/cli/releases/download/v2.63.2/gh_2.63.2_linux_arm64.tar.gz /tmp/gh.tar.gz
RUN tar -xzf /tmp/gh.tar.gz -C /tmp \
 && install -m 0755 /tmp/gh_2.63.2_linux_arm64/bin/gh /usr/local/bin/gh \
 && rm -rf /tmp/gh.tar.gz /tmp/gh_2.63.2_linux_arm64

RUN npm install -g @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION} \
 && npm cache clean --force

RUN groupadd --system --gid 10001 ralph \
 && useradd --system --uid 10001 --gid 10001 \
        --home-dir /home/ralph --create-home ralph \
 && mkdir -p /home/ralph/.claude/skills \
 && chown -R ralph:ralph /home/ralph

COPY --chown=ralph:ralph skills/pr-${RALPH_GIT_HOST}/ /home/ralph/.claude/skills/pr/
COPY runner/ralph_runner/ /opt/ralph-runner/ralph_runner/

ENV PYTHONPATH=/opt/ralph-runner \
    PYTHONUNBUFFERED=1

USER ralph
WORKDIR /home/ralph
EXPOSE 8080
CMD ["python3", "-m", "ralph_runner.server"]
