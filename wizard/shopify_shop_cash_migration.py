"""Accounting manager review of already settled historical Shop Cash."""
import csv
import io
import re
from datetime import date

from odoo import fields, models, _
from odoo.exceptions import AccessError, UserError

from ..models.shopify_shop_cash_utils import decimal_amount

COLUMNS = 'balance_id,order_id,invoice,receipt,date,amount,currency,status'


class ShopCashReview(models.TransientModel):
    _name = 'shopify.shop.cash.migration.ept'
    _description = 'Review Historical Shop Cash'

    payout_id = fields.Many2one('shopify.payout.report.ept', required=True, readonly=True)
    company_id = fields.Many2one(related='payout_id.instance_id.shopify_company_id')
    move_id = fields.Many2one('account.move', string='Clearing Entry', required=True, check_company=True)
    account_id = fields.Many2one('account.account', string='Opening Cash Account', required=True, check_company=True)
    cutover_date = fields.Date(required=True, default='2026-08-01')
    receipts = fields.Text(required=True, string='Reviewed A2000 Receipts (CSV)')

    def _parse_receipts(self):
        currency = self.payout_id.currency_id
        result, used = {}, set()
        try:
            reader = csv.DictReader(io.StringIO(self.receipts.strip()), strict=True)
            if reader.fieldnames != COLUMNS.split(','):
                raise UserError(_('The first line must be %s', COLUMNS))
            for row in reader:
                ref, receipt = row['order_id'], row['receipt']
                amount = decimal_amount(row['amount'])
                if (None in row or None in row.values() or row['currency'] != currency.name or row['status'] != 'PAID'
                        or not all(re.fullmatch('[1-9][0-9]*', row[key]) for key in ('balance_id', 'order_id', 'invoice'))
                        or not re.fullmatch('P[1-9][0-9]*', receipt) or receipt in used or ref in result
                        or not re.fullmatch(r'[0-9]{1,12}(?:[.][0-9]{1,8})?', row['amount'])
                        or amount <= 0 or amount % decimal_amount(currency.rounding)):
                    raise ValueError()
                used.add(receipt)
                result[ref] = dict(balance_id=row['balance_id'], invoice=row['invoice'], receipt=receipt,
                                   receipt_date=date.fromisoformat(row['date']), amount=float(amount))
        except (ValueError, TypeError, csv.Error, OverflowError) as error:
            raise UserError(_('Invalid or duplicate A2000 receipt on line %s. Check IDs, PAID status, date, amount and currency.',
                              reader.line_num)) from error
        return result

    def action_apply(self):
        self.ensure_one()
        if not self.env.user.has_group('account.group_account_manager'):
            raise AccessError(_('Only an accounting manager can review historical Shop Cash.'))
        self.check_access('read')
        payout = self.payout_id
        with self.env.cr.savepoint():
            payout._lock_settlement_payouts()
            payout._lock_migration_ledger(self.move_id)
            receipts = self._parse_receipts()
            plan = payout._migration_plan(self.move_id, self.account_id, self.cutover_date, receipts)
            existing = payout.shop_cash_match_ids
            if existing:
                if any(row.snapshot != plan[0]['snapshot'] for row in existing):
                    raise UserError(_('This payout has already been reviewed with different evidence.'))
            else:
                claims = self.env['shopify.shop.cash.match.ept']
                if claims.sudo().search_count([
                        '|', '|', ('move_id', '=', self.move_id.id),
                        '&', ('company_id', '=', self.company_id.id), ('receipt', 'in', [r['receipt'] for r in receipts.values()]),
                        '&', ('instance_id', '=', payout.instance_id.id), ('order_ref', 'in', [r['order_ref'] for r in plan])]):
                    raise UserError(_('The clearing entry, receipt or Shop Cash order is already reserved on another payout.'))
                claims._record_matches(plan)
            payout.action_create_settlement_transfer()
            if payout.settlement_status != 'matched' or payout.state != 'validated':
                raise UserError(_('The existing bank settlement could not be verified. Nothing was linked.'))
            payout.reimport_reconciliation_issue = False
            if not existing:
                payout.message_post(body=_(
                    'Verified historical Shop Cash via %(entry)s. Matched %(receipts)s A2000 receipts and '
                    '%(payments)s Odoo payments. Reused bank settlement %(settlement)s. Evidence %(stamp)s.',
                    entry=self.move_id.name, receipts=len(receipts), payments=len(plan) - len(receipts),
                    settlement=payout.settlement_move_id.name, stamp=plan[0]['snapshot']))
        return {'type': 'ir.actions.client', 'tag': 'reload'}
