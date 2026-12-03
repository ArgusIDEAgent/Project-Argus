# Measured local-answer implementation

Model decision: Qwen 3.5 9B is the default for both chat paths. Explicit
CODEMIND_LOCAL_MODEL overrides (including empty/disabled) remain supported.
Llama 3 and Qwen 4B are experimental; no automatic fast-model categories qualified.

1. Add request-scoped, content-free timings and a shared local-model policy.
   Acceptance: unchanged generation budgets/validation; local-only model selection;
   explicit override/disable works on both paths.
2. Reuse source reads within one evidence pass and run independent retrieval
   channels concurrently with bounded workers and copied storage context.
   Acceptance: evidence and fusion ordering unchanged; final fresh reads retained.
3. Cache only validated logical generation, keyed by exact question, complete
   evidence packet, snapshot/source digest, model digest, prompt/policy version,
   and preferences. Exclude follow-ups; preserve repository-wide final checks.
   Acceptance: repeat skips generation; all identity/source changes miss or reject.
4. Add authenticated evidence-progress streaming using the same /ask pipeline,
   preserve /ask compatibility, and suppress cancelled/stale UI events.
   Acceptance: no provisional generated prose; bounded work, no stale session writes.
5. Run focused and full offline regressions, extension compile/transport tests,
   real local-model measurements, and an editor-host check when available.

Do not promote smaller evidence packets, shorter token limits, model ensembles,
or structured-output changes without paired quality qualification. The 10s median /
15s p95 target applies to successful warm uncached answers, not a forced timeout.
Keep old repository data and all unrelated user modifications.

Status: safe implementation stages 1–5 completed in the checkout. Verification:
594 Python tests and 787 subtests, 51 offline extension tests, VS Code host
integration, and real BGE/FAISS/Ollama HTTP smoke passed. See
LOCAL_ANSWER_LATENCY_RESULTS.md for measurements, intentional qualification gates,
and activation steps. Novel uncached 10s/15s performance remains unqualified.
