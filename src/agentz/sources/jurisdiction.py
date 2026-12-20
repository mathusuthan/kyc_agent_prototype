"""Mock jurisdiction risk table."""

from __future__ import annotations

from agentz.contracts import SourceNotFound
from agentz.models import JurisdictionRisk
from agentz.sources.faults import MockSource

__all__ = ["MockJurisdictionTable"]


class MockJurisdictionTable(MockSource):
    """Case-insensitive lookup by country name. Unknown country -> SourceNotFound."""

    source_name = "jurisdiction"

    def risk(self, *, case_id: str, country: str) -> JurisdictionRisk:
        def run() -> JurisdictionRisk:
            key = country.strip().casefold()
            for name, row in self.world.jurisdictions.items():
                if name.casefold() == key:
                    return row
            raise SourceNotFound(f"no jurisdiction rating for {country!r}")

        return self._invoke(case_id, {"country": country}, run)
