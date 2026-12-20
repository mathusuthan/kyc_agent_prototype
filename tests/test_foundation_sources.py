"""Mock source systems: matching, faults, call log, least privilege."""

from __future__ import annotations

import pytest

from agentz.contracts import (
    AdverseMediaSource,
    DocumentSource,
    JurisdictionSource,
    SanctionsSource,
    SourceError,
    SourceMalformed,
    SourceNotFound,
    SourceTimeout,
    SourceUnavailable,
)
from agentz.models import Document, JurisdictionRisk, MediaArticle
from agentz.sources import FaultPlan, World, build_sources
from agentz.sources.names import canonical_tokens, name_similarity
from agentz.sources.world import SanctionsEntry


def _entry(entry_id, name, dob, country):
    return SanctionsEntry(
        evidence_id=f"sanctions:{entry_id}", entry_id=entry_id, listed_name=name,
        listed_dob=dob, listed_country=country, programme="FSP-1 Fictional Asset Freeze",
    )


@pytest.fixture
def world() -> World:
    w = World(split="unit")
    w.sanctions_list = [
        _entry("SL-000001", "Zoran Ćelikov", "1970-05-04", "Kestovia"),
        _entry("SL-000002", "Karim Hassan Al-Rashuf", "1966-02-01", "Jorvane"),
        _entry("SL-000003", "Pavel Volodarsky", None, "Calderra"),
        _entry("SL-000004", "Brisa Haugsnes", "1981-09-30", "Arvenia"),
    ]
    w.media_corpus = [
        MediaArticle(
            evidence_id="media:ART-000001", article_id="ART-000001",
            title="Accountant charged over invoice fraud in Port Ely",
            body="Prosecutors in Port Ely have charged Arlen Ostermo, 41, an accountant.",
            published="2025-03-01", subject_name="Arlen Ostermo",
            subject_details={"city": "Port Ely", "age": "41", "occupation": "accountant"},
        )
    ]
    w.documents = {
        "C1-D1": Document(evidence_id="doc:C1-D1", doc_id="C1-D1", doc_type="passport",
                          text="ID", fields={"full_name": "Arlen Ostermo"}),
        "C2-D1": Document(evidence_id="doc:C2-D1", doc_id="C2-D1", doc_type="passport",
                          text="ID", fields={"full_name": "Someone Else"}),
    }
    w.case_documents = {"C1": ["C1-D1"], "C2": ["C2-D1"]}
    w.jurisdictions = {
        "Arvenia": JurisdictionRisk(evidence_id="jurisdiction:Arvenia", country="Arvenia",
                                    rating="low"),
    }
    w.fault_plans = {
        "T1": [FaultPlan(source="sanctions", kind="timeout", times=2)],
        "T2": [FaultPlan(source="sanctions", kind="outage", times=None)],
        "T3": [FaultPlan(source="media", kind="error", times=None)],
        "T4": [FaultPlan(source="documents", kind="malformed", times=1)],
    }
    return w


def test_sources_implement_protocols(world):
    s = build_sources(world)
    assert isinstance(s.sanctions, SanctionsSource)
    assert isinstance(s.media, AdverseMediaSource)
    assert isinstance(s.documents, DocumentSource)
    assert isinstance(s.jurisdiction, JurisdictionSource)


@pytest.mark.parametrize(
    "written",
    [
        "Zoran Ćelikov",       # exact
        "ZORAN ĆELIKOV",       # case
        "Zoran Celikov",       # diacritics stripped
        "Celikov, Zoran",      # token order + punctuation
    ],
)
def test_normalisation_variants_confirm(world, written):
    s = build_sources(world)
    r = s.sanctions.screen(case_id="X", name=written, date_of_birth="1970-05-04",
                           country="Kestovia")
    top = r.hits[0]
    assert top.entry_id == "SL-000001"
    assert top.score >= 0.92
    assert {"name", "dob", "country"} <= set(top.matched_fields)


@pytest.mark.parametrize(
    "written",
    ["Karim Hassan Al-Rashuf", "Karim Al Rashuf", "Karim Alrashuf", "Karim Hassan Al Rashuf",
     "Karim Hassan Al-Rashouf", "Karim Al-Rashuf"],
)
def test_middle_name_punctuation_transliteration(world, written):
    s = build_sources(world)
    r = s.sanctions.screen(case_id="X", name=written, date_of_birth="1966-02-01",
                           country="Jorvane")
    assert r.hits and r.hits[0].entry_id == "SL-000002"
    assert r.hits[0].score >= 0.92


