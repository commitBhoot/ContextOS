# ContextOS Phase 2: MCP tool contract (v1)

Transport: MCP over stdio. All 8 tools are foreground-pipeline only: they read the ContextOS index (never raw source DBs, never raw history scans). Schemas below are JSON Schema fragments, abbreviated (`type` omitted where obvious).

## 1. Common conventions

### 1.1 Shared input fields (reused by name in every tool)
| Field | Schema | Default | Notes |
|---|---|---|---|
| `project` | string (project id or slug) | server's bound project | Required if server is bound to more than one project; else optional |
| `token_budget` | int 100..8000 | 1500 | Cap on response body size, counted by the ContextOS tokenizer (ASSUMPTION: a fixed approximate tokenizer; the figure is labelled an estimate, see 1.5) |
| `limit` | int 1..50 | 10 | Max items per page |
| `cursor` | string (opaque) | none | From previous `next` |
| `since` / `until` | ISO-8601 string or duration (`7d`, `36h`) | none | Filters on item/record timestamp |
| `categories` | array of enum: architecture, development, debugging, research, planning, decisions, testing, general | all | OR-match against classification labels |
| `tiers` | array of enum raw, extracted, generated | extracted, raw | `generated` is opt-in for search tools, default-on for summary tools |
| `min_score` | number 0..1 | 0 | Optional filter |

### 1.2 Shared output item (compact)
```
Item = { id: string, tier: "raw"|"extracted"|"generated", cat: string[],
         score: number, ref: string, ts: string, text: string,
         kind?: string, status?: string, conf?: number }
```
- `id`: stable ContextOS id (`sr_` source_record, `it_` item, `su_` summary).
- `cat`: category labels (max 3, highest confidence first). `score`: 0..1, relevance (search) or confidence-weighted rank (lists), rounded to 2 decimals.
- `ref` (source_ref): `adapter:session:locator`, for example `cm:8f2a:seq=4121` (Context Mode seq) or `cc:8f2a:uuid=ab12` (transcript line). Every extracted/generated item resolves to one or more raw refs via `retrieve_session` or `ref` lookup.
- `ts`: UTC ISO-8601 of the source event (not ingest time).
- `text`: truncated to `max_text_chars` (server cap 600) with an ellipsis marker `…[+N]`; full text via `retrieve_session`.
- `kind`/`status`: only on items of the `item` entity (decision, issue, implementation, dependency, constraint, fact; open|resolved|superseded). `conf`: classifier confidence, present only when below 0.7 (keeps output small).

### 1.3 Shared output envelope
```
{ v: "1", items: Item[], next?: string, total?: int, trunc?: bool,
  tok: { used: int, budget: int, est: true }, warn?: string[] }
```
`next` absent means last page. `total` is optional (omitted when costly). `trunc: true` means the budget or the response cap cut results.

### 1.4 Errors (MCP `isError: true`, body `{ code, msg, hint? }`)
| Code | Meaning |
|---|---|
| `INVALID_ARGUMENT` | Schema violation; `hint` names the field |
| `PROJECT_NOT_FOUND` | Unknown project id/slug |
| `PROJECT_FORBIDDEN` | Caller not authorised for that project (see 1.6) |
| `NOT_FOUND` | session_id / item id unknown within the project |
| `CURSOR_EXPIRED` | Cursor invalid or index changed incompatibly; restart query |
| `BUDGET_TOO_SMALL` | token_budget below the minimum needed for one item; `hint` gives minimum |
| `INDEX_NOT_READY` | Project has no completed ingest/index yet (first run) |
| `INDEX_STALE` (warning, not error, in `warn`) | Worker is behind source by more than a threshold |
| `UNSUPPORTED_VERSION` | Client requested an unsupported tool contract version |
| `INTERNAL` | Unexpected failure; no partial data returned |

### 1.5 Response size caps and token accounting
- Hard cap per response: 8,000 tokens and 32 KB, whichever first; `token_budget` can only lower it. Per-item `text` cap 600 chars. `limit` max 50.
- Items are packed in rank order until the budget is reached; the last item is dropped, not cut mid-sentence, then `trunc: true`.
- `tok.used` is an estimate (`est: true`) from the ContextOS tokenizer. Measured model-request token claims are made only by `eval`/`compile_log` (fixed decision 10); the API never presents estimates as measurements.
- Each call writes a `compile_log` row (tool, args hash, tok.used, item count, latency).

