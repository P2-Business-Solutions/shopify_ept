"""Exercise the Odoo workflow down to the outgoing HTTP JSON, without a live store."""
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

try:
    from odoo import Command, fields
    from odoo.exceptions import AccessError, UserError
    from odoo.tests import TransactionCase, tagged, Form
    from odoo.tests.common import new_test_user
    from ..models import shopify_price_api as api
    from ..models import shopify_price_update as updates
except ModuleNotFoundError as exc:
    if exc.name != 'odoo':
        raise
    TransactionCase = unittest.TestCase

    def tagged(*_tags):
        return lambda cls: cls


@tagged('post_install', '-at_install')
@unittest.skipIf(TransactionCase == unittest.TestCase, 'Odoo required')
class TestShopifyPriceUpdate(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.store = cls.env['shopify.instance.ept'].create({
            'name': 'Price test', 'shopify_company_id': cls.env.company.id,
            'shopify_warehouse_id': cls.env['stock.warehouse'].search([
                ('company_id', '=', cls.env.company.id)], limit=1).id,
            'shopify_api_key': 'test-key', 'shopify_password': 'test-token',
            'shopify_shared_secret': 'test-secret', 'shopify_host': 'https://price-test.myshopify.com',
            'shopify_store_time_zone': 'America/New_York',
        })
        cls.parent = cls.env['product.category'].create({'name': 'Apparel'})
        cls.child = cls.env['product.category'].create({'name': 'Shirts', 'parent_id': cls.parent.id})
        cls.products = cls.env['product.product'].create([
            {'name': sku, 'default_code': sku, 'list_price': 100,
             'categ_id': cls.child.id if sku != 'C' else cls.env.ref('product.product_category_all').id}
            for sku in ('A', 'B', 'C')
        ])
        cls.mappings = cls.env['shopify.product.product.ept']
        for index, product in enumerate(cls.products, start=1):
            template = cls.env['shopify.product.template.ept'].create({
                'name': product.name, 'shopify_tmpl_id': str(10 + index), 'shopify_instance_id': cls.store.id,
                'product_tmpl_id': product.product_tmpl_id.id, 'exported_in_shopify': True,
            })
            cls.mappings |= cls.mappings.create({
                'name': product.name, 'default_code': product.default_code, 'shopify_instance_id': cls.store.id,
                'variant_id': str(index), 'shopify_template_id': template.id, 'exported_in_shopify': True,
                'product_id': product.id,
            })
        cls.manager = new_test_user(cls.env, login='price_manager', groups='shopify_ept.group_shopify_manager_ept',
                                    tz='America/New_York')
        cls.wizard = cls.env['shopify.price.update.wizard'].with_user(cls.manager)
        cls.runs = cls.env['shopify.price.update'].with_user(cls.manager)

    def setUp(self):
        super().setUp()
        self.start = datetime(2027, 1, 1, 5)
        self.now = self.start - timedelta(hours=4)
        timer = patch.object(fields.Datetime, 'now', side_effect=lambda: self.now)
        timer.start()
        self.addCleanup(timer.stop)
        self.prices = {'1': '99.00', '2': '100.00', '3': '105.00'}
        self.store_data = {'id': 'gid://shopify/Shop/4', 'currencyCode': self.env.company.currency_id.name,
                           'ianaTimezone': 'America/New_York'}
        self.writes = []
        self.nodes = {str(i): {'id': api.gid('ProductVariant', i), 'sku': sku,
                               'product': {'id': api.gid('Product', i+10), 'status': 'ACTIVE'}}
                      for i, sku in enumerate(('A', 'B', 'C'), start=1)}
        post = patch.object(api.requests, 'post', side_effect=self._http)
        self.post = post.start()
        self.addCleanup(post.stop)

    def _http(self, url, *, json, headers, timeout, allow_redirects):
        self.assertEqual(url, 'https://price-test.myshopify.com/admin/api/2026-07/graphql.json')
        self.assertFalse(allow_redirects)
        self.assertEqual(headers['X-Shopify-Access-Token'], 'test-token')
        variables = json['variables']
        if json['query'] == api.READ_PRICES:
            ids = [key.split('/')[-1] for key in variables['ids']]
            data = {'shop': self.store_data, 'nodes': [
                dict(self.nodes[key], price=self.prices[key]) if self.nodes.get(key) else None for key in ids]}
        else:
            self.assertEqual(json['query'], api.WRITE_PRICES)
            self.assertEqual(set(variables), {'productId', 'variants'})
            self.assertIn('allowPartialUpdates: false', json['query'])
            self.writes.append(variables)
            for row in variables['variants']:
                self.assertEqual(set(row), {'id', 'price'})
                key = row['id'].split('/')[-1]
                self.assertEqual(self.nodes[key]['product']['id'], variables['productId'])
                self.prices[key] = row['price']
            data = {'productVariantsBulkUpdate': {'productVariants': variables['variants'], 'userErrors': []}}
        return Mock(status_code=200, **{'json.return_value': {'data': data}})

    def preview(self, **values):
        wizard = self.wizard.create({'instance_id': self.store.id, 'scope': 'all', **values})
        return self.runs.browse(wizard.action_preview()['res_id'])

    def tick(self, minutes=0):
        self.now = self.start + timedelta(minutes=minutes)
        self.env['shopify.price.update'].sudo()._cron_process()

    def _shared_sku(self):
        sku = 'TWE02N001'
        product = self.products[0]
        product.write({'default_code': sku, 'list_price': 279})
        self.mappings[:2].shopify_template_id.write({'product_tmpl_id': product.product_tmpl_id.id})
        self.mappings[:2].write({'default_code': sku, 'product_id': product.id})
        for key in ('1', '2'):
            self.nodes[key]['sku'] = sku
        self.prices.update({'1': '279.00', '2': '269.00'})
        return sku

    def test_shared_sku_watches_each_listing(self):
        sku = self._shared_sku()
        self.nodes['2']['product']['status'] = 'DRAFT'
        run = self.preview(scope='sku', skus=sku + '\n' + sku, timing='changes', scheduled_at=self.start)
        self.assertEqual((run.pending_count, run.issue_count), (2, 0))
        self.assertEqual({line.variant_ref: line.previous for line in run.line_ids}, {'1': 279, '2': 269})
        self.assertFalse(self.writes)
        run.action_confirm()
        self.tick()
        self.assertFalse(self.writes)
        self.products[0].list_price = 299
        self.tick(1)
        self.assertEqual((run.done_count, run.issue_count), (2, 0))
        self.assertEqual(self.prices, {'1': '299.0', '2': '299.0', '3': '105.00'})
        self.assertEqual(len(self.writes), 2)

    def test_archived_version_does_not_block_unlisted_version(self):
        sku = self._shared_sku()
        self.nodes['1']['product']['status'] = 'ARCHIVED'
        self.nodes['2']['product']['status'] = 'UNLISTED'
        run = self.preview(scope='sku', skus=sku)
        self.assertEqual((run.pending_count, run.issue_count), (1, 1))
        run.action_confirm()
        self.tick()
        self.assertEqual(run.done_count, 1)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0]['variants'][0]['id'], api.gid('ProductVariant', 2))

    def test_shared_sku_variants_under_one_shopify_product(self):
        sku = self._shared_sku()
        self.mappings[1].shopify_template_id = self.mappings[0].shopify_template_id
        self.nodes['2']['product'] = self.nodes['1']['product']
        self.prices['1'] = '259.00'
        run = self.preview(scope='sku', skus=sku)
        run.action_confirm()
        self.tick()
        self.assertEqual(run.done_count, 2)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual({item['id'] for item in self.writes[0]['variants']},
                         {api.gid('ProductVariant', 1), api.gid('ProductVariant', 2)})

    def test_shared_sku_class_skips_only_unchanged_listing(self):
        self._shared_sku()
        run = self.preview(scope='class', category_ids=[Command.set(self.parent.ids)])
        self.assertEqual((run.pending_count, run.skipped_count, run.issue_count), (1, 1, 0))
        run.action_confirm()
        self.tick()
        self.assertEqual(self.writes, [{'productId': api.gid('Product', 12), 'variants': [
            {'id': api.gid('ProductVariant', 2), 'price': '279.0'}]}])

    def test_shared_sku_all_blocks_only_drifted_listing(self):
        self._shared_sku()
        self.prices.update({'1': '259.00', '3': '100.00'})
        run = self.preview()
        run.action_confirm()
        self.prices['1'] = '249.00'
        self.tick()
        self.assertEqual((run.done_count, run.issue_count, run.skipped_count), (1, 1, 1))
        self.assertEqual(self.prices['1'], '249.00')
        self.assertEqual(self.prices['2'], '279.0')

    def test_same_remote_variant_twice_remains_blocked(self):
        sku = self._shared_sku()
        self.mappings[1].variant_id = '1'
        run = self.preview(scope='sku', skus=sku)
        self.assertEqual((run.pending_count, run.issue_count), (0, 2))
        self.assertTrue(all('variant ID' in line.reason for line in run.line_ids))
        self.post.assert_not_called()

    def test_sku_with_conflicting_odoo_products_remains_blocked(self):
        self.products[1].default_code = 'A'
        self.mappings[1].default_code = 'A'
        run = self.preview(scope='sku', skus='A')
        self.assertEqual((run.pending_count, run.issue_count), (0, 2))
        self.assertTrue(all('Odoo product' in line.reason for line in run.line_ids))
        self.post.assert_not_called()

    def test_preview_sku_is_read_only_and_applies_only_price(self):
        run = self.preview(scope='sku', skus=' A , A\nB\nMISSING ')
        self.assertEqual(run.state, 'ready')
        self.assertEqual((run.pending_count, run.skipped_count, run.issue_count), (1, 1, 1))
        self.tick(-15)
        self.assertEqual(self.writes, [])
        run.action_confirm()
        with self.assertRaises(UserError):
            run.action_confirm()
        self.tick()
        self.assertEqual(self.writes, [{'productId': api.gid('Product', 11), 'variants': [
            {'id': api.gid('ProductVariant', 1), 'price': '100.0'}]}])
        self.assertEqual(run.state, 'issues')
        self.assertEqual(run.done_count, 1)
        self.assertEqual(self.products.mapped('list_price'), [100, 100, 100])

    def test_midnight_watch_late_change_unchanged_drift_and_end(self):
        run = self.preview(scope='class', category_ids=[Command.set(self.parent.ids)],
                           timing='changes', scheduled_at=self.start)
        self.assertEqual(set(run.line_ids.mapped('sku')), {'A', 'B'})
        self.assertEqual(run.pending_count, 2)
        self.assertIn('2027-01-01 00:00', run.store_time)
        run.action_confirm()
        self.tick(-1)
        self.assertEqual(run.state, 'queued')
        self.tick()
        self.assertEqual(run.state, 'running')
        self.assertFalse(self.writes)
        self.products[1].list_price = 123.45
        self.products[2].list_price = 150
        self.tick(4)
        self.assertEqual(self.prices, {'1': '99.00', '2': '123.45', '3': '105.00'})
        self.products[1].list_price = 200
        self.tick(5)
        self.tick(60)
        self.assertEqual(run.state, 'done')
        self.assertEqual((run.done_count, run.skipped_count), (1, 1))
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(run.approved_by, self.manager)

    def test_watch_only_changed_positive_sales_prices(self):
        run = self.preview(timing='changes', scheduled_at=self.start)
        run.action_confirm()
        self.products[0].list_price = 0
        self.products[1].list_price = 130
        self.products[2].list_price = 105
        self.tick()
        self.assertEqual(self.prices, {'1': '99.00', '2': '130.0', '3': '105.00'})
        self.assertEqual((run.done_count, run.issue_count, run.skipped_count), (1, 1, 1))

    def test_drift_and_relink_are_blocked(self):
        run = self.preview(timing='scheduled', scheduled_at=self.start)
        run.action_confirm()
        self.prices['1'] = '97'
        self.mappings[2].product_id = self.products[1]
        self.tick()
        self.assertEqual(run.issue_count, 2)
        self.assertFalse(self.writes)

    def test_frozen_amount_never_recalculated(self):
        run = self.preview(timing='scheduled', scheduled_at=self.start)
        run.action_confirm()
        self.products[0].list_price = 175
        self.tick(-5)
        self.assertFalse(self.writes)
        self.tick()
        self.assertEqual((run.issue_count, run.done_count), (1, 1))
        self.assertEqual(self.prices['1'], '99.00')

    def test_cancel_after_approval_and_missed_start(self):
        run = self.preview(timing='changes', scheduled_at=self.start)
        second = self.preview(timing='scheduled', scheduled_at=self.start)
        run.action_confirm()
        run.action_cancel()
        self.products.list_price = 245
        self.tick(3)
        with self.assertRaises(UserError):
            second.action_confirm()
        self.assertFalse(self.writes)

    def test_empty_filters_and_ineligible_variants(self):
        with self.assertRaises(UserError):
            self.preview(scope='sku', skus=' ,\n')
        with self.assertRaises(UserError):
            self.preview(scope='class')
        self.nodes['1']['sku'] = 'DIFFERENT'
        self.nodes['2']['product']['status'] = 'ARCHIVED'
        self.nodes['3'] = None
        run = self.preview()
        self.assertEqual(run.issue_count, 3)
        with self.assertRaises(UserError):
            run.action_confirm()
        self.assertFalse(self.writes)

    def test_wrong_currency_and_changed_store(self):
        self.store_data['currencyCode'] = 'OTHER'
        run = self.preview()
        self.assertEqual(run.state, 'failed')
        self.store_data['currencyCode'] = self.env.company.currency_id.name
        run = self.preview()
        run.action_confirm()
        self.store_data['id'] = 'gid://shopify/Shop/200'
        self.tick()
        self.assertEqual(run.state, 'failed')
        self.assertFalse(self.writes)

    def test_retry_after_ambiguous_write_reads_before_replay(self):
        run = self.preview(scope='sku', skus='A')
        run.action_confirm()
        def lost_reply(*args, **kwargs):
            response = self._http(*args, **kwargs)
            if kwargs['json']['query'] == api.WRITE_PRICES:
                raise api.requests.Timeout()
            return response
        self.post.side_effect = lost_reply
        self.tick()
        self.assertEqual(run.attempts, 1)
        self.tick(1)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(run.state, 'done')

    def test_large_previews_require_approval_and_batches_resume(self):
        with patch.object(updates, 'READ_SIZE', 1), patch.object(updates, 'PRODUCTS_PER_BATCH', 1):
            run = self.preview()
            self.assertEqual(run.state, 'preparing')
            with self.assertRaises(UserError):
                run.action_confirm()
            self.tick()
            self.tick()
            self.assertEqual(run.state, 'ready')
            self.assertFalse(self.writes)
            run.action_confirm()
            self.tick()
            self.assertEqual(run.done_count, 1)
            self.tick()
            self.assertEqual(run.done_count, 2)
            self.assertEqual(run.state, 'done')

    def test_manager_only_immutable_snapshot(self):
        run = self.preview()
        with self.assertRaises(AccessError):
            run.line_ids[0].write({'target': 1})
        with self.assertRaises(AccessError):
            run.write({'state': 'queued'})
        user = new_test_user(self.env, login='price_reader', groups='shopify_ept.group_shopify_ept')
        with self.assertRaises(AccessError):
            run.with_user(user).action_confirm()
        with self.assertRaises(AccessError):
            self.wizard.with_user(user).create({'instance_id': self.store.id, 'scope': 'all'})
        self.assertFalse(self.writes)

    def test_wizard_midnight_and_variant_shortcut(self):
        form = Form(self.wizard)
        form.instance_id = self.store.with_user(self.manager)
        form.timing = 'changes'
        self.assertEqual(form.scheduled_at, self.start)
        shortcut = self.mappings[:2].with_user(self.manager).action_preview_selected_prices()
        self.assertEqual(shortcut['context']['default_skus'], 'A\nB')

    def test_installed_cron_starts_only_at_scheduled_time(self):
        run = self.preview(scope='sku', skus='A', timing='changes', scheduled_at=self.start)
        run.action_confirm()
        self.products[0].list_price = 139.99
        cron = self.env.ref('shopify_ept.ir_cron_shopify_price_updates')
        cron.method_direct_trigger()
        self.assertFalse(self.writes)
        self.now = self.start
        cron.method_direct_trigger()
        self.assertEqual(self.prices['1'], '139.99')
        self.assertEqual(run.state, 'done')

    def test_missed_watch_does_not_push_late(self):
        run = self.preview(timing='changes', scheduled_at=self.start)
        run.action_confirm()
        self.products[0].list_price = 120
        self.tick(65)
        self.assertEqual(run.state, 'failed')
        self.assertFalse(self.writes)

    def test_single_sku_does_not_touch_sibling_variants(self):
        self.mappings[1].shopify_template_id = self.mappings[0].shopify_template_id
        self.nodes['2']['product'] = self.nodes['1']['product']
        self.prices['2'] = '88'
        run = self.preview(scope='sku', skus='A')
        run.action_confirm()
        self.tick()
        self.assertEqual(self.prices['2'], '88')
        self.assertEqual(len(self.writes[0]['variants']), 1)

    def test_shopify_rejection_is_not_success(self):
        run = self.preview(scope='sku', skus='A')
        run.action_confirm()
        def reject(*args, **kwargs):
            if kwargs['json']['query'] == api.WRITE_PRICES:
                return Mock(status_code=200, **{'json.return_value': {'data': {'productVariantsBulkUpdate': {
                    'productVariants': [], 'userErrors': [{'message': 'Invalid price'}]}}}})
            return self._http(*args, **kwargs)
        self.post.side_effect = reject
        self.tick()
        self.assertEqual(run.state, 'issues')
        self.assertEqual(run.line_ids.reason, 'Invalid price')
        self.assertFalse(run.done_count)

    def test_throttled_preview_cannot_publish(self):
        self.post.side_effect = None
        self.post.return_value = Mock(status_code=429)
        run = self.preview()
        self.assertEqual(run.attempts, 1)
        with self.assertRaises(UserError):
            run.action_confirm()
        self.post.side_effect = self._http
        self.tick()
        self.assertEqual(run.state, 'ready')
        self.assertFalse(self.writes)
