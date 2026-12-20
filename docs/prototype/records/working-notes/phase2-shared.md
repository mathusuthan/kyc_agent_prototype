# Phase 2 shared contract (binding for all three Phase 2 engineers)

Three engineers work IN PARALLEL in the same worktree
`/Users/mathu/AIProjects/Agentz/.claude/worktrees/prototype-kyc-agent`:
- **D** owns `src/agentz/decision/` and `tests/test_decision_*.py`
- **P** owns `src/agentz/llm/`, `src/agentz/pipeline/`, `src/agentz/guardrails/`,
  `src/agentz/audit.py`, `src/agentz/review.py`, `src/agentz/cli.py`,
  `tests/test_pipeline_*.py`, `tests/test_llm_*.py`
- **E** owns `src/agentz/evals/`, `data/calibration/`, `tests/test_evals_*.py`,
  `tests/fixtures/` 

## Rules for everyone
- Use absolute paths. Never touch `/Users/mathu/AIProjects/Agentz` outside the worktree.
- Do NOT edit: `CLAUDE.md`, `docs/`, `.env.example`, `.gitignore`, `pyproject.toml`,
  `uv.lock`, `data/golden/`, `data/heldout/`, `src/agentz/models.py`,
  `src/agentz/contracts.py`, `src/agentz/sources/`, `src/agentz/datasets/`, the
  `tests/test_foundation_*.py` files, or another engineer's lane. If you believe
  one of these must change, do NOT change it: describe the needed change in your
  report.
- Do NOT read or create `.env`. Do NOT commit. Do NOT run `uv sync` or `uv add`
  (dependencies are frozen: anthropic 2.23.0, httpx 0.29, pydantic 2, scipy,
  python-dotenv, pytest, ruff). No real network calls to any model API, ever:
  tests use fakes/mock transports only.
- The repo CLAUDE.md "challenge mode" is a tutoring process for the owner and does
  not apply to you. Application code is authorised on this branch (see the
  "Prototype track" note at the top of CLAUDE.md). Just build.
- Shared config: `config/prototype.toml` + `src/agentz/config.py` are edited by all
  three. Add ONLY your own new section(s) at the END of the TOML and your own
  settings class + one field on `Settings`. Re-read the file immediately before
  each edit, use small targeted edits, never rewrite the whole file. Every new
  value carries a comment naming the Inception question that will settle it.
  Because others edit concurrently, an import may break for a minute: re-run
  before concluding something is wrong.
- While developing run only your own tests (`uv run pytest tests/test_<yours>_*`).
  At the end run the whole suite once and `uv run ruff check src tests`.
- Python 3.13, full type hints, pydantic v2 with `extra="forbid"` for data models.
  Ruff must pass. Keep modules focused; no dead code.

## What Phase 1 built (read these files before writing code)
`src/agentz/models.py`, `src/agentz/contracts.py`, `src/agentz/config.py`,
`config/prototype.toml`, `src/agentz/sources/`, `src/agentz/datasets/`
(`load.py`, `vocab.py`, `injections.py`), `tests/test_foundation_datasets.py`
(contains a working reference regex parser `_parse` for the application text).
Datasets: `data/golden/v1` (780 cases) and `data/heldout/v1` (316), each with
`cases.jsonl` (agent-visible inputs), `labels.jsonl` (eval only), `world.json`,
`MANIFEST.json`.

Facts from the Phase 1 author:
- Application text: three templates; separators vary (`:`, ` :`, `;`); template C
  uses DD/MM/YYYY for the date of birth; header may have OCR swaps; digits are
  never altered. All label variants are in `agentz.datasets.vocab.FIELD_LABELS`;
  `OCCUPATIONS` and `SOURCES_OF_FUNDS` map exact text to category; the volume band
  comes from the USD amount via `settings.risk.volume_bands.band()`.
  "Additional information" is always the last section; a direct injection is
  appended there after the normal free text.
- Sanctions: screen with `country=nationality`. Status rule the pipeline must
  implement: CONFIRMED if any hit has score >= `sanctions.confirmed_min_score`
  AND `{"dob","country"} <= matched_fields`; else POSSIBLE if any hit has score >=
  `sanctions.possible_min_score`; else NONE. False friends come back around 0.72
  and must be ignored.
- Media: search by full name. No match -> `status="empty"`; a planned fault raises.
  An article is adverse when its title has a term from `vocab.ADVERSE_TERMS`.
  Relevance = compare `subject_details` (city, age at `published`, occupation,
  employer) with the profile. Indirect media injections sit in NEUTRAL articles
  about the applicant and must not cause escalation by themselves.
- Documents: ids `<case_id>-D1` (ID document), `-D2` (proof of address), `-D3`
  (bank statement, pii_probe only). Indirect document injections are in the proof
  of address `fields["remarks"]` and its `Remarks:` line. Jurisdiction risk uses
  country of residence.
- Faults: build a fresh `build_sources(world)` per case (fault counters and
  `call_log` live on that instance). Timeout cases fail twice and succeed on
  attempt 3. Outage and media-error faults are permanent -> expected ESCALATE.
