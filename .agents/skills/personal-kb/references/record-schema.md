# Durable record schema

Read this file only for add, update, supersede, import, or evidence-refresh work.

Use one of six kinds: `map`, `issue`, `pitfall`, `experience`, `requirement`, or `implementation`.

Every durable record needs:

- A short stable title and concise reusable conclusion.
- 2-8 aliases and 3-15 trigger terms.
- At least one current evidence pointer.
- No secret, credential, database URL, or raw internal endpoint.

Schema v3 keeps three identities separate:

- `record_uid`: stable record identity across bucket migration.
- `semantic_rev`: hash of reusable meaning; bucket, evidence coordinates, timestamps, heat, and telemetry do not change it.
- `evidence_rev`: hash of evidence coordinates and snapshots; evidence refresh can change it without changing meaning.

Evidence verification returns `fresh` for content matching current local HEAD and `fresh_worktree` for explicitly reviewed modified/staged content whose stored worktree SHA still matches. Both may be applied. `needs_recheck`, `dirty_worktree`, `diverged`, `unresolvable`, and `conflicted` block decide/fix/write heat until evidence is reviewed and refreshed. Do not label a reviewed worktree snapshot as committed evidence.

Use `source_paths` only for files that semantically support the conclusion. When a source is a frequently edited rule or instruction file, pin the sentences that actually support the record in `evidence_anchors` (`{"<source path>": ["<exact supporting sentence>"]}`, each at least 8 characters). Capture rejects anchors that are missing or trivial; afterwards an edit elsewhere in that file keeps the record `fresh`, and only changing or deleting an anchored sentence returns `needs_recheck`. Sources without anchors keep whole-file freshness. Anchors are evidence coordinates: they change `evidence_rev`, not `semantic_rev`. Use `evidence_refs` for commits or conversation evidence. A fresh snapshot of an unrelated file does not make a record trustworthy. If a user preference is also recorded in a current state file, point to that file.

Records that only locate generated or derived artifacts must use `kind=map` and `artifact_locator=true`. Keep technical facts and user-confirmed decisions in separate records backed by code, config, logs, tests, current documentation, or explicit conversation evidence.

Use PowerShell UTF-8 base64 rather than browser-only `btoa`:

```powershell
$SkillRoot = '<absolute path to the installed personal-kb directory>'
$Python = '<absolute path to a Python executable>'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$entry = @{
    kind = 'requirement'
    title = '<stable title>'
    story = '<verified reusable conclusion>'
    aliases = @('<alias-1>', '<alias-2>')
    trigger_terms = @('<anchor-1>', '<anchor-2>', '<anchor-3>')
    source_paths = @('<current evidence file>')
}
$json = $entry | ConvertTo-Json -Depth 8 -Compress
$payload = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json))
& $Python "$SkillRoot\scripts\kb_add.py" --entry-b64 $payload --smart-field-check
```

Prefer update over duplicate add. Use `--expected-rev` for optimistic concurrency. Refresh evidence only after reviewing current files. When replacing a decision, mark the old record `superseded` and link its replacement and reason.

Refresh an existing record through the update command so identity fields, evidence snapshots, index state, and optimistic concurrency stay consistent:

```powershell
& $Python "$SkillRoot\scripts\kb_update.py" update <entry-id> `
  --expected-rev <current-record-rev> --refresh-evidence `
  --repo <repo> --branch <branch>
```
