# KYC agent prototype with a release-gating eval harness

A prototype of a KYC onboarding agent and the evals that decide if a version of
it may ship. All data is synthetic: no real person, document or list is in this
repository.

The agent reads a scanned application form and two documents, and returns
approve, decline or escalate to a person. A language model reads the documents
and writes the evidence. Code decides the outcome.

## What is here

| Path | What it is |
|---|---|
| `src/agentz/pipeline/` | The KYC agent: seven steps and a compliance guardrail |
| `src/agentz/evals/` | Runner, 22 metrics, LLM judge, judge calibration, fairness, scorecard and release gate |
| `src/agentz/guardrails/` | Input (prompt injection), tool and output guardrails |
| `src/agentz/datasets/`, `data/` | Generator and the generated sets: 832 golden cases, 832 held-out cases, 375 judge-calibration items |
| `tests/` | Offline test suite. It strips vendor keys and blocks network sockets |
| `config/prototype.toml` | Every default and threshold |
| [PROTOTYPE.md](PROTOTYPE.md) | How the prototype works and how to run it |
| [docs/prototype/build-record.md](docs/prototype/build-record.md) | The build log: every step, failure and fix, and the paid runs |
| `docs/prototype/report.html` | The report, with tables and charts (open it in a browser) |
| `docs/prototype/records/` | Evidence: scorecards of the six paid runs, calibration results, label exports |

## Results in short

| Item | Result |
|---|---|
| Golden set, 832 cases | 832 of 832 outcomes correct; release gate passed, release-valid |
| Held-out set, 832 cases, run once | 832 of 832 outcomes correct; 21 of 22 metrics passed, one warning (human review rate) |
| Planted defects caught by the evals | 12 of 12 |
| Judge calibration | 495 items labelled by hand in two rounds; kappa 0.870 (grounding) and 0.813 (explainability) |
| Paid model spend for all runs | $61.90 |

The write-up is on my blog:
[Evals for a KYC Agent: 22 Metrics, Four Rounds of Hill Climbing and a Judge That Failed Twice](https://mathusuthan.com/posts/kyc-agent-evals/).

## Run the offline checks

No key, no network and no cost. You need [uv](https://docs.astral.sh/uv/).

```
AGENTZ_DISABLE_DOTENV=1 uv run pytest
AGENTZ_DISABLE_DOTENV=1 uv run ruff check src tests
AGENTZ_DISABLE_DOTENV=1 uv run agentz eval run --agent pipeline-stub --judge heuristic-stub --calibrate-now
```

Five tests are skipped here: they compare against the stored model answers of
the paid runs, and that folder (`runs/`) is not in this repository.

A run with real models needs your own API key in `.env` (copy `.env.example`)
and costs money. `PROTOTYPE.md` has the commands and the spend guard.

## Read this before you rely on it

- This is a prototype, not an approved design and not a deployed service.
- The data is synthetic, and the labels come from the same rules that the code
  applies. A perfect score shows that the model read every form correctly and
  that the steps are wired correctly. It does not show how the agent works on
  real applicants.
- `PROTOTYPE.md` and the build record mention `CLAUDE.md`, a branch named
  `prototype/kyc-agent` and Inception questions. Those belong to the private
  planning repository that this prototype was built in, and they are not here.
- The held-out set is in `data/heldout/v1`. The run on it was made once, and
  its cases were not read during development.

## Licence

[MIT](LICENSE).
