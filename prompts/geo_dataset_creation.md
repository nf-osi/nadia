# GEO and SRA Datasets — geo_synapse Enrichment

Read this file whenever a publication group contains a **GEO series (`GSE…`)** or an **SRA study (`SRP…`/`ERP…`/`DRP…`)** dataset, for NEW and ADD outcomes alike.

`lib/geo_enrichment.py` runs the discovery half of [geo_dataset_creation](https://github.com/sagebio-ada/geo_dataset_creation) (`geo_synapse`), Sage's GEO → Synapse pipeline. In one call it returns, for every downloadable file:

- the direct ENA FASTQ URL, with md5 and byte size. It resolves GSM → SRR/SRX → ENA, and falls back to the series' SRP when GSM records are missing runs.
- GEO FTP supplementary files: series-level processed files, or per-sample CEL/IDAT files for array studies.
- per-sample metadata from GSM characteristics, ENA and BioSample attributes, already joined to each file.
- verbatim ENA run fields: `instrument_model`, `scientific_name`, `library_strategy`, `library_layout`, and others.

It is **read-only**. It never writes to Synapse, so NADIA's own entity creation, schema-driven annotation and safety rules apply unchanged. It replaces `get_file_list_geo()` and `fetch_geo_full_soft()`-style ad-hoc parsing for these datasets. It does not replace the schema, the gap-fill or the Dataset builder.

---

## 1 — Collect once per accession

```python
import sys, os, json
sys.path.insert(0, os.environ.get('AGENT_REPO_ROOT', '.') + '/lib')
from geo_enrichment import collect_geo_dataset, varying_sample_fields

geo = collect_geo_dataset(accession_id)          # 'GSE…' or 'SRP…'
geo_ok = geo is not None and not geo['error'] and geo['files']
if geo is not None:
    with open(os.path.join(WORKSPACE_DIR, f'geo_{accession_id}.json'), 'w') as f:
        json.dump(geo, f, indent=2)
if not geo_ok:
    # geo_synapse not installed (None), an API failure (error), or nothing found.
    # Log the reason, then use get_file_list_geo() / get_file_list_sra()
    # from prompts/repo_apis.md exactly as before. Rule 5: never stop the run.
    print(f"  {accession_id}: geo_synapse unavailable or empty "
          f"({'not installed' if geo is None else geo['error'] or 'no files'}) — using repo_apis.md path")
```

Returned keys:

| Key | Contents |
|---|---|
| `path` | `gsm` (normal), `srp` (GSM records were incomplete; runs taken from the series' SRP), `geo_supplementary_only` (no SRA data, e.g. arrays) |
| `files[]` | `name`, `url`, `size_bytes` (None for GEO FTP), `md5`, `kind` (`sra_fastq` / `geo_supplementary`), `file_host` (`ENA` / `GEO`), `sample_id` (GSM, SAMN for SRP, or GSE for series-level files), `run_accession`, `biosample_accession`, `sample_metadata` (raw per-sample strings), `raw_run` (verbatim ENA fields), `geo_format_hint` |
| `series` | `title`, `summary`, `pubmed_ids`, `contributors` (`Firstname Lastname`), `srp`, `bioproject`, `nsamples`, `is_public`, `keywords` |
| `dataset_candidates` | Values for the Dataset `ctx`. See §5. |
| `download_errors`, `notes` | For the curation comment (§7) |

---

## 2 — Verify ownership and collect related accessions

- **Standard 7:** if `geo['series']['pubmed_ids']` is non-empty and does not contain the paper's PMID, the accession belongs to another paper. Discard it, exactly as for a failed `esummary` `PubMedIds` check. If `pubmed_ids` is empty, fall back to the `esummary` check from CLAUDE.md.
- **Standard 8:** add `insdc.sra:{series['srp']}` and `bioproject:{series['bioproject']}` (when present) to the project's `alternateDataRepository`. They are related accessions of the same deposit. Do **not** create separate Datasets for them.

---

## 3 — Create the File entities (`synapse_workflow.md` Step 1)

All of a GSE's files go into the one `GEO_{GSE}_files` folder and the one Dataset, the same layout as before. The existing file-count rules still apply, including the >100-file landing-page rule in `daily_task_template.md`.

```python
for rec in geo['files']:
    size = rec['size_bytes'] if rec['size_bytes'] is not None else get_geo_ftp_size(rec['url'])
    create_external_file_with_size(syn, rec['name'], files_folder.id, rec['url'],
                                   size_bytes=size, md5=rec['md5'])
    if rec['size_bytes'] is None:
        time.sleep(0.2)                     # polite HEADs against GEO FTP
n_direct_files, has_landing_link = len(geo['files']), False
```

Keep a `{rec['name']: rec}` map. Step D needs it.

---

## 4 — File annotations: geo_synapse output is Tier 1 input, never annotations

`sample_metadata` keys are geo_synapse's own names, such as `sample_id`, `cell_line`, `run_type`, `read_count` and `ena_sample_accession`. Its values are raw repository strings, for example `cell_line = "patient derived"` or `genotype = "NF1 mutant"`. **Never copy them onto files as-is.** They are the per-file Tier 1 source for Step C in `prompts/synapse_workflow.md`. Map each one to the schema field that captures the concept (`fetch_schema_properties(schema_uri)`), and accept it only if it passes the enum check (`validate_against_enum()`, `prompts/annotation_gap_fill.md`). Anything that does not map stays a gap for the gap-fill tiers.

| Concept (find the schema field by description) | Source in the file record | Rule |
|---|---|---|
| Instrument / platform | `raw_run['instrument_model']` | Verbatim model name (Standard 2). Not `sample_metadata['platform']`, which geo_synapse blanks for models outside its own list. |
| Organism / species | `raw_run['scientific_name']`, else `sample_metadata['species']` | Standard 4 |
| Assay | `raw_run['library_strategy']` **and** `raw_run['library_source']` | `TRANSCRIPTOMIC SINGLE CELL` → single-cell, per CLAUDE.md "Assay specificity". For arrays, use the GEO platform instead. |
| Run type / library layout | `raw_run['library_layout']` (`PAIRED` / `SINGLE`) | Map to the schema's enum spelling |
| Read count | `sample_metadata['read_count']` | Per file |
| Specimen / sample identifier | `sample_id` (GSM) for GEO; `biosample_accession` or `sample_metadata['sample_title']` for SRP | **Never `run_accession`** (Standard 5) |
| Individual identifier | Patient or animal ID from `sample_title` or the paper's sample table, if the study has one | Not the GSM or SAMN when several specimens come from one individual |
| Sex, age, tissue, cell type, genotype, treatment, strain, passage | `sample_metadata[...]` (`sex`, `age`, `tissue`, `cell_type`, `genotype`, `treatment`, `strain`, `passage_number`, `developmental_stage`) | Enum-validate. Free text that matches no enum value is a gap for the gap-fill, not an annotation. Normal and control samples get no tumor type (Standard 12). |
| Diagnosis / tumor type | `sample_metadata['disease']`, `sample_metadata['tumor_type']` | Germline vs somatic rules (Standard 13) still decide |
| File-hosting repository | `file_host` | ENA for FASTQs even though the study came from GEO |
| File format / data subtype | Filename, compression stripped; `geo_format_hint` for supplementary files | e.g. `fastq.gz` → `fastq` |

**Per-sample variation (Standard 5):** `varying_sample_fields(geo['files'])` lists the fields whose values differ between files, for example `{'genotype': ['NF1 mutant', 'NF1 wild type'], 'tissue': [...]}`. Write those fields per file from each file's own `sample_metadata`. Never write them as one shared value. Fields that are uniform across all files may go into `shared_annotations`.

**Series-level files** (`sample_id` starts with `GSE`, e.g. `GSE…_RAW.tar` or a count matrix) cover every sample. Give them only the fields that are uniform across the study, never one sample's values.

---

## 5 — Dataset `ctx` (`synapse_workflow.md` Step 3)

Fill these `ctx` keys from `geo['dataset_candidates']` **only when NADIA has no value from a better source**. Every value still goes through `check_dataset_value()`, so anything the `PortalDatasetCandidate` schema rejects shows up in the report's `dropped_invalid` rather than being written.

| `ctx` key | From `dataset_candidates` | Notes |
|---|---|---|
| `species` | `species` | Verbatim ENA taxon names across this dataset's files |
| `assay` | `assay` | Already mapped to portal names; check single-cell vs bulk against `library_strategies` |
| `data_type` | `data_type` | This dataset's own data type in multi-assay studies |
| `specimen_count` | `specimen_count` | GEO sample count, a stated repository value |
| `access_type` | `access_type` | `open` when the series is public |
| `creator` | `creator_fallback` | **Only when the group has no PMID and no preprint.** PubMed authors always win. Flag the fallback in the curation comment. |
| `n_direct_files`, `has_landing_link` | from §3 | |

Not taken from geo_synapse, on purpose:
- **`title` / `description`**: the Dataset name and description from Step 2 win (#358).
- **`individual_count`**: `biosample_count` counts specimens, not people. Set `individual_count` only when the paper or repository states it.
- **`license`**: GEO and SRA have none; leave it to the `UNKNOWN` default.

Use `instrument_models`, `library_strategies` and the uniform sample fields to build the descriptive Dataset name in Step 2.

---

## 6 — Source Metadata

Besides the files listed under "Source Metadata Folder Population", store `{accession}_sample_metadata.tsv`: one row per file with `name`, `sample_id`, `run_accession`, `biosample_accession` and every `sample_metadata` and `raw_run` key. This keeps all characteristics, including ones no schema field maps to yet, for later re-extraction.

---

## 7 — Curation comment

For each GEO/SRA dataset, state:
- whether geo_synapse was used, and the `path` (`gsm` / `srp` / `geo_supplementary_only`), or why NADIA fell back to `repo_apis.md`
- every `notes` entry, and how many samples are in `download_errors`. Samples without files reduce the file count and are an item for human review.
- for each file field: whether its value came from `raw_run` (structured), `sample_metadata` (structured), or a later gap-fill tier

---

## Never call these geo_synapse functions

The package is also a standalone Synapse writer for the MC2 Center. These parts conflict with NADIA's rules:

| Function | Why not |
|---|---|
| `pipeline.run_one` (non-dry-run), `workflow.py`, `bulk_workflow.py` | Writes entities and annotations outside NADIA's creation order and audit |
| `synapse_ops.create_link_entities_parallel`, `_build_file_annotations` | MC2 annotation keys, not the bound schema. Also no `contentSize` via external file handle. |
| `synapse_ops.apply_dataset_annotations` | Writes a fixed PortalDataset key list; NADIA's Dataset annotations are schema-driven and merge-only |
| `synapse_ops.replace_dataset_items_and_delete_old` | Deletes entities |
| `synapse_ops.make_entities_public` | Changes ACLs. A candidate project stays private until a data manager approves it (Rule 3). |
| `annotations.fill_metadata_with_ai` | A nested Anthropic API call from Python, which CLAUDE.md forbids. Reasoning happens in the agent. |
| `mc2_table.*` | Reads and writes the MC2 curator table, not this portal |
