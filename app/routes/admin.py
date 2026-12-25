"""Back office: catalog, people, vehicles, stock, and shift history.

Money fields cross the boundary through rupees_to_paise and are stored as
integers. Crispy Burger may stay unpriced (NULL paise) and inactive.
"""

from decimal import Decimal
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for, send_file
from flask_login import current_user
from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from datetime import datetime, time, timedelta, timezone
import json
from zoneinfo import ZoneInfo

from app.extensions import db
from app.models.location import BusinessLocation
from app.models.menu import Category, ComboItem, MenuItem
from app.models.order import Order, OrderItem
from app.models.payment import Payment
from app.models.receipt import AuditLog, Inventory
from app.models.session import BusinessSession
from app.models.user import User
from app.models.vehicle import CanteenVehicle
from app.services.audit import record_audit
from app.services.analytics import build_analytics
from app.services.live_tracking import assignment_for_vehicle, assignments_by_vehicle, heartbeat_for, set_vehicle_cashiers
from app.services.payment_service import reconcile_order_settlement
from app.services.session_service import cash_position
from app.utils.decorators import role_required
from app.utils.money import rupees_to_paise

bp = Blueprint("admin", __name__)


def _live_vehicle_cards(vehicles):
    """Build admin-only live status without adding columns or schema."""
    now = datetime.now(timezone.utc)
    assignments = assignments_by_vehicle()
    open_shifts = db.session.scalars(
        select(BusinessSession).where(BusinessSession.status == BusinessSession.STATUS_OPEN)
    ).all()
    shifts_by_user = {row.cashier_id: row for row in open_shifts}
    cards = []
    for vehicle in vehicles:
        cashiers = assignments.get(vehicle.id, [])
        live = []
        seen_presence = []
        for cashier in cashiers:
            presence = heartbeat_for(cashier.id)
            if presence:
                seen = presence.get("last_seen")
                if seen and seen.tzinfo is None:
                    seen = seen.replace(tzinfo=timezone.utc)
                seen_presence.append((seen, cashier, presence))
                shift = shifts_by_user.get(cashier.id)
                if (shift and shift.vehicle_id == vehicle.id and not presence.get("offline")
                        and seen and (now - seen).total_seconds() <= 180):
                    live.append((seen, cashier, presence))
        latest = max(live, key=lambda row: row[0]) if live else None
        last_presence = max(seen_presence, key=lambda row: row[0] or datetime.min.replace(tzinfo=timezone.utc)) if seen_presence else None
        vehicle_location = _latest_vehicle_location(vehicle.id)
        vehicle_location_seen = vehicle_location.get("last_seen") if vehicle_location else None
        if vehicle_location_seen and vehicle_location_seen.tzinfo is None:
            vehicle_location_seen = vehicle_location_seen.replace(tzinfo=timezone.utc)
        presence_seen = last_presence[0] if last_presence else None
        vehicle_location_is_newer = bool(
            vehicle_location and vehicle_location_seen
            and (presence_seen is None or vehicle_location_seen >= presence_seen)
        )
        location = vehicle_location if vehicle_location_is_newer else (latest[2] if latest else (last_presence[2] if last_presence else None))
        if not location:
            location = vehicle_location
        elif not latest and not location.get("gps_reported") and location.get("location_id"):
            saved_location = db.session.get(BusinessLocation, location["location_id"])
            if saved_location is not None:
                location = dict(location)
                location.update({
                    "location_name": saved_location.name,
                    "latitude": saved_location.latitude,
                    "longitude": saved_location.longitude,
                })
        if not location:
            shift = next((item for item in open_shifts if item.vehicle_id == vehicle.id), None)
            if shift:
                saved_location = shift.location or (db.session.get(BusinessLocation, shift.location_id) if shift.location_id else None)
                location = {
                    "location_name": saved_location.name if saved_location else shift.location_name,
                    "latitude": saved_location.latitude if saved_location else shift.latitude,
                    "longitude": saved_location.longitude if saved_location else shift.longitude,
                }
        lat = location.get("latitude") if location else None
        lng = location.get("longitude") if location else None
        location_label = (location.get("location_name") if location else None) or "Unassigned stop"
        has_coordinates = lat is not None and lng is not None
        map_url = f"https://maps.google.com/maps?q={lat},{lng}" if has_coordinates else None
        status = "ACTIVE / LIVE" if latest else (
            "STALE" if last_presence and last_presence[2].get("last_seen") and not last_presence[2].get("offline")
            else "OFFLINE"
        )
        cards.append({
            "vehicle": vehicle,
            "cashiers": cashiers,
            "active_cashier": latest[1] if latest else None,
            "last_seen_cashier": latest[1] if latest else (last_presence[1] if last_presence else None),
            "last_seen": max(
                [seen for seen in (latest[0] if latest else None, last_presence[0] if last_presence else None, vehicle_location_seen) if seen is not None],
                default=None,
            ),
            "status": status,
            "location_label": location_label,
            "has_coordinates": has_coordinates,
            "location": location,
            "map_url": map_url,
        })
    return cards


def _latest_vehicle_location(vehicle_id):
    row = db.session.scalar(
        select(AuditLog).where(
            AuditLog.entity == "vehicle_location",
            AuditLog.action == "vehicle_location_update",
            AuditLog.entity_id == str(vehicle_id),
        ).order_by(AuditLog.id.desc())
    )
    try:
        data = json.loads(row.detail or "{}") if row else None
        if data:
            data["last_seen"] = row.created_at
        if data and data.get("location_id"):
            location = db.session.get(BusinessLocation, int(data["location_id"]))
            if location is not None:
                data.update({
                    "location_name": location.name,
                    "latitude": location.latitude,
                    "longitude": location.longitude,
                })
        return data
    except (TypeError, ValueError):
        return None


def _flag(name: str) -> bool:
    return request.form.get(name) == "1"


