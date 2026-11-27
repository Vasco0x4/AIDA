"""
Approvals of the agent's Bash commands: tool.check -> pending_commands.

aida-agentd sends a ``tool.check`` for every Bash call of a web session. The
backend decides with AIDA's command settings (GET /command-settings):

- ``open``: allowed at once;
- ``closed``, or ``filter`` with a keyword in the command: a pending command
  (phase "agent", command_type "shell"), approved or rejected with the usual
  routes (/api/pending-commands/{id}/approve|reject) and the usual UI;
- the session's approval mode ``ask_all``: every command goes to a person.

The answer is a ``tool.decision``. A pending command not decided within its
timeout is denied with the reason ``timeout``. Approving one does not run it
here: the agent runs it in its own container once allowed, and aida-hook
logs it in Command History.

Every check is kept (agent_tool_checks): aida-agentd resends the checks still
waiting after a reconnection, and an already decided one gets its decision
again instead of a second approval card.
"""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from database import SessionLocal
from models import Assessment, PendingCommand
from models.agent import AgentSession, AgentToolCheck
from services.agentd.events import valid_id
from services.agentd.hub import hub
from utils.logger import get_logger
from websocket.manager import manager

logger = get_logger(__name__)

AGENT_PHASE = "agent"
MAX_COMMAND = 256 * 1024
CANCEL_REASONS = {
    "interrupted": "Agent session interrupted",
    "session_stopped": "Agent session stopped",
    "terminal_handoff": "Agent session handed over to the terminal",
    "replaced": "Agent session replaced by a new one",
}


def _utcnow_naive() -> datetime:
    # pending_commands uses naive UTC timestamps (datetime.utcnow()).
    return datetime.now(timezone.utc).replace(tzinfo=None)


def needs_approval(command: str, settings: dict, approval_mode: str) -> Tuple[bool, List[str]]:
    """Same rule as the MCP execute() tool, plus the session's ask_all mode."""
    if approval_mode == "ask_all":
        return True, []
    mode = settings.get("execution_mode", "open")
    if mode == "closed":
        return True, []
    if mode == "filter":
        lowered = command.lower()
        matched = [kw for kw in settings.get("filter_keywords", []) if kw.lower() in lowered]
        return bool(matched), matched
    return False, []


@dataclass
class Outcome:
    kind: str  # ignore | decided | pending
    check_id: str = ""
    session_id: Optional[str] = None
    decision: Optional[str] = None
    reason: Optional[str] = None
    pending_command_id: Optional[int] = None
    timeout_seconds: Optional[int] = None
    remaining: Optional[float] = None
    broadcast: Optional[dict] = None  # set for a new pending command
    extra: dict = field(default_factory=dict)


def _remaining(pending: PendingCommand, timeout: int) -> float:
    created = pending.created_at
    if created is None:
        return float(timeout)
    if created.tzinfo is not None:
        created = created.astimezone(timezone.utc).replace(tzinfo=None)
    return float(timeout) - (_utcnow_naive() - created).total_seconds()


def _register_check(assessment_id: int, env: dict) -> Outcome:
    from api.pending_commands import get_command_settings  # avoid an import cycle

    data = env.get("data") or {}
    check_id = data["check_id"]
    session_id = env.get("session_id") if valid_id(env.get("session_id")) else None
    with SessionLocal() as db:
        existing = db.get(AgentToolCheck, check_id)
        if existing is not None:
            if existing.assessment_id != assessment_id:
                logger.warning("tool.check id used by another assessment", assessment_id=assessment_id)
                return Outcome("ignore", check_id)
            if existing.decision:
                return Outcome("decided", check_id, existing.session_id, existing.decision,
                               existing.reason)
            pending = db.get(PendingCommand, existing.pending_command_id) \
                if existing.pending_command_id else None
            if pending is None:
                return Outcome("ignore", check_id)
            timeout = pending.timeout_seconds or 0
            return Outcome("pending", check_id, existing.session_id,
                           pending_command_id=pending.id, timeout_seconds=timeout,
                           remaining=_remaining(pending, timeout))

        tool = data.get("tool")
        tool_input = data.get("input") if isinstance(data.get("input"), dict) else {}
        command = tool_input.get("command")
        tool_use_id = data.get("tool_use_id") if valid_id(data.get("tool_use_id")) else None
        agent_id = data.get("agent_id") if valid_id(data.get("agent_id")) else None
        check = AgentToolCheck(check_id=check_id, assessment_id=assessment_id,
                               session_id=session_id, tool=str(tool)[:64], tool_use_id=tool_use_id,
                               agent_id=agent_id,
                               command=command[:MAX_COMMAND] if isinstance(command, str) else None)
        now = datetime.now(timezone.utc)
        if tool != "Bash" or not isinstance(command, str) or not command.strip():
            check.decision, check.reason, check.decided_at = "deny", "unsupported_tool", now
            db.add(check)
            db.commit()
            return Outcome("decided", check_id, session_id, "deny", "unsupported_tool")

        settings = get_command_settings(db)
        session = db.get(AgentSession, session_id) if session_id else None
        approval_mode = session.approval_mode if session is not None \
            and session.assessment_id == assessment_id else "settings"
        need, matched = needs_approval(command, settings, approval_mode)
        if not need:
            check.decision, check.decided_at = "allow", now
            check.reason = f"auto: {settings.get('execution_mode', 'open')} mode"
            db.add(check)
            db.commit()
            return Outcome("decided", check_id, session_id, "allow", None)

        assessment = db.get(Assessment, assessment_id)
        timeout = int(settings.get("timeout_seconds") or 30)
        pending = PendingCommand(
            assessment_id=assessment_id, command=command[:MAX_COMMAND], phase=AGENT_PHASE,
            command_type="shell", matched_keywords=matched, status="pending",
            timeout_seconds=timeout,
        )
        db.add(pending)
        db.flush()
        check.pending_command_id = pending.id
        db.add(check)
        db.commit()
        db.refresh(pending)
        broadcast = {
            "id": pending.id,
            "assessment_id": assessment_id,
            "command": pending.command,
            "matched_keywords": pending.matched_keywords,
            "assessment_name": assessment.name if assessment else None,
            "created_at": pending.created_at.isoformat() if pending.created_at else None,
            "timeout_seconds": pending.timeout_seconds,
            # Where it comes from, for the agent console.
            "source": "agent",
            "check_id": check_id,
            "session_id": session_id,
            "tool_use_id": tool_use_id,
            "approval_mode": approval_mode,
        }
        return Outcome("pending", check_id, session_id, pending_command_id=pending.id,
                       timeout_seconds=timeout, remaining=float(timeout), broadcast=broadcast)


