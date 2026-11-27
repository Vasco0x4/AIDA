"""A fake Docker Engine for the runner tests (see conftest.py)."""
import copy
import secrets

from aida_runner import Config, DockerError

AGENT_IMAGE = "vasco0x4/aida-agent:latest"
BACKEND = "aida_backend"
ROOT = "/home/alice/.aida/workspaces"
SECRET = "s" * 48


def agent_key() -> str:
    return "aida_sk_" + secrets.token_urlsafe(32)


class FakeDocker:
    """Just enough of the Engine API's behaviour for the runner."""

    def __init__(self):
        self.images = {}
        self.containers = {}
        self.networks = {}
        self.volumes = {}
        self.created = []        # (name, spec) of every container created
        self.execs = []          # (container name, cmd, user)
        self.exec_codes = {}     # cmd[0] -> exit code
        self.start_failures = 0  # fail the next N starts of an agent container
        self.helper_code = 0
        self.pulls = []
        self.pull_makes = None   # image config a pull "downloads"
        self._n = 0

    def _id(self) -> str:
        self._n += 1
        return f"{self._n:064x}"

    # images
    def add_image(self, ref=AGENT_IMAGE, sandbox="2", env=None, cmd=None):
        image = {
            "Id": f"sha256:{self._id()}",
            "Config": {
                "Labels": {"aida.sandbox": sandbox} if sandbox else {},
                "Env": env or ["PATH=/usr/local/bin:/usr/bin:/bin",
                               "CLAUDE_CONFIG_DIR=/home/aida/.claude", "NMAP_PRIVILEGED=1"],
                "Cmd": cmd or ["sleep", "infinity"],
                "Entrypoint": None,
                "User": "aida",
            },
        }
        self.images[ref] = image
        self.images[image["Id"]] = image
        return image

    def inspect_image(self, ref):
        return copy.deepcopy(self.images.get(ref))

    def pull(self, ref, timeout=1800.0):
        self.pulls.append(ref)
        if self.pull_makes is None:
            raise DockerError(404, f"pull access denied for {ref}")
        self.add_image(ref, **self.pull_makes)

    # containers
    def _find(self, name_or_id):
        if name_or_id in self.containers:
            return self.containers[name_or_id]
        for container in self.containers.values():
            if container["Id"] == name_or_id:
                return container
        return None

    def add_backend(self, running=True):
        self.containers[BACKEND] = {
            "Id": self._id(), "Name": f"/{BACKEND}", "Image": "sha256:backend",
            "Config": {"Labels": {}, "Env": []}, "HostConfig": {},
            "State": {"Running": running, "Status": "running" if running else "exited"},
        }

    def inspect_container(self, name):
        return copy.deepcopy(self._find(name))

    def list_containers(self, filters):
        rows = []
        for name, container in self.containers.items():
            labels = container["Config"].get("Labels") or {}
            ok = all(labels.get(f.partition("=")[0]) == f.partition("=")[2]
                     for f in filters.get("label", []))
            for volume in filters.get("volume", []):
                ok = ok and any(m.get("Name") == volume for m in container.get("Mounts", []))
            if ok:
                rows.append({"Id": container["Id"], "Names": [f"/{name}"]})
        return rows

    def create_container(self, name, spec):
        if name in self.containers:
            raise DockerError(409, f"Conflict. The container name \"/{name}\" is already in use")
        image = self.images.get(spec["Image"])
        if image is None:
            raise DockerError(404, f"No such image: {spec['Image']}")
        env = dict(e.split("=", 1) for e in image["Config"]["Env"])
        env.update(dict(e.split("=", 1) for e in spec.get("Env", [])))
        host = copy.deepcopy(spec.get("HostConfig") or {})
        self.containers[name] = {
            "Id": self._id(), "Name": f"/{name}", "Created": "2026-11-27T17:02:03.123456789Z",
            "Image": image["Id"],
            "Config": {
                "Image": spec["Image"], "Env": [f"{k}={v}" for k, v in env.items()],
                "Labels": dict(spec.get("Labels") or {}),
                "Cmd": spec.get("Cmd") or image["Config"]["Cmd"],
                "Entrypoint": spec.get("Entrypoint") or image["Config"]["Entrypoint"],
                "User": spec.get("User", ""), "WorkingDir": spec.get("WorkingDir", ""),
            },
            "HostConfig": host,
            "Mounts": [{"Type": m["Type"], "Name": m["Source"], "Destination": m["Target"]}
                       for m in host.get("Mounts", [])],
            "State": {"Running": False, "Status": "created"},
        }
        self.created.append((name, copy.deepcopy(spec)))
        return self.containers[name]["Id"]

    def start(self, container_id):
        container = self._find(container_id)
        if container is None:
            raise DockerError(404, "No such container")
        is_helper = (container["Config"]["Labels"].get("aida.role") == "agent-helper")
        if not is_helper and self.start_failures:
            self.start_failures -= 1
            raise DockerError(500, "cannot access path /var/lib/docker/volumes/x/_data/y: "
                                   "no such file or directory")
        container["State"] = {"Running": not is_helper, "Status": "running"}

    def stop(self, container_id, timeout=10):
        self._find(container_id)["State"] = {"Running": False, "Status": "exited"}

    def remove_container(self, container_id):
        container = self._find(container_id)
        if container is not None:
            del self.containers[container["Name"].lstrip("/")]

    def wait(self, container_id, timeout):
        return self.helper_code

    def logs(self, container_id):
        return "mkdir: cannot create directory: File exists\n"

    def exec(self, container_id, cmd, user, timeout=60.0):
        self.execs.append((self._find(container_id)["Name"].lstrip("/"), list(cmd), user))
        return self.exec_codes.get(cmd[0], 0), ""

    def info(self):
        return {"NCPU": 8}

    # networks
    def inspect_network(self, name):
        for network in self.networks.values():
            if name in (network["Name"], network["Id"]):
                return copy.deepcopy(network)
        return None

    def list_networks(self, filters):
        return [{"Id": n["Id"], "Name": n["Name"]} for n in self.networks.values()
                if all(n["Labels"].get(f.partition("=")[0]) == f.partition("=")[2]
                       for f in filters.get("label", []))]

    def create_network(self, name, labels):
        if name in self.networks:
            raise DockerError(409, "network already exists")
        self.networks[name] = {"Id": self._id(), "Name": name, "Driver": "bridge",
                               "Labels": dict(labels), "Containers": {}, "Aliases": {}}

    def connect_network(self, network, container, aliases, gw_priority=None):
        net = next(n for n in self.networks.values() if network in (n["Name"], n["Id"]))
        target = self._find(container)
        if target["Id"] in net["Containers"]:
            raise DockerError(403, f"endpoint with name {container} already exists in network")
        net["Containers"][target["Id"]] = {"Name": container}
        net["Aliases"][container] = list(aliases)
        net.setdefault("GwPriority", {})[container] = gw_priority

    def disconnect_network(self, network, container):
        net = next(n for n in self.networks.values() if network in (n["Name"], n["Id"]))
        target = self._find(container)
        if target is not None:
            net["Containers"].pop(target["Id"], None)

    def remove_network(self, network):
        net = next(n for n in self.networks.values() if network in (n["Name"], n["Id"]))
        del self.networks[net["Name"]]

    # volumes
    def inspect_volume(self, name):
        return copy.deepcopy(self.volumes.get(name))

    def create_volume(self, name, labels, driver_opts=None):
        self.volumes.setdefault(name, {"Name": name, "Driver": "local", "Labels": dict(labels),
                                       "Options": dict(driver_opts or {})})

    def remove_volume(self, name):
        self.volumes.pop(name, None)


def make_config(**overrides) -> Config:
    env = {
        "AIDA_RUNNER_SECRET": SECRET,
        "AIDA_RUNNER_WORKSPACES_ROOT": ROOT,
        "AIDA_AGENT_IMAGE": AGENT_IMAGE,
        "AIDA_BACKEND_CONTAINER": BACKEND,
        "AIDA_RUNNER_PULL": "never",
    }
    env.update(overrides)
    return Config.from_env(env)
