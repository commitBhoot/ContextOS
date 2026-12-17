-- ContextOS store schema, version 1
-- Target: node:sqlite (Node 26, bundled SQLite with FTS5 + JSON1). One DB file per ContextOS install
-- (multi-project, rows scoped by project_id).
-- Conventions: all timestamps = INTEGER epoch ms (UTC). Hashes = lowercase hex sha256 TEXT.
-- JSON columns are TEXT validated with json_valid(). Tables are STRICT.
-- Authority tiers: raw = source_record (append-only); extracted / generated = item, classification,
-- summary, relation (tier column + CHECKs). See 02-schema-notes.md.

-- Connection pragmas. foreign_keys and busy_timeout are per connection: the app MUST re-issue them
-- on every open. journal_mode=WAL is persistent once set on a file DB (returns 'memory' for :memory:).
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

BEGIN;

-- ---------------------------------------------------------------------------------------------
-- Migration bookkeeping. PRAGMA user_version is the authoritative version (checked at open:
-- 0 = empty -> apply this file; == CODE_VERSION -> ok; < CODE_VERSION -> run migrations
-- v(n)->v(n+1) in one transaction each; > CODE_VERSION -> refuse to open, error SCHEMA_STALE).
-- schema_migration is an audit trail only.
-- ---------------------------------------------------------------------------------------------
CREATE TABLE schema_migration (
  version     INTEGER PRIMARY KEY CHECK (version >= 1),
  applied_at  INTEGER NOT NULL,
  description TEXT    NOT NULL,
  checksum    TEXT    NOT NULL           -- sha256 of the migration script
) STRICT;

-- ---------------------------------------------------------------------------------------------
-- project + access control
-- ---------------------------------------------------------------------------------------------
CREATE TABLE project (
  id          INTEGER PRIMARY KEY,
  project_key TEXT    NOT NULL UNIQUE,   -- stable key, e.g. sha256(git common dir)[0:16] (same rule as Context Mode)
  name        TEXT    NOT NULL,
  root_path   TEXT,                      -- last known canonical path; informational
  created_at  INTEGER NOT NULL,
  archived_at INTEGER
) STRICT;

CREATE TABLE project_acl (
  project_id  INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
  principal   TEXT    NOT NULL,          -- 'os:<user>' or 'agent:<id>'; MVP: single local OS user
  role        TEXT    NOT NULL CHECK (role IN ('owner','writer','reader')),
  granted_at  INTEGER NOT NULL,
  PRIMARY KEY (project_id, principal)
) STRICT, WITHOUT ROWID;

-- ---------------------------------------------------------------------------------------------
-- source = one adapter instance bound to one upstream location
-- ---------------------------------------------------------------------------------------------
CREATE TABLE source (
  id                      INTEGER PRIMARY KEY,
  project_id              INTEGER NOT NULL REFERENCES project(id) ON DELETE RESTRICT,
  adapter                 TEXT    NOT NULL CHECK (adapter IN ('context-mode','claude-transcript')),
  locator                 TEXT    NOT NULL,   -- context.db path, or ~/.claude/projects/<encoded-cwd> dir
  adapter_version         TEXT    NOT NULL,   -- ContextOS adapter code version
  upstream_schema_version INTEGER,            -- e.g. Context Mode PRAGMA user_version (11)
  enabled                 INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  created_at              INTEGER NOT NULL,
  UNIQUE (project_id, adapter, locator)
) STRICT;

-- ---------------------------------------------------------------------------------------------
-- session (agent session as seen by a source)
-- ---------------------------------------------------------------------------------------------
CREATE TABLE session (
  id                  INTEGER PRIMARY KEY,
  project_id          INTEGER NOT NULL REFERENCES project(id) ON DELETE RESTRICT,
  source_id           INTEGER NOT NULL REFERENCES source(id)  ON DELETE RESTRICT,
  external_session_id TEXT    NOT NULL,      -- upstream session_id / sessionId
  parent_session_id   INTEGER REFERENCES session(id),  -- subagent transcript -> parent session
  agent               TEXT,                  -- events.agent / 'claude-code'
  worktree            TEXT,
  git_branch          TEXT,
  cwd                 TEXT,
  started_at          INTEGER,
  last_activity_at    INTEGER,
  record_count        INTEGER NOT NULL DEFAULT 0 CHECK (record_count >= 0),
  UNIQUE (source_id, external_session_id)
) STRICT;
CREATE INDEX idx_session_project_activity ON session(project_id, last_activity_at DESC);

