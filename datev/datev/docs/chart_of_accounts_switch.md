# Chart of Accounts Switch

Switches the chart of accounts of a company that already has transactions, for example from SKR04 to SKR42 (GitLab #84). A person decides per account where it goes; posted entries move with their accounts, amounts never change, and past months export with the new numbers.

Start it from **DATEV Settings → Switch Chart of Accounts**. Only System Manager and Accounts Manager can open it.

## Steps

The switch is a wizard (GitLab #94): a row of steps above the table, each with its own rows and buttons. Back and Next move between them; a step's count shows the rows still open (orange: must be done, yellow: needs a look, blue: optional, ✓: done). The coloured counts below the steps open the step they belong to. The switch opens on the first step that still has open rows; nothing about the step is stored.

Going back is always possible until the run. Going forward stops at a step that is not done (GitLab #97): *Next* stays disabled, with the reason, until
- every row of *Accounts with bookings* and of *Warnings* has a confirmed decision, and
- the last *Dry run* of the saved mapping shows no blockers (for *Run*).

*Accept all in this step* confirms the rows of *Accounts with bookings* or *Unused accounts* that have an action. Rows without an action stay open. Rows with a warning are never accepted in bulk: each one is confirmed on its own, and confirming it acknowledges the warning. The server enforces this too: `accept_step` refuses the Warnings step, and the run refuses while a warning row is not confirmed.

Every account row is in exactly one of the three row steps: a row with a warning in *Warnings*, any other row with ledger entries in *Accounts with bookings*, the rest in *Unused accounts*. Saving recomputes the warnings, so a row can move between steps after a save.

1. **Setup.** Pick the target chart and save. Every ledger account of the company is loaded with its ledger entries, balance and a proposal. *Reload Accounts* brings in accounts created since; decisions already taken stay. The account number length after the switch is set here too (see below); it starts at the current length from DATEV Settings.
2. **Accounts with bookings.** Decide per account and confirm it.
   - **Map to Target**: the account becomes an account of the target chart. One account is renumbered and renamed; further accounts with the same target are merged into it.
   - **Keep**: the account stays as it is, with number, name and group. Personenkonten (numbers longer than the target chart's) are proposed as Keep.
   - **Remove**: the account is deleted. Only for accounts without ledger entries.
   - Every account with ledger entries needs a **confirmed** decision. *Accept all in this step* confirms the proposals; rows without a proposal need a decision first.
3. **Warnings.** Rows whose decision needs a second look; the warning is shown as a column. Confirm each row or change it. When the same warning is on several open rows, the step lists it once with its rows and *Confirm these n rows*: read it once, confirm all rows it applies to. There is no accept-all for the whole step. Warnings are stored in English, so a warning has the same text for every user; the wizard, the table and the Excel export show them in the reader's language. Account types carry ERPNext's names there; with *Accounting Terms for Account Types* on DATEV Settings they are named in accounting terms instead (German: Debitoren, Kreditoren, Kasse, Rundungsdifferenzen). ERPNext's own forms keep ERPNext's names either way.
4. **Unused accounts.** One summary line ("957 unused accounts: 727 mapped, 0 kept, 230 removed"); *Show the list* opens the rows. They follow their proposal; change a row only where the proposal is wrong. *Accept all in this step* marks them as checked; it is optional.
   *Number ranges* (only when the account number length changes): the Debitoren and Kreditoren ranges and the 9090 / 9000 accounts for the new length, proposed from DATEV Settings.
5. **Steuerberater review** (optional). *Export to Excel* for the Steuerberater, *Import from Excel* after their changes (Action, Target Account, Confirmed). The file is in the reader's language; the import reads Action in English, the user's language or the system language.
6. **Dry run.** Shows the plan in the step: blockers first (each with a button to the step its row is in), then groups to create, accounts renumbered or merged, target accounts created empty, kept and removed accounts, and the balance per root type before and after. Unused accounts set to Remove that a template or default still uses block the run; *Keep the n accounts that are used elsewhere* keeps them and runs the dry run again. Any change to the mapping makes the dry run stale.
7. **Run** after a backup of the site (tick the box in the step), at a time nobody posts entries. It runs in the background, in one transaction: if anything goes wrong, nothing is changed and the switch is marked *Failed* with the log. While it runs, the wizard shows only this step and reloads by itself.
8. **After the switch.** A checklist:
   - *Check Default Accounts* suggests the new chart's account for defaults that point to kept accounts or are empty. The checklist counts the defaults that point to a kept, missing or unfitting account; defaults that are empty are not counted.
   - *Refresh DATEV Fields* opens Fill DATEV Fields with "refresh" ticked, because submitted documents still hold the old DATEV account numbers.
   - *Open DATEV Export*: export one month before and one after the switch and compare them.
   The last two points are ticked by hand; the ticks are kept in the browser.

The rows of a step are shown as a list: every row with its facts (root type, ledger entries, balance), the instruction in colour (yellow: warning to check, orange: no decision yet, blue: proposal to confirm, green: confirmed) and Action and Target Account right there, so no row has to be opened. The list shows the open rows (*All* shows the confirmed ones too). *Confirm* takes a row off the list: the next row moves into its place, with its *Confirm* button at the same spot and focused, so a click or Enter handles the next row. *Undo last*, right next to it, brings the last confirmed rows back one by one (as long as the form is open). Under *All*, a confirmed row has *Reopen*. Ctrl+S saves. *Show as table* brings back the table.

## Account number length

DATEV has one length, the Sachkontenlänge (4 to 8 digits); a Personenkonto has one digit more. The switch can change it together with the chart (GitLab #99), because changing *Account Number Length* on DATEV Settings alone is refused once the company has bookings (#95): it would renumber nothing.

- **Sachkonten** get zeros at the end: 1200 becomes 12000. Accounts of the new chart are created with the new length.
- **Personenkonten** follow the rule picked on the switch: *Zeros at the end* (10001 → 100010) or *Zeros after the first digit* (10001 → 100001). Both the accounts (Personenkonto as account) and the Debtor/Creditor Numbers change.
- **Numbered groups** that may stay, such as SKR04's 10000 Debitoren and 70000 Kreditoren, change the same way. Group numbers of other lengths (SKR04's 1, 2, … for structure) stay.
- A number is a Sachkonto if it has the current length, a Personenkonto if it has one digit more; any other length blocks the dry run. SKR04 has a few 5-digit Sachkonten (70001 Wareneingangs-Verrechnungskonto); they are treated like Personenkonten, as the export does today.
- **Shorter** numbers are possible only where the digits that go are zeros; otherwise the dry run lists the accounts as blockers.
- The dry run lists every number that changes, old and new, and blocks numbers used twice, Personenkonten outside their new range, overlapping ranges, and ranges or 9090 / 9000 accounts of the wrong length.
- The run renames the accounts, changes the Debtor/Creditor Numbers and saves DATEV Settings with the new values, all in the switch's one transaction.
- Afterwards, *Refresh DATEV Fields* is required: submitted documents still hold the old numbers, and the export refuses numbers of the wrong length.

## Proposals

| Proposal | When |
|---|---|
| Shipped mapping | A mapping file for this pair of charts ships with the app. Today: SKR04 → SKR42 (`chart_of_accounts/mappings/skr04_to_skr42.json`). |
| Same number | The target chart has the number, and the names agree. SKR04 and SKR42 reuse some numbers for other things, many of them tax accounts, so a number alone is not enough. |
| Similar name | Same root type, name at least 90 % alike. |
| Personenkonto | Number longer than any target number → Keep. |
| Unused account | No ledger entries and no match → Remove. |

The SKR04 → SKR42 mapping is generated by `chart_of_accounts/tools/build_skr04_skr42_mapping.py` from the two chart files. It only proposes a target when root type, tax rate ("19 %"), tax side (Vorsteuer/Umsatzsteuer), remaining term ("Restlaufzeit größer 1 Jahr") and the meaningful words agree. It never proposes several SKR04 accounts for one SKR42 account, because the switch would merge them and a merge cannot be undone. A DATEV review of the generated pairs (GitLab #91, 2026-12-11) corrected four tax pairs and dropped eleven (see `REVIEWED` and `DROPPED` in the tool). 797 of 1027 SKR04 accounts get a proposal; the rest are left to a person. When a shipped mapping exists, it is the only source of proposals for the source chart's accounts: an account it leaves out is left out on purpose and gets no guess by number or name.

**It is a proposal list, not tax advice**: every row is confirmed in the switch. The open Steuerberater questions (automatic accounts AV/AM, VAT receivables, import VAT, Gewerbesteuer, equity under § 62 AO, Sonderposten, spheres) are in the review note on #91.

## Rules from ERPNext

- Accounts can only be merged within the same root type (Asset, Liability, Equity, Income, Expense) and currency. The target picker offers only accounts of the row's root type; save refuses others.
- A Receivable, Payable or Stock account with ledger entries keeps its account type, because ERPNext does not let that change (the receivables, payables and stock reports would break). The row shows a warning.
- ERPNext refuses to rename accounts while ledger entries were posted in the last 5 minutes.
- Companies in a group of companies are refused: ERPNext would rename the child companies' accounts too.

## How the run works

Order: create the target groups (existing groups of the same name are reused) → delete removed accounts and *replaced* ones (mapped accounts without ledger entries that nothing links to: deleting them and creating the target fresh is much cheaper than renaming) → renumber, via a temporary number where the new number is still held by an account that moves later → merge → final numbers → move every account into its target group with the target's account type → create the target accounts nobody maps to → delete empty old groups → rebuild the account tree → compare every resulting balance with the plan → set the new chart on the Company.

Renumbering and merging are ERPNext's own operations (`frappe.rename_doc`), so every ledger entry and every link (templates, defaults, items, DATEV Settings …) moves with the account.

Two safeguards keep the run all or nothing:
- Frappe limits the writes of one transaction (200,000). Every rename updates about 160 fields that link to Account, and ERPNext's merge rebuilds the account tree, which commits on its own above that limit. The run raises the limit for its transaction.
- Any commit during the run is refused, so the transaction is rolled back instead of leaving half a chart.

## Runtime

Most of the time goes into renames: each one updates every field that links to Account. On a test company with the full SKR04 chart, replacing unused accounts instead of renaming them cut the renames from 775 to the accounts with entries or links. On a production site with large tables, plan for minutes, not seconds; the background job may run up to 3 hours.
