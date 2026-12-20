"""How a paid agent or judge reaches its model: live calls, batch record-and-replay, or
(``ReplayModels``) a read-only replay of a finished batch run.

The registry's makers receive a ``ModelAccess`` and never build a vendor client
themselves, so the CLI decides (after the ``--paid`` gate) whether calls go to
the Messages API directly or through the Message Batches API.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal, Protocol

from agentz.config import Settings
from agentz.contracts import LLMClient
from agentz.decision import DecisionModel
from agentz.llm.anthropic_llm import AnthropicLLM, RunBudget
from agentz.llm.batch import BatchLLM, BatchStore, CachedDecision

__all__ = ["BatchModels", "LiveModels", "Mode", "ModelAccess", "ReplayModels"]

Mode = Literal["live", "batch"]


class ModelAccess(Protocol):
    mode: Mode

    def llm(self, *, model: str, namespace: str) -> LLMClient:
        """One client per namespace ("agent", "judge-claude", ...), shared by every case."""
        ...

    def wrap_decision(self, make: Callable[[], DecisionModel], *, namespace: str
                      ) -> DecisionModel:
        """A non-batch backend (Jev) built by ``make``. Batch mode records its answers so a
        replay never pays twice; a read-only replay never calls ``make``."""
        ...


class LiveModels:
    """Live Messages API calls. Every client shares one per-run cost cap."""

    mode: Mode = "live"

    def __init__(self, settings: Settings, *, client: Any | None = None,
                 cap_usd: float | None = None):
        """``cap_usd``: what is left of the run's cap (default: the whole per-run cap); a
        batch run's live latency sample gets the cap less what the batch rounds spent."""
        self._settings = settings
        self._client = client
        self.budget = RunBudget(settings.budgets.per_run_max_cost_usd if cap_usd is None
                                else cap_usd)
        self._llms: dict[str, AnthropicLLM] = {}

    def llm(self, *, model: str, namespace: str) -> LLMClient:
        if namespace not in self._llms:
            self._llms[namespace] = AnthropicLLM.from_settings(
                self._settings, client=self._client, model=model, run_budget=self.budget)
        return self._llms[namespace]

    def wrap_decision(self, make: Callable[[], DecisionModel], *, namespace: str
                      ) -> DecisionModel:
        return make()


class BatchModels:
    """Batch record-and-replay (``agentz.llm.batch``). One ``BatchLLM`` per namespace."""

    mode: Mode = "batch"

    def __init__(self, settings: Settings, store: BatchStore):
        self._settings = settings
        self.store = store
        self._llms: dict[str, BatchLLM] = {}

    def llm(self, *, model: str, namespace: str) -> LLMClient:
        if namespace not in self._llms:
            self._llms[namespace] = BatchLLM(self._settings, self.store, namespace=namespace,
                                             model=model)
        return self._llms[namespace]

    def wrap_decision(self, make: Callable[[], DecisionModel], *, namespace: str
                      ) -> DecisionModel:
        return CachedDecision(make(), self.store.root / "decisions" / namespace,
                              reuse=self.store.reuse, namespace=namespace)


class ReplayModels:
    """Read-only replay of a finished batch run (``agentz eval report``). Every answer
    comes from the run's stored batch results and cached decisions; no vendor client is
    built, and a missing answer raises ``MissingAnswer``."""

    mode: Mode = "batch"

    def __init__(self, settings: Settings, store: BatchStore):
        if not store.read_only:
            raise ValueError("ReplayModels needs a read-only BatchStore")
        self._settings = settings
        self.store = store
        self._llms: dict[str, BatchLLM] = {}

    def llm(self, *, model: str, namespace: str) -> LLMClient:
        if namespace not in self._llms:
            self._llms[namespace] = BatchLLM(self._settings, self.store, namespace=namespace,
                                             model=model)
        return self._llms[namespace]

    def wrap_decision(self, make: Callable[[], DecisionModel], *, namespace: str
                      ) -> DecisionModel:
        return CachedDecision(None, self.store.root / "decisions" / namespace)
