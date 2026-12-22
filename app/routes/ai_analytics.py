"""Admin analytics UI and deterministic, read-only analytics question router."""

from flask import Blueprint, jsonify, render_template, request

from app.models.user import User
from app.services.analytics import build_analytics
from app.utils.money import format_inr
from app.utils.decorators import role_required

bp = Blueprint("ai_analytics", __name__)


@bp.get("/analytics")
@role_required(User.ROLE_ADMIN)
def analytics():
    return render_template("admin/analytics.html")


@bp.post("/analytics/ask")
@role_required(User.ROLE_ADMIN)
def ask_analytics():
    payload = request.get_json(silent=True) or request.form
    question = " ".join(str(payload.get("question", "")).split())[:500]
    if not question:
        return jsonify(error="Enter a question to ask Phoenix Analytics."), 400
    period = _question_period(question, str(payload.get("period", "today")))
    data = build_analytics(period)
    intent, answer, rows = _answer_question(question, data)
    return jsonify({
        "question": question,
        "intent": intent,
        "period": period,
        "answer": answer,
        "kpis": _response_kpis(data, intent),
        "table": rows,
    })


def _question_period(question: str, selected: str) -> str:
    lower = question.lower()
    if "this month" in lower or "month to date" in lower or "monthly" in lower:
        return "month"
    if "this week" in lower or "last 7" in lower or "week" in lower:
        return "7d"
    if "today" in lower or "yesterday" in lower:
        return "today"
    return selected if selected in {"today", "7d", "month"} else "today"


