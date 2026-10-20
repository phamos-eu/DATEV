# Design: settlement rows, payment lines and amount pipeline

Status: **proposed**. Tracking issue: phamos/datev#27. Each section names the issue that implements it.

This design extends the Consultant Booking export so that every GL posting of a supported voucher reaches the Buchungsstapel in the orientation the Steuerberater expects. It replaces several one-off flags with one row model, one mapping routing table and one amount helper.

See also [accepted_export_contract.md](accepted_export_contract.md) and [export_modes.md](export_modes.md).

## 1. Problems this design covers

| Issue | Voucher | Today |
|---|---|---|
| #15 | all | Umsatz written with a dot for `Decimal` / `str` values |
| #16 | Payment Entry | mapped Umsatz is a string, preview shows wrong numbers |
| #17 | Purchase Invoice, Is Paid | payment and write-off GL rows are dropped |
| #20 | Sales Invoice, POS | POS payments, change and write-off are dropped |
| #18 | Journal Entry without party | two raw rows against 9090 |
| #19 | Payment Entry, several invoices | raw rows, every row stamped with `paid_amount` |
| #21 | Payment Entry with Skonto / exchange difference | raw rows, every row stamped with `paid_amount` |
| #22 | Return invoice | Buchungstext does not name the original invoice |

## 2. Row model

Every row the app builds carries two private keys. Raw SQL rows carry neither and are treated as `raw`.

| Key | Values |
|---|---|
| `_datev_row_kind` | `invoice_item`, `settlement`, `payment`, `payment_line`, `deduction`, `journal`, `transfer` |
| `_datev_party_column` | `Konto` or `Gegenkonto (ohne BU-Schlüssel)`: the column that holds the Personenkonto |

| Kind | Produced by |
|---|---|
| `invoice_item` | grouped Sales / Purchase Invoice item rows (today) |
| `settlement` | PI Is Paid payment, PI write-off, SI POS payment / change / write-off |
| `payment` | one collapsed Payment Entry line (single invoice, or `per_payment`) |
| `payment_line` | one Payment Entry line per allocated reference or unallocated amount (`per_invoice`) |
| `deduction` | Payment Entry deduction rows, including `is_exchange_gain_loss` |
| `journal` | grouped sales / purchase Journal Entry lines (today) |
| `transfer` | party-less two-row Journal Entry |

One builder in `datev/datev/report/datev/datev.py` creates all of them:

```python
make_datev_row(base_row, *, kind, konto, gegenkonto, signed_amount, party_column, bu="")
```

- Umsatz is `abs(quantize_amount(signed_amount))`; the sign decides S/H against the orientation in section 3.
- An empty account number falls back to the temporary against account (`filters["against_account"]`, usually 9090).
- It replaces `make_grouped_invoice_row` and the separate settlement / payment builders.

The private keys never reach the CSV, because `get_datev_csv` writes `csv_class.COLUMNS` only. The report preview uses `COLUMNS` as well.

## 3. Orientation matrix

Positive amounts shown. A negative amount (returns, credit notes) flips S/H.

| Case | Kind | Konto | Gegenkonto | S/H | BU | Umsatz |
|---|---|---|---|---|---|---|
| SI item | invoice_item | Erlös | Debitor | H | item BU | item net / gross |
| PI item | invoice_item | Aufwand | Kreditor | S | item BU | item net / gross |
| PI Is Paid payment | settlement | Kreditor | `cash_bank_account` | S | Settings pay BU | `base_paid_amount` |
| PI write-off | settlement | Kreditor | write-off account | S | blank | `base_write_off_amount` |
| SI POS payment | settlement | `payments[].account` | Debitor | S | Settings receive BU | `payments[].base_amount` ¹ |
| SI POS change ² | settlement | change account | Debitor | H | blank | `base_change_amount` |
| SI POS write-off | settlement | write-off account | Debitor | S | blank | `base_write_off_amount` |
| PE Receive | payment | Bank | Debitor | S | receive BU (Mapping) | bank row |
| PE Pay | payment | Kreditor | Bank | S | pay BU (Mapping) | bank row |
| PE per-invoice line | payment_line | as PE | as PE | S, credit / debit note H | as PE | party GL row |
| PE deduction, Receive | deduction | deduction account | Debitor | S | `deduction_bu_schluessel` ³ | deduction GL row |
| PE deduction, Pay | deduction | Kreditor | deduction account | S | `deduction_bu_schluessel` ³ | deduction GL row |
| JE sales / purchase | journal | as today | as today | as today | business-row BU | as today |
| JE transfer | transfer | Soll account | Haben account | S | blank | Soll amount |

