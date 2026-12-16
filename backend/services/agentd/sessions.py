"""
An assessment's agent sessions. Claude Code runs each one in the terminal.

Each session lives in its own tmux session (``aida-<first 8 chars of its id>``)
in the assessment's agent container; `aida run` starts it or re-attaches to
it. The backend keeps the list of sessions (title, model, dates), gives
`aida run` what Claude needs to run one (a gateway token, the model slots, the
system prompt, the workers) and revokes the token when its tmux session ends.

Opening a session never touches another one: several run at once, each in
its own tmux session.
"""
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from database import SessionLocal
from models.agent import AgentSession
from models.assessment import Assessment
from services.agentd import agents, llm
from services.agentd.containers import container_name
from services.agentd.prompt import build_system_prompt
from services.llm import context
from utils.logger import get_logger

logger = get_logger(__name__)

TITLE_LIMIT = 200
OPEN, ENDED = "terminal", "ended"


class SessionError(Exception):
    """An error the API returns as {"detail": {"code", "message"}}."""

    def __init__(self, status: int, code: str, message: str, extra: Optional[dict] = None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.extra = extra or {}


def tmux_name(session_id: str) -> str:
    """The tmux session that runs this agent session in the container."""
    return f"aida-{session_id[:8]}"


def view(row: AgentSession) -> dict:
    def iso(value):
        return value.isoformat() if value else None
    return {
        "id": row.id,
        "title": row.title,
        "model": row.model,
        "state": OPEN if row.state == OPEN else ENDED,
        "tmux": tmux_name(row.id),
        "archived": row.archived_at is not None,
        "started_at": iso(row.started_at),
        "updated_at": iso(row.updated_at),
        "ended_at": iso(row.ended_at),
    }


def _assessment(db: Session, assessment_id: int) -> Assessment:
    assessment = db.get(Assessment, assessment_id)
    if assessment is None:
        raise SessionError(404, "not_found", "Assessment not found")
    return assessment


def _row(db: Session, assessment_id: int, session_id: str) -> AgentSession:
    _assessment(db, assessment_id)
    row = db.get(AgentSession, session_id)
    if row is None or row.assessment_id != assessment_id:
        raise SessionError(404, "no_session", "No such session for this assessment.")
    return row


def _choice(db: Session, assessment_id: int, model: Optional[str]) -> llm.ModelChoice:
    try:
        return llm.choose_model(db, assessment_id, model)
    except llm.LlmNotConfigured as exc:
        raise SessionError(503, "llm_not_configured", str(exc))
    except llm.ModelRefused as exc:
        raise SessionError(422, "invalid_model", str(exc))


def list_sessions(assessment_id: int, archived: bool = False) -> dict:
    """The assessment's sessions, the latest first."""
    with SessionLocal() as db:
        _assessment(db, assessment_id)
        query = db.query(AgentSession).filter(AgentSession.assessment_id == assessment_id)
        query = query.filter(AgentSession.archived_at.isnot(None) if archived
                             else AgentSession.archived_at.is_(None))
        rows = query.order_by(AgentSession.started_at.desc()).all()
        return {"sessions": [view(r) for r in rows]}


def open_for_terminal(assessment_id: int, user_id: Optional[int], session_id: Optional[str] = None,
                      model: Optional[str] = None, title: Optional[str] = None,
                      context_window: Optional[int] = None) -> dict:
    """What `aida run` needs to run a session: a new one, or ``session_id``.

    The session gets a new gateway token; the one of its previous run is
    revoked. A session whose model the active provider no longer serves (the
    provider changed in Settings > AI) moves to the provider's agent model.
    ``context_window``: for this launch (`aida run --context`), else the
    provider's (Settings > AI), else detected from the model.
    """
    with SessionLocal() as db:
        assessment = _assessment(db, assessment_id)
        row = _row(db, assessment_id, session_id) if session_id else None
        previous_model = row.model if row is not None else None
        try:
            choice = llm.choose_model(db, assessment_id, model or previous_model)
        except llm.ModelRefused as exc:
            if model:  # asked for explicitly: say so
                raise SessionError(422, "invalid_model", str(exc))
            choice = _choice(db, assessment_id, None)
        except llm.LlmNotConfigured as exc:
            raise SessionError(503, "llm_not_configured", str(exc))

        now = datetime.now(timezone.utc)
        if row is None:
            count = db.query(AgentSession).filter(AgentSession.assessment_id == assessment_id).count()
            row = AgentSession(id=str(uuid.uuid4()), assessment_id=assessment_id,
                               created_by_user_id=user_id, started_at=now, kind="pentest",
                               title=(title or "").strip()[:TITLE_LIMIT] or f"Session {count + 1}",
                               approval_mode="settings")
            db.add(row)
            resume = False
        else:
            llm.revoke_token(db, row.gateway_token_id)
            resume = True
        token_row, token = llm.issue_token(db, assessment_id, f"terminal {row.id[:8]}", user_id)
        row.state, row.detail, row.ended_at = OPEN, None, None
        row.model, row.gateway_token_id = choice.model, token_row.id
        row.archived_at = None
        max_workers = agents.max_workers(db)
        system_prompt = build_system_prompt(assessment, container_name(assessment_id),
                                            max_workers=max_workers)
        db.commit()
        logger.info("Agent session opened in the terminal", assessment_id=assessment_id,
                    session_id=row.id, resume=resume, model=choice.model)
        override = llm.context_override(choice, context_window)
        window = context.effective(choice.model, override)
        result = {"session_id": row.id, "tmux": tmux_name(row.id), "title": row.title,
                  "resume": resume, "model": choice.model,
                  "context_window": window.tokens, "context_source": window.source,
                  "env": llm.session_env(choice, token, context_window=override),
                  "system_prompt": system_prompt, "agents": agents.definitions(),
                  "max_workers": max_workers}
        if previous_model and previous_model != choice.model:
            result["previous_model"] = previous_model
        return result


def close_terminal(assessment_id: int, session_id: str) -> dict:
    """Its tmux session ended: revoke its token. `aida run --session` reopens it."""
    with SessionLocal() as db:
        row = _row(db, assessment_id, session_id)
        llm.revoke_token(db, row.gateway_token_id)
        row.state, row.detail = ENDED, None
        row.ended_at = datetime.now(timezone.utc)
        db.commit()
        return view(row)


def update(assessment_id: int, session_id: str, title: Optional[str] = None,
           model: Optional[str] = None, archived: Optional[bool] = None) -> dict:
    """Rename, change the model (used from its next run) or archive a session."""
    with SessionLocal() as db:
        row = _row(db, assessment_id, session_id)
        if title is not None:
            title = title.strip()[:TITLE_LIMIT]
            if not title:
                raise SessionError(422, "invalid_request", "A session's title can't be empty")
            row.title = title
        if model is not None:
            row.model = _choice(db, assessment_id, model).model
        if archived is not None:
            row.archived_at = datetime.now(timezone.utc) if archived else None
        db.commit()
        return view(row)


def system_prompt(assessment_id: int, base: Optional[str] = None) -> str:
    with SessionLocal() as db:
        assessment = _assessment(db, assessment_id)
        return build_system_prompt(assessment, container_name(assessment_id), base,
                                   max_workers=agents.max_workers(db))
