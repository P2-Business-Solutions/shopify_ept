import base64
import hmac
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    from odoo import Command
    from odoo.tests import HttpCase, tagged
except ModuleNotFoundError:
    HttpCase = None

try:
    from .test_shopify_payout_generation import PayoutTestCase
except ImportError:
    from test_shopify_payout_generation import PayoutTestCase


if HttpCase:
    from .. import shopify

    @tagged("post_install", "-at_install", "shopify_tag_webhook")
    class TestShopifyOrderTagWebhook(PayoutTestCase, HttpCase):
        @classmethod
        def setUpClass(cls):
            super().setUpClass()
            company = cls.env.company
            cls.default_type, cls.warranty_type = cls.env["sale.order.type"].create([
                {"name": name, "code": code, "company_id": company.id}
                for name, code in [("Tag Test Ecom", "TAG_TEST_ECOM"), ("Tag Test Warranty", "TAG_TEST_WARRANTY")]
            ])
            cls.warranty_expense, cls.income = cls.env["account.account"].create([
                {"name": "Tag Test Warranty Expense", "code": "TAGWTY", "account_type": "expense",
                 "company_ids": [Command.set(company.ids)]},
                {"name": "Tag Test Sales", "code": "TAGREV", "account_type": "income",
                 "company_ids": [Command.set(company.ids)]},
            ])
            cls.warranty_type.cogs_account_id = cls.warranty_expense
            cls.instance.write({
                "shopify_host": "https://tag-test.myshopify.com",
                "shopify_default_order_type_id": cls.default_type.id,
            })
            cls.webhook_path = "/shopify_odoo_webhook_for_orders_partially_updated"
            webhooks = cls.env["shopify.webhook.ept"]
            with patch.object(type(webhooks), "get_webhook"):
                webhooks.create({
                    "instance_id": cls.instance.id, "webhook_action": "orders/updated",
                    "state": "active", "delivery_url": "https://odoo.invalid" + cls.webhook_path,
                })
            cls.partner = cls.env["res.partner"].create({"name": "Tag Test Customer"})
            cls.sales_journal = cls.env["account.journal"].create({
                "name": "Tag Test Sales", "code": "TAG", "type": "sale", "company_id": company.id,
            })
            cls.item, cls.default_shipping, cls.warranty_shipping = cls.env["product.product"].create([
                {"name": name, "type": "service", "invoice_policy": "order",
                 "taxes_id": [Command.clear()], "property_account_income_id": cls.income.id}
                for name in ("Tag Test Item", "Tag Test Standard Shipping", "Tag Test Warranty Shipping")
            ])
            cls.default_carrier, cls.warranty_carrier = cls.env["delivery.carrier"].create([
                {"name": product.name, "product_id": product.id, "delivery_type": "fixed"}
                for product in (cls.default_shipping, cls.warranty_shipping)
            ])
            cls.instance.shipping_product_id = cls.default_shipping
            cls.env["shopify.shipping.mapping.ept"].create({
                "instance_id": cls.instance.id, "match_on": "code",
                "match_value": "FREE", "carrier_id": cls.default_carrier.id,
            })
            cls.warranty_mapping = cls.env["shopify.order.type.mapping.ept"].create({
                "instance_id": cls.instance.id, "shopify_tag": "A_Warranty",
                "order_type_id": cls.warranty_type.id, "delivery_carrier_id": cls.warranty_carrier.id,
            })

        def _payload(self, second, **overrides):
            return {
                "id": 90000143, "order_number": 143, "name": "#143",
                "source_name": "web",
                "created_at": "2026-11-30T17:00:00Z",
                "updated_at": "2026-11-30T17:00:%02dZ" % second,
                "fulfillment_status": None,
                "shipping_lines": [{"id": 92000142, "code": "FREE", "price": "5.00", "title": "Shipping"}],
                **overrides,
            }

        def _order(self):
            orders = self.env["sale.order"]
            original = self._payload(0, tags="Shopify-only")
            vals = orders.prepare_order_vals_from_order_response(
                original, self.instance, self.env["sale.workflow.process.ept"], False,
            )
            order = orders.create({**vals, "partner_id": self.partner.id, "picking_policy": "direct"})
            order.create_shopify_shipping_lines(original, self.instance)
            return order

        def _deliver(self, payload, event, signature_valid=True):
            body = json.dumps(payload).encode()
            secret = b"test-secret" if signature_valid else b"wrong"
            signature = base64.b64encode(hmac.digest(secret, body, "sha256")).decode()
            with patch.object(type(self.instance), "connect_in_shopify"):
                response = self.url_open(self.webhook_path, data=body, headers={
                    "Content-Type": "application/json",
                    "X-Shopify-Topic": "orders/updated",
                    "X-Shopify-Shop-Domain": "tag-test.myshopify.com",
                    "X-Shopify-Event-Id": event,
                    "X-Shopify-Hmac-Sha256": signature,
                    "X-Shopify-Triggered-At": payload["updated_at"],
                })
            self.env.invalidate_all()
            return response

        def _process(self, order):
            lines = self.env["shopify.order.data.queue.line.ept"]
            # The Odoo test cursor rolls each case back at teardown.
            with patch.object(self.env.cr, "commit", self.env.flush_all):
                lines.auto_import_order_queue_data()
            return lines.search([("shopify_order_id", "=", order.shopify_order_id)], order="id desc", limit=1)

        def test_late_warranty_signed_webhook_through_queue_with_replay_and_removal(self):
            order = self._order()
            local_tag = self.env["crm.tag"].create({"name": "Odoo-only"})
            self.env["crm.tag"].create({"name": "AXWarranty"})
            order.write({"tag_ids": [Command.link(local_tag.id)]})
            self.assertEqual(order.order_type_id, self.default_type)
            self.assertNotIn("error", self._deliver(self._payload(2, tags=" A_Warranty, a_warranty "), "late").json())
            # A stale delivery and a newer partial delivery arrive before cron runs.
            self._deliver(self._payload(1, tags="Old"), "stale")
            self._deliver(self._payload(3), "partial")
            self.assertEqual(order.order_type_id, self.default_type)
            queued = self._process(order)
            self.assertEqual(queued.state, "done")
            self.assertEqual(set(order.tag_ids.mapped("name")), {"A_Warranty", "Odoo-only"})
            self.assertEqual(order.order_type_id, self.warranty_type)
            self.assertEqual(order.carrier_id, self.warranty_carrier)
            self.assertEqual(order.order_line.filtered("is_delivery").product_id, self.warranty_shipping)
            self.assertEqual(order.amount_total, 5)
            self.assertEqual(order.order_type_cogs_account_id, self.warranty_expense)

            self._deliver(self._payload(3), "partial")
            self._deliver(self._payload(1, tags="Old"), "stale-retry")
            self._deliver(self._payload(4, tags="a_WARRANTY"), "same-tags")
            self.assertEqual(self._process(order).state, "done")
            self.assertEqual(order.order_type_id, self.warranty_type)
            self.assertEqual(len(order.order_line), 1)

            self._deliver(self._payload(5, tags=""), "clear")
            self.assertEqual(self._process(order).state, "done")
            self.assertEqual(order.tag_ids, local_tag)
            self.assertEqual(order.order_type_id, self.default_type)
            self.assertFalse(order.order_type_cogs_account_id)
            self.assertEqual(order.carrier_id, self.default_carrier)

        def _assert_review_only(self, order):
            with patch.object(type(order), "webhook_paid_workflow_process_ept") as paid:
                self._deliver(self._payload(2, tags="A_Warranty", financial_status="paid"), "warranty")
                self.assertEqual(self._process(order).state, "failed")
                self._deliver(self._payload(3, tags="A_Warranty", financial_status="paid"), "warranty-next")
                self.assertEqual(self._process(order).state, "failed")
            paid.assert_not_called()
            self.assertEqual(order.tag_ids.name, "A_Warranty")
            self.assertEqual(order.order_type_id, self.default_type)
            self.assertEqual(order.carrier_id, self.default_carrier)
            self.assertEqual(order.shopify_order_type_review_id, self.warranty_type)
            self.assertEqual(order.shopify_order_type_review_reason, "accounting")
            self.assertEqual(len(order.message_ids.filtered(
                lambda message: "Proposed type:" in (message.body or ""))), 1)

        def test_posted_invoice_is_review_only(self):
            order = self._order()
            order.action_confirm()
            invoice = order.with_context(default_journal_id=self.sales_journal.id)._create_invoices()
            invoice.action_post()
            fields = ["account_id", "balance", "analytic_distribution"]
            journal_before = invoice.line_ids.read(fields)
            self._assert_review_only(order)
            self.assertEqual(order.invoice_ids, invoice)
            self.assertEqual(invoice.line_ids.read(fields), journal_before)

        def _confirmed_stock_order(self):
            order = self._order()
            stock_item = self.env["product.product"].create({"name": "Tag Test Stock", "is_storable": True})
            self.env["stock.quant"]._update_available_quantity(
                stock_item, self.instance.shopify_warehouse_id.lot_stock_id, 1,
            )
            self.env["sale.order.line"].create({
                "order_id": order.id, "product_id": stock_item.id, "product_uom_qty": 1,
            })
            order.action_confirm()
            return order

        def test_confirmed_unshipped_order_updates_snapshot_and_open_picking(self):
            order = self._confirmed_stock_order()
            self.assertTrue(order.order_type_policy_snapshot)
            self.assertFalse(order.order_type_cogs_account_id)
            self._deliver(self._payload(2, tags="A_Warranty"), "warranty")
            self.assertEqual(self._process(order).state, "done")
            self.assertEqual(order.order_type_id, self.warranty_type)
            self.assertEqual(order.order_type_cogs_account_id, self.warranty_expense)
            self.assertEqual(order.picking_ids.carrier_id, self.warranty_carrier)
            self.assertFalse(order.invoice_ids)

        def test_completed_delivery_is_review_only(self):
            order = self._confirmed_stock_order()
            picking = order.picking_ids
            picking.action_assign()
            picking.move_ids.picked = True
            picking.move_ids._action_done()
            self.assertEqual(picking.state, "done")
            self._assert_review_only(order)
            self.assertEqual(order.picking_ids, picking)
            self.assertEqual(picking.state, "done")

        def test_manual_type_precedence_and_unsigned_delivery(self):
            order = self._order()
            order.write({"order_type_id": self.default_type.id})
            response = self._deliver(self._payload(1, tags="A_Warranty"), "bad", signature_valid=False)
            self.assertTrue(response.status_code >= 400 or "error" in response.json())
            self.assertFalse(self._process(order))
            self._deliver(self._payload(2, tags="A_Warranty"), "good")
            self.assertEqual(self._process(order).state, "done")
            self.assertEqual(order.tag_ids.name, "A_Warranty")
            self.assertEqual(order.shopify_order_type_source, "manual")
            self.assertEqual(order.order_type_id, self.default_type)
            self.assertFalse(order.shopify_order_type_review_reason)

        def test_older_order_with_unknown_type_source_is_reviewed(self):
            order = self._order()
            order.write({
                "shopify_order_type_source": False,
                "shopify_source_tag_ids": [Command.clear()],
                "shopify_tag_revision": False,
            })
            self._deliver(self._payload(2, tags="A_Warranty"), "legacy")
            self.assertEqual(self._process(order).state, "failed")
            self.assertEqual(order.shopify_order_type_review_reason, "source")
            self.assertEqual(order.shopify_order_type_review_id, self.warranty_type)
            self.assertEqual(order.order_type_id, self.default_type)

        def test_mapping_order_and_policy_apply_before_paid_workflow(self):
            order = self._order()
            self.env["shopify.order.type.mapping.ept"].create({
                "instance_id": self.instance.id, "shopify_tag": "Regular",
                "order_type_id": self.default_type.id, "sequence": self.warranty_mapping.sequence,
            })

            def paid_workflow(recordset, sale_order, instance, queue_line, payload, status):
                self.assertEqual(sale_order.order_type_id, self.warranty_type)
                self.assertEqual(sale_order.order_type_cogs_account_id, self.warranty_expense)
                self.assertEqual(sale_order.carrier_id, self.warranty_carrier)

            with patch.object(type(order), "webhook_paid_workflow_process_ept", autospec=True,
                              side_effect=paid_workflow) as paid:
                self._deliver(self._payload(2, tags="Regular, A_Warranty", financial_status="paid"), "paid")
                self.assertEqual(self._process(order).state, "done")
                paid.assert_called_once()
                self._deliver(self._payload(2, tags="Regular, A_Warranty", financial_status="paid"), "paid")
                self.assertEqual(self._process(order).state, "done")
                paid.assert_called_once()

        def test_manual_refresh_uses_same_tag_classifier(self):
            order = self._order()
            payload = self._payload(2, tags="A_Warranty")
            remote_order = SimpleNamespace(id=payload["id"], to_dict=lambda: payload)
            queues = self.env["shopify.order.data.queue.ept"]
            with patch.object(type(self.instance), "connect_in_shopify"), \
                    patch.object(shopify.Order, "find", return_value=[remote_order]), \
                    patch.object(self.env.cr, "commit", self.env.flush_all):
                ids = queues.import_order_process_by_remote_ids(self.instance, order.shopify_order_id)
            self.assertEqual(queues.browse(ids).created_by, "manual_update")
            self.assertEqual(self._process(order).state, "done")
            self.assertEqual(order.order_type_id, self.warranty_type)

        def test_conflicting_tags_at_same_revision_use_current_shopify_order(self):
            order = self._order()
            self._deliver(self._payload(2, tags="A_Warranty"), "warranty")
            self._deliver(self._payload(2, tags=""), "same-clock")
            current = SimpleNamespace(to_dict=lambda: self._payload(2, tags="A_Warranty"))
            with patch.object(type(self.instance), "connect_in_shopify"), \
                    patch.object(shopify.Order, "find", return_value=current) as find:
                self.assertEqual(self._process(order).state, "done")
            find.assert_called_once_with(order.shopify_order_id)
            self.assertEqual(order.order_type_id, self.warranty_type)
            self.assertEqual(order.tag_ids.name, "A_Warranty")
else:
    @unittest.skip("Odoo HTTP runtime is not available")
    class TestShopifyOrderTagWebhook(unittest.TestCase):
        def test_shopify_webhook(self):
            pass
