"""Tests for deleting one payment from a document's payment schedule."""

import asyncio
import importlib
import json
import sys
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def server_module(tmp_path, monkeypatch):
    monkeypatch.setenv("FIC_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("FIC_CACHE_DISABLED", raising=False)
    monkeypatch.setenv("FIC_ACCESS_TOKEN", "test_token")
    monkeypatch.setenv("FIC_COMPANY_ID", "100")
    monkeypatch.setenv("FIC_SENDER_EMAIL", "test@example.invalid")
    for mod in ("server", "cache"):
        sys.modules.pop(mod, None)
    return importlib.import_module("server")


def _doc_response(doc):
    response = MagicMock()
    response.data = MagicMock()
    response.data.to_dict.return_value = doc
    return response


def _run(server, arguments):
    output = asyncio.run(server.call_tool("delete_payment", arguments))
    return json.loads(output[0].text)


DOCUMENT = {
    "id": 4242,
    "type": "expense",
    "payments_list": [
        {
            "id": 9001,
            "amount": 123.45,
            "due_date": "2099-01-31",
            "paid_date": "2099-02-03",
            "status": "paid",
            "payment_account": {"id": 7001, "name": "Source"},
        },
        {
            "id": 9002,
            "amount": 67.89,
            "due_date": "2099-03-01",
            "status": "not_paid",
            "payment_terms": {"days": 30, "type": "standard"},
        },
    ],
}


def test_deletes_only_selected_received_payment_and_preserves_others(server_module):
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(DOCUMENT)

    with patch.object(
        server.received_api, "get_received_document", return_value=_doc_response(DOCUMENT)
    ), patch.object(
        server.received_api, "modify_received_document", side_effect=_modify
    ) as modify:
        result = _run(server, {"document_id": 4242, "payment_id": 9001})

    assert result["success"] is True
    assert result["deleted"] == {
        "payment_id": 9001,
        "amount": 123.45,
        "status": "paid",
        "paid_date": "2099-02-03",
        "payment_account_id": 7001,
    }
    modify.assert_called_once()
    lines = captured["modify_received_document_request"]["data"]["payments_list"]
    assert lines == [{
        "id": 9002,
        "amount": 67.89,
        "due_date": "2099-03-01",
        "status": "not_paid",
        "payment_terms": {"days": 30, "type": "standard"},
    }]


def test_preview_reports_deletion_without_writing(server_module):
    server = server_module
    with patch.object(
        server.received_api, "get_received_document", return_value=_doc_response(DOCUMENT)
    ), patch.object(server.received_api, "modify_received_document") as modify:
        result = _run(server, {
            "document_id": 4242,
            "payment_id": 9001,
            "preview": True,
        })

    assert result["success"] is True
    assert result["preview"] is True
    assert result["remaining_payment_count"] == 1
    modify.assert_not_called()


def test_missing_payment_is_a_noop(server_module):
    server = server_module
    with patch.object(
        server.received_api, "get_received_document", return_value=_doc_response(DOCUMENT)
    ), patch.object(server.received_api, "modify_received_document") as modify:
        result = _run(server, {"document_id": 4242, "payment_id": 9999})

    assert result["success"] is False
    assert "9999" in result["error"]
    modify.assert_not_called()


def test_issued_document_uses_issued_endpoint(server_module):
    server = server_module
    issued = {**DOCUMENT, "type": "invoice"}
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(issued)

    with patch.object(
        server.issued_api, "get_issued_document", return_value=_doc_response(issued)
    ), patch.object(
        server.issued_api, "modify_issued_document", side_effect=_modify
    ), patch.object(server.received_api, "modify_received_document") as modify_received:
        result = _run(server, {
            "document_id": 4242,
            "payment_id": 9001,
            "document_type": "issued",
        })

    assert result["success"] is True
    assert "modify_issued_document_request" in captured
    modify_received.assert_not_called()


@pytest.mark.parametrize("arguments", [
    {"document_id": 4242},
    {"document_id": 4242, "payment_id": 9001, "document_type": "other"},
])
def test_rejects_invalid_arguments_before_reading_or_writing(server_module, arguments):
    server = server_module
    with patch.object(server.received_api, "get_received_document") as get_received, \
         patch.object(server.issued_api, "get_issued_document") as get_issued:
        result = _run(server, arguments)

    assert result["success"] is False
    get_received.assert_not_called()
    get_issued.assert_not_called()
