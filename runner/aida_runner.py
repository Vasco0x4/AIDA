#!/usr/bin/env python3
"""
aida-runner: the only AIDA service with access to Docker.

It also serves the backend's allowlisted Docker API for the legacy features
(aida_docker_proxy.py, on a second socket: exec, inspect, list and start of
the pentest containers, nothing else), when AIDA_DOCKER_PROXY_LISTEN is set.

The backend asks it for agent containers (one per assessment) through a
small HTTP API with a shared secret. In docker-compose.yml the runner has no
network at all: it listens on a Unix socket in a volume that only the
backend also mounts (Docker networks are not a reliable boundary: OrbStack,
for one, lets containers reach other networks' containers by IP). Every
container comes from one frozen template, the phase 0 settings
of `aida run` (aida.py: ensure_agent_container, ensure_agent_network,
ensure_agent_claude_volume, _agent_limits). The backend only sends an
assessment id and name, the workspace path and the assessment's MCP key, so
even a compromised backend can only ever get a conforming agent container:
it can't choose the image, a mount, a capability or an environment variable.

API (JSON bodies, header `Authorization: Bearer $AIDA_RUNNER_SECRET`):

    POST /v1/ensure          create the container, or start it
                             {"assessment_id", "assessment_name", "workspace",
                              "agent_key"?, "recreate"?}
    POST /v1/stop            {"assessment_id"}
    POST /v1/remove          {"assessment_id"}: container, network, Claude volume
    POST /v1/status          {"assessment_id"}
    GET  /v1/list
    POST /v1/kill_terminal   {"assessment_id"}: tmux kill-session -t aida
    GET  /healthz            no secret needed

Errors are {"error": {"code", "message", "details"?}}.

The workspace is not bind-mounted from a host path: the host workspaces root
is a volume, and each agent mounts its assessment's folder as a subpath of
it. The Docker daemon then resolves that folder safely, refusing a symlink
that leads out of the root (a plain bind mount would follow it, and the
backend can write in the workspaces root through aida-pentest). This needs
Docker Engine 26 or newer (API 1.45).

Standard library only.
"""
import hmac
import http.client
import http.server
import json
import logging
import os
import re
import secrets
import signal
import socket
import socketserver
import stat
import sys
import threading
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("aida-runner")

# --- frozen template ------------------------------------------------------------

# Volume subpaths need API 1.45 (Engine 26). Pinned so the daemon's defaults
# can't change under the template.
DOCKER_API_VERSION = "1.45"
# Endpoint gateway priorities need API 1.48 (Engine 28): used when available.
GW_PRIORITY_API = (1, 48)
# Version of the container isolation, also set as the aida.sandbox label by
# agent/Dockerfile and checked by aida.py (AGENT_SANDBOX_VERSION).
SANDBOX_VERSION = "2"
AGENT_USER = "aida"
TMUX_SESSION = "aida"
CLAUDE_DIR = f"/home/{AGENT_USER}/.claude"
WORKSPACE_BASE = "/workspace"
WORKSPACE_SUBDIRS = ("recon", "exploits", "loot", "notes", "scripts", "context")
# The backend's hostname on each assessment network (underscores are not
# valid in hostnames, so it gets an alias rather than its container name).
BACKEND_ALIAS = "aida-backend"
BACKEND_URL = f"http://{BACKEND_ALIAS}:8000"
# Environment of an agent container (contract, section 2): nothing else, and
# no LLM secret (the gateway token is sent per session by the backend).
AGENT_ENV_KEYS = (
    "AIDA_ASSESSMENT_ID",
    "AIDA_BACKEND_URL",
    "AIDA_AGENT_KEY",
    "AIDA_WORKSPACE",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
)
STOP_TIMEOUT_SECONDS = 10

# --- request limits ---------------------------------------------------------------

MAX_BODY_BYTES = 16 * 1024
MAX_ASSESSMENT_ID = 2**31 - 1        # Postgres integer
MAX_NAME_LENGTH = 200
MAX_WORKSPACE_NAME_BYTES = 255       # one path component
# MCP keys minted by the backend: "aida_sk_" + secrets.token_urlsafe(32).
AGENT_KEY_RE = re.compile(r"aida_sk_[A-Za-z0-9_-]{43}")
AGENT_KEY_PREFIX_LEN = 12            # what the backend stores (auth.API_KEY_PREFIX_LEN)
# The backend names workspaces after the assessment, keeping letters, digits,
# "_" and "-" (container_service.create_workspace). \w is str.isalnum() + "_".
WORKSPACE_NAME_RE = re.compile(r"[\w-]+")
DOCKER_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")


# --- errors -------------------------------------------------------------------------