-- ---------------------------------------------------------------------------------------------
-- ingest_run: one background ingest pass over one source (audit + retention-managed)
-- ---------------------------------------------------------------------------------------------
CREATE TABLE ingest_run (
  id               INTEGER PRIMARY KEY,
  source_id        INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
  started_at       INTEGER NOT NULL,
  finished_at      INTEGER,
  status           TEXT    NOT NULL CHECK (status IN ('running','ok','partial','failed','refused')),
  records_seen     INTEGER NOT NULL DEFAULT 0,
  records_inserted INTEGER NOT NULL DEFAULT 0,
  records_dup      INTEGER NOT NULL DEFAULT 0,   -- same (source_id, source_ref, content_hash)
  records_changed  INTEGER NOT NULL DEFAULT 0,   -- same ref, new hash -> new version row
  error            TEXT
) STRICT;
CREATE INDEX idx_ingest_run_source_time ON ingest_run(source_id, started_at DESC);

-- ---------------------------------------------------------------------------------------------
-- source_record: RAW tier. Append-only. Never UPDATEd, never DELETEd by ContextOS.
-- Idempotency: UNIQUE(source_id, source_ref, content_hash); a changed upstream row gets version+1.
-- Body is stored REDACTED only; content_hash is of the original upstream bytes.
-- ---------------------------------------------------------------------------------------------
CREATE TABLE source_record (
  id               INTEGER PRIMARY KEY,
  project_id       INTEGER NOT NULL REFERENCES project(id) ON DELETE RESTRICT,
  source_id        INTEGER NOT NULL REFERENCES source(id)  ON DELETE RESTRICT,
  session_id       INTEGER REFERENCES session(id) ON DELETE RESTRICT,
  ingest_run_id    INTEGER REFERENCES ingest_run(id) ON DELETE SET NULL,
  source_ref       TEXT    NOT NULL,   -- 'events:<seq>' | '<file-rel-path>#<uuid>'
  source_seq       INTEGER,            -- ordering key within stream (events.seq / line no.)
  stream_key       TEXT    NOT NULL DEFAULT '',  -- '' for context-mode; jsonl rel path for transcripts
  version          INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
  kind             TEXT    NOT NULL CHECK (kind IN
                     ('prompt','assistant','tool_call','tool_result','edit','cmd','toolerr',
                      'decision','index','cost','system','other')),
  role             TEXT    CHECK (role IN ('user','assistant','tool','system')),
  tool             TEXT,
  path             TEXT,               -- file path touched, if any
  turn             INTEGER,
  parent_ref       TEXT,               -- transcript parentUuid / call_id linkage
  occurred_at      INTEGER NOT NULL,   -- upstream timestamp
  ingested_at      INTEGER NOT NULL,
  content_hash     TEXT    NOT NULL CHECK (length(content_hash) = 64),   -- sha256(original body)
  body_redacted    TEXT    NOT NULL,
  redacted_hash    TEXT    NOT NULL CHECK (length(redacted_hash) = 64),  -- sha256(body_redacted)
  byte_len         INTEGER NOT NULL CHECK (byte_len >= 0),               -- original length
  redaction_count  INTEGER NOT NULL DEFAULT 0 CHECK (redaction_count >= 0),
  redactions       TEXT    CHECK (redactions IS NULL OR json_valid(redactions)),
                     -- [{rule_id, start, end, kind}] offsets in body_redacted; never the secret
  redaction_ruleset TEXT   NOT NULL,   -- version id of the redaction rule set applied
  upstream_meta    TEXT    CHECK (upstream_meta IS NULL OR json_valid(upstream_meta)),
  CHECK ((redaction_count = 0) = (redactions IS NULL OR redactions = '[]')),
  UNIQUE (source_id, source_ref, content_hash),
  UNIQUE (source_id, source_ref, version)
) STRICT;
CREATE INDEX idx_record_project_time  ON source_record(project_id, occurred_at DESC);
CREATE INDEX idx_record_session_seq   ON source_record(session_id, source_seq);
CREATE INDEX idx_record_project_kind  ON source_record(project_id, kind, occurred_at DESC);
CREATE INDEX idx_record_project_path  ON source_record(project_id, path) WHERE path IS NOT NULL;
CREATE INDEX idx_record_stream_seq    ON source_record(source_id, stream_key, source_seq);

