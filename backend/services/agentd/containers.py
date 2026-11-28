"""
The assessment's agent container, as the session routes need it.

aida-runner (phase 1b) is the only component allowed to create agent
containers; the session code only calls this interface:

    status(assessment_id)           -> ContainerStatus  (absent | stopped | running)
    ensure(assessment_id, user_id)  -> ContainerStatus  (create or start)
    kill_terminal(assessment_id)    -> None             (kill the `aida` tmux session)

``RunnerAgentContainers`` goes through the agent container routes' own logic
(api/agent_container.py): the container's MCP key is minted for ``user_id``,
the admin starting the session, and a container the runner can't use as is
(made by the older `aida run`, revoked key...) is never replaced behind the
user's back: ``ensure`` fails with container_outdated (409), and the
container route's ?recreate=true replaces it.

Tests plug in another implementation with ``set_agent_containers()``.
"""
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from config import settings
from database import SessionLocal
from models.user import User
from utils.logger import get_logger

logger = get_logger(__name__)


class ContainerError(Exception):
    """The container can't be used: an error with the contract's codes."""

    def __init__(self, message: str, status: int = 503, code: str = "container_unavailable",
                 extra: Optional[dict] = None):
        super().__init__(message)
        self.message, self.status, self.code = message, status, code
        self.extra = extra or {}


class ContainerUnavailable(ContainerError):
    """Runner unreachable, or it refused to create or start the container."""


@dataclass
class ContainerStatus:
    state: str  # absent | stopped | running
    name: str
    image: Optional[str] = None
    sandbox: Optional[str] = None
    created_at: Optional[str] = None
    # Why the container must be recreated before the web agent can use it.
    outdated: Optional[str] = None
    extra: dict = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict:
        out = asdict(self)
        out.pop("extra")
        return out


def container_name(assessment_id: int) -> str:
    return f"{settings.AGENT_CONTAINER_PREFIX}{assessment_id}"


class AgentContainers:
    """Interface."""

    async def status(self, assessment_id: int) -> ContainerStatus:
        raise NotImplementedError

    async def ensure(self, assessment_id: int, user_id: Optional[int] = None) -> ContainerStatus:
        raise NotImplementedError

    async def kill_terminal(self, assessment_id: int) -> None:
        raise NotImplementedError


def _from_http(exc: HTTPException) -> ContainerError:
    detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
    extra = {k: v for k, v in detail.items() if k not in ("code", "message")}
    return ContainerError(str(detail.get("message") or "agent container error"),
                          status=exc.status_code,
                          code=str(detail.get("code") or "container_unavailable"), extra=extra)


def _status(view: dict) -> ContainerStatus:
    return ContainerStatus(
        state=view.get("state") or "absent",
        name=view.get("name") or "",
        image=view.get("image"),
        sandbox=view.get("sandbox"),
        created_at=view.get("created_at"),
        outdated=view.get("outdated"),
        extra=view,
    )


class RunnerAgentContainers(AgentContainers):
    """aida-runner, through the agent container routes' logic."""

    def __init__(self, runner_factory: Optional[Callable] = None):
        self._runner_factory = runner_factory

    def _runner(self):
        if self._runner_factory is not None:
            return self._runner_factory()
        from services.agent_runner import get_runner

        return get_runner()

    def _status_sync(self, assessment_id: int) -> ContainerStatus:
        from api import agent_container

        with SessionLocal() as db:
            try:
                return _status(agent_container.read_container(assessment_id, db=db,
                                                              runner=self._runner()))
            except HTTPException as exc:
                raise _from_http(exc) from None

    def _ensure_sync(self, assessment_id: int, user_id: Optional[int]) -> ContainerStatus:
        from api import agent_container

        with SessionLocal() as db:
            user = db.get(User, user_id) if user_id is not None else None
            if user is None or not user.is_active:
                raise ContainerUnavailable("Starting an agent container needs an active user.")
            try:
                view = agent_container.ensure_container(assessment_id, recreate=False,
                                                        current_user=user, db=db,
                                                        runner=self._runner())
            except HTTPException as exc:
                raise _from_http(exc) from None
        if view.get("created"):
            logger.info("Agent container created for a session", assessment_id=assessment_id,
                        container=view.get("name"))
        return _status(view)

    def _kill_terminal_sync(self, assessment_id: int) -> None:
        from services.agent_runner import RunnerError

        try:
            self._runner().kill_terminal(assessment_id)
        except RunnerError as exc:
            raise ContainerUnavailable(exc.message, extra={"reason": exc.code}) from None

    async def status(self, assessment_id: int) -> ContainerStatus:
        return await run_in_threadpool(self._status_sync, assessment_id)

    async def ensure(self, assessment_id: int, user_id: Optional[int] = None) -> ContainerStatus:
        return await run_in_threadpool(self._ensure_sync, assessment_id, user_id)

    async def kill_terminal(self, assessment_id: int) -> None:
        await run_in_threadpool(self._kill_terminal_sync, assessment_id)


_containers: AgentContainers = RunnerAgentContainers()


def get_agent_containers() -> AgentContainers:
    return _containers


def set_agent_containers(containers: AgentContainers) -> None:
    """Plug in another implementation (tests)."""
    global _containers
    _containers = containers
