"""Model registry.

Importing this package registers every model on the shared ``db`` metadata, so
``db.configure_mappers()`` resolves all relationships without missing-class
errors. Keep this list in sync with the model modules.
"""

from app.models.user import User
from app.models.vehicle import CanteenVehicle
from app.models.location import BusinessLocation
from app.models.session import BusinessSession
from app.models.menu import Category, MenuItem, ComboItem
from app.models.order import Order, OrderItem
from app.models.payment import Payment, PaymentEvent
from app.models.receipt import ReceiptPrintJob, Inventory, AuditLog

__all__ = [
    "User",
    "CanteenVehicle",
    "BusinessLocation",
    "BusinessSession",
    "Category",
    "MenuItem",
    "ComboItem",
    "Order",
    "OrderItem",
    "Payment",
    "PaymentEvent",
    "ReceiptPrintJob",
    "Inventory",
    "AuditLog",
]
