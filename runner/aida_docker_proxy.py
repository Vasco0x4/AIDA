#!/usr/bin/env python3
"""
aida-docker-proxy: the backend's allowlisted view of the Docker Engine API.

The legacy features (commands run in aida-pentest or an Exegol container,
source and context uploads, the workspace tree...) shell out to the docker
CLI from the backend. The CLI reaches this proxy, never the daemon: it
listens on a Unix socket in a volume that only the backend also mounts, and
it has no TCP port (Docker networks don't isolate: OrbStack, for one, lets a
container reach other networks' containers by IP).

What the backend may do, and nothing else:

    GET|HEAD /_ping
    GET  /containers/json                  list (read-only)
    GET  /containers/{name}/json           inspect      } a pentest or agent
    POST /containers/{name}/start          start        } container only (see
    POST /containers/{name}/exec           create exec  } `target_problem`)
    POST /exec/{id}/start                  attach to an exec created here
    GET  /exec/{id}/json                   its exit code
    POST /exec/{id}/resize

So no create, delete, archive (docker cp), image, volume or network call. A
compromised backend can run commands where AIDA already runs them, not get a
privileged container, mount the host or exec into aida-runner. In detail:

- Paths must match exactly, with an API version (1.24 or newer): no `..`,
  no percent-encoding. The container is resolved first, and the request is
  forwarded with its full id, so a name can't be swapped in between.
- A target must be named like the backend's pentest containers
  (CONTAINER_PREFIX_FILTER, plus DEFAULT_CONTAINER_NAME) and must not mount
  the Docker socket or the host's root. Agent containers (label
  aida.sandbox) can be exec'd into, as their own user only (never root),
  but only aida-runner starts them.
- Exec and start bodies are parsed and rebuilt: only the known fields are
  forwarded, `Privileged` must be false. Duplicate keys are refused.
- /exec/{id}/... only for the exec instances created through this proxy.

Run inside aida-runner (`AIDA_DOCKER_PROXY_LISTEN`), or on its own:
`python3 aida_docker_proxy.py` (`--healthcheck` for Docker's HEALTHCHECK).

Standard library only.
"""
import collections
import http.client
import json
import logging
import os
import re
import signal
import socket
import socketserver
import stat
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("aida-docker-proxy")

DEFAULT_LISTEN = "unix:/run/aida-runner/docker.sock"
MIN_API = (1, 24)
MAX_HEAD_BYTES = 64 * 1024
MAX_BODY_BYTES = 4 * 1024 * 1024      # an exec's Cmd and Env
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_EXECS = 4096                       # exec ids remembered (oldest dropped)
CLIENT_TIMEOUT = 30                    # seconds to send a request
UPSTREAM_TIMEOUT = 120                 # seconds for a non-streaming answer

_VERSION = r"/v(?P<major>1)\.(?P<minor>\d{1,3})"
_NAME = r"(?P<ref>[A-Za-z0-9][A-Za-z0-9_.-]{0,254})"
_EXEC = r"(?P<exec_id>[0-9a-f]{64})"

# (methods, path regex, operation). Paths are matched as sent: no decoding.
ROUTES = [
    (("GET", "HEAD"), re.compile(rf"(?:{_VERSION})?/_ping"), "ping"),
    (("GET",), re.compile(rf"{_VERSION}/containers/json"), "list"),
    (("GET",), re.compile(rf"{_VERSION}/containers/{_NAME}/json"), "inspect"),
    (("POST",), re.compile(rf"{_VERSION}/containers/{_NAME}/start"), "start"),
    (("POST",), re.compile(rf"{_VERSION}/containers/{_NAME}/exec"), "exec_create"),
    (("POST",), re.compile(rf"{_VERSION}/exec/{_EXEC}/start"), "exec_start"),
    (("GET",), re.compile(rf"{_VERSION}/exec/{_EXEC}/json"), "exec_inspect"),
    (("POST",), re.compile(rf"{_VERSION}/exec/{_EXEC}/resize"), "exec_resize"),
]

# Query parameters forwarded, per operation (the others are dropped).
QUERY = {
    "list": {"all", "limit", "size", "filters", "before", "since", "latest"},
    "inspect": {"size"},
    "exec_resize": {"h", "w"},
}

