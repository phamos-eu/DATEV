# DATEV Buchungsstapel Export

Configure export behaviour in **DATEV Settings** under **Buchungsstapel Export**.

The export always runs as **Consultant Booking**; there is no mode to pick (GitLab #117). Umsatz decimals are always **`,`**.

See also [accepted_export_contract.md](accepted_export_contract.md) for the frozen orientation matrix.

## DATEV Mapping direction (Receivable / Payable / Both)

DATEV Mapping is keyed by **Voucher Type** + **Party Account Type**:

| Party Account Type | Typical use |
|--------------------|-------------|
| **Receivable** | Payment Entry **Receive**, sales-like Journal Entry |
| **Payable** | Payment Entry **Pay**, purchase-like Journal Entry |
| **Both** | Direction-agnostic rows (SI/PI metadata, party-less Journal Entry transfers, or fallback) |

Export picks the mapping for the voucher’s resolved type, then falls back to **Both**.

For **Payment Entry** and **Journal Entry**, Mapping owns **Konto / Gegenkonto / BU** (PE via `custom_datev_*` preview fields; party side = Personenkonto). Grouping collapses rows and sets S/H (+ Umsatz for JE).

## Accepted orientation (Consultant Booking)

| Voucher | Konto | Gegenkonto | S/H |
|---------|-------|------------|-----|
| Sales Invoice | Debitor | Erlöskonto | S |
| Purchase Invoice | Kreditor | Aufwand | H |
| PI Is Paid payment | Kreditor | Kasse/Bank | S |
| PI write-off | Kreditor | Write-off account | S |
| PE Receive | Bank | Personenkonto | S |
| PE Pay | Personenkonto | Bank | S |
| JE sales | Erlöskonto | Debitor | H |
| JE purchase | Aufwand | Kreditor | S |
| JE transfer (no party) | Soll-Konto | Haben-Konto | S |
| JE cash booking (no party): Kasse/Bank against Erlös/Aufwand | Soll-Konto | Haben-Konto | S |
| JE party pair: one party against one balance-sheet account (opening entry, payment) | Personenkonto | balance-sheet account | party row's side |

S/H always refers to Konto (DATEV field #2). Invoices put the Personenkonto on Konto and the Erlös/Aufwand account (with its BU) on Gegenkonto, as DATEV and the customer's earlier export do (GitLab #68, #97). Journal Entries keep Erlös/Aufwand on Konto; both layouts book the same. If a DATEV Mapping moves the Personenkonto of a grouped row to the other column, S/H flips with it.

## Voucher status

By default the export includes only **submitted** vouchers (`docstatus = 1`). Cancelled GL entries (`is_cancelled = 1`) are filtered out; Sales/Purchase Invoice, Payment Entry, and Journal Entry queries require a submitted parent.

**Drafts are never exported.** They have no GL Entries. A draft that is a real booking gets submitted with its (backdated) posting date and then exports normally.

### Cancelled vouchers (GitLab #106)

Two per-company DATEV Settings, section **Cancelled Vouchers**:

| Setting | Values | Effect |
|---------|--------|--------|
| **Include Cancelled Vouchers** (`include_cancelled`) | off (default) / on | On: cancelled vouchers of every type export as their original rows plus a Storno |
| **Storno Rows** (`storno_mode`) | `generalumkehr` (default) / `swap_soll_haben` | How the Storno is written |

Meant for clean-up runs. Example: invoice A was sent, then cancelled in ERPNext instead of credited, and the amended A-1 was sent as the new invoice. The Steuerberater needs **A + Storno of A + A-1**; without the setting only A-1 is exported.

How the export builds it:

- A cancelled voucher's **original** GL rows go through the normal grouping, DATEV Mapping and Automatikkonto rules.
- Each final row is followed by its Storno: same Umsatz, Konto, Gegenkonto, BU-Schlüssel, Belegdatum (the original's posting date) and Belegfeld 1; Buchungstext `Storno <voucher>`. The Storno carries no Fälligkeit.
  - `generalumkehr`: same Soll/Haben, **Generalumkehr (GU) = 1**
  - `swap_soll_haben`: Soll/Haben swapped, GU empty
- ERPNext's own reversal GL rows ("On cancellation of …") are never exported; the export writes its own Storno.
- After a Repost Accounting Ledger, only the generation of rows that was active when the voucher was cancelled counts.
- Each DATEV Export record keeps both values, so the log shows which exports included cancelled vouchers.

Agree the Storno mark with the Steuerberater before the first run.

The Storno keeps the original posting date, so it lands in the period of the original voucher. An invoice of January cancelled in February is not in the February export, and exporting January again repeats everything DATEV already has. With the setting on, the DATEV page therefore asks before it creates an export whose period shares a day with an earlier generated export, and lists those exports (GitLab #76). Without the setting the usual question for the exact same period stays.

## Consultant Booking

Default (and only) production mode.

- Groups Sales/Purchase Invoice lines by Erlös/Aufwand account + tax/BU key; the Debitor/Kreditor goes on Konto
- Adds settlement rows for **Is Paid** payments and write-offs on Purchase Invoice (BU = Settings pay BU for the payment, blank for write-off)
- Groups Payment Entry whose party rows (one per allocated invoice / credit note, plus unallocated) net exactly to one bank row, see [Payment Lines](#payment-lines)
- Groups qualifying Journal Entry patterns, including party-less two-row transfers between balance-sheet accounts (Bank an Kasse) and party-less cash bookings of Kasse/Bank against one Erlös/Aufwand account (GitLab #86), and two-row entries of one party against one balance-sheet account such as opening entries against 9008/9009 (GitLab #87)
- **Konto / Gegenkonto** for PE/JE from DATEV Mapping; SI/PI from grouping (+ metadata Mapping)
- Temporary against account (**9090**) is **not** used on successfully grouped rows

### Fallthrough (raw GL + 9090)

Accepted for v1 when a voucher cannot be grouped (e.g. PE with deductions or exchange differences, so more than one non-party GL row, a party-less JE with more than two rows, a tax row, or an Income/Expense account that is not booked against a Kasse/Bank account). Those rows keep temporary Gegenkonto and usually blank BU — document for Steuerberater review; export is not blocked. The Journal Entry form shows an orange DATEV headline for party-less entries that will fall through. An empty mapped header field never overwrites Konto or Gegenkonto, so fallthrough rows keep 9090.

- A row with a Customer or Supplier books on the **Personenkonto** (Debtor/Creditor Number, else the party's own account number), never on the Debitoren/Kreditoren Sammelkonto: DATEV refuses postings there (GitLab #72).
- Raw **Payment Entry** rows keep their own Konto, Umsatz, BU and the 9090 Gegenkonto; the Payment Entry Mapping only applies to grouped lines (GitLab #74). Example: Receive 118,00 against 118,99 with a 0,99 bank charge exports Debitor H 118,99, Bank S 118,00 and 6855 S 0,99, each against 9090.
- Raw **Journal Entry** rows with one party take the Personenkonto as Gegenkonto from the Mapping; the party row itself is left out, as it would book the Debitor/Kreditor against itself.

### Amount Basis

| Setting | Umsatz source | Use when |
|---------|---------------|----------|
| **Net** (`net`) | Item / JE business-line net | Steuerberater BU keys expect net |
| **Gross** (`gross`) | Net × (1 + tax rate) | BU keys expect gross |

Per-company setting. Applies to grouped SI/PI/JE with Item Tax Template. JE GL stays net.

### Payment Lines

Two per-company DATEV Settings decide how payments look. Agree both with the Steuerberater.

**Lines per Payment** applies when one Payment Entry settles several invoices or credit notes. A payment for a single invoice is always one line.

| Setting | Export | Example: 152,30 invoice − 34,50 credit note = 117,80 bank |
|---------|--------|-----------------------------------------------------------|
| **per_invoice** (default) | One line per allocated invoice / credit note; credit notes take the opposite S/H | 152,30 S and 34,50 H |
| **per_payment** | One line with the net bank amount | 117,80 S |

Per-invoice lines keep their allocated amount; the `paid_amount` Mapping row does not overwrite it. Konto, Gegenkonto and BU still come from Mapping.

**Belegfeld 1 on Payment Lines** sets the document number of a payment line that belongs to one invoice.

| Setting | Belegfeld 1 | Use when |
|---------|-------------|----------|
| **payment_entry** (default) | Payment Entry number | Steuerberater clears open items by hand |
| **invoice** | Invoice / credit note number | DATEV OPOS should match payment and open item automatically |

The Payment Entry number stays in Beleginfo - Inhalt 1 in both cases. Lines that settle no single invoice (an unallocated amount, or a `per_payment` net line for several invoices) keep the Payment Entry number.

### Umsatz Decimal Separator

Hardcoded to **`,`** (German DATEV). Not configurable in Settings.

## Monthly handoff

Supported path: **DATEV page** → **DATEV Export** DocType (ZIP attachment). See [datev_workflow.md](datev_workflow.md).

The legacy DATEV query report remains available for **Preview / power users**, not as the documented monthly handoff.
