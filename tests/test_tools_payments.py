"""Tests for payment registration.

Covers `list_payment_accounts` (discover bank / Wise legs) and `register_payment`
(flip an invoice's open installments to paid against a payment account). The FIC
modify endpoint replaces the whole payments array, so the production code must
resend every existing line with its id preserved and only flip the targeted ones.
"""

import asyncio
import importlib
import json
import sys

import pytest
from unittest.mock import MagicMock, patch


@pytest.fixture
def server_module(tmp_path, monkeypatch):
    monkeypatch.setenv("FIC_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("FIC_CACHE_DISABLED", raising=False)
    monkeypatch.setenv("FIC_ACCESS_TOKEN", "test_token")
    monkeypatch.setenv("FIC_COMPANY_ID", "100")
    monkeypatch.setenv("FIC_SENDER_EMAIL", "test@example.invalid")

    for mod in ("server", "cache"):
        if mod in sys.modules:
            del sys.modules[mod]
    return importlib.import_module("server")


def _accounts_response(accounts):
    resp = MagicMock()
    data = []
    for a in accounts:
        item = MagicMock()
        item.to_dict.return_value = a
        data.append(item)
    resp.data = data
    return resp


def _doc_response(payments):
    resp = MagicMock()
    resp.data = MagicMock()
    resp.data.to_dict.return_value = {"id": 1, "type": "invoice", "payments_list": payments}
    return resp


WISE = [
    {"id": 10, "name": "Mock Account EUR", "iban": "XX10", "type": "bank", "virtual": False},
    {"id": 11, "name": "Mock Account USD", "iban": "XX11", "type": "bank", "virtual": False},
]


# ---------------------------------------------------------------------------
# list_payment_accounts
# ---------------------------------------------------------------------------

def test_list_payment_accounts_returns_accounts(server_module):
    server = server_module
    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts_response(WISE)):
        out = asyncio.run(server.call_tool("list_payment_accounts", {}))
    result = json.loads(out[0].text)
    ids = {a["id"] for a in result}
    assert ids == {10, 11}
    assert result[0]["name"] == "Mock Account EUR"
    assert result[0]["iban"] == "XX10"


# ---------------------------------------------------------------------------
# register_payment — issued
# ---------------------------------------------------------------------------

def test_register_payment_marks_single_open_line_paid(server_module):
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        # echo back the document as fully paid
        body = kwargs["modify_issued_document_request"]["data"]
        return _doc_response(body["payments_list"])

    orig = _doc_response([
        {"id": 99, "amount": 122.0, "due_date": "2026-01-31", "status": "not_paid",
         "payment_terms": {"days": 30, "type": "standard"}},
    ])

    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts_response(WISE)), \
         patch.object(server.issued_api, "get_issued_document", return_value=orig), \
         patch.object(server.issued_api, "modify_issued_document", side_effect=_modify):
        out = asyncio.run(server.call_tool("register_payment", {
            "document_id": 1, "payment_account_id": 10, "paid_date": "2026-02-05",
        }))

    result = json.loads(out[0].text)
    assert result["success"] is True
    assert result["settled_installments"] == 1
    assert result["fully_paid"] is True
    assert result["remaining_amount"] == 0

    line = captured["modify_issued_document_request"]["data"]["payments_list"][0]
    assert line["id"] == 99                       # existing line preserved, not recreated
    assert line["status"] == "paid"
    assert line["paid_date"] == "2026-02-05"
    assert line["payment_account"] == {"id": 10}


def test_register_payment_full_balance_settles_all_open_lines(server_module):
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(kwargs["modify_issued_document_request"]["data"]["payments_list"])

    orig = _doc_response([
        {"id": 1, "amount": 100.0, "due_date": "2026-01-31", "status": "not_paid"},
        {"id": 2, "amount": 50.0, "due_date": "2026-02-28", "status": "not_paid"},
        {"id": 3, "amount": 30.0, "due_date": "2025-12-31", "status": "paid",
         "paid_date": "2025-12-31", "payment_account": {"id": 11}},
    ])

    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts_response(WISE)), \
         patch.object(server.issued_api, "get_issued_document", return_value=orig), \
         patch.object(server.issued_api, "modify_issued_document", side_effect=_modify):
        out = asyncio.run(server.call_tool("register_payment", {
            "document_id": 1, "payment_account_id": 10, "paid_date": "2026-03-01",
        }))

    result = json.loads(out[0].text)
    assert result["settled_installments"] == 2
    assert result["settled_amount"] == 150.0
    assert result["fully_paid"] is True

    lines = captured["modify_issued_document_request"]["data"]["payments_list"]
    assert all(p["status"] == "paid" for p in lines)
    # already-paid line keeps its original account, not the new one
    paid_line = next(p for p in lines if p["id"] == 3)
    assert paid_line["payment_account"] == {"id": 11}


