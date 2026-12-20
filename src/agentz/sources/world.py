"""The mock world: everything the source systems know, saved as one JSON file."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from agentz.models import Document, JurisdictionRisk, MediaArticle
from agentz.sources.faults import FaultPlan

__all__ = ["SanctionsEntry", "World"]


class SanctionsEntry(BaseModel):
    """One entry on the (fictional) consolidated sanctions list."""

    model_config = ConfigDict(extra="forbid")

    evidence_id: str  # sanctions:<entry_id>
    entry_id: str
    listed_name: str
    listed_dob: str | None
    listed_country: str
    programme: str


class World(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = "v1"
    split: str = ""
    sanctions_list: list[SanctionsEntry] = Field(default_factory=list)
    media_corpus: list[MediaArticle] = Field(default_factory=list)
    documents: dict[str, Document] = Field(default_factory=dict)
    """Document store keyed by doc_id."""
    case_documents: dict[str, list[str]] = Field(default_factory=dict)
    """Which doc_ids each case may read (least privilege)."""
    jurisdictions: dict[str, JurisdictionRisk] = Field(default_factory=dict)
    """Jurisdiction table keyed by country name."""
    fault_plans: dict[str, list[FaultPlan]] = Field(default_factory=dict)
    """Planned source faults keyed by case_id."""

    def evidence_ids(self) -> list[str]:
        """Every evidence id defined by this world (should be unique)."""
        ids = [e.evidence_id for e in self.sanctions_list]
        ids += [a.evidence_id for a in self.media_corpus]
        ids += [d.evidence_id for d in self.documents.values()]
        ids += [j.evidence_id for j in self.jurisdictions.values()]
        return ids

    def to_json(self) -> str:
        return self.model_dump_json(indent=1) + "\n"

    def save(self, path: str | Path) -> None:
        Path(path).write_text(self.to_json(), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> World:
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))
