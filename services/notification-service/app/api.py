"""HTTP API: the caller's in-app inbox and the admin search."""
from typing import Iterator

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.common.security import CurrentUser, get_current_user, require_admin
from app.models import AUDIENCE_ADMIN, AUDIENCE_USER, Notification
from app.service import to_public

router = APIRouter(tags=["notifications"])


class NotificationOut(BaseModel):
    notification_id: str
    event_id: str
    event_type: str
    audience: str
    user_id: str | None
    channel: str
    title: str
    message: str
    correlation_id: str | None
    created_at: str


class NotificationList(BaseModel):
    count: int
    items: list[NotificationOut]


def get_db(request: Request) -> Iterator[Session]:
    db = request.app.state.session_factory()
    try:
        yield db
    finally:
        db.close()


def _page(db: Session, stmt, limit: int) -> dict:
    rows = db.scalars(stmt.order_by(Notification.created_at.desc(), Notification.notification_id.desc())
                      .limit(limit)).all()
    return {"count": len(rows), "items": [to_public(n) for n in rows]}


@router.get("/notifications/me", response_model=NotificationList,
            summary="My notifications (newest first). Admins also see ADMIN-audience notifications.")
def my_notifications(limit: int = Query(50, ge=1, le=200), user: CurrentUser = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    mine = (Notification.audience == AUDIENCE_USER) & (Notification.user_id == user.user_id)
    cond = or_(mine, Notification.audience == AUDIENCE_ADMIN) if user.is_admin else mine
    return _page(db, select(Notification).where(cond), limit)


@router.get("/notifications", response_model=NotificationList, summary="Search all notifications (ADMIN)")
def list_notifications(user_id: str | None = Query(None, max_length=64),
                       event_type: str | None = Query(None, max_length=80),
                       audience: str | None = Query(None, pattern="^(USER|ADMIN)$"),
                       limit: int = Query(50, ge=1, le=200),
                       _: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)):
    stmt = select(Notification)
    if user_id:
        stmt = stmt.where(Notification.user_id == user_id)
    if event_type:
        stmt = stmt.where(Notification.event_type == event_type)
    if audience:
        stmt = stmt.where(Notification.audience == audience)
    return _page(db, stmt, limit)