@bp.route("/", strict_slashes=False)
@bp.route("/dashboard")
@role_required(User.ROLE_ADMIN)
def dashboard():
    for pending_order in db.session.scalars(
        select(Order).where(Order.status == Order.STATUS_PENDING)
        .order_by(Order.created_at.desc()).limit(8)
    ).all():
        reconcile_order_settlement(pending_order)
    analytics_data = build_analytics("today")
    local_now = datetime.now(ZoneInfo("Asia/Kolkata"))
    local_start = datetime.combine(local_now.date(), time.min, tzinfo=local_now.tzinfo)
    day_start = local_start.astimezone(timezone.utc).replace(tzinfo=None)
    # Use a half-open India-local day window, converted to naive UTC to match
    # the application's UTC DateTime columns.
    day_end = (local_start + timedelta(days=1)).astimezone(timezone.utc).replace(tzinfo=None)
    sales_paise = db.session.scalar(
        select(func.coalesce(func.sum(Order.total_paise), 0)).where(
            Order.status == Order.STATUS_PAID, Order.created_at >= day_start, Order.created_at < day_end
        )
    )
    total_orders = db.session.scalar(
        select(func.count(Order.id)).where(Order.created_at >= day_start, Order.created_at < day_end)
    )
    active_items = db.session.scalar(
        select(func.count(MenuItem.id)).where(
            MenuItem.is_active.is_(True), MenuItem.is_available.is_(True), MenuItem.price_paise.is_not(None)
        )
    )
    cash_paise = db.session.scalar(
        select(func.coalesce(func.sum(Payment.amount_paise), 0))
        .join(Order, Payment.order_id == Order.id)
        .where(
            Payment.status == Payment.STATUS_PAID,
            Payment.method == Payment.METHOD_CASH,
            Order.created_at >= day_start,
            Order.created_at < day_end,
        )
    )
    upi_paise = db.session.scalar(
        select(func.coalesce(func.sum(Payment.amount_paise), 0))
        .join(Order, Payment.order_id == Order.id)
        .where(
            Payment.status == Payment.STATUS_PAID,
            Payment.method.in_((Payment.METHOD_UPI, Payment.METHOD_RAZORPAY)),
            Order.created_at >= day_start,
            Order.created_at < day_end,
        )
    )
    daily_rows = db.session.execute(
        select(Order.created_at, Order.total_paise)
        .where(
            Order.status == Order.STATUS_PAID,
            Order.created_at >= day_start - timedelta(days=6),
            Order.created_at < day_end,
        )
    ).all()
    daily_totals = {}
    for created_at, amount in daily_rows:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        local_date = created_at.astimezone(local_now.tzinfo).date()
        daily_totals[local_date] = daily_totals.get(local_date, 0) + int(amount or 0)
    chart_rows = [
        {"day": (local_now.date() - timedelta(days=offset)), "sales_paise": daily_totals.get(local_now.date() - timedelta(days=offset), 0)}
        for offset in range(6, -1, -1)
    ]
    chart_max = max((row["sales_paise"] for row in chart_rows), default=0)
    for row in chart_rows:
        row["bar_percent"] = int(row["sales_paise"] * 100 / chart_max) if chart_max else 0

    vehicle_rows = db.session.execute(
        select(BusinessSession.vehicle_id, func.count(Order.id), func.coalesce(func.sum(Order.total_paise), 0))
        .join(Order, Order.session_id == BusinessSession.id)
        .where(
            Order.status == Order.STATUS_PAID,
            Order.created_at >= day_start,
            Order.created_at < day_end,
        )
        .group_by(BusinessSession.vehicle_id)
    ).all()
    vehicle_sales = {vehicle_id: (int(count), int(revenue or 0)) for vehicle_id, count, revenue in vehicle_rows}
    sales_vehicles = []
    for vehicle in db.session.scalars(select(CanteenVehicle).order_by(CanteenVehicle.vehicle_number)).all():
        count, revenue = vehicle_sales.get(vehicle.id, (0, 0))
        sales_vehicles.append({
            "vehicle": vehicle,
            "order_count": count,
            "revenue_paise": revenue,
            "share_percent": round(revenue * 100 / int(sales_paise), 1) if sales_paise else 0,
        })

    best_seller_rows = db.session.execute(
        select(
            OrderItem.name,
            func.coalesce(func.sum(OrderItem.quantity), 0),
            func.coalesce(func.sum(OrderItem.price_paise * OrderItem.quantity), 0),
        )
        .join(Order, Order.id == OrderItem.order_id)
        .where(Order.status == Order.STATUS_PAID, Order.created_at >= day_start - timedelta(days=29), Order.created_at < day_end)
        .group_by(OrderItem.name)
        .order_by(func.sum(OrderItem.quantity).desc(), func.sum(OrderItem.price_paise * OrderItem.quantity).desc())
        .limit(8)
    ).all()
    best_sellers = [
        {"name": name, "quantity": int(quantity), "revenue_paise": int(revenue)}
        for name, quantity, revenue in best_seller_rows
    ]
    recent_orders = db.session.scalars(select(Order).order_by(Order.created_at.desc()).limit(8)).all()
    offline_unpaid = db.session.scalar(
        select(func.count(Order.id)).where(
            Order.source == Order.SOURCE_OFFLINE,
            Order.payment_method.in_((Payment.METHOD_UPI, Payment.METHOD_RAZORPAY)),
            Order.status != Order.STATUS_PAID,
        )
    )
    open_shifts = db.session.scalar(
        select(func.count(BusinessSession.id)).where(BusinessSession.status == BusinessSession.STATUS_OPEN)
    )
    low_stock = [
        row
        for row in db.session.scalars(select(Inventory)).all()
        if row.is_low
    ]
    vehicle_cards = _live_vehicle_cards(db.session.scalars(
        select(CanteenVehicle).where(CanteenVehicle.is_active.is_(True)).order_by(CanteenVehicle.vehicle_number)
    ).all())
    return render_template(
        "admin/dashboard.html",
        sales_paise=int(sales_paise or 0),
        today_label=local_now.strftime("%A, %d %B"),
        total_orders=int(total_orders or 0),
        active_items=int(active_items or 0),
        cash_paise=int(cash_paise or 0),
        upi_paise=int(upi_paise or 0),
        pending=int(db.session.scalar(select(func.count(Order.id)).where(Order.status == Order.STATUS_PENDING)) or 0),
        offline_unpaid=int(offline_unpaid or 0),
        open_shifts=int(open_shifts or 0),
        low_stock=low_stock,
        chart_rows=chart_rows,
        sales_vehicles=sales_vehicles,
        best_sellers=best_sellers,
        recent_orders=recent_orders,
        vehicle_cards=vehicle_cards,
        analytics_data=analytics_data,
    )


