# Gift-card redemption tags and product selection

1. Configure the denomination (for example, `GIFT110`) as a **Gift Card
   Redemption Tag** on the Shopify instance. The configured tag authorizes
   the accounting transfer and sets its amount. A discount code alone does
   not authorize a transfer.
2. Under **Discount Code Mapping → Gift Card Redemption Products**, add
   **Discount Code Prefix** `GIFT110B` and choose a **Redemption Product**
   such as `GIFT110B-REDEEM`. Leave **Fallback Redemption Tag** blank for this
   row. Use an active Service product invoiced on ordered quantities, shared
   or assigned to the instance company. Do not choose or change the stocked
   card SKU. Explicit prefixes take precedence over existing variant tag
   mappings and the older matching Internal Reference lookup.
3. Codes without a variant leave the existing tag-based mapping or generic
   product in place. Legacy suffixed tags still match an approved base
   denomination. A conflicting code, competing variants, or a missing,
   ambiguous, or invalid variant product requires review before import.
4. On a new test order, verify the order and invoice use the specific product
   on both balancing lines, with the configured denomination debited to
   deferred revenue and credited to revenue. The pair must not change the
   order total or create inventory movements or COGS. The original Shopify
   discount line and ordinary discounts retain their existing handling.

The mapping selects the accounting product, not an individual card balance
or issuance record. It does not change the tag-derived transfer amount.

This applies to new imports only. Do not reimport or modify posted orders;
review historical differences with Finance separately.
