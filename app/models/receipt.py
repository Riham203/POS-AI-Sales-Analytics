"""Receipt print jobs, inventory and the audit log."""

from datetime import datetime, timezone

from app.extensions import db


class ReceiptPrintJob(db.Model):
    __tablename__ = "receipt_print_jobs"

    KIND_KITCHEN = "KITCHEN"
    KIND_CUSTOMER = "CUSTOMER"

    STATUS_PENDING = "PENDING"
    STATUS_PRINTED = "PRINTED"
    STATUS_FAILED = "FAILED"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(
        db.Integer, db.ForeignKey("orders.id"), nullable=False, index=True
    )
    kind = db.Column(db.String(16), nullable=False, index=True)
    status = db.Column(
        db.String(16), nullable=False, default=STATUS_PENDING, index=True
    )
    is_reprint = db.Column(db.Boolean, nullable=False, default=False)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    printed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    # --- relationships ---
    order = db.relationship(
        "Order", back_populates="receipt_jobs", foreign_keys=[order_id]
    )

    @property
    def is_kitchen(self) -> bool:
        return self.kind == self.KIND_KITCHEN

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ReceiptPrintJob {self.kind} {self.status} order={self.order_id}>"


class Inventory(db.Model):
    __tablename__ = "inventory"

    id = db.Column(db.Integer, primary_key=True)
    menu_item_id = db.Column(
        db.Integer, db.ForeignKey("menu_items.id"),
        nullable=False, unique=True, index=True,
    )
    quantity_on_hand = db.Column(db.Integer, nullable=False, default=0)
    low_stock_threshold = db.Column(db.Integer, nullable=False, default=0)
    updated_at = db.Column(
        db.DateTime, nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    # --- relationships ---
    menu_item = db.relationship(
        "MenuItem",
        back_populates="inventory",
        foreign_keys=[menu_item_id],
    )

    @property
    def is_low(self) -> bool:
        return self.quantity_on_hand <= self.low_stock_threshold

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Inventory {self.menu_item_id} qty={self.quantity_on_hand}>"


class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=True, index=True
    )
    action = db.Column(db.String(80), nullable=False, index=True)
    entity = db.Column(db.String(80), nullable=True)
    entity_id = db.Column(db.String(32), nullable=True)
    detail = db.Column(db.Text, nullable=True)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    # --- relationships ---
    actor = db.relationship(
        "User", back_populates="audit_logs", foreign_keys=[user_id]
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<AuditLog {self.action} {self.entity} {self.entity_id}>"
