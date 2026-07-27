"""Tests for atomically replacing one payment with multiple schedule lines."""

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


def _response(data):
    response = MagicMock()
    response.data = MagicMock()
    response.data.to_dict.return_value = data
    return response


def _accounts(*ids):
    response = MagicMock()
    response.data = []
    for account_id in ids:
        account = MagicMock()
        account.to_dict.return_value = {"id": account_id, "name": f"Account {account_id}"}
        response.data.append(account)
    return response


def _run(server, arguments):
    output = asyncio.run(server.call_tool("replace_payments", arguments))
    return json.loads(output[0].text)


DOCUMENT = {
    "id": 4242,
    "type": "expense",
    "payments_list": [{
        "id": 9001,
        "amount": 100.00,
        "due_date": "2099-09-23",
        "paid_date": "2099-09-05",
        "status": "paid",
        "payment_account": {"id": 10, "name": "Mock account A"},
    }],
}

REPLACEMENTS = [
    {"amount": 25.00, "payment_account_id": 10, "paid_date": "2099-09-18"},
    {"amount": 75.00, "payment_account_id": 11, "paid_date": "2099-09-18"},
]


def test_replaces_one_received_payment_in_one_modify_call(server_module):
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _response(DOCUMENT)

    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts(10, 11)), \
         patch.object(server.received_api, "get_received_document", return_value=_response(DOCUMENT)), \
         patch.object(server.received_api, "modify_received_document", side_effect=_modify) as modify:
        result = _run(server, {
            "document_id": 4242,
            "payment_id": 9001,
            "replacements": REPLACEMENTS,
        })

    assert result["success"] is True
    assert result["replaced_amount"] == 100.00
    assert result["replacement_count"] == 2
    modify.assert_called_once()
    lines = captured["modify_received_document_request"]["data"]["payments_list"]
    assert lines == [
        {
            "amount": 25.00,
            "due_date": "2099-09-23",
            "status": "paid",
            "paid_date": "2099-09-18",
            "payment_account": {"id": 10},
        },
        {
            "amount": 75.00,
            "due_date": "2099-09-23",
            "status": "paid",
            "paid_date": "2099-09-18",
            "payment_account": {"id": 11},
        },
    ]


def test_preview_never_writes(server_module):
    server = server_module
    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts(10, 11)), \
         patch.object(server.received_api, "get_received_document", return_value=_response(DOCUMENT)), \
         patch.object(server.received_api, "modify_received_document") as modify:
        result = _run(server, {
            "document_id": 4242,
            "payment_id": 9001,
            "replacements": REPLACEMENTS,
            "preview": True,
        })

    assert result["success"] is True
    assert result["preview"] is True
    modify.assert_not_called()


@pytest.mark.parametrize("replacements", [
    [],
    [{"amount": 0, "payment_account_id": 10, "paid_date": "2099-09-18"}],
    [{"amount": 100.00, "payment_account_id": 10, "paid_date": "18/09/2099"}],
])
def test_rejects_invalid_replacements_before_api_calls(server_module, replacements):
    server = server_module
    with patch.object(server.info_api, "list_payment_accounts") as accounts, \
         patch.object(server.received_api, "get_received_document") as get_document:
        result = _run(server, {
            "document_id": 4242,
            "payment_id": 9001,
            "replacements": replacements,
        })

    assert result["success"] is False
    accounts.assert_not_called()
    get_document.assert_not_called()


def test_rejects_unknown_account_before_reading_document(server_module):
    server = server_module
    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts(10)), \
         patch.object(server.received_api, "get_received_document") as get_document:
        result = _run(server, {
            "document_id": 4242,
            "payment_id": 9001,
            "replacements": REPLACEMENTS,
        })

    assert result["success"] is False
    assert "11" in result["error"]
    get_document.assert_not_called()


def test_rejects_replacement_total_that_differs_from_original(server_module):
    server = server_module
    replacements = [
        {"amount": 25.00, "payment_account_id": 10, "paid_date": "2099-09-18"},
        {"amount": 75.01, "payment_account_id": 11, "paid_date": "2099-09-18"},
    ]
    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts(10, 11)), \
         patch.object(server.received_api, "get_received_document", return_value=_response(DOCUMENT)), \
         patch.object(server.received_api, "modify_received_document") as modify:
        result = _run(server, {
            "document_id": 4242,
            "payment_id": 9001,
            "replacements": replacements,
        })

    assert result["success"] is False
    assert "100.00" in result["error"]
    assert "100.01" in result["error"]
    modify.assert_not_called()


def test_preserves_other_lines_and_uses_issued_endpoint(server_module):
    server = server_module
    other = {
        "id": 99, "amount": 50, "due_date": "2099-10-01",
        "status": "not_paid", "payment_terms": {"days": 30, "type": "standard"},
    }
    issued = {**DOCUMENT, "type": "invoice", "payments_list": [other, DOCUMENT["payments_list"][0]]}
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _response(issued)

    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts(10, 11)), \
         patch.object(server.issued_api, "get_issued_document", return_value=_response(issued)), \
         patch.object(server.issued_api, "modify_issued_document", side_effect=_modify), \
         patch.object(server.received_api, "modify_received_document") as modify_received:
        result = _run(server, {
            "document_id": 4242,
            "document_type": "issued",
            "payment_id": 9001,
            "replacements": REPLACEMENTS,
        })

    assert result["success"] is True
    lines = captured["modify_issued_document_request"]["data"]["payments_list"]
    assert lines[0] == other
    assert len(lines) == 3
    modify_received.assert_not_called()
