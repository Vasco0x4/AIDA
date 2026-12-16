"""
aida-docker-proxy (runner/aida_docker_proxy.py) against a fake Docker Engine
on a Unix socket: what the backend may do, and everything it may not.

    python -m pytest runner/tests/test_docker_proxy.py
"""
import http.client
import json
import os
import shutil
import socket
import socketserver
import tempfile
import threading
import time

import pytest

import aida_docker_proxy as proxy
from aida_docker_proxy import ProxyConfig

PENTEST = {"Id": "a" * 64, "Name": "/aida-pentest", "Config": {"Labels": {}},
           "Mounts": [{"Type": "bind", "Source": "/home/alice/.aida/workspaces",
                       "Destination": "/workspace"}]}
AGENT = {"Id": "b" * 64, "Name": "/aida-agent-3",
         "Config": {"Labels": {"aida.sandbox": "3", "aida.runner": "1"}}, "Mounts": []}
EXEGOL = {"Id": "c" * 64, "Name": "/exegol-default", "Config": {"Labels": {}}, "Mounts": []}
RUNNER = {"Id": "d" * 64, "Name": "/aida_runner", "Config": {"Labels": {}},
          "Mounts": [{"Type": "bind", "Source": "/var/run/docker.sock",
                      "Destination": "/var/run/docker.sock"}]}
SOCKET_HOLDER = {"Id": "e" * 64, "Name": "/aida-sneaky", "Config": {"Labels": {}},
                 "Mounts": [{"Type": "bind", "Source": "/run/docker.sock",
                             "Destination": "/tmp/d.sock"}]}
HOST_ROOT = {"Id": "f" * 64, "Name": "/aida-hostroot", "Config": {"Labels": {}},
             "Mounts": [{"Type": "bind", "Source": "/", "Destination": "/host"}]}
CONTAINERS = [PENTEST, AGENT, EXEGOL, RUNNER, SOCKET_HOLDER, HOST_ROOT]


