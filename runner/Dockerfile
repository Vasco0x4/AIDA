# =============================================================================
# aida-runner: the only AIDA service with the Docker socket.
# Creates, starts, stops and removes the per-assessment agent containers for
# the backend, always from the same hardened template (aida_runner.py), and
# serves the backend's allowlisted Docker API for the legacy features
# (aida_docker_proxy.py: exec, inspect, list and start of pentest containers).
# Standard library only, on the backend's base image (shared layers).
# =============================================================================
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
COPY aida_runner.py aida_docker_proxy.py /app/

# Runs as root in its container to open the Docker socket (root-owned).
# docker-compose.yml gives it no network, drops every capability and mounts
# the filesystem read-only: the daemon does the privileged work on its
# behalf. It listens on $AIDA_RUNNER_LISTEN (a Unix socket by default).
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python3", "/app/aida_runner.py", "--healthcheck"]
ENTRYPOINT ["python3", "-u", "/app/aida_runner.py"]
