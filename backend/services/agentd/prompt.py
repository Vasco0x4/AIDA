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
PREPROMPT_CHATBOT_FILE = PROMPTS_DIR / "PrePrompt-Chatbot.txt"
WORKSPACE_SUBDIRS = ("recon", "exploits", "loot", "notes", "scripts", "context")


def base_prompt(methodology: Optional[str]) -> str:
    if methodology == "asvs" and PREPROMPT_ASVS_FILE.exists():
        return PREPROMPT_ASVS_FILE.read_text(encoding="utf-8")
    if methodology == "chatbot" and PREPROMPT_CHATBOT_FILE.exists():
        return PREPROMPT_CHATBOT_FILE.read_text(encoding="utf-8")
    return PREPROMPT_FILE.read_text(encoding="utf-8")


def workspace_path(assessment: Assessment) -> str:
    """Where the assessment's files are, in the pentest and agent containers alike."""
    if assessment.workspace_path:
        return assessment.workspace_path
    safe = assessment.name.replace(" ", "_")
    safe = "".join(c for c in safe if c.isalnum() or c in ("_", "-"))
    return f"{settings.CONTAINER_WORKSPACE_BASE}/{safe}"


def orchestration_section(max_workers: int, worker: str = "aida-worker") -> str:
    """How the lead splits the assessment into missions run by workers (agents.py)."""
    return f"""
## **Workers: split the assessment into missions**
You lead this assessment. For anything bigger than a quick check, work in waves:
1. Map the attack surface first, and record it in the assessment.
2. Split the work into **missions**: one target (an API, a host, a web app, a subdomain) or one area
   that deserves a deep look (the whole authentication flow, payments, file upload, the admin panel...).
3. Launch one worker per mission with the Agent tool (`subagent_type: "{worker}"`). Launch independent
   missions in the same message: they run in parallel, in the background, and you are told when each
   one ends (read its report then; meanwhile, answer the operator).
   Keep at most {max_workers} workers running at once: wait for a report before launching more.
4. Give each worker a brief: the mission (also its `description`: a few words that name it, such as
   "Auth flow - app.acme.test" or "API api.acme.test"), the scope and its limits, the objective, what is
   already known (recon, findings, credentials) and any constraint (no account lockout, no DoS...).
5. Read the reports, merge and deduplicate the findings in the assessment, then decide the next wave.
Don't launch a worker for a single command, and never give two workers the same mission. The operator
may also ask you to launch a worker on a given target or area.
"""


def build_system_prompt(assessment: Assessment, container: str,
                        base: Optional[str] = None, max_workers: Optional[int] = None) -> str:
    """``base`` replaces the default preprompt (aida run --preprompt FILE).

    With ``max_workers``, the lead also learns to split the work into
    missions run by workers in parallel (orchestration_section).
    """
    content = base if base is not None else base_prompt(assessment.methodology)
    name = assessment.name
    workers = orchestration_section(max_workers) if max_workers else ""
    return content + f"""

## **Assessment Loaded**

**{name}** (ID: {assessment.id}) - Container: {container}

You are running inside this assessment's dedicated container. Your own Bash and file tools,
and the AIDA `execute()` / `python_exec()` / `http_request()` tools, all run in this same
sandbox. The workspace is `{workspace_path(assessment)}` (your current directory).
There is no sudo: install missing Python tools with `pip install --user` (their commands
land in ~/.local/bin, already on PATH). System packages can't be installed: if a tool you
need is missing, say so instead of looking for a way around it.
Your Bash commands run without prompts in this sandbox and are logged in AIDA. The `execute()`,
`python_exec()` and `http_request()` tools follow AIDA's command approvals: when one is refused,
read the reason and adapt instead of retrying the same command.
The AIDA MCP server is bound to this assessment only (other assessments are not visible).
Other agent sessions may work on this assessment at the same time, in this same container:
read the findings again before you record one, and don't change files you didn't write.
Start by calling `load_assessment(name="{name}")` to read its scope, findings and history.
{workers}"""
