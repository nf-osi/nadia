"""Offline tests for lib/geo_enrichment.py. geo_synapse is stubbed, so it need not be installed."""

from __future__ import annotations

import sys
import types

import pandas as pd
import pytest

sys.path.insert(0, "lib")
import geo_enrichment as ge  # noqa: E402


def fastq_row(gsm, srr, mate, **extra):
    return {
        "sample_id": gsm, "name": f"{srr}_{mate}.fastq.gz", "source_type": "gsm",
        "source_value": gsm, "run_accession": srr,
        "link": f"https://ftp.sra.ebi.ac.uk/vol1/fastq/{srr}/{srr}_{mate}.fastq.gz",
        "md5": f"md5-{srr}-{mate}", "file_size": "1000", "species": "Homo sapiens",
        "platform": "", "assay": "RNA-seq", "biosample_accession": f"SAMN{srr[3:]}",
        "genotype": extra.pop("genotype", ""), "tissue": "", **extra,
    }


SUPPL = {"sample_id": "GSE1", "name": "GSE1_counts.tsv.gz", "source_type": "geo_ftp",
         "source_value": "x", "link": "https://ftp.ncbi.nlm.nih.gov/geo/series/GSE1nnn/GSE1/suppl/GSE1_counts.tsv.gz",
         "md5": "", "file_size": "", "fileFormat": "tsv", "dataSubtype": "processed"}


@pytest.fixture
def stub(monkeypatch):
    """Install a fake geo_synapse package; return a namespace the test can tune."""
    s = types.SimpleNamespace(
        gsm_rows=[fastq_row("GSM1", "SRR1", 1, genotype="NF1+/-"),
                  fastq_row("GSM1", "SRR1", 2, genotype="NF1+/-"),
                  fastq_row("GSM2", "SRR2", 1, genotype="WT")],
        srp_rows=[],
        suppl_only=[], series_suppl=[SUPPL],
        series_meta={"title": "GEO title", "nsamples": 2, "is_public": True,
                     "srp": "SRP9", "contributors": ["Reversed Name"], "pubmed_ids": ["123"]},
        source_rows=[{"sample_id": "GSM1", "source_type": "gsm", "source_value": "GSM1"},
                     {"sample_id": "GSM2", "source_type": "gsm", "source_value": "GSM2"}],
        calls=[],
    )

    def mod(name, **fns):
        m = types.ModuleType(f"geo_synapse.{name}")
        m.__dict__.update(fns)
        monkeypatch.setitem(sys.modules, f"geo_synapse.{name}", m)

    monkeypatch.setitem(sys.modules, "geo_synapse", types.ModuleType("geo_synapse"))
    mod("geo",
        extract_geo_metadata=lambda acc: [pd.DataFrame({"sample_geo_accession": ["GSM1", "GSM2"]})],
        combine_metadata_frames=lambda frames: pd.concat(frames),
        fetch_geo_series_metadata=lambda acc, timeout=30: dict(s.series_meta))

    def build_rows(source_rows, workers, timeout):
        s.calls.append(("build_rows", [r["source_value"] for r in source_rows]))
        if source_rows and source_rows[0]["source_type"] == "run":
            return list(s.srp_rows), []
        return list(s.gsm_rows), []

    mod("ena", build_rows=build_rows, read_source_rows=lambda path: list(s.source_rows))
    mod("sra",
        get_srp_source_rows=lambda acc, timeout=30: [{"sample_id": "SAMN9", "source_type": "run", "source_value": "SRR9"}],
        fetch_srp_study_metadata=lambda acc, timeout=30: {"title": "SRP title", "bioproject": "PRJNA9",
                                                          "nsamples": 99, "contributors": ["Center"]})
    mod("geo_ftp",
        fetch_geo_supplementary_rows=lambda acc, timeout=60: list(s.suppl_only),
        _parse_series_suppl=lambda acc, timeout: list(s.series_suppl))
    mod("biosample",
        fetch_biosample_attributes=lambda ids, timeout=30: {"SAMN1": {"sex": "female"}},
        enrich_download_rows=lambda rows, attrs: [
            {**r, **attrs.get(r.get("biosample_accession", ""), {})} for r in rows])
    mod("annotations",
        auto_extract_portal_annotations=lambda acc, df, meta, rows: {
            "species": ["Homo sapiens"], "measurementTechnique": ["RNA-seq"],
            "dataType": ["gene expression"], "title": meta.get("title"), "creator": ["x"]},
        auto_extract_srp_annotations=lambda acc, meta, rows: {"measurementTechnique": ["WGS"]})

    monkeypatch.setattr(ge, "fetch_ena_raw_run_fields", lambda runs, timeout=30: {
        "SRR1": {"instrument_model": "Illumina NovaSeq X Plus", "scientific_name": "Homo sapiens"},
        "SRR2": {"instrument_model": "Illumina NovaSeq X Plus", "scientific_name": "Homo sapiens"}})
    monkeypatch.setattr(ge, "fetch_geo_contributors", lambda gse, timeout=30: ["Iman Osman"])
    return s