# The only exec users an agent container accepts: its image's default (empty)
# or the same user named. Root would get past the agent's sandbox.
AGENT_EXEC_USERS = ("", "aida")

# Exec bodies: field -> type. Anything else is dropped, never forwarded.
EXEC_CREATE_FIELDS = {
    "User": "str", "Privileged": "bool", "Tty": "bool", "ConsoleSize": "size",
    "AttachStdin": "bool", "AttachStdout": "bool", "AttachStderr": "bool",
    "Detach": "bool", "DetachKeys": "str", "Env": "strings", "WorkingDir": "str",
    "Cmd": "strings",
}
EXEC_START_FIELDS = {"Detach": "bool", "Tty": "bool", "ConsoleSize": "size"}

# Mounts that give the Docker daemon or the whole host to a container.
_SOCKET_NAMES = ("docker.sock", "docker.sock.raw", "containerd.sock", "podman.sock")
_HOST_ROOTS = ("/", "/run", "/var/run", "/var", "/var/lib/docker")

_HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailer", "trailers", "transfer-encoding", "upgrade", "content-length"}
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_DIGITS = re.compile(r"\d{1,10}")


class Refused(Exception):
    """Answered to the docker CLI as {"message": ...} ("Error response from daemon")."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class ConfigError(Exception):
    pass


# --- configuration -------------------------------------------------------------------------

def parse_listen(value: str) -> str:
    if not value.startswith("unix:/") or len(value) <= len("unix:/"):
        raise ValueError(f"must be unix:/<path> (got {value!r}): the proxy has no TCP mode")
    return value[len("unix:"):]


@dataclass
class ProxyConfig:
    listen: str
    docker_socket: str
    target_prefixes: Tuple[str, ...]
    target_names: Tuple[str, ...]

    @classmethod
    def from_env(cls, env=None) -> "ProxyConfig":
        """Same variables, and defaults, as the backend (backend/.env, config.py)."""
        env = os.environ if env is None else env
        errors = []
        try:
            listen = parse_listen(env.get("AIDA_DOCKER_PROXY_LISTEN") or DEFAULT_LISTEN)
        except ValueError as exc:
            errors.append(f"AIDA_DOCKER_PROXY_LISTEN {exc}")
            listen = ""
        prefixes = tuple(p.strip().lower() for p in
                         env.get("CONTAINER_PREFIX_FILTER", "aida-,exegol-").split(",")
                         if p.strip())
        names = tuple(n for n in (env.get("DEFAULT_CONTAINER_NAME", "aida-pentest").strip(),) if n)
        for value in prefixes + names:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
                errors.append(f"not a container name or prefix: {value!r}")
        if not prefixes and not names:
            errors.append("CONTAINER_PREFIX_FILTER and DEFAULT_CONTAINER_NAME are both empty")
        if errors:
            raise ConfigError("\n".join(errors))
        return cls(listen=listen, docker_socket=env.get("DOCKER_SOCKET", "/var/run/docker.sock"),
                   target_prefixes=prefixes, target_names=names)


# --- rules ---------------------------------------------------------------------------------

def match_route(method: str, path: str) -> Tuple[str, Dict[str, str]]:
    for methods, pattern, op in ROUTES:
        m = pattern.fullmatch(path)
        if m:
            if method not in methods:
                raise Refused(403, f"aida-docker-proxy: {method} {path} is not allowed")
            groups = {k: v for k, v in m.groupdict().items() if v is not None}
            if "minor" in groups and (int(groups["major"]), int(groups["minor"])) < MIN_API:
                raise Refused(400, "aida-docker-proxy: API version 1.24 or newer is needed")
            return op, groups
    raise Refused(403, f"aida-docker-proxy: {method} {path} is not allowed "
                       "(only list, inspect, start and exec of pentest containers)")


def filter_query(op: str, query: str) -> str:
    allowed = QUERY.get(op, set())
    if not query or not allowed:
        return ""
    try:
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise Refused(400, "aida-docker-proxy: malformed query string") from None
    kept = [(k, v) for k, v in pairs if k in allowed]
    if op == "exec_resize" and not all(_DIGITS.fullmatch(v) for _, v in kept):
        raise Refused(400, "aida-docker-proxy: h and w must be numbers")
    return urllib.parse.urlencode(kept)


def _is_socket(path: str) -> bool:
    return path.rstrip("/").rsplit("/", 1)[-1] in _SOCKET_NAMES


def _is_host_root(path: str) -> bool:
    return (path.rstrip("/") or "/") in _HOST_ROOTS


def target_problem(cfg: ProxyConfig, container: dict, op: str) -> Optional[str]:
    """Why the backend may not use this container (None: it may)."""
    name = (container.get("Name") or "").lstrip("/")
    lowered = name.lower()
    if name not in cfg.target_names and not lowered.startswith(cfg.target_prefixes):
        return f"{name or 'this container'} is not a pentest or agent container"
    for mount in container.get("Mounts") or []:
        source, destination = mount.get("Source") or "", mount.get("Destination") or ""
        if (source and (_is_socket(source) or _is_host_root(source))) or _is_socket(destination):
            return f"{name} mounts {source or destination}"
    labels = (container.get("Config") or {}).get("Labels") or {}
    if op == "start" and "aida.sandbox" in labels:
        return f"{name} is an agent container: aida-runner starts it"
    return None


def _no_duplicates(pairs):
    seen = set()
    for key, _ in pairs:
        if key in seen:
            raise ValueError(f"duplicate key {key!r}")
        seen.add(key)
    return dict(pairs)


def _reject_constant(name):
    raise ValueError(f"{name} is not valid JSON")


def rebuild_body(raw: bytes, fields: Dict[str, str], what: str) -> bytes:
    """Parse, check each known field's type, and re-encode them alone."""
    if not raw.strip():
        data = {}
    else:
        try:
            data = json.loads(raw, object_pairs_hook=_no_duplicates,
                              parse_constant=_reject_constant)
        except (ValueError, UnicodeDecodeError) as exc:
            raise Refused(400, f"aida-docker-proxy: invalid {what} body ({exc})") from None
    if not isinstance(data, dict):
        raise Refused(400, f"aida-docker-proxy: the {what} body must be a JSON object")
    out = {}
    for key, kind in fields.items():
        if key not in data:
            continue
        value = data[key]
        ok = (
            (kind == "bool" and isinstance(value, bool))
            or (kind == "str" and isinstance(value, str))
            or (kind == "strings" and (value is None or (
                isinstance(value, list) and all(isinstance(v, str) for v in value))))
            or (kind == "size" and (value is None or (
                isinstance(value, list) and len(value) == 2
                and all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 65535
                        for v in value))))
        )
        if not ok:
            raise Refused(400, f"aida-docker-proxy: {what}: {key} has the wrong type")
        out[key] = value
    if out.get("Privileged"):
        raise Refused(403, "aida-docker-proxy: privileged exec is not allowed")
    if fields is EXEC_CREATE_FIELDS and not out.get("Cmd"):
        raise Refused(400, "aida-docker-proxy: an exec needs a Cmd")
    return json.dumps(out, separators=(",", ":")).encode()


