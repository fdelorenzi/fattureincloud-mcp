"""Shared tool pool: one token cannot starve the others (security audit run-1),
plus the remote-mode hardening of tool annotations and error logging."""

import asyncio
import importlib
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fattureincloud_python_sdk.exceptions import ApiException


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("FIC_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("FIC_COMPANY_ID", "100")
    for mod in ("server", "cache", "auth"):
        sys.modules.pop(mod, None)
    return importlib.import_module("server")


def _blocking_tool(server, monkeypatch, release):
    ran = []

    def fake(name, arguments):
        ran.append((server.auth.current_token.get(), arguments.get("n")))
        release.wait(5)
        return [server.TextContent(type="text", text="ok")]

    monkeypatch.setattr(server, "_call_tool_sync", fake)
    return ran


def _call(server, token, n):
    with server.auth.bound_token(token):
        return asyncio.ensure_future(server.call_tool("list_clients", {"n": n}))


def test_token_over_its_share_waits_while_others_still_run(server, monkeypatch):
    release = threading.Event()
    ran = _blocking_tool(server, monkeypatch, release)
    monkeypatch.setattr(server, "_TOOL_EXECUTOR", ThreadPoolExecutor(8))

    async def main():
        calls = [_call(server, "token-a", i) for i in range(server.TOOL_CALLS_PER_TOKEN + 1)]
        calls.append(_call(server, "token-b", 0))
        await asyncio.sleep(0.2)
        started = list(ran)
        release.set()
        return started, await asyncio.gather(*calls)

    started, results = asyncio.run(main())
    assert ("token-b", 0) in started                                  # not starved
    assert ("token-a", server.TOOL_CALLS_PER_TOKEN) not in started    # over its share
    assert all(r[0].text == "ok" for r in results)                    # ...but not refused
    assert server._token_gates == {}


def test_token_over_its_share_gets_busy_after_the_deadline(server, monkeypatch):
    release = threading.Event()
    ran = _blocking_tool(server, monkeypatch, release)
    monkeypatch.setattr(server, "TOOL_QUEUE_TIMEOUT_SECONDS", 0.2)

    async def main():
        hogs = [_call(server, "token-a", i) for i in range(server.TOOL_CALLS_PER_TOKEN)]
        await asyncio.sleep(0.05)
        over = await asyncio.wait_for(_call(server, "token-a", 99), 2)
        release.set()
        await asyncio.gather(*hogs)
        return over

    over = asyncio.run(main())
    assert json.loads(over[0].text)["success"] is False
    assert ("token-a", 99) not in ran


def test_call_still_queued_after_the_deadline_never_runs(server, monkeypatch):
    release = threading.Event()
    ran = _blocking_tool(server, monkeypatch, release)
    monkeypatch.setattr(server, "_TOOL_EXECUTOR", ThreadPoolExecutor(1))
    monkeypatch.setattr(server, "TOOL_QUEUE_TIMEOUT_SECONDS", 0.2)

    async def main():
        first = _call(server, "token-a", 1)
        queued = await asyncio.wait_for(_call(server, "token-b", 2), 2)
        release.set()
        return queued, await first

    queued, first = asyncio.run(main())
    assert json.loads(queued[0].text)["success"] is False
    assert first[0].text == "ok"
    assert ("token-b", 2) not in ran


def test_rate_limit_sleep_is_capped(server, monkeypatch):
    slept = []
    monkeypatch.setattr(server.time, "sleep", slept.append)
    calls = {"n": 0}
    fn_exc = ApiException(status=429)
    fn_exc.headers = {"Retry-After": "3600"}

    def fn_with_header(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise fn_exc
        return "page"

    assert server._list_page(fn_with_header) == "page"
    assert slept and max(slept) <= server.RATE_LIMIT_MAX_SLEEP


def test_irreversible_sends_are_annotated_destructive(server):
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert tools["send_to_sdi"].annotations.destructive_hint is True
    assert tools["send_email"].annotations.destructive_hint is True


def test_remote_tool_error_log_omits_fic_response_body(server, monkeypatch, capsys):
    monkeypatch.setattr(server, "EXPOSE_TRACEBACKS", False)
    exc = ApiException(status=400, reason="Bad Request")
    exc.body = '{"client": "Mario Rossi, IBAN IT60X0542811101000000123456"}'

    def boom(**kwargs):
        raise exc

    monkeypatch.setattr(server.clients_api, "list_clients", boom)
    server._call_tool_sync("list_clients", {})
    err = capsys.readouterr().err
    assert "list_clients" in err and "400" in err
    assert "IBAN" not in err and "Traceback" not in err
