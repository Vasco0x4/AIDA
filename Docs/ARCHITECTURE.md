# AIDA Architecture

Technical deep dive into how AIDA works under the hood.

---

## System Overview

AIDA is a multi-layer platform that runs a Claude Code agent inside each assessment's own pentesting container:

![System Overview](../assets/doc/system-overview.png)

---

## From the browser to the agent

1. In the browser, the user opens an assessment and clicks **Open in terminal**.
2. The host helper (`tools/helper.py`, started by `aida start`) opens a terminal running `aida run "<assessment>"`.
3. `aida run` asks the backend for the agent container. The backend asks `aida-runner`, which creates or starts `aida-agent-<id>` from a fixed template.
4. Claude Code runs inside that container, in a tmux session. It calls:
   - the backend's `/llm` gateway for the model (the provider key stays in the backend; the container only has a per-session token);
   - the backend's `/mcp` for AIDA's tools, with an agent key pinned to the assessment.
5. `execute()`, `python_exec()` and `http_request()` run in the same container as Claude's own Bash.

The backend never has the Docker socket: only `aida-runner` does. The runner gives the backend a limited Docker API (list, inspect, start and exec in the pentest and agent containers; no container creation).

---


## What the pentest and agent containers can reach

The agent containers and `aida-pentest` run commands chosen by an LLM, so
they are treated as hostile. Docker networks don't keep them away from the
other containers: on OrbStack (and possibly elsewhere) a container reaches
the containers of every other network by IP, `internal` ones included. What
is left within their reach is therefore what listens on a network, plus what
the host forwards to them.

| From an agent container or `aida-pentest` | Reachable? | Why |
| - | - | - |
| Backend, port 8000 (`aida-backend` on the agent's network, or its other IPs) | Yes, **intended** | The agents use `/mcp` (MCP key bound to their assessment), `/llm` (gateway token) and `/api/agentd` (MCP key). Everything else needs a signed-in user |
| aida-runner: its API and the backend's Docker API | **No** | No network at all (`network_mode: none`): two Unix sockets in a volume shared with the backend only |
| Postgres | **No** | No network and no TCP listener: a Unix socket shared with the backend only. Random password (backend/.env) |
| Frontend (Nginx, port 80) and Caddy | Yes, not needed | The same web UI and API that Caddy serves to the local network: sign-in required |
| `host.docker.internal` (OrbStack, Docker Desktop): this machine's loopback | Yes, not needed | The backend's `127.0.0.1:8000` (same as above; it sees the network's gateway as the client, like the host CLI) and the UI port. The host helper (`tools/helper.py`, 9876) opens folders and terminals: it requires the token that only signed-in users get from the backend, since a container can send any `Origin` |
| Other services on this machine's loopback, other containers of this Docker host | Yes, not needed | Not AIDA's: a firewall for the agent containers is planned (phase 3) |
| Internet and local network | Yes, **intended** | The targets of the pentest |

The runner, the Docker proxy and Postgres have no network on purpose: a
password or a network policy would only be a second line there.