@bp.route("/orders")
@role_required(User.ROLE_ADMIN)
def orders():
    filters, statement, local_tz = _orders_filter(request.args)
    recent_orders = db.session.scalars(statement.order_by(Order.created_at.desc()).limit(100)).all()
    for order in recent_orders:
        reconcile_order_settlement(order)
    local_order_times = {}
    for order in recent_orders:
        created = order.created_at.replace(tzinfo=timezone.utc) if order.created_at.tzinfo is None else order.created_at
        local_order_times[order.id] = created.astimezone(local_tz).strftime("%d %b %Y, %H:%M")
    return render_template(
        "admin/orders.html", orders=recent_orders, filters=filters,
        filter_count=len([value for value in filters.values() if value]),
        local_timezone=local_tz.key, local_order_times=local_order_times,
    )


def _orders_filter(args):
    timezone_name = current_app.config.get("APP_TIMEZONE") or current_app.config.get("TIMEZONE") or "Asia/Kolkata"
    try:
        local_tz = ZoneInfo(timezone_name)
    except Exception:
        local_tz = ZoneInfo("Asia/Kolkata")
    today = datetime.now(local_tz).date()
    year_text = (args.get("year") or "").strip()
    month_text = (args.get("month") or "").strip()
    status = (args.get("status") or "").strip().upper()
    method = (args.get("payment_method") or "").strip().upper()
    year = int(year_text) if year_text.isdigit() and 2000 <= int(year_text) <= today.year + 1 else None
    month = int(month_text) if month_text.isdigit() and 1 <= int(month_text) <= 12 else None
    if month and not year:
        year = today.year
        year_text = str(year)
    statuses = {Order.STATUS_PENDING, Order.STATUS_PAID, Order.STATUS_CANCELLED, Order.STATUS_REFUNDED}
    methods = {Payment.METHOD_CASH, Payment.METHOD_UPI, Payment.METHOD_RAZORPAY, "SPLIT"}
    if status not in statuses:
        status = ""
    if method not in methods:
        method = ""
    statement = select(Order)
    if status:
        statement = statement.where(Order.status == status)
    if method:
        statement = statement.where(Order.payment_method == method)
    if year:
        first = datetime(year, month or 1, 1, tzinfo=local_tz)
        if month:
            next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
            after = datetime(next_year, next_month, 1, tzinfo=local_tz)
        else:
            after = datetime(year + 1, 1, 1, tzinfo=local_tz)
        statement = statement.where(
            Order.created_at >= first.astimezone(timezone.utc).replace(tzinfo=None),
            Order.created_at < after.astimezone(timezone.utc).replace(tzinfo=None),
        )
    filters = {"year": str(year) if year else "", "month": str(month) if month else "", "status": status, "payment_method": method}
    return filters, statement, local_tz


@bp.route("/orders/export.xlsx")
@role_required(User.ROLE_ADMIN)
def orders_export():
    filters, order_statement, local_tz = _orders_filter(request.args)
    payment_totals = (
        select(
            Payment.order_id.label("order_id"),
            func.sum(case((Payment.status == Payment.STATUS_PAID, case((Payment.method == Payment.METHOD_CASH, Payment.amount_paise), else_=0)), else_=0)).label("cash_paise"),
            func.sum(case((Payment.status == Payment.STATUS_PAID, case((Payment.method.in_((Payment.METHOD_UPI, Payment.METHOD_RAZORPAY)), Payment.amount_paise), else_=0)), else_=0)).label("upi_paise"),
            func.max(Payment.razorpay_payment_id).label("rp_payment_id"),
            func.max(Payment.razorpay_order_id).label("rp_order_id"),
        ).group_by(Payment.order_id).subquery()
    )
    export_statement = (
        select(
            Order.id, Order.order_number, Order.created_at, Order.status, Order.payment_method,
            Order.total_paise, func.coalesce(payment_totals.c.cash_paise, 0),
            func.coalesce(payment_totals.c.upi_paise, 0), payment_totals.c.rp_payment_id,
            payment_totals.c.rp_order_id,
        )
        .outerjoin(payment_totals, payment_totals.c.order_id == Order.id)
    )
    criteria = (order_statement.whereclause,) if order_statement.whereclause is not None else ()
    if criteria:
        export_statement = export_statement.where(*criteria)
    export_statement = export_statement.order_by(Order.created_at.asc(), Order.id.asc()).execution_options(stream_results=True, yield_per=500)
    count_statement = select(func.count(Order.id))
    if criteria:
        count_statement = count_statement.where(*criteria)
    order_count = int(db.session.scalar(count_statement) or 0)
    cash_total = int(db.session.scalar(
        select(func.coalesce(func.sum(Payment.amount_paise), 0))
        .join(Order, Payment.order_id == Order.id)
        .where(Payment.status == Payment.STATUS_PAID, Payment.method == Payment.METHOD_CASH,
               *criteria)
    ) or 0)
    upi_total = int(db.session.scalar(
        select(func.coalesce(func.sum(Payment.amount_paise), 0))
        .join(Order, Payment.order_id == Order.id)
        .where(Payment.status == Payment.STATUS_PAID, Payment.method.in_((Payment.METHOD_UPI, Payment.METHOD_RAZORPAY)),
               *criteria)
    ) or 0)

    from app.services.xlsx_export import create_workbook

    def transaction_rows():
        yield ["Order Code", "Timestamp (IST)", "Status", "Payment Method", "Cash (₹)", "UPI (₹)", "Total (₹)", "Razorpay QR/Payment ID"]
        result = db.session.execute(export_statement)
        for row in result:
            created = row[2]
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            local_stamp = created.astimezone(local_tz).strftime("%Y-%m-%d %H:%M:%S")
            gateway_id = row[8] or row[9] or ""
            yield [row[1], local_stamp, row[3], row[4] or "", Decimal(int(row[6] or 0)) / 100,
                   Decimal(int(row[7] or 0)) / 100, Decimal(int(row[5] or 0)) / 100, gateway_id]

    summary_rows = [
        ["Metric", "Value"], ["Order count", order_count],
        ["Cash total (₹)", Decimal(cash_total) / 100], ["UPI total (₹)", Decimal(upi_total) / 100],
        ["Combined total (₹)", Decimal(cash_total + upi_total) / 100],
        ["Filter: year", filters["year"] or "All"], ["Filter: month", filters["month"] or "All"],
        ["Filter: status", filters["status"] or "All"], ["Filter: payment method", filters["payment_method"] or "All"],
        ["Timezone", local_tz.key],
    ]
    output = create_workbook(transaction_rows(), summary_rows)
    return send_file(
        output, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True, download_name="phoenix-broast-transactions.xlsx", max_age=0,
    )


