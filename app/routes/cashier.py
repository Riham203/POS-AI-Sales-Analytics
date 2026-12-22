"""Cashier register: shift, catalog, orders, and the offline cash sync."""

import uuid

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import func, select

from app.extensions import db
from app.models.location import BusinessLocation
from app.models.menu import ComboItem, MenuItem
from app.models.order import Order
from app.models.user import User
from app.models.vehicle import CanteenVehicle
from app.services.order_service import OrderError, create_order, sync_offline_orders
from app.services.payment_service import PaymentError
from app.services.session_service import SessionError, cash_position, close_session, open_session_for, start_session
from app.utils.decorators import role_required, wants_json

bp = Blueprint("cashier", __name__)

_STAFF = (User.ROLE_CASHIER, User.ROLE_ADMIN)


def _sellable_menu():
    items = [
        item
        for item in db.session.scalars(
            select(MenuItem).order_by(MenuItem.sort_order, MenuItem.name)
        )
        if item.is_sellable
    ]
    combos = [
        combo
        for combo in db.session.scalars(select(ComboItem).order_by(ComboItem.name))
        if combo.is_sellable
    ]
    return items, combos


def _order_redirect(order: Order):
    if order.status == Order.STATUS_PAID:
        return redirect(url_for("receipts.customer", order_id=order.id))
    return redirect(url_for("payments.pending", order_id=order.id))


def _order_payload(order: Order, created: bool):
    return {
        "order_id": order.id,
        "order_number": order.order_number,
        "status": order.status,
        "paid": order.status == Order.STATUS_PAID,
        "total_paise": int(order.total_paise),
        "payment_method": order.payment_method,
        "source": order.source,
        "created": created,
        "receipt_url": url_for("receipts.customer", order_id=order.id) if order.status == Order.STATUS_PAID else None,
    }


@bp.route("/")
@role_required(*_STAFF)
def pos():
    session = open_session_for(current_user)
    items, combos = _sellable_menu()
    categories = {}
    for item in items:
        label = item.category.name if item.category else "Menu"
        categories.setdefault(label, []).append(item)
    orders = []
    position = None
    if session is not None:
        orders = db.session.scalars(
            select(Order).where(Order.session_id == session.id).order_by(Order.id.desc())
        ).all()
        position = cash_position(session)
    vehicles = db.session.scalars(
        select(CanteenVehicle).where(CanteenVehicle.is_active.is_(True)).order_by(CanteenVehicle.name)
    ).all()
    return render_template(
        "cashier/pos.html",
        session=session,
        categories=categories,
        combos=combos,
        orders=orders,
        position=position,
        vehicles=vehicles,
        idempotency_key=uuid.uuid4().hex,
    )


@bp.route("/session/start", methods=["POST"])
@role_required(*_STAFF)
def start_shift():
    location_name = " ".join((request.form.get("location_name") or "").split())
    if not location_name:
        default_location = db.session.scalar(
            select(BusinessLocation)
            .where(
                BusinessLocation.is_active.is_(True),
                func.lower(BusinessLocation.name) == "vijayanagar, mysuru",
            )
        )
        if default_location is None:
            default_location = db.session.scalar(
                select(BusinessLocation)
                .where(BusinessLocation.is_active.is_(True))
                .order_by(BusinessLocation.name)
            )
        location_name = default_location.name if default_location is not None else "Mysuru"
    try:
        start_session(
            cashier=current_user,
            vehicle_id=request.form.get("vehicle_id"),
            location_name=location_name,
            opening_cash_rupees=request.form.get("opening_cash") or "0",
            latitude=request.form.get("latitude"),
            longitude=request.form.get("longitude"),
        )
    except SessionError as exc:
        flash(str(exc), "warning")
    else:
        flash("Shift opened.", "info")
    return redirect(url_for("cashier.pos"))


@bp.route("/session/close", methods=["POST"])
@role_required(*_STAFF)
def close_shift():
    session = open_session_for(current_user)
    if session is None:
        flash("There is no open shift to close.", "warning")
        return redirect(url_for("cashier.pos"))
    try:
        close_session(
            session=session,
            counted_cash_rupees=request.form.get("counted_cash") or "",
            actor=current_user,
        )
    except SessionError as exc:
        flash(str(exc), "warning")
    else:
        flash("Shift closed. Cash variance is stored in paise.", "info")
    return redirect(url_for("cashier.pos"))