### 1.6 Project authorization
- Every call is scoped to exactly one project. The server holds a project allow-list from local config (ASSUMPTION: single local user, so MVP authorization is a static allow-list per server instance, not per-agent identity; multi-agent auth is excluded from MVP).
- A project filter is applied in the SQL layer on every query (not post-filtered). Cross-project results are impossible by construction; `retrieve_session` checks the session belongs to the project.
- Redacted bodies only are returned; original (pre-redaction) text is never exposed through MCP.

### 1.7 Idempotent, read-only guarantee
All 8 tools are read-only with respect to source records and items: no tool writes raw, extracted or generated content, and repeated identical calls return identical results while the index is unchanged (ties broken by `ts`, then `id`). Only side effect: an append to `compile_log` (telemetry, annotated `readOnlyHint: true, idempotentHint: true` in MCP tool annotations since it is non-semantic). Tools never trigger ingest or summarisation; `INDEX_STALE` is reported instead.

### 1.8 Provenance display
- Every item carries `tier` and `ref`. `generated` items additionally have `text` prefixed `[gen]` and a `src` array (up to 5 raw/extracted ids it was derived from) so the agent can verify.
- `extracted` items carry `ref` to the raw record and are not prefixed. `raw` items are verbatim (post-redaction).
- Redaction is shown as `[REDACTED:type]` inline; `warn` includes `redacted:N` when any applied.
- Generated content never overrides raw: if a generated summary conflicts with an extracted item, both are returned and `warn` contains `conflict:<id>`.

### 1.9 Versioning
- Contract version string `v` in every response (`"1"`); tool names are frozen for v1. Additive changes (new optional input/output fields, new enum values for output only) keep v1; clients must ignore unknown fields.
- Breaking changes ship as a new major (`v2`) selectable by an optional `contract` input field (default `"1"`) for one release overlap; unsupported value returns `UNSUPPORTED_VERSION`. Tool descriptions state the version and deprecation date.
- Output schema is published through MCP `outputSchema` for each tool.

## 2. Tools

### 2.1 search_project_context
Purpose: ranked lexical (FTS5) search across the project index for a free-text question; the default "find it" tool.
Input: `{ project?, query: string(1..500), categories?, tiers?, since?, until?, min_score?, limit?, cursor?, token_budget? }`. Required: `query`.
Output: envelope (1.3) with `items` ranked by BM25 normalised to `score`. Optional `facets: {cat: {name: count}}` when `facets: true` input.
Errors: common, plus none specific.
Example:
```
call: { "query": "why sqlite instead of postgres", "categories": ["decisions"], "limit": 2, "token_budget": 600 }
resp: { "v":"1","items":[
 {"id":"it_91","tier":"extracted","cat":["decisions","architecture"],"score":0.91,"ref":"cc:8f2a:uuid=ab12","ts":"2026-12-10T09:14:00Z","kind":"decision","status":"open","text":"Use SQLite+FTS5; no DB server."},
 {"id":"sr_204","tier":"raw","cat":["planning"],"score":0.62,"ref":"cm:8f2a:seq=4121","ts":"2026-12-10T09:02:11Z","text":"Q: DB? -> A: SQLite"}],
 "next":"c_7Hq","tok":{"used":96,"budget":600,"est":true}}
```

