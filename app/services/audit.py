"""Append-only audit rows. Callers commit the surrounding transaction."""

from flask import has_request_context
from flask_login import current_user

from app.extensions import db
from app.models.receipt import AuditLog


def record_audit(action: str, *, entity: str | None = None, entity_id: object = None, detail: str | None = None, user_id: int | None = None) -> None:
    if user_id is None and has_request_context() and getattr(current_user, "is_authenticated", False):
        user_id = current_user.id
    text = (detail or "").strip()
    db.session.add(
        AuditLog(
            user_id=user_id,
            action=action[:80],
            entity=(entity or None) and entity[:80],
            entity_id=None if entity_id is None else str(entity_id)[:32],
            detail=text[:4000] or None,
        )
    )
