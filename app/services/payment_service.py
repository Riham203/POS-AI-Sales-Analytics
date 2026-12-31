"""Payments.

Cash can be settled immediately, including a cash sale captured offline.

UPI stays PENDING until Razorpay confirms a captured payment for the same
integer-paise amount. The customer screen prefers a single-use UPI QR. If QR
creation is refused, that same pending payment falls back to a Razorpay order
and Checkout. An offline UPI/Razorpay order is never marked PAID. The only way
an offline order becomes PAID is an explicit cash settlement (the method on
the books is then CASH).
"""

import base64
import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation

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


class PaymentConflict(PaymentError):
    """The order changed before the requested payment action."""


class _GatewayCallError(Exception):
    """Razorpay HTTP failure. status and description are safe to log."""

    def __init__(self, status: int | None, description: str):
        self.status = status
        self.description = (description or "razorpay_error")[:300]
        super().__init__(self.description)


def _mark_paid(order: Order, payment: Payment) -> None:
    """Single place that sets PAID. Refuses offline non-cash settlements."""
    if order.status == Order.STATUS_PAID and payment.status == Payment.STATUS_PAID:
        return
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


def _locked_order(order: Order) -> Order:
    return db.session.scalar(select(Order).where(Order.id == order.id).with_for_update()
                             .execution_options(populate_existing=True))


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
    else:
        # Cash covers the full bill (including the zero-total edge case).
        _mark_paid(order, cash_payment)
    return cash_payment, upi_payment


def settle_as_cash(order: Order) -> Order:
    """Record that a still-unpaid order was collected in cash."""
    order = _locked_order(order)
    if order.status == Order.STATUS_PAID:
        return order
    if order.status not in (Order.STATUS_PENDING,):
        raise PaymentError("This order can no longer be collected.")
    if any(p.status == Payment.STATUS_PENDING and p.method in (Payment.METHOD_UPI, Payment.METHOD_RAZORPAY)
           for p in order.payments):
        raise PaymentError("Cancel the UPI QR before collecting cash.")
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


def cancel_upi_qr(order_id: int) -> Order:
    """Close the gateway QR and cancel its pending ledger leg in one DB transaction."""
    order = db.session.scalar(select(Order).where(Order.id == order_id).with_for_update()
                              .execution_options(populate_existing=True))
    if order is None:
        raise PaymentError("Order not found.")
    if order.status == Order.STATUS_PAID:
        raise PaymentConflict("Payment already received. Refresh to open the receipt.")
    if order.status == Order.STATUS_CANCELLED:
        return order
    if order.status != Order.STATUS_PENDING:
        raise PaymentConflict("This order can no longer be cancelled.")
    payments = db.session.scalars(select(Payment).where(
        Payment.order_id == order.id, Payment.method.in_((Payment.METHOD_UPI, Payment.METHOD_RAZORPAY))
    ).with_for_update().execution_options(populate_existing=True)).all()
    if any(p.status == Payment.STATUS_PAID for p in payments):
        raise PaymentConflict("UPI payment already received. Refresh to check the receipt.")
    pending = [p for p in payments if p.status == Payment.STATUS_PENDING]
    if not pending:
        raise PaymentConflict("There is no pending UPI payment to cancel.")
    for payment in pending:
        qr_id = _qr_id_for_payment(payment)
        if qr_id:
            _close_razorpay_qr(qr_id)
        payment.status = Payment.STATUS_FAILED
        # Retain the original identifiers for late settlement correlation.
        for row in db.session.scalars(select(PaymentEvent).where(
            PaymentEvent.payment_id == payment.id, PaymentEvent.event_type == "upi_qr_created"
        )):
            try:
                metadata = json.loads(row.raw_payload or "{}")
                if isinstance(metadata, dict):
                    metadata["active"] = False
                    row.raw_payload = json.dumps(metadata, separators=(",", ":"))
            except (TypeError, json.JSONDecodeError):
                pass
        db.session.add(PaymentEvent(
            payment=payment, event_type="upi_qr_cancelled",
            gateway_event_id=f"local-upi-cancel-{payment.id}",
            raw_payload=json.dumps({"qr_code_id": qr_id, "order_code": order.order_number}),
            status="PROCESSED",
        ))
    order.status = Order.STATUS_CANCELLED
    record_audit("upi_qr_cancelled", entity="order", entity_id=order.id, detail=order.order_number)
    db.session.commit()
    return order


def resume_cancelled_order(order_id: int, method: str) -> Order:
    """Explicitly collect the remaining balance after a QR cancellation."""
    order = db.session.scalar(select(Order).where(Order.id == order_id).with_for_update()
                              .execution_options(populate_existing=True))
    if order is None or order.status != Order.STATUS_CANCELLED:
        raise PaymentConflict("This order is no longer cancelled. Refresh its status.")
    cancelled_attempt = db.session.scalar(select(PaymentEvent.id).join(Payment, PaymentEvent.payment_id == Payment.id)
        .where(Payment.order_id == order.id, PaymentEvent.event_type == "upi_qr_cancelled").limit(1))
    if cancelled_attempt is None:
        raise PaymentConflict("This order was not cancelled through the UPI QR flow.")
    if method not in (Payment.METHOD_CASH, Payment.METHOD_UPI):
        raise PaymentError("Choose Cash or UPI.")
    paid = sum(int(p.amount_paise or 0) for p in order.payments if p.status == Payment.STATUS_PAID)
    remaining = int(order.total_paise) - paid
    if remaining <= 0:
        raise PaymentConflict("No balance remains. Refresh the order.")
    order.status = Order.STATUS_PENDING
    payment = Payment(order=order, amount_paise=remaining, method=method, status=Payment.STATUS_PENDING)
    db.session.add(payment)
    db.session.flush()
    if method == Payment.METHOD_CASH:
        order.payment_method = Payment.METHOD_CASH
        order.notes = f"cash_received_paise={int(order.total_paise)};change_due_paise=0"
        _mark_paid(order, payment)
    else:
        order.payment_method = Payment.METHOD_UPI
    record_audit("upi_cancel_resume", entity="order", entity_id=order.id, detail=f"{order.order_number} {method}")
    db.session.commit()
    return order


