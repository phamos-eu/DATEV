# DATEV Buchungsstapel Export Modes

Configure export behaviour in **DATEV Settings** under **Buchungsstapel Export**.

The export always uses **Consultant Booking**; there is no mode to choose. Umsatz decimals are always **`,`**.

See also [accepted_export_contract.md](accepted_export_contract.md) for the frozen orientation matrix.

## DATEV Mapping direction (Receivable / Payable / Both)

DATEV Mapping is keyed by **Voucher Type** + **Party Account Type**:

| Party Account Type | Typical use |
|--------------------|-------------|
| **Receivable** | Payment Entry **Receive**, sales-like Journal Entry |
| **Payable** | Payment Entry **Pay**, purchase-like Journal Entry |
| **Both** | Direction-agnostic rows (SI/PI metadata, or fallback) |

Export picks the mapping for the voucher’s resolved type, then falls back to **Both**.

For **Payment Entry** and **Journal Entry**, Mapping owns **Konto / Gegenkonto / BU** (PE via `custom_datev_*` preview fields; party side = Personenkonto). Grouping collapses rows and sets S/H (+ Umsatz for JE).

## Accepted orientation (Consultant Booking)

| Voucher | Konto | Gegenkonto | S/H |
|---------|-------|------------|-----|
| Sales Invoice | Erlöskonto | Debitor | H |
| Purchase Invoice | Aufwand | Kreditor | S |
| PE Receive | Bank | Personenkonto | S |
| PE Pay | Personenkonto | Bank | S |
| PI Is Paid payment | Kreditor | Kasse/Bank | S |
| PI write-off | Kreditor | write-off account | S |
| JE transfer (no party) | Soll account | Haben account | S |
| JE sales | Erlöskonto | Debitor | H |
| JE purchase | Aufwand | Kreditor | S |

## Voucher status

The export includes only **submitted** vouchers (`docstatus = 1`). Draft and cancelled documents are excluded: cancelled GL entries (`is_cancelled = 1`) are filtered out; Sales/Purchase Invoice, Payment Entry, and Journal Entry queries require a submitted parent.

## Consultant Booking (`consultant_booking`)

The only export logic. The DATEV Export record stores it as `consultant_booking` for reference.

- Groups Sales/Purchase Invoice lines by Erlöskonto + tax/BU key
- Adds settlement rows for postings ERPNext makes on a Purchase Invoice itself: the **Is Paid** payment (Kreditor an Kasse/Bank, Settings pay BU) and a write-off (Kreditor an write-off account, blank BU). An account without number goes to the temporary against account
- Groups Payment Entries whose party rows (one per allocated invoice or credit note, plus an unallocated amount) net exactly to one bank row, see [Payment Lines](#payment-lines)
- Groups qualifying Journal Entry patterns, including party-less two-row transfers
- **Konto / Gegenkonto** for PE/JE from DATEV Mapping; SI/PI from grouping (+ metadata Mapping)
- Temporary against account (**9090**) is **not** used on successfully grouped rows

### Fallthrough (raw GL + 9090)

Accepted for v1 when a voucher cannot be grouped (e.g. PE with ≠2 GL rows, non-party JE). Those rows keep temporary Gegenkonto and usually blank BU — document for Steuerberater review; export is not blocked. A party-less Journal Entry with exactly two balance-sheet rows (Bank an Kasse) is a transfer and is grouped; other party-less shapes (more than two rows, a tax row, an Income/Expense account) stay raw, and the form shows an orange headline for them. An empty mapped header field never overwrites Konto or Gegenkonto, so fallthrough rows keep 9090.

### Amount Basis

| Setting | Umsatz source | Use when |
|---------|---------------|----------|
| **Net** (`net`) | Item / JE business-line net | Steuerberater BU keys expect net |
| **Gross** (`gross`) | Net × (1 + tax rate) | BU keys expect gross |

Per-company setting. Applies to grouped SI/PI/JE with Item Tax Template. JE GL stays net.

### Payment Lines

Two per-company DATEV Settings decide how payments look. Agree both with the Steuerberater.

**Lines per Payment** applies when one Payment Entry settles several invoices or credit notes. A payment for a single invoice is always one line.

| Setting | Export | Example: invoice 100,00 − credit note 30,00 = 70,00 bank |
|---------|--------|----------------------------------------------------------|
| **per_invoice** (default) | One line per invoice or credit note; credit notes take the opposite S/H | 100,00 S and 30,00 H |
| **per_payment** | One line with the bank amount | 70,00 S |

Per-invoice lines keep their allocated amount; the `paid_amount` mapping row does not overwrite it. Konto, Gegenkonto and BU still come from the mapping.

**Belegfeld 1 on Payment Lines** sets the document number of a payment line that belongs to one invoice.

| Setting | Belegfeld 1 | Use when |
|---------|-------------|----------|
| **payment_entry** (default) | Payment Entry number | The Steuerberater clears open items by hand |
| **invoice** | Invoice or credit note number | DATEV OPOS should match payment and open item automatically |

The Payment Entry number stays in Beleginfo - Inhalt 1 in both cases. Lines that settle no single invoice (an unallocated amount, or a `per_payment` line for several invoices) keep the Payment Entry number. Payments with deductions (Skonto) or exchange differences are not grouped yet and stay raw (#21).

### Umsatz Decimal Separator

Hardcoded to **`,`** (German DATEV). Not configurable in Settings. The CSV writer formats every Umsatz itself (`100,00`, two decimals, no thousands separator, unquoted), whatever type the grouping or mapping step produced. Rows with an Umsatz of 0,00 are left out of preview and export, because DATEV rejects them.

## File rules checked on export

The CSV writer follows the DATEV-Format field rules (format version 13, CodePage 1252):

- Konto, Gegenkonto, Belegdatum (TTMM) and Fälligkeit (TTMMJJJJ) are unquoted numbers.
- Buchungstext has no line breaks and at most 60 characters; Beleginfo - Art at most 20.
- Belegfeld 1 and 2 keep letters, digits and `$ & % * + - / _` only (other characters become `_`), at most 36.
- More than 99,999 rows are split into `EXTF_Buchungsstapel.csv`, `EXTF_Buchungsstapel_2.csv`, … in the same ZIP.
- The export stops with a list of vouchers when a Konto or Gegenkonto is empty, not a number, or longer than a Personenkonto (account number length from DATEV Settings plus one), because DATEV would reject the whole file. Shorter Sachkonten are fine; DATEV pads them with leading zeros.

The test suite checks generated files with the spec validator in `datev/datev/tests/extf_validator.py`.

## Monthly handoff

Supported path: **DATEV page** → **DATEV Export** DocType (ZIP attachment). See [datev_workflow.md](datev_workflow.md).

The legacy DATEV query report remains available for **Preview / power users**, not as the documented monthly handoff.
