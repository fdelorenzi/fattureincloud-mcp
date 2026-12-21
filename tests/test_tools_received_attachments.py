"""Received-document attachment upload, association and deletion."""
import asyncio
import importlib
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fattureincloud_python_sdk.exceptions import ApiException


@pytest.fixture
def server_module(tmp_path, monkeypatch):
    monkeypatch.setenv("FIC_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("FIC_ACCESS_TOKEN", "test_token")
    monkeypatch.setenv("FIC_COMPANY_ID", "100")
    for mod in ("server", "cache"):
        sys.modules.pop(mod, None)
    return importlib.import_module("server")


def _run(server, name, args):
    return json.loads(asyncio.run(server.call_tool(name, args))[0].text)


def _doc_response(doc):
    response = MagicMock()
    response.data.to_dict.return_value = doc
    return response


def _upload_response(token="attachment-token"):
    return SimpleNamespace(data=SimpleNamespace(attachment_token=token))


def test_upload_returns_token_for_later_create(server_module, tmp_path):
    server = server_module
    attachment = tmp_path / "invoice.pdf"
    attachment.write_bytes(b"%PDF-test")

    with patch.object(
        server.received_api, "upload_received_document_attachment",
        return_value=_upload_response(),
    ) as upload, patch.object(
        server.received_api, "modify_received_document"
    ) as modify:
        result = _run(server, "upload_received_document_attachment", {
            "file_path": str(attachment),
        })

    assert result["success"] is True
    assert result["attachment_token"] == "attachment-token"
    assert result["associated"] is False
    assert upload.call_args.kwargs["attachment"] == ("invoice.pdf", b"%PDF-test")
    modify.assert_not_called()


def test_create_received_document_forwards_attachment_token(server_module):
    server = server_module

    def _create(**kwargs):
        return _doc_response({"id": 77, **kwargs["create_received_document_request"]["data"]})

    with patch.object(
        server.received_api, "create_received_document", side_effect=_create
    ) as create:
        result = _run(server, "create_received_document", {
            "supplier_name": "Acme",
            "amount_net": 100,
            "attachment_token": "attachment-token",
        })

    assert result["success"] is True
    assert create.call_args.kwargs["create_received_document_request"]["data"][
        "attachment_token"
    ] == "attachment-token"


def test_upload_can_associate_to_existing_document(server_module, tmp_path):
    server = server_module
    attachment = tmp_path / "invoice.pdf"
    attachment.write_bytes(b"%PDF-test")
    existing = {
        "id": 5,
        "type": "expense",
        "entity": {"name": "Acme"},
        "date": "2026-07-26",
        "amount_net": 100,
        "amount_gross": 122,
        "attachment_url": "old-url",
        "payments_list": [{"amount": 122, "status": "not_paid"}],
    }

    with patch.object(
        server.received_api, "get_received_document",
        return_value=_doc_response(existing),
    ), patch.object(
        server.received_api, "upload_received_document_attachment",
        return_value=_upload_response(),
    ), patch.object(server.received_api, "modify_received_document") as modify:
        result = _run(server, "upload_received_document_attachment", {
            "document_id": 5,
            "file_path": str(attachment),
        })

    assert result["associated"] is True
    data = modify.call_args.kwargs["modify_received_document_request"]["data"]
    assert data["attachment_token"] == "attachment-token"
    assert data["payments_list"] == existing["payments_list"]
    assert "id" not in data
    assert "attachment_url" not in data
    assert "amount_gross" not in data


def test_upload_rejects_unsupported_extension(server_module, tmp_path):
    server = server_module
    attachment = tmp_path / "invoice.exe"
    attachment.write_bytes(b"nope")
    with patch.object(
        server.received_api, "upload_received_document_attachment"
    ) as upload:
        result = _run(server, "upload_received_document_attachment", {
            "file_path": str(attachment),
        })
    assert result["success"] is False
    upload.assert_not_called()


def test_delete_received_document_attachment(server_module):
    server = server_module
    with patch.object(
        server.received_api, "delete_received_document_attachment"
    ) as delete:
        result = _run(server, "delete_received_document_attachment", {
            "document_id": 5,
        })
    assert result["success"] is True
    delete.assert_called_once_with(company_id=100, document_id=5)


def test_delete_received_document_attachment_api_error(server_module):
    server = server_module
    with patch.object(
        server.received_api, "delete_received_document_attachment",
        side_effect=ApiException(status=404),
    ):
        result = _run(server, "delete_received_document_attachment", {
            "document_id": 999,
        })
    assert result["success"] is False


# --- upload from a URL (SSRF-guarded) -----------------------------------------

import ipaddress  # noqa: E402
import socket  # noqa: E402


def _addrinfo(*ips):
    def fake(host, port, *a, **kw):
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                for ip in ips]
    return fake


class _FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status, self._body, self.headers = status, body, headers or {}

    def read1(self, n, decode_content=None):
        assert decode_content is False  # raw bytes: never decompress server data
        chunk, self._body = self._body[:n], self._body[n:]
        return chunk

    def release_conn(self):
        pass


