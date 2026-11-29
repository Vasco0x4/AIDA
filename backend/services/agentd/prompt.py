"""
System prompt of an agent running in an assessment's container.

Built by the backend for every session (web console and terminal): the base
prompt (prompts/PrePrompt.txt, or PrePrompt-ASVS.txt for an ASVS
assessment), then what the agent must know about its container. This used
to be aida.py's build_agent_preprompt().
"""
from pathlib import Path
from typing import Optional

from config import settings
from models.assessment import Assessment

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
PREPROMPT_FILE = PROMPTS_DIR / "PrePrompt.txt"
PREPROMPT_ASVS_FILE = PROMPTS_DIR / "PrePrompt-ASVS.txt"
WORKSPACE_SUBDIRS = ("recon", "exploits", "loot", "notes", "scripts", "context")


def base_prompt(methodology: Optional[str]) -> str:
    if methodology == "asvs" and PREPROMPT_ASVS_FILE.exists():
        return PREPROMPT_ASVS_FILE.read_text(encoding="utf-8")
    return PREPROMPT_FILE.read_text(encoding="utf-8")


def workspace_path(assessment: Assessment) -> str:
    """Where the assessment's files are, in the pentest and agent containers alike."""
    if assessment.workspace_path:
        return assessment.workspace_path
    safe = assessment.name.replace(" ", "_")
    safe = "".join(c for c in safe if c.isalnum() or c in ("_", "-"))
    return f"{settings.CONTAINER_WORKSPACE_BASE}/{safe}"


def build_system_prompt(assessment: Assessment, container: str,
                        base: Optional[str] = None) -> str:
    """``base`` replaces the default preprompt (aida run --preprompt FILE)."""
    content = base if base is not None else base_prompt(assessment.methodology)
    name = assessment.name
    return content + f"""

## **Assessment Loaded**

**{name}** (ID: {assessment.id}) - Container: {container}

You are running inside this assessment's dedicated container. Your own Bash and file tools,
and the AIDA `execute()` / `python_exec()` / `http_request()` tools, all run in this same
sandbox. The workspace is `{workspace_path(assessment)}` (your current directory).
There is no sudo: install missing Python tools with `pip install --user` (their commands
land in ~/.local/bin, already on PATH). System packages can't be installed: if a tool you
need is missing, say so instead of looking for a way around it.
Your Bash commands go through AIDA's command approvals: when one is refused, read the reason
and adapt instead of retrying the same command.
The AIDA MCP server is bound to this assessment only (other assessments are not visible).
Start by calling `load_assessment(name="{name}")` to read its scope, findings and history.
"""