@bp.route("/locations", methods=["GET", "POST"])
@role_required(User.ROLE_ADMIN)
def locations():
    if request.method == "POST":
        try:
            _create_location()
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
        except IntegrityError:
            db.session.rollback()
            flash("That location could not be saved.", "warning")
        return redirect(url_for("admin.locations"))
    rows = db.session.scalars(select(BusinessLocation).order_by(BusinessLocation.name)).all()
    place_ids = _location_place_ids([row.id for row in rows])
    return render_template(
        "admin/locations.html",
        locations=rows,
        location_place_ids=place_ids,
        google_maps_api_key=current_app.config.get("GOOGLE_MAPS_API_KEY", ""),
    )


@bp.route("/locations/<int:location_id>", methods=["POST"])
@role_required(User.ROLE_ADMIN)
def update_location(location_id: int):
    location = db.session.get(BusinessLocation, location_id)
    if location is None:
        flash("Location not found.", "warning")
        return redirect(url_for("admin.locations"))
    name = " ".join((request.form.get("place_name") or "").split())
    if name and name != location.name:
        if not current_app.config.get("GOOGLE_MAPS_API_KEY"):
            flash("Configure GOOGLE_MAPS_API_KEY to search and save a new place. Existing location details were kept.", "warning")
            return redirect(url_for("admin.locations"))
        try:
            latitude, longitude = _resolved_place_coordinates()
        except ValueError as exc:
            flash(str(exc), "warning")
            return redirect(url_for("admin.locations"))
        location.name = name[:120]
        location.latitude, location.longitude = latitude, longitude
    elif name and request.form.get("latitude") and request.form.get("longitude"):
        try:
            latitude, longitude = _resolved_place_coordinates()
        except ValueError as exc:
            flash(str(exc), "warning")
            return redirect(url_for("admin.locations"))
        location.name = name[:120]
        location.latitude, location.longitude = latitude, longitude
    try:
        # Keep existing resolved coordinates when only the active state changes.
        place_id = (request.form.get("place_id") or "").strip()
    except (TypeError, ValueError):
        place_id = ""
    location.is_active = _flag("is_active")
    if place_id and name:
        _record_location_place(location.id, name, location.latitude, location.longitude, place_id)
    db.session.commit()
    flash(f"Saved {location.name}.", "info")
    return redirect(url_for("admin.locations"))


@bp.route("/locations/<int:location_id>/delete", methods=["POST"])
@role_required(User.ROLE_ADMIN)
def delete_location(location_id: int):
    location = db.session.get(BusinessLocation, location_id)
    if location is None:
        flash("Location not found.", "warning")
        return redirect(url_for("admin.locations"))
    in_use = db.session.scalar(
        select(BusinessSession.id).where(BusinessSession.location_id == location.id).limit(1)
    )
    if in_use is not None:
        flash("This stop is linked to a business shift. Deactivate it instead of deleting it.", "warning")
        return redirect(url_for("admin.locations"))
    label = location.name
    db.session.delete(location)
    db.session.commit()
    flash(f"Deleted {label}.", "info")
    return redirect(url_for("admin.locations"))


@bp.route("/shifts")
@role_required(User.ROLE_ADMIN)
def shifts():
    rows = db.session.scalars(select(BusinessSession).order_by(BusinessSession.id.desc()).limit(100)).all()
    now = datetime.now(timezone.utc)
    board = []
    for row in rows:
        presence = heartbeat_for(row.cashier_id)
        seen = presence.get("last_seen")
        if seen and seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        live = bool(row.status == BusinessSession.STATUS_OPEN and not presence.get("offline")
                    and seen and (now - seen).total_seconds() <= 180)
        board.append({"session": row, "cash": cash_position(row), "live": live, "last_seen": seen})
    return render_template("admin/sessions.html", board=board)


@bp.route("/sessions")
@role_required(User.ROLE_ADMIN)
def sessions():
    return redirect(url_for("admin.shifts"))


@bp.route("/staff", methods=["GET", "POST"])
@role_required(User.ROLE_ADMIN)
def staff():
    if request.method == "POST":
        try:
            _create_user()
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
        except IntegrityError:
            db.session.rollback()
            flash("That username or email is already in use.", "warning")
        return redirect(url_for("admin.staff"))
    users = db.session.scalars(select(User).order_by(User.username)).all()
    assigned_vehicle_ids = {vehicle_id for vehicle_id, assigned in assignments_by_vehicle().items() if assigned}
    vehicles = db.session.scalars(select(CanteenVehicle).order_by(CanteenVehicle.vehicle_number)).all()
    user_vehicles = {user.id: [] for user in users if user.is_cashier}
    for vehicle in vehicles:
        for user in assignments_by_vehicle().get(vehicle.id, []):
            user_vehicles.setdefault(user.id, []).append(vehicle.vehicle_number)
    return render_template("admin/staff.html", users=users, user_vehicles=user_vehicles,
                           unassigned_vehicles=[v for v in vehicles if v.id not in assigned_vehicle_ids])


