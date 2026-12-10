#!/usr/bin/env python3
"""Remote MCP server over Streamable HTTP, for container hosting (e.g. Railway).

Each MCP client authenticates with its OWN Fatture in Cloud access token:

    Authorization: Bearer <FIC access token>

The server holds no FIC token. It verifies each token against the FIC API (for
the configured company) before any MCP traffic, then binds it to the request so
every SDK call made for that client uses that client's token. Many tokens can be
used concurrently. The company is fixed server-side via FIC_COMPANY_ID; clients
cannot choose it.

The transport is stateless: each HTTP request is authenticated and served on its
own, so a session can never outlive or borrow another request's credentials.

Environment:
    FIC_COMPANY_ID     required, the only company this deployment serves
    PORT               listen port (default 8000; Railway sets it)
    MCP_ALLOWED_HOSTS  comma-separated public hostnames; enables Host/Origin checks
    TRUSTED_PROXY_HOPS reverse proxies in front that append to X-Forwarded-For
                       (default 1: Railway's edge). 0 = use the TCP peer address.
    HOST               bind address (default "::", dual-stack)
    FIC_ACCESS_TOKEN   must NOT be set (the server refuses to start)
"""

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import socket
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

import uvicorn
from fattureincloud_python_sdk.exceptions import ApiException
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route

import auth
import server

log = logging.getLogger("fattureincloud.http")

VERIFIED_TTL_SECONDS = 300
VERIFIED_CACHE_MAX = 1024
AUTH_FAILURE_WINDOW_SECONDS = 60
AUTH_FAILURE_LIMIT = 10
TRACKED_CLIENTS_MAX = 10_000
FIC_VERIFY_TIMEOUT_SECONDS = 10
MAX_BODY_BYTES = 1024 * 1024        # MCP JSON-RPC bodies are a few KB
BODY_READ_TIMEOUT_SECONDS = 30      # a body dripped slower than this is dropped


class ConfigError(Exception):
    pass


@dataclass
class Settings:
    company_id: int
    host: str = "::"
    port: int = 8000
    allowed_hosts: list[str] = field(default_factory=list)
    trusted_proxy_hops: int = 1


