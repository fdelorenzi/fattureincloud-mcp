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
