<p align="center">
  <img src="./assets/banner1.png" alt="AIDA Banner" width="100%">
</p>

<h1 align="center">AI-Driven Security Assessment</h1>
<h3 align="center">Autonomous Pentesting Agent</h3>

<p align="center">
  An agent that runs full security assessments end-to-end.<br>
  You define the scope. You review the findings.
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> •
  <a href="#what-it-does">What It Does</a> •
  <a href="Docs/INSTALLATION.md">Installation</a> •
  <a href="Docs/USER_GUIDE.md">User Guide</a> •
  <a href="Docs/MCP_TOOLS.md">Agent Tools</a> •
  <a href="https://discord.gg/RVJTWtkVA2">Discord</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/License-AGPL_v3-blue" alt="License">
  <img src="https://img.shields.io/badge/Agent-Autonomous-red" alt="Autonomous">
  <img src="https://img.shields.io/badge/Claude%20Code-Anthropic--compatible%20models-green" alt="Claude Code, Anthropic-compatible models">
  <img src="https://img.shields.io/badge/Version-1.2.0-purple" alt="Version">
  <a href="https://github.com/Vasco0x4/AIDA/stargazers"><img src="https://img.shields.io/github/stars/Vasco0x4/AIDA?style=flat&label=Stars&color=gold" alt="GitHub Stars"></a>
  <a href="https://discord.gg/RVJTWtkVA2"><img src="https://img.shields.io/badge/Discord-Join%20Community-5865F2?logo=discord&logoColor=white" alt="Discord"></a>
</p>

---

AIDA runs Claude Code as an autonomous pentester for web applications, APIs,
and infrastructure. The model goes through AIDA's LLM gateway: Claude, or
another model behind an Anthropic-compatible endpoint. The agent reasons,
understands application logic, executes commands in an isolated container,
and documents every finding with the commands used.

---

<p align="center">
  <img src="./assets/assessment.png" alt="An assessment in AIDA: the out-of-scope alert, findings scored with CVSS 4.0, recon data and the Open in terminal button" width="800">
  <br>
  <sub>An assessment of an OWASP Juice Shop lab: findings, recon, credentials, and the agent one click away.</sub>
</p>

---

## Real Results

Claude + AIDA isn't just talk. It produces results that end up in CVE databases.

