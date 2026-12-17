# ContextOS Phase 2: Architecture

Scope: components, contracts, pipelines, routing/compiling algorithms, ADRs, failure modes, layout. DB schema and MCP schemas are owned by other documents; tables are named by shared vocabulary only.

## 1. Component diagram

```
 SOURCES (read-only)                      CORE (ContextOS-owned SQLite, WAL)
 ┌──────────────────────┐   poll    ┌──────────────── worker (background) ───────────────┐
 │ Context Mode         │◄──mtime───┤ ingest ─► redact ─► classify ─► extract items ─►    │
 │ context.db (v11)     │           │   │                    │            relate/stale   │
 ├──────────────────────┤           │   ▼                    ▼               │           │
 │ Claude Code jsonl    │◄──mtime───┤ source_record   classification   item/relation     │
 │ transcripts          │           │ checkpoint                          summary (gen)  │
 └──────────────────────┘           │                  index (FTS5 refresh)              │
        ▲ adapters/*                └───────────────────────┬────────────────────────────┘
        │ implement SourceAdapter                           │ writes
        │                                         ┌─────────▼─────────┐
                                                  │  contextos.db     │
                                                  └─────────▲─────────┘
                                                            │ reads only (indexes, items, summaries)
 AGENT ──stdio──► mcp-server ──► route ──► retrieve (index) ──► compile ──► package + compile_log
                 (foreground; never reads source_record bodies by scan, never calls adapters)
 eval ── replays gold questions through route/compile, reads compile_log
```

Dependency rule (enforced by package boundaries): `adapters → core-types`; `worker → ingest/classify/index → store`; `mcp-server → route/compile → store`. `route/compile` never import `ingest` or any adapter.

## 2. Modules

