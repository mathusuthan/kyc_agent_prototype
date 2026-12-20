"""Mock document store (OCR vendor output)."""

from __future__ import annotations

from agentz.contracts import SourceNotFound
from agentz.models import Document
from agentz.sources.faults import MockSource

__all__ = ["MockDocumentStore"]


class MockDocumentStore(MockSource):
    """Returns a document only if it belongs to the requesting case."""

    source_name = "documents"

    def get(self, *, case_id: str, doc_id: str) -> Document:
        def run() -> Document:
            if doc_id not in self.world.case_documents.get(case_id, []):
                raise SourceNotFound(f"document {doc_id!r} not found for case {case_id!r}")
            return self.world.documents[doc_id]

        return self._invoke(case_id, {"doc_id": doc_id}, run)
