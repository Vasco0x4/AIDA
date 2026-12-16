"""
Out-of-scope alerts: warn, never block.

When an active tool of the agent targets a host outside the assessment's scope
(utils/scope_matcher.py decides), the agent is reminded at once (aida-hook's
additionalContext for its Bash commands, a line in the result of its MCP
tools) and the user gets one notice per host on the assessment's page, with
Add to scope and Dismiss.
"""
from datetime import datetime, timezone
from typing import List, Optional, Sequence, Tuple

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from models import Assessment, ScopeAlert
from utils.scope_matcher import Scope, build_scope, in_scope, out_of_scope, parse_target

MAX_COMMAND = 2000
MAX_HOST = 255

Hit = Tuple[str, str]  # (tool, host)


def assessment_scope(assessment: Assessment) -> Scope:
    return build_scope(assessment.scope, assessment.target_domains, assessment.ip_scopes)


def find_hits(assessment: Assessment, *, command: Optional[str] = None,
              url: Optional[str] = None, tool: Optional[str] = None) -> List[Hit]:
    """Out-of-scope targets of a shell command, or of a URL an MCP tool requested."""
    scope = assessment_scope(assessment)
    if command:
        return out_of_scope(command, scope)
    target = parse_target(url) if url else None
    if target is None or in_scope(target, scope):
        return []
    return [(tool or "http_request", target.text)]


def agent_notice(hits: Sequence[Hit]) -> Optional[str]:
    """What the agent is told, or None when every target is in scope."""
    hosts = list(dict.fromkeys(host for _, host in hits))
    if not hosts:
        return None
    if len(hosts) == 1:
        return (f"{hosts[0]} is outside this assessment's scope: don't continue against it "
                "unless the user adds it to the scope.")
    return (f"{', '.join(hosts)} are outside this assessment's scope: don't continue against "
            "them unless the user adds them to the scope.")


def serialize(alert: ScopeAlert) -> dict:
    return {
        "id": alert.id,
        "assessment_id": alert.assessment_id,
        "host": alert.host,
        "tool": alert.tool,
        "command": alert.command,
        "source": alert.source,
        "status": alert.status,
        "created_at": alert.created_at.isoformat() if alert.created_at else None,
        "resolved_at": alert.resolved_at.isoformat() if alert.resolved_at else None,
    }


def record(db: Session, assessment_id: int, hits: Sequence[Hit], command: Optional[str],
           source: str) -> List[dict]:
    """Store the hits; return the alerts that are new (one per host and assessment)."""
    new_ids = []
    for tool, host in hits:
        row_id = db.execute(
            insert(ScopeAlert)
            .values(assessment_id=assessment_id, host=host[:MAX_HOST], tool=tool[:64],
                    command=(command or "")[:MAX_COMMAND] or None, source=source, status="open")
            .on_conflict_do_nothing(constraint="uq_scope_alerts_host")
            .returning(ScopeAlert.id)
        ).scalar()
        if row_id is not None:
            new_ids.append(row_id)
    db.commit()
    return [serialize(db.get(ScopeAlert, row_id)) for row_id in new_ids]


def check(db: Session, assessment: Assessment, *, command: Optional[str] = None,
          url: Optional[str] = None, tool: Optional[str] = None,
          source: str = "terminal") -> Tuple[Optional[str], List[dict]]:
    """(the agent's notice or None, the new alerts to show the user)."""
    hits = find_hits(assessment, command=command, url=url, tool=tool)
    if not hits:
        return None, []
    return agent_notice(hits), record(db, assessment.id, hits, command or url, source)


def _resolve(alert: ScopeAlert, status: str) -> None:
    alert.status = status
    alert.resolved_at = datetime.now(timezone.utc)


def dismiss(db: Session, alert: ScopeAlert) -> None:
    _resolve(alert, "dismissed")
    db.commit()


def add_to_scope(db: Session, assessment: Assessment, alert: ScopeAlert) -> Tuple[dict, List[int]]:
    """Add the alert's host to the scope (target_domains or ip_scopes).

    Returns (the assessment fields that changed, the ids of the alerts this
    resolves: this one and any other open alert the new scope now covers).
    """
    target = parse_target(alert.host)
    fields = {}
    if target is not None:
        column = "target_domains" if target.domain else "ip_scopes"
        current = list(getattr(assessment, column) or [])
        if alert.host not in current:
            # A new list: SQLAlchemy does not track in-place changes of an ARRAY.
            setattr(assessment, column, current + [alert.host])
            fields[column] = current + [alert.host]
    _resolve(alert, "added")
    resolved = [alert.id]
    scope = assessment_scope(assessment)
    others = (db.query(ScopeAlert)
              .filter(ScopeAlert.assessment_id == assessment.id, ScopeAlert.status == "open",
                      ScopeAlert.id != alert.id)
              .all())
    for other in others:
        if in_scope(other.host, scope):
            _resolve(other, "added")
            resolved.append(other.id)
    db.commit()
    return fields, resolved