@bp.route("/staff/<int:user_id>/toggle", methods=["POST"])
@role_required(User.ROLE_ADMIN)
def toggle_staff(user_id: int):
    user = db.session.get(User, user_id)
    if user is None:
        flash("Staff member not found.", "warning")
    elif user.id == current_user.id:
        flash("You cannot deactivate your own admin account.", "warning")
    elif user.is_cashier and user.is_active_user and any(
        user in assigned and not any(other.id != user.id and other.is_active_user for other in assigned)
        for assigned in assignments_by_vehicle().values()
    ):
        flash("Assign another active cashier to each vehicle before deactivating this cashier.", "warning")
    else:
        user.is_active_user = not user.is_active_user
        record_audit("staff_status_update", entity="user", entity_id=user.id, detail=f"active={user.is_active_user}")
        db.session.commit()
        flash(f"{user.username} is now {'active' if user.is_active_user else 'inactive'}.", "info")
    return redirect(url_for("admin.staff"))


@bp.route("/vehicles", methods=["GET", "POST"])
@role_required(User.ROLE_ADMIN)
def vehicles():
    if request.method == "POST":
        try:
            _create_vehicle()
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
        except IntegrityError:
            db.session.rollback()
            flash("That vehicle is already registered.", "warning")
        return redirect(url_for("admin.vehicles"))
    rows = db.session.scalars(
        select(CanteenVehicle).where(CanteenVehicle.is_active.is_(True)).order_by(CanteenVehicle.vehicle_number)
    ).all()
    archived_rows = db.session.scalars(
        select(CanteenVehicle).where(CanteenVehicle.is_active.is_(False)).order_by(CanteenVehicle.vehicle_number)
    ).all()
    locations = db.session.scalars(select(BusinessLocation).where(BusinessLocation.is_active.is_(True)).order_by(BusinessLocation.name)).all()
    cashiers = db.session.scalars(select(User).where(User.role == User.ROLE_CASHIER, User.is_active_user.is_(True)).order_by(User.username)).all()
    return render_template("admin/vehicles.html", vehicle_cards=_live_vehicle_cards(rows), locations=locations, cashiers=cashiers, archived_vehicles=archived_rows)


@bp.route("/vehicles/<int:vehicle_id>/archive", methods=["POST"])
@role_required(User.ROLE_ADMIN)
def archive_vehicle(vehicle_id: int):
    vehicle = db.session.get(CanteenVehicle, vehicle_id)
    if vehicle is None:
        flash("Vehicle not found.", "warning")
        return redirect(url_for("admin.vehicles"))

    action = request.form.get("action", "archive")
    if action == "archive":
        if not vehicle.is_active:
            flash(f"{vehicle.vehicle_number} is already archived.", "info")
            return redirect(url_for("admin.vehicles"))
        open_session = db.session.scalar(
            select(BusinessSession)
            .where(
                BusinessSession.vehicle_id == vehicle.id,
                BusinessSession.status == BusinessSession.STATUS_OPEN,
            )
            .order_by(BusinessSession.id.desc())
        )
        if open_session is not None:
            cashier = open_session.cashier.full_name or open_session.cashier.username
            flash(f"Cannot archive {vehicle.vehicle_number} while {cashier} has an open shift. Close the shift first.", "warning")
            return redirect(url_for("admin.vehicles"))
        vehicle.is_active = False
        record_audit(
            "vehicle_archived",
            entity="vehicle",
            entity_id=vehicle.id,
            detail=f"{vehicle.vehicle_number} · {vehicle.name}",
        )
        db.session.commit()
        flash(f"Archived {vehicle.vehicle_number}. Historical orders, payments, shifts, and audit records were retained.", "info")
        return redirect(url_for("admin.vehicles"))

    if action == "restore":
        if vehicle.is_active:
            flash(f"{vehicle.vehicle_number} is already active.", "info")
            return redirect(url_for("admin.vehicles"))
        assigned_ids = assignment_for_vehicle(vehicle.id)
        active_cashier_count = db.session.scalar(
            select(func.count(User.id)).where(
                User.id.in_(assigned_ids or {-1}),
                User.role == User.ROLE_CASHIER,
                User.is_active_user.is_(True),
            )
        )
        if not active_cashier_count:
            flash(f"Assign at least one active cashier to {vehicle.vehicle_number} before restoring it.", "warning")
            return redirect(url_for("admin.vehicles"))
        vehicle.is_active = True
        record_audit(
            "vehicle_restored",
            entity="vehicle",
            entity_id=vehicle.id,
            detail=f"{vehicle.vehicle_number} · {vehicle.name}",
        )
        db.session.commit()
        flash(f"Restored {vehicle.vehicle_number} with its existing cashier assignment.", "info")
        return redirect(url_for("admin.vehicles"))

    flash("Unknown vehicle action.", "warning")
    return redirect(url_for("admin.vehicles"))


@bp.route("/vehicles/<int:vehicle_id>/cashiers", methods=["POST"])
@role_required(User.ROLE_ADMIN)
def update_vehicle_cashiers(vehicle_id: int):
    vehicle = db.session.get(CanteenVehicle, vehicle_id)
    if vehicle is None:
        flash("Vehicle not found.", "warning")
        return redirect(url_for("admin.vehicles"))
    assigned = set(assignment_for_vehicle(vehicle.id))
    active_assigned = set(db.session.scalars(
        select(User.id).where(
            User.id.in_(assigned or {-1}),
            User.role == User.ROLE_CASHIER,
            User.is_active_user.is_(True),
        )
    ).all())
    operation = request.form.get("operation")
    raw_cashier_id = request.form.get("cashier_id", "")
    if not raw_cashier_id.isdigit():
        flash("Choose a valid active cashier.", "warning")
        return redirect(url_for("admin.vehicles"))
    cashier_id = int(raw_cashier_id)
    if operation == "add":
        cashier = db.session.get(User, cashier_id)
        if cashier is None or cashier.role != User.ROLE_CASHIER or not cashier.is_active_user:
            flash("Choose a valid active cashier.", "warning")
            return redirect(url_for("admin.vehicles"))
        active_assigned.add(cashier_id)
    elif operation == "remove":
        if cashier_id not in active_assigned:
            flash("That cashier is not assigned to this vehicle.", "warning")
            return redirect(url_for("admin.vehicles"))
        if len(active_assigned) <= 1:
            flash("Each vehicle must keep at least one active cashier assigned.", "warning")
            return redirect(url_for("admin.vehicles"))
        active_assigned.remove(cashier_id)
    else:
        flash("Unknown cashier assignment action.", "warning")
        return redirect(url_for("admin.vehicles"))
    set_vehicle_cashiers(vehicle.id, sorted(active_assigned), current_user.id)
    record_audit("vehicle_cashiers_update", entity="vehicle_assignment", entity_id=vehicle.id, detail=json.dumps(sorted(active_assigned)))
    db.session.commit()
    flash(f"Cashier assignments updated for {vehicle.vehicle_number}.", "info")
    return redirect(url_for("admin.vehicles"))