-- Upstream purge/deletion marker. Kept separate so source_record stays strictly append-only.
CREATE TABLE source_tombstone (
  source_id    INTEGER NOT NULL REFERENCES source(id) ON DELETE RESTRICT,
  source_ref   TEXT    NOT NULL,
  detected_at  INTEGER NOT NULL,
  anomaly_id   INTEGER REFERENCES source_anomaly(id),
  reason       TEXT    NOT NULL CHECK (reason IN ('purged','file_deleted','row_missing','reset')),
  PRIMARY KEY (source_id, source_ref)
) STRICT, WITHOUT ROWID;

-- ---------------------------------------------------------------------------------------------
-- checkpoint: per (source, stream) cursor + identity fingerprint for purge/reset detection
-- ---------------------------------------------------------------------------------------------
CREATE TABLE checkpoint (
  source_id               INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
  stream_key              TEXT    NOT NULL DEFAULT '',
  cursor_kind             TEXT    NOT NULL CHECK (cursor_kind IN ('seq','byte_offset','line')),
  cursor_value            INTEGER NOT NULL DEFAULT 0 CHECK (cursor_value >= 0),
  upstream_max_seen       INTEGER,            -- max(seq) / file size observed at last poll
  upstream_row_count      INTEGER,            -- count(*) observed (shrink => purge)
  upstream_schema_version INTEGER,
  upstream_fingerprint    TEXT,               -- file identity: created-time + first-row hash
  file_mtime_ms           INTEGER,            -- cheap change check (db + -wal, or jsonl)
  last_ok_at              INTEGER,
  last_error              TEXT,
  updated_at              INTEGER NOT NULL,
  PRIMARY KEY (source_id, stream_key)
) STRICT, WITHOUT ROWID;

CREATE TABLE source_anomaly (
  id           INTEGER PRIMARY KEY,
  source_id    INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
  stream_key   TEXT    NOT NULL DEFAULT '',
  kind         TEXT    NOT NULL CHECK (kind IN
                 ('purge','cursor_regression','row_count_drop','file_recreated',
                  'schema_version_unknown','hash_changed','parse_error')),
  detected_at  INTEGER NOT NULL,
  old_cursor   INTEGER,
  new_cursor   INTEGER,
  details      TEXT CHECK (details IS NULL OR json_valid(details)),
  resolved_at  INTEGER
) STRICT;
CREATE INDEX idx_anomaly_source_time ON source_anomaly(source_id, detected_at DESC);

-- ---------------------------------------------------------------------------------------------
-- classification: record x category (multi-label)
-- ---------------------------------------------------------------------------------------------
CREATE TABLE classification (
  record_id          INTEGER NOT NULL REFERENCES source_record(id) ON DELETE CASCADE,
  project_id         INTEGER NOT NULL REFERENCES project(id),   -- denormalised for routing index
  category           TEXT    NOT NULL CHECK (category IN
                       ('architecture','development','debugging','research','planning',
                        'decisions','testing','general')),
  confidence         REAL    NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
  classifier         TEXT    NOT NULL CHECK (classifier IN ('rules','local_model','llm')),
  classifier_version TEXT    NOT NULL,
  rule_id            TEXT,
  tier               TEXT    NOT NULL CHECK (tier IN ('extracted','generated')),
  created_at         INTEGER NOT NULL,
  CHECK ((classifier = 'rules' AND tier = 'extracted' AND rule_id IS NOT NULL)
      OR (classifier <> 'rules' AND tier = 'generated')),
  PRIMARY KEY (record_id, category, classifier, classifier_version)
) STRICT, WITHOUT ROWID;
CREATE INDEX idx_class_route ON classification(project_id, category, confidence DESC, record_id);

