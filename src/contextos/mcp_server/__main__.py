"""`python -m contextos.mcp_server --db <path> [--allow-project a,b] [--stub]`."""
from __future__ import annotations

import argparse
import sys
from typing import NoReturn, Sequence


def _fail(msg: str) -> NoReturn:
    sys.stderr.write(f"contextos-mcp: {msg}\n")
    sys.exit(1)


def main(argv: Sequence[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="contextos.mcp_server")
    p.add_argument("--db", help="path to the ContextOS SQLite DB")
    p.add_argument("--allow-project", help="comma-separated project allow-list")
    p.add_argument("--stub", action="store_true", help="serve a stub service (tests only)")
    p.add_argument("--meko", action="store_true", help="also offer read-only Meko search (sends queries to Meko)")
    ns = p.parse_args(argv)
    allow = [s.strip() for s in (ns.allow_project or "").split(",") if s.strip()] or None

    if ns.stub:
        from .stub_service import create_stub_service
        service = create_stub_service()
    else:
        if not ns.db:
            _fail("usage: python -m contextos.mcp_server --db <path> [--allow-project id,...]")
        try:
            from contextos.retrieval import create_service  # type: ignore[attr-defined]
        except ImportError as e:
            _fail(f"retrieval service not available ({e}); contextos.retrieval must export create_service(db)")
        from contextos.core import open_db
        try:
            db = open_db(ns.db)
        except Exception as e:  # noqa: BLE001
            _fail(f"cannot open DB: {e}")
        service = create_service(db)

    import anyio
    from mcp.server.stdio import stdio_server

    from .server import create_server

    shared = None
    if ns.meko:
        from contextos.meko.client import MekoConfig, MekoError
        from contextos.meko.tool import search_shared
        try:
            if not MekoConfig.from_env().datapack_id:
                _fail("--meko needs MEKO_DATAPACK_ID")
        except MekoError as e:
            _fail(f"--meko: {e}")
        shared = search_shared

    server = create_server(service, allow, shared_search=shared)

    async def run() -> None:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    anyio.run(run)


if __name__ == "__main__":
    main()