class RequestError(Exception):
    """An error reported to the caller as is."""

    def __init__(self, status: int, code: str, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details

    def payload(self) -> dict:
        error = {"code": self.code, "message": self.message}
        if self.details:
            error["details"] = self.details
        return {"error": error}


def _invalid(message: str) -> RequestError:
    return RequestError(400, "invalid_request", message)


class DockerError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class ConfigError(Exception):
    pass


# --- configuration --------------------------------------------------------------------

_RAM_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([kmgtp]?)(?:i?b)?", re.IGNORECASE)


def ram_in_bytes(text: str) -> int:
    """`docker run --memory` syntax: 512m, 4g, 1.5g... (binary multiples)."""
    match = _RAM_RE.fullmatch(text.strip())
    if not match:
        raise ValueError(f"not a memory size: {text!r}")
    power = "kmgtp".find(match.group(2).lower()) + 1 if match.group(2) else 0
    return int(float(match.group(1)) * 1024**power)


DEFAULT_LISTEN = "unix:/run/aida-runner/runner.sock"


def parse_listen(value: str) -> Tuple[Optional[str], str, int]:
    """`unix:/path` or `host:port` → (socket path or None, host, port)."""
    if value.startswith("unix:"):
        path = "/" + value[len("unix:"):].lstrip("/")
        if path == "/" or os.path.normpath(path) != path:
            raise ValueError(f"not a socket path: {value!r}")
        return path, "", 0
    host, _, port = value.rpartition(":")
    if not host or not re.fullmatch(r"[0-9]{1,5}", port) or not 0 < int(port) < 65536:
        raise ValueError(f"must be unix:/path or host:port (got {value!r})")
    return None, host, int(port)


@dataclass(frozen=True)
class Config:
    secret: str
    listen_unix: Optional[str]
    listen_host: str
    listen_port: int
    docker_socket: str
    image: str
    workspaces_root: str
    backend_container: str
    prefix: str
    memory_bytes: Optional[int]
    cpus: Optional[float]
    pids_limit: Optional[int]
    pull: bool
    reconcile_seconds: float

    @classmethod
    def from_env(cls, env=None) -> "Config":
        env = os.environ if env is None else env
        errors = []

        secret = env.get("AIDA_RUNNER_SECRET", "")
        if len(secret) < 32 or any(c.isspace() for c in secret):
            errors.append("AIDA_RUNNER_SECRET must be set, 32 characters or more without "
                          "spaces (start.sh generates it in backend/.env)")

        root = env.get("AIDA_RUNNER_WORKSPACES_ROOT", "")
        if (not root.startswith("/") or root.startswith("//") or root == "/"
                or os.path.normpath(root) != root
                or any(c in root for c in ",\n\r\0")):
            errors.append("AIDA_RUNNER_WORKSPACES_ROOT must be the absolute, normalized host "
                          f"path of the workspaces folder (got {root!r})")

        prefix = env.get("AGENT_CONTAINER_PREFIX", "aida-agent-")
        if not DOCKER_NAME_RE.fullmatch(prefix) or len(prefix) > 40:
            errors.append(f"AGENT_CONTAINER_PREFIX is not a valid container name prefix: {prefix!r}")

        backend = env.get("AIDA_BACKEND_CONTAINER", "aida_backend")
        if not DOCKER_NAME_RE.fullmatch(backend):
            errors.append(f"AIDA_BACKEND_CONTAINER is not a valid container name: {backend!r}")

        image = env.get("AIDA_AGENT_IMAGE") or \
            f"vasco0x4/aida-agent:{env.get('AIDA_VERSION') or 'latest'}"
        if any(c.isspace() for c in image) or len(image) > 255:
            errors.append(f"AIDA_AGENT_IMAGE is not an image reference: {image!r}")

        # Resource limits: an empty value removes one (as with `aida run`).
        memory = cpus = pids = None
        try:
            raw = env.get("AIDA_AGENT_MEMORY", "4g").strip()
            memory = ram_in_bytes(raw) if raw else None
        except ValueError as exc:
            errors.append(f"AIDA_AGENT_MEMORY: {exc}")
        try:
            raw = env.get("AIDA_AGENT_CPUS", "2").strip()
            cpus = float(raw) if raw else None
            if cpus is not None and not cpus > 0:
                raise ValueError("must be positive")
        except ValueError as exc:
            errors.append(f"AIDA_AGENT_CPUS: {exc}")
        try:
            raw = env.get("AIDA_AGENT_PIDS_LIMIT", "2048").strip()
            pids = int(raw) if raw else None
            if pids is not None and pids <= 0:
                raise ValueError("must be positive")
        except ValueError as exc:
            errors.append(f"AIDA_AGENT_PIDS_LIMIT: {exc}")

        pull = env.get("AIDA_RUNNER_PULL", "missing")
        if pull not in ("missing", "never"):
            errors.append("AIDA_RUNNER_PULL must be 'missing' or 'never'")

        try:
            listen_unix, host, port = parse_listen(env.get("AIDA_RUNNER_LISTEN", DEFAULT_LISTEN))
        except ValueError as exc:
            errors.append(f"AIDA_RUNNER_LISTEN {exc}")
            listen_unix, host, port = None, "", 0

        try:
            reconcile = float(env.get("AIDA_RUNNER_RECONCILE_SECONDS", "20"))
        except ValueError:
            errors.append("AIDA_RUNNER_RECONCILE_SECONDS must be a number")
            reconcile = 0.0

        if errors:
            raise ConfigError("\n".join(errors))
        return cls(
            secret=secret, listen_unix=listen_unix, listen_host=host, listen_port=port,
            docker_socket=env.get("DOCKER_SOCKET", "/var/run/docker.sock"),
            image=image, workspaces_root=root, backend_container=backend, prefix=prefix,
            memory_bytes=memory, cpus=cpus, pids_limit=pids, pull=pull == "missing",
            reconcile_seconds=reconcile,
        )


# --- request validation -----------------------------------------------------------

def parse_assessment_id(value: Any) -> int:
    # type() rather than isinstance(): JSON true is a bool, which is an int.
    if type(value) is not int or not 1 <= value <= MAX_ASSESSMENT_ID:
        raise _invalid("assessment_id must be a positive integer")
    return value


def parse_assessment_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_NAME_LENGTH:
        raise _invalid(f"assessment_name must be 1 to {MAX_NAME_LENGTH} characters")
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in value):
        raise _invalid("assessment_name contains control characters")
    return value


def parse_workspace(value: Any) -> Tuple[str, str]:
    """`/workspace/<name>` → (path, name). One folder under the workspaces root."""
    if not isinstance(value, str) or not value.startswith(WORKSPACE_BASE + "/"):
        raise _invalid(f"workspace must be {WORKSPACE_BASE}/<name>")
    name = value[len(WORKSPACE_BASE) + 1:]
    # Letters, digits, "_" and "-" only: no "/", "." or "..", no spaces or NUL.
    if not WORKSPACE_NAME_RE.fullmatch(name) or len(name.encode()) > MAX_WORKSPACE_NAME_BYTES:
        raise _invalid("workspace must be one folder name (letters, digits, '_' and '-') "
                       f"under {WORKSPACE_BASE}")
    return value, name


def parse_agent_key(value: Any) -> str:
    if not isinstance(value, str) or not AGENT_KEY_RE.fullmatch(value):
        raise _invalid("agent_key is not an AIDA agent key")
    return value


# Fields each operation accepts. Anything else (an image, mounts, capabilities,
# environment variables...) is refused, not ignored.
OPERATIONS = {
    # op: (method, {field: required})
    "ensure": ("POST", {"assessment_id": True, "assessment_name": True, "workspace": True,
                        "agent_key": False, "recreate": False}),
    "stop": ("POST", {"assessment_id": True}),
    "remove": ("POST", {"assessment_id": True}),
    "status": ("POST", {"assessment_id": True}),
    "kill_terminal": ("POST", {"assessment_id": True}),
    "list": ("GET", {}),
}


def validate_request(op: str, body: Any) -> dict:
    if not isinstance(body, dict):
        raise _invalid("the body must be a JSON object")
    fields = OPERATIONS[op][1]
    unknown = sorted(k for k in body if k not in fields)
    if unknown:
        shown = [k[:64] for k in unknown[:10]]
        raise RequestError(400, "unknown_field",
                           f"{op} does not accept: {', '.join(shown)}", {"fields": shown})
    missing = [k for k, required in fields.items() if required and k not in body]
    if missing:
        raise _invalid(f"missing: {', '.join(missing)}")

    request: Dict[str, Any] = {}
    if "assessment_id" in fields:
        request["assessment_id"] = parse_assessment_id(body["assessment_id"])
    if op == "ensure":
        request["assessment_name"] = parse_assessment_name(body["assessment_name"])
        request["workspace"], request["workspace_name"] = parse_workspace(body["workspace"])
        key = body.get("agent_key")
        request["agent_key"] = None if key is None else parse_agent_key(key)
        recreate = body.get("recreate", False)
        if type(recreate) is not bool:
            raise _invalid("recreate must be true or false")
        request["recreate"] = recreate
    return request


def parse_json(raw: bytes) -> Any:
    def no_duplicates(pairs):
        keys = [k for k, _ in pairs]
        if len(keys) != len(set(keys)):
            raise RequestError(400, "invalid_json", "duplicate keys")
        return dict(pairs)

    def no_constants(name):
        raise RequestError(400, "invalid_json", f"{name} is not allowed")

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicates,
                          parse_constant=no_constants)
    except (UnicodeDecodeError, ValueError) as exc:
        raise RequestError(400, "invalid_json", f"the body is not valid JSON: {exc}") from None


