import json
import unittest

from app import create_app
from app.extensions import db
from app.models.order import Order
from app.models.payment import Payment, PaymentEvent
from app.models.user import User


class DisplayConfig:
    SECRET_KEY = "display-test-secret"
    TESTING = True
    WTF_CSRF_ENABLED = False
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_TRACK_MODIFICATIONS = False


class DisplayQrTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(DisplayConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.client = self.app.test_client()
        self.cashier = User(username="cashier_one", email="one@example.test", password_hash="x", role=User.ROLE_CASHIER)
        self.other = User(username="cashier_two", email="two@example.test", password_hash="x", role=User.ROLE_CASHIER)
        db.session.add_all((self.cashier, self.other))
        db.session.flush()
        self.order = self._order(self.cashier, "PB-ONE")
        self._order(self.other, "PB-TWO")
        db.session.commit()
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.cashier.id)
            session["_fresh"] = True

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _order(self, cashier, number):
        order = Order(order_number=number, idempotency_key=number, cashier_id=cashier.id,
                      source=Order.SOURCE_ONLINE, status=Order.STATUS_PENDING,
                      payment_method="UPI", total_paise=1200)
        payment = Payment(order=order, amount_paise=1200, method=Payment.METHOD_UPI,
                          status=Payment.STATUS_PENDING, razorpay_order_id="rz_order_" + number)
        db.session.add(order)
        db.session.flush()
        db.session.add(payment)
        db.session.flush()
        db.session.add(PaymentEvent(payment=payment, event_type="upi_qr_created",
                                    gateway_event_id="qr_" + number,
                                    raw_payload=json.dumps({"active": True, "image_url": "https://example.test/qr.png"}),
                                    status="PROCESSED"))
        return order

    def test_requires_login_for_page_and_json_poll(self):
        anonymous = self.app.test_client()
        page = anonymous.get("/display/qr")
        poll = anonymous.get("/api/display/qr", headers={"Accept": "application/json"})
        self.assertEqual(page.status_code, 302)
        self.assertIn("/login", page.location)
        self.assertEqual(poll.status_code, 401)

    def test_global_poll_returns_only_current_cashiers_pending_qr(self):
        response = self.client.get("/api/display/qr")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["order_code"], "PB-ONE")
        self.assertEqual(response.json["status"], "pending")
        self.assertEqual(response.json["qr_image_url"], "https://example.test/qr.png")

    def test_qr_page_redirects_to_login_when_poll_returns_401(self):
        response = self.client.get("/display/qr")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'response.status === 401', response.data)
        self.assertIn(b'window.location.assign("/login")', response.data)

    def test_idle_response_is_not_cached(self):
        db.session.query(Order).delete()
        db.session.commit()
        response = self.client.get("/api/display/qr")
        self.assertEqual(response.json["status"], "idle")
        self.assertEqual(response.headers["Cache-Control"], "no-store")


if __name__ == "__main__":
    unittest.main()
