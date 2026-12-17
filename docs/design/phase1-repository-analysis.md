# ContextOS Phase 1: Context Mode repository analysis

Subject: Context Mode v2.2.20 (plugin cache install). Method: read-only inspection of the installed bundle and the local databases. No DB content was modified. "V" = verified by direct inspection, "A" = reported by a sub-agent from the bundled source (grep-level, spot-check before relying on it), "U" = unverified.

## 1. What it is
- Claude Code plugin: MCP server + hooks + skills. Package repo: github.com/mksglu/context-mode. Licence: **Elastic-2.0** (V, package.json). Read the terms before redistributing or building a hosted service on it.
- Primary purpose: keep large tool output out of the model context (sandboxed execution + FTS5 indexing). Session continuity is a secondary feature.

## 2. Storage (V)
- One DB per project: `~/.context-mode/projects/<projectKey>/context.db`, node:sqlite, WAL mode.
- `projectKey = sha256(git common dir).slice(0,16)` (A). Linked worktrees of one repo share a DB; each row stores `worktree`. Non-git folders hash the start dir.
- Schema version tracked with `PRAGMA user_version`, currently 11, migrations in code, newer-than-code DB throws `SCHEMA_STALE` (A). **Implication: the adapter must read user_version and refuse unknown versions.**

### Tables (V)
| Table | Purpose |
|---|---|
| `events` | Journal: seq (autoincrement PK), session_id, worktree, agent, kind, tool, key, path, ok, exit_code, bytes, body, turn, sandbox_bytes, returned_bytes, created_at (epoch ms), accessed_at, subagent, call_id |
| `sources` | Things explicitly indexed (path/content/url): label, bytes_total, chunk_count, timestamps |
| `chunks` (FTS5, porter), `chunks_tri` (FTS5 trigram, contentless), `chunks_vocab`, `line_units` (FTS5) | Searchable indexed content, <=4 KB chunks |
| `meta` | key/value per-session state (resume hints etc.). Not a schema-version store. |

## 3. What is actually captured
`events.kind` is constrained to: `prompt, edit, cmd, toolerr, index, cost, decision` (V).
- **prompt**: full user prompt via UserPromptSubmit, no truncation found (A; V on sampled rows, length == bytes).
- **cmd / edit / toolerr**: tool output text from PostToolUse/PostToolUseFailure (A). Truncation of tool bodies unverified (U).
- **decision**: only answers from the AskUserQuestion tool, formatted `Q: ... -> A: ...` (A). Decisions made in free prose are NOT captured.
- **index, cost**: empty-body bookkeeping rows (A).
- **Assistant replies: not captured** (V by schema constraint, A by hook list: no Stop/SubagentStop/PreCompact hook registered).

Consequence: Context Mode holds what the user asked and what tools did, but not what the assistant concluded or explained. Reasoning, design discussion and summaries given by the assistant are absent.

## 4. Interfaces
- MCP tools (A): ctx_execute, ctx_batch, ctx_index, ctx_search, ctx_resume (<=2 KB), ctx_stats, ctx_doctor, ctx_upgrade, ctx_purge. `ctx_search` can list decisions via `source:"decision"`.
- CLI: setup, doctor, upgrade, server/mcp, hook. **No export or query command** (A).
- No triggers, no file watcher, no notification channel (A). Other tools must read SQLite directly.
- Retention (A): only `sources` and their chunks are pruned (30 days idle, 500 MiB cap). `events` are never aged out; deleted only by `ctx_purge`. Impact: ContextOS must ingest events before a purge removes them, and must treat source deletion as possible.

## 5. Change detection (design implication)
- Cursor per (projectKey, DB): `max(seq)` already ingested. `seq` is AUTOINCREMENT so it never repeats, even after deletes.
- Detect purge/reset: if `max(seq)` < checkpoint or the DB file is recreated, re-baseline and keep derived data (raw copy in ContextOS becomes the only record).
- Events are insert-only in practice (U: not checked whether rows are ever UPDATEd; `accessed_at` suggests at least one column is).
- Open read-only; WAL readers are safe alongside the writer. Busy timeout 5 s upstream.
- A file-mtime poll on `context.db` and `-wal` is sufficient for the background worker; no push mechanism exists.

## 6. Baseline latency (V, tiny data)
FTS5 MATCH p50 about 0.005-0.04 ms, `LIKE` scan on events about 0.03-0.15 ms, over DBs with <=20 events and <=171 chunks. Not representative of scale. A synthetic 100k-event benchmark is required in Phase 4 before concluding SQLite+FTS5 suffices.

## 7. Alternative capture source: Claude Code transcripts (partly verified)
- `~/.claude/projects/<encoded-cwd>/<sessionId>.jsonl`, subagents under `<sessionId>/subagents/agent-<id>.jsonl` (V).
- Lines carry `timestamp`, `uuid`, `parentUuid`, `sessionId`, `cwd`, `gitBranch`, message role/type (V on one small file).
- Whether assistant text and tool results are stored in full: **U** (the sampled file had no assistant text blocks). Must verify on a main-session transcript.
- Format is an internal, undocumented Claude Code detail: version-detect and tolerate unknown line types.
- Privacy: transcripts contain everything said and every tool result, including secrets. Redaction is required before indexing or sharing.

## 8. Findings that change the plan
1. Context Mode cannot meet "agent never reads past conversation" alone: no assistant output, decisions only via AskUserQuestion.
2. Decision extraction must be derived (rules over prompts + transcript assistant text), not read from Context Mode.
3. Adapter contract needs: schema-version check, cursor by seq, purge detection, read-only open, per-agent field (`agent` column exists, so multi-agent is anticipated).
4. Keep Context Mode as optional adapter #1 (cheap, structured, has `agent`/`worktree`/`turn`); make transcript adapter #2 the likely primary source for assistant content, pending verification.
5. Do not depend on its FTS tables: they index only explicitly indexed content. ContextOS builds its own index.

## 9. Open items
- Verify full assistant text in a main-session transcript (and its size/truncation behaviour).
- Confirm whether tool-output event bodies are capped, and whether events rows are ever updated.
- Read Elastic-2.0 implications for reading its DB format and for any code reuse (reading the user's own local DB is the low-risk path; copying code is not assumed OK).
- Synthetic scale benchmark and the gold-set question list (Phase 4).
- Confirm other hosts (Codex, Cursor, etc.) write the same schema: only Claude Code observed locally.
