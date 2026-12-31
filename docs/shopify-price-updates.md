# Shopify price updates

Use **Shopify → Products → Update Prices** as a Shopify Manager. You can also select mapped rows under **Product Variants** and click **Update Prices**. Each run belongs to one store.

## Schedule a midnight Sales Price import

1. Before the import, choose the store and scope. Paste exact Shopify SKUs, select Odoo product categories including their descendants, or select **All mapped Shopify products**.
2. Select **Schedule new Sales Prices as they change**. Confirm the date is the next calendar day and the store time is **00:00**. The editable time uses your Odoo user time zone. The default watch period is 60 minutes.
3. Click **Preview Prices**. Larger selections finish in the background. Use **Refresh** or reopen **Price Update History**. The preview shows each current Shopify price and the Odoo Sales Price captured when the preview was requested. New amounts are blank until detected.
4. Check the eligible SKUs, blocked rows, currency, and store time. Click **Approve SKU List and Schedule** before the start time. This authorizes future amounts without another review. A preview by itself never publishes.
5. Confirm the run is **Queued**. At or after the start, the Odoo worker checks for changes approximately once a minute. Review results in **Price Update History → View Variants**. Filter by status, SKU or product class. Use **Cancel Remaining** to stop an approved run between batches. Already published prices stay in place.

Each eligible Shopify variant can update once. The first positive Sales Price detected during the watch period that differs from the Odoo preview becomes its target. Changes made between preview and midnight also qualify. A difference between Shopify and an unchanged Odoo price does not trigger an update. Load final values in one step to avoid publishing interim amounts. The worker does not change prices in Odoo or initiate the upstream import.

## One SKU on multiple listings

The SKU filter, including the shortcut from **Product Variants**, finds all matching mappings in the store. When several Shopify variants share one Odoo product, each distinct Shopify variant ID gets its own row, live price check and result. Active, draft and unlisted versions are eligible. Archived listings are skipped. A repeated Shopify variant ID or one SKU linked to conflicting Odoo products is blocked for review.

If a previous preview blocked a shared SKU, click **New Preview** after the upgrade and review the resulting variant IDs. Previously approved runs keep their original scope.

This is a one-time run. It depends on Odoo cron workers and Shopify availability. Processing can start after midnight and batches can finish after the watch period. If the import misses the window, preview the current prices again and use the immediate action after review.

## Review known amounts

Choose **Push previewed prices after approval** or **Schedule previewed prices** when the new Sales Prices are already in Odoo. Only changed, eligible prices will be queued. If a price changes in Odoo after the preview, that row is blocked until a new preview is approved.

## What the connector sends

The price source is the Odoo variant Sales Price (template price plus variant extras), rounded in the company currency. There is no currency conversion or pricelist lookup. The Shopify update contains only the product ID and the selected variant IDs and selling prices. It never calls the general product exporter. Compare-at prices, stock, overselling, images, descriptions, publication and other page fields are omitted. Existing Shopify webhooks and third-party automations continue to operate independently.

Only active connector mappings are considered. Shopify products missing from Odoo must be mapped separately. Draft products can be repriced without publishing them. Archived products, ambiguous mappings, invalid prices and SKU mismatches are skipped. Before sending, the worker rechecks the store, product, variant, SKU, currency and price. A conflicting Shopify edit blocks that row. Review failures before creating a new preview. If a response is lost, the next attempt reads Shopify again and skips any price already at the target.

## Installation

Upgrade the existing Odoo 18 module `shopify_ept` and verify that **Shopify: prepare and process approved price updates** is active under Scheduled Actions. The Shopify instance needs its canonical myshopify.com host, an Admin API token with product read and write access, and the correct store time zone. Validate a small preview first. Installing the upgrade does not approve or schedule any price changes.
