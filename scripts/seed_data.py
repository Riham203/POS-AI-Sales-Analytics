"""Idempotently seed Phoenix Broast's initial users and POS catalog."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app import create_app
from app.extensions import db
from app.models import (
    BusinessLocation,
    CanteenVehicle,
    Category,
    ComboItem,
    Inventory,
    MenuItem,
    User,
)


def _user_from_env(prefix: str, role: str) -> User:
    username = os.getenv(f"{prefix}_USERNAME", prefix.lower()).strip()
    email = os.getenv(f"{prefix}_EMAIL", f"{prefix.lower()}@phoenixbroast.local").strip().lower()
    password = os.getenv(f"{prefix}_DEFAULT_PASSWORD", "")
    if not username or not email or not password:
        raise RuntimeError(f"Set {prefix}_USERNAME, {prefix}_EMAIL, and {prefix}_DEFAULT_PASSWORD.")

    user = db.session.scalar(select(User).where(User.username == username))
    if user is None:
        user = db.session.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(username=username, email=email, role=role, full_name=prefix.title())
        user.set_password(password)
        db.session.add(user)
    else:
        user.role = role
        user.is_active_user = True
    return user


def seed() -> None:
    _user_from_env("ADMIN", User.ROLE_ADMIN)
    _user_from_env("CASHIER", User.ROLE_CASHIER)

    vehicle_number = "KA-09-PB-0001"
    if db.session.scalar(select(CanteenVehicle.id).where(CanteenVehicle.vehicle_number == vehicle_number)) is None:
        db.session.add(CanteenVehicle(vehicle_number=vehicle_number, name="Phoenix Broast Mobile Unit"))

    locations = (
        "Vijayanagar, Mysuru",
        "Kuvempunagar, Mysuru",
        "Jayalakshmipuram, Mysuru",
        "Hebbal, Mysuru",
        "Nazarbad, Mysuru",
        "Saraswathipuram, Mysuru",
    )
    for name in locations:
        if db.session.scalar(select(BusinessLocation.id).where(BusinessLocation.name == name)) is None:
            db.session.add(BusinessLocation(name=name))

    category_names = ("Chicken", "Burgers", "Sides", "Drinks")
    categories = {}
    for sort_order, name in enumerate(category_names):
        category = db.session.scalar(select(Category).where(Category.name == name))
        if category is None:
            category = Category(name=name, sort_order=sort_order)
            db.session.add(category)
        categories[name] = category
    db.session.flush()

    # Prices are paise; Crispy Burger intentionally remains inactive and unpriced.
    menu = (
        ("Classic Fried Chicken", "Chicken", 18900, "Crispy broasted chicken"),
        ("Chicken Popcorn", "Chicken", 14900, "Bite-sized broasted chicken"),
        ("Chicken Strips", "Chicken", 16900, "Tender chicken strips"),
        ("Hot Wings", "Chicken", 17900, "Spicy broasted wings"),
        ("Crispy Burger", "Burgers", None, "Temporarily unavailable"),
        ("Peri Peri Fries", "Sides", 9900, "Seasoned fries"),
        ("Coleslaw", "Sides", 6900, "Creamy slaw"),
        ("Soft Drink", "Drinks", 4900, "Chilled soft drink"),
    )
    items = {}
    for sort_order, (name, category_name, price, description) in enumerate(menu):
        item = db.session.scalar(select(MenuItem).where(MenuItem.name == name))
        if item is None:
            item = MenuItem(name=name)
            db.session.add(item)
        item.category = categories[category_name]
        item.price_paise = price
        item.description = description
        item.sort_order = sort_order
        item.is_active = name != "Crispy Burger"
        item.is_available = name != "Crispy Burger"
        items[name] = item
    db.session.flush()

    for item in items.values():
        if item.inventory is None:
            db.session.add(Inventory(menu_item=item, quantity_on_hand=0, low_stock_threshold=5))

    combos = (
        ("Chicken Snack Box", 29900, ("Chicken Popcorn", "Peri Peri Fries", "Soft Drink")),
        ("Wings Combo", 32900, ("Hot Wings", "Peri Peri Fries", "Soft Drink")),
        ("Strips Combo", 31900, ("Chicken Strips", "Peri Peri Fries", "Soft Drink")),
    )
    for name, price, component_names in combos:
        combo = db.session.scalar(select(ComboItem).where(ComboItem.name == name))
        if combo is None:
            combo = ComboItem(name=name)
            db.session.add(combo)
        combo.price_paise = price
        combo.is_active = True
        combo.is_available = True
        combo.components = [items[item_name] for item_name in component_names]

    db.session.commit()


if __name__ == "__main__":
    app = create_app()
    with app.app_context():
        seed()
        print("Phoenix Broast seed data is present.")
