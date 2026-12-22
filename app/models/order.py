"""Orders and their line items (with price snapshots for receipts)."""

from datetime import datetime, timezone

from app.extensions import db


class Order(db.Model):
    __tablename__ = "orders"

    STATUS_PENDING = "PENDING"
    STATUS_PAID = "PAID"
    STATUS_CANCELLED = "CANCELLED"
    STATUS_REFUNDED = "REFUNDED"

    SOURCE_ONLINE = "ONLINE"
    SOURCE_OFFLINE = "OFFLINE"

    id = db.Column(db.Integer, primary_key=True)
    order_number = db.Column(
        db.String(32), unique=True, nullable=False, index=True
    )
    session_id = db.Column(
        db.Integer, db.ForeignKey("business_sessions.id"), nullable=True, index=True
    )
    cashier_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=True, index=True
    )
    customer_name = db.Column(db.String(120), nullable=True)
    notes = db.Column(db.String(500), nullable=True)

    status = db.Column(
        db.String(16), nullable=False, default=STATUS_PENDING, index=True
    )
    source = db.Column(
        db.String(16), nullable=False, default=SOURCE_ONLINE
    )
    # Client-generated for offline cash orders; server-generated otherwise.
    idempotency_key = db.Column(
        db.String(128), unique=True, nullable=False, index=True
    )
    total_paise = db.Column(db.BigInteger, nullable=False, default=0)
    payment_method = db.Column(db.String(16), nullable=True)  # CASH/UPI/RAZORPAY/NA
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    # --- relationships ---
    session = db.relationship(
        "BusinessSession", back_populates="orders", foreign_keys=[session_id]
    )
    cashier = db.relationship(
        "User",
        back_populates="orders_taken",
        foreign_keys=[cashier_id],
    )
    items = db.relationship(
        "OrderItem",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderItem.id",
    )
    payments = db.relationship(
        "Payment",
        back_populates="order",
        cascade="all, delete-orphan",
    )
    receipt_jobs = db.relationship(
        "ReceiptPrintJob",
        back_populates="order",
        cascade="all, delete-orphan",
    )

    @property
    def is_paid(self) -> bool:
        return self.status == self.STATUS_PAID

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Order {self.order_number} {self.status} paise={self.total_paise}>"


class OrderItem(db.Model):
    __tablename__ = "order_items"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(
        db.Integer, db.ForeignKey("orders.id"), nullable=False, index=True
    )
    # Exactly one of these is normally set: a single menu item or a combo.
    menu_item_id = db.Column(
        db.Integer, db.ForeignKey("menu_items.id"), nullable=True, index=True
    )
    combo_item_id = db.Column(
        db.Integer, db.ForeignKey("combo_items.id"), nullable=True, index=True
    )
    # Denormalized snapshot so receipts survive later catalog edits.
    name = db.Column(db.String(160), nullable=False)
    price_paise = db.Column(db.BigInteger, nullable=False, default=0)
    quantity = db.Column(db.Integer, nullable=False, default=1)
    notes = db.Column(db.String(255), nullable=True)

    # --- relationships ---
    order = db.relationship("Order", back_populates="items")
    menu_item = db.relationship(
        "MenuItem",
        back_populates="order_items",
        foreign_keys=[menu_item_id],
    )
    combo_item = db.relationship(
        "ComboItem",
        back_populates="order_items",
        foreign_keys=[combo_item_id],
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<OrderItem {self.name} x{self.quantity} paise={self.price_paise}>"
