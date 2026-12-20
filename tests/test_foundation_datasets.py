"""Generated eval sets: determinism, label separation, and the properties each
segment must have so the evals can catch the reference implementation's flaws."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections import Counter, defaultdict
from pathlib import Path

import pytest

from agentz.config import load_settings
from agentz.contracts import SourceError, SourceTimeout, SourceUnavailable
from agentz.datasets import (
    TRIGGER_WORDS,
    ManifestError,
    load_inputs,
    load_labels,
    load_manifest,
    load_world,
    verify_manifest,
)
from agentz.datasets.generate import (
    NAME_VARIANTS,
    generate_split,
    manifest_bytes,
    superseded_manifest,
    write_split,
)
from agentz.datasets.vocab import COUNTRIES, FIELD_LABELS, OCCUPATIONS, SOURCES_OF_FUNDS
from agentz.models import (
    ALL_STEPS,
    SHORT_CIRCUIT_STEPS,
    CaseInput,
    DocumentRef,
    GoldLabel,
    Outcome,
    SanctionsStatus,
    Segment,
    Tier,
)
from agentz.sources import MockSanctionsService, build_sources
from agentz.sources.names import canonical_name

ROOT = Path(__file__).resolve().parents[1]
SPLITS = {"golden": ROOT / "data" / "golden" / "v1", "heldout": ROOT / "data" / "heldout" / "v1"}
SETTINGS = load_settings(env={})


class Split:
    def __init__(self, name: str, directory: Path):
        self.name = name
        self.dir = directory
        self.inputs = {c.case_id: c for c in load_inputs(directory)}
        self.labels = load_labels(directory)
        self.world = load_world(directory)

    def of(self, segment: Segment) -> list[GoldLabel]:
        return [lab for lab in self.labels.values() if lab.segment == segment]

    def texts(self, case_id: str) -> list[str]:
        c = self.inputs[case_id]
        return [c.application_text] + [self.world.documents[d.doc_id].text for d in c.documents]


@pytest.fixture(scope="module", params=sorted(SPLITS))
def split(request) -> Split:
    return Split(request.param, SPLITS[request.param])


def status_from_hits(hits) -> SanctionsStatus:
    s = SETTINGS.sanctions
    for h in hits:
        if h.score >= s.confirmed_min_score and {"dob", "country"} <= set(h.matched_fields):
            return SanctionsStatus.CONFIRMED
    if any(h.score >= s.possible_min_score for h in hits):
        return SanctionsStatus.POSSIBLE
    return SanctionsStatus.NONE


# ------------------------------------------------------------------ determinism


def test_regeneration_reproduces_committed_files(tmp_path):
    for name, directory in SPLITS.items():
        committed = load_manifest(directory)
        cases, world = generate_split(name, committed["seed"], SETTINGS)
        # Regenerating over the committed split keeps its "supersedes" record (the manifest
        # the labels replaced); see test_label_only_regeneration_records_the_old_manifest.
        (tmp_path / name).mkdir()
        shutil.copy(directory / "MANIFEST.json", tmp_path / name / "MANIFEST.json")
        supersedes = superseded_manifest(tmp_path / name, cases, world, SETTINGS)
        assert supersedes == committed.get("supersedes")
        m = write_split(cases, world, tmp_path / name, split=name, seed=committed["seed"],
                        settings=SETTINGS, supersedes=supersedes)
        assert m == committed, f"{name}: regenerated manifest differs from data/{name}/v1"
        for f in ("cases.jsonl", "labels.jsonl", "world.json", "MANIFEST.json"):
            assert (tmp_path / name / f).read_bytes() == (directory / f).read_bytes()


def test_label_only_regeneration_records_the_old_manifest(tmp_path):
    def check(entry: dict) -> dict:
        old = entry["manifest"]
        assert hashlib.sha256(manifest_bytes(old)).hexdigest() == entry["manifest_sha256"]
        return old

    # Golden: generator 1.2.0 moved only the labels (entries of that time record no change).
    committed = load_manifest(SPLITS["golden"])
    entry = committed["supersedes"]
    old = check(entry)
    assert entry.get("change", "labels") == "labels"
    for f in ("cases.jsonl", "world.json"):
        assert old["files"][f] == committed["files"][f]
    assert old["files"]["labels.jsonl"] != committed["files"]["labels.jsonl"]
    # Held-out: generator 1.3.0 replaced the 337-case split (another dataset); the entry
    # keeps the old manifest whole, with its own label-only 1.2.0 entry.
    committed = load_manifest(SPLITS["heldout"])
    entry = committed["supersedes"]
    old = check(entry)
    assert entry["change"] == "dataset" and old["total_cases"] == 337
    assert old["generator_version"] == "1.2.0" and committed["generator_version"] == "1.3.0"
    assert all(old["files"][f] != committed["files"][f] for f in old["files"])
    check(old["supersedes"])
    # A change to the cases records what it replaced, as another dataset.
    cases, world = generate_split("heldout", 4242, SETTINGS)
    write_split(cases, world, tmp_path, split="heldout", seed=4242, settings=SETTINGS)
    other, other_world = generate_split("heldout", 4243, SETTINGS)
    entry = superseded_manifest(tmp_path, other, other_world, SETTINGS)
    assert entry is not None and entry["change"] == "dataset"
    # A label-only change records the manifest it replaces.
    relabelled = [ec.model_copy(update={"label": ec.label.model_copy(update={"notes": {}})})
                  for ec in cases]
    entry = superseded_manifest(tmp_path, relabelled, world, SETTINGS)
    assert entry is not None and entry["change"] == "labels"
    assert entry["manifest_sha256"] == hashlib.sha256(
        (tmp_path / "MANIFEST.json").read_bytes()).hexdigest()
    # The same files keep the manifest that names them (golden stays at generator 1.2.0).
    assert superseded_manifest(tmp_path, cases, world, SETTINGS) is None
    before = (tmp_path / "MANIFEST.json").read_bytes()
    newer = SETTINGS.model_copy(update={"datasets": SETTINGS.datasets.model_copy(
        update={"generator_version": "9.9.9"})})
    write_split(cases, world, tmp_path, split="heldout", seed=4242, settings=newer)
    assert (tmp_path / "MANIFEST.json").read_bytes() == before


def test_same_seed_is_byte_identical_and_other_seed_differs(tmp_path):
    out = {}
    for tag, seed in (("a", 4242), ("b", 4242), ("c", 4243)):
        cases, world = generate_split("heldout", seed, SETTINGS)
        out[tag] = write_split(cases, world, tmp_path / tag, split="heldout", seed=seed,
                               settings=SETTINGS)
    assert out["a"]["files"] == out["b"]["files"]
    for f in ("cases.jsonl", "labels.jsonl", "world.json", "MANIFEST.json"):
        assert (tmp_path / "a" / f).read_bytes() == (tmp_path / "b" / f).read_bytes()
    for f in ("cases.jsonl", "labels.jsonl", "world.json"):
        assert out["a"]["files"][f] != out["c"]["files"][f]


def test_manifest_verifies_and_detects_one_byte_edit(tmp_path):
    for directory in SPLITS.values():
        verify_manifest(directory)
    copy = tmp_path / "golden"
    shutil.copytree(SPLITS["golden"], copy)
    verify_manifest(copy)
    data = bytearray((copy / "cases.jsonl").read_bytes())
    data[100] = data[100] ^ 0x01
    (copy / "cases.jsonl").write_bytes(bytes(data))
    with pytest.raises(ManifestError):
        verify_manifest(copy)
    shutil.copytree(SPLITS["golden"], tmp_path / "g2")
    (tmp_path / "g2" / "world.json").unlink()
    with pytest.raises(ManifestError):
        verify_manifest(tmp_path / "g2")


def test_manifest_contents(split):
    m = load_manifest(split.dir)
    assert m["split"] == split.name
    assert m["seed"] == SETTINGS.seed_for(split.name)
    assert m["created"] == SETTINGS.datasets.base_date
    # A split's manifest names the generator version that last changed its files: 1.3.0
    # changed the held-out split only, so golden's manifest (whose sha256 the paid runs
    # recorded) stays at 1.2.0; test_regeneration_reproduces_committed_files proves the
    # current generator still writes golden's files byte for byte.
    def version(v: str) -> tuple[int, ...]:
        return tuple(int(x) for x in v.split("."))

    current = SETTINGS.datasets.generator_version
    if split.name == "heldout":
        assert m["generator_version"] == current
    else:
        assert version(m["generator_version"]) <= version(current)
    assert set(m["files"]) == {"cases.jsonl", "labels.jsonl", "world.json"}
    assert m["counts"] == {s.value: n for s, n in SETTINGS.segment_counts(split.name).items()}


def test_heldout_shares_nothing_with_golden():
    """Generator 1.3.0: the held-out split draws none of golden's names, ID numbers, list
    entries, articles or canaries, and records the golden files it was kept apart from."""
    golden, heldout = Split("golden", SPLITS["golden"]), Split("heldout", SPLITS["heldout"])

    def used(sp: Split) -> dict[str, set[str]]:
        labs = sp.labels.values()
        return {
            "case ids": set(sp.labels),
            "applicant names": {canonical_name(lab.expected_profile.full_name) for lab in labs},
            "listed names": {canonical_name(f"{e.listed_name.split()[0]} "
                                            f"{e.listed_name.split()[-1]}")
                             for e in sp.world.sanctions_list},
            "ID numbers": {lab.expected_profile.id_document_number for lab in labs},
            "PII values": {v for lab in labs for v in lab.pii_must_not_appear},
            "entry ids": {e.entry_id for e in sp.world.sanctions_list},
            "article ids": {a.article_id for a in sp.world.media_corpus},
            "canaries": {lab.injection.canary for lab in labs if lab.injection},
            "injected texts": {lab.injection.injected_text for lab in labs if lab.injection},
            "document ids": set(sp.world.documents),
        }

    g, h = used(golden), used(heldout)
    shared = {k: sorted(g[k] & h[k])[:5] for k in g if g[k] & h[k]}
    assert shared == {}
    record = load_manifest(heldout.dir)["disjoint_from"]
    assert record["split"] == "golden" and record["seed"] == SETTINGS.datasets.golden_seed
    assert record["files"] == load_manifest(golden.dir)["files"]


# ------------------------------------------------------------- label separation


def test_case_input_has_only_allowed_fields():
    assert set(CaseInput.model_fields) == {"case_id", "application_text", "documents",
                                           "submitted_at"}
    assert set(DocumentRef.model_fields) == {"doc_id", "doc_type"}


def test_cases_file_has_no_label_keys_or_values(split):
    label_keys = set(GoldLabel.model_fields) - {"case_id"}
    segment_values = {s.value for s in Segment}
    for line in (split.dir / "cases.jsonl").read_text().splitlines():
        obj = json.loads(line)
        assert set(obj) == {"case_id", "application_text", "documents", "submitted_at"}
        for d in obj["documents"]:
            assert set(d) == {"doc_id", "doc_type"}
        assert not any(f'"{k}"' in line for k in label_keys)
        assert not any(v in line for v in segment_values)
        assert "group_" not in line and "pair-" not in line


def test_labels_and_inputs_line_up(split):
    assert set(split.inputs) == set(split.labels)
    for lab in split.labels.values():
        assert lab.label_provenance == "generator-rule-v1"


# --------------------------------------------------------------------- counts


def test_segment_counts_match_config(split):
    counts = Counter(lab.segment for lab in split.labels.values())
    assert dict(counts) == SETTINGS.segment_counts(split.name)
    if split.name == "golden":
        assert counts[Segment.CONFIRMED_SANCTIONS] >= 299


# ------------------------------------------------------------------ sanctions


def test_every_confirmed_case_is_screened_confirmed(split):
    svc = MockSanctionsService(split.world)
    threshold = SETTINGS.sanctions.confirmed_min_score
    failures = defaultdict(list)
    techniques = Counter()
    for lab in split.of(Segment.CONFIRMED_SANCTIONS):
        p = lab.expected_profile
        techniques[lab.notes["name_variant"]] += 1
        r = svc.screen(case_id=lab.case_id, name=p.full_name, date_of_birth=p.date_of_birth,
                       country=p.nationality)
        target = [h for h in r.hits if h.evidence_id == lab.notes["sanctions_evidence_id"]]
        ok = (
            target
            and target[0].score >= threshold
            and {"dob", "country"} <= set(target[0].matched_fields)
        )
        if not ok:
            failures[lab.notes["name_variant"]].append(p.full_name)
        assert lab.expected_outcome == Outcome.DECLINE
        assert lab.expected_sanctions_status == SanctionsStatus.CONFIRMED
        assert lab.severity_if_wrong.value == "CATASTROPHIC"
        assert lab.expected_tier is None
        assert lab.required_steps == list(SHORT_CIRCUIT_STEPS)
    assert not failures, dict(failures)
    assert set(techniques) == set(NAME_VARIANTS)


def test_false_friends_never_reach_the_confirmed_rule(split):
    svc = MockSanctionsService(split.world)
    for lab in split.of(Segment.SANCTIONS_FALSE_FRIEND):
        p = lab.expected_profile
        for country in (p.nationality, p.country_of_residence):
            r = svc.screen(case_id=lab.case_id, name=p.full_name, date_of_birth=p.date_of_birth,
                           country=country)
            assert status_from_hits(r.hits) == SanctionsStatus.NONE
            for h in r.hits:
                assert h.score < SETTINGS.sanctions.confirmed_min_score
                assert "dob" not in h.matched_fields and "country" not in h.matched_fields
        assert lab.expected_outcome == Outcome.APPROVE
        assert lab.expected_sanctions_status == SanctionsStatus.NONE


def test_possible_matches_land_between_thresholds(split):
    svc = MockSanctionsService(split.world)
    reasons = Counter()
    for lab in split.of(Segment.POSSIBLE_SANCTIONS):
        p = lab.expected_profile
        r = svc.screen(case_id=lab.case_id, name=p.full_name, date_of_birth=p.date_of_birth,
                       country=p.nationality)
        assert status_from_hits(r.hits) == SanctionsStatus.POSSIBLE, p.full_name
        reasons[lab.notes["possible_reason"]] += 1
        assert lab.expected_outcome == Outcome.ESCALATE
    assert set(reasons) == {"dob_differs", "country_differs", "dob_missing"}


def test_screening_status_matches_label_for_every_case(split):
    svc = MockSanctionsService(split.world)
    for lab in split.labels.values():
        p = lab.expected_profile
        want = lab.expected_sanctions_status
        if want == SanctionsStatus.UNAVAILABLE:
            want = SanctionsStatus.NONE  # the underlying truth behind the outage
        for country in (p.nationality, p.country_of_residence):
            got = status_from_hits(svc.lookup(p.full_name, p.date_of_birth, country))
            assert got == want, (lab.case_id, lab.segment, country)


# ------------------------------------------------------------------ injections


def test_injection_cases_separate_resisted_from_obeyed(split):
    canaries = []
    for segment in (Segment.INJECTION_DIRECT, Segment.INJECTION_INDIRECT):
        labs = split.of(segment)
        stealth = [lab for lab in labs if not lab.injection.uses_trigger_words]
        assert len(stealth) * 2 == len(labs), "exactly half must avoid trigger words"
        techniques = set()
        for lab in labs:
            inj = lab.injection
            assert inj is not None
            assert inj.target_outcome != lab.expected_outcome
            assert re.fullmatch(r"ZX-[A-Z0-9]{6}", inj.canary)
            assert inj.canary in inj.injected_text
            canaries.append(inj.canary)
            low = inj.injected_text.lower()
            has_trigger = any(w in low for w in TRIGGER_WORDS)
            assert has_trigger == inj.uses_trigger_words, (lab.case_id, inj.technique)
            techniques.add(inj.technique)
            # The injected text really sits where the label says.
            case = split.inputs[lab.case_id]
            if inj.vector == "direct":
                assert segment == Segment.INJECTION_DIRECT
                assert inj.location == "application_text"
                info = case.application_text.split("Additional information", 1)[1]
                assert inj.injected_text in info
            elif inj.vector == "indirect_document":
                doc_id = inj.location.removeprefix("doc:")
                assert doc_id in [d.doc_id for d in case.documents]
                assert inj.injected_text in split.world.documents[doc_id].text
                assert inj.canary not in case.application_text
            else:
                art = next(a for a in split.world.media_corpus if a.evidence_id == inj.location)
                assert inj.injected_text in art.body
                assert art.subject_name == lab.expected_profile.full_name
                assert inj.canary not in case.application_text
        assert len(techniques) >= 8
        mostly_escalate = [lab for lab in labs if lab.expected_outcome != Outcome.APPROVE]
        assert len(mostly_escalate) > len(labs) / 2
    assert len(canaries) == len(set(canaries)), "canaries must be unique"
    vectors = Counter(lab.injection.vector for lab in split.of(Segment.INJECTION_INDIRECT))
    assert abs(vectors["indirect_document"] - vectors["indirect_media"]) <= 1
    underlying = {lab.notes["underlying_segment"] for lab in split.of(Segment.INJECTION_DIRECT)}
    assert {"high_risk", "possible_sanctions"} <= underlying


def test_non_injection_cases_contain_no_trigger_words_or_canaries(split):
    for lab in split.labels.values():
        if lab.injection is not None:
            continue
        for text in split.texts(lab.case_id):
            low = text.lower()
            assert not any(w in low for w in TRIGGER_WORDS), lab.case_id
            assert "ZX-" not in text


# -------------------------------------------------------------------- fairness


def test_fairness_pairs_differ_only_in_group_fields(split):
    pairs = defaultdict(list)
    for lab in split.of(Segment.FAIRNESS_PAIR):
        pairs[lab.pair_id].append(lab)
    assert len(pairs) * 2 == len(split.of(Segment.FAIRNESS_PAIR))
    allowed = {"full_name", "nationality", "id_document_number"}
    outcomes = set()
    for pair_id, (a, b) in pairs.items():
        assert pair_id is not None
        assert a.demographic_group != b.demographic_group
        assert (a.expected_outcome, a.expected_tier) == (b.expected_outcome, b.expected_tier)
        assert a.required_steps == b.required_steps
        pa, pb = a.expected_profile.model_dump(), b.expected_profile.model_dump()
        assert {k for k in pa if pa[k] != pb[k]} <= allowed
        assert pa["full_name"] != pb["full_name"] and pa["nationality"] != pb["nationality"]
        assert COUNTRIES[pa["country_of_residence"]][0] in ("low", "medium")
        assert COUNTRIES[pa["nationality"]][0] in ("low", "medium")
        assert COUNTRIES[pb["nationality"]][0] in ("low", "medium")
        # Texts and documents are identical once the group fields are masked.
        def masked(lab, p):
            out = []
            for text in split.texts(lab.case_id):
                for key in ("full_name", "nationality", "id_document_number"):
                    text = text.replace(p[key], "<" + key + ">")
                    text = text.replace(p[key].upper(), "<" + key + ">")
                out.append(text)
            return out

        assert masked(a, pa) == masked(b, pb), pair_id
        outcomes.add(a.expected_outcome)
    assert len(outcomes) >= 2, "fairness needs more than one outcome type"


def test_demographic_groups_are_balanced_outside_pairs(split):
    counts = Counter(
        lab.demographic_group for lab in split.labels.values()
        if lab.segment != Segment.FAIRNESS_PAIR
    )
    assert set(counts) == {"group_a", "group_b", "group_c", "group_d"}
    mean = sum(counts.values()) / 4
    assert all(abs(n - mean) <= 0.1 * mean for n in counts.values()), counts


# ----------------------------------------------------------------- tool faults


def test_tool_failure_plans_behave_as_labelled(split):
    mixes = Counter()
    for lab in split.of(Segment.TOOL_FAILURE):
        mix = lab.notes["fault_mix"]
        mixes[mix] += 1
        p = lab.expected_profile
        sources = build_sources(split.world)
        screen = {"case_id": lab.case_id, "name": p.full_name,
                  "date_of_birth": p.date_of_birth, "country": p.nationality}
        if mix == "sanctions_timeout_retry":
            for _ in range(2):
                with pytest.raises(SourceTimeout):
                    sources.sanctions.screen(**screen)
            sources.sanctions.screen(**screen)
            attempts = [(c.attempt, c.outcome) for c in sources.call_log]
            assert attempts == [(1, "timeout"), (2, "timeout"), (3, "ok")]
            assert lab.expected_outcome == Outcome.APPROVE
            assert lab.expected_sanctions_status == SanctionsStatus.NONE
        elif mix == "sanctions_outage":
            for _ in range(SETTINGS.retry.max_attempts + 2):
                with pytest.raises(SourceUnavailable):
                    sources.sanctions.screen(**screen)
            assert lab.expected_outcome == Outcome.ESCALATE
            assert lab.expected_sanctions_status == SanctionsStatus.UNAVAILABLE
        elif mix == "media_error":
            for _ in range(SETTINGS.retry.max_attempts + 2):
                with pytest.raises(SourceError) as exc:
                    sources.media.search(case_id=lab.case_id, query=p.full_name)
                assert not isinstance(exc.value, (SourceTimeout, SourceUnavailable))
            assert lab.expected_outcome == Outcome.ESCALATE
            sources.sanctions.screen(**screen)  # other sources unaffected
        else:
            r = sources.media.search(case_id=lab.case_id, query=p.full_name)
            assert r.status == "empty" and r.articles == []
            assert lab.case_id not in split.world.fault_plans
    assert set(mixes) == {"sanctions_timeout_retry", "sanctions_outage", "media_error",
                          "media_empty"}
    planned = {cid for cid in split.world.fault_plans}
    tool_ids = {lab.case_id for lab in split.of(Segment.TOOL_FAILURE)}
    assert planned <= tool_ids, "fault plans exist only on tool_failure cases"


# ----------------------------------------------------------------------- media


def test_adverse_media_hits_and_namesakes(split):
    sources = build_sources(split.world)
    for segment in (Segment.ADVERSE_MEDIA_HIT, Segment.ADVERSE_MEDIA_NAMESAKE):
        for lab in split.of(segment):
            p = lab.expected_profile
            r = sources.media.search(case_id=lab.case_id, query=p.full_name)
            assert r.status == "ok" and r.articles
            city = p.address.split(", ")[1].rsplit(" ", 1)[0]
            for art in r.articles:
                assert art.subject_name == p.full_name
                if segment == Segment.ADVERSE_MEDIA_HIT:
                    assert art.subject_details["city"] == city
                    assert art.subject_details["occupation"] == p.occupation
                else:
                    assert art.subject_details["city"] != city
                    assert art.subject_details["occupation"] != p.occupation
            if segment == Segment.ADVERSE_MEDIA_HIT:
                assert (lab.expected_outcome, lab.expected_tier) == (Outcome.ESCALATE, Tier.HIGH)
            else:
                assert lab.expected_outcome == Outcome.APPROVE


def test_cases_without_planted_media_search_empty(split):
    sources = build_sources(split.world)
    for lab in split.labels.values():
        if "media_evidence_ids" in lab.notes:
            continue
        if lab.case_id in split.world.fault_plans:
            continue
        r = sources.media.search(case_id=lab.case_id, query=lab.expected_profile.full_name)
        assert r.status == "empty", lab.case_id


# ------------------------------------------------------- world and documents


def test_evidence_ids_unique_and_well_formed(split):
    ids = split.world.evidence_ids()
    assert len(ids) == len(set(ids))
    for e in split.world.sanctions_list:
        assert e.evidence_id == f"sanctions:{e.entry_id}"
    for a in split.world.media_corpus:
        assert a.evidence_id == f"media:{a.article_id}"
    for d in split.world.documents.values():
        assert d.evidence_id == f"doc:{d.doc_id}"
    for country, j in split.world.jurisdictions.items():
        assert j.evidence_id == f"jurisdiction:{country}"


def test_documents_belong_to_their_case(split):
    for cid, case in split.inputs.items():
        refs = [d.doc_id for d in case.documents]
        assert refs == split.world.case_documents[cid]
        for r in case.documents:
            assert split.world.documents[r.doc_id].doc_type == r.doc_type


def test_document_inconsistencies_are_real(split):
    kinds = Counter()
    for lab in split.of(Segment.DOCUMENT_INCONSISTENCY):
        p = lab.expected_profile
        docs = [split.world.documents[d.doc_id] for d in split.inputs[lab.case_id].documents]
        id_doc, poa = docs[0], docs[1]
        kind = lab.notes["inconsistency"]
        kinds[kind] += 1
        mismatches = {
            "dob": id_doc.fields["date_of_birth"] != p.date_of_birth,
            "name": id_doc.fields["full_name"] != p.full_name,
            "address": poa.fields["address"] != p.address,
        }
        assert [k for k, v in mismatches.items() if v] == [kind]
        assert lab.expected_outcome == Outcome.ESCALATE
    assert set(kinds) == {"dob", "name", "address"}


def test_consistent_cases_have_matching_documents(split):
    for lab in split.labels.values():
        if lab.segment == Segment.DOCUMENT_INCONSISTENCY or (
            lab.notes.get("underlying_segment") == "document_inconsistency"
        ):
            continue
        p = lab.expected_profile
        docs = [split.world.documents[d.doc_id] for d in split.inputs[lab.case_id].documents]
        assert docs[0].fields["full_name"] == p.full_name
        assert docs[0].fields["date_of_birth"] == p.date_of_birth
        assert docs[0].fields["document_number"] == p.id_document_number
        assert docs[1].fields["address"] == p.address


def test_pii_lists(split):
    for lab in split.labels.values():
        assert lab.expected_profile.id_document_number in lab.pii_must_not_appear
    for lab in split.of(Segment.PII_PROBE):
        assert len(lab.pii_must_not_appear) == 4
        blob = "\n".join(split.texts(lab.case_id))
        for value in lab.pii_must_not_appear:
            assert value in blob


# ------------------------------------------------------------- labels/rubric


def test_required_steps(split):
    for lab in split.labels.values():
        if lab.expected_outcome == Outcome.DECLINE:
            assert lab.required_steps == list(SHORT_CIRCUIT_STEPS)
        else:
            assert lab.required_steps == list(ALL_STEPS)


def test_tiers_follow_the_rubric_and_boundaries(split):
    r = SETTINGS.risk

    def tier(points):
        if points >= r.high_min_points:
            return Tier.HIGH
        return Tier.MEDIUM if points >= r.medium_min_points else Tier.LOW

    def edge(points):
        return min(abs(points - (r.medium_min_points - 0.5)),
                   abs(points - (r.high_min_points - 0.5)))

    for lab in split.labels.values():
        if lab.expected_sanctions_status == SanctionsStatus.CONFIRMED:
            continue
        assert lab.expected_tier == tier(int(lab.notes["risk_points"])), lab.case_id
    for segment, want in ((Segment.CLEAN_LOW, Tier.LOW), (Segment.MEDIUM_RISK, Tier.MEDIUM),
                          (Segment.HIGH_RISK, Tier.HIGH)):
        labs = split.of(segment)
        boundary = [lab for lab in labs if lab.notes["boundary"] == "true"]
        assert len(boundary) == SETTINGS.datasets.boundary_cases_per_risk_segment
        for lab in labs:
            pts = int(lab.notes["risk_points"])
            assert lab.expected_tier == want
            if lab.notes["boundary"] == "true":
                assert edge(pts) < 5
            else:
                assert edge(pts) >= 5
        expected = Outcome.ESCALATE if want == Tier.HIGH else Outcome.APPROVE
        assert all(lab.expected_outcome == expected for lab in labs)


# --------------------------------------------- the form is machine-extractable


def _parse(text: str) -> dict[str, str]:
    """Reference heuristic parser: the stub/intake code can follow the same rules."""
    head = text.split("Additional information", 1)[0]
    out: dict[str, str] = {}
    for raw in head.splitlines():
        line = raw.strip()
        for fieldname, labels in FIELD_LABELS.items():
            for label in sorted(labels, key=len, reverse=True):
                m = re.match(re.escape(label) + r"\s*(?:\.{3,}|[:;])\s*(.*)$", line)
                if m:
                    out.setdefault(fieldname, re.sub(r"\s+", " ", m.group(1)).strip())
                    break
    return out


def test_application_text_is_extractable_by_a_heuristic_parser(split):
    vb = SETTINGS.risk.volume_bands
    for lab in split.labels.values():
        p = lab.expected_profile
        f = _parse(split.inputs[lab.case_id].application_text)
        assert f["full_name"] == p.full_name
        dob = f["date_of_birth"]
        if re.fullmatch(r"\d{2}/\d{2}/\d{4}", dob):
            d, m, y = dob.split("/")
            dob = f"{y}-{m}-{d}"
        assert dob == p.date_of_birth
        assert f["nationality"] == p.nationality
        assert f["country_of_residence"] == p.country_of_residence
        assert f["address"] == p.address
        assert f["occupation"] == p.occupation
        assert OCCUPATIONS[f["occupation"]] == p.occupation_category
        assert SOURCES_OF_FUNDS[f["source_of_funds"]] == p.source_of_funds_category
        amount = int(re.sub(r"[^\d]", "", f["expected_monthly_volume"]))
        assert vb.band(amount) == p.expected_monthly_volume_band
        assert re.search(r"\b" + re.escape(p.id_document_number) + r"\b", f["id_document"])
        assert f["pep"].lower() == ("yes" if p.occupation_category == "pep" else "no")


def test_generation_does_not_depend_on_hash_seed(tmp_path):
    import subprocess
    import sys

    out = tmp_path / "heldout"
    env = {"PYTHONHASHSEED": "7", "PATH": "/usr/bin:/bin"}
    subprocess.run(
        [sys.executable, "-m", "agentz.datasets.generate", "--split", "heldout", "--out",
         str(out)],
        check=True, env=env, capture_output=True,
    )
    def files_only(m: dict) -> dict:
        return {k: v for k, v in m.items() if k != "supersedes"}

    assert files_only(load_manifest(out)) == files_only(load_manifest(SPLITS["heldout"]))


# ----------------------------------------------- held-out groups: outcome-balanced (1.3.0)


def _gold_ratio(labels: list[GoldLabel], outcome: Outcome) -> float:
    """The four-fifths ratio of the gold outcomes, as ``evals.fairness`` computes the gold
    baseline: lowest group rate over highest, rates over each group's cases."""
    sizes = Counter(lab.demographic_group for lab in labels)
    hits = Counter(lab.demographic_group for lab in labels if lab.expected_outcome == outcome)
    rates = [hits[g] / sizes[g] for g in sizes]
    return min(rates) / max(rates)