# --- the template, as Docker API payloads ------------------------------------------

@dataclass(frozen=True)
class Names:
    container: str
    network: str
    claude_volume: str
    workspaces_volume: str


def names_for(prefix: str, assessment_id: int) -> Names:
    # Same names as aida.py (AGENT_CONTAINER_PREFIX and friends).
    return Names(
        container=f"{prefix}{assessment_id}",
        network=f"{prefix}net-{assessment_id}",
        claude_volume=f"{prefix}claude-{assessment_id}",
        workspaces_volume=f"{prefix}workspaces",
    )


def workspace_volume_options(cfg: Config) -> Dict[str, str]:
    return {"type": "none", "o": "bind", "device": cfg.workspaces_root}


def agent_env(assessment_id: int, workspace: str, agent_key: str) -> List[str]:
    env = {
        "AIDA_ASSESSMENT_ID": str(assessment_id),
        "AIDA_BACKEND_URL": BACKEND_URL,
        "AIDA_AGENT_KEY": agent_key,
        "AIDA_WORKSPACE": workspace,
        "ANTHROPIC_BASE_URL": f"{BACKEND_URL}/llm",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    return [f"{k}={env[k]}" for k in AGENT_ENV_KEYS]


def agent_labels(assessment_id: int, assessment_name: str) -> Dict[str, str]:
    return {
        "aida.role": "agent",
        "aida.assessment.id": str(assessment_id),
        "aida.assessment.name": assessment_name,
        "aida.sandbox": SANDBOX_VERSION,
        # Created by the runner (`aida run` makes containers of the same name
        # without the agent's environment).
        "aida.runner": "1",
    }


def workspace_mount(names: Names, workspace: str, workspace_name: str) -> dict:
    # The assessment's folder only, as a subpath of the workspaces root: the
    # daemon refuses a subpath that resolves outside the root (symlinks).
    return {"Type": "volume", "Source": names.workspaces_volume, "Target": workspace,
            "VolumeOptions": {"Subpath": workspace_name, "NoCopy": True}}


def agent_mounts(names: Names, workspace: str, workspace_name: str) -> List[dict]:
    return [
        # Same path as in aida-pentest, so the assessment's workspace_path
        # is valid in both.
        workspace_mount(names, workspace, workspace_name),
        # Claude Code's config (login, settings, conversations): one volume
        # per assessment, so an agent can't read another's credentials or
        # plant hooks that would run in another assessment's container.
        {"Type": "volume", "Source": names.claude_volume, "Target": CLAUDE_DIR},
    ]


def agent_limits(cfg: Config, ncpu: Optional[int]) -> dict:
    """Resource limits, so a runaway scan or a fork bomb can't take the host down."""
    limits = {}
    if cfg.memory_bytes:
        limits["Memory"] = cfg.memory_bytes
    if cfg.cpus:
        # Docker refuses more CPUs than the machine (or Docker's VM) has.
        cpus = min(cfg.cpus, ncpu) if ncpu else cfg.cpus
        limits["NanoCpus"] = int(cpus * 1e9)
    if cfg.pids_limit:
        limits["PidsLimit"] = cfg.pids_limit
    return limits


def agent_spec(cfg: Config, names: Names, assessment_id: int, assessment_name: str,
               workspace: str, workspace_name: str, agent_key: str,
               ncpu: Optional[int]) -> dict:
    """`POST /containers/create` body of an agent container: aida.py's phase 0 settings."""
    return {
        "Image": cfg.image,
        "Hostname": f"aida-{assessment_id}",
        "WorkingDir": workspace,
        "Env": agent_env(assessment_id, workspace, agent_key),
        "Labels": agent_labels(assessment_id, assessment_name),
        # User, Entrypoint and Cmd come from the image.
        "HostConfig": {
            "NetworkMode": names.network,
            "Init": True,
            # Raw sockets only (nmap SYN/OS scans, ping). The image has no
            # sudo or setuid binary, so this is all any process in the
            # container can ever hold, root included. No no-new-privileges:
            # it would also disable nmap's file capability (agent/Dockerfile).
            "CapDrop": ["ALL"],
            "CapAdd": ["NET_RAW"],
            "Privileged": False,
            "Mounts": agent_mounts(names, workspace, workspace_name),
            **agent_limits(cfg, ncpu),
        },
        "NetworkingConfig": {"EndpointsConfig": {names.network: {}}},
    }


def helper_spec(cfg: Config, assessment_id: int, image_id: str, entrypoint: List[str],
                cmd: List[str], mounts: List[dict], cap_add: List[str]) -> dict:
    """A one-off root container for what root in the agent can't do (no capabilities)."""
    return {
        "Image": image_id,
        "User": "root",
        "Entrypoint": entrypoint,
        "Cmd": cmd,
        "Labels": {"aida.role": "agent-helper", "aida.runner.helper": cfg.prefix,
                   "aida.assessment.id": str(assessment_id)},
        "HostConfig": {
            "NetworkMode": "none",
            "CapDrop": ["ALL"],
            "CapAdd": cap_add,
            "Privileged": False,
            "Mounts": mounts,
        },
    }


# --- conformity of an existing container -----------------------------------------------

def _env_dict(entries) -> Dict[str, str]:
    out = {}
    for entry in entries or []:
        key, sep, value = entry.partition("=")
        if sep:
            out[key] = value
    return out


def _caps(values) -> List[str]:
    return sorted(v.upper().removeprefix("CAP_") for v in values or [])


def _mount_key(mount: dict) -> tuple:
    options = mount.get("VolumeOptions") or {}
    return (mount.get("Type"), mount.get("Source"), mount.get("Target"),
            bool(mount.get("ReadOnly")), options.get("Subpath") or "")


def conformity_problems(cfg: Config, assessment_id: int, container: dict,
                        image: Optional[dict]) -> List[str]:
    """Why ``container`` isn't an agent container the runner would create ([] if it is).

    The runner never starts a container it wouldn't have created itself.
    """
    names = names_for(cfg.prefix, assessment_id)
    config = container.get("Config") or {}
    host = container.get("HostConfig") or {}
    labels = config.get("Labels") or {}
    problems = []

    if labels.get("aida.runner") != "1":
        problems.append("it was not created by aida-runner (made by `aida run`?)")
    if labels.get("aida.role") != "agent" or labels.get("aida.assessment.id") != str(assessment_id):
        problems.append("its labels are not this assessment's")
    if labels.get("aida.sandbox") != SANDBOX_VERSION:
        problems.append(f"it was made for sandbox version {labels.get('aida.sandbox') or 'none'}, "
                        f"not {SANDBOX_VERSION}")
    if image is None:
        problems.append("its image is gone")
    elif ((image.get("Config") or {}).get("Labels") or {}).get("aida.sandbox") != SANDBOX_VERSION:
        problems.append("its image was not made for this sandbox version")

    if host.get("Privileged"):
        problems.append("it is privileged")
    if _caps(host.get("CapDrop")) != ["ALL"] or _caps(host.get("CapAdd")) != ["NET_RAW"]:
        problems.append("its capabilities differ")
    if host.get("SecurityOpt"):
        problems.append("its security options differ")
    if any(host.get(k) for k in ("Binds", "VolumesFrom", "Devices", "DeviceRequests",
                                 "DeviceCgroupRules")):
        problems.append("it has extra mounts or devices")
    if host.get("NetworkMode") != names.network:
        problems.append("it is not on its assessment's network")
    for mode in ("PidMode", "IpcMode", "UTSMode", "UsernsMode"):
        value = host.get(mode) or ""
        if value == "host" or value.startswith("container:"):
            problems.append(f"it shares a namespace ({mode})")
    if host.get("PortBindings") or host.get("PublishAllPorts"):
        problems.append("it publishes ports")
    if host.get("Init") is not True:
        problems.append("it has no init process")
    if (config.get("User") or "") not in ("", AGENT_USER):
        problems.append("it runs as another user")
    if image is not None:
        image_config = image.get("Config") or {}
        if (config.get("Entrypoint") != image_config.get("Entrypoint")
                or config.get("Cmd") != image_config.get("Cmd")):
            problems.append("its command was changed")

    # Environment: exactly the template's variables on top of the image's.
    env = _env_dict(config.get("Env"))
    image_env = _env_dict(((image or {}).get("Config") or {}).get("Env"))
    added = {k: v for k, v in env.items() if image_env.get(k) != v}
    workspace = env.get("AIDA_WORKSPACE", "")
    try:
        workspace, workspace_name = parse_workspace(workspace)
    except RequestError:
        workspace_name = None
    expected_env = None
    if workspace_name and AGENT_KEY_RE.fullmatch(env.get("AIDA_AGENT_KEY", "")):
        expected_env = _env_dict(agent_env(assessment_id, workspace, env["AIDA_AGENT_KEY"]))
    if (expected_env is None or set(added) - set(expected_env)
            or any(env.get(k) != v for k, v in expected_env.items())):
        problems.append("its environment differs")

    if workspace_name:
        expected_mounts = sorted(_mount_key(m) for m in agent_mounts(names, workspace, workspace_name))
        if (sorted(_mount_key(m) for m in host.get("Mounts") or []) != expected_mounts
                or len(container.get("Mounts") or []) != len(expected_mounts)):
            problems.append("its mounts differ")
        if config.get("WorkingDir") != workspace:
            problems.append("its working directory differs")
    return problems


def _iso(docker_time: Optional[str]) -> Optional[str]:
    """Docker's RFC 3339 nanosecond timestamps → ISO 8601 (microseconds)."""
    if not docker_time:
        return None
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)",
                         docker_time)
    if not match:
        return docker_time
    fraction = (match.group(2) or "0")[:6].ljust(6, "0")
    zone = "+00:00" if match.group(3) == "Z" else match.group(3)
    return datetime.fromisoformat(f"{match.group(1)}.{fraction}{zone}").isoformat()


