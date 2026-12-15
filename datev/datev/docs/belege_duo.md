# Belege for DATEV Unternehmen online

GitLab #36, #37, #38 (milestone "DUO xml"). The monthly DATEV export can deliver the PDFs of the exported documents too, so the Steuerberater sees each booking's Beleg in DATEV.

## How it works

1. **DATEV Export** (unchanged): the Buchungsstapel and master data go into the export ZIP as before.
2. **Belege package**: a second ZIP in the format of the DATEV XML-Schnittstelle online v6.0. It holds one `document.xml` and one PDF per document, named `<GUID>.pdf`. It is built in a background job after the export and attached to the same DATEV Export record.
3. **Beleglink**: every Buchungsstapel row of a document in the package carries Beleglink #20 = `BEDI "<GUID>"`. After the package is uploaded to DATEV Unternehmen online, DATEV Rechnungswesen shows the PDF next to the booking.

A plain ZIP of PDFs with file names in the export would not work: DATEV can only link a booking to a document it already holds in Unternehmen online, and it finds that document by its GUID.

Only documents are sent, no booking data, so the bookings still come from the Buchungsstapel and nothing is booked twice. Ledger data (#39), cash (#40) and the API upload (#41) are later slices.

## Setup (DATEV Settings → DATEV Unternehmen online (Belege))

- **Belege Transfer** = *Document Package*. Agree this with the Steuerberater first: the client needs DATEV Unternehmen online with Belege online.
- **Generating System**: the name DATEV shows for the packages (default ERPNext).
- **Belege per Document Type**, one row per document type (Sales Invoice, Purchase Invoice, Journal Entry, Payment Entry):
  - **PDF Source**: *Attached PDFs* (e.g. the supplier's original invoice), *Print Format*, or *Attached PDFs, else Print Format*. An empty Print Format means the document type's default print format.
  - **Belegkreis** (optional): Rechnungseingang / Rechnungsausgang.
  - **Kategorie / Ordner / Register** (optional): the folders in Belege online, at most 30 characters each, with `{YYYY}` and `{MM}` for the year and month of the period. Leave all three empty to use DATEV's default folders.

Switching Belege Transfer on suggests rows for Sales Invoice (attached PDF, else print format) and Purchase Invoice (attached PDF).

## Monthly flow

1. DATEV page → **Create DATEV Export** as usual.
2. The DATEV Export form shows that the Belege package is being built, then reloads.
3. **Download → Buchungsstapel ZIP** and **Download → Belege ZIP**. Large months are split into several Belege ZIPs (at most 4,999 documents or about 100 MB each).
4. Upload each Belege ZIP with **DATEV Belegtransfer**, then hand over the Buchungsstapel.

## Rules

- **GUID**: each document gets its **DATEV GUID** once, when it first goes into a package. It never changes and is not copied when the document is duplicated or amended (an amended invoice is a new Beleg). The DATEV tab of the document shows the GUID, the last package and its date.
- **No PDF, no link**: a document whose PDF source is *Attached PDFs* and which has no PDF attached gets no GUID and no Beleglink. The export lists it as *No PDF*. Attach the PDF and create the export again if DATEV should show it.
- **Failed**: if a PDF cannot be read or printed while the package is built, the row shows *Failed*. Its booking already carries the link, so fix the cause and use **Rebuild Belege Package**.
- **Limits** (DATEV): at most 20 MB per PDF, 50 PDFs per document, 4,999 documents per package. File names are ASCII (the GUID).
- **Cancelled documents** get no new GUID. A Storno row links the same PDF as the original if the original has one.
- **Payments link the invoice**: a payment row (Payment Entry or Journal Entry against an invoice) without a Beleg of its own carries the Beleglink of the invoice it settles, as DATEV's own exports do. The invoice needs its GUID first: exported with its PDF in the same or an earlier period. A net payment line for several invoices (Payment lines = per payment) gets no link; choose *per invoice* to link each line. Credit notes and Storno rows keep their own rules. (GitLab #110)
- **Preview**: the DATEV report shows the Beleglink of documents that already have a GUID; it never creates one.

## Validation

The tests validate every generated `document.xml` against DATEV's official `Document_v060.xsd` (version 6.0), stored unchanged in `datev/datev/tests/fixtures/datev_xsd`. A valid file is not yet proof that DUO accepts the package: only a test upload shows that.

## Open points for the first customer

- Test upload of one month into a **test client** via Belegtransfer: are the documents in the expected folders?
- Steuerberater test import: does the Beleglink open the PDF, and does it work when the Buchungsstapel is imported **before** the package has been processed?
