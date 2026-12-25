"""End-to-end tests for the remote (Streamable HTTP) MCP server.

Everything runs over real sockets: the official MCP client talks to the real
uvicorn-hosted server, whose real FIC SDK calls go to a fake Fatture in Cloud
API. The fake API records which bearer token and company id actually arrived, so
the tests prove per-client credentials end to end, not a mock of them.
"""

import asyncio
import importlib
import json
import socket
import sys
import threading
import time

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

COMPANY_ID = 100
OTHER_COMPANY_ID = 200
MCP_PATH = f"/mcp/c/{COMPANY_ID}"
TOKEN_A = "a/token-alpha-0123456789abcdef"
TOKEN_B = "a/token-bravo-0123456789abcdef"
VALID_TOKENS = {TOKEN_A: "Alpha srl", TOKEN_B: "Bravo spa"}
TOKEN_COMPANIES = {TOKEN_A: {COMPANY_ID, OTHER_COMPANY_ID}, TOKEN_B: {COMPANY_ID}}


# --- harness -----------------------------------------------------------------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Served:
    def __init__(self, app):
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="on",
            proxy_headers=False))  # as in production (http_server.main)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=10)


class FakeFic:
    """Minimal Fatture in Cloud API: company info, gated by bearer token."""

    def __init__(self):
        self.requests = []  # (bearer token, company id)
        self.paths = []     # every path requested, any route

        async def record_any(request):
            self.paths.append(request.url.path)
            return JSONResponse({"error": {"message": "not faked"}}, status_code=500)

        async def company_info(request):
            token = request.headers.get("authorization", "").removeprefix("Bearer ")
            company = int(request.path_params["company_id"])
            self.paths.append(request.url.path)
            self.requests.append((token, company))
            if token not in VALID_TOKENS:
                return JSONResponse({"error": {"message": "Unauthorized"}}, status_code=401)
            if company not in TOKEN_COMPANIES[token]:
                return JSONResponse({"error": {"message": "Forbidden"}}, status_code=403)
            await asyncio.sleep(0.05)  # widen the window for concurrent requests
            return JSONResponse({"data": {"id": company, "name": VALID_TOKENS[token]}})

        self.pending = []

        async def pending(request):
            q = request.query_params
            assert q["sort"] == "-id"
            rows = sorted((d for d in self.pending if d["type"] == q["type"]),
                          key=lambda d: -d["id"])
            size, page = int(q["per_page"]), int(q["page"])
            return JSONResponse({"data": rows[(page - 1) * size:page * size], "current_page": page,
                                 "last_page": max(1, -(-len(rows) // size))})

        self.app = Starlette(routes=[
            Route("/c/{company_id:int}/company/info", company_info),
            Route("/c/{company_id:int}/received_documents/pending", pending),
            Route("/{rest:path}", record_any, methods=["GET", "POST", "PUT", "DELETE"]),
        ])


@pytest.fixture
def fic():
    fake = FakeFic()
    with _Served(fake.app) as served:
        fake.url = served.url
        yield fake


@pytest.fixture
def http_server(tmp_path, monkeypatch, fic):
    monkeypatch.setenv("FIC_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("FIC_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("FIC_COMPANY_ID", raising=False)
    for mod in ("server", "cache", "auth", "http_server"):
        sys.modules.pop(mod, None)
    mod = importlib.import_module("http_server")
    mod.server.configuration.host = fic.url
    mod.server.configuration.access_token = ""  # a developer's .env must not leak in
    return mod


@pytest.fixture
def mcp_url(http_server):
    with _Served(http_server.create_app()) as served:
        yield served.url + MCP_PATH


async def _call(url, token, tool, args=None):
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"},
                                 timeout=30) as client:
        async with streamable_http_client(url, http_client=client) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool, args or {})
                return result.content[0].text


# --- configuration -------------------------------------------------------------

def test_refuses_to_start_with_server_side_fic_token(http_server):
    with pytest.raises(http_server.ConfigError, match="FIC_ACCESS_TOKEN"):
        http_server.load_settings({"FIC_ACCESS_TOKEN": "x"})


def test_settings_defaults(http_server):
    s = http_server.load_settings({})
    assert (s.port, s.allowed_hosts) == (8000, [])


def test_settings_from_env(http_server):
    s = http_server.load_settings({
        "PORT": "9123",
        "MCP_ALLOWED_HOSTS": "fic.up.railway.app, mcp.example.com",
    })
    assert s.port == 9123
    assert s.allowed_hosts == ["fic.up.railway.app", "mcp.example.com"]


# --- HTTP auth gate ----------------------------------------------------------------

def test_health_endpoint_needs_no_auth(mcp_url):
    r = httpx.get(mcp_url.removesuffix(MCP_PATH) + "/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_missing_token_is_rejected_before_mcp(mcp_url, fic):
    r = httpx.post(mcp_url, json={})
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")
    assert fic.requests == []


def test_malformed_token_is_rejected_without_calling_fic(mcp_url, fic):
    r = httpx.post(mcp_url, json={}, headers={"Authorization": "Bearer short"})
    assert r.status_code == 401
    assert fic.requests == []


def test_non_bearer_scheme_is_rejected(mcp_url):
    r = httpx.post(mcp_url, json={}, headers={"Authorization": f"Basic {TOKEN_A}"})
    assert r.status_code == 401


def test_token_rejected_by_fic_gets_401(mcp_url, fic):
    bad = "a/token-invalid-0123456789abcdef"
    r = httpx.post(mcp_url, json={}, headers={"Authorization": f"Bearer {bad}"})
    assert r.status_code == 401
    assert fic.requests == [(bad, COMPANY_ID)]


def test_repeated_auth_failures_are_rate_limited(mcp_url):
    statuses = [
        httpx.post(mcp_url, json={},
                   headers={"Authorization": f"Bearer a/token-invalid-{i:020d}"}).status_code
        for i in range(15)
    ]
    assert statuses[0] == 401
    assert statuses[-1] == 429


def test_fic_outage_during_verification_is_503(http_server, fic):
    http_server.server.configuration.host = "http://127.0.0.1:1"  # nothing listens
    with _Served(http_server.create_app()) as served:
        r = httpx.post(served.url + MCP_PATH, json={},
                       headers={"Authorization": f"Bearer {TOKEN_A}"})
    assert r.status_code == 503


def test_dns_rebinding_protection_rejects_unknown_host(http_server):
    with _Served(http_server.create_app(allowed_hosts=["mcp.example.com"],
                                        verify_token=lambda t, c: True)) as served:
        r = httpx.post(served.url + MCP_PATH, json={},
                       headers={"Authorization": f"Bearer {TOKEN_A}"})
    assert r.status_code in (403, 421)


# --- full MCP sessions -----------------------------------------------------------------

def test_mcp_session_lists_tools(mcp_url):
    async def run():
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {TOKEN_A}"}) as c:
            async with streamable_http_client(mcp_url, http_client=c) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return [t.name for t in (await session.list_tools()).tools]

    names = asyncio.run(run())
    assert "get_company_info" in names
    assert "list_invoices" in names


def test_tool_call_reaches_fic_with_the_callers_token(mcp_url, fic):
    text = asyncio.run(_call(mcp_url, TOKEN_A, "get_company_info"))
    assert json.loads(text)["name"] == "Alpha srl"
    assert set(fic.requests) == {(TOKEN_A, COMPANY_ID)}


def test_concurrent_clients_with_different_tokens_are_isolated(mcp_url, fic):
    async def run():
        jobs = [_call(mcp_url, tok, "get_company_info")
                for tok in [TOKEN_A, TOKEN_B] * 5]
        return await asyncio.gather(*jobs)

    texts = asyncio.run(run())
    names = [json.loads(t)["name"] for t in texts]
    assert names == ["Alpha srl", "Bravo spa"] * 5
    assert {tok for tok, _ in fic.requests} == {TOKEN_A, TOKEN_B}
    assert {company for _, company in fic.requests} == {COMPANY_ID}


def test_company_comes_from_the_url_and_is_verified_per_company(http_server, fic):
    other = f"/mcp/c/{OTHER_COMPANY_ID}"

    async def run(base):
        return await asyncio.gather(
            _call(base + MCP_PATH, TOKEN_A, "get_company_info"),
            _call(base + other, TOKEN_A, "get_company_info"))

    with _Served(http_server.create_app()) as served:
        texts = asyncio.run(run(served.url))
        denied = httpx.post(served.url + other, json={},
                            headers={"Authorization": f"Bearer {TOKEN_B}"})
    assert [json.loads(t)["name"] for t in texts] == ["Alpha srl"] * 2
    assert fic.requests.count((TOKEN_A, COMPANY_ID)) == 2
    assert fic.requests.count((TOKEN_A, OTHER_COMPANY_ID)) == 2
    assert denied.status_code == 401


def test_mcp_without_company_is_not_served(mcp_url, fic):
    r = httpx.post(mcp_url.removesuffix(MCP_PATH) + "/mcp", json={},
                   headers={"Authorization": f"Bearer {TOKEN_A}"})
    assert r.status_code == 404
    assert fic.requests == []


def test_tool_errors_do_not_leak_tracebacks(http_server, fic):
    async def run(url):
        return await _call(url, TOKEN_A, "get_company_info")

    with _Served(http_server.create_app(verify_token=lambda t, c: True)) as served:
        http_server.server.configuration.host = "http://127.0.0.1:1"
        text = asyncio.run(run(served.url + MCP_PATH))
    assert text.startswith("Errore:")
    assert "Traceback" not in text


# --- remote-mode hardening -------------------------------------------------------

def test_settings_default_bind_is_dual_stack(http_server):
    assert http_server.load_settings({}).host == "::"


def test_settings_trusted_proxy_hops(http_server):
    assert http_server.load_settings({}).trusted_proxy_hops == 1
    s = http_server.load_settings({"TRUSTED_PROXY_HOPS": "0"})
    assert s.trusted_proxy_hops == 0


def _flood(url, xff_for):
    return [
        httpx.post(url, json={}, headers={
            "Authorization": f"Bearer a/token-invalid-{i:020d}",
            "X-Forwarded-For": xff_for(i),
        }).status_code
        for i in range(15)
    ]


def test_spoofed_forwarded_for_does_not_bypass_rate_limit(http_server):
    # Client rotates the left (spoofable) part; the proxy appends the real IP.
    with _Served(http_server.create_app(trusted_proxy_hops=1)) as served:
        statuses = _flood(served.url + MCP_PATH, lambda i: f"10.0.0.{i}, 203.0.113.9")
    assert statuses[-1] == 429


def test_rate_limit_is_per_real_client_behind_proxy(http_server):
    with _Served(http_server.create_app(trusted_proxy_hops=1)) as served:
        statuses = _flood(served.url + MCP_PATH, lambda i: f"203.0.113.{i}")
    assert 429 not in statuses


def test_forwarded_for_ignored_when_no_trusted_proxy(http_server):
    with _Served(http_server.create_app(trusted_proxy_hops=0)) as served:
        statuses = _flood(served.url + MCP_PATH, lambda i: f"203.0.113.{i}")
    assert statuses[-1] == 429


def test_upload_tool_is_offered_remotely_for_urls(mcp_url):
    async def run():
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {TOKEN_A}"}) as c:
            async with streamable_http_client(mcp_url, http_client=c) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return [t.name for t in (await session.list_tools()).tools]

    assert "upload_received_document_attachment" in asyncio.run(run())


def test_local_file_upload_tool_refuses_to_read_server_files(mcp_url, fic, tmp_path):
    secret = tmp_path / "secret.pdf"
    secret.write_text("server-side secret")
    text = asyncio.run(_call(mcp_url, TOKEN_A, "upload_received_document_attachment",
                             {"file_path": str(secret), "filename": "x.pdf"}))
    assert "server-side secret" not in text
    assert json.loads(text)["success"] is False
    assert "remot" in json.loads(text)["error"].lower()
    # nothing but the auth verification reached FIC
    assert {path for path in fic.paths} == {f"/c/{COMPANY_ID}/company/info"}


def test_parallel_invalid_attempts_cannot_race_past_the_limit(mcp_url):
    async def run():
        async with httpx.AsyncClient() as c:
            return await asyncio.gather(*(
                c.post(mcp_url, json={}, headers={
                    "Authorization": f"Bearer a/token-invalid-{i:020d}"})
                for i in range(20)))

    statuses = [r.status_code for r in asyncio.run(run())]
    assert statuses.count(401) <= 10
    assert statuses.count(429) >= 10


def test_parallel_requests_with_a_new_token_verify_it_once(mcp_url, fic):
    async def run():
        async with httpx.AsyncClient() as c:
            return await asyncio.gather(*(
                c.post(mcp_url, json={}, headers={"Authorization": f"Bearer {TOKEN_A}"})
                for _ in range(8)))

    asyncio.run(run())
    assert len(fic.requests) == 1


def test_default_bind_accepts_ipv4_and_ipv6(http_server):
    sock = http_server.bind_socket("::", 0)
    port = sock.getsockname()[1]
    try:
        for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            with socket.socket(family) as c:
                c.settimeout(2)
                c.connect((addr, port))
    finally:
        sock.close()


# --- security audit run-1 fixes ----------------------------------------------------

def test_create_app_refuses_server_side_token(http_server):
    http_server.server.configuration.access_token = "a/server-side-token-0123456789"
    with pytest.raises(http_server.ConfigError):
        http_server.create_app()


def test_get_on_mcp_is_405_without_calling_fic(mcp_url, fic):
    r = httpx.get(mcp_url, headers={"Authorization": f"Bearer {TOKEN_A}"})
    assert r.status_code == 405
    assert fic.requests == []


def test_declared_oversized_body_is_413_before_auth(mcp_url, fic, http_server):
    resp = _raw(mcp_url, (
        f"POST {MCP_PATH} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {TOKEN_A}\r\n"
        f"Content-Length: {http_server.MAX_BODY_BYTES + 1}\r\n\r\n").encode())
    assert resp.startswith(b"HTTP/1.1 413")
    assert fic.requests == []


def test_streamed_oversized_body_is_413(http_server):
    def chunks():
        for _ in range(http_server.MAX_BODY_BYTES // 65536 + 2):
            yield b"x" * 65536

    with _Served(http_server.create_app(verify_token=lambda t, c: True)) as served:
        r = httpx.post(served.url + MCP_PATH, content=chunks(),
                       headers={"Authorization": f"Bearer {TOKEN_A}"})
    assert r.status_code == 413


def _raw(url, request: bytes) -> bytes:
    host, port = url.removeprefix("http://").split("/")[0].split(":")
    with socket.create_connection((host, int(port)), timeout=5) as s:
        s.sendall(request)
        data = b""
        while chunk := s.recv(65536):  # returns b"" once the server closes
            data += chunk
    return data


def test_ambiguous_framing_is_rejected_and_connection_closed(mcp_url, fic):
    resp = _raw(mcp_url, (
        f"POST {MCP_PATH} HTTP/1.1\r\nHost: localhost\r\n".encode() +
        b"Content-Length: 4\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"0\r\n\r\nGET /healthz?smuggled=1 HTTP/1.1\r\nHost: localhost\r\n\r\n"))
    assert resp.startswith(b"HTTP/1.1 400")
    assert b"smuggled" not in resp and resp.count(b"HTTP/1.1") == 1
    assert fic.requests == []


def test_attempts_still_count_while_fic_is_unavailable(http_server):
    def down(token, company):
        raise http_server.FicUnavailable("FIC returned 502")

    with _Served(http_server.create_app(verify_token=down)) as served:
        statuses = [httpx.post(served.url + MCP_PATH, json={}, headers={
            "Authorization": f"Bearer a/token-invalid-{i:020d}"}).status_code
            for i in range(15)]
    assert statuses[0] == 503
    assert statuses[-1] == 429


def test_rate_limit_groups_an_ipv6_client_by_its_64(http_server):
    with _Served(http_server.create_app(trusted_proxy_hops=1)) as served:
        statuses = _flood(served.url + MCP_PATH, lambda i: f"2001:db8:1:2::{i + 1:x}")
    assert statuses[-1] == 429


def test_new_inbox_documents_are_polled_as_events_once_each(mcp_url, fic):
    def rpc(method, params):
        r = httpx.post(mcp_url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                       headers={"Authorization": f"Bearer {TOKEN_A}",
                                "Accept": "application/json, text/event-stream"})
        return r.json()

    name = "received_document.arrived"
    fic.pending = [{"id": 7, "type": "agyo", "subject": "old"}]
    listed = rpc("events/list", {})["result"]["events"]
    assert [e["name"] for e in listed] == [name] and "supplier" in listed[0]["payloadSchema"]["properties"]
    start = rpc("events/poll", {"name": name, "cursor": None})["result"]
    assert start["events"] == []
    fic.pending += [{"id": 9 + i, "type": "agyo", "subject": f"Fattura {i}", "supplier_name": "Acme"}
                    for i in range(120)]
    fic.pending += [{"id": 8, "type": "browser", "subject": "Scontrino"}]
    polled = rpc("events/poll", {"name": name, "cursor": start["cursor"]})["result"]
    assert [e["data"]["id"] for e in polled["events"]] == list(range(8, 129))
    assert polled["events"][1]["data"]["supplier"] == "Acme" and polled["events"][0]["timestamp"]
    assert rpc("events/poll", {"name": name, "cursor": polled["cursor"]})["result"]["events"] == []
    fic.pending += [{"id": 3, "type": "mail", "subject": "late mail"}]
    later = rpc("events/poll", {"name": name, "cursor": polled["cursor"]})["result"]["events"]
    assert [e["data"]["id"] for e in later] == [3]
    assert rpc("events/poll", {"name": "invoice.paid"})["error"]["message"] == "unknown event invoice.paid"
    fic.pending += [{"id": 200, "type": "agyo", "currency": "not a currency"}]
    failed = rpc("events/poll", {"name": name, "cursor": polled["cursor"]})["error"]["message"]
    assert failed.startswith("ValidationError")
