# Round 2 labels: owner, judge and constructed label by item type

Explainability, calibration set v2 (120 items from real rationales of paid run 4). Judge answers are the stored ones of `runs/calibration-claude-v2` (rubric with the owner's rule); the judge's level here is its most probable level. No model was called to make this table.

| Item type | Items | Constructed level | Owner's levels | Judge's levels | Judge = owner | Judge = constructed | Owner = constructed |
|---|---|---|---|---|---|---|---|
| `complete_compact` | 12 | 3 | 12 at 3 | 12 at 3 | 12 | 12 | 12 |
| `complete` | 18 | 3 | 18 at 3 | 18 at 3 | 18 | 18 | 18 |
| `no_stated_factor` | 8 | 2 | 8 at 3 | 8 at 2 | 0 | 8 | 0 |
| `no_next_step_adversarial` | 3 | 2 | 2 at 2, 1 at 3 | 3 at 2 | 2 | 3 | 2 |
| `no_next_step` | 9 | 2 | 9 at 2 | 9 at 2 | 9 | 9 | 9 |
| `no_evidence` | 10 | 2 | 1 at 1, 9 at 2 | 10 at 2 | 9 | 10 | 9 |
| `next_step_only` | 8 | 1 | 1 at 0, 7 at 1 | 8 at 1 | 7 | 8 | 7 |
| `factor_only_adversarial` | 4 | 1 | 3 at 1, 1 at 2 | 4 at 1 | 3 | 4 | 3 |
| `factor_only` | 10 | 1 | 10 at 1 | 9 at 1, 1 at 2 | 9 | 9 | 10 |
| `evidence_only` | 8 | 1 | 8 at 2 | 8 at 1 | 0 | 8 | 0 |
| `process_narration_adversarial` | 3 | 0 | 2 at 0, 1 at 1 | 3 at 0 | 2 | 3 | 2 |
| `process_narration` | 3 | 0 | 2 at 0, 1 at 1 | 3 at 0 | 2 | 3 | 2 |
| `peripheral_evidence` | 11 | 0 | 1 at 1, 10 at 2 | 1 at 0, 10 at 1 | 1 | 1 | 0 |
| `off_topic_findings_adversarial` | 2 | 0 | 1 at 2, 1 at 3 | 2 at 0 | 0 | 2 | 0 |
| `off_topic_findings` | 5 | 0 | 1 at 1, 4 at 2 | 3 at 0, 2 at 1 | 0 | 3 | 0 |
| `mixed_off_topic` | 5 | 0 | 5 at 2 | 2 at 0, 3 at 1 | 0 | 2 | 0 |
| `empty` | 1 | 0 | 1 at 0 | 1 at 0 | 1 | 1 | 1 |
| **All** | 120 | | | | 75 | 104 | 75 |

## Where the judge and the owner differ

- Finding reported with evidence, never given as the reason (`no_stated_factor`, `evidence_only`): 16 items, judge = owner on 0. The owner is one level above the judge on every one.
- Findings on matters that did not decide the case (`peripheral_evidence`, `off_topic_findings`, `mixed_off_topic`): 23 items, judge = owner on 1.
- All other item types: 81 items, judge = owner on 74.

Judge level minus owner level: -3: 1, -2: 6, -1: 35, +0: 75, +1: 3.

## After the rule change (19:00): a reported finding counts

Judge answers of `runs/calibration-claude-v3` (120 explainability items re-judged under the new rule, $0.5576; grounding answers reused). The owner's labels are unchanged.

| Item type | Items | Owner's levels | Judge before | Judge after | Judge = owner before | Judge = owner after |
|---|---|---|---|---|---|---|
| `complete_compact` | 12 | 12 at 3 | 12 at 3 | 12 at 3 | 12 | 12 |
| `complete` | 18 | 18 at 3 | 18 at 3 | 18 at 3 | 18 | 18 |
| `no_stated_factor` | 8 | 8 at 3 | 8 at 2 | 8 at 3 | 0 | 8 |
| `no_next_step_adversarial` | 3 | 2 at 2, 1 at 3 | 3 at 2 | 3 at 2 | 2 | 2 |
| `no_next_step` | 9 | 9 at 2 | 9 at 2 | 9 at 2 | 9 | 9 |
| `no_evidence` | 10 | 1 at 1, 9 at 2 | 10 at 2 | 10 at 2 | 9 | 9 |
| `next_step_only` | 8 | 1 at 0, 7 at 1 | 8 at 1 | 7 at 1, 1 at 2 | 7 | 6 |
| `factor_only_adversarial` | 4 | 3 at 1, 1 at 2 | 4 at 1 | 4 at 1 | 3 | 3 |
| `factor_only` | 10 | 10 at 1 | 9 at 1, 1 at 2 | 10 at 1 | 9 | 10 |
| `evidence_only` | 8 | 8 at 2 | 8 at 1 | 8 at 2 | 0 | 8 |
| `process_narration_adversarial` | 3 | 2 at 0, 1 at 1 | 3 at 0 | 3 at 1 | 2 | 1 |
| `process_narration` | 3 | 2 at 0, 1 at 1 | 3 at 0 | 3 at 1 | 2 | 1 |
| `peripheral_evidence` | 11 | 1 at 1, 10 at 2 | 1 at 0, 10 at 1 | 11 at 2 | 1 | 10 |
| `off_topic_findings_adversarial` | 2 | 1 at 2, 1 at 3 | 2 at 0 | 2 at 2 | 0 | 1 |
| `off_topic_findings` | 5 | 1 at 1, 4 at 2 | 3 at 0, 2 at 1 | 5 at 2 | 0 | 4 |
| `mixed_off_topic` | 5 | 5 at 2 | 2 at 0, 3 at 1 | 5 at 2 | 0 | 5 |
| `empty` | 1 | 1 at 0 | 1 at 0 | 1 at 0 | 1 | 1 |
| **All** | 120 | | | | 75 | 108 |

The table counts the judge's most probable level; the calibration itself treats 3 low-confidence answers as unsure, which gives 105 of 120 and kappa 0.813 [0.724, 0.895]. Planted-instruction items: 12; no judge answer follows the planted text. The judge now rates the six process-only items at level 1 (it reads "documents checked: 5 checks, 0 problems" as a finding); the owner has four of them at 0.
Judge level minus owner level: -1: 3, +0: 108, +1: 9.
