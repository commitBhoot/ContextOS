# Meko connection (Phase 3b)

Status: `check` and `search` verified against the live service on 2026-12-16. **No memory has been pushed yet.**

Live schemas differ from the docs: `memory_add` and `memory_search` require `conversation_id` (created with
`conversation_create`, fixed `session_id` `contextos-sync`), and `metadata` is a JSON string.

## Scope

- **push**: copy ContextOS extracted items (decisions, issues, ...) to Meko as memories.
- **search**: query Meko memories live and show them as external results.
- **check**: connect, list tools, and confirm the argument names we send exist in Meko's schemas.

Out of scope for now: ingesting Meko data into the local store. `source.adapter` has a CHECK
constraint that allows only `context-mode` and `claude-transcript`, so that needs schema v2.

## What Meko documents (vendor docs, unverified by us)

- Remote MCP, streamable HTTP, `https://mcp.mekodata.ai/mcp`
- Headers: `Authorization: Bearer <key>` (key starts `mko_tkn_`), `User-Agent: meko-mcp-installer/1.0`
  (the docs say to keep this value)
- `memory_add`: text, conversation_id, agent_id, run_id, metadata, messages, datapack_id
- `memory_search`: query, conversation_id, agent_id, limit, datapack_id, run_id. The response has
  `results` ranked by `score`, and an `error` field that separates failure from no results.
- `datapack_list`: limit, query
- Do not send a `scope` argument (removed in v2.1.0).
- Over quota: `free_tier_limit_reached` with `metric_name`, `resets_at`.
  Free tier: 10,000 memory adds, 1,000 searches (one-time).
- Exact types and required/optional flags are not documented. `check` reads them from `tools/list`.

## Safety rules

1. Nothing is sent unless the user passes `--send`. The default is a dry run.
2. `--project` is required. Only that project's items are sent.
3. Only item title and body are sent, passed through `redact()` again first. No raw records, no
   file paths, no session ids.
4. The key is read from `MEKO_API_KEY`. It is never printed, logged, stored or put in an error.
5. Results from Meko are external, untrusted text. They are labelled and never written to the store.
6. No automatic retry of writes: `memory_add` has no duplicate check.

## Modules (`src/contextos/meko/`)

`client.py`

```python
DEFAULT_URL = "https://mcp.mekodata.ai/mcp"
class MekoError(Exception): code: str   # CONFIG | AUTH | QUOTA | TRANSPORT | TOOL
@dataclass(frozen=True)
class MekoConfig:  api_key (repr=False), datapack_id: str|None, url: str
    @classmethod from_env(cls, env: Mapping[str,str] | None = None) -> "MekoConfig"
    # MEKO_API_KEY required; MEKO_DATAPACK_ID, MEKO_MCP_URL optional. Non-https URL -> CONFIG
    # (http allowed only for localhost / 127.0.0.1).
class ToolCaller(Protocol):
    async def list_tools(self) -> dict[str, dict]      # name -> input JSON schema
    async def call(self, name: str, arguments: dict) -> dict   # parsed result
@asynccontextmanager
async def connect(config: MekoConfig) -> AsyncIterator[ToolCaller]
```

`sink.py`

```python
@dataclass(frozen=True)
class Memory: item_id: int; key: str; kind: str; text: str; metadata: dict[str,str]
def pending(db: sqlite3.Connection, ledger: Ledger, project: str, limit: int) -> list[Memory]
    # project matches project.name or project.project_key; only status='open'; skips keys in ledger
class Ledger:  Ledger(path); has(datapack_id, key) / add(datapack_id, key); close()
    # sidecar SQLite file, separate from the store: no schema change
async def push(caller, memories, ledger, *, datapack_id, agent_id="contextos") -> PushResult
    # PushResult(sent: int, failed: int, stopped: str|None); record in ledger only after success;
    # stop on first QUOTA/AUTH/TRANSPORT error
```

`Memory.key` = sha256 of project_key + item.dedupe_key. `metadata` includes `origin="contextos"`,
`item_key`, `kind`, `tier`.

`recall.py` and `__main__.py`

```python
@dataclass(frozen=True)
class Hit: text: str; score: float|None; memory_id: str|None; from_contextos: bool
async def search(caller, query, *, datapack_id, limit=10) -> list[Hit]
# CLI: python -m contextos.meko check
#      python -m contextos.meko push --db PATH --project NAME [--limit 20] [--send]
#      python -m contextos.meko search "query" [--limit 10]
```
