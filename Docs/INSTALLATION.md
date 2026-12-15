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

**You need:** [Docker Desktop](https://www.docker.com/products/docker-desktop/) or [OrbStack](https://orbstack.dev) on macOS, Docker Engine on Linux, and `git`. Windows works through WSL 2.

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
| `aida logs [service]` | Follow the logs: `backend`, `frontend`, `caddy`, `postgres`, `aida-pentest` |
| `aida update` | Get the latest version and restart |
| `aida doctor` | Check the installation and explain what is wrong |
| `aida trust` | Trust AIDA's certificate on this machine |
| `aida run "<assessment>"` | Run the agent on an assessment, in its own container |
| `aida reset-password [user]` | Set a new password when you are locked out |

`./start.sh`, `./stop.sh` and `./restart.sh` in the AIDA folder do the same as `aida start`, `aida stop` and `aida restart`.

---

## Connect your AI

AIDA gives an AI agent its pentesting tools over [MCP](https://modelcontextprotocol.io/). Pick one way to run the agent:

| | Needs on your machine | |
|---|---|---|
| [**Agent containers**](#agent-containers-claude-code-inside-the-sandbox) — `aida run` (recommended) | Docker only | Claude Code runs inside the assessment's own container |
| [**AI CLI on this machine**](#ai-cli-on-this-machine) — `aida --assessment` | Python 3.10+ and the AI CLI | Claude Code, OpenAI Codex, Kimi Code or Qwen Code |
| [**Other MCP clients**](#other-mcp-clients) | the client | Claude Desktop, Gemini CLI, ChatGPT Desktop, Antigravity... |

In every case, first create an assessment in the web UI.

### Agent containers: Claude Code inside the sandbox

Each assessment gets its **own container** with **Claude Code inside it**. Claude's own Bash and file tools, and the AIDA `execute()` / `python_exec()` / `http_request()` tools, all run in the same sandbox: nothing executes on your host. `aida-runner`, the only AIDA component allowed to create containers, makes it from a fixed template.

Claude reaches the model through AIDA's LLM gateway: first connect a provider, from the dashboard's **Get started** guide (paste the key, **Connect**) or in **Settings › AI**, which has every option (Anthropic, OpenRouter, DeepInfra or any Anthropic-compatible endpoint, models per role, context window). The container never holds the key. Every call is counted in **Settings › AI › Usage**; nothing caps it.

**From the web UI:** open the assessment and click **Open in terminal**. A terminal opens on the AIDA machine with `aida run "<assessment>"`: pick one of the assessment's sessions or start a new one. If the button can't open a terminal (the UI is opened from another machine, or the AIDA helper isn't running), it shows the command to copy instead.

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

**Sessions.** Each agent session runs in its own tmux session in the container. **Detach with `Ctrl-b d`**: Claude keeps working, and `aida run` (or the button) attaches again. Several sessions of one assessment can run side by side. Every Bash command lands in Command History.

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
| Policy | fixed in the image (`/etc/claude-code/managed-settings.json`): Bash commands logged, WebSearch off, only AIDA's hooks |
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
- `agent` keys work even when HTTP MCP is disabled in Settings, and are accepted from private addresses only (`lan` policy): that's how the container reaches the backend. The backend mints one when it makes the container and revokes the previous one; deleting the assessment deletes its keys.
- External HTTP MCP clients are no longer set up from the web UI: use `aida --assessment` (below) for an AI CLI on this machine.

### AI CLI on this machine

`aida --assessment` launches an AI CLI installed on your machine and configures everything for it: MCP server, workspace, pentesting preprompt and authentication. It needs **Python 3.10+** (it creates its own virtualenv on first use).

**1. Install and log in to the CLI you want**

| CLI | Install |
|---|---|
| Claude Code (default) | `curl -fsSL https://claude.ai/install.sh \| bash` |
| OpenAI Codex | `npm install -g @openai/codex && codex login` |
| Kimi Code | `curl -fsSL https://code.kimi.com/kimi-code/install.sh \| bash`, then `kimi login` |
| Qwen Code | see the Qwen Code documentation |

**2. Launch it on an assessment**

```bash
aida --assessment "MyTarget"                    # Claude Code
aida --assessment "MyTarget" --cli codex        # OpenAI Codex
aida --assessment "MyTarget" --cli kimi         # Kimi Code
aida --assessment "MyTarget" --cli auto         # whichever is installed
aida                                            # pick the assessment from a list
```

`aida --assessment ...` is the same as `python3 aida.py --assessment ...` run from the AIDA folder.

On the machine running AIDA, no password is asked: `aida` signs in as the first admin through the backend container (anyone who can run `docker exec` there already controls AIDA). Set `AIDA_NO_LOCAL_AUTH=1` to turn this off. Elsewhere, the first launch asks for your AIDA username and password. Either way a long-lived API key is stored in `.aida/api-key` (`chmod 600`, valid 1 year) that later launches and the MCP server reuse. Delete that file to sign in again. For scripts and CI, set `AIDA_TOKEN` instead.

**Common options**

| Flag | Description |
|------|-------------|
| `-a`, `--assessment NAME` | Load a specific assessment directly |
| `--cli claude\|codex\|kimi\|qwen\|auto` | Select a CLI (default: Claude Code) |
| `-m`, `--model MODEL` | Override the model, e.g. `--model claude-opus-5-5` |
| `--preprompt FILE` | Use a custom preprompt file |
| `-y`, `--yes` | Auto-approve all AI actions |
| `--no-mcp` | Disable the MCP server (for testing) |
| `--debug` | Enable debug output |
| `-q`, `--quiet` | Minimal startup output |
| `PROMPT...` | Pass an initial prompt directly |

Inside the CLI, `/mcp` shows whether `aida-mcp` is connected.

<details>
<summary>OpenAI Codex notes</summary>

AIDA injects the preprompt as one-run developer instructions, sets the assessment workspace and adds the AIDA MCP server without modifying your global `~/.codex/config.toml`. Codex runs with `workspace-write` sandboxing and `on-request` approvals; AIDA MCP commands still follow the approval mode set in the dashboard.

`--yes` maps to Codex's full-access bypass flag: it disables Codex approvals and sandboxing for that session, so only use it in a trusted, isolated environment.

</details>

<details>
<summary>Kimi Code notes</summary>

Kimi Code CLI is the Node.js successor of the legacy Python `kimi-cli`; if you still have the old one, run `kimi migrate` after installing. AIDA writes the assessment instructions to `.kimi-code/AGENTS.md` and the MCP server to `.kimi-code/mcp.json` in the workspace.

`--yes` maps to `--yolo`, which auto-approves all tool calls. When a non-interactive prompt is passed, `--yolo` is omitted because Kimi auto-approves in that mode anyway.

</details>

<details>
<summary>Vertex AI / external Anthropic-compatible API (Claude Code only)</summary>

```bash
aida --assessment "MyTarget" \
  --base-url "https://YOUR-ENDPOINT" \
  --api-key "YOUR-API-KEY" \
  --model claude-sonnet-5-5
```

Without `--model`, AIDA uses `claude-sonnet-5-5` for external endpoints.

</details>

### Other MCP clients

For Claude Desktop, Gemini CLI, ChatGPT Desktop, Antigravity or any MCP client:

1. Run `aida --assessment "MyTarget"` once and log in, so the API key is stored in `.aida/api-key` (you can quit right after).
2. Add the AIDA MCP server to the client's config, with the real path of your AIDA folder:

   ```json
   {
     "mcpServers": {
       "aida-mcp": {
         "command": "/bin/bash",
         "args": ["/Users/you/AIDA/start_mcp.sh"]
       }
     }
   }
   ```

   | Client | Config file |
   |---|---|
   | Claude Desktop | macOS `~/Library/Application Support/Claude/claude_desktop_config.json` · Linux `~/.config/Claude/claude_desktop_config.json` · Windows `%APPDATA%\Claude\claude_desktop_config.json` |
   | Gemini CLI | `~/.gemini/settings.json` |
   | ChatGPT Desktop | macOS `~/Library/Application Support/ChatGPT/mcp_config.json` |
   | Antigravity | MCP settings in the UI |

3. Restart the client, paste the preprompt from [`PrePrompt.txt`](../backend/prompts/PrePrompt.txt), then say: `Load assessment "MyTarget" and start it`.

Clients that speak MCP over HTTP can skip the local server and use an API key instead: see [HTTP transport](MCP_TOOLS.md#http-optional-remote-capable).

---

## Pentesting container

AIDA runs the agent's commands in a Docker container, never on your machine.

**aida-pentest** (default, started automatically, about 2 GB) includes nmap, ffuf, gobuster, sqlmap, nikto, dirb, hydra, whatweb, subfinder, dnsx, openssl, Python libraries (impacket, scapy, pwntools, paramiko, requests...) and SecLists. Missing a tool? The agent can install it, or you can:

```bash
docker exec -it aida-pentest bash
apt-get install -y metasploit-framework
```

**Exegol** (400+ tools): install it with the [Exegol documentation](https://docs.exegol.com), then select it in **Settings**. AIDA then stops starting its own container.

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
rm -rf ~/AIDA "$(command -v aida)"
```

That keeps your data. To delete it too (assessments, findings, certificates):

```bash
docker volume rm aida_postgres_data aida_postgres_socket aida_caddy_data aida_caddy_config aida_runner_socket
docker image rm vasco0x4/aida-backend vasco0x4/aida-frontend vasco0x4/aida-pentest
rm -rf ~/.aida
```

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