| ID | Severity | Project | Description |
|----|----------|---------|-------------|
| [CVE-2026-49869](https://www.cve.org/CVERecord?id=CVE-2026-49869) | ![CRITICAL](https://img.shields.io/badge/CVSS-10.0%20CRITICAL-critical) | [kestra-io/kestra](https://github.com/kestra-io/kestra) | Unauthenticated RCE via auth bypass + OS command injection (CWE-78/184/287/918) |
| [CVE-2026-50189](https://www.cve.org/CVERecord?id=CVE-2026-50189) / [GHSA-xfvv-ggvq-pchh](https://github.com/appsmithorg/appsmith/security/advisories/GHSA-xfvv-ggvq-pchh) | ![HIGH](https://img.shields.io/badge/CVSS-8.9%20HIGH-orange) | [appsmithorg/appsmith](https://github.com/appsmithorg/appsmith) | RCE via newline injection in env variable endpoint |
| [CVE-2026-32034](https://www.cve.org/CVERecord?id=CVE-2026-32034) | ![MEDIUM](https://img.shields.io/badge/CVSS-5.6%20MEDIUM-yellow) | [openclaw/openclaw](https://github.com/openclaw/openclaw) | Insecure HTTP permits hijacking |
| [CVE-2026-49979](https://www.cve.org/CVERecord?id=CVE-2026-49979) / [GHSA-vvxf-f8q9-86gh](https://github.com/appsmithorg/appsmith/security/advisories/GHSA-vvxf-f8q9-86gh) | ![MEDIUM](https://img.shields.io/badge/CVSS-5.1%20MEDIUM-yellow) | [appsmithorg/appsmith](https://github.com/appsmithorg/appsmith) | SSRF via SMTP test endpoint — internal port scanning |

*More under responsible disclosure — awaiting publication.*

---

## What It Does

AIDA was built to give your AI everything a pentester needs to work.

**A fully equipped execution environment.**
Each assessment gets its own Docker container loaded with Linux pentesting
tools — nmap, sqlmap, ffuf, nuclei, and more. If a Python tool is missing,
the agent installs it with `pip install --user`.

**Custom exploitation via Python.**
The agent generates and executes Python scripts on the fly — custom payloads,
encoding tricks, protocol quirks, or any logic that off-the-shelf tools can't handle.

**Burp-level HTTP control.**
The agent sends and manipulates HTTP requests directly — headers, cookies, body,
auth tokens. Stored credentials are auto-injected via placeholders. Same power
as Burp Repeater, without the UI overhead.

**A persistent notebook.**
The agent logs what it knows about the application, maps attack paths, records
observations, flags interesting behaviors, and documents every confirmed
vulnerability — commands used, raw output, full context. Stop an engagement
and resume it days later for retest, deeper analysis, or handoff.

### Where is the real pentester?

You review. The AI hands you findings with full context notes, commands,
reproduction steps, and the reasoning that led there. You reproduce, triage,
prioritize, and report.

Your expertise stays where it matters. The grunt work runs on its own.


---

## Quick Start

**You need:** Docker ([Docker Desktop](https://www.docker.com/products/docker-desktop/) or [OrbStack](https://orbstack.dev) on macOS), git and Python 3.10+. On Ubuntu, all of it in one command: `sudo apt install docker.io docker-compose-v2 git python3 python3-venv curl && sudo usermod -aG docker $USER`, then log out and back in (Kali and other distributions: [INSTALLATION.md](Docs/INSTALLATION.md#install)).

```bash
curl -fsSL https://raw.githubusercontent.com/Vasco0x4/AIDA/main/install.sh | bash
```

Then open **https://localhost:31337**, continue past the self-signed certificate warning, and create your admin account with the **setup code** shown in the terminal. Other machines on your network use `https://<your-ip>:31337`.

The dashboard then shows a **Get started** guide, three steps:

1. **Connect your AI**: pick Anthropic, OpenRouter or DeepInfra, paste your API key, click **Connect**. AIDA checks the key and picks the model.
2. **Create your first assessment**: a template (web app, API, AI chatbot...), a name, the target you are allowed to test.
3. **Launch the agent**: **Open in terminal** opens a terminal with Claude Code working on it.

<p align="center">
  <img src="./assets/get-started.png" alt="The Get started guide on the dashboard: connect your AI, create an assessment, launch the agent" width="800">
</p>

### Launch the Agent

Once your AI is connected (the guide, or **Settings › AI** for every option), open an assessment and click **Open in terminal**: Claude Code runs inside the assessment's own container (it only sees that assessment), in a terminal on the AIDA machine. Or from a terminal on the AIDA machine:

```bash
# Claude Code inside the assessment's own container — one per assessment, side by side
aida run "target-corp"
```

On the AIDA machine no password is asked. The model goes through AIDA's gateway, so the container never holds your provider key. Each session runs in its own tmux session: detach with `Ctrl-b d`, the agent keeps working, and `aida run` re-attaches.

`aida stop` · `aida update` · `aida status` · `aida doctor` when something is off · `aida reset-password` if you are locked out.

### Define Your Scope

The assessment is already loaded for the agent. Give it the task:

```
Start the pentest on https://example.com
Scope: all subdomains, authentication flows, API endpoints
Exclude: brute-force on /login
```

The lead agent splits the work into missions and runs worker subagents in parallel. The scope comes from the assessment (domains, IP ranges): if the agent points an attack tool at a host outside it, the agent is told at once and the assessment page shows **Add to scope** / **Dismiss**. Nothing is blocked.

> Full setup → [INSTALLATION.md](Docs/INSTALLATION.md)

### Test an AI Chatbot

The **AI Chatbot** template runs an LLM red-team on a chatbot you are allowed to test: put its URL as the target, launch the agent, and it probes prompt injection, data leaks and policy bypasses. Every message sent and every reply is logged and numbered, so each finding cites the exact exchange. To try it safely first, run the fictional demo bot in [`tools/demo-chatbot`](tools/demo-chatbot/README.md).

---

## Supported Models

The agent is Claude Code. It reaches the model through AIDA's LLM gateway, which speaks the Anthropic Messages format. Connect a provider in the dashboard's **Get started** guide or in **Settings › AI**:

| Provider | Models |
|----------|--------|
| **Anthropic** (recommended) | Claude |
| **OpenRouter** | Claude; other models are marked experimental |
| **DeepInfra** | GLM, Kimi, DeepSeek...: experimental |
| **Custom** | Any Anthropic-compatible endpoint, e.g. LiteLLM or a proxy: the route for Vertex AI, Bedrock, or OpenAI and Gemini models |

The container never holds your provider key. Usage is shown in **Settings › AI**. The smarter the model, the deeper the engagement.

---

## Agent Tools

| Tool | |
|------|-|
| `execute()` | Run any command in the assessment's container (Claude's own Bash runs there too) |
| `scan()` | nmap, gobuster, ffuf, nikto, dirb |
| `subdomain_enum()` | Subdomain discovery |
| `ssl_analysis()` | TLS/SSL audit |
| `tech_detection()` | Technology fingerprinting |
| `python_exec()` | Execute Python in the container |
| `http_request()` | HTTP client with credential auto-substitution |
| `add_card()` | Log a finding — CVSS 4.0 auto-scored |
| `credentials_add()` | Store credentials, auto-injected via `{{PLACEHOLDER}}` |
| `chatbot_send()` | Talk to a target chatbot, every turn logged and numbered (AI Chatbot assessments) |
| `update_asvs_requirement()` | Record a PASS / FAIL / NA verdict on an OWASP ASVS requirement |

Each assessment's container is built on AIDA's `aida-pentest` image (~2 GB) with Claude Code added. For a missing system tool, add it to `agent/Dockerfile`, then run `aida run "<assessment>" --rebuild --recreate`.

> Full reference → [MCP_TOOLS.md](Docs/MCP_TOOLS.md)

---

## What's New in v1.2.0

- **One command to install** — HTTPS on port 31337, a setup code for the first account, `aida update` to upgrade (your data is kept)
- **Claude Code in each assessment's container** — **Open in terminal** or `aida run`; nothing runs on your host
- **Lead agent and workers** — the lead splits the assessment into missions and runs worker subagents in parallel
- **LLM gateway** — Anthropic, OpenRouter, DeepInfra or any Anthropic-compatible endpoint; the container never holds your key; usage in Settings › AI
- **Get started guide** — on the dashboard after the first login: connect your AI, create an assessment, launch the agent
- **AI Chatbot template** — LLM red-team on a chatbot, every exchange logged and numbered
- **No password on the AIDA machine** — `aida run` signs in through the backend container (`AIDA_NO_LOCAL_AUTH=1` turns it off)
- **Out-of-scope alert** — when the agent points an attack tool at a host outside the scope, it is told at once and you get **Add to scope** / **Dismiss**; nothing is blocked
- **Web search for the agent** — Claude Code's WebSearch (Anthropic; other providers if they support it)
- **Clean deletes** — deleting an assessment also removes its agent container, network and volume
- **Security** — only `aida-runner` holds the Docker socket (the backend gets an allowlisted Docker API), PostgreSQL has no network and a random password, agent containers run without root on their own network with resource limits
- **amd64 and arm64 images** — native on Apple Silicon and ARM Linux
- **Removed** — the host CLI launcher (`aida --assessment … --cli codex|kimi|qwen`) and external MCP clients: use **Open in terminal** or `aida run`

### v1.1.0

- **Authentication** — JWT, admin/user roles, first-run setup wizard
- **PDF reports** — one-click export per assessment
- **CVSS 4.0** — automatic scoring on every finding
- **Attack timeline** — auto-generated per engagement
- **Notifications** — Telegram, Slack, Email with optional PDF attachment
- **Assessment templates** — start from predefined methodologies
- **`aida-pentest` container** — lightweight built-in environment, no Exegol required
- **`python_exec` + `http_request`** — advanced execution tools
- **Cross-assessment findings view** — aggregate and filter findings across all engagements
- **Security hardening** — Docker socket proxy, path traversal prevention, PostgreSQL bound to localhost

> !! Run locally or on your LAN. Do not expose the dashboard to the public. !!

---

## Documentation

| | |
|--|--|
| [INSTALLATION.md](Docs/INSTALLATION.md) | Full setup |
| [USER_GUIDE.md](Docs/USER_GUIDE.md) | Platform usage guide |
| [MCP_TOOLS.md](Docs/MCP_TOOLS.md) | Agent tool reference |
| [RESET_PASSWORD.md](Docs/RESET_PASSWORD.md) | Locked out: `aida reset-password` |
| [ARCHITECTURE.md](Docs/ARCHITECTURE.md) | Technical deep dive |

---

## Contributing

AIDA is actively developed.

**Planned:**
- OWASP testing guidelines integration
- Active Directory / internal network module
- Enhanced CLI capabilities

Issues and PRs welcome → [GitHub Issues](https://github.com/Vasco0x4/AIDA/issues)

Hacking on AIDA? `./start.sh --dev` runs it from source with hot reload — see [dev mode](Docs/INSTALLATION.md#contributing-dev-mode).

---

## License

**AGPL v3** — free and open source.

---

## Credits

- [Claude Code](https://www.anthropic.com/claude-code) — the agent
- [Model Context Protocol](https://modelcontextprotocol.io/) — how the agent calls AIDA's tools
- [OWASP Juice Shop](https://owasp.org/www-project-juice-shop/) — the lab in the screenshot
- The security community for the open-source tooling

---

<p align="center">
  Questions or feedback? Join the community on <a href="https://discord.gg/RVJTWtkVA2"><strong>Discord</strong></a>
</p>

<p align="center">
  <a href="https://github.com/Vasco0x4/AIDA">⭐ Star on GitHub</a> •
  <a href="https://discord.gg/RVJTWtkVA2">💬 Discord</a> •
  <a href="https://github.com/Vasco0x4/AIDA/issues">Report Bug</a> •
  <a href="mailto:Vasco0x4@proton.me">Contact</a>
</p>
