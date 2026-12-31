"""Reviewed price updates, processed in bounded Odoo cron transactions."""
from collections import defaultdict
import re
from datetime import timedelta

import pytz

from odoo import api, fields, models, _
from odoo.exceptions import UserError

from .shopify_price_api import PriceClient, PriceError, TemporaryPriceError, gid, money


SCOPES = [('sku', 'By SKU'), ('class', 'By product class'), ('all', 'All mapped Shopify products')]
TIMINGS = [
    ('now', 'Push previewed prices after approval'),
    ('scheduled', 'Schedule previewed prices'),
    ('changes', 'Schedule new Sales Prices as they change'),
]
READ_SIZE = 100
PRODUCTS_PER_BATCH = 12
ACTIVE_STATES = ('preparing', 'queued', 'running')
PENDING_STATES = ('checking', 'waiting', 'change')


def local_time(value, zone):
    if zone not in pytz.all_timezones_set:
        zone = 'UTC'
    localized = pytz.utc.localize(value).astimezone(pytz.timezone(zone))
    return '%s (%s)' % (localized.strftime('%Y-%m-%d %H:%M %Z'), zone)


class ShopifyPriceVariant(models.Model):
    _inherit = 'shopify.product.product.ept'

    def _price_mapping_valid(self, instance):
        self.ensure_one()
        template, product = self.shopify_template_id, self.product_id
        company = instance.shopify_company_id
        return (
            self.active and self.exported_in_shopify and self.shopify_instance_id == instance
            and template.active and template.exported_in_shopify and template.shopify_instance_id == instance
            and product.active and product.product_tmpl_id.active
            and (not product.company_id or product.company_id == company)
            and product.currency_id == company.currency_id
            and self.default_code == product.default_code
        )

    def action_preview_selected_prices(self):
        self.check_access('read')
        stores = self.shopify_instance_id
        if len(stores) != 1 or any(
                not m.exported_in_shopify or not m.default_code or re.search(r'[,;\t\n\r]', m.default_code)
                or m.default_code.strip() != m.default_code for m in self):
            raise UserError(_('Select mapped variants with individual SKUs from one store.'))
        action = self.env['ir.actions.actions']._for_xml_id('shopify_ept.action_shopify_price_update_wizard')
        action['context'] = {'default_instance_id': stores.id, 'default_scope': 'sku',
                             'default_skus': '\n'.join(self.mapped('default_code'))}
        return action


