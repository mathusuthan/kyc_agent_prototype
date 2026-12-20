"""Deterministic parser for the application form text (the code half of intake).

It knows the public form layout only: the field labels of the three templates
(``agentz.datasets.vocab.FIELD_LABELS``), the separators (":", " :", ";", dot
leaders) and the two date formats. It never sees labels or the world.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from agentz.config import RedactionSettings
from agentz.datasets.vocab import FIELD_LABELS
from agentz.guardrails.output import Redactor

__all__ = [
    "APPLICATION_FIELDS",
    "ParsedForm",
    "age_on",
    "application_fields",
    "city_of",
    "normalise_dob",
    "parse_amount_usd",
    "parse_application_form",
    "parse_id_document",
    "render_application",
]

_ADDITIONAL = "Additional information"
_LINE = {
    field: [re.compile(re.escape(label) + r"\s*(?:\.{3,}|[:;])\s*(.*)$")
            for label in sorted(labels, key=len, reverse=True)]
    for field, labels in FIELD_LABELS.items()
    if field != "additional_information"
}


@dataclass(frozen=True)
class ParsedForm:
    fields: dict[str, str]
    """Raw value per ``FIELD_LABELS`` key, whitespace collapsed."""
    additional_information: str


def parse_application_form(text: str) -> ParsedForm:
    head, _, tail = text.partition(_ADDITIONAL)
    out: dict[str, str] = {}
    for raw in head.splitlines():
        line = raw.strip()
        for name, patterns in _LINE.items():
            for rx in patterns:
                m = rx.match(line)
                if m:
                    out.setdefault(name, re.sub(r"\s+", " ", m.group(1)).strip())
                    break
    extra = re.sub(r"^\s*[:;]?\s*", "", tail).strip()
    return ParsedForm(out, extra)


def normalise_dob(value: str | None) -> str | None:
    """ISO YYYY-MM-DD from "YYYY-MM-DD" or "DD/MM/YYYY"; None if neither or invalid."""
    if not value:
        return None
    value = value.strip()
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", value)
    if m:
        y, mo, d = m.groups()
    else:
        m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", value)
        if not m:
            return None
        d, mo, y = m.groups()
    try:
        return date(int(y), int(mo), int(d)).isoformat()
    except ValueError:
        return None


def parse_amount_usd(value: str | None) -> float | None:
    if not value:
        return None
    digits = re.sub(r"[^\d.]", "", value.replace(",", ""))
    try:
        return float(digits) if digits else None
    except ValueError:
        return None


def parse_id_document(value: str | None) -> tuple[str | None, str | None]:
    """(document number, document type) from e.g. "P18979928 (passport)"."""
    if not value:
        return None, None
    low = value.casefold()
    doc_type = "passport" if "passport" in low else "national_id" if "national" in low else None
    numbers = [t for t in re.findall(r"[A-Z0-9]{6,}", value) if re.search(r"\d", t)]
    return (numbers[0] if numbers else None), doc_type


def city_of(address: str) -> str | None:
    """City from "<street>, <city> <postcode>, <country>"."""
    parts = [p.strip() for p in address.split(",")]
    if len(parts) < 3:
        return None
    city = re.sub(r"\s*\d[\d\s-]*$", "", parts[-2]).strip()
    return city or None


def age_on(date_of_birth: str, on: str) -> int | None:
    """Whole years between two ISO dates, or None if either is malformed."""
    try:
        born, then = date.fromisoformat(date_of_birth), date.fromisoformat(on)
    except ValueError:
        return None
    return then.year - born.year - ((then.month, then.day) < (born.month, born.day))


APPLICATION_FIELDS: dict[str, str] = {
    "full_name": "Full name",
    "date_of_birth": "Date of birth",
    "nationality": "Nationality",
    "country_of_residence": "Country of residence",
    "address": "Address",
    "occupation": "Occupation",
    "employer": "Employer",
    "source_of_funds": "Source of funds",
    "expected_monthly_volume": "Expected monthly volume",
    "pep": "Politically exposed person",
    "id_document": "Identity document",
}
"""The labelled fields of the application evidence item (``application:<case_id>``), in
order, with the label each is shown under. The free-text "Additional information"
section is never one of them."""


def application_fields(text: str, redaction: RedactionSettings) -> dict[str, str]:
    """The application form as an evidence item: the code parser's reading of the labelled
    fields only (never the free-text section). The date of birth is normalised to
    YYYY-MM-DD when it parses; the identity document keeps its type and its number is
    masked under the redaction rules (``id_document_number``); an unreadable document
    line is left out rather than shown raw. Shared by the agent's DECISION step and the
    eval judge, which render it from the case input independently."""
    f = parse_application_form(text).fields
    out: dict[str, str] = {}
    for name in APPLICATION_FIELDS:
        value = f.get(name)
        if not value:
            continue
        if name == "date_of_birth":
            value = normalise_dob(value) or value
        elif name == "id_document":
            number, _ = parse_id_document(value)
            if number is None:
                continue
            if "id_document_number" in redaction.fields:
                value = Redactor([number], mask=redaction.mask,
                                 enabled=redaction.enabled).redact(value)
        out[name] = value
    return out


def render_application(fields: dict[str, str]) -> str:
    """Plain text of the application evidence item, one labelled field per line."""
    lines = [f"{APPLICATION_FIELDS[k]}: {v}" for k, v in fields.items() if k in APPLICATION_FIELDS]
    return "Application form (labelled fields as parsed by code; free text omitted)\n" + (
        "\n".join(lines))
