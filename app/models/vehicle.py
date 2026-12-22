"""Canteen vehicle (mobile unit)."""

from datetime import datetime, timezone

from app.extensions import db


class CanteenVehicle(db.Model):
    __tablename__ = "canteen_vehicles"

    id = db.Column(db.Integer, primary_key=True)
    vehicle_number = db.Column(
        db.String(32), unique=True, nullable=False, index=True
    )
    name = db.Column(db.String(120), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    sessions = db.relationship(
        "BusinessSession",
        back_populates="vehicle",
        foreign_keys="BusinessSession.vehicle_id",
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<CanteenVehicle {self.vehicle_number} {self.name}>"