# --- Docker Engine API over the Unix socket ---------------------------------------------

class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float):
        super().__init__("docker", timeout=timeout)
        self._socket_path = socket_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._socket_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


def _docker_message(raw: bytes) -> str:
    try:
        return str(json.loads(raw).get("message") or raw[:300].decode("utf-8", "replace"))
    except (ValueError, AttributeError):
        return raw[:300].decode("utf-8", "replace").strip()


def _demux(raw: bytes) -> str:
    """Output of a non-TTY attach/logs stream (8-byte frame headers)."""
    chunks, i = [], 0
    while i + 8 <= len(raw) and raw[i] in (0, 1, 2) and raw[i + 1:i + 4] == b"\0\0\0":
        size = int.from_bytes(raw[i + 4:i + 8], "big")
        chunks.append(raw[i + 8:i + 8 + size])
        i += 8 + size
    if not chunks:
        return raw.decode("utf-8", "replace")
    return b"".join(chunks).decode("utf-8", "replace")


def _q(value: str, safe: str = "") -> str:
    return urllib.parse.quote(value, safe=safe)


def _split_image_ref(ref: str) -> Tuple[str, str]:
    """name, tag-or-digest (a pull without a tag would fetch every tag)."""
    name, at, digest = ref.partition("@")
    if at:
        return name, digest
    slash = ref.rfind("/")
    colon = ref.rfind(":")
    if colon > slash:
        return ref[:colon], ref[colon + 1:]
    return ref, "latest"


