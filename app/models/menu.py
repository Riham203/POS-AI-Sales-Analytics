"""Menu catalog: categories, single items, and combos."""

from datetime import datetime, timezone

from app.extensions import db

# Many-to-many join between combos and the menu items they bundle.
combo_components = db.Table(
    "combo_components",
    db.Column(
        "combo_id",
        db.Integer,
        db.ForeignKey("combo_items.id"),
        primary_key=True,
        nullable=False,
    ),
    db.Column(
        "menu_item_id",
        db.Integer,
        db.ForeignKey("menu_items.id"),
        primary_key=True,
        nullable=False,
    ),
)


class Category(db.Model):
    __tablename__ = "categories"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False, index=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    items = db.relationship(
        "MenuItem",
        back_populates="category",
        foreign_keys="MenuItem.category_id",
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Category {self.name}>"


class MenuItem(db.Model):
    __tablename__ = "menu_items"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False, index=True)
    category_id = db.Column(
        db.Integer, db.ForeignKey("categories.id"), nullable=True, index=True
    )
    # Nullable on purpose: "Crispy Burger" ships inactive/unpriced until an admin
    # prices it. Money is integer paise.
    price_paise = db.Column(db.BigInteger, nullable=True)
    description = db.Column(db.String(255), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    is_available = db.Column(db.Boolean, nullable=False, default=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    # --- relationships ---
    category = db.relationship(
        "Category", back_populates="items", foreign_keys=[category_id]
    )
    order_items = db.relationship(
        "OrderItem",
        back_populates="menu_item",
        foreign_keys="OrderItem.menu_item_id",
        cascade="all, delete-orphan",
    )
    combos = db.relationship(
        "ComboItem",
        secondary=combo_components,
        back_populates="components",
    )
    inventory = db.relationship(
        "Inventory",
        back_populates="menu_item",
        uselist=False,
        cascade="all, delete-orphan",
    )

    @property
    def is_sellable(self) -> bool:
        """A line can be sold only when active, available and priced."""
        return bool(
            self.is_active
            and self.is_available
            and self.price_paise is not None
            and self.price_paise >= 0
        )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<MenuItem {self.name} paise={self.price_paise}>"


class ComboItem(db.Model):
    __tablename__ = "combo_items"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False, index=True)
    price_paise = db.Column(db.BigInteger, nullable=True)
    description = db.Column(db.String(255), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    is_available = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    # --- relationships ---
    order_items = db.relationship(
        "OrderItem",
        back_populates="combo_item",
        foreign_keys="OrderItem.combo_item_id",
        cascade="all, delete-orphan",
    )
    components = db.relationship(
        "MenuItem",
        secondary=combo_components,
        back_populates="combos",
    )

    @property
    def is_sellable(self) -> bool:
        return bool(
            self.is_active
            and self.is_available
            and self.price_paise is not None
            and self.price_paise >= 0
        )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ComboItem {self.name} paise={self.price_paise}>"