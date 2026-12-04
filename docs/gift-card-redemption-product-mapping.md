# Gift card redemption product mapping

Shopify instance > Discount Code Mapping > Gift Card Redemption Products.

Add a row for an already configured redemption tag and choose the associated Odoo service product. If the original gift card exists as an inventory-tracked physical product, leave that product and its stock valuation alone and create a separate redemption-only service SKU (after confirming the accounting team's desired reporting structure). The service must be active, invoice on ordered quantities, and belong to the instance company or be shared. Both distinct gift-card revenue accounts must be configured before importing a mapped redemption.

The existing tag numeric-value rule and discount allocation stay unchanged. Both accounting-only lines use the mapped service product, with equal and opposite tax-free amounts and the same deferred-revenue/revenue account overrides. Unmapped tags keep the current generic gift-card product and existing behavior. The native Shopify gift-card payment gateway and actual issuance are unchanged. No migration/backfill is performed for historical orders or posted invoices.

Example: GIFT135A maps to a non-stock service product for that series. A $269 fully discounted order still has its $269 product and -$269 discount lines, plus -$135 deferred-revenue and +$135 sales-recognition lines using the selected service SKU. There is no additional shipment or COGS from the service lines.