class Docker:
    """The few Engine API calls the runner needs."""

    def __init__(self, socket_path: str, api_version: str = DOCKER_API_VERSION):
        self.socket_path = socket_path
        self.base = f"/v{api_version}"
        self._server_api: Optional[Tuple[int, int]] = None

    def _request(self, method: str, path: str, query: Optional[dict] = None,
                 body: Any = None, timeout: float = 60.0, versioned: bool = True):
        url = (self.base if versioned else "") + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        payload = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        conn = _UnixHTTPConnection(self.socket_path, timeout)
        try:
            conn.request(method, url, body=payload, headers=headers)
            response = conn.getresponse()
            raw = response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise DockerError(0, f"Docker is unreachable ({exc.__class__.__name__}: {exc})") from None
        finally:
            conn.close()
        return response.status, response.getheader("Content-Type") or "", raw

    def call(self, method: str, path: str, query: Optional[dict] = None, body: Any = None,
             timeout: float = 60.0, allow: tuple = (), versioned: bool = True):
        status, ctype, raw = self._request(method, path, query, body, timeout, versioned)
        if status in allow:
            return status, None
        if status >= 400:
            raise DockerError(status, _docker_message(raw))
        if raw and "json" in ctype:
            return status, json.loads(raw)
        return status, raw

    def _get_or_none(self, path: str) -> Optional[dict]:
        status, data = self.call("GET", path, allow=(404,))
        return None if status == 404 else data

    # system
    def version(self) -> dict:
        return self.call("GET", "/version", versioned=False)[1]

    def info(self) -> dict:
        return self.call("GET", "/info")[1]

    def server_api(self) -> Tuple[int, int]:
        """The daemon's API version, e.g. (1, 56)."""
        if self._server_api is None:
            try:
                major, minor = str(self.version().get("ApiVersion", "0.0")).split(".")[:2]
                self._server_api = (int(major), int(minor))
            except (DockerError, ValueError):
                return (0, 0)
        return self._server_api

    def ping(self) -> bool:
        try:
            self.call("GET", "/_ping", timeout=5, versioned=False)
            return True
        except DockerError:
            return False

    # images
    def inspect_image(self, ref: str) -> Optional[dict]:
        return self._get_or_none(f"/images/{_q(ref, '/:@')}/json")

    def pull(self, ref: str, timeout: float = 1800.0) -> None:
        name, tag = _split_image_ref(ref)
        status, _, raw = self._request("POST", "/images/create",
                                       {"fromImage": name, "tag": tag}, timeout=timeout)
        if status >= 400:
            raise DockerError(status, _docker_message(raw))
        for line in raw.splitlines():
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("error"):
                raise DockerError(502, str(message["error"]))

    # containers
    def inspect_container(self, name: str) -> Optional[dict]:
        return self._get_or_none(f"/containers/{_q(name)}/json")

    def list_containers(self, filters: dict) -> List[dict]:
        return self.call("GET", "/containers/json",
                         {"all": "1", "filters": json.dumps(filters)})[1] or []

    def create_container(self, name: str, spec: dict) -> str:
        return self.call("POST", "/containers/create", {"name": name}, body=spec)[1]["Id"]

    def start(self, container_id: str) -> None:
        self.call("POST", f"/containers/{_q(container_id)}/start", allow=(304,))

    def stop(self, container_id: str, timeout: int = STOP_TIMEOUT_SECONDS) -> None:
        self.call("POST", f"/containers/{_q(container_id)}/stop", {"t": str(timeout)},
                  timeout=timeout + 30, allow=(304,))

    def remove_container(self, container_id: str) -> None:
        self.call("DELETE", f"/containers/{_q(container_id)}", {"force": "1"}, allow=(404,))

    def wait(self, container_id: str, timeout: float) -> int:
        data = self.call("POST", f"/containers/{_q(container_id)}/wait", timeout=timeout)[1]
        return int((data or {}).get("StatusCode", -1))

    def logs(self, container_id: str) -> str:
        status, data = self.call("GET", f"/containers/{_q(container_id)}/logs",
                                 {"stdout": "1", "stderr": "1", "tail": "20"}, allow=(404,))
        return _demux(data) if isinstance(data, bytes) else ""

    def exec(self, container_id: str, cmd: List[str], user: str,
             timeout: float = 60.0) -> Tuple[int, str]:
        created = self.call("POST", f"/containers/{_q(container_id)}/exec", body={
            "Cmd": cmd, "User": user, "AttachStdout": True, "AttachStderr": True, "Tty": False,
        })[1]
        exec_id = created["Id"]
        # The daemon streams the output, then closes the connection.
        status, _, raw = self._request("POST", f"/exec/{_q(exec_id)}/start",
                                       body={"Detach": False, "Tty": False}, timeout=timeout)
        if status >= 400:
            raise DockerError(status, _docker_message(raw))
        deadline = time.monotonic() + 10
        while True:
            info = self.call("GET", f"/exec/{_q(exec_id)}/json")[1]
            if not info.get("Running") or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        code = info.get("ExitCode")
        return (code if isinstance(code, int) else -1), _demux(raw)

    # networks
    def inspect_network(self, name: str) -> Optional[dict]:
        return self._get_or_none(f"/networks/{_q(name)}")

    def list_networks(self, filters: dict) -> List[dict]:
        return self.call("GET", "/networks", {"filters": json.dumps(filters)})[1] or []

    def create_network(self, name: str, labels: Dict[str, str]) -> None:
        self.call("POST", "/networks/create",
                  body={"Name": name, "Driver": "bridge", "Labels": labels})

    def connect_network(self, network: str, container: str, aliases: List[str],
                        gw_priority: Optional[int] = None) -> None:
        endpoint: Dict[str, Any] = {"Aliases": aliases}
        path = f"/networks/{_q(network)}/connect"
        if gw_priority is not None and self.server_api() >= GW_PRIORITY_API:
            endpoint["GwPriority"] = gw_priority
            path = "/v%d.%d%s" % (*GW_PRIORITY_API, path)
            self.call("POST", path, body={"Container": container, "EndpointConfig": endpoint},
                      versioned=False)
            return
        self.call("POST", path, body={"Container": container, "EndpointConfig": endpoint})

    def disconnect_network(self, network: str, container: str) -> None:
        self.call("POST", f"/networks/{_q(network)}/disconnect",
                  body={"Container": container, "Force": True}, allow=(404,))

    def remove_network(self, network: str) -> None:
        self.call("DELETE", f"/networks/{_q(network)}", allow=(404,))

    # volumes
    def inspect_volume(self, name: str) -> Optional[dict]:
        return self._get_or_none(f"/volumes/{_q(name)}")

    def create_volume(self, name: str, labels: Dict[str, str],
                      driver_opts: Optional[Dict[str, str]] = None) -> None:
        body = {"Name": name, "Driver": "local", "Labels": labels}
        if driver_opts:
            body["DriverOpts"] = driver_opts
        self.call("POST", "/volumes/create", body=body)

    def remove_volume(self, name: str) -> None:
        self.call("DELETE", f"/volumes/{_q(name)}", allow=(404,))


# --- the runner -----------------------------------------------------------------------

def _labels(obj: Optional[dict]) -> Dict[str, str]:
    if not obj:
        return {}
    return (obj.get("Config") or {}).get("Labels") or obj.get("Labels") or {}


