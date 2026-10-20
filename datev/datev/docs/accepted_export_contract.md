# Accepted DATEV export contract (v1)

Frozen orientation for **Consultant Booking**. Do not change without a new grill round.

| Voucher | Konto | Gegenkonto | S/H | BU |
|---------|-------|------------|-----|-----|
| Sales Invoice | Erlöskonto | Debitor | H | item `custom_bu_schlussel` |
| Purchase Invoice | Aufwand | Kreditor | S | item BU |
| Payment Entry Receive | Bank | Personenkonto | S | Settings receive BU (via Mapping) |
| Payment Entry Pay | Personenkonto | Bank | S | Settings pay BU (via Mapping) |
| Journal Entry sales | Erlöskonto | Debitor | H | business-row BU |
| Journal Entry purchase | Aufwand | Kreditor | S | business-row BU |
| PI Is Paid payment | Kreditor | Kasse/Bank (`cash_bank_account`) | S | Settings pay BU |
| PI write-off | Kreditor | write-off account | S | blank |
| Journal Entry transfer (no party) | Soll account | Haben account | S | blank |

Ownership:

- **SI/PI:** grouping owns Konto/Gegenkonto/BU/Umsatz; Mapping is metadata (Both).
- **PI settlement rows** (Is Paid payment, write-off): built from the invoice itself, with Belegfeld 1 = invoice number. A paid return flips to H. Mapping never writes Konto, BU or Umsatz on them; a mapped Gegenkonto (the Kreditor) goes to Konto, so payment and invoice use the same Kreditor.
- **JE transfer (no party):** exactly two rows with an amount, no party, no tax row, both accounts Asset/Liability/Equity (e.g. Bank an Kasse), not an opening entry. Grouping takes both accounts from the rows; Mapping never writes Konto, Gegenkonto, BU or Umsatz on it.
- **PE for several invoices:** one line per allocated invoice or credit note (credit notes flip to H), or one net line, per DATEV Settings **Lines per Payment**. **Belegfeld 1 on Payment Lines** can put the invoice number in Belegfeld 1 for OPOS. Per-invoice lines keep their allocated amount; the `paid_amount` mapping does not overwrite it. See [export_modes.md](export_modes.md#payment-lines).
- **PE/JE:** Mapping owns Konto/Gegenkonto/BU; PE uses `custom_datev_*` (party = Personenkonto). Grouping collapses rows and sets S/H (+ JE Umsatz).

See also [export_modes.md](export_modes.md) for fallthrough (9090), Amount Basis, and handoff UI.