def test_register_payment_amount_targets_one_installment(server_module):
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(kwargs["modify_issued_document_request"]["data"]["payments_list"])

    orig = _doc_response([
        {"id": 1, "amount": 100.0, "due_date": "2026-01-31", "status": "not_paid"},
        {"id": 2, "amount": 50.0, "due_date": "2026-02-28", "status": "not_paid"},
    ])

    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts_response(WISE)), \
         patch.object(server.issued_api, "get_issued_document", return_value=orig), \
         patch.object(server.issued_api, "modify_issued_document", side_effect=_modify):
        out = asyncio.run(server.call_tool("register_payment", {
            "document_id": 1, "payment_account_id": 10, "amount": 50,
        }))

    result = json.loads(out[0].text)
    assert result["settled_installments"] == 1
    assert result["fully_paid"] is False
    assert result["remaining_amount"] == 100.0

    lines = captured["modify_issued_document_request"]["data"]["payments_list"]
    assert next(p for p in lines if p["id"] == 2)["status"] == "paid"
    assert next(p for p in lines if p["id"] == 1)["status"] == "not_paid"


def test_register_payment_amount_no_match_errors(server_module):
    server = server_module
    orig = _doc_response([
        {"id": 1, "amount": 100.0, "due_date": "2026-01-31", "status": "not_paid"},
    ])
    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts_response(WISE)), \
         patch.object(server.issued_api, "get_issued_document", return_value=orig), \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        out = asyncio.run(server.call_tool("register_payment", {
            "document_id": 1, "payment_account_id": 10, "amount": 999,
        }))
    result = json.loads(out[0].text)
    assert result["success"] is False
    modify.assert_not_called()


def test_register_payment_rejects_unknown_account(server_module):
    server = server_module
    orig = _doc_response([
        {"id": 1, "amount": 100.0, "due_date": "2026-01-31", "status": "not_paid"},
    ])
    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts_response(WISE)), \
         patch.object(server.issued_api, "get_issued_document", return_value=orig), \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        out = asyncio.run(server.call_tool("register_payment", {
            "document_id": 1, "payment_account_id": 999,
        }))
    result = json.loads(out[0].text)
    assert result["success"] is False
    assert "999" in result["error"]
    modify.assert_not_called()  # never touched the document


def test_register_payment_already_paid_is_noop(server_module):
    server = server_module
    orig = _doc_response([
        {"id": 1, "amount": 100.0, "due_date": "2026-01-31", "status": "paid",
         "paid_date": "2026-01-15", "payment_account": {"id": 10}},
    ])
    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts_response(WISE)), \
         patch.object(server.issued_api, "get_issued_document", return_value=orig), \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        out = asyncio.run(server.call_tool("register_payment", {
            "document_id": 1, "payment_account_id": 10,
        }))
    result = json.loads(out[0].text)
    assert result["success"] is True
    assert result["settled_installments"] == 0
    assert result["fully_paid"] is True
    modify.assert_not_called()  # nothing to do, no needless write


def test_register_payment_rejects_bad_paid_date(server_module):
    server = server_module
    with patch.object(server.issued_api, "modify_issued_document") as modify:
        out = asyncio.run(server.call_tool("register_payment", {
            "document_id": 1, "payment_account_id": 10, "paid_date": "05/02/2026",
        }))
    result = json.loads(out[0].text)
    assert result["success"] is False
    modify.assert_not_called()


# ---------------------------------------------------------------------------
# register_payment — received
# ---------------------------------------------------------------------------

def test_register_payment_received_document(server_module):
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(kwargs["modify_received_document_request"]["data"]["payments_list"])

    orig = _doc_response([
        {"id": 7, "amount": 244.0, "due_date": "2026-01-31", "status": "not_paid"},
    ])

    with patch.object(server.info_api, "list_payment_accounts", return_value=_accounts_response(WISE)), \
         patch.object(server.received_api, "get_received_document", return_value=orig), \
         patch.object(server.received_api, "modify_received_document", side_effect=_modify):
        out = asyncio.run(server.call_tool("register_payment", {
            "document_id": 1, "payment_account_id": 11, "document_type": "received",
            "paid_date": "2026-02-05",
        }))

    result = json.loads(out[0].text)
    assert result["success"] is True
    assert result["document_type"] == "received"
    line = captured["modify_received_document_request"]["data"]["payments_list"][0]
    assert line["status"] == "paid"
    assert line["payment_account"] == {"id": 11}
