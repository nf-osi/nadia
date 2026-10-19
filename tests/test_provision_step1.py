"""Offline tests for Step 1 of scripts/provision_approved_study.py (#358)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from scripts import provision_approved_study as prov

APPROVED_URI = "org.synapse.nf-portaldataset"


def s(*values):
    return {"type": "STRING", "value": list(values)}


# ── plan_dataset_update ────────────────────────────────────────────────────────

def test_only_resource_status_and_study_id_change_on_a_complete_dataset():
    ann = {
        "resourceStatus": s("pending-review"),
        "title": s("RNA-seq of NF1 MPNST (GEO GSE1)"),
        "creator": s("Jane Smith", "Alan Doe"),
        "hosting": s("external-download"),
    }
    new, changes, missing = prov.plan_dataset_update(ann, "syn1", "entity name", ["Other Person"])
    assert set(changes) == {"resourceStatus", "studyId"}
    assert new["title"] == ann["title"]
    assert new["creator"] == ann["creator"]
    assert new["hosting"] == ann["hosting"]
    assert missing == []


def test_title_and_creator_backfilled_only_when_absent():
    new, changes, missing = prov.plan_dataset_update({}, "syn1", "GEO_GSE1 dataset", ["Jane Smith"])
    assert new["title"] == s("GEO_GSE1 dataset")
    assert new["creator"] == s("Jane Smith")
    assert set(changes) == {"resourceStatus", "studyId", "title", "creator"}
    assert missing == []


def test_empty_creator_is_never_written():
    for existing in ({}, {"creator": s()}, {"creator": s("")}):
        new, changes, missing = prov.plan_dataset_update(existing, "syn1", "n", [])
        assert "creator" not in changes
        assert new.get("creator", s()) == existing.get("creator", s())
        assert missing == ["creator"]


def test_rerun_on_approved_dataset_is_a_no_op():
    ann = {"resourceStatus": s("approved"), "studyId": s("syn1"),
           "title": s("t"), "creator": s("c")}
    _, changes, _ = prov.plan_dataset_update(ann, "syn1", "n", ["x"])
    assert changes == {}


# ── step1_update_resource_status ───────────────────────────────────────────────

REGISTERED = "https://repo-prod.prod.sagebase.org/repo/v1/schema/type/registered/"


class NotFound(Exception):
    """Stands in for SynapseHTTPError 404."""
    response = MagicMock(status_code=404)


def _fake_syn(dataset_ann, project_ann=None, valid=True,
              bound="org.synapse.nf-portaldatasetcandidate-1.0.0"):
    """
    Mock Synapse client recording the order of writes and binds. Each PUT
    changes the entity's etag; validate() returns a result for the current
    binding and etag, as Synapse does once it has revalidated.
    """
    calls = []
    store = {"syn1": {"etag": "p0", "annotations": project_ann or {}},
             "syn2": {"etag": "e0", "annotations": dataset_ann}}
    binding = {"syn2": bound}

    def get(path):
        parts = path.split("/")
        eid = parts[2]
        if path.endswith("/schema/binding"):
            if not binding.get(eid):
                raise NotFound()
            return {"jsonSchemaVersionInfo": {"$id": binding[eid]}}
        if path.endswith("/annotations2"):
            return json.loads(json.dumps(store[eid]))
        return {"id": eid, "etag": store[eid]["etag"]}

    syn = MagicMock()
    syn.restGET.side_effect = get

    def put(path, body):
        eid = path.split("/")[2]
        calls.append(("put", eid))
        store[eid] = json.loads(body)
        store[eid]["etag"] = store[eid]["etag"] + "+"
    syn.restPUT.side_effect = put
    syn.restPOST.return_value = {"page": [{"id": "syn2", "name": "GEO_GSE1 dataset"}]}

    js = MagicMock()

    def bind(uri, eid):
        calls.append(("bind", eid, uri))
        binding[eid] = f"{uri}-2.0.0"
    js.bind_json_schema.side_effect = bind
    js.validate.side_effect = lambda eid: {
        "objectEtag": store[eid]["etag"], "schema$id": REGISTERED + binding[eid], "isValid": valid,
        "allValidationMessages": [] if valid else ["#: required key [x] not found"]}
    syn.service.return_value = js
    return syn, calls, store


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)


def test_annotations_are_written_before_rebinding():
    syn, calls, store = _fake_syn({"resourceStatus": s("pending-review"), "title": s("t"),
                                   "creator": s("c")})
    stats = prov.step1_update_resource_status(syn, "syn1", {"study_leads": ["c"]}, APPROVED_URI)
    ds_calls = [c for c in calls if c[1] == "syn2"]
    assert ds_calls == [("put", "syn2"), ("bind", "syn2", APPROVED_URI)]
    assert store["syn2"]["annotations"]["studyId"] == s("syn1")
    assert stats["errors"] == 0
    assert stats["dataset_reports"][0]["validation"] == "valid"


def test_creator_falls_back_to_project_study_leads():
    syn, _, store = _fake_syn({}, project_ann={"studyLeads": s("Jane Smith", "Alan Doe")})
    prov.step1_update_resource_status(syn, "syn1", {"study_leads": []}, APPROVED_URI)
    assert store["syn2"]["annotations"]["creator"] == s("Jane Smith", "Alan Doe")


def test_creator_fallback_survives_a_failed_project_update(monkeypatch):
    syn, _, store = _fake_syn({}, project_ann={"studyLeads": s("Jane Smith")})
    monkeypatch.setattr(prov, "update_resource_status",
                        MagicMock(side_effect=RuntimeError("403 forbidden")))
    stats = prov.step1_update_resource_status(syn, "syn1", {"study_leads": []}, APPROVED_URI)
    assert stats["errors"] == 1
    assert store["syn2"]["annotations"]["creator"] == s("Jane Smith")


def test_invalid_validation_is_reported_without_pipes():
    syn, _, store = _fake_syn({}, project_ann={}, valid=False)
    js = syn.service.return_value
    js.validate.side_effect = lambda eid: {
        "objectEtag": store[eid]["etag"], "schema$id": REGISTERED + APPROVED_URI,
        "isValid": False, "allValidationMessages": ["a | b"]}
    stats = prov.step1_update_resource_status(syn, "syn1", {}, APPROVED_URI)
    report = stats["dataset_reports"][0]
    assert report["validation"].startswith("invalid:") and "|" not in report["validation"]
    assert report["missing"] == ["creator"]


# ── validation results must be current ─────────────────────────────────────────

def test_stale_results_are_skipped_until_a_current_one_appears():
    syn, _, store = _fake_syn({"title": s("t"), "creator": s("c")})
    js = syn.service.return_value
    current = js.validate.side_effect
    stale = [
        # result for the candidate binding — Synapse has not revalidated yet
        {"objectEtag": "e0+", "isValid": False, "allValidationMessages": ["old"],
         "schema$id": REGISTERED + "org.synapse.nf-portaldatasetcandidate-1.0.0"},
        # result for the right schema but the pre-PUT etag
        {"objectEtag": "e0", "isValid": False, "allValidationMessages": ["old"],
         "schema$id": REGISTERED + APPROVED_URI + "-2.0.0"},
    ]
    js.validate.side_effect = lambda eid: stale.pop(0) if stale else current(eid)
    stats = prov.step1_update_resource_status(syn, "syn1", {}, APPROVED_URI)
    assert stats["dataset_reports"][0]["validation"] == "valid"
    assert js.validate.call_count == 3


def test_only_stale_results_report_pending():
    syn, _, _ = _fake_syn({"title": s("t"), "creator": s("c")})
    syn.service.return_value.validate.side_effect = lambda eid: {
        "objectEtag": "e0", "isValid": True,
        "schema$id": REGISTERED + "org.synapse.nf-portaldatasetcandidate-1.0.0"}
    stats = prov.step1_update_resource_status(syn, "syn1", {}, APPROVED_URI)
    assert stats["dataset_reports"][0]["validation"].startswith("pending")


@pytest.mark.parametrize("schema_seg,ok", [
    (APPROVED_URI, True),
    (APPROVED_URI + "-12.7.31", True),
    ("org.synapse.nf-portaldatasetcandidate-1.0.0", False),
    ("org.synapse.nf-portaldatasetcandidate", False),
])
def test_is_result_for_matches_any_version_of_the_schema_only(schema_seg, ok):
    result = {"objectEtag": "e1", "schema$id": REGISTERED + schema_seg}
    assert prov.is_result_for(result, APPROVED_URI, "e1") is ok
    assert prov.is_result_for(result, APPROVED_URI, "e0") is False


# ── dry run ────────────────────────────────────────────────────────────────────

def test_dry_run_writes_nothing_and_shows_the_binding_change():
    syn, calls, _ = _fake_syn({"resourceStatus": s("pending-review")})
    stats = prov.step1_update_resource_status(syn, "syn1", {"study_leads": ["c"]},
                                              APPROVED_URI, dry_run=True)
    assert calls == []
    syn.restPUT.assert_not_called()
    assert stats["dataset_reports"][0]["binding"] == (
        f"would rebind org.synapse.nf-portaldatasetcandidate-1.0.0 → {APPROVED_URI}")


def test_dry_run_on_an_unbound_dataset():
    syn, _, _ = _fake_syn({}, bound=None)
    stats = prov.step1_update_resource_status(syn, "syn1", {"study_leads": ["c"]},
                                              APPROVED_URI, dry_run=True)
    assert stats["dataset_reports"][0]["binding"] == f"would rebind none → {APPROVED_URI}"
    assert stats["errors"] == 0


# ── completion comment ─────────────────────────────────────────────────────────

def _comment(monkeypatch, errors):
    sent = []
    monkeypatch.setattr(prov, "github_request", lambda m, p, payload=None: sent.append((m, p, payload)))
    stats = {"datasets": 1, "errors": errors, "dataset_reports": [
        {"id": "syn2", "name": "n", "binding": APPROVED_URI, "validation": "valid", "missing": []}]}
    prov.post_success_comment(7, "syn1", stats, True, True, True, True, True, True, True)
    return sent


def test_clean_run_posts_complete_and_closes(monkeypatch):
    sent = _comment(monkeypatch, errors=0)
    assert "Provisioning Complete" in sent[0][2]["body"]
    assert sent[1][0] == "PATCH" and sent[1][2]["state"] == "closed"


def test_errors_leave_the_issue_open(monkeypatch):
    sent = _comment(monkeypatch, errors=1)
    assert len(sent) == 1 and sent[0][0] == "POST"
    body = sent[0][2]["body"]
    assert "Completed With Errors" in body and "should now appear" not in body
