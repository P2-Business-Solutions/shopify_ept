"""Scope selection. Creating a preview never authorizes a Shopify write."""
import re
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta

import pytz

from odoo import api, fields, models, _
from odoo.exceptions import UserError

from ..models.shopify_price_api import gid, PriceError
from ..models.shopify_price_update import SCOPES, TIMINGS, READ_SIZE, local_time


class ShopifyPriceUpdateWizard(models.TransientModel):
    _name = 'shopify.price.update.wizard'
    _description = 'Preview Shopify price updates'

    instance_id = fields.Many2one('shopify.instance.ept', required=True, string='Shopify store')
    scope = fields.Selection(SCOPES, required=True, default='sku')
    skus = fields.Text('Shopify SKUs')
    category_ids = fields.Many2many('product.category', string='Product classes')
    timing = fields.Selection(TIMINGS, required=True, default='now')
    scheduled_at = fields.Datetime('Start at')
    window_minutes = fields.Integer('Watch for (minutes)', default=60)
    time_hint = fields.Char(compute='_compute_time_hint')

    @api.onchange('instance_id', 'timing')
    def _onchange_midnight(self):
        if self.timing == 'now':
            self.scheduled_at = False
        elif self.instance_id and not self.scheduled_at:
            zone = self.instance_id.shopify_store_time_zone or self.env.user.tz or 'UTC'
            if zone in pytz.all_timezones_set:
                tz = pytz.timezone(zone)
                tomorrow = pytz.utc.localize(fields.Datetime.now()).astimezone(tz).date() + timedelta(days=1)
                self.scheduled_at = tz.localize(datetime.combine(tomorrow, time.min)).astimezone(
                    pytz.utc).replace(tzinfo=None)

    @api.depends('scheduled_at', 'instance_id.shopify_store_time_zone')
    @api.depends_context('tz')
    def _compute_time_hint(self):
        for wizard in self:
            user_zone = self.env.context.get('tz') or self.env.user.tz or 'UTC'
            store_zone = wizard.instance_id.shopify_store_time_zone
            hint = _('Enter the time in %s.', user_zone)
            if store_zone and wizard.scheduled_at:
                hint += ' ' + _('Store time is %s.', local_time(wizard.scheduled_at, store_zone))
            wizard.time_hint = hint

    def _preview_lines(self):
        domain = [('shopify_instance_id', '=', self.instance_id.id), ('exported_in_shopify', '=', True)]
        requested = set()
        if self.scope == 'sku':
            requested = {s.strip() for s in re.split(r'[,;\n\r\t]', self.skus or '') if s.strip()}
            if not requested:
                raise UserError(_('Enter at least one Shopify SKU.'))
            domain.append(('default_code', 'in', sorted(requested)))
        elif self.scope == 'class':
            if not self.category_ids:
                raise UserError(_('Select at least one Odoo product category.'))
            domain.append(('product_id.categ_id', 'child_of', self.category_ids.ids))
        elif self.scope != 'all':
            raise UserError(_('Select a scope.'))

        variants = self.env['shopify.product.product.ept'].search(domain, order='shopify_template_id, id')
        if not variants:
            raise UserError(_('No active Shopify variant mappings matched this selection.'))
        # A SKU can be sold on several listings. The variant ID identifies the
        # Shopify destination, while the Odoo product identifies the price source.
        products_by_sku = defaultdict(set)
        for mapping in variants:
            products_by_sku[mapping.default_code].add(mapping.product_id.id)
        id_counts = Counter(variants.mapped('variant_id'))
        rows = []
        for mapping in variants:
            product = mapping.product_id
            template = mapping.shopify_template_id
            sku = mapping.default_code
            issue = False
            try:
                gid('ProductVariant', mapping.variant_id)
                gid('Product', template.shopify_tmpl_id)
            except PriceError as error:
                issue = str(error)
            if not issue and not (sku or '').strip():
                issue = _('Shopify SKU is missing.')
            if not issue and id_counts[mapping.variant_id] > 1:
                issue = _('Multiple mappings use Shopify variant ID %s.', mapping.variant_id)
            if not issue and len(products_by_sku[sku]) > 1:
                issue = _('SKU %s is linked to more than one Odoo product.', sku)
            if not issue and not mapping._price_mapping_valid(self.instance_id):
                issue = _('Inactive, inconsistent or mismatched product mapping.')
            amount = self.instance_id.shopify_company_id.currency_id.round(product.lst_price)
            if not issue and amount <= 0:
                issue = _('Odoo Sales Price must be positive.')
            rows.append({
                'sku': sku, 'mapping_id': mapping.id, 'product_id': product.id,
                'category_id': product.categ_id.id, 'variant_ref': mapping.variant_id,
                'product_ref': template.shopify_tmpl_id, 'baseline': amount,
                'state': 'blocked' if issue else 'checking', 'reason': issue,
            })
        for sku in sorted(requested.difference(products_by_sku)):
            rows.append({'sku': sku, 'state': 'blocked', 'reason': _('No active mapping in this store.')})
        return rows

    def action_preview(self):
        self.ensure_one()
        self.check_access('read')
        self.instance_id.check_access('read')
        company = self.instance_id.shopify_company_id
        if not self.instance_id.active or company not in self.env.companies:
            raise UserError(_('Choose an active store in an allowed company.'))
        if self.timing != 'now' and (not self.scheduled_at or self.scheduled_at <= fields.Datetime.now()):
            raise UserError(_('Choose a future start time.'))
        if self.timing == 'changes' and not 1 <= self.window_minutes <= 1440:
            raise UserError(_('Choose a watch period between 1 minute and 24 hours.'))

        # Keep caller-supplied UoM and default_* context out of the price snapshot.
        wizard = self.with_context({}, allowed_company_ids=[company.id], lang=self.env.lang)
        rows = wizard._preview_lines()
        run = wizard.env['shopify.price.update'].sudo().create({
            'instance_id': self.instance_id.id, 'company_id': company.id,
            'currency_id': company.currency_id.id, 'scope': self.scope,
            'category_ids': [fields.Command.set(self.category_ids.ids)] if self.scope == 'class' else [],
            'skus': self.skus if self.scope == 'sku' else False,
            'timing': self.timing, 'scheduled_at': self.scheduled_at if self.timing != 'now' else False,
            'window_minutes': self.window_minutes if self.timing == 'changes' else 0,
            'requested_by': self.env.uid, 'next_check': fields.Datetime.now(),
        })
        run.env['shopify.price.update.line'].create([dict(row, run_id=run.id) for row in rows])
        if len(rows) <= READ_SIZE:
            run._process_batch()
        if run.state == 'preparing':
            run._wake_worker()
        return run._open_form()
