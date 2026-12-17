# Phase 2 reconciliation and token ledger

Documents: 01-architecture, 02-schema (+notes), 03-mcp-api, 04-testing-eval, 00-env-facts. Not yet read line by line by the coordinator; checked only by cross-grep (all 11 shared-vocabulary tables exist in the schema; 17 STRICT tables; schema validated by its author: 44 checks pass on node:sqlite).

## Conflicts and proposed resolutions (defaults stand until the user objects)
| # | Topic | Documents | Proposed default |
|---|---|---|---|
| 1 | Default compile token budget | architecture 4k, MCP API 3k | 4,000, configurable per call and per project |
| 2 | One DB per install vs per project | architecture proposes shared, schema has project + project_acl | Keep one DB per install for MVP; revisit if isolation or deletion needs grow (ADR) |
| 3 | Raw-record guard triggers | schema author asks | Add: BEFORE UPDATE/DELETE triggers on source_record (cheap, enforces immutability in the DB) |
| 4 | Generated items in search | API: off by default | Off |
| 5 | Raw records in compile output | API: only via retrieve_session | Only via retrieve_session |
| 6 | Auth for MVP | API: static per-server project allow-list; schema has project_acl | Allow-list from config mapped to project_acl rows |
| 7 | Tokenizer | architecture chars/3.5 estimate; API approximate | One estimator, always labelled estimate; measured counts only from API usage fields |
| 8 | Worker | architecture: same process, can also run alone | Same process by default |
| 9 | Package manager | architecture assumes pnpm | pnpm |
| 10 | Retention of compile_log, ingest_run, resolved anomalies | schema: 90 days | 90 days |
| 11 | Staleness 45 days, decision half-life 60 days | architecture | Provisional; tune in Phase 4 |

Doc-length overruns (2.3k vs 1.8k target) are cosmetic.

## Open items still needing the user (Phase 4 inputs, not blocking)
Second gold-set labeler; API budget and fixed model id for A/B; machine to pin latency thresholds to; whether an LLM judge is acceptable.

## Token ledger (subagent usage from completion notices; excludes coordinator tokens)
| Phase | Agent | Model | Tokens |
|---|---|---|---|
| 1 | Transcript scout | haiku | 62,695 |
| 1 | Latency baseline | haiku | 60,026 |
| 1 | Source reader | sonnet | 79,784 |
| 2 | Environment + transcript check | haiku | 58,696 |
| 2 | MCP API | sonnet | 65,441 |
| 2 | Testing and evaluation | sonnet | 64,712 |
| 2 | Architecture | opus | 67,321 |
| 2 | Schema | opus | 90,978 |
| | **Total** | | **549,653** |

By model: haiku 181,417 | sonnet 209,937 | opus 158,299.
Note: figures are what the harness reported per agent; not billing-verified, and models are priced differently so token counts are not cost.
