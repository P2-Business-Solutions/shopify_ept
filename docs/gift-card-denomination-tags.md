# Gift-card redemption tags and product selection

1. Configure the denomination (for example, `GIFT110`) as a **Gift Card
   Redemption Tag** on the Shopify instance. The configured tag authorizes
   the accounting transfer and sets its amount. A discount code alone does
   not authorize a transfer.
2. For a code like `GIFT110B-EXAMPLE`, the connector uses `GIFT110B` to select
   the accounting product. An existing explicit mapping for that variant
   takes precedence. Otherwise set the product's **Internal Reference** to
   `GIFT110B`; no extra tag or mapping row is required. Keep the product
   active, shared or assigned to the instance company, and set its type to
   **Service** and its invoicing policy to **Ordered quantities**. Ensure the
   two revenue accounts are distinct.
3. Codes without a variant leave the existing tag-based mapping or generic
   product in place. Legacy suffixed tags still match an approved base
   denomination. A conflicting code, competing variants, or a missing,
   ambiguous, or invalid variant product requires review before import.
4. On a new test order, verify the order and invoice use the specific product
   on both balancing lines, with the configured denomination debited to
   deferred revenue and credited to revenue. The pair must not change the
   order total or create inventory movements or COGS.

This applies to new imports only. Do not reimport or modify posted orders;
review historical differences with Finance separately.
