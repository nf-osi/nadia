"""
GEO / SRA dataset enrichment for NADIA, backed by geo_synapse
(https://github.com/sagebio-ada/geo_dataset_creation).

geo_synapse already does the hard part of GEO ingestion well: GSM → SRR/SRX → ENA
FASTQ resolution with md5 and byte sizes, a retry through the series' SRP when
GSM SOFT records are missing runs, GEO FTP supplementary files as a last resort,
and per-sample enrichment from GSM characteristics and BioSample attributes.

This module runs that discovery half of geo_synapse's pipeline (`run_one`) and
hands the results back in NADIA's shapes. It is READ-ONLY: it never calls a
Synapse write, never sets ACLs, never calls an LLM. Entity creation, schema-driven
annotation and Dataset annotation stay in NADIA (prompts/synapse_workflow.md).

geo_synapse is installed from lib/requirements.txt. If it cannot be imported
(e.g. a local setup without it), `collect_geo_dataset()` returns None and the
caller uses the existing `get_file_list_geo()` path from prompts/repo_apis.md.

Usage:
    import sys, os
    sys.path.insert(0, os.environ.get('AGENT_REPO_ROOT', '.') + '/lib')
    from geo_enrichment import collect_geo_dataset

    geo = collect_geo_dataset('GSE277269')
    if geo is None or geo['error'] or not geo['files']:
        ...  # fall back to get_file_list_geo()
"""

from __future__ import annotations

import importlib
import os
import re
import tempfile
import time
from typing import Any

GSE_RE = re.compile(r'^GSE\d+$', re.IGNORECASE)
SRA_STUDY_RE = re.compile(r'^(?:SRP|ERP|DRP)\d+$', re.IGNORECASE)

ENA_SEARCH_URL = 'https://www.ebi.ac.uk/ena/portal/api/search'

# Raw ENA run fields kept verbatim. geo_synapse maps instrument_model and
# scientific_name through its own short vocabularies and blanks anything else,
# so NADIA reads the verbatim values from here (Standards 2 and 4) and
# validates them against the bound schema itself.
RAW_RUN_FIELDS = (
    'run_accession', 'instrument_model', 'instrument_platform', 'scientific_name',
    'tax_id', 'library_strategy', 'library_layout', 'library_source',
    'library_selection', 'nominal_length', 'sample_alias', 'center_name',
)

# Row keys that describe the download itself, not the sample
_NON_SAMPLE_KEYS = {
    'name', 'link', 'source_type', 'source_value', 'synid', 'md5', 'file_size',
    'fileFormat', 'dataSubtype',
}


def _gs(name: str):
    """Import a geo_synapse submodule (looked up at call time so tests can stub it)."""
    return importlib.import_module(f'geo_synapse.{name}')


def geo_synapse_available() -> bool:
    try:
        importlib.import_module('geo_synapse')
    except Exception:
        return False
    return True


def sanitize_entity_name(filename: str) -> str:
    """Same rule as prompts/repo_apis.md: Synapse names cannot hold '/' or ','."""
    return filename.replace('/', '-').replace(',', '').strip()


