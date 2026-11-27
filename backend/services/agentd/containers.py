"""
The assessment's agent container, as the session routes need it.

aida-runner (phase 1b) is the only component allowed to create agent
containers. Its client plugs in here with ``set_agent_containers()``; the
session code only calls this interface:

    status(assessment_id)           -> ContainerStatus  (absent | stopped | running)
    ensure(assessment_id, user_id)  -> ContainerStatus  (create or start; ContainerUnavailable)
    kill_terminal(assessment_id)    -> None             (kill the `aida` tmux session)

``user_id`` is the admin starting the session: the runner mints the
container's MCP key in their name.

Until the runner is there, ``DockerAgentContainers`` covers what the backend
may already do through the Docker socket proxy (inspect, start, exec): it
starts a stopped container and kills the terminal's tmux session, but it
cannot create one (`aida run <assessment>` does).
"""
import json
from dataclasses import asdict, dataclass
from typing import Optional

from config import settings
from utils.logger import get_logger
from utils.subprocess_runner import run_subprocess

logger = get_logger(__name__)

AGENT_USER = "aida"
TMUX_SESSION = "aida"


class ContainerUnavailable(Exception):
    """The container can't be created or started (runner down, refused...)."""


@dataclass
class ContainerStatus:
    state: str  # absent | stopped | running
    name: str
    image: Optional[str] = None
    sandbox: Optional[str] = None
    created_at: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


def container_name(assessment_id: int) -> str:
    return f"{settings.AGENT_CONTAINER_PREFIX}{assessment_id}"


class AgentContainers:
    """Interface. aida-runner's client implements it."""

    async def status(self, assessment_id: int) -> ContainerStatus:
        raise NotImplementedError

    async def ensure(self, assessment_id: int, user_id: Optional[int] = None) -> ContainerStatus:
        raise NotImplementedError

    async def kill_terminal(self, assessment_id: int) -> None:
        raise NotImplementedError


class DockerAgentContainers(AgentContainers):
    """Interim implementation over the docker CLI (inspect / start / exec)."""

    async def status(self, assessment_id: int) -> ContainerStatus:
        name = container_name(assessment_id)
        result = await run_subprocess(["docker", "inspect", "--type", "container", name], timeout=15)
        if result["status"] != "ok":
            raise ContainerUnavailable(f"docker inspect failed: {result['stderr']}")
        if not result["success"]:
            if "no such" in (result["stderr"] or "").lower():
                return ContainerStatus(state="absent", name=name)
            raise ContainerUnavailable(f"docker inspect failed: {result['stderr'][:500]}")
        try:
            info = json.loads(result["stdout"])[0]
        except (ValueError, IndexError, TypeError):
            raise ContainerUnavailable("docker inspect returned something unexpected")
        running = (info.get("State") or {}).get("Running")
        config = info.get("Config") or {}
        labels = config.get("Labels") or {}
        return ContainerStatus(
            state="running" if running else "stopped",
            name=name,
            image=config.get("Image"),
            sandbox=labels.get("aida.sandbox"),
            created_at=info.get("Created"),
        )

    async def ensure(self, assessment_id: int, user_id: Optional[int] = None) -> ContainerStatus:
        status = await self.status(assessment_id)
        if status.state == "running":
            return status
        if status.state == "absent":
            raise ContainerUnavailable(
                "This assessment has no agent container yet. Create it once with "
                "`aida run <assessment>` (aida-runner will do it from the web).")
        result = await run_subprocess(["docker", "start", status.name], timeout=60)
        if not result["success"]:
            raise ContainerUnavailable(f"could not start {status.name}: {result['stderr'][:500]}")
        logger.info("agent container started", assessment_id=assessment_id, container=status.name)
        return await self.status(assessment_id)

    async def kill_terminal(self, assessment_id: int) -> None:
        name = container_name(assessment_id)
        result = await run_subprocess(
            ["docker", "exec", "-u", AGENT_USER, name, "tmux", "kill-session", "-t", TMUX_SESSION],
            timeout=15,
        )
        stderr = (result.get("stderr") or "").lower()
        if not result["success"] and "can't find session" not in stderr \
                and "no server running" not in stderr and "error connecting" not in stderr:
            raise ContainerUnavailable(f"could not stop the terminal session: {result['stderr'][:500]}")


_containers: AgentContainers = DockerAgentContainers()


def get_agent_containers() -> AgentContainers:
    return _containers


def set_agent_containers(containers: AgentContainers) -> None:
    """Plug in another implementation (aida-runner's client, tests)."""
    global _containers
    _containers = containers
