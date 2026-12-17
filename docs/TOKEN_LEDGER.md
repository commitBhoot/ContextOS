# Token ledger (subagent usage as reported by the harness; excludes coordinator tokens; not billing-verified)

Token counts are not cost: models are priced differently.

| Phase | Agent | Model | Tokens |
|---|---|---|---|
| 1 | Transcript scout | haiku | 62,695 |
| 1 | Latency baseline | haiku | 60,026 |
| 1 | Source reader | sonnet | 79,784 |
| 2 | Environment check | haiku | 58,696 |
| 2 | MCP API design | sonnet | 65,441 |
| 2 | Testing/evaluation plan | sonnet | 64,712 |
| 2 | Architecture | opus | 67,321 |
| 2 | Schema | opus | 90,978 |
| 3 (TypeScript) | Ingest | opus | 145,333 |
| 3 (TypeScript) | Retrieval | sonnet | 200,808 |
| 3 (TypeScript) | Classifier | sonnet | 116,352 |
| 3 (TypeScript) | MCP server | sonnet | 77,548 |
| 3 (TypeScript) | Benchmark tools | haiku | 119,229 |
| 4 (Python port) | Ingest | opus | 173,169 |
| 4 (Python port) | Retrieval | sonnet | 205,023 |
| 4 (Python port) | Classifier | sonnet | 115,333 |
| 4 (Python port) | MCP server | sonnet | 99,068 |
| 4 (Python port) | Benchmark tools | haiku | 100,464 |
| 5 (quality) | Annotator A | sonnet | 93,267 |
| 5 (quality) | Annotator B | sonnet | 85,081 |
| 5 (quality) | Evaluation script | haiku | 92,921 |
| 5 (quality) | Diagnosis and design | opus | 137,150 |
| 5 (quality) | Ingest tagging (F1) | sonnet | 82,840 |
| 5 (quality) | Extractor fixes (F2-F7) | sonnet | 144,738 |
| | **Total** | | **2,537,977** |

Subtotals: Phases 1-2 = 549,653; Phase 3 (TypeScript) = 659,270; Phase 4 (Python port) = 693,057; Phase 5 (quality) = 635,997.
Phase 4 by model: opus 173,169 | sonnet 419,424 | haiku 100,464.

Observation: porting cost slightly MORE than the original build (693k vs 659k) because each agent re-read the TypeScript source and tests before writing. A port is not automatically cheap; the cheap-model tier only paid off on mechanical tasks.