def _to_int(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def fetch_ena_raw_run_fields(run_accessions, timeout: int = 30,
                             chunk_size: int = 200, http=None) -> dict[str, dict]:
    """
    Verbatim ENA read_run fields for many runs in a few calls.
    Returns {run_accession: {field: value}}. Retries 3 times with backoff per
    chunk (CLAUDE.md Rule 5); a chunk that still fails is skipped, not fatal.
    """
    if http is None:
        import httpx as http
    runs = sorted({r for r in run_accessions if r})
    out: dict[str, dict] = {}
    for i in range(0, len(runs), chunk_size):
        chunk = runs[i:i + chunk_size]
        for attempt in range(3):
            try:
                resp = http.post(ENA_SEARCH_URL, data={
                    'result': 'read_run',
                    'includeAccessions': ','.join(chunk),
                    'fields': ','.join(RAW_RUN_FIELDS),
                    'format': 'json',
                    'limit': 0,
                }, timeout=timeout)
                if resp.status_code == 200:
                    for rec in resp.json() or []:
                        acc = rec.get('run_accession')
                        if acc:
                            out[acc] = {k: v for k, v in rec.items() if v not in (None, '')}
                    break
                if resp.status_code == 204:      # none of the runs are in ENA yet
                    break
            except Exception:
                pass
            time.sleep(2 ** attempt)
    return out


def _file_record(row: dict, raw_run: dict) -> dict:
    is_suppl = row.get('source_type') == 'geo_ftp'
    return {
        'name': sanitize_entity_name(row.get('name') or row['link'].rsplit('/', 1)[-1]),
        'url': row['link'],
        'size_bytes': _to_int(row.get('file_size')),   # None for GEO FTP → HEAD it (synapse_workflow.md Step 1)
        'md5': row.get('md5') or None,
        'kind': 'geo_supplementary' if is_suppl else 'sra_fastq',
        # Actual file host, for any "hosting repository" file field (CLAUDE.md):
        # FASTQs come from ENA even when the study was found through GEO.
        'file_host': 'GEO' if is_suppl else 'ENA',
        'sample_id': row.get('sample_id') or None,      # GSM (per-sample) or GSE (series-level file)
        'run_accession': row.get('run_accession') or None,
        'biosample_accession': row.get('biosample_accession') or None,
        # Tier 1 per-sample values, as geo_synapse parsed them. Raw strings — not
        # schema-validated. Feed them to the gap-fill, never straight to a file.
        'sample_metadata': {k: v for k, v in row.items()
                            if k not in _NON_SAMPLE_KEYS and v not in (None, '')},
        'raw_run': raw_run,
        'geo_format_hint': (row.get('fileFormat') or None, row.get('dataSubtype') or None),
    }


def parse_geo_contributor(raw: str) -> str:
    """GEO `!Series_contributor` is `First,Middle,Last` → `First Middle Last` (Standard 3)."""
    parts = [p.strip() for p in raw.split(',')]
    return ' '.join(p for p in parts if p)


def fetch_geo_contributors(gse: str, timeout: int = 30, http=None) -> list[str] | None:
    """
    Contributors in `Firstname Lastname` order, or None if the SOFT fetch fails.
    geo_synapse's own parser reads the field as `Last,,First` and reverses every
    name, so NADIA re-reads it here.
    """
    if http is None:
        import httpx as http
    try:
        resp = http.get('https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi',
                        params={'acc': gse, 'targ': 'self', 'form': 'text', 'view': 'brief'},
                        timeout=timeout)
        if resp.status_code != 200:
            return None
    except Exception:
        return None
    names = [parse_geo_contributor(line.split(' = ', 1)[1])
             for line in resp.text.splitlines() if line.startswith('!Series_contributor = ')]
    return [n for n in names if n]


def _source_rows_from_frame(metadata_df) -> list[dict]:
    """geo_synapse reads source accessions from a CSV; round-trip the frame through one."""
    if metadata_df is None or metadata_df.empty:
        return []
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'metadata_combined.csv')
        metadata_df.to_csv(path, index=False)
        return _gs('ena').read_source_rows(path)