class FakeEngine(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Records every request; attaches echo stdin back, upper-cased."""
    daemon_threads = True

    def __init__(self, path):
        super().__init__(path, _EngineHandler)
        self.requests = []          # (method, target, headers, body)
        self.execs = {}             # id -> {"container", "body", "started"}
        self.n = 0


class _EngineHandler(socketserver.StreamRequestHandler):
    def handle(self):
        server: FakeEngine = self.server
        while True:
            line = self.rfile.readline()
            if not line:
                return
            method, target, _ = line.decode().split(" ", 2)
            headers = {}
            while True:
                h = self.rfile.readline().decode()
                if h in ("\r\n", ""):
                    break
                k, _, v = h.partition(":")
                headers[k.strip().lower()] = v.strip()
            body = self.rfile.read(int(headers.get("content-length", 0) or 0))
            server.requests.append((method, target, headers, body))
            path = target.split("?", 1)[0]
            if not self._route(method, path, headers, body):
                return
            if headers.get("connection", "").lower() == "close":
                return

    def _send(self, status, payload=None, extra_headers=()):
        body = b"" if payload is None else json.dumps(payload).encode()
        head = [f"HTTP/1.1 {status} X", "Content-Type: application/json",
                f"Content-Length: {len(body)}", "Api-Version: 1.47", *extra_headers]
        self.wfile.write(("\r\n".join(head) + "\r\n\r\n").encode() + body)
        self.wfile.flush()

    def _route(self, method, path, headers, body):
        server: FakeEngine = self.server
        parts = path.split("/")
        if path.endswith("/_ping"):
            self.wfile.write(b"HTTP/1.1 200 OK\r\nApi-Version: 1.47\r\nOstype: linux\r\n"
                             b"Content-Length: 2\r\nContent-Type: text/plain\r\n\r\n"
                             + (b"" if method == "HEAD" else b"OK"))
            return True
        if path.endswith("/containers/json"):
            self._send(200, [{"Names": [c["Name"]], "Id": c["Id"]} for c in CONTAINERS])
            return True
        if len(parts) == 5 and parts[2] == "containers":
            ref, action = parts[3], parts[4]
            found = next((c for c in CONTAINERS
                          if ref in (c["Id"], c["Name"].lstrip("/"))), None)
            if found is None:
                self._send(404, {"message": f"No such container: {ref}"})
                return True
            if action == "json":
                self._send(200, found)
            elif action == "start":
                self._send(204)
            elif action == "exec":
                server.n += 1
                exec_id = f"{server.n:064x}"
                server.execs[exec_id] = {"container": found["Id"], "body": json.loads(body),
                                         "started": False}
                self._send(201, {"Id": exec_id})
            else:
                self._send(404, {"message": "page not found"})
            return True
        if len(parts) == 5 and parts[2] == "exec":
            exec_id, action = parts[3], parts[4]
            info = server.execs.get(exec_id)
            if info is None:
                self._send(404, {"message": f"No such exec instance: {exec_id}"})
                return True
            if action == "json":
                self._send(200, {"ID": exec_id, "ExitCode": 0, "Running": False})
                return True
            if action == "resize":
                self._send(200)
                return True
            if info["started"]:
                # Like Docker: an error answer, and the connection stays open
                # (an Upgrade isn't "close"): what comes next is a new request.
                self._send(409, {"message": "exec already started"})
                return True
            info["started"] = True
            self.wfile.write(b"HTTP/1.1 101 UPGRADED\r\nContent-Type: "
                             b"application/vnd.docker.multiplexed-stream\r\n"
                             b"Connection: Upgrade\r\nUpgrade: tcp\r\n\r\n")
            self.wfile.flush()
            data = b""
            while True:
                chunk = self.rfile.read1(65536)
                if not chunk:
                    break
                data += chunk
            out = data.upper() or b"NO STDIN"
            self.wfile.write(b"\x01\x00\x00\x00" + len(out).to_bytes(4, "big") + out)
            self.wfile.flush()
            return False
        self._send(404, {"message": "page not found"})
        return True


@pytest.fixture
def sockdir():
    # AF_UNIX paths are short (104 bytes on macOS): not pytest's tmp_path.
    path = tempfile.mkdtemp(prefix="adp", dir="/tmp")
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def engine(sockdir):
    server = FakeEngine(os.path.join(sockdir, "docker.sock"))
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def cfg(sockdir, engine):
    return ProxyConfig(listen=os.path.join(sockdir, "proxy.sock"),
                       docker_socket=engine.server_address,
                       target_prefixes=("aida-", "exegol-"), target_names=("aida-pentest",))


@pytest.fixture
def server(cfg):
    srv = proxy.serve_in_thread(cfg, poll_interval=0.02)
    yield srv
    srv.shutdown()
    srv.server_close()


class _Conn(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("docker", timeout=10)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def call(server, method, target, body=None, headers=None):
    conn = _Conn(server.server_address)
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    hdrs = {"Content-Type": "application/json"} if data is not None else {}
    hdrs.update(headers or {})
    conn.request(method, target, body=data, headers=hdrs)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        payload = json.loads(raw) if raw else None
    except ValueError:
        payload = raw
    return resp.status, payload, resp


def raw_exchange(path, data, read_until_close=True):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(10)
    sock.connect(path)
    sock.sendall(data)
    out = b""
    while read_until_close:
        chunk = sock.recv(65536)
        if not chunk:
            break
        out += chunk
    sock.close()
    return out


EXEC_BODY = {"User": "", "Privileged": False, "Tty": False, "AttachStdin": True,
             "AttachStdout": True, "AttachStderr": True, "Detach": False, "DetachKeys": "",
             "Env": ["A=1"], "WorkingDir": "", "Cmd": ["bash", "-c", "id"]}


def create_exec(server, container="aida-pentest", body=None):
    status, payload, _ = call(server, "POST", f"/v1.47/containers/{container}/exec",
                              body or EXEC_BODY)
    assert status == 201, payload
    return payload["Id"]


# --- what the backend needs -------------------------------------------------------------------

def test_ping_get_and_head_keep_the_api_version(server, engine):
    status, payload, resp = call(server, "GET", "/_ping")
    assert status == 200 and payload == b"OK"
    assert resp.getheader("Api-Version") == "1.47"
    status, _, resp = call(server, "HEAD", "/_ping")
    assert status == 200 and resp.getheader("Api-Version") == "1.47"
    assert call(server, "GET", "/v1.47/_ping")[0] == 200


def test_list_passes_only_known_query_parameters(server, engine):
    status, payload, _ = call(server, "GET", "/v1.47/containers/json?all=1&filters=%7B%7D&x=y")
    assert status == 200 and len(payload) == len(CONTAINERS)
    target = engine.requests[-1][1]
    assert target.startswith("/v1.47/containers/json?") and "all=1" in target
    assert "x=y" not in target


@pytest.mark.parametrize("name", ["aida-pentest", "aida-agent-3", "exegol-default"])
def test_inspect_a_target(server, name):
    status, payload, _ = call(server, "GET", f"/v1.47/containers/{name}/json")
    assert status == 200 and payload["Name"] == f"/{name}"


def test_start_forwards_the_resolved_id_without_a_body(server, engine):
    status, _, _ = call(server, "POST", "/v1.47/containers/aida-pentest/start",
                        body={"HostConfig": {"Privileged": True}})
    assert status == 204
    method, target, headers, body = engine.requests[-1]
    assert (method, target) == ("POST", f"/v1.47/containers/{PENTEST['Id']}/start")
    assert body == b""


def test_exec_body_is_rebuilt_from_known_fields(server, engine):
    body = dict(EXEC_BODY, privileged=True, PRIVILEGED=True, CapAdd=["ALL"], Unknown=1)
    exec_id = create_exec(server, body=body)
    sent = json.loads(engine.requests[-1][3])
    assert set(sent) == set(EXEC_BODY) and sent["Privileged"] is False
    assert engine.requests[-1][1] == f"/v1.47/containers/{PENTEST['Id']}/exec"
    assert engine.execs[exec_id]["body"] == sent


def test_attached_exec_relays_stdin_and_its_end(server, engine):
    exec_id = create_exec(server)
    start = json.dumps({"Detach": False, "Tty": False}).encode()
    request = (f"POST /v1.47/exec/{exec_id}/start HTTP/1.1\r\nHost: docker\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(start)}\r\n"
               "Connection: Upgrade\r\nUpgrade: tcp\r\n\r\n").encode() + start
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(10)
    sock.connect(server.server_address)
    sock.sendall(request)
    head = b""
    while b"\r\n\r\n" not in head:
        head += sock.recv(1)
    assert head.startswith(b"HTTP/1.1 101")
    payload = b"print('hello')\n" * 20000        # ~300 KB of stdin
    sock.sendall(payload)
    sock.shutdown(socket.SHUT_WR)                # end of stdin, as `docker exec -i`
    out = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        out += chunk
    sock.close()
    assert out[:4] == b"\x01\x00\x00\x00"
    assert out[8:] == payload.upper()
    status, payload, _ = call(server, "GET", f"/v1.47/exec/{exec_id}/json")
    assert status == 200 and payload["ExitCode"] == 0
    assert call(server, "POST", f"/v1.47/exec/{exec_id}/resize?h=24&w=80")[0] == 200


def _attach(path, exec_id, stdin=b"", upgrade=True, extra=b""):
    start = json.dumps({"Detach": False, "Tty": False}).encode()
    head = (f"POST /v1.47/exec/{exec_id}/start HTTP/1.1\r\nHost: docker\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(start)}\r\n")
    head += "Connection: Upgrade\r\nUpgrade: tcp\r\n\r\n" if upgrade else "\r\n"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(10)
    sock.connect(path)
    sock.sendall(head.encode() + start + extra)
    if stdin:
        sock.sendall(stdin)
    sock.shutdown(socket.SHUT_WR)
    out = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        out += chunk
    sock.close()
    return out


def test_bytes_after_a_docker_error_are_never_relayed(server, engine):
    """Docker answers an error without closing: what follows would be a new
    request to the daemon (request smuggling). The proxy stops there."""
    exec_id = create_exec(server)
    assert _attach(server.server_address, exec_id).startswith(b"HTTP/1.1 101")
    smuggled = (b"POST /v1.47/containers/create HTTP/1.1\r\nHost: docker\r\n"
                b"Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}")
    out = _attach(server.server_address, exec_id, extra=smuggled, stdin=smuggled)
    assert out.split(b"\r\n", 1)[0].split(b" ")[1] == b"409"
    time.sleep(0.2)
    assert not any("/containers/create" in r[1] for r in engine.requests)


def test_attach_without_upgrade_is_relayed_too(server, engine):
    exec_id = create_exec(server)
    out = _attach(server.server_address, exec_id, stdin=b"abc", upgrade=False)
    assert out.endswith(b"ABC")
    assert engine.requests[-1][2]["connection"] == "close"


# --- what it may not do ---------------------------------------------------------------------

@pytest.mark.parametrize("method,target", [
    ("POST", "/v1.47/containers/create"),
    ("POST", "/v1.47/containers/create?name=aida-pentest"),
    ("DELETE", "/v1.47/containers/aida-pentest"),
    ("PUT", "/v1.47/containers/aida-pentest/archive?path=/tmp"),
    ("HEAD", "/v1.47/containers/aida-pentest/archive?path=/tmp"),
    ("POST", "/v1.47/containers/aida-pentest/update"),
    ("POST", "/v1.47/containers/aida-pentest/kill"),
    ("POST", "/v1.47/containers/aida-pentest/attach"),
    ("GET", "/v1.47/containers/aida-pentest/logs"),
    ("POST", "/v1.47/images/create?fromImage=alpine"),
    ("GET", "/v1.47/images/json"),
    ("POST", "/v1.47/volumes/create"),
    ("POST", "/v1.47/networks/create"),
    ("GET", "/v1.47/info"),
    ("GET", "/v1.47/version"),
    ("GET", "/v1.47/events"),
    ("POST", "/v1.47/build"),
    ("POST", "/session"),
    ("GET", "/containers/json"),                      # no API version
    ("GET", "/v1.47/containers/aida-pentest/../aida_runner/json"),
    ("GET", "/v1.47/containers/aida%2Dpentest/json"),
    ("GET", "/v1.47//containers/json"),
    ("POST", "/v1.47/containers/json"),
    ("GET", "/v1.47/exec/" + "0" * 63 + "/json"),
])
def test_everything_else_is_refused_before_docker(server, engine, method, target):
    status, payload, _ = call(server, method, target, body={} if method in ("POST", "PUT") else None)
    assert status == 403
    if method != "HEAD":
        assert "aida-docker-proxy" in payload["message"]
    assert engine.requests == []


def test_old_api_versions_are_refused(server, engine):
    status, payload, _ = call(server, "POST", "/v1.23/containers/aida-pentest/start")
    assert status == 400 and engine.requests == []


@pytest.mark.parametrize("container,reason", [
    (RUNNER, "is not a pentest or agent container"),
    (SOCKET_HOLDER, "mounts /run/docker.sock"),
    (HOST_ROOT, "mounts /"),
])
@pytest.mark.parametrize("action", ["inspect", "start", "exec"])
def test_infrastructure_containers_are_off_limits(server, engine, container, reason, action):
    name = container["Name"].lstrip("/")
    if action == "inspect":
        status, payload, _ = call(server, "GET", f"/v1.47/containers/{name}/json")
    elif action == "start":
        status, payload, _ = call(server, "POST", f"/v1.47/containers/{name}/start")
    else:
        status, payload, _ = call(server, "POST", f"/v1.47/containers/{name}/exec", EXEC_BODY)
    assert status == 403 and reason in payload["message"]
    # Only the inspect used to check the target reached Docker.
    assert [(m, t.split("?")[0]) for m, t, _, _ in engine.requests] == [
        ("GET", f"/v1.47/containers/{name}/json")]


def test_a_target_by_id_is_checked_like_by_name(server, engine):
    status, payload, _ = call(server, "POST", f"/v1.47/containers/{RUNNER['Id']}/exec", EXEC_BODY)
    assert status == 403
    assert create_exec(server, container=PENTEST["Id"])


def test_agent_containers_are_started_by_the_runner_only(server, engine):
    status, payload, _ = call(server, "POST", "/v1.47/containers/aida-agent-3/start")
    assert status == 403 and "aida-runner starts it" in payload["message"]
    assert create_exec(server, container="aida-agent-3")


def test_unknown_container_gets_dockers_404(server):
    status, payload, _ = call(server, "GET", "/v1.47/containers/aida-nope/json")
    assert status == 404 and "No such container" in payload["message"]


def test_privileged_exec_is_refused(server, engine):
    status, payload, _ = call(server, "POST", "/v1.47/containers/aida-pentest/exec",
                              dict(EXEC_BODY, Privileged=True))
    assert status == 403 and "privileged" in payload["message"]
    assert engine.execs == {}


@pytest.mark.parametrize("user", ["root", "0", "0:0", "root:aida", "nobody"])
def test_agent_containers_only_exec_as_their_own_user(server, engine, user):
    status, payload, _ = call(server, "POST", "/v1.47/containers/aida-agent-3/exec",
                              dict(EXEC_BODY, User=user))
    assert status == 403 and "its own user" in payload["message"]
    assert engine.execs == {}
    assert create_exec(server, container="aida-agent-3", body=dict(EXEC_BODY, User="aida"))
    # The pentest container keeps its root user (it has no sandbox label).
    assert create_exec(server, body=dict(EXEC_BODY, User="root"))


@pytest.mark.parametrize("body", [
    b'{"Cmd": ["id"], "Cmd": ["sh"]}',               # duplicate key
    b'{"Cmd": ["id"], "Privileged": 1}',             # not a bool
    b'{"Cmd": "id"}',
    b'{"Cmd": []}',
    b'{"Cmd": ["id"], "ConsoleSize": [1, 2, 3]}',
    b'{"Cmd": ["id"], "Tty": NaN}',
    b'["id"]',
    b'not json',
])
def test_malformed_exec_bodies_are_refused(server, engine, body):
    status, _, _ = call(server, "POST", "/v1.47/containers/aida-pentest/exec", body)
    assert status in (400, 403) and engine.execs == {}


def test_execs_not_created_here_are_unknown(server, engine):
    other = "9" * 64
    engine.execs[other] = {"container": RUNNER["Id"], "body": {}, "started": False}
    for method, target in [("GET", f"/v1.47/exec/{other}/json"),
                           ("POST", f"/v1.47/exec/{other}/resize?h=1&w=1"),
                           ("POST", f"/v1.47/exec/{other}/start")]:
        status, payload, _ = call(server, method, target, body={} if method == "POST" else None)
        assert status == 404 and "no such exec" in payload["message"]
    assert engine.requests == []


def test_exec_start_body_is_rebuilt(server, engine):
    exec_id = create_exec(server)
    start = json.dumps({"Detach": False, "Tty": False, "privileged": True, "X": 1}).encode()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(10)
    sock.connect(server.server_address)
    sock.sendall((f"POST /v1.47/exec/{exec_id}/start HTTP/1.1\r\nHost: docker\r\n"
                  f"Content-Length: {len(start)}\r\nUpgrade: tcp\r\n"
                  "Connection: Upgrade\r\n\r\n").encode() + start)
    sock.shutdown(socket.SHUT_WR)
    while sock.recv(65536):
        pass
    sock.close()
    method, target, _, body = engine.requests[-1]
    assert target == f"/v1.47/exec/{exec_id}/start"
    assert json.loads(body) == {"Detach": False, "Tty": False}


def test_streamed_body_is_refused_after_the_route(server, engine):
    """docker cp streams a tar (chunked): refused as a route, not for its framing."""
    out = raw_exchange(server.server_address,
                       b"PUT /v1.47/containers/aida-pentest/archive?path=/tmp HTTP/1.1\r\n"
                       b"Transfer-Encoding: chunked\r\n\r\n")
    assert out.split(b" ", 2)[1] == b"403" and b"is not allowed" in out
    assert engine.requests == []


@pytest.mark.parametrize("head", [
    b"POST /v1.47/containers/aida-pentest/exec HTTP/1.1\r\nHost: docker\r\n"
    b"Transfer-Encoding: chunked\r\n\r\n",
    b"GET /_ping HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n",
    b"GET /_ping HTTP/1.1\r\n Folded: header\r\n\r\n",
    b"GET /_ping HTTP/2.0\r\n\r\n",
    b"GET  /_ping HTTP/1.1\r\n\r\n",
])
def test_malformed_requests_are_refused(server, engine, head):
    out = raw_exchange(server.server_address, head)
    assert out.split(b" ", 2)[1] in (b"400", b"411") and engine.requests == []


def test_oversized_body_is_refused(server, engine):
    out = raw_exchange(server.server_address,
                       b"POST /v1.47/containers/aida-pentest/exec HTTP/1.1\r\n"
                       b"Content-Length: 99999999\r\n\r\n")
    assert out.split(b" ", 2)[1] == b"413" and engine.requests == []


def test_socket_is_private(server, cfg):
    assert oct(os.stat(cfg.listen).st_mode & 0o777) == "0o600"


def test_healthcheck(server, cfg):
    assert proxy.healthcheck(f"unix:{cfg.listen}") == 0
    assert proxy.healthcheck("unix:/tmp/no-such-aida-proxy.sock") == 1


# --- configuration ------------------------------------------------------------------------------

def test_config_follows_the_backend_variables():
    cfg = ProxyConfig.from_env({"CONTAINER_PREFIX_FILTER": "aidasec-, Exegol-",
                                "DEFAULT_CONTAINER_NAME": "kali"})
    assert cfg.target_prefixes == ("aidasec-", "exegol-")
    assert cfg.target_names == ("kali",)
    assert cfg.listen == "/run/aida-runner/docker.sock"
    defaults = ProxyConfig.from_env({})
    assert defaults.target_prefixes == ("aida-", "exegol-")
    assert defaults.target_names == ("aida-pentest",)


@pytest.mark.parametrize("env", [
    {"AIDA_DOCKER_PROXY_LISTEN": "tcp://0.0.0.0:2375"},
    {"AIDA_DOCKER_PROXY_LISTEN": "0.0.0.0:2375"},
    {"CONTAINER_PREFIX_FILTER": "../x"},
    {"CONTAINER_PREFIX_FILTER": "", "DEFAULT_CONTAINER_NAME": ""},
])
def test_bad_config(env):
    with pytest.raises(proxy.ConfigError):
        ProxyConfig.from_env(env)


def test_exec_registry_forgets_the_oldest():
    reg = proxy.ExecRegistry(limit=2)
    for i in range(3):
        reg.add(f"{i}", "c")
    assert reg.container("0") is None and reg.container("2") == "c"


def test_runner_healthcheck_covers_the_proxy(server, cfg, sockdir, monkeypatch):
    import aida_runner

    class Healthz(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.recv(1024)
            self.request.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 0\r\n\r\n")

    runner_sock = os.path.join(sockdir, "runner.sock")
    healthz = socketserver.UnixStreamServer(runner_sock, Healthz)
    threading.Thread(target=healthz.serve_forever, args=(0.02,), daemon=True).start()
    try:
        monkeypatch.setenv("AIDA_RUNNER_LISTEN", f"unix:{runner_sock}")
        monkeypatch.delenv("AIDA_DOCKER_PROXY_LISTEN", raising=False)
        assert aida_runner.healthcheck_all() == 0
        monkeypatch.setenv("AIDA_DOCKER_PROXY_LISTEN", f"unix:{cfg.listen}")
        assert aida_runner.healthcheck_all() == 0
        monkeypatch.setenv("AIDA_DOCKER_PROXY_LISTEN", f"unix:{sockdir}/missing.sock")
        assert aida_runner.healthcheck_all() == 1
    finally:
        healthz.shutdown()
        healthz.server_close()