def load_settings(env) -> Settings:
    if env.get("FIC_ACCESS_TOKEN"):
        raise ConfigError(
            "FIC_ACCESS_TOKEN is set: the HTTP server must not hold a FIC token. "
            "Clients send their own via 'Authorization: Bearer'. Unset it (and "
            "make sure no .env file provides it).")
    raw = (env.get("FIC_COMPANY_ID") or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        raise ConfigError("FIC_COMPANY_ID must be set to a positive integer.")
    hosts = [h.strip() for h in env.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    return Settings(company_id=int(raw), host=env.get("HOST", "::"),
                    port=int(env.get("PORT", "8000")), allowed_hosts=hosts,
                    trusted_proxy_hops=int(env.get("TRUSTED_PROXY_HOPS", "1")))


class FicUnavailable(Exception):
    pass


def verify_with_fic(token: str) -> bool:
    """True if FIC accepts the token for the configured company."""
    with auth.bound_token(token):
        try:
            server.companies_api.get_company_info(
                company_id=server.COMPANY_ID, _request_timeout=FIC_VERIFY_TIMEOUT_SECONDS)
        except ApiException as e:
            if e.status in (401, 403, 404):
                return False
            raise FicUnavailable(f"FIC returned {e.status}") from e
        except Exception as e:
            raise FicUnavailable(type(e).__name__) from e
    return True


def _json(status, error, headers=None):
    return JSONResponse({"error": error}, status_code=status, headers=headers)


# For refusals that must not leave the rest of the connection to be parsed. Not
# used for auth refusals: closing with an unread body makes the kernel reset the
# connection, and the client then sees an error instead of the 401/429.
_CLOSE = {"Connection": "close"}


class _BodyTooLarge(Exception):
    pass


async def _read_body(receive):
    """The whole request body, or None if the client went away. The MCP transport
    buffers it anyway; reading it here first bounds its size and duration."""
    chunks, size = [], 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise _BodyTooLarge
        chunks.append(chunk)
        if not message.get("more_body"):
            return b"".join(chunks)


class RejectAmbiguousFraming:
    """400 + close for a request carrying both Content-Length and
    Transfer-Encoding. The origin parser (h11) accepts it, so a proxy in front
    that frames it the other way could smuggle a second request on a shared
    connection. Closing drops whatever follows on this connection."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            names = {k.lower() for k, _ in scope.get("headers") or []}
            if b"transfer-encoding" in names and b"content-length" in names:
                return await _json(400, "ambiguous_request_framing", _CLOSE)(scope, receive, send)
        await self.app(scope, receive, send)


class BearerAuth:
    """ASGI gate in front of the MCP transport: checks the bearer token, verifies
    it with FIC (once per token at a time, then cached briefly), rate-limits
    unverified attempts per client IP, then binds the token for the downstream
    MCP request."""

    def __init__(self, app, verify_token, trusted_proxy_hops=0):
        self.app = app
        self.verify_token = verify_token
        self.trusted_proxy_hops = trusted_proxy_hops
        self._verified: dict[str, float] = {}             # fingerprint -> expiry
        self._attempts: OrderedDict[str, deque] = OrderedDict()  # ip -> attempt times
        self._inflight: dict[str, asyncio.Future] = {}    # fingerprint -> verification

    def _client_ip(self, scope, headers):
        peer = (scope.get("client") or ("unknown",))[0]
        if self.trusted_proxy_hops <= 0:
            return peer
        # Each trusted proxy appends the address it saw, so the entry N hops from
        # the right is the real client; anything further left is client-supplied.
        hops = [h.strip() for v in headers.get(b"x-forwarded-for", [])
                for h in v.decode("latin-1").split(",") if h.strip()]
        ip = peer if len(hops) < self.trusted_proxy_hops else hops[-self.trusted_proxy_hops]
        # One IPv6 client typically owns a whole /64: count it as one.
        with contextlib.suppress(ValueError):
            addr = ipaddress.ip_address(ip)
            if addr.version == 6 and not addr.ipv4_mapped:
                return str(ipaddress.ip_network(f"{addr}/64", strict=False))
        return ip

    def _attempts_for(self, ip, now):
        q = self._attempts.get(ip)
        if q is None:
            return None
        while q and now - q[0] > AUTH_FAILURE_WINDOW_SECONDS:
            q.popleft()
        return q

    def _reserve_attempt(self, ip, now):
        """Count an unverified attempt up front, so parallel requests cannot all
        pass the check before the first failure is recorded."""
        q = self._attempts_for(ip, now)
        if q is None:
            q = self._attempts[ip] = deque()
            while len(self._attempts) > TRACKED_CLIENTS_MAX:
                self._attempts.popitem(last=False)   # evict least recently seen
        self._attempts.move_to_end(ip)
        if len(q) >= AUTH_FAILURE_LIMIT:
            return False
        q.append(now)
        return True

    def _release_attempt(self, ip, now):
        q = self._attempts.get(ip)
        if q:
            with contextlib.suppress(ValueError):
                q.remove(now)

    def _is_verified(self, fp, now):
        exp = self._verified.get(fp)
        return exp is not None and exp > now

    def _remember(self, fp, now):
        if len(self._verified) >= VERIFIED_CACHE_MAX:
            self._verified = {k: v for k, v in self._verified.items() if v > now}
            if len(self._verified) >= VERIFIED_CACHE_MAX:
                self._verified.clear()
        self._verified[fp] = now + VERIFIED_TTL_SECONDS

    async def _verify_once(self, fp, token):
        fut = self._inflight.get(fp)
        if fut is None:
            fut = asyncio.ensure_future(asyncio.to_thread(self.verify_token, token))
            self._inflight[fp] = fut
            fut.add_done_callback(lambda _f: self._inflight.pop(fp, None))
        return await asyncio.shield(fut)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers: dict[bytes, list[bytes]] = {}
        for k, v in scope.get("headers") or []:
            headers.setdefault(k.lower(), []).append(v)
        try:
            declared = int((headers.get(b"content-length") or [b"0"])[0])
        except ValueError:
            declared = 0
        if declared > MAX_BODY_BYTES:
            return await _json(413, "request_too_large", _CLOSE)(scope, receive, send)
        now = time.monotonic()
        ip = self._client_ip(scope, headers)
        unauthorized = {"WWW-Authenticate": 'Bearer realm="fattureincloud-mcp"'}

        auth_headers = headers.get(b"authorization", [])
        scheme, _, token = (auth_headers[0] if len(auth_headers) == 1 else b"") \
            .decode("latin-1").partition(" ")
        token = token.strip()
        well_formed = scheme.lower() == "bearer" and auth.is_valid_token_format(token)
        fp = auth.token_fingerprint(token) if well_formed else None

        if not (fp and self._is_verified(fp, now)):
            if not self._reserve_attempt(ip, now):
                return await _json(429, "too_many_failed_attempts",
                                   {"Retry-After": str(AUTH_FAILURE_WINDOW_SECONDS)})(scope, receive, send)
            if not well_formed:
                return await _json(401, "missing_or_malformed_bearer_token",
                                   unauthorized)(scope, receive, send)
            try:
                ok = await self._verify_once(fp, token)
            except FicUnavailable as e:
                # The attempt stays counted: an outage must not lift the cap on
                # unverified tokens this client can send to FIC.
                log.warning("token %s… not verifiable: %s", fp[:8], e)
                return await _json(503, "fic_unavailable")(scope, receive, send)
            if not ok:
                log.info("rejected token %s… from %s", fp[:8], ip)
                return await _json(401, "invalid_token", unauthorized)(scope, receive, send)
            self._release_attempt(ip, now)
            self._remember(fp, time.monotonic())

        try:
            body = await asyncio.wait_for(_read_body(receive), BODY_READ_TIMEOUT_SECONDS)
        except _BodyTooLarge:
            return await _json(413, "request_too_large", _CLOSE)(scope, receive, send)
        except asyncio.TimeoutError:
            return await _json(408, "request_body_timeout", _CLOSE)(scope, receive, send)
        if body is None:
            return
        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        with auth.bound_token(token):
            await self.app(scope, replay, send)


async def _health(request):
    return JSONResponse({"status": "ok"})


def create_app(*, verify_token=verify_with_fic, allowed_hosts=None,
               trusted_proxy_hops=0) -> Starlette:
    if server.configuration._fallback_access_token:
        raise ConfigError(
            "a server-side FIC token is configured (FIC_ACCESS_TOKEN or .env): "
            "the HTTP server must not hold one.")
    server.EXPOSE_TRACEBACKS = False
    server.REMOTE_MODE = True
    security = None
    if allowed_hosts:
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(allowed_hosts),
            allowed_origins=[f"https://{h}" for h in allowed_hosts],
        )
    manager = StreamableHTTPSessionManager(
        app=server.app, stateless=True, json_response=True, security_settings=security)

    async def mcp_asgi(scope, receive, send):
        await manager.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with manager.run():
            yield

    return Starlette(
        routes=[
            Route("/healthz", _health, methods=["GET"]),
            # Stateless JSON mode has no server-to-client stream: GET (SSE) and
            # DELETE (session end) are refused before any auth or FIC call.
            Route("/mcp", BearerAuth(mcp_asgi, verify_token, trusted_proxy_hops),
                  methods=["POST"]),
        ],
        middleware=[Middleware(RejectAmbiguousFraming)],
        lifespan=lifespan,
    )


def bind_socket(host: str, port: int) -> socket.socket:
    """Listening socket. "::" is bound dual-stack (IPv4 + IPv6): Railway's private
    network is IPv6 while its public edge may reach the app over IPv4, and asyncio
    would otherwise make an IPv6 socket IPv6-only."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if family == socket.AF_INET6:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    sock.bind((host, port))
    sock.listen(2048)
    sock.set_inheritable(True)
    return sock


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = load_settings(os.environ)
    except ConfigError as e:
        raise SystemExit(f"config error: {e}")
    server.COMPANY_ID = settings.company_id
    app = create_app(allowed_hosts=settings.allowed_hosts,
                     trusted_proxy_hops=settings.trusted_proxy_hops)
    # proxy_headers off: uvicorn would trust the client-controlled left end of
    # X-Forwarded-For; BearerAuth derives the client IP from trusted hops instead.
    config = uvicorn.Config(app, proxy_headers=False, server_header=False,
                            date_header=False, timeout_graceful_shutdown=10)
    sock = bind_socket(settings.host, settings.port)
    log.info("listening on [%s]:%s", settings.host, settings.port)
    uvicorn.Server(config).run(sockets=[sock])


if __name__ == "__main__":
    main()