### 2.2 retrieve_session
Purpose: fetch one session by id: its generated summary, extracted items, or raw records (drill-down from any `ref`).
Input: `{ project?, session_id: string, view: "summary"|"items"|"raw" (default "summary"), categories?, around_ref?: string, limit?, cursor?, token_budget? }`. Required: `session_id`. `around_ref` returns records adjacent to a given ref (context window).
Output: envelope plus `session: { id, agent, start, end, n_records, cats: string[] }` on first page.
Errors: `NOT_FOUND`, `PROJECT_FORBIDDEN`.
Example:
```
call: { "session_id": "8f2a", "view": "items", "limit": 2 }
resp: { "v":"1","session":{"id":"8f2a","agent":"claude-code","start":"2026-12-10T08:50:00Z","end":"2026-12-10T10:30:00Z","n_records":212,"cats":["architecture","planning"]},
 "items":[{"id":"it_91","tier":"extracted","cat":["decisions"],"score":0.8,"ref":"cc:8f2a:uuid=ab12","ts":"2026-12-10T09:14:00Z","kind":"decision","status":"open","text":"Use SQLite+FTS5; no DB server."}],
 "next":"c_9Ab","tok":{"used":210,"budget":1500,"est":true}}
```

### 2.3 get_project_summary
Purpose: compact project orientation: goal, stack, open issues, key constraints, current state. Pre-computed (generated tier) with extracted facts as backing.
Input: `{ project?, sections?: array of enum overview|stack|open_issues|constraints|status (default all), token_budget? }`.
Output: `{ v, summary: [{ section, tier, text, src: string[] }], as_of: ts, stale?: bool, tok }`. No pagination (bounded).
Errors: `INDEX_NOT_READY`. If no summary generated yet, returns extracted facts only with `warn:["no_generated_summary"]`.
Example:
```
call: { "sections": ["status"], "token_budget": 300 }
resp: { "v":"1","summary":[{"section":"status","tier":"generated","text":"[gen] Phase 2 design in progress; ingest and MCP contract specified.","src":["it_91","su_12"]}],"as_of":"2026-12-15T08:00:00Z","tok":{"used":58,"budget":300,"est":true}}
```

### 2.4 get_architecture_decisions
Purpose: list decision items (kind=decision, category architecture/decisions) with status, so the agent does not re-open settled choices or contradict superseded ones.
Input: `{ project?, status?: array open|resolved|superseded (default open,resolved), topic?: string, since?, limit?, cursor?, token_budget? }`.
Output: envelope; each item has `kind:"decision"`, `status`, optional `supersedes: id`, `conflicts: id[]` (stale/conflict detection output).
Errors: common.
Example:
```
call: { "topic": "storage", "status": ["open","resolved"], "limit": 1 }
resp: { "v":"1","items":[{"id":"it_91","tier":"extracted","cat":["decisions","architecture"],"score":0.9,"ref":"cc:8f2a:uuid=ab12","ts":"2026-12-10T09:14:00Z","kind":"decision","status":"open","text":"Use SQLite+FTS5; no DB server."}],"tok":{"used":70,"budget":1500,"est":true}}
```

### 2.5 get_implementation_history
Purpose: how a file, module or feature evolved: edits, commands, errors, fixes in time order.
Input: `{ project?, path?: string, topic?: string, kinds?: array implementation|issue|dependency, since?, until?, order?: "asc"|"desc" (default desc), limit?, cursor?, token_budget? }`. At least one of `path` or `topic` required.
Output: envelope; items sorted by `ts`; `path` echoed per item when known (`p` field).
Errors: `INVALID_ARGUMENT` if neither `path` nor `topic`.
Example:
```
call: { "path": "src/ingest/cm-adapter.ts", "limit": 2 }
resp: { "v":"1","items":[{"id":"it_140","tier":"extracted","cat":["development"],"score":0.7,"ref":"cm:8f2a:seq=4390","ts":"2026-12-11T14:00:00Z","kind":"implementation","p":"src/ingest/cm-adapter.ts","text":"edit: add user_version check"}],"next":"c_x1","tok":{"used":64,"budget":1500,"est":true}}
```

### 2.6 get_related_sessions
Purpose: find sessions similar to a session or a query (shared files, shared items, FTS similarity, relation table).
Input: `{ project?, session_id?: string, query?: string, since?, limit? (default 5, max 20), token_budget? }`. Exactly one of `session_id`, `query`.
Output: `{ v, sessions: [{ id, score, ref, ts, cat, why: string[], text }], tok }` where `why` lists up to 3 reasons (`shared_path:src/x.ts`, `fts`, `relation:it_91`). `text` is the generated session summary (`[gen]`) or first prompt if none.
Errors: `NOT_FOUND`, `INVALID_ARGUMENT`.
Example:
```
call: { "session_id": "8f2a", "limit": 1 }
resp: { "v":"1","sessions":[{"id":"31bc","score":0.74,"ref":"cc:31bc:start","ts":"2026-12-12T10:00:00Z","cat":["architecture"],"why":["shared_path:src/ingest","relation:it_91"],"text":"[gen] Adapter contract design."}],"tok":{"used":55,"budget":1500,"est":true}}
```

