"""Payments.

Cash can be settled immediately, including a cash sale captured offline.

UPI and Razorpay stay PENDING until a Razorpay signature checks out and the
gateway confirms a captured payment for the same integer-paise amount. An
offline UPI/Razorpay order is never marked PAID, even if a later request asks
for it. The only way an offline order becomes PAID is an explicit cash
settlement (the method on the books is then CASH).
"""

import base64
import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

from flask import current_app
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.order import Order
from app.models.payment import Payment, PaymentEvent
from app.services.audit import record_audit
from app.services.receipt_service import ensure_jobs

logger = logging.getLogger("phoenix_broast.payments")


class PaymentError(Exception):
    pass


def _mark_paid(order: Order, payment: Payment) -> None:
    """Single place that sets PAID. Refuses offline non-cash settlements."""
    if order.source == Order.SOURCE_OFFLINE and payment.method != Payment.METHOD_CASH:
        payment.status = Payment.STATUS_PENDING
        order.status = Order.STATUS_PENDING
        order.payment_method = payment.method
        raise PaymentError("Offline UPI and Razorpay orders stay unpaid until a verified online payment.")
    payment.status = Payment.STATUS_PAID
    order.status = Order.STATUS_PAID
    if order.payment_method != "SPLIT":
        order.payment_method = payment.method
    ensure_jobs(order)


def open_payment(order: Order, method: str) -> Payment:
    if method == Payment.METHOD_RAZORPAY:
        method = Payment.METHOD_UPI
    if method not in (Payment.METHOD_CASH, Payment.METHOD_UPI):
        raise PaymentError("Unknown payment method.")
    if order.source == Order.SOURCE_OFFLINE and method != Payment.METHOD_CASH:
        raise PaymentError("Offline orders support cash only. UPI requires an online Razorpay QR.")
    payment = Payment(
        order=order,
        amount_paise=int(order.total_paise),
        method=method,
        status=Payment.STATUS_PENDING,
    )
    order.payment_method = method
    db.session.add(payment)
    if method == Payment.METHOD_CASH:
        _mark_paid(order, payment)
    else:
        # Client-supplied status is ignored. Non-cash stays unpaid.
        order.status = Order.STATUS_PENDING
        if order.source == Order.SOURCE_ONLINE:
            db.session.flush()
            if method == Payment.METHOD_UPI:
                _try_create_upi_qr(payment)
    return payment


def open_split_payment(order: Order, *, cash_paise: int, upi_paise: int) -> tuple[Payment | None, Payment | None]:
    """Persist a split tender as separate cash and UPI payment components."""
    cash_paise, upi_paise = int(cash_paise), int(upi_paise)
    if order.source == Order.SOURCE_OFFLINE:
        raise PaymentError("Split payments must be completed online.")
    if cash_paise < 0 or upi_paise < 0 or cash_paise + upi_paise != int(order.total_paise):
        raise PaymentError("Cash and UPI portions must add up to the order total.")

    order.payment_method = "SPLIT"
    cash_payment = None
    upi_payment = None
    if cash_paise > 0 or upi_paise == 0:
        cash_payment = Payment(
            order=order,
            amount_paise=cash_paise,
            method=Payment.METHOD_CASH,
            status=Payment.STATUS_PAID,
        )
        db.session.add(cash_payment)
    if upi_paise > 0:
        upi_payment = Payment(
            order=order,
            amount_paise=upi_paise,
            method=Payment.METHOD_UPI,
            status=Payment.STATUS_PENDING,
        )
        db.session.add(upi_payment)
        order.status = Order.STATUS_PENDING
        db.session.flush()
        _try_create_upi_qr(upi_payment)
    else:
        # Cash covers the full bill (including the zero-total edge case).
        _mark_paid(order, cash_payment)
    return cash_payment, upi_payment


