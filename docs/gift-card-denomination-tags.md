# Gift-card denomination tag cutover

1. Configure each approved denomination (for example, `GIFT110`) as an exact
   **Gift Card Redemption Tag** for the Shopify instance in Odoo. If all
   variants share a redemption product, map the denomination to the active,
   non-stock accounting service product. Verify the deferred revenue and
   revenue accounts before switching Shopify.
2. Keep existing explicit suffixed mappings during the transition. A Shopify
   tag such as `GIFT110B` can fall back to an approved `GIFT110` setting;
   an explicitly configured `GIFT110B` wins when present. An unconfigured
   `GIFT110` does not match a configured `GIFT110B`. Shopify should send
   one denomination tag per approved redemption and leave finance/promo tags
   separate. Orders with competing recognized mappings require review.
3. On a new import, verify one balancing pair on the order and the invoice:
   debit deferred revenue, credit revenue, correct amount/product, unchanged
   order total, and ordinary merchandise COGS. Check a finance/promo order
   separately to ensure no gift-card transfer was added.

This applies to new imports only. Do not reimport or modify posted orders;
review historical differences with Finance separately.
