"""Recognize a reviewed cutover journal without creating or undoing accounting."""
import re

from odoo import api, fields, models, _
from odoo.exceptions import UserError
from odoo.tools import SQL

from .shopify_payment_plan import fingerprint
from .shopify_shop_cash_utils import decimal_amount


class ShopCashMatch(models.Model):
    """One immutable reservation per order. SQL also protects concurrent reviews."""
    _name = 'shopify.shop.cash.match.ept'
    _description = 'Reviewed Shop Cash Migration Allocation'
    _rec_name = 'order_ref'

    payout_id = fields.Many2one('shopify.payout.report.ept', required=True, index=True, ondelete='restrict')
    instance_id = fields.Many2one('shopify.instance.ept', required=True, ondelete='restrict')
    company_id = fields.Many2one('res.company', required=True, ondelete='restrict')
    transaction_id = fields.Many2one('shopify.payout.report.line.ept', required=True, ondelete='restrict')
    move_id = fields.Many2one('account.move', required=True, ondelete='restrict')
    account_id = fields.Many2one('account.account', required=True, ondelete='restrict')
    cutover_date = fields.Date(required=True)
    order_ref = fields.Char(required=True, string='Shopify Order ID')
    receipt = fields.Char(string='A2000 Receipt')
    invoice = fields.Char(string='A2000 Invoice')
    receipt_date = fields.Date()
    payment_id = fields.Many2one('account.payment', ondelete='restrict')
    currency_id = fields.Many2one('res.currency', required=True, ondelete='restrict')
    amount = fields.Monetary(required=True)
    snapshot = fields.Char(required=True)

    _sql_constraints = [
        ('order_once', 'unique(instance_id, order_ref)', 'This Shop Cash order has already been reviewed.'),
        ('receipt_once', 'unique(company_id, receipt)', 'This A2000 receipt has already been used.'),
        ('payment_once', 'unique(payment_id)', 'This Odoo payment has already been used.'),
        ('one_source', 'check ((receipt IS NULL) <> (payment_id IS NULL))', 'Each allocation needs one source.'),
    ]

    @api.model_create_multi
    def create(self, values):
        raise UserError(_('Use Review Historical Shop Cash on the payout.'))

    def _record_matches(self, values):
        return super(ShopCashMatch, self.sudo()).create(values)

    def write(self, values):
        raise UserError(_('Reviewed Shop Cash evidence cannot be changed.'))

    def unlink(self):
        raise UserError(_('Reviewed Shop Cash evidence cannot be removed.'))


def _posted(move, company, currency):
    return (len(move) == 1 and move.company_id == company and move.currency_id == currency
            and move.state == 'posted' and not move.reversed_entry_id
            and not move.reversal_move_ids.filtered(lambda reversal: reversal.state == 'posted'))


def _opposite(line, amount, currency):
    """Require a single full direct reconciliation in the company currency."""
    partials = line.matched_debit_ids | line.matched_credit_ids
    if len(line) != 1 or len(partials) != 1 or not line.reconciled:
        raise UserError(line.env._('Expected one fully reconciled journal item for %s.', line.move_id.mapped('name')))
    other = partials.credit_move_id if line == partials.debit_move_id else partials.debit_move_id
    if (not other.reconciled or other.currency_id != currency or line.currency_id != currency
            or other.account_id != line.account_id or len(other.matched_credit_ids | other.matched_debit_ids) != 1
            or currency.compare_amounts(line.balance, amount) or currency.compare_amounts(other.balance, -amount)
            or currency.compare_amounts(partials.amount, abs(amount))):
        raise UserError(line.env._('The reconciliation on %s is partial, split or in another currency.', line.move_id.name))
    return other


