# Classic Microsoft Purview metadata extraction accelerator

Export **catalog metadata, not source data**, from an existing classic Microsoft Purview account before migration. This read-only Python reference implementation writes a versioned archive and CSVs. It does not depend on Microsoft Fabric or a destination catalog, and it does not import into one.

Microsoft has announced [November 12, 2027](https://aka.ms/DG-Deprecation) as the end-of-support date for Purview **data governance**. The announcement does not retire Purview security and compliance features.

## What it captures

- Assets, curated and scanned descriptions, business assets and relationship edges, and supported column/schema links.
- Classifications, labels, managed attributes, custom fields, and owner/steward/expert account IDs.
- Glossary terms, categories, related terms and assignments, type definitions, and dataset/process lineage.
- The JSON response bodies as returned by the API, plus CSVs for review. Offline commands can rebuild, verify, and compare exports without credentials or network access.

This is a **pilot-ready reference, not a certified migration tool**. It does not export scan settings, role assignments, source data, credentials, workflows, or data access policies, and does not resolve identities through Microsoft Graph. A full export covers the supplied collection inventory; it cannot discover a collection that was left out or hidden by permissions.

## Install

Use Python 3.12 or later and your organization's approved package source. In PowerShell, from a checkout:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
Copy-Item settings.example.yaml settings.yaml
```

On Linux, use `.venv/bin/python` instead of `.\.venv\Scripts\python.exe` and `cp` instead of `Copy-Item`. The examples below use `python`; activate the environment or substitute its interpreter path.

## Prepare access and storage

1. In the Azure portal, open the Purview account's **Properties** and [find its Atlas endpoint](https://learn.microsoft.com/en-us/purview/data-gov-api-atlas-2-2#atlas-endpoint). Use the account origin or the Atlas endpoint ending in `/datamap`. Set `cloud` based on **where the account is hosted**, not its Microsoft 365 plan. [Microsoft 365 GCC uses worldwide Graph endpoints](https://learn.microsoft.com/en-us/graph/deployments); this does not establish the Azure cloud for a particular Purview account. The commercial profile uses `login.microsoftonline.com` and `https://purview.azure.net/.default`. The government profile selects `login.microsoftonline.us`, expects a `.purview.azure.us` account, and **requires the operator to confirm and supply the actual Purview token scope**. Do not treat either profile as validated for your tenant until you run the preflight. If using a private endpoint, perform the trial from the approved network and verify private DNS.
2. Register a dedicated single-tenant app. Use a certificate issued or approved by your security team. Start with **Data Reader** on the required collections, including any that restrict inheritance. Microsoft documents [Data Curator for the Catalog data plane](https://learn.microsoft.com/en-us/purview/data-gov-api-rest-data-plane#set-up-authentication-using-service-principal); if a read is refused, check the collection and obtain explicit approval before granting any write-capable role. Remove temporary access after the run. The tool uses catalog reads only, including the read-only search `POST`, and does not follow redirects.
3. Configure `output_folder` as an existing, absolute path approved for these files. Do not use a Git checkout, OneDrive or another sync folder. Raw and CSV exports may contain internal infrastructure names, business descriptions, and personal identifiers. Do not attach them to a GitHub issue, paste them in chat, or share them with an unapproved party.

Set credentials in the local process environment, never in the settings file or source code. For a certificate:

```powershell
$env:AZURE_TENANT_ID = "<tenant ID>"
$env:AZURE_CLIENT_ID = "<application client ID>"
$env:AZURE_CLIENT_CERTIFICATE_PATH = "D:\ApprovedCerts\purview-export.pfx"
```

If needed, supply `AZURE_CLIENT_CERTIFICATE_PASSWORD` through your approved secret-handling mechanism. For a short trial, `AZURE_CLIENT_SECRET` can be supplied **instead of** the certificate path, where approved. The exporter rejects simultaneous certificate and secret settings.

## Run a small pilot

Use short **collection IDs**, not display names. Start with a known nonempty collection and one staff-curated business asset whose related records a steward can check in the classic portal.

```text
python -m purview_export check --collection finance-id
python -m purview_export find "Pilot agreement" --collection root-id
python -m purview_export run --collection root-id --collection finance-id
python -m purview_export verify --run "<run folder printed by run>"
```

- `check` probes search, entity details, type definitions, and glossary access. Term and lineage calls that lack a suitable sample are reported as not exercised. A visible sample is not proof of access to every collection.
- `find` prints matching asset metadata to the local console. Add any relevant `typeName` values to `business_asset_types` in your local settings.
- `run --collection` searches **only the explicitly supplied collection IDs** for primary assets; add child and root collections explicitly. Definitions and glossary reads are account-level, and bulk entity/lineage responses can contain linked metadata outside the primary scope. Unresolved edges go in `external_references.csv`; add the linked target's collection explicitly if it is in the approved pilot scope.
- Have the steward compare the agreement with the archive: IDs, business attributes, links to tables and columns, glossary definitions and term assignments, and applicable lineage. Compare known hierarchy to the portal. The exporter preserves returned term hierarchy information and does not assume an undocumented query parameter retrieves every parent; obtain an approved portal export or inventory as a separate fallback if needed.

## Full export and refresh

Have the steward supply an independent inventory of **all in-scope collection IDs**, including empty and inheritance-restricted collections. Enter each ID and its independently reconciled exact **search-hit count** in `expected_collections`. The count is for the same catalog search scope before glossary hits or schema records are separated into their own tables. A portal total that uses different filters or is approximate is not a suitable substitute. Run during a quiet window; this is not a point-in-time snapshot.

```text
python -m purview_export run --all
python -m purview_export verify --run "<new run>"
python -m purview_export tables --run "<new run>"
python -m purview_export compare --run "<new run>" --with "<previous run>"
```

- Each collection is searched separately and paginated. A search at or above [Purview's 100,000-result ceiling](https://learn.microsoft.com/en-us/purview/data-gov-best-practices-disaster-recovery-migration#limitations-and-considerations) is a gap: this version does not automatically partition oversized collections. Plan a separately validated subdivision before using it on a collection of that size.
- Exit `0` means mechanical checks passed, **not** that the export is migration-ready. Exit `1` means a gap (or no `find` match). Exit `2` means the command could not complete, including incompatible comparisons. Refused reads, missing entities, coverage mismatches, and unresolved full-scope links are gaps. Check `csv/run_log.csv` before sign-off. Start a new run after interruption.
- `tables` regenerates CSVs from the archive. `verify` compares the CSVs against it. `compare` accepts only gap-free full runs from the same source, with the same collection IDs and configured business asset types; expected counts may change.
- Record any remaining exclusions or platform limitations and get steward sign-off. The destination team can then build its own importer or re-scan source systems and map curated metadata onto the new catalog.

## Archive contract (version 1)

| Output | Purpose |
| --- | --- |
| `run.json` | Schema version, source account, selected collections, expected counts, run status, and acquisition checks |
| `raw/*.json` | Numbered envelopes with operation, context key, and the original parsed JSON body, including type definitions |
| `csv/assets.csv`, `csv/business_assets.csv`, `csv/columns.csv` | Join by source account and GUID; business assets also appear in `assets.csv`; columns join to their parent by `asset_id` |
| `csv/relationships.csv`, `csv/lineage.csv` | Business/entity relationships observed at each end, and directed lineage edges |
| `csv/glossary_terms.csv`, `csv/glossary_categories.csv`, `csv/term_relationships.csv`, `csv/term_assignments.csv` | Glossary objects, links and assignments keyed by GUID |
| `csv/tags.csv`, `csv/custom_fields.csv`, `csv/people.csv` | Other metadata attached by record ID; people are identifiers only |
| `csv/run_log.csv`, `csv/external_references.csv` | Coverage results and unresolved references in the export |

Use the **source account + GUID** to join records inside and across runs. Keep entity type and qualified name for mapping to a target, but don't assume a target will reuse either identifier. Raw JSON is the authoritative input for machine transformation; CSVs are a review projection, use UTF-8 with a BOM, and neutralize formula-like text for spreadsheets. The exporter stores no credentials in the archive and sends no telemetry of its own.

## Run tests without a Purview account

```text
python -m pip install ".[test]"
python -m pytest
```

Tests use made-up API responses and do not call Azure. The workflow runs on Windows and Linux with Python 3.12 and 3.14.
