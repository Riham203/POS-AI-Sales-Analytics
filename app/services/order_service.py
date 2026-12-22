"""Orders. Totals are computed in integer paise from catalog snapshots.

The client cannot set the price, the source, or the paid flag. Offline UPI and
Razorpay orders are stored as PENDING; split tenders persist a settled cash
component and a pending UPI component until the gateway verifies the balance.
"""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.menu import ComboItem, MenuItem
from app.models.order import Order, OrderItem
from app.models.payment import Payment
from app.services.audit import record_audit
from app.services.payment_service import PaymentError, open_payment, open_split_payment
from app.services.session_service import open_session_for


class OrderError(Exception):
    pass


def create_order(*, cashier, items: list, payment_method: str, source: str, idempotency_key: str, customer_name: str | None = None, notes: str | None = None, cash_received_paise: int | str | None = None) -> tuple[Order, bool]:
    key = _clean_key(idempotency_key)
    existing = db.session.scalar(select(Order).where(Order.idempotency_key == key))
    if existing is not None:
        if existing.cashier_id != cashier.id and not cashier.is_admin:
            raise OrderError("That idempotency key is already in use.")
        return existing, False
    if source not in (Order.SOURCE_ONLINE, Order.SOURCE_OFFLINE):
        raise OrderError("Unknown order source.")
    method = str(payment_method or "").strip().upper()
    if method == Payment.METHOD_RAZORPAY:
        method = Payment.METHOD_UPI
    if method not in (Payment.METHOD_CASH, Payment.METHOD_UPI, "SPLIT"):
        raise OrderError("Choose cash, UPI, or Split (Cash + UPI).")
    if source == Order.SOURCE_OFFLINE and method != Payment.METHOD_CASH:
        raise OrderError("Offline orders support cash only. UPI requires an online Razorpay QR.")
    if method == "SPLIT" and source != Order.SOURCE_ONLINE:
        raise OrderError("Split payments must be completed online.")
    session = open_session_for(cashier)
    if session is None:
        raise OrderError("Open a shift before taking an order.")
    lines = _lines(items)
    total = sum(line["price_paise"] * line["quantity"] for line in lines)
    if total < 0:
        raise OrderError("The order total is not valid.")

    clean_notes = _clean(notes, 500)
    if method in (Payment.METHOD_CASH, "SPLIT") and source == Order.SOURCE_ONLINE:
        if isinstance(cash_received_paise, bool) or cash_received_paise is None:
            raise OrderError("Enter the cash received before completing this sale.")
        try:
            received = int(str(cash_received_paise).strip())
        except (TypeError, ValueError) as exc:
            raise OrderError("Cash received must be sent in whole paise.") from exc
        if received < 0:
            raise OrderError("Cash received cannot be negative.")
        if method == Payment.METHOD_CASH:
            if received < total:
                raise OrderError("Cash received is less than the order total.")
            # Keep the receipt values server-calculated from the exact accepted paise.
            clean_notes = f"cash_received_paise={received};change_due_paise={received - total}"
        else:
            if received > total:
                raise OrderError("Cash exceeds this order total. Use Cash to return change, or lower the cash portion.")
            upi_due = total - received
            clean_notes = f"cash_received_paise={received};change_due_paise=0;upi_due_paise={upi_due}"

    order = Order(
        order_number=_order_number(),
        session_id=session.id,
        cashier_id=cashier.id,
        customer_name=_clean(customer_name, 120),
        notes=clean_notes,
        status=Order.STATUS_PENDING,
        source=source,
        idempotency_key=key,
        total_paise=int(total),
        payment_method=method,
    )
    db.session.add(order)
    for line in lines:
        db.session.add(
            OrderItem(
                order=order,
                menu_item_id=line["menu_item_id"],
                combo_item_id=line["combo_item_id"],
                name=line["name"],
                price_paise=line["price_paise"],
                quantity=line["quantity"],
                notes=line["notes"],
            )
        )
    try:
        db.session.flush()
        if method == "SPLIT":
            received = int(str(cash_received_paise).strip())
            open_split_payment(order, cash_paise=received, upi_paise=total - received)
        else:
            open_payment(order, method)
        record_audit(
            "order_create",
            entity="order",
            entity_id=order.order_number,
            detail=f"{source} {method} {order.status} paise={order.total_paise}",
            user_id=cashier.id,
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = db.session.scalar(select(Order).where(Order.idempotency_key == key))
        if existing is not None:
            return existing, False
        raise
    except (OrderError, PaymentError):
        db.session.rollback()
        raise
    return order, True


def sync_offline_orders(*, cashier, orders: list) -> list[dict]:
    """Store a device queue. Non-cash rows are kept as PENDING and never PAID."""
    if not isinstance(orders, list) or not orders or len(orders) > 50:
        raise OrderError("Send between 1 and 50 queued orders.")
    results = []
    for raw in orders:
        if not isinstance(raw, dict):
            results.append({"stored": False, "paid": False, "status": None, "error": "Each queued order must be an object."})
            continue
        key = str(raw.get("idempotency_key") or "")
        method = str(raw.get("payment_method") or "").strip().upper()
        try:
            order, created = create_order(
                cashier=cashier,
                items=raw.get("items") or [],
                payment_method=method,
                source=Order.SOURCE_OFFLINE,
                idempotency_key=key,
                customer_name=raw.get("customer_name"),
                notes=raw.get("notes"),
            )
        except (OrderError, PaymentError) as exc:
            db.session.rollback()
            results.append(
                {
                    "idempotency_key": key[:128],
                    "stored": False,
                    "paid": False,
                    "status": None,
                    "error": str(exc),
                }
            )
            continue
        results.append(
            {
                "idempotency_key": order.idempotency_key,
                "order_number": order.order_number,
                "order_id": order.id,
                "stored": True,
                "created": created,
                "status": order.status,
                "paid": order.status == Order.STATUS_PAID,
            }
        )
    return results


def _lines(items) -> list[dict]:
    if not isinstance(items, list) or not items or len(items) > 30:
        raise OrderError("Add between 1 and 30 lines.")
    resolved = []
    for raw in items:
        if not isinstance(raw, dict):
            raise OrderError("Each line needs an item and a quantity.")
        menu_id = _optional_int(raw.get("menu_item_id"))
        combo_id = _optional_int(raw.get("combo_item_id"))
        if (menu_id is None) == (combo_id is None):
            raise OrderError("Each line must be one menu item or one combo.")
        quantity = _optional_int(raw.get("quantity")) or 0
        if quantity < 1 or quantity > 50:
            raise OrderError("Quantity must be from 1 to 50.")
        notes = _clean(raw.get("notes"), 255)
        if menu_id is not None:
            item = db.session.get(MenuItem, menu_id)
            if item is None or not item.is_sellable:
                raise OrderError("That item is not for sale.")
            resolved.append(
                {
                    "menu_item_id": item.id,
                    "combo_item_id": None,
                    "name": item.name[:160],
                    "price_paise": int(item.price_paise),
                    "quantity": quantity,
                    "notes": notes,
                }
            )
            continue
        combo = db.session.get(ComboItem, combo_id)
        if combo is None or not combo.is_sellable:
            raise OrderError("That combo is not for sale.")
        resolved.append(
            {
                "menu_item_id": None,
                "combo_item_id": combo.id,
                "name": combo.name[:160],
                "price_paise": int(combo.price_paise),
                "quantity": quantity,
                "notes": notes,
            }
        )
    return resolved


def _optional_int(value):
    if value is None or value is False:
        return None
    text = str(value).strip()
    if text == "" or text.lower() == "none":
        return None
    if not text.isdigit():
        raise OrderError("Item ids and quantities must be whole numbers.")
    return int(text)


def _clean(value, limit: int) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    text = "".join(ch for ch in text if ch >= " ")
    text = text[:limit].strip()
    return text or None


def _clean_key(value: str) -> str:
    text = str(value or "").strip()
    if len(text) < 8 or len(text) > 128:
        raise OrderError("A client idempotency key between 8 and 128 characters is required.")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in text):
        raise OrderError("The idempotency key has unsupported characters.")
    return text


def _order_number() -> str:
    from datetime import datetime, timezone
    import secrets

    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    for _ in range(8):
        candidate = f"PB-{day}-{secrets.token_hex(2).upper()}"
        if db.session.scalar(select(Order.id).where(Order.order_number == candidate)) is None:
            return candidate
    raise OrderError("Could not allocate an order number. Try again.")
