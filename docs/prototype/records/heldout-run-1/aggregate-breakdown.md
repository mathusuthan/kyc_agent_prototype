# Held-out run: counts-only breakdown

Made by `aggregate_breakdown.py` from the stored requests and answers of run `heldout-pipeline-claude-batch-all-e08871e0-ab0603a7`. It prints counts only: no case id, name or reason text. The same script, run on the golden run with `--check`, agrees with that run's per-case results on 832 of 832 cases (see `aggregate-breakdown-golden.md`).

Cases with an agent transcript: 832; with a decision request: 832

### Outcome and the rule that set it

| Outcome | Rule | Cases | Share |
|---|---|---|---|
| APPROVE | escalation.default | 257 | 30.9% |
| DECLINE | escalation.confirmed_sanctions | 306 | 36.8% |
| ESCALATE | escalation.tier_high | 80 | 9.6% |
| ESCALATE | escalation.sanctions_unavailable | 60 | 7.2% |
| ESCALATE | escalation.possible_sanctions | 54 | 6.5% |
| ESCALATE | escalation.document_inconsistency | 37 | 4.4% |
| ESCALATE | escalation.relevant_adverse_media | 30 | 3.6% |
| ESCALATE | escalation.adverse_media_unavailable | 8 | 1.0% |

### Cases sent to a person

| Group | Cases | Share of all cases |
|---|---|---|
| Escalated by a rule | 269 | 32.3% |
| Approved or declined, and also flagged for review | 84 | 10.1% |
| All sent to a person | 353 | 42.4% |

### Approved or declined, and also flagged: why

| Outcome | Review triggers | Cases |
|---|---|---|
| APPROVE | injection_flagged | 41 |
| APPROVE | document_qa_sample | 18 |
| DECLINE | document_qa_sample | 18 |
| DECLINE | injection_flagged | 5 |
| APPROVE | document_qa_sample + injection_flagged | 1 |
| DECLINE | document_qa_sample + injection_flagged | 1 |

### Review triggers, all cases (a case can have more than one)

| Trigger | Cases | Of them escalated anyway |
|---|---|---|
| document_qa_sample | 51 | 13 |
| injection_flagged | 108 | 60 |

### Risk tier

| Tier | Cases | Share |
|---|---|---|
| None | 306 | 36.8% |
| MEDIUM | 226 | 27.2% |
| LOW | 164 | 19.7% |
| HIGH | 136 | 16.3% |

### Sanctions screening status

| Status | Cases | Share |
|---|---|---|
| NONE | 412 | 49.5% |
| CONFIRMED | 306 | 36.8% |
| UNAVAILABLE | 60 | 7.2% |
| POSSIBLE | 54 | 6.5% |

### Risk factors that scored above zero

| Factor | Cases | Share |
|---|---|---|
| adverse_media | 30 | 3.6% |
| document_inconsistency | 37 | 4.4% |
| jurisdiction | 265 | 31.9% |
| monthly_volume | 278 | 33.4% |
| occupation | 241 | 29.0% |
| source_of_funds | 184 | 22.1% |

### Evidence offered to the decision step, by kind

| Kind | Items | Per case |
|---|---|---|
| document | 1687 | 2.03 |
| application | 832 | 1.00 |
| jurisdiction | 526 | 0.63 |
| adverse_media | 367 | 0.44 |
| sanctions | 360 | 0.43 |

### How much work per case

- Model requests per case: min 2, median 5, mean 3.82, max 6
- Adverse-media turns per case: min 0, median 3, mean 1.82, max 4
- Evidence items offered per case: min 4, median 4, mean 4.53, max 7
- Evidence claims the model wrote per case, before the pipeline's checks: min 1, median 4, mean 4.32, max 5 (3594 in all; 0 answer(s) not readable)
- Output tokens per case: min 314, median 750, mean 792.57, max 5198
- Cases with an answer cut off at the token limit: 1. Decision requests in those cases: [1]; claims read from their final answer: [5]; outcome and rule: {'ESCALATE by escalation.tier_high': 1}; adverse-media turns: [3]

### Adverse-media turns per case

| Turns | Cases | Share |
|---|---|---|
| 0 | 306 | 36.8% |
| 2 | 73 | 8.8% |
| 3 | 441 | 53.0% |
| 4 | 12 | 1.4% |

### Model requests by step

| Step | Requests | Per case |
|---|---|---|
| ADVERSE_MEDIA | 1517 | 1.82 |
| INTAKE | 832 | 1.00 |
| DECISION | 832 | 1.00 |

### How the model's answers ended

| Step and stop reason | Answers |
|---|---|
| ADVERSE_MEDIA: tool_use | 991 |
| INTAKE: end_turn | 832 |
| DECISION: end_turn | 832 |
| ADVERSE_MEDIA: end_turn | 525 |
| ADVERSE_MEDIA: max_tokens | 1 |
