"""
The name of an assessment's agent container.

aida-runner creates, starts and removes the containers (api/agent_container.py);
`aida run` asks for one, then runs Claude in it.
"""
from config import settings


def container_name(assessment_id: int) -> str:
    return f"{settings.AGENT_CONTAINER_PREFIX}{assessment_id}"