1. When POS Settings `post_change_gl_entries` is off, ERPNext subtracts `base_change_amount` from the payment row whose account is `account_for_change_amount`, in memory only. The export must do the same.
2. Only when `post_change_gl_entries` is on.
3. Blank by default and always blank for exchange gain / loss rows, until the Steuerberater confirms a key.

A deduction line is the payment line with the bank account replaced by the deduction account. Example, Receive with Skonto: Bank 97,00 S and Skonto 3,00 S, both against the Debitor.

If the rows of a voucher do not balance, or a row cannot be classified, the voucher keeps its raw GL rows against 9090, as today. Nothing is dropped silently.

## 4. Mapping routing

`get_mapping_target_column(row, map_to_column)` decides where a DATEV Mapping value may go. It replaces `should_preserve_existing_mapped_value`, `should_preserve_existing_item_bu_schluessel` and `should_preserve_existing_item_umsatz`. `None` means skip.

| Kind | Konto | Gegenkonto | BU | Umsatz | Belegfeld 1 | Other columns |
|---|---|---|---|---|---|---|
| raw | mapped | mapped | mapped | mapped | mapped | mapped |
| invoice_item | mapped | mapped | skip if set | skip if set | mapped | mapped |
| settlement | skip | → `_datev_party_column` | skip | skip | mapped | mapped |
| payment | mapped | mapped | mapped | mapped | mapped | mapped |
| payment_line | mapped | mapped | mapped | skip | skip | mapped |
| deduction | skip ⁴ | skip ⁴ | skip | skip | mapped | mapped |
| journal | mapped | mapped | mapped | skip | mapped | mapped |
| transfer | mapped | mapped | skip | skip | mapped | mapped |

4. Except the mapped party field (`custom_datev_against_account_no` on Receive, `custom_datev_account_no` on Pay), which goes to `_datev_party_column`.

Two rules apply to every kind:

- An empty mapped value (`None` or `""`) never overwrites Konto or Gegenkonto. Fallthrough rows keep 9090.
- A mapped Umsatz goes through `quantize_amount`, so it stays numeric.

`_datev_party_column` makes the routing independent of orientation: on PI settlement rows the Personenkonto is on Konto, on POS settlement rows it is on Gegenkonto.

## 5. Amount pipeline (#15, #16)

New module `datev/utils/datev_amount.py`:

| Helper | Purpose |
|---|---|
| `quantize_amount(value)` | `Decimal` with two decimals, half-up. Accepts `Decimal`, `float`, `int` and `str`, including German `1.234,56`. |
| `DatevAmount(Decimal)` | `__str__` renders `100,00`. CSV only. |

- `get_transactions` quantizes Umsatz right after `run_query`. Every later step sees a `Decimal`.
- `make_datev_row` and the Umsatz branch of `normalize_mapped_value` use `quantize_amount`. This replaces the scattered `Decimal(str(...))` calls.
- `get_datev_csv` maps the Umsatz column of the Transactions category to `DatevAmount`. It stays unquoted under `QUOTE_NONNUMERIC`.
- `DatevAmount` must not be used inside the pipeline. Several helpers call `Decimal(str(value))` on Umsatz, and the preview needs plain numbers.

## 6. Pipeline order

`prepare_buchungsstapel_transactions`:

1. `get_transactions`, Umsatz quantized
2. group Sales / Purchase Invoices: item rows, settlement rows, return Buchungstext
3. group Payment Entries: classify rows (party, bank, deduction, other), balance check, payment / payment_line / deduction rows
4. group Journal Entries: transfers, sales / purchase
5. `apply_buchungsstapel_mapping` with the routing from section 4
6. `apply_payment_entry_belegfeld_1`, after the mapping, because the mapping finds the voucher by Belegfeld 1
7. sort by Belegdatum

