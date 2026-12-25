import hashlib
import hmac
import json
import unittest
from unittest.mock import patch

from app import create_app
from app.extensions import db
from app.models.order import Order
from app.models.payment import Payment, PaymentEvent
from app.models.user import User
from app.services.payment_service import handle_webhook, verify_razorpay_payment_for_order


class TestConfig:
    SECRET_KEY = "unit-test-secret"
    TESTING = True
    WTF_CSRF_ENABLED = True
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    RAZORPAY_WEBHOOK_SECRET = "razorpay-webhook-test-secret"
    RAZORPAY_KEY_ID = "rzp_test_key"
    RAZORPAY_KEY_SECRET = "api-test-secret"


class RazorpayWebhookTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.client = self.app.test_client()
        self.staff = User(
            username="cashier_test", email="cashier@example.test",
            password_hash="unused", role=User.ROLE_CASHIER,
        )
        db.session.add(self.staff)
        db.session.flush()
        self.order = Order(
            order_number="PB-20261225-74A4", idempotency_key="order-test-key",
            cashier_id=self.staff.id, source=Order.SOURCE_ONLINE,
            status=Order.STATUS_PENDING, payment_method="UPI", total_paise=12500,
        )
        self.payment = Payment(
            order=self.order, amount_paise=12500, method=Payment.METHOD_UPI,
            status=Payment.STATUS_PENDING, razorpay_order_id="order_test_123",
        )
        db.session.add(self.order)
        db.session.flush()
        db.session.add(self.payment)
        db.session.flush()
        db.session.add(PaymentEvent(
            payment=self.payment, event_type="upi_qr_created",
            gateway_event_id="local-upi-qr-test",
            raw_payload=json.dumps({"qr_code_id": "qr_test_123", "active": True}),
            status="PROCESSED",
        ))
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _post_signed(self, payload, signature_override=None):
        raw = json.dumps(payload, separators=(",", ":")).encode()
        signature = hmac.new(
            TestConfig.RAZORPAY_WEBHOOK_SECRET.encode(), raw, hashlib.sha256
        ).hexdigest()
        if signature_override is not None:
            signature = signature_override
        return self.client.post(
            "/webhooks/razorpay", data=raw, content_type="application/json",
            headers={"X-Razorpay-Signature": signature},
        )

    def _qr_credited(self, event_id="evt_qr_credited_1"):
        return {
            "id": event_id,
            "event": "qr_code.credited",
            "payload": {
                "qr_code": {"entity": {"id": "qr_test_123"}},
                "payment": {"entity": {
                    "id": "pay_dynamic_123", "amount": 12500,
                    "currency": "INR", "status": "captured",
                }},
            },
        }

    def test_signature_rejection_and_public_csrf_exempt_route(self):
        raw = b'{"id":"evt_bad","event":"payment.captured"}'
        response = self.client.post(
            "/webhooks/razorpay", data=raw, content_type="application/json",
            headers={"X-Razorpay-Signature": "not-a-signature"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(response.location)
        self.assertEqual(response.get_json()["status"], "rejected")
        self.assertEqual(db.session.query(PaymentEvent).count(), 1)  # only local QR setup row
        self.assertEqual(self.order.status, Order.STATUS_PENDING)

        # Both public webhook paths are CSRF exempt and do not redirect guests.
        alias = self.client.post(
            "/webhook/razorpay", data=raw, content_type="application/json",
            headers={"X-Razorpay-Signature": "bad"},
        )
        self.assertEqual(alias.status_code, 400)
        self.assertIsNone(alias.location)
        self.assertEqual(alias.get_json()["status"], "rejected")

    def test_duplicate_replay_only_settles_once(self):
        response = self._post_signed(self._qr_credited())
        replay = self._post_signed(self._qr_credited())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.get_json()["status"], "duplicate")
        self.assertEqual(self.order.status, Order.STATUS_PAID)
        self.assertEqual(self.payment.status, Payment.STATUS_PAID)
        self.assertEqual(db.session.query(PaymentEvent).filter_by(gateway_event_id="evt_qr_credited_1").count(), 1)

    def test_dynamic_qr_event_matches_pending_payment_and_unlocks_receipt(self):
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.staff.id)
            session["_fresh"] = True
        locked = self.client.get(f"/receipts/{self.order.id}")
        self.assertEqual(locked.status_code, 402)
        self.assertIn(b"Remaining due", locked.data)

        response = self._post_signed(self._qr_credited())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.payment.razorpay_payment_id, "pay_dynamic_123")
        self.assertEqual(self.order.order_number, "PB-20261225-74A4")
        self.assertEqual(self.order.status, Order.STATUS_PAID)
        unlocked = self.client.get(f"/receipts/{self.order.id}")
        self.assertEqual(unlocked.status_code, 200)
        self.assertIn(b"PB-20261225-74A4", unlocked.data)

    def test_payment_captured_and_order_paid_events_are_supported(self):
        captured = {
            "id": "evt_payment_captured_1", "event": "payment.captured",
            "payload": {"payment": {"entity": {
                "id": "pay_capture_1", "order_id": "order_test_123",
                "amount": 12500, "currency": "INR", "status": "captured",
            }}}
        }
        response = self._post_signed(captured)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.order.status, Order.STATUS_PAID)

        db.session.expire_all()
        second_order = Order(
            order_number="PB-ORDER-PAID-2", idempotency_key="order-paid-test-key",
            cashier_id=self.staff.id, source=Order.SOURCE_ONLINE,
            status=Order.STATUS_PENDING, payment_method="UPI", total_paise=9000,
        )
        second_payment = Payment(
            order=second_order, amount_paise=9000, method=Payment.METHOD_UPI,
            status=Payment.STATUS_PENDING, razorpay_order_id="order_test_456",
        )
        db.session.add_all([second_order, second_payment]); db.session.commit()
        paid = {
            "id": "evt_order_paid_1", "event": "order.paid",
            "payload": {"order": {"entity": {
                "id": "order_test_456", "amount": 9000,
                "currency": "INR", "status": "paid",
            }}}
        }
        response = self._post_signed(paid)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(second_order.status, Order.STATUS_PAID)
        self.assertEqual(second_payment.status, Payment.STATUS_PAID)

    def test_staff_sync_verifies_captured_payment_against_dynamic_qr(self):
        remote = {
            "id": "pay_sync_123", "status": "captured", "amount": 12500,
            "currency": "INR", "method": "upi", "qr_code_id": "qr_test_123",
        }
        with patch("app.services.payment_service._fetch_gateway_payment", return_value=remote):
            result = verify_razorpay_payment_for_order(self.order, "pay_sync_123")
        self.assertEqual(result.status, Order.STATUS_PAID)
        self.assertEqual(self.payment.razorpay_payment_id, "pay_sync_123")


if __name__ == "__main__":
    unittest.main()