### 2.7 get_recent_changes
Purpose: what changed in the project since a point in time (new decisions, resolved issues, edits, status shifts); the "catch me up" tool.
Input: `{ project?, since: string (required), kinds?: array, categories?, group_by?: "none"|"session"|"kind" (default "kind"), limit?, cursor?, token_budget? }`.
Output: envelope; with `group_by`, `items` hold a `g` group key. Also `since_resolved: ts`.
Errors: `INVALID_ARGUMENT` (bad `since`).
Example:
```
call: { "since": "24h", "kinds": ["decision","issue"], "limit": 2 }
resp: { "v":"1","since_resolved":"2026-12-14T08:00:00Z","items":[{"id":"it_150","tier":"extracted","cat":["debugging"],"score":0.8,"ref":"cm:8f2a:seq=4402","ts":"2026-12-15T07:30:00Z","kind":"issue","status":"resolved","g":"issue","text":"SCHEMA_STALE on user_version 12"}],"tok":{"used":60,"budget":1500,"est":true}}
```

### 2.8 compile_agent_context
Purpose: the flagship tool. Given a task description, route, retrieve and compile one token-budgeted, source-referenced context package (summary, relevant decisions, recent changes, related history), deduplicated.
Input:
```
{ project?, task: string(1..1000), token_budget?: int 500..8000 (default 3000),
  categories?, since?, include?: array of enum summary|decisions|history|changes|sessions (default all),
  format?: "structured"|"markdown" (default "markdown"), min_tier?: "extracted"|"generated" }
```
Output: `{ v, task_cats: string[] (routing result), sections: [{ name, items: Item[] }] | md: string, omitted: { n: int, hint: string }, tok: { used, budget, est }, log_id }`. `omitted` says how many candidates were dropped for budget and which tool to call for more. `log_id` references the `compile_log` row for evaluation.
Errors: common, `BUDGET_TOO_SMALL`, `INDEX_NOT_READY`.
Behaviour: budget split by section weights chosen by route (ASSUMPTION: default decisions 30%, summary 20%, history 30%, changes 20%); never exceeds budget; items identical across sections appear once.
Example:
```
call: { "task": "add purge detection to the Context Mode adapter", "token_budget": 800, "format": "structured" }
resp: { "v":"1","task_cats":["development","architecture"],"sections":[
 {"name":"decisions","items":[{"id":"it_91","tier":"extracted","cat":["decisions"],"score":0.88,"ref":"cc:8f2a:uuid=ab12","ts":"2026-12-10T09:14:00Z","text":"Raw never modified; keep copy on source purge."}]},
 {"name":"history","items":[{"id":"it_140","tier":"extracted","cat":["development"],"score":0.8,"ref":"cm:8f2a:seq=4390","ts":"2026-12-11T14:00:00Z","text":"edit: add user_version check"}]}],
 "omitted":{"n":7,"hint":"search_project_context for more"},"tok":{"used":420,"budget":800,"est":true},"log_id":"cl_552"}
```

## 3. Admin tools worth adding later (names only; not in v1, not exposed to agents by default)
1. `reindex_project`
2. `purge_project_data`
3. `explain_retrieval`

## 4. Open questions / ASSUMPTIONs
- ASSUMPTION: a single approximate tokenizer is acceptable for budgeting; real accuracy is measured in Phase 4.
- ASSUMPTION: static per-server project allow-list is enough authorization for MVP.
- Should `generated` default to on or off in `search_project_context`? Draft: off, to keep search results verifiable.
- Should compile_agent_context be allowed to return `raw` records at all, or only extracted/generated with refs? Draft: raw only via `retrieve_session`.