The `gl_mirror` branch is removed (#14).

## 7. Payment Entry details (#19, #21)

ERPNext posts one party GL row per allocated reference, with `against_voucher` = the invoice, plus one for an unallocated amount, and one bank row. Deductions add one GL row per `deductions` row.

| Step | Rule |
|---|---|
| classify | party = `Beleginfo - Art 3` equals `party_type`; bank = account of `paid_to` (Receive) / `paid_from` (Pay); deduction = account in `deductions`; everything else = other |
| fall back | any `other` row, more than one bank row, or party + deduction + bank not balancing → raw rows |
| `per_payment` | one `payment` line with the bank amount, plus one `deduction` line per deduction row |
| `per_invoice` | one `payment_line` per party row with its allocated amount; credit / debit notes flip S/H |
| deductions with one reference | the payment line is reduced by the deduction total |
| deductions with several references | one net `payment` line (open question 3) |
| Belegfeld 1 = `invoice` | lines with a single reference get the invoice number; the Payment Entry number stays in Beleginfo - Inhalt 1 |

Foreign-currency amounts are handled in #13.

## 8. DATEV Settings

All new fields are optional. Code treats an empty value as the default, so no data patch is needed.

| Section | Field | Default | Issue |
|---|---|---|---|
| Payment Lines | `payment_line_mode` (`per_invoice` / `per_payment`) | `per_invoice` | #19 |
| Payment Lines | `payment_belegfeld_1` (`payment_entry` / `invoice`) | `payment_entry` | #19 |
| Payment Lines | `deduction_bu_schluessel` | blank | #21 |
| Period Lock | `re_export_policy` (`confirm` / `manager_override`) | `confirm` | #25 |
| Period Lock | `create_accounting_period_on_export` | off | #25 |
| Period Lock | `accounting_period_exempted_role` | Accounts Manager | #25 |
| Period Lock | `festschreibung` | off | #25 |
| Backfill | button, last run on / by / result | | #23 |

Removed: `buchungsstapel_export_mode` (#14).

## 9. Custom fields, default mappings, patches

- New fixture `Journal Entry-custom_datev_against_account_no` (Data, read-only, module DATEV) (#18).
- New fixtures `custom_datev_direction` on Tax Category and Item Tax Template (#24).
- `install.get_default_mappings` gets `("Journal Entry", "Both")`: `custom_datev_account_no` → Konto, `custom_datev_against_account_no` → Gegenkonto (#18). Payment Entry defaults stay; the routing neutralises `paid_amount` on `payment_line` and `deduction` rows.
- Default mappings are still created on install. A patch `datev.patches.v1_0.seed_default_mappings` calls the idempotent `create_default_datev_mappings()` for existing sites. Later additions re-trigger it by appending a dated comment to its line in `patches.txt`. User-edited mapping rows are never deleted.
- `datev.patches.v1_0.fill_journal_entry_against_account_no` fills the new header field on submitted transfer entries, or the backfill action covers it (#23).

## 10. Implementation order

| Step | Issue | Depends on |
|---|---|---|
| 1 | #14 remove gl_mirror, seeding patch | |
| 2 | #15, #16 amount pipeline | |
| 3 | row model and routing, no behaviour change (first part of #17) | 2 |
| 4 | #17 PI settlement rows | 3 |
| 5 | #18 JE transfers | 1, 3 |
| 6 | #19 several invoices per payment | 3, 2 |
| 7 | #20 POS settlement rows | 4 |
| 8 | #21 deductions and exchange differences | 6 |
| any | #22 return Buchungstext, #23 backfill, #24 direction filter, #25 period lock, #26 hardening | 3 for #22 |

Each merge request brings mock tests in `datev/datev/report/datev/test_datev.py`. The tests patch helpers by dotted name in `datev.datev.report.datev.datev`, so new helpers stay in that module. Each merge request also adds its rows to the contract and export-modes docs. The contract changes of #17, #18 and #21 are reviewed with the Steuerberater in one round.

## 11. Open questions for the Steuerberater

1. Skonto as a separate line, or DATEV's own Skonto column on the payment line (DATEV then corrects the tax itself, and the column must be added to `COLUMNS`)?
2. Which BU, if any, for Skonto lines (gewährte / erhaltene Skonti, 19 % / 7 %)?
3. One deduction across several invoices: split per invoice, or one net line?
4. Exchange gain / loss: which account and BU? Should ERPNext's separate "Exchange Gain Or Loss" Journal Entries become Personenkonto / Kursdifferenz lines?
5. POS change: netted into the cash line, or a separate H line? BU for POS write-offs?
6. Should exports set Festschreibung, and is a period lock after export wanted?
7. Belegfeld 1 on payment lines: payment number or invoice number?
8. Return invoices: is the original number in the Buchungstext enough, or also in a Beleginfo column?

## 12. Test data rule

Tests and docs use the `_Test` company, synthetic voucher names (`SINV-0001`, `PE-0001`, `JV-0001`) and SKR03 standard accounts only (1600 Kasse, 1800 Bank, 3400, 8400, 9090, Debitor 10000, Kreditor 70000). No customer names, live voucher numbers, account numbers or amounts.
