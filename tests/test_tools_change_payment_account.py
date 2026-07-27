"""Tests for `change_payment_account`: repoint an existing payment's account
(e.g. a payment booked to one account that belongs on another) on received or issued documents.

The FIC modify endpoint replaces the whole payments array, so the production code must
resend every existing line untouched and only swap `payment_account` on the targeted
line(s). This is a money path: it must never blind-write (no match / preview => no PUT).
"""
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


def _doc_response(doc):
    resp = MagicMock()
    resp.data = MagicMock()
    resp.data.to_dict.return_value = doc
    return resp


def _run(server, name, args):
    return json.loads(asyncio.run(server.call_tool(name, args))[0].text)


# Mock source=10, mock destination=11, other accounts=12/13
ACCOUNTS = [
    {"id": 10, "name": "Mock Source", "iban": "XX10", "type": "bank", "virtual": True},
    {"id": 11, "name": "Mock Destination", "iban": "XX11", "type": "bank", "virtual": False},
    {"id": 12, "name": "Contanti", "iban": None, "type": "standard", "virtual": False},
    {"id": 13, "name": "Revolut", "iban": "LT13", "type": "bank", "virtual": True},
]

# A received doc: one paid line on Wise(10), one paid line on Other(12).
RECEIVED_DOC = {
    "id": 5, "type": "expense",
    "payments_list": [
        {"id": 777, "amount": 592.0, "due_date": "2021-08-15", "paid_date": "2021-08-15",
         "status": "paid", "payment_terms": {"days": 0, "type": "standard"},
         "payment_account": {"id": 10, "name": "Mock Source", "virtual": True}},
        {"id": 778, "amount": 100.0, "due_date": "2021-09-15", "paid_date": "2021-09-15",
         "status": "paid",
         "payment_account": {"id": 12, "name": "Contanti", "virtual": False}},
    ],
}


def _received_patches(server, doc=RECEIVED_DOC, modify=None):
    modify = modify if modify is not None else MagicMock()
    return (
        patch.object(server.info_api, "list_payment_accounts",
                     return_value=_accounts_response(ACCOUNTS)),
        patch.object(server.received_api, "get_received_document",
                     return_value=_doc_response(doc)),
        patch.object(server.received_api, "modify_received_document", modify),
    )


# --------------------------------------------------------------- from -> to (bulk)

def test_repoints_paid_line_by_from_account(server_module):
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(RECEIVED_DOC)

    p_acc, p_get, p_mod = _received_patches(server, modify=MagicMock(side_effect=_modify))
    with p_acc, p_get, p_mod:
        result = _run(server, "change_payment_account", {
            "document_id": 5, "from_payment_account_id": 10, "to_payment_account_id": 11,
        })
    assert result["success"] is True
    assert result["changed_count"] == 1
    lines = captured["modify_received_document_request"]["data"]["payments_list"]
    by_id = {l["id"]: l for l in lines}
    # Source line repointed to destination; every other field preserved
    assert by_id[777]["payment_account"]["id"] == 11
    assert by_id[777]["amount"] == 592.0
    assert by_id[777]["due_date"] == "2021-08-15"
    assert by_id[777]["paid_date"] == "2021-08-15"
    assert by_id[777]["status"] == "paid"
    # the Other(12) line is left untouched
    assert by_id[778]["payment_account"]["id"] == 12


def test_full_payment_list_is_resent_no_line_dropped(server_module):
    """FIC replaces the array wholesale — every original line must be re-sent."""
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(RECEIVED_DOC)

    p_acc, p_get, p_mod = _received_patches(server, modify=MagicMock(side_effect=_modify))
    with p_acc, p_get, p_mod:
        _run(server, "change_payment_account", {
            "document_id": 5, "from_payment_account_id": 10, "to_payment_account_id": 11,
        })
    lines = captured["modify_received_document_request"]["data"]["payments_list"]
    assert sorted(l["id"] for l in lines) == [777, 778]


# ------------------------------------------------------------------ by payment id

def test_repoints_single_line_by_payment_id(server_module):
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(RECEIVED_DOC)

    p_acc, p_get, p_mod = _received_patches(server, modify=MagicMock(side_effect=_modify))
    with p_acc, p_get, p_mod:
        result = _run(server, "change_payment_account", {
            "document_id": 5, "payment_id": 778, "to_payment_account_id": 11,
        })
    assert result["success"] is True
    assert result["changed_count"] == 1
    by_id = {l["id"]: l for l in captured["modify_received_document_request"]["data"]["payments_list"]}
    assert by_id[778]["payment_account"]["id"] == 11
    assert by_id[777]["payment_account"]["id"] == 10  # untouched


# ------------------------------------------------------------------ guards / no-op

def test_requires_exactly_one_selector(server_module):
    server = server_module
    p_acc, p_get, p_mod = _received_patches(server)
    with p_acc, p_get, p_mod as modify:
        # neither selector
        r_neither = _run(server, "change_payment_account",
                         {"document_id": 5, "to_payment_account_id": 11})
        # both selectors
        r_both = _run(server, "change_payment_account", {
            "document_id": 5, "to_payment_account_id": 11,
            "from_payment_account_id": 10, "payment_id": 777,
        })
    assert r_neither["success"] is False
    assert r_both["success"] is False
    modify.assert_not_called()


