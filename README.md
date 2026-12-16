# DATEV

DATEV Buchungsstapel export for ERPNext. It creates the EXTF CSV files (booking batch, account names, customers, suppliers) that a tax consultant (Steuerberater) imports into DATEV, packed as one ZIP per period.

Requires Frappe and ERPNext **v16** (branch `develop`). The v15 version lives on `version-15`.

## What the app does

- **Export page** (`/desk/datev`): pick company and period, click **Create DATEV Export**. The ZIP is attached to a **DATEV Export** record, so every handoff is logged (who, when, period, row count). A second export for the same period asks for confirmation first.
- **Consultant Booking mode**: groups Sales Invoice, Purchase Invoice, Payment Entry and Journal Entry lines into the Konto / Gegenkonto / BU-Schlüssel rows the Steuerberater expects. The fixed rules are in [accepted_export_contract.md](datev/datev/docs/accepted_export_contract.md).
- **Preview**: the **DATEV** query report shows the rows before exporting.
- **Payment Entry / Journal Entry**: DATEV account numbers and BU-Schlüssel are filled in on save, so the form shows what will be exported. On Journal Entries, selecting an Item Tax Template on a row adds the matching tax row automatically. Party-less two-row transfers (Bank an Kasse) export as one row.
- **Master data**: the Debitoren/Kreditoren file holds only the parties that appear in the exported bookings, with the Steuernummer / USt-IdNr taken from the Customer or Supplier field chosen in DATEV Settings. The export stops until those fields are set.
- **Cancelled vouchers** export with a Storno row. Accounts marked as **DATEV Automatikkonto** get no BU-Schlüssel.
- **Tax Category Type** (Sales / Purchase) limits which Tax Categories the sales and purchase forms offer.
- **Belege for DATEV Unternehmen online** (optional, per company): the export also builds a Belege package (PDFs + `document.xml`) to upload with DATEV Belegtransfer, and every booking links to its PDF via the Beleglink. See [belege_duo.md](datev/datev/docs/belege_duo.md).

## Chart of accounts SKR42

For non-profits (Vereine, Stiftungen, gGmbH) the app adds the DATEV **SKR42** chart to the setup wizard and the Company form, next to ERPNext's SKR03 and SKR04. Pick **SKR42 mit Kontonummern** when creating the company. Structure, account types and what to check afterwards: [skr42_chart_of_accounts.md](datev/datev/docs/skr42_chart_of_accounts.md).

## Switching the chart of accounts

A company that already has transactions can switch its chart of accounts, for example from SKR04 to SKR42: DATEV Settings → **Switch Chart of Accounts**. Decide per account (map, keep, remove), check the dry run, run it after a backup. See [chart_of_accounts_switch.md](datev/datev/docs/chart_of_accounts_switch.md).

## Installation

```bash
bench get-app https://git.phamos.eu/phamos/datev.git --branch develop
bench --site your-site install-app datev
```

