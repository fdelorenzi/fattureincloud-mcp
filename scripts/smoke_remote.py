#!/usr/bin/env python3
"""Smoke-test a deployed remote MCP server.

    MCP_URL=https://<your-app>.up.railway.app/mcp FIC_TOKEN=<your token> \\
        python scripts/smoke_remote.py

Checks the auth gate (no token / malformed / wrong token are refused) and, when
FIC_TOKEN is set, runs a real MCP session: initialize, list tools, read company
info. Read-only: it never writes to Fatture in Cloud.
"""

import asyncio
import json
import os
import sys

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


def check(label, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {label}{'  ' + detail if detail else ''}")
    return ok


async def session_checks(url, token):
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60) as c:
        async with streamable_http_client(url, http_client=c) as (read, write, _):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                tools = [t.name for t in (await session.list_tools()).tools]
                info = (await session.call_tool("get_company_info", {})).content[0].text
    results = [
        check("initialize", bool(init.serverInfo.name), init.serverInfo.name),
        check("list_tools", "get_company_info" in tools, f"{len(tools)} tools"),
    ]
    try:
        name = json.loads(info).get("name")
        results.append(check("get_company_info", bool(name), name))
    except json.JSONDecodeError:
        results.append(check("get_company_info", False, info[:200]))
    return results


def main():
    url = os.environ["MCP_URL"]
    token = os.environ.get("FIC_TOKEN")
    base = url.rsplit("/mcp", 1)[0]
    results = [
        check("healthz", httpx.get(f"{base}/healthz", timeout=15).status_code == 200),
        check("no token -> 401", httpx.post(url, json={}, timeout=15).status_code == 401),
        check("malformed token -> 401", httpx.post(
            url, json={}, headers={"Authorization": "Bearer x"}, timeout=15).status_code == 401),
    ]
    r = httpx.post(url, json={}, timeout=30,
                   headers={"Authorization": "Bearer a/not-a-real-token-000000000000"})
    results.append(check("token rejected by FIC -> 401", r.status_code == 401, str(r.status_code)))
    if token:
        results += asyncio.run(session_checks(url, token))
    else:
        print("SKIP  MCP session (set FIC_TOKEN to run it)")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