def collect_geo_dataset(accession: str, *, workers: int = 8, timeout: int = 30,
                        include_series_supplementary: bool = True) -> dict[str, Any] | None:
    """
    Resolve every downloadable file and per-sample metadata for a GEO series
    (GSE…) or SRA study (SRP/ERP/DRP…). Read-only.

    Returns None when geo_synapse is not installed. Otherwise a dict:
      accession, error (str|None), path ('gsm' | 'srp' | 'geo_supplementary_only'),
      files        [ _file_record() … ] — one per File entity to create
      series       {title, summary, pubmed_ids, contributors, srp, nsamples, is_public, keywords}
      dataset_candidates  ctx candidates for annotate_dataset_entity() (see below)
      download_errors     [(sample_id, error)] from ENA lookups
      notes        human-readable remarks for the curation comment
    """
    if not geo_synapse_available():
        return None

    accession = accession.strip().upper()
    result: dict[str, Any] = {
        'accession': accession, 'error': None, 'path': None, 'files': [],
        'series': {}, 'dataset_candidates': {}, 'download_errors': [], 'notes': [],
    }
    is_srp = bool(SRA_STUDY_RE.match(accession))
    if not (is_srp or GSE_RE.match(accession)):
        result['error'] = f'not a GSE or SRA study accession: {accession}'
        return result

    try:
        ena, sra, geo = _gs('ena'), _gs('sra'), _gs('geo')
        metadata_df = None

        # --- Source rows and series metadata (mirrors geo_synapse.pipeline.run_one) ---
        if is_srp:
            source_rows = sra.get_srp_source_rows(accession, timeout=timeout)
            series_meta = sra.fetch_srp_study_metadata(accession, timeout=timeout)
        else:
            metadata_df = geo.combine_metadata_frames(geo.extract_geo_metadata(accession))
            series_meta = dict(geo.fetch_geo_series_metadata(accession, timeout=timeout))
            contributors = fetch_geo_contributors(accession, timeout=timeout)
            if contributors is not None:
                series_meta['contributors'] = contributors
            else:
                series_meta.pop('contributors', None)   # never pass on reversed names
            source_rows = _source_rows_from_frame(metadata_df)

        rows, errors = (ena.build_rows(source_rows, workers=workers, timeout=timeout)
                        if source_rows else ([], []))
        result['path'] = 'srp' if is_srp else 'gsm'

        # --- SRP retry when GSM lookups returned nothing or fewer runs than samples ---
        srp = series_meta.get('srp', '')
        if not is_srp and srp:
            unique_runs = len({r.get('run_accession', '') for r in rows} - {''})
            partial = bool(rows) and unique_runs < len(source_rows)
            if not rows or partial:
                srp_rows, srp_errors = ena.build_rows(
                    sra.get_srp_source_rows(srp, timeout=timeout) or [],
                    workers=workers, timeout=timeout)
                if len(srp_rows) > len(rows):
                    result['notes'].append(
                        f'GSM lookups found {unique_runs} run(s) for {len(source_rows)} sample(s); '
                        f'used {len(srp_rows)} file(s) from {srp} instead.')
                    rows, errors = srp_rows, srp_errors
                    result['path'] = 'srp'
                    # GEO series values win (title, GSM sample count, public status);
                    # the SRP study only fills gaps such as bioproject.
                    srp_meta = sra.fetch_srp_study_metadata(srp, timeout=timeout)
                    for k, v in srp_meta.items():
                        if series_meta.get(k) in (None, '', [], 0):
                            series_meta[k] = v

        # --- GEO supplementary files ---
        ftp = _gs('geo_ftp')
        if not is_srp and not rows:
            rows = ftp.fetch_geo_supplementary_rows(accession, timeout=max(timeout, 60))
            errors = []
            result['path'] = 'geo_supplementary_only'
        elif not is_srp and include_series_supplementary:
            # NADIA puts series-level processed files (count matrices, RAW.tar)
            # in the same Dataset as the FASTQs (prompts/repo_apis.md → GEO).
            rows = rows + ftp._parse_series_suppl(accession, max(timeout, 60))

        rows = [r for r in rows if str(r.get('link', '')).strip()]

        # --- BioSample enrichment (same lookup keys as run_one) ---
        bio = _gs('biosample')
        bs_ids = sorted({
            r.get('biosample_accession') or r.get('sample_id', '') for r in rows
            if (r.get('biosample_accession') or r.get('sample_id', '')).startswith(
                ('SAMN', 'SAME', 'SAMD', 'SRS', 'ERS', 'DRS'))
        })
        if bs_ids:
            rows = bio.enrich_download_rows(rows, bio.fetch_biosample_attributes(bs_ids, timeout=timeout))

        # --- Verbatim ENA run fields ---
        raw_runs = fetch_ena_raw_run_fields(
            [r.get('run_accession') for r in rows], timeout=timeout)

        # --- File records: one per unique URL, one per unique entity name ---
        seen_urls, seen_names = set(), set()
        for row in rows:
            rec = _file_record(row, raw_runs.get(row.get('run_accession') or '', {}))
            if rec['url'] in seen_urls:
                continue
            seen_urls.add(rec['url'])
            if rec['name'] in seen_names:
                result['notes'].append(f"Skipped duplicate file name {rec['name']} ({rec['url']}).")
                continue
            seen_names.add(rec['name'])
            result['files'].append(rec)

        result['download_errors'] = [tuple(e) for e in errors]
        if errors:
            result['notes'].append(f'{len(errors)} sample(s) had no resolvable ENA files.')

        # --- Series summary ---
        result['series'] = {k: series_meta.get(k) for k in (
            'title', 'summary', 'pubmed_ids', 'contributors', 'srp', 'bioproject',
            'nsamples', 'is_public', 'keywords', 'first_public') if series_meta.get(k)}

        result['dataset_candidates'] = _dataset_candidates(
            accession, is_srp, metadata_df, series_meta, rows, result['files'])
    except Exception as e:                       # Rule 5: log and let the caller fall back
        result['error'] = f'{type(e).__name__}: {e}'
    return result


