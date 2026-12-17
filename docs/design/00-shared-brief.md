# ContextOS Phase 2 shared brief (all design agents read this first)

Also read: ../phase1-repository-analysis.md (verified facts about Context Mode; do not contradict it).

## Goal
ContextOS: local-first, independent context layer for AI agents. Capture once, organize continuously, retrieve selectively, reuse everywhere. Agent joins a project and gets a compact, source-referenced, token-budgeted context package instead of re-reading history.

## Fixed decisions (do not reopen; mention only if you find a hard conflict)
1. Independent core + pluggable **source adapters**. Adapter #1 = Context Mode (read-only SQLite, cursor on events.seq, check PRAGMA user_version, detect purge). Adapter #2 = Claude Code transcript jsonl (likely holds assistant text; unverified). Core never touches adapter internals.
2. Storage: SQLite (node:sqlite built in, Node 26 installed) + FTS5 first. Embeddings (local) and graph are OPTIONAL later; add only if the Phase 4 benchmark shows FTS5 insufficient. No extra database server.
3. Implementation language: TypeScript on Node (Windows 10 host; python on this machine is unverified). MCP server over stdio first.
4. Three authority tiers on every stored fact: `raw` (verbatim source record, immutable), `extracted` (deterministic rule output, links to raw), `generated` (summary or model output, flagged, never overwrites raw).
5. Classifier: deterministic rules first, optional local model, optional paid LLM (off by default). Multi-label: architecture, development, debugging, research, planning, decisions, testing, general.
6. Background pipeline (ingest, classify, summarize, index, relate, detect stale/conflicting decisions) vs foreground pipeline (route, retrieve, compile). Foreground must never scan raw history.
7. Raw records are never modified or deleted by ContextOS; if the source purges, ContextOS keeps its copy (tombstone flag on source side).
8. Secrets: redact at ingest, keep both content_hash of original and redacted body; access control per project.
9. MVP excludes: knowledge graph, predictive retrieval, dashboard, GitHub integration, multi-agent auth. Leave extension points only (provenance, versioning, relations table).
10. Token claims only from measured model requests; estimates must be labelled.

## Shared vocabulary (use these exact names so documents stay consistent)
Entities: project, session, source (adapter instance), source_record (raw, immutable), classification (record x category, with confidence and rule id), item (kind: decision | issue | implementation | dependency | constraint | fact; tier extracted|generated; status: open|resolved|superseded), summary (generated), relation (src, dst, type), checkpoint (per source cursor), compile_log (token accounting).
Modules: ingest, classify, index, route, compile, mcp-server, worker (background scheduler), eval.
MCP tools (names fixed): search_project_context, retrieve_session, get_project_summary, get_architecture_decisions, get_implementation_history, get_related_sessions, get_recent_changes, compile_agent_context.

## Output rules
Write ONLY your assigned file(s) into this phase2 folder. Be dense: tables and bullets, no filler, no restating this brief. Mark assumptions as "ASSUMPTION". Do not write application code (Phase 3). Finish with a 5-line summary as your final message including open questions for the user.
