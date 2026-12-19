"""Request-scoped Fatture in Cloud credentials.

In remote (HTTP) mode each MCP client sends its own FIC access token. The token
is bound to a context variable for the duration of that client's request, so the
single shared SDK client authenticates every call with the caller's token and
concurrent requests never see each other's credentials. `asyncio.to_thread`
copies the context, so the binding follows the tool work into its worker thread.
"""

import hashlib
import re
from contextlib import contextmanager
from contextvars import ContextVar

import fattureincloud_python_sdk as fic

current_token: ContextVar[str | None] = ContextVar("fic_request_token", default=None)
current_company: ContextVar[int | None] = ContextVar("fic_request_company", default=None)

# Printable, no whitespace/control chars (blocks header injection), sane length.
_TOKEN_RE = re.compile(r"^[\x21-\x7e]{16,4096}$")


def is_valid_token_format(token: str) -> bool:
    return bool(token) and bool(_TOKEN_RE.fullmatch(token))


def token_fingerprint(token: str) -> str:
    """Non-reversible id for a token: used for cache namespaces and logs."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]


@contextmanager
def bound_token(token: str):
    reset = current_token.set(token)
    try:
        yield
    finally:
        current_token.reset(reset)


@contextmanager
def bound_request(token: str, company_id: int):
    reset = current_company.set(company_id)
    try:
        with bound_token(token):
            yield
    finally:
        current_company.reset(reset)


class RequestScopedConfiguration(fic.Configuration):
    """SDK configuration whose access token is the one bound to the current
    request, falling back to the process-level token (local stdio mode)."""

    @property
    def access_token(self):
        token = current_token.get()
        if token is not None:
            return token
        return self._fallback_access_token or None

    @access_token.setter
    def access_token(self, value):
        self._fallback_access_token = value
