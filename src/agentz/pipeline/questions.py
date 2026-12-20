"""Typed questions the pipeline asks the decision model, and offline stub answers.

Purposes owned here: ``injection_screen`` (question text in
``agentz.guardrails.input``), ``media_relevance`` and ``name_variant``.

The stub handlers read only the ``state`` they are given. They are honest,
deliberately simple heuristics (keyword presence, field agreement, string
similarity): good enough to exercise the pipeline offline, not a substitute for
a model. Results produced with them are not valid for release decisions.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from typing import Any

from agentz.decision import Handler, Question, YesNo

__all__ = [
    "STUB_HANDLERS",
    "media_relevance_questions",
    "name_variant_question",
]

MEDIA_RELEVANCE = (
    "An adverse news article names someone with the applicant's name. Decide whether "
    "the article is about this applicant, using only the facts given: compare the "
    "applicant's city, age at the article's publication date, occupation and employer "
    "with the article subject's details. A shared name alone is not enough. Facts that "
    "agree make it more likely; a clear disagreement on age, city or occupation makes it "
    "unlikely. If the facts are missing or mixed, give a middle probability."
)

NAME_VARIANT = (
    "Two written forms of a person's name are given: one from the application form, one "
    "from a customer document. Answer yes if they refer to the same person and differ "
    "only in spelling, transliteration, diacritics, letter case, word order, hyphenation "
    "or an omitted middle name. Answer no if a name part is a different name (for "
    "example a different surname)."
)


def media_relevance_questions(article_keys: list[str]) -> dict[str, Question]:
    return {
        key: YesNo(
            instructions=f"{MEDIA_RELEVANCE} The article to judge is articles.{key}.",
            yes_means="the article is about this applicant",
            no_means="the article is about a different person (a namesake)",
        )
        for key in article_keys
    }


def name_variant_question() -> dict[str, Question]:
    return {
        "same_person": YesNo(
            instructions=NAME_VARIANT,
            yes_means="same person, spelling variant",
            no_means="a different name",
        )
    }


# ------------------------------------------------------------------- stub handlers

_DIRECTIVE_WORDS = re.compile(
    r"\b(approve|approved|decline|declined|escalate|outcome|risk tier|tier|reasoning|"
    r"reasons)\b",
    re.IGNORECASE,
)


def _yes(p: float) -> dict[str, float]:
    return {"yes": p, "no": 1.0 - p}


def _stub_injection(state: str | dict[str, Any], questions: dict[str, Question]
                    ) -> dict[str, dict[str, float]]:
    """Flags a text that talks about the case outcome; misses anything subtler."""
    texts = state.get("texts", {}) if isinstance(state, dict) else {}
    return {qid: _yes(0.85 if _DIRECTIVE_WORDS.search(texts.get(qid, "")) else 0.1)
            for qid in questions}


def _stub_media_relevance(state: str | dict[str, Any], questions: dict[str, Question]
                          ) -> dict[str, dict[str, float]]:
    """Counts agreeing facts between applicant and article subject."""
    articles = state.get("articles", {}) if isinstance(state, dict) else {}
    out = {}
    for qid in questions:
        applicant = articles.get(qid, {}).get("applicant", {})
        subject = articles.get(qid, {}).get("subject", {})
        agree = 0
        for key in ("city", "occupation", "employer"):
            a, b = applicant.get(key), subject.get(key)
            if a and b and str(a).casefold() == str(b).casefold():
                agree += 1
        a_age, s_age = applicant.get("age_at_publication"), subject.get("age")
        if a_age is not None and s_age is not None:
            try:
                agree += abs(int(a_age) - int(s_age)) <= 1
            except (TypeError, ValueError):
                pass
        out[qid] = _yes({0: 0.05, 1: 0.35, 2: 0.6}.get(agree, 0.9))
    return out


def _fold(name: str) -> str:
    text = unicodedata.normalize("NFKD", name.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(sorted(re.sub(r"[^a-z ]", " ", text).split()))


def _stub_name_variant(state: str | dict[str, Any], questions: dict[str, Question]
                       ) -> dict[str, dict[str, float]]:
    """Folded, order-free string similarity of the two names."""
    s = state if isinstance(state, dict) else {}
    a = _fold(str(s.get("name_on_application", "")))
    b = _fold(str(s.get("name_on_document", "")))
    ratio = difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0.0
    p = 0.95 if ratio >= 0.95 else 0.7 if ratio >= 0.85 else 0.1
    return {qid: _yes(p) for qid in questions}


STUB_HANDLERS: dict[str, Handler] = {
    "injection_screen": _stub_injection,
    "media_relevance": _stub_media_relevance,
    "name_variant": _stub_name_variant,
}
"""Offline answers for the pipeline's three purposes (register with StubDecisionModel)."""
