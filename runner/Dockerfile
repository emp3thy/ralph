# The runner that executes ralph's Claude sessions on AgentCore Runtime.
# AgentCore runs ARM64 containers. The build context is the repository root:
#   docker build --platform linux/arm64 -f runner/Dockerfile .
FROM public.ecr.aws/docker/library/node:22-bookworm-slim

ARG CLAUDE_CODE_VERSION=2.1.358
# Selects the PR skill baked into the image.
ARG RALPH_GIT_HOST=github
# Change both together; the digest is in the release's checksums file.
ARG GH_VERSION=2.63.2
ARG GH_SHA256=0f31e2a8549c64b5c1679f0b99ce5e0dac7c91da9e86f6246adb8805b0f0b4bb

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

ADD https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_arm64.tar.gz /tmp/gh.tar.gz
RUN echo "${GH_SHA256}  /tmp/gh.tar.gz" | sha256sum -c - \
 && tar -xzf /tmp/gh.tar.gz -C /tmp \
 && install -m 0755 /tmp/gh_${GH_VERSION}_linux_arm64/bin/gh /usr/local/bin/gh \
 && rm -rf /tmp/gh.tar.gz /tmp/gh_${GH_VERSION}_linux_arm64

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
