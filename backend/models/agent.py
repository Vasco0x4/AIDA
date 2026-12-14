"""
Agent sessions: Claude Code runs each one in the terminal (`aida run`), in its
own tmux session in the assessment's agent container.

agent_sessions has one row per Claude Code session (its id is Claude Code's
session id), so `aida run --session` resumes it. Databases from the web
console keep its agent_events, agent_tool_checks and agent_workers tables;
nothing reads or writes them any more.
"""
from sqlalchemy import (
    Column, DateTime, ForeignKey, Integer, String,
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
    # terminal (its tmux session is open) | ended; older rows may hold the web
    # console's states (idle, running...), read as ended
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
