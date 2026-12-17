# ContextOS Phase 2: Testing and Evaluation Design

Scope: test strategy, metric protocols, gold set, A/B design, scale benchmark, milestone gates. No code. Thresholds are proposals to be ratified after the first baseline run. Runner: `node:test` + `fast-check` (property tests) ASSUMPTION; all suites run on Windows 10 + Node 26.

## 1. Test strategy per module

Test tiers: U = unit, I = integration (real SQLite file in temp dir), P = property-based, C = crash/fault injection. Fixtures: (a) synthetic Context Mode DBs built at schema user_version 11, (b) hand-redacted real-session fixtures, (c) generated transcript jsonl.

| Module | U | I | P | C |
|---|---|---|---|---|
| ingest (adapter #1, Context Mode) | row-to-source_record mapping per `events.kind`; unknown kind tolerated; user_version check | cursor advance on events.seq; read-only open verified (write attempt fails) | any batch split of the same event stream yields identical source_record set | kill mid-batch; kill between insert and checkpoint write |
| ingest (adapter #2, transcript) | each line type parses; unknown line type skipped and counted, not fatal; uuid/parentUuid linking | partial last line (file being appended) is deferred, not dropped | random line truncation never corrupts prior records | torn write at EOF |
| redaction (inside ingest) | pattern corpus (keys, tokens, JWT, private-key blocks, env assignments) | content_hash(original) stored, body redacted, hash stable | redact(redact(x)) == redact(x); redaction never lengthens beyond bound | n/a |
| classify | each rule id fires on its positive and not on its negative sample; multi-label output | re-run yields same classification rows (rule id + confidence) | deterministic: same input, same output; label set always subset of the 8 categories | n/a |
| index (FTS5) | tokenizer behaviour on code identifiers, paths, camelCase | FTS rowcount == indexable record count; rebuild from raw equals live index | insert order does not change result set | kill mid-index; rebuild resumes |
| route | query-intent to tool/category mapping table | routing never opens raw adapter sources (assert via spy on file handles) | n/a | n/a |
| compile | budget enforcement: output tokens <= budget for any input | every emitted line carries a source_record reference; tier label present | monotonic: larger budget never drops previously included top-ranked item; no duplicate item ids | n/a |
| mcp-server | schema validation per fixed tool name; error shapes | stdio session: all 8 tools callable, concurrent calls | fuzzed args never crash server | client disconnect mid-call |
| worker | scheduling, backoff | two workers started: second refuses via lock | n/a | kill -9 at random points (see below) |
| eval | metric calculators checked on hand-computed toy cases | end-to-end harness reproducible given seed | n/a | n/a |

### Mandatory scenario tests (named, each is a release blocker)

1. **Idempotent ingest, run twice.** Ingest fixture F, snapshot all tables (row counts + hash of source_record ids/content_hash). Ingest F again. Pass: zero new source_record, zero new classification/item rows, checkpoint unchanged, snapshot byte-identical except `last_run_at`.
2. **Kill mid-run, resume.** Fault-injection hook kills the process at N random points (including inside a transaction, after insert before checkpoint, during FTS update). Restart, run to completion. Pass: final state equals uninterrupted-run state (same snapshot hash); no duplicate, no gap in seq coverage; at-least-once with dedupe on (source_id, source_seq) or content_hash. Run 200 randomized kill points in CI nightly, 20 per PR.
3. **Purge detection.** Ingest 1,000 events; then (a) delete all rows, (b) delete DB file and recreate with fewer rows, (c) run ctx_purge-like partial delete. Pass: checkpoint detects `max(seq) < cursor` or changed file identity; ContextOS retains all 1,000 raw copies; source tombstone flag set; no raw row deleted or modified; new events after purge are ingested without double counting (new epoch recorded on checkpoint).
4. **schema_version mismatch.** user_version 10, 11, 12, 99, 0. Pass: 11 ingests; unknown/newer version refuses with a typed error, ingests nothing, existing data stays queryable; older known version ingests only if a mapping is declared. Also ContextOS's own DB: newer-than-code version refuses to open for write.
5. **WAL concurrent writer.** Separate process writes to the source DB (WAL) at ~50 events/s while the adapter reads read-only. Pass: no SQLITE_BUSY surfaced to the caller after busy timeout of 5 s; no torn read; every event written is eventually ingested exactly once; no write lock held on the source (the writer's max commit latency not degraded more than 20% vs baseline). Variant: writer checkpoints WAL (truncate) during read.
6. **ContextOS own-DB concurrency.** Worker writing while foreground retrieval reads: foreground p95 unaffected beyond 2x baseline; no read returns partial transaction.
7. **Immutability.** Property: no code path issues UPDATE/DELETE on source_record (enforced by a SQLite trigger in tests and a schema-level check); `generated` rows never overwrite `raw`/`extracted`.
8. **Secret leakage.** Seeded canary secrets in fixtures must never appear in any compile output, FTS index, log, or MCP response. Pass: zero occurrences.

## 2. Evaluation protocol per metric

Common: fixed corpus snapshot, fixed seed, 5 runs, report median and p95, record machine spec. "Auto" = fully automatable in CI.

| Metric | Definition | Dataset | Procedure | Pass threshold (proposal) | Auto |
|---|---|---|---|---|---|
| Retrieval latency | Wall time from MCP tool call received to response sent, excl. client | Scale benchmark (sec. 5), plus gold set queries | 1,000 queries per tier, warm and cold cache; measure p50/p95/p99 per tool | search_project_context p95 <= 50 ms at 100k events, <= 250 ms at 1M; compile_agent_context p95 <= 500 ms at 100k; zero raw-history scans in foreground (assert) | Yes |
| Classification accuracy | Per-label F1 vs human labels, multi-label | 300 records sampled stratified by kind and category (not gold-set questions) | Two labelers, adjudicate; run rules classifier; compute micro/macro F1 and per-label P/R | macro-F1 >= 0.75, no label with recall < 0.5, `general` fallback rate <= 35% | Compute auto; labels manual |
| Precision / recall (retrieval) | P@k, R@k, MRR over gold relevant source_record sets | Gold set (sec. 3) | Run each question through search_project_context; compare returned record ids to labeled relevant ids, k = 5, 10 | R@10 >= 0.80, P@5 >= 0.50, MRR >= 0.60; FTS5-only must beat raw-history grep baseline by >= 20 points R@10 or the embedding option is triggered | Yes (after labeling) |
| Token consumption | Input+output tokens actually billed per task attempt, from API `usage` | A/B tasks (sec. 4) | Log every model request's `usage` fields; sum per task | Context-package arm uses <= 50% of baseline input tokens at equal-or-better task accuracy (headline claim only from measured usage) | Yes (needs API access) |
| Duplicate retrieval rate | Share of returned items in a compile output that are duplicates (same record id, or content near-duplicate by normalized-text hash / Jaccard >= 0.9) | Gold set + 200 random queries | Count duplicate items / total items per package | <= 5% near-duplicate; 0% exact | Yes |
| Context relevance | Share of package tokens judged relevant to the task | 40 compiled packages | Human 3-point rating per item (relevant / marginal / irrelevant); optional LLM judge only as secondary, reported separately, calibrated against human on 20 items (kappa >= 0.6 to use) | >= 70% of items relevant, <= 10% irrelevant | Human; judge optional |
| Task completion accuracy | Fraction of tasks where the agent's final answer/change passes a pre-written checker | 30 tasks (sec. 4) | Blind graded against rubric or executable check; 3 runs per arm | Context arm >= baseline accuracy minus 0 points (non-inferior, margin 5 pts), and ideally >= +10 | Partly (executable checks yes; rubric human) |
| Sync reliability | Fraction of source events correctly reflected in ContextOS within the freshness window, with zero loss/duplication | Live soak + injected faults | 24 h soak writing events at mixed rates with random kills, purges, WAL checkpoints; reconcile source seq set vs source_record set | 0 lost, 0 duplicated; freshness p95 <= 10 s after source commit; recovery from crash <= 30 s | Yes |

Additional guardrails (reported, not headline): ingest throughput (>= 2,000 events/s), disk footprint ratio (<= 3x raw bytes incl. FTS), worker idle CPU (< 1%), memory (< 300 MB at 1M events).

## 3. Gold-set construction

- **Size:** 40 questions (range 30-50), at least 3 per category among the 8 labels, at least 8 requiring a decision lookup, 6 requiring cross-session answer, 4 "no answer exists" negatives (correct behaviour is empty/low-confidence result), 4 about stale or superseded decisions.
- **Source:** real sessions from the owner's own projects (ASSUMPTION: at least 3 projects, 20+ sessions available). Questions are drafted from what a returning agent would actually need ("why did we pick X", "what was the last fix to Y", "which files hold Z").
- **Labeling protocol:**
  1. Labeler A writes the question and a reference answer from memory/notes, then locates the supporting records in the raw corpus and records their ids (`relevant` = needed, `useful` = supporting).
  2. Labeler B, blind to A's ids and to system output, independently marks relevant records from the raw corpus using only a plain search tool.
  3. Compare; Cohen's kappa on relevant set membership >= 0.7 else rewrite the question. Disagreements adjudicated by A+B jointly.
  4. Freeze: gold file hashed and committed; changes only via versioned new file.
- **Who labels:** the project owner (A, authoritative domain knowledge) plus one independent labeler (B; second person or, if unavailable, owner after a 7-day delay and with a different tool, flagged as weaker). LLM may draft candidate questions but not labels, and never see the system's output.
- **Leakage avoidance:**
  - Split: 15 development questions (used to tune rules/ranking), 25 held-out test questions never viewed during tuning; report only held-out numbers.
  - Questions must not reuse wording from the target records (paraphrase check: max shared 4-gram ratio 0.3).
  - Gold sessions are not edited after labeling; the corpus snapshot is frozen with a content hash.
  - No gold question text, ids or answers in any rule, synonym list, prompt, fixture or classifier training data. A CI check greps the repo for gold ids.
  - Sessions in which the question was authored are not special-cased by the retriever.
  - Redacted before sharing with any external model.

## 4. A/B design: ContextOS package vs raw-history baseline

- **Arms:** (A) Baseline: agent starts a fresh session and is given raw history access the way users do today (relevant transcript/Context Mode dump or the ability to read prior session files, fixed prompt, same tools). (B) ContextOS: agent receives `compile_agent_context` output (budget fixed at e.g. 4k tokens) and MCP tools for follow-up. Same model id, temperature, system prompt, tool set otherwise. Arm C (optional): no history, for a floor.
- **Tasks:** 30 tasks drawn from the gold set sessions' successors (resume work, answer "why", continue a fix, avoid re-doing a rejected approach). Each has a pre-written checker (test command, or rubric of required facts). Order randomized, arms interleaved, 3 repetitions per cell, blind grader for rubric items.
- **Measurement of tokens (headline rule):** wrap the model client; for every API response record `usage` (input_tokens, output_tokens, cache_creation_input_tokens, cache_read_input_tokens) with request id, task id, arm, turn index into `compile_log`-compatible JSONL. Headline token figures = sum of these logged fields only. Report cached and uncached separately and a cost figure using published prices at run date. **Estimates (tokenizer counts, char/4) are forbidden in headline claims**; they may appear only labelled "estimate" in design tables or as budget enforcement internals. Any run with missing usage on any request is excluded and counted; exclusion rate must be < 2%.
- **Metrics:** total input tokens per task, total tokens to first correct answer, number of tool calls, wall time, task pass rate, count of re-derivation errors (agent redoes rejected approach).
- **Analysis:** paired per task; report median ratio B/A with bootstrap 95% CI; pass rate with Wilson interval; non-inferiority at 5 pts. Pre-register thresholds before runs. Report negative results. Caveat if the baseline is cache-heavy: report both input tokens and billed-cost.
- **Pass:** B median input tokens <= 0.5 x A, B pass rate >= A - 5 pts, CI excludes 1.0.

## 5. Synthetic scale benchmark spec

- **Tiers:** 10k, 100k, 1M events (source_record rows), each over 10 projects / 1 large project variants (1M single project is worst case).
- **Generator (seeded):** event kind mix mirroring real data (prompt 10%, cmd 55%, edit 20%, toolerr 8%, decision 1%, other 6%); body length log-normal (median 400 B, p99 40 KB); Zipf vocabulary seeded from real redacted terms plus identifiers and paths; 2% planted needle records with unique tokens for recall; 1% near-duplicates; sessions of 20-500 events; timestamps spanning 12 months; 5% records with canary secrets.
- **Measure per tier:** ingest throughput (events/s), index build time, DB size and FTS size, RAM peak, query latency p50/p95/p99 for: keyword search, filter by category+date, retrieve_session, get_recent_changes, compile_agent_context; incremental ingest of +1k events at full size; cold start; VACUUM/optimize time; concurrent worker write plus 4 readers.
- **Recall check:** needles must be found with R@10 = 1.0 for exact-token queries at all tiers.
- **Decision trigger:** if search p95 exceeds the section 2 limits at 100k with tuned FTS5 (prefix indexes, column weights, BM25), or gold-set R@10 misses threshold, evaluate optional local embeddings; otherwise stay FTS5-only.
- Run on stated hardware, 3 runs, results in a versioned JSON for regression tracking (fail CI if p95 regresses > 25%).

## 6. Milestone gates (MVP slices)

| Slice | Contents | Exit criteria |
|---|---|---|
| M0 Foundations | schema, migrations, own-DB versioning, checkpoint, eval harness skeleton, fixtures | scenarios 4, 7 pass; 10k synthetic generated; CI green on Windows |
| M1 Ingest #1 | Context Mode adapter, redaction, raw store, worker | scenarios 1, 2, 3, 4, 5, 8 pass; ingest >= 2,000 ev/s at 100k; sync soak 24 h zero loss |
| M2 Index + search | FTS5 index, search_project_context, retrieve_session | latency at 100k meets section 2; dev-set R@10 reported; duplicate rate <= 5% |
| M3 Classify + items | rules classifier, extracted items (decision, issue...) | macro-F1 >= 0.75 on labeled sample; every item links to raw |
| M4 Compile + MCP | compile_agent_context, all 8 tools, token budget | budget never exceeded (property); every line sourced; held-out gold R@10 >= 0.80 |
| M5 Adapter #2 | transcript jsonl (after verifying assistant text is stored) | unknown-line tolerance tests; partial-line tests; decision recall on assistant-prose questions measured |
| M6 A/B | full protocol section 4 | token and accuracy pass criteria met on measured usage; results published including failures |
| M7 Scale | 1M benchmark | thresholds met or documented trigger for embeddings decision |

Rule: a slice does not start until the previous gate passes; any red mandatory scenario blocks release. Threshold changes require a dated note explaining why (no silent lowering).

## Open questions for user
1. Is a second labeler available for the gold set, and how many projects/sessions can be used?
2. Is API access (and budget) available for the A/B runs, and which model id is the fixed one?
3. Hardware spec to pin for latency thresholds?
4. Is an optional LLM judge acceptable for relevance scoring (secondary only)?
