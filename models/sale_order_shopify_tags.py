from markupsafe import Markup

from odoo import _, fields, models
from odoo.exceptions import AccessError, UserError

from .. import shopify
from .shopify_order_utils import (
    compare_shopify_order_revisions,
    normalize_shopify_tags,
    shopify_order_tag_names,
    shopify_order_tag_snapshot,
)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    shopify_order_type_source = fields.Selection(
        [("shopify", "Shopify tags"), ("manual", "Manual")],
        string="Order Type Source", readonly=True, copy=False,
        help="Orders imported before tag classification was tracked have an unknown source.",
    )
    shopify_source_tag_ids = fields.Many2many(
        "crm.tag", "sale_order_shopify_source_tag_rel", "order_id", "tag_id",
        copy=False, readonly=True,
    )
    shopify_tag_revision = fields.Json(copy=False, readonly=True)
    shopify_order_webhook_revision = fields.Json(copy=False, readonly=True)
    shopify_order_type_review_id = fields.Many2one(
        "sale.order.type", string="Proposed Shopify Order Type", copy=False, readonly=True,
    )
    shopify_order_type_review_reason = fields.Selection(
        [
            ("accounting", "Accounting review required"),
            ("shipping", "Shipping review required"),
            ("source", "Order type source unknown"),
            ("mapping", "Order type configuration requires review"),
        ],
        string="Shopify Order Type Review", copy=False, readonly=True, index=True,
    )
    shopify_classification_lock = fields.Boolean(copy=False, readonly=True)

    def write(self, vals):
        if "order_type_id" in vals and "shopify_order_type_source" not in vals:
            shopify_orders = self.filtered("shopify_instance_id")
            if shopify_orders:
                super(SaleOrder, shopify_orders).write({**vals, "shopify_order_type_source": "manual"})
                other_orders = self - shopify_orders
                return super(SaleOrder, other_orders).write(vals) if other_orders else True
        return super().write(vals)

    def _lock_shopify_order_classification(self):
        """Make concurrent classification, invoicing and delivery retry from fresh state."""
        orders = self.filtered("shopify_instance_id")
        for order_id in sorted(orders.ids):
            self.env.cr.execute(
                """UPDATE sale_order
                      SET shopify_classification_lock = NOT COALESCE(shopify_classification_lock, FALSE)
                    WHERE id = %s""",
                [order_id],
            )

    def action_confirm(self):
        self._lock_shopify_order_classification()
        return super().action_confirm()

    def _create_invoices(self, grouped=False, final=False, date=None):
        self._lock_shopify_order_classification()
        return super()._create_invoices(grouped=grouped, final=final, date=date)

    def action_keep_shopify_order_type(self):
        self.ensure_one()
        if not self.shopify_instance_id or not self.shopify_order_type_review_reason:
            return
        if (self.shopify_order_type_review_reason == "accounting"
                and not self.env.user.has_group("account.group_account_user")):
            raise AccessError(_("An accounting user must review this Shopify order."))
        self.write({
            "shopify_order_type_source": "manual",
            "shopify_order_type_review_reason": False,
            "shopify_order_type_review_id": False,
        })
        self._message_log(body=_("Kept order type %s as a manual selection.", self.order_type_id.display_name))

    def _shopify_classification_accounting_moves(self):
        refunds = self.env["account.move"].sudo().search([("shopify_refund_order_id", "=", self.id)])
        payments = self.env["account.payment"].sudo().search([("shopify_cash_order_id", "=", self.id)])
        return (self.sudo().invoice_ids | refunds | payments.move_id).filtered(
            lambda move: move.state != "cancel" or move.posted_before
        )

    def _record_shopify_order_type_review(self, proposed_type, reason, snapshot, matched_tag, accounting_moves):
        self.ensure_one()
        if (self.shopify_order_type_review_id == proposed_type
                and self.shopify_order_type_review_reason == reason):
            return
        self.write({
            "shopify_order_type_review_id": proposed_type.id,
            "shopify_order_type_review_reason": reason,
        })
        reason_label = dict(self._fields["shopify_order_type_review_reason"]._description_selection(self.env))[reason]
        self._message_log(body=Markup("<p>%s</p><p>%s</p>") % (
            reason_label,
            _("Shopify order %(order)s. Current type: %(current)s. Proposed type: %(proposed)s. "
              "Matched tag: %(tag)s. Shopify revision: %(revision)s. Accounting documents: %(documents)s. "
              "Transfers: %(transfers)s.",
              order=self.shopify_order_id, current=self.order_type_id.display_name or "-",
              proposed=proposed_type.display_name or "-", tag=matched_tag or "-",
              revision=", ".join(snapshot["revision"].values()) or "-",
              documents=", ".join(accounting_moves.mapped("display_name")) or "-",
              transfers=", ".join(self.picking_ids.mapped("name")) or "-"),
        ))

    def _reconcile_shopify_order_tags(self, order_data, instance):
        """Return True when the update needs review before ordinary workflow can run."""
        self.ensure_one()
        snapshot = shopify_order_tag_snapshot(order_data)
        if not snapshot:
            return bool(self.shopify_order_type_review_reason
                        and (self.shopify_order_type_review_reason == "accounting"
                             or self.shopify_order_type_source != "manual"))
        previous = self.shopify_tag_revision or {}
        relation = compare_shopify_order_revisions(snapshot["revision"], previous)
        if relation == -1:
            return False

        source_tags = snapshot["tags"]
        tag_names = normalize_shopify_tags(source_tags)
        previous_names = normalize_shopify_tags(self.shopify_source_tag_ids.mapped("name"))
        shipping_data = order_data
        if (order_data.get("_shopify_tag_conflict")
                or self.shopify_tag_revision is not None and self.shopify_tag_revision is not False
                and relation in (0, None) and tag_names != previous_names):
            shipping_data, snapshot = self._read_current_shopify_order_tags(
                self.shopify_order_id, instance, previous, snapshot["revision"],
            )
            source_tags = snapshot["tags"]
            tag_names = normalize_shopify_tags(source_tags)

        vals = {}
        if tag_names != previous_names:
            remote_tags = self.env["crm.tag"].browse([
                self.create_or_search_sale_tag(tag) for tag in shopify_order_tag_names(source_tags)
            ])
            vals.update({
                "shopify_source_tag_ids": [fields.Command.set(remote_tags.ids)],
                "tag_ids": [fields.Command.set(((self.tag_ids - self.shopify_source_tag_ids) | remote_tags).ids)],
            })
        if snapshot["revision"] != previous or not self.shopify_tag_revision:
            vals["shopify_tag_revision"] = snapshot["revision"]
        if vals:
            self.write(vals)

        if (self.shopify_order_type_source == "shopify" and tag_names == previous_names
                and not self.shopify_order_type_review_reason):
            return False
        match = self._get_shopify_order_type_mapping({"tags": source_tags}, instance)
        proposed_type = match.order_type_id or instance.shopify_default_order_type_id
        if proposed_type == self.order_type_id or self.shopify_order_type_source == "manual":
            if self.shopify_order_type_review_reason == "accounting":
                return True
            if self.shopify_order_type_review_reason:
                self.write({"shopify_order_type_review_reason": False, "shopify_order_type_review_id": False})
            return False

        accounting_moves = self._shopify_classification_accounting_moves()
        reason = self._shopify_order_type_review_reason(proposed_type, accounting_moves)
        if reason:
            self._record_shopify_order_type_review(proposed_type, reason, snapshot, match.shopify_tag, accounting_moves)
            return True

        self.write({
            "order_type_id": proposed_type.id,
            "shopify_order_type_source": "shopify",
            "shopify_order_type_review_reason": False,
            "shopify_order_type_review_id": False,
        })
        self._refresh_shopify_order_type_carrier(shipping_data, instance)
        return False

    def _read_current_shopify_order_tags(self, order_id, instance, *revisions):
        instance.connect_in_shopify()
        current = shopify.Order.find(order_id).to_dict()
        snapshot = shopify_order_tag_snapshot(current)
        if not snapshot or any(
            compare_shopify_order_revisions(snapshot["revision"], revision) == -1 for revision in revisions
        ):
            raise UserError(_("Shopify did not return a current tag snapshot for this order. Retry the update."))
        return current, snapshot

    def _shopify_order_type_review_reason(self, proposed_type, accounting_moves):
        if (accounting_moves
                or self.picking_ids.filtered(lambda picking: picking.state == "done")
                or self.order_line.move_ids.filtered(lambda move: move.state == "done")):
            return "accounting"
        if (self.picking_ids.filtered(lambda picking: picking.state != "cancel" and picking.carrier_tracking_ref)
                or self.order_line.move_ids.filtered(lambda move: move.state != "cancel" and move.tracking_reference)):
            return "shipping"
        if self.shopify_order_type_source != "shopify":
            return "source"
        if (not proposed_type or not proposed_type.active
                or proposed_type.company_id and proposed_type.company_id != self.company_id):
            return "mapping"
        return False

    def _refresh_shopify_order_type_carrier(self, order_data, instance):
        """Reuse shipping mappings and update open shipments without changing their charges."""
        if order_data.get("shipping_lines"):
            self.update_shopify_shipping_lines_ept(
                instance, order_data, carrier_only=True,
            )
            return
        if not self.order_line.filtered("is_delivery") and not self.carrier_id:
            return
        instance.connect_in_shopify()
        current = shopify.Order.find(self.shopify_order_id).to_dict()
        if current.get("shipping_lines"):
            self.update_shopify_shipping_lines_ept(
                instance, current, carrier_only=True,
            )
        elif "shipping_lines" not in current:
            raise UserError(_("Shopify did not return shipping options for this order. Retry the update."))
