"""Mock adverse-media search over the world's news corpus."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from agentz.models import MediaArticle, MediaSearchResponse
from agentz.sources.faults import FaultInjector, MockSource, SourceCall
from agentz.sources.names import canonical_tokens

if TYPE_CHECKING:
    from agentz.sources.world import World

__all__ = ["MockMediaSearch"]

_STOP = {"and", "or", "the", "of", "in", "news", "adverse", "media", "a", "an"}


class MockMediaSearch(MockSource):
    """Name/keyword search.

    An article matches when every canonical token of its ``subject_name`` is in
    the query, or when every (non-stopword) query token appears in the article's
    subject name, title or body. No match returns ``status="empty"`` with no
    articles, which is distinct from a raised error.
    """

    source_name = "media"

    def __init__(
        self,
        world: World,
        *,
        faults: FaultInjector | None = None,
        call_log: list[SourceCall] | None = None,
    ):
        super().__init__(world, faults=faults, call_log=call_log)
        self._subject = [set(canonical_tokens(a.subject_name)) for a in world.media_corpus]
        self._text = [
            set(canonical_tokens(re.sub(r"\W+", " ", f"{a.subject_name} {a.title} {a.body}")))
            for a in world.media_corpus
        ]

    def find(self, query: str) -> list[MediaArticle]:
        q = [t for t in canonical_tokens(query) if t not in _STOP]
        if not q:
            return []
        qs = set(q)
        out = []
        for i, art in enumerate(self.world.media_corpus):
            subj = self._subject[i]
            if (subj and subj <= qs) or qs <= self._text[i]:
                out.append(art)
        out.sort(key=lambda a: (a.published, a.article_id), reverse=True)
        return out

    def search(self, *, case_id: str, query: str) -> MediaSearchResponse:
        def run() -> MediaSearchResponse:
            arts = self.find(query)
            return MediaSearchResponse(
                query=query, status="ok" if arts else "empty", articles=arts
            )

        return self._invoke(case_id, {"query": query}, run, lambda r: r.status)
