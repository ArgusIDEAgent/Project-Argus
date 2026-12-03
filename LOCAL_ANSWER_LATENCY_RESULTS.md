# Faster local answers — implementation and verification

## Implemented behavior

- Both normal chat and opt-in hybrid generation default to `qwen3.5:9b`.
  Explicit `CODEMIND_LOCAL_MODEL` overrides remain possible, including an empty
  value to disable generation. Cloud-tagged/URL model names are refused. No
  Llama 3 or Qwen 4B category was automatically enabled: the comparison did not
  qualify either for unrestricted logical reasoning.
- Normal chat uses authenticated `/ask/stream`. It displays current verified
  source locations while working; complete generated prose appears only after
  quote and freshness checks. `/ask` remains available with its existing fields
  plus additive `diagnostics`.
- Cancellation suppresses further publication and session recording at backend
  checkpoints. New chat, repository switch, panel closure and superseding requests
  abort the extension transport. At most two stream workers are admitted.
  An HTTP call already waiting for headers/body cannot be force-killed safely:
  it keeps its slot until return or the existing bounded timeout, then discards
  output. Queue waiting shares the generation deadline.
- Generation is serialized across both local chat paths, preventing extra GPU
  contention. Opening chat schedules an optional bounded preload with no source
  content; preload skips a busy model. Requests retain the selected model for 10m.
- Per-request diagnostics contain stage durations, model load/prompt/output
  metrics, model/route, and cache hit/miss. They contain no question/source text.
  `codemind.debug.showAnswerEngine` exposes them in the developer footer.
- Evidence construction reads/hashes/redacts a file once per pass. Final freshness
  validation performs new reads. Independent keyword/semantic channels can run
  concurrently with bounded shared workers, copied repository context, stable
  fusion order, and both channels drained before releasing the snapshot.
- Exact validated logical-generation reuse uses the existing bounded repository
  cache (256 entries, 16MiB, one-hour expiry). The key includes exact question,
  complete evidence, snapshot/source digest, current installed model digest,
  prompt/policy version, preferences and unchanged generation budgets. Cached
  quotes are independently revalidated and sources/repository checked again.
  Follow-up-like questions, unknown/stale snapshots, missing model identity,
  failed generation, and invalid claims do not reuse answers. Session fields are
  never cached. Cache failures continue with normal generation.

## Controls and compatibility

`CODEMIND_ANSWER_CACHE=0` disables answer reuse.
`CODEMIND_PARALLEL_RETRIEVAL=0` restores sequential retrieval.
`CODEMIND_LOCAL_MODEL` is the single-model override for both answering paths.
The existing Clear Query Cache action also clears answer entries.

New endpoints inherit the session-token and loopback Host protections:

- `POST /ask/stream`: same request as `/ask`; NDJSON `stage`, `verified_evidence`,
  `final` (existing response plus diagnostics), or terminal `error` events.
- `POST /v1/chat/warm`: schedules optional local preload and returns immediately.

The extension refuses incomplete/malformed streams, safely renders source names
as text, bounds response size, and cancels on shutdown. If connected to an old
engine without streaming, it asks for an engine restart rather than silently
starting another potentially expensive generation.

## Real model/HTTP measurements

Executed `ai-engine/manual/local_answer_latency_smoke.py` against a temporary
repository containing the current 36-line auth sample, actual cached BGE
embeddings, actual FAISS publication/retrieval, an isolated loopback FastAPI
server, and the installed Qwen 9B model. No answer/model response was mocked.
The source hashes and snapshot were verified; all six answers used `local-llm`
and returned no warning. The temporary fixture was cleaned up. These are small
diagnostic samples, not a representative median/p95 claim for user repositories.

| Question/cohort | Final answer time | First verified evidence | Application cache |
|---|---:|---:|---|
| JWT comparison, first | 24.469s | 0.041s | miss |
| JWT comparison, exact repeat | 0.090s | 0.043s | hit |
| JWT comparison, cache disabled | 13.617s | 0.036s | disabled |
| Short secret, first | 17.933s | 0.034s | bypass |
| Short secret, repeat | 14.795s | 0.098s | bypass |
| Short secret, cache disabled | 14.826s | 0.048s | disabled |

The short-secret question says “Can it return a signed token?” and therefore
conservatively bypasses answer reuse. This demonstrates a safe false-negative:
a self-contained question containing a pronoun may regenerate unnecessarily.
The JWT first request included 6.884s model loading. Its repeat recorded no
model-generation metrics. This confirms it skipped inference. The cache-disabled
request produced the identical explanation, with 221 output tokens, in 13.617s.

Exact JWT answer (all three cohorts):

> verify_token handles an expired JWT by catching jwt.ExpiredSignatureError and raising a ValueError with the message 'Token has expired', while another invalid JWT is handled by catching jwt.InvalidTokenError and raising a ValueError with the message 'Invalid authentication token'. The verify_token function requires the 'exp' and 'sub' claims to be present in the JWT, as specified in the options parameter passed to jwt.decode.

Exact short-secret answer (all three cohorts):

> If ARGUS_DEMO_JWT_SECRET has fewer than 32 characters, calling generate_token will raise a RuntimeError before returning a token. The function cannot return a signed token because the secret retrieval logic explicitly raises an exception when the length condition is not met.

Both explanations agree with the current sample source. They retain the source
citation `auth_service.py:1-36`. They are not evidence that general model reasoning
is fixed; the earlier comparison's branch-reasoning errors remain a limitation.

## Verification gates

- Initial focused checks: 75 passed, 73 subtests passed.
- New cache/cancellation/parallel/stream tests passed.
- Initial full run: 591 passed, 787 subtests passed, two instrumentation failures.
  Both were caused by querying `__name__` on substituted retrieval callables;
  explicit channel labels fixed them. Targeted rerun: 24 passed, 3 subtests passed.
- Extension offline suite: 51 passed, including split UTF-8, malformed/missing
  final events, backend errors, cancellation, escaped diagnostics and progress.
- Existing VS Code host integration passed. The final host rerun also passed,
  exercising the new streamed transport against its authenticated fixture.
- Final full Python regression: **594 passed, 787 subtests passed**, 212.90s.
  Two dependency warnings remain (Starlette TestClient deprecation and local
  Qdrant payload-index notice). No test failed.
- Final VS Code host run: exit 0; new authenticated streaming transport plus
  existing preview, navigation, settings and rollback suites passed.
- `git diff --check -- .` passed.

## Intentionally gated changes

Context/token ceilings, prompts, claim contracts and evidence selection were
preserved. Smaller evidence packets, 480-token limits, new JSON schemas,
fast-model routing, writer/reviewer ensembles and speculative decoding were not
promoted because the qualification evidence did not establish quality parity.
There is no claim that novel uncached questions now meet 10s median / 15s p95.

The updated VSIX was subsequently installed into the user's normal VS Code
profile and the backend restarted from this checkout. Actual rendered chat
qualification and its quality limitations are recorded in
`.codemind/reports/INSTALLED_CHAT_VERIFICATION_2026-12-03.md`.
The visible JWT comparison took 31.139s on a cache miss and 2.134s on an exact
validated repeat. Another logical question returned a safe evidence fallback
after 20.671s. These measurements do not qualify general uncached latency or
unrestricted reasoning quality. Existing user modifications and repository data
were preserved.