def _expire_check(check_id: str) -> Optional[dict]:
    """Deny a check whose pending command was not decided in time."""
    with SessionLocal() as db:
        check = db.get(AgentToolCheck, check_id)
        if check is None or check.decision:
            return None
        pending = db.get(PendingCommand, check.pending_command_id) \
            if check.pending_command_id else None
        decision, reason, timed_out = "deny", "timeout", False
        if pending is not None:
            if pending.status == "pending":
                pending.status = "timeout"
                pending.resolved_at = _utcnow_naive()
                pending.rejection_reason = \
                    f"Auto-cancelled: exceeded {pending.timeout_seconds}s timeout"
                timed_out = True
            elif pending.status in ("approved", "executed"):
                decision, reason = "allow", None  # approved, decision not recorded yet
        check.decision, check.reason = decision, reason
        check.decided_at = datetime.now(timezone.utc)
        db.commit()
        return {"assessment_id": check.assessment_id, "session_id": check.session_id,
                "check_id": check_id, "decision": decision, "reason": reason,
                "pending_command_id": check.pending_command_id, "timed_out": timed_out}


def _decide_by_pending(pending_command_id: int, decision: str,
                       reason: Optional[str]) -> Optional[dict]:
    with SessionLocal() as db:
        check = (db.query(AgentToolCheck)
                 .filter(AgentToolCheck.pending_command_id == pending_command_id).first())
        if check is None or check.decision:
            return None
        check.decision, check.reason = decision, reason
        check.decided_at = datetime.now(timezone.utc)
        db.commit()
        return {"assessment_id": check.assessment_id, "session_id": check.session_id,
                "check_id": check.check_id, "decision": decision, "reason": reason}


def _is_agent_pending(pending_command_id: int) -> bool:
    with SessionLocal() as db:
        return db.query(AgentToolCheck.check_id).filter(
            AgentToolCheck.pending_command_id == pending_command_id).first() is not None


def _cancel_checks(assessment_id: int, session_id: Optional[str], reason: str) -> List[dict]:
    """Deny the undecided checks of a session (interrupt, stop, terminal)."""
    out = []
    with SessionLocal() as db:
        query = db.query(AgentToolCheck).filter(AgentToolCheck.assessment_id == assessment_id,
                                                AgentToolCheck.decision.is_(None))
        if session_id:
            query = query.filter(AgentToolCheck.session_id == session_id)
        now = datetime.now(timezone.utc)
        for check in query.all():
            check.decision, check.reason, check.decided_at = "deny", reason, now
            pending = db.get(PendingCommand, check.pending_command_id) \
                if check.pending_command_id else None
            rejected = False
            if pending is not None and pending.status == "pending":
                pending.status = "rejected"
                pending.resolved_by = "aida"
                pending.rejection_reason = CANCEL_REASONS.get(reason, f"Agent session: {reason}")
                pending.resolved_at = _utcnow_naive()
                rejected = True
            out.append({"check_id": check.check_id, "session_id": check.session_id,
                        "pending_command_id": check.pending_command_id, "rejected": rejected})
        db.commit()
    return out


