"""Live cashier and vehicle presence stored in existing audit rows."""

import json
from datetime import datetime, timezone

from sqlalchemy import select

from app.extensions import db
from app.models.receipt import AuditLog
from app.models.user import User

HEARTBEAT_ACTION = "cashier_heartbeat"
ASSIGNMENT_ACTION = "vehicle_cashiers_update"


def _latest_log(action: str, entity: str, entity_id: object):
    return db.session.scalar(
        select(AuditLog).where(
            AuditLog.action == action,
            AuditLog.entity == entity,
            AuditLog.entity_id == str(entity_id),
        ).order_by(AuditLog.id.desc())
    )


def heartbeat_for(user_id: int) -> dict:
    row = _latest_log(HEARTBEAT_ACTION, "user", user_id)
    if not row:
        return {}
    try:
        data = json.loads(row.detail or "{}")
        data["last_seen"] = row.created_at
        return data
    except (TypeError, ValueError):
        return {}


def record_presence(user, session, latitude=None, longitude=None, accuracy=None):
    now = datetime.now(timezone.utc)
    previous = _latest_log(HEARTBEAT_ACTION, "user", user.id)
    try:
        previous_data = json.loads(previous.detail or "{}") if previous else {}
    except (TypeError, ValueError):
        previous_data = {}
    if latitude is not None and longitude is not None:
        session.latitude = latitude
        session.longitude = longitude
    location_name = session.location_name or (session.location.name if session.location else "Mysuru")
    data = {
        "vehicle_id": session.vehicle_id,
        "session_id": session.id,
        "location_id": session.location_id,
        "latitude": session.latitude,
        "longitude": session.longitude,
        "accuracy": accuracy,
        "location_name": location_name,
        "gps_reported": bool(previous_data.get("gps_reported") or (latitude is not None and longitude is not None)),
    }
    row = previous
    if row is None:
        row = AuditLog(action=HEARTBEAT_ACTION, entity="user", entity_id=str(user.id), user_id=user.id)
        db.session.add(row)
    row.user_id = user.id
    row.detail = json.dumps(data, separators=(",", ":"))
    row.created_at = now
    db.session.commit()
    return data


def record_offline(user_id: int):
    row = _latest_log(HEARTBEAT_ACTION, "user", user_id)
    if row is None:
        return
    try:
        data = json.loads(row.detail or "{}")
    except (TypeError, ValueError):
        data = {}
    data["offline"] = True
    row.detail = json.dumps(data, separators=(",", ":"))
    row.created_at = datetime.now(timezone.utc)
    db.session.commit()


def assignment_for_vehicle(vehicle_id: int) -> list[int]:
    row = _latest_log(ASSIGNMENT_ACTION, "vehicle", vehicle_id)
    if row is None:
        return []
    try:
        return [int(value) for value in json.loads(row.detail or "[]")]
    except (TypeError, ValueError):
        return []


def assignments_by_vehicle() -> dict[int, list[User]]:
    from app.models.vehicle import CanteenVehicle

    vehicles = db.session.scalars(select(CanteenVehicle)).all()
    users = {user.id: user for user in db.session.scalars(
        select(User).where(User.role == User.ROLE_CASHIER, User.is_active_user.is_(True))
    ).all()}
    return {vehicle.id: [users[i] for i in assignment_for_vehicle(vehicle.id) if i in users] for vehicle in vehicles}


def set_vehicle_cashiers(vehicle_id: int, cashier_ids: list[int], actor_id: int):
    row = _latest_log(ASSIGNMENT_ACTION, "vehicle", vehicle_id)
    detail = json.dumps(sorted(set(cashier_ids)), separators=(",", ":"))
    if row is None:
        row = AuditLog(action=ASSIGNMENT_ACTION, entity="vehicle", entity_id=str(vehicle_id))
        db.session.add(row)
    row.user_id = actor_id
    row.detail = detail
    row.created_at = datetime.now(timezone.utc)