@bp.route("/vehicles/<int:vehicle_id>/location", methods=["POST"])
@role_required(User.ROLE_ADMIN)
def update_vehicle_location(vehicle_id: int):
    vehicle = db.session.get(CanteenVehicle, vehicle_id)
    if vehicle is None:
        flash("Vehicle not found.", "warning")
        return redirect(url_for("admin.vehicles"))
    name = " ".join((request.form.get("location_name") or "").split())
    try:
        latitude, longitude = _form_coordinates()
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("admin.vehicles"))
    if not name and latitude is not None:
        name = f"GPS {latitude:.5f}, {longitude:.5f}"
    if not name:
        flash("Enter a location label or GPS coordinates.", "warning")
        return redirect(url_for("admin.vehicles"))
    location = db.session.scalar(select(BusinessLocation).where(func.lower(BusinessLocation.name) == name.lower()))
    if location is None:
        location = BusinessLocation(name=name, latitude=latitude, longitude=longitude, is_active=True)
        db.session.add(location)
        db.session.flush()
    else:
        location.is_active = True
        if latitude is not None:
            location.latitude, location.longitude = latitude, longitude
    detail = json.dumps({
        "location_id": location.id,
        "location_name": location.name,
        "latitude": location.latitude,
        "longitude": location.longitude,
    }, separators=(",", ":"))
    # Keep an open shift's fallback label and coordinates in sync, so the next
    # silent cashier heartbeat continues from this admin-selected stop.
    open_sessions = db.session.scalars(
        select(BusinessSession).where(
            BusinessSession.vehicle_id == vehicle.id,
            BusinessSession.status == BusinessSession.STATUS_OPEN,
        )
    ).all()
    for session in open_sessions:
        session.location_id = location.id
        session.location_name = location.name
        session.latitude = location.latitude
        session.longitude = location.longitude
    record_audit("vehicle_location_update", entity="vehicle_location", entity_id=vehicle.id, detail=detail)
    db.session.commit()
    flash(f"Updated {vehicle.vehicle_number} location.", "info")
    return redirect(url_for("admin.vehicles"))


@bp.route("/menu", methods=["GET", "POST"])
@role_required(User.ROLE_ADMIN)
def menu():
    if request.method == "POST":
        kind = request.form.get("kind")
        try:
            if kind == "item":
                _create_item()
            elif kind == "combo":
                _create_combo()
            elif kind == "category":
                _create_category()
            else:
                flash("Unknown catalog action.", "warning")
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
        except IntegrityError:
            db.session.rollback()
            flash("That name is already in the catalog.", "warning")
    categories = db.session.scalars(select(Category).order_by(Category.sort_order, Category.name)).all()
    items = db.session.scalars(select(MenuItem).order_by(MenuItem.name)).all()
    combos = db.session.scalars(select(ComboItem).order_by(ComboItem.name)).all()
    active_menu_count = sum(1 for item in items if item.is_sellable)
    return render_template(
        "admin/menu.html",
        categories=categories,
        items=items,
        combos=combos,
        active_menu_count=active_menu_count,
        inactive_menu_count=len(items) - active_menu_count,
    )


@bp.route("/menu/categories/<int:category_id>/toggle", methods=["POST"])
@role_required(User.ROLE_ADMIN)
def toggle_category(category_id: int):
    category = db.session.get(Category, category_id)
    if category is None:
        flash("Category not found.", "warning")
        return redirect(url_for("admin.menu"))
    category.is_active = not category.is_active
    record_audit("menu_category_toggle", entity="category", entity_id=category.id, detail=category.name)
    db.session.commit()
    flash(f"{category.name} is now {'active' if category.is_active else 'inactive'}.", "info")
    return redirect(url_for("admin.menu"))


@bp.route("/menu/items/<int:item_id>", methods=["POST"])
@role_required(User.ROLE_ADMIN)
def update_item(item_id: int):
    item = db.session.get(MenuItem, item_id)
    if item is None:
        flash("Item not found.", "warning")
        return redirect(url_for("admin.menu"))
    try:
        name = " ".join((request.form.get("name") or "").split())
        if not name:
            raise ValueError("A name is required.")
        item.name = name[:120]
        if _flag("clear_price"):
            item.price_paise = None
        else:
            raw = (request.form.get("price_rupees") or "").strip()
            if raw:
                item.price_paise = rupees_to_paise(raw)
        activate = request.form.get("activate") == "1"
        next_active = activate or _flag("is_active")
        if next_active and item.price_paise is None:
            raise ValueError("Enter a price before activating this item.")
        item.is_active = next_active
        item.is_available = activate or _flag("is_available")
        category_id = request.form.get("category_id") or ""
        if category_id.isdigit():
            item.category_id = int(category_id)
        record_audit("menu_item_update", entity="menu_item", entity_id=item.id, detail=item.name)
        db.session.commit()
        flash(f"Saved {item.name}.", "info")
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
    return redirect(url_for("admin.menu"))


