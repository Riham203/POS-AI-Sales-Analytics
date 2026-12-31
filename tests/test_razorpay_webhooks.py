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
from app.services.payment_service import (
    PaymentError, _GatewayCallError, _mark_paid, _razorpay_post, _try_create_upi_qr,
    handle_webhook, open_payment, verify_razorpay_payment_for_order,
)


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
            raw_payload=json.dumps({
                "qr_code_id": "qr_test_123", "phoenix_order_id": self.order.id,
                "order_code": self.order.order_number, "reference_id": self.order.order_number,
                "notes": {"order_code": self.order.order_number}, "active": True,
            }),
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

    def _dynamic_payment_captured(self, event_id="evt_dynamic_capture_1"):
        return {
            "id": event_id,
            "event": "payment.captured",
            "payload": {"payment": {"entity": {
                "id": "pay_dynamic_capture_123", "qr_code_id": "qr_test_123",
                "amount": 12500, "currency": "INR", "status": "captured", "method": "upi",
            }}},
        }

    def _dynamic_order_paid(self, event_id="evt_dynamic_order_paid_1"):
        return {
            "id": event_id,
            "event": "order.paid",
            "payload": {
                "order": {"entity": {
                    "id": "order_dynamic_qr_event", "amount": 12500, "currency": "INR",
                    "status": "paid", "notes": {"order_code": self.order.order_number},
                }},
                "payment": {"entity": {
                    "id": "pay_dynamic_order_paid_123", "amount": 12500,
                    "currency": "INR", "status": "captured", "method": "upi",
                    "qr_code_id": "qr_test_123",
                }},
                "qr_code": {"entity": {
                    "id": "qr_test_123", "notes": {"order_code": self.order.order_number},
                }},
            },
        }

    def _make_split_order(self, suffix):
        order = Order(
            order_number=f"PB-SPLIT-{suffix}", idempotency_key=f"split-order-{suffix}",
            cashier_id=self.staff.id, source=Order.SOURCE_ONLINE,
            status=Order.STATUS_PENDING, payment_method="SPLIT", total_paise=10000,
        )
        cash = Payment(order=order, amount_paise=6000, method=Payment.METHOD_CASH, status=Payment.STATUS_PAID)
        upi = Payment(order=order, amount_paise=4000, method=Payment.METHOD_UPI, status=Payment.STATUS_PENDING)
        db.session.add_all([order, cash, upi])
        db.session.flush()
        db.session.add(PaymentEvent(
            payment=upi, event_type="upi_qr_created", gateway_event_id=f"local-split-qr-{suffix}",
            raw_payload=json.dumps({
                "qr_code_id": f"qr_split_{suffix}", "phoenix_order_id": order.id,
                "order_code": order.order_number, "reference_id": order.order_number,
                "notes": {"order_code": order.order_number},
            }), status="PROCESSED",
        ))
        db.session.commit()
        return order, cash, upi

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

    def test_oversized_gateway_event_id_is_rejected_without_truncated_storage(self):
        response = self._post_signed(self._qr_credited("e" * 129))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(db.session.query(PaymentEvent).filter_by(gateway_event_id="e" * 128).count(), 0)
        self.assertEqual(self.order.status, Order.STATUS_PENDING)

    def test_opening_upi_payment_does_not_call_razorpay_before_order_commit(self):
        order = Order(
            order_number="PB-FAST-UPI", idempotency_key="fast-upi-test-key",
            cashier_id=self.staff.id, source=Order.SOURCE_ONLINE,
            status=Order.STATUS_PENDING, payment_method="UPI", total_paise=8000,
        )
        db.session.add(order)
        db.session.flush()
        with patch("app.services.payment_service.urllib.request.urlopen", side_effect=AssertionError("gateway called")):
            payment = open_payment(order, Payment.METHOD_UPI)
        db.session.commit()
        self.assertEqual(order.status, Order.STATUS_PENDING)
        self.assertEqual(payment.status, Payment.STATUS_PENDING)
        self.assertIsNone(payment.razorpay_order_id)

    def test_razorpay_request_uses_eight_second_timeout_and_reports_fast_error(self):
        with patch("app.services.payment_service.urllib.request.urlopen", side_effect=TimeoutError("slow")) as call:
            with self.assertRaises(_GatewayCallError):
                _razorpay_post("/v1/payments/qr_codes", {"payment_amount": 8000})
        self.assertEqual(call.call_args.kwargs["timeout"], 8)

    def test_qr_setup_returns_json_error_after_order_is_already_pending(self):
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.staff.id)
            session["_fresh"] = True
        csrf_enabled = self.app.config["WTF_CSRF_ENABLED"]
        self.app.config["WTF_CSRF_ENABLED"] = False
        try:
            with patch("app.routes.payments.initialize_upi_payment", side_effect=PaymentError("gateway timeout")):
                response = self.client.post(f"/payments/{self.order.id}/initialize-qr")
        finally:
            self.app.config["WTF_CSRF_ENABLED"] = csrf_enabled
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["error"], "gateway_unavailable")
        self.assertEqual(self.order.status, Order.STATUS_PENDING)

    def test_mark_paid_is_idempotent_after_first_transition(self):
        with patch("app.services.payment_service.ensure_jobs") as ensure_jobs:
            _mark_paid(self.order, self.payment)
            _mark_paid(self.order, self.payment)
        self.assertEqual(self.order.status, Order.STATUS_PAID)
        self.assertEqual(self.payment.status, Payment.STATUS_PAID)
        ensure_jobs.assert_called_once_with(self.order)

    def test_duplicate_replay_only_settles_once(self):
        response = self._post_signed(self._qr_credited())
        replay = self._post_signed(self._qr_credited())
        secondary_replay = self._post_signed(self._qr_credited("evt_qr_credited_secondary"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.get_json()["status"], "duplicate")
        self.assertEqual(secondary_replay.status_code, 200)
        self.assertEqual(secondary_replay.get_json()["status"], "ok")
        db.session.expire_all()
        self.assertEqual(self.order.status, Order.STATUS_PAID)
        self.assertEqual(self.payment.status, Payment.STATUS_PAID)
        self.assertEqual(db.session.query(PaymentEvent).filter_by(gateway_event_id="evt_qr_credited_1").count(), 1)
        self.assertEqual(db.session.query(PaymentEvent).filter_by(gateway_event_id="evt_qr_credited_secondary").one().status, "PROCESSED")

    def test_dynamic_qr_payment_captured_correlates_by_qr_id_and_replays_idempotently(self):
        payload = self._dynamic_payment_captured()
        response = self._post_signed(payload)
        replay = self._post_signed(payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "ok")
        self.assertEqual(replay.get_json()["status"], "duplicate")
        db.session.expire_all()
        self.assertEqual(self.payment.razorpay_payment_id, "pay_dynamic_capture_123")
        self.assertEqual(self.payment.status, Payment.STATUS_PAID)
        self.assertEqual(self.order.status, Order.STATUS_PAID)
        stored_event = db.session.query(PaymentEvent).filter_by(gateway_event_id="evt_dynamic_capture_1").one()
        self.assertEqual(stored_event.payment_id, self.payment.id)
        self.assertEqual(stored_event.status, "PROCESSED")
        secondary = self._post_signed(self._dynamic_payment_captured("evt_dynamic_capture_secondary"))
        self.assertEqual(secondary.get_json()["status"], "ok")
        self.assertEqual(self.payment.status, Payment.STATUS_PAID)
        self.assertEqual(db.session.query(PaymentEvent).filter_by(gateway_event_id="evt_dynamic_capture_secondary").one().status, "PROCESSED")

    def test_dynamic_qr_order_paid_correlates_by_order_notes_and_qr_id(self):
        payload = self._dynamic_order_paid()
        response = self._post_signed(payload)
        replay = self._post_signed(payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "ok")
        self.assertEqual(replay.get_json()["status"], "duplicate")
        db.session.expire_all()
        self.assertEqual(self.payment.razorpay_payment_id, "pay_dynamic_order_paid_123")
        self.assertEqual(self.payment.status, Payment.STATUS_PAID)
        self.assertEqual(self.order.status, Order.STATUS_PAID)
        event = db.session.query(PaymentEvent).filter_by(gateway_event_id="evt_dynamic_order_paid_1").one()
        self.assertEqual(event.payment_id, self.payment.id)
        self.assertEqual(event.status, "PROCESSED")

    def test_split_payment_captured_settles_remaining_upi_and_closes_order(self):
        order, cash, upi = self._make_split_order("CAPTURE")
        payload = {
            "id": "evt_split_capture", "event": "payment.captured",
            "payload": {"payment": {"entity": {
                "id": "pay_split_capture", "qr_code_id": "qr_split_CAPTURE",
                "amount": 4000, "currency": "INR", "status": "captured", "method": "upi",
            }}},
        }
        response = self._post_signed(payload)
        db.session.expire_all()
        self.assertEqual(response.get_json()["status"], "ok")
        self.assertEqual(order.status, Order.STATUS_PAID)
        self.assertEqual(upi.status, Payment.STATUS_PAID)
        self.assertEqual(cash.status, Payment.STATUS_PAID)
        paid_paise = sum(int(p.amount_paise) for p in order.payments if p.status == Payment.STATUS_PAID)
        self.assertEqual(order.total_paise - paid_paise, 0)

    def test_split_qr_credited_settles_remaining_upi_and_closes_order(self):
        order, cash, upi = self._make_split_order("CREDIT")
        payload = {
            "id": "evt_split_qr_credited", "event": "qr_code.credited",
            "payload": {
                "qr_code": {"entity": {"id": "qr_split_CREDIT"}},
                "payment": {"entity": {
                    "id": "pay_split_credited", "amount": 4000,
                    "currency": "INR", "status": "captured", "method": "upi",
                }},
            },
        }
        response = self._post_signed(payload)
        db.session.expire_all()
        self.assertEqual(response.get_json()["status"], "ok")
        self.assertEqual(order.status, Order.STATUS_PAID)
        self.assertEqual(upi.status, Payment.STATUS_PAID)
        self.assertEqual(cash.status, Payment.STATUS_PAID)
        paid_paise = sum(int(p.amount_paise) for p in order.payments if p.status == Payment.STATUS_PAID)
        self.assertEqual(order.total_paise - paid_paise, 0)

    def test_webhook_logs_safe_correlation_and_final_status(self):
        with self.assertLogs("phoenix_broast.payments", level="INFO") as captured:
            response = self._post_signed(self._dynamic_payment_captured("evt_log_fields"))
        self.assertEqual(response.status_code, 200)
        output = "\n".join(captured.output)
        for field in (
            "event_type=payment.captured", "signature_valid=true", "extracted_ids=",
            "matched_order_number=PB-20261225-74A4", "final_status=PAID",
        ):
            self.assertIn(field, output)
        self.assertNotIn(TestConfig.RAZORPAY_WEBHOOK_SECRET, output)

    def test_unmatched_dynamic_qr_identifiers_are_recorded_without_settling(self):
        payload = {
            "id": "evt_unknown_qr_payment", "event": "payment.captured",
            "payload": {"payment": {"entity": {
                "id": "pay_unknown_999", "qr_code_id": "qr_unknown_999",
                "order_id": "order_unknown_999", "amount": 12500,
                "currency": "INR", "status": "captured", "method": "upi",
                "reference_id": "ref_unknown_999",
                "notes": {"order_code": "PB-UNKNOWN-999", "reference_id": "ref_note_999"},
            }}},
        }
        with self.assertLogs("phoenix_broast.payments", level="INFO") as captured:
            response = self._post_signed(payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "ignored")
        self.assertEqual(self.order.status, Order.STATUS_PENDING)
        self.assertEqual(self.payment.status, Payment.STATUS_PENDING)
        event = db.session.query(PaymentEvent).filter_by(gateway_event_id="evt_unknown_qr_payment").one()
        self.assertIsNone(event.payment_id)
        self.assertEqual(event.status, "IGNORED")
        output = "\n".join(captured.output)
        self.assertIn('"payment_id":"pay_unknown_999"', output)
        self.assertIn('"order_id":"order_unknown_999"', output)
        self.assertIn('"qr_id":"qr_unknown_999"', output)
        self.assertIn('"reference_id":"ref_unknown_999"', output)
        self.assertIn('"order_code":"PB-UNKNOWN-999"', output)

    def test_dynamic_qr_creation_persists_all_correlation_metadata(self):
        order = Order(
            order_number="PB-QR-CREATE-22", idempotency_key="qr-create-order-key",
            cashier_id=self.staff.id, source=Order.SOURCE_ONLINE,
            status=Order.STATUS_PENDING, payment_method="UPI", total_paise=3000,
        )
        payment = Payment(order=order, amount_paise=3000, method=Payment.METHOD_UPI, status=Payment.STATUS_PENDING)
        db.session.add_all([order, payment])
        db.session.flush()
        with patch("app.services.payment_service._razorpay_post", return_value={
            "id": "qr_created_22", "image_url": "https://example.test/qr.png", "status": "active",
        }) as create_qr:
            _try_create_upi_qr(payment)
        event = db.session.query(PaymentEvent).filter_by(payment_id=payment.id, event_type="upi_qr_created").one()
        metadata = json.loads(event.raw_payload)
        sent_payload = create_qr.call_args.args[1]
        self.assertEqual(metadata["qr_code_id"], "qr_created_22")
        self.assertEqual(metadata["phoenix_order_id"], order.id)
        self.assertEqual(metadata["order_code"], order.order_number)
        self.assertEqual(metadata["reference_id"], order.order_number)
        self.assertEqual(metadata["notes"], {"order_code": order.order_number})
        self.assertEqual(sent_payload["notes"], metadata["notes"])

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
