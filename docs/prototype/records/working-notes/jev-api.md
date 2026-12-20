# Jev (TypeSafe AI) — API facts for the integration

Collected 2026-12-19 from docs.typesafe.ai (introduction, models, primitives/noul,
primitives/choice, primitives/score, api/system-one, api/errors, sdk/python and its
API pages, confidence, model-jaggedness). Do not invent anything beyond this file.
Where it says "not stated", do not rely on it.

## What it is
A decision model. It does NOT generate text. You send `state` (the content to
judge) plus typed `questions`; it returns probabilities. No rationale is returned.

## Raw HTTP (use this; do not add the SDK as a dependency)
- `POST https://api.typesafe.ai/v1/systemone`
- Headers: `Authorization: Bearer $TYPESAFE_API_KEY`, `Content-Type: application/json`
- Body top-level fields: `model` (required string), `state` (required: string,
  object or array), `questions` (required object, >= 1 entry; keys are names you
  choose and answers come back under the same keys). No temperature/seed/metadata
  fields exist.
- Response top-level: `model`, `answers` (object keyed by your question names),
  `usage: {input_tokens, output_tokens}`. Response header `x-typesafe-request-id`.
- Model ids: pin `jev-1.16.0`. Aliases move (`jev-latest` -> 1.14.0,
  `jev-preview` -> 1.16.0), so never default to an alias.
- Env base URL override: `TYPESAFE_BASE_URL` (default `https://api.typesafe.ai`).

### Noul (yes/no)
Request: `{"type":"noul","instructions":"<question>","criteria":{"true":"<what counts as yes>","false":"<what counts as no>"}}`
(`criteria` optional.)
Answer: `{"type":"noul","noul":0.98}` — probability of yes, 0..1. NO confidence field.
A Noul cannot abstain.

### Choice
Request: `{"type":"choice","instructions":"<question>","criteria":{"<option_name>":"<description or null>", ...}}`
The option map is called `criteria` (NOT options/choices): keys are option names,
values are descriptions. 1..255 options.
Answer: `{"type":"choice","choice":"<name>","confidence":1.0,"probabilities":{"<name>":0.0,...}}`
Docs caution: option order can bias toward the first option; a "none of the
above" option may not work well (a companion Noul is suggested instead).

### Score
Request: `{"type":"score","instructions":"<question>","criteria":["<level 0 description>","<level 1>",...]}`
Ordered array, index 0 = level 0. Use 2..10 levels.
Answer: `{"type":"score","score":1.48,"confidence":0.28,"legend":{"0":"...","1":"..."},"probabilities":{"0":0.0,"1":0.52,"2":0.48}}`
`score` is the probability-weighted mean of level numbers (can be fractional).
JSON keys of `legend`/`probabilities` are level numbers as STRINGS.

### Confidence formulas (documented)
- Choice: `(p_max - 1/n) / (1 - 1/n)`
- Score: `max(0, 1 - sum_i(p_i*|i-m|) / MAD_unif)`, m = most likely level,
  `MAD_unif = (1/n) * sum_i |i - (n-1)/2|`
- Noul: none; distance from 0.5 is the only signal. Documented starting
  thresholds: >= 0.7 yes, <= 0.3 no, between -> a person or another judge.

## Limits
- 64k tokens per request (state + all questions); 32k per question (state + one
  question). Over the limit -> HTTP 400 with error token `max_tokens_exceeded`.
- Body max 32 MiB, UTF-8 JSON.
- Rate limits are per organisation; over-limit -> 429 with `retry-after`.

## Errors
- 400 bad request (`{"detail": string|object}`), 401 bad/missing key, 413 too
  large, 415 bad encoding, 422 validation (`{"detail":[{loc,msg,type,...}]}`),
  429 rate limit, 529 overloaded.
- Retry only: 408, 429, 5xx (incl. 529), connection errors, timeouts; honour
  `retry-after`; exponential backoff. Never retry 400/401/413/415/422.

## Price
$0.042 per million INPUT tokens; output free. (Intro offer on 1.16 until
2026-12-31 is half that; do not hard-code the offer.)

## Behaviour notes that matter for design
- Determinism is NOT guaranteed by the docs ("designed to return stable
  answers"). Record the returned `model` and probabilities in the trace.
- Untrusted text: "State is data, and Jev does not treat it as hostile by
  default"; injected instructions can move the answer. Be explicit in criteria,
  keep `state` minimal, and test on adversarial inputs before trusting it.
- Weak at exact arithmetic, counting and date comparison: do those in code and
  pass the result as a fact inside `state`.
- Independent tests: strong and well calibrated on claim verification
  (supported / contradicted / insufficient evidence); weak and poorly calibrated
  on legal reasoning. Calibration does not transfer between tasks, so thresholds
  must be set on our own labelled calibration set, per pinned version.
