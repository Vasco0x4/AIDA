"""
An assessment's agent container, for the web console (admin only):

    GET    /api/assessments/{id}/agent/container
    POST   /api/assessments/{id}/agent/container[?recreate=true]   create or start
    DELETE /api/assessments/{id}/agent/container[?remove=true]     stop (or remove)

aida-runner makes the container from its frozen template
(services/agent_runner.py); the backend can't create containers itself. It
hands the runner the assessment's MCP key (scope "agent", bound to the
assessment), which the agent gets as AIDA_AGENT_KEY. No LLM secret goes into
the container: the backend sends a gateway token with each session.

A container the runner can't use as is (made by `aida run`, or whose key was
revoked) is never replaced behind the user's back: POST answers 409
container_outdated, and ?recreate=true replaces it, keeping the workspace and
the Claude volume.

Errors: {"detail": {"code", "message", ...}} with the codes of the contract:
container_unavailable (503), container_outdated (409), not_found (404).
"""
import unicodedata
from datetime import datetime, timezone
from typing import Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from api.llm import _revoke_active as revoke_gateway_tokens
from auth import generate_api_key, get_current_user
from config import settings
from database import get_db
from models.api_key import ApiKey
from models.assessment import Assessment
from models.user import User
from services.agent_runner import RunnerClient, RunnerError, get_runner
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/assessments/{assessment_id}/agent", tags=["agent"])

# Name of the MCP keys minted here, one per container. `aida run` names its
# own "agent: <assessment>": those are left alone, so a terminal session
# keeps its key when the web agent's container is replaced.
WEB_KEY_NAME = "web agent: "