def settle_as_cash(order: Order) -> Order:
    """Record that a still-unpaid order was collected in cash."""
    if order.status == Order.STATUS_PAID:
        return order
    if order.status not in (Order.STATUS_PENDING,):
        raise PaymentError("This order can no longer be collected.")
    if order.payment_method == "SPLIT":
        cash_collected = sum(
            int(payment.amount_paise or 0)
            for payment in order.payments
            if payment.method == Payment.METHOD_CASH and payment.status == Payment.STATUS_PAID
        )
        remaining = int(order.total_paise) - cash_collected
        if remaining < 0:
            raise PaymentError("Recorded cash exceeds the order total. Review the payment ledger.")
        payment = db.session.scalar(
            select(Payment)
            .where(Payment.order_id == order.id, Payment.status == Payment.STATUS_PENDING)
            .order_by(Payment.id.desc())
        )
        if payment is None:
            payment = Payment(order=order, amount_paise=remaining, method=Payment.METHOD_CASH, status=Payment.STATUS_PENDING)
            db.session.add(payment)
        payment.method = Payment.METHOD_CASH
        payment.amount_paise = remaining
        # A late gateway webhook must not reinterpret this cashier-confirmed
        # cash component as a second UPI collection.
        payment.razorpay_order_id = None
        payment.razorpay_payment_id = None
        payment.razorpay_signature = None
        _mark_paid(order, payment)
        record_audit("payment_cash", entity="order", entity_id=order.id, detail=order.order_number)
        db.session.commit()
        return order
    payment = db.session.scalar(
        select(Payment)
        .where(Payment.order_id == order.id, Payment.status == Payment.STATUS_PENDING)
        .order_by(Payment.id.desc())
    )
    if payment is None:
        payment = Payment(
            order=order,
            amount_paise=int(order.total_paise),
            method=Payment.METHOD_CASH,
            status=Payment.STATUS_PENDING,
        )
        db.session.add(payment)
    payment.method = Payment.METHOD_CASH
    payment.amount_paise = int(order.total_paise)
    _mark_paid(order, payment)
    record_audit("payment_cash", entity="order", entity_id=order.id, detail=order.order_number)
    db.session.commit()
    return order


def verify_checkout(order: Order, *, razorpay_order_id: str, razorpay_payment_id: str, razorpay_signature: str) -> Order:
    """Mark a gateway order paid only after signature and amount checks."""
    if order.source == Order.SOURCE_OFFLINE:
        raise PaymentError("Offline UPI and Razorpay orders cannot be marked paid.")
    if order.status == Order.STATUS_PAID:
        return order
    secret = current_app.config.get("RAZORPAY_KEY_SECRET") or ""
    if not secret:
        raise PaymentError("Razorpay is not configured. This order is still unpaid.")
    payment = _gateway_payment(order)
    if not payment or payment.razorpay_order_id != razorpay_order_id:
        raise PaymentError("This payment does not belong to the order. It is still unpaid.")
    message = f"{razorpay_order_id}|{razorpay_payment_id}".encode()
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, razorpay_signature or ""):
        raise PaymentError("The payment signature did not match. The order is still unpaid.")
    remote = _fetch_gateway_payment(razorpay_payment_id)
    if int(remote.get("amount") or -1) != int(payment.amount_paise):
        raise PaymentError("The captured amount does not match the order. It is still unpaid.")
    if remote.get("order_id") != razorpay_order_id or remote.get("currency") != "INR":
        raise PaymentError("The gateway payment does not match this order. It is still unpaid.")
    if remote.get("status") != "captured":
        raise PaymentError("The payment is not captured yet. The order is still unpaid.")
    payment.razorpay_payment_id = razorpay_payment_id
    payment.razorpay_signature = razorpay_signature
    _mark_paid(order, payment)
    record_audit("payment_verified", entity="order", entity_id=order.id, detail=order.order_number)
    db.session.commit()
    return order