def _undecided() -> List[Tuple[str, int, float]]:
    with SessionLocal() as db:
        rows = (db.query(AgentToolCheck, PendingCommand)
                .join(PendingCommand, PendingCommand.id == AgentToolCheck.pending_command_id)
                .filter(AgentToolCheck.decision.is_(None))
                .all())
        return [(c.check_id, c.assessment_id, _remaining(p, p.timeout_seconds or 0))
                for c, p in rows]


class ApprovalBridge:
    def __init__(self):
        self._timers: Dict[str, asyncio.Task] = {}

    # --- from aida-agentd -------------------------------------------------------

    async def on_check(self, assessment_id: int, env: dict) -> None:
        data = env.get("data") or {}
        check_id = data.get("check_id")
        if not valid_id(check_id):
            logger.warning("tool.check without a valid check_id", assessment_id=assessment_id)
            return
        try:
            outcome = await run_in_threadpool(_register_check, assessment_id, env)
        except IntegrityError:
            # The same check arrived twice at once (replay): use the first one.
            outcome = await run_in_threadpool(_register_check, assessment_id, env)
        if outcome.kind == "decided":
            await self._send(assessment_id, outcome.check_id, outcome.session_id,
                             outcome.decision, outcome.reason)
        elif outcome.kind == "pending":
            if outcome.broadcast is not None:
                await manager.broadcast({"type": "command_pending_approval",
                                         "data": outcome.broadcast})
                logger.info("Agent command waiting for approval", assessment_id=assessment_id,
                            pending_command_id=outcome.pending_command_id)
            await hub.send(assessment_id, "tool.pending", {
                "check_id": outcome.check_id,
                "pending_command_id": outcome.pending_command_id,
                "timeout_seconds": outcome.timeout_seconds,
            }, outcome.session_id)
            self._arm(outcome.check_id, max(0.0, outcome.remaining or 0.0))

    # --- from the pending-commands routes ---------------------------------------

    async def is_agent_command(self, pending_command_id: int) -> bool:
        return await run_in_threadpool(_is_agent_pending, pending_command_id)

    async def decide_pending(self, pending_command_id: int, decision: str,
                             reason: Optional[str] = None) -> bool:
        """A person approved or rejected an agent command: tell aida-agentd."""
        info = await run_in_threadpool(_decide_by_pending, pending_command_id, decision, reason)
        if info is None:
            return False
        self._disarm(info["check_id"])
        await self._send(info["assessment_id"], info["check_id"], info["session_id"],
                         decision, reason)
        return True

    # --- from the session routes --------------------------------------------------

    async def cancel_session(self, assessment_id: int, session_id: Optional[str],
                             reason: str) -> int:
        items = await run_in_threadpool(_cancel_checks, assessment_id, session_id, reason)
        for item in items:
            self._disarm(item["check_id"])
            if item["rejected"] and item["pending_command_id"]:
                event = {"type": "command_rejected",
                         "data": {"command_id": item["pending_command_id"],
                                  "assessment_id": assessment_id, "reason": reason}}
                await manager.broadcast(event, assessment_id=assessment_id)
            await self._send(assessment_id, item["check_id"], item["session_id"], "deny", reason)
        return len(items)

    # --- timeouts -------------------------------------------------------------------

    def _arm(self, check_id: str, delay: float) -> None:
        if check_id in self._timers and not self._timers[check_id].done():
            return
        self._timers[check_id] = asyncio.ensure_future(self._expire_later(check_id, delay))

    def _disarm(self, check_id: str) -> None:
        task = self._timers.pop(check_id, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _expire_later(self, check_id: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            info = await run_in_threadpool(_expire_check, check_id)
            if info is None:
                return
            if info["timed_out"]:
                await manager.broadcast({"type": "command_timeout",
                                         "data": {"command_id": info["pending_command_id"]}})
                logger.info("Agent command approval timed out",
                            assessment_id=info["assessment_id"],
                            pending_command_id=info["pending_command_id"])
            await self._send(info["assessment_id"], check_id, info["session_id"],
                             info["decision"], info["reason"])
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("approval timeout failed", check_id=check_id)
        finally:
            if self._timers.get(check_id) is asyncio.current_task():
                self._timers.pop(check_id, None)

    async def rearm(self) -> int:
        """After a restart: timers for the checks still waiting for a person."""
        items = await run_in_threadpool(_undecided)
        for check_id, _assessment_id, remaining in items:
            self._arm(check_id, max(0.0, remaining))
        return len(items)

    async def shutdown(self) -> None:
        for task in list(self._timers.values()):
            task.cancel()
        self._timers.clear()

    # --- to aida-agentd -------------------------------------------------------------

    async def _send(self, assessment_id: int, check_id: str, session_id: Optional[str],
                    decision: str, reason: Optional[str]) -> bool:
        data = {"check_id": check_id, "decision": decision}
        if reason:
            data["reason"] = reason
        # Not delivered when aida-agentd is offline: it resends the check when
        # it reconnects and gets the stored decision then.
        return await hub.send(assessment_id, "tool.decision", data, session_id)


approvals = ApprovalBridge()
