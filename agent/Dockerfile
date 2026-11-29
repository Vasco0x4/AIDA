# =============================================================================
# AIDA Agent Container
# The aida-pentest toolbox plus Claude Code, so the agent runs *inside* the
# sandbox instead of on the host. One container is created per assessment by
# aida-runner (runner/aida_runner.py), for the web console and `aida run`.
#
# Published as vasco0x4/aida-agent (amd64 + arm64) by
# .github/workflows/docker-publish.yml, FROM the aida-pentest image of the
# same version; aida-runner downloads it, and `aida run` only builds this
# file as a fallback (or with --rebuild).
#
#   - Claude Code (npm) + Node.js
#   - aida-agentd, the main process: it connects out to the AIDA backend
#     and runs the web console's sessions with the Agent SDK, on the same
#     Claude Code as the terminal mode
#   - a frozen policy for Claude Code (/etc/claude-code/managed-settings.json)
#     and aida-hook, which logs every Bash command in Command History
#   - tmux: the Claude session survives detach / terminal close
#   - non-root user `aida`, without sudo or any setuid binary: the agent
#     can't become root or change the system (`pip install --user` works)
#   - nmap gets the raw-socket capability, so SYN/OS scans work as `aida`
# =============================================================================
ARG BASE_IMAGE=vasco0x4/aida-pentest:latest
FROM ${BASE_IMAGE}

ARG NODE_MAJOR=22
ARG CLAUDE_CODE_VERSION=latest
# Match the host user's UID on Linux so files in the bind-mounted workspace
# stay owned by you (Docker Desktop / OrbStack on macOS remap this anyway).
ARG AIDA_UID=1000
ARG AIDA_GID=1000

ENV DEBIAN_FRONTEND=noninteractive

# -----------------------------------------------------------------------------
# 1. Node.js + agent tooling
# -----------------------------------------------------------------------------
RUN apt-get update && apt-get install -y --no-install-recommends \
        tmux procps libcap2-bin ncurses-term \
    && curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# -----------------------------------------------------------------------------
# 2. Claude Code — installed globally as root, so the in-app auto-updater
#    can't write there; rebuild the image to upgrade instead.
# -----------------------------------------------------------------------------
RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force

# -----------------------------------------------------------------------------
# 3. Non-root user
# -----------------------------------------------------------------------------
# The GID may already exist in the base image (e.g. a host group id passed
# through on Linux) — reuse it rather than failing.
RUN if ! getent group "${AIDA_GID}" >/dev/null; then groupadd -g "${AIDA_GID}" aida; fi \
    && useradd -m -u "${AIDA_UID}" -g "${AIDA_GID}" -s /bin/bash aida \
    && mkdir -p /home/aida/.claude /home/aida/.aida /workspace \
    && chown -R "aida:${AIDA_GID}" /home/aida /workspace
# The uid/gid of the agent user (Linux: `aida run --rebuild` builds with yours).
LABEL aida.uid="${AIDA_UID}" aida.gid="${AIDA_GID}"

# nmap needs raw sockets for SYN/OS scans. aida-runner starts the container
# with --cap-drop ALL --cap-add NET_RAW, so NET_RAW is the only capability
# a file can grant here (any user may already bind ports < 1024 in a
# container). This is also why the container doesn't use no-new-privileges:
# it makes the kernel ignore file capabilities, and SYN scans then fail.
RUN setcap cap_net_raw+eip "$(command -v nmap)"
ENV NMAP_PRIVILEGED=1
# Tools installed with `pip install --user` (there is no sudo).
ENV PATH=${PATH}:/home/aida/.local/bin

# -----------------------------------------------------------------------------
# 4. Launcher + tmux config
# -----------------------------------------------------------------------------
COPY aida-claude /usr/local/bin/aida-claude
COPY tmux.conf /etc/tmux.conf
RUN chmod 0755 /usr/local/bin/aida-claude

# Claude Code keeps credentials, settings and .claude.json under this dir.
# aida-runner mounts a volume of the assessment's own here
# (aida-agent-claude-<id>): logins, settings and conversations are never
# shared between assessments.
ENV CLAUDE_CONFIG_DIR=/home/aida/.claude
ENV DISABLE_AUTOUPDATER=1
ENV TERM=xterm-256color

# -----------------------------------------------------------------------------
# 5. aida-agentd (Agent SDK daemon) and the frozen policy. Everything here
#    belongs to root: the agent can read it, not change it.
# -----------------------------------------------------------------------------
COPY agentd/requirements.txt /opt/aida-agentd/requirements.txt
# The SDK wheel bundles its own Claude Code binary (~380 MB): removed, so
# aida-agentd runs the npm one above, the same version as the terminal.
RUN python3 -m venv /opt/aida-agentd/venv \
    && /opt/aida-agentd/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/aida-agentd/venv/bin/pip install --no-cache-dir -r /opt/aida-agentd/requirements.txt \
    && rm -f "$(/opt/aida-agentd/venv/bin/python -c 'import claude_agent_sdk, os; print(os.path.dirname(claude_agent_sdk.__file__))')/_bundled/claude"
COPY agentd/aida_agentd /opt/aida-agentd/aida_agentd
RUN echo /opt/aida-agentd > "$(/opt/aida-agentd/venv/bin/python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')/aida-agentd.pth" \
    && /opt/aida-agentd/venv/bin/python -I -c "import aida_agentd.session"
COPY aida-agentd aida-hook /usr/local/bin/
# Loaded by every Claude Code process, Agent SDK sessions included (even
# with setting_sources=[]): the PostToolUse hook, WebSearch denied, no
# WebFetch preflight, managed hooks only.
COPY managed-settings.json /etc/claude-code/managed-settings.json
RUN chmod 0755 /usr/local/bin/aida-agentd /usr/local/bin/aida-hook \
    && chmod 0644 /etc/claude-code/managed-settings.json \
    && chmod 0755 /etc/claude-code \
    && chown -R root:root /opt/aida-agentd /etc/claude-code \
    && find /opt/aida-agentd -name '__pycache__' -prune -o -type f -exec chmod a+r,go-w {} +
# Version of the backend <-> aida-agentd protocol this image speaks.
LABEL aida.agentd="1"

# -----------------------------------------------------------------------------
# 6. Lock down: no setuid/setgid binaries (su, passwd, mount...), so nothing
#    in the container can switch to root. With --cap-drop ALL --cap-add
#    NET_RAW, no process here, root included, holds more than NET_RAW.
# -----------------------------------------------------------------------------
RUN find / -xdev -perm /6000 -type f -exec chmod a-s {} +
# aida-runner checks this to refuse images made for older, looser settings
# (sudo, nmap needing NET_ADMIN). Bump it with SANDBOX_VERSION in runner/aida_runner.py.
LABEL aida.sandbox="2"

USER aida
WORKDIR /workspace

# aida-agentd keeps the container alive, with or without a session. The
# terminal mode still runs Claude in a tmux session started by `docker exec`,
# and the backend's execute() tool also uses `docker exec`. Without
# AIDA_BACKEND_URL / AIDA_AGENT_KEY (older `aida run`) it just waits.
CMD ["aida-agentd"]
