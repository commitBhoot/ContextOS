# 08 Extraction fixes: diagnosis and plan

Baseline (`tools/eval_extraction.py`, 104 gold records, 50 gold items): strict F1 0.055 (TP 3, FP 57, FN 47), kind-agnostic F1 0.109. Counts come from the rebuilt DB and the eval report. All examples are invented.

## 1. Root causes

False positives, each assigned to its first applicable cause:

| # | Cause | Evidence | Share of FP |
|---|---|---|---|
| C1 | Agent and harness text is ingested as `prompt`/`user` and extracted as if the human said it | Only 23 of 120 `prompt` records are human. The other 97: sub-agent hand-backs and inter-session messages (36), system reminders (29), prompts written for sub-agents (18, `isSidechain`), task notifications (13), harness notices (1). The 52 gold records of these origins hold **0** gold items. | **43/57 (75%)** (sub-agent prompts 20, hand-backs 15, reminders 6, notices 2). `ext.constraint.user` alone: 26 FP. |
| C2 | Segmentation ignores markdown. `_SENTENCE` splits at every `.`, so `**Label.** text` yields titles starting with `** `. Bullets, table rows and labels become items, and file-name dots cut fragments. | 20 FP titles start with a markdown marker; 7 start with a file-extension stub. | 10/57 (18%) as primary cause; also affects 17 C1 FPs |
| C3 | The lexicon is weak and the first matching rule wins | Incidental "instead of" or "error" (as a noun) fires rules (4 FP). 3 issues are extracted with the wrong kind. | 4/57 (7%) + 3 wrong-kind |
| C4 | The body duplicates the title ("X: X") | 54/57 FPs and 80/185 DB items have `title == body` | 0 (token-set matching hides it); product noise |

False negatives (47):

- **R1:** 40/50 gold items come from `assistant` records (7 from human prompts, 2 from one task notification, 1 from a tool call).
- **R2:** 33/50 items sit on a markdown bullet, mostly under a bold section label that predicts the kind.
- **R3:** The cap of one item per kind per record makes 17 items unreachable.
- **R4:** The record-level `is_resolution` check blocks issues in 7/15 assistant gold records, because each says "N tests pass".
- **R5:** The current regexes fire with the correct kind on the source line of only about 4/50 items.
- **R6:** The same human prompt exists in both sources, but eval attributes the item only to `primary_record_id`.

**Verdict on the suspicion.** C1, C2 and C4 are confirmed. "Constraints fire on assistant prose" is partly refuted: the rule already requires a `prompt` record. It fires on agent text that ingest labels as the user, which is C1.

## 2. Ordered fixes

The F1 figures are estimates from a throwaway prototype run against the gold set.

**F1. Ingest tagging of non-human text** (ingest)
- Tag a `user`-line text block as `kind='system', role='system'` when, after leading whitespace, it starts with any of these:
  - an inter-session message preamble
  - `<agent-message`, `<task-notification`, `<system-reminder`
  - `[SYSTEM NOTIFICATION`, `<command-`, `<local-command`, `Caveat:`
- Set `meta.origin` ∈ {`agent_message`, `task_notification`, `system_reminder`, `harness_notice`, `command`}.
- Tag sidechain `user` text as `system`/`system` with `meta.origin='subagent_prompt'`.
- If leading reminder blocks are followed by 20 or more non-space characters, keep the record as `prompt`/`user` and set `meta.text_offset`.
- Apply the same test in the context-mode adapter: 21 of its 32 prompt events are agent text.
- Bump the adapter version.
- *Tests:*
  - An invented agent-message wrapper maps to `system`/`agent_message`.
  - Sidechain user text maps to `subagent_prompt`.
  - A reminder block followed by "Please rename the config loader." stays `prompt` with `text_offset > 0`.
  - "Use Postgres for the queue." stays `prompt`/`user`.
- *Expected:* FP 57→14, F1 0.055→**0.09**.

**F2. Origin and role gate in the extractor** (classify; defensive, so it does not wait for F1)
- Run the textual rules only on non-sidechain `assistant` records, and on `prompt` records whose `meta.origin` is absent or `human` and that do not match the F1 marker regex. Skip `system` records entirely.
- Keep tool-derived rules (edit, install, toolerr) on sidechain records, because one gold item is a sub-agent file write.
- Constraints come from human prompts only. Issues and implementations come from assistant records only.
- *Tests:*
  - A `system` record "You must never commit." yields nothing.
  - A sidechain assistant record "I added a parser." yields nothing.
  - A sidechain `Write` call still yields an implementation item.

**F3. Markdown-aware segmentation and fragment filter** (classify)
- Work line by line. Skip code fences, table rows, `#` headings, and label lines (ending in `:` or fully bold). Keep each label for F4.
- Strip bullet and number markers, `**`, backticks and `[t](u)` links.
- Split a sentence only at `[.!?]` followed by whitespace and an uppercase letter or `(`. Dots inside `a.ts`, `1.2` and `e.g.` must not split.
- Drop a segment if it is under 25 characters, has fewer than 5 words, ends with `?`, or is first-person progress chatter (`I'm checking`, `I'll`, `I haven't`).
- *Tests:*
  - "- **Cache.** The loader reads `app.config.ts` first." gives the lead-in "Cache" and one sentence.
  - "**Why we split it:**" is a label.
  - "| a | 2 |" and "I'm checking that now." yield nothing.
- *Expected:* about **0.12**.

