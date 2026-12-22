# Phoenix Broast POS & AI Sales Analytics

A full-stack Point-of-Sale (POS), dual-receipt printing, offline-capable cash billing, and AI-assisted sales analytics application built for a mobile canteen in **Mysuru, Karnataka, India**. Built with **Flask**, **PostgreSQL** (Neon via SQLAlchemy + `psycopg` v3), **Razorpay UPI** verification/webhook scaffolding, **PWA offline queuing**, and a read-only **Gemini AI** sales assistant.

---

## Key Architecture & Business Rules

- **Integer Paise Money Standard:** All monetary amounts are stored and calculated in integer paise (`BigInteger` / `int`, e.g., `₹79` = `7900`) to avoid floating-point rounding errors. Currency formatting to `₹` happens only at display boundaries.
- **Role-Based Access Control (RBAC) & Dual Interfaces:** Single Flask application with CSRF protection (`Flask-WTF`) and `Flask-Login`:
  - **`ADMIN` → `/admin`:** Dynamic menu & combo management, price/availability updates, inventory & low-stock thresholds, vehicles/locations/users, shift reconciliation, sales KPIs, and the Gemini AI sales assistant.
  - **`CASHIER` → `/pos`:** Shift start with location + browser geolocation/Google Maps preview, touch-friendly POS cart, cash/UPI checkout, shift close reconciliation, and independent receipt reprints.
- **Historical Snapshots:** `order_items` preserves `item_name_snapshot` and `unit_price_paise` with a nullable `menu_item_id` (`ON DELETE SET NULL`) so menu edits or soft-deletes never alter historical accounting.
- **Payment & Print State Machines:**
  - `payments` + `payment_events` track retries and idempotent Razorpay webhooks keyed by `gateway_event_id`.
  - `receipt_print_jobs` decouples order confirmation from thermal printer retries (`KITCHEN` without prices, `CUSTOMER` with prices, `is_reprint`, `attempt_count`).
- **Offline Cash Queue (PWA):** IndexedDB + Service Worker queue client-generated `idempotency_key` cash orders for sync when connectivity returns. **Hard rule:** Offline UPI orders are never marked `PAID`.
- **Safe AI Analytics:** Natural-language sales questions translate into read-only SQL/`SELECT`/view queries with `statement_timeout`, row limits, and no secret exposure.

---

## Tech Stack

- **Backend:** Python 3.14, Flask (App Factory `create_app`), Flask-SQLAlchemy, Flask-Migrate (Alembic), Flask-Login, Flask-WTF, Werkzeug
- **Database:** Neon PostgreSQL (`aws-ap-southeast-1`) via SQLAlchemy + `psycopg` v3 (`postgresql+psycopg://...` with SSL)
- **Payments:** Razorpay UPI / order verification + webhook scaffolding
- **AI:** Google Gemini API (read-only Text-to-SQL / analytics assistant)
- **Frontend:** Jinja2, vanilla JS/CSS (Luxury Black & Gold UI: `#0A0A0C` obsidian, `#141418` charcoal, `#D4AF37` gold, `#F7F4EB` ivory, `tabular-nums`), `@media print` 80mm thermal layout, PWA Service Worker + IndexedDB

---

## Project Structure

```text
mobile-canteen-pos/
├── .env.example
├── config.py
├── run.py
├── requirements.txt
├── scripts/
│   └── seed_data.py
├── migrations/
├── app/
│   ├── __init__.py
│   ├── extensions.py
│   ├── models/
│   │   ├── __init__.py
│   │   ├── user.py
│   │   ├── vehicle.py
│   │   ├── location.py
│   │   ├── session.py
│   │   ├── menu.py
│   │   ├── order.py
│   │   ├── payment.py
│   │   └── receipt.py
│   ├── routes/
│   │   ├── auth.py
│   │   ├── cashier.py
│   │   ├── admin.py
│   │   ├── payments.py
│   │   ├── receipts.py
│   │   └── ai_analytics.py
│   ├── services/
│   │   ├── session_service.py
│   │   ├── order_service.py
│   │   ├── payment_service.py
│   │   ├── receipt_service.py
│   │   └── gemini_analytics_service.py
│   ├── utils/
│   │   ├── decorators.py
│   │   └── money.py
│   ├── static/
│   │   ├── css/theme.css
│   │   ├── js/pos.js
│   │   ├── js/offline_queue.js
│   │   ├── js/location_map.js
│   │   └── sw.js
│   └── templates/
│       ├── base.html
│       ├── auth/login.html
│       ├── cashier/start_session.html
│       ├── cashier/pos.html
│       ├── cashier/close_session.html
│       ├── receipts/kitchen.html
│       ├── receipts/customer.html
│       └── admin/
│           ├── dashboard.html
│           ├── menu.html
│           ├── sessions_and_fleet.html
│           └── ai_assistant.html