# Closeout and short-term continuity

Run closeout once after the parent integrates one logical task that actually retrieved, adopted, wrote, or updated KB. A task that fully skipped KB needs no closeout. Do not repeat an earlier query in a later aggregate closeout.

When an adopted hit produces an observable non-generation result, record one linked v1 outcome event per adopted entry before closeout. For an image generation result, record exactly one `personal-kb.generation-outcome/v2` event per unique output SHA and put every adopted KB hit in that event's `applications[]`. One image with five applications is one generation, not five; its review checklist is also counted once. Use a stable event ID for retries, exact current evidence paths, and only these controlled values: `recurrence=observed|not_observed|unknown|not_applicable` and `user_verdict=accepted|rejected|mixed|not_provided`. An outcome is runtime feedback, not permission to rewrite durable KB automatically. A rejection or recurrence triggers the normal evidence-backed add/update/supersede audit.

```powershell
& $Python "$SkillRoot\scripts\kb_outcome_event.py" `
  --event-id '<stable event id>' `
  --retrieval-id '<persisted retrieval id>' `
  --entry-id '<adopted hit id>' `
  --application-target '<actual file, component, decision, or carrier>' `
  --expected-effect '<specific expected effect>' `
  --actual-result '<observed result>' `
  --recurrence 'observed|not_observed|unknown|not_applicable' `
  --user-verdict 'accepted|rejected|mixed|not_provided' `
  --evidence-path '<current evidence path>'
```

Do not emit an outcome when no result was observable. Do not invent a new retrieval merely to attach telemetry, and do not link an event by similar wording or timestamp.

Generation v2 requires the real output path and SHA, one review object with the exact checklist total, and one application object per distinct receipt hit. Use `--generation-b64` with a UTF-8 JSON object; use `supersedes_event_ids` only to replace the exact legacy v1 rows for the same retrieval and output. `AI同意` or an AI pixel pass maps to `user_verdict=not_provided` until the user explicitly accepts it.

When measuring hard-error outcome, optionally include non-negative `hard_errors_before` and `hard_errors_after`, plus a stable `failure_family`. The writer derives `outcome=improved|unchanged|worsened|unknown`; missing either count must remain `unknown`. Older events without these fields are historical evidence only and must not be backfilled from review scores or recurrence labels.

```powershell
$SkillRoot = '<absolute path to the installed personal-kb directory>'
$Python = '<absolute path to a Python executable>'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
& $Python "$SkillRoot\scripts\kb_closeout.py" `
  --closeout-id '<stable task id>' `
  --linked-retrieval-id '<runtime retrieval id>' `
  --query '<retrieval query>' `
  --rag-calls <count> `
  --hit-count <count> `
  --allowed-hit-id <entry_id> `
  --used-locate <entry_id> `
  --reason "<required when nothing was adopted/written/updated>"
```

Repeat `--linked-retrieval-id` for every RAG call integrated by this parent closeout. For parent-direct retrieval, copy the ID from the parent's RAG output. For delegated retrieval, copy the unchanged IDs from the KB scout brief. Never invent IDs or rerun RAG in the parent only to create telemetry.

When more than one receipt is linked, bind each adopted entry to its exact receipt; do not let the CLI infer a cross-product. For example:

```powershell
--adoption-binding '{"retrieval_id":"r-alpha","entry_id":"entry-alpha","effect":"decide"}'
```

The receipt hit must still identify the same entry revision (and, for new receipts, `record_uid`) at application time. A missing or stale hit is rejected before heat is written. Legacy receipts without `record_uid` remain readable and are checked against the revision they do advertise.

For `decide`, `fix`, and `write`, `application_target` and `plan_change_ref` are verifiable local evidence references, not labels. Each must name a readable file inside the current workspace, optionally followed by a JSON Pointer such as `artifacts/plan.json#/changes/0`; when a pointer is present, that field must exist. Closeout records the file SHA-256 and field existence. A non-empty string such as `test-plan:partial` or a missing path is unconfirmed. These references locate implementation evidence but cannot by themselves prove that the KB entry caused the change. Legacy rows remain readable; newly insufficient declarations remain unconfirmed.

Closeout verifies the live entry freshness, receipt revision and `record_uid`, receipt repository/branch scope, and both application references before calling `kb_update`. Return codes `7` (freshness), `8` (missing receipt), `9` (receipt identity/scope), `IdempotencyConflict`, and unknown exceptions are application-unconfirmed and never heat an entry. Only the explicit heat-write failure classification after successful verification may retain `application_status=applied` with `heat_status=failed`; it is recorded for recovery.

Use only classified adoption in the normal path:

- `--used-locate`: record without heat.
- `--used-decide`, `--used-fix`, `--used-write`: record and heat a fresh long-term record.
- No adopted record: provide a concise skipped reason.

Validate adopted IDs against retrieved hit IDs when available. Keep legacy `--used` only for compatibility tests.

Session briefs are short-term context for the last 1-2 days. Require an explicit meaningful `--session-brief-summary`, keep only a small current set per repo/branch, roll off replaced decisions, and never pass brief IDs into long-term heat. A brief must not match a future task solely through generic tags such as `study` or `recent-session`.

Default successful closeout is silent. Use `--verbose` for one minimal summary and `--debug` or `--stdout` for full events. Parameter, storage, lock, corruption, and long-term heat failures must remain actionable and non-zero. Reuse a stable closeout ID for safe retries; inspect `retry_safe` before retrying a partial failure.

For a closeout with `status=partial_failure`, repair the evidence or storage issue and run one new closeout with `--recovery-of <original-closeout-id>`. Recovery retries only the failed runtime applications, records its own result, and rejects a second recovery for the same original closeout. A storage/I/O failure is reported as a failed application and does not rewrite the entry as `needs_recheck`.
