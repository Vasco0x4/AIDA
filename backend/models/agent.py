"""
Agent sessions run by aida-agentd in an assessment's agent container.

- agent_sessions: one row per Claude Code session (its id is Claude Code's
  session id), so a session can be resumed after a restart;
- agent_events: everything aida-agentd reports (messages, tool results,
  states, results, errors), in arrival order (``id``). ``event_uuid`` is the
  envelope id: aida-agentd resends its last events after a reconnection and
  the duplicates are dropped;
- agent_tool_checks: the approval of each Bash command of a web session
  (``tool.check``). The ones a human decides are linked to a pending command.

New tables are created by Base.metadata.create_all() (see database.init_db).
"""
from sqlalchemy import (
    BigInteger, Boolean, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func

from database import Base


class AgentSession(Base):
    __tablename__ = "agent_sessions"

    id = Column(String(64), primary_key=True)  # Claude Code's session id (UUID)
    assessment_id = Column(
        Integer, ForeignKey("assessments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # idle | starting | running | waiting_approval | interrupted | budget_reached
    # | error | ended | held_by_terminal (as last reported, or set by the backend)
    state = Column(String(32), nullable=False, default="starting")
    detail = Column(JSONB, nullable=True)
    model = Column(String(200), nullable=True)
    approval_mode = Column(String(20), nullable=False, default="settings")  # settings | ask_all
    max_turns = Column(Integer, nullable=True)
    # The gateway token of the web session (or of the terminal holding it).
    gateway_token_id = Column(
        Integer, ForeignKey("llm_gateway_tokens.id", ondelete="SET NULL"), nullable=True
    )
    created_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Several sessions per assessment: a name, a kind (pentest: a lead that
    # launches workers; free: a plain conversation), the session it started
    # as a copy of, and when it was archived (hidden from the lists).
    title = Column(String(200), nullable=True)
    kind = Column(String(20), nullable=False, default="pentest", server_default="pentest")
    forked_from = Column(String(64), nullable=True)
    archived_at = Column(DateTime(timezone=True), nullable=True)
    started_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    ended_at = Column(DateTime(timezone=True), nullable=True)


class AgentEvent(Base):
    __tablename__ = "agent_events"

    id = Column(BigInteger, primary_key=True)  # bigserial: the order of events
    event_uuid = Column(String(64), nullable=False, unique=True)
    assessment_id = Column(
        Integer, ForeignKey("assessments.id", ondelete="CASCADE"), nullable=False
    )
    session_id = Column(String(64), nullable=True)
    type = Column(String(40), nullable=False)
    data = Column(JSONB, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_agent_events_assessment_id_id", "assessment_id", "id"),
    )


class AgentToolCheck(Base):
    __tablename__ = "agent_tool_checks"

    check_id = Column(String(64), primary_key=True)
    assessment_id = Column(
        Integer, ForeignKey("assessments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id = Column(String(64), nullable=True)
    tool = Column(String(64), nullable=False)
    tool_use_id = Column(String(64), nullable=True)
    agent_id = Column(String(64), nullable=True)  # subagent
    command = Column(Text, nullable=True)
    pending_command_id = Column(
        Integer, ForeignKey("pending_commands.id", ondelete="SET NULL"), nullable=True, index=True
    )
    decision = Column(String(10), nullable=True)  # allow | deny (NULL: waiting)
    reason = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    decided_at = Column(DateTime(timezone=True), nullable=True)


class AgentWorker(Base):
    """A worker: a sub-agent the session's lead launched for one mission.

    Fed by the task_* events aida-agentd relays (services/agentd/workers.py).
    ``agent_id`` is Claude Code's task id, which is also the agent_id of the
    worker's tool checks, of its command-log entries and of its gateway
    calls (llm_usage.agent_id): commands and cost hang off it.
    """

    __tablename__ = "agent_workers"

    id = Column(BigInteger, primary_key=True)
    assessment_id = Column(
        Integer, ForeignKey("assessments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id = Column(String(64), nullable=False)
    agent_id = Column(String(64), nullable=False)
    tool_use_id = Column(String(64), nullable=True)  # the lead's Agent/Task call
    mission = Column(Text, nullable=False, default="")  # the launch's description
    # Claude Code runs it in the background: the lead's turn may end before it.
    background = Column(Boolean, nullable=False, default=False, server_default="false")
    status = Column(String(16), nullable=False, default="running")  # running | completed | failed | stopped
    activity = Column(Text, nullable=True)  # what it is doing now (task_progress)
    last_tool = Column(String(128), nullable=True)
    total_tokens = Column(BigInteger, nullable=False, default=0)
    tool_uses = Column(Integer, nullable=False, default=0)
    duration_ms = Column(BigInteger, nullable=False, default=0)
    summary = Column(Text, nullable=True)
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    ended_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("session_id", "agent_id", name="uq_agent_workers_session_agent"),
    )
