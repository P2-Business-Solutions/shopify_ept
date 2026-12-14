"""Database regressions for specific gift-card redemption service products."""
try:
    from .test_shopify_payout_generation import PayoutTestCase
except ImportError:
    from test_shopify_payout_generation import PayoutTestCase

try:
    from odoo.exceptions import UserError, ValidationError
except ModuleNotFoundError:
    pass


class TestShopifyGiftCardRedemptionMapping(PayoutTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.deferred, cls.revenue = cls.env["account.account"].create([
            {"name": "Gift Deferred", "code": "SHGIFTDEF", "account_type": "liability_current",
             "company_ids": [(6, 0, cls.env.company.ids)]},
            {"name": "Gift Revenue", "code": "SHGIFTREV", "account_type": "income",
             "company_ids": [(6, 0, cls.env.company.ids)]},
        ])
        cls.generic, cls.specific = cls.env["product.product"].create([
            {"name": name, "type": "service", "invoice_policy": "order",
             "taxes_id": [(5, 0, 0)], "property_account_income_id": cls.revenue.id}
            for name in ("Generic Gift", "Specific GIFT135A")
        ])
        cls.sales_journal = cls.env["account.journal"].create({
            "name": "Gift Card Sales", "code": "SHGC", "type": "sale",
            "company_id": cls.env.company.id,
        })
        cls.tag = cls.env["crm.tag"].create({"name": "GIFT135A"})
        cls.instance.write({
            "gift_card_product_id": cls.generic.id,
            "gift_card_deferred_revenue_account_id": cls.deferred.id,
            "gift_card_revenue_account_id": cls.revenue.id,
            "gift_card_redemption_tag_ids": [(6, 0, cls.tag.ids)],
        })

    def order(self, tag=None):
        return self.env["sale.order"].create({
            "partner_id": self.env["res.partner"].create({"name": "Gift Card Customer"}).id,
            "shopify_instance_id": self.instance.id,
            "tag_ids": [(6, 0, (tag or self.tag).ids)],
        })

    def mapping(self, product=None):
        return self.env["shopify.gift.card.redemption.mapping.ept"].create({
            "instance_id": self.instance.id, "tag_id": self.tag.id,
            "product_id": (product or self.specific).id,
        })

    def test_unmapped_uses_existing_generic_product_and_accounts(self):
        order = self.order()
        order._create_gift_card_deferred_revenue_lines(self.instance)
        self.assertEqual(order.order_line.product_id, self.generic)
        self.assertEqual(sorted(order.order_line.mapped("price_unit")), [-135, 135])
        self.assertEqual(order.order_line.filtered("is_gift_card_payment_line")._prepare_invoice_line()["account_id"], self.deferred.id)
        self.assertEqual(order.order_line.filtered("is_gift_card_revenue_line")._prepare_invoice_line()["account_id"], self.revenue.id)

    def test_mapped_product_is_used_on_both_lines_and_no_inventory_moves(self):
        self.mapping()
        order = self.order()
        order._create_gift_card_deferred_revenue_lines(self.instance)
        self.assertEqual(order.order_line.product_id, self.specific)
        self.assertFalse(order.order_line.tax_id)
        self.assertEqual(sorted(order.order_line.mapped("price_unit")), [-135, 135])
        self.assertEqual(order.amount_total, 0)
        self.assertEqual(order.order_line.filtered("is_gift_card_payment_line")._prepare_invoice_line()["account_id"], self.deferred.id)
        self.assertEqual(order.order_line.filtered("is_gift_card_revenue_line")._prepare_invoice_line()["account_id"], self.revenue.id)
        order.action_confirm()
        self.assertFalse(order.picking_ids)
        invoice = order.with_context(default_journal_id=self.sales_journal.id)._create_invoices()
        invoice.action_post()
        self.assertEqual(invoice.state, "posted")
        self.assertEqual(invoice.invoice_line_ids.product_id, self.specific)
        self.assertEqual(invoice.amount_total, 0)
        self.assertEqual(invoice.invoice_line_ids.filtered(
            lambda line: line.account_id == self.deferred).balance, 135)
        self.assertEqual(invoice.invoice_line_ids.filtered(
            lambda line: line.account_id == self.revenue).balance, -135)
        self.assertFalse(invoice.line_ids.filtered(lambda line: line.display_type == "cogs"))

    def test_storable_product_cannot_be_mapped(self):
        stock_product = self.env["product.product"].create({
            "name": "Physical Gift Card", "type": "consu", "is_storable": True,
        })
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.mapping(stock_product)

    def test_product_changed_after_mapping_blocks_import(self):
        self.mapping()
        self.specific.active = False
        order = self.order()
        with self.assertRaises(UserError), self.cr.savepoint():
            order._create_gift_card_deferred_revenue_lines(self.instance)
        self.assertFalse(order.order_line)

    def generic_tag(self):
        tag = self.env["crm.tag"].create({"name": "GIFT135"})
        self.instance.gift_card_redemption_tag_ids += tag
        return tag

    def test_canonical_tag_maps_new_and_unconfigured_legacy_variants(self):
        canonical = self.generic_tag()
        self.env["shopify.gift.card.redemption.mapping.ept"].create({
            "instance_id": self.instance.id, "tag_id": canonical.id,
            "product_id": self.specific.id,
        })
        legacy = self.env["crm.tag"].create({"name": "gift135b"})
        for tag in (canonical, legacy, canonical | legacy):
            order = self.order(tag)
            order._create_gift_card_deferred_revenue_lines(self.instance)
            self.assertEqual(order.order_line.product_id, self.specific)
            self.assertEqual(sorted(order.order_line.mapped("price_unit")), [-135, 135])

    def test_legacy_exact_mapping_wins_when_both_tags_are_present(self):
        canonical = self.generic_tag()
        self.mapping()
        order = self.order(canonical | self.tag)
        order._create_gift_card_deferred_revenue_lines(self.instance)
        self.assertEqual(order.order_line.product_id, self.specific)
        self.assertEqual(sorted(order.order_line.mapped("price_unit")), [-135, 135])

    def test_unconfigured_generic_and_finance_tags_do_not_recognize_redemption(self):
        tags = self.env["crm.tag"].create([{"name": "GIFT135"}, {"name": "A_Finance"}])
        order = self.order(tags)
        order._create_gift_card_deferred_revenue_lines(self.instance)
        self.assertFalse(order.order_line)

    def test_multiple_configured_denominations_raise_before_adding_lines(self):
        canonical = self.generic_tag()
        other = self.env["crm.tag"].create({"name": "GIFT110"})
        self.instance.gift_card_redemption_tag_ids += other
        order = self.order(canonical | other)
        with self.assertRaises(UserError), self.cr.savepoint():
            order._create_gift_card_deferred_revenue_lines(self.instance)
        self.assertFalse(order.order_line)

    def test_code_selects_specific_product_and_tag_sets_accounting_amount(self):
        canonical = self.generic_tag()
        self.specific.default_code = "GIFT135B"
        order = self.order(canonical)
        order._create_gift_card_deferred_revenue_lines(self.instance, {
            "discount_codes": [{"code": "gift135b-test_token", "amount": "269.00"}],
        })
        self.assertEqual(order.order_line.product_id, self.specific)
        self.assertEqual(sorted(order.order_line.mapped("price_unit")), [-135, 135])
        self.assertFalse(order.order_line.tax_id)
        order.action_confirm()
        self.assertFalse(order.picking_ids)
        invoice = order.with_context(default_journal_id=self.sales_journal.id)._create_invoices()
        invoice.action_post()
        self.assertEqual(invoice.invoice_line_ids.product_id, self.specific)
        self.assertEqual(invoice.amount_total, 0)
        self.assertEqual(invoice.invoice_line_ids.filtered(
            lambda line: line.account_id == self.deferred).balance, 135)
        self.assertEqual(invoice.invoice_line_ids.filtered(
            lambda line: line.account_id == self.revenue).balance, -135)
        self.assertFalse(invoice.line_ids.filtered(lambda line: line.display_type == "cogs"))

    def test_configured_variant_mapping_takes_precedence_over_internal_reference(self):
        canonical = self.generic_tag()
        self.mapping()
        # A divergent internal reference must not silently replace a configured product.
        self.generic.default_code = "GIFT135A"
        order = self.order(canonical)
        order._create_gift_card_deferred_revenue_lines(self.instance, {
            "discount_codes": [{"code": "GIFT135A-EXAMPLE"}],
        })
        self.assertEqual(order.order_line.product_id, self.specific)

    def test_code_without_approved_tag_does_not_create_entries(self):
        order = self.order(self.env["crm.tag"].create({"name": "PROMO"}))
        order._create_gift_card_deferred_revenue_lines(self.instance, {
            "discount_codes": [{"code": "GIFT135B-EXAMPLE"}],
        })
        self.assertFalse(order.order_line)

    def test_missing_or_invalid_variant_stops_before_accounting_entries(self):
        canonical = self.generic_tag()
        order = self.order(canonical)
        payload = {"discount_codes": [{"code": "GIFT135B-EXAMPLE"}]}
        with self.assertRaises(UserError), self.cr.savepoint():
            order._create_gift_card_deferred_revenue_lines(self.instance, payload)
        self.assertFalse(order.order_line)
        self.env["product.product"].create({
            "name": "Physical Gift Card", "default_code": "GIFT135B",
            "type": "consu", "is_storable": True,
        })
        with self.assertRaises(UserError), self.cr.savepoint():
            order._create_gift_card_deferred_revenue_lines(self.instance, payload)
        self.assertFalse(order.order_line)

    def prefix_mapping(self, prefix=" GIFT135B ", product=None, **kwargs):
        return self.env["shopify.gift.card.redemption.mapping.ept"].create({
            "instance_id": self.instance.id,
            "discount_code_prefix": prefix,
            "product_id": (product or self.specific).id,
            **kwargs,
        })

    def test_explicit_prefix_selects_service_instead_of_stock_sku(self):
        canonical = self.generic_tag()
        physical = self.env["product.product"].create({
            "name": "Physical Gift Card", "default_code": "GIFT135B",
            "type": "consu", "is_storable": True,
        })
        self.specific.default_code = "GIFT135B-REDEEM"
        mapping = self.prefix_mapping(" gift135b ")
        self.assertEqual(mapping.discount_code_prefix, "GIFT135B")
        order = self.order(canonical)
        order._create_gift_card_deferred_revenue_lines(self.instance, {
            "discount_codes": [{"code": "gift135b-EXAMPLE"}],
        })
        self.assertEqual(order.order_line.product_id, self.specific)
        self.assertTrue(physical.is_storable)
        self.assertEqual(physical.default_code, "GIFT135B")
        self.assertEqual(order.amount_total, 0)
        order.action_confirm()
        self.assertFalse(order.picking_ids)
        invoice = order.with_context(default_journal_id=self.sales_journal.id)._create_invoices()
        invoice.action_post()
        self.assertEqual(invoice.invoice_line_ids.product_id, self.specific)
        self.assertEqual(invoice.invoice_line_ids.filtered(
            lambda line: line.account_id == self.deferred).balance, 135)
        self.assertEqual(invoice.invoice_line_ids.filtered(
            lambda line: line.account_id == self.revenue).balance, -135)
        self.assertFalse(invoice.line_ids.filtered(lambda line: line.display_type == "cogs"))

    def test_multiple_variant_prefixes_keep_independent_products(self):
        canonical = self.generic_tag()
        self.mapping()
        self.prefix_mapping("GIFT135A", self.generic)
        prefix_b = self.prefix_mapping("GIFT135B", self.specific)
        prefix_b.write({"discount_code_prefix": " gift135c "})
        self.assertEqual(prefix_b.discount_code_prefix, "GIFT135C")
        for prefix, product in (("GIFT135A", self.generic), ("GIFT135C", self.specific)):
            order = self.order(canonical)
            order._create_gift_card_deferred_revenue_lines(self.instance, {
                "discount_codes": [{"code": prefix + "-EXAMPLE"}],
            })
            self.assertEqual(order.order_line.product_id, product)

    def test_prefix_requires_eligible_order_tag(self):
        self.prefix_mapping()
        order = self.order(self.env["crm.tag"].create({"name": "A_Finance"}))
        order._create_gift_card_deferred_revenue_lines(self.instance, {
            "discount_codes": [{"code": "GIFT135B-EXAMPLE"}],
        })
        self.assertFalse(order.order_line)

    def test_prefix_mapping_rejects_full_code_tag_and_stocked_product(self):
        physical = self.env["product.product"].create({
            "name": "Physical Card", "type": "consu", "is_storable": True,
        })
        for kwargs in (
            {"prefix": "GIFT135B-EXAMPLE"},
            {"tag_id": self.tag.id},
            {"product": physical},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValidationError), self.cr.savepoint():
                self.prefix_mapping(**kwargs)