@bp.route("/menu/items/<int:item_id>/toggle", methods=["POST"])
@role_required(User.ROLE_ADMIN)
def toggle_item(item_id: int):
    item = db.session.get(MenuItem, item_id)
    if item is None:
        flash("Item not found.", "warning")
        return redirect(url_for("admin.menu"))
    next_active = not item.is_sellable
    if next_active and (item.price_paise is None or item.price_paise < 0):
        flash("Set a price before activating this item.", "warning")
        return redirect(url_for("admin.menu"))
    item.is_active = next_active
    item.is_available = next_active
    record_audit("menu_item_toggle", entity="menu_item", entity_id=item.id, detail=item.name)
    db.session.commit()
    flash(f"{item.name} is now {'active' if item.is_active else 'inactive'}.", "info")
    return redirect(url_for("admin.menu"))


@bp.route("/menu/combos/<int:combo_id>", methods=["POST"])
@role_required(User.ROLE_ADMIN)
def update_combo(combo_id: int):
    combo = db.session.get(ComboItem, combo_id)
    if combo is None:
        flash("Combo not found.", "warning")
        return redirect(url_for("admin.menu"))
    try:
        name = " ".join((request.form.get("name") or "").split())
        if not name:
            raise ValueError("A name is required.")
        combo.name = name[:120]
        if _flag("clear_price"):
            combo.price_paise = None
        else:
            raw = (request.form.get("price_rupees") or "").strip()
            if raw:
                combo.price_paise = rupees_to_paise(raw)
        combo.is_active = _flag("is_active")
        combo.is_available = _flag("is_available")
        if combo.is_active and combo.price_paise is None:
            raise ValueError("Enter a price before activating this combo.")
        raw_ids = request.form.getlist("component_ids")
        if any(not value.isdigit() for value in raw_ids):
            raise ValueError("Choose valid menu items for this combo.")
        ids = list(dict.fromkeys(int(value) for value in raw_ids))
        if not ids:
            raise ValueError("A combo must contain at least one menu item.")
        components = list(db.session.scalars(select(MenuItem).where(MenuItem.id.in_(ids))).all())
        if len(components) != len(ids):
            raise ValueError("One or more selected menu items could not be found.")
        # Replace the many-to-many membership in this request's single DB transaction.
        combo.components = components
        record_audit("combo_update", entity="combo", entity_id=combo.id, detail=combo.name)
        db.session.commit()
        flash(f"Saved {combo.name}.", "info")
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
    except IntegrityError:
        db.session.rollback()
        flash("That combo name is already used.", "warning")
    return redirect(url_for("admin.menu"))


@bp.route("/menu/combos/<int:combo_id>/toggle", methods=["POST"])
@role_required(User.ROLE_ADMIN)
def toggle_combo(combo_id: int):
    combo = db.session.get(ComboItem, combo_id)
    if combo is None:
        flash("Combo not found.", "warning")
        return redirect(url_for("admin.menu"))
    next_active = not combo.is_sellable
    if next_active and (combo.price_paise is None or combo.price_paise < 0):
        flash("Set a price before activating this combo.", "warning")
        return redirect(url_for("admin.menu"))
    combo.is_active = next_active
    combo.is_available = next_active
    record_audit("menu_combo_toggle", entity="combo", entity_id=combo.id, detail=combo.name)
    db.session.commit()
    flash(f"{combo.name} is now {'active' if combo.is_active else 'inactive'}.", "info")
    return redirect(url_for("admin.menu"))


@bp.route("/operations", methods=["GET", "POST"])
@role_required(User.ROLE_ADMIN)
def operations():
    if request.method == "POST":
        kind = request.form.get("kind")
        try:
            if kind == "vehicle":
                _create_vehicle()
            elif kind == "location":
                _create_location()
            elif kind == "user":
                _create_user()
            elif kind == "inventory":
                _update_inventory()
            else:
                flash("Unknown action.", "warning")
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
        except IntegrityError:
            db.session.rollback()
            flash("That record already exists.", "warning")
    vehicles = db.session.scalars(select(CanteenVehicle).order_by(CanteenVehicle.vehicle_number)).all()
    locations = db.session.scalars(select(BusinessLocation).order_by(BusinessLocation.name)).all()
    users = db.session.scalars(select(User).order_by(User.username)).all()
    inventory = db.session.scalars(select(Inventory)).all()
    items = db.session.scalars(select(MenuItem).order_by(MenuItem.name)).all()
    return render_template(
        "admin/operations.html",
        vehicles=vehicles,
        locations=locations,
        users=users,
        inventory=inventory,
        items=items,
    )


def _create_category() -> None:
    name = " ".join((request.form.get("name") or "").split())
    if not name:
        raise ValueError("Category name is required.")
    db.session.add(Category(name=name[:80], sort_order=_whole(request.form.get("sort_order"), default=0)))
    record_audit("category_create", entity="category", detail=name, user_id=current_user.id)
    db.session.commit()
    flash(f"Added category {name}.", "info")


def _create_item() -> None:
    name = " ".join((request.form.get("name") or "").split())
    if not name:
        raise ValueError("Item name is required.")
    raw_price = (request.form.get("price_rupees") or "").strip()
    price = None if not raw_price else rupees_to_paise(raw_price)
    active = _flag("is_active")
    if active and price is None:
        raise ValueError("Set a price or create this item inactive.")
    category_id = request.form.get("category_id") or ""
    item = MenuItem(
        name=name[:120],
        category_id=int(category_id) if category_id.isdigit() else None,
        price_paise=price,
        description=(request.form.get("description") or "").strip()[:255] or None,
        is_active=active,
        is_available=active and _flag("is_available"),
    )
    db.session.add(item)
    db.session.flush()
    db.session.add(Inventory(menu_item=item, quantity_on_hand=0, low_stock_threshold=5))
    record_audit("menu_item_create", entity="menu_item", entity_id=item.id, detail=name)
    db.session.commit()
    flash(f"Added {name}.", "info")


