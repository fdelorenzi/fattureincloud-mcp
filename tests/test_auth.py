"""Tests for request-scoped Fatture in Cloud credentials (remote HTTP mode).

In HTTP mode every MCP client sends its own FIC access token. The token must
reach the SDK only for that client's request, never leak into another client's
concurrent request, and never fall back to a server-side token. Cached FIC
data must be namespaced per token so a caller cannot read what another token
fetched.
"""

import asyncio
import importlib
import sys
import threading

import pytest
from unittest.mock import MagicMock, patch


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("FIC_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("FIC_CACHE_DISABLED", raising=False)
    monkeypatch.setenv("FIC_ACCESS_TOKEN", "env_token")
    monkeypatch.setenv("FIC_COMPANY_ID", "100")
    for mod in ("server", "cache", "auth"):
        sys.modules.pop(mod, None)
    return importlib.import_module("server")


@pytest.fixture
def auth(server):
    return importlib.import_module("auth")


def _bearer(server):
    return server.configuration.auth_settings()["OAuth2AuthenticationCodeFlow"]["value"]


# --- token scoping ---------------------------------------------------------

def test_sdk_uses_env_token_when_no_request_token_is_bound(server):
    assert _bearer(server) == "Bearer env_token"


def test_sdk_uses_bound_request_token(server, auth):
    with auth.bound_token("client_token_A"):
        assert _bearer(server) == "Bearer client_token_A"
    assert _bearer(server) == "Bearer env_token"


def test_concurrent_requests_each_see_their_own_token(server, auth):
    seen = {}

    async def request(token):
        with auth.bound_token(token):
            await asyncio.sleep(0.01)  # force interleaving
            seen[token] = _bearer(server)

    async def run():
        await asyncio.gather(*(request(f"tok_{i}") for i in range(20)))

    asyncio.run(run())
    assert seen == {f"tok_{i}": f"Bearer tok_{i}" for i in range(20)}


def test_no_auth_header_when_no_token_anywhere(server, auth):
    server.configuration.access_token = ""
    assert server.configuration.auth_settings() == {}


# --- token format ------------------------------------------------------------

@pytest.mark.parametrize("token", [
    "a/eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9.payload.sig",
    "abcdefghijklmnop",
])
def test_plausible_tokens_are_accepted(auth, token):
    assert auth.is_valid_token_format(token)


@pytest.mark.parametrize("token", [
    "", "short", "has space inside token", "newline\r\ninjected-header",
    "x" * 5000, "tok\x00en_with_nul_byte",
], ids=["empty", "short", "space", "crlf", "too_long", "nul"])
def test_malformed_tokens_are_rejected(auth, token):
    assert not auth.is_valid_token_format(token)


def test_fingerprint_is_stable_and_does_not_contain_token(auth):
    fp = auth.token_fingerprint("secret_token_value")
    assert fp == auth.token_fingerprint("secret_token_value")
    assert fp != auth.token_fingerprint("other_token_value")
    assert "secret" not in fp


# --- cache isolation ---------------------------------------------------------

def test_cache_is_namespaced_per_token(server, auth):
    import cache
    with auth.bound_token("token_A_aaaaaaaa"):
        cache.put("clients", 100, {"secret": "A"})
        assert cache.get("clients", 100) == {"secret": "A"}
    with auth.bound_token("token_B_bbbbbbbb"):
        assert cache.get("clients", 100) is None
    # stdio (unbound) mode keeps its own, unchanged namespace
    assert cache.get("clients", 100) is None


def test_invalidate_all_only_touches_current_token_namespace(server, auth):
    import cache
    with auth.bound_token("token_A_aaaaaaaa"):
        cache.put("clients", 100, {"x": 1})
    with auth.bound_token("token_B_bbbbbbbb"):
        cache.put("clients", 100, {"x": 2})
        cache.invalidate_all(100)
        assert cache.get("clients", 100) is None
    with auth.bound_token("token_A_aaaaaaaa"):
        assert cache.get("clients", 100) == {"x": 1}


# --- tool execution ------------------------------------------------------------

def test_tool_work_runs_off_the_event_loop_thread_with_the_bound_token(server, auth):
    calls = []

    def fake_company_info(company_id):
        calls.append((threading.get_ident(), _bearer(server), company_id))
        resp = MagicMock()
        resp.data.to_dict.return_value = {"name": "ACME"}
        return resp

    async def run():
        with auth.bound_token("client_token_Z"):
            return await server.call_tool("get_company_info", {}), threading.get_ident()

    with patch.object(server.companies_api, "get_company_info", side_effect=fake_company_info):
        out, loop_thread = asyncio.run(run())

    assert "ACME" in out[0].text
    worker_thread, bearer, company_id = calls[0]
    assert worker_thread != loop_thread
    assert bearer == "Bearer client_token_Z"
    assert company_id == 100


def test_tracebacks_hidden_when_disabled(server):
    server.EXPOSE_TRACEBACKS = False
    with patch.object(server.companies_api, "get_company_info",
                      side_effect=RuntimeError("boom")):
        out = asyncio.run(server.call_tool("get_company_info", {}))
    assert "boom" in out[0].text
    assert "Traceback" not in out[0].text
    assert "File \"" not in out[0].text


def test_tracebacks_shown_by_default_for_local_stdio(server):
    with patch.object(server.companies_api, "get_company_info",
                      side_effect=RuntimeError("boom")):
        out = asyncio.run(server.call_tool("get_company_info", {}))
    assert "Traceback" in out[0].text


def test_tools_run_on_the_dedicated_tool_pool(server):
    names = []

    def fake_company_info(company_id):
        names.append(threading.current_thread().name)
        resp = MagicMock()
        resp.data.to_dict.return_value = {"name": "ACME"}
        return resp

    with patch.object(server.companies_api, "get_company_info", side_effect=fake_company_info):
        asyncio.run(server.call_tool("get_company_info", {}))
    assert names[0].startswith("fic-tool")


def test_fic_calls_time_out_instead_of_hanging(server):
    import socket, time
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen()  # accepts connections, never answers
    try:
        server.configuration.host = f"http://127.0.0.1:{silent.getsockname()[1]}"
        server.FIC_REQUEST_TIMEOUT = (1, 1)
        server.configuration.retries = 0
        start = time.monotonic()
        out = asyncio.run(server.call_tool("get_company_info", {}))
        elapsed = time.monotonic() - start
    finally:
        silent.close()
    assert out[0].text.startswith("Errore")
    assert elapsed < 10


def test_remote_mode_lists_upload_tool_for_urls(server):
    server.REMOTE_MODE = True
    names = [t.name for t in asyncio.run(server.list_tools())]
    # listed remotely too: there it accepts only file_url, never file_path
    assert "upload_received_document_attachment" in names
    assert "get_company_info" in names


def test_local_mode_keeps_local_file_tools(server):
    names = [t.name for t in asyncio.run(server.list_tools())]
    assert "upload_received_document_attachment" in names


def test_console_entrypoint_is_synchronous(server):
    import inspect
    assert callable(server.run)
    assert not inspect.iscoroutinefunction(server.run)


def test_cache_put_leaves_no_temp_files_and_invalidate_tolerates_missing(server, tmp_path):
    import cache
    cache.put("clients", 100, {"a": 1})
    cache.invalidate("clients", 100)
    cache.invalidate("clients", 100)  # already gone: must not raise
    cache.put("clients", 100, {"a": 2})
    files = [p.name for p in (tmp_path / "100").iterdir()]
    assert files == ["clients.json"]
