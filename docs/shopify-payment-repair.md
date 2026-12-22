# Shopify cash transactions and payment repair

## Shop Cash during fraud review

From **18.0.3.70**, an accounting manager can open **Preview / Repair Shopify
Payments** on a single flagged, unconfirmed quotation. The quotation must have
no invoices, stock moves or deliveries. Shopify must show a fully paid,
unfulfilled order with no refunds. The two payments must match the quotation's
gateway amounts and transaction IDs. Odoo must already have reconciled the
card receipt to the original Shopify payout charge.

Check that the preview says **Payment only on a flagged quotation** and reuses
the matched card receipt. Verify the Shop Cash capture before using **Apply
Reviewed Repair**. A possible duplicate or a change since preview requires
review. The action records captured money as customer credit, preserves risk
review and any delivery hold, and leaves the quotation unconfirmed. It does
not create an invoice, release a shipment or charge the customer.

Run **Reconcile Bank Statement** on the payout with the pooled Shop Cash
credit. Verify all constituent payments, zero unreconciled transactions and
the existing bank match. A previously matched bank deposit must not be
transferred a second time. Bulk repairs and automatic imports cannot initiate
this quotation repair.

## Prepayments before shipment

Version **18.0.3.47** supports prepayments before shipment, including RX order
#140664. A confirmed, fully paid, unfulfilled order without active invoices or
refunds can record its successful captures now. The captured cash, current Shopify
total and sales order total must agree. Authorizations are excluded: #140664's
$565.65 authorization produces no payment; its $564.95 capture does.

Repair posts the receipt on its source date, linked to the order, and leaves an
unapplied customer credit. Its outstanding entry can immediately reconcile the
payout. No invoice, delivery or manufacturing order is created and the delivery
hold is retained. Canceled invoices are ignored; draft invoices still require review.

When the normal shipment invoice posts, the connector applies that same payment
to its receivable, retaining the original date and existing payout match. This also
works with automatic transaction recording or workflow Register Payment disabled:
an audited prepayment never falls back to a second invoice-sized receipt. A later
workflow call or repeated repair reuses the existing payment. If source history is
unavailable or the invoice is partial/inconsistent, posting succeeds with the invoice
open and the credit retained; the order log explains the review needed. Retry payment
repair after resolving the source or document issue. Refunds before invoicing and
receivables already applied outside the order require review.

Version **18.0.3.46** supports a cash-only refund with explicitly empty refunded-item
and order-adjustment lists when the final Shopify order total, invoice, net cash,
item quantities and tax agree. This includes address/tax corrections such as order
#140582. Repair records the separate refund payment without creating another credit
note. Refunds with supplied components still require those components to explain
the cash amount; original gross invoices still require a supported or reviewed credit.

Version **18.0.3.45** excludes delivery lines from merchandise quantity evidence
when validating a final net invoice. Free shipping retains its Shopify shipping
ID without being mistaken for an item. Invoice totals, tax, source refund evidence
and unknown merchandise checks still apply. Matching net invoice totals still
allow repair to replace an eligible legacy receipt with every successful Shopify
receipt and refund separately for payout reconciliation.

Version **18.0.3.28** adds [bulk payout exception processing](payout-bulk-repair.md),
including historical fulfilled-order refund credits, direct order navigation,
retroactive discount/order-edit refund evidence and independent ready-case execution.

Version 18.0.3.19 can record successful Shopify sales/captures and refunds separately.
It reads Shopify; it never initiates a Shopify charge or refund. Payout settlement
transfers remain a separate step after the underlying cash movements are reconciled.

## Configure the forward flow

Transaction-based recording is **off by default**. Enable **Record Payments from
Shopify Transactions** under Shopify → Configuration → Settings for the instance.
Upgrading does not enable it. While it is off, orders without an audited prepayment
use the previous invoice-balance payment and credit-note flow. An order with an audited
prepayment reuses it when its invoice posts, as described above.

While it is on, an order whose Shopify history cannot be recorded automatically (no
successful charge, a gift card, an unsupported currency, a partial invoice, a journal
without a Manual method) does **not** block delivery validation or order import. No
payment is created, the invoice stays open, and the reason is posted on the order and
in the Shopify logs. Review such orders with **Preview / Repair Shopify Payments**.
Zero-value invoices are skipped because there is no cash to record.

On the order's automatic workflow, enable **Register Payment**. Its gateway must
identify one bank payment journal in the order company and currency. The journal
needs one **Manual** incoming payment method and one **Manual** outgoing payment
method with reconcilable outstanding accounts. Outstanding accounts must be separate
from the journal's bank and suspense accounts. A configured **Refund Payment Journal**
overrides the gateway journal for outgoing refunds and needs the same configuration.