class ExecRegistry:
    """Exec instances created through the proxy, the only ones it lets you use."""

    def __init__(self, limit: int = MAX_EXECS):
        self._ids: "collections.OrderedDict[str, str]" = collections.OrderedDict()
        self._lock = threading.Lock()
        self._limit = limit

    def add(self, exec_id: str, container: str) -> None:
        with self._lock:
            self._ids[exec_id] = container
            self._ids.move_to_end(exec_id)
            while len(self._ids) > self._limit:
                self._ids.popitem(last=False)

    def container(self, exec_id: str) -> Optional[str]:
        with self._lock:
            return self._ids.get(exec_id)


# --- HTTP plumbing -------------------------------------------------------------------------

@dataclass
class Request:
    method: str
    target: str
    path: str
    query: str
    headers: Dict[str, List[str]]
    body: bytes
    extra: bytes            # bytes the client sent after the body (an attach's stdin)
    chunked: bool = False   # refused once the route is known (docker cp streams a tar)

    def header(self, name: str) -> Optional[str]:
        values = self.headers.get(name.lower())
        return values[-1] if values else None


def _recv_head(sock: socket.socket) -> Tuple[bytes, bytes]:
    buf = b""
    while b"\r\n\r\n" not in buf:
        if len(buf) > MAX_HEAD_BYTES:
            raise Refused(431, "aida-docker-proxy: request head too large")
        chunk = sock.recv(65536)
        if not chunk:
            raise EOFError
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    return head, rest