def verify_checkout(order: Order, *, razorpay_order_id: str, razorpay_payment_id: str, razorpay_signature: str) -> Order:
    """Mark a gateway order paid only after signature and amount checks."""
    order = _locked_order(order)
    if order.source == Order.SOURCE_OFFLINE:
        raise PaymentError("Offline UPI and Razorpay orders cannot be marked paid.")
    if order.status == Order.STATUS_PAID:
        return order
    if order.status != Order.STATUS_PENDING:
        raise PaymentError("This payment request was cancelled. Contact the cashier for review.")
    secret = current_app.config.get("RAZORPAY_KEY_SECRET") or ""
    if not secret:
        raise PaymentError("Razorpay is not configured. This order is still unpaid.")
    payment = _gateway_payment(order)
    if not payment or payment.status != Payment.STATUS_PENDING or payment.razorpay_order_id != razorpay_order_id:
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
    if not _webhook_signature_ok(secret, raw if isinstance(raw, bytes) else b"", signature_header):
        untrusted_event = _untrusted_webhook_event_type(raw)
        logger.warning(
            "razorpay webhook event_type=%s signature_valid=false extracted_ids={} matched_order_number=none final_status=rejected body_bytes=%s",
            untrusted_event, len(raw or b""),
        )
        return "rejected", 400
    try:
        payload = json.loads(raw.decode() or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "rejected", 400
    if not isinstance(payload, dict):
        return "rejected", 400
    event_id = str(payload.get("id") or "").strip()
    event_kind = str(payload.get("event") or "unknown")[:64]
    extracted_ids = _extract_webhook_identifiers(payload)
    extracted_json = json.dumps(extracted_ids, separators=(",", ":"), sort_keys=True)
    logger.info(
        "razorpay webhook event_type=%s signature_valid=true extracted_ids=%s",
        event_kind, extracted_json,
    )
    if not event_id or len(event_id) > 128:
        logger.warning(
            "razorpay webhook event_type=%s signature_valid=true extracted_ids=%s matched_order_number=none final_status=invalid_event_id",
            event_kind, extracted_json,
        )
        return "rejected", 400
    existing = db.session.scalar(select(PaymentEvent).where(PaymentEvent.gateway_event_id == event_id))
    if existing is not None:
        if existing.status == "IGNORED" and existing.payment_id is None:
            try:
                _apply_webhook_event(payload, existing)
                db.session.commit()
                if existing.payment_id is not None and existing.status == "PROCESSED":
                    matched = existing.payment
                    logger.info(
                        "razorpay webhook event_type=%s signature_valid=true extracted_ids=%s event_id=%s matched_order_number=%s payment_row_id=%s final_status=%s",
                        event_kind, extracted_json, event_id[:128],
                        matched.order.order_number if matched and matched.order else "unmatched",
                        matched.id if matched else "none",
                        matched.order.status if matched and matched.order else "unchanged",
                    )
                    return "reprocessed", 200
            except (IntegrityError, PaymentError):
                db.session.rollback()
            except Exception:
                db.session.rollback()
                logger.exception("razorpay ignored-event reprocess failed event=%s event_id=%s", event_kind, event_id[:128])
                return "error", 500
        existing_payment = existing.payment
        logger.info(
            "razorpay webhook event_type=%s signature_valid=true extracted_ids=%s event_id=%s result=duplicate matched_order_number=%s payment_row_id=%s final_status=%s",
            event_kind, extracted_json, event_id[:128],
            existing_payment.order.order_number if existing_payment and existing_payment.order else "unmatched",
            existing_payment.id if existing_payment else "none",
            existing_payment.order.status if existing_payment and existing_payment.order else "unchanged",
        )
        return "duplicate", 200

    event = PaymentEvent(
        event_type=event_kind,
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
        logger.info(
            "razorpay webhook event_type=%s signature_valid=true extracted_ids=%s event_id=%s matched_order_number=none final_status=duplicate_race",
            event_kind, extracted_json, event_id[:128],
        )
        return "duplicate", 200
    except PaymentError:
        event.status = "IGNORED"
        db.session.commit()
        logger.warning(
            "razorpay webhook event_type=%s signature_valid=true extracted_ids=%s event_id=%s matched_order_number=none final_status=ignored_payment_error",
            event_kind, extracted_json, event_id[:128],
        )
        return "ignored", 200
    except Exception:
        db.session.rollback()
        logger.exception("razorpay webhook processing failed event=%s event_id=%s", event_kind, event_id[:128])
        return "error", 500
    matched = event.payment
    logger.info(
        "razorpay webhook event_type=%s signature_valid=true extracted_ids=%s event_id=%s matched_order_number=%s payment_row_id=%s event_status=%s final_status=%s",
        event_kind, extracted_json, event_id[:128],
        matched.order.order_number if matched and matched.order else "unmatched",
        matched.id if matched else "none",
        event.status,
        matched.order.status if matched and matched.order else "unchanged",
    )
    return ("ignored" if event.status == "IGNORED" else "failed" if event.status == "FAILED" else "ok"), 200


def handle_cashfree_webhook(raw: bytes, timestamp: str, signature_header: str) -> str:
    """Verify and apply Cashfree payment notifications from the untouched request bytes.

    Every request is safe to acknowledge at the HTTP layer; invalid signatures
    and non-payment test payloads are logged by the route but never persisted as
    payment credits. Cashfree's signature is base64(HMAC-SHA256(secret,
    timestamp + raw_body)).
    """
    secret = (current_app.config.get("CASHFREE_WEBHOOK_SECRET") or "").strip()
    if not secret:
        secret = (current_app.config.get("CASHFREE_SECRET_KEY") or "").strip()
    timestamp = str(timestamp or "")
    signature = str(signature_header or "").strip()
    if not secret or not timestamp or not signature:
        return "rejected_signature"
    expected = base64.b64encode(
        hmac.new(secret.encode(), timestamp.encode() + (raw if isinstance(raw, bytes) else b""), hashlib.sha256).digest()
    ).decode("ascii")
    if not hmac.compare_digest(expected, signature):
        return "rejected_signature"
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "ignored_invalid_json"
    if not isinstance(payload, dict):
        return "ignored_invalid_payload"
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    payment_data = data.get("payment") if isinstance(data.get("payment"), dict) else {}
    order_data = data.get("order") if isinstance(data.get("order"), dict) else {}
    cf_payment_id = str(
        payment_data.get("cf_payment_id") or payment_data.get("payment_id")
        or payload.get("event_id") or payload.get("id") or ""
    ).strip()
    if not cf_payment_id:
        return "ignored_test_or_missing_payment_id"
    event_id = ("cashfree:" + cf_payment_id)[:128]
    if db.session.scalar(select(PaymentEvent.id).where(PaymentEvent.gateway_event_id == event_id)):
        return "duplicate"

    event_kind = str(payload.get("type") or payload.get("event") or "PAYMENT_WEBHOOK").upper()
    payment_status = str(payment_data.get("payment_status") or payment_data.get("status") or "").upper()
    payment = _cashfree_match_payment(order_data, payment_data)
    if payment is None:
        return "ignored_unmatched_payment"
    if payment.method != Payment.METHOD_UPI or payment.order.source != Order.SOURCE_ONLINE:
        return "ignored_not_online_upi"
    if payment_status != "SUCCESS" or "SUCCESS" not in event_kind:
        return "ignored_non_success"
    amount_paise = _cashfree_amount_paise(payment_data.get("payment_amount"))
    currency = str(payment_data.get("payment_currency") or payment_data.get("currency") or "INR").upper()
    if amount_paise is None or amount_paise <= 0 or currency != "INR":
        return "ignored_invalid_amount"

    event = PaymentEvent(
        payment=payment,
        event_type="cashfree.payment_success",
        gateway_event_id=event_id,
        # Store the signed payload and the validated integer-paise amount used
        # by the receipt gate. No schema field or migration is necessary.
        raw_payload=json.dumps({"cashfree_payload": payload, "paid_paise": amount_paise}, separators=(",", ":"))[:20000],
        status="PROCESSED",
    )
    db.session.add(event)
    try:
        db.session.flush()
        paid_paise = cashfree_paid_paise(payment)
        expected_upi_paise = int(payment.amount_paise or 0)
        if paid_paise >= expected_upi_paise:
            if payment.status != Payment.STATUS_PAID:
                payment.gateway_event_id = event_id
                _mark_paid(payment.order, payment)
        else:
            event.status = "PROCESSED"
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return "duplicate"
    except Exception:
        db.session.rollback()
        logger.exception("cashfree webhook update failed")
        return "processing_error"
    return "paid" if paid_paise >= expected_upi_paise else "partial"


def _cashfree_match_payment(order_data: dict, payment_data: dict) -> Payment | None:
    notes = order_data.get("order_tags") if isinstance(order_data.get("order_tags"), dict) else {}
    code = str(
        notes.get("order_code") or notes.get("phoenix_order_code")
        or order_data.get("order_id") or payment_data.get("order_id") or ""
    ).strip()[:32]
    if not code:
        return None
    order = db.session.scalar(select(Order).where(Order.order_number == code))
    if order is None:
        return None
    return db.session.scalar(
        select(Payment).where(
            Payment.order_id == order.id,
            Payment.method == Payment.METHOD_UPI,
        ).order_by(Payment.id.desc()).with_for_update()
    )


def _cashfree_amount_paise(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        amount = Decimal(str(value)) * 100
        if not amount.is_finite() or amount != amount.to_integral_value():
            return None
        return int(amount)
    except (InvalidOperation, TypeError, ValueError):
        return None


def cashfree_paid_paise(payment: Payment) -> int:
    """Sum unique, verified Cashfree success callbacks for this UPI ledger row."""
    rows = db.session.scalars(select(PaymentEvent).where(
        PaymentEvent.payment_id == payment.id,
        PaymentEvent.event_type == "cashfree.payment_success",
    )).all()
    total = 0
    for row in rows:
        try:
            amount = json.loads(row.raw_payload or "{}").get("paid_paise", 0)
            if isinstance(amount, int) and not isinstance(amount, bool) and amount > 0:
                total += amount
        except (TypeError, json.JSONDecodeError):
            continue
    return total


def upi_payment_progress(order: Order) -> tuple[int, int]:
    """Return expected and settled UPI paise across Razorpay and Cashfree ledgers."""
    upi_payments = [payment for payment in order.payments if payment.method in (Payment.METHOD_UPI, Payment.METHOD_RAZORPAY)]
    expected = sum(int(payment.amount_paise or 0) for payment in upi_payments)
    paid = 0
    for payment in upi_payments:
        if payment.status == Payment.STATUS_PAID:
            paid += int(payment.amount_paise or 0)
        else:
            paid += min(cashfree_paid_paise(payment), int(payment.amount_paise or 0))
    return expected, paid


def reconcile_order_settlement(order: Order) -> bool:
    """Repair stale order state from settled payment ledger rows, idempotently."""
    if order.status == Order.STATUS_PAID:
        return True
    if order.status != Order.STATUS_PENDING:
        return False
    paid_paise = 0
    settlement_payment = None
    for payment in order.payments:
        if payment.status == Payment.STATUS_PAID:
            paid_paise += int(payment.amount_paise or 0)
            settlement_payment = payment
        elif payment.method in (Payment.METHOD_UPI, Payment.METHOD_RAZORPAY):
            collected = cashfree_paid_paise(payment)
            if collected >= int(payment.amount_paise or 0) and int(payment.amount_paise or 0) > 0:
                payment.status = Payment.STATUS_PAID
                paid_paise += int(payment.amount_paise or 0)
                settlement_payment = payment
    if paid_paise < int(order.total_paise or 0) or int(order.total_paise or 0) <= 0:
        return False
    order.status = Order.STATUS_PAID
    if order.payment_method != "SPLIT" and settlement_payment is not None:
        order.payment_method = settlement_payment.method
    ensure_jobs(order)
    record_audit("payment_reconciled", entity="order", entity_id=order.id, detail=order.order_number)
    db.session.commit()
    logger.info(
        "payment settlement reconciled order_number=%s paid_paise=%s expected_paise=%s status=%s",
        order.order_number, paid_paise, int(order.total_paise or 0), order.status,
    )
    return True


def verify_razorpay_payment_for_order(order: Order, razorpay_payment_id: str) -> Order:
    """Staff-requested server-side fetch and linkage check for a captured payment."""
    order = _locked_order(order)
    payment_id = str(razorpay_payment_id or "").strip()
    if not payment_id.startswith("pay_") or len(payment_id) > 80:
        raise PaymentError("Enter a valid Razorpay payment ID.")
    if order.source != Order.SOURCE_ONLINE:
        raise PaymentError("Offline orders cannot be verified as UPI.")
    if reconcile_order_settlement(order):
        return order
    if order.status != Order.STATUS_PENDING:
        raise PaymentError("This payment request was cancelled. Contact the cashier for review.")
    payment = db.session.scalar(
        select(Payment).where(
            Payment.order_id == order.id,
            Payment.method.in_((Payment.METHOD_UPI, Payment.METHOD_RAZORPAY)),
        ).order_by(Payment.id.desc()).with_for_update()
    )
    if payment is None:
        raise PaymentError("There is no UPI payment to verify for this order.")
    if payment.status == Payment.STATUS_PAID and payment.razorpay_payment_id == payment_id:
        return order
    if payment.status != Payment.STATUS_PENDING:
        raise PaymentError("This UPI payment is no longer pending.")
    remote = _fetch_gateway_payment(payment_id)
    if _exact_paise(remote.get("amount")) != int(payment.amount_paise or 0) or remote.get("currency") != "INR":
        raise PaymentError("The captured payment amount or currency does not match this order.")
    if remote.get("status") != "captured":
        raise PaymentError("Razorpay has not captured this payment yet.")
    if remote.get("method") != "upi":
        raise PaymentError("The Razorpay payment is not a UPI payment.")
    notes = _note_map(remote)
    reference = str(remote.get("reference_id") or notes.get("reference_id") or notes.get("order_code") or "").strip()
    remote_order_id = str(remote.get("order_id") or "").strip()
    qr_id = str(remote.get("qr_code_id") or "").strip()
    local_qr_id = _qr_id_for_payment(payment)
    linked = (
        (payment.razorpay_order_id and remote_order_id == payment.razorpay_order_id)
        or (local_qr_id and (qr_id == local_qr_id or _razorpay_qr_contains_payment(local_qr_id, payment_id)))
        or reference == order.order_number
    )
    if not linked:
        raise PaymentError("That Razorpay payment is not linked to this order.")
    payment.razorpay_payment_id = payment_id
    payment.status = Payment.STATUS_PAID
    order.status = Order.STATUS_PAID
    if order.payment_method != "SPLIT":
        order.payment_method = payment.method
    event_id = ("razorpay-sync:" + payment_id)[:128]
    existing = db.session.scalar(select(PaymentEvent).where(PaymentEvent.gateway_event_id == event_id))
    if existing is None:
        db.session.add(PaymentEvent(
            payment=payment, event_type="payment.sync_verified", gateway_event_id=event_id,
            raw_payload=json.dumps({"payment_id": payment_id, "order_code": order.order_number, "amount_paise": int(payment.amount_paise)}),
            status="PROCESSED",
        ))
    ensure_jobs(order)
    record_audit("payment_sync_verified", entity="order", entity_id=order.id, detail=payment_id)
    db.session.commit()
    logger.info(
        "razorpay staff sync order_number=%s payment_row_id=%s razorpay_payment_id=%s status=%s",
        order.order_number, payment.id, payment_id, order.status,
    )
    return order


def _qr_id_for_payment(payment: Payment) -> str | None:
    row = db.session.scalar(select(PaymentEvent).where(
        PaymentEvent.payment_id == payment.id,
        PaymentEvent.event_type == "upi_qr_created",
    ).order_by(PaymentEvent.id.desc()).limit(1))
    try:
        data = json.loads(row.raw_payload or "{}") if row else {}
        return str(data.get("qr_code_id") or "") or None
    except (TypeError, json.JSONDecodeError):
        return None


def _razorpay_qr_contains_payment(qr_id: str, payment_id: str) -> bool:
    """Ask Razorpay to confirm a payment ID belongs to this dynamic QR."""
    key_id = current_app.config.get("RAZORPAY_KEY_ID") or ""
    key_secret = current_app.config.get("RAZORPAY_KEY_SECRET") or ""
    if not key_id or not key_secret or not qr_id or not payment_id:
        return False
    token = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
    path = f"/v1/payments/qr_codes/{urllib.parse.quote(qr_id, safe='')}/payments?count=100"
    request = urllib.request.Request(
        "https://api.razorpay.com" + path,
        headers={"Authorization": f"Basic {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            data = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        _log_gateway_failure("QR payment lookup", _GatewayCallError(int(exc.code), "lookup_failed"))
        return False
    except (urllib.error.URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    rows = data.get("items") or data.get("payments") or []
    return isinstance(rows, list) and any(
        isinstance(row, dict) and str(row.get("id") or "") == payment_id
        for row in rows
    )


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
    if kind in ("payment.captured", "order.paid", "payment.failed"):
        _apply_settlement_event(payload, event, kind)
        return
    event.status = "IGNORED"


def _webhook_signature_ok(secret: str, raw: bytes, signature_header: str | None) -> bool:
    """HMAC-SHA256 of the raw body, compared in constant time. Never logs the secret."""
    header = str(signature_header or "").strip()
    if not secret or not header:
        return False
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if len(header) != len(expected):
        return False
    return hmac.compare_digest(expected, header)


def _entity(payload: dict, name: str) -> dict:
    body = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    entity = ((body.get(name) or {}).get("entity") if isinstance(body.get(name), dict) else {}) or {}
    return entity if isinstance(entity, dict) else {}


def _note_map(entity: dict) -> dict:
    notes = entity.get("notes")
    if not isinstance(notes, dict):
        return {}
    return {str(key): value for key, value in notes.items() if isinstance(value, str)}


def _extract_webhook_identifiers(payload: dict) -> dict:
    """Return provider correlation identifiers only; never include full notes or secrets."""
    payment_entity = _entity(payload, "payment")
    order_entity = _entity(payload, "order")
    qr_entity = _entity(payload, "qr_code")
    notes: dict[str, str] = {}
    for entity in (payment_entity, order_entity, qr_entity):
        for key, value in _note_map(entity).items():
            if key in {
                "order_code", "phoenix_order_code", "reference_id", "qr_code_id",
                "order_id", "razorpay_order_id", "payment_id",
            } and value.strip():
                notes[key] = value.strip()[:128]
    provider_order_id = (
        payment_entity.get("order_id") or order_entity.get("id") or order_entity.get("order_id")
        or payload.get("order_id")
        or notes.get("razorpay_order_id") or notes.get("order_id")
    )
    qr_id = (
        qr_entity.get("id") or qr_entity.get("qr_id") or payment_entity.get("qr_code_id")
        or payment_entity.get("qr_id") or payload.get("qr_id") or notes.get("qr_code_id")
    )
    reference_id = (
        payment_entity.get("reference_id") or order_entity.get("reference_id")
        or qr_entity.get("reference_id") or payload.get("reference_id") or notes.get("reference_id")
    )
    order_code = (
        notes.get("order_code") or notes.get("phoenix_order_code")
        or order_entity.get("receipt") or order_entity.get("order_code")
    )
    result = {
        "payment_id": payment_entity.get("id") or notes.get("payment_id"),
        "order_id": provider_order_id,
        "qr_id": qr_id,
        "reference_id": reference_id or order_code,
        "order_code": order_code,
        "notes": notes,
    }
    return {
        key: (str(value).strip()[:128] if key != "notes" else value)
        for key, value in result.items()
        if value not in (None, "", {})
    }


def _apply_settlement_event(payload: dict, event: PaymentEvent, kind: str) -> None:
    """Settle one correlated UPI leg; handle_webhook commits it with the event row."""
    payment_entity = _entity(payload, "payment")
    order_entity = _entity(payload, "order")
    payment = _match_webhook_payment(payload, event)
    if payment is None:
        return
    if payment.status == Payment.STATUS_PAID and payment.order.status == Order.STATUS_PAID:
        event.status = "PROCESSED"
        return
    if payment.status != Payment.STATUS_PENDING or payment.order.status != Order.STATUS_PENDING:
        event.status = "FAILED"
        return
    if kind == "payment.failed":
        payment.status = Payment.STATUS_FAILED
        event.status = "PROCESSED"
        return
    if kind == "payment.captured":
        amount = _exact_paise(payment_entity.get("amount"))
        if amount != int(payment.amount_paise) or payment_entity.get("currency") != "INR":
            event.status = "FAILED"
            return
    else:
        amounts = [
            _exact_paise(value)
            for value in (order_entity.get("amount"), payment_entity.get("amount"))
            if value is not None
        ]
        currencies = [
            value for value in (order_entity.get("currency"), payment_entity.get("currency")) if value is not None
        ]
        linked_order = str(payment_entity.get("order_id") or "")
        rp_order_id = str(order_entity.get("id") or payment_entity.get("order_id") or "")
        mismatched = (
            not amounts
            or any(value is None or value != int(payment.amount_paise) for value in amounts)
            or not currencies
            or any(value != "INR" for value in currencies)
            or (linked_order and rp_order_id and linked_order != rp_order_id)
            or order_entity.get("status") not in (None, "paid")
        )
        if mismatched:
            event.status = "FAILED"
            return
    if payment_entity.get("id"):
        payment.razorpay_payment_id = str(payment_entity.get("id"))[:80]
    payment.gateway_event_id = event.gateway_event_id
    _mark_paid(payment.order, payment)
    record_audit("payment_webhook", entity="order", entity_id=payment.order.id, detail=payment.order.order_number)


def _match_webhook_payment(payload: dict, event: PaymentEvent) -> Payment | None:
    """Resolve Razorpay events in provider-ID-first order, then our stored references."""
    identifiers = _extract_webhook_identifiers(payload)
    rp_order_id = str(identifiers.get("order_id") or "").strip()
    gateway_payment_id = str(identifiers.get("payment_id") or "").strip()
    qr_id = str(identifiers.get("qr_id") or "").strip()
    notes = identifiers.get("notes") or {}
    order_codes = []
    for value in (
        identifiers.get("order_code"), identifiers.get("reference_id"),
        notes.get("order_code"), notes.get("phoenix_order_code"),
        notes.get("reference_id"),
    ):
        candidate = str(value or "").strip()[:32]
        if candidate and candidate not in order_codes:
            order_codes.append(candidate)
    found: list[tuple[str, Payment]] = []
    if gateway_payment_id:
        match = db.session.scalar(select(Payment).where(Payment.razorpay_payment_id == gateway_payment_id))
        if match is not None:
            found.append(("razorpay_payment_id", match))
    if rp_order_id:
        match = db.session.scalar(select(Payment).where(Payment.razorpay_order_id == rp_order_id))
        if match is not None:
            found.append(("razorpay_order_id", match))
    for order_code in order_codes:
        match = _upi_payment_for_order_code(order_code)
        if match is not None:
            found.append(("order_code", match))
    if qr_id:
        match = _payment_for_qr(qr_id)
        if match is not None:
            found.append(("qr_id", match))
    distinct = {item.id: item for _reason, item in found}
    order_ids = {item.order_id for item in distinct.values()}
    if len(order_ids) > 1:
        logger.info(
            "razorpay webhook correlation conflict event_type=%s signature_valid=true extracted_ids=%s matched_order_number=conflict final_status=ignored",
            event.event_type,
            json.dumps(identifiers, separators=(",", ":"), sort_keys=True),
        )
        event.status = "IGNORED"
        return None
    if len(distinct) > 1:
        # Distinct attempts can belong to the same business order. Prefer an
        # exact gateway payment, then QR or order reference, then the pending UPI leg.
        priority = {"razorpay_payment_id": 0, "qr_id": 1, "razorpay_order_id": 2, "order_code": 3}
        chosen_kind, payment = min(found, key=lambda row: priority.get(row[0], 9))
        same_order_pending = _upi_payment_for_order_code(payment.order.order_number)
        if same_order_pending is not None and same_order_pending.status == Payment.STATUS_PENDING:
            if chosen_kind == "order_code" or (chosen_kind not in ("razorpay_payment_id", "qr_id") and payment.status != Payment.STATUS_PENDING):
                payment = same_order_pending
    elif distinct:
        payment = next(iter(distinct.values()))
    else:
        # Last-resort reference mapping: a provider can put the merchant code in
        # payment.reference_id even when notes and order entities are omitted.
        payment = None
        for candidate in order_codes:
            payment = _upi_payment_for_order_code(candidate)
            if payment is not None:
                break
        if payment is None:
            logger.info(
                "razorpay webhook correlation unmatched event_type=%s signature_valid=true extracted_ids=%s matched_order_number=none final_status=ignored",
                event.event_type,
                json.dumps(identifiers, separators=(",", ":"), sort_keys=True),
            )
            event.status = "IGNORED"
            return None
    # Serialize distinct Razorpay callbacks for the same ledger row. The event
    # insert and these locks share the transaction committed by handle_webhook.
    order = db.session.scalar(
        select(Order).where(Order.id == payment.order_id).with_for_update()
        .execution_options(populate_existing=True)
    )
    if order is None:
        event.status = "IGNORED"
        return None
    payment = db.session.scalar(
        select(Payment).where(Payment.id == payment.id).with_for_update()
        .execution_options(populate_existing=True)
    )
    if payment is None:
        event.status = "IGNORED"
        return None
    payment.order = order
    event.payment = payment
    # Never accept a correlation that points at a non-UPI ledger row.
    if payment.method not in (Payment.METHOD_UPI, Payment.METHOD_RAZORPAY):
        event.status = "IGNORED"
        return None
    if order.source == Order.SOURCE_OFFLINE:
        event.status = "IGNORED"
        record_audit(
            "payment_offline_ignored",
            entity="order",
            entity_id=order.id,
            detail="Webhook did not mark an offline non-cash order paid.",
        )
        return None
    cancelled_attempt = db.session.scalar(select(PaymentEvent.id).where(
        PaymentEvent.payment_id == payment.id, PaymentEvent.event_type == "upi_qr_cancelled"
    ).limit(1)) is not None
    ambiguous_retry = (
        all(reason == "order_code" for reason, _ in found)
        and db.session.scalar(select(PaymentEvent.id).join(Payment, PaymentEvent.payment_id == Payment.id)
            .where(Payment.order_id == order.id, PaymentEvent.event_type == "upi_qr_cancelled").limit(1)) is not None
    )
    if order.status == Order.STATUS_CANCELLED or cancelled_attempt or ambiguous_retry:
        event.status = "IGNORED"
        if event.event_type in ("payment.captured", "order.paid", "qr_code.credited"):
            detail = (f"{order.order_number} event={event.gateway_event_id} payment_row={payment.id} "
                      f"gateway_payment={gateway_payment_id or 'unknown'}; review for refund")
            record_audit("payment_settlement_review", entity="order", entity_id=order.id, detail=detail)
            logger.warning("razorpay late or ambiguous settlement %s", detail)
        return None
    if payment.status == Payment.STATUS_PAID and order.status == Order.STATUS_PAID:
        event.status = "PROCESSED"
        return None
    return payment


def _upi_payment_for_order_code(order_code: str) -> Payment | None:
    """UPI leg of a cash, UPI, or split tender. Pending wins so a captured webhook settles the open balance."""
    order = db.session.scalar(select(Order).where(Order.order_number == order_code))
    if order is None:
        return None
    rows = db.session.scalars(
        select(Payment)
        .where(
            Payment.order_id == order.id,
            Payment.method.in_((Payment.METHOD_UPI, Payment.METHOD_RAZORPAY)),
        )
        .order_by(Payment.id.desc())
    ).all()
    pending = next((row for row in rows if row.status == Payment.STATUS_PENDING), None)
    return pending or (rows[0] if rows else None)


def _payment_for_qr(qr_id: str) -> Payment | None:
    if not qr_id:
        return None
    rows = db.session.scalars(
        select(PaymentEvent).where(PaymentEvent.event_type == "upi_qr_created")
        .order_by(PaymentEvent.id.desc()).limit(1000)
    ).all()
    for row in rows:
        try:
            local = json.loads(row.raw_payload or "{}")
            if isinstance(local, dict) and str(local.get("qr_code_id") or local.get("id") or "") == qr_id:
                return row.payment
        except (TypeError, json.JSONDecodeError):
            continue
    return None


def _apply_qr_credited(payload: dict, event: PaymentEvent) -> None:
    payment_entity = _entity(payload, "payment")
    identifiers = _extract_webhook_identifiers(payload)
    qr_id = str(identifiers.get("qr_id") or "").strip()
    payment = _match_webhook_payment(payload, event)
    if payment is None:
        if event.payment is None:
            event.status = "IGNORED"
        return
    event.payment = payment
    order = payment.order
    qr_created = db.session.scalar(select(PaymentEvent).where(
        PaymentEvent.payment_id == payment.id,
        PaymentEvent.event_type == "upi_qr_created",
    ).order_by(PaymentEvent.id.desc()).limit(1))
    try:
        qr_data = json.loads(qr_created.raw_payload or "{}") if qr_created else {}
    except (TypeError, json.JSONDecodeError):
        qr_data = {}
    stored_qr_id = str(qr_data.get("qr_code_id") or "").strip()
    reference_matches = any(
        str(identifiers.get(key) or "").strip() == order.order_number
        for key in ("reference_id", "order_code")
    )
    if (not stored_qr_id or (qr_id and stored_qr_id != qr_id)
            or (not qr_id and not reference_matches)):
        event.status = "FAILED"
        return
    if payment.status == Payment.STATUS_PAID and order.status == Order.STATUS_PAID:
        event.status = "PROCESSED"
        return
    amount = _exact_paise(payment_entity.get("amount"))
    if (order.source != Order.SOURCE_ONLINE or payment.method != Payment.METHOD_UPI
            or payment.status != Payment.STATUS_PENDING or order.status != Order.STATUS_PENDING
            or amount != int(payment.amount_paise)
            or payment_entity.get("currency") != "INR"):
        event.status = "FAILED"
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


def _exact_paise(value) -> int | None:
    if isinstance(value, bool) or isinstance(value, float):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _untrusted_webhook_event_type(raw: bytes) -> str:
    """Extract a bounded label for rejection logs only; never use it to process."""
    if not isinstance(raw, bytes) or len(raw) > 65536:
        return "unknown"
    try:
        payload = json.loads(raw.decode("utf-8"))
        value = payload.get("event") if isinstance(payload, dict) else None
        return "".join(ch for ch in str(value or "unknown")[:64] if ch.isalnum() or ch in "._-") or "unknown"
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "unknown"


def _log_gateway_failure(action: str, exc: _GatewayCallError) -> None:
    # HTTP status and Razorpay's error.description only. Never keys or secrets.
    logger.info(
        "razorpay %s failed: status=%s description=%s",
        action,
        exc.status if exc.status is not None else "none",
        exc.description,
    )


def _error_description(raw: bytes) -> str:
    try:
        data = json.loads(raw.decode("utf-8", errors="replace")[:4000])
    except (UnicodeError, json.JSONDecodeError, TypeError):
        return "unreadable_response"
    if not isinstance(data, dict):
        return "unreadable_response"
    error = data.get("error")
    if isinstance(error, dict):
        description = error.get("description")
        if isinstance(description, str) and description.strip():
            return " ".join(description.split())[:300]
        reason = error.get("reason")
        if isinstance(reason, str) and reason.strip():
            return " ".join(reason.split())[:300]
    return "razorpay_error"


def _razorpay_post(path: str, payload: dict) -> dict:
    key_id = current_app.config.get("RAZORPAY_KEY_ID") or ""
    key_secret = current_app.config.get("RAZORPAY_KEY_SECRET") or ""
    if not key_id or not key_secret:
        raise PaymentError("Razorpay is not configured. UPI checkout is unavailable; choose Cash or configure Razorpay.")
    token = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
    request = urllib.request.Request(
        f"https://api.razorpay.com{path}",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Basic {token}", "Content-Type": "application/json"},
        method="POST",
    )
    started = time.monotonic()
    status = None
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            status = int(getattr(response, "status", None) or response.getcode() or 200)
            data = json.loads(response.read().decode())
        logger.info("razorpay request path=%s http_status=%s duration_ms=%s", path, status, int((time.monotonic() - started) * 1000))
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            raw = exc.read()
        except Exception:
            raw = b""
        logger.info("razorpay request path=%s http_status=%s duration_ms=%s", path, status, int((time.monotonic() - started) * 1000))
        raise _GatewayCallError(int(exc.code), _error_description(raw)) from None
    except (urllib.error.URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError):
        logger.info("razorpay request path=%s http_status=%s duration_ms=%s", path, status, int((time.monotonic() - started) * 1000))
        raise _GatewayCallError(None, "request_failed") from None
    if not isinstance(data, dict):
        raise _GatewayCallError(status, "invalid_response")
    return data


def initialize_upi_payment(order: Order) -> None:
    """Create a gateway QR after the pending order has already been committed."""
    if order.status != Order.STATUS_PENDING or order.source != Order.SOURCE_ONLINE:
        raise PaymentError("This order is no longer awaiting an online payment.")
    payment = db.session.scalar(
        select(Payment)
        .where(Payment.order_id == order.id, Payment.method == Payment.METHOD_UPI,
               Payment.status == Payment.STATUS_PENDING)
        .order_by(Payment.id.desc())
        .limit(1)
        .with_for_update()
    )
    if payment is None:
        raise PaymentError("No pending UPI payment was found for this order.")
    _try_create_upi_qr(payment)
    db.session.commit()


def _close_razorpay_qr(qr_id: str) -> None:
    """Confirm closure with Razorpay before cancelling the local payment."""
    if not qr_id.startswith("qr_"):
        raise PaymentError("The stored QR reference is invalid. Contact an administrator.")
    path = "/v1/payments/qr_codes/" + urllib.parse.quote(qr_id, safe="")
    try:
        result = _razorpay_post(path + "/close", {})
        if result.get("status") == "closed":
            _check_qr_has_no_payment(result)
            logger.info("razorpay QR closure qr_id=%s status=closed", qr_id)
            return
    except _GatewayCallError as exc:
        logger.info("razorpay QR closure qr_id=%s http_status=%s", qr_id, exc.status)
    # A retry may encounter a QR already closed by Razorpay or an earlier attempt.
    key_id = current_app.config.get("RAZORPAY_KEY_ID") or ""
    key_secret = current_app.config.get("RAZORPAY_KEY_SECRET") or ""
    if key_id and key_secret:
        token = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
        request = urllib.request.Request("https://api.razorpay.com" + path,
                                         headers={"Authorization": f"Basic {token}"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                result = json.loads(response.read().decode())
            if isinstance(result, dict) and result.get("status") == "closed":
                _check_qr_has_no_payment(result)
                logger.info("razorpay QR closure qr_id=%s status=already_closed", qr_id)
                return
        except (urllib.error.URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError):
            pass
    raise PaymentError("Razorpay could not confirm QR closure. The order remains pending; retry shortly.")


def _check_qr_has_no_payment(result: dict) -> None:
    try:
        received = int(result.get("payments_count_received") or 0)
    except (TypeError, ValueError):
        received = 0
    if received > 0:
        raise PaymentConflict("Razorpay reports a payment for this QR. Refresh to check the receipt before cancelling.")


def _fallback_razorpay_order(payment: Payment) -> None:
    """Create a pending Razorpay order for the UPI amount when QR creation fails."""
    upi_paise = int(payment.amount_paise)
    try:
        data = _razorpay_post(
            "/v1/orders",
            {
                "amount": upi_paise,
                "currency": "INR",
                "receipt": payment.order.order_number[:40],
                "notes": {"order_code": payment.order.order_number},
            },
        )
    except _GatewayCallError as exc:
        _log_gateway_failure("order create", exc)
        raise PaymentError("Razorpay could not start this UPI payment. Please retry or take cash.") from None
    order_id = str(data.get("id") or "")
    if not order_id.startswith("order_"):
        _log_gateway_failure("order create", _GatewayCallError(200, "missing_order_id"))
        raise PaymentError("Razorpay could not start this UPI payment. Please retry or take cash.")
    payment.razorpay_order_id = order_id[:80]
    payment.status = Payment.STATUS_PENDING
    payment.order.status = Order.STATUS_PENDING
    _retire_active_qr_events()


def _try_create_upi_qr(payment: Payment, *, require_qr: bool = False) -> None:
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
    order_code = payment.order.order_number
    notes = {"order_code": order_code}
    try:
        data = _razorpay_post("/v1/payments/qr_codes", {
            "type": "upi_qr", "name": f"Phoenix {payment.order.order_number}"[:40],
            "usage": "single_use", "fixed_amount": True,
            "payment_amount": int(payment.amount_paise),
            "close_by": int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
            "description": f"Order {payment.order.order_number}"[:255],
            "notes": notes,
        })
    except _GatewayCallError as exc:
        _log_gateway_failure("QR create", exc)
        if require_qr:
            raise PaymentError("Razorpay could not create a fresh QR. Please retry shortly.") from None
        _fallback_razorpay_order(payment)
        return
    qr_id = str(data.get("id") or "")
    image_url, image_content = _razorpay_qr_images(data)
    if not qr_id or not (image_url or image_content):
        _log_gateway_failure("QR create", _GatewayCallError(200, "missing_qr_image"))
        if require_qr:
            raise PaymentError("Razorpay could not create a fresh QR. Please retry shortly.")
        _fallback_razorpay_order(payment)
        return
    _retire_active_qr_events()
    db.session.add(PaymentEvent(
        payment=payment, event_type="upi_qr_created",
        gateway_event_id=f"local-upi-qr-{payment.id}"[:128],
        raw_payload=json.dumps({
            "qr_code_id": qr_id,
            "razorpay_order_id": payment.razorpay_order_id,
            "phoenix_order_id": int(payment.order.id),
            "order_code": order_code,
            "reference_id": order_code,
            "notes": notes,
            "image_url": image_url,
            "image_content": image_content,
            "status": data.get("status"),
            "active": True,
            "close_by": data.get("close_by"),
        })[:20000], status="PROCESSED",
    ))


def _razorpay_qr_images(data: dict) -> tuple[str | None, str | None]:
    """Return Razorpay's own image URL and image_content. UPI strings are not images."""
    url = data.get("image_url")
    image_url = url.strip() if isinstance(url, str) and url.strip().startswith(("https://", "http://")) else None
    content = _image_content_src(data.get("image_content"))
    if image_url and content and len(content) > 12000:
        content = None
    if content and not image_url and len(content) > 18000:
        return None, None
    return (image_url[:2000] if image_url else None), content


def _image_content_src(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = "".join(value.split())
    if text.startswith("data:image/"):
        header, _, encoded = text.partition(",")
        if not encoded or not _looks_like_image(encoded):
            return None
        return f"{header},{encoded}"
    if not _looks_like_image(text):
        return None
    raw = base64.b64decode(text, validate=True)
    if raw.startswith(b"\x89PNG"):
        mime = "image/png"
    elif raw.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a"):
        mime = "image/gif"
    elif raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        return None
    return f"data:{mime};base64,{text}"


def _looks_like_image(encoded: str) -> bool:
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        return False
    return (
        raw.startswith(b"\x89PNG")
        or raw.startswith(b"\xff\xd8\xff")
        or raw.startswith((b"GIF87a", b"GIF89a"))
        or (raw.startswith(b"RIFF") and raw[8:12] == b"WEBP")
    )


def _retire_active_qr_events() -> None:
    """Keep the shared customer display pointed at the newest UPI payment."""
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
