# Known Issues

Observed in production use. Each entry has the symptom, the safe workaround,
and the status. Entries marked **money path** can leave the books wrong if the
workaround is ignored.

## Payments on passive credit notes invert the sign (money path)

`register_payment` (and, by the same code path, `edit_payment` /
`replace_payments`) on a received document of type `passive_credit_note`
turns the document into an `expense` with negative amounts while the
installment stays positive and `paid`. The Prima Nota then shows a refund
received as an **outflow**, and every later edit fails with
`422 "Il totale dei pagamenti non corrisponde al totale da pagare"`.

**Workaround:** never register a payment on a passive credit note. Create the
credit note without payment and record the refund as a manual Prima Nota entry
(`create_cashbook_entry`, `type=in`) on the account that received it.

**Status:** fix requested: refuse payments on `passive_credit_note` until the
API's expected shape is verified on a test company.

## Documents waiting in "Da registrare" are invisible (money path)

The connector only sees received documents that are already registered.
E-invoices that arrived from SDI and wait in **Acquisti → Da registrare** are
not returned, so an agent can create a manual duplicate of an invoice that is
already there.

**Workaround:** before creating a received document for an Italian supplier,
check **Da registrare** in the FIC web interface.

**Status:** planned read-only tools on the SDK's
`list_pending_received_documents` / `get_pending_received_document`.

## `update_received_document` with `amount_gross: null`

When the stored document has `amount_gross` null, changing `amount_net` sends
the old installment amount and FIC answers `422`.

**Workaround:** none in the connector; fix the amount in the web interface.
Do not retry in a loop.

**Status:** fix requested: derive gross from net + VAT when gross is null.

## `create_invoice` needs `vat_value` on tokens without the settings scope (money path)

`create_invoice` now sends each line's `vat_id` to FIC. It needs that code's rate to
compute the amount due, and it reads the rate from the VAT types list, which answers
403 on a token without the settings scope.

**Workaround:** pass `vat_value` with `vat_id` on each line. If the rate is wrong, FIC
rejects the document because the payments do not match its total. Afterwards,
`verify_invoice` compares the document on FIC with the intended lines.

## Payment IDs not exposed by `get_invoice` / `get_received_document`

`edit_payment` needs a `payment_id` that the read tools do not always return.

**Workaround:** run `change_payment_account(..., preview=true)` from the
installment's current account to any other account; the preview lists
`changed[].payment_id` without writing. Do not execute the move.

## `get_situation` is not reliable for financial analysis

Passive credit notes are not subtracted from costs, revenue is gross while
costs are net, open proformas are counted as receivables, and native F24 are
not included.

**Workaround:** use FIC's native reports (Analisi → Crediti e debiti) for
figures that matter.

## `list_f24` fails validation

The API returns `aggregated_data.amount` as a string while the SDK model
declares a number; pydantic rejects the whole response.

**Workaround:** use `get_f24` for single documents, or
`list_cashbook_entries(kind="tax")` per month for paid F24.

## FIC API limits

About 1,000 calls per hour and 40,000 per month. Bursts (hundreds of calls in
minutes) return `429`, then `403 USAGE_LIMIT_REACHED` with a long
`Retry-After` (observed: about 22 minutes). Whether the limit is per token or
per company is not verified, so two users running bulk audits may block each
other.

**Workaround:** avoid per-document `get_*` loops over a whole year; query month
by month. Wait for `Retry-After`; do not hammer.

## Slow calls and timeouts

Some calls (large months, busy accounts) can take minutes. A write that times
out on the client side may still have succeeded in FIC.

**Workaround:** after a timeout, **re-read the document before retrying** any
non-idempotent write. `change_payment_account` with `from_payment_account_id`
is idempotent and safe to repeat.

## Duplicate invoice fails for some clients

`duplicate_invoice` may fail on specific client configurations. Symptom, exact
error and reproducibility pattern not yet captured.

**Workaround:** duplicate the invoice manually from the FattureInCloud web panel.

**Status:** investigation pending. Report it to the connector maintainer
through your internal channel. Do not post invoice IDs, client names or other
accounting data in public issue trackers.