def read_request(sock: socket.socket) -> Request:
    head, rest = _recv_head(sock)
    try:
        lines = head.decode("ascii").split("\r\n")
    except UnicodeDecodeError:
        raise Refused(400, "aida-docker-proxy: non-ASCII request head") from None
    parts = lines[0].split(" ")
    if (len(parts) != 3 or not _TOKEN.fullmatch(parts[0])
            or parts[2] not in ("HTTP/1.1", "HTTP/1.0")):
        raise Refused(400, "aida-docker-proxy: malformed request line")
    method, target, _ = parts
    if not target.startswith("/") or any(c <= " " or c == "\x7f" for c in target):
        raise Refused(400, "aida-docker-proxy: malformed request target")
    headers: Dict[str, List[str]] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not _TOKEN.fullmatch(name):
            raise Refused(400, "aida-docker-proxy: malformed header")
        headers.setdefault(name.lower(), []).append(value.strip())
    path, _, query = target.partition("?")
    if "transfer-encoding" in headers:
        return Request(method, target, path, query, headers, b"", b"", chunked=True)
    lengths = headers.get("content-length", [])
    if len(lengths) > 1 or (lengths and not _DIGITS.fullmatch(lengths[0])):
        raise Refused(400, "aida-docker-proxy: invalid Content-Length")
    length = int(lengths[0]) if lengths else 0
    if length > MAX_BODY_BYTES:
        raise Refused(413, "aida-docker-proxy: request body too large")
    body = rest
    while len(body) < length:
        chunk = sock.recv(min(65536, length - len(body)))
        if not chunk:
            raise EOFError
        body += chunk
    return Request(method, target, path, query, headers, body[:length], body[length:])


def _printable(value: Optional[str]) -> bool:
    return bool(value) and len(value) <= 256 and all(" " <= c <= "~" for c in value)


def _unix_socket(path: str, timeout: Optional[float]) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
    except OSError:
        sock.close()
        raise
    return sock


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float):
        super().__init__("docker", timeout=timeout)
        self._socket_path = socket_path

    def connect(self):
        self.sock = _unix_socket(self._socket_path, self.timeout)


@dataclass
class Response:
    status: int
    reason: str
    headers: List[Tuple[str, str]]
    body: bytes


def upstream_call(cfg: ProxyConfig, method: str, target: str, body: Optional[bytes] = None,
                  user_agent: Optional[str] = None) -> Response:
    headers = {"Host": "docker", "Connection": "close"}
    if _printable(user_agent):
        headers["User-Agent"] = user_agent
    if body is not None:
        headers["Content-Type"] = "application/json"
    conn = _UnixHTTPConnection(cfg.docker_socket, UPSTREAM_TIMEOUT)
    try:
        conn.request(method, target, body=body, headers=headers)
        resp = conn.getresponse()
        raw = b"" if method == "HEAD" else resp.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise Refused(502, "aida-docker-proxy: Docker's answer is too large")
        return Response(resp.status, resp.reason, resp.getheaders(), raw)
    except (OSError, http.client.HTTPException) as exc:
        raise Refused(502, f"aida-docker-proxy: Docker is unreachable ({exc})") from None
    finally:
        conn.close()


def send_response(sock: socket.socket, resp: Response, head_only: bool = False) -> None:
    lines = [f"HTTP/1.1 {resp.status} {resp.reason or 'Status'}"]
    for name, value in resp.headers:
        if name.lower() not in _HOP_BY_HOP and "\r" not in value and "\n" not in value:
            lines.append(f"{name}: {value}")
    length = str(len(resp.body))
    if head_only:
        length = next((v for n, v in resp.headers if n.lower() == "content-length"), "0")
    lines += [f"Content-Length: {length}", "Connection: close"]
    data = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    sock.sendall(data if head_only else data + resp.body)