-- ---------------------------------------------------------------------------------------------
-- item: extracted/generated knowledge unit
-- Text (title, body) is immutable per row; a changed statement = new row + relation 'supersedes'
-- and old row status='superseded'. Only status/last_seen_at/updated_at are updated in place.
-- ---------------------------------------------------------------------------------------------
CREATE TABLE item (
  id                INTEGER PRIMARY KEY,
  project_id        INTEGER NOT NULL REFERENCES project(id) ON DELETE RESTRICT,
  kind              TEXT    NOT NULL CHECK (kind IN
                      ('decision','issue','implementation','dependency','constraint','fact')),
  tier              TEXT    NOT NULL CHECK (tier IN ('extracted','generated')),
  status            TEXT    NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved','superseded')),
  title             TEXT    NOT NULL CHECK (length(title) BETWEEN 1 AND 300),
  body              TEXT    NOT NULL DEFAULT '',
  dedupe_key        TEXT    NOT NULL,          -- sha256(kind + normalised title/body)
  confidence        REAL    NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
  primary_record_id INTEGER REFERENCES source_record(id) ON DELETE RESTRICT,
  session_id        INTEGER REFERENCES session(id),
  rule_id           TEXT,                      -- extracted: rule that fired
  generator         TEXT,                      -- generated: 'local_model:<name>' | 'llm:<model>'
  generator_version TEXT    NOT NULL,          -- extractor/generator code version
  prompt_hash       TEXT,                      -- generated: hash of prompt template + inputs
  first_seen_at     INTEGER NOT NULL,          -- occurred_at of earliest evidence
  last_seen_at      INTEGER NOT NULL,
  created_at        INTEGER NOT NULL,
  updated_at        INTEGER NOT NULL,
  CHECK (tier <> 'extracted' OR (rule_id IS NOT NULL AND primary_record_id IS NOT NULL AND generator IS NULL)),
  CHECK (tier <> 'generated' OR generator IS NOT NULL),
  CHECK (last_seen_at >= first_seen_at),
  UNIQUE (project_id, kind, dedupe_key)
) STRICT;
CREATE INDEX idx_item_route    ON item(project_id, kind, status, last_seen_at DESC);
CREATE INDEX idx_item_history  ON item(project_id, kind, first_seen_at);
CREATE INDEX idx_item_recent   ON item(project_id, updated_at DESC);
CREATE INDEX idx_item_session  ON item(session_id) WHERE session_id IS NOT NULL;
CREATE INDEX idx_item_primary  ON item(primary_record_id) WHERE primary_record_id IS NOT NULL;

-- Evidence links item -> raw records (provenance). Extracted items: >=1 row (primary also here).
CREATE TABLE item_evidence (
  item_id    INTEGER NOT NULL REFERENCES item(id) ON DELETE CASCADE,
  record_id  INTEGER NOT NULL REFERENCES source_record(id) ON DELETE RESTRICT,
  role       TEXT    NOT NULL DEFAULT 'support' CHECK (role IN ('primary','support','contradicts')),
  span_start INTEGER CHECK (span_start IS NULL OR span_start >= 0),  -- offsets in body_redacted
  span_end   INTEGER CHECK (span_end IS NULL OR span_end >= span_start),
  PRIMARY KEY (item_id, record_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX idx_evidence_record ON item_evidence(record_id);

-- ---------------------------------------------------------------------------------------------
-- summary: GENERATED tier only. Versioned; exactly one current row per scope.
-- ---------------------------------------------------------------------------------------------
CREATE TABLE summary (
  id                  INTEGER PRIMARY KEY,
  project_id          INTEGER NOT NULL REFERENCES project(id) ON DELETE RESTRICT,
  scope               TEXT    NOT NULL CHECK (scope IN ('project','session','category','item_kind')),
  scope_ref           TEXT    NOT NULL DEFAULT '',  -- session id / category / kind; '' for project
  tier                TEXT    NOT NULL DEFAULT 'generated' CHECK (tier = 'generated'),
  body                TEXT    NOT NULL,
  version             INTEGER NOT NULL CHECK (version >= 1),
  is_current          INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0,1)),
  generator           TEXT    NOT NULL,   -- 'template:<id>' (deterministic) | 'local_model:..' | 'llm:..'
  generator_version   TEXT    NOT NULL,
  input_hash          TEXT    NOT NULL,   -- hash over sorted input (record/item id, hash) list
  input_max_record_id INTEGER,            -- staleness: newer records exist => regenerate
  covers_from         INTEGER,
  covers_to           INTEGER,
  token_estimate      INTEGER,            -- ESTIMATE (labelled); measured counts live in compile_log
  token_estimator     TEXT,               -- e.g. 'chars/4', 'tokenizer:<name>'
  created_at          INTEGER NOT NULL,
  UNIQUE (project_id, scope, scope_ref, version)
) STRICT;
CREATE UNIQUE INDEX ux_summary_current ON summary(project_id, scope, scope_ref) WHERE is_current = 1;

