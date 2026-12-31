"""Gateway payments and the cash fallback for an order that is still pending.

Nothing in this module marks an offline UPI or Razorpay order as PAID.
"""

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user

from app.extensions import csrf, db
from app.models.order import Order
from app.models.payment import Payment
from app.models.user import User
from app.services.payment_service import (
    PaymentConflict, PaymentError, cancel_upi_qr, resume_cancelled_order,
    handle_cashfree_webhook, handle_webhook, reconcile_order_settlement,
    initialize_upi_payment, settle_as_cash, verify_checkout, verify_razorpay_payment_for_order,
)
from app.routes.display import order_display_token
from app.utils.decorators import role_required, wants_json

bp = Blueprint("payments", __name__)

_STAFF = (User.ROLE_CASHIER, User.ROLE_ADMIN)


def _visible_order(order_id: int) -> Order | None:
    order = db.session.get(Order, order_id)
    if order is None:
        return None
    if current_user.role != User.ROLE_ADMIN and order.cashier_id != current_user.id:
        return None
    return order


@bp.route("/payments/<int:order_id>")
@role_required(*_STAFF)
def pending(order_id: int):
    order = _visible_order(order_id)
    if order is None:
        flash("That order is not available.", "warning")
        return redirect(url_for("cashier.pos"))
    if reconcile_order_settlement(order):
        return redirect(url_for("receipts.customer", order_id=order.id))
    gateway = next((p for p in reversed(order.payments) if p.razorpay_order_id and p.status == Payment.STATUS_PENDING), None)
    cash_paid_paise = sum(
        int(payment.amount_paise or 0)
        for payment in order.payments
        if payment.method == Payment.METHOD_CASH and payment.status == Payment.STATUS_PAID
    )
    upi_due_paise = sum(
        int(payment.amount_paise or 0)
        for payment in order.payments
        if payment.method == Payment.METHOD_UPI and payment.status == Payment.STATUS_PENDING
    )
    pending_upi = [
        payment for payment in order.payments
        if payment.method == Payment.METHOD_UPI and payment.status == Payment.STATUS_PENDING
    ]
    has_customer_qr = any(
        any(event.event_type == "upi_qr_created" for event in payment.events)
        for payment in pending_upi
    )
    needs_qr_setup = bool(pending_upi) and not has_customer_qr and not any(p.razorpay_order_id for p in pending_upi)
    has_payment_display = has_customer_qr or any(payment.razorpay_order_id for payment in pending_upi)
    response = current_app.make_response(render_template(
        "payments/pending.html",
        order=order,
        gateway=gateway,
        cash_paid_paise=cash_paid_paise,
        upi_due_paise=upi_due_paise,
        remaining_paise=max(int(order.total_paise) - sum(int(p.amount_paise) for p in order.payments if p.status == Payment.STATUS_PAID), 0),
        razorpay_key=current_app_key(),
        has_customer_qr=has_customer_qr,
        needs_qr_setup=needs_qr_setup,
        display_qr_url=url_for("display.qr_screen", token=order_display_token(order.id)) if has_payment_display else None,
        display_status_url=url_for("display.qr_status", token=order_display_token(order.id)) if order.source != Order.SOURCE_OFFLINE and order.status == Order.STATUS_PENDING else None,
    ))
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/payments/<int:order_id>/initialize-qr", methods=["POST"])
@role_required(*_STAFF)
def initialize_qr(order_id: int):
    order = _visible_order(order_id)
    if order is None:
        return jsonify(error="not_found", message="Order not available."), 404
    try:
        initialize_upi_payment(order)
    except PaymentError as exc:
        db.session.rollback()
        response = jsonify(error="gateway_unavailable", message=str(exc))
        response.headers["Cache-Control"] = "no-store"
        return response, 503
    except Exception:
        db.session.rollback()
        current_app.logger.exception("UPI QR initialization failed order_id=%s", order.id)
        response = jsonify(error="gateway_unavailable", message="Razorpay is unavailable. Retry or use the manual sync option.")
        response.headers["Cache-Control"] = "no-store"
        return response, 503
    response = jsonify(status="ready")
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/pos/orders/<int:order_id>/cancel-qr", methods=["POST"])
@role_required(*_STAFF)
def cancel_qr(order_id: int):
    order = _visible_order(order_id)
    if order is None:
        return jsonify(message="Order not available."), 404
    try:
        cancel_upi_qr(order.id)
    except PaymentConflict as exc:
        db.session.rollback()
        order = db.session.get(Order, order_id)
        if order and order.status == Order.STATUS_PENDING:
            reconcile_order_settlement(order)
        return jsonify(message=str(exc), receipt_url=url_for("receipts.customer", order_id=order_id)
                       if order and order.status == Order.STATUS_PAID else None), 409
    except PaymentError as exc:
        db.session.rollback()
        return jsonify(message=str(exc)), 503
    target = url_for("payments.pending", order_id=order_id)
    if wants_json():
        return jsonify(status="cancelled", redirect_url=target)
    flash("QR Cancelled", "info")
    return redirect(target)