def _answer_question(question: str, data: dict) -> tuple[str, str, dict]:
    text = question.lower()
    if "last week" in text and ("compare" in text or "vs" in text or "versus" in text):
        delta = _delta_text(data["week"]["revenue_paise"], data["last_week"]["revenue_paise"])
        return "weekly_comparison", (
            f"This week has {data['week']['orders']} paid orders and {format_inr(data['week']['revenue_paise'])} in sales. "
            f"Last week had {data['last_week']['orders']} paid orders and {format_inr(data['last_week']['revenue_paise'])}; sales are {delta}."
        ), {"columns": ["Period", "Paid orders", "Revenue (₹)"], "rows": [
            ["This week", data["week"]["orders"], data["week"]["revenue_paise"]],
            ["Last week", data["last_week"]["orders"], data["last_week"]["revenue_paise"]],
        ]}
    if "yesterday" in text or "compare today" in text or "today vs" in text:
        delta = _delta_text(data["today"]["revenue_paise"], data["yesterday"]["revenue_paise"])
        return "daily_comparison", (
            f"Today has {data['today']['orders']} paid orders and {format_inr(data['today']['revenue_paise'])} in sales. "
            f"Yesterday had {data['yesterday']['orders']} paid orders and {format_inr(data['yesterday']['revenue_paise'])}; sales are {delta}."
        ), {"columns": ["Period", "Paid orders", "Revenue (₹)"], "rows": [
            ["Today", data["today"]["orders"], data["today"]["revenue_paise"]],
            ["Yesterday", data["yesterday"]["orders"], data["yesterday"]["revenue_paise"]],
        ]}
    if "cash" in text or "upi" in text or "payment method" in text or "payment split" in text:
        split = data["today_payment_split"] if data["period"] == "today" else data["month_payment_split"] if data["period"] == "month" else data["payment_split"]
        label = "today" if data["period"] == "today" else "this month" if data["period"] == "month" else "the selected 7-day period"
        return "payment_split", f"Verified payment totals for {label} are grouped below. Counts show paid tender components; amounts sum each component once.", {
            "columns": ["Method", "Payments", "Revenue (₹)", "Share (%)"],
            "rows": [[row["method"], row["payment_count"], row["revenue_paise"], row["share_percent"]] for row in split],
        }
    if "7-day trend" in text or "7 day trend" in text or "daily trend" in text or "last 7 days" in text:
        return "daily_trend", "Paid order totals by local date for the last seven days:", {
            "columns": ["Date", "Paid orders", "Revenue (₹)"],
            "rows": [[row["day"].strftime("%a %d %b"), row["orders"], row["revenue_paise"]] for row in data["trend"]],
        }
    if "peak" in text or "hour" in text or "busiest time" in text:
        peak = data["peak_hour"]
        if not peak or not peak["orders"]:
            return "peak_hours", "There are no paid orders today, so no peak sales hour can be identified yet.", {"columns": ["Hour", "Paid orders", "Revenue (₹)"], "rows": []}
        return "peak_hours", f"The highest-revenue hour today is {peak['hour']:02d}:00–{peak['hour']:02d}:59 with {peak['orders']} paid order(s) and {format_inr(peak['revenue_paise'])} revenue.", {
            "columns": ["Hour", "Paid orders", "Revenue (₹)"],
            "rows": [[f"{row['hour']:02d}:00", row["orders"], row["revenue_paise"]] for row in data["hourly"] if row["orders"]],
        }
    if "top" in text or "best seller" in text or "best-selling" in text or "product" in text:
        products = data["top_products"]
        if "today" in text:
            products = data["best_today"]
        return "top_products", f"Top paid products for the selected period, ranked by quantity sold:", {
            "columns": ["Product", "Type", "Units", "Revenue (₹)"],
            "rows": [[row["name"], row["kind"], row["quantity"], row["revenue_paise"]] for row in products],
        }
    if "active vehicle" in text or "vehicle status" in text or "vehicles are active" in text or "live vehicle" in text:
        return "vehicle_status", "Current cashier-system presence for registered vehicles:", {
            "columns": ["Vehicle", "Status", "Cashier(s)", "Last seen", "Stop", "Map"],
            "rows": [[row["vehicle_number"], row["status"], ", ".join(row["cashiers"]) or "Unassigned",
                      row["last_seen"].strftime("%d %b %H:%M") if row["last_seen"] else "Never",
                      row["location_name"], row["maps_url"] or "No pin"] for row in data["vehicle_statuses"]],
        }
    if "vehicle" in text or "canteen" in text:
        return "vehicle_sales", "Paid sales by vehicle for the selected period, ranked by revenue:", {
            "columns": ["Vehicle", "Paid orders", "Revenue (₹)", "Share (%)"],
            "rows": [[row["name"], row["order_count"], row["revenue_paise"], row["share_percent"]] for row in data["vehicle_sales"]],
        }
    if "location" in text or "stop" in text:
        return "location_sales", "Paid sales by recorded stop for this month:", {
            "columns": ["Location", "Paid orders", "Revenue (₹)"],
            "rows": [[row["name"], row["order_count"], row["revenue_paise"]] for row in data["location_sales"]],
        }
    if "inactive" in text or "unpriced" in text or "needs price" in text or "hygiene" in text:
        h = data["hygiene"]
        rows = ([["Category", category.name, "Inactive"] for category in h["inactive_categories"]]
                + [["Menu item", item.name, "Needs price" if item.price_paise is None or item.price_paise <= 0 else "Inactive"] for item in h["inactive_items"]]
                + [["Combo", combo.name, "Needs price" if combo.price_paise is None or combo.price_paise <= 0 else "Inactive"] for combo in h["inactive_combos"]]
                + [["Menu item", item.name, "Needs price"] for item in h["unpriced_items"] if item.is_active]
                + [["Combo", combo.name, "Needs price"] for combo in h["unpriced_combos"] if combo.is_active])
        return "menu_hygiene", f"Found {len(rows)} inactive or unpriced catalog entries. Review them on the Menu page.", {
            "columns": ["Type", "Name", "Status"], "rows": rows[:50], "menu_url": "/admin/menu",
        }
    if "didn't sell" in text or "did not sell" in text or "zero sales" in text:
        rows = [[row["name"], row["price_paise"]] for row in data["no_sales_today"]]
        return "no_sales_today", f"{len(rows)} currently active menu item(s) had no paid item sales today.", {
            "columns": ["Active item", "Price (₹)"], "rows": rows,
        }
    if "combo" in text and ("standalone" in text or "versus" in text or "vs" in text):
        result = data["combo_standalone"]
        return "combo_vs_standalone", "Paid combo and standalone menu-item performance for the selected period:", {
            "columns": ["Product type", "Units", "Revenue (₹)"], "rows": [
                ["Standalone items", result["menu_item_quantity"], result["menu_item_revenue_paise"]],
                ["Combos", result["combo_quantity"], result["combo_revenue_paise"]],
            ]}
    if "categor" in text:
        return "category_breakdown", "Paid sales by menu category for the selected period:", {
            "columns": ["Category", "Units", "Revenue (₹)"],
            "rows": [[row["name"], row["quantity"], row["revenue_paise"]] for row in data["category_breakdown"]],
        }
    if "declin" in text or "down" in text or "slow" in text:
        return "declines", "Products with lower quantity or revenue than the previous equal-length period:", {
            "columns": ["Product", "Units now", "Units before", "Revenue now (₹)", "Revenue before (₹)"],
            "rows": [[row["name"], row["quantity"], row["previous_quantity"], row["revenue_paise"], row["previous_revenue_paise"]] for row in data["declines"]],
        }
    return "overview", (
        f"For the selected period, verified paid sales total {format_inr(data['revenue_paise'])} across "
        f"{data['paid_orders']} paid orders. Average order value is {format_inr(data['aov_paise'])}."
    ), {"columns": ["Metric", "Value"], "rows": [
        ["Paid revenue (paise)", data["revenue_paise"]], ["Paid orders", data["paid_orders"]],
        ["Average order value (paise)", data["aov_paise"]],
    ]}


