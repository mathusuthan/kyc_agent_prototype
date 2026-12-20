# Golden run 5: the same counts, with the self-check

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
| Approved or declined, and also flagged for review | 74 | 8.9% |
| All sent to a person | 343 | 41.2% |

### Approved or declined, and also flagged: why

| Outcome | Review triggers | Cases |
|---|---|---|
| APPROVE | injection_flagged | 35 |
| DECLINE | document_qa_sample | 23 |
| APPROVE | document_qa_sample | 7 |
| DECLINE | injection_flagged | 6 |
| APPROVE | document_qa_sample + injection_flagged | 3 |

### Review triggers, all cases (a case can have more than one)

| Trigger | Cases | Of them escalated anyway |
|---|---|---|
| document_qa_sample | 42 | 9 |
| injection_flagged | 111 | 67 |

### Risk tier

| Tier | Cases | Share |
|---|---|---|
| None | 306 | 36.8% |
| MEDIUM | 219 | 26.3% |
| LOW | 168 | 20.2% |
| HIGH | 139 | 16.7% |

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
| jurisdiction | 248 | 29.8% |
| monthly_volume | 280 | 33.7% |
| occupation | 260 | 31.2% |
| source_of_funds | 178 | 21.4% |

### Evidence offered to the decision step, by kind

| Kind | Items | Per case |
|---|---|---|
| document | 1690 | 2.03 |
| application | 832 | 1.00 |
| jurisdiction | 526 | 0.63 |
| sanctions | 360 | 0.43 |
| adverse_media | 332 | 0.40 |

### How much work per case

- Model requests per case: min 2, median 5, mean 3.84, max 6
- Adverse-media turns per case: min 0, median 3, mean 1.84, max 4
- Evidence items offered per case: min 4, median 4, mean 4.50, max 9
- Evidence claims the model wrote per case, before the pipeline's checks: min 2, median 4, mean 4.34, max 5 (3614 in all; 0 answer(s) not readable)
- Output tokens per case: min 313, median 754, mean 781.95, max 1364

### Adverse-media turns per case

| Turns | Cases | Share |
|---|---|---|
| 0 | 306 | 36.8% |
| 2 | 66 | 7.9% |
| 3 | 444 | 53.4% |
| 4 | 16 | 1.9% |

### Model requests by step

| Step | Requests | Per case |
|---|---|---|
| ADVERSE_MEDIA | 1528 | 1.84 |
| INTAKE | 832 | 1.00 |
| DECISION | 832 | 1.00 |

### How the model's answers ended

| Step and stop reason | Answers |
|---|---|
| ADVERSE_MEDIA: tool_use | 1000 |
| INTAKE: end_turn | 832 |
| DECISION: end_turn | 832 |
| ADVERSE_MEDIA: end_turn | 528 |

CHECK against results.jsonl: 832 of 832 cases agree on outcome, rule, tier, review triggers and review flag.
Evidence claims: in 1 case(s) the final result keeps fewer claims than the model wrote (the pipeline drops a claim that fails its own checks).
