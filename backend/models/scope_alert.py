"""
Out-of-scope alerts: an active tool of the agent (nmap, sqlmap, scan(),
http_request()...) targeted a host outside the assessment's scope.

AIDA only warns; nothing is blocked. One row per host and assessment: a host
the user dismissed is not reported to them again.
"""
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.sql import func

from database import Base


class ScopeAlert(Base):
    __tablename__ = "scope_alerts"
    __table_args__ = (UniqueConstraint("assessment_id", "host", name="uq_scope_alerts_host"),)

    id = Column(Integer, primary_key=True)
    assessment_id = Column(
        Integer, ForeignKey("assessments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    host = Column(String(255), nullable=False)    # example.com, 203.0.113.7, 203.0.113.0/24
    tool = Column(String(64), nullable=False)     # nmap, sqlmap, http_request...
    command = Column(Text, nullable=True)         # the first command that targeted it (clipped)
    source = Column(String(16), nullable=False, default="terminal")  # terminal (Bash) | mcp
    status = Column(String(16), nullable=False, default="open")      # open | dismissed | added
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    resolved_at = Column(DateTime(timezone=True), nullable=True)