def _create_combo() -> None:
    name = " ".join((request.form.get("name") or "").split())
    if not name:
        raise ValueError("Combo name is required.")
    raw_price = (request.form.get("price_rupees") or "").strip()
    price = None if not raw_price else rupees_to_paise(raw_price)
    active = _flag("is_active")
    if active and price is None:
        raise ValueError("Set a price or create this combo inactive.")
    ids = [int(value) for value in request.form.getlist("component_ids") if value.isdigit()]
    if not ids:
        raise ValueError("Choose at least one component.")
    combo = ComboItem(
        name=name[:120],
        price_paise=price,
        is_active=active,
        is_available=active and _flag("is_available"),
    )
    combo.components = list(db.session.scalars(select(MenuItem).where(MenuItem.id.in_(ids))).all())
    db.session.add(combo)
    record_audit("combo_create", entity="combo", detail=name)
    db.session.commit()
    flash(f"Added combo {name}.", "info")


def _create_vehicle() -> None:
    number = " ".join((request.form.get("vehicle_number") or "").split()).upper()
    name = " ".join((request.form.get("name") or "").split())
    if not number or not name:
        raise ValueError("Vehicle number and name are required.")
    try:
        cashier_id = int(request.form.get("cashier_id") or "")
    except ValueError as exc:
        raise ValueError("Assign at least one active cashier to every vehicle.") from exc
    cashier = db.session.get(User, cashier_id)
    if cashier is None or cashier.role != User.ROLE_CASHIER or not cashier.is_active_user:
        raise ValueError("Assign an active cashier to every vehicle.")
    vehicle = CanteenVehicle(vehicle_number=number[:32], name=name[:120], is_active=True)
    db.session.add(vehicle)
    db.session.flush()
    set_vehicle_cashiers(vehicle.id, [cashier.id], current_user.id)
    record_audit("vehicle_create", entity="vehicle", detail=number)
    db.session.commit()
    flash(f"Added vehicle {number}.", "info")


def _create_location() -> None:
    name = " ".join((request.form.get("name") or "").split())
    if not name or len(name) > 120:
        raise ValueError("Enter a location name up to 120 characters.")
    latitude, longitude = _form_coordinates()
    location = BusinessLocation(
        name=name,
        latitude=latitude,
        longitude=longitude,
        is_active=_flag("is_active"),
    )
    db.session.add(location)
    db.session.flush()
    record_audit("location_create", entity="location", detail=name)
    db.session.commit()
    flash(f"Added {name}.", "info")


def _resolved_place_coordinates() -> tuple[float, float]:
    raw_latitude = (request.form.get("latitude") or "").strip()
    raw_longitude = (request.form.get("longitude") or "").strip()
    if not raw_latitude or not raw_longitude:
        raise ValueError("Select a Google Maps result to resolve its coordinates before saving.")
    try:
        latitude, longitude = float(raw_latitude), float(raw_longitude)
    except ValueError as exc:
        raise ValueError("The selected place returned invalid coordinates. Select it again.") from exc
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("The selected place returned out-of-range coordinates.")
    return latitude, longitude


def _record_location_place(location_id, name, latitude, longitude, place_id):
    record_audit(
        "location_place_resolved",
        entity="location_place",
        entity_id=location_id,
        detail=json.dumps({
            "name": name,
            "latitude": latitude,
            "longitude": longitude,
            "place_id": place_id[:255],
        }, separators=(",", ":")),
        user_id=current_user.id,
    )


def _location_place_ids(location_ids):
    if not location_ids:
        return {}
    values = {}
    rows = db.session.scalars(
        select(AuditLog).where(
            AuditLog.action == "location_place_resolved",
            AuditLog.entity == "location_place",
            AuditLog.entity_id.in_([str(value) for value in location_ids]),
        ).order_by(AuditLog.id.desc())
    ).all()
    for row in rows:
        try:
            key = int(row.entity_id)
            if key not in values:
                values[key] = json.loads(row.detail or "{}").get("place_id", "")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    return values


def _create_user() -> None:
    username = (request.form.get("username") or "").strip()
    email = (request.form.get("email") or "").strip().lower()
    password = request.form.get("password") or ""
    role = request.form.get("role") or User.ROLE_CASHIER
    if role not in (User.ROLE_ADMIN, User.ROLE_CASHIER):
        raise ValueError("Role must be ADMIN or CASHIER.")
    if len(username) < 3 or len(password) < 8 or "@" not in email:
        raise ValueError("Username, a valid email, and a password of 8 or more characters are required.")
    user = User(
        username=username[:64],
        email=email[:255],
        role=role,
        full_name=(" ".join((request.form.get("full_name") or "").split()) or None),
        is_active_user=True,
    )
    user.set_password(password)
    db.session.add(user)
    record_audit("user_create", entity="user", detail=f"{username} {role}")
    db.session.commit()
    flash(f"Added {username}.", "info")


def _update_inventory() -> None:
    inv = db.session.get(Inventory, _whole(request.form.get("inventory_id")))
    if inv is None:
        raise ValueError("Stock row not found.")
    inv.quantity_on_hand = _whole(request.form.get("quantity_on_hand"))
    inv.low_stock_threshold = _whole(request.form.get("low_stock_threshold"))
    record_audit("inventory_update", entity="inventory", entity_id=inv.id, detail=str(inv.quantity_on_hand))
    db.session.commit()
    flash("Stock updated.", "info")


def _form_coordinates() -> tuple[float | None, float | None]:
    raw_latitude = (request.form.get("latitude") or "").strip()
    raw_longitude = (request.form.get("longitude") or "").strip()
    if not raw_latitude and not raw_longitude:
        return None, None
    if not raw_latitude or not raw_longitude:
        raise ValueError("Enter both latitude and longitude, or leave both empty.")
    try:
        latitude, longitude = float(raw_latitude), float(raw_longitude)
    except ValueError as exc:
        raise ValueError("Coordinates must be decimal numbers.") from exc
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("Those coordinates are out of range.")
    return latitude, longitude


def _whole(value, default: int | None = None) -> int:
    text = str(value if value is not None else "").strip()
    if text == "" and default is not None:
        return default
    if not text.isdigit():
        raise ValueError("Quantities must be whole numbers.")
    number = int(text)
    if number > 1_000_000:
        raise ValueError("That quantity is too large.")
    return number