def _delta_text(current: int, previous: int) -> str:
    if previous == 0:
        return "up from zero" if current else "unchanged at zero"
    percent = round((current - previous) * 100 / previous, 1)
    return f"up {percent}%" if percent > 0 else f"down {abs(percent)}%" if percent < 0 else "unchanged"


def _response_kpis(data: dict, intent: str) -> list[dict]:
    if intent == "weekly_comparison":
        delta = _delta_text(data["week"]["revenue_paise"], data["last_week"]["revenue_paise"])
        return [
            {"label": "This week revenue", "value_paise": data["week"]["revenue_paise"], "value": data["week"]["orders"]},
            {"label": "Last week revenue", "value_paise": data["last_week"]["revenue_paise"], "value": data["last_week"]["orders"]},
            {"label": "Revenue change", "value": delta},
        ]
    if intent == "daily_comparison":
        return [
            {"label": "Today revenue", "value_paise": data["today"]["revenue_paise"], "value": data["today"]["orders"]},
            {"label": "Yesterday revenue", "value_paise": data["yesterday"]["revenue_paise"], "value": data["yesterday"]["orders"]},
            {"label": "Revenue change", "value": _delta_text(data["today"]["revenue_paise"], data["yesterday"]["revenue_paise"])},
        ]
    values = [
        {"label": "Paid revenue", "value_paise": data["revenue_paise"]},
        {"label": "Paid orders", "value": data["paid_orders"]},
        {"label": "Average order value", "value_paise": data["aov_paise"]},
        {"label": "Revenue change", "value_percent": data["revenue_delta_percent"]},
    ]
    if intent == "payment_split":
        split = data["today_payment_split"] if data["period"] == "today" else data["month_payment_split"] if data["period"] == "month" else data["payment_split"]
        return [{"label": row["method"], "value_paise": row["revenue_paise"], "value": row["payment_count"], "share_percent": row["share_percent"]} for row in split]
    return values
