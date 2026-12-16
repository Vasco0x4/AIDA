#!/usr/bin/env python3
"""
The Python half of the `aida` command: per-assessment agent containers
(`aida run | shell | ps | stop | rm`). Claude Code runs inside each
assessment's own container, never on this machine.
"""
import os
import re
import shlex
import sys
import json
import subprocess
from pathlib import Path
from typing import Optional


def ensure_cli_dependencies():
    """Ensure CLI dependencies are installed before importing them"""
    AIDA_ROOT = Path(__file__).parent.absolute()
    VENV_DIR = AIDA_ROOT / ".venv"
    REQUIREMENTS_FILE = AIDA_ROOT / "requirements.txt"
    
    # Check if we can import required packages
    try:
        import click
        import httpx
        from rich.console import Console
        return  # All dependencies available
    except ImportError:
        pass  # Need to install
    
    # Try to use venv if it exists
    python_bin = "python3"
    if VENV_DIR.exists():
        venv_python = VENV_DIR / "bin" / "python"
        if venv_python.exists():
            python_bin = str(venv_python)
    
    print("🔧 Installing CLI dependencies...", file=sys.stderr)
    
    # Create venv if it doesn't exist
    if not VENV_DIR.exists():
        print(f"📦 Creating virtual environment at {VENV_DIR}...", file=sys.stderr)
        try:
            subprocess.run([sys.executable, "-m", "venv", str(VENV_DIR)],
                           check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as e:
            print("❌ Failed to create the virtual environment.", file=sys.stderr)
            if e.stderr:
                print(e.stderr.rstrip(), file=sys.stderr)
            print(f"💡 Create it yourself, then re-run:\n"
                  f"   {sys.executable} -m venv {VENV_DIR}", file=sys.stderr)
            sys.exit(1)
        
        # Update python_bin to use new venv
        python_bin = str(VENV_DIR / "bin" / "python")
    
    # Install dependencies
    if REQUIREMENTS_FILE.exists():
        print(f"📥 Installing from {REQUIREMENTS_FILE.name}...", file=sys.stderr)
        try:
            subprocess.run(
                [python_bin, "-m", "pip", "install", "-r", str(REQUIREMENTS_FILE)],
                check=True,
                capture_output=True,
                text=True,
            )
            print("✅ Dependencies installed successfully", file=sys.stderr)
        except subprocess.CalledProcessError as e:
            print("❌ Failed to install the CLI dependencies (click, httpx, rich).", file=sys.stderr)
            for stream in (e.stdout, e.stderr):   # pip's real reason is in here
                if stream:
                    print(stream.rstrip(), file=sys.stderr)
            print(f"\n💡 Install them yourself, then re-run:\n"
                  f"   {python_bin} -m pip install -r {REQUIREMENTS_FILE}", file=sys.stderr)
            sys.exit(1)
    
    # If we installed in venv, we need to re-execute with that Python
    if python_bin != sys.executable and VENV_DIR.exists():
        venv_python = VENV_DIR / "bin" / "python"
        if venv_python.exists():
            # Re-execute this script with the venv Python
            os.execv(str(venv_python), [str(venv_python)] + sys.argv)


# Ensure dependencies before importing heavy packages
ensure_cli_dependencies()

# Now safe to import
import click
import httpx
from rich.console import Console
from rich.table import Table
from rich import box

console = Console()

# Configuration
AIDA_ROOT = Path(__file__).parent.absolute()
AIDA_CONFIG_DIR = AIDA_ROOT / ".aida"
SESSION_FILE = AIDA_CONFIG_DIR / "session"
API_KEY_FILE = AIDA_CONFIG_DIR / "api-key"

DEFAULT_BACKEND = "http://localhost:8000/api"


def _read_file_token(path: Path) -> Optional[str]:
    """Read a token from a chmod-600 file, return None if missing/empty."""
    if path.exists():
        try:
            return path.read_text().strip() or None
        except OSError:
            pass
    return None


def _write_file_token(path: Path, token: str) -> None:
    """Write token to path with owner-only permissions."""
    AIDA_CONFIG_DIR.mkdir(exist_ok=True)
    path.write_text(token)
    path.chmod(0o600)


def _validate_token(backend_url: str, token: str) -> bool:
    """Return True if token is accepted by /auth/me."""
    try:
        with httpx.Client(timeout=5.0) as client:
            r = client.get(f"{backend_url}/auth/me",
                           headers={"Authorization": f"Bearer {token}"})
        return r.status_code == 200
    except httpx.ConnectError:
        console.print("[red]✗ Cannot reach backend — is it running?[/red]\n")
        console.print("  → [cyan]aida start[/cyan]\n")
        sys.exit(1)


def _do_login(backend_url: str) -> str:
    """Prompt for credentials, call /auth/login, return short-lived token."""
    import getpass
    console.print("[bold]AIDA Backend Login[/bold]")
    username = console.input("  Username: ")
    password = getpass.getpass("  Password: ")

    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.post(
                f"{backend_url}/auth/login",
                json={"username": username, "password": password},
            )
        if response.status_code == 200:
            return response.json()["access_token"]
        elif response.status_code == 401:
            console.print("[red]✗ Invalid credentials[/red]\n")
            sys.exit(1)
        else:
            console.print(f"[red]✗ Login failed ({response.status_code})[/red]\n")
            sys.exit(1)
    except httpx.ConnectError:
        console.print("[red]✗ Cannot reach backend — is it running?[/red]\n")
        console.print("  → [cyan]aida start[/cyan]\n")
        sys.exit(1)


def _fetch_api_key(backend_url: str, session_token: str) -> Optional[str]:
    """Exchange a valid session token for a long-lived API key (1 year)."""
    try:
        with httpx.Client(timeout=10.0) as client:
            r = client.post(
                f"{backend_url}/auth/api-token",
                headers={"Authorization": f"Bearer {session_token}"},
            )
        if r.status_code == 200:
            return r.json().get("api_token")
    except Exception:
        pass
    return None


def _local_trust_token() -> Optional[str]:
    """Mint an API token straight from the backend container, no password.

    Whoever can `docker exec` into aida_backend can already read the database
    and reset any password (Docs/RESET_PASSWORD.md), so asking them for a
    password adds friction, not security — and it was asked again in the
    terminal that "Open in terminal" opens, right after signing in on the web.
    The token is for the first active admin (agent sessions need an admin).
    Returns None when AIDA runs on another machine (no such container here):
    then the usual login applies. AIDA_NO_LOCAL_AUTH=1 turns this off.
    """
    if os.getenv("AIDA_NO_LOCAL_AUTH"):
        return None
    script = (
        "from database import SessionLocal\n"
        "from models.user import User\n"
        "from auth import create_api_token\n"
        "db = SessionLocal()\n"
        "u = (db.query(User).filter(User.role == 'admin', User.is_active.is_(True))\n"
        "     .order_by(User.id).first())\n"
        "print('TOKEN|%s|%s' % (u.username, create_api_token(u.id, u.username)) if u else 'NO_ADMIN')\n"
    )
    container = os.getenv("AIDA_BACKEND_CONTAINER", "aida_backend")
    try:
        result = subprocess.run(["docker", "exec", "-i", container, "python", "-"],
                                input=script, capture_output=True, text=True, timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("TOKEN|"):
            _, username, token = line.split("|", 2)
            console.print(f"[green]✓[/green] Signed in as [cyan]{username}[/cyan] "
                          "[dim](AIDA runs on this machine: no password needed)[/dim]")
            return token.strip()
        if line.strip() == "NO_ADMIN":
            console.print("[yellow]⚠ No admin account yet — create it in the web UI first "
                          "(the setup code: [cyan]aida status[/cyan]).[/yellow]\n")
            sys.exit(1)
    return None


def authenticate(backend_url: str) -> str:
    """Return a valid token for backend API calls.

    Priority:
      1. AIDA_TOKEN env var (CI / scripting)
      2. .aida/api-key  — long-lived (1 year), never prompts once set
      3. .aida/session  — 24h token from a previous login
      4. AIDA runs on this machine → token minted locally, no password
      5. Interactive login → issues api-key stored in .aida/api-key
    """
    # 1. Env var override (CI / scripting)
    token = os.getenv("AIDA_TOKEN")
    if token:
        return token

    # 2. Long-lived API key — valid for 1 year, silently reused
    token = _read_file_token(API_KEY_FILE)
    if token and _validate_token(backend_url, token):
        return token
    if token:
        API_KEY_FILE.unlink(missing_ok=True)  # expired, remove

    # 3. Short-lived session token from a previous login
    token = _read_file_token(SESSION_FILE)
    if token and _validate_token(backend_url, token):
        # Upgrade to a long-lived API key while the session is still valid
        api_key = _fetch_api_key(backend_url, token)
        if api_key:
            _write_file_token(API_KEY_FILE, api_key)
            SESSION_FILE.unlink(missing_ok=True)
            return api_key
        return token
    if token:
        SESSION_FILE.unlink(missing_ok=True)

    # 4. AIDA runs on this machine: no password (see _local_trust_token)
    api_key = _local_trust_token()
    if api_key and _validate_token(backend_url, api_key):
        _write_file_token(API_KEY_FILE, api_key)
        return api_key

    # 5. Interactive login — AIDA runs elsewhere, or AIDA_NO_LOCAL_AUTH is set
    session_token = _do_login(backend_url)
    api_key = _fetch_api_key(backend_url, session_token)
    if api_key:
        _write_file_token(API_KEY_FILE, api_key)
        console.print("[green]✓ Authenticated[/green]\n")
        return api_key
    # Fallback: api-token endpoint unavailable, cache the session token
    _write_file_token(SESSION_FILE, session_token)
    console.print("[green]✓ Authenticated[/green]\n")
    return session_token


def resolve_workspace(assessment_name: str, backend_url: str, token: str = "") -> Optional[dict]:
    """Resolve assessment workspace via API, with retry on transient network errors"""
    import time

    max_retries = 3
    retry_delays = [1, 2, 4]  # exponential backoff in seconds

    for attempt in range(max_retries):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            with httpx.Client(timeout=10.0) as client:
                response = client.get(
                    f"{backend_url}/workspace/resolve",
                    params={"assessment_name": assessment_name},
                    headers=headers,
                )

                if response.status_code == 200:
                    return response.json()
                elif response.status_code == 404:
                    return None
                else:
                    # Non-retryable HTTP error, will be handled by caller
                    return None

        except httpx.ConnectError:
            # Backend is not reachable at all — don't retry, fail fast
            console.print("\n[red]✗ Failed to connect to AIDA backend[/red]\n")
            console.print("[yellow]Troubleshooting:[/yellow]")
            console.print("  1. Check: [cyan]aida status[/cyan]")
            console.print("  2. Start: [cyan]aida start[/cyan]")
            console.print("  3. Still failing: [cyan]aida doctor[/cyan]\n")
            sys.exit(1)

        except (httpx.ReadError, httpx.WriteError, httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ReadTimeout) as e:
            # Transient network error (e.g. "Connection reset by peer") — retry
            if attempt < max_retries - 1:
                console.print(f"[yellow]⚠ Backend connection dropped ({type(e).__name__}), retrying in {retry_delays[attempt]}s...[/yellow]")
                time.sleep(retry_delays[attempt])
            else:
                console.print(f"\n[red]✗ Backend connection failed after {max_retries} attempts: {e}[/red]\n")
                console.print("[yellow]Troubleshooting:[/yellow]")
                console.print("  1. Check: [cyan]aida status[/cyan]")
                console.print("  2. Restart: [cyan]aida restart[/cyan]")
                console.print("  3. Check logs: [cyan]aida logs backend[/cyan]\n")
                sys.exit(1)

    return None


def _web_url(path: str = "") -> str:
    """The web UI on this machine (start.sh writes .aida/port for a custom port)."""
    port_file = AIDA_ROOT / ".aida" / "port"
    port = os.getenv("AIDA_PORT") or (port_file.read_text().strip() if port_file.exists() else "31337")
    return f"https://localhost:{port}{path}"


def show_assessment_not_found(assessment_name: str, backend_url: str):
    """Display detailed error when assessment workspace cannot be resolved"""
    console.print(f"\n[red]✗ Cannot load assessment '{assessment_name}'[/red]\n")

    console.print("  Check the name: it is the assessment's name in the web UI (quote it if it has spaces).")
    console.print(f"  No assessment yet? Create one there first:\n  → [cyan]{_web_url()}[/cyan]\n")
    sys.exit(1)


# =============================================================================
# Agent containers — `aida run <assessment>`
# =============================================================================
# One container per assessment, made by aida-runner from its frozen template
# (the backend's POST /api/assessments/{id}/agent/container): the
# aida-pentest tools and Claude Code, as a non-root user without sudo holding
# no capability but NET_RAW, on its own network, with its own Claude volume
# and an MCP key bound to its assessment. `aida run` asks the backend for it:
# it never creates containers nor mints keys itself.
#
# Each session of the assessment runs Claude Code in its own tmux session in
# that container. `aida run` opens one (POST .../agent/sessions, or
# .../agent/sessions/{id}/terminal to resume it: the backend hands out a
# gateway token), starts Claude in tmux and attaches; once that tmux session
# ends, DELETE .../agent/sessions/{id}/terminal revokes the token. Detaching
# (Ctrl-b d) keeps Claude running. The web UI's Open in terminal runs
# `aida run` too, through the host helper (tools/helper.py).

# The image aida-runner uses (same setting in docker-compose.yml). Published
# for amd64 and arm64; built here from agent/Dockerfile when it can't be
# downloaded (fork, offline) or with --rebuild.
AGENT_IMAGE = os.getenv(
    "AIDA_AGENT_IMAGE", f"vasco0x4/aida-agent:{os.getenv('AIDA_VERSION') or 'latest'}"
)
AGENT_BUILD_DIR = AIDA_ROOT / "agent"
# Must match the backend's AGENT_CONTAINER_PREFIX (same env var name there).
AGENT_CONTAINER_PREFIX = os.getenv("AGENT_CONTAINER_PREFIX", "aida-agent-")
AGENT_USER = "aida"
AGENT_HOME = f"/home/{AGENT_USER}/.aida"
BACKEND_CONTAINER = os.getenv("AIDA_BACKEND_CONTAINER", "aida_backend")

def _docker(*args: str, check: bool = True, input: Optional[str] = None) -> subprocess.CompletedProcess:
    """Run a docker CLI command and capture its output."""
    try:
        result = subprocess.run(
            ["docker", *args], capture_output=True, text=True, input=input
        )
    except FileNotFoundError:
        console.print("[red]✗ docker CLI not found in PATH[/red]\n")
        sys.exit(1)
    if check and result.returncode != 0:
        console.print(f"[red]✗ docker {' '.join(args[:2])} failed:[/red] {result.stderr.strip()}\n")
        sys.exit(1)
    return result


def _docker_ok(*args: str) -> bool:
    return _docker(*args, check=False).returncode == 0


def _container_state(name: str) -> Optional[str]:
    """Return the container status ("running", "exited", ...) or None if missing."""
    result = _docker("inspect", "-f", "{{.State.Status}}", name, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def _check_agent_prerequisites() -> None:
    if not _docker_ok("info"):
        console.print("[red]✗ Docker daemon is not reachable — start Docker first[/red]\n")
        sys.exit(1)
    if _container_state(BACKEND_CONTAINER) != "running":
        console.print(f"[red]✗ Backend container '{BACKEND_CONTAINER}' is not running[/red]")
        console.print("  → [cyan]aida start[/cyan]\n")
        sys.exit(1)


def build_agent_image() -> None:
    """Build AGENT_IMAGE from agent/Dockerfile (slow: a few minutes)."""
    console.print(f"[bold]Building {AGENT_IMAGE} from agent/Dockerfile[/bold] "
                  "[dim](takes a few minutes)[/dim]\n")
    build_args = []
    # On Linux, bind-mounted workspace files keep their numeric owner: build
    # the agent user with your ids (Docker Desktop / OrbStack remap them).
    if sys.platform.startswith("linux") and os.getuid() != 0:
        build_args += ["--build-arg", f"AIDA_UID={os.getuid()}", "--build-arg", f"AIDA_GID={os.getgid()}"]
    result = subprocess.run(["docker", "build", "-t", AGENT_IMAGE, *build_args, str(AGENT_BUILD_DIR)])
    if result.returncode != 0:
        console.print(f"\n[red]✗ Failed to build {AGENT_IMAGE}[/red]\n")
        sys.exit(1)
    console.print()


class AgentApiError(Exception):
    def __init__(self, status: int, code: Optional[str], message: str, detail: dict):
        super().__init__(message)
        self.status, self.code, self.message, self.detail = status, code, message, detail


def _agent_api(method: str, backend_url: str, token: str, path: str, body: Optional[dict] = None,
               params: Optional[dict] = None, timeout: float = 30.0) -> dict:
    """Call the backend's agent routes; raise AgentApiError with the contract's code."""
    try:
        with httpx.Client(timeout=timeout) as client:
            r = client.request(method, f"{backend_url}{path}", json=body, params=params,
                               headers={"Authorization": f"Bearer {token}"})
    except httpx.ConnectError:
        console.print("[red]✗ Cannot reach the AIDA backend — is it running?[/red]  → [cyan]aida status[/cyan]\n")
        sys.exit(1)
    except httpx.TimeoutException:
        raise AgentApiError(0, "timeout", "the backend did not answer in time", {})
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = r.text
        if isinstance(detail, dict):
            raise AgentApiError(r.status_code, detail.get("code"), str(detail.get("message") or detail),
                                detail)
        raise AgentApiError(r.status_code, None, str(detail or r.reason_phrase), {})
    return r.json() if r.content else {}


def _agent_api_failure(exc: AgentApiError, assessment_name: str) -> None:
    """Explain a failed agent call and exit."""
    run = f'aida run "{assessment_name}"'
    if exc.code == "container_outdated":
        reasons = exc.detail.get("reasons") or [exc.message]
        console.print(f"[red]✗ The agent container can't be used as is:[/red] {'; '.join(reasons)}")
        console.print("  It was made by an older `aida run`, or its AIDA key was revoked. Replace it with")
        console.print(f"  → [cyan]{run} --recreate[/cyan]  [dim](the workspace and Claude's conversations "
                      "are kept; tools installed in the container are lost)[/dim]\n")
    elif exc.code == "container_unavailable":
        console.print(f"[red]✗ The agent container is not available:[/red] {exc.message}")
        if exc.detail.get("reason") in ("unreachable", "unauthorized", "not_configured"):
            console.print("  aida-runner creates the agent containers → [cyan]aida status[/cyan], "
                          "then [cyan]aida restart[/cyan] if aida_runner is down")
        console.print()
    elif exc.code in ("llm_not_configured", "invalid_model"):
        console.print(f"[red]✗ {exc.message}[/red]")
        console.print(f"  Add your API key in Settings › AI, then run this again:\n"
                      f"  → [cyan]{_web_url('/settings?tab=ai')}[/cyan]\n")
    elif exc.status == 404 and not exc.code:
        console.print("[red]✗ This AIDA backend has no agent session routes yet[/red]  → [cyan]aida update[/cyan]\n")
    elif exc.status == 403:
        console.print("[red]✗ Agent sessions need an admin account[/red]\n")
    else:
        console.print(f"[red]✗ {exc.message}[/red]" + (f" [dim]({exc.status})[/dim]" if exc.status else "") + "\n")
    sys.exit(1)


def _write_agent_file(container: str, path: str, content: str) -> None:
    """Write a private file into the container (on stdin, never in a command line)."""
    _docker("exec", "-i", "-u", AGENT_USER, container, "sh", "-c",
            f'umask 077 && mkdir -p "$(dirname {path})" && cat > {path}', input=content)


def _env_file(env: dict) -> str:
    """KEY='value' lines that aida-claude sources (values quoted for sh)."""
    return "".join(f"{key}={shlex.quote(str(value))}\n" for key, value in env.items()
                   if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(key)))


def _tmux_sessions(container: str) -> set:
    """The tmux sessions running in the container (one per agent session)."""
    result = _docker("exec", "-u", AGENT_USER, container, "tmux", "list-sessions",
                     "-F", "#{session_name}", check=False)
    return set(result.stdout.split()) if result.returncode == 0 else set()


def _tmux_alive(container: str, name: str) -> bool:
    return _docker_ok("exec", "-u", AGENT_USER, container, "tmux", "has-session", "-t", f"={name}")


def _agent_containers(fields: str) -> list:
    """Rows of this install's agent containers (``docker ps`` format fields)."""
    result = _docker("ps", "-a", "--filter", "label=aida.role=agent",
                     "--format", "{{.Names}}\t" + fields)
    rows = []
    for line in result.stdout.splitlines():
        cols = line.split("\t")
        # Another AIDA install on this Docker host uses another prefix.
        suffix = cols[0][len(AGENT_CONTAINER_PREFIX):]
        if cols[0].startswith(AGENT_CONTAINER_PREFIX) and suffix.isdigit():
            rows.append(cols)
    return rows


def _find_agent_container(assessment: str) -> str:
    """Resolve an assessment name or id to its agent container (no backend needed)."""
    for row in _agent_containers('{{.Label "aida.assessment.id"}}\t{{.Label "aida.assessment.name"}}'):
        name, aid, aname = (row + ["", "", ""])[:3]
        if assessment == aid or assessment.strip().lower() == aname.strip().lower():
            return name
    console.print(f"[red]✗ No agent container for '{assessment}'[/red] — start one with "
                  f"[cyan]aida run \"{assessment}\"[/cyan]\n")
    sys.exit(1)


def fetch_agent_system_prompt(preprompt: Optional[str], assessment_id: int,
                              backend_url: str, token: str) -> str:
    """System prompt for Claude inside the agent container, built by the backend.
    --preprompt replaces its base."""
    body = {}
    if preprompt:
        path = Path(preprompt).expanduser().resolve()
        if not path.is_file():
            console.print(f"[red]✗ Preprompt file not found: {path}[/red]\n")
            sys.exit(1)
        body["base_prompt"] = path.read_text()
    try:
        with httpx.Client(timeout=15.0) as client:
            r = client.post(f"{backend_url}/assessments/{assessment_id}/agent/system-prompt",
                            headers={"Authorization": f"Bearer {token}"}, json=body)
    except httpx.HTTPError as e:
        console.print(f"[red]✗ Could not get the agent's system prompt from the backend: {e}[/red]\n")
        sys.exit(1)
    if r.status_code != 200:
        console.print(f"[red]✗ Could not get the agent's system prompt ({r.status_code}): {r.text}[/red]")
        console.print("  → is the backend up to date? [cyan]aida update[/cyan]\n")
        sys.exit(1)
    return r.json()["system_prompt"]


@click.group()
def agent_cli():
    """Per-assessment agent containers (Claude Code runs inside the container)."""


@agent_cli.command("run")
@click.argument("assessment")
@click.argument("prompt", nargs=-1)
@click.option("--session", "session_opt", default=None, metavar="ID",
              help="Open this session (its id, or the start of it) instead of choosing one")
@click.option("--new", "new_session", is_flag=True, help="Start a new session")
@click.option("--title", default=None, help="Name of the new session")
@click.option("-m", "--model", default=None, help="Model to use (one the assessment allows)")
@click.option("--context", "context_window", default=None, metavar="SIZE",
              help="The model's context window for this launch: 1m, 200k, 400000... "
                   "(default: Settings › AI, else detected from the model)")
@click.option("--ask", is_flag=True,
              help="Keep Claude's permission prompts (by default Claude runs without them: "
                   "the container is its sandbox)")
@click.option("--permission-mode", default=None, help="Claude Code permission mode (implies --ask)")
@click.option("--preprompt", type=click.Path(), default=None, help="Custom preprompt file")
@click.option("--recreate", is_flag=True,
              help="Recreate the container (workspace and Claude conversations kept, tools installed in it are lost)")
@click.option("--pull", is_flag=True,
              help="Download the latest aida-agent image first (then --recreate switches to it)")
@click.option("--rebuild", is_flag=True,
              help="Build the aida-agent image from agent/Dockerfile instead of downloading it")
@click.option("-y", "--yes", is_flag=True, hidden=True, help="No permission prompts (now the default)")
@click.option("--continue", "resume", is_flag=True, hidden=True, help="Kept for old scripts")
def agent_run(assessment, prompt, session_opt, new_session, title, model, context_window, ask,
              permission_mode, preprompt, recreate, pull, rebuild, yes, resume):
    """Run Claude Code for ASSESSMENT in its own container, in a tmux session.

    Each session of the assessment has its own tmux session (aida-<id>):
    several run side by side, and opening one never stops another. Without
    --session or --new, choose one from the list. Ctrl-b d detaches (Claude
    keeps running); `aida run` re-attaches.
    """
    _check_agent_prerequisites()
    if new_session and session_opt:
        console.print("[red]✗ --new and --session don't go together.[/red]\n")
        sys.exit(2)
    backend_url = os.getenv("BACKEND_API_URL", DEFAULT_BACKEND)
    token = authenticate(backend_url)
    if rebuild:
        build_agent_image()
    elif pull and subprocess.run(["docker", "pull", AGENT_IMAGE]).returncode != 0:
        console.print(f"[yellow]⚠ Could not download {AGENT_IMAGE} — keeping the one here.[/yellow]")

    info = resolve_workspace(assessment, backend_url, token)
    if not info or not info.get("success"):
        show_assessment_not_found(assessment, backend_url)
    assessment_id = info["assessment_id"]
    assessment_name = info["assessment_name"]
    container_path = info["container_path"]
    base = f"/assessments/{assessment_id}/agent"

    # 1. The container, made or started by aida-runner (which downloads the
    #    image if needed; built here when that fails).
    def ensure_container() -> dict:
        return _agent_api("POST", backend_url, token, f"{base}/container",
                          params={"recreate": "true"} if recreate else None, timeout=600.0)
    try:
        try:
            c = ensure_container()
        except AgentApiError as exc:
            if rebuild or exc.detail.get("reason") not in ("image_unavailable", "image_not_conformant"):
                raise
            console.print(f"[yellow]⚠ {exc.message} — building it from agent/Dockerfile instead.[/yellow]\n")
            build_agent_image()
            c = ensure_container()
    except AgentApiError as exc:
        _agent_api_failure(exc, assessment_name)
    container = c["name"]
    if c.get("created"):
        console.print(f"[green]✓[/green] Container [cyan]{container}[/cyan] "
                      f"{'recreated' if recreate else 'created'}")
    if c.get("update_available"):
        console.print("[dim]A newer agent image is available — --recreate switches to it "
                      "(tools installed in the container are lost)[/dim]")

    # 2. The session: the one asked for, a new one, or one chosen from the list.
    running = _tmux_sessions(container)
    sessions = _list_sessions(backend_url, token, base, assessment_name)
    if new_session:
        chosen = None
    elif session_opt:
        chosen = _match_session(session_opt, sessions)
    else:
        chosen = _choose_session(sessions, running, assessment_name)

    # 3. Already running in its tmux session: re-attach.
    if chosen and chosen["tmux"] in running:
        if model or context_window or ask or permission_mode or prompt or preprompt:
            console.print("[yellow]⚠ This session is already running — options ignored. Quit Claude "
                          "in it, then `aida run` again to change them.[/yellow]")
        console.print(f"[dim]Re-attaching to {chosen['title'] or 'session'} "
                      f"({chosen['id'][:8]}, {chosen['model'] or 'default model'})[/dim]")
        _attach(container, chosen["tmux"], chosen["id"], backend_url, token, base, assessment_name)
        return

    # 4. Start it: a gateway token, its files, then Claude in a new tmux session.
    options = {k: v for k, v in (("model", model), ("context", context_window)) if v}
    try:
        if chosen:
            opened = _agent_api("POST", backend_url, token, f"{base}/sessions/{chosen['id']}/terminal",
                                body=options or None)
        else:
            opened = _agent_api("POST", backend_url, token, f"{base}/sessions",
                                body={**options, **({"title": title} if title else {})})
    except AgentApiError as exc:
        _agent_api_failure(exc, assessment_name)
    session_id, tmux_name = opened["session_id"], opened["tmux"]
    if opened.get("previous_model"):
        console.print(f"[yellow]⚠ Model changed: {opened['previous_model']} → {opened['model']} "
                      "(the active provider in Settings › AI does not serve the old one)[/yellow]")

    session_dir = f"{AGENT_HOME}/sessions/{session_id}"
    system_prompt = (fetch_agent_system_prompt(preprompt, assessment_id, backend_url, token)
                     if preprompt else opened["system_prompt"])
    _write_agent_file(container, f"{session_dir}/system-prompt.md", system_prompt)
    # The token goes through a private file, never through a command line.
    _write_agent_file(container, f"{session_dir}/terminal.env", _env_file(opened["env"]))
    # The workers the lead may launch (aida-claude passes them with --agents).
    _write_agent_file(container, f"{session_dir}/agents.json", json.dumps(opened.get("agents") or {}))

    env = {"AIDA_KEEP_SHELL": "1", "AIDA_SESSION_DIR": session_dir, "AIDA_SESSION_ID": session_id}
    if permission_mode:
        env["AIDA_PERMISSION_MODE"] = permission_mode
    elif not ask:
        env["AIDA_SKIP_PERMISSIONS"] = "1"
    env_args = [arg for k, v in env.items() for arg in ("-e", f"{k}={v}")]
    claude_args = ["--resume", session_id] if opened["resume"] else ["--session-id", session_id]
    _docker("exec", "-u", AGENT_USER, "-w", container_path, container,
            "tmux", "new-session", "-d", "-s", tmux_name, "-n", (opened.get("title") or "claude")[:30],
            *env_args, "aida-claude", *claude_args, *prompt)
    console.print(f"[green]✓[/green] Claude started in [cyan]{container}[/cyan] "
                  f"[dim]({'resuming' if opened['resume'] else 'new'} session "
                  f"{opened.get('title') or ''} {session_id[:8]}, {opened['model']}, "
                  f"{_context_label(opened)}, "
                  f"{'permission prompts on' if ask or permission_mode else 'no permission prompts'})[/dim]")
    _attach(container, tmux_name, session_id, backend_url, token, base, assessment_name)


def _context_label(opened: dict) -> str:
    """'1M context', '128K context (detected)'..."""
    tokens = opened.get("context_window")
    if not tokens:
        return "context window unknown"
    size = (f"{tokens // 1_000_000}M" if tokens % 1_000_000 == 0
            else f"{tokens // 1000}K" if tokens % 1000 == 0 else f"{tokens:,}")
    return f"{size} context" + (" (detected)" if opened.get("context_source") in ("family", "default") else "")


def _attach(container: str, tmux_name: str, session_id: str, backend_url: str, token: str,
            base: str, assessment_name: str) -> None:
    """Attach to the session's tmux; once it has ended, revoke its gateway token."""
    attach = ["docker", "exec", "-it", "-u", AGENT_USER, container,
              "tmux", "attach-session", "-t", f"={tmux_name}"]
    if not sys.stdin.isatty():
        console.print(f"Attach with: [cyan]{' '.join(attach)}[/cyan]\n")
        return
    console.print("[dim]Attaching… detach with Ctrl-b d (Claude keeps running)[/dim]\n")
    subprocess.call(attach)
    if _tmux_alive(container, tmux_name):
        console.print(f"\n[dim]Detached: Claude keeps running. `aida run \"{assessment_name}\" "
                      f"--session {session_id[:8]}` re-attaches.[/dim]\n")
        return
    try:
        _agent_api("DELETE", backend_url, token, f"{base}/sessions/{session_id}/terminal", timeout=30.0)
    except AgentApiError as exc:
        console.print(f"[yellow]⚠ Could not close the session: {exc.message}[/yellow]")
    console.print(f"\n[green]✓[/green] Session {session_id[:8]} closed. `aida run \"{assessment_name}\" "
                  f"--session {session_id[:8]}` resumes it.\n")


def _list_sessions(backend_url: str, token: str, base: str, assessment_name: str) -> list:
    try:
        listed = _agent_api("GET", backend_url, token, f"{base}/sessions")
    except AgentApiError as exc:
        _agent_api_failure(exc, assessment_name)
    return [s for s in listed.get("sessions") or [] if isinstance(s.get("id"), str)]


def _match_session(wanted: str, sessions: list) -> dict:
    """The session whose id is, or starts with, ``wanted``."""
    exact = [s for s in sessions if s["id"] == wanted]
    matches = exact or [s for s in sessions if s["id"].startswith(wanted)]
    if len(matches) == 1:
        return matches[0]
    what = "matches several sessions" if matches else "is not a session of this assessment"
    console.print(f"[red]✗ {wanted} {what}.[/red] Its sessions: "
                  f"{', '.join(s['id'][:8] for s in sessions) or 'none'}\n")
    sys.exit(1)


def _choose_session(sessions: list, running: set, assessment_name: str) -> Optional[dict]:
    """Ask which session to open; None for a new one. Without a terminal: the
    latest running session, else a new one."""
    live = [s for s in sessions if s["tmux"] in running]
    if not sessions:
        return None
    if not sys.stdin.isatty():
        return live[0] if live else None
    table = Table(box=box.SIMPLE, title=f"Sessions of {assessment_name}", title_justify="left")
    for col in ("#", "Session", "Model", "Status", "Last active"):
        table.add_column(col)
    shown = sessions[:15]
    for i, s in enumerate(shown, 1):
        when = (s.get("updated_at") or s.get("started_at") or "")[:16].replace("T", " ")
        status = "[green]running[/green]" if s["tmux"] in running else "[dim]stopped[/dim]"
        table.add_row(str(i), f"{s['title'] or ''} [dim]{s['id'][:8]}[/dim]", s.get("model") or "",
                      status, when)
    table.add_row("n", "New session", "", "", "")
    console.print(table)
    default = str(shown.index(live[0]) + 1) if live else "n"
    choices = [str(i) for i in range(1, len(shown) + 1)] + ["n"]
    answer = click.prompt("Open", type=click.Choice(choices), default=default, show_choices=False)
    return None if answer == "n" else shown[int(answer) - 1]


@agent_cli.command("shell")
@click.argument("assessment")
def agent_shell(assessment):
    """Open a shell in ASSESSMENT's agent container."""
    container = _find_agent_container(assessment)
    if _container_state(container) != "running":
        _docker("start", container)
    os.execvp("docker", ["docker", "exec", "-it", "-u", AGENT_USER, container, "bash", "-l"])


def _orphan_container_request(container: str, remove: bool) -> dict:
    """Stop or remove an agent container whose assessment no longer exists.

    With the names aida-runner gives them: <prefix><id>, <prefix>net-<id>
    (the backend is attached to it) and <prefix>claude-<id>.
    """
    if not remove:
        _docker("stop", container)
        return {}
    assessment_id = container[len(AGENT_CONTAINER_PREFIX):]
    network = f"{AGENT_CONTAINER_PREFIX}net-{assessment_id}"
    volume = f"{AGENT_CONTAINER_PREFIX}claude-{assessment_id}"
    _docker("rm", "-f", container)
    errors = []
    if _docker_ok("network", "inspect", network):
        _docker("network", "disconnect", "-f", network, BACKEND_CONTAINER, check=False)
        result = _docker("network", "rm", network, check=False)
        if result.returncode != 0:
            errors.append(f"{network}: {result.stderr.strip()}")
    if _docker_ok("volume", "inspect", volume):
        result = _docker("volume", "rm", volume, check=False)
        if result.returncode != 0:
            errors.append(f"{volume}: {result.stderr.strip()}")
    return {"errors": errors}


def _container_request(assessment: str, remove: bool) -> None:
    """DELETE .../agent/container: the backend revokes the assessment's gateway
    tokens first, then aida-runner stops (or removes) the container. If the
    assessment was deleted, Docker stops (or removes) it here."""
    container = _find_agent_container(assessment)
    assessment_id = container[len(AGENT_CONTAINER_PREFIX):]
    backend_url = os.getenv("BACKEND_API_URL", DEFAULT_BACKEND)
    token = authenticate(backend_url)
    try:
        result = _agent_api("DELETE", backend_url, token, f"/assessments/{assessment_id}/agent/container",
                            params={"remove": "true"} if remove else None, timeout=120.0)
    except AgentApiError as exc:
        if exc.status == 404 and exc.code == "not_found":
            # Its assessment was deleted: nothing left to revoke, Docker does it.
            result = _orphan_container_request(container, remove)
        else:
            _agent_api_failure(exc, assessment)
    for error in result.get("errors") or []:
        console.print(f"[yellow]⚠ {error}[/yellow]")
    console.print(f"[green]✓[/green] {'Removed' if remove else 'Stopped'} [cyan]{container}[/cyan]\n")


@agent_cli.command("stop")
@click.argument("assessment")
def agent_stop(assessment):
    """Stop ASSESSMENT's agent container (files and installed tools are kept)."""
    _container_request(assessment, remove=False)


@agent_cli.command("rm")
@click.argument("assessment")
@click.option("-f", "--force", is_flag=True, help="Don't ask for confirmation")
def agent_rm(assessment, force):
    """Remove ASSESSMENT's agent container, network and Claude settings (the workspace is kept)."""
    container = _find_agent_container(assessment)
    if not force and not click.confirm(
        f"Remove {container}? Workspace files stay on disk; tools installed in the container, "
        "and its Claude settings and conversations, are lost"
    ):
        return
    _container_request(assessment, remove=True)


@agent_cli.command("ps")
def agent_ps():
    """List agent containers."""
    table = Table(box=box.SIMPLE)
    for col in ("Container", "Assessment", "Status"):
        table.add_column(col)
    for row in _agent_containers('{{.Label "aida.assessment.name"}}\t{{.Status}}'):
        table.add_row(*(row + ["", "", ""])[:3])
    console.print(table)


if __name__ == "__main__":
    agent_cli(prog_name="aida")
