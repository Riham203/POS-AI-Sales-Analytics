"""Business session (a cashier shift at a location with a vehicle)."""

from datetime import datetime, timezone

from app.extensions import db


class BusinessSession(db.Model):
    __tablename__ = "business_sessions"

    STATUS_OPEN = "OPEN"
    STATUS_CLOSED = "CLOSED"

    id = db.Column(db.Integer, primary_key=True)
    session_number = db.Column(
        db.String(32), unique=True, nullable=False, index=True
    )
    cashier_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=False, index=True
    )
    vehicle_id = db.Column(
        db.Integer, db.ForeignKey("canteen_vehicles.id"), nullable=True, index=True
    )
    location_id = db.Column(
        db.Integer, db.ForeignKey("business_locations.id"), nullable=True, index=True
    )
    # Snapshot of the chosen location (typed + optional geocode) so a session
    # stays meaningful even if the location row later changes.
    location_name = db.Column(db.String(160), nullable=True)
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)

    opening_cash_paise = db.Column(db.BigInteger, nullable=False, default=0)
    # Cash actually counted at close time (null while OPEN).
    counted_cash_paise = db.Column(db.BigInteger, nullable=True)
    # Variance = counted - expected (expected = opening + cash orders - refunds).
    cash_variance_paise = db.Column(db.BigInteger, nullable=True)

    status = db.Column(
        db.String(16), nullable=False, default=STATUS_OPEN, index=True
    )
    opened_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    closed_at = db.Column(db.DateTime, nullable=True)

    # --- relationships ---
    cashier = db.relationship(
        "User", back_populates="sessions", foreign_keys=[cashier_id]
    )
    vehicle = db.relationship(
        "CanteenVehicle",
        back_populates="sessions",
        foreign_keys=[vehicle_id],
    )
    location = db.relationship(
        "BusinessLocation",
        back_populates="sessions",
        foreign_keys=[location_id],
    )
    orders = db.relationship(
        "Order",
        back_populates="session",
        foreign_keys="Order.session_id",
        cascade="all, delete-orphan",
    )

    @property
    def is_open(self) -> bool:
        return self.status == self.STATUS_OPEN

    def __repr__(self) -> str:  # pragma: no cover
        return f"<BusinessSession {self.session_number} {self.status}>"