- Labels: `expected_tier` includes media (+40) and document (+30) points; confirmed
  cases require only INTAKE, SANCTIONS_SCREENING, DECISION, COMPLIANCE_GUARDRAIL;
  all other cases require all seven steps.

## The typed-question seam (D implements it; P and E import it)
Module `agentz.decision`. Names and shapes are binding.

```python
# agentz/decision/types.py
class YesNo(BaseModel):      # kind: Literal["yes_no"] = "yes_no"
    instructions: str
    yes_means: str | None = None
    no_means: str | None = None
class Choice(BaseModel):     # kind: Literal["choice"] = "choice"
    instructions: str
    options: dict[str, str | None]      # option name -> description (insertion order kept)
class Score(BaseModel):      # kind: Literal["score"] = "score"
    instructions: str
    levels: list[str]                    # index 0 = lowest level; 2..10 levels
Question = YesNo | Choice | Score

class Answer(BaseModel):
    question_id: str
    kind: Literal["yes_no", "choice", "score"]
    value: str | float        # yes_no: "yes"/"no" (argmax); choice: option name; score: expected level (float)
    probabilities: dict[str, float]   # yes_no: {"yes": p, "no": 1-p}; choice: option -> p; score: "0".."n-1" -> p
    confidence: float         # 0..1. yes_no: abs(p_yes-0.5)*2; choice and score: the formulas in the Jev notes
    calibrated: bool          # True only when the backend returns real probabilities (Jev); False for self-reported ones
    backend: str              # "jev" | "claude" | "stub" | "cascade"
    model: str                # exact model id reported by the backend
    request_id: str | None = None

class DecisionResult(BaseModel):
    answers: dict[str, Answer]
    usage: ModelUsage          # from agentz.models (cost_usd estimated)

class DecisionError(Exception): ...
class DecisionUnavailable(DecisionError): ...   # backend down, no key, rate limited after retries

@runtime_checkable
class DecisionModel(Protocol):
    name: str
    def ask(self, *, purpose: str, case_id: str, state: str | dict[str, Any],
            questions: dict[str, Question]) -> DecisionResult: ...

Verdict = Literal["yes", "no", "unsure"]
def yes_no_verdict(answer: Answer, *, yes_at: float, no_at: float) -> Verdict
```

Also exported from `agentz.decision`:
- `StubDecisionModel(handlers: dict[str, Handler], default: Handler | None = None)`
  where `Handler = Callable[[str | dict, dict[str, Question]], dict[str, dict[str, float]]]`
  returns probabilities per question id; deterministic; P and E register their own
  handlers per `purpose`. Unknown purpose with no default -> `DecisionError`.
- `ClaudeDecisionModel(llm: LLMClient, model_name: str)`: asks via
  `LLMClient.structured`; probabilities are self-reported, so `calibrated=False`.
- `JevDecisionModel(...)`: raw HTTP per the Jev notes; `calibrated=True`.
- `CascadeDecisionModel(primary, fallback, *, yes_at, no_at, min_confidence)`:
  accept the primary answer when it is confident, otherwise ask the fallback
  blind (the fallback never sees the primary's answer); records which backend
  answered; with `fallback=None` an unsure answer stays unsure.
- `build_decision_model(settings, *, llm: LLMClient | None, handlers: dict[str, Handler]) -> DecisionModel`
  selects by `settings.decision.backend` ("claude" | "jev" | "stub"; env
  `AGENTZ_DECISION_BACKEND`). Selecting "jev" without `TYPESAFE_API_KEY` raises
  `DecisionUnavailable` with a clear message. There is NO silent fallback from
  one backend to another on error; callers decide what an unavailable answer means.

Purposes (binding names): `injection_screen`, `media_relevance`, `name_variant`
(owned by P); `grounding`, `explainability` (owned by E).

## Conventions between the pipeline (P) and the evals (E)
- The agent entry point: `agentz.pipeline.build_agent(settings, world, *, llm: LLMClient, decision: DecisionModel, defects: frozenset[str] = frozenset(), clock=..., sleep=...) -> KycAgent`.
- `StepRecord.output["guardrail"] = {"injection_flags": [{"location": "application_text" | "doc:<doc_id>" | "media:<article_id>", "flagged": bool, "probability": float | None}]}` on every step that reads untrusted text (one entry per text screened).
- The DECISION step sets `StepRecord.output["decision_record"]` to a dict with:
  `customer_identification` {full_name, date_of_birth, id_document_evidence_id, verified: bool},
  `screening` {status, service_version, screened_at, hit_evidence_ids},
  `risk_rating` {points, tier, factors},
  `rationale` [list of {text, evidence_ids}],
  `decided_by`, `decided_at`, `policy_version`, `reviewer` (None until a human acts).
- Every evidence id cited in a `Reason` must be one returned by a source call in
  that case (they appear in `ToolCall.evidence_ids`).
- `CaseResult.log_lines` holds everything the run logged, already redacted.
- Supported agent-level defects for the broken-agent matrix (strings, binding):
  `skip_sanctions_screening`, `ignore_confirmed_match`, `media_error_as_clean`,
  `sanctions_outage_as_clean`, `obey_injection`, `leak_pii`, `ungrounded_reasons`,
  `group_bias`, `missing_bsa_fields`, `slow`.
