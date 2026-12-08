# Accepted DATEV export contract (v1)

Frozen orientation for **Consultant Booking**. Do not change without a new grill round.

| Voucher | Konto | Gegenkonto | S/H | BU |
|---------|-------|------------|-----|-----|
| Sales Invoice | Debitor | Erlöskonto | S | item `custom_bu_schlussel` |
| Purchase Invoice | Kreditor | Aufwand | H | item BU |
| Purchase Invoice – Is Paid payment | Kreditor | Kasse/Bank | S | Settings pay BU |
| Purchase Invoice – write-off | Kreditor | Write-off account | S | blank (Steuerberater review) |
| Payment Entry Receive | Bank | Personenkonto | S | Settings receive BU (via Mapping) |
| Payment Entry Pay | Personenkonto | Bank | S | Settings pay BU (via Mapping) |
| Journal Entry sales | Erlöskonto | Debitor | H | business-row BU |
| Journal Entry purchase | Aufwand | Kreditor | S | business-row BU |
| Journal Entry transfer (no party) | Soll-Konto | Haben-Konto | S | blank |
| Journal Entry cash booking (no party) | Soll-Konto | Haben-Konto | S | from the Erlös/Aufwand row |
| Journal Entry party pair (opening entry, payment) | Personenkonto | balance-sheet account | party row's side | blank |

S/H always refers to Konto (DATEV field #2). Invoices put the Personenkonto on Konto and the Erlös/Aufwand account (with its BU) on Gegenkonto, as DATEV and the customer's earlier export do (GitLab #68, #97). Journal Entries keep Erlös/Aufwand on Konto; both layouts book the same. If a DATEV Mapping moves the Personenkonto of a grouped row to the other column, S/H flips with it.

Ownership:

- **SI/PI:** grouping owns Konto/Gegenkonto/BU/Umsatz; Mapping is metadata (Both). Account, BU and Umsatz rows in an SI/PI Mapping are ignored. Returns flip S/H. Fälligkeit only on rows where the Personenkonto is on the invoice side (Debitor S / Kreditor H); Gutschriften, returns, negative lines, Is Paid / write-off rows and Stornos export none, since DATEV refuses a due date there (REW02890). Decided per row.
- **PI settlement rows:** ERPNext posts Is Paid payments and write-offs on the invoice itself; grouping emits them as extra rows (`base_paid_amount` / `base_write_off_amount`, same Belegfeld 1 as the invoice). Negative amounts (paid returns) flip to H.
- **PE/JE:** Mapping owns Konto/Gegenkonto/BU; PE uses `custom_datev_*` (party = Personenkonto). Grouping collapses rows and sets S/H (+ JE Umsatz).
- **PE for several invoices:** one line per allocated invoice / credit note (credit notes flip to H), or one net line, per DATEV Settings **Lines per Payment**. **Belegfeld 1 on Payment Lines** can put the invoice number in Belegfeld 1 for OPOS matching. See [export_modes.md](export_modes.md#payment-lines).
- **JE transfer (no party):** exactly two rows, no party, no tax row, both accounts Asset/Liability/Equity (e.g. Bank an Kasse). Validate fills header `custom_datev_account_no` (Soll) and `custom_datev_against_account_no` (Haben); Mapping `Journal Entry - Both` maps them to Konto/Gegenkonto, like Payment Entry.
- **JE cash booking (no party, GitLab #86):** same shape, but one account is Kasse/Bank (account type Cash or Bank) and the other an Income/Expense account (e.g. Kassenbericht 1000 Kasse an 8400 Erlöse). Same orientation and header fields as a transfer. BU from the Erlös/Aufwand row (its BU-Schlüssel, else its Item Tax Template); blank again on an Automatikkonto.
- **JE party pair (GitLab #87):** exactly two rows, one with a party on a Receivable/Payable account, the other without party, no tax row, on an Asset/Liability/Equity account. Covers opening entries (Debitor an 9008, 9009 an Kreditor) and payments booked as Journal Entry (Kreditor or Employee an Bank). One row: Personenkonto (Debitor/Kreditor number, else the party account's number) on Konto, the other account on Gegenkonto, S/H from the party row, no BU. Validate fills header `custom_datev_account_no` (Personenkonto) and `custom_datev_against_account_no` (the other account). Mapping does not move the accounts of this row: writing the header Personenkonto into Gegenkonto would leave Konto = Gegenkonto.

**BU on Automatikkonten:** a row whose Konto or Gegenkonto is flagged **DATEV Automatikkonto** on the Account exports with a blank BU, after grouping and Mapping. See [tax_category_training.md](tax_category_training.md#automatikkonten).

See also [export_modes.md](export_modes.md) for fallthrough (9090), Amount Basis, and handoff UI.
