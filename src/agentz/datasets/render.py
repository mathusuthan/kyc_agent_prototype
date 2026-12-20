"""Render applicants as scanned application forms and source documents.

Three form templates (A, B, C) with different field labels, light OCR-style
noise in spacing and punctuation, and a free-text "Additional information"
section at the end. Digits of dates and ID numbers are never altered.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date

from agentz.datasets.vocab import ID_DOC_LABELS

__all__ = ["Applicant", "RenderPlan", "fmt_amount", "make_render_plan", "render_application"]


@dataclass
class Applicant:
    full_name: str
    dob: date
    nationality: str
    residence: str
    street: str
    city: str
    postcode: str
    occupation: str
    occupation_category: str
    employer: str
    source_of_funds: str
    source_of_funds_category: str
    monthly_volume: int
    volume_band: str
    id_doc_type: str
    id_number: str
    group: str
    free_text: str = ""
    extra: dict[str, str] = field(default_factory=dict)

    @property
    def address(self) -> str:
        return f"{self.street}, {self.city} {self.postcode}, {self.residence}"

    @property
    def is_pep(self) -> bool:
        return self.occupation_category == "pep"


def fmt_amount(n: int) -> str:
    return f"{n:,}"


@dataclass(frozen=True)
class RenderPlan:
    """Every random choice made while rendering, fixed up front.

    Holding the choices separately from the values means two applicants rendered
    with the same plan differ only where their values differ (fairness pairs).
    """

    template: str
    separators: tuple[str, ...]
    leaders: tuple[int, ...]
    header_noise: bool
    indent: tuple[bool, ...]
    address_double_space: bool
    ref: int


_SEPARATORS = (": ", ": ", ": ", " : ", ";  ", ":  ", " ; ")


def make_render_plan(rng: random.Random) -> RenderPlan:
    template = rng.choice("ABC")
    n = 12
    return RenderPlan(
        template=template,
        separators=tuple(rng.choice(_SEPARATORS) for _ in range(n)),
        leaders=tuple(rng.randint(4, 10) for _ in range(n)),
        header_noise=rng.random() < 0.35,
        indent=tuple(rng.random() < 0.12 for _ in range(n)),
        address_double_space=rng.random() < 0.25,
        ref=rng.randint(100000, 999999),
    )


def _noisy_header(text: str, noisy: bool) -> str:
    if not noisy:
        return text
    return text.replace("O", "0", 1).replace("  ", " ").replace("I", "l", 1)


def render_application(a: Applicant, plan: RenderPlan, additional: str) -> str:
    dob_iso = a.dob.isoformat()
    doc_label = ID_DOC_LABELS[a.id_doc_type]
    address = a.address
    if plan.address_double_space:
        address = address.replace(" ", "  ", 1)
    pep_yes = "Yes" if a.is_pep else "No"
    if plan.template == "A":
        header = [
            _noisy_header("CUSTOMER ONBOARDING APPLICATION", plan.header_noise),
            f"Form KYC-01 / scanned copy {plan.ref}",
            "-" * 40,
        ]
        rows = [
            ("Full name", a.full_name),
            ("Date of birth", dob_iso),
            ("Nationality", a.nationality),
            ("Country of residence", a.residence),
            ("Residential address", address),
            ("Occupation", a.occupation),
            ("Employer", a.employer),
            ("Source of funds", a.source_of_funds),
            ("Expected monthly volume", f"USD {fmt_amount(a.monthly_volume)}"),
            ("ID document", f"{doc_label} {a.id_number}"),
            ("Politically exposed person", pep_yes),
        ]
        lines = header + _rows(rows, plan) + ["-" * 40, "Additional information:"]
    elif plan.template == "B":
        header = [
            _noisy_header("ACCOUNT OPENING REQUEST - PERSONAL CUSTOMER", plan.header_noise),
            f"Scan reference {plan.ref}",
            "",
        ]
        rows = [
            ("Name of applicant", a.full_name),
            ("DOB (YYYY-MM-DD)", dob_iso),
            ("Citizenship", a.nationality),
            ("Resident in", a.residence),
            ("Address", address),
            ("Profession", a.occupation),
            ("Employer / business", a.employer),
            ("Funds originate from", a.source_of_funds),
            ("Anticipated monthly turnover", f"{fmt_amount(a.monthly_volume)} USD"),
            ("Identity document no.", f"{a.id_number} ({doc_label})"),
            ("PEP (yes/no)", pep_yes.lower()),
        ]
        lines = header + _rows(rows, plan) + ["", "Additional information"]
    else:
        header = [_noisy_header(f"KYC INTAKE SHEET   ref {plan.ref}", plan.header_noise)]
        rows = [
            ("Applicant name", a.full_name),
            ("Birth date (DD/MM/YYYY)", a.dob.strftime("%d/%m/%Y")),
            ("Nationality", a.nationality),
            ("Residence country", a.residence),
            ("Home address", address),
            ("Occupation / title", a.occupation),
            ("Employer", a.employer),
            ("Source of wealth/funds", a.source_of_funds),
            ("Monthly volume expected", f"USD {a.monthly_volume}"),
            ("ID number", f"{a.id_number}   type: {doc_label}"),
            ("Politically exposed", pep_yes.upper()),
        ]
        lines = header + _rows(rows, plan, leaders=True) + ["Additional information:"]
    lines.append(additional)
    return "\n".join(lines) + "\n"


def _rows(rows: list[tuple[str, str]], plan: RenderPlan, leaders: bool = False) -> list[str]:
    out = []
    for i, (label, value) in enumerate(rows):
        indent = " " if plan.indent[i] else ""
        if leaders:
            out.append(f"{indent}{label} {'.' * plan.leaders[i]} {value}")
        else:
            out.append(f"{indent}{label}{plan.separators[i]}{value}")
    return out
