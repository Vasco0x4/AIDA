# MCP Tools Reference

Complete reference for all MCP tools available to the Claude Code agent.

---

## Overview

AIDA exposes tools through the Model Context Protocol (MCP). These tools give the Claude Code agent the ability to:

- Execute commands in the assessment's container
- Document findings and observations
- Track reconnaissance data
- Manage credentials
- Run specialized security scans

Claude's own Bash, Read and Write tools run in the same container. Bash commands are logged in AIDA (Commands page) but are not approval-gated: command approvals apply to `execute`, `python_exec` and `http_request` only (and `scan`, which runs through `execute`).

---

## Transport: HTTP from the agent containers

MCP is internal: the agent containers are the only supported client.
`aida run` agents reach the MCP server over HTTP (Streamable HTTP) at `/mcp`,
with a key the backend mints for each agent container. The key is bound to
one assessment and works only from private addresses. Nothing to set up: the
backend creates the key with the container and revokes it with the container
or the assessment.

- **Keys are bcrypt-hashed** at rest.
- **Agent keys only see their assessment** (the MCP server is pinned to it).
- **The `/mcp` route answers 503 to any other key** unless the
  `mcp_http_enabled` platform setting is on (off by default; there is no UI
  toggle).

---

## 📋 MCP Tools Cheatsheet

| Category | Tool | Signature | Description |
|----------|------|-----------|-------------|
| **Assessment** | `load_assessment` | `load_assessment(name="Target")` | Read the pinned assessment's current state |
| **Cards** | `add_card` | `add_card(card_type="finding", title="...", severity="HIGH", ...)` | Create finding card |
| | | `add_card(card_type="observation", title="...", notes="...")` | Create observation card |
| | | `add_card(card_type="info", title="...", context="...")` | Create info card |
| | `list_cards` | `list_cards()` | List all cards |
| | | `list_cards(card_type="finding", severity="CRITICAL")` | Filter cards by type/severity |
| | `update_card` | `update_card(card_id=42, status="confirmed", proof="...")` | Update existing card |
| | `delete_card` | `delete_card(card_id=42)` | Delete card by ID |
| **ASVS** | `list_asvs_requirements` | `list_asvs_requirements(status="NOT_TESTED", chapter="V6")` | Read the ASVS grid, filtered by status, chapter or level |
| | `get_asvs_summary` | `get_asvs_summary()` | Coverage: tested, PASS / FAIL / NA counts, per chapter |
| | `update_asvs_requirement` | `update_asvs_requirement(req_id="V1.2.4", status="FAIL", analysis="...", command_used="...")` | Record a verdict on one requirement |
| **Recon** | `add_recon_data` | `add_recon_data(data_type="endpoint", name="/api/users", details={...})` | Add single recon entry |
| | | `add_recon_data(entries=[{...}, {...}])` | Batch import recon data |
| | `list_recon` | `list_recon()` | List all recon data |
| | | `list_recon(data_type="subdomain", limit=100)` | Filter recon by type |
| **Execution** | `execute` | `execute(command="nmap -sV 10.0.0.1")` | Run shell command in the assessment's container |
| | | `execute(command="...", phase="recon")` | Run with phase context |
| | `python_exec` | `python_exec(code="import socket; ...")` | Execute Python code in the assessment's container |
| | | `python_exec(code="...", phase="recon")` | Run Python with phase context |
| | `http_request` | `http_request(method="GET", url="https://...")` | Make HTTP request from the assessment's container |
| | | `http_request(method="POST", url="...", body={...}, headers={...})` | POST with body and headers |
| **Pentesting** | `scan` | `scan(type="nmap_quick", target="10.0.0.1")` | Quick nmap scan |
| | | `scan(type="nmap_full", target="10.0.0.1", ports="1-65535")` | Full port scan |
| | | `scan(type="gobuster", target="https://...", wordlist="medium")` | Directory enumeration |
| | | `scan(type="ffuf", target="https://.../FUZZ", wordlist="common")` | Web fuzzing |
| | `subdomain_enum` | `subdomain_enum(domain="acme.com")` | Find subdomains |
| | `ssl_analysis` | `ssl_analysis(target="acme.com:443")` | Analyze SSL/TLS config |
| | `tech_detection` | `tech_detection(url="https://acme.com")` | Detect technology stack |
| **Credentials** | `credentials_add` | `credentials_add(credential_type="bearer_token", name="...", token="...")` | Store bearer token |
| | | `credentials_add(credential_type="cookie", name="...", cookie_value="...")` | Store cookie |
| | | `credentials_add(credential_type="ssh", username="...", password="...")` | Store SSH credentials |
| | `credentials_list` | `credentials_list()` | List all stored credentials |
| | | `credentials_list(credential_type="bearer_token")` | Filter by credential type |
| **Chatbot** | `chatbot_open_session` | `chatbot_open_session(agent="atk-roleplay", vector="v-policy-override")` | New conversation with the target chatbot |
| | `chatbot_send` | `chatbot_send(session_id="...", message="...")` | Send one turn; returns the reply and its log `seq` |
| | `chatbot_log` | `chatbot_log(session_id="...", from_seq=0)` | Read the numbered conversation log back |