The former credit-note payment checkbox no longer governs cash recording. The workflow's
Register Payment setting governs both receipts and refunds; the settings screen explains
this and exposes the optional refund journal. Existing records are not changed by upgrade.

Each workflow run fetches the order and all pages of its transaction history. Only
successful sale/capture/refund transactions become payments. Authorizations, voids,
and unsuccessful transactions do not. Each payment retains its Shopify transaction,
parent transaction, gateway, original timestamp, currency, and order. The accounting
date for a new payment is the transaction's date in the timezone supplied by Shopify.
From version 18.0.3.23, an existing payment with the exact Shopify transaction ID can
be reused with a different accounting date, including payments recorded when the order
shipped. Its original posting date and existing payout reconciliations are preserved;
the Shopify timestamp remains separate source metadata. Amount, currency, direction,
company, customer, journal, outstanding account and order/document checks still apply.
Legacy payments without a transaction ID still require an exact date match; repair
does not infer their identity from the amount alone. The preview shows both the Shopify
transaction date and the payment's accounting date.

The same Shopify transaction cannot create a second payment for the same instance.
Calls for an order are serialized. Repeated runs reuse correct payments; an old
invoice-sized net payment is an exception that requires the repair preview below.
Gateway records also retain the original successful charges after a refund. Refundable
amounts are recomputed from recorded cash history, so webhook retries and older queue
payloads do not subtract a refund twice or restore an amount already refunded.

## Invoice treatment

For an original charge of 242.10 and a subsequent refund of 45.00:

| Existing documents | Cash and invoice application |
| --- | --- |
| Final invoice 197.10, with evidence that refunded quantities are excluded | Receipt 242.10, refund 45.00; apply 197.10 to the invoice and clear the remaining customer credit with the refund. No extra credit note. |
| Original invoice 242.10 | Receipt 242.10; reuse or create the supported 45.00 credit note and record the 45.00 refund. |

Only customer receivable entries are reconciled during this step. Each payment's
outstanding account remains available to match the charge/refund in its own payout.
The payout matcher can locate an order-linked refund even when the net invoice has
no credit note. Fees and the payout transfer are not booked again by payment repair.

If another refund arrives after a net invoice has been synchronized or repaired,
the immutable audit identifies the refunds already embedded in that invoice. Only
the new refund gets a credit note and outgoing payment. Repeated runs reuse both.

A net amount alone is insufficient proof: the refund's item quantities and monetary
components must explain why the invoice already excludes those items. For original
invoices, automatic credit-note preparation supports uniquely identifiable item lines,
verified tax calculations or the existing separate Shopify tax line, and shipping with
explicitly available refund amounts/taxes. Existing credit notes require the matching
Shopify Refund ID. Presentment-currency components must explicitly match the cash currency.

## Import canceled orders

From version 18.0.3.24, **Import Cancel Orders** queues canceled orders even when
they are missing from Odoo, follows every result page, and uses the normal queue
processor. Shopify's [order API](https://shopify.dev/docs/api/admin-rest/latest/resources/order)
supports `status=cancelled`. The cancellation cron uses the same path. Importing by
Shopify order ID and cancellation webhooks also use this treatment. A cancellation
timestamp is sufficient when the source omits the cancellation reason.

For an order paid, canceled before fulfillment, and fully refunded, the connector
imports the original lines and leaves the sales order **Canceled**. It does not run
the order confirmation, delivery, or invoice workflow. Enable **Record Payments from
Shopify Transactions** on the store and **Register Payment** on the gateway workflow
to record each successful sale/capture and refund as a separate posted payment with
its original amount, date, parent ID and order link. A matching refunded workflow
is used when configured; otherwise a refunded cancellation can use the gateway's
paid workflow for its payment journal configuration.

Canceled-order imports also suppress follower subscriptions, tracked-change
notifications, emails and canceled-order review activities. Accounting audits and
failure reasons remain as internal log notes without sending notifications. The
import never confirms the sale or launches stock rules, so it creates no delivery
or manufacturing orders, including for products with manufacture and make-to-order
routes. Existing completed deliveries remain a manual-review case.

When there is no invoice or credit note and both Shopify and the complete cash
history prove a full refund with no fulfillment, the payments clear each other's
customer receivable entries. No revenue invoice or credit note is created. Each
payment's outstanding entry stays open for its own payout. Existing posted invoices
continue through the original/net invoice checks and supported credit-note flow.
Unpaid authorization/void cancellations create no payments.

