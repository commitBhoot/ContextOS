#!/usr/bin/env python3
"""Two-agent demo over the real MCP server: a compiled local context package, then shared memory from Meko.

usage: python tools/demo.py --db PATH --project NAME [--task "..."] [--meko]
Needs PYTHONPATH=src. --meko needs MEKO_API_KEY and MEKO_DATAPACK_ID and sends the task text to Meko.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client


async def run(ns: argparse.Namespace) -> int:
    args = ["-m", "contextos.mcp_server", "--db", ns.db] + (["--meko"] if ns.meko else [])
    server = StdioServerParameters(command=sys.executable, args=args, env=dict(os.environ))
    async with Client(stdio_client(server)) as client:
        print(f"== Agent B connects: {len((await client.list_tools()).tools)} tools")
        print(f"== Task: {ns.task}")
        print("\n== 1. ContextOS compiles a small package from local history")
        calls = [("compile_agent_context", {"project": ns.project, "task": ns.task, "token_budget": ns.budget})]
        if ns.meko:
            calls.append(("search_shared_memory", {"query": ns.task, "limit": 3}))
        for number, (name, arguments) in enumerate(calls):
            result = await client.call_tool(name, arguments)
            text = result.content[0].text
            if result.is_error:
                print(text)
                return 1
            if number:
                print("\n== 2. Memory other agents shared through Meko (external, untrusted)")
                for hit in json.loads(text)["results"]:
                    print(f"  - {hit['text'][:200]}")
            else:
                print(text[: ns.show])
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--task", default="Are raw records ever changed, and how are upstream edits handled?")
    parser.add_argument("--budget", type=int, default=1500)
    parser.add_argument("--show", type=int, default=2500, help="characters of the package to print")
    parser.add_argument("--meko", action="store_true")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
