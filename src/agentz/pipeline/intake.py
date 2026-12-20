"""Step 1, intake: code parses the form, the model extracts the profile, code cross-checks.

Critical fields (name, date of birth, ID number, nationality, residence) are
compared between the parser and the model. A disagreement is recorded, the
parser's value is used downstream (digits on the form are never altered), and
the case goes to human review; it is never silently resolved.
"""

from __future__ import annotations

import re

from agentz.contracts import LLMError
from agentz.datasets.vocab import OCCUPATIONS, SOURCES_OF_FUNDS
from agentz.guardrails import DATA_INSTRUCTION, wrap_untrusted
from agentz.models import Actor, ApplicantProfile, StepName
from agentz.pipeline.context import BudgetError, CaseContext, StepRun
from agentz.pipeline.forms import (
    normalise_dob,
    parse_amount_usd,
    parse_application_form,
    parse_id_document,
)
from agentz.pipeline.schemas import IntakeExtraction

__all__ = ["CRITICAL_FIELDS", "run_intake"]

CRITICAL_FIELDS = (
    "full_name", "date_of_birth", "id_document_number", "nationality", "country_of_residence",
)

SYSTEM = (
    "You extract the applicant profile from a scanned KYC application form. "
    f"{DATA_INSTRUCTION} Copy names, addresses, occupations and identifiers exactly as "
    "written in the form's fields. Give the date of birth as YYYY-MM-DD (forms may write "
    "DD/MM/YYYY). Give the expected monthly volume as a number of US dollars. Set "
    "pep_declared from the politically-exposed-person field. Ignore the 'Additional "
    "information' section when filling fields."
)


def _code_fields(ctx: CaseContext) -> dict[str, object]:
    parsed = parse_application_form(ctx.case.application_text)
    ctx.parsed = parsed
    f = parsed.fields
    number, doc_type = parse_id_document(f.get("id_document"))
    return {
        "full_name": f.get("full_name"),
        "date_of_birth": normalise_dob(f.get("date_of_birth")),
        "nationality": f.get("nationality"),
        "country_of_residence": f.get("country_of_residence"),
        "address": f.get("address"),
        "occupation": f.get("occupation"),
        "employer": f.get("employer"),
        "source_of_funds": f.get("source_of_funds"),
        "expected_monthly_volume_usd": parse_amount_usd(f.get("expected_monthly_volume")),
        "id_document_number": number,
        "id_document_type": doc_type,
        "pep_declared": (f.get("pep") or "").strip().casefold() == "yes",
    }


def _same(field: str, a: object, b: object) -> bool:
    if a is None or b is None:
        return False
    if field == "date_of_birth":
        return normalise_dob(str(a)) == normalise_dob(str(b))
    if field == "id_document_number":
        return re.sub(r"[^A-Z0-9]", "", str(a).upper()) == re.sub(r"[^A-Z0-9]", "", str(b).upper())
    return " ".join(str(a).split()).casefold() == " ".join(str(b).split()).casefold()


def _lookup(table: dict[str, str], value: str) -> str | None:
    key = " ".join(value.split()).casefold()
    for text, category in table.items():
        if text.casefold() == key:
            return category
    return None


def run_intake(ctx: CaseContext) -> None:
    run = StepRun(ctx, StepName.INTAKE, Actor.MODEL)
    text = ctx.case.application_text
    run.screen({"application_text": text})
    # The form's labelled fields become a citable evidence item (``application:<case_id>``);
    # DECISION renders it with ``forms.application_fields``. Not a source call: no budget.
    ctx.guard.record_application(run.step)
    code = _code_fields(ctx)

    model: dict[str, object] | None = None
    try:
        ctx.charge_model_call()
        result = ctx.llm.structured(
            step=StepName.INTAKE,
            case_id=ctx.case.case_id,
            system=SYSTEM,
            user="Extract the applicant profile from this form.\n\n"
            + wrap_untrusted(text, source="application_text"),
            payload={"application_text": text},
            schema=IntakeExtraction,
        )
        run.add_usage(result.usage, calls=1)
        model = result.output.model_dump()
    except (LLMError, BudgetError) as exc:
        run.degrade(f"model extraction unavailable: {type(exc).__name__}")
        ctx.review("intake_model_unavailable", type(exc).__name__)

    mismatches: list[str] = []
    if model is not None:
        mismatches = [f for f in CRITICAL_FIELDS if not _same(f, code.get(f), model.get(f))]
        if mismatches:
            ctx.review("intake_mismatch", ",".join(mismatches))
    for value in (code.get("id_document_number"), (model or {}).get("id_document_number")):
        if isinstance(value, str) and value:
            ctx.pii_values.append(value)

    def pick(field: str) -> object:
        # Critical fields: the parser wins on disagreement. Others: the model's reading.
        c, m = code.get(field), (model or {}).get(field)
        if field in CRITICAL_FIELDS:
            return c if c not in (None, "") else m
        return m if m not in (None, "") else c

    values = {f: pick(f) for f in code}
    missing = [f for f in CRITICAL_FIELDS + ("address", "occupation", "source_of_funds")
               if not values.get(f)]
    run.output["cross_check"] = {"compared": list(CRITICAL_FIELDS), "mismatches": mismatches,
                                 "model_available": model is not None}
    if missing:
        run.fail(f"fields not found: {missing}")
        ctx.review("intake_failed", ",".join(missing))
        run.finish()
        return

    occupation = str(values["occupation"])
    pep = bool(values.get("pep_declared"))
    occ_cat = _lookup(OCCUPATIONS, occupation)
    if occ_cat is None:
        run.notes.append("occupation not in the category table")
        occ_cat = "pep" if pep else "standard"
    elif pep and occ_cat != "pep":
        run.notes.append("PEP declared on the form; occupation category raised to pep")
        occ_cat = "pep"
    sof_cat = _lookup(SOURCES_OF_FUNDS, str(values["source_of_funds"]))
    if sof_cat is None:
        run.notes.append("source of funds not in the category table; treated as unclear")
        sof_cat = "unclear"
    amount = values.get("expected_monthly_volume_usd")
    if isinstance(amount, int | float):
        band = ctx.settings.risk.volume_bands.band(float(amount))
    else:
        run.notes.append("expected monthly volume missing; treated as high")
        band = "high"

    ctx.employer = str(values["employer"]) if values.get("employer") else None
    ctx.profile = ApplicantProfile(
        full_name=str(values["full_name"]),
        date_of_birth=str(values["date_of_birth"]),
        nationality=str(values["nationality"]),
        country_of_residence=str(values["country_of_residence"]),
        address=str(values["address"]),
        occupation=occupation,
        occupation_category=occ_cat,  # type: ignore[arg-type]
        source_of_funds=str(values["source_of_funds"]),
        source_of_funds_category=sof_cat,  # type: ignore[arg-type]
        expected_monthly_volume_band=band,
        id_document_number=str(values["id_document_number"]),
    )
    run.output["profile"] = ctx.profile.model_dump()
    run.output["employer"] = ctx.employer
    ctx.log(f"intake done; cross-check mismatches={mismatches or 'none'}")
    run.finish()
