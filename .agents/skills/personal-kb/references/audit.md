# Runtime audit

Read this file only for explicit Personal KB quality, effectiveness, or runtime debugging. Runtime audit does not need a long-term RAG query unless record recall itself is under test.

Audit three independent layers:

1. Trigger and lifecycle: expected retrieval, per-turn missing closeout, and subagent boundary violations.
2. Retrieval value: persisted receipt hits, linked outcome events, locate/decide/fix/write adoption, rejected hits, and session-brief help.
3. Corpus quality: lifecycle status, duplicates, evidence alignment, freshness, resolvable paths, artifact-locator share, and sensitive content.

Use current session JSONL and runtime logs as evidence. Runtime and derived data are measurements, not durable facts.

```powershell
$SkillRoot = '<absolute path to the installed personal-kb directory>'
$Python = '<absolute path to a Python executable>'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
& $Python "$SkillRoot\scripts\kb_audit_codex_sessions.py" --last-days 2
& $Python "$SkillRoot\scripts\kb_record_codex_effectiveness.py" `
  --current-cutoff YYYY-MM-DD --strict-quality
& $Python "$SkillRoot\scripts\kb_audit_runtime_value.py" --last-days 2
& $Python "$SkillRoot\scripts\kb_four_metrics.py" --last-days 7
& $Python "$SkillRoot\scripts\kb_recall_eval.py"
```

The recall evaluation is a fixed-label, read-only blind test. Expected entry IDs never enter the query. `Recall@5` is macro relevant recall across cases, `MRR@5` uses the first relevant rank, and zero-hit means no labeled relevant record appeared in the top five. It must leave retrieval receipts, adoption heat, closeout logs, indexes, and all other storage files byte-for-byte unchanged.

The four value metrics are independent:

`--strict-quality` 默认只对规则生效后的质量窗口执行失败判定；当前 no-KB 子 Agent 防护的生效边界为 `2026-09-24T15:49:25Z`。完整历史计数仍写入 summary/legacy log，不会被删除或改写。需要审计历史债务时，显式传入 `--quality-since <ISO-8601>`（例如使用更早的时间），不要把历史债务与当前规则门禁混为一谈。

- **Recall**: use the fixed blind evaluation to measure whether relevant historical records were found. A recent closeout with `hit_count>0` is only an operational hit signal, not the Recall gate.
- **Adoption**: count only typed `decide`, `fix`, or `write` applications that are confirmed by `adopted_entry_ids`. `locate` finds current evidence but does not count as a changed decision. Report requested, confirmed, and unconfirmed adoption separately.
- **Outcome**: retain the raw `improved/unchanged/worsened/unknown` result for every outcome row, but attribute KB effect only when the exact `(retrieval_id, entry_id)` application is confirmed by a successful normal closeout's typed `decide`/`fix`/`write` adoption and `adopted_entry_ids`. `locate`, recovery, failed heat, declarations, and similar timestamps never confirm adoption. An outcome without that pair is `unknown` for the KB effect metric; missing either hard-error baseline is also `unknown`. `recurrence=not_observed` cannot substitute for a hard-error baseline.
- **User acceptance**: count only explicit `accepted`, `rejected`, or `mixed` verdicts. `mixed` belongs in the user-decision denominator. `AI同意`, an AI pixel pass, and `not_provided` are not user acceptance; report verdict coverage separately.

When many visual errors appear, first group them by responsibility layer and stable failure family. Keep one-off transport or request failures in runtime logs, update an existing durable record for a repeated root cause, and write a new or updated KB record only after the same family is verified across the required evidence. Do not copy the whole error list into the next Prompt.

Identity and pairing rules:

- Identify a rollout by the `session_meta.id` matching the UUID in its filename. Do not let embedded parent metadata replace the rollout's own identity.
- Keep root and subagent metrics separate even when they share a parent `session_id`.
- Link a delegated scout retrieval to the parent only through an exact runtime `retrieval_id`, an explicit parent closeout link, and the rollout `parent_thread_id`. Never guess a cross-rollout link from query similarity or timing alone.
- Pair retrieval and closeout by turn/query/call evidence; an old closeout elsewhere in a long session does not close a later retrieval.
- Pair an outcome only through its exact persisted `retrieval_id` and `entry_id`; never infer the link from similar text, paths, or timestamps.
- Count one unsuperseded `personal-kb.generation-outcome/v2` row as one generated artifact keyed by its output SHA. Count nested `applications[]` separately as KB applications, and count the review checklist once per output. Never turn five applications into five generations or multiply a 12-item review into 60 checks.
- Exclude v1 rows named by a v2 `supersedes_event_ids` list from current generation metrics while retaining them as history.
- Treat outcome acceptance, rejection, and recurrence as observed application feedback. Use it to trigger recheck and evidence maintenance; do not silently reinterpret it as proof that the durable record is universally true or false.
- Apply the requested date window to sessions and closeout rows.
- Treat explicit Personal KB runtime audits as direct session/runtime inspection, not as missed long-term RAG.

Metric semantics:

- Locate without heat is correct, not an error.
- Decide/fix/write without required heat is an error.
- The legacy `use_rate` field is retained for compatibility only; use the four-metric `adoption` result for decision change.
- Hits rejected with a non-empty reason are measured as rejection, not malformed closeout.
- Count real script execution, not text mentions or source-file reads.
- Do not count `kb_*.py --help` as retrieval, maintenance, or closeout usage.
- Count per-entry adoption as confirmed only when actual closeout JSON exposes successful IDs; keep silent-command `--used-*` values as requested/unconfirmed and report session briefs separately.
- Treat summaries generated before the current window as stale until rebuilt.

Keep main-session metrics separate from ordinary subagent behavior. Do not expose routine telemetry in normal answers; surface actionable findings only when the user asks for an audit.