class ShopCashMigrationPayout(models.Model):
    _inherit = 'shopify.payout.report.ept'

    shop_cash_match_ids = fields.One2many('shopify.shop.cash.match.ept', 'payout_id', readonly=True, copy=False)

    def _lock_migration_ledger(self, move):
        """Serialize the initial review with reconciliation changes on the same items."""
        move.check_access('read')
        statements = self.payout_statement_line_ids
        lines = (move | statements.move_id).line_ids
        partials = lines.matched_debit_ids | lines.matched_credit_ids
        lines |= partials.debit_move_id | partials.credit_move_id
        moves = lines.move_id
        for records in (moves, lines, partials):
            if records:
                records.flush_recordset()
                self.env.cr.execute(
                    SQL('SELECT id FROM %s WHERE id IN %s ORDER BY id FOR UPDATE',
                        SQL.identifier(records._table), tuple(records.ids)))
                records.invalidate_recordset()
        statements.invalidate_recordset()

    def _migration_bank_match(self, bank, transit):
        outflow = self.payout_statement_line_ids.filtered(lambda s: s.shopify_transaction_type == 'payout')
        currency = self.currency_id
        if (len(outflow) != 1 or self.amount <= 0 or currency.compare_amounts(outflow.amount, -self.amount)
                or not _posted(outflow.move_id, bank.company_id, currency)
                or (self.settlement_move_id and self.settlement_move_id != outflow.move_id)):
            raise UserError(_('Historical Shop Cash requires the existing payout outflow. No transfer was created.'))
        item = outflow.line_ids.filtered(lambda line: line.account_id == transit)
        deposit = _opposite(item, self.amount, currency).move_id.statement_line_id
        if (not deposit or deposit.payout_id or deposit.journal_id != bank or not deposit.is_reconciled
                or not deposit.move_id.checked or not _posted(deposit.move_id, bank.company_id, currency)
                or currency.compare_amounts(deposit.amount, self.amount)):
            raise UserError(_('The existing payout must be matched in full to its receiving bank deposit.'))
        return [outflow.id, item.id, deposit.id, item.matched_credit_ids.id]

    def _migration_payment(self, line, source):
        """Follow the actual matched payment first. Never search by amount."""
        item = _opposite(line, line.balance, self.currency_id)
        payment = self.env['account.payment'].search([('move_id', '=', item.move_id.id)], limit=2)
        if (len(payment) != 1 or not _posted(item.move_id, source.company_id, self.currency_id)
                or payment.state != 'paid' or payment.payment_type != 'inbound' or payment.partner_type != 'customer'
                or payment.currency_id != self.currency_id or payment.journal_id != source
                or (payment.shopify_instance_id and payment.shopify_instance_id != self.instance_id)
                or payment._seek_for_lines()[0] != item
                or self.currency_id.compare_amounts(payment.amount, -line.balance)):
            raise UserError(_('Review the actual payment linked to %s.', line.name))
        order = self._shop_cash_order_for_payment(payment)
        if not order.shopify_order_id or not self._shop_cash_gateway_matches(payment, order):
            raise UserError(_('Cannot verify the Shop Cash order and gateway for %s.', payment.name))
        return order.shopify_order_id, payment

    def _migration_credit_lines(self, move, account, source, transit):
        opening = move.line_ids.filtered(lambda line: line.account_id == account)
        if (len(opening) != 1 or opening.balance >= 0 or opening.matched_debit_ids or opening.matched_credit_ids
                or account != source.default_account_id or account.deprecated
                or account.account_type not in ('asset_cash', 'asset_current')):
            raise UserError(_('Expected one opening credit to the configured Shopify clearing asset.'))
        debits = move.line_ids.filtered(lambda line: line.account_id == transit)
        payments = {}
        for line in move.line_ids - debits - opening:
            ref, payment = self._migration_payment(line, source)
            if ref in payments:
                raise UserError(_('Several payments identify the same Shop Cash order.'))
            payments[ref] = payment
        return opening, debits, payments

    def _migration_plan(self, move, account, cutover, receipts):
        """Reconstruct all allocations from the ledger and reviewed pre-cutover source rows."""
        self.ensure_one()
        source, bank, _journal, transit = self._check_settlement_configuration()
        company, currency = source.company_id, self.currency_id
        if (not receipts or not cutover or cutover > self.payout_date or company.currency_id != currency
                or not _posted(move, company, currency) or move.move_type != 'entry' or move.journal_id.type != 'general'
                or move.date != self.payout_date or not move.checked or move.line_ids.tax_ids or move.line_ids.tax_line_id
                or any(line.currency_id != currency or not line.balance for line in move.line_ids)
                or not re.search(r'(?<!\w)' + re.escape(self.payout_reference_id) + r'(?!\w)', move.ref or '')):
            raise UserError(_('Select a posted, reviewed clearing entry for this payout ID, company, currency and date.'))
        bank_match = self._migration_bank_match(bank, transit)
        opening, debits, payments = self._migration_credit_lines(move, account, source, transit)
        if currency.compare_amounts(sum(row['amount'] for row in receipts.values()), -opening.balance):
            raise UserError(_('Historical receipts and the opening asset credit differ.'))
        used = self.env['shopify.opening.evidence.ept'].sudo().search([
            ('company_id', '=', company.id), ('document_type', '=', 'invoice'),
            ('document_number', 'in', [r['invoice'] for r in receipts.values()])])
        if {(r.document_number, r.allocation_reference.replace(' ', '').upper()) for r in used} & {
                (r['invoice'], r['receipt']) for r in receipts.values()}:
            raise UserError(_('A receipt already has opening-balance evidence for another transaction.'))
        historical = list(receipts)
        if (self.env['sale.order'].sudo().search_count([
                ('shopify_instance_id', '=', self.instance_id.id), ('shopify_order_id', 'in', historical)])
                or self.env['account.payment'].sudo().search_count([
                    ('company_id', '=', company.id), ('shopify_source_order_id', 'in', historical),
                    ('payment_type', '=', 'inbound'), ('state', 'not in', ('canceled', 'rejected'))])):
            raise UserError(_('A historical receipt also identifies an Odoo order or payment. Review possible duplication.'))
        credits = self.payout_transaction_ids.filtered('shop_cash_kind')
        if not credits or len(credits) != len(debits) or set(receipts) & set(payments):
            raise UserError(_('Each Shop Cash credit needs one distinct clearing debit and unique payment sources.'))
        allocations, evidence = {}, []
        for credit in credits.sorted('id'):
            if (credit.shop_cash_kind != 'shop_cash_credit' or credit.shop_cash_detail_error
                    or not credit.transaction_id or credit.transaction_type != 'credit'):
                raise UserError(_('Only fully itemized positive Shop Cash credits qualify for migration review.'))
            statement = self.payout_statement_line_ids.filtered(lambda s: s.payout_line_id == credit)
            if len(statement) != 1 or not _posted(statement.move_id, company, currency):
                raise UserError(_('A Shop Cash credit needs one posted payout statement.'))
            counterpart = statement.line_ids.filtered(lambda line: line.account_id == transit)
            debit = _opposite(counterpart, -credit.amount, currency)
            if debit not in debits or credit.transaction_id not in re.findall(r'\b[0-9]+\b', debit.name or ''):
                raise UserError(_('The clearing debit does not identify balance transaction %s.', credit.transaction_id))
            debits -= debit
            entries = self._checked_shop_cash_entries(credit)
            expected = set()
            for entry in entries:
                ref = entry.get('order_id')
                if not ref or ref in allocations or entry.get('transaction_id'):
                    raise UserError(_('Historical credits require distinct order-level allocations without transaction IDs.'))
                row, payment = receipts.get(ref), payments.get(ref)
                if row:
                    expected.add(row['receipt'])
                    if row['balance_id'] != credit.transaction_id or row['receipt_date'] >= cutover:
                        raise UserError(_('The balance transaction or receipt date differs for order %s.', ref))
                    amount = row['amount']
                elif payment:
                    amount = payment.amount
                else:
                    raise UserError(_('Missing historical receipt or reconciled Shop Cash payment for order %s.', ref))
                if decimal_amount(entry['amount']) != decimal_amount(amount) or amount <= 0:
                    raise UserError(_('Shop Cash amount mismatch for order %s.', ref))
                allocations[ref] = dict(
                    payout_id=self.id, instance_id=self.instance_id.id, company_id=company.id,
                    transaction_id=credit.id, move_id=move.id, account_id=account.id, cutover_date=cutover,
                    order_ref=ref, receipt=row and row['receipt'], invoice=row and row['invoice'],
                    receipt_date=row and row['receipt_date'], payment_id=payment and payment.id,
                    currency_id=currency.id, amount=amount)
            labels = re.findall(r'\bP[0-9]+\b', debit.name or '')
            if sorted(expected) != sorted(labels):
                raise UserError(_('The A2000 receipt references differ on %s.', credit.transaction_id))
            evidence.append([credit.id, credit.transaction_id, credit.fee, credit.net_amount, statement.id,
                             sorted(entries, key=lambda entry: entry['order_id'])])
        if debits or set(allocations) != set(receipts) | set(payments):
            raise UserError(_('Unused receipt, payment or clearing line. Review the allocation list.'))
        stamp = fingerprint([self.payout_reference_id, self.payout_date, bank_match, evidence, allocations,
                             [(line.id, line.name, line.account_id.id, line.balance,
                               line.matched_debit_ids.ids, line.matched_credit_ids.ids)
                              for line in move.line_ids.sorted('id')]])
        return [dict(values, snapshot=stamp) for values in allocations.values()]

    def _check_shop_cash_migration(self):
        self.ensure_one()
        matches = self.sudo().shop_cash_match_ids
        if not matches:
            return self.env['shopify.payout.report.line.ept']
        receipts = {r.order_ref: dict(balance_id=r.transaction_id.transaction_id, invoice=r.invoice,
                                     receipt=r.receipt, receipt_date=r.receipt_date, amount=r.amount)
                    for r in matches if r.receipt}
        plan = self._migration_plan(self.env['account.move'].browse(matches.move_id.ids),
                                    self.env['account.account'].browse(matches.account_id.ids),
                                    matches[0].cutover_date, receipts)
        if len(matches) != len(plan) or any(row.snapshot != plan[0]['snapshot'] for row in matches):
            raise UserError(_('Historical Shop Cash evidence has changed. Review the original reconciliation.'))
        return self.env['shopify.payout.report.line.ept'].browse(matches.transaction_id.ids)

    def _migration_needs_review(self):
        if not self.sudo().shop_cash_match_ids:
            return False
        try:
            self._check_shop_cash_migration()
        except UserError:
            return True
        return False

    def _reprocess_imported_bank_statement(self):
        if not self.sudo().shop_cash_match_ids:
            return super()._reprocess_imported_bank_statement()
        # Never reset a reviewed clearing journal or create replacement payments on reimport.
        return self.process_bank_statement()

    def process_bank_statement(self):
        if not self.sudo().shop_cash_match_ids:
            return super().process_bank_statement()
        self.ensure_one()
        self._lock_settlement_payouts()
        self._check_settlement_transactions()
        if self.settlement_status != 'matched':
            raise UserError(_('Review the historical Shop Cash bank settlement before reprocessing.'))
        self.write({'state': 'validated', 'reimport_reconciliation_issue': False})
        return True
