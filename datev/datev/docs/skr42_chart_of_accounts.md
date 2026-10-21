# SKR42 chart of accounts

The app ships the DATEV Kontenrahmen **SKR42** (Branchenpaket für Vereine, Stiftungen und gGmbHs, Bilanz variant) as an ERPNext chart of accounts template, in the same file format as ERPNext's own `de_kontenplan_SKR03.json` and `de_kontenplan_SKR04.json`. When the company country is Germany, the setup wizard and the Company form list **SKR42 mit Kontonummern** next to SKR03 and SKR04.

Source: DATEV-Kontenrahmen SKR 42, gültig für 2026 (Art.-Nr. 12901, PDF). The PDF is DATEV's own form and is not part of the repository.

## How the chart is built

The PDF has two columns per page: the Bilanz- or GuV-Posten on the left, then Kontenfunktion, account number and name. [tools/parse_skr42_pdf.py](../chart_of_accounts/tools/parse_skr42_pdf.py) reads the words with their coordinates (PyMuPDF), splits the columns, de-hyphenates line breaks and writes one CSV row per account. [tools/build_skr42_chart.py](../chart_of_accounts/tools/build_skr42_chart.py) turns the rows into the ERPNext tree:

- **Bilanz**: the roots `Aktiva`, `Passiva - Eigenkapital` and `Passiva - Verbindlichkeiten` as in the SKR04 chart, the HGB § 266 levels below them (`A - Anlagevermögen` › `II - Sachanlagen`, `B - Umlaufvermögen` › `IV - Kassenbestand …`, `B - Rückstellungen`, `C - Verbindlichkeiten`, …) derived from the account number ranges, and the Bilanzposten of the PDF as the lowest group level. A Posten of the form "A oder B" names the position for a debit and a credit balance; the chart keeps the side that matches the root. Class 2 is split into `A - Eigenkapital`, `B - Sonderposten` and `C - Noch nicht verwendete Spenden`.
- **GuV**: one root per GuV-Posten of the PDF (`Erträge aus Mitgliedsbeiträgen …`, `Erträge aus Spenden`, `Umsatzerlöse`, `Sonstige betriebliche Erträge`, `Löhne und Gehälter`, …) with `root_type` Income or Expense, as the SKR04 chart does with the § 275 HGB positions. The Ergebnisverwendung accounts 7700–7790 are collected in two roots, `Ergebnisverwendung - Entnahmen aus Rücklagen und Kapital` (Income) and `… Einstellungen …` (Expense).
- **Sub-groups** in the SKR04 style (`Kasse (Gruppe)`, `Bank (Gruppe)`, `Abziehbare Vorsteuer (Gruppe)`, `Umsatzsteuer (Gruppe)`, `Erhaltene Skonti (Gruppe)`, `Raumkosten (Gruppe)`, …) are curated by number range in the build script.
- **Names**: ERPNext stores an account as `<number> - <name> - <company abbr>` in a 140-character field, so names are kept at 120 characters or less with the abbreviations the SKR04 chart uses (`VG`, `Verb.`, `Anz.`, `f.`, `innergem.`, …) and a few hand-shortened ones. The `- Restlaufzeit …` lines of the PDF are prefixed with the account they belong to. Two accounts with the same name under one Posten get the number as a suffix, e.g. `4334 - Erlöse 7 % USt (4334)`.

### Account types

ERPNext fills the Company defaults from the **last created** account of a type. Only the account that should become the default carries the type; the groups carry it too, so accounts added later under them inherit it in the tree view.

| Default | Account |
|---|---|
| Receivable | 1200 Forderungen aus Lieferungen und Leistungen |
| Payable | 3300 Verbindlichkeiten aus Lieferungen und Leistungen |
| Cash | 1600 Kasse |
| Bank | 1800 Bank |
| Income Account | 4200 Erlöse (and 4300, 4340, 4400, 7000, 7010, 7100, 7119) |
| Cost of Goods Sold (default expense) | 6990 Herstellungskosten |
| Depreciation | 6220 Abschreibungen auf Sachanlagen |
| Capital Work in Progress | 0700 Geleistete Anzahlungen und Anlagen im Bau |
| Stock | 1000, 1040, 1100 (Bestand) |
| Tax | all accounts in `Abziehbare Vorsteuer (Gruppe)` and `Umsatzsteuer (Gruppe)`, 1950, 7600, 7610; tax rates on 1401/3801 (7 %) and 1406/3806 (19 %) |
| Equity | 2500 Vereinskapital, 2900 Gezeichnetes Kapital and the Eigenkapital groups |
| Temporary | 9000, 9008, 9009 Saldenvorträge |

Not set: **Round Off** (SKR42 has no rounding account; pick one, e.g. a sonstige-Aufwendungen account, in Company settings) and **Stock Received But Not Billed** (ERPNext's SKR04 chart invents a 5-digit account for it; this chart does not).

### Left out on purpose

- Reserved ranges (`R`, no name) and the 5-digit sub-accounts of the PDF (`4220 1`, `4220 2`, …): the chart is 4-digit.
- Class 9 (Vortrags-, Kapital-, Korrektur- und statistische Konten) except 9000, 9008 and 9009, which an opening-balance import can use.
- Accounts DATEV marks with footnote 11 or 12 ("wird im folgenden Jahr gelöscht"), e.g. 2963–2969, 3860, 4136, 4138, 5175, 5176, 5560, 5565.
- Personenkonten (Debitoren 10000–69999, Kreditoren 70000–99999): ERPNext keeps customers and suppliers on the party accounts; see the Debtor/Creditor Number in the README.
- The Kontenfunktion flags (AM, AV, S, F) and the Sphären-Kostenstellen 1–4/9 of the Branchenpaket. The CSV written by the parser keeps the flags for later use.

## After creating a company

1. Check the Company defaults listed above and set a Round Off account.
2. If advances received are booked through a Default Advance Received Account, set Account Type *Receivable* on 3250 (or the matching 32xx account).
3. Rename the placeholder bank accounts (1700 Bank (Postbank), 1810 Bank 1, …) and set Account Type *Bank* on every bank account that Payment Entries will use.
4. Enter the DATEV Settings with Sachkontenlänge 4.

## Rebuilding from a new DATEV PDF

```bash
cd ~/frappe-bench-v16/sites
../env/bin/python -I ../apps/datev/datev/datev/chart_of_accounts/tools/parse_skr42_pdf.py <skr42.pdf> skr42.csv ../apps/erpnext/erpnext/accounts/doctype/account/chart_of_accounts/verified/de_kontenplan_SKR04.json
../env/bin/python -I ../apps/datev/datev/datev/chart_of_accounts/tools/build_skr42_chart.py skr42.csv ../apps/datev/datev/datev/chart_of_accounts/de_kontenplan_SKR42.json
```

The parser needs PyMuPDF (`pymupdf`, part of the bench environment). Both scripts print what they drop or rename on stderr; read that log after a new DATEV year and extend the typo, abbreviation and override tables in the build script where names changed. The SKR04 JSON is only used as a vocabulary for de-hyphenation.

## How the chart is registered

ERPNext reads chart templates only from its own folder and has no hook for other apps. [chart_of_accounts/__init__.py](../chart_of_accounts/__init__.py) replaces the two whitelisted methods `get_charts_for_country` and `get_chart` through `override_whitelisted_methods` (setup wizard, Company form) and, from the Company `validate` hook, points ERPNext's module-level `get_chart` at the app's version, because `Company.on_update` calls it directly when it creates the accounts. The JSON file is ready to be proposed to ERPNext as a verified chart; once it is upstream, the override can go.
