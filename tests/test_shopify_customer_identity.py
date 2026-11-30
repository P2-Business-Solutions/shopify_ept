"""Shopify orders preserve the Odoo work account and use a store-scoped customer."""

import json
from unittest.mock import patch

try:
    from .test_shopify_payout_generation import ODOO_AVAILABLE, PayoutTestCase
except ImportError:
    from test_shopify_payout_generation import ODOO_AVAILABLE, PayoutTestCase
if ODOO_AVAILABLE:
    from odoo.tools import mute_logger


class TestShopifyCustomerIdentity(PayoutTestCase):
    def setUp(self):
        super().setUp()
        self.mappings = self.env['shopify.res.partner.ept']
        self.partners = self.env['res.partner']
        # A standard many2one stands in for the optional Studio customer channel.
        self.ecom, self.work = self.env['res.partner.industry'].create([
            {'name': 'Ecom Channel'}, {'name': 'Work Channel'}])
        channel = patch.object(type(self.mappings), '_get_ecom_customer_channel_vals',
                               return_value={'industry_id': self.ecom.id})
        channel.start()
        self.addCleanup(channel.stop)
        self.email = 'shopper@work.example'
        self.company = self.partners.create(dict(name='Work Company', is_company=True, industry_id=self.work.id))
        self.work_contact = self.partners.create(dict(name='Jane Shopper', email=self.email,
            phone='2125550123', street='19 Work Street', parent_id=self.company.id,
            industry_id=self.work.id, type='invoice'))
        self.address = dict(first_name='Jane', last_name='Shopper', address1='19 Work Street')
        self.customer = dict(id=101, first_name='Jane', last_name='Shopper', email=self.email,
                             phone=self.work_contact.phone, default_address=self.address)

    def _order_partners(self, customer, pos=False, instance=None, line=None, addresses=None):
        return self.env['sale.order'].prepare_shopify_customer_and_addresses(
            dict(customer=customer, **(addresses or {})), pos, instance or self.instance, line)

    def test_work_email_and_addresses_stay_separate_on_repeat_orders(self):
        addresses = dict(billing_address=self.address, shipping_address=self.address)
        partner, shipping, billing = self._order_partners(self.customer, addresses=addresses)

        self.assertEqual(partner.email, self.work_contact.email)
        self.assertNotEqual(partner, self.work_contact)
        self.assertFalse(partner.parent_id)
        self.assertEqual(partner.industry_id, self.ecom)
        self.assertEqual(shipping.parent_id | billing.parent_id, partner)
        self.assertEqual((shipping.type, billing.type), ('delivery', 'invoice'))
        self.assertEqual(self.work_contact.parent_id, self.company)
        self.assertEqual(self.work_contact.type, 'invoice')
        self.assertEqual((self.company.industry_id, self.work_contact.industry_id), (self.work, self.work))
        self.assertFalse(self.work_contact.is_shopify_customer)

        for customer in ({'id': '101'}, {'id': 101, 'email': 'different@example.com'}):
            self.assertEqual(self._order_partners(customer, addresses=addresses), (partner, shipping, billing))
        self.assertEqual(len(self.mappings._find_shopify_customer_mapping('101', self.instance.id)), 1)

    def test_customer_queue_web_and_pos_share_the_mapping_but_other_ids_and_stores_do_not(self):
        line = self.env['shopify.customer.data.queue.line.ept'].create(dict(
            shopify_instance_id=self.instance.id, shopify_synced_customer_data=json.dumps(self.customer)))
        line.customer_queue_commit_and_process(line.synced_customer_queue_id, self.instance)
        self.assertEqual(line.state, 'done')
        partner = self.mappings.search_shopify_partner('101', self.instance.id)
        self.assertEqual(self._order_partners(self.customer)[0], partner)
        self.assertEqual(self._order_partners({'id': 101}, pos=True)[0], partner)
        other_id = self._order_partners(dict(self.customer, id=102))[0]
        other_instance = self.env['shopify.instance.ept'].create(dict(name='Other Shopify Store',
            shopify_company_id=self.instance.shopify_company_id.id,
            shopify_warehouse_id=self.instance.shopify_warehouse_id.id,
            shopify_host='other-test-store.example.com', shopify_api_key='test-key',
            shopify_password='test-password', shopify_shared_secret='test-secret'))
        other_store = self._order_partners(self.customer, pos=True, instance=other_instance)[0]
        self.assertEqual(len(partner | other_id | other_store), 3)
        self.assertEqual((partner | other_id | other_store).mapped('email'), [self.email] * 3)

    def test_work_mapping_is_split_for_new_orders_and_preserved_for_old_orders(self):
        self.work_contact.industry_id = self.ecom
        legacy = self.mappings.create(dict(shopify_customer_id='101', shopify_instance_id=self.instance.id,
                                           partner_id=self.work_contact.id))
        orders = self.env['sale.order']
        old_order = orders.create(dict(shopify_instance_id=self.instance.id, shopify_order_id='old-order',
                                       partner_id=self.company.id, partner_invoice_id=self.work_contact.id))
        payment = self.env['account.payment'].create(dict(partner_id=self.company.id, amount=10,
                                                          journal_id=self.journal.id))
        line = self.env['shopify.order.data.queue.line.ept'].create(dict(
            shopify_instance_id=self.instance.id, shopify_order_id='old-order'))
        payload = dict(customer=self.customer, billing_address=self.address)
        for should_split in (False, True):
            if should_split:
                new_partner, shipping, billing = self._order_partners(
                    self.customer, pos=True, addresses=dict(billing_address=self.address, shipping_address=self.address))
                self.assertEqual(shipping.parent_id | billing.parent_id, new_partner)
            old_order.shopify_change_customer_in_order_webhook(self.instance, line, payload)
            self.assertEqual(line.state, 'done')
            self.assertEqual(old_order.partner_id, self.company)
            self.assertEqual(old_order.partner_invoice_id, self.work_contact)
            self.assertEqual(payment.partner_id, self.company)
            self.assertEqual(bool(legacy.ecom_partner_id), should_split)

        self.assertEqual(new_partner, legacy.ecom_partner_id)
        self.assertNotEqual(new_partner, self.company)
        self.assertEqual(new_partner.email, self.work_contact.email)
        self.assertEqual(new_partner.industry_id, self.ecom)
        self.assertEqual(legacy.partner_id, self.work_contact)
        self.assertEqual(self.company.industry_id, self.work)
        self.assertEqual(self._order_partners({'id': 101})[0], new_partner)
        self.assertEqual(self.mappings.search_shopify_partner('101', self.instance.id), new_partner)

        new_order = orders.create(dict(shopify_instance_id=self.instance.id, shopify_order_id='new-order',
                                       partner_id=new_partner.id))
        self.assertTrue(old_order._has_shopify_cash_customer_mapping(payload))
        self.assertTrue(new_order._has_shopify_cash_customer_mapping(payload))
        self.assertEqual(legacy._mapped_partner_for_order(orders.partner_id), self.work_contact)

    def test_legacy_ecom_type_without_channel_reuses_existing_mapping(self):
        legacy_type = self.env['res.partner.title'].create({'name': 'Legacy Ecom Type'})
        partner = self.partners.create(dict(name='Existing Online Customer', email=self.email, title=legacy_type.id))
        mapping = self.mappings.create(dict(shopify_customer_id='101', shopify_instance_id=self.instance.id,
                                            partner_id=partner.id))
        with patch.object(type(self.mappings), '_get_ecom_customer_type_vals', return_value={'title': legacy_type.id}):
            self.assertEqual(self._order_partners(self.customer)[0], partner)
            self.assertEqual(self._order_partners({'id': 101}, pos=True)[0], partner)
        self.assertEqual(mapping.partner_id, partner)
        self.assertFalse(partner.industry_id)
        self.assertEqual(partner.title, legacy_type)

    def test_legacy_ecom_type_does_not_override_a_work_channel(self):
        legacy_type = self.env['res.partner.title'].create({'name': 'Legacy Ecom Type'})
        (self.company | self.work_contact).title = legacy_type
        self.work_contact.industry_id = False
        mapping = self.mappings.create(dict(shopify_customer_id='101', shopify_instance_id=self.instance.id,
                                            partner_id=self.work_contact.id))
        with patch.object(type(self.mappings), '_get_ecom_customer_type_vals', return_value={'title': legacy_type.id}):
            partner = self._order_partners(self.customer)[0]
        self.assertEqual(partner, mapping.ecom_partner_id)
        self.assertEqual(partner.industry_id, self.ecom)
        self.assertEqual(self.company.industry_id, self.work)

    def test_ambiguous_legacy_mappings_still_require_review(self):
        mappings = self.mappings.create([dict(shopify_customer_id='101', shopify_instance_id=self.instance.id,
                                               partner_id=partner.id) for partner in (self.work_contact, self.company)])
        line = self.env['shopify.order.data.queue.line.ept'].create(dict(
            shopify_instance_id=self.instance.id, shopify_order_id='order-101'))
        self.assertEqual(self._order_partners(self.customer, line=line), (False, False, False))
        self.assertEqual(line.state, 'failed')
        self.assertIn('Multiple Odoo mappings', line.shopify_order_common_log_lines_ids.message)
        self.assertFalse(mappings.ecom_partner_id)

    def test_unclassified_legacy_mapping_still_requires_review(self):
        unclassified = self.partners.create({'name': 'Unclassified Customer', 'email': self.email})
        mapping = self.mappings.create(dict(shopify_customer_id='101', shopify_instance_id=self.instance.id,
                                            partner_id=unclassified.id))
        line = self.env['shopify.order.data.queue.line.ept'].create(dict(
            shopify_instance_id=self.instance.id, shopify_order_id='order-101'))
        self.assertEqual(self._order_partners(self.customer, line=line), (False, False, False))
        self.assertIn('no compatible Ecom classification', line.shopify_order_common_log_lines_ids.message)
        self.assertFalse(mapping.ecom_partner_id)

    def test_type_only_installation_classifies_new_customer_for_repeat_orders(self):
        legacy_type = self.env['res.partner.title'].create({'name': 'Legacy Ecom Type'})
        with patch.object(type(self.mappings), '_get_ecom_customer_channel_vals', return_value={}), \
                patch.object(type(self.mappings), '_get_ecom_customer_type_vals', return_value={'title': legacy_type.id}):
            partner = self._order_partners(self.customer)[0]
            self.assertEqual(partner.title, legacy_type)
            self.assertEqual(self._order_partners({'id': 101})[0], partner)

    def test_company_name_does_not_link_to_the_work_company(self):
        self.instance.import_customer_as_company = True
        address = dict(self.address, company=self.company.name)
        customer = dict(self.customer, default_address=address)
        addresses = dict(billing_address=address, shipping_address=address)
        partner, shipping, billing = self._order_partners(customer, addresses=addresses)

        self.assertTrue(partner.is_company)
        self.assertNotEqual(partner, self.company)
        self.assertEqual(partner.industry_id, self.ecom)
        self.assertEqual(partner.name, self.company.name)
        self.assertEqual(partner, self.mappings.search_shopify_partner('101', self.instance.id).parent_id)
        self.assertEqual(shipping.parent_id | billing.parent_id, partner)
        self.assertEqual(self._order_partners(customer, addresses=addresses), (partner, shipping, billing))
        self.assertEqual(self.company.industry_id, self.work)

    def test_duplicate_insert_does_not_create_an_orphan_customer(self):
        partner = self._order_partners(self.customer)[0]
        count = self.partners.search_count([('email', '=', self.email)])
        with mute_logger('odoo.sql_db'), \
                patch.object(type(self.mappings), '_find_shopify_customer_mapping', return_value=self.mappings):
            self.assertFalse(self.mappings.shopify_create_contact_partner(self.customer, self.instance))
        self.assertEqual(self.partners.search_count([('email', '=', self.email)]), count)
        self.assertEqual(self._order_partners(self.customer)[0], partner)

    def test_missing_id_does_not_create_a_shared_empty_mapping(self):
        self.assertFalse(self.mappings.shopify_create_contact_partner(dict(self.customer, id=None), self.instance))
        self.assertFalse(self.mappings.search([('shopify_instance_id', '=', self.instance.id)]))