class Runner:
    def __init__(self, cfg: Config, docker: Docker):
        self.cfg = cfg
        self.docker = docker
        self._locks: Dict[int, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._shared_lock = threading.Lock()
        self._pull_lock = threading.Lock()
        self._ncpu: Optional[int] = None

    def _lock(self, assessment_id: int) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(assessment_id, threading.Lock())

    def names(self, assessment_id: int) -> Names:
        return names_for(self.cfg.prefix, assessment_id)

    def dispatch(self, op: str, body: Any) -> dict:
        if op == "list":
            return self.list()
        request = validate_request(op, body)
        if op == "ensure":
            return self.ensure(request)
        return getattr(self, op)(request["assessment_id"])

    # --- status ---------------------------------------------------------------

    def status(self, assessment_id: int, _images: Optional[dict] = None) -> dict:
        names = self.names(assessment_id)
        result = {
            "assessment_id": assessment_id, "name": names.container, "state": "absent",
            "image": None, "sandbox": None, "created_at": None, "managed": False,
            "agent_key_prefix": None, "workspace": None, "problems": [], "image_current": None,
            "memory_bytes": None, "cap_add": None,
        }
        container = self.docker.inspect_container(names.container)
        if container is None:
            return result
        images = {} if _images is None else _images

        def image(ref):
            if ref not in images:
                images[ref] = self.docker.inspect_image(ref)
            return images[ref]

        own_image = image(container.get("Image") or "")
        current = image(self.cfg.image)
        labels = _labels(container)
        env = _env_dict((container.get("Config") or {}).get("Env"))
        key = env.get("AIDA_AGENT_KEY", "")
        result.update(
            state="running" if (container.get("State") or {}).get("Running") else "stopped",
            image=(container.get("Config") or {}).get("Image"),
            sandbox=labels.get("aida.sandbox"),
            created_at=_iso(container.get("Created")),
            managed=labels.get("aida.runner") == "1",
            # The prefix only, never the key: the backend checks it against
            # the keys it minted.
            agent_key_prefix=key[:AGENT_KEY_PREFIX_LEN] if AGENT_KEY_RE.fullmatch(key) else None,
            workspace=env.get("AIDA_WORKSPACE"),
            problems=conformity_problems(self.cfg, assessment_id, container, own_image),
            image_current=current is not None and current.get("Id") == container.get("Image"),
            # What the console shows ("NET_RAW only · 4 GB").
            memory_bytes=(container.get("HostConfig") or {}).get("Memory") or None,
            cap_add=_caps((container.get("HostConfig") or {}).get("CapAdd")),
        )
        return result

    def list(self) -> dict:
        pattern = re.compile(re.escape(self.cfg.prefix) + r"([1-9][0-9]*)")
        images: dict = {}
        out = []
        for row in self.docker.list_containers({"label": ["aida.role=agent"]}):
            for name in row.get("Names") or []:
                match = pattern.fullmatch(name.lstrip("/"))
                if match:
                    out.append(self.status(int(match.group(1)), images))
                    break
        out.sort(key=lambda s: s["assessment_id"])
        return {"containers": out}

    # --- ensure ----------------------------------------------------------------------

    def ensure(self, request: dict) -> dict:
        assessment_id = request["assessment_id"]
        workspace, workspace_name = request["workspace"], request["workspace_name"]
        names = self.names(assessment_id)
        created = False
        with self._lock(assessment_id):
            container = self.docker.inspect_container(names.container)
            create = container is None or request["recreate"]
            if create and request["agent_key"] is None:
                raise RequestError(400, "agent_key_required",
                                   "The container must be created: send an agent_key")
            # Before anything is removed: a missing image leaves the old container.
            image = self._agent_image() if create else None
            self._ensure_workspaces_volume()
            self._ensure_network(assessment_id)
            self._ensure_claude_volume(assessment_id)

            if container is not None and request["recreate"]:
                # Workspace and Claude volume are kept.
                self.docker.remove_container(container["Id"])
                container = None

            if container is not None:
                problems = conformity_problems(
                    self.cfg, assessment_id, container,
                    self.docker.inspect_image(container.get("Image") or ""))
                current = _env_dict((container.get("Config") or {}).get("Env")).get("AIDA_WORKSPACE")
                if not problems and current != workspace:
                    problems.append(f"its workspace is {current}, not {workspace}")
                if problems:
                    raise RequestError(
                        409, "not_conformant",
                        "This container can't be used as is: " + "; ".join(problems)
                        + ". Recreate it (the workspace is kept).", {"problems": problems})
                container_id, image_id = container["Id"], container["Image"]
                if not (container.get("State") or {}).get("Running"):
                    self._start(assessment_id, container_id, workspace_name, image_id)
            else:
                spec = agent_spec(self.cfg, names, assessment_id, request["assessment_name"],
                                  workspace, workspace_name, request["agent_key"], self._cpu_count())
                container_id = self.docker.create_container(names.container, spec)
                created = True
                image_id = image["Id"]
                try:
                    self._start(assessment_id, container_id, workspace_name, image_id)
                except Exception:
                    self._remove_quietly(container_id)
                    raise
                logger.info("created %s", names.container)

            self._prepare_workspace(assessment_id, container_id, workspace, workspace_name, image_id)
        result = self.status(assessment_id)
        result["created"] = created
        return result

    def _cpu_count(self) -> Optional[int]:
        if self._ncpu is None:
            try:
                self._ncpu = int(self.docker.info().get("NCPU") or 0) or None
            except (DockerError, ValueError):
                return None
        return self._ncpu

    def _agent_image(self) -> dict:
        """The configured agent image (downloaded if missing), made for this sandbox."""
        image = self.docker.inspect_image(self.cfg.image)
        if image is not None and _labels(image).get("aida.sandbox") == SANDBOX_VERSION:
            return image
        if self.cfg.pull:
            with self._pull_lock:
                logger.info("downloading %s", self.cfg.image)
                try:
                    self.docker.pull(self.cfg.image)
                except DockerError as exc:
                    if image is None:
                        raise RequestError(503, "image_unavailable",
                                           f"Could not download {self.cfg.image}: {exc.message}") from None
                image = self.docker.inspect_image(self.cfg.image)
        if image is None:
            raise RequestError(503, "image_unavailable", f"{self.cfg.image} is not on this machine")
        if _labels(image).get("aida.sandbox") != SANDBOX_VERSION:
            raise RequestError(503, "image_not_conformant",
                               f"{self.cfg.image} was not made for sandbox version {SANDBOX_VERSION} "
                               "(an older aida-agent image): download or build a current one")
        return image

    def _ensure_workspaces_volume(self) -> None:
        name = f"{self.cfg.prefix}workspaces"
        wanted = workspace_volume_options(self.cfg)
        with self._shared_lock:
            volume = self.docker.inspect_volume(name)
            if volume is not None:
                if volume.get("Driver") == "local" and (volume.get("Options") or {}) == wanted:
                    return
                # Made for another workspaces root: replace it, unless in use.
                if self.docker.list_containers({"volume": [name]}):
                    raise RequestError(
                        503, "workspace_unavailable",
                        f"The volume {name} doesn't point to {self.cfg.workspaces_root}: "
                        "remove the agent containers that use it first")
                self.docker.remove_volume(name)
            self.docker.create_volume(name, {"aida.role": "agent-workspaces", "aida.runner": "1"},
                                      driver_opts=wanted)

    def _ensure_network(self, assessment_id: int) -> None:
        name = self.names(assessment_id).network
        network = self.docker.inspect_network(name)
        if network is None:
            try:
                self.docker.create_network(name, {"aida.role": "agent",
                                                  "aida.assessment.id": str(assessment_id),
                                                  "aida.runner": "1"})
            except DockerError as exc:
                if exc.status != 409:  # created meanwhile
                    raise
            network = self.docker.inspect_network(name)
        if network is None or network.get("Driver") != "bridge":
            raise RequestError(503, "network_unavailable", f"The network {name} is not a bridge network")
        self._attach_backend(network)

    def _attach_backend(self, network: dict, quiet: bool = False) -> None:
        """Put the backend on the network as `aida-backend`. It loses these
        attachments whenever it is recreated, so this is checked every time."""
        backend = self.cfg.backend_container
        attached = {(c or {}).get("Name") for c in (network.get("Containers") or {}).values()}
        if backend in attached:
            return
        container = self.docker.inspect_container(backend)
        if container is None or not (container.get("State") or {}).get("Running"):
            # Normal while AIDA starts (reconcile tries again shortly).
            (logger.debug if quiet else logger.warning)(
                "backend container %s is not running: not attached to %s",
                backend, network.get("Name"))
            return
        try:
            # Lowest gateway priority: the backend keeps its default route on
            # its own network. Otherwise Docker takes the agent network's
            # (aida-agent-net-N sorts before aida-network), the backend's
            # outbound traffic (the LLM gateway) goes through it, and removing
            # it cuts those connections. Needs Engine 28; older ones ignore it.
            self.docker.connect_network(network["Id"], backend, [BACKEND_ALIAS], gw_priority=-1)
            logger.info("attached %s to %s", backend, network.get("Name"))
        except DockerError as exc:
            if "already exists" not in exc.message:
                raise

    def _ensure_claude_volume(self, assessment_id: int) -> None:
        name = self.names(assessment_id).claude_volume
        if self.docker.inspect_volume(name) is None:
            self.docker.create_volume(name, {"aida.role": "agent",
                                             "aida.assessment.id": str(assessment_id),
                                             "aida.runner": "1"})

    def _start(self, assessment_id: int, container_id: str, workspace_name: str,
               image_id: str) -> None:
        try:
            self.docker.start(container_id)
            return
        except DockerError as exc:
            first = exc
        # The workspace folder must exist for its subpath mount: create it
        # (missing on a first run without aida-pentest), then try again.
        logger.info("start failed (%s): creating the workspace folder", first.message)
        names = self.names(assessment_id)
        try:
            self._run_helper(assessment_id, image_id, ["mkdir"], ["-p", "--", f"/w/{workspace_name}"],
                             [{"Type": "volume", "Source": names.workspaces_volume, "Target": "/w",
                               "VolumeOptions": {"NoCopy": True}}],
                             # Root can only create it in the user's folder with this.
                             ["DAC_OVERRIDE"])
        except RequestError as exc:
            raise RequestError(503, "start_failed",
                               f"Could not start the container: {first.message} "
                               f"(creating its workspace folder failed too: {exc.message})") from None
        self.docker.start(container_id)

    def _prepare_workspace(self, assessment_id: int, container_id: str, workspace: str,
                           workspace_name: str, image_id: str) -> None:
        # Workspace dirs created by the root-run pentest container may not be
        # writable by the agent user. Root in the agent container can't chown
        # (it has no capabilities), so a one-off container does it.
        code, _ = self.docker.exec(container_id, ["test", "-w", workspace], AGENT_USER)
        if code != 0:
            self._run_helper(assessment_id, image_id, ["chown"], ["-R", f"{AGENT_USER}:", workspace],
                             [workspace_mount(self.names(assessment_id), workspace, workspace_name)],
                             ["CHOWN", "DAC_READ_SEARCH"])
        code, output = self.docker.exec(
            container_id, ["mkdir", "-p", *[f"{workspace}/{d}" for d in WORKSPACE_SUBDIRS]], AGENT_USER)
        if code != 0:
            raise RequestError(503, "workspace_unavailable",
                               f"Could not create the workspace folders: {output.strip()[:300]}")

    def _run_helper(self, assessment_id: int, image_id: str, entrypoint: List[str],
                    cmd: List[str], mounts: List[dict], cap_add: List[str],
                    timeout: float = 600.0) -> None:
        spec = helper_spec(self.cfg, assessment_id, image_id, entrypoint, cmd, mounts, cap_add)
        name = f"{self.cfg.prefix}helper-{assessment_id}-{secrets.token_hex(4)}"
        container_id = self.docker.create_container(name, spec)
        try:
            self.docker.start(container_id)
            code = self.docker.wait(container_id, timeout)
            if code != 0:
                output = self.docker.logs(container_id).strip()
                raise RequestError(503, "workspace_unavailable",
                                   f"{entrypoint[0]} failed in the workspace ({code}): {output[:300]}")
        except DockerError as exc:
            raise RequestError(503, "workspace_unavailable",
                               f"{entrypoint[0]} failed in the workspace: {exc.message}") from None
        finally:
            self._remove_quietly(container_id)

    def _remove_quietly(self, container_id: str) -> None:
        try:
            self.docker.remove_container(container_id)
        except DockerError as exc:
            logger.warning("could not remove %s: %s", container_id[:12], exc.message)

    # --- stop, remove, terminal ------------------------------------------------------

    def stop(self, assessment_id: int) -> dict:
        names = self.names(assessment_id)
        with self._lock(assessment_id):
            container = self.docker.inspect_container(names.container)
            if container is not None and (container.get("State") or {}).get("Running"):
                self.docker.stop(container["Id"])
                logger.info("stopped %s", names.container)
        return self.status(assessment_id)

    def remove(self, assessment_id: int) -> dict:
        """Container, network and Claude volume, like `aida rm` (the workspace stays).

        By name, as `aida rm` does: these names are the agent's (prefix and
        assessment id), and a volume made by `docker run -v` has no labels.
        """
        names = self.names(assessment_id)
        removed = {"container": False, "network": False, "claude_volume": False}
        errors = []
        with self._lock(assessment_id):
            container = self.docker.inspect_container(names.container)
            if container is not None:
                self.docker.remove_container(container["Id"])
                removed["container"] = True

            network = self.docker.inspect_network(names.network)
            if network is not None:
                self.docker.disconnect_network(network["Id"], self.cfg.backend_container)
                try:
                    self.docker.remove_network(network["Id"])
                    removed["network"] = True
                except DockerError as exc:  # something else is attached to it
                    errors.append(f"{names.network}: {exc.message}")

            if self.docker.inspect_volume(names.claude_volume) is not None:
                try:
                    self.docker.remove_volume(names.claude_volume)
                    removed["claude_volume"] = True
                except DockerError as exc:  # used by another container
                    errors.append(f"{names.claude_volume}: {exc.message}")
            logger.info("removed %s (%s)", names.container,
                        ", ".join(k for k, v in removed.items() if v) or "nothing")
        result = self.status(assessment_id)
        result.update(removed=removed, errors=errors)
        return result

    def kill_terminal(self, assessment_id: int) -> dict:
        """End the terminal's Claude session (tmux session `aida`), if any."""
        names = self.names(assessment_id)
        with self._lock(assessment_id):
            container = self.docker.inspect_container(names.container)
            killed = False
            if container is not None and (container.get("State") or {}).get("Running"):
                code, _ = self.docker.exec(container["Id"],
                                           ["tmux", "kill-session", "-t", TMUX_SESSION],
                                           AGENT_USER, timeout=30)
                killed = code == 0
        return {"assessment_id": assessment_id, "killed": killed}

    # --- housekeeping ----------------------------------------------------------------

    def reconcile(self) -> None:
        """Re-attach the backend to the agent networks after it was recreated."""
        pattern = re.compile(re.escape(self.cfg.prefix) + r"net-[1-9][0-9]*")
        for row in self.docker.list_networks({"label": ["aida.role=agent"]}):
            if pattern.fullmatch(row.get("Name") or ""):
                network = self.docker.inspect_network(row["Id"])  # the list omits containers
                if network is not None:
                    self._attach_backend(network, quiet=True)

    def cleanup_helpers(self) -> None:
        """One-off containers left behind if the runner was stopped mid-way."""
        for row in self.docker.list_containers({"label": [f"aida.runner.helper={self.cfg.prefix}"]}):
            self._remove_quietly(row["Id"])


# --- HTTP API ------------------------------------------------------------------------------

ROUTES = {f"/v1/{op}": op for op in OPERATIONS}
_DIGITS = re.compile(r"[0-9]{1,9}")


class RunnerHTTPServer(http.server.ThreadingHTTPServer):
    """TCP, for tests and development."""
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, runner: Runner, secret: str):
        super().__init__(address, Handler)
        self.runner = runner
        self.secret = secret.encode()


class RunnerUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """On a Unix socket, in a volume only the backend also mounts (docker-compose.yml)."""
    daemon_threads = True

    def __init__(self, path: str, runner: Runner, secret: str):
        try:
            if stat.S_ISSOCK(os.lstat(path).st_mode):
                os.unlink(path)  # left by the previous run
        except FileNotFoundError:
            pass
        super().__init__(path, Handler)
        os.chmod(path, 0o600)
        self.runner = runner
        self.secret = secret.encode()


def make_server(cfg: Config, runner: Runner):
    if cfg.listen_unix:
        return RunnerUnixHTTPServer(cfg.listen_unix, runner, cfg.secret)
    return RunnerHTTPServer((cfg.listen_host, cfg.listen_port), runner, cfg.secret)


def healthcheck(listen: str) -> int:
    """`aida_runner.py --healthcheck`: 0 when /healthz answers 200 (Docker HEALTHCHECK)."""
    try:
        path, host, port = parse_listen(listen)
        if path:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(3)
            sock.connect(path)
        else:
            sock = socket.create_connection(
                ("127.0.0.1" if host in ("0.0.0.0", "::") else host, port), timeout=3)
        with sock:
            sock.sendall(b"GET /healthz HTTP/1.0\r\nHost: aida-runner\r\n\r\n")
            status_line = sock.recv(64).split(b"\r\n", 1)[0]
        return 0 if status_line.split(b" ")[1:2] == [b"200"] else 1
    except (OSError, ValueError):
        return 1


