# DATEV XSD files (test fixtures)

Official schema of the DATEV XML-Schnittstelle online, version 6.0, used by `test_duo.py` to validate the generated `document.xml` (GitLab #37).

- Source: https://developer.datev.de/assets/XSD_3c866dbe96.zip (downloaded 2026-12-14)
- `Document_v060.xsd` (2022-11-17) imports `Document_types_v060.xsd` (2021-07-05). Keep both together, unchanged.
- The ledger schemas of the same ZIP (`Belegverwaltung_online_ledger_*`) are not stored yet; add them with the ledger data (#39).

When DATEV publishes a new version (see the changelog on developer.datev.de), replace both files and run the tests.