class ShopifyPriceUpdate(models.Model):
    _name = 'shopify.price.update'
    _description = 'Shopify price update'
    _order = 'id desc'
    _rec_name = 'instance_id'

    instance_id = fields.Many2one('shopify.instance.ept', required=True, ondelete='restrict', string='Shopify store')
    company_id = fields.Many2one('res.company', required=True, index=True)
    currency_id = fields.Many2one('res.currency', required=True)
    scope = fields.Selection(SCOPES, required=True)
    skus = fields.Text('Shopify SKUs')
    category_ids = fields.Many2many('product.category', string='Product classes')
    timing = fields.Selection(TIMINGS, required=True)
    scheduled_at = fields.Datetime('Start at')
    window_minutes = fields.Integer('Watch for (minutes)')
    store_ref = fields.Char()
    store_zone = fields.Char()
    store_time = fields.Char(compute='_compute_store_time', string='Store time')
    requested_by = fields.Many2one('res.users', required=True)
    approved_by = fields.Many2one('res.users')
    approved_at = fields.Datetime()
    next_check = fields.Datetime(index=True)
    next_scan = fields.Datetime()
    attempts = fields.Integer()
    message = fields.Text()
    state = fields.Selection([
        ('preparing', 'Preparing preview'), ('ready', 'Review'), ('queued', 'Queued'),
        ('running', 'Running'), ('done', 'Complete'), ('issues', 'Complete with issues'),
        ('failed', 'Failed'), ('cancelled', 'Cancelled'),
    ], default='preparing', required=True, index=True)
    line_ids = fields.One2many('shopify.price.update.line', 'run_id', string='Price details')
    total_count = fields.Integer(compute='_compute_counts', string='Variants')
    pending_count = fields.Integer(compute='_compute_counts', string='Pending')
    done_count = fields.Integer(compute='_compute_counts', string='Updated')
    skipped_count = fields.Integer(compute='_compute_counts', string='Unchanged')
    issue_count = fields.Integer(compute='_compute_counts', string='Blocked / failed')

    @api.depends('scheduled_at', 'store_zone', 'window_minutes')
    def _compute_store_time(self):
        for run in self:
            start = run.scheduled_at
            run.store_time = local_time(start, run.store_zone) if start and run.store_zone else False
            if run.store_time and run.window_minutes:
                run.store_time += ' → ' + local_time(start + timedelta(minutes=run.window_minutes), run.store_zone)

    @api.depends('line_ids.state')
    def _compute_counts(self):
        counts = defaultdict(lambda: defaultdict(int))
        for run, state, count in self.env['shopify.price.update.line']._read_group(
                [('run_id', 'in', self.ids)], ['run_id', 'state'], ['__count']):
            counts[run.id][state] = count
        for run in self:
            values = counts[run.id]
            run.total_count = sum(values.values())
            run.pending_count = sum(values[s] for s in PENDING_STATES)
            run.done_count = values['done']
            run.skipped_count = values['unchanged']
            run.issue_count = values['blocked'] + values['failed']

    def _open_form(self):
        return {'type': 'ir.actions.act_window', 'name': _('Shopify price update'),
                'res_model': self._name, 'view_mode': 'form', 'res_id': self.id, 'target': 'current'}

    def action_refresh(self):
        self.ensure_one()
        self.check_access('read')
        return self._open_form()

    def action_new_preview(self):
        self.ensure_one()
        self.check_access('read')
        action = self.env['ir.actions.actions']._for_xml_id('shopify_ept.action_shopify_price_update_wizard')
        action['context'] = {
            'default_instance_id': self.instance_id.id, 'default_scope': self.scope,
            'default_skus': self.skus, 'default_category_ids': self.category_ids.ids,
            'default_timing': self.timing, 'default_window_minutes': self.window_minutes or 60,
            'default_scheduled_at': (
                self.scheduled_at if self.scheduled_at and self.scheduled_at > fields.Datetime.now() else False),
        }
        return action

    def _lock(self):
        self.ensure_one()
        self.env.cr.execute("SELECT id FROM shopify_price_update WHERE id = %s FOR UPDATE SKIP LOCKED", [self.id])
        if not self.env.cr.fetchone():
            return False
        self.invalidate_recordset()
        return True

    def _lock_for_action(self):
        self.ensure_one()
        self.check_access('read')  # Managers only. Run and line ACLs are otherwise read-only.
        if not self._lock():
            raise UserError(_('This update is processing a batch. Refresh and try again.'))

    def _wake_worker(self, at=None):
        cron = self.env.ref('shopify_ept.ir_cron_shopify_price_updates').sudo()
        if not cron.active:
            raise UserError(_('Enable the Shopify price update scheduled action before continuing.'))
        cron._trigger(at=at)

    def action_confirm(self):
        self._lock_for_action()
        if self.state != 'ready' or not self.pending_count or not self.store_ref:
            raise UserError(_('Only a completed preview with eligible variants can be approved.'))
        now = fields.Datetime.now()
        if self.timing != 'now' and (not self.scheduled_at or self.scheduled_at <= now):
            raise UserError(_('The start time has passed. Create a new preview.'))
        start = self.scheduled_at or now
        self.sudo().write({'state': 'queued', 'approved_by': self.env.uid, 'approved_at': now,
                           'next_check': start, 'next_scan': start, 'message': False})
        self._wake_worker(start)
        return self._open_form()

    def action_cancel(self):
        self._lock_for_action()
        if self.state not in (*ACTIVE_STATES, 'ready'):
            raise UserError(_('This update has already finished.'))
        self.sudo()._lines(PENDING_STATES).write({'state': 'cancelled'})
        self.sudo().write({'state': 'cancelled', 'next_check': False, 'message': False})
        return self._open_form()

    def _lines(self, states, limit=None):
        return self.env['shopify.price.update.line'].search(
            [('run_id', '=', self.id), ('state', 'in', states)], order='product_ref, id', limit=limit)

    @api.model
    def _cron_process(self):
        """Odoo commits each batch and immediately continues while more work is due."""
        def due():
            return [('state', 'in', ACTIVE_STATES), ('next_check', '<=', fields.Datetime.now())]

        run = self.search(due(), order='next_check, id', limit=1)
        if run and run._lock() and run.state in ACTIVE_STATES and run.next_check <= fields.Datetime.now():
            run.with_company(run.company_id)._process_batch()
            self.env['ir.cron']._notify_progress(done=1, remaining=self.search_count(due(), limit=1))

    def _process_batch(self):
        self.ensure_one()
        now = fields.Datetime.now()
        if self.state not in ACTIVE_STATES or self.next_check > now:
            return
        try:
            if (not self.instance_id.active or self.instance_id.shopify_company_id != self.company_id
                    or self.company_id.currency_id != self.currency_id):
                raise PriceError(_('The Shopify store, company or currency changed.'))
            if self.state == 'preparing':
                self._prepare_batch()
            elif self.approved_at and self.approved_by and (self.timing == 'now' or
                    (self.scheduled_at and self.scheduled_at <= now)):
                self._apply_batch(now)
            else:
                raise PriceError(_('Missing approval or invalid start time.'))
            if self.attempts:
                self.write({'attempts': 0, 'message': False})
        except PriceError as error:
            if isinstance(error, TemporaryPriceError) and self.attempts < 3:
                self.write({'attempts': self.attempts + 1, 'message': str(error),
                            'next_check': now + timedelta(minutes=2 ** self.attempts)})
            else:
                self._lines(PENDING_STATES).write({'state': 'failed', 'reason': str(error)})
                self.write({'state': 'failed', 'message': str(error), 'next_check': False})

    def _read_prices(self, client, lines):
        shop, nodes = client.read(lines.mapped('variant_ref'))
        if shop.get('currencyCode') != self.currency_id.name:
            raise PriceError(_('Shopify and Odoo currencies differ. No conversion is performed.'))
        if not self.store_ref and self.state == 'preparing':
            self.write({'store_ref': shop['id'], 'store_zone': shop.get('ianaTimezone')})
        if self.store_ref != shop['id']:
            raise PriceError(_('The Shopify store has changed since preview.'))
        return nodes

    def _prepare_batch(self):
        lines = self._lines(['checking'], READ_SIZE)
        if lines:
            nodes = self._read_prices(PriceClient(self.instance_id), lines)
            for line in lines:
                try:
                    current = line._current_price(nodes)
                except PriceError as error:
                    line.write({'state': 'blocked', 'reason': str(error)})
                    continue
                values = {'previous': float(current), 'has_previous': True}
                if self.timing == 'changes':
                    values['state'] = 'waiting'
                else:
                    values.update(target=line.baseline,
                                  state='unchanged' if current == money(line.baseline) else 'change')
                line.write(values)
        if not self._lines(['checking'], 1):
            self.write({'state': 'ready', 'next_check': False})
        else:
            self.next_check = fields.Datetime.now()

    def _scan_sales_prices(self, now):
        """Watch the frozen set only. Never backfill pre-existing differences."""
        end = self.scheduled_at + timedelta(minutes=self.window_minutes)
        if now >= end:
            if self.next_scan == self.scheduled_at:
                raise PriceError(_('The worker missed the entire watch period. Create a new preview.'))
            self._lines(['waiting']).write({'state': 'unchanged', 'reason': _('No change detected in the watch period.')})
            return
        if now < self.next_scan:
            return
        changes = defaultdict(list)
        for line in self._lines(['waiting']):
            price = self.currency_id.round(line.product_id.lst_price)
            if price <= 0:
                line.write({'state': 'blocked', 'reason': _('Missing or nonpositive Sales Price.')})
            elif money(price) != money(line.baseline):
                changes[price].append(line.id)
        for price, line_ids in changes.items():
            self.env['shopify.price.update.line'].browse(line_ids).write({'state': 'change', 'target': price})
        self.next_scan = min(end, now + timedelta(minutes=1))

    def _apply_batch(self, now):
        if self.state == 'queued':
            self.state = 'running'
        if self.timing == 'changes':
            self._scan_sales_prices(now)
        lines = self._lines(['change'], READ_SIZE)
        if lines:
            product_refs = list(dict.fromkeys(lines.mapped('product_ref')))[:PRODUCTS_PER_BATCH]
            self._send_prices(lines.filtered(lambda line: line.product_ref in product_refs))
        if self._lines(['change'], 1):
            self.next_check = fields.Datetime.now()
        elif self._lines(['waiting'], 1):
            self.next_check = self.next_scan
        else:
            self.write({'state': 'issues' if self._lines(['blocked', 'failed'], 1) else 'done',
                        'next_check': False})

    def _send_prices(self, lines):
        client = PriceClient(self.instance_id)
        nodes = self._read_prices(client, lines)
        by_product = defaultdict(dict)
        for line in lines:
            try:
                line._check_target()
                current = line._current_price(nodes)
                if current == money(line.target):
                    line.write({'state': 'unchanged', 'reason': _('Shopify already has this price.')})
                elif current != money(line.previous):
                    raise PriceError(_('Shopify price changed since preview. Review again.'))
                else:
                    by_product[line.product_ref][line.variant_ref] = line.target
            except PriceError as error:
                line.write({'state': 'blocked', 'reason': str(error)})
        for product_ref, prices in by_product.items():
            group = lines.filtered(lambda line: line.product_ref == product_ref and line.variant_ref in prices)
            try:
                client.write(product_ref, prices)
            except TemporaryPriceError:
                raise  # Next attempt rechecks Shopify before writing.
            except PriceError as error:
                group.write({'state': 'failed', 'reason': str(error)})
            else:
                group.write({'state': 'done', 'applied_at': fields.Datetime.now()})


