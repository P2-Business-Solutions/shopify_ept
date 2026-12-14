"""Optional instance-scoped products for tag-based gift card accounting."""
import re

from odoo import api, fields, models, _
from odoo.exceptions import ValidationError, UserError


class ShopifyGiftCardRedemptionMapping(models.Model):
    _name = "shopify.gift.card.redemption.mapping.ept"
    _description = "Shopify Gift Card Redemption Product Mapping"
    _check_company_auto = True

    instance_id = fields.Many2one("shopify.instance.ept", required=True, ondelete="cascade")
    company_id = fields.Many2one(
        "res.company", related="instance_id.shopify_company_id", store=True, readonly=True,
    )
    tag_id = fields.Many2one(
        "crm.tag", ondelete="restrict", string="Fallback Redemption Tag",
        help="Legacy mapping used when no specific discount code prefix is found.",
    )
    discount_code_prefix = fields.Char(
        string="Discount Code Prefix",
        help="The variant part before the first hyphen, for example GIFT110B. "
             "The order must still have a configured redemption tag.",
    )
    product_id = fields.Many2one(
        "product.product", string="Redemption Product", required=True, ondelete="restrict", check_company=True,
        domain="[('type', '=', 'service'), ('invoice_policy', '=', 'order'), '|', "
               "('company_id', '=', False), ('company_id', '=', company_id)]",
        help="A non-stock service invoiced on ordered quantities, so recognition never "
             "creates gift card stock moves or COGS.",
    )
    _sql_constraints = [
        ("instance_tag_unique", "unique(instance_id, tag_id)",
         "A gift card redemption tag may have only one product mapping per instance."),
        ("instance_prefix_unique", "unique(instance_id, discount_code_prefix)",
         "A gift card discount code prefix may have only one product mapping per instance."),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        return super().create([self._normalize_prefix_vals(vals) for vals in vals_list])

    def write(self, vals):
        return super().write(self._normalize_prefix_vals(vals))

    @staticmethod
    def _normalize_prefix_vals(vals):
        if "discount_code_prefix" not in vals:
            return vals
        return dict(vals, discount_code_prefix=(vals["discount_code_prefix"] or "").strip().upper() or False)

    @api.constrains("instance_id", "tag_id", "discount_code_prefix", "product_id")
    def _check_mapping(self):
        for mapping in self:
            prefix = mapping.discount_code_prefix
            if prefix:
                if mapping.tag_id or not re.fullmatch(r"GIFT[1-9][0-9]*[A-Z]+", prefix):
                    raise ValidationError(_(
                        "Enter a variant prefix such as GIFT110B, without the full code "
                        "or a fallback redemption tag."
                    ))
            else:
                name = (mapping.tag_id.name or "").strip().upper()
                if not name or name not in {
                    (tag.name or "").strip().upper()
                    for tag in mapping.instance_id.gift_card_redemption_tag_ids
                }:
                    raise ValidationError(_("Enter a discount code prefix or select a configured fallback tag."))
                other = self.search([
                    ("instance_id", "=", mapping.instance_id.id), ("id", "!=", mapping.id),
                ])
                if any((row.tag_id.name or "").strip().upper() == name for row in other):
                    raise ValidationError(_("A product mapping for this tag already exists."))
            mapping._validate_redemption_product(ValidationError)

    def _validate_redemption_product(self, exception=UserError):
        self.ensure_one()
        self._validate_product(self.product_id, self.company_id, exception)

    @api.model
    def _validate_product(self, product, company, exception=UserError):
        if (not product.active or product.type != "service"
                or product.invoice_policy != "order"
                or (product.company_id and product.company_id != company)):
            raise exception(_(
                "Gift card redemption product %(product)s must be an active, non-stock "
                "service invoiced on ordered quantities in the Shopify instance company.",
                product=product.display_name,
            ))

    @api.model
    def _product_for_tag(self, instance, tag_name):
        normalized = (tag_name or "").strip().upper()
        mappings = instance.gift_card_redemption_mapping_ids.filtered(
            lambda mapping: (mapping.tag_id.name or "").strip().upper() == normalized
        )
        if len(mappings) > 1:
            raise UserError(_("Multiple gift card product mappings match the same redemption tag."))
        if not mappings:
            return self.env["product.product"]
        mappings._validate_redemption_product()
        self._validate_accounts(instance)
        return mappings.product_id

    @api.model
    def _validate_accounts(self, instance):
        if (not instance.gift_card_deferred_revenue_account_id
                or not instance.gift_card_revenue_account_id
                or instance.gift_card_deferred_revenue_account_id == instance.gift_card_revenue_account_id):
            raise UserError(_("Configure distinct deferred revenue and revenue accounts before mapping gift cards."))

    @api.model
    def _product_for_discount_prefix(self, instance, prefix):
        explicit = instance.gift_card_redemption_mapping_ids.filtered_domain([
            ("discount_code_prefix", "=", prefix),
        ])
        if explicit:
            explicit._validate_redemption_product()
            self._validate_accounts(instance)
            return explicit.product_id
        # Preserve existing variant tag mappings and service SKU lookup.
        mapped = self._product_for_tag(instance, prefix)
        if mapped:
            return mapped
        company = instance.shopify_company_id
        products = self.env["product.product"].with_company(company).search([
            ("default_code", "=ilike", prefix),
            ("company_id", "in", [False, company.id]),
        ])
        products = products.filtered(lambda p: p.company_id == company) or products
        if len(products) != 1:
            raise UserError(_("Expected one active Odoo product with gift card reference %(prefix)s.",
                              prefix=prefix))
        self._validate_product(products, company)
        self._validate_accounts(instance)
        return products
