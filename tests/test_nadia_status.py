"""Offline tests for the Dataset schema lookup in scripts/nadia_status.py (#358)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from scripts import nadia_status as status

CANDIDATE = "org.synapse.nf-portaldatasetcandidate"


class HTTPError(Exception):
    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.response = MagicMock(status_code=code)


@pytest.fixture(autouse=True)
def cached_schemas(monkeypatch):
    # Pre-filled so no test reaches the schema registry
    monkeypatch.setattr(status, "_SCHEMA_CACHE", {
        CANDIDATE: ["title", "resourceStatus"],
        "org.synapse.nf-portaldataset-12.7.31": ["title", "studyId"],
    })


def test_bound_schema_is_used_with_its_version():
    syn = MagicMock()
    syn.restGET.return_value = {"jsonSchemaVersionInfo": {"$id": "org.synapse.nf-portaldataset-12.7.31"}}
    assert status.dataset_required_fields(syn, "syn2", CANDIDATE) == (
        "org.synapse.nf-portaldataset-12.7.31", ["title", "studyId"])


def test_unbound_dataset_falls_back_to_the_candidate_schema():
    syn = MagicMock()
    syn.restGET.side_effect = HTTPError(404)
    assert status.dataset_required_fields(syn, "syn2", CANDIDATE) == (
        f"{CANDIDATE} (not bound)", ["title", "resourceStatus"])


def test_other_binding_errors_are_raised_not_treated_as_unbound():
    syn = MagicMock()
    syn.restGET.side_effect = HTTPError(403)
    with pytest.raises(HTTPError):
        status.dataset_required_fields(syn, "syn2", CANDIDATE)