CREATE TABLE summary_input (
  summary_id INTEGER NOT NULL REFERENCES summary(id) ON DELETE CASCADE,
  input_type TEXT    NOT NULL CHECK (input_type IN ('record','item','summary')),
  input_id   INTEGER NOT NULL,
  PRIMARY KEY (summary_id, input_type, input_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX idx_summary_input_rev ON summary_input(input_type, input_id);

-- ---------------------------------------------------------------------------------------------
-- relation: typed edges between entities (graph extension point; polymorphic, no FK)
-- ---------------------------------------------------------------------------------------------
CREATE TABLE relation (
  id          INTEGER PRIMARY KEY,
  project_id  INTEGER NOT NULL REFERENCES project(id) ON DELETE RESTRICT,
  src_type    TEXT    NOT NULL CHECK (src_type IN ('record','item','summary','session')),
  src_id      INTEGER NOT NULL,
  dst_type    TEXT    NOT NULL CHECK (dst_type IN ('record','item','summary','session')),
  dst_id      INTEGER NOT NULL,
  type        TEXT    NOT NULL CHECK (type IN
                ('supersedes','conflicts_with','resolves','implements','depends_on',
                 'derived_from','mentions','same_topic','continues')),
  tier        TEXT    NOT NULL CHECK (tier IN ('extracted','generated')),
  confidence  REAL    NOT NULL DEFAULT 1.0 CHECK (confidence >= 0.0 AND confidence <= 1.0),
  rule_id     TEXT,
  generator   TEXT,
  created_at  INTEGER NOT NULL,
  CHECK (tier <> 'extracted' OR rule_id IS NOT NULL),
  CHECK (tier <> 'generated' OR generator IS NOT NULL),
  CHECK (NOT (src_type = dst_type AND src_id = dst_id)),
  UNIQUE (src_type, src_id, type, dst_type, dst_id)
) STRICT;
CREATE INDEX idx_relation_dst ON relation(dst_type, dst_id, type);
CREATE INDEX idx_relation_project_type ON relation(project_id, type, created_at DESC);

-- ---------------------------------------------------------------------------------------------
-- compile_log: one row per foreground MCP call (token accounting + eval input)
-- ---------------------------------------------------------------------------------------------
CREATE TABLE compile_log (
  id                    INTEGER PRIMARY KEY,
  project_id            INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
  tool                  TEXT    NOT NULL CHECK (tool IN
                          ('search_project_context','retrieve_session','get_project_summary',
                           'get_architecture_decisions','get_implementation_history',
                           'get_related_sessions','get_recent_changes','compile_agent_context')),
  caller                TEXT,                 -- principal (see project_acl)
  request               TEXT    NOT NULL CHECK (json_valid(request)),   -- args, redacted
  route                 TEXT    CHECK (route IS NULL OR json_valid(route)),  -- categories, plan
  budget_tokens         INTEGER CHECK (budget_tokens IS NULL OR budget_tokens > 0),
  output_tokens_est     INTEGER CHECK (output_tokens_est IS NULL OR output_tokens_est >= 0),
  estimator             TEXT,                 -- required when output_tokens_est is set
  measured_input_tokens INTEGER,              -- ONLY from a measured model request (usage field)
  measured_by           TEXT,                 -- e.g. 'anthropic.usage', 'eval:<run>'
  included              TEXT    CHECK (included IS NULL OR json_valid(included)),  -- [{type,id,tier}]
  result_bytes          INTEGER,
  latency_ms            REAL,
  status                TEXT    NOT NULL CHECK (status IN ('ok','empty','error','denied')),
  created_at            INTEGER NOT NULL,
  CHECK (output_tokens_est IS NULL OR estimator IS NOT NULL),
  CHECK (measured_input_tokens IS NULL OR measured_by IS NOT NULL)
) STRICT;
CREATE INDEX idx_compile_project_time ON compile_log(project_id, created_at DESC);
CREATE INDEX idx_compile_time ON compile_log(created_at);   -- retention sweep

-- ---------------------------------------------------------------------------------------------
-- FTS5 indexes (external content; triggers keep them in sync)
-- ---------------------------------------------------------------------------------------------
CREATE VIRTUAL TABLE record_fts USING fts5(
  body_redacted, path,
  content = 'source_record', content_rowid = 'id',
  tokenize = 'porter unicode61 remove_diacritics 2'
);
CREATE TRIGGER trg_record_fts_ai AFTER INSERT ON source_record BEGIN
  INSERT INTO record_fts(rowid, body_redacted, path) VALUES (new.id, new.body_redacted, new.path);
END;
-- Raw rows are never deleted by ContextOS; this trigger only keeps FTS consistent if a manual
-- admin/retention operation ever does.
CREATE TRIGGER trg_record_fts_ad AFTER DELETE ON source_record BEGIN
  INSERT INTO record_fts(record_fts, rowid, body_redacted, path)
  VALUES ('delete', old.id, old.body_redacted, old.path);
END;

CREATE VIRTUAL TABLE item_fts USING fts5(
  title, body,
  content = 'item', content_rowid = 'id',
  tokenize = 'porter unicode61 remove_diacritics 2'
);
CREATE TRIGGER trg_item_fts_ai AFTER INSERT ON item BEGIN
  INSERT INTO item_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;
CREATE TRIGGER trg_item_fts_ad AFTER DELETE ON item BEGIN
  INSERT INTO item_fts(item_fts, rowid, title, body) VALUES ('delete', old.id, old.title, old.body);
END;
CREATE TRIGGER trg_item_fts_au AFTER UPDATE OF title, body ON item BEGIN
  INSERT INTO item_fts(item_fts, rowid, title, body) VALUES ('delete', old.id, old.title, old.body);
  INSERT INTO item_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;

CREATE VIRTUAL TABLE summary_fts USING fts5(
  body,
  content = 'summary', content_rowid = 'id',
  tokenize = 'porter unicode61 remove_diacritics 2'
);
CREATE TRIGGER trg_summary_fts_ai AFTER INSERT ON summary BEGIN
  INSERT INTO summary_fts(rowid, body) VALUES (new.id, new.body);
END;
CREATE TRIGGER trg_summary_fts_ad AFTER DELETE ON summary BEGIN
  INSERT INTO summary_fts(summary_fts, rowid, body) VALUES ('delete', old.id, old.body);
END;
CREATE TRIGGER trg_summary_fts_au AFTER UPDATE OF body ON summary BEGIN
  INSERT INTO summary_fts(summary_fts, rowid, body) VALUES ('delete', old.id, old.body);
  INSERT INTO summary_fts(rowid, body) VALUES (new.id, new.body);
END;

INSERT INTO schema_migration(version, applied_at, description, checksum)
VALUES (1, CAST(unixepoch('subsec') * 1000 AS INTEGER), 'initial schema', 'TO_BE_FILLED_BY_MIGRATOR');

PRAGMA user_version = 1;

COMMIT;

-- Migration stub (v1 -> v2), applied by the migrator only when user_version = 1:
-- BEGIN;
--   -- ALTER TABLE ... / CREATE TABLE ... ;
--   INSERT INTO schema_migration(version, applied_at, description, checksum) VALUES (2, ?, '...', ?);
--   PRAGMA user_version = 2;
-- COMMIT;

-- ---------------------------------------------------------------------------------------------
-- Coordinator addition (reconciliation decision 3): raw records are immutable at the DB level.
-- ingest_run_id is deliberately excluded: ON DELETE SET NULL updates it when ingest_run rows age out.
CREATE TRIGGER source_record_immutable BEFORE UPDATE OF
  project_id, source_id, session_id, source_ref, source_seq, stream_key, version, kind, role, tool, path,
  turn, parent_ref, occurred_at, ingested_at, content_hash, body_redacted, redacted_hash, byte_len,
  redaction_count, redactions, redaction_ruleset, upstream_meta
ON source_record
BEGIN SELECT RAISE(ABORT, 'source_record is immutable'); END;

CREATE TRIGGER source_record_no_delete BEFORE DELETE ON source_record
BEGIN SELECT RAISE(ABORT, 'source_record is append-only'); END;