def handle_webhook(raw: bytes, signature_header: str | None) -> tuple[str, int]:
    """Idempotent Razorpay webhook. Invalid signatures never settle an order."""
    secret = current_app.config.get("RAZORPAY_WEBHOOK_SECRET") or ""
    if not secret or not signature_header:
        return "rejected", 400
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature_header):
        logger.info("razorpay webhook signature rejected")
        return "rejected", 400
    try:
        payload = json.loads(raw.decode() or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "rejected", 400
    event_id = str(payload.get("id") or "").strip()
    if not event_id:
        return "rejected", 400
    if db.session.scalar(select(PaymentEvent.id).where(PaymentEvent.gateway_event_id == event_id)):
        return "duplicate", 200

    event = PaymentEvent(
        event_type=str(payload.get("event") or "unknown")[:64],
        gateway_event_id=event_id[:128],
        raw_payload=raw.decode(errors="replace")[:20000],
        status="PROCESSED",
    )
    db.session.add(event)
    try:
        _apply_webhook_event(payload, event)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return "duplicate", 200
    except PaymentError:
        event.status = "IGNORED"
        db.session.commit()
        return "ignored", 200
    return "ok", 200


def _apply_webhook_event(payload: dict, event: PaymentEvent) -> None:
    kind = payload.get("event")
    if kind == "qr_code.credited":
        _apply_qr_credited(payload, event)
        return
    if kind in ("qr_code.closed", "qr_code.expired"):
        qr_entity = (((payload.get("payload") or {}).get("qr_code") or {}).get("entity") or {})
        payment = _payment_for_qr(str(qr_entity.get("id") or ""))
        if payment is not None:
            event.payment = payment
        event.status = "IGNORED"
        return
    entity = (((payload.get("payload") or {}).get("payment") or {}).get("entity") or {})
    rp_order_id = entity.get("order_id")
    if not rp_order_id:
        event.status = "IGNORED"
        return
    payment = db.session.scalar(select(Payment).where(Payment.razorpay_order_id == rp_order_id))
    if payment is None:
        event.status = "IGNORED"
        return
    event.payment = payment
    order = payment.order
    if order.source == Order.SOURCE_OFFLINE:
        event.status = "IGNORED"
        record_audit(
            "payment_offline_ignored",
            entity="order",
            entity_id=order.id,
            detail="Webhook did not mark an offline non-cash order paid.",
        )
        return
    if kind == "payment.failed":
        payment.status = Payment.STATUS_FAILED
        event.status = "PROCESSED"
        return
    if kind != "payment.captured":
        event.status = "IGNORED"
        return
    if int(entity.get("amount") or -1) != int(payment.amount_paise) or entity.get("currency") != "INR":
        payment.status = Payment.STATUS_FAILED
        event.status = "FAILED"
        return
    payment.razorpay_payment_id = str(entity.get("id") or "")[:80] or None
    payment.gateway_event_id = event.gateway_event_id
    _mark_paid(order, payment)
    record_audit("payment_webhook", entity="order", entity_id=order.id, detail=order.order_number)


def _payment_for_qr(qr_id: str) -> Payment | None:
    if not qr_id:
        return None
    rows = db.session.scalars(
        select(PaymentEvent).where(PaymentEvent.event_type == "upi_qr_created")
        .order_by(PaymentEvent.id.desc()).limit(1000)
    ).all()
    for row in rows:
        try:
            if json.loads(row.raw_payload or "{}").get("qr_code_id") == qr_id:
                return row.payment
        except (TypeError, json.JSONDecodeError):
            continue
    return None


def _apply_qr_credited(payload: dict, event: PaymentEvent) -> None:
    body = payload.get("payload") or {}
    qr_entity = ((body.get("qr_code") or {}).get("entity") or {})
    payment_entity = ((body.get("payment") or {}).get("entity") or {})
    qr_id = str(qr_entity.get("id") or "")
    payment = _payment_for_qr(qr_id)
    if payment is None:
        event.status = "IGNORED"
        return
    event.payment = payment
    qr_created = db.session.scalar(select(PaymentEvent).where(
        PaymentEvent.payment_id == payment.id,
        PaymentEvent.event_type == "upi_qr_created",
    ).order_by(PaymentEvent.id.desc()).limit(1))
    try:
        qr_data = json.loads(qr_created.raw_payload or "{}") if qr_created else {}
    except (TypeError, json.JSONDecodeError):
        qr_data = {}
    if qr_data.get("qr_code_id") != qr_id or not qr_data.get("active", True):
        event.status = "IGNORED"
        return
    order = payment.order
    amount = payment_entity.get("amount")
    if (order.source != Order.SOURCE_ONLINE or payment.method != Payment.METHOD_UPI
            or payment.status != Payment.STATUS_PENDING or order.status != Order.STATUS_PENDING
            or int(amount or -1) != int(payment.amount_paise)
            or payment_entity.get("currency") != "INR"):
        event.status = "IGNORED"
        return
    payment.razorpay_payment_id = str(payment_entity.get("id") or "")[:80] or None
    payment.gateway_event_id = event.gateway_event_id
    _mark_paid(order, payment)
    record_audit("payment_webhook", entity="order", entity_id=order.id, detail=order.order_number)


def _gateway_payment(order: Order) -> Payment | None:
    return db.session.scalar(
        select(Payment)
        .where(Payment.order_id == order.id, Payment.method.in_((Payment.METHOD_UPI, Payment.METHOD_RAZORPAY)))
        .order_by(Payment.id.desc())
    )


def _try_create_gateway_order(payment: Payment) -> None:
    if payment.order.source == Order.SOURCE_OFFLINE:
        return
    key_id = current_app.config.get("RAZORPAY_KEY_ID") or ""
    key_secret = current_app.config.get("RAZORPAY_KEY_SECRET") or ""
    if not key_id or not key_secret:
        return
    if int(payment.amount_paise) < 100:
        return
    body = json.dumps(
        {
            "amount": int(payment.amount_paise),
            "currency": "INR",
            "receipt": payment.order.order_number[:40],
            "payment_capture": 1,
        }
    ).encode()
    token = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
    request = urllib.request.Request(
        "https://api.razorpay.com/v1/orders",
        data=body,
        headers={"Authorization": f"Basic {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read().decode())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        logger.info("razorpay order create failed: %s", exc.__class__.__name__)
        return
    order_id = str(data.get("id") or "")
    if order_id:
        payment.razorpay_order_id = order_id[:80]


def _try_create_upi_qr(payment: Payment) -> None:
    """Create a fixed, single-use Razorpay UPI QR and store its response in the existing event ledger."""
    if payment.order.source != Order.SOURCE_ONLINE:
        raise PaymentError("UPI QR payments must be created online.")
    if int(payment.amount_paise) < 100:
        raise PaymentError("Razorpay UPI QR requires an amount of at least ₹1.00.")
    if db.session.scalar(select(PaymentEvent.id).where(
        PaymentEvent.payment_id == payment.id, PaymentEvent.event_type == "upi_qr_created"
    )):
        return
    key_id = current_app.config.get("RAZORPAY_KEY_ID") or ""
    key_secret = current_app.config.get("RAZORPAY_KEY_SECRET") or ""
    if not key_id or not key_secret:
        raise PaymentError("Razorpay is not configured. UPI QR checkout is unavailable; choose Cash or configure Razorpay.")
    body = json.dumps({
        "type": "upi_qr", "name": f"Phoenix {payment.order.order_number}"[:40],
        "usage": "single_use", "fixed_amount": True,
        "payment_amount": int(payment.amount_paise),
        "close_by": int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
        "description": f"Order {payment.order.order_number}"[:255],
        "notes": {"order_code": payment.order.order_number},
    }).encode()
    token = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
    request = urllib.request.Request(
        "https://api.razorpay.com/v1/payments/qr_codes", data=body,
        headers={"Authorization": f"Basic {token}", "Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read().decode())
    except (urllib.error.URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.info("razorpay QR create failed: %s", exc.__class__.__name__)
        raise PaymentError("Razorpay could not create the UPI QR. Please retry or take cash.") from exc
    if not isinstance(data, dict):
        raise PaymentError("Razorpay returned an invalid UPI QR response. Please retry or take cash.")
    qr_id = str(data.get("id") or "")
    if not qr_id or not (data.get("image_url") or data.get("qr_string")):
        raise PaymentError("Razorpay did not return a usable UPI QR. Please retry or take cash.")
    # The latest newly-created QR is the one mirrored to the shared customer display.
    for previous in db.session.scalars(select(PaymentEvent).where(
        PaymentEvent.event_type == "upi_qr_created"
    ).order_by(PaymentEvent.id.desc()).limit(100)).all():
        try:
            previous_data = json.loads(previous.raw_payload or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if previous_data.get("active"):
            previous_data["active"] = False
            previous.raw_payload = json.dumps(previous_data)[:20000]
    db.session.add(PaymentEvent(
        payment=payment, event_type="upi_qr_created",
        gateway_event_id=f"local-upi-qr-{payment.id}"[:128],
        raw_payload=json.dumps({
            "qr_code_id": qr_id, "image_url": data.get("image_url"),
            "qr_string": data.get("qr_string"), "status": data.get("status"), "active": True,
            "close_by": data.get("close_by"),
        })[:20000], status="PROCESSED",
    ))


def _fetch_gateway_payment(razorpay_payment_id: str) -> dict:
    key_id = current_app.config.get("RAZORPAY_KEY_ID") or ""
    key_secret = current_app.config.get("RAZORPAY_KEY_SECRET") or ""
    if not key_id or not key_secret:
        raise PaymentError("Razorpay is not configured. This order is still unpaid.")
    token = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
    request = urllib.request.Request(
        f"https://api.razorpay.com/v1/payments/{urllib.parse.quote(razorpay_payment_id, safe='')}",
        headers={"Authorization": f"Basic {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read().decode())
    except (urllib.error.URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.info("razorpay payment fetch failed: %s", exc.__class__.__name__)
        raise PaymentError("The gateway payment could not be confirmed. The order is still unpaid.") from exc
    if not isinstance(data, dict):
        raise PaymentError("The gateway payment could not be confirmed. The order is still unpaid.")
    return data
