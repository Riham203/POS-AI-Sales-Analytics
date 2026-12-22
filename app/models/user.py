"""User account with role-based access control."""

from datetime import datetime, timezone

from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash

from app.extensions import db, login_manager


class User(UserMixin, db.Model):
    __tablename__ = "users"

    # Roles.
    ROLE_ADMIN = "ADMIN"
    ROLE_CASHIER = "CASHIER"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False, index=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(16), nullable=False, default=ROLE_CASHIER)
    is_active_user = db.Column(db.Boolean, nullable=False, default=True)
    full_name = db.Column(db.String(120), nullable=True)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    # --- relationships ---
    sessions = db.relationship(
        "BusinessSession",
        back_populates="cashier",
        cascade="all, delete-orphan",
    )
    orders_taken = db.relationship(
        "Order",
        back_populates="cashier",
        foreign_keys="Order.cashier_id",
    )
    audit_logs = db.relationship(
        "AuditLog",
        back_populates="actor",
        cascade="all, delete-orphan",
    )

    @property
    def is_active(self) -> bool:
        """Flask-Login gate: block deactivated accounts."""
        return bool(self.is_active_user)

    @property
    def is_active_login(self) -> bool:
        return self.is_active

    def set_password(self, plaintext: str) -> None:
        self.password_hash = generate_password_hash(plaintext)

    def check_password(self, plaintext: str) -> bool:
        return check_password_hash(self.password_hash, plaintext)

    @property
    def is_admin(self) -> bool:
        return self.role == self.ROLE_ADMIN

    @property
    def is_cashier(self) -> bool:
        return self.role == self.ROLE_CASHIER

    def __repr__(self) -> str:  # pragma: no cover
        return f"<User {self.username} ({self.role})>"


@login_manager.user_loader
def load_user(user_id: str):
    try:
        return db.session.get(User, int(user_id))
    except (TypeError, ValueError):
        return None
