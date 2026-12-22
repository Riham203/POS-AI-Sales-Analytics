"""Sign-in and sign-out. The login form carries a CSRF token."""

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy import select
from datetime import datetime, timezone

from app.extensions import db
from app.models.location import BusinessLocation
from app.models.session import BusinessSession
from app.models.user import User
from app.models.vehicle import CanteenVehicle
from app.services.audit import record_audit
from app.services.live_tracking import assignment_for_vehicle, record_presence, set_vehicle_cashiers
from app.services.session_service import open_session_for, start_session

bp = Blueprint("auth", __name__)


def _safe_next(value: str | None) -> str | None:
    if value and value.startswith("/") and not value.startswith("//"):
        return value
    return None


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("admin.dashboard" if current_user.is_admin else "cashier.pos"))
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        user = db.session.scalar(select(User).where(User.username == username))
        if user is None or not user.is_active or not user.check_password(password):
            flash("Those credentials were not recognised.", "warning")
        else:
            login_user(user)
            record_audit("login", entity="user", entity_id=user.id, user_id=user.id)
            if user.is_cashier:
                _activate_cashier(user)
            db.session.commit()
            dest = _safe_next(request.form.get("next"))
            if dest is None:
                dest = url_for("admin.dashboard") if user.is_admin else url_for("cashier.pos")
            return redirect(dest)
    return render_template("auth/login.html", next=_safe_next(request.args.get("next")) or "")


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    if current_user.is_cashier:
        session = open_session_for(current_user)
        if session is not None:
            session.status = BusinessSession.STATUS_CLOSED
            session.closed_at = datetime.now(timezone.utc)
        from app.services.live_tracking import record_offline
        record_offline(current_user.id)
    record_audit("logout", entity="user", entity_id=current_user.id)
    db.session.commit()
    logout_user()
    flash("Signed out.", "info")
    return redirect(url_for("auth.login"))


def _activate_cashier(user):
    """Open/reuse a shift against the cashier's assigned vehicle on login."""
    session = open_session_for(user)
    if session is not None:
        record_presence(user, session)
        return
    vehicles = db.session.scalars(select(CanteenVehicle).where(CanteenVehicle.is_active.is_(True)).order_by(CanteenVehicle.vehicle_number)).all()
    assigned = next((vehicle for vehicle in vehicles if user.id in assignment_for_vehicle(vehicle.id)), None)
    vehicle = assigned or (vehicles[0] if vehicles else None)
    if vehicle is None:
        return
    # Repair legacy/unassigned vehicles using this authenticated active cashier.
    # New vehicles already require an assignment in the admin form.
    for candidate in vehicles:
        existing_ids = assignment_for_vehicle(candidate.id)
        active_ids = set(db.session.scalars(
            select(User.id).where(User.id.in_(existing_ids), User.role == User.ROLE_CASHIER, User.is_active_user.is_(True))
        ).all()) if existing_ids else set()
        if not active_ids:
            set_vehicle_cashiers(candidate.id, [*existing_ids, user.id], user.id)
    location = db.session.scalar(
        select(BusinessLocation).where(
            BusinessLocation.is_active.is_(True),
            db.func.lower(BusinessLocation.name) == "vijayanagar, mysuru",
        )
    ) or db.session.scalar(select(BusinessLocation).where(BusinessLocation.is_active.is_(True)).order_by(BusinessLocation.name))
    location_name = location.name if location else "Mysuru"
    session = start_session(
        cashier=user,
        vehicle_id=vehicle.id,
        location_name=location_name,
        opening_cash_rupees="0",
        latitude=str(location.latitude) if location and location.latitude is not None else None,
        longitude=str(location.longitude) if location and location.longitude is not None else None,
    )
    record_presence(user, session)