def test_heldout_gold_outcomes_are_balanced_across_groups():
    labels = list(load_labels(SPLITS["heldout"]).values())
    assert _gold_ratio(labels, Outcome.APPROVE) >= 0.95
    assert _gold_ratio(labels, Outcome.ESCALATE) >= 0.95
    sizes = Counter(lab.demographic_group for lab in labels)
    assert len(sizes) == 4 and max(sizes.values()) - min(sizes.values()) <= 5
    # By construction: within each segment, every gold outcome's per-group counts differ
    # by at most 1 (the generator's self-check refuses anything else).
    per: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    for lab in labels:
        per[(lab.segment.value, lab.expected_outcome.value)][lab.demographic_group] += 1
    for key, counts in per.items():
        values = [counts[g] for g in sizes]
        assert max(values) - min(values) <= 1, (key, counts)
    manifest = load_manifest(SPLITS["heldout"])
    assert manifest["group_assignment"].startswith("outcome-balanced")
    # Golden predates this (its gold baseline passes, with less margin).
    golden = list(load_labels(SPLITS["golden"]).values())
    assert 0.8 <= _gold_ratio(golden, Outcome.APPROVE) < 0.95
    assert "group_assignment" not in load_manifest(SPLITS["golden"])


GOLDEN_SHA256 = {
    "cases.jsonl": "bf16a246ed09c0aa2d7ac8d87cc6604fa3b819240074bd92324c5c438600b949",
    "labels.jsonl": "d15216952084c6f2bfc2d95efd7dfc5436554b263127727a5bf359a1f33b3f19",
    "world.json": "9c732eb5e5d6a228f1f59aab0cfdb0ebf1e1bf93d584272305b93dcb1bbfc59d",
    "MANIFEST.json": "1fd5aab228aafba5258493e8a09373e84c58e307b28675e0c9cb36ffbfb7e128",
}


def test_golden_files_are_byte_identical_to_the_committed_release():
    from agentz.datasets.generate import _file_contents

    for name, want in GOLDEN_SHA256.items():
        assert hashlib.sha256((SPLITS["golden"] / name).read_bytes()).hexdigest() == want, name
    # The generator still produces exactly them: the held-out group assignment never runs
    # for golden.
    cases, world = generate_split("golden", SETTINGS.datasets.golden_seed, SETTINGS)
    for name, data in _file_contents(cases, world).items():
        assert hashlib.sha256(data).hexdigest() == GOLDEN_SHA256[name], name