def _dataset_candidates(accession, is_srp, metadata_df, series_meta, rows, files) -> dict:
    """
    Candidate values for the annotate_dataset_entity() ctx. Every value is still
    checked against the PortalDatasetCandidate schema by check_dataset_value();
    values the schema rejects land in the report's dropped_invalid.

    Deliberately NOT returned as ctx values:
      title / description — NADIA's Dataset name and description (Step 2) win (#358)
      creator             — PubMed authors win; GEO contributors are only the
                            no-PMID fallback, returned as `creator_fallback`
      individual_count    — one BioSample per specimen, not per individual; only
                            the count is reported, as `biosample_count`
    """
    ann_mod = _gs('annotations')
    if is_srp:
        ann = ann_mod.auto_extract_srp_annotations(accession, series_meta, rows)
    else:
        import pandas as pd
        ann = ann_mod.auto_extract_portal_annotations(
            accession, metadata_df if metadata_df is not None else pd.DataFrame(), series_meta, rows)

    species = sorted({f['raw_run']['scientific_name'] for f in files
                      if f['raw_run'].get('scientific_name')}) or ann.get('species')
    out: dict[str, Any] = {
        'species': species or None,
        'assay': ann.get('measurementTechnique') or None,
        'data_type': ann.get('dataType') or None,
        'specimen_count': _to_int(series_meta.get('nsamples')),
        'access_type': 'open' if series_meta.get('is_public', True) else None,
        # Informational — not ctx keys
        'creator_fallback': series_meta.get('contributors') or None,
        'biosample_count': len({f['biosample_accession'] for f in files if f['biosample_accession']}) or None,
        'instrument_models': sorted({f['raw_run']['instrument_model'] for f in files
                                     if f['raw_run'].get('instrument_model')}) or None,
        'library_strategies': sorted({f['raw_run']['library_strategy'] for f in files
                                      if f['raw_run'].get('library_strategy')}) or None,
        'keywords': ann.get('keywords') or None,
        'year_processed': ann.get('yearProcessed'),
    }
    return {k: v for k, v in out.items() if v not in (None, [], '')}


def varying_sample_fields(files: list[dict]) -> dict[str, list[str]]:
    """
    {field: distinct values} for sample_metadata fields that differ between files.
    These must be written per file, never as one shared value (Standard 5).
    """
    values: dict[str, set] = {}
    for f in files:
        for k, v in f['sample_metadata'].items():
            values.setdefault(k, set()).add(str(v))
    skip = {'sample_id', 'run_accession', 'experiment_accession', 'ena_sample_accession',
            'biosample_accession', 'read_count', 'base_count', 'sample_title'}
    return {k: sorted(v) for k, v in values.items() if len(v) > 1 and k not in skip}
