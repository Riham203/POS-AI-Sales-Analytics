import hashlib
import hmac
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from app import create_app
from app.extensions import db
from app.models.order import Order
from app.models.payment import Payment, PaymentEvent
from app.models.user import User
from app.routes.display import customer_display_url, order_display_token
from app.services.payment_service import _try_create_upi_qr, handle_webhook, verify_razorpay_payment_for_order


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
            raw_payload=json.dumps({"qr_code_id": "qr_test_123", "order_code": self.order.order_number,
                                    "reference_id": self.order.order_number,
                                    "image_url": "https://example.test/qr-one.png", "active": True}),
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
        auto_print = self.client.get(f"/receipts/{self.order.id}?autoprint=1")
        self.assertEqual(auto_print.status_code, 200)
        self.assertIn(b"Print Receipt", auto_print.data)
        self.assertIn(b"phoenix-receipt-auto-print-", auto_print.data)
        self.assertIn(b"window.print()", auto_print.data)

    def test_pos_paid_transition_is_one_shot_and_keeps_manual_receipt_fallback(self):
        pending_template = (Path(__file__).parents[1] / "app/templates/payments/pending.html").read_text()
        self.assertIn("let paidTransitionHandled = false", pending_template)
        self.assertIn("!paidTransitionHandled", pending_template)
        self.assertIn('id="open-paid-receipt"', pending_template)
        self.assertIn('textContent = "Open / Print Receipt"', pending_template)
        self.assertIn('searchParams.set("autoprint", "1")', pending_template)

    def test_scoped_display_hides_qr_after_paid_and_disables_caching(self):
        token = order_display_token(self.order.id)
        url = f"/api/display/qr?token={token}"
        pending = self.client.get(url)
        self.assertEqual(pending.status_code, 200)
        self.assertIn("no-store", pending.headers.get("Cache-Control", ""))
        self.assertEqual(pending.get_json()["order_code"], self.order.order_number)
        self.assertEqual(pending.get_json()["qr_image_url"], "https://example.test/qr-one.png")

        self._post_signed(self._qr_credited())
        paid = self.client.get(url)
        self.assertEqual(paid.status_code, 200)
        self.assertEqual(paid.get_json()["status"], "paid")
        self.assertIsNone(paid.get_json()["qr_image_url"])
        self.assertIsNone(paid.get_json()["qr_string"])
        page = self.client.get(f"/display/qr/{token}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("no-store", page.headers.get("Cache-Control", ""))
        self.assertNotIn(b"window.location.assign(data.receipt_url)", page.data)

    def test_display_is_order_scoped_and_unscoped_request_is_idle(self):
        # QR creation retires older rows globally for legacy shared-display use.
        # A signed link remains scoped to its order and must still render it.
        first_qr_event = db.session.query(PaymentEvent).filter_by(
            payment_id=self.payment.id, event_type="upi_qr_created"
        ).one()
        first_data = json.loads(first_qr_event.raw_payload)
        first_data["active"] = False
        first_qr_event.raw_payload = json.dumps(first_data)
        second_order = Order(
            order_number="PB-20261225-SECOND", idempotency_key="second-order-key",
            cashier_id=self.staff.id, source=Order.SOURCE_ONLINE,
            status=Order.STATUS_PENDING, payment_method="UPI", total_paise=9000,
        )
        second_payment = Payment(
            order=second_order, amount_paise=9000, method=Payment.METHOD_UPI,
            status=Payment.STATUS_PENDING,
        )
        db.session.add_all([second_order, second_payment])
        db.session.flush()
        db.session.add(PaymentEvent(
            payment=second_payment, event_type="upi_qr_created",
            gateway_event_id="local-upi-qr-second",
            raw_payload=json.dumps({
                "qr_code_id": "qr_test_second", "order_code": second_order.order_number,
                "reference_id": second_order.order_number,
                "image_url": "https://example.test/qr-two.png", "active": True,
            }), status="PROCESSED",
        ))
        db.session.commit()
        first_token = order_display_token(self.order.id)
        second_token = order_display_token(second_order.id)
        first = self.client.get(f"/api/display/qr?token={first_token}").get_json()
        second = self.client.get(f"/api/display/qr?token={second_token}").get_json()
        unscoped = self.client.get("/api/display/qr").get_json()
        self.assertEqual(first["order_code"], self.order.order_number)
        self.assertEqual(first["qr_image_url"], "https://example.test/qr-one.png")
        self.assertEqual(second["order_code"], second_order.order_number)
        self.assertEqual(second["qr_image_url"], "https://example.test/qr-two.png")
        self.assertEqual(unscoped["status"], "idle")
        self.assertIsNone(unscoped["qr_image_url"])

        # Query-string URLs are used when the link is opened/shared on a phone.
        phone_page = self.client.get(f"/display/qr?token={first_token}")
        self.assertEqual(phone_page.status_code, 200)
        self.assertIn(f"/api/display/qr?token={first_token}".encode(), phone_page.data)
        self.assertIn("no-store", phone_page.headers.get("Cache-Control", ""))

        with self.app.test_request_context():
            mobile_link = customer_display_url(self.order.id)
        mobile_token = parse_qs(urlparse(mobile_link).query).get("token", [None])[0]
        self.assertTrue(mobile_token)
        linked_state = self.client.get(f"/api/display/qr?token={mobile_token}").get_json()
        self.assertEqual(linked_state["order_code"], self.order.order_number)

    def test_created_dynamic_qr_persists_exact_ids_and_order_reference(self):
        new_order = Order(
            order_number="PB-20261225-QRCREATE", idempotency_key="qr-create-key",
            cashier_id=self.staff.id, source=Order.SOURCE_ONLINE,
            status=Order.STATUS_PENDING, payment_method="UPI", total_paise=2500,
        )
        new_payment = Payment(
            order=new_order, amount_paise=2500, method=Payment.METHOD_UPI,
            status=Payment.STATUS_PENDING,
        )
        db.session.add_all([new_order, new_payment])
        db.session.flush()
        with patch("app.services.payment_service._razorpay_post", return_value={
            "id": "qr_create_exact", "image_url": "https://example.test/created-qr.png",
            "status": "active", "close_by": 1900000000,
        }) as gateway_create:
            _try_create_upi_qr(new_payment)
        created = db.session.query(PaymentEvent).filter_by(
            payment_id=new_payment.id, event_type="upi_qr_created"
        ).one()
        saved = json.loads(created.raw_payload)
        self.assertEqual(saved["qr_code_id"], "qr_create_exact")
        self.assertEqual(saved["order_code"], new_order.order_number)
        self.assertEqual(saved["reference_id"], new_order.order_number)
        self.assertEqual(gateway_create.call_args.args[0], "/v1/payments/qr_codes")
        self.assertEqual(gateway_create.call_args.args[1]["notes"]["order_code"], new_order.order_number)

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
