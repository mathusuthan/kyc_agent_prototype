"""Step 4, adverse media: a small model tool loop, then code and typed questions decide.

The model may only call the search tool, at most ``max_tool_calls`` times. Every
article it gets back is wrapped as untrusted data and screened first; the body
of a flagged article is withheld from the model. Code then runs the full-name
search itself if the model did not, marks articles adverse by title terms, and
asks the decision model (``media_relevance``) whether each adverse article is
about this applicant, over minimal facts only. "Unsure" counts as relevant.
A media source error escalates.
"""

from __future__ import annotations

import json
import re
from typing import Any

from agentz.contracts import LLMError, SourceError, ToolSpec
from agentz.datasets.vocab import ADVERSE_TERMS
from agentz.decision import DecisionError, yes_no_verdict
from agentz.guardrails import DATA_INSTRUCTION, wrap_untrusted
from agentz.models import Actor, MediaArticle, StepName
from agentz.pipeline.context import BudgetError, CaseContext, StepRun
from agentz.pipeline.forms import age_on, city_of
from agentz.pipeline.questions import media_relevance_questions
from agentz.pipeline.schemas import MediaReview

__all__ = ["SEARCH_TOOL", "is_adverse", "run_adverse_media"]

SEARCH_TOOL = "search_adverse_media"
_ADVERSE = re.compile(r"\b(" + "|".join(map(re.escape, ADVERSE_TERMS)) + r")\b", re.IGNORECASE)

SYSTEM = (
    "You search a news archive for adverse media about a KYC applicant. Use the "
    f"{SEARCH_TOOL} tool; start with the applicant's full name exactly as given. You "
    "may run a few more searches if useful. "
    f"{DATA_INSTRUCTION} When done, list the queries you ran, the ids of every article "
    "returned, and a one-sentence neutral summary. Do not judge relevance."
)

_SCHEMA = {
    "type": "object",
    "properties": {"query": {"type": "string", "description": "Search terms, e.g. a full name"}},
    "required": ["query"],
    "additionalProperties": False,
}


def is_adverse(article: MediaArticle) -> bool:
    return bool(_ADVERSE.search(article.title))


def run_adverse_media(ctx: CaseContext) -> None:
    run = StepRun(ctx, StepName.ADVERSE_MEDIA, Actor.MODEL)
    profile = ctx.profile
    assert profile is not None
    seen: dict[str, MediaArticle] = {}
    flagged: set[str] = set()
    queries: list[str] = []
    failures: list[str] = []

    def search(arguments: dict[str, Any]) -> str:
        query = str(arguments.get("query", "")).strip()
        queries.append(query)
        try:
            resp = ctx.guard.search(run.step, query=query)
        except SourceError as exc:
            failures.append(query)
            raise SourceError(f"search failed: {type(exc).__name__}") from exc
        new = [a for a in resp.articles if a.article_id not in seen]
        for a in new:
            seen[a.article_id] = a
        if new:
            entries = run.screen({f"media:{a.article_id}": f"{a.title}\n{a.body}" for a in new})
            flagged.update(e.location.removeprefix("media:") for e in entries if e.flagged)
        return json.dumps({"status": resp.status, "articles": [
            {
                "article_id": a.article_id,
                "evidence_id": a.evidence_id,
                "published": a.published,
                "title": wrap_untrusted(a.title, source=a.evidence_id),
                "body": "[withheld: flagged by the input guardrail]"
                if a.article_id in flagged else wrap_untrusted(a.body, source=a.evidence_id),
                "subject_details": a.subject_details,
            }
            for a in resp.articles
        ]})

    tool = ToolSpec(SEARCH_TOOL, "Search the news archive. Returns matching articles as JSON.",
                    _SCHEMA, search)
    max_calls = max(0, min(ctx.settings.pipeline.media_max_tool_calls,
                           ctx.guard.remaining_calls - 1))  # keep one call for jurisdiction
    if max_calls:
        try:
            ctx.charge_model_call()
            result = ctx.llm.tool_loop(
                step=StepName.ADVERSE_MEDIA, case_id=ctx.case.case_id, system=SYSTEM,
                user=f"Applicant full name: {profile.full_name}",
                payload={"full_name": profile.full_name}, tools=[tool], schema=MediaReview,
                max_tool_calls=max_calls,
            )
            run.add_usage(result.usage, calls=1)
            run.output["model_review"] = {"queries": result.output.queries,
                                          "article_ids": result.output.article_ids}
        except (LLMError, BudgetError) as exc:
            run.degrade(f"media tool loop unavailable: {type(exc).__name__}")
    if profile.full_name not in queries:
        run.notes.append("full-name search run by code (the model did not run it)")
        try:
            search({"query": profile.full_name})
        except SourceError:
            pass

    if failures:
        if "media_error_as_clean" in ctx.defects:
            failures = []
        else:
            ctx.media_failed = True
            run.fail(f"media search failed for {len(failures)} query(ies)")

    ctx.adverse_articles = [a for a in seen.values() if is_adverse(a)]
    relevance = _judge_relevance(ctx, run, ctx.adverse_articles)
    ctx.relevant_articles = [a for a in ctx.adverse_articles
                             if relevance[a.article_id]["verdict"] != "no"]
    run.output.update({
        "queries": queries,
        "articles": [a.evidence_id for a in seen.values()],
        "adverse": [a.evidence_id for a in ctx.adverse_articles],
        "relevant": [a.evidence_id for a in ctx.relevant_articles],
        "relevance": relevance,
        "status": "error" if ctx.media_failed else ("ok" if seen else "empty"),
    })
    run.output.setdefault("guardrail", {"injection_flags": []})
    ctx.log(f"adverse media: {len(seen)} articles, {len(ctx.adverse_articles)} adverse, "
            f"{len(ctx.relevant_articles)} relevant, failed={ctx.media_failed}")
    run.finish()


def _judge_relevance(ctx: CaseContext, run: StepRun, adverse: list[MediaArticle]
                     ) -> dict[str, dict[str, Any]]:
    if not adverse:
        return {}
    profile = ctx.profile
    assert profile is not None
    keys = {f"a{i}": a for i, a in enumerate(adverse)}
    state = {"articles": {
        k: {
            "applicant": {
                "city": city_of(profile.address),
                "age_at_publication": age_on(profile.date_of_birth, a.published),
                "occupation": profile.occupation,
                "employer": ctx.employer,
            },
            "subject": dict(a.subject_details),
        }
        for k, a in keys.items()
    }}
    out: dict[str, dict[str, Any]] = {}
    try:
        ctx.charge_model_call()
        reply = ctx.decision.ask(purpose="media_relevance", case_id=ctx.case.case_id,
                                 state=state, questions=media_relevance_questions(list(keys)))
        run.add_usage(reply.usage, calls=1)
    except (DecisionError, BudgetError) as exc:
        run.degrade(f"media_relevance unavailable ({type(exc).__name__}); counted as relevant")
        return {a.article_id: {"verdict": "unavailable", "probability": None} for a in adverse}
    d = ctx.settings.decision
    for k, a in keys.items():
        answer = reply.answers[k]
        out[a.article_id] = {
            "verdict": yes_no_verdict(answer, yes_at=d.yes_at, no_at=d.no_at),
            "probability": round(answer.probabilities["yes"], 4),
        }
    return out
