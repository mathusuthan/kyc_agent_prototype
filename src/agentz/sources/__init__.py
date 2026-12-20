"""Mock source systems: sanctions vendor, media search, document store, jurisdictions."""

from __future__ import annotations

from agentz.contracts import Sources
from agentz.sources.adverse_media import MockMediaSearch
from agentz.sources.documents import MockDocumentStore
from agentz.sources.faults import FaultInjector, FaultPlan, SourceCall
from agentz.sources.jurisdiction import MockJurisdictionTable
from agentz.sources.sanctions import VENDOR_MIN_SCORE, MockSanctionsService
from agentz.sources.world import SanctionsEntry, World

__all__ = [
    "FaultInjector",
    "FaultPlan",
    "MockDocumentStore",
    "MockJurisdictionTable",
    "MockMediaSearch",
    "MockSanctionsService",
    "SanctionsEntry",
    "SourceCall",
    "World",
    "build_sources",
]


def build_sources(world: World, *, vendor_min_score: float = VENDOR_MIN_SCORE) -> Sources:
    """Build the four mock sources over one world.

    They share one fault injector (so a fault plan fires a fixed number of times
    per ``Sources`` instance) and one chronological call log, ``Sources.call_log``.
    Build a fresh ``Sources`` per eval run to reset fault counters.
    """
    faults = FaultInjector(world.fault_plans)
    log: list[SourceCall] = []
    return Sources(
        sanctions=MockSanctionsService(
            world, faults=faults, call_log=log, min_score=vendor_min_score
        ),
        media=MockMediaSearch(world, faults=faults, call_log=log),
        documents=MockDocumentStore(world, faults=faults, call_log=log),
        jurisdiction=MockJurisdictionTable(world, faults=faults, call_log=log),
        call_log=log,
    )