| Module | Responsibility | Input | Output |
|---|---|---|---|
| adapters/* | Read one external source; map rows to `RawRecordDraft` | source path, checkpoint | drafts + new cursor |
| ingest | Pull from adapters, redact secrets, hash, dedupe, persist raw | drafts | `source_record`, `checkpoint`, `session`, `project` rows |
| classify | Multi-label categorisation + deterministic item extraction | source_record ids | `classification`, `item` (tier extracted), `relation` |
| index | Maintain FTS5 over redacted bodies, items, summaries | changed ids | FTS rows |
| summarize (in worker) | Optional session/project summaries | sessions, items | `summary` (tier generated) |
| route | Project id, intent, categories, candidate ranking | request | `RankedCandidate[]` |
| compile | Budget packing, dedup, ordering, references | candidates, budget | `ContextPackage`, `compile_log` |
| mcp-server | Stdio MCP, input validation, per-project ACL | tool call | tool result |
| worker | Scheduler, job queue, retries, staleness/conflict pass | timers, mtime events | job runs |
| eval | Gold set replay, precision/recall, token accounting | gold file | report |

### 2.1 Interfaces (TypeScript signatures, no implementation)

```ts
type Tier = 'raw' | 'extracted' | 'generated';
type Category = 'architecture'|'development'|'debugging'|'research'|'planning'|'decisions'|'testing'|'general';
type Intent = 'resume'|'implement'|'debug'|'design'|'review'|'research'|'test'|'general';

// ---- Source adapter ----
interface AdapterInfo { kind: string; version: string; supportedSchema: string[] } // e.g. 'context-mode', ['11']
interface Cursor { value: string; sourceEpoch: string }  // seq or file:offset; epoch = db identity (inode/creation hash)
interface RawRecordDraft {
  sourceRecordKey: string;        // stable within source: e.g. `${projectKey}:${seq}`, `${sessionId}:${uuid}`
  projectHint: { gitCommonDir?: string; cwd?: string; worktree?: string; sourceProjectKey?: string };
  sessionKey: string; agent?: string; role: 'user'|'assistant'|'tool'|'system';
  kind: string; occurredAt: number; body: string; meta: Record<string, unknown>;
}
interface PullResult { records: RawRecordDraft[]; next: Cursor; reset?: 'purged'|'recreated'|'none' }
interface SourceAdapter {
  info(): AdapterInfo;
  probe(location: string): Promise<{ ok: true; schema: string } | { ok: false; error: AdapterError }>;
  pull(location: string, from: Cursor | null, limit: number): Promise<PullResult>;
  changed(location: string, since: number): Promise<boolean>;   // cheap mtime check
}
type AdapterError = { code: 'SCHEMA_UNSUPPORTED'|'LOCKED'|'NOT_FOUND'|'CORRUPT'|'PARSE'; detail: string; retryable: boolean };

// ---- Classifier ----
interface ClassifyResult {
  labels: { category: Category; confidence: number; ruleId: string; engine: 'rules'|'local-model'|'llm' }[];
  items: { kind: 'decision'|'issue'|'implementation'|'dependency'|'constraint'|'fact';
           text: string; span: [number, number]; ruleId: string; confidence: number }[];
}
interface Classifier { id: string; version: string; classify(rec: StoredRecord): Promise<ClassifyResult> }

// ---- Indexer ----
interface Indexer {
  upsert(docs: { docId: string; projectId: string; tier: Tier; text: string; fields: Record<string,string> }[]): Promise<void>;
  remove(docIds: string[]): Promise<void>;         // only for derived docs, never raw
  search(q: { projectId: string; text: string; categories?: Category[]; tiers?: Tier[]; limit: number }): Promise<Hit[]>;
}
interface Hit { docId: string; bm25: number; snippet: string }

// ---- Router ----
interface RouteRequest { cwd?: string; projectId?: string; query?: string; tool: string; budgetTokens: number; agent?: string }
interface RouteResult { projectId: string; intent: Intent; categories: Category[]; candidates: RankedCandidate[]; trace: RouteTrace }
interface RankedCandidate { ref: SourceRef; kind: string; tier: Tier; text: string; score: number;
                            components: { rel: number; rec: number; auth: number; dep: number } }
interface Router { route(req: RouteRequest): Promise<RouteResult> }

// ---- Compiler ----
interface SourceRef { project: string; session?: string; record?: string; item?: string; tier: Tier; at: number }
interface ContextPackage { projectId: string; sections: { title: string; entries: { text: string; ref: SourceRef; flags: string[] }[] }[];
                           tokensEstimated: number; tokenEstimator: string; truncated: boolean; compileId: string }
interface Compiler { compile(r: RouteResult, budgetTokens: number): Promise<ContextPackage> }
```

### 2.2 Error and idempotency rules
- **Ingest idempotency**: unique key `(source, sourceRecordKey)`; re-pulling the same range is a no-op (`INSERT ... ON CONFLICT DO NOTHING`). Cursor advances in the same transaction as the inserted batch; crash = replay, never loss or duplicate.
- **Raw immutability**: no UPDATE/DELETE path exists for `source_record` in the store API. If a source row changes (Context Mode `accessed_at`), ignore non-content columns; content change with same key → store as new record with `supersedes` relation (ASSUMPTION: rare).
- **Derived idempotency**: classification/item rows keyed by `(record_id, classifier_id, classifier_version, ruleId)`. Version bump → re-derive into new rows, old rows marked superseded; never overwrite in place.
- **Errors**: adapters return typed `AdapterError`; `SCHEMA_UNSUPPORTED` disables that source and surfaces in health status (no partial reads). `LOCKED` → backoff retry. `PARSE` on a single line → quarantine the line (store raw bytes with `parse_error` flag), continue.
- **Foreground**: router/compiler never throw to the agent for empty results; they return an empty package with `trace.reason`. Store errors → MCP error with code, no stack traces, no raw bodies.

## 3. Pipelines

### Background (worker)
| Stage | Trigger | Batch | Target |
|---|---|---|---|
| detect change | mtime poll 5 s (configurable), plus on MCP startup | n/a | <5 ms per source |
| ingest + redact | change detected | 500 records / txn | 1k records/s; ingest lag p95 < 30 s |
| classify (rules) + extract items | after ingest txn | same batch | <2 ms/record |
| index refresh | after classify | same batch | <1 ms/record |
| relate + stale/conflict | per touched project, debounced 30 s | project | <500 ms for 10k items |
| summarize (optional) | session idle 10 min or 200 new records | session | async, no target; off by default if model needed |

Worker runs in-process with the MCP server by default (single binary for MVP) on a separate event-loop queue with yielding every batch; can run standalone (`contextos worker`). Only one writer: a lock row/file prevents two workers on one DB.

### Foreground (mcp-server)
| Step | Target p95 (100k records, ASSUMPTION until Phase 4 bench) |
|---|---|
| project resolve | 2 ms |
| intent + category | 1 ms |
| FTS + item lookup | 30 ms |
| rank | 10 ms |
| compile + log | 20 ms |
| **total compile_agent_context** | **< 100 ms**; search tools < 50 ms |

Foreground reads only: FTS indexes, `item`, `summary`, `relation`, `classification`, and bounded snippets of `source_record` addressed by id (never a scan).

## 4. Context router algorithm

**4.1 Project identification** (first match wins):
1. Explicit `projectId` argument.
2. `cwd` → `git rev-parse --git-common-dir` (cached) → project with matching `gitCommonDir` (worktrees share a project, matching Context Mode semantics).
3. `cwd` longest-prefix match against known project roots.
4. Context Mode `projectKey` equality (`sha256(commondir)[:16]`).
5. Else: return `UNKNOWN_PROJECT` with list of candidate projects; never default to "all projects" (cross-project leak risk).

**4.2 Intent detection (rules, ordered, first-hit + tie to `general`)**: regex/keyword tables over `query` and tool name.
| Intent | Signals (examples) |
|---|---|
| resume | tool=`compile_agent_context` with no query; "continue", "where were we", "pick up" |
| debug | error, stack trace pattern, "fails", "bug", "exception", exit code |
| design | "architecture", "design", "should we", "approach", "trade-off" |
| implement | "add", "implement", "build", "refactor", file paths/extensions |
| test | "test", "coverage", "spec", "assert" |
| review | "review", "diff", "PR" |
| research | "compare", "options", "docs", URLs |
Tool-specific overrides: `get_architecture_decisions` → design; `get_recent_changes` → implement.

**4.3 Category selection**: static intent→category weights (config), e.g. debug → {debugging 1.0, testing 0.6, development 0.5, decisions 0.3}; design → {architecture 1.0, decisions 1.0, planning 0.6}; resume → {decisions 1.0, planning 0.8, development 0.7, debugging 0.5}. Categories with weight ≥ 0.3 are retrieved; weight feeds `rel`.

**4.4 Candidate generation**: union of (a) FTS hits on query terms (top 200), (b) open items in selected categories (top 100 by recency), (c) latest project + session summaries, (d) items of kind `constraint` and accepted `decision` regardless of query (always-on, capped 30). Candidates sharing `item` or near-duplicate hash collapse before ranking.

**4.5 Ranking formula**
```
score = w_rel*rel + w_rec*rec + w_auth*auth + w_dep*dep  - penalty
rel  = 0.7*norm(bm25) + 0.3*maxCategoryWeight(c, intent)      // norm: min-max within candidate set, 0 if no query
rec  = exp(-ln2 * age_days / halfLife[kind])                    // halfLife: decision 60d, issue 7d, impl 14d, fact 30d
auth = tierWeight[tier] * statusWeight[status] * confidence     // tier: extracted 1.0, generated 0.7, raw 0.8 (verbatim but unprocessed)
                                                                // status: open 1.0, resolved 0.6, superseded 0.1
dep  = min(1, Σ relationWeight over relations to items already selected or to files in query) // depends_on 1.0, implements 0.7, mentions 0.3
penalty = 0.5 if flagged stale; 0.3 if in unresolved conflict (still shown, see §6)
defaults: w_rel 0.40, w_rec 0.25, w_auth 0.20, w_dep 0.15   (config: contextos.config.json → ranking.weights, per-intent overrides allowed)
```
`dep` is computed iteratively (greedy: after picking each item, bump dep of neighbours) so related items cluster. Weights must sum to 1 (validated at load). Every candidate carries its components into `RouteTrace` for eval.

## 5. Context compiler

**Token estimation**: `ceil(chars/3.5)` labelled `estimator: "chars/3.5"` (brief rule 10); real counts only recorded in `compile_log` when a measured value is reported back. Reserve 5% of budget for headers/references.

**Packing**: greedy by `score / estTokens` (value density) within per-section caps; then a second pass fills leftover budget with highest absolute score. Long entries are truncated to a sentence boundary with `flags:['truncated']` and the reference retained; an entry is skipped rather than cut below 40 tokens.

**Dedup**: (1) exact: same `item` id or `content_hash` of normalised text; (2) near: 5-gram shingle Jaccard ≥ 0.8 → keep higher `auth`, then newer; (3) a summary is dropped if all its referenced items are already included.

**Section order and default caps (% of budget)**:
1. Project header (name, root, last activity, source health) 3%
2. Constraints and active decisions 25%
3. Open issues / current work 20%
4. Recent changes (implementation items, last N sessions) 20%
5. Relevant history (query hits) 25%
6. Conflicts/stale warnings 5% (always included if any exist, even over cap, max 3 entries)
Unused cap flows to the next section.

**Source reference format** (inline, compact, resolvable via `retrieve_session`):
`[ctx:<project>/<session8>#<record|item id>@<YYYY-MM-DD> <tier>]` e.g. `[ctx:p3f2/9a1c22e0#i:1842@2026-12-10 extracted]`. Generated entries are prefixed `(generated)`. Every entry has exactly one primary ref; items list their raw record ref in `retrieve_session` output, not inline.

**compile_log**: compileId, projectId, intent, request budget, estimated tokens, entries included/excluded counts, weights hash, duration, and (later) measured tokens.

## 6. Decision conflict and staleness detection

Runs in worker per touched project.
- **Supersession**: new `decision` item whose normalised subject (key noun phrase from rule extraction, e.g. "storage", "language") equals an existing open decision's subject and whose text differs → relation `supersedes` if the new one is from the user or an explicit "instead/switch to/replace" pattern; status of old → `superseded`.
- **Conflict**: same subject, both open, no supersede signal, opposite polarity ("use X" vs "don't use X") or different object (X vs Y) → relation `conflicts_with`, both flagged; surfaced in compiler §5 section 6 until a newer decision resolves it. Never auto-resolve generated vs extracted: extracted wins ranking, both shown.
- **Staleness**: decision flagged `stale` when (a) it references files/symbols not seen in any record for > staleDays (default 45) while project is active, (b) later implementation items mention a contradicting dependency (dependency item for Y after decision "use X" on same subject), or (c) its only source was purged upstream and never reconfirmed (informational flag only).
- All flags are derived rows (tier extracted, ruleId recorded) and reversible; nothing touches raw.

## 7. ADRs

| # | Title | Decision | Rationale |
|---|---|---|---|
| 1 | Process model | MCP server and worker in one Node process by default; worker also runnable standalone | Zero-ops for MVP; standalone mode for always-on ingest without an agent attached |
| 2 | Change detection | mtime polling (5 s) over watchers | Phase 1: no push channel; fs.watch unreliable on Windows for WAL files |
| 3 | Single DB vs per-project DB | One `contextos.db` with project_id column + per-project ACL check in store layer | Cross-project queries for `get_related_sessions` later; simpler migrations. Revisit if size > 5 GB |
| 4 | Cursor semantics | Opaque `{value, sourceEpoch}` owned by adapter | Context Mode uses seq; jsonl uses file+byte offset; epoch detects recreate/purge |
| 5 | Classifier engine | Rules only in MVP; plugin slot for local model; paid LLM off | Deterministic, testable, offline; brief decision 5 |
| 6 | Decision extraction source | Rules over user prompts, AskUserQuestion decisions, and transcript assistant text | Phase 1 finding: Context Mode lacks assistant output |
| 7 | Token estimator | chars/3.5, labelled; no tokenizer dependency | Brief rule 10; avoids model-specific tokenizer lock-in |
| 8 | Ranking weights | Linear weighted sum, config-driven, per-intent overrides | Explainable, tunable by eval; learn-to-rank deferred |
| 9 | Redaction timing | At ingest, before FTS; store original hash only | Secrets never reach index or agent; brief decision 8 |
| 10 | Schema migrations | `PRAGMA user_version` in ContextOS DB, forward-only, refuse newer | Mirrors upstream pattern; safe downgrade detection |
| 11 | Unknown project | Error with candidates, no global fallback | Prevent cross-project context leakage |
| 12 | Adapter loading | Static registry of in-repo packages in MVP; dynamic plugins later | Avoids executing arbitrary code paths; supply-chain safety |

## 8. Failure modes and mitigations

| Failure | Detection | Mitigation |
|---|---|---|
| Context Mode schema bump (user_version ≠ 11) | `probe()` | Adapter disabled, health warning; other sources continue |
| Upstream purge / DB recreated | max(seq) < cursor or epoch change | Re-baseline cursor, keep existing raw copies, mark `source_deleted` flags |
| Transcript format change | unknown line types / parse errors rate > 5% | Quarantine lines, alert in health, continue known types |
| SQLITE_BUSY on source | `LOCKED` | Read-only open, busy_timeout 5 s, exponential backoff |
| Two workers on one DB | writer lock | Second becomes read-only foreground |
| Worker crash mid-batch | txn rollback | Cursor in same txn → replay |
| Ingest backlog (huge first import) | lag metric | Chunked import, newest-first for foreground usefulness, progress in health |
| Secret missed by redactor | eval secret-canary tests | Patterns + entropy check; re-redaction job writes new redacted body version, purges FTS rows |
| Wrong project routed | eval + trace | Strict resolution order, no fallback, project in every ref |
| Stale/false decision extraction | conflict pass, low confidence | Confidence threshold for "active decisions" section (≥0.6), tier flags, refs to raw |
| Budget overflow (estimate error) | measured vs estimated in compile_log | 5% reserve; adjust ratio from measured data |
| DB growth | size metric | Raw kept (brief 7); FTS can be rebuilt; optional archive export later |
| Foreground slow at scale | p95 metric | Phase 4 benchmark gate; precomputed project summary cache |

## 9. Repo / package layout (pnpm workspaces, ASSUMPTION: pnpm; npm workspaces acceptable)

```
contextos/
  packages/
    core-types/        # shared types above, zero deps; versioned contract for adapters
    store/             # SQLite access, migrations, ACL guard, the only DB writer API
    adapter-context-mode/
    adapter-claude-transcript/
    redact/            # secret patterns + entropy, pure
    classify/          # rule engine + rule packs (json/ts), classifier plugin slot
    index/             # FTS5 indexer behind Indexer interface (embeddings impl later)
    route/             # project resolve, intent, categories, ranking
    compile/           # packing, dedup, refs, compile_log
    worker/            # scheduler, jobs, relate/stale/conflict pass
    mcp-server/        # stdio MCP, tool handlers -> route/compile/store
    eval/              # gold set runner, benchmark harness
  apps/
    contextos-cli/     # `contextos serve|worker|ingest|doctor|eval`; bundles packages
  config/contextos.config.example.json
  rules/               # versioned rule packs (classification, intent, extraction)
```
Independent deployability: each package publishes its own build with only `core-types` + `store` as shared deps; adapters depend on `core-types` only (can be shipped/updated separately); `mcp-server` and `worker` are separately startable entry points over the same DB; swapping `index` (FTS5 → hybrid) requires no change to `route` because it consumes the `Indexer` interface. Lint rule (dependency-cruiser) enforces: no import of `adapter-*` or `worker` from `route`, `compile`, `mcp-server`.

---
Summary:
1. Single-process MCP+worker over one SQLite DB; adapters behind `SourceAdapter` with opaque epoch-aware cursors; raw immutable, derived rows versioned by classifier/rule version.
2. Router: strict project resolution (no global fallback), rule-based intent → category weights, linear ranking rel/rec/auth/dep (0.40/0.25/0.20/0.15, configurable).
3. Compiler: value-density packing in 6 capped sections, 3-level dedup, `[ctx:project/session#id@date tier]` refs, labelled chars/3.5 estimates.
4. Open questions: Is one shared DB across projects acceptable vs per-project files (ADR 3)? Is pnpm OK? Should the worker run standalone (always-on) by default instead of in-process?
5. Open questions: Default token budget per compile (proposed 4k)? Staleness threshold 45 days and decision half-life 60 days need validation in Phase 4 eval.