**F4. Structure-aware units with section-label kind priors** (classify; the main recall lever)
- A unit is a bullet together with its continuation lines.
- If the unit has a bold lead-in, its title is `Topic: <first sentence>`.
- The kind comes from the current label, checked in this order:
  - issue: wrong, gap, problem, issue, conflict, risk, caveat, missing, not verified, limitation
  - decision: decision, decided, deviation, picked, chose, default
  - implementation: verified by me, reported, built, done, implemented, added
  - fact: finding, confirmed, setup, environment, notes
- A bold lead-in on a prose paragraph acts as a label for that paragraph only.
- When no label applies, fall back to F6.
- *Tests:*
  - "**Still broken:**" followed by "- **Export.** CSV export drops the header row." gives an issue "Export: CSV export drops the header row."
  - "**Decisions I made:**" followed by "- **Queue:** one worker per host." gives a decision.
- *Expected:* **0.30–0.32** (P ≈ 0.23, R ≈ 0.50). The two halves score 0.306 and 0.326. Without F1 and F2 the same code scores only 0.116.

**F5. Multiple items per record and per-sentence resolution** (classify)
- Allow up to 8 items per record. Each segment gets exactly one kind, with priority issue > implementation > decision > fact (constraint first on human prompts).
- Apply the resolution test per segment instead of per record.
- `_resolve_issues` fires only on a resolving segment that shares at least 2 tokens with the open issue.
- *Tests:*
  - "All 12 tests pass. Import still fails on empty files." yields an issue.
  - "The flaky timeout is fixed." yields none.
- *Expected:* this is included in the F4 estimate. On its own, before F3 and F4, it lowers F1 (0.121→0.104), so land it after them.

**F6. Positive evidence per kind** (classify; used when no label applies)
- **issue:** `does not`, `has no <noun>`, a number and unit plus `miss|over|exceeds` a target, `disagree`, `untested`, `not yet exercised`, `undercount`, `collide`.
- **implementation:** `<component> is|are done|built|ported|complete`, `N tests pass`, `I added|created <file>`. `built-in` must not match.
- **decision:** `I/we decided|chose|picked`, `as you decided`, `X instead of Y` only with a chooser or a `because`, `default <x> is`.
- **fact:** present-tense properties of a tool or environment: `supports`, `works on this machine`, `is licensed`, `schema version is N`.
- **constraint:** in human text only, a clause that starts with `do not`, `never`, `must`, `avoid`, or `prefer X over Y`.
- *Tests:* one positive and one negative sentence per pattern (negative example: "The error panel shows a summary.").
- *Expected:* about +0.01, mostly by converting kind-agnostic matches into strict matches (29 vs 26).

**F7. Title and body construction, and dedupe** (classify)
- The title is the lead-in plus the first sentence, at most 200 characters, with no markdown.
- The body is the rest of the unit, or empty. It never repeats the title.
- The dedupe key is the normalised title: lowercase, punctuation and markdown stripped.
- *Tests:* a single-sentence bullet gets an empty body, and duplicate bullets give one item.
- *Expected:* F1 ≈ 0, and the compiled package is about half the size.

**F8. Eval attribution** (`tools/eval_extraction.py`)
- `load_actual` attributes each item to every record in `item_evidence`. This recovers up to 2 TP (R6).

## 3. Recall plan

Signals that the gold items share, stated abstractly:
- **Report shape:** a bold section label, then bullets that start with a bold topic. The label carries the kind (F4).
- **Issues:** a missing capability or attribute together with its consequence; a measured value against a target; two documents that disagree; an untested path.
- **Implementations:** a component, a completion verb, and evidence (a test count or a created file).
- **Decisions:** a choice with the rejected alternative and a reason; defaults the agent picked; in human prompts, an imperative that names a technology or location ("Do this in <language>"). That imperative is a decision, not a constraint.
- **Facts:** present-tense, often versioned, statements about an external tool or the machine.
- **Constraints:** binding human imperatives only. Annotators keep few of the many in a pasted brief, so expect precision to stay low.

## 4. Ownership

| Implementer | Files | Fixes |
|---|---|---|
| A (ingest) | `ingest/transcript_adapter.py`, `ingest/context_mode_adapter.py`, `tests/ingest/*` | F1 |
| B (classify) | `classify/extract.py` (optionally a new `classify/segment.py`), `tests/classify/*`, `tools/eval_extraction.py` | F2–F8 |

The two implementers share one contract:
- `kind='system'`, `role='system'` (already allowed by the schema CHECK)
- the `meta.origin` values and `meta.text_offset`
- the existing `meta.isSidechain`

B's fallback marker gate lets either side merge first.

## 5. Evaluation protocol

1. After each fix, run `python tools/eval_extraction.py`. Log strict and kind-agnostic F1, per-kind results and `top_fp_rules`.
2. Split the gold records, sorted by `(stream_key, source_ref)`. Even indices are the dev set, used for tuning vocabularies and thresholds. Odd indices are held out and reported only after a change is frozen.
3. Accept a fix only if strict F1 does not drop on the full set or on either half. Treat a change of fewer than 2 TP as noise, since one item is worth 2 recall points.
4. Overfitting risk is high:
   - The label vocabulary comes from about 15 reports written in a single style.
   - The gold set has only 50 items, and annotation is inconsistent: content was kept in a task notification but not in the assistant record that restated it.
   - Before claiming more than 0.3, annotate 50 or more fresh records from other sessions, following `07-gold-guidelines.md`.
5. Unit tests use invented text only. Never copy from `data/private`.