def test_returns_none_without_geo_synapse(monkeypatch):
    monkeypatch.setattr(ge, "geo_synapse_available", lambda: False)
    assert ge.collect_geo_dataset("GSE1") is None


def test_rejects_non_geo_accessions(stub):
    assert "not a GSE" in ge.collect_geo_dataset("PXD000001")["error"]


def test_gsm_path_builds_file_records(stub):
    r = ge.collect_geo_dataset("gse1")
    assert r["error"] is None and r["path"] == "gsm"
    names = [f["name"] for f in r["files"]]
    assert names == ["SRR1_1.fastq.gz", "SRR1_2.fastq.gz", "SRR2_1.fastq.gz", "GSE1_counts.tsv.gz"]
    fq = r["files"][0]
    assert fq["size_bytes"] == 1000 and fq["md5"] == "md5-SRR1-1"
    assert fq["kind"] == "sra_fastq" and fq["file_host"] == "ENA"
    assert fq["sample_metadata"]["sex"] == "female"                   # BioSample enrichment
    assert "link" not in fq["sample_metadata"] and "md5" not in fq["sample_metadata"]
    assert fq["raw_run"]["instrument_model"] == "Illumina NovaSeq X Plus"   # verbatim, not blanked
    suppl = r["files"][-1]
    assert suppl["kind"] == "geo_supplementary" and suppl["file_host"] == "GEO"
    assert suppl["size_bytes"] is None                                 # caller HEADs it


def test_series_supplementary_can_be_left_out(stub):
    r = ge.collect_geo_dataset("GSE1", include_series_supplementary=False)
    assert all(f["kind"] == "sra_fastq" for f in r["files"])


def test_contributors_are_re_read_in_first_last_order(stub):
    r = ge.collect_geo_dataset("GSE1")
    assert r["series"]["contributors"] == ["Iman Osman"]
    assert r["dataset_candidates"]["creator_fallback"] == ["Iman Osman"]


def test_reversed_contributors_are_dropped_when_soft_fetch_fails(stub, monkeypatch):
    monkeypatch.setattr(ge, "fetch_geo_contributors", lambda gse, timeout=30: None)
    r = ge.collect_geo_dataset("GSE1")
    assert "contributors" not in r["series"]
    assert "creator_fallback" not in r["dataset_candidates"]


def test_dataset_candidates_skip_title_creator_and_individual_count(stub):
    c = ge.collect_geo_dataset("GSE1")["dataset_candidates"]
    assert c["species"] == ["Homo sapiens"]
    assert c["assay"] == ["RNA-seq"] and c["data_type"] == ["gene expression"]
    assert c["specimen_count"] == 2 and c["access_type"] == "open"
    assert c["biosample_count"] == 2
    assert c["instrument_models"] == ["Illumina NovaSeq X Plus"]
    for key in ("title", "description", "creator", "individual_count"):
        assert key not in c


def test_partial_gsm_result_retries_through_srp(stub):
    stub.gsm_rows = stub.gsm_rows[:1]                     # 1 run for 2 samples
    stub.srp_rows = [fastq_row("SAMN9", "SRR9", 1), fastq_row("SAMN9", "SRR9", 2)]
    r = ge.collect_geo_dataset("GSE1")
    assert r["path"] == "srp"
    assert {f["run_accession"] for f in r["files"] if f["kind"] == "sra_fastq"} == {"SRR9"}
    assert any("SRP9" in n for n in r["notes"])
    # GEO values win over the SRP study; the SRP only fills gaps
    assert r["series"]["title"] == "GEO title" and r["series"]["nsamples"] == 2
    assert r["series"]["bioproject"] == "PRJNA9"


def test_no_sra_data_falls_back_to_geo_supplementary(stub):
    stub.gsm_rows, stub.series_meta = [], {**stub.series_meta, "srp": ""}
    stub.suppl_only = [{**SUPPL, "sample_id": "GSM1", "name": "GSM1.CEL.gz",
                        "link": "https://ftp.ncbi.nlm.nih.gov/geo/samples/GSM1nnn/GSM1/suppl/GSM1.CEL.gz",
                        "genotype": "Nf1 fl/fl"}]
    r = ge.collect_geo_dataset("GSE1")
    assert r["path"] == "geo_supplementary_only"
    assert [f["name"] for f in r["files"]] == ["GSM1.CEL.gz"]
    assert r["files"][0]["sample_metadata"]["genotype"] == "Nf1 fl/fl"


