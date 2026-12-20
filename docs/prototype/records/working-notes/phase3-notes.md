# Phase 3 notes (orchestrator)

## Owner requirement, 2026-12-19: "If these are tests that can run slow, use batches for testing"
Eval runs against the real model that do not need a live answer go through the
Anthropic Message Batches API. Unit tests stay offline and are unaffected.

Verified facts (claude-api skill reference `python/claude-api/batches.md`):
- `client.messages.batches.create(requests=[Request(custom_id=..., params=MessageCreateParamsNonStreaming(...))])`
  with `from anthropic.types.message_create_params import MessageCreateParamsNonStreaming`
  and `from anthropic.types.messages.batch_create_params import Request`
- poll `client.messages.batches.retrieve(id).processing_status == "ended"`; `request_counts.succeeded/errored/processing`
- results: `for result in client.messages.batches.results(id)`: `result.custom_id`,
  `result.result.type` in succeeded | errored | canceled | expired; `result.result.message`;
  `result.result.error.error.type` (`invalid_request_error` = do not retry; else safe to retry)
- cancel: `client.messages.batches.cancel(id)`
- 50% of standard prices; up to 100,000 requests or 256 MB per batch; most finish
  within 1 hour, maximum 24 hours; results kept 29 days.
- A batch request cannot set `stream`, `speed`, `fallbacks`, or `max_tokens: 0`.
  So refusal fallbacks are not available in batch mode: a refusal is recorded as a refusal.
- Tools and structured outputs are supported.

Design to brief:
- `BatchLLM` (an `LLMClient`): record-and-replay. Each model request gets a stable
  id from a hash of (case id, step, turn index, request params). Cache hit -> return
  the stored response. Miss -> record the request and raise `BatchPending`.
- Driver `run_in_rounds(tasks)`: run every case; collect pending requests across all
  cases; submit ONE batch; wait; store results in an on-disk cache under `runs/<run_id>/batch-cache/`;
  re-run the pending cases from the start (pipeline and mock sources are deterministic,
  so the replay reaches the next model call). Rounds = max model turns per case.
  Final replay is the only one that writes audit records, review-queue entries and results.
- Same driver serves the judge and calibration (single-shot calls: one round).
- Resumable: batch ids and the cache are on disk, so a stopped run picks up without paying twice.
- Spend guard: estimate before submit at batch prices; refuse over `per_run_max_cost_usd`.
- Latency: batch runs cannot measure latency. Latency metrics become NOT_EVALUABLE in
  batch mode and must come from a small live sample (`--live-sample N`).
- Scorecard records mode = batch | live.
- Jev has no batch API in the notes and is cheap; it stays live.
- Tests: fake batches client only; no network.
