"""Read-only customer-facing payment QR screen and polling endpoint."""

import base64
import io
import json
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, render_template, request, url_for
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


def _idle_payload() -> dict:
    return {
        "status": "idle",
        "qr_image_url": None,
        "qr_string": None,
        "order_code": None,
        "amount_paise": 0,
        "razorpay_order_id": None,
        "razorpay_key_id": None,
        "checkout_url": None,
        "receipt_url": None,
    }


def _display_state(order_id: int | None) -> dict:
    query = select(Payment).join(Order, Payment.order_id == Order.id).where(
        Payment.method == Payment.METHOD_UPI,
    )
    if order_id is not None:
        query = query.where(Order.id == order_id)
    payments = db.session.scalars(query.order_by(Payment.id.desc()).limit(30)).all()
    for payment in payments:
        qr = _qr_for_payment(payment)
        if qr:
            payload = _qr_payload(payment, qr, order_id)
            if payload is not None:
                return payload
            continue
        payload = _checkout_payload(payment, order_id)
        if payload is not None:
            return payload
    return _idle_payload()


def _qr_payload(payment: Payment, qr: dict, order_id: int | None) -> dict | None:
    order = payment.order
    status = "pending"
    if order.status == Order.STATUS_PAID or payment.status == Payment.STATUS_PAID:
        status = "paid"
        if order_id is None and not _recent_event(payment, ("qr_code.credited", "payment.captured", "order.paid")):
            return None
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
                return None
        elif _qr_is_old_expiry(qr.get("close_by")):
            return None
        elif (datetime.now(timezone.utc) - _as_utc(order.created_at)).total_seconds() > 12:
            return None
    return _with_customer_qr(order, {
        "status": status,
        "qr_image_url": qr.get("image_url"),
        "qr_string": qr.get("qr_string"),
        "order_code": order.order_number,
        # For split tender this is the remaining UPI payment component, never the full order total.
        "amount_paise": int(payment.amount_paise or 0),
        "razorpay_order_id": None,
        "razorpay_key_id": None,
        "checkout_url": None,
    })


def _checkout_payload(payment: Payment, order_id: int | None) -> dict | None:
    """Customer display for a pending Razorpay order created after QR creation failed."""
    if not payment.razorpay_order_id:
        return None
    order = payment.order
    status = "pending"
    if order.status == Order.STATUS_PAID or payment.status == Payment.STATUS_PAID:
        status = "paid"
        if order_id is None and not _recent_event(payment, ("payment.captured", "order.paid")):
            return None
    elif order.status in (Order.STATUS_CANCELLED, Order.STATUS_REFUNDED) or payment.status in (Payment.STATUS_FAILED, Payment.STATUS_REFUNDED):
        status = "closed"
        if order_id is None and not _recent_event(payment, ("payment.failed",)) and _age_seconds(order.created_at) > 12:
            return None
    elif order.status != Order.STATUS_PENDING or payment.status != Payment.STATUS_PENDING:
        status = "closed"
        if order_id is None and _age_seconds(order.created_at) > 12:
            return None
    public_key = (current_app.config.get("RAZORPAY_KEY_ID") or "").strip()
    if not public_key.startswith("rzp_"):
        public_key = ""
    checkout_url = _customer_checkout_url(order) if status == "pending" else None
    return _with_customer_qr(order, {
        "status": status,
        "qr_image_url": None,
        "qr_string": None,
        "order_code": order.order_number,
        "amount_paise": int(payment.amount_paise or 0),
        "razorpay_order_id": payment.razorpay_order_id if status == "pending" else None,
        "razorpay_key_id": public_key if status == "pending" and public_key else None,
        "checkout_url": checkout_url,
    })


def _customer_checkout_url(order: Order) -> str:
    """Phone-facing page that opens Razorpay Checkout for this order."""
    return url_for("display.qr_screen", token=order_display_token(order.id), pay=1, _external=True)


def _with_customer_qr(order: Order, payload: dict) -> dict:
    """Fill a scannable image and the receipt link the counter polls for."""
    payload["receipt_url"] = (
        url_for("receipts.customer", order_id=order.id) if payload.get("status") == "paid" else None
    )
    if payload.get("status") == "pending" and not payload.get("qr_image_url"):
        payment_url = payload.get("qr_string") or payload.get("checkout_url")
        if payment_url and not payload.get("qr_string"):
            payload["qr_string"] = payment_url
        payload["qr_image_url"] = _qr_image_data_uri(payment_url) if payment_url else None
    return payload


def _qr_image_data_uri(payload: str | None) -> str | None:
    """PNG data URI for a UPI string or the checkout URL. Empty when encoding fails."""
    text = str(payload or "").strip()
    if not text or len(text) > 1500:
        return None
    try:
        import segno
    except ImportError:
        current_app.logger.info("qr image unavailable: encoder missing")
        return None
    try:
        image = io.BytesIO()
        segno.make(text, error="m").save(image, kind="png", scale=8, border=2)
    except Exception:
        current_app.logger.info("qr image unavailable: encode failed")
        return None
    return "data:image/png;base64," + base64.b64encode(image.getvalue()).decode("ascii")


def _recent_event(payment: Payment, kinds: tuple[str, ...], seconds: int = 12) -> bool:
    row = db.session.scalar(select(PaymentEvent).where(
        PaymentEvent.payment_id == payment.id,
        PaymentEvent.event_type.in_(kinds),
    ).order_by(PaymentEvent.id.desc()).limit(1))
    if row is None:
        return False
    return _age_seconds(row.created_at) <= seconds


def _age_seconds(value) -> float:
    return (datetime.now(timezone.utc) - _as_utc(value)).total_seconds()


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
            response = jsonify(_idle_payload())
            response.headers["Cache-Control"] = "no-store"
            return response
    else:
        order_id = None
    response = jsonify(_display_state(order_id))
    response.headers["Cache-Control"] = "no-store"
    return response
