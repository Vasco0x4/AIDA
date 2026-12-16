"""
Out-of-scope alerts of an assessment (see services/scope_alerts.py).

- GET  /assessments/{id}/scope-alerts                    open alerts (?status=all for every one)
- POST /assessments/{id}/scope-alerts/check              MCP tools (execute, scan, http_request)
                                                         ask before they run: {command} or {url, tool}
- POST /assessments/{id}/scope-alerts/{alert_id}/add-to-scope
- POST /assessments/{id}/scope-alerts/{alert_id}/dismiss
"""
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from database import get_db
from models import Assessment, ScopeAlert
from services import scope_alerts
from websocket.events import event_assessment_updated, event_scope_alert, event_scope_alert_resolved
from websocket.manager import manager

router = APIRouter(prefix="/assessments/{assessment_id}/scope-alerts", tags=["scope-alerts"])


class ScopeCheck(BaseModel):
    command: Optional[str] = Field(None, max_length=200_000)
    url: Optional[str] = Field(None, max_length=8192)
    tool: Optional[str] = Field(None, max_length=64)


def _assessment(db: Session, assessment_id: int) -> Assessment:
    assessment = db.get(Assessment, assessment_id)
    if assessment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assessment not found")
    return assessment


def _alert(db: Session, assessment_id: int, alert_id: int) -> ScopeAlert:
    alert = db.get(ScopeAlert, alert_id)
    if alert is None or alert.assessment_id != assessment_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alert not found")
    return alert


async def broadcast_new(assessment_id: int, alerts: List[dict]) -> None:
    for alert in alerts:
        await manager.broadcast(event_scope_alert(assessment_id, alert), assessment_id=assessment_id)


@router.get("")
def list_alerts(assessment_id: int, status_filter: str = Query("open", alias="status"),
                db: Session = Depends(get_db)) -> List[dict]:
    _assessment(db, assessment_id)
    query = db.query(ScopeAlert).filter(ScopeAlert.assessment_id == assessment_id)
    if status_filter != "all":
        query = query.filter(ScopeAlert.status == status_filter)
    return [scope_alerts.serialize(a) for a in query.order_by(ScopeAlert.id.desc()).limit(200)]


@router.post("/check")
async def check_targets(assessment_id: int, body: ScopeCheck, db: Session = Depends(get_db)) -> dict:
    """Out-of-scope targets of an MCP tool call; records them like aida-hook does for Bash."""
    assessment = _assessment(db, assessment_id)
    notice, new = scope_alerts.check(db, assessment, command=body.command, url=body.url,
                                     tool=body.tool, source="mcp")
    await broadcast_new(assessment_id, new)
    return {"notice": notice}


@router.post("/{alert_id}/add-to-scope")
async def add_to_scope(assessment_id: int, alert_id: int, db: Session = Depends(get_db)) -> dict:
    assessment = _assessment(db, assessment_id)
    alert = _alert(db, assessment_id, alert_id)
    fields, resolved = scope_alerts.add_to_scope(db, assessment, alert)
    if fields:
        await manager.broadcast(event_assessment_updated(assessment_id, fields),
                                assessment_id=assessment_id)
    await manager.broadcast(event_scope_alert_resolved(assessment_id, resolved),
                            assessment_id=assessment_id)
    return {"resolved": resolved, "fields": fields}


@router.post("/{alert_id}/dismiss")
async def dismiss(assessment_id: int, alert_id: int, db: Session = Depends(get_db)) -> dict:
    _assessment(db, assessment_id)
    alert = _alert(db, assessment_id, alert_id)
    scope_alerts.dismiss(db, alert)
    await manager.broadcast(event_scope_alert_resolved(assessment_id, [alert.id]),
                            assessment_id=assessment_id)
    return {"resolved": [alert.id]}