def _error(status: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def _runner_failure(exc: RunnerError) -> HTTPException:
    if exc.code == "not_conformant":
        return _error(409, "container_outdated", exc.message,
                      reasons=list(exc.details.get("problems") or []))
    return _error(503, "container_unavailable", exc.message, reason=exc.code)


def _assessment(db: Session, assessment_id: int) -> Assessment:
    assessment = db.get(Assessment, assessment_id)
    if assessment is None:
        raise _error(404, "not_found", "Assessment not found")
    return assessment


def _workspace(assessment: Assessment) -> str:
    """The workspace path inside the containers (/workspace/<name>)."""
    if settings.DEPLOYMENT_MODE == "localhost":
        raise _error(503, "container_unavailable",
                     "Agent containers need container mode (this install runs commands on the host)",
                     reason="localhost_mode")
    container = assessment.container_name or ""
    if container.startswith("exegol-"):
        raise _error(503, "container_unavailable",
                     f"This assessment's workspace is in the Exegol container {container}: "
                     "web agents only use AIDA's workspaces (~/.aida/workspaces)",
                     reason="exegol_workspace")
    if assessment.workspace_path:
        return assessment.workspace_path
    # Never created (no pentest container at the time): same name as
    # ContainerService.create_workspace would give it. The runner makes it.
    name = "".join(c for c in assessment.name.replace(" ", "_") if c.isalnum() or c in "_-")
    return f"{settings.CONTAINER_WORKSPACE_BASE.rstrip('/')}/{name}"


def _label_name(assessment: Assessment) -> str:
    """The assessment's name as a container label (the runner refuses control characters)."""
    name = "".join(c for c in assessment.name
                   if unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp")).strip()
    return name[:200] or f"assessment {assessment.id}"


def _mint_key(db: Session, user: User, assessment: Assessment) -> Tuple[ApiKey, str]:
    full, prefix, hashed = generate_api_key()
    row = ApiKey(
        name=f"{WEB_KEY_NAME}{assessment.name}"[:100], key_prefix=prefix, key_hash=hashed,
        owner_user_id=user.id, scope="agent", assessment_id=assessment.id,
    )
    db.add(row)
    db.commit()  # valid before the container starts and uses it
    db.refresh(row)
    return row, full


def _revoke_web_keys(db: Session, assessment_id: int, keep_id: Optional[int] = None) -> int:
    query = db.query(ApiKey).filter(
        ApiKey.scope == "agent", ApiKey.assessment_id == assessment_id,
        ApiKey.revoked_at.is_(None), ApiKey.name.startswith(WEB_KEY_NAME),
    )
    if keep_id is not None:
        query = query.filter(ApiKey.id != keep_id)
    now = datetime.now(timezone.utc)
    rows = query.all()
    for row in rows:
        row.revoked_at = now
    return len(rows)


def _key_valid(db: Session, assessment_id: int, prefix: Optional[str]) -> bool:
    """Whether the container's key (the runner reports its prefix only) still works."""
    if not prefix:
        return False
    return db.query(ApiKey.id).join(User, User.id == ApiKey.owner_user_id).filter(
        ApiKey.scope == "agent", ApiKey.assessment_id == assessment_id,
        ApiKey.key_prefix == prefix, ApiKey.revoked_at.is_(None), User.is_active.is_(True),
    ).first() is not None


def _view(db: Session, assessment_id: int, status: dict) -> dict:
    outdated = None
    if status.get("state") != "absent":
        problems = status.get("problems") or []
        if problems:
            outdated = "; ".join(problems)
        elif not _key_valid(db, assessment_id, status.get("agent_key_prefix")):
            outdated = "its AIDA key was revoked"
    return {
        "state": status.get("state"),
        "name": status.get("name"),
        "image": status.get("image"),
        "sandbox": status.get("sandbox"),
        "created_at": status.get("created_at"),
        # Why the container must be recreated before the web agent can use it.
        "outdated": outdated,
        # A newer agent image is here: recreating the container switches to it.
        "update_available": status.get("image_current") is False,
        # Its isolation, for the console ("NET_RAW only · 4 GB").
        "memory_bytes": status.get("memory_bytes"),
        "cap_add": status.get("cap_add"),
    }


@router.get("/container")
def read_container(assessment_id: int, db: Session = Depends(get_db),
                   runner: RunnerClient = Depends(get_runner)):
    _assessment(db, assessment_id)
    try:
        status = runner.status(assessment_id)
    except RunnerError as exc:
        raise _runner_failure(exc) from None
    return _view(db, assessment_id, status)


@router.post("/container")
def ensure_container(assessment_id: int, recreate: bool = Query(False),
                     current_user: User = Depends(get_current_user),
                     db: Session = Depends(get_db), runner: RunnerClient = Depends(get_runner)):
    """Create or start the container (idempotent). ?recreate=true replaces it."""
    assessment = _assessment(db, assessment_id)
    workspace = _workspace(assessment)
    label = _label_name(assessment)
    minted: Optional[ApiKey] = None

    def ensure(key: Optional[str]) -> dict:
        return runner.ensure(assessment_id, label, workspace, agent_key=key, recreate=recreate)

    try:
        if recreate:
            minted, full = _mint_key(db, current_user, assessment)
            status = ensure(full)
        else:
            try:
                status = ensure(None)  # an existing container keeps its key
            except RunnerError as exc:
                if exc.code != "agent_key_required":
                    raise
                minted, full = _mint_key(db, current_user, assessment)
                status = ensure(full)
    except RunnerError as exc:
        if minted is not None:
            minted.revoked_at = datetime.now(timezone.utc)
            db.commit()
        raise _runner_failure(exc) from None

    now = datetime.now(timezone.utc)
    if status.get("created"):
        # The new container has its own key; sessions of an older one are gone.
        retired = _revoke_web_keys(db, assessment_id, keep_id=minted.id if minted else None)
        tokens = revoke_gateway_tokens(db, assessment_id)
        logger.info("Agent container created", assessment_id=assessment_id,
                    container=status.get("name"), recreate=recreate,
                    retired_keys=retired, revoked_tokens=tokens)
    elif minted is not None:
        minted.revoked_at = now  # created meanwhile by another request: unused
    db.commit()

    view = _view(db, assessment_id, status)
    if view["outdated"]:
        raise _error(409, "container_outdated",
                     f"The agent container can't be used as is: {view['outdated']}. "
                     "Recreate it (the workspace is kept).", reasons=[view["outdated"]])
    return {**view, "created": bool(status.get("created"))}


@router.delete("/container")
def stop_container(assessment_id: int, remove: bool = Query(False),
                   db: Session = Depends(get_db), runner: RunnerClient = Depends(get_runner)):
    """Stop the container and revoke the assessment's gateway tokens.

    ?remove=true also removes the container, its network and its Claude
    volume (like `aida rm`), and revokes its MCP key. The workspace is kept.
    """
    _assessment(db, assessment_id)
    # First, so that spending stops even if the runner can't be reached.
    revoked = revoke_gateway_tokens(db, assessment_id)
    db.commit()
    try:
        status = runner.remove(assessment_id) if remove else runner.stop(assessment_id)
    except RunnerError as exc:
        raise _runner_failure(exc) from None

    result = {**_view(db, assessment_id, status), "revoked_tokens": revoked}
    if remove:
        keys = _revoke_web_keys(db, assessment_id) if status.get("state") == "absent" else 0
        db.commit()
        result.update(removed=status.get("removed") or {}, errors=status.get("errors") or [],
                      revoked_keys=keys)
    logger.info("Agent container stopped", assessment_id=assessment_id, remove=remove,
                state=status.get("state"), revoked_tokens=revoked)
    return result
