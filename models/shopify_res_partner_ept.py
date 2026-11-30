# -*- coding: utf-8 -*-
# See LICENSE file for full copyright and licensing details.
from psycopg2.errors import UniqueViolation

from odoo import _, api, Command, fields, models, tools


class ShopifyResPartnerEpt(models.Model):
    _name = "shopify.res.partner.ept"
    _description = "Shopify Res Partner"

    partner_id = fields.Many2one("res.partner", ondelete="cascade")
    ecom_partner_id = fields.Many2one("res.partner", string="Customer for New Shopify Orders", ondelete="restrict",
                                     copy=False, help="The original customer remains available for historical orders.")
    shopify_instance_id = fields.Many2one("shopify.instance.ept", "Instances")
    shopify_customer_id = fields.Char(index=True)
    # Enforce uniqueness on new imports without rewriting ambiguous legacy mappings.
    import_managed = fields.Boolean(copy=False, readonly=True)

    def init(self):
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS shopify_res_partner_ept_import_identity_uniq
            ON shopify_res_partner_ept (shopify_instance_id, shopify_customer_id)
            WHERE import_managed
        """)

    @api.model
    @tools.ormcache("field_name")
    def _get_ecom_classification_id(self, field_name):
        field = self.env["res.partner"]._fields.get(field_name)
        if not field or field.type != "many2one":
            return False

        classification = self.env[field.comodel_name]
        domain = [(classification._rec_name, "=ilike", "Ecom")]
        if "x_active" in classification._fields:
            domain.append(("x_active", "=", True))

        return classification.sudo().search(domain, limit=1).id

    @api.model
    def _get_ecom_customer_channel_vals(self):
        field_name = "x_studio_customer_channel"
        ecom_id = self._get_ecom_classification_id(field_name)
        return {field_name: ecom_id} if ecom_id else {}

    @api.model
    def _get_ecom_customer_type_vals(self):
        field_name = "x_studio_customer_type"
        ecom_id = self._get_ecom_classification_id(field_name)
        return {field_name: ecom_id} if ecom_id else {}

    def _log_customer_import_failure(self, instance, queue_line, message):
        order_line = queue_line if self.env.context.get("order_data_queue") else False
        customer_line = queue_line if self.env.context.get("customer_data_queue") else False
        self.env["common.log.lines.ept"].create_common_log_line_ept(
            shopify_instance_id=instance.id, module="shopify_ept", model_name="res.partner",
            message=message, shopify_order_data_queue_line_id=order_line.id if order_line else False,
            shopify_customer_data_queue_line_id=customer_line.id if customer_line else False,
            order_ref=order_line.shopify_order_id if order_line else False,
        )
        return False

    def _shopify_order_partner_issue(self, partner, instance):
        commercial = partner.commercial_partner_id
        if not partner or not partner.active or not commercial.active:
            return _("The mapped Odoo contact or commercial account is missing or archived.")
        if (partner | commercial).company_id - instance.shopify_company_id:
            return _("The mapped Odoo contact or commercial account belongs to another company.")
        return None

    def _ecom_order_partner_status(self, partner, channel_vals):
        """Return None when the configured fields do not classify the account."""
        commercial = partner.commercial_partner_id
        for field_name, ecom_id in channel_vals.items():
            if commercial[field_name].id not in (False, ecom_id) or partner[field_name].id not in (False, ecom_id):
                return False
            if commercial[field_name].id == ecom_id:
                return True

        # Older Shopify imports populated Customer Type before Customer Channel was introduced.
        legacy_type_vals = self._get_ecom_customer_type_vals()
        for field_name, ecom_id in legacy_type_vals.items():
            if commercial[field_name].id not in (False, ecom_id) or partner[field_name].id not in (False, ecom_id):
                return False
            if commercial[field_name].id == ecom_id:
                return True
        return None if (channel_vals or legacy_type_vals) else True

    def _mapped_partner_for_order(self, order_partner):
        """Use the Ecom account when the exact Odoo order is already assigned to it."""
        if (len(self) == 1 and order_partner and self.ecom_partner_id
                and self.ecom_partner_id.commercial_partner_id == order_partner.commercial_partner_id):
            return self.ecom_partner_id
        return self.partner_id

    def _keeps_historical_order_partner(self, order_partner):
        return (len(self) == 1 and self.partner_id.commercial_partner_id == order_partner.commercial_partner_id
                and (bool(self.ecom_partner_id) or self._ecom_order_partner_status(
                    self.partner_id, self._get_ecom_customer_channel_vals()) is not True))

    def _create_ecom_order_partner(self, vals, instance, classification_vals):
        self.ensure_one()
        # Customer and order queues can encounter the same legacy mapping concurrently.
        with self.env.cr.savepoint():
            self.env.cr.execute("SELECT id FROM shopify_res_partner_ept WHERE id = %s FOR UPDATE", [self.id])
            self.invalidate_recordset(["ecom_partner_id"])
            if not self.ecom_partner_id:
                legacy = self.partner_id
                email = vals.get("email") or legacy.email
                phone = vals.get("phone") or False
                name = self._shopify_contact_name(vals) or legacy.name or email or phone
                self.ecom_partner_id = self._create_shopify_contact(vals, instance, name, email, phone, classification_vals)
        return self.ecom_partner_id

    def _shopify_contact_name(self, vals):
        return " ".join(filter(None, (vals.get("first_name"), vals.get("last_name")))).strip()

    def shopify_create_contact_partner(self, vals, instance, queue_line=None, *, historical_partner=None):
        """Resolve the Shopify identity before using any customer details to create a contact."""
        customer_id = str(vals.get("id") or "").strip()
        if not customer_id:
            return self._log_customer_import_failure(instance, queue_line, _(
                "Shopify did not provide a customer ID. Verify the customer in Shopify and retry the import."))

        partner_obj = self.env["res.partner"]
        channel_vals = self._get_ecom_customer_channel_vals()
        mappings = self._find_shopify_customer_mapping(customer_id, instance.id)
        if mappings:
            partner = mappings.ecom_partner_id or mappings.partner_id
            if len(mappings) != 1:
                issue = _("Multiple Odoo mappings exist for this store and Shopify customer ID.")
            else:
                issue = self._shopify_order_partner_issue(partner, instance)
                if not issue:
                    status = self._ecom_order_partner_status(partner, channel_vals)
                    if status is False and not mappings.ecom_partner_id:
                        return mappings._create_ecom_order_partner(
                            vals, instance, channel_vals or self._get_ecom_customer_type_vals())
                    if status is not True:
                        issue = _("The mapped Odoo account has no compatible Ecom classification.")
            if issue:
                return self._log_customer_import_failure(instance, queue_line, _(
                    "Shopify customer %(customer)s could not be imported. %(issue)s "
                    "Review the customer mapping before retrying this import.",
                    customer=customer_id, issue=issue))
            if "tags" in vals:
                tag_ids = [partner_obj.create_or_search_tag(tag) for tag in (vals.get("tags") or "").split(",") if tag]
                partner.category_id = [Command.set(tag_ids)]
            return partner

        email = vals.get("email") or False
        phone = vals.get("phone") or False
        name = self._shopify_contact_name(vals) or email or phone
        if not name and not historical_partner:
            return self._log_customer_import_failure(instance, queue_line, _(
                "Shopify did not provide a name, email, or phone for customer %(customer)s. "
                "Verify the customer in Shopify and retry the import.", customer=customer_id))

        try:
            with self.env.cr.savepoint():
                mapping = self.create({
                    "shopify_instance_id": instance.id,
                    "shopify_customer_id": customer_id,
                    "import_managed": True,
                })
                mapping.partner_id = historical_partner or self._create_shopify_contact(
                    vals, instance, name, email, phone, channel_vals or self._get_ecom_customer_type_vals())
        except UniqueViolation as error:
            if error.diag.constraint_name != "shopify_res_partner_ept_import_identity_uniq":
                raise
            return self._log_customer_import_failure(instance, queue_line, _(
                "Shopify customer %(customer)s was mapped by another import. Retry to use the new mapping.",
                customer=customer_id))
        return mapping.partner_id

    def _create_shopify_contact(self, vals, instance, name, email, phone, classification_vals):
        partner_obj = self.env["res.partner"]
        address = vals.get("default_address") or {}
        tag_ids = [partner_obj.create_or_search_tag(tag) for tag in (vals.get("tags") or "").split(",") if tag]
        partner_vals = self.shopify_prepare_partner_vals(address, instance)
        partner_vals.update(classification_vals, name=name, email=email, customer_rank=1, is_shopify_customer=True,
                            type="contact", category_id=[Command.set(tag_ids)],
                            phone=partner_vals.get("phone") or phone)
        if instance.import_customer_as_company and address.get("company"):
            company = partner_obj.create(dict(classification_vals, name=address["company"], email=email,
                                              is_company=True, customer_rank=1, is_shopify_customer=True))
            partner_vals["parent_id"] = company.id
        return partner_obj.create(partner_vals)

    def _find_shopify_customer_mapping(self, customer_id, instance_id):
        return self.search([("shopify_customer_id", "=", customer_id),
                            ("shopify_instance_id", "=", instance_id)], limit=2)

    def search_shopify_partner(self, shopify_customer_id, shopify_instance_id):
        """ This method is used to search the shopify partner.
            :param shopify_customer_id: Id of shopify customer which receive from customer response.
            @author: Haresh Mori @Emipro Technologies Pvt. Ltd on date 27 October 2020 .
            Task_id: 167537
        """
        if shopify_customer_id:
            mappings = self._find_shopify_customer_mapping(str(shopify_customer_id), shopify_instance_id)
            if len(mappings) == 1:
                return mappings.ecom_partner_id or mappings.partner_id
        return False

    @api.model
    def shopify_create_or_update_address(self, instance, shopify_customer_data, parent_partner, partner_type="contact"):
        """
        Creates or updates existing partner from Shopify customer's data.
        @author: Maulik Barad on Date 09-Sep-2020.
        """
        partner_obj = self.env["res.partner"]
        parent_partner = parent_partner.commercial_partner_id

        first_name = shopify_customer_data.get("first_name")
        last_name = shopify_customer_data.get("last_name")

        if not first_name and not last_name:
            return False

        company_name = shopify_customer_data.get("company") if not instance.import_customer_as_company else False
        partner_vals = self.shopify_prepare_partner_vals(shopify_customer_data)
        address_key_list = ["name", "street", "street2", "city", "zip", "phone", "state_id", "country_id"]

        if company_name:
            address_key_list.append("company_name")
            partner_vals["company_name"] = company_name

        partner = partner_obj._find_partner_ept(partner_vals, address_key_list,
                                                [("parent_id", "=", parent_partner.id), ("type", "=", partner_type)])

        if partner:
            if parent_partner.email and partner.email != parent_partner.email:
                partner.write({'email': parent_partner.email})
            return partner

        partner_vals.update({"type": partner_type, "parent_id": parent_partner.id})
        if parent_partner.email:
            partner_vals.update({'email': parent_partner.email})
        partner = partner_obj.create(partner_vals)
        if company_name:
            partner.company_name = company_name
        return partner

    def shopify_prepare_partner_vals(self, vals, instance=False):
        """
        This method used to prepare a partner vals.
        @param : self,vals
        @return: partner_vals
        @author: Haresh Mori @Emipro Technologies Pvt. Ltd on date 29 August 2020 .
        Task_id: 165956
        @change : pass lang on vals by Nilam Kubavat for task id : 190111 at 19/05/2022
        """
        partner_obj = self.env["res.partner"]

        first_name = vals.get("first_name")
        last_name = vals.get("last_name")
        #name = "%s %s" % (first_name, last_name)

        name = ""
        if first_name:
            name = "%s" % first_name
        if last_name:
            name += " %s" % last_name if name else "%s" % last_name

        zipcode = vals.get("zip")
        state_code = vals.get("province_code")

        country_code = vals.get("country_code")
        country = partner_obj.get_country(country_code)

        state = partner_obj.create_or_update_state_ept(country_code, state_code, zipcode, country)

        partner_vals = {
            "email": vals.get("email") or False,
            "name": name,
            "phone": vals.get("phone"),
            "street": vals.get("address1"),
            "street2": vals.get("address2"),
            "city": vals.get("city"),
            "zip": zipcode,
            "state_id": state and state.id or False,
            "country_id": country and country.id or False,
            "is_company": False,
            'lang': instance.shopify_lang_id.code if instance != False else None,
        }
        update_partner_vals = partner_obj.remove_special_chars_from_partner_vals(partner_vals)
        return update_partner_vals