class ShopifyPriceUpdateLine(models.Model):
    _name = 'shopify.price.update.line'
    _description = 'Shopify price update variant'
    _order = 'id'
    _rec_name = 'sku'

    run_id = fields.Many2one('shopify.price.update', required=True, ondelete='cascade', index=True)
    currency_id = fields.Many2one(related='run_id.currency_id')
    mapping_id = fields.Many2one('shopify.product.product.ept', ondelete='set null')
    product_id = fields.Many2one('product.product', ondelete='set null')
    category_id = fields.Many2one('product.category', string='Product class', ondelete='set null')
    sku = fields.Char('SKU')
    variant_ref = fields.Char('Shopify variant ID')
    product_ref = fields.Char('Shopify product ID')
    baseline = fields.Monetary('Odoo price', help='Sales Price at preview, including variant extras.')
    previous = fields.Monetary('Shopify price', help='Shopify selling price at preview.')
    has_previous = fields.Boolean()
    target = fields.Monetary('New price')
    applied_at = fields.Datetime()
    reason = fields.Char()
    state = fields.Selection([
        ('checking', 'Checking'), ('waiting', 'Watch for change'), ('change', 'To update'),
        ('unchanged', 'Unchanged'), ('blocked', 'Blocked'), ('done', 'Updated'),
        ('failed', 'Failed'), ('cancelled', 'Cancelled'),
    ], required=True, index=True)

    def _current_price(self, nodes):
        node = nodes.get(gid('ProductVariant', self.variant_ref)) or {}
        product = node.get('product') or {}
        if (node.get('sku') != self.sku or product.get('id') != gid('Product', self.product_ref)
                or product.get('status') not in ('ACTIVE', 'DRAFT', 'UNLISTED')):
            raise PriceError(_('Shopify variant is missing, archived, or its SKU or product differs.'))
        return money(node.get('price'))

    def _check_target(self):
        mapping = self.mapping_id
        if (not mapping or not self.product_id or not mapping._price_mapping_valid(self.run_id.instance_id)
                or mapping.product_id != self.product_id or self.product_id.categ_id != self.category_id
                or mapping.variant_id != self.variant_ref or mapping.default_code != self.sku
                or mapping.shopify_template_id.shopify_tmpl_id != self.product_ref):
            raise PriceError(_('Odoo mapping or product class changed since preview.'))
        price = self.currency_id.round(self.product_id.lst_price)
        if price <= 0 or money(price) != money(self.target):
            raise PriceError(_('Odoo Sales Price changed again. Review the new amount.'))