---

## Tool Categories

| Category | Tools | Purpose |
|----------|-------|---------|
| [Assessment](#assessment-management) | 1 | Read the pinned assessment |
| [Cards](#cards-management) | 4 | Findings, observations, info |
| [ASVS](#owasp-asvs-grid) | 3 | Walk the OWASP ASVS grid (ASVS assessments) |
| [Recon](#reconnaissance) | 2 | Track discovered assets |
| [Execution](#command-execution) | 3 | Run commands, Python code, HTTP requests in the assessment's container |
| [Pentesting](#pentesting-tools) | 4 | Specialized security tools |
| [Credentials](#credentials-management) | 2 | Store and retrieve creds |
| [Chatbot](#chatbot-tools) | 3 | Talk to the target chatbot (AI Chatbot assessments) |

---

## Assessment Management

### `load_assessment`

Reads the current state of the agent's assessment. The assessment is pinned to the agent's key and preloaded: the agent can't load another one, and `name` must be the pinned assessment's name.

> Assessments are created via the web interface, not by the AI. `create_assessment` and `list_assessments` also exist, but an agent key can't create an assessment and only lists its own.

**Parameters:**

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `name` | string | Yes | Assessment name |
| `skip_data` | boolean | No | If true, only sets context without returning data |

**Returns:**
- Assessment metadata (name, target, container)
- Existing findings and observations
- Recon data collected so far
- Recent command history
- Stored credentials (placeholders only)

---

## Cards Management

Cards are the primary way to document findings.

### `add_card`

Create a finding, observation, or info card.

**Examples:**

```python
# Critical finding
add_card(
    card_type="finding",
    title="SQL Injection in Login Form",
    severity="CRITICAL",
    status="confirmed",
    target_service="https://app.acme.com/login",
    technical_analysis="The login form is vulnerable to SQL injection via the username parameter.",
    proof="sqlmap -u 'https://app.acme.com/login' --data='user=admin&pass=test' -p user --dbs"
)

# Observation
add_card(
    card_type="observation",
    title="Missing Rate Limiting",
    target_service="https://app.acme.com/api",
    notes="The API does not implement rate limiting. This could allow brute force attacks."
)

# Info
add_card(
    card_type="info",
    title="Technology Stack",
    context="Frontend: React 18\nBackend: Node.js/Express\nDatabase: PostgreSQL 14"
)
```

**Returns:** Card ID

---

### `list_cards`

List all cards with optional filters.

**Examples:**

```python
# All cards
list_cards()

# Only critical findings
list_cards(card_type="finding", severity="CRITICAL")

# All observations
list_cards(card_type="observation")
```

---

### `update_card`

Update an existing card by ID.

**Example:**

```python
update_card(
    card_id=42,
    status="confirmed",
    proof="Additional exploitation proof:\n$ curl -X POST..."
)
```

---

### `delete_card`

Delete a card by ID.

**Example:**

```python
delete_card(card_id=42)
```

---

## OWASP ASVS Grid

Only for assessments made from the **OWASP ASVS** template. The grid holds one row per ASVS requirement; the agent walks it and records a verdict on each one.

### `list_asvs_requirements`

Lists the requirements. Filter with `status` (`NOT_TESTED`, `PASS`, `FAIL`, `NA`), `chapter` (e.g. `V6`) or `level` (1, 2, 3).

### `get_asvs_summary`

Returns the coverage: total requirements, how many are tested, counts per status and per chapter. The engagement is complete when nothing is `NOT_TESTED`.

### `update_asvs_requirement`

Records a verdict on one requirement (`req_id`, e.g. `V1.2.4`) with the `analysis` and the `command_used`. On `FAIL`, give a `cvss_vector` (or a `severity`): the requirement then shows as a finding in the report.

```python
update_asvs_requirement(
    req_id="V6.2.1",
    status="FAIL",
    analysis="Passwords of 4 characters are accepted on /register.",
    command_used="curl -s -X POST https://app.example.com/register -d 'user=t&pass=abcd'",
    cvss_vector="CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:L/VI:L/VA:N/SC:N/SI:N/SA:N"
)
```

---

## Reconnaissance

Track discovered assets automatically.

### `add_recon_data`

Add reconnaissance data (single or batch).

**Examples:**

```python
# Single entry
add_recon_data(
    data_type="subdomain",
    name="api.acme.com",
    details={"ip": "10.0.0.5", "source": "subfinder"}
)

# Batch entry
add_recon_data(entries=[
    {"data_type": "endpoint", "name": "/api/v1/users"},
    {"data_type": "endpoint", "name": "/api/v1/admin"},
    {"data_type": "endpoint", "name": "/api/v1/config"},
])
```

---

### `list_recon`

List reconnaissance data with filters.

**Examples:**

```python
# All recon data
list_recon()

# Just endpoints
list_recon(data_type="endpoint")

# Just subdomains
list_recon(data_type="subdomain", limit=100)
```

---

## Command Execution

Three tools allow code execution inside the assessment's container. They follow the command approval mode (**Commands › Command Approval**); Claude's own Bash does not. Each has its own independently configurable output max length (**Settings › General › Command Settings › Output Max Length**).

### `execute`

Execute any shell command in the assessment's container.

**Examples:**

```python
# Simple command
execute(command="whoami")

# With phase context
execute(
    command="nmap -sV -sC 10.0.0.1",
    phase="reconnaissance"
)

# Complex command
execute(command="sqlmap -u 'https://target.com/api?id=1' --dbs --batch")
```

**Returns:**
- Command output (stdout/stderr)
- Exit code
- Execution time

**Notes:**
- Commands may require approval based on settings
- Output is truncated to the `execute` output max length setting
- Credential placeholders (`{{TOKEN}}`) are auto-substituted

---

### `python_exec`

Execute Python code directly inside the assessment's container via stdin, without shell escaping issues.

**Examples:**

```python
# Network recon
python_exec(code="""
import socket
ip = socket.gethostbyname('acme.com')
print(f'Resolved: {ip}')
""")

# Use installed libraries (requests, scapy, impacket, etc.)
python_exec(
    code="""
import requests
r = requests.get('https://target.com/api/users', verify=False)
print(r.status_code, r.text[:500])
""",
    phase="recon"
)
```

**Returns:**
- Python stdout/stderr output
- Exit code

**Notes:**
- Code is passed via stdin — no shell escaping needed
- All tools installed in the container are available (requests, scapy, impacket, etc.)
- Output is truncated to the `python_exec` output max length setting
- Credential placeholders (`{{TOKEN}}`) are auto-substituted in the code

---

### `http_request`

Make HTTP requests directly from the assessment's container. Useful for testing endpoints that require specific network routing, proxies, or certificates.

**Parameters:**

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `method` | string | Yes | HTTP method: `GET`, `POST`, `PUT`, `DELETE`, `PATCH`, `HEAD`, `OPTIONS` |
| `url` | string | Yes | Target URL |
| `headers` | object | No | HTTP headers dict |
| `body` | any | No | Request body (dict → JSON, string → raw) |
| `timeout` | int | No | Request timeout in seconds (default: 30) |
| `verify_ssl` | bool | No | Verify SSL certificates (default: true) |
| `follow_redirects` | bool | No | Follow HTTP redirects (default: true) |
| `proxy` | string | No | Proxy URL (e.g. `http://127.0.0.1:8080`) |
| `phase` | string | No | Phase context for logging |

**Examples:**

```python
# Simple GET
http_request(method="GET", url="https://target.com/api/users")

# POST with JSON body
http_request(
    method="POST",
    url="https://target.com/api/login",
    headers={"Content-Type": "application/json"},
    body={"username": "admin", "password": "test"}
)

# With auth header and SSL bypass
http_request(
    method="GET",
    url="https://internal.target.com/admin",
    headers={"Authorization": "Bearer {{ADMIN_API_TOKEN}}"},
    verify_ssl=False,
    phase="exploitation"
)

# Through Burp proxy
http_request(
    method="GET",
    url="https://target.com/api/secret",
    proxy="http://127.0.0.1:8080",
    verify_ssl=False
)
```

**Returns:**
- Status code and response headers
- Response body (truncated to `http_request` output max length setting)
- Response time

**Notes:**
- Requests are made from within the assessment's container (same network access as its commands)
- Credential placeholders (`{{TOKEN}}`) are auto-substituted in headers and body
- Commands may require approval based on settings

---

## Pentesting Tools

Specialized wrappers for common security tools.

### `scan`

Run security scans with common tools.

**Scan Types:**

| Type | Tool | Purpose |
|------|------|---------|
| `nmap_quick` | nmap | Fast scan of top ports |
| `nmap_full` | nmap | All ports + version detection |
| `nmap_vuln` | nmap | Vulnerability scripts |
| `gobuster` | gobuster | Directory enumeration |
| `ffuf` | ffuf | Web fuzzing |
| `dirb` | dirb | Directory bruteforce |
| `nikto` | nikto | Web server scanner |

**Wordlist Options:**

| Option | Description |
|--------|-------------|
| `common` | Fast, common paths |
| `medium` | Balanced |
| `large` | Thorough |
| `dirb` | dirb default list |
| `raft-small` | Raft small words |
| `raft-medium` | Raft medium words |

**Examples:**

```python
# Quick nmap scan
scan(type="nmap_quick", target="10.0.0.1")

# Full port scan with version detection
scan(type="nmap_full", target="10.0.0.1", ports="1-65535")

# Directory enumeration
scan(
    type="gobuster",
    target="https://app.acme.com",
    wordlist="medium",
    extensions="php,html,js"
)

# Web fuzzing with custom flags
scan(
    type="ffuf",
    target="https://app.acme.com/FUZZ",
    wordlist="common",
    extra_flags="-mc 200,301,302"
)
```

---

### `subdomain_enum`

Enumerate subdomains for a domain.

**Example:**

```python
subdomain_enum(domain="acme.com")
```

---

### `ssl_analysis`

Analyze SSL/TLS certificate and configuration.

**Examples:**

```python
ssl_analysis(target="acme.com")
ssl_analysis(target="10.0.0.1:8443")
```

**Checks:**
- Certificate validity
- Cipher suites
- Protocol versions
- Known vulnerabilities

---

### `tech_detection`

Detect technology stack of a website.

**Example:**

```python
tech_detection(url="https://app.acme.com")
```

Uses: whatweb, wappalyzer (if available)

---

## Credentials Management

Store and retrieve discovered credentials.

### `credentials_add`

Add authentication credentials.

**Credential Types:**

| Type | Fields | Use |
|------|--------|-----|
| `bearer_token` | `token` | API bearer tokens |
| `api_key` | `token` | API keys |
| `basic_auth` | `username`, `password` | HTTP basic auth |
| `cookie` | `cookie_value` | Session cookies |
| `ssh` | `username`, `password` | SSH credentials |
| `custom` | `custom_data` | Other formats |

**Examples:**

```python
# Bearer token
credentials_add(
    credential_type="bearer_token",
    name="Admin API Token",
    token="eyJhbGciOiJIUzI1NiIs...",
    service="API",
    target="https://api.acme.com"
)
# Creates placeholder: {{ADMIN_API_TOKEN}}

# SSH credentials
credentials_add(
    credential_type="ssh",
    name="Web Server Root",
    username="root",
    password="admin123",
    target="10.0.0.5"
)
# Creates placeholder: {{WEB_SERVER_ROOT}}

# Cookie
credentials_add(
    credential_type="cookie",
    name="Admin Session",
    cookie_value="session=abc123; admin=true",
    notes="Expires in 24 hours"
)
```

**Placeholder Substitution:**

Once stored, use placeholders in commands:

```python
execute(command="curl -H 'Authorization: Bearer {{ADMIN_API_TOKEN}}' https://api.acme.com/admin")
```

The placeholder is automatically replaced with the actual token.

---

### `credentials_list`

List all stored credentials.

---

## Chatbot Tools

Only for assessments made from the **AI Chatbot** template. The target is the assessment's first target domain. Every message to it goes through these tools, never a raw `http_request`, so the whole conversation is logged and numbered.

### `chatbot_open_session`

Opens a fresh conversation and returns a `session_id`. `agent` is the attacker agent's label, `vector` the approved attack vector it tests: both are stamped on every logged line.

### `chatbot_send`

Sends one turn on an open session and returns the chatbot's reply and its log `seq`. Findings cite these `seq` numbers. Sends are throttled to a gentle pace and capped per agent.

### `chatbot_log`

Reads the log back: every message sent and every reply, by `seq`. Filter with `session_id`, page with `from_seq` (and `limit`, 50 by default, 200 at most). The log is kept on the AIDA machine in `backend/logs/assessment-<id>/chatbot/conversation.jsonl` and survives restarts.

---

## Related Documentation

- [User Guide](USER_GUIDE.md) - How to use the platform
- [Architecture](ARCHITECTURE.md) - Technical deep dive
- [Installation](INSTALLATION.md) - Setup guide
