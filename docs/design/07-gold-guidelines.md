# Gold annotation guidelines (extraction quality)

Goal: for each sampled source record, list the items an ideal extractor SHOULD produce (possibly none). Used for precision/recall of `contextos.classify.extract`.

An item is a short, self-contained statement a future agent joining the project would need. `text` = a concise paraphrase or the exact sentence (<= 200 chars), no markdown markers (`**`, `- `, `#`).

Kinds:
- decision: a choice made between options, by the user or agreed in conversation ("use SQLite + FTS5", "Python instead of TypeScript"). NOT a proposal still awaiting an answer, NOT a list of options.
- constraint: a rule that must hold ("never modify the source DB", "must be local-first"). Must be stated as binding by the USER, or a design rule the project adopted. NOT generic advice, NOT an instruction that exists only inside a prompt written for a sub-agent.
- issue: a concrete problem observed (error, failing test, performance miss, bug, known gap) with enough detail to act on.
- implementation: a concrete change made or built (file/module created, behaviour implemented). Not a plan.
- dependency: a package/tool/service the project relies on or installed.
- fact: a verified fact about the environment or an external system worth remembering.

Never extract: headings/labels/fragments ("**Why I chose Node:**"), questions, greetings, status chatter, restated text from documentation or reports, text from agent-to-agent instructions, raw tool output with no conclusion, duplicate statements of an item already listed from the same record.

Output per record (one JSON object per line, UTF-8): {"source_ref": <copy>, "stream_key": <copy>, "expected": [{"kind": "...", "text": "..."}]} with "expected": [] when nothing qualifies. Add "note" only if the record was ambiguous. Be strict: an empty list is a normal, common answer.