def test_duplicate_urls_and_names_are_dropped(stub):
    dup_name = {**stub.gsm_rows[0], "link": "https://elsewhere/SRR1_1.fastq.gz"}
    stub.gsm_rows = stub.gsm_rows + [stub.gsm_rows[0], dup_name]
    r = ge.collect_geo_dataset("GSE1")
    assert [f["name"] for f in r["files"]].count("SRR1_1.fastq.gz") == 1
    assert any("duplicate file name" in n for n in r["notes"])


def test_errors_are_returned_not_raised(stub, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("ENA down")
    monkeypatch.setattr(sys.modules["geo_synapse.ena"], "build_rows", boom)
    r = ge.collect_geo_dataset("GSE1")
    assert r["error"] == "RuntimeError: ENA down" and r["files"] == []


def test_srp_accession_uses_srp_annotations(stub):
    stub.srp_rows = [fastq_row("SAMN9", "SRR9", 1)]
    r = ge.collect_geo_dataset("SRP123")
    assert r["path"] == "srp"
    assert r["dataset_candidates"]["assay"] == ["WGS"]
    assert r["dataset_candidates"]["creator_fallback"] == ["Center"]   # ENA center_name


def test_varying_sample_fields_flags_per_sample_values(stub):
    files = ge.collect_geo_dataset("GSE1")["files"]
    varying = ge.varying_sample_fields(files)
    assert varying["genotype"] == ["NF1+/-", "WT"]
    assert "run_accession" not in varying and "species" not in varying


def test_parse_geo_contributor():
    assert ge.parse_geo_contributor("Iman,,Osman") == "Iman Osman"
    assert ge.parse_geo_contributor("Nancy,J,Ratner") == "Nancy J Ratner"


class FakeResp:
    def __init__(self, code, payload=None, text=""):
        self.status_code, self._payload, self.text = code, payload, text

    def json(self):
        return self._payload


def test_fetch_ena_raw_run_fields_chunks_and_drops_empty_values(monkeypatch):
    monkeypatch.setattr(ge.time, "sleep", lambda s: None)
    sent = []

    class Http:
        @staticmethod
        def post(url, data, timeout):
            sent.append(data["includeAccessions"])
            return FakeResp(200, [{"run_accession": a, "instrument_model": "X", "sex": ""}
                                  for a in data["includeAccessions"].split(",")])

    out = ge.fetch_ena_raw_run_fields(["SRR3", "SRR1", "SRR2", None, "SRR1"], chunk_size=2, http=Http)
    assert sent == ["SRR1,SRR2", "SRR3"]
    assert out["SRR3"] == {"run_accession": "SRR3", "instrument_model": "X"}


def test_fetch_ena_raw_run_fields_retries_then_gives_up(monkeypatch):
    monkeypatch.setattr(ge.time, "sleep", lambda s: None)
    attempts = []

    class Http:
        @staticmethod
        def post(url, data, timeout):
            attempts.append(1)
            return FakeResp(500)

    assert ge.fetch_ena_raw_run_fields(["SRR1"], http=Http) == {}
    assert len(attempts) == 3


def test_fetch_geo_contributors_parses_soft():
    class Http:
        @staticmethod
        def get(url, params, timeout):
            return FakeResp(200, text="!Series_title = T\n!Series_contributor = Iman,,Osman\n"
                                      "!Series_contributor = Raymond,,Lo\n")

    assert ge.fetch_geo_contributors("GSE1", http=Http) == ["Iman Osman", "Raymond Lo"]


def test_geo_synapse_contract():
    """When the real package is installed, every function this module calls exists."""
    pytest.importorskip("geo_synapse")
    import importlib
    for mod, names in {
        "geo": ["extract_geo_metadata", "combine_metadata_frames", "fetch_geo_series_metadata"],
        "ena": ["build_rows", "read_source_rows"],
        "sra": ["get_srp_source_rows", "fetch_srp_study_metadata"],
        "geo_ftp": ["fetch_geo_supplementary_rows", "_parse_series_suppl"],
        "biosample": ["fetch_biosample_attributes", "enrich_download_rows"],
        "annotations": ["auto_extract_portal_annotations", "auto_extract_srp_annotations"],
    }.items():
        m = importlib.import_module(f"geo_synapse.{mod}")
        for n in names:
            assert callable(getattr(m, n)), f"geo_synapse.{mod}.{n}"
