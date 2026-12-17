# 02 Schema notes (ContextOS store v1)

DDL: `02-schema.sql`, validated on node:sqlite (Node 26, SQLite 3.54.1), both in-memory and as a WAL file. There is one DB per install, with rows scoped by `project_id`. Times are epoch ms and hashes are sha256 hex. Tables are STRICT.

## Tables
| Table | Purpose | Tier |
|---|---|---|
| schema_migration | Migration audit; `PRAGMA user_version` is authoritative | - |
| project, project_acl | Project (key = Context Mode projectKey rule) and per-project roles | - |
| source | Adapter instance (adapter, locator, upstream schema version) | - |
| session | Upstream session; `parent_session_id` for subagents | - |
| ingest_run | One ingest pass with counters | - |
| source_record | Verbatim, redacted upstream record; append-only | raw |
| source_tombstone | Upstream purged this ref; our copy is kept | - |
| checkpoint, source_anomaly | Cursor and fingerprint per (source, stream); detected anomalies | - |
| classification | record x category, confidence, classifier, rule_id | extracted/generated |
| item, item_evidence | Knowledge units with spans pointing to raw | extracted/generated |
| summary, summary_input | Versioned summaries plus their input manifest | generated |
| relation | Typed edges (graph extension point) | extracted/generated |
| compile_log | Per-MCP-call routing and token accounting | - |
| record_fts, item_fts, summary_fts | FTS5 external-content indexes, porter unicode61, synced by triggers | - |

## Idempotent ingest
- The key is `UNIQUE(source_id, source_ref, content_hash)`. Ingest uses `INSERT ... ON CONFLICT DO NOTHING`, so a re-read is a no-op.
- `source_ref` is `events:<seq>` (Context Mode) or `<jsonl-rel-path>#<uuid>` (transcript).
- If the same ref arrives with a new hash, it is stored as a new row with `version+1` (`UNIQUE(source_id, source_ref, version)`). A `hash_changed` anomaly is recorded and old versions are kept. Readers take `max(version)`. This covers the possibility that Context Mode updates rows (unverified, Phase 1).
- `content_hash` is computed over the original body. `redacted_hash` is computed over the stored body. Because dedupe uses `content_hash`, changing the redaction rules does not create duplicates.

## Provenance and versioning
- Each raw row carries its source, session, ingest_run, source_ref, stream_key, source_seq, occurred_at, ingested_at, upstream_meta and redaction_ruleset.
- Derived rows carry rule_id or generator, plus generator_version, prompt_hash and timestamps. `item_evidence` stores spans as offsets into `body_redacted`, with role primary, support or contradicts.
- Item text is immutable by convention. A changed statement becomes a new item, linked by a `relation(type='supersedes')` row, and the old item gets `status='superseded'`. Dedupe: `UNIQUE(project_id, kind, dedupe_key)`.
- Summaries are versioned per scope. The partial unique index `ux_summary_current` allows only one current row per scope. `input_hash` and `input_max_record_id` detect staleness.

## Authority tier enforcement
- Raw is enforced by structure: it exists only in `source_record`, and derived tables reject `tier='raw'`.
- CHECK constraints (all negative-tested):
  - An extracted item needs `rule_id` and `primary_record_id`, and no generator.
  - A generated item needs a `generator`.
  - The classifier `rules` must produce extracted rows with a rule_id. Model classifiers must produce generated rows.
  - `summary.tier` must be `'generated'`.
  - An extracted relation needs a rule_id. A generated relation needs a generator.
- Raw immutability: the ingest module has no UPDATE or DELETE path. `ON DELETE RESTRICT` foreign keys block deleting any raw row that is referenced (tested). ASSUMPTION: the brief limits triggers to FTS sync, so there is no RAISE guard trigger, and unreferenced raw rows are protected only by the app.
- `compile_log.included` records the tier of every unit returned, so agent output can label generated content.

## Redaction
- Only `body_redacted` is persisted; the plaintext is never stored.
- `redactions` is JSON `[{rule_id,start,end,kind}]` with offsets into the redacted body. Secrets are never stored, not even as hashes, because short secrets are brute-forceable.
- A CHECK keeps `redaction_count` consistent with `redactions`.
- FTS sees only redacted text, and `compile_log.request` is redacted before insert.
- Every router query filters by `project_id`. `project_acl` is checked at the MCP boundary.

## Checkpoints and purge detection
`checkpoint(source_id, stream_key)`: Context Mode uses `stream_key=''` with a `seq` cursor. Transcripts get one row per jsonl file, using a byte_offset or line cursor. Each poll runs these steps:
1. Check the mtime of the db, `-wal` or jsonl file. If it is unchanged, skip.
2. Check `user_version` against the adapter allow-list. On a mismatch, mark the run `refused` and record a `schema_version_unknown` anomaly.
3. Compare the fingerprint (creation time plus first-row hash). A change raises `file_recreated`.
4. If `max(seq) < cursor` or the row count dropped, raise a `purge` or `cursor_regression` anomaly, tombstone the missing refs, and re-baseline. Raw and derived data are kept.
5. Insert the new rows and advance the cursor in one transaction, so a crash cannot skip or double-count rows.

## Router query patterns (EXPLAIN QUERY PLAN verified, no full scans or temp sorts)
| MCP tool | Index |
|---|---|
| search_project_context | FTS5 MATCH, join on rowid, filter by project_id, order by bm25 |
| (category routing) | idx_class_route (covering) |
| retrieve_session | idx_record_session_seq (covering) |
| get_project_summary | ux_summary_current |
| get_architecture_decisions | idx_item_route (project, kind, status, last_seen_at) |
| get_implementation_history | idx_item_history (covering) |
| get_related_sessions | relation autoindex (src) + idx_relation_dst |
| get_recent_changes | idx_record_project_time, idx_item_recent |
| compile_agent_context | the above, plus a compile_log insert |

ASSUMPTION: filtering FTS results by project via a join is fast enough. Re-check at 100k rows in Phase 4; if not, add an UNINDEXED project_id column to FTS or use per-project FTS tables.

## Retention
- Raw records, tombstones, items, relations and summaries are kept forever. Non-current summary versions can be pruned.
- `compile_log`, `ingest_run` and resolved anomalies are kept for 90 days (ASSUMPTION), deleted by an index-driven sweep.
- Derived data can always be rebuilt from raw for a given generator_version.
- The worker runs `PRAGMA optimize` and FTS `optimize` periodically.
- Migrations:
  - If `user_version` is below the code version, apply each step in its own transaction.
  - If it is above, refuse to open with SCHEMA_STALE.
  - `foreign_keys` and `busy_timeout` must be set on every connection.

## Intentionally deferred
- **Graph:** only `relation` exists. Its polymorphic ids have no foreign keys, so integrity is checked by eval.
- **Embeddings:** a later table `embedding(owner_type, owner_id, model, dim, vector BLOB, content_hash)`, added only if the Phase 4 benchmark shows FTS5 is not enough.
- **Trigram FTS:** for code identifiers, if they miss in the benchmark.
- **Also deferred:** multi-user auth, encryption at rest (node:sqlite has no SQLCipher), and cross-project relations.

## Open questions
1. Allow RAISE guard triggers on `source_record` as defence in depth?
2. Keep one DB per install (current) or switch to one DB per project?
3. Is 90-day log retention acceptable?
