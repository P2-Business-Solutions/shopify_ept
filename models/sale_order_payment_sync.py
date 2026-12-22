"""Shopify cash history drives payments; invoices drive revenue and tax."""
import logging

from odoo import Command, fields, models, _
from odoo.exceptions import UserError
from .. import shopify
from ..shopify.pyactiveresource.connection import Error as ShopifyError
from .shopify_payment_plan import cash_events, invoice_mode, prove_net_refunds, prove_cancelled_cash, prove_archived_refund_cash, prove_prepayment_cash, fingerprint, component_money, money
from .shopify_order_utils import is_archived_refunded_shopify_order, is_cancelled_shopify_order
from .shopify_refund_plan import prove_final_net_invoice, refund_components
from .shopify_repair_error import ShopifyRepairBlocked

_logger = logging.getLogger(__name__)


class SaleOrderPaymentSync(models.Model):
    _inherit = 'sale.order'

    shopify_payment_sync_revision = fields.Integer(copy=False, readonly=True)
    shopify_payment_audit_ids = fields.One2many('shopify.payment.audit.ept', 'order_id', readonly=True)

    def _lock_shopify_cash(self):
        self.ensure_one()
        self.check_access('write')
        self.flush_recordset()
        self.env.cr.execute('SELECT id FROM sale_order WHERE id = %s FOR UPDATE', [self.id])
        self.invalidate_recordset()

    def _shopify_cash_source(self):
        """Always fetch complete history, never rely on a single webhook page."""
        self.ensure_one()
        if not self.shopify_instance_id or not self.shopify_order_id:
            raise UserError(_('This order is not linked to Shopify.'))
        self.shopify_instance_id.connect_in_shopify()
        try:
            payload = shopify.Order.find(self.shopify_order_id).to_dict()
            result = shopify.Transaction.find(order_id=self.shopify_order_id, limit=250)
            rows = self.env['shopify.payout.report.ept'].shopify_list_all_transactions(result)
        except ShopifyError as error:
            raise UserError(_('Could not read complete Shopify cash history. Check the connection and retry.')) from error
        if str(payload.get('id')) != self.shopify_order_id:
            raise UserError(_('Shopify returned another order.'))
        return payload, [row.to_dict() for row in rows]

    def _shopify_event_method(self, event):
        """Use recording-only manual methods; never send a payment to a provider."""
        workflows = self.shopify_payment_ids.filtered(
            lambda row: row.payment_gateway_id.code == event['gateway']).workflow_id
        if not workflows:
            if self.shopify_payment_gateway_id.code != event['gateway']:
                raise UserError(_('Configure an unambiguous workflow for gateway %s.', event['gateway']))
            workflows = self.auto_workflow_process_id
        journals = workflows.journal_id
        if len(journals) != 1:
            raise UserError(_('Gateway %s must identify one payment journal.', event['gateway']))
        journal = journals
        if event['kind'] == 'refund' and self.shopify_instance_id.credit_note_payment_journal:
            journal = self.shopify_instance_id.credit_note_payment_journal
        direction = 'outbound' if event['kind'] == 'refund' else 'inbound'
        methods = (journal.outbound_payment_method_line_ids if direction == 'outbound'
                   else journal.inbound_payment_method_line_ids).filtered(lambda row: row.code == 'manual')
        if len(methods) != 1 or not methods.payment_account_id:
            raise UserError(_('Configure one Manual %s method with an outstanding account on %s.', direction, journal.name))
        account = methods.payment_account_id
        if (journal.company_id != self.company_id or journal.type != 'bank'
                or (journal.currency_id or self.company_id.currency_id) != self.currency_id
                or not account.reconcile or account.deprecated
                or account.account_type not in ('asset_current', 'liability_current')
                or account in (journal.default_account_id, journal.suspense_account_id)
                or self.company_id not in account.company_ids
                or (account.currency_id and account.currency_id != self.currency_id)):
            raise UserError(_('Use a same-company bank journal in the order currency and a dedicated reconcilable outstanding account.'))
        return methods

    def _shopify_refund_documents(self, payload, events, invoices, credits, mode, embedded_ids=()):
        refund_events = {row['id']: row for row in events if row['kind'] == 'refund'}
        if mode == 'net':
            quantities = {}
            for line in invoices.invoice_line_ids:
                # Delivery IDs belong to Shopify shipping_lines, including free
                # shipping; they cannot prove merchandise line_items quantities.
                if line.sale_line_ids.filtered('is_delivery'):
                    continue
                key = line.sale_line_ids.shopify_line_id
                if key:
                    quantities[key] = quantities.get(key, 0) + line.quantity
            try:
                prove_net_refunds(payload, events, quantities)
            except ValueError:
                # Order edits and retroactive discounts need final-order evidence
                # as well as the gross/refund cash pair; a difference alone is insufficient.
                prove_final_net_invoice(payload, events, quantities,
                                        sum(invoices.mapped('amount_total')), self.currency_id.compare_amounts)
                tax_product = self.shopify_instance_id.tax_product_id
                exact_tax = invoices.invoice_line_ids.filtered(lambda line: line.product_id == tax_product)
                tax = sum(invoices.mapped('amount_tax')) + sum(exact_tax.mapped('price_subtotal'))
                source_tax = component_money(payload, 'current_total_tax', self.currency_id.name,
                                             payload.get('currency', self.currency_id.name))
                if self.currency_id.compare_amounts(tax, float(source_tax)):
                    raise ShopifyRepairBlocked(_('The final Shopify tax and invoice tax do not agree. Review the invoice.'), 'documents')
            return []
        prepared = []
        covered = set()
        refunded_quantities = {}
        known_credits = self.env['account.move']
        source_refund_ids = {str(refund.get('id')) for refund in payload.get('refunds', [])
                             if refund_events.keys() & {str(row.get('id')) for row in refund.get('transactions', [])}}
        if credits.filtered(lambda credit: credit.shopify_refund_id not in source_refund_ids):
            raise ShopifyRepairBlocked(_('An existing reviewed credit note has an unknown Shopify Refund ID. Correct its source link before proceeding.'), 'credit')
        for refund in payload.get('refunds', []):
            ids = {str(row.get('id')) for row in refund.get('transactions', [])} & refund_events.keys()
            if not ids:
                continue
            if covered & ids:
                raise UserError(_('A refund transaction occurs in more than one refund document.'))
            covered |= ids
            if ids & set(embedded_ids):
                if not ids <= set(embedded_ids):
                    raise UserError(_('A refund document mixes previously embedded and new cash refunds. Review its credit note manually.'))
                continue
            amount = sum(float(refund_events[key]['amount']) for key in ids)
            for item in refund.get('refund_line_items', []):
                key = str(item.get('line_item_id'))
                quantity = money(item.get('quantity'))
                refunded_quantities[key] = refunded_quantities.get(key, 0) + quantity
                original = invoices.invoice_line_ids.filtered(lambda line: line.sale_line_ids.shopify_line_id == key)
                if quantity <= 0 or (original and refunded_quantities[key] > money(sum(original.mapped('quantity')))):
                    raise UserError(_('Cumulative refunded quantities exceed the original invoice. Review the refund documents.'))
            credit = credits.filtered(lambda move: move.shopify_refund_id == str(refund.get('id')))
            if credit:
                if len(credit) != 1 or self.currency_id.compare_amounts(credit.amount_total, amount):
                    raise UserError(_('A posted credit note differs from its Shopify refund transactions.'))
                known_credits |= credit
                continue
            unlinked = self.env['account.move'].search([
                ('shopify_instance_id', '=', self.shopify_instance_id.id),
                ('company_id', '=', self.company_id.id), ('shopify_refund_id', '=', str(refund.get('id'))),
                ('move_type', '=', 'out_refund'), ('state', '!=', 'cancel'), ('id', 'not in', credits.ids),
            ])._shopify_cash_documents()
            if unlinked:
                raise UserError(_('An existing reviewed credit note identifies this refund but is not linked to this order. Review its identity and order link first.'))
            prepared.append({'values': self._shopify_credit_values(
                refund, amount, invoices, min(refund_events[key]['date'] for key in ids),
                payload.get('currency', self.currency_id.name), events), 'amount': amount})
        if covered != refund_events.keys() or credits - known_credits:
            raise UserError(_('Cash refunds and existing credit notes must each have a unique Shopify refund link.'))
        return prepared

    def _shopify_credit_values(self, refund, amount, invoices, date, shop_currency, events):
        """Build supported item/shipping refunds; verify tax and total before posting."""
        if refund.get('duties') or refund.get('refund_duties') or refund.get('additional_fees'):
            raise UserError(_('Refund adjustments, duties or additional fees need a reviewed credit note linked by Shopify Refund ID.'))
        if len(invoices) != 1:
            raise ShopifyRepairBlocked(_('Create and link the refund credit note manually when an order has multiple invoices.'), 'credit')
        invoice = invoices
        lines = []
        tax_total = 0.0
        components = []
        parts, _cash = refund_components(refund, events, self.currency_id.name, shop_currency,
                                         self.currency_id.compare_amounts)
        adjustment_total = 0.0
        component_accounts = self.env['account.account']
        for item in refund.get('refund_line_items', []):
            original = invoice.invoice_line_ids.filtered(
                lambda line: line.sale_line_ids.shopify_line_id == str(item.get('line_item_id')))
            components.append((original, float(item['quantity']),
                               float(component_money(item, 'subtotal', self.currency_id.name, shop_currency)),
                               float(component_money(item, 'total_tax', self.currency_id.name, shop_currency))))
        for shipping in refund.get('refund_shipping_lines', []):
            original = invoice.invoice_line_ids.filtered(
                lambda line: line.product_id == self.shopify_instance_id.shipping_product_id)
            subtotal = component_money(shipping, 'subtotal_amount', self.currency_id.name, shop_currency)
            if shipping.get('tax_amount_set') or 'tax_amount' in shipping:
                tax = component_money(shipping, 'tax_amount', self.currency_id.name, shop_currency)
            elif 'tax_lines' in shipping.get('shipping_line', {}) and not shipping['shipping_line']['tax_lines']:
                tax = 0
            else:
                raise UserError(_('Refunded shipping tax is not explicitly available; create a reviewed credit note.'))
            components.append((original, 1.0, float(subtotal), float(tax)))
        for original, qty, subtotal, tax in components:
            if len(original) != 1 or qty <= 0 or qty > original.quantity or subtotal < 0 or tax < 0:
                raise UserError(_('Refund components cannot be uniquely traced to the original invoice.'))
            component_accounts |= original.account_id
            if original.tax_ids:
                # Price-included taxes need the tax-inclusive base.
                included = all(original.tax_ids.mapped('price_include'))
                if any(original.tax_ids.mapped('price_include')) and not included:
                    raise UserError(_('Mixed tax-included/excluded refund taxes require a reviewed credit note.'))
                price = (subtotal + tax if included else subtotal) / qty
                computed = original.tax_ids.compute_all(price, currency=self.currency_id, quantity=qty,
                                                        product=original.product_id, partner=invoice.partner_id,
                                                        is_refund=True)
                if (self.currency_id.compare_amounts(computed['total_excluded'], subtotal)
                        or self.currency_id.compare_amounts(computed['total_included'], subtotal + tax)):
                    raise UserError(_('Shopify refund tax differs from the original invoice tax configuration.'))
            else:
                price = subtotal / qty
                tax_total += tax
            lines.append(Command.create({
                'product_id': original.product_id.id, 'name': original.name,
                'account_id': original.account_id.id, 'quantity': qty, 'price_unit': price,
                'product_uom_id': original.product_uom_id.id, 'discount': 0,
                'analytic_distribution': original.analytic_distribution,
                'tax_ids': [Command.set(original.tax_ids.ids)],
                'sale_line_ids': [Command.set(original.sale_line_ids.ids)],
            }))
        # Legacy shipping components must resolve before discrepancy adjustments
        # so mixed item/shipping accounts also require a reviewed allocation.
        for part in sorted(parts, key=lambda part: part['kind'] == 'adjustment'):
            if part['kind'] not in ('adjustment', 'shipping') or (part['kind'] == 'shipping' and refund.get('refund_shipping_lines')):
                continue
            product = (self.shopify_instance_id.shipping_product_id if part['kind'] == 'shipping'
                       else self.shopify_instance_id.refund_adjustment_product_id).with_company(self.company_id)
            account = product.property_account_income_id or product.categ_id.property_account_income_categ_id
            if self.fiscal_position_id:
                account = self.fiscal_position_id.map_account(account)
            if part['kind'] == 'adjustment' and component_accounts:
                if len(component_accounts) != 1:
                    raise ShopifyRepairBlocked(_('The refund adjustment spans multiple revenue accounts. Review and allocate the credit manually before reconciling this refund.'), 'credit')
                account = component_accounts
            if (not product or not account or account.deprecated or self.company_id not in account.company_ids
                    or account.account_type not in ('income', 'income_other')):
                raise UserError(_('Configure the Shopify refund adjustment/shipping product and its income or returns account, or link a reviewed credit note.'))
            if part['kind'] == 'shipping':
                component_accounts |= account
            subtotal, tax = float(part['subtotal']), float(part['tax'])
            adjustment_total += subtotal + tax
            tax_total += tax
            lines.append(Command.create({'product_id': product.id, 'name': 'Shopify refund %s: %s' %
                                         (part['kind'], part.get('reason', refund['id'])),
                                         'account_id': account.id, 'quantity': 1, 'price_unit': subtotal,
                                         'tax_ids': [Command.clear()]}))
        if tax_total:
            tax_product = self.shopify_instance_id.tax_product_id or self.env.ref('shopify_ept.shopify_tax_product', False)
            original_tax = invoice.invoice_line_ids.filtered(
                lambda line: line.product_id == tax_product and not line.tax_ids)
            if len(original_tax) != 1:
                raise UserError(_('The separate Shopify tax line cannot be identified on the original invoice.'))
            lines.append(Command.create({'product_id': original_tax.product_id.id, 'name': original_tax.name,
                                         'account_id': original_tax.account_id.id, 'quantity': 1,
                                         'price_unit': tax_total, 'tax_ids': [Command.clear()]}))
        if not lines or self.currency_id.compare_amounts(sum(part[2] + part[3] for part in components) + adjustment_total, amount):
            raise UserError(_('Refund items, shipping and taxes do not explain the successful cash refund.'))
        if self.company_id._get_violated_lock_dates(fields.Date.to_date(date), True, invoice.journal_id):
            raise UserError(_('The refund date is locked. A reviewed accounting correction is required.'))
        return {'move_type': 'out_refund', 'journal_id': invoice.journal_id.id,
                'company_id': self.company_id.id, 'partner_id': invoice.partner_id.id,
                'currency_id': self.currency_id.id, 'invoice_date': date, 'date': date,
                'reversed_entry_id': invoice.id, 'shopify_instance_id': self.shopify_instance_id.id,
                'shopify_refund_order_id': self.id,
                'shopify_refund_id': str(refund['id']), 'is_refund_in_shopify': True,
                'ref': 'Shopify refund %s' % refund['id'], 'invoice_line_ids': lines}

    def _shopify_payment_candidates(self, invoices, events):
        return (invoices.reconciled_payment_ids | invoices.matched_payment_ids
                | self.env['account.payment'].search([
                    '|', ('shopify_cash_order_id', '=', self.id),
                    '&', ('shopify_instance_id', '=', self.shopify_instance_id.id),
                    ('shopify_order_transaction_id', 'in', [row['id'] for row in events]),
                ])).filtered(lambda pay: pay.state not in ('canceled', 'rejected'))

    def _check_shopify_replacement(self, payment, invoices):
        if (not payment.move_id or payment.move_id.state != 'posted' or payment.move_id.inalterable_hash
                or payment.move_id.need_cancel_request):
            raise UserError(_('This legacy payment cannot be safely replaced automatically.'))
        payment.move_id._check_fiscal_lock_dates()
        payment.move_id.line_ids._check_tax_lock_date()
        liquidity, counterpart, writeoffs = payment._seek_for_lines()
        if (len(liquidity) != 1 or writeoffs or len(counterpart) != 1
                or liquidity.matched_debit_ids or liquidity.matched_credit_ids):
            raise UserError(_('The legacy payment has a bank match, write-off or complex journal entry; review it manually.'))
        matches = counterpart.matched_debit_ids | counterpart.matched_credit_ids
        cash_basis = self.env['account.move'].search([('tax_cash_basis_rec_id', 'in', matches.ids)])
        cash_basis._check_fiscal_lock_dates()
        cash_basis.line_ids._check_tax_lock_date()
        other_moves = (matches.debit_move_id | matches.credit_move_id).move_id - payment.move_id
        if other_moves - invoices or payment.invoice_ids - invoices:
            raise UserError(_('The legacy payment is applied outside this order.'))
        if self._shopify_cash_payouts().settlement_move_id:
            raise UserError(_('An affected payout already has a settlement transfer. Review the correction manually.'))

    def _shopify_cash_payouts(self):
        self.ensure_one()
        return self.env['shopify.payout.report.line.ept'].search([
            '|', ('order_id', '=', self.id),
            '&', ('source_order_id', '=', self.shopify_order_id),
            ('payout_id.instance_id', '=', self.shopify_instance_id.id)]).payout_id

    def _has_shopify_cash_customer_mapping(self, payload):
        self.ensure_one()
        customer_id = str((payload.get('customer') or {}).get('id') or '')
        mappings = self.env['shopify.res.partner.ept']._find_shopify_customer_mapping(
            customer_id, self.shopify_instance_id.id) if customer_id else self.env['shopify.res.partner.ept']
        if len(mappings) != 1:
            return False
        partner = mappings._mapped_partner_for_order(self.partner_id)
        commercial = partner.commercial_partner_id
        return (partner.active and commercial.active and not ((partner | commercial).company_id - self.company_id)
                and commercial == self.partner_id.commercial_partner_id)

    def _is_shopify_invoice_receipt(self, payment, invoices, events, credits, payload):
        """Prove one fully paid invoice within a split-invoice, single-capture sale."""
        if (len(events) != 1 or events[0]['kind'] not in ('sale', 'capture')
                or events[0]['gateway'] != 'shopify_payments' or credits or len(invoices) < 2
                or self.currency_id.compare_amounts(payment.amount, 0) <= 0
                or self.currency_id.compare_amounts(payment.amount, float(events[0]['amount'])) >= 0
                or payment.date < fields.Date.to_date(events[0]['date'])
                or payment.payment_method_line_id.code != 'manual'
                or payment.shopify_parent_transaction_id or payment.shopify_cash_timestamp
                or payment.shopify_cash_kind or payment.shopify_cash_gateway):
            return False
        if not self._has_shopify_cash_customer_mapping(payload):
            return False
        liquidity, counterpart, writeoffs = payment._seek_for_lines()
        if (len(liquidity) != 1 or len(counterpart) != 1 or writeoffs or not counterpart.reconciled
                or liquidity.account_id.id != events[0]['outstanding_id']
                or self.currency_id.compare_amounts(abs(liquidity.amount_currency), payment.amount)):
            return False
        matches = counterpart.matched_debit_ids | counterpart.matched_credit_ids
        allocated = (matches.debit_move_id | matches.credit_move_id).move_id - payment.move_id
        if (len(allocated) != 1 or allocated not in invoices
                or payment.invoice_ids - allocated or payment.reconciled_invoice_ids - allocated
                or payment.reconciled_bill_ids
                or self.currency_id.compare_amounts(allocated.amount_total, payment.amount)):
            return False
        receivables = allocated.line_ids.filtered(lambda line: line.account_type == 'asset_receivable')
        return bool(receivables) and all(receivables.mapped('reconciled'))

    def _build_shopify_cash_plan(self, repair=False, allow_invoice_receipt=False, source=None):
        return self._prepare_shopify_cash_plan(repair, allow_invoice_receipt, source)

    def _held_shop_cash_plan(self):
        """Explicit single-quotation review only. Never enabled by an RPC context flag."""
        self.ensure_one()
        if not self.env.user.has_group('account.group_account_manager'):
            raise UserError(_('Only accounting managers can review Shop Cash on a quotation.'))
        if (self.state not in ('draft', 'sent') or not self.is_risky_order or self.canceled_in_shopify
                or self.shopify_order_status != 'unfulfilled' or not self.is_shopify_multi_payment
                or self.picking_ids or self.order_line.move_ids or self.invoice_ids
                or self.shopify_instance_id.shopify_company_id != self.company_id):
            raise UserError(_('Review one flagged Shopify quotation with no deliveries or invoices.'))
        payload, transactions = self._shopify_cash_source()
        if (payload.get('test') or payload.get('currency') != self.currency_id.name
                or any(tx.get('test') for tx in transactions)):
            raise UserError(_('Check the live Shopify order currency and exclude test transactions.'))
        plan = self._prepare_shopify_cash_plan(False, False, (payload, transactions), held_quotation=True)
        events = plan['events']
        if (plan['mode'] != 'prepayment' or plan['document_ids'] or plan['replace_ids'] or plan['credits']
                or len(events) != 2 or len(self.shopify_payment_ids) != 2
                or {row['gateway'] for row in events} != {'shopify_payments', 'shop_cash'}):
            raise UserError(_('The quotation requires one Shopify Payments receipt and one Shop Cash capture.'))
        for event in events:
            split = self.shopify_payment_ids.filtered(lambda row: row.payment_transaction_id == event['id'])
            if (len(split) != 1 or split.payment_gateway_id.code != event['gateway']
                    or split.workflow_id.journal_id.id != event['journal_id']
                    or self.currency_id.compare_amounts(split.amount, float(event['amount']))):
                raise UserError(_('The quotation payment breakdown does not match Shopify transaction %s.', event['id']))
            payment = self.env['account.payment'].browse(event['payment_id'])
            if payment and (payment.shopify_instance_id != self.shopify_instance_id
                            or payment.shopify_order_transaction_id != event['id']
                            or payment.partner_type != 'customer' or payment.state not in ('in_process', 'paid')
                            or (payment.shopify_source_order_id and payment.shopify_source_order_id != self.shopify_order_id)):
                raise UserError(_('The payment must identify the exact Shopify store, order and transaction.'))
            if event['gateway'] == 'shopify_payments':
                self._check_quotation_card_match(payment, event)
                continue
            if event['kind'] != 'capture':
                raise UserError(_('A successful Shop Cash capture is required.'))
            # A manually entered, unlinked receipt must not become a second customer credit.
            if self.env['account.payment'].search_count([
                    ('company_id', '=', self.company_id.id), ('currency_id', '=', self.currency_id.id),
                    ('partner_id.commercial_partner_id', '=', self.partner_id.commercial_partner_id.id),
                    ('payment_type', '=', 'inbound'), ('state', 'not in', ('canceled', 'rejected')),
                    ('amount', '=', float(event['amount'])), ('id', 'not in', payment.ids),
                    '|', ('shopify_order_transaction_id', '=', False),
                         ('shopify_order_transaction_id', '=', event['id'])]):
                raise UserError(_('Another payment may represent this Shop Cash capture. Review its transaction ID.'))
        plan['held_quotation'] = True
        plan['quotation_state'] = self.state
        plan['delivery_hold'] = self.is_on_hold
        return plan

    def _check_quotation_card_match(self, payment, event):
        """A generic clearing offset is not proof of a settled Shopify card charge."""
        if not payment:
            raise UserError(_('The original card receipt must already exist.'))
        liquidity = payment._seek_for_lines()[0]
        matches = liquidity.matched_credit_ids
        statement = matches.credit_move_id.move_id.statement_line_id
        charge = statement.payout_line_id
        if (not liquidity.reconciled or len(matches) != 1 or liquidity.matched_debit_ids
                or len(statement) != 1 or not statement.is_reconciled
                or charge.transaction_type != 'charge' or charge.payout_id.instance_id != self.shopify_instance_id
                or charge.source_order_id != self.shopify_order_id
                or (charge.order_id and charge.order_id != self)
                or charge.source_order_transaction_id != event['id']
                or self.currency_id.compare_amounts(charge.amount, payment.amount)):
            raise UserError(_('The card payment must match the original Shopify payout charge for this quotation.'))

    def _prepare_shopify_cash_plan(self, repair, allow_invoice_receipt, source, *, held_quotation=False):
        self.ensure_one()
        if self.env['shopify.shop.cash.match.ept'].sudo().search_count([
                ('instance_id', '=', self.shopify_instance_id.id), ('order_ref', '=', self.shopify_order_id),
                ('receipt', '!=', False)]):
            raise UserError(_('Shop Cash on this order was cleared from a historical receipt. Review it before recording cash.'))
        if self.env['shopify.refund.reference.ept'].search_count([
                ('instance_id', '=', self.shopify_instance_id.id), ('source_order_id', '=', self.shopify_order_id)]):
            raise UserError(_('This order has reviewed refunds linked directly to payout statements. '
                              'Reconcile those from the payout; do not create another refund payment through order cash repair.'))
        if self.env['account.move'].search_count([
                ('shopify_instance_id', '=', self.shopify_instance_id.id),
                ('shopify_source_order_id', '=', self.shopify_order_id),
                ('shopify_legacy_collection_transaction_id', '!=', False)]):
            raise UserError(_('This order has a historical collection cleared from opening balances. '
                              'Review that entry before creating customer payments or repairing current-period cash.'))
        payload, transactions = source or self._shopify_cash_source()
        try:
            events = cash_events(transactions, self.shopify_order_id, self.currency_id.name)
            documents = self.invoice_ids.filtered(lambda move: move.state != 'cancel')._shopify_cash_documents()
            # Applying a standalone credit reconciles receivables but does not add
            # sale-line links. Only an explicit order link makes it a candidate;
            # source refund identity is validated separately, never inferred.
            referenced_credits = self.env['account.move'].search([
                ('move_type', '=', 'out_refund'), ('state', '!=', 'cancel'),
                ('shopify_refund_order_id', '=', self.id),
            ])
            referenced_credits = referenced_credits._shopify_cash_documents()
            standalone_credits = referenced_credits - documents
            documents |= referenced_credits
            if documents.filtered(lambda move: move.state != 'posted'):
                raise ShopifyRepairBlocked(_('Post or remove draft invoices/credit notes before synchronizing cash transactions.'), 'documents')
            invoices = documents.filtered(lambda move: move.move_type == 'out_invoice')
            credits = documents.filtered(lambda move: move.move_type == 'out_refund')
            cancelled_cash = not documents and self.state == 'cancel' and self.canceled_in_shopify
            archived_cash = (not documents and self.state == 'cancel' and not self.canceled_in_shopify
                             and is_archived_refunded_shopify_order(payload))
            cash_only = cancelled_cash or archived_cash
            prepayment = not documents and (self.state == 'sale' or held_quotation) and not self.canceled_in_shopify
            if (not invoices and not cash_only and not prepayment) or documents.filtered(lambda move: move.company_id != self.company_id
                                                  or move.currency_id != self.currency_id):
                raise ShopifyRepairBlocked(_('Posted invoices in the order company and currency are required.'), 'documents')
            if documents.invoice_line_ids.sale_line_ids.order_id - self:
                raise UserError(_('An invoice includes another order. Allocate its payments manually before using this repair.'))
            if credits.filtered(lambda move: move.shopify_refund_order_id and move.shopify_refund_order_id != self):
                raise UserError(_('A refund credit has a conflicting Shopify order link.'))
            if documents.filtered(lambda move: move.commercial_partner_id != self.partner_id.commercial_partner_id):
                raise ShopifyRepairBlocked(_('The invoice or refund credit belongs to another customer. Review its Shopify refund link.'), 'documents')
            for credit in standalone_credits:
                if credit.shopify_instance_id != self.shopify_instance_id:
                    raise UserError(_('The standalone refund credit must use this order\'s Shopify store.'))
                if credit.reversed_entry_id and credit.reversed_entry_id not in invoices:
                    raise UserError(_('The Shopify refund credit reverses an invoice outside this order.'))
                lines = credit.line_ids.filtered(lambda line: line.account_type == 'asset_receivable')
                matches = lines.matched_debit_ids | lines.matched_credit_ids
                other_moves = (matches.debit_move_id | matches.credit_move_id).move_id - credit
                if (other_moves - documents).filtered(lambda move: not move.origin_payment_id):
                    raise UserError(_('The Shopify refund credit is applied to an entry outside this order.'))
            receivable = documents.line_ids.filtered(lambda row: row.account_type == 'asset_receivable').account_id
            if cancelled_cash:
                prove_cancelled_cash(payload, events, self.currency_id.compare_amounts)
            if archived_cash:
                prove_archived_refund_cash(payload, events)
                if not self._has_shopify_cash_customer_mapping(payload):
                    raise ShopifyRepairBlocked(_('The archived refund needs one active Shopify customer mapping to this order\'s customer.'), 'customer')
                if self.picking_ids.filtered(lambda picking: picking.state != 'cancel'):
                    raise UserError(_('The archived refunded order still has stock movements. Review or cancel them before recording its cash.'))
            if prepayment:
                if str(payload.get('id')) != self.shopify_order_id:
                    raise UserError(_('Shopify returned another order.'))
                prove_prepayment_cash(payload, events, self.amount_total, self.currency_id.compare_amounts)
            if cash_only or prepayment:
                if self.picking_ids.filtered(lambda picking: picking.state == 'done'):
                    raise UserError(_('The order has completed stock movements. Review its accounting manually.'))
                receivable = self.partner_id.commercial_partner_id.with_company(self.company_id).property_account_receivable_id
            if (len(receivable) != 1 or not receivable.reconcile or receivable.deprecated
                    or receivable.account_type != 'asset_receivable' or self.company_id not in receivable.company_ids):
                raise UserError(_('The order documents must use one reconcilable receivable account.'))
            prior = self.shopify_payment_audit_ids.sorted('id', reverse=True)[:1].plan or {}
            embedded_ids = prior.get('embedded_refund_ids', [])
            refund_events = {row['id']: row for row in events if row['kind'] == 'refund'}
            if (not set(embedded_ids) <= refund_events.keys()
                    or (embedded_ids and sorted(invoices.ids) != sorted(prior.get('invoice_ids', [])))):
                raise UserError(_('The invoice or refunds from the previous net-invoice audit are missing. Review the history.'))
            embedded_amount = sum(money(refund_events[key]['amount']) for key in embedded_ids)
            try:
                mode = ('prepayment' if prepayment else 'archived_refund_cash' if archived_cash
                        else 'cancelled_cash' if cancelled_cash else invoice_mode(
                    events, sum(invoices.mapped('amount_total')), sum(credits.mapped('amount_total')),
                    self.currency_id.compare_amounts, embedded_amount))
            except ValueError as error:
                raise ShopifyRepairBlocked(str(error), 'documents') from error
            credit_values = [] if cash_only or prepayment else self._shopify_refund_documents(
                payload, events, invoices, credits, mode, embedded_ids)
            if mode == 'net':
                embedded_ids = sorted(refund_events)
        except (KeyError, TypeError, ValueError) as error:
            raise UserError(str(error)) from error
        candidates = self._shopify_payment_candidates(documents, events)
        remaining = candidates
        for event in events:
            method = self._shopify_event_method(event)
            event.update(journal_id=method.journal_id.id, method_id=method.id,
                         outstanding_id=method.payment_account_id.id,
                         direction='outbound' if event['kind'] == 'refund' else 'inbound')
        identified = set(candidates.mapped('shopify_order_transaction_id'))
        for event in events:
            method = self.env['account.payment.method.line'].browse(event['method_id'])
            matched = remaining.filtered(lambda pay: pay.shopify_order_transaction_id == event['id'])
            if not matched:
                matched = remaining.filtered(lambda pay: not pay.shopify_order_transaction_id
                    and pay.payment_type == event['direction'] and pay.currency_id == self.currency_id
                    and pay.journal_id == method.journal_id
                    and pay.date == fields.Date.to_date(event['date'])
                    and self.currency_id.compare_amounts(pay.amount, float(event['amount'])) == 0)
                possible = [row for row in events if row['id'] not in identified
                            and row['direction'] == event['direction'] and row['journal_id'] == event['journal_id']
                            and row['date'] == event['date']
                            and not self.currency_id.compare_amounts(float(row['amount']), float(event['amount']))]
                if matched and len(possible) != 1:
                    raise UserError(_('A legacy payment could represent several identical Shopify transactions. Link its verified transaction ID before retrying.'))
            if len(matched) > 1:
                raise UserError(_('Several legacy payments could match transaction %s. Review their identity.', event['id']))
            if matched:
                # An exact transaction ID identifies cash recorded later at shipping.
                # Keep that payment's posting date and any payout reconciliation.
                # Unidentified legacy payments still require the date in the fallback above.
                if (matched.payment_type != event['direction'] or matched.currency_id != self.currency_id
                        or matched.company_id != self.company_id or matched.journal_id != method.journal_id
                        or self.currency_id.compare_amounts(matched.amount, float(event['amount']))
                        or matched.partner_id.commercial_partner_id != self.partner_id.commercial_partner_id
                        or (matched.shopify_cash_order_id and matched.shopify_cash_order_id != self)
                        or matched.invoice_ids - documents
                        or matched.reconciled_invoice_ids - documents or matched.reconciled_bill_ids
                        or (matched.shopify_instance_id and matched.shopify_instance_id != self.shopify_instance_id)
                        or matched.move_id.state != 'posted'):
                    raise UserError(_('Existing payment for transaction %s has inconsistent accounting; review it.', event['id']))
                for field_name, expected in (
                        ('shopify_parent_transaction_id', event['parent_id']), ('shopify_cash_kind', event['kind']),
                        ('shopify_cash_gateway', event['gateway']), ('shopify_cash_timestamp', event['timestamp'])):
                    if matched[field_name] and matched[field_name] != expected:
                        raise UserError(_('Previously recorded transaction metadata changed. Review Shopify transaction %s.', event['id']))
                liquidity, counterpart, writeoffs = matched._seek_for_lines()
                matches = counterpart.matched_debit_ids | counterpart.matched_credit_ids
                allocated_moves = (matches.debit_move_id | matches.credit_move_id).move_id - matched.move_id
                if cash_only and allocated_moves - candidates.move_id:
                    raise UserError(_('A cash-only payment is applied outside this order\'s receipt/refund group.'))
                if (len(liquidity) != 1 or writeoffs or len(counterpart) != 1
                        or counterpart.account_id != receivable
                        or liquidity.account_id != method.payment_account_id
                        or self.currency_id.compare_amounts(abs(liquidity.amount_currency), float(event['amount']))):
                    raise UserError(_('The existing payment does not have the expected outstanding-account entry.'))
                if prepayment and (matches or counterpart.reconciled
                                   or self.currency_id.compare_amounts(-counterpart.amount_residual_currency, float(event['amount']))):
                    raise UserError(_('The prepayment is already allocated. Review its customer receivable entries before repairing this order.'))
                remaining -= matched
            event['payment_id'] = matched.id if matched else False
            event['payment_date'] = matched.date.isoformat() if matched else event['date']
            if not matched and self.company_id._get_violated_lock_dates(
                    fields.Date.to_date(event['date']), False, method.journal_id):
                raise UserError(_('The transaction date is locked. A reviewed accounting correction is required.'))
        replacements = self.env['account.payment']
        replacement_basis = None
        if remaining:
            # Ordinary repair still accepts only a proven full net-payment shape.
            final_amount = sum(invoices.mapped('amount_total'))
            if mode == 'gross':
                final_amount -= sum(float(row['amount']) for row in events if row['kind'] == 'refund')
            if (not repair or mode not in ('net', 'gross') or len(remaining) != 1 or remaining.payment_type != 'inbound'
                    or remaining.shopify_order_transaction_id or remaining.currency_id != self.currency_id
                    or remaining.company_id != self.company_id
                    or (remaining.shopify_instance_id and remaining.shopify_instance_id != self.shopify_instance_id)
                    or (remaining.shopify_cash_order_id and remaining.shopify_cash_order_id != self)
                    or remaining.journal_id.id not in [row['journal_id'] for row in events if row['direction'] == 'inbound']
                    or remaining.partner_id.commercial_partner_id != self.partner_id.commercial_partner_id
                    or any(row['payment_id'] for row in events if row['direction'] == 'inbound')):
                raise ShopifyRepairBlocked(_('Existing payments do not match Shopify cash history. Use Preview / Repair Shopify Payments; ambiguous cases require accounting review.'), 'payments')
            self._check_shopify_replacement(remaining, documents)
            if self.currency_id.compare_amounts(remaining.amount, final_amount):
                if mode != 'gross' or not self._is_shopify_invoice_receipt(remaining, invoices, events, credits, payload):
                    raise ShopifyRepairBlocked(_('Existing payments do not match Shopify cash history. Use Preview / Repair Shopify Payments; ambiguous cases require accounting review.'), 'payments')
                if not allow_invoice_receipt:
                    raise ShopifyRepairBlocked(_('One legacy receipt fully pays one invoice, but Shopify captured the complete split-invoice sale. Use Review Payments, then Preview Invoice Receipt Correction to review its reversal and the exact source receipt.'), 'invoice_receipt')
                replacement_basis = 'invoice_receipt'
            replacements = remaining
        # Snapshot allocations as well as payment headers: a new bank match must invalidate a preview.
        items = candidates.move_id.line_ids | documents.line_ids
        snapshot = {
            'revision': self.shopify_payment_sync_revision,
            'order_write_date': str(self.write_date),
            'documents': [(move.id, str(move.write_date), move.state, move.amount_total, move.amount_residual)
                          for move in documents.sorted('id')],
            'payments': [(pay.id, str(pay.write_date), pay.state, pay.amount, pay.shopify_order_transaction_id)
                         for pay in candidates.sorted('id')],
            'items': [(line.id, str(line.write_date), line.balance, line.amount_currency,
                       line.amount_residual, line.amount_residual_currency,
                       line.matched_debit_ids.ids, line.matched_credit_ids.ids) for line in items.sorted('id')],
        }
        plan = {'order_id': self.id, 'mode': mode, 'events': events, 'credits': credit_values,
                'reused_credit_ids': credits.ids,
                'embedded_refund_ids': embedded_ids, 'invoice_ids': invoices.ids,
                'source_fingerprint': fingerprint({'order': payload, 'transactions': transactions}),
                'receivable_account_id': receivable.id,
                'replace_ids': replacements.ids, 'document_ids': documents.ids,
                'snapshot': fingerprint(snapshot)}
        if replacement_basis:
            plan['replacement_basis'] = replacement_basis
        return plan

    def _apply_shopify_cash_plan(self, plan):
        """Caller holds the order lock and supplies a freshly rebuilt plan."""
        documents = self.env['account.move'].browse(plan['document_ids'])
        replaced = self.env['account.payment'].browse(plan['replace_ids'])
        existing = self.env['account.payment'].browse([event['payment_id'] for event in plan['events'] if event['payment_id']])
        if (not replaced and not plan['credits'] and len(existing) == len(plan['events'])
                and all(pay.shopify_cash_order_id == self for pay in existing)
                and ((plan['mode'] == 'prepayment' and self._has_shopify_cash_prepayment())
                     or (plan['mode'] != 'prepayment' and all(line.reconciled for line in
                         (documents.line_ids | existing.move_id.line_ids).filtered(
                             lambda line: line.account_type == 'asset_receivable'))))):
            return existing
        for payment in replaced:
            self._check_shopify_replacement(payment, documents)
            # Preserve the original entry and its reversal instead of deleting history.
            move = payment.move_id
            move.line_ids.remove_move_reconcile()
            reversal = move._reverse_moves([{'date': move.date, 'ref': 'Shopify cash-history repair: %s' % move.name}], cancel=True)
            if reversal.date != move.date:
                raise UserError(_('The reversal date changed; a reviewed accounting correction is required.'))
            payment.write({'state': 'canceled', 'invoice_ids': [Command.clear()]})
            for document in documents:
                document.matched_payment_ids -= payment
            payment_post = payment._message_log if self.env.context.get('shopify_silent_cancelled_import') else payment.message_post
            payment_post(body=_('Replaced through Shopify cash-history repair; reversal: %s.', reversal.name))
        credits = self.env['account.move']
        for planned_credit in plan['credits']:
            values = planned_credit['values']
            credit = self.env['account.move'].with_company(self.company_id).create(values)
            # The component amounts were checked at preview; posting must preserve them.
            if (not credit.invoice_line_ids
                    or self.currency_id.compare_amounts(credit.amount_total, planned_credit['amount'])):
                raise UserError(_('The calculated credit note total differs from the confirmed Shopify refund.'))
            credit.action_post()
            if credit.date != fields.Date.to_date(values['date']):
                raise UserError(_('Odoo moved the refund date into another accounting period. Review it manually.'))
            credits |= credit
        documents |= credits
        payments = self.env['account.payment']
        for event in plan['events']:
            payment = self.env['account.payment'].browse(event['payment_id'])
            metadata = {'shopify_instance_id': self.shopify_instance_id.id,
                        'shopify_order_transaction_id': event['id'], 'shopify_cash_order_id': self.id,
                        'shopify_parent_transaction_id': event['parent_id'], 'shopify_cash_kind': event['kind'],
                        'shopify_cash_gateway': event['gateway'], 'shopify_cash_timestamp': event['timestamp']}
            if not payment:
                payment = self.env['account.payment'].with_company(self.company_id).create({
                    **metadata, 'partner_id': self.partner_id.commercial_partner_id.id,
                    'partner_type': 'customer', 'payment_type': event['direction'],
                    'journal_id': event['journal_id'], 'payment_method_line_id': event['method_id'],
                    'destination_account_id': plan['receivable_account_id'],
                    'currency_id': self.currency_id.id, 'amount': float(event['amount']),
                    'date': event['date'], 'memo': 'Shopify %s %s / %s' % (event['kind'], event['id'], self.name),
                })
                payment.action_post()
                if (not payment.move_id or payment.move_id.state != 'posted'
                        or payment.move_id.date != fields.Date.to_date(event['date'])):
                    raise UserError(_('The cash transaction could not be posted on its original date.'))
            else:
                payment.write(metadata)
            payments |= payment
        # Reconcile receivables only. Preserve each cash movement for its own payout.
        receivables = documents.line_ids.filtered(lambda line: line.account_type == 'asset_receivable')
        for payment in payments:
            receivables |= payment._seek_for_lines()[1].filtered(lambda line: line.account_type == 'asset_receivable')
        # Before shipment, the receipt is customer credit awaiting its invoice.
        if plan['mode'] != 'prepayment':
            for account in receivables.account_id:
                lines = receivables.filtered(lambda line: line.account_id == account and not line.reconciled)
                if lines:
                    lines.reconcile()
            if receivables.filtered(lambda line: not line.reconciled):
                raise UserError(_('The order documents and reconstructed cash transactions leave a customer balance; the synchronization was rolled back.'))
        self.prepare_vals_shopify_multi_payment_refund([], self)
        self.write({'shopify_payment_sync_revision': self.shopify_payment_sync_revision + 1})
        audit = self.env['shopify.payment.audit.ept']._record_sync({
            'order_id': self.id, 'plan': plan, 'payment_ids': [Command.set(payments.ids)],
            'replaced_payment_ids': [Command.set(replaced.ids)], 'credit_note_ids': [Command.set(credits.ids)],
        })
        post = self._message_log if self.env.context.get('shopify_silent_cancelled_import') else self.message_post
        post(body=_('Shopify cash transactions synchronized. Audit %s; %s payment(s), %s replacement(s).',
                    audit.id, len(payments), len(replaced)))
        return payments

    def _sync_shopify_cash(self):
        self._lock_shopify_cash()
        with self.env.cr.savepoint():
            plan = self._build_shopify_cash_plan()
            return self._apply_shopify_cash_plan(plan)

    def prepare_final_list_of_transactions(self, transactions):
        """Gateway records retain successful charges even after a later refund."""
        charges = {}
        for transaction in transactions or []:
            if transaction.get('status') != 'success' or transaction.get('kind') not in ('sale', 'capture'):
                continue
            key = str(transaction.get('id') or '')
            if not key or (key in charges and charges[key] != transaction):
                raise UserError(_('Successful charge identity is missing or inconsistent.'))
            charges[key] = transaction
        return list(charges.values())

    def prepare_vals_shopify_multi_payment_refund(self, order_refunds, order):
        """Recompute refundable amounts by parent ID; webhook retries are idempotent."""
        # The preceding cash sync used complete, current history. Older queue
        # payloads must not restore amounts that have already been refunded.
        cash_payments = self.env['account.payment'].search([
            ('shopify_cash_order_id', '=', order.id), ('state', 'in', ('in_process', 'paid')),
        ])
        if cash_payments:
            order_refunds = [{'transactions': [
                {'id': pay.shopify_order_transaction_id, 'parent_id': pay.shopify_parent_transaction_id,
                 'amount': pay.amount, 'kind': 'refund', 'status': 'success'}
                for pay in cash_payments if pay.shopify_cash_kind == 'refund'
            ]}]
        seen, totals = {}, {}
        for refund in order_refunds or []:
            for transaction in refund.get('transactions', []):
                if transaction.get('kind') != 'refund' or transaction.get('status') != 'success':
                    continue
                key, parent = str(transaction.get('id') or ''), str(transaction.get('parent_id') or '')
                amount = money(transaction.get('amount'))
                if not key or not parent or amount < 0:
                    raise UserError(_('Refund transaction identity is incomplete.'))
                if key in seen:
                    if seen[key] != (parent, amount):
                        raise UserError(_('Conflicting copies of a Shopify refund were received.'))
                    continue
                seen[key] = (parent, amount)
                totals[parent] = totals.get(parent, 0) + amount
        for payment in order.shopify_payment_ids:
            remaining = order.currency_id.round(float(money(payment.amount) - totals.get(payment.payment_transaction_id, 0)))
            if order.currency_id.compare_amounts(remaining, 0) < 0:
                raise UserError(_('Refunds exceed the original gateway payment.'))
            payment.write({'remaining_refund_amount': remaining,
                           'is_fully_refunded': order.currency_id.is_zero(remaining)})
        return True

    def _process_shopify_cancelled_import(self, payload, queue_line):
        """Import cancelled/archived refunds without running fulfillment rules."""
        self.ensure_one()
        self.check_access('write')
        self = self.with_context(tracking_disable=True, mail_create_nosubscribe=True,
                                 shopify_silent_cancelled_import=True)
        queue_line = queue_line.with_env(self.env)
        try:
            with self.env.cr.savepoint():
                if is_cancelled_shopify_order(payload):
                    if not self.with_context(shopify_cancel_cash_only=True).cancel_shopify_order():
                        raise UserError(_('This cancelled Shopify order has completed deliveries. Review its cancellation manually.'))
                else:
                    # Archive status is not cancellation. Prove the current source
                    # before cancelling only Odoo's unfulfilled sales demand.
                    self._lock_shopify_cash()
                    current, transactions = self._shopify_cash_source()
                    events = cash_events(transactions, self.shopify_order_id, self.currency_id.name)
                    prove_archived_refund_cash(current, events)
                    if self.picking_ids.filtered(lambda picking: picking.state == 'done'):
                        raise UserError(_('This archived refunded order has completed stock movements. Review its accounting manually.'))
                    if is_cancelled_shopify_order(current):
                        self.with_context(shopify_cancel_cash_only=True).cancel_shopify_order()
                    elif not self.invoice_ids.filtered(lambda move: move.state != 'cancel'):
                        self.with_context(disable_cancel_warning=True).action_cancel()
                    payload = current
            has_cash = payload.get('financial_status') in ('paid', 'partially_paid', 'refunded', 'partially_refunded') or any(
                row.get('status') == 'success' and row.get('kind') in ('sale', 'capture', 'refund')
                for row in payload.get('transaction', []))
            if has_cash:
                if not self._shopify_transaction_payments_enabled() or not self.auto_workflow_process_id.register_payment:
                    raise UserError(_('Enable Record Payments from Shopify Transactions on the store and Register Payment '
                                      'on the gateway workflow, then retry this cash-only order to record its cash history.'))
                self._sync_shopify_cash()
        except Exception as error:
            message = _('Cash-only Shopify order %(order)s needs financial review: %(reason)s',
                        order=self.name, reason=str(error))
            self._message_log(body=message)
            self.env['common.log.lines.ept'].create_common_log_line_ept(
                shopify_instance_id=self.shopify_instance_id.id, module='shopify_ept', message=message,
                model_name=self._name, res_id=self.id, order_ref=self.name,
                shopify_order_data_queue_line_id=queue_line.id)
            queue_line.write({'state': 'failed', 'processed_at': fields.Datetime.now(), 'sale_order_id': self.id})
            return False
        queue_line.write({'state': 'done', 'processed_at': fields.Datetime.now(),
                          'sale_order_id': self.id, 'order_data': False})
        return True

    def _shopify_transaction_payments_enabled(self):
        """Transaction-based payment recording is opt-in per instance."""
        self.ensure_one()
        return bool(self.shopify_instance_id and self.shopify_instance_id.shopify_transaction_payment_sync)

    def _log_shopify_cash_sync_failure(self, error):
        message = _('Shopify payment recording was skipped for %(order)s: %(reason)s '
                    'The invoice stays open. Review it with Preview / Repair Shopify Payments.',
                    order=self.name, reason=str(error))
        _logger.warning(message)
        self.message_post(body=message)
        self.env['common.log.lines.ept'].create_common_log_line_ept(
            shopify_instance_id=self.shopify_instance_id.id, module='shopify_ept', message=message,
            model_name=self._name, res_id=self.id, order_ref=self.name)
        return True

    def _has_shopify_cash_prepayment(self):
        self.ensure_one()
        return any((audit.plan or {}).get('mode') == 'prepayment' for audit in self.shopify_payment_audit_ids)

    def paid_invoice_ept(self, invoices):
        # A reviewed prepayment must never fall back to another invoice-sized
        # receipt, even if transaction recording is disabled after the repair.
        if not self._shopify_transaction_payments_enabled() and not self._has_shopify_cash_prepayment():
            return super().paid_invoice_ept(invoices)
        documents = invoices or self.invoice_ids
        if not documents:
            return True
        if all(move.currency_id.is_zero(move.amount_total) for move in documents):
            # Zero-value invoices (replacements, full discounts) have no cash to record.
            return True
        try:
            with self.env.cr.savepoint():
                self._sync_shopify_cash()
        except UserError as error:
            # A delivery validation or order import must never fail because the
            # Shopify cash history cannot be recorded automatically. The invoice
            # stays open for the repair preview; nothing partial is kept.
            self._log_shopify_cash_sync_failure(error)
        return True

    def create_shopify_partially_refund(self, refunds_data, order_name, created_by='', shopify_financial_status=''):
        # One path decides whether a credit note is needed and records actual cash.
        if not self._shopify_transaction_payments_enabled():
            return super().create_shopify_partially_refund(refunds_data, order_name, created_by, shopify_financial_status)
        if not self.auto_workflow_process_id.register_payment:
            raise UserError(_('Enable Register Payment on the Shopify workflow before importing refunds with '
                              'Record Payments from Shopify Transactions.'))
        self._sync_shopify_cash()
        return False

    def action_preview_shopify_payments(self):
        if not self.env.user.has_group('account.group_account_manager'):
            raise UserError(_('Only accounting managers can preview and apply Shopify payment repairs.'))
        wizard = self.env['shopify.payment.repair.ept'].create({'order_ids': [Command.set(self.ids)]})
        wizard.action_preview()
        return {'type': 'ir.actions.act_window', 'res_model': wizard._name, 'res_id': wizard.id,
                'name': _('Preview / Repair Shopify Payments'), 'view_mode': 'form', 'target': 'new'}
