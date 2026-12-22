"""Read-only customer-facing payment QR screen and polling endpoint."""

import json
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, render_template, request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select

from app.extensions import db
from app.models.order import Order
from app.models.payment import Payment, PaymentEvent

bp = Blueprint("display", __name__)
_TOKEN_SALT = "phoenix-customer-qr-v1"


def order_display_token(order_id: int) -> str:
    return URLSafeTimedSerializer(current_app.secret_key, salt=_TOKEN_SALT).dumps({"order_id": int(order_id)})


def _token_order_id(token: str | None) -> int | None:
    if not token:
        return None
    try:
        data = URLSafeTimedSerializer(current_app.secret_key, salt=_TOKEN_SALT).loads(token, max_age=86400)
        return int(data.get("order_id"))
    except (BadSignature, SignatureExpired, TypeError, ValueError, AttributeError):
        return None


def _qr_for_payment(payment: Payment) -> dict | None:
    row = db.session.scalar(
        select(PaymentEvent).where(
            PaymentEvent.payment_id == payment.id,
            PaymentEvent.event_type == "upi_qr_created",
        ).order_by(PaymentEvent.id.desc()).limit(1)
    )
    if row is None:
        return None
    try:
        data = json.loads(row.raw_payload or "{}")
        return data if isinstance(data, dict) and data.get("active", True) else None
    except (TypeError, json.JSONDecodeError):
        return None


def _display_state(order_id: int | None) -> dict:
    query = select(Payment).join(Order, Payment.order_id == Order.id).where(
        Payment.method == Payment.METHOD_UPI,
    )
    if order_id is not None:
        query = query.where(Order.id == order_id)
    payments = db.session.scalars(query.order_by(Payment.id.desc()).limit(30)).all()
    for payment in payments:
        qr = _qr_for_payment(payment)
        if not qr:
            continue
        order = payment.order
        status = "pending"
        if order.status == Order.STATUS_PAID or payment.status == Payment.STATUS_PAID:
            status = "paid"
            if order_id is None:
                credited = db.session.scalar(select(PaymentEvent).where(
                    PaymentEvent.payment_id == payment.id,
                    PaymentEvent.event_type == "qr_code.credited",
                ).order_by(PaymentEvent.id.desc()).limit(1))
                if credited is None or (datetime.now(timezone.utc) - _as_utc(credited.created_at)).total_seconds() > 12:
                    continue
        elif order.status in (Order.STATUS_CANCELLED, Order.STATUS_REFUNDED) or payment.status in (Payment.STATUS_FAILED, Payment.STATUS_REFUNDED):
            status = "closed"
        elif order.status != Order.STATUS_PENDING or payment.status != Payment.STATUS_PENDING:
            status = "closed"
        elif _qr_is_expired(qr.get("close_by")):
            status = "closed"
        close_event = _qr_closed_event(payment, qr.get("qr_code_id"))
        if close_event is not None:
            status = "closed"
        if status == "closed" and order_id is None:
            if close_event is not None:
                if (datetime.now(timezone.utc) - _as_utc(close_event.created_at)).total_seconds() > 12:
                    continue
            elif _qr_is_old_expiry(qr.get("close_by")):
                continue
            elif (datetime.now(timezone.utc) - _as_utc(order.created_at)).total_seconds() > 12:
                continue
        return {
            "status": status,
            "qr_image_url": qr.get("image_url"),
            "qr_string": qr.get("qr_string"),
            "order_code": order.order_number,
            # For split tender this is the remaining UPI payment component, never the full order total.
            "amount_paise": int(payment.amount_paise or 0),
        }
    return {"status": "idle", "qr_image_url": None, "qr_string": None, "order_code": None, "amount_paise": 0}


def _qr_closed_event(payment: Payment, qr_id: str | None) -> PaymentEvent | None:
    if not qr_id:
        return None
    rows = db.session.scalars(select(PaymentEvent).where(
        PaymentEvent.payment_id == payment.id,
        PaymentEvent.event_type.in_(("qr_code.closed", "qr_code.expired")),
    ).order_by(PaymentEvent.id.desc()).limit(5)).all()
    for row in rows:
        try:
            data = json.loads(row.raw_payload or "{}")
            entity = (((data.get("payload") or {}).get("qr_code") or {}).get("entity") or {})
            if entity.get("id") == qr_id:
                return row
        except (TypeError, json.JSONDecodeError):
            continue
    return None


def _qr_is_expired(close_by) -> bool:
    try:
        return bool(close_by) and int(close_by) <= int(datetime.now(timezone.utc).timestamp())
    except (TypeError, ValueError):
        return False


def _qr_is_old_expiry(close_by) -> bool:
    try:
        return bool(close_by) and int(close_by) < int(datetime.now(timezone.utc).timestamp()) - 12
    except (TypeError, ValueError):
        return False


def _as_utc(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@bp.route("/display/qr")
@bp.route("/display/qr/<token>")
def qr_screen(token: str | None = None):
    scoped_token = token or request.args.get("token")
    return render_template("display/qr.html", api_url=("/api/display/qr" + ("?token=" + scoped_token if scoped_token else "")))


@bp.route("/api/display/qr")
def qr_status():
    token = request.args.get("token")
    if token:
        order_id = _token_order_id(token)
        if order_id is None:
            response = jsonify(status="idle", qr_image_url=None, qr_string=None, order_code=None, amount_paise=0)
            response.headers["Cache-Control"] = "no-store"
            return response
    else:
        order_id = None
    response = jsonify(_display_state(order_id))
    response.headers["Cache-Control"] = "no-store"
    return response
