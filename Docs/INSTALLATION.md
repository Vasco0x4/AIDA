# AIDA Installation Guide

One command installs AIDA, a second one starts your first assessment.

- [Install](#install)
- [First login](#first-login)
- [Everyday commands](#everyday-commands)
- [Connect your AI](#connect-your-ai)
- [Pentesting container](#pentesting-container)
- [Troubleshooting](#troubleshooting)
- [Uninstall](#uninstall)
- [Contributing: dev mode](#contributing-dev-mode)

---

## Install

**You need:** [Docker Desktop](https://www.docker.com/products/docker-desktop/) or [OrbStack](https://orbstack.dev) on macOS, Docker Engine on Linux, `git`, and Python 3.10 or newer (the `aida` command makes its own `.venv`). Windows works through WSL 2.

No Python 3 yet? macOS: `brew install python`.

**On Linux**, one command installs all of it, then log out and back in (so your user can use Docker):

- Ubuntu: `sudo apt install docker.io docker-compose-v2 git python3 python3-venv curl && sudo usermod -aG docker $USER`
- Kali, Debian 13: `sudo apt install docker.io docker-compose git python3 python3-venv curl && sudo systemctl enable --now docker && sudo usermod -aG docker $USER`
- Other distributions: install [Docker Engine](https://docs.docker.com/engine/install/) with Compose v2, then `sudo usermod -aG docker $USER`.

On Ubuntu, `docker-compose` is the old v1: AIDA needs `docker-compose-v2`.

```bash
curl -fsSL https://raw.githubusercontent.com/Vasco0x4/AIDA/main/install.sh | bash
```

The installer:

1. checks that Docker is installed and running (it tells you what to do if not);
2. downloads AIDA into `~/AIDA`;
3. installs the `aida` command;
4. downloads the images (about 3 GB the first time) and starts everything.

When it's done it prints something like:

```
==> AIDA is running

  Web UI     https://localhost:31337
  Network    https://192.168.1.20:31337

  Setup code 7F3K-Q9P2   (asked when you create the admin account)
```

Running the same command again updates an existing install.

<details>
<summary>Install options</summary>

Set them before `bash`:

```bash
curl -fsSL https://raw.githubusercontent.com/Vasco0x4/AIDA/main/install.sh | AIDA_DIR=~/tools/AIDA bash
```

| Variable | Default | |
|---|---|---|
| `AIDA_DIR` | `~/AIDA` | Where to install |
| `AIDA_BRANCH` | `main` | Branch to install |
| `AIDA_PORT` | `31337` | Web UI port, if 31337 is taken (remembered for later starts) |

Prefer not to pipe into bash? Do the same by hand:

```bash
git clone https://github.com/Vasco0x4/AIDA.git ~/AIDA
~/AIDA/install.sh
```

</details>

---

## First login

1. Open **https://localhost:31337**. From another computer on your network, use the `Network` address the installer printed.
2. Your browser warns that the connection is not private. That's expected: AIDA uses a self-signed certificate. Continue to the site:
   - Chrome / Edge: **Advanced → Proceed to localhost**
   - Firefox: **Advanced → Accept the Risk and Continue**
   - Safari: **Show Details → visit this website**

   To get rid of the warning on this machine, run `aida trust`.
3. Create the admin account. AIDA asks for the **setup code** printed by the installer: since the UI is reachable from your network, the code makes sure nobody else creates the admin account before you. Lost it? `aida status` shows it again.
4. The dashboard shows a **Get started** guide: connect your AI (pick a provider, paste your API key, **Connect**: AIDA checks the key and picks the model), create your first assessment, launch the agent with **Open in terminal**. It stays until the three steps are done; **Hide this guide** removes it.

Forgot your password? On the AIDA machine, run `aida reset-password` ([details](RESET_PASSWORD.md)).

> AIDA is meant for your machine and your local network. Do not expose it on the internet.

---

## Everyday commands

| Command | |
|---|---|
| `aida start` | Start AIDA |
| `aida stop` | Stop AIDA. Assessments, findings and workspaces are kept |
| `aida restart` | Restart |
| `aida status` | What is running, the URLs, the setup code |
| `aida logs [service]` | Follow the logs: `backend`, `frontend`, `caddy`, `postgres`, `runner`, `aida-pentest` |
| `aida update` | Get the latest version and restart |
| `aida doctor` | Check the installation and explain what is wrong |
| `aida trust` | Trust AIDA's certificate on this machine |
| `aida run "<assessment>"` | Run the agent on an assessment, in its own container |
| `aida reset-password [user]` | Set a new password when you are locked out |

`./start.sh`, `./stop.sh` and `./restart.sh` in the AIDA folder do the same as `aida start`, `aida stop` and `aida restart`.

---

## Connect your AI

The agent is Claude Code. It runs inside each assessment's own container and gets AIDA's pentesting tools over [MCP](https://modelcontextprotocol.io/). There is one way to run it, the agent containers below (needs Docker and Python 3 on the AIDA machine). First create an assessment in the web UI.

### Agent containers: Claude Code inside the sandbox

Each assessment gets its **own container** with **Claude Code inside it**. Claude's own Bash and file tools, and the AIDA `execute()` / `python_exec()` / `http_request()` tools, all run in the same sandbox: nothing executes on your host. `aida-runner`, the only AIDA component allowed to create containers, makes it from a fixed template.

Claude reaches the model through AIDA's LLM gateway: first connect a provider, from the dashboard's **Get started** guide (paste the key, **Connect**) or in **Settings › AI**, which has every option (custom endpoint, models per role, context window). The container never holds the key. Every call is counted in **Settings › AI › Usage**; nothing caps it. The gateway speaks the Anthropic Messages format only:

| Provider | Models |
|---|---|
| **Anthropic** (recommended) | Claude |
| **OpenRouter** | Claude; other models are marked experimental |
| **DeepInfra** | GLM, Kimi, DeepSeek...: experimental |
| **Custom** | Any Anthropic-compatible endpoint, e.g. LiteLLM or a proxy: the route for Vertex AI, Bedrock, or OpenAI and Gemini models |

**From the web UI:** open the assessment and click **Open in terminal**. The host helper that `aida start` runs (`tools/helper.py`) opens a terminal on the AIDA machine with `aida run "<assessment>"`: pick one of the assessment's sessions or start a new one. If the button can't open a terminal (the UI is opened from another machine, or the helper isn't running), it shows the command to copy instead.

**From a terminal:**

```bash
aida run "target-corp"                 # pick a session (or start one), attach
aida run "target-corp" --new           # a new session
aida run "target-corp" --session 3f2a  # that session
aida run "target-corp" -m <model>      # with another model the assessment allows
aida run "target-corp" --context 1m    # tell Claude Code the model's context window
aida run "target-corp" --ask           # ask before each tool (by default no prompts: Claude is sandboxed)
aida shell "target-corp"               # shell in the same container
aida ps                                # list agent containers
aida stop "target-corp"                # stop (files and installed tools kept)
aida rm "target-corp"                  # remove container, network and Claude volume (workspace kept)
```

Deleting an assessment removes its agent container the same way. `aida rm` also removes a container whose assessment is already gone.

**Sign-in.** On the AIDA machine, `aida run` asks no password: it signs in through the backend container (anyone who can run `docker exec` there already controls AIDA). Set `AIDA_NO_LOCAL_AUTH=1` to turn this off: it then asks your AIDA username and password.

**Sessions.** Each agent session runs in its own tmux session in the container. **Detach with `Ctrl-b d`**: Claude keeps working, and `aida run` (or the button) attaches again. Several sessions of one assessment can run side by side.

**Lead and workers.** The agent you talk to leads: it splits the assessment into missions and runs worker subagents in parallel, then merges their findings.

**Commands and approvals.** Claude's own Bash runs without prompts inside the sandboxed container, and every command is logged afterwards on the **Commands** page. The command approval modes (**Commands › Command Approval**) apply only to AIDA's execution tools: `execute()`, `python_exec()` and `http_request()`.

**Model and context window.** The session uses the model picked in **Settings › AI** (or `-m`), for Claude Code's main loop and its subagents alike, with no silent fallback to another model. The context window is detected from the model's name (`claude-opus-4-7` and `vertex_ai/claude-opus-4-7`: 1M; DeepSeek, Qwen, Kimi...: 128K). Set it for a provider in **Settings › AI › Context window**, or for one launch with `--context` (`200k`, `1m`, `400000`); Claude Code compacts the conversation according to it.

**Several assessments at once.** Each agent only sees its own assessment, so you can run one per assessment side by side. Findings, recon and commands always land in the right assessment.

**What each assessment gets**

| | |
|--|--|
| Container | `aida-agent-<id>`, image `vasco0x4/aida-agent` (aida-pentest tools, Claude Code and tmux), non-root user `aida` without sudo |
| Privileges | only the `NET_RAW` capability, so nmap SYN and OS scans work. The image has no setuid binary, so no process in the container can become root or hold more. System packages can't be installed; `pip install --user` works |
| Resources | at most 4 GB of memory, 2 CPUs and 2048 processes. Change them with `AIDA_AGENT_MEMORY`, `AIDA_AGENT_CPUS` and `AIDA_AGENT_PIDS_LIMIT` (empty = no limit) |
| Claude config | its own volume `aida-agent-claude-<id>` (settings and conversations), never shared with another assessment |
| Model | through AIDA's gateway, with a token per session, revoked when the session ends |
| Policy | fixed in the image (`/etc/claude-code/managed-settings.json`): Bash commands logged, only AIDA's hooks |
| Workspace | only this assessment's folder (`~/.aida/workspaces/<name>`), mounted at the same path as in `aida-pentest` |
| Network | its own bridge `aida-agent-net-<id>`: internet access and the AIDA backend reachable as `aida-backend` |
| MCP | HTTP transport with an `agent` API key bound to this assessment, made with the container: the agent can't load, list or create any other assessment |

While an assessment's agent container is running, its `execute()` commands run there instead of the shared `aida-pentest` container.

**The agent image.** `aida start` / `aida update` download `vasco0x4/aida-agent` (amd64 and arm64; it shares most of its layers with `aida-pentest`), or build it from `agent/Dockerfile` when there is none for this version (a few minutes the first time). It's republished weekly with the latest Claude Code.

| | |
|--|--|
| `aida run X --pull` | download the latest image now (newer Claude Code), then `--recreate` switches to it |
| `aida run X --recreate` | recreate the container on the current image (workspace and Claude conversations kept, tools you installed in the container are lost). Also for a container made by an older version, which `aida run` refuses to use as is |
| `aida run X --new` | a new Claude session, keep the container |
| `aida run X --rebuild` | build the image from `agent/Dockerfile` instead of downloading it |

If the image can't be downloaded (offline, a fork without published images), `aida run` builds `agent/Dockerfile` locally instead (a few minutes). On Linux, files the agent writes in the workspace keep their numeric owner: if your user isn't `1000:1000`, build the image with `aida run X --rebuild` so the agent user gets your UID/GID.

**Notes**

- Agents work in AIDA's own workspaces. An assessment created in an Exegol container is refused: click its container name on the assessment page to move it to `aida-pentest` first (the files already in Exegol are not copied).
- `agent` keys work even with `mcp_http_enabled` off (the default), and are accepted from private addresses only (`lan` policy): that's how the container reaches the backend. The backend mints one when it makes the container and revokes the previous one; deleting the assessment deletes its keys.
- MCP is internal: only the agent containers use it. Any other key gets a 503 on `/mcp` while the `mcp_http_enabled` platform setting is off (the default; there is no UI toggle).

---

## Pentesting container

AIDA runs the agent's commands in a Docker container, never on your machine.

**aida-pentest** (started automatically, about 2 GB) includes nmap, ffuf, gobuster, sqlmap, nikto, dirb, hydra, whatweb, subfinder, dnsx, openssl, Python libraries (impacket, scapy, pwntools, paramiko, requests...) and SecLists. Each assessment's agent container (`aida-agent-<id>`) is built on this image, with Claude Code added.

Missing a tool?

- **Python tool:** the agent installs it itself with `pip install --user <package>`. There is no sudo and no `apt` in the agent container.
- **System tool:** add it to `agent/Dockerfile`, then rebuild the image and recreate the container (workspace and Claude conversations are kept):

  ```bash
  aida run "target-corp" --rebuild --recreate
  ```

**Exegol** is not used by the agent: it only works in AIDA's own workspaces (`aida-pentest`). `aida run` refuses an assessment created in an Exegol container: click its container name on the assessment page to move it to `aida-pentest` first.

---

## Troubleshooting

**Start with `aida doctor`.** It checks Docker, every container, the ports and the URLs, and says what to do for each problem. Paste its output when you ask for help on [GitHub](https://github.com/Vasco0x4/AIDA/issues) or [Discord](https://discord.gg/RVJTWtkVA2).

<details>
<summary>Port 31337 is already in use</summary>

Pick another port. AIDA remembers it for the next starts:

```bash
AIDA_PORT=8443 aida start
```

`AIDA_PORT=31337 aida start` goes back to the default.

</details>

<details>
<summary>Other computers can't open the web UI</summary>

- Use the `Network` address from `aida status`, with `https://` and the port.
- Allow incoming connections for Docker / OrbStack if the macOS firewall asks; on Linux, open the port (`sudo ufw allow 31337/tcp`).
- If you started AIDA with `AIDA_BIND=127.0.0.1`, it only listens on this machine.

</details>

<details>
<summary>"Wrong setup code"</summary>

Run `aida status` to see the current code. If AIDA was started without the `aida` command (plain `docker compose up`), the backend made up its own code: `docker logs aida_backend | grep "Setup code"`.

</details>

<details>
<summary>Docker says "permission denied" (Linux)</summary>

Your user needs to be in the `docker` group: `sudo usermod -aG docker $USER`, then log out and back in.

</details>

<details>
<summary>Upgrading from an older version</summary>

Run `aida update` (or the install command again): your data is kept. What changed:

- The web UI moved from `http://localhost:31337` to **https**://localhost:31337, reachable from your network, with a setup code for the first admin account.
- `--lan`, `--lan-port`, `--domain` and `--localhost` were removed: there is a single mode now, and commands always run in the pentesting container.
- PostgreSQL is no longer published on port 5432 of your machine.
- The backend no longer talks to Docker through `tecnativa/docker-socket-proxy` on port 2375: `aida-runner` gives it a Docker API limited to the pentest and agent containers (list, inspect, start, exec; no container creation, no `docker cp`), on a Unix socket. The old `aida_docker_proxy` container is removed on the next start.
- PostgreSQL has no network at all: it only listens on a Unix socket that it shares with the backend. Its password, `aida` until now, is replaced by a random one in `backend/.env`, and the database gets it at the next `aida start` or `aida update` (your data is kept).

</details>

<details>
<summary>"AIDA's database container has no database ..." / Moving an existing database</summary>

AIDA always uses its own Postgres container, `aida_postgres`, through a Unix socket. If an older setup pointed the backend at another server (`POSTGRES_HOST` in `backend/.env`, a `docker-compose.override.yml`), its data is still there: copy it into `aida_postgres`. With the old server running as `old_db` and `POSTGRES_DB=aida_db` in `backend/.env`:

```bash
docker exec old_db pg_dump -U aida -Fc aida_db > aida_db.dump
docker exec aida_postgres createdb -U aida aida_db
docker exec -i aida_postgres pg_restore -U aida -d aida_db --no-owner < aida_db.dump
aida start
```

To start with an empty database instead: `docker exec aida_postgres createdb -U aida <POSTGRES_DB>`, then `aida start`.

</details>

<details>
<summary>Going back to an older version</summary>

Your data stays in the `aida_postgres_data` volume, but versions before 1.2 expect the database password `aida`, and `aida start` replaced it with a random one (in `backend/.env`). Before starting the old version, give the database its old password back:

```bash
docker exec aida_postgres psql -U aida -d postgres -c "ALTER ROLE aida PASSWORD 'aida'"
```

and set `POSTGRES_PASSWORD=aida` in that version's `backend/.env`. A database container made by this version has no TCP port: start the old version with its own `docker compose up -d`, which recreates it as it expects.

</details>

<details>
<summary>Forgot your password</summary>

See [`RESET_PASSWORD.md`](RESET_PASSWORD.md).

</details>

---

## Uninstall

```bash
aida stop
docker rm -f $(docker ps -aq --filter name=aida-agent-)                 # agent containers aida-agent-<id>
docker network rm $(docker network ls -q --filter name=aida-agent-net-) # their networks aida-agent-net-<id>
rm -rf ~/AIDA "$(command -v aida)"
```

That keeps your data. To delete it too (assessments, findings, certificates, workspaces, Claude conversations):

```bash
docker volume rm aida_postgres_data aida_postgres_socket aida_caddy_data aida_caddy_config aida_runner_socket
docker volume rm $(docker volume ls -q --filter name=aida-agent-)       # aida-agent-claude-<id>, aida-agent-workspaces
docker image rm vasco0x4/aida-backend vasco0x4/aida-frontend vasco0x4/aida-pentest vasco0x4/aida-runner vasco0x4/aida-agent
rm -rf ~/.aida
```

`"docker rm" requires at least 1 argument` (or the same for `network rm` / `volume rm`) only means there was nothing of that kind to remove.

---

## Contributing: dev mode

```bash
git clone https://github.com/Vasco0x4/AIDA.git && cd AIDA
./start.sh --dev
```

- Web UI with hot reload: http://localhost:5173 · API: http://localhost:8000/docs
- The backend runs your local source with `--reload`.
- `./start.sh` (without `--dev`) goes back to the normal mode.
- To test the normal mode with your local backend/frontend code instead of the Docker Hub images: `AIDA_BUILD=1 ./start.sh`.