@bp.route("/pos/orders/<int:order_id>/resume", methods=["POST"])
@role_required(*_STAFF)
def resume_order(order_id: int):
    order = _visible_order(order_id)
    if order is None:
        flash("That order is not available.", "warning")
        return redirect(url_for("cashier.pos"))
    try:
        order = resume_cancelled_order(order_id, (request.form.get("method") or "").upper())
    except PaymentError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return redirect(url_for("payments.pending", order_id=order_id))
    if order.status == Order.STATUS_PAID:
        return redirect(url_for("receipts.customer", order_id=order_id))
    return redirect(url_for("payments.pending", order_id=order_id))


def current_app_key() -> str:
    from flask import current_app

    return current_app.config.get("RAZORPAY_KEY_ID") or ""


@bp.route("/payments/<int:order_id>/verify", methods=["POST"])
@role_required(*_STAFF)
def verify(order_id: int):
    order = _visible_order(order_id)
    if order is None:
        return jsonify(error="not_found", paid=False), 404
    try:
        verify_checkout(
            order,
            razorpay_order_id=(request.form.get("razorpay_order_id") or request_json("razorpay_order_id") or ""),
            razorpay_payment_id=(request.form.get("razorpay_payment_id") or request_json("razorpay_payment_id") or ""),
            razorpay_signature=(request.form.get("razorpay_signature") or request_json("razorpay_signature") or ""),
        )
    except PaymentError as exc:
        db.session.rollback()
        if wants_json():
            return jsonify(error="unpaid", message=str(exc), paid=False), 400
        flash(str(exc), "warning")
        return redirect(url_for("payments.pending", order_id=order.id))
    if wants_json():
        return jsonify(paid=order.status == Order.STATUS_PAID, status=order.status, order_number=order.order_number)
    flash("Payment captured.", "info")
    return redirect(url_for("receipts.customer", order_id=order.id))


@bp.route("/payments/<int:order_id>/cash", methods=["POST"])
@role_required(*_STAFF)
def take_cash(order_id: int):
    order = _visible_order(order_id)
    if order is None:
        flash("That order is not available.", "warning")
        return redirect(url_for("cashier.pos"))
    try:
        settle_as_cash(order)
    except PaymentError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return redirect(url_for("payments.pending", order_id=order.id))
    flash("Recorded as cash and marked paid.", "info")
    return redirect(url_for("receipts.customer", order_id=order.id))


@bp.route("/payments/<int:order_id>/sync-razorpay", methods=["POST"])
@role_required(*_STAFF)
def sync_razorpay(order_id: int):
    """Staff-only server-side verification for a Razorpay payment ID."""
    order = _visible_order(order_id)
    if order is None:
        flash("That order is not available.", "warning")
        return redirect(url_for("cashier.pos"))
    try:
        verify_razorpay_payment_for_order(order, request.form.get("razorpay_payment_id") or "")
    except PaymentError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return redirect(url_for("payments.pending", order_id=order.id))
    flash("Razorpay confirmed the payment and the receipt is unlocked.", "info")
    return redirect(url_for("receipts.customer", order_id=order.id))


@bp.route("/webhook/razorpay", methods=["POST"], strict_slashes=True)
@bp.route("/webhooks/razorpay", methods=["POST"], strict_slashes=True)
@csrf.exempt
def razorpay_webhook():
    # Signature is HMAC-SHA256 over these exact bytes. Do not parse the body first.
    raw = request.get_data(cache=False, as_text=False) or b""
    status, code = handle_webhook(raw, request.headers.get("X-Razorpay-Signature"))
    response = jsonify(status=status)
    response.headers["Cache-Control"] = "no-store"
    return response, code


@bp.route("/webhooks/cashfree", methods=["POST"], strict_slashes=True)
@csrf.exempt
def cashfree_webhook():
    """Raw-body Cashfree endpoint: no auth redirect, CSRF page, or slash redirect."""
    raw = request.get_data(cache=False, as_text=False) or b""
    timestamp = request.headers.get("x-webhook-timestamp", "")
    signature = request.headers.get("x-webhook-signature", "")
    # Log diagnostic metadata without exposing the signature or any secret.
    from flask import current_app
    current_app.logger.info(
        "cashfree webhook received content_type=%s user_agent=%s timestamp_present=%s signature_present=%s body_bytes=%s",
        request.headers.get("Content-Type", "")[:100],
        request.headers.get("User-Agent", "")[:180],
        bool(timestamp), bool(signature), len(raw),
    )
    status = handle_cashfree_webhook(raw, timestamp, signature)
    current_app.logger.info("cashfree webhook result=%s", status)
    # Cashfree's Test action expects an immediate 2xx. Invalid or sample events
    # are acknowledged but never mutate payment records.
    response = jsonify(status=status)
    response.headers["Cache-Control"] = "no-store"
    return response, 200


def request_json(key: str):
    if not request.is_json:
        return None
    data = request.get_json(silent=True) or {}
    value = data.get(key)
    return value if isinstance(value, str) else None