def refusal(status: int, message: str) -> Response:
    body = json.dumps({"message": message}).encode()
    reason = http.client.responses.get(status, "Error")
    return Response(status, reason, [("Content-Type", "application/json")], body)


def _shutdown(sock: socket.socket, how: int) -> None:
    try:
        sock.shutdown(how)
    except OSError:
        pass


def _pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        _shutdown(dst, socket.SHUT_WR)


def read_response_head(sock: socket.socket) -> Tuple[int, bytes, bytes]:
    """Docker's status line and headers, and the bytes already read after them."""
    buf = b""
    try:
        while b"\r\n\r\n" not in buf:
            if len(buf) > MAX_HEAD_BYTES:
                raise Refused(502, "aida-docker-proxy: Docker's answer head is too large")
            chunk = sock.recv(65536)
            if not chunk:
                raise Refused(502, "aida-docker-proxy: Docker closed the connection")
            buf += chunk
    except OSError as exc:
        raise Refused(502, f"aida-docker-proxy: Docker is unreachable ({exc})") from None
    head, _, rest = buf.partition(b"\r\n\r\n")
    parts = head.split(b"\r\n", 1)[0].split(b" ", 2)
    if len(parts) < 2 or not parts[1].isdigit():
        raise Refused(502, "aida-docker-proxy: unexpected answer from Docker")
    return int(parts[1]), head, rest


def _head_headers(head: bytes) -> List[Tuple[str, str]]:
    out = []
    for line in head.split(b"\r\n")[1:]:
        name, sep, value = line.decode("latin-1").partition(":")
        if sep:
            out.append((name.strip(), value.strip()))
    return out


def is_stream(status: int, head: bytes) -> bool:
    """Did Docker hijack the connection (attached exec)? Only then are raw
    bytes relayed: 101 after an Upgrade, or 200 with a raw stream."""
    if status == 101:
        return True
    ctype = next((v for n, v in _head_headers(head) if n.lower() == "content-type"), "")
    return status == 200 and ctype.startswith(("application/vnd.docker.raw-stream",
                                               "application/vnd.docker.multiplexed-stream"))


def finish_response(sock: socket.socket, status: int, head: bytes, early: bytes) -> Response:
    """The rest of a plain (not hijacked) answer, as a Response."""
    headers = _head_headers(head)
    length = next((v for n, v in headers if n.lower() == "content-length"), None)
    body = early
    if length is not None and _DIGITS.fullmatch(length):
        want = min(int(length), MAX_RESPONSE_BYTES)
        try:
            while len(body) < want:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                body += chunk
        except OSError:
            pass
        body = body[:want]
    reason = head.split(b"\r\n", 1)[0].split(b" ", 2)[2:]
    return Response(status, reason[0].decode("latin-1") if reason else "",
                    [(n, v) for n, v in headers if n.lower() not in _HOP_BY_HOP], body)


def splice(client: socket.socket, upstream: socket.socket) -> None:
    """Both directions until Docker closes: an attached exec (stdin, then
    output). The client's half-close (end of stdin) is passed on."""
    client.settimeout(None)
    upstream.settimeout(None)
    to_docker = threading.Thread(target=_pump, args=(client, upstream), daemon=True,
                                 name="exec-stdin")
    to_docker.start()
    _pump(upstream, client)
    # The exec is over: stop waiting for the client.
    _shutdown(client, socket.SHUT_RD)
    to_docker.join(5)


# --- the proxy -----------------------------------------------------------------------------

