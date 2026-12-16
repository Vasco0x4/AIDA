"""
Execution backends — abstraction over "where does a command actually run".

AIDA runs commands inside the `aida-pentest` (or another configured) Docker
container via `docker exec`.

This module keeps the higher-level ContainerService away from the docker
details. Callers construct a backend via `get_execution_backend()` and the
service layer calls `exec_shell`, `exec_python`, and `ensure_workspace`.
"""
from .base import ExecResult, ExecutionBackend
from .container import ContainerExecutionBackend


def get_execution_backend(container_name: str = None) -> ExecutionBackend:
    """Build the execution backend for a pentest container.

    Args:
        container_name: Container to exec into; defaults to
            settings.DEFAULT_CONTAINER_NAME.

    Returns:
        Freshly constructed backend instance. Backends are cheap to build;
        instances hold no persistent state that needs sharing across
        requests, so we don't bother with a singleton.
    """
    from config import settings

    return ContainerExecutionBackend(
        container_name=container_name or settings.DEFAULT_CONTAINER_NAME,
    )


__all__ = [
    "ExecResult",
    "ExecutionBackend",
    "ContainerExecutionBackend",
    "get_execution_backend",
]
