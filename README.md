# ContextOS

Project memory for AI agents that you can audit. ContextOS reads what your coding sessions already
captured, redacts secrets, sorts it into decisions, issues and constraints that link back to the
original record, and hands the next agent a token-budgeted package over MCP. Selected items can be
shared between agents through [Meko](https://mekodata.ai).

**Status: prototype.** See [Limits](#limits).

```
Context Mode DB ─┐
                 ├─► ingest (redact) ─► local SQLite ─► classify ─► rank + compile ─► MCP ─► agents
Claude transcripts┘                                        │
                                                           └─► push (you choose) ─► Meko ─► other agents

Claude Code hooks ─► handoff note (local) ─► next session; optionally shared through Meko
```

## Quickstart

Needs Python 3.11 or newer (CI tests 3.11 to 3.13 on Ubuntu). Run from the project folder. The two
last commands load a sample session into a local store and print a context package from it. No Meko
account is needed.

PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[mcp,dev]"
.\.venv\Scripts\python.exe -m contextos.ingest --db atlas.db --project atlas --transcript examples/sample_session.jsonl
.\.venv\Scripts\python.exe tools/demo.py --db atlas.db --project atlas
```

Linux:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[mcp,dev]"
.venv/bin/python -m contextos.ingest --db atlas.db --project atlas --transcript examples/sample_session.jsonl
.venv/bin/python tools/demo.py --db atlas.db --project atlas
```

Tests: `python -m pytest -q` with the same interpreter.

## Use

MCP server (8 local tools):

```powershell
.\.venv\Scripts\python.exe -m contextos.mcp_server --db <store.db>
```

Add `--meko` for a ninth, read-only tool, `search_shared_memory`. It sends the search text to Meko.

Meko needs `MEKO_API_KEY` and `MEKO_DATAPACK_ID` as environment variables.

```powershell
.\.venv\Scripts\python.exe -m contextos.meko check
```

```powershell
.\.venv\Scripts\python.exe -m contextos.meko push --db <store.db> --project <name>
```

`push` is a dry run until you add `--send`. Pick items with `--ids 101,102`.

Add `--meko` to the demo to also search shared memory:

```powershell
.\.venv\Scripts\python.exe tools\demo.py --db <store.db> --project <name> --meko
```

## Handoff across sessions

Claude Code hooks that save the conversation and give the next session a short note.

```powershell
.\.venv\Scripts\python.exe -m contextos.handoff install
```

`install` merges four hooks (`PreCompact`, `Stop`, `SessionEnd`, `SessionStart`) into
`.claude/settings.local.json` of the current folder.

- Each save writes `history.md` (the conversation) and `note.md` (at most 9,000 characters), redacted
  first, under `~/.contextos/handoff` (or `CONTEXTOS_HANDOFF_DIR`).
- On startup, `/clear` or compaction, the newest note from the last 24 hours is added to the session.
- `handoff search --history <history.md> <words>` searches a saved history locally.

Sharing the note through Meko (`python -m contextos.handoff ...`):

| Command | What it does |
|---|---|
| `share` | Prints the note it would upload. Sends nothing. |
| `share --send` | Uploads the note. |
| `pull` | Fetches the shared note and prints it. |
| `auto on`, `auto off`, `auto status` | Automatic sharing for this folder. Off by default. |

**With `auto on`, the hooks upload the note, which holds conversation text, without a preview.** They
upload when a changed note is saved (after ordinary replies, at most once every 5 minutes) and, at
startup or `/clear`, fetch a shared note and use it if it is newer than the local one. `--project NAME`
sets the shared name; the default is the folder name. On Windows, handoff also reads the two `MEKO_`
variables from your user environment settings.

## Privacy

The local store and MCP tools stay on your machine unless you use Meko. These send data to Meko:

| Action | Sent |
|---|---|
| `meko push --send` | the selected items |
| `meko upload --send` | this README, design docs and source files under `--root` |
| `meko search`, `search_shared_memory` (`--meko`), `tools/demo.py --meko` | the search text |
| `handoff share --send` | the latest handoff note |
| `handoff pull` | the project name and requests for the note |
| hooks after `handoff auto on` | handoff notes, without preview, and requests for shared notes |

`meko check` also connects, to read Meko's tool list.

- Secrets are redacted before storage and again before upload. Uploaded text also has your home folder
  and e-mail addresses hidden. All of this is pattern-based and can miss things, so a note can still
  contain private conversation text.
- Source databases are opened read-only.
- What your agent does with a note or package (such as sending it to its model provider) is outside
  ContextOS.

## Limits

- The extraction and token figures below come from private labelled data and runs that are not in this
  repository, so you cannot reproduce them from it.
- **Extraction is weak.** Strict F1 0.345 (precision 0.263, recall 0.500) on 104 records labelled by
  AI agents, not people, and partly used while tuning.
- Compiled packages can contain items unrelated to the task.
- **No token saving.** In one run with five questions on 2026-12-16, an agent searching the full
  history answered 5/5 using 75,328 tokens; an agent given ContextOS packages answered 3.5/5 using
  83,807. Totals are as reported by the agent harness and include its own overhead.
- Raw-text search misses the proposed speed target at 100,000 records (synthetic data).
- Meko data is searched live; it is not imported into the local store.
- The project allow-list is enforced in the MCP server only.

## License

MIT, see [LICENSE](LICENSE).
