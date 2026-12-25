"""Read-only customer-facing payment QR screen and polling endpoint."""

import json
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, render_template, request, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select

from app.extensions import db
from app.models.order import Order
from app.models.payment import Payment, PaymentEvent
from app.services.payment_service import reconcile_order_settlement

bp = Blueprint("display", __name__)
_TOKEN_SALT = "phoenix-customer-qr-v1"


def order_display_token(order_id: int) -> str:
    return URLSafeTimedSerializer(current_app.secret_key, salt=_TOKEN_SALT).dumps({"order_id": int(order_id)})


def customer_display_url(order_id: int, token: str | None = None) -> str:
    """Build the portable, order-scoped customer link shared from POS."""
    scoped_token = token or order_display_token(order_id)
    return url_for("display.qr_screen") + "?token=" + scoped_token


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
        # QR visibility is scoped by the signed order token in _display_state.
        # The legacy `active` bit is global (new orders retire previous QRs),
        # so honoring it here made an older order's own phone link go idle.
        return data if isinstance(data, dict) else None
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
        "receipt_url": None,
    }


def _display_state(order_id: int | None) -> dict:
    # Never select a global/latest payment: public display data is always tied
    # to the short-lived signed order token.
    if order_id is None:
        return _idle_payload()
    query = select(Payment).join(Order, Payment.order_id == Order.id).where(
        Payment.method == Payment.METHOD_UPI,
        Order.id == order_id,
    )
    payments = db.session.scalars(query.order_by(Payment.id.desc()).limit(30)).all()
    for payment in payments:
        reconcile_order_settlement(payment.order)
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
    image = _real_qr_image(qr)
    if status == "pending" and not image:
        return None
    return _with_receipt(order, {
        "status": status,
        "qr_image_url": image if status == "pending" else None,
        "qr_string": None,
        "order_code": order.order_number,
        # For split tender this is the remaining UPI payment component, never the full order total.
        "amount_paise": int(payment.amount_paise or 0),
        "razorpay_order_id": None,
        "razorpay_key_id": None,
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
    # Order fallback has no Razorpay QR image. The display opens Checkout instead.
    return _with_receipt(order, {
        "status": status,
        # The QR opens this customer payment page on the customer's phone;
        # the page keeps the Razorpay Checkout button available there.
        "qr_image_url": _checkout_page_qr_url(order, status),
        "qr_string": None,
        "order_code": order.order_number,
        "amount_paise": int(payment.amount_paise or 0),
        "razorpay_order_id": payment.razorpay_order_id if status == "pending" else None,
        "razorpay_key_id": public_key if status == "pending" and public_key else None,
    })


def _checkout_page_qr_url(order: Order, status: str) -> str | None:
    if status != "pending":
        return None
    target = url_for("display.qr_screen", token=order_display_token(order.id), _external=True)
    # QRServer returns a PNG QR image. The encoded URL contains only the
    # short lived, signed display token, never gateway credentials.
    from urllib.parse import quote

    return "https://api.qrserver.com/v1/create-qr-code/?size=320x320&data=" + quote(target, safe="")


def _with_receipt(order: Order, payload: dict) -> dict:
    payload["receipt_url"] = (
        url_for("receipts.customer", order_id=order.id) if payload.get("status") == "paid" else None
    )
    return payload


def _real_qr_image(qr: dict) -> str | None:
    """Use only an image Razorpay returned. Never encode a Checkout or UPI string."""
    for key in ("image_url", "image_content"):
        src = _image_src(qr.get(key))
        if src:
            return src
    return None


def _image_src(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.startswith(("https://", "http://", "data:image/")):
        return text
    return None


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
    response = current_app.make_response(render_template(
        "display/qr.html",
        api_url=url_for("display.qr_status", token=scoped_token) if scoped_token else url_for("display.qr_status"),
    ))
    return _no_store(response)


@bp.route("/api/display/qr")
def qr_status():
    token = request.args.get("token")
    if token:
        order_id = _token_order_id(token)
        if order_id is None:
            response = jsonify(_idle_payload())
            _no_store(response)
            return response
    else:
        response = jsonify(_idle_payload())
        _no_store(response)
        return response
    response = jsonify(_display_state(order_id))
    _no_store(response)
    return response


def _no_store(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response