class _FakePool:
    """Records how each connection was made; serves queued responses."""
    made = []
    queue = []

    def __init__(self, host, port, **kw):
        self.host, self.port, self.kw = host, port, kw
        _FakePool.made.append(self)

    def urlopen(self, method, target, headers=None, **kw):
        self.target, self.headers = target, headers
        return _FakePool.queue.pop(0)

    def close(self):
        pass


@pytest.fixture
def fake_pool(server_module, monkeypatch):
    _FakePool.made, _FakePool.queue = [], []
    monkeypatch.setattr(server_module.urllib3, "HTTPSConnectionPool", _FakePool)
    return _FakePool


@pytest.mark.parametrize("ip,public", [
    ("8.8.8.8", True), ("2606:4700:4700::1111", True),
    ("127.0.0.1", False), ("10.0.0.1", False), ("172.16.0.1", False), ("192.168.1.1", False),
    ("169.254.169.254", False), ("100.64.0.1", False), ("0.0.0.0", False), ("224.0.0.1", False),
    ("::1", False), ("fd12::1", False), ("fe80::1", False),
    ("::ffff:127.0.0.1", False), ("::ffff:169.254.169.254", False),
    ("64:ff9b::a9fe:a9fe", False), ("2002:7f00:1::1", False),
])
def test_only_globally_routable_addresses_are_public(server_module, ip, public):
    assert server_module._is_public_ip(ipaddress.ip_address(ip)) is public


@pytest.mark.parametrize("url", [
    "http://files.example.com/a.pdf",
    "https://files.example.com:8443/a.pdf",
    "https://user:pw@files.example.com/a.pdf",
    "file:///etc/passwd",
    "https:///a.pdf",
])
def test_fetch_refuses_bad_urls_without_connecting(server_module, fake_pool, monkeypatch, url):
    monkeypatch.setattr(server_module.socket, "getaddrinfo", _addrinfo("8.8.8.8"))
    with pytest.raises(ValueError):
        server_module._fetch_attachment(url)
    assert fake_pool.made == []


@pytest.mark.parametrize("ips", [("10.0.0.5",), ("8.8.8.8", "169.254.169.254"), ("fd12::1",)])
def test_fetch_refuses_hosts_resolving_to_private_addresses(server_module, fake_pool, monkeypatch, ips):
    monkeypatch.setattr(server_module.socket, "getaddrinfo", _addrinfo(*ips))
    with pytest.raises(ValueError, match="non pubblico"):
        server_module._fetch_attachment("https://files.example.com/a.pdf")
    assert fake_pool.made == []


def test_fetch_connects_to_the_checked_ip_and_verifies_the_hostname(server_module, fake_pool, monkeypatch):
    monkeypatch.setattr(server_module.socket, "getaddrinfo", _addrinfo("93.184.216.34"))
    fake_pool.queue = [_FakeResponse(200, b"%PDF-remote")]
    assert server_module._fetch_attachment("https://files.example.com/x/a.pdf?dl=1") == b"%PDF-remote"
    pool = fake_pool.made[0]
    assert (pool.host, pool.port) == ("93.184.216.34", 443)
    assert pool.kw["server_hostname"] == pool.kw["assert_hostname"] == "files.example.com"
    assert pool.kw["cert_reqs"] == "CERT_REQUIRED"
    assert pool.target == "/x/a.pdf?dl=1"
    assert pool.headers["Host"] == "files.example.com"


def test_fetch_rechecks_every_redirect(server_module, fake_pool, monkeypatch):
    answers = {"files.example.com": "93.184.216.34", "metadata.internal": "169.254.169.254"}
    monkeypatch.setattr(server_module.socket, "getaddrinfo",
                        lambda host, port, *a, **kw: _addrinfo(answers[host])(host, port))
    fake_pool.queue = [_FakeResponse(302, headers={"Location": "https://metadata.internal/latest"})]
    with pytest.raises(ValueError, match="non pubblico"):
        server_module._fetch_attachment("https://files.example.com/a.pdf")
    assert len(fake_pool.made) == 1


def test_fetch_follows_a_public_redirect_and_refuses_downgrade(server_module, fake_pool, monkeypatch):
    monkeypatch.setattr(server_module.socket, "getaddrinfo", _addrinfo("93.184.216.34"))
    fake_pool.queue = [_FakeResponse(301, headers={"Location": "/real.pdf"}), _FakeResponse(200, b"ok")]
    assert server_module._fetch_attachment("https://files.example.com/a.pdf") == b"ok"
    assert fake_pool.made[1].target == "/real.pdf"
    fake_pool.queue = [_FakeResponse(302, headers={"Location": "http://files.example.com/a.pdf"})]
    with pytest.raises(ValueError, match="https"):
        server_module._fetch_attachment("https://files.example.com/a.pdf")