Installing the app adds the custom fields (see [Custom fields](#custom-fields)) and the default **DATEV Mapping** records.

## Setup per company

1. **DATEV Settings**: create one record per company (Beraternummer, Mandantennummer, account number length, 9090 against account, BU-Schlüssel for incoming and outgoing payments, net/gross amounts, which Customer/Supplier field holds the Steuernummer and the USt-IdNr).
2. **Item Tax Template**: set the **BU-Schlüssel** on every template that is used for sales or purchases. Ask your Steuerberater for the keys.
3. **Personenkonten**: every Customer and Supplier needs a **Debtor/Creditor Number** per company (Customer / Supplier → Accounts). Type it by hand, or let the app assign it (see below). If it is empty, the account number of the receivable or payable account is used.
4. Optional: review **DATEV Mapping** (which document field goes into which DATEV column, per voucher type and direction).

The tax category conventions we recommend (e.g. `Inland Ust` / `Inland Vst`) are described in [tax_category_training.md](datev/datev/docs/tax_category_training.md). The app does not create Tax Categories itself.

More: [datev_workflow.md](datev/datev/docs/datev_workflow.md) (monthly handoff), [export_modes.md](datev/datev/docs/export_modes.md).

### Personenkonten

**DATEV Settings → Personenkonten** switches the automatic Personenkonto on (GitLab #42):

- **Personenkonto = account**: each party gets its own ledger account below the Debitoren/Kreditoren parent account, numbered from the range; ERPNext books on it.
- **Personenkonto = number**: the party keeps the receivable/payable account and only gets a Debitor/Kreditor number for DATEV.
- Number ranges for Debitoren and Kreditoren (default 10000–69999 and 70000–99999). Numbers have one digit more than the account number length; the ranges must not overlap. The next number is the highest one used in the range + 1, counting account numbers and Debtor/Creditor Numbers of the company, so no number is given twice.
- **Create Automatically and Require** per side: a party without a Personenkonto gets one when it is saved; a used-up range stops the save. Without it, use **Actions → Create Debtor Account / Create Creditor Account** on the Customer or Supplier.

Existing parties (GitLab #43): **DATEV Settings → Assign Personenkonten** gives every Customer and Supplier without a Personenkonto one, oldest first, by default only those with bookings in the company. Preview first, then the run, both as background jobs. Parties that have one stay as they are; in mode account, a party that already has its own account below the parent only gets that account's number.

## Custom fields

All custom fields belong to module **DATEV** and are shipped as fixtures. On documents and masters they sit in a **DATEV** tab, which is always the last tab of the form. In child-table rows they form a **DATEV** section right after the accounting fields of the row.

The layout is meant to survive ERPNext updates: each tab is anchored on a field that ERPNext never puts fields after (the Connections tab, or the last field of the form), and each child-table section is closed by an unlabelled section break. If an anchor disappears in a later ERPNext version, Frappe appends the DATEV fields at the end of the form; nothing breaks.

| DocType | Fields |
|---|---|
| Sales Invoice, Purchase Invoice | DATEV Account No (receivable / payable account) |
| Sales Invoice Item, Purchase Invoice Item | DATEV Account No, BU-Schlüssel |
| Payment Entry | DATEV Account No, DATEV Against Account No, BU-Schlüssel |
| Journal Entry | DATEV Account No (party side), DATEV Against Account No (transfers) |
| Journal Entry Account | DATEV Account No, Item Tax Template, BU-Schlüssel, DATEV Auto Tax |
| Item Tax Template | BU-Schlüssel |
| Party Account | Debtor/Creditor Number |
| Account | DATEV Automatikkonto |
| Tax Category | Tax Category Type |
| Sales Invoice, Purchase Invoice, Journal Entry, Payment Entry | DATEV GUID, Belege Package, Belege Package Date (section DATEV Unternehmen online) |

The field name `debtor_creditor_number` on Party Account has no `custom_` prefix for historical reasons; keep it, the export and existing sites rely on it.

### Existing records

The DATEV fields are filled when a record is saved. Records submitted before the app was installed (or before an account was renumbered) have them empty or out of date. **DATEV Settings → Fill DATEV Fields** fills them on submitted and cancelled Sales Invoices, Purchase Invoices, Payment Entries and Journal Entries of that company, from the same sources as a save:

- First a preview per document type (records, field values, examples), then the run, both as background jobs.
- Optional: only records from a posting date on, and *Refresh fields that already have a value* after a renumbering.
- Never changes amounts, taxes, GL Entries, the automatic tax lines of Journal Entries or the modified date, and never blanks a value. A BU-Schlüssel typed on a Journal Entry row is kept.
- Two Journal Entry values have no source, so the preview shows them as tables to fill in:
  - **BU-Schlüssel per account combination**: income and expense rows with neither a BU-Schlüssel nor an Item Tax Template, grouped by their account and the tax accounts of their entry. The value entered is written to all of these rows; an empty value leaves them without one. The first preview suggests a BU-Schlüssel where the Item Tax Templates of those tax accounts agree on one.
  - **Account No per party**: Customers and Suppliers without a Debitor/Kreditor number. Their Journal Entries get the party account's number in the header, as on save, unless a number is entered here.
  - Run *Preview Again* after typing, so the counts include the typed values. The tables live in the dialog only; closing it discards them.
- Accounts Manager and System Manager only.

## Permissions

Exports can be created by **Accounts User** and **Accounts Manager**, and only for companies the user is allowed to read (User Permissions on Company are respected). DATEV Settings and DATEV Mapping can be changed by Accounts Manager and System Manager.

## Development

```bash
bench --site your-site set-config allow_tests true
bench --site your-site run-tests --app datev
```

Linting uses pre-commit (ruff, prettier, eslint):

```bash
pre-commit install
```

## Branches

`develop` is the Frappe/ERPNext v16 line; it uses `datev/workspace_sidebar` and `datev/desktop_icon`. `version-15` is the v15 line, where a Workspace "DATEV Integration" takes their place.

## Not included (yet)

Sending documents to **DATEV Unternehmen Online** is not part of this version.

## License

GPL-3.0, see [license.txt](license.txt).
