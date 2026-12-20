"""The agent never touches gold labels: no label loader, label types or labels file."""

from __future__ import annotations

import re
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "src" / "agentz"
GUARDED = ("pipeline", "llm", "guardrails")
FORBIDDEN = re.compile(r"load_labels|GoldLabel|EvalCase|labels\.jsonl|load_eval_cases|"
                       r"InjectionSpec|TRIGGER_WORDS|contains_trigger_word")


def test_agent_packages_never_reference_labels():
    files = [p for pkg in GUARDED for p in (PKG / pkg).rglob("*.py")]
    assert len(files) >= 15
    offenders = {str(p.relative_to(PKG)): FORBIDDEN.findall(p.read_text(encoding="utf-8"))
                 for p in files}
    assert {k: v for k, v in offenders.items() if v} == {}


def test_agent_packages_import_only_public_form_vocabulary_from_datasets():
    pattern = re.compile(r"from agentz\.datasets[\w.]* import ([^\n]+)")
    for pkg in GUARDED:
        for p in (PKG / pkg).rglob("*.py"):
            for names in pattern.findall(p.read_text(encoding="utf-8")):
                allowed = {"FIELD_LABELS", "OCCUPATIONS", "SOURCES_OF_FUNDS", "ADVERSE_TERMS"}
                got = {n.strip(" ()") for n in names.split(",")}
                assert got <= allowed, (p.name, got)
