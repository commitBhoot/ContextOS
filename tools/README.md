# tools

Dev tooling for ContextOS. Python stdlib only; run with the repo venv (`.venv\Scripts\python.exe`).
Python port of Memora's `gen-synthetic.ts` and `bench-search.ts`.
- `gen_synthetic.py --events N --db out.db --seed S`: seeded synthetic corpus in a fresh ContextOS DB (3 projects, 6 sources, redacted canaries, needles, near-dups).
- `bench_search.py --db out.db [--reps 100]`: read-only FTS5 latency, 20 queries with project filter, markdown table + DB size.
- Write generated DBs to a scratch directory, not the repo. Same seed gives the same corpus.
- Body length is log-normal (median 400 B, p99 ~40 KB), mean ~2.7 KB, so DB size tracks that.
- Results are synthetic and hardware-specific; label them with the machine they ran on.
- FTS5 `optimize` runs at the end of generation; its time is printed separately.
- Not generated: items, classifications, summaries, relations, tombstones, anomalies.