Canceled orders with partial refunds, missing cash history, fulfillment history,
ambiguous payments, or incomplete payment configuration remain available for review.
Financial recording rolls back and the queue line stays **Failed**, linked to the
order with its source payload retained. Reprocessing that line or importing the order
again retries the cash history instead of skipping the existing canceled order.
**Preview / Repair Shopify Payments** also supports verified full cancellations
without an invoice. Repeated processing reuses the existing payments.

For PayPal, these payments carry both **Shopify Cash Order** and the exact **Shopify
Order Transaction ID**, which Payment Payout Reconciliation uses without requiring an
invoice. In that app, select the payments and use **Backfill Shopify PayPal References**
to preview and apply each transaction's separate PayPal capture/refund reference and
connection. Then match and post the PayPal activities. The connector does not guess
a PayPal connection or substitute the capture reference for the refund reference.
If the app's canceled-order wizard already recorded identified payments, compatible
payments can be reused; differing journals, accounts, dates without an exact ID, or
allocations outside the cancellation require review.

## Fully refunded archived orders without Shopify cancellation

Version **18.0.3.51** also handles an archived, fully refunded order whose items were
removed, even when Shopify has no cancellation timestamp or reason. It requires a
dated `closed_at`, financial status `refunded`, an explicit empty fulfillment history,
zero current order value in the payment currency, and zero current quantity for every
original item. Complete transaction history must prove that every successful collection
was fully refunded to its original parent transaction and gateway.

Use **Import/Update Specific Order(s)** for a missing order or to reprocess an existing
one. Archived orders are not returned by the separate **Import Cancel Orders** filter.
The import keeps the original removed lines and bypasses confirmation, invoicing,
delivery and manufacturing workflows. After proving the current source, it cancels
only Odoo's unfulfilled sales demand when no active invoice exists; it leaves Shopify's
cancellation flag unchanged. Payment recording uses the same store/gateway opt-ins
as cancelled imports. Failure retains the queue payload for review and retry.

For an existing cancelled Odoo order, use the payout directly:

1. Open **Bulk Repair Transactions** and **Preview / Refresh** after upgrading, so
   older separate receipt/refund diagnoses regroup into one order case. **Clear Selection**,
   then **Refresh Case** for the affected order to select only that reviewed case.
2. Open **Details**. Verify the archived-refund explanation, original capture/refund
   IDs, amounts, dates, customer, currency and payment journals.
3. Apply only the reviewed ready case with **Reconcile Payout Statements in This Run**
   enabled. **Review Payments** also offers a separate preview/apply route.
4. Verify **Applied / Matched**, both original cash movements, zero customer and
   outstanding balances, and no new invoice or credit note. Continue other payout
   exceptions before settlement and bank matching.

The cash-only route requires one active source customer mapping, a cancelled Odoo
order, no active invoice/credit note and no active or completed stock movements.
Existing invoices continue through normal invoice/refund validation. Missing archive,
quantity, currency or fulfillment proof, partial refunds, protected periods, ambiguous
payments and allocations outside the order's receipt/refund group remain blocked.
Payout repair leaves pre-cutover cash for opening-balance review rather than recording
another pair of customer payments.
Apply rereads the source and accounting and rejects a changed preview. Repeating the
repair reuses the exact payments and retains their payout matches.

For example, a **735 receipt dated August 6** and a **735 refund dated August 7**
clear each other's receivables and match their two August 10 payout lines. No revenue
documents or external refund are created. Capture the illustrated team guide only
after the module upgrade and a verified live resolution.

## Repair existing orders

An accounting manager can open **Preview / Repair Shopify Payments** on an order or
from selected orders' Action menu. Payout forms and their list Action menu also offer
**Preview / Repair Payments**, which collects their linked orders without duplicating
an order present in multiple payouts. Orders imported after the payout are resolved
by their Shopify ID, store and company; ambiguous references require review.

1. Generate the preview. This fetches source data and checks existing accounting, but
   creates no payments, reversals, credit notes or payout statements.
2. Review the exact transaction amounts/dates/journals, reused payments, proposed
   credit notes, and any legacy payment entry proposed for reversal.
3. Click **Apply Reviewed Repair**. The source and ledger are checked again. A changed
   source, payment, allocation, document, configuration or order revision invalidates
   the preview. A blocked order prevents applying the entire selected batch.
4. Inspect the order's **Shopify Payment Audit** tab. It retains the source plan and
   links to reused/new payments, replaced payments and new credit notes.
5. Return to the existing payouts and run **Reconcile Bank Statement**. Then create
   or reuse the net settlement transfers and match the real bank transactions.