class DockerProxy:
    def __init__(self, cfg: ProxyConfig):
        self.cfg = cfg
        self.execs = ExecRegistry()

    def _resolve(self, req: Request, groups: Dict[str, str], op: str,
                 query: str = "") -> Tuple[dict, Response]:
        version = f"/v{groups['major']}.{groups['minor']}"
        ref = urllib.parse.quote(groups["ref"], safe="")
        target = f"{version}/containers/{ref}/json" + (f"?{query}" if query else "")
        resp = upstream_call(self.cfg, "GET", target, user_agent=req.header("User-Agent"))
        if resp.status != 200:
            raise _Forward(resp)
        try:
            container = json.loads(resp.body)
        except ValueError:
            raise Refused(502, "aida-docker-proxy: unexpected answer from Docker") from None
        problem = target_problem(self.cfg, container, op)
        if problem:
            raise Refused(403, f"aida-docker-proxy: {problem}")
        return container, resp

    def handle(self, client: socket.socket) -> Tuple[int, str, str]:
        """Serve one request; (status, operation, detail) for the log line."""
        req = read_request(client)
        op, groups = match_route(req.method, req.path)
        if req.chunked:
            raise Refused(411, "aida-docker-proxy: send a Content-Length")
        query = filter_query(op, req.query)
        version = f"/v{groups['major']}.{groups['minor']}" if "minor" in groups else ""
        agent = req.header("User-Agent")

        if op == "ping":
            resp = upstream_call(self.cfg, req.method, f"{version}/_ping", user_agent=agent)
            send_response(client, resp, head_only=req.method == "HEAD")
            return resp.status, op, ""
        if op == "list":
            target = f"{version}/containers/json" + (f"?{query}" if query else "")
            resp = upstream_call(self.cfg, "GET", target, user_agent=agent)
            send_response(client, resp)
            return resp.status, op, ""
        if op == "inspect":
            container, resp = self._resolve(req, groups, op, query)
            send_response(client, resp)
            return resp.status, op, container.get("Name", "").lstrip("/")
        if op == "start":
            container, _ = self._resolve(req, groups, op)
            resp = upstream_call(self.cfg, "POST", f"{version}/containers/{container['Id']}/start",
                                 user_agent=agent)
            send_response(client, resp)
            return resp.status, op, container.get("Name", "").lstrip("/")
        if op == "exec_create":
            body = rebuild_body(req.body, EXEC_CREATE_FIELDS, "exec")
            container, _ = self._resolve(req, groups, op)
            labels = (container.get("Config") or {}).get("Labels") or {}
            if "aida.sandbox" in labels and json.loads(body).get("User", "") not in AGENT_EXEC_USERS:
                raise Refused(403, "aida-docker-proxy: an agent container only runs commands "
                                   "as its own user")
            resp = upstream_call(self.cfg, "POST", f"{version}/containers/{container['Id']}/exec",
                                 body=body, user_agent=agent)
            if resp.status == 201:
                try:
                    exec_id = json.loads(resp.body)["Id"]
                except (ValueError, KeyError, TypeError):
                    raise Refused(502, "aida-docker-proxy: unexpected answer from Docker") from None
                self.execs.add(exec_id, container["Id"])
            send_response(client, resp)
            return resp.status, op, container.get("Name", "").lstrip("/")

        exec_id = groups["exec_id"]
        if self.execs.container(exec_id) is None:
            raise Refused(404, f"aida-docker-proxy: no such exec instance: {exec_id}")
        if op == "exec_inspect":
            resp = upstream_call(self.cfg, "GET", f"{version}/exec/{exec_id}/json", user_agent=agent)
            send_response(client, resp)
            return resp.status, op, exec_id[:12]
        if op == "exec_resize":
            target = f"{version}/exec/{exec_id}/resize" + (f"?{query}" if query else "")
            resp = upstream_call(self.cfg, "POST", target, user_agent=agent)
            send_response(client, resp)
            return resp.status, op, exec_id[:12]
        # exec_start: Docker hijacks the connection when it attaches. Nothing
        # the client sends is passed on before Docker's answer says so: after
        # an error (unknown exec, already started...) without "Connection:
        # close", Docker would read those bytes as a new request.
        body = rebuild_body(req.body, EXEC_START_FIELDS, "exec start")
        upgrade = req.header("Upgrade") is not None
        head = [f"POST {version}/exec/{exec_id}/start HTTP/1.1", "Host: docker",
                "Content-Type: application/json", f"Content-Length: {len(body)}"]
        if _printable(agent):
            head.append(f"User-Agent: {agent}")
        head += ["Connection: Upgrade", "Upgrade: tcp"] if upgrade else ["Connection: close"]
        try:
            upstream = _unix_socket(self.cfg.docker_socket, UPSTREAM_TIMEOUT)
        except OSError as exc:
            raise Refused(502, f"aida-docker-proxy: Docker is unreachable ({exc})") from None
        with upstream:
            upstream.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body)
            status, resp_head, early = read_response_head(upstream)
            if not is_stream(status, resp_head):
                send_response(client, finish_response(upstream, status, resp_head, early))
                return status, op, exec_id[:12]
            client.sendall(resp_head + b"\r\n\r\n" + early)
            if req.extra:
                upstream.sendall(req.extra)
            splice(client, upstream)
        return status, op, exec_id[:12]


