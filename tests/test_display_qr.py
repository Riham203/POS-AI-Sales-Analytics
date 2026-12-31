import json
import unittest
from sqlalchemy import event

from app import create_app
from app.extensions import db
from app.models.order import Order, OrderItem
from app.models.payment import Payment, PaymentEvent
from app.models.session import BusinessSession
from app.models.user import User
from app.routes.display import order_display_token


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
        self.active_session = self._session(self.cashier, "S-ONE")
        self.other_session = self._session(self.other, "S-TWO")
        db.session.flush()
        self.order = self._order(self.cashier, "PB-ONE", self.active_session)
        self._order(self.other, "PB-TWO", self.other_session)
        db.session.commit()
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.cashier.id)
            session["_fresh"] = True

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _session(self, cashier, number, status=BusinessSession.STATUS_OPEN):
        session = BusinessSession(session_number=number, cashier_id=cashier.id, status=status)
        db.session.add(session)
        return session

    def _order(self, cashier, number, session):
        order = Order(order_number=number, idempotency_key=number, cashier_id=cashier.id,
                      session=session,
                      source=Order.SOURCE_ONLINE, status=Order.STATUS_PENDING,
                      payment_method="UPI", total_paise=1200)
        payment = Payment(order=order, amount_paise=1200, method=Payment.METHOD_UPI,
                          status=Payment.STATUS_PENDING, razorpay_order_id="rz_order_" + number)
        db.session.add(order)
        db.session.flush()
        db.session.add(OrderItem(order=order, name="Test meal", price_paise=1200, quantity=1))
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
        response = self.client.get("/api/display/qr?session_id=999999")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["order_code"], "PB-ONE")
        self.assertEqual(response.json["status"], "pending")
        self.assertEqual(response.json["qr_image_url"], "https://example.test/qr.png")

    def test_qr_page_redirects_to_login_when_poll_returns_401(self):
        response = self.client.get("/display/qr")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn(b'response.status === 401', response.data)
        self.assertIn(b'window.location.assign("/login")', response.data)

    def test_global_and_scoped_pages_use_clean_square_qr(self):
        token = order_display_token(self.order.id)
        for path in ("/display/qr", "/display/qr/" + token):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertIn(b"PHOENIX BROAST", response.data)
                self.assertIn(b'class="qr-crop"', response.data)
                self.assertIn(b".qr-crop img { display: block; width: 100%; height: auto; }", response.data)
                self.assertNotIn(b"overflow: hidden", response.data)
                self.assertIn(b"Pending UPI payment", response.data)
                self.assertIn(b"settled = true", response.data)
                self.assertIn(b'cache: "no-store"', response.data)
                self.assertNotIn(b"Powered by Razorpay", response.data)
                self.assertNotIn(b"Pay with Razorpay", response.data)

    def test_idle_response_is_not_cached(self):
        db.session.query(Order).delete()
        db.session.commit()
        response = self.client.get("/api/display/qr")
        self.assertEqual(response.json["status"], "idle")
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_no_open_session_returns_idle_even_with_signed_order_token(self):
        old_token = order_display_token(self.order.id)
        self.active_session.status = BusinessSession.STATUS_CLOSED
        db.session.commit()
        response = self.client.get("/api/display/qr?session_id=" + str(self.active_session.id) + "&token=" + old_token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["status"], "idle")
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_signed_token_cannot_select_order_from_previous_session(self):
        token = order_display_token(self.order.id)
        self.active_session.status = BusinessSession.STATUS_CLOSED
        self._session(self.cashier, "S-THREE")
        db.session.commit()
        response = self.client.get("/api/display/qr?token=" + token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["status"], "idle")

    def test_paid_receipt_loads_order_items_and_payments_in_one_order_query(self):
        db.session.refresh(self.order)
        self.order.status = Order.STATUS_PAID
        self.order.payment_method = Payment.METHOD_UPI
        payment = self.order.payments[0]
        payment.status = Payment.STATUS_PAID
        db.session.commit()
        statements = []

        def collect(_conn, _cursor, statement, _parameters, _context, _executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement.lower())

        event.listen(db.engine, "before_cursor_execute", collect)
        try:
            response = self.client.get(f"/receipts/{self.order.id}")
        finally:
            event.remove(db.engine, "before_cursor_execute", collect)
        order_selects = [sql for sql in statements if "from orders" in sql and "join order_items" in sql]
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Test meal", response.data)
        self.assertEqual(len(order_selects), 1)
        self.assertIn("join order_items", order_selects[0])
        self.assertIn("join payments", order_selects[0])


if __name__ == "__main__":
    unittest.main()