def test_rejects_unknown_to_account(server_module):
    server = server_module
    p_acc, p_get, p_mod = _received_patches(server)
    with p_acc, p_get, p_mod as modify:
        result = _run(server, "change_payment_account", {
            "document_id": 5, "from_payment_account_id": 10, "to_payment_account_id": 999,
        })
    assert result["success"] is False
    modify.assert_not_called()


def test_refuses_same_from_and_to(server_module):
    server = server_module
    p_acc, p_get, p_mod = _received_patches(server)
    with p_acc, p_get, p_mod as modify:
        result = _run(server, "change_payment_account", {
            "document_id": 5, "from_payment_account_id": 11, "to_payment_account_id": 11,
        })
    assert result["success"] is False
    modify.assert_not_called()


def test_no_match_returns_zero_and_does_not_write(server_module):
    server = server_module
    p_acc, p_get, p_mod = _received_patches(server)
    with p_acc, p_get, p_mod as modify:
        # destination account 11 has no lines on this document
        result = _run(server, "change_payment_account", {
            "document_id": 5, "from_payment_account_id": 13, "to_payment_account_id": 11,
        })
    assert result["success"] is False
    assert result["changed_count"] == 0
    modify.assert_not_called()


def test_preview_reports_change_but_does_not_write(server_module):
    server = server_module
    p_acc, p_get, p_mod = _received_patches(server)
    with p_acc, p_get, p_mod as modify:
        result = _run(server, "change_payment_account", {
            "document_id": 5, "from_payment_account_id": 10, "to_payment_account_id": 11,
            "preview": True,
        })
    assert result["success"] is True
    assert result["preview"] is True
    assert result["changed_count"] == 1
    assert result["changed"][0]["payment_id"] == 777
    modify.assert_not_called()


def test_payment_id_on_line_without_account_is_no_op(server_module):
    """A payment_id pointing at a line with no current account (not a registered
    payment) must not fabricate a payment_account — no match, no write."""
    server = server_module
    doc = {"id": 5, "type": "expense", "payments_list": [
        {"id": 500, "amount": 50.0, "due_date": "2021-01-01", "status": "not_paid"},
    ]}
    p_acc, p_get, p_mod = _received_patches(server, doc=doc)
    with p_acc, p_get, p_mod as modify:
        result = _run(server, "change_payment_account", {
            "document_id": 5, "payment_id": 500, "to_payment_account_id": 11,
        })
    assert result["success"] is False
    assert result["changed_count"] == 0
    modify.assert_not_called()


def test_null_due_date_not_serialized_as_string_none(server_module):
    """A paid line whose due_date is null must not be re-sent as the literal 'None'."""
    server = server_module
    doc = {"id": 5, "type": "expense", "payments_list": [
        {"id": 600, "amount": 75.0, "due_date": None, "paid_date": "2021-02-02",
         "status": "paid", "payment_account": {"id": 10}},
    ]}
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(doc)

    p_acc, p_get, p_mod = _received_patches(server, doc=doc, modify=MagicMock(side_effect=_modify))
    with p_acc, p_get, p_mod:
        result = _run(server, "change_payment_account", {
            "document_id": 5, "from_payment_account_id": 10, "to_payment_account_id": 11,
        })
    assert result["success"] is True
    line = captured["modify_received_document_request"]["data"]["payments_list"][0]
    assert line["due_date"] != "None"


# --------------------------------------------------------------------- issued path

ISSUED_DOC = {
    "id": 8, "type": "invoice",
    "payments_list": [
        {"id": 900, "amount": 300.0, "due_date": "2021-05-01", "paid_date": "2021-05-01",
         "status": "paid", "ei_raw": {"foo": "bar"},
         "payment_account": {"id": 10, "name": "Mock Source", "virtual": True}},
    ],
}


def test_issued_document_repoints_and_preserves_ei_raw(server_module):
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(ISSUED_DOC)

    modify_issued = MagicMock(side_effect=_modify)
    with patch.object(server.info_api, "list_payment_accounts",
                      return_value=_accounts_response(ACCOUNTS)), \
         patch.object(server.issued_api, "get_issued_document",
                      return_value=_doc_response(ISSUED_DOC)), \
         patch.object(server.issued_api, "modify_issued_document", modify_issued), \
         patch.object(server.received_api, "modify_received_document") as modify_received:
        result = _run(server, "change_payment_account", {
            "document_id": 8, "document_type": "issued",
            "from_payment_account_id": 10, "to_payment_account_id": 11,
        })
    assert result["success"] is True
    assert result["changed_count"] == 1
    modify_issued.assert_called_once()
    modify_received.assert_not_called()
    line = captured["modify_issued_document_request"]["data"]["payments_list"][0]
    assert line["payment_account"]["id"] == 11
    assert line["ei_raw"] == {"foo": "bar"}  # e-invoice raw payment data preserved
