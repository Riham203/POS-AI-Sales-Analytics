"""Cashier shifts: open a vehicle at a Mysuru stop, then count the drawer."""

import re
import secrets
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.location import BusinessLocation
from app.models.order import Order
from app.models.payment import Payment
from app.models.session import BusinessSession
from app.models.vehicle import CanteenVehicle
from app.services.audit import record_audit
from app.utils.money import rupees_to_paise

_COORD = re.compile(r"^-?\d+(\.\d+)?$")


class SessionError(Exception):
    pass


def open_session_for(user) -> BusinessSession | None:
    # Business shifts use the local trading day. Keep older open rows available
    # for admin reconciliation without letting them block today's shift.
    local_now = datetime.now(ZoneInfo("Asia/Kolkata"))
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    utc_start = day_start.astimezone(timezone.utc).replace(tzinfo=None)
    return db.session.scalar(
        select(BusinessSession)
        .where(
            BusinessSession.cashier_id == user.id,
            BusinessSession.status == BusinessSession.STATUS_OPEN,
            BusinessSession.opened_at >= utc_start,
        )
        .order_by(BusinessSession.opened_at.desc(), BusinessSession.id.desc())
    )


def cash_position(session: BusinessSession) -> dict:
    """Integer paise. Expected drawer = opening + captured cash − refunded cash."""
    opening = int(session.opening_cash_paise or 0)
    cash_in = _sum_cash(session.id, Payment.STATUS_PAID)
    cash_out = _sum_cash(session.id, Payment.STATUS_REFUNDED)
    expected = opening + cash_in - cash_out
    counted = None if session.counted_cash_paise is None else int(session.counted_cash_paise)
    variance = None if counted is None else counted - expected
    return {
        "opening_paise": opening,
        "cash_in_paise": cash_in,
        "cash_out_paise": cash_out,
        "expected_paise": expected,
        "counted_paise": counted,
        "variance_paise": variance,
    }


def start_session(*, cashier, vehicle_id, location_name: str, opening_cash_rupees: str, latitude: str | None, longitude: str | None) -> BusinessSession:
    if open_session_for(cashier) is not None:
        raise SessionError("Close the current shift before opening another one.")
    try:
        vehicle_key = int(vehicle_id)
    except (TypeError, ValueError) as exc:
        raise SessionError("Choose a vehicle.") from exc
    vehicle = db.session.get(CanteenVehicle, vehicle_key)
    if vehicle is None or not vehicle.is_active:
        raise SessionError("Choose an active vehicle.")
    name = " ".join(str(location_name or "").split())
    if not name or len(name) > 160:
        raise SessionError("Enter the stop name (160 characters or fewer).")
    lat, lng = _coords(latitude, longitude)
    try:
        opening = rupees_to_paise(opening_cash_rupees if str(opening_cash_rupees).strip() else "0")
    except ValueError as exc:
        raise SessionError(str(exc)) from exc

    location = db.session.scalar(
        select(BusinessLocation).where(func.lower(BusinessLocation.name) == name.lower())
    )
    if location is None:
        location = BusinessLocation(name=name, latitude=lat, longitude=lng, is_active=True)
        db.session.add(location)
        db.session.flush()
    elif location.latitude is None and lat is not None:
        location.latitude = lat
        location.longitude = lng

    session = BusinessSession(
        session_number=_unique_number(BusinessSession, BusinessSession.session_number, "S"),
        cashier_id=cashier.id,
        vehicle_id=vehicle.id,
        location_id=location.id,
        location_name=name,
        latitude=lat if lat is not None else location.latitude,
        longitude=lng if lng is not None else location.longitude,
        opening_cash_paise=opening,
        status=BusinessSession.STATUS_OPEN,
    )
    db.session.add(session)
    record_audit("session_open", entity="session", entity_id=session.session_number, detail=name, user_id=cashier.id)
    try:
        db.session.commit()
    except IntegrityError as exc:
        db.session.rollback()
        raise SessionError("Could not open the shift. Try again.") from exc
    return session


def close_session(*, session: BusinessSession, counted_cash_rupees: str, actor) -> BusinessSession:
    if session.status != BusinessSession.STATUS_OPEN:
        raise SessionError("This shift is already closed.")
    if not getattr(actor, "is_admin", False) and session.cashier_id != actor.id:
        raise SessionError("You can only close your own shift.")
    try:
        counted = rupees_to_paise(counted_cash_rupees)
    except ValueError as exc:
        raise SessionError(str(exc)) from exc
    position = cash_position(session)
    session.counted_cash_paise = counted
    session.cash_variance_paise = counted - int(position["expected_paise"])
    session.status = BusinessSession.STATUS_CLOSED
    session.closed_at = datetime.now(timezone.utc)
    record_audit(
        "session_close",
        entity="session",
        entity_id=session.id,
        detail=f"variance_paise={session.cash_variance_paise}",
        user_id=actor.id,
    )
    db.session.commit()
    return session


def _sum_cash(session_id: int, status: str) -> int:
    total = db.session.scalar(
        select(func.coalesce(func.sum(Payment.amount_paise), 0))
        .join(Order, Payment.order_id == Order.id)
        .where(
            Order.session_id == session_id,
            Payment.method == Payment.METHOD_CASH,
            Payment.status == status,
        )
    )
    return int(total or 0)


def _coords(latitude, longitude) -> tuple[float | None, float | None]:
    lat_text = str(latitude or "").strip()
    lng_text = str(longitude or "").strip()
    if not lat_text and not lng_text:
        return None, None
    if not lat_text or not lng_text:
        raise SessionError("Enter both latitude and longitude, or leave both empty.")
    if not _COORD.fullmatch(lat_text) or not _COORD.fullmatch(lng_text):
        raise SessionError("Coordinates must be decimal degrees.")
    lat, lng = float(lat_text), float(lng_text)
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise SessionError("Those coordinates are out of range.")
    return lat, lng


def _unique_number(model, column, prefix: str) -> str:
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    for _ in range(8):
        candidate = f"{prefix}-{day}-{secrets.token_hex(2).upper()}"
        if db.session.scalar(select(model.id).where(column == candidate)) is None:
            return candidate
    raise SessionError("Could not allocate a shift number. Try again.")
