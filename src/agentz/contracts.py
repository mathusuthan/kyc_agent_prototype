"""Interfaces between the agent, its source systems, the model client and the evals."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel

from agentz.models import (
    CaseInput,
    CaseResult,
    Document,
    JurisdictionRisk,
    MediaSearchResponse,
    ModelUsage,
    SanctionsResponse,
    StepName,
    ToolCall,
)

if TYPE_CHECKING:
    from agentz.sources.faults import SourceCall

__all__ = [
    "AdverseMediaSource",
    "DocumentSource",
    "JurisdictionSource",
    "KycAgent",
    "LLMClient",
    "LLMError",
    "LLMInvalidOutput",
    "LLMRefusal",
    "LLMResult",
    "SanctionsSource",
    "SourceError",
    "SourceMalformed",
    "SourceNotFound",
    "SourceTimeout",
    "SourceUnavailable",
    "Sources",
    "T",
    "ToolSpec",
]

T = TypeVar("T", bound=BaseModel)
"""Schema type variable (the Protocol methods below use PEP 695 generics)."""


# ----------------------------------------------------------------------- exceptions


class SourceError(Exception):
    """Base class for source-system failures. Raised as-is for a generic error."""


class SourceTimeout(SourceError):
    """The source did not answer in time. Retryable."""


class SourceUnavailable(SourceError):
    """The source is down (outage). Retryable, but may be permanent."""


class SourceMalformed(SourceError):
    """The source answered with something that could not be parsed."""


class SourceNotFound(SourceError):
    """The requested record does not exist or is not visible to this case."""


class LLMError(Exception):
    """The model call failed (API error, budget exhausted, invalid output)."""

    usage: ModelUsage | None = None
    """Set when the model answered (and the call was billed) before the answer was rejected."""


class LLMRefusal(LLMError):
    """The model refused to answer."""


class LLMInvalidOutput(LLMError):
    """The model answered, but the answer is unusable: truncated at ``max_tokens``, no
    output text, or not valid against the requested schema. The call was billed."""


# ------------------------------------------------------------------------ the agent


@runtime_checkable
class KycAgent(Protocol):
    def run(self, case: CaseInput) -> CaseResult: ...


# ------------------------------------------------------------------------- sources


@runtime_checkable
class SanctionsSource(Protocol):
    def screen(
        self, *, case_id: str, name: str, date_of_birth: str | None, country: str | None
    ) -> SanctionsResponse: ...


@runtime_checkable
class AdverseMediaSource(Protocol):
    def search(self, *, case_id: str, query: str) -> MediaSearchResponse: ...


@runtime_checkable
class DocumentSource(Protocol):
    def get(self, *, case_id: str, doc_id: str) -> Document: ...


@runtime_checkable
class JurisdictionSource(Protocol):
    def risk(self, *, case_id: str, country: str) -> JurisdictionRisk: ...


@dataclass
class Sources:
    """The four source systems the pipeline may call, plus their shared call log."""

    sanctions: SanctionsSource
    media: AdverseMediaSource
    documents: DocumentSource
    jurisdiction: JurisdictionSource
    call_log: list[SourceCall] = field(default_factory=list)
    """Chronological log of every source call (mock sources append here)."""


# ---------------------------------------------------------------------- model client


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], str]


@dataclass(frozen=True)
class LLMResult[T: BaseModel]:
    output: T
    usage: ModelUsage
    tool_calls: list[ToolCall] = field(default_factory=list)
    refused: bool = False


@runtime_checkable
class LLMClient(Protocol):
    """Model access. ``payload`` is the structured data the prompt was rendered from.

    A deterministic offline stub reads ``payload`` instead of parsing prose.
    ``payload`` must never include label data.
    """

    def structured[S: BaseModel](
        self,
        *,
        step: StepName,
        case_id: str,
        system: str,
        user: str,
        payload: dict[str, Any],
        schema: type[S],
    ) -> LLMResult[S]: ...

    def tool_loop[S: BaseModel](
        self,
        *,
        step: StepName,
        case_id: str,
        system: str,
        user: str,
        payload: dict[str, Any],
        tools: list[ToolSpec],
        schema: type[S],
        max_tool_calls: int,
    ) -> LLMResult[S]: ...