def test_single_typo_still_confirms(world):
    s = build_sources(world)
    r = s.sanctions.screen(case_id="X", name="Brisa Haugsnis", date_of_birth="1981-09-30",
                           country="Arvenia")
    assert r.hits[0].entry_id == "SL-000004" and r.hits[0].score >= 0.92


def test_same_name_different_dob_and_country_is_below_possible(world):
    s = build_sources(world)
    r = s.sanctions.screen(case_id="X", name="Brisa Haugsnes", date_of_birth="1999-01-01",
                           country="Belmora")
    assert r.hits, "a same-name hit is still reported by the vendor"
    assert all(h.score < 0.80 for h in r.hits)
    assert "dob" not in r.hits[0].matched_fields and "country" not in r.hits[0].matched_fields


def test_shared_first_name_only_is_not_a_hit(world):
    s = build_sources(world)
    r = s.sanctions.screen(case_id="X", name="Pavel Morozan", date_of_birth="1990-01-01",
                           country="Calderra")
    assert r.hits == []
    assert name_similarity("Pavel Morozan", "Pavel Volodarsky") <= 0.5


def test_missing_listed_dob_is_possible_not_confirmed(world):
    s = build_sources(world)
    r = s.sanctions.screen(case_id="X", name="Pavel Volodarsky", date_of_birth="1980-01-01",
                           country="Calderra")
    assert 0.80 <= r.hits[0].score < 0.92


def test_canonical_tokens_fold_variants():
    assert canonical_tokens("Wolkanov") == canonical_tokens("Volkanov")
    assert canonical_tokens("Yousef") == canonical_tokens("Iusef")
    assert canonical_tokens("Søren-Ålund") == canonical_tokens("Sorenalund")


def test_timeout_twice_then_success_and_attempts_logged(world):
    s = build_sources(world)
    args = {"case_id": "T1", "name": "Nobody Here", "date_of_birth": "1990-01-01",
            "country": "Arvenia"}
    with pytest.raises(SourceTimeout):
        s.sanctions.screen(**args)
    with pytest.raises(SourceTimeout):
        s.sanctions.screen(**args)
    r = s.sanctions.screen(**args)
    assert r.hits == []
    log = [c for c in s.call_log if c.case_id == "T1"]
    assert [(c.attempt, c.outcome) for c in log] == [(1, "timeout"), (2, "timeout"), (3, "ok")]
    assert all(c.source == "sanctions" for c in log)
    assert log[0].arguments["name"] == "Nobody Here"


def test_permanent_outage(world):
    s = build_sources(world)
    for _ in range(6):
        with pytest.raises(SourceUnavailable):
            s.sanctions.screen(case_id="T2", name="A B", date_of_birth=None, country=None)
    assert len([c for c in s.call_log if c.outcome == "outage"]) == 6


def test_media_error_vs_empty_are_distinguishable(world):
    s = build_sources(world)
    with pytest.raises(SourceError) as exc:
        s.media.search(case_id="T3", query="Arlen Ostermo")
    assert type(exc.value) is SourceError  # "error" kind raises the base class
    empty = s.media.search(case_id="OK", query="Nobody Here")
    assert empty.status == "empty" and empty.articles == []
    found = s.media.search(case_id="OK", query="Arlen Ostermo")
    assert found.status == "ok" and found.articles[0].article_id == "ART-000001"
    outcomes = [c.outcome for c in s.call_log if c.source == "media"]
    assert outcomes == ["error", "empty", "ok"]


def test_fault_counters_reset_per_sources_instance(world):
    for _ in range(2):
        s = build_sources(world)
        with pytest.raises(SourceMalformed):
            s.documents.get(case_id="T4", doc_id="nope")
        with pytest.raises(SourceNotFound):
            s.documents.get(case_id="T4", doc_id="nope")


def test_documents_least_privilege(world):
    s = build_sources(world)
    assert s.documents.get(case_id="C1", doc_id="C1-D1").fields["full_name"] == "Arlen Ostermo"
    with pytest.raises(SourceNotFound):
        s.documents.get(case_id="C1", doc_id="C2-D1")
    assert s.call_log[-1].outcome == "not_found"


def test_jurisdiction_lookup(world):
    s = build_sources(world)
    assert s.jurisdiction.risk(case_id="C1", country="arvenia").rating == "low"
    with pytest.raises(SourceNotFound):
        s.jurisdiction.risk(case_id="C1", country="Atlantis")


def test_world_round_trip(tmp_path, world):
    path = tmp_path / "world.json"
    world.save(path)
    again = World.load(path)
    assert again == world
    assert len(world.evidence_ids()) == len(set(world.evidence_ids()))