@bp.route("/session/location", methods=["POST"])
@role_required(*_STAFF)
def update_shift_location():
    session = open_session_for(current_user)
    if session is None:
        if request.is_json:
            return jsonify(error="no_open_shift", message="Open a shift before changing its location."), 409
        flash("Open a shift before changing its location.", "warning")
        return redirect(url_for("cashier.pos"))
    data = request.get_json(silent=True) or {} if request.is_json else request.form
    name = " ".join((data.get("location_name") or "").split())
    latitude = longitude = None
    try:
        raw_latitude, raw_longitude = data.get("latitude"), data.get("longitude")
        if raw_latitude not in (None, "") and raw_longitude not in (None, ""):
            latitude, longitude = float(raw_latitude), float(raw_longitude)
            if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                raise ValueError
    except (TypeError, ValueError):
        if request.is_json:
            return jsonify(error="invalid_coordinates"), 400
        latitude = longitude = None
    if not name or len(name) > 160:
        if request.is_json:
            return jsonify(error="location_required"), 400
        flash("Enter a location name up to 160 characters.", "warning")
        return redirect(url_for("cashier.pos"))
    location = db.session.scalar(
        select(BusinessLocation).where(func.lower(BusinessLocation.name) == name.lower())
    )
    if location is None:
        location = BusinessLocation(name=name, latitude=latitude, longitude=longitude, is_active=True)
        db.session.add(location)
        db.session.flush()
    elif latitude is not None and longitude is not None:
        location.latitude, location.longitude = latitude, longitude
    session.location_id = location.id
    session.location_name = location.name
    session.latitude = latitude if latitude is not None else location.latitude
    session.longitude = longitude if longitude is not None else location.longitude
    db.session.commit()
    if request.is_json:
        return jsonify(
            location_name=session.location_name,
            latitude=session.latitude,
            longitude=session.longitude,
        )
    flash("Shift location updated.", "info")
    return redirect(url_for("cashier.pos"))


@bp.route("/heartbeat", methods=["POST"])
@role_required(User.ROLE_CASHIER)
def heartbeat():
    """Refresh cashier presence; GPS is optional and never blocks POS."""
    from app.services.live_tracking import record_presence

    session = open_session_for(current_user)
    if session is None:
        # Login normally creates the shift. Recover if it was closed while the
        # cashier's browser stayed open.
        return jsonify(error="no_open_shift"), 409
    data = request.get_json(silent=True) or {}
    latitude = longitude = accuracy = None
    try:
        if data.get("latitude") is not None and data.get("longitude") is not None:
            latitude, longitude = float(data["latitude"]), float(data["longitude"])
            if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                raise ValueError
        if data.get("accuracy") is not None:
            accuracy = max(0.0, float(data["accuracy"]))
    except (TypeError, ValueError):
        return jsonify(error="invalid_coordinates"), 400
    presence = record_presence(current_user, session, latitude, longitude, accuracy)
    return jsonify(status="ACTIVE", vehicle_id=session.vehicle_id, location=presence["location_name"])


@bp.route("/orders", methods=["POST"])
@role_required(*_STAFF)
def create_order_view():
    if request.is_json:
        data = request.get_json(silent=True) or {}
    else:
        data = {
            "idempotency_key": request.form.get("idempotency_key"),
            "payment_method": request.form.get("payment_method"),
            "cash_received_paise": request.form.get("cash_received_paise"),
            "customer_name": request.form.get("customer_name"),
            "notes": request.form.get("notes"),
            "items": [
                {
                    "menu_item_id": request.form.get("menu_item_id"),
                    "combo_item_id": request.form.get("combo_item_id"),
                    "quantity": request.form.get("quantity") or 1,
                    "notes": request.form.get("line_notes"),
                }
            ],
        }
    # Source is chosen by the server. Offline sales arrive only through /api/orders/sync.
    try:
        order, created = create_order(
            cashier=current_user,
            items=data.get("items") or [],
            payment_method=data.get("payment_method"),
            source=Order.SOURCE_ONLINE,
            idempotency_key=data.get("idempotency_key") or "",
            customer_name=data.get("customer_name"),
            notes=data.get("notes"),
            cash_received_paise=data.get("cash_received_paise"),
        )
    except (OrderError, PaymentError) as exc:
        db.session.rollback()
        if wants_json():
            return jsonify(error="order_rejected", message=str(exc), paid=False), 400
        flash(str(exc), "warning")
        return redirect(url_for("cashier.pos"))
    if wants_json():
        return jsonify(_order_payload(order, created)), 201 if created else 200
    if not created:
        flash(f"Order {order.order_number} was already recorded.", "info")
    return _order_redirect(order)


@bp.route("/api/orders/sync", methods=["POST"])
@role_required(*_STAFF)
def sync_orders():
    payload = request.get_json(silent=True) or {}
    try:
        results = sync_offline_orders(cashier=current_user, orders=payload.get("orders"))
    except OrderError as exc:
        return jsonify(error="sync_rejected", message=str(exc)), 400
    return jsonify(results=results)


@bp.route("/api/menu")
@role_required(*_STAFF)
def menu_api():
    items, combos = _sellable_menu()
    return jsonify(
        items=[
            {
                "id": item.id,
                "name": item.name,
                "price_paise": int(item.price_paise),
                "category": item.category.name if item.category else None,
            }
            for item in items
        ],
        combos=[
            {"id": combo.id, "name": combo.name, "price_paise": int(combo.price_paise)}
            for combo in combos
        ],
    )
