"""Business location (a Mysuru area the canteen visits)."""

from datetime import datetime, timezone

from app.extensions import db


class BusinessLocation(db.Model):
    __tablename__ = "business_locations"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False, index=True)
    # Optional geocode captured at shift start (nullable: a typed location may
    # not have coordinates yet).
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    sessions = db.relationship(
        "BusinessSession",
        back_populates="location",
        foreign_keys="BusinessSession.location_id",
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<BusinessLocation {self.name}>"
