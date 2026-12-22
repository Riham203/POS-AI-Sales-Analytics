"""Payments and the gateway event audit trail (webhook idempotency)."""

from datetime import datetime, timezone

from app.extensions import db


class Payment(db.Model):
    __tablename__ = "payments"

    METHOD_CASH = "CASH"
    METHOD_UPI = "UPI"
    METHOD_RAZORPAY = "RAZORPAY"

    STATUS_PENDING = "PENDING"
    STATUS_PAID = "PAID"
    STATUS_FAILED = "FAILED"
    STATUS_REFUNDED = "REFUNDED"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(
        db.Integer, db.ForeignKey("orders.id"), nullable=False, index=True
    )
    amount_paise = db.Column(db.BigInteger, nullable=False, default=0)
    method = db.Column(db.String(16), nullable=False)
    status = db.Column(
        db.String(16), nullable=False, default=STATUS_PENDING, index=True
    )
    razorpay_order_id = db.Column(db.String(80), nullable=True, index=True)
    razorpay_payment_id = db.Column(db.String(80), nullable=True, index=True)
    razorpay_signature = db.Column(db.String(255), nullable=True)
    # Gateway-supplied idempotency key; one PaymentEvent per gateway_event_id.
    gateway_event_id = db.Column(
        db.String(128), nullable=True, index=True
    )
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    # --- relationships ---
    order = db.relationship("Order", back_populates="payments")
    events = db.relationship(
        "PaymentEvent",
        back_populates="payment",
        cascade="all, delete-orphan",
        order_by="PaymentEvent.id",
    )

    @property
    def is_paid(self) -> bool:
        return self.status == self.STATUS_PAID

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Payment {self.method} {self.status} paise={self.amount_paise}>"


class PaymentEvent(db.Model):
    __tablename__ = "payment_events"

    id = db.Column(db.Integer, primary_key=True)
    payment_id = db.Column(
        db.Integer, db.ForeignKey("payments.id"), nullable=True, index=True
    )
    event_type = db.Column(db.String(64), nullable=False, index=True)
    # Idempotency key: the same gateway event is processed at most once.
    gateway_event_id = db.Column(
        db.String(128), unique=True, nullable=False, index=True
    )
    raw_payload = db.Column(db.Text, nullable=True)
    status = db.Column(
        db.String(16), nullable=False, default="PROCESSED"
    )  # PROCESSED / DUPLICATE / FAILED / IGNORED
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    # --- relationships ---
    payment = db.relationship(
        "Payment", back_populates="events", foreign_keys=[payment_id]
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<PaymentEvent {self.event_type} {self.gateway_event_id}>"