def test_fetch_caps_size_and_reports_http_errors(server_module, fake_pool, monkeypatch):
    server = server_module
    monkeypatch.setattr(server.socket, "getaddrinfo", _addrinfo("93.184.216.34"))
    monkeypatch.setattr(server, "ATTACHMENT_MAX_BYTES", 10)
    fake_pool.queue = [_FakeResponse(200, b"x" * 11)]
    with pytest.raises(ValueError, match="grande"):
        server._fetch_attachment("https://files.example.com/a.pdf")
    fake_pool.queue = [_FakeResponse(200, b"", headers={"Content-Length": "11"})]
    with pytest.raises(ValueError, match="grande"):
        server._fetch_attachment("https://files.example.com/a.pdf")
    fake_pool.queue = [_FakeResponse(404, b"secret page body")]
    with pytest.raises(ValueError, match="HTTP 404") as exc:
        server._fetch_attachment("https://files.example.com/a.pdf")
    assert "secret" not in str(exc.value)


def test_fetch_stops_a_server_dripping_bytes_at_the_deadline(server_module, fake_pool, monkeypatch):
    server = server_module
    monkeypatch.setattr(server.socket, "getaddrinfo", _addrinfo("93.184.216.34"))
    clock = iter(range(0, 10_000, 7))  # each read takes 7 "seconds"
    monkeypatch.setattr(server.time, "monotonic", lambda: next(clock))

    class Drip(_FakeResponse):
        def read1(self, n, decode_content=None):
            return b"x"  # one byte per read, forever

    fake_pool.queue = [Drip(200)]
    with pytest.raises(ValueError, match="lento"):
        server._fetch_attachment("https://files.example.com/a.pdf")
    assert fake_pool.made[0].headers["Accept-Encoding"] == "identity"


def test_upload_from_url_sends_downloaded_bytes(server_module, monkeypatch):
    server = server_module
    monkeypatch.setattr(server, "_fetch_attachment", lambda url: b"%PDF-url")
    with patch.object(server.received_api, "upload_received_document_attachment",
                      return_value=_upload_response()) as upload:
        result = _run(server, "upload_received_document_attachment", {
            "file_url": "https://files.example.com/docs/fattura%2012.pdf"})
    assert result["success"] is True
    assert upload.call_args.kwargs["attachment"] == ("fattura 12.pdf", b"%PDF-url")


def test_upload_from_url_checks_extension_before_downloading(server_module, monkeypatch):
    server = server_module
    fetch = MagicMock()
    monkeypatch.setattr(server, "_fetch_attachment", fetch)
    result = _run(server, "upload_received_document_attachment", {
        "file_url": "https://files.example.com/download?id=1"})
    assert result["success"] is False and "filename" in result["error"]
    fetch.assert_not_called()


@pytest.mark.parametrize("args", [{}, {"file_path": "/tmp/a.pdf", "file_url": "https://x.example/a.pdf"}])
def test_upload_needs_exactly_one_source(server_module, args):
    result = _run(server_module, "upload_received_document_attachment", args)
    assert result["success"] is False and "esattamente uno" in result["error"]


def test_remote_mode_refuses_file_path_but_accepts_file_url(server_module, monkeypatch, tmp_path):
    server = server_module
    monkeypatch.setattr(server, "REMOTE_MODE", True)
    secret = tmp_path / "secret.pdf"
    secret.write_bytes(b"server-side secret")
    with patch.object(server.received_api, "upload_received_document_attachment",
                      return_value=_upload_response()) as upload:
        refused = _run(server, "upload_received_document_attachment", {"file_path": str(secret)})
        monkeypatch.setattr(server, "_fetch_attachment", lambda url: b"%PDF-url")
        accepted = _run(server, "upload_received_document_attachment", {
            "file_url": "https://files.example.com/a.pdf"})
    assert refused["success"] is False and "file_url" in refused["error"]
    assert accepted["success"] is True
    assert upload.call_count == 1
    assert upload.call_args.kwargs["attachment"] == ("a.pdf", b"%PDF-url")


def test_fetch_reaches_only_the_trusted_private_origin_by_its_own_name(server_module, monkeypatch):
    import http.server
    import threading

    seen = {}

    class Store(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["host"], seen["path"] = self.headers["Host"], self.path
            self.send_response(200)
            self.send_header("Content-Length", "11")
            self.end_headers()
            self.wfile.write(b"%PDF-bucket")

        def log_message(self, *args):
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Store)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_port}/books/a.pdf?X-Amz-Signature=abc"
    try:
        with pytest.raises(ValueError):
            server_module._fetch_attachment(url)
        monkeypatch.setattr(server_module, "TRUSTED_ATTACHMENT_ORIGINS",
                            {server_module._origin(f"http://127.0.0.1:{httpd.server_port}")})
        assert server_module._fetch_attachment(url) == b"%PDF-bucket"
        assert seen == {"host": f"127.0.0.1:{httpd.server_port}", "path": "/books/a.pdf?X-Amz-Signature=abc"}
        with pytest.raises(ValueError):
            server_module._fetch_attachment(f"http://127.0.0.1:{httpd.server_port + 1}/a.pdf")
    finally:
        httpd.shutdown()