class _Forward(Exception):
    """Docker's own answer (e.g. 404 No such container), passed on as is."""

    def __init__(self, resp: Response):
        super().__init__(resp.status)
        self.resp = resp


class _Handler(socketserver.BaseRequestHandler):
    server: "DockerProxyServer"

    def handle(self):
        started = time.monotonic()
        sock: socket.socket = self.request
        sock.settimeout(CLIENT_TIMEOUT)
        status, op, detail = 0, "-", ""
        try:
            status, op, detail = self.server.proxy.handle(sock)
        except EOFError:
            return
        except _Forward as fwd:
            status = fwd.resp.status
            self._send(fwd.resp)
        except Refused as exc:
            status, detail = exc.status, exc.message
            self._send(refusal(exc.status, exc.message))
        except (socket.timeout, ConnectionError):
            return
        except Exception:
            logger.exception("request failed")
            status = 500
            self._send(refusal(500, "aida-docker-proxy: unexpected error, see aida-runner's logs"))
        finally:
            if status:
                level = logging.WARNING if status == 403 else logging.INFO
                logger.log(level, "docker-proxy %s %s %s %.2fs", op, status, detail,
                           time.monotonic() - started)

    def _send(self, resp: Response) -> None:
        try:
            send_response(self.request, resp)
        except OSError:
            pass


class DockerProxyServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """On a Unix socket in a volume only the backend also mounts."""
    daemon_threads = True

    def __init__(self, cfg: ProxyConfig):
        try:
            if stat.S_ISSOCK(os.lstat(cfg.listen).st_mode):
                os.unlink(cfg.listen)  # left by the previous run
        except FileNotFoundError:
            pass
        super().__init__(cfg.listen, _Handler)
        os.chmod(cfg.listen, 0o600)
        self.proxy = DockerProxy(cfg)


def healthcheck(listen: str) -> int:
    """0 when the proxy answers /_ping with Docker's 200."""
    try:
        with _unix_socket(parse_listen(listen), 3) as sock:
            sock.sendall(b"GET /_ping HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n")
            status_line = sock.recv(64).split(b"\r\n", 1)[0]
        return 0 if status_line.split(b" ")[1:2] == [b"200"] else 1
    except (OSError, ValueError):
        return 1


def serve_in_thread(cfg: ProxyConfig, poll_interval: float = 0.5) -> DockerProxyServer:
    server = DockerProxyServer(cfg)
    threading.Thread(target=server.serve_forever, args=(poll_interval,), daemon=True,
                     name="docker-proxy").start()
    logger.info("docker proxy on %s (targets: %s)", cfg.listen,
                ", ".join([f"{p}*" for p in cfg.target_prefixes] + list(cfg.target_names)))
    return server


def main(argv: Iterable[str] = ()) -> int:
    logging.basicConfig(level=os.environ.get("AIDA_RUNNER_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%dT%H:%M:%S")
    if list(argv) == ["--healthcheck"]:
        return healthcheck(os.environ.get("AIDA_DOCKER_PROXY_LISTEN") or DEFAULT_LISTEN)
    try:
        cfg = ProxyConfig.from_env()
    except ConfigError as exc:
        for line in str(exc).splitlines():
            logger.error("%s", line)
        return 2
    server = DockerProxyServer(cfg)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    logger.info("docker proxy on %s", cfg.listen)
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
