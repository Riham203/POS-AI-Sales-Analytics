"""Parameterized, read-only sales analytics over the existing POS tables."""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select

from app.extensions import db
from app.models.location import BusinessLocation
from app.models.menu import Category, ComboItem, MenuItem
from app.models.order import Order, OrderItem
from app.models.payment import Payment
from app.models.receipt import AuditLog
from app.models.session import BusinessSession
from app.models.user import User
from app.models.vehicle import CanteenVehicle
from app.services.live_tracking import ASSIGNMENT_ACTION, HEARTBEAT_ACTION

IST = ZoneInfo("Asia/Kolkata")
PAID = Order.status == Order.STATUS_PAID


def _utc_naive(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _window(period: str, today: date) -> tuple[datetime, datetime, datetime, datetime]:
    """Return local selected range and its equal-length preceding range in UTC."""
    if period == "month":
        start_day = today.replace(day=1)
        days = (today - start_day).days + 1
    elif period == "7d":
        days = 7
        start_day = today - timedelta(days=6)
    else:
        period = "today"
        days = 1
        start_day = today
    end_day = today + timedelta(days=1)
    previous_end_day = start_day
    previous_start_day = previous_end_day - timedelta(days=days)
    return (
        _utc_naive(datetime.combine(start_day, time.min, IST)),
        _utc_naive(datetime.combine(end_day, time.min, IST)),
        _utc_naive(datetime.combine(previous_start_day, time.min, IST)),
        _utc_naive(datetime.combine(previous_end_day, time.min, IST)),
    )


def _paid_totals(start: datetime, end: datetime) -> tuple[int, int]:
    count, revenue = db.session.execute(
        select(func.count(Order.id), func.coalesce(func.sum(Order.total_paise), 0)).where(
            PAID, Order.created_at >= start, Order.created_at < end
        )
    ).one()
    return int(count or 0), int(revenue or 0)


def _delta(current: int, previous: int) -> float | None:
    if previous == 0:
        return 0.0 if current == 0 else None
    return round((current - previous) * 100 / previous, 1)


def _payment_split(start: datetime, end: datetime) -> list[dict]:
    rows = db.session.execute(
        select(
            Payment.method,
            func.count(Payment.id),
            func.coalesce(func.sum(Payment.amount_paise), 0),
        )
        .join(Order, Order.id == Payment.order_id)
        .where(
            Payment.status == Payment.STATUS_PAID,
            Order.created_at >= start,
            Order.created_at < end,
        )
        .group_by(Payment.method)
        .order_by(Payment.method)
    ).all()
    total = sum(int(row[2] or 0) for row in rows)
    return [
        {"method": method or "Other", "payment_count": int(count or 0), "revenue_paise": int(amount or 0),
         "share_percent": round(int(amount or 0) * 100 / total, 1) if total else 0.0}
        for method, count, amount in rows
    ]


def _sales_by_product(start: datetime, end: datetime) -> list[dict]:
    kind = case((OrderItem.combo_item_id.is_not(None), "Combo"), else_="Menu item")
    category = case(
        (OrderItem.combo_item_id.is_not(None), "Combos"),
        else_=func.coalesce(Category.name, "Uncategorized"),
    )
    rows = db.session.execute(
        select(
            OrderItem.name,
            kind,
            category,
            func.coalesce(func.sum(OrderItem.quantity), 0),
            func.coalesce(func.sum(OrderItem.price_paise * OrderItem.quantity), 0),
            OrderItem.menu_item_id,
            OrderItem.combo_item_id,
        )
        .join(Order, Order.id == OrderItem.order_id)
        .outerjoin(MenuItem, MenuItem.id == OrderItem.menu_item_id)
        .outerjoin(Category, Category.id == MenuItem.category_id)
        .where(PAID, Order.created_at >= start, Order.created_at < end)
        .group_by(OrderItem.name, kind, category, OrderItem.menu_item_id, OrderItem.combo_item_id)
        .order_by(func.sum(OrderItem.quantity).desc(), func.sum(OrderItem.price_paise * OrderItem.quantity).desc())
    ).all()
    return [
        {"name": name, "kind": product_kind, "category": category_name,
         "quantity": int(quantity or 0), "revenue_paise": int(revenue or 0),
         "menu_item_id": menu_item_id, "combo_item_id": combo_item_id}
        for name, product_kind, category_name, quantity, revenue, menu_item_id, combo_item_id in rows
    ]


def _item_sales(start: datetime, end: datetime) -> dict[int, tuple[int, int]]:
    rows = db.session.execute(
        select(OrderItem.menu_item_id, func.sum(OrderItem.quantity),
               func.sum(OrderItem.price_paise * OrderItem.quantity))
        .join(Order, Order.id == OrderItem.order_id)
        .where(PAID, OrderItem.menu_item_id.is_not(None), Order.created_at >= start, Order.created_at < end)
        .group_by(OrderItem.menu_item_id)
    ).all()
    return {int(item_id): (int(qty or 0), int(revenue or 0)) for item_id, qty, revenue in rows}


def _vehicle_sales(start: datetime, end: datetime) -> list[dict]:
    rows = db.session.execute(
        select(CanteenVehicle.id, CanteenVehicle.name, CanteenVehicle.vehicle_number,
               func.count(Order.id), func.coalesce(func.sum(Order.total_paise), 0))
        .select_from(Order)
        .outerjoin(BusinessSession, Order.session_id == BusinessSession.id)
        .outerjoin(CanteenVehicle, BusinessSession.vehicle_id == CanteenVehicle.id)
        .where(PAID, Order.created_at >= start, Order.created_at < end)
        .group_by(CanteenVehicle.id, CanteenVehicle.name, CanteenVehicle.vehicle_number)
        .order_by(func.sum(Order.total_paise).desc())
    ).all()
    return [{"vehicle_id": i, "name": name or (number or "Unassigned vehicle"), "vehicle_number": number,
             "order_count": int(count or 0), "revenue_paise": int(revenue or 0)}
            for i, name, number, count, revenue in rows]


def _location_sales(start: datetime, end: datetime) -> list[dict]:
    label = func.coalesce(BusinessSession.location_name, BusinessLocation.name, "Unassigned stop")
    rows = db.session.execute(
        select(label, func.count(Order.id), func.coalesce(func.sum(Order.total_paise), 0))
        .select_from(Order)
        .outerjoin(BusinessSession, Order.session_id == BusinessSession.id)
        .outerjoin(BusinessLocation, BusinessLocation.id == BusinessSession.location_id)
        .where(PAID, Order.created_at >= start, Order.created_at < end)
        .group_by(label).order_by(func.sum(Order.total_paise).desc())
    ).all()
    return [{"name": name, "order_count": int(count or 0), "revenue_paise": int(revenue or 0)}
            for name, count, revenue in rows]


def _vehicle_statuses(now_utc: datetime) -> list[dict]:
    vehicles = db.session.scalars(
        select(CanteenVehicle).where(CanteenVehicle.is_active.is_(True)).order_by(CanteenVehicle.vehicle_number)
    ).all()
    assignment_rows = db.session.execute(
        select(AuditLog.entity_id, AuditLog.detail)
        .where(AuditLog.action == ASSIGNMENT_ACTION, AuditLog.entity == "vehicle")
        .order_by(AuditLog.id.desc())
    ).all()
    assignments: dict[int, list[int]] = {}
    for entity_id, detail in assignment_rows:
        try:
            key = int(entity_id)
            if key not in assignments:
                import json
                assignments[key] = [int(value) for value in json.loads(detail or "[]")]
        except (TypeError, ValueError):
            continue

    cashier_ids = {cashier_id for ids in assignments.values() for cashier_id in ids}
    cashier_by_id = {user.id: user for user in db.session.scalars(
        select(User).where(User.id.in_(cashier_ids), User.role == User.ROLE_CASHIER)
    ).all()} if cashier_ids else {}
    heartbeat_rows = db.session.execute(
        select(AuditLog.entity_id, AuditLog.detail, AuditLog.created_at)
        .where(AuditLog.action == HEARTBEAT_ACTION, AuditLog.entity == "user")
        .order_by(AuditLog.id.desc())
    ).all()
    heartbeat_by_user = {}
    for entity_id, detail, created_at in heartbeat_rows:
        try:
            user_id = int(entity_id)
            if user_id not in heartbeat_by_user:
                import json
                heartbeat_by_user[user_id] = (json.loads(detail or "{}"), created_at)
        except (TypeError, ValueError):
            continue
    statuses = []
    for vehicle in vehicles:
        assigned = [cashier_by_id[i] for i in assignments.get(vehicle.id, []) if i in cashier_by_id]
        presences = [(user, heartbeat_by_user[user.id]) for user in assigned if user.id in heartbeat_by_user]
        presences.sort(key=lambda pair: pair[1][1], reverse=True)
        user, presence_pair = presences[0] if presences else (None, None)
        data, seen = presence_pair if presence_pair else ({}, None)
        age = (now_utc - (seen.replace(tzinfo=timezone.utc) if seen.tzinfo is None else seen.astimezone(timezone.utc))).total_seconds() if seen else None
        if not vehicle.is_active or not seen or data.get("offline") or age > 3600:
            status = "OFFLINE"
        elif age <= 300:
            status = "ACTIVE"
        else:
            status = "STALE"
        lat, lon = data.get("latitude"), data.get("longitude")
        try:
            lat, lon = (float(lat), float(lon)) if lat is not None and lon is not None else (None, None)
        except (TypeError, ValueError):
            lat, lon = None, None
        pin = f"https://www.google.com/maps?q={lat},{lon}" if lat is not None and lon is not None else None
        statuses.append({
            "name": vehicle.name, "vehicle_number": vehicle.vehicle_number, "status": status,
            "cashiers": [person.username for person in assigned], "active_cashier": user.username if user else None,
            "last_seen": seen, "location_name": data.get("location_name") or "Unassigned stop",
            "latitude": lat, "longitude": lon, "maps_url": pin,
        })
    return statuses


def build_analytics(period: str = "today", now: datetime | None = None) -> dict:
    """Build the full page snapshot; all monetary values remain integer paise."""
    now = now or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    now = now.astimezone(IST)
    today = now.date()
    period = period if period in {"today", "7d", "month"} else "today"
    start, end, previous_start, previous_end = _window(period, today)
    paid_orders, revenue = _paid_totals(start, end)
    previous_orders, previous_revenue = _paid_totals(previous_start, previous_end)

    local_today_start = _utc_naive(datetime.combine(today, time.min, IST))
    local_tomorrow = _utc_naive(datetime.combine(today + timedelta(days=1), time.min, IST))
    yesterday_start = local_today_start - timedelta(days=1)
    week_start = _utc_naive(datetime.combine(today - timedelta(days=today.weekday()), time.min, IST))
    next_week_start = week_start + timedelta(days=7)
    last_week_start = week_start - timedelta(days=7)
    last_week_comparison_end = min(last_week_start + timedelta(days=today.weekday() + 1), week_start + timedelta(days=7))
    today_orders, today_revenue = _paid_totals(local_today_start, local_tomorrow)
    yesterday_orders, yesterday_revenue = _paid_totals(yesterday_start, local_today_start)
    week_orders, week_revenue = _paid_totals(week_start, min(next_week_start, local_tomorrow))
    last_week_orders, last_week_revenue = _paid_totals(last_week_start, last_week_comparison_end)
    month_start = _utc_naive(datetime.combine(today.replace(day=1), time.min, IST))
    month_orders, month_revenue = _paid_totals(month_start, local_tomorrow)
    month_payment_split = _payment_split(month_start, local_tomorrow)
    today_payment_split = _payment_split(local_today_start, local_tomorrow)
    aov = revenue // paid_orders if paid_orders else 0

    hour_rows = db.session.execute(
        select(Order.created_at, Order.total_paise)
        .where(PAID, Order.created_at >= local_today_start, Order.created_at < local_tomorrow)
    ).all()
    hourly = [{"hour": hour, "orders": 0, "revenue_paise": 0} for hour in range(24)]
    for created_at, amount in hour_rows:
        stamp = created_at.replace(tzinfo=timezone.utc) if created_at.tzinfo is None else created_at
        index = stamp.astimezone(IST).hour
        hourly[index]["orders"] += 1
        hourly[index]["revenue_paise"] += int(amount or 0)
    hourly_max = max((row["revenue_paise"] for row in hourly), default=0)
    for row in hourly:
        row["bar_percent"] = int(row["revenue_paise"] * 100 / hourly_max) if hourly_max else 0
    peak = max(hourly, key=lambda row: row["revenue_paise"], default=None)

    trend_start_day = today - timedelta(days=6)
    trend_start = _utc_naive(datetime.combine(trend_start_day, time.min, IST))
    trend_orders = db.session.execute(
        select(Order.created_at, Order.total_paise).where(PAID, Order.created_at >= trend_start, Order.created_at < local_tomorrow)
    ).all()
    trend_map = {trend_start_day + timedelta(days=i): {"orders": 0, "revenue_paise": 0} for i in range(7)}
    for created_at, amount in trend_orders:
        stamp = created_at.replace(tzinfo=timezone.utc) if created_at.tzinfo is None else created_at
        day = stamp.astimezone(IST).date()
        if day in trend_map:
            trend_map[day]["orders"] += 1
            trend_map[day]["revenue_paise"] += int(amount or 0)
    trend_max = max((row["revenue_paise"] for row in trend_map.values()), default=0)
    trend = [{"day": day, **values, "bar_percent": int(values["revenue_paise"] * 100 / trend_max) if trend_max else 0}
             for day, values in trend_map.items()]

    products = _sales_by_product(start, end)
    previous_products = _sales_by_product(previous_start, previous_end)
    previous_by_key = {(row["kind"], row["name"]): row for row in previous_products}
    current_by_key = {(row["kind"], row["name"]): row for row in products}
    declines = []
    for key in previous_by_key.keys() | current_by_key.keys():
        old = previous_by_key.get(key)
        row = current_by_key.get(key)
        if old and (row is None or row["quantity"] < old["quantity"] or row["revenue_paise"] < old["revenue_paise"]):
            current_row = row or {**old, "quantity": 0, "revenue_paise": 0}
            declines.append({**current_row, "previous_quantity": old["quantity"], "previous_revenue_paise": old["revenue_paise"]})
    declines.sort(key=lambda item: (item["revenue_paise"] - item["previous_revenue_paise"], item["quantity"] - item["previous_quantity"]))
    today_item_sales = _item_sales(local_today_start, local_tomorrow)
    active_items = db.session.scalars(select(MenuItem).where(MenuItem.is_active.is_(True))).all()
    no_sales = [{"name": item.name, "price_paise": item.price_paise} for item in active_items if item.id not in today_item_sales]
    categories: dict[str, dict] = {}
    for row in products:
        group = categories.setdefault(row["category"], {"name": row["category"], "quantity": 0, "revenue_paise": 0})
        group["quantity"] += row["quantity"]
        group["revenue_paise"] += row["revenue_paise"]
    standalone = [row for row in products if row["kind"] == "Menu item"]
    combos = [row for row in products if row["kind"] == "Combo"]
    combo_summary = {
        "menu_item_quantity": sum(row["quantity"] for row in standalone),
        "menu_item_revenue_paise": sum(row["revenue_paise"] for row in standalone),
        "combo_quantity": sum(row["quantity"] for row in combos),
        "combo_revenue_paise": sum(row["revenue_paise"] for row in combos),
    }

    unpriced_items = db.session.scalars(select(MenuItem).where((MenuItem.price_paise.is_(None)) | (MenuItem.price_paise <= 0))).all()
    unpriced_combos = db.session.scalars(select(ComboItem).where((ComboItem.price_paise.is_(None)) | (ComboItem.price_paise <= 0))).all()
    hygiene = {
        "inactive_categories": db.session.scalars(select(Category).where(Category.is_active.is_(False)).order_by(Category.name)).all(),
        "inactive_items": db.session.scalars(select(MenuItem).where(MenuItem.is_active.is_(False)).order_by(MenuItem.name)).all(),
        "inactive_combos": db.session.scalars(select(ComboItem).where(ComboItem.is_active.is_(False)).order_by(ComboItem.name)).all(),
        "unpriced_items": unpriced_items,
        "unpriced_combos": unpriced_combos,
    }

    vehicles = _vehicle_sales(start, end)
    vehicle_total = sum(row["revenue_paise"] for row in vehicles)
    for row in vehicles:
        row["share_percent"] = round(row["revenue_paise"] * 100 / vehicle_total, 1) if vehicle_total else 0.0
    month_locations = _location_sales(month_start, local_tomorrow)
    return {
        "period": period, "start_date": start, "end_date": end, "paid_orders": paid_orders,
        "revenue_paise": revenue, "aov_paise": aov, "previous_orders": previous_orders,
        "previous_revenue_paise": previous_revenue, "revenue_delta_percent": _delta(revenue, previous_revenue),
        "order_delta_percent": _delta(paid_orders, previous_orders),
        "today": {"orders": today_orders, "revenue_paise": today_revenue},
        "yesterday": {"orders": yesterday_orders, "revenue_paise": yesterday_revenue},
        "week": {"orders": week_orders, "revenue_paise": week_revenue},
        "last_week": {"orders": last_week_orders, "revenue_paise": last_week_revenue},
        "month": {"orders": month_orders, "revenue_paise": month_revenue},
        "payment_split": _payment_split(start, end), "today_payment_split": today_payment_split,
        "month_payment_split": month_payment_split, "hourly": hourly, "peak_hour": peak,
        "trend": trend, "best_today": _sales_by_product(local_today_start, local_tomorrow)[:1],
        "top_products": products[:5], "declines": declines[:10], "no_sales_today": no_sales[:50],
        "category_breakdown": sorted(categories.values(), key=lambda item: item["revenue_paise"], reverse=True),
        "combo_standalone": combo_summary, "vehicle_sales": vehicles,
        "location_sales": month_locations, "vehicle_statuses": _vehicle_statuses(datetime.now(timezone.utc)),
        "hygiene": hygiene,
    }