Automatic replacement is deliberately limited to one demonstrable legacy incoming
net payment, linked to this order's documents, with no Shopify transaction ID, no bank
match/write-off, and no settlement transfer for an affected payout. Its original posted
entry is retained and reversed at its original date. Its invoice application is removed,
the old payment is marked canceled, and the actual gross receipt/refund are recorded.
The invoice and payout statements are retained. No difference is written off.
Transactions with statement lines cannot be deleted or have their source amounts
changed, and statement lines retain their originating payout links.

Repair uses a transaction savepoint: failure while posting or applying any selected
order rolls back the whole batch. Duplicate clicks and reruns cannot replace the same
payment twice. The audit is immutable through ordinary editing/deletion.

## Cases that require review

### Amount-only refunds with an original invoice

For a successful amount-only refund, keep the original gross invoice and prepare a
reviewed partial credit note for the cash refund amount, with the appropriate account
and tax treatment. Creating it from the original invoice retains its sales-order line
links. From version 18.0.3.22, a standalone credit note can instead be explicitly linked
using **Shopify Order**, even when it is absent from the sales order's invoice list.
Applying a credit to an invoice does not itself create those sales-order links. Repair
searches standalone credits only by this order field, then validates their store and
refund identity against this order's source history. It never searches for credits on
other orders by customer, amount or refund ID alone.

From version 18.0.3.21, accounting managers can open the credit note's **Other Info →
Shopify Refund** section to select the **Shopify Store**, enter the **Shopify Refund ID**,
and check **Refund Already Issued in Shopify**. The ID is Shopify's refund document ID,
not the Shopify cash transaction ID or PayPal refund reference. These metadata fields
are editable on draft and posted credit notes; setting them does not issue another refund
or create accounting entries.

From version 18.0.3.22, also select the original **Shopify Order** for a standalone
credit note. No inferred link or change to invoice lines is needed.

Post the credit note before generating a new payment-repair preview. It may already be
applied to the original invoice: a reduced outstanding balance does not change the
invoice's original total or the gross cash receipt that repair records. The preview
names the credit note it will reuse. The repair checks the linked refund and credit-note
amount, company, currency and customer; conflicting invoice/order links, allocations
outside this order and duplicate or draft refund credits require review. It reuses the
reviewed credit note and records the original gross receipt and separate outgoing
refund payment. Then use the PayPal
reference backfill and payout reconciliation in Payment Payout Reconciliation to clear
the payment outstanding entries and reconcile the bank withdrawal/deposit.

### Other exceptions

The preview blocks replacements of locked or protected entries or payments already matched at the bank;
applications involving another order; unidentified or ambiguous legacy payments;
missing refund-parent history; unsupported currency conversion; gift-card transactions;
missing/ambiguous gateway journals or payment methods; and invoice/credit-note totals
that do not fit the proven original or final-net document states. Correct payments
identified by their Shopify transaction ID can be reused even after payout reconciliation.
An invoice awaiting additional captures requires review. Without a posted invoice,
fully paid, unfulfilled confirmed orders support prepayment, and fully refunded orders
support a verified cancellation before fulfillment. Other missing-invoice histories
require review.

Unproven mixed document histories (some reductions embedded in the invoice and other reductions
represented by credit notes), goodwill/order-adjustment refunds, duties/additional fees,
net-invoice shipping refunds, and taxes that cannot be reconstructed from explicit
source data require reviewed documents rather than guessed entries. A linked, correct
credit note can be reused in the original-invoice flow. Locked or bank-matched historical
corrections remain a manual accounting task; this wizard does not rewrite them.
Later refunds of a net invoice are supported when its prior treatment is established
by this feature's audit. An unknown historical mixture is not inferred from totals.

## Validation and rollout

See the [executed accounting review](accounting-review.md) for database test results,
the complete ledger example, and the remaining Enterprise staging checks.

Run the Odoo integration tests in a staging database with Enterprise accounting and
this connector's dependencies. The standalone tests cover transaction identities,
original/net invoice decisions, refund evidence, duplicate pages, failed transactions,
multiple refunds, currency selection and preview fingerprints. Integration tests cover
receivables vs. outstanding balances, original-invoice credit notes, legacy reversal,
preview nonmutation, stale previews, rollback, duplicate execution, bank-match refusal,
and matching net-invoice refund payments to payouts.

First stage the customer's 242.10 / 45.00 / 197.10 case. Verify the customer receivable
balance is zero, each cash payment has its original gross amount and date, original and
reversal net-payment entries offset, and both payouts match separately. Test ordinary
unrefunded orders and original-invoice/credit-note refunds before enabling this broadly.
