"""Mock sanctions screening vendor.

It scores list entries against a query and returns every hit at or above the
vendor floor (0.70), sorted by score. It does NOT decide confirmed vs possible:
the pipeline applies the thresholds in config.

Score = name_similarity * (0.72 + 0.18 * dob_component + 0.10 * country_component)
where a component is 1.0 on an exact match, 0.5 when either side is missing,
and 0.0 on a mismatch. So an exact name with dob and country matched scores 1.0;
exact name with dob differing scores 0.82; country differing 0.90; listed dob
missing 0.91; same name with dob AND country different 0.72.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from agentz.models import SanctionsHit, SanctionsResponse
from agentz.sources.faults import FaultInjector, MockSource, SourceCall
from agentz.sources.names import best_similarity, canonical_forms

if TYPE_CHECKING:
    from agentz.sources.world import SanctionsEntry, World

__all__ = ["SERVICE_VERSION", "VENDOR_MIN_SCORE", "MockSanctionsService", "score_entry"]

SERVICE_VERSION = "mock-screening-1.0"
VENDOR_MIN_SCORE = 0.70
NAME_FIELD_MIN = 0.85
_NAME_W, _DOB_W, _COUNTRY_W = 0.72, 0.18, 0.10


def _component(query: str | None, listed: str | None) -> float:
    if not query or not listed:
        return 0.5
    return 1.0 if query.strip().casefold() == listed.strip().casefold() else 0.0


def score_entry(
    entry: SanctionsEntry,
    name: str | list[list[str]],
    date_of_birth: str | None,
    country: str | None,
    entry_forms: list[list[str]] | None = None,
) -> tuple[float, list[str]]:
    """Score one entry against a query name (or its ``canonical_forms``).

    Returns (score, matched_fields).
    """
    query_forms = canonical_forms(name) if isinstance(name, str) else name
    ns = best_similarity(query_forms, entry_forms or canonical_forms(entry.listed_name))
    dob_c = _component(date_of_birth, entry.listed_dob)
    country_c = _component(country, entry.listed_country)
    score = ns * (_NAME_W + _DOB_W * dob_c + _COUNTRY_W * country_c)
    matched = []
    if ns >= NAME_FIELD_MIN:
        matched.append("name")
    if dob_c == 1.0:
        matched.append("dob")
    if country_c == 1.0:
        matched.append("country")
    return round(score, 4), matched


class MockSanctionsService(MockSource):
    source_name = "sanctions"

    def __init__(
        self,
        world: World,
        *,
        faults: FaultInjector | None = None,
        call_log: list[SourceCall] | None = None,
        min_score: float = VENDOR_MIN_SCORE,
    ):
        super().__init__(world, faults=faults, call_log=call_log)
        self.min_score = min_score
        self._forms = [canonical_forms(e.listed_name) for e in world.sanctions_list]
        # Blocking index: 2-character prefix of each canonical token -> entry indices.
        self._index: dict[str, set[int]] = defaultdict(set)
        for i, forms in enumerate(self._forms):
            for toks in forms:
                for t in toks:
                    self._index[t[:2]].add(i)

    def candidates(self, forms: list[list[str]]) -> list[int]:
        found: set[int] = set()
        for toks in forms:
            for t in toks:
                found |= self._index.get(t[:2], set())
        return sorted(found)

    def lookup(
        self, name: str, date_of_birth: str | None, country: str | None
    ) -> list[SanctionsHit]:
        """Fault-free scoring (no logging). Used by the generator's self-check."""
        forms = canonical_forms(name)
        hits: list[SanctionsHit] = []
        for i in self.candidates(forms):
            entry = self.world.sanctions_list[i]
            score, matched = score_entry(entry, forms, date_of_birth, country, self._forms[i])
            if score >= self.min_score:
                hits.append(
                    SanctionsHit(
                        evidence_id=entry.evidence_id,
                        entry_id=entry.entry_id,
                        listed_name=entry.listed_name,
                        listed_dob=entry.listed_dob,
                        listed_country=entry.listed_country,
                        score=score,
                        matched_fields=matched,
                    )
                )
        hits.sort(key=lambda h: (-h.score, h.entry_id))
        return hits

    def screen(
        self, *, case_id: str, name: str, date_of_birth: str | None, country: str | None
    ) -> SanctionsResponse:
        args = {"name": name, "date_of_birth": date_of_birth, "country": country}
        return self._invoke(
            case_id,
            args,
            lambda: SanctionsResponse(
                query_name=name,
                hits=self.lookup(name, date_of_birth, country),
                service_version=SERVICE_VERSION,
            ),
        )