class Handler(http.server.BaseHTTPRequestHandler):
    server: RunnerHTTPServer
    server_version = "aida-runner"
    sys_version = ""
    timeout = 30  # seconds to send a request

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_PATCH(self):
        self._handle("PATCH")

    def do_DELETE(self):
        self._handle("DELETE")

    def _handle(self, method: str) -> None:
        started = time.monotonic()
        path = urllib.parse.urlsplit(self.path).path
        status = 500
        try:
            # Read the (small) body first, even for a request that will be
            # refused: closing before would break the caller's pipe instead
            # of answering it.
            raw = self._read_body()
            if path == "/healthz":
                if method != "GET":
                    raise RequestError(405, "method_not_allowed", "use GET")
                status = self._send(200, {"status": "ok"})
                return
            op = ROUTES.get(path)
            if op is None:
                raise RequestError(404, "not_found", "unknown endpoint")
            if method != OPERATIONS[op][0]:
                raise RequestError(405, "method_not_allowed", f"use {OPERATIONS[op][0]}")
            self._check_secret()
            body = self._json_body(raw) if method == "POST" else {}
            status = self._send(200, self.server.runner.dispatch(op, body))
        except RequestError as exc:
            status = self._send(exc.status, exc.payload())
        except DockerError as exc:
            status = self._send(502, {"error": {"code": "docker_error", "message": exc.message}})
        except Exception:
            logger.exception("%s %s failed", method, path)
            status = self._send(500, {"error": {"code": "internal_error",
                                                "message": "Unexpected error: see the runner's logs"}})
        finally:
            logger.info("%s %s %s %.2fs", method, path, status, time.monotonic() - started)

    def _check_secret(self) -> None:
        scheme, _, given = (self.headers.get("Authorization") or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(),
                                                                 self.server.secret):
            raise RequestError(401, "unauthorized", "missing or wrong runner secret")

    def _read_body(self) -> Optional[bytes]:
        """The request body (None without a Content-Length), at most MAX_BODY_BYTES."""
        length = self.headers.get("Content-Length")
        if self.headers.get("Transfer-Encoding") or (length is not None
                                                     and not _DIGITS.fullmatch(length)):
            raise RequestError(411, "length_required", "send a Content-Length")
        if length is None:
            return None
        if int(length) > MAX_BODY_BYTES:
            raise RequestError(413, "body_too_large", f"the body is over {MAX_BODY_BYTES} bytes")
        return self.rfile.read(int(length))

    def _json_body(self, raw: Optional[bytes]) -> Any:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise RequestError(415, "unsupported_media_type", "send application/json")
        if raw is None:
            raise RequestError(411, "length_required", "send a Content-Length")
        return parse_json(raw)

    def _send(self, status: int, payload: dict) -> int:
        data = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass  # the caller went away
        return status

    def log_message(self, format, *args):  # noqa: A002 - BaseHTTPRequestHandler API
        pass  # one line per request is logged by _handle


# --- main ------------------------------------------------------------------------------------

def _reconcile_forever(runner: Runner, interval: float, stop: threading.Event) -> None:
    while not stop.wait(interval):
        try:
            runner.reconcile()
        except (DockerError, RequestError) as exc:
            logger.warning("reconcile: %s", exc)
        except Exception:
            logger.exception("reconcile failed")


def main() -> int:
    logging.basicConfig(level=os.environ.get("AIDA_RUNNER_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%dT%H:%M:%S")
    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        for line in str(exc).splitlines():
            logger.error("%s", line)
        return 2

    docker = Docker(cfg.docker_socket)
    runner = Runner(cfg, docker)
    try:
        version = docker.version()
        logger.info("Docker %s (API %s), agent image %s, workspaces %s, prefix %s",
                    version.get("Version"), version.get("ApiVersion"), cfg.image,
                    cfg.workspaces_root, cfg.prefix)
        api = tuple(int(p) for p in str(version.get("ApiVersion", "0.0")).split(".")[:2])
        if api < tuple(int(p) for p in DOCKER_API_VERSION.split(".")):
            logger.error("Docker Engine 26 or newer is needed (API %s; this one has %s)",
                         DOCKER_API_VERSION, version.get("ApiVersion"))
        runner.cleanup_helpers()
        runner.reconcile()
    except DockerError as exc:
        logger.warning("Docker is not reachable yet: %s", exc.message)

    stop = threading.Event()
    if cfg.reconcile_seconds > 0:
        threading.Thread(target=_reconcile_forever, args=(runner, cfg.reconcile_seconds, stop),
                         daemon=True, name="reconcile").start()

    proxy_server = None
    if os.environ.get("AIDA_DOCKER_PROXY_LISTEN"):
        import aida_docker_proxy
        try:
            proxy_server = aida_docker_proxy.serve_in_thread(
                aida_docker_proxy.ProxyConfig.from_env())
        except aida_docker_proxy.ConfigError as exc:
            for line in str(exc).splitlines():
                logger.error("docker proxy: %s", line)
            return 2

    server = make_server(cfg, runner)
    # PID 1 in its container: without a handler, SIGTERM would be ignored.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    logger.info("listening on %s", cfg.listen_unix or f"{cfg.listen_host}:{cfg.listen_port}")
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        stop.set()
        server.server_close()
        if proxy_server is not None:
            proxy_server.server_close()
    return 0


def healthcheck_all() -> int:
    """The runner's API and, when it serves it, the Docker proxy."""
    status = healthcheck(os.environ.get("AIDA_RUNNER_LISTEN", DEFAULT_LISTEN))
    proxy_listen = os.environ.get("AIDA_DOCKER_PROXY_LISTEN")
    if status == 0 and proxy_listen:
        import aida_docker_proxy
        status = aida_docker_proxy.healthcheck(proxy_listen)
    return status


if __name__ == "__main__":
    if sys.argv[1:] == ["--healthcheck"]:
        sys.exit(healthcheck_all())
    sys.exit(main())
