import base64
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from odoo import Command
from odoo.exceptions import UserError, ValidationError
from odoo.tests import HttpCase, TransactionCase, tagged
from odoo.tools import config
from .. import client, webhook
from ..config import Config
from ..settings import settings

TOKEN = (200, None, {"access_token": "synthetic", "expires_in": 300})


def response(decision):
    return (
        200,
        None,
        {
            "order": {
                "orderId": "sandbox-1",
                "riskInquiry": {"decision": decision},
                "transactions": [{"transactionId": "transaction-1"}],
            }
        },
    )


@tagged("-at_install", "post_install")
class TestKount(TransactionCase):
    def setUp(self):
        super().setUp()
        self.registry_enter_test_mode()
        self.startPatcher(patch.dict(client._cache, {}, clear=True))
        self.startPatcher(patch("odoo.addons.payment_kount.settings.overrides", return_value={}))
        self.transport = self.startPatcher(
            patch.object(client, "send", side_effect=[TOKEN, response("APPROVE")])
        )
        self.provider = self.env.ref("payment.payment_provider_demo")
        self.provider.write(
            dict(
                state="test",
                capture_manually=True,
                kount_enabled=True,
                kount_api_key="synthetic",
                kount_client_id="987654",
            )
        )
        self.cfg = settings(self.env)
        self.buyer = self.env["res.partner"].create(
            dict(
                name="Casey Birch",
                street="11 Sample Rd",
                city="Boise",
                country_id=self.env.ref("base.us").id,
                zip="83702",
                email="buyer@example.test",
            )
        )
        product = self.env["product.product"].create(
            dict(name="Synthetic Pad", is_storable=True, list_price=10)
        )
        self.order = self.env["sale.order"].create(
            dict(
                partner_id=self.buyer.id,
                order_line=[
                    Command.create(dict(product_id=product.id, product_uom_qty=2, price_unit=10))
                ],
            )
        )
        self.tx = self.env["payment.transaction"].create(
            dict(
                provider_id=self.provider.id,
                payment_method_id=self.env.ref("payment_demo.payment_method_demo").id,
                operation="online_direct",
                amount=self.order.amount_total,
                currency_id=self.order.currency_id.id,
                partner_id=self.buyer.id,
                sale_order_ids=[Command.set(self.order.ids)],
            )
        )

    def pay(self, result="APPROVE", state="done"):
        self.transport.side_effect = [TOKEN, response(result)]
        self.tx._process(
            "demo",
            {
                "simulated_state": state,
                "reference": self.tx.reference,
                "payment_details": "never-forward",
            },
        )
        return self.tx

    def review(self, result):
        return webhook.process(
            self.env,
            self.cfg,
            dict(
                eventType="OrderUpdate",
                clientId=self.cfg.client_id,
                merchantOrderId=self.tx.kount_merchant,
                orderId="sandbox-1",
                fields=[dict(name="order.decision", oldValue="REVIEW", newValue=result)],
            ),
            "digest",
        )

    def test_manual_capture_and_partial_void(self):
        tx = self.pay()
        self.assertEqual(tx.state, "authorized")
        self.assertIn("riskInquiry=true", self.transport.call_args.args[1])
        body = self.transport.call_args.args[3]
        self.assertNotIn("never-forward", json.dumps(body))
        self.assertNotIn("deviceSessionId", body)
        self.assertEqual(body["items"][0]["quantity"], 2)
        self.assertEqual(body["transactions"][0]["payment"], {"type": "NONE"})
        tx._post_process()
        self.assertEqual(self.order.state, "sale")
        self.assertTrue(self.order.picking_ids)
        with self.assertRaises(UserError):
            self.order.picking_ids.move_ids._action_done()
        tx._capture(5)
        tx.action_void()
        self.assertEqual(tx.kount_reports.mapped("status"), ["AUTHORIZED", "CAPTURED", "CAPTURED"])
        self.assertEqual(
            tx.kount_reports[-1].snapshot["reversals"],
            [{"voidedAmount": str(round(100 * (tx.amount - 5)))}],
        )
        with self.assertRaises(ValidationError):
            tx.action_refund(6)

    def test_decline_no_provider(self):
        tx = self.pay("DECLINE")
        self.assertFalse(tx.provider_reference)
        self.assertEqual(tx.state, "error")
        self.assertFalse(tx.kount_reports)
        self.assertFalse(self.order.picking_ids)
        with self.assertRaises(UserError):
            self.order.action_confirm()
        self.pay()
        self.assertEqual(self.transport.call_count, 2)

    def test_review_release(self):
        tx = self.pay("REVIEW")
        tx._post_process()
        self.assertEqual(tx.state, "done")
        self.assertTrue(tx.kount_hold)
        with self.assertRaises(UserError):
            self.order.action_confirm()
        self.assertFalse(self.order.picking_ids)
        self.assertEqual(self.review("APPROVE"), 200)
        self.assertFalse(tx.kount_hold)
        self.assertTrue(self.order.picking_ids)
        self.assertEqual(self.review("APPROVE"), 200)
        self.assertEqual(self.review("DECLINE"), 409)
        self.assertTrue(tx.kount_conflict)
        self.assertEqual(len(tx.child_transaction_ids), 1)

    def test_review_refund(self):
        tx = self.pay("REVIEW")
        tx.action_refund(3)
        self.assertEqual(self.review("DECLINE"), 200)
        self.assertEqual(self.review("DECLINE"), 200)
        self.assertTrue(tx.kount_hold)
        self.assertFalse(self.order.picking_ids)
        self.assertEqual(tx._kount_balances(), (tx.amount, tx.amount, False))
        self.assertEqual(
            tx.kount_reports.mapped("status"), ["AUTHORIZED", "CAPTURED", "REFUNDED", "REFUNDED"]
        )

    def test_capture_failure(self):
        with patch.object(
            type(self.tx), "_send_capture_request", side_effect=ValidationError("synthetic")
        ):
            tx = self.pay("REVIEW")
        self.assertEqual(tx.kount_recovery, "capture_failed")
        self.review("APPROVE")
        self.assertTrue(tx.kount_hold)
        tx.action_kount_recover()
        self.assertFalse(tx.kount_hold)
        self.assertTrue(self.order.picking_ids)

    def test_refund_failure(self):
        tx = self.pay("REVIEW")
        with patch.object(
            type(tx), "_send_refund_request", side_effect=ValidationError("synthetic")
        ):
            self.review("DECLINE")
        self.assertEqual(tx.kount_recovery, "refund_failed")
        self.assertEqual(tx.kount_reports[-1].status, "REFUND_FAILED")
        self.review("DECLINE")
        self.assertEqual(tx._kount_balances()[1], 0)
        tx.action_kount_recover()
        self.assertEqual(tx._kount_balances()[1], tx.amount)
        self.assertTrue(tx.kount_hold)

    def test_pending_then_authorize(self):
        tx = self.pay("REVIEW", "pending")
        tx.action_demo_set_done()
        self.assertEqual(tx.state, "done")
        self.assertTrue(tx.kount_hold)
        self.assertEqual(tx.kount_reports.mapped("status"), ["PENDING", "AUTHORIZED", "CAPTURED"])
        self.assertEqual(self.transport.call_count, 2)

    def test_error(self):
        tx = self.pay(state="error")
        self.assertEqual(tx.kount_reports.snapshot["authorizationStatus"], {"authResult": "ERROR"})

    def test_canceled(self):
        tx = self.pay(state="cancel")
        self.assertEqual(tx.kount_reports.status, "CANCELED")
        self.assertNotIn("reversals", tx.kount_reports.snapshot)

    def test_fallback_decline(self):
        self.provider.write({"kount_fallback_decision": "DECLINE"})
        tx = self.pay("DECLINED")
        self.assertEqual(
            (tx.kount_source, tx.kount_reason, tx.state), ("fallback", "unknown_decision", "error")
        )

    def test_fallback_approve(self):
        self.transport.side_effect = [TOKEN, (400, None, {})]
        self.tx.action_demo_set_done()
        self.assertEqual((self.tx.kount_source, self.tx.state), ("fallback", "authorized"))
        self.tx.kount_reports._deliver(self.cfg)
        self.assertEqual(self.tx.kount_reports.state, "rejected")
        self.assertEqual(self.transport.call_count, 2)

    def test_config(self):
        self.assertFalse(self.provider.kount_api_key)
        self.assertTrue(self.provider.kount_enabled)
        self.provider.write({"kount_max_retries": 0})
        self.assertEqual(settings(self.env).max_retries, 0)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.provider.write({"kount_max_retries": 4})
        self.assertEqual(settings(self.env).ddc, "TEST")
        self.assertEqual(Config.parse({"environment": "PRODUCTION"}).ddc, "PROD")
        self.assertRaises(ValueError, Config.parse, {"environment": "UAT"})

    def test_report_reconcile(self):
        tx = self.pay()
        report = tx.kount_reports
        self.transport.side_effect = [(200, None, {})]
        report._deliver(self.cfg)
        self.assertEqual(report.state, "unknown")
        self.transport.side_effect = [
            (200, None, {"order": dict(orderId=tx.kount_order, **report._payload())})
        ]
        report._deliver(self.cfg)
        self.assertEqual(report.state, "confirmed")
        self.assertEqual(self.transport.call_args.args[0], "GET")

    def test_retry_and_token_refresh(self):
        self.transport.side_effect = [
            TOKEN,
            (401, None, {}),
            TOKEN,
            response("APPROVE"),
            response("REVIEW"),
        ]
        for result in ["APPROVE", "REVIEW"]:
            self.assertEqual(
                client.Client(self.cfg).evaluate({"merchantOrderId": "test"}).decision, result
            )
        self.assertEqual(self.transport.call_count, 5)

    def test_budget(self):
        for retries in (0, 3):
            self.transport.reset_mock()
            self.transport.side_effect = [(503, None, {})] * 4
            with patch.object(client.time, "sleep") as sleep, self.assertRaises(client.Failure):
                client.Client(Config.parse({"max_retries": retries})).evaluate({})
            self.assertEqual(self.transport.call_count, retries + 1)
            if retries:
                self.assertGreaterEqual(sleep.call_args.args[0], 1)
        self.transport.side_effect = [(429, "100", {})]
        with self.assertRaisesRegex(client.Failure, "retry_deferred"):
            client.Client(self.cfg).evaluate({})
        c = client.Client(self.cfg)
        c.deadline = 0
        self.assertRaisesRegex(client.Failure, "deadline", c.evaluate, {})

    def test_signature(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = (
            key.public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode()
        )
        raw = b'{ "eventType": "OrderUpdate" }'
        now = datetime.now(timezone.utc)
        for age, reason in [(2700, ""), (2700.001, "expired"), (-60, ""), (-60.001, "future")]:
            stamp = (now - timedelta(seconds=age)).isoformat()
            sig = base64.b64encode(
                key.sign(
                    stamp.encode() + raw,
                    padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
                    hashes.SHA256(),
                )
            ).decode()
            self.assertEqual(webhook.verify(pem, stamp, sig, raw, now), reason)
            if not reason:
                self.assertEqual(
                    webhook.verify(pem, stamp, sig, raw + b" ", now), "invalid_signature"
                )

    def test_manual_release_only_after_capture(self):
        tx = self.pay()
        tx._post_process()
        tx._capture()
        self.order._kount_check_release(delivery=True)
        tx.action_refund()
        with self.assertRaises(UserError):
            self.order._kount_check_release(delivery=True)

    def test_early_event_retry(self):
        self.assertEqual(
            webhook.process(
                self.env,
                self.cfg,
                dict(
                    eventType="Order.StatusChange",
                    fieldName="status",
                    newValue="APPROVE",
                    merchantOrderId="early",
                    kountOrderId="sandbox-1",
                ),
                "digest",
            ),
            503,
        )
        self.pay("REVIEW")
        self.assertEqual(self.review("APPROVE"), 200)

    def test_replay_after_interrupted_evaluation(self):
        self.env["kount.attempt"].create(
            dict(
                payment=self.tx.id,
                merchant="interrupted",
                client=self.cfg.client_id,
                environment=self.cfg.environment,
                fallback="DECLINE",
            )
        )
        tx = self.pay()
        self.assertEqual(tx.state, "error")
        self.assertEqual(tx.kount_reason, "interrupted_evaluation")
        self.assertTrue(tx.kount_duplicate_risk)
        self.transport.assert_not_called()

    def test_token_refresh_before_expiry(self):
        c = client.Client(self.cfg)
        client._cache[c.key] = ("old", 0)
        self.transport.side_effect = [(401, None, {})]
        self.assertRaises(client.Failure, c.evaluate, {})
        self.transport.side_effect = [TOKEN, response("APPROVE")]
        client.Client(self.cfg).evaluate({"merchantOrderId": "m"})
        self.assertEqual(self.transport.call_args.args[2]["Authorization"], "Bearer synthetic")

    def test_transient_recovery(self):
        self.transport.side_effect = [TOKEN, TimeoutError(), response("REVIEW")]
        c = client.Client(self.cfg)
        self.assertEqual(c.evaluate({"merchantOrderId": "m"}).decision, "REVIEW")
        self.assertTrue(c.duplicate_risk)
        self.assertEqual(c.attempts, 3)

    def test_reconciliation_after_ambiguous_post(self):
        lookup = response("APPROVE")[2]
        lookup["order"]["merchantOrderId"] = "m"
        self.transport.side_effect = [
            TOKEN,
            (500, None, {"order": {"orderId": "sandbox-1"}}),
            (200, None, lookup),
        ]
        c = client.Client(self.cfg)
        self.assertEqual(c.evaluate({"merchantOrderId": "m"}).decision, "APPROVE")
        self.assertEqual(self.transport.call_args.args[0], "GET")
        self.assertFalse(c.duplicate_risk)

    def test_reconcile_missing_order(self):
        self.transport.side_effect = [TOKEN, (200, None, {})]
        self.tx.action_demo_set_done()
        job = self.tx.kount_reports
        job._deliver(self.cfg)
        self.assertEqual(job.state, "rejected")
        remote = response("APPROVE")[2]
        remote["order"]["merchantOrderId"] = self.tx.kount_merchant
        self.transport.side_effect = [(200, None, remote)]
        self.tx._kount_reconcile("sandbox-1")
        self.assertEqual(job.state, "pending")
        self.assertEqual(self.tx.kount_source, "fallback")

    def test_settings_priority(self):
        with patch(
            "odoo.addons.payment_kount.settings.overrides", return_value={"max_retries": "1"}
        ):
            self.assertEqual(settings(self.env).max_retries, 1)
            with self.assertRaises(ValidationError):
                self.provider.write({"kount_max_retries": 3})

    def test_duplicate_authorization(self):
        tx = self.pay()
        other = self.env["payment.transaction"].create(
            dict(
                provider_id=tx.provider_id.id,
                payment_method_id=tx.payment_method_id.id,
                operation=tx.operation,
                amount=tx.amount,
                partner_id=tx.partner_id.id,
                currency_id=tx.currency_id.id,
                sale_order_ids=[Command.set(self.order.ids)],
            )
        )
        with self.assertRaises(ValidationError):
            other.action_demo_set_done()
        self.assertEqual(self.transport.call_count, 2)

    def test_response_shapes(self):
        body = {
            "order": {
                "orderId": "sample",
                "riskInquiry": [{"decision": "REVIEW", "device": {"id": "attached"}}],
            }
        }
        self.assertTrue(client.parse(body, "m").device)
        body["order"]["riskInquiry"].append({"decision": "DECLINE"})
        self.assertEqual(client.parse(body, "m").reason, "missing_decision")
        self.assertEqual(client.parse(None, "m").reason, "malformed_response")


@tagged("-at_install", "post_install")
class TestWebhook(HttpCase):
    def test_authenticated_delivery(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = (
            key.public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode()
        )
        cfg = Config.parse(
            dict(enabled=True, client_id="synthetic", api_key="synthetic", webhook_public_key=pem)
        )
        self.startPatcher(patch.object(webhook, "settings", return_value=cfg))
        provider = self.env.ref("payment.payment_provider_demo")
        provider.write(dict(state="test", capture_manually=True))
        tx = self.env["payment.transaction"].create(
            dict(
                provider_id=provider.id,
                payment_method_id=self.env.ref("payment_demo.payment_method_demo").id,
                operation="online_direct",
                partner_id=self.env.company.partner_id.id,
                amount=5,
                currency_id=self.env.company.currency_id.id,
            )
        )
        with patch(
            "odoo.addons.payment_kount.transaction.settings", return_value=cfg
        ), patch.object(client, "send", side_effect=[TOKEN, response("REVIEW")]):
            tx.action_demo_set_done()
        self.assertTrue(tx.kount_hold)
        original = config["proxy_mode"]
        self.addCleanup(config.__setitem__, "proxy_mode", original)
        config["proxy_mode"] = True
        stamp = datetime.now(timezone.utc).isoformat()
        raw = json.dumps(
            dict(
                eventType="OrderUpdate",
                orderId="sandbox-1",
                merchantOrderId=tx.kount_merchant,
                clientId="synthetic",
                fields=[dict(name="order.decision", newValue="DECLINE")],
            )
        ).encode()
        sig = key.sign(
            stamp.encode() + raw,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
            hashes.SHA256(),
        )
        headers = {
            "X-Forwarded-Host": "localhost",
            "X-Forwarded-Proto": "https",
            "Content-Type": "application/json",
            "X-Event-Signature": base64.b64encode(sig).decode(),
            "X-Event-Timestamp": stamp,
        }
        for body, status in [(raw + b" ", 401), (raw, 200), (raw, 200)]:
            result = self.url_open(webhook.ROUTE, data=body, headers=headers)
            self.assertEqual(result.status_code, status)
        self.env.invalidate_all()
        self.assertEqual(tx.kount_reviewer, "DECLINE")
        self.assertEqual(tx._kount_balances(), (5, 5, False))

    def test_portal_quote_and_invoice(self):
        buyer = self.env["res.partner"].create(
            dict(name="Portal Sample", email="portal@example.test")
        )
        product = self.env["product.product"].create(dict(name="Portal Product", list_price=9))
        quote = self.env["sale.order"].create(
            dict(
                partner_id=buyer.id,
                order_line=[
                    Command.create(dict(product_id=product.id, product_uom_qty=1, price_unit=9))
                ],
            )
        )
        invoice = self.env["account.move"].create(
            dict(
                move_type="out_invoice",
                partner_id=buyer.id,
                invoice_line_ids=[
                    Command.create(dict(product_id=product.id, quantity=1, price_unit=9))
                ],
            )
        )
        provider = self.env.ref("payment.payment_provider_demo")
        provider.write(dict(state="test", is_published=True, capture_manually=True))
        self.startPatcher(patch.dict(client._cache, {}, clear=True))
        cfg = Config.parse(dict(enabled=True, client_id="synthetic", api_key="synthetic"))
        self.startPatcher(patch.object(webhook, "settings", return_value=cfg))
        self.startPatcher(patch("odoo.addons.payment_kount.transaction.settings", return_value=cfg))
        transport = self.startPatcher(
            patch.object(
                client, "send", side_effect=[TOKEN, response("APPROVE"), response("DECLINE")]
            )
        )

        def rpc(path, **params):
            body = self.url_open(
                path, json=dict(jsonrpc="2.0", id=1, method="call", params=params)
            ).json()
            self.assertNotIn("error", body)
            return body.get("result")

        for doc, path, state in [
            (quote, f"/my/orders/{quote.id}/transaction", "authorized"),
            (invoice, f"/invoice/transaction/{invoice.id}", "error"),
        ]:
            data = rpc(
                path,
                access_token=doc._portal_ensure_token(),
                provider_id=provider.id,
                payment_method_id=self.env.ref("payment_demo.payment_method_demo").id,
                token_id=None,
                amount=doc.amount_total,
                flow="direct",
                tokenization_requested=False,
                landing_route="/payment/status",
            )
            rpc(
                "/payment/demo/simulate_payment",
                reference=data["reference"],
                simulated_state="done",
                payment_details="Synthetic",
            )
            self.env.invalidate_all()
            self.assertEqual(doc.transaction_ids.state, state)
            self.assertEqual(transport.call_args.args[3]["items"][0]["quantity"], 1)
        self.assertEqual(transport.call_count, 3)
