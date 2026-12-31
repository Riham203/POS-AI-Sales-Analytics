"""80mm customer and kitchen slips."""

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models.order import Order
from app.models.payment import Payment
from app.models.receipt import ReceiptPrintJob
from app.models.user import User
from app.services.payment_service import reconcile_order_settlement, upi_payment_progress
from app.services.receipt_service import mark_printed, mark_reprint
from app.utils.decorators import role_required, wants_json

bp = Blueprint("receipts", __name__)

_STAFF = (User.ROLE_CASHIER, User.ROLE_ADMIN)


def _order_for_staff(order_id: int) -> Order | None:
    statement = (
        select(Order)
        .options(
            joinedload(Order.items),
            joinedload(Order.payments).joinedload(Payment.events),
            joinedload(Order.receipt_jobs),
            joinedload(Order.session),
        )
        .where(Order.id == order_id)
    )
    if current_user.role != User.ROLE_ADMIN:
        statement = statement.where(Order.cashier_id == current_user.id)
    return db.session.execute(statement).unique().scalar_one_or_none()


def _render(order: Order, kind: str):
    job = next(
        (row for row in reversed(order.receipt_jobs) if row.kind == kind),
        None,
    ) if order.status == Order.STATUS_PAID else None
    cash_received_paise = change_due_paise = None
    upi_paid_paise = 0
    if order.payment_method in ("CASH", "SPLIT") and order.notes:
        try:
            details = dict(part.split("=", 1) for part in order.notes.split(";") if "=" in part)
            cash_received_paise = int(details["cash_received_paise"])
            change_due_paise = int(details["change_due_paise"])
        except (KeyError, TypeError, ValueError):
            cash_received_paise = change_due_paise = None
    if order.payment_method == "SPLIT":
        upi_paid_paise = sum(
            int(payment.amount_paise or 0)
            for payment in order.payments
            if payment.method == Payment.METHOD_UPI and payment.status == Payment.STATUS_PAID
        )
    return render_template(
        "receipts/slip.html",
        order=order,
        kind=kind,
        job=job,
        is_kitchen=kind == ReceiptPrintJob.KIND_KITCHEN,
        cash_received_paise=cash_received_paise,
        change_due_paise=change_due_paise,
        upi_paid_paise=upi_paid_paise,
    )


def _payment_lock_response(order: Order):
    """Keep receipts closed until the expected UPI balance is fully settled."""
    reconcile_order_settlement(order)
    if order.status == Order.STATUS_PAID:
        return None
    expected_upi_paise, paid_paise = upi_payment_progress(order)
    if expected_upi_paise <= 0:
        expected_upi_paise = int(order.total_paise or 0)
        paid_paise = sum(
            int(payment.amount_paise or 0)
            for payment in order.payments if payment.status == Payment.STATUS_PAID
        )
    remaining_due = max(expected_upi_paise - paid_paise, 0)
    if paid_paise >= expected_upi_paise:
        return None
    if wants_json():
        return jsonify(
            status="locked", order_code=order.order_number,
            expected_upi_paise=expected_upi_paise, paid_paise=paid_paise,
            remaining_due=remaining_due,
        ), 402
    return render_template(
        "receipts/locked.html", order=order,
        expected_upi_paise=expected_upi_paise, paid_paise=paid_paise,
        remaining_due=remaining_due,
    ), 402


@bp.route("/receipts/<int:order_id>")
@role_required(*_STAFF)
def customer(order_id: int):
    order = _order_for_staff(order_id)
    if order is None:
        flash("That receipt is not available.", "warning")
        return redirect(url_for("cashier.pos"))
    locked = _payment_lock_response(order)
    if locked is not None:
        return locked
    return _render(order, ReceiptPrintJob.KIND_CUSTOMER)


@bp.route("/receipts/<int:order_id>/kitchen")
@role_required(*_STAFF)
def kitchen(order_id: int):
    order = _order_for_staff(order_id)
    if order is None:
        flash("That ticket is not available.", "warning")
        return redirect(url_for("cashier.pos"))
    locked = _payment_lock_response(order)
    if locked is not None:
        return locked
    return _render(order, ReceiptPrintJob.KIND_KITCHEN)


@bp.route("/receipts/<int:order_id>/status", methods=["POST"])
@role_required(*_STAFF)
def update_status(order_id: int):
    order = _order_for_staff(order_id)
    if order is None:
        flash("That receipt is not available.", "warning")
        return redirect(url_for("cashier.pos"))
    kind = request.form.get("kind") or ReceiptPrintJob.KIND_CUSTOMER
    if kind not in (ReceiptPrintJob.KIND_CUSTOMER, ReceiptPrintJob.KIND_KITCHEN):
        flash("Unknown receipt type.", "warning")
        return redirect(url_for("receipts.customer", order_id=order.id))
    action = request.form.get("action")
    try:
        if action == "reprint":
            mark_reprint(order, kind)
            flash("Marked for reprint.", "info")
        elif action == "printed":
            mark_printed(order, kind)
            flash("Marked printed.", "info")
        else:
            flash("Unknown print action.", "warning")
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
    target = "receipts.kitchen" if kind == ReceiptPrintJob.KIND_KITCHEN else "receipts.customer"
    return redirect(url_for(target, order_id=order.id))
