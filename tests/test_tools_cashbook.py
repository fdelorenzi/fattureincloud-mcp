"""Cashbook (Prima Nota) tools: read, balance/reconciliation, and write.

Money-path coverage: direction integrity on create, kind-guards on modify/delete,
account-id validation before writes, and reconciliation math (per-leg in/out, None
amounts, empty range).
"""
import asyncio
import importlib
import json
import sys
from unittest.mock import MagicMock, patch

import pytest

WISE = [
    {"id": 10, "name": "Mock Account EUR", "type": "standard", "iban": "XX10", "virtual": True},
    {"id": 11, "name": "Bank IT", "type": "bank", "iban": "IT11", "virtual": False},
]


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


def _entries_response(entries):
    resp = MagicMock()
    data = []
    for e in entries:
        item = MagicMock()
        item.to_dict.return_value = e
        data.append(item)
    resp.data = data
    return resp


def _entry_response(entry):
    resp = MagicMock()
    resp.data = MagicMock()
    resp.data.to_dict.return_value = entry
    return resp


def _run(server, name, args):
    return json.loads(asyncio.run(server.call_tool(name, args))[0].text)


# ---------------------------------------------------------------- list / get

def test_list_cashbook_entries_normalizes(server_module):
    server = server_module
    entries = [
        {"id": "1", "date": "2026-03-02", "description": "Vendita",
         "kind": "CashbookEntryKind.issued_document", "type": "CashbookEntryType.in",
         "entity_name": "Acme Srl", "amount_in": 122.0, "amount_out": None,
         "payment_account_in": {"id": 11, "name": "Bank IT"}, "payment_account_out": None,
         "document": {"id": 55, "type": "invoice", "path": "/x"}},
    ]
    with patch.object(server.cashbook_api, "list_cashbook_entries",
                      return_value=_entries_response(entries)):
        result = _run(server, "list_cashbook_entries",
                      {"date_from": "2026-03-01", "date_to": "2026-03-31"})
    assert result["count"] == 1
    e = result["entries"][0]
    assert e["kind"] == "issued_document"
    assert e["type"] == "in"
    assert e["amount_in"] == 122.0
    assert e["account_in"] == {"id": 11, "name": "Bank IT"}
    assert e["document"] == {"id": 55, "type": "invoice"}


def test_list_cashbook_entries_requires_dates(server_module):
    server = server_module
    with patch.object(server.cashbook_api, "list_cashbook_entries") as lst:
        result = _run(server, "list_cashbook_entries", {"date_to": "2026-03-31"})
    assert result["success"] is False
    lst.assert_not_called()


def test_list_cashbook_entries_bad_date_format(server_module):
    server = server_module
    with patch.object(server.cashbook_api, "list_cashbook_entries") as lst:
        result = _run(server, "list_cashbook_entries",
                      {"date_from": "01/03/2026", "date_to": "2026-03-31"})
    assert result["success"] is False
    lst.assert_not_called()


def test_list_cashbook_entries_passes_optional_filters(server_module):
    server = server_module
    captured = {}

    def _list(**kwargs):
        captured.update(kwargs)
        return _entries_response([])

    with patch.object(server.cashbook_api, "list_cashbook_entries", side_effect=_list):
        _run(server, "list_cashbook_entries",
             {"date_from": "2026-01-01", "date_to": "2026-12-31",
              "type": "out", "payment_account_id": 11, "year": 2026})
    assert captured["date_from"] == "2026-01-01"
    assert captured["date_to"] == "2026-12-31"
    assert captured["type"] == "out"
    assert captured["payment_account_id"] == 11
    assert captured["year"] == 2026


def test_list_cashbook_entries_kind_client_filter(server_module):
    server = server_module
    entries = [
        {"id": "1", "kind": "cashbook", "type": "in", "amount_in": 10, "date": "2026-03-01"},
        {"id": "2", "kind": "tax", "type": "out", "amount_out": 20, "date": "2026-03-02"},
    ]
    with patch.object(server.cashbook_api, "list_cashbook_entries",
                      return_value=_entries_response(entries)):
        result = _run(server, "list_cashbook_entries",
                      {"date_from": "2026-03-01", "date_to": "2026-03-31", "kind": "cashbook"})
    assert result["count"] == 1
    assert result["entries"][0]["id"] == "1"


def test_get_cashbook_entry_normalizes(server_module):
    server = server_module
    entry = {"id": "7", "date": "2026-03-05", "description": "Commissioni",
             "kind": "cashbook", "type": "out", "amount_out": 3.5,
             "payment_account_out": {"id": 11, "name": "Bank IT"}}
    with patch.object(server.cashbook_api, "get_cashbook_entry",
                      return_value=_entry_response(entry)) as g:
        result = _run(server, "get_cashbook_entry", {"entry_id": "7"})
    assert result["id"] == "7"
    assert result["amount_out"] == 3.5
    assert result["account_out"] == {"id": 11, "name": "Bank IT"}
    # document_id passed as string
    assert str(g.call_args.kwargs["document_id"]) == "7"


# ------------------------------------------------------------ balance / reconcile

def test_get_account_balance_math(server_module):
    server = server_module
    entries = [
        {"id": "1", "type": "in", "amount_in": 100.0,
         "payment_account_in": {"id": 11, "name": "Bank IT"}, "date": "2026-03-02"},
        {"id": "2", "type": "in", "amount_in": 50.0,
         "payment_account_in": {"id": 11, "name": "Bank IT"}, "date": "2026-03-03"},
        {"id": "3", "type": "out", "amount_out": 30.0,
         "payment_account_out": {"id": 11, "name": "Bank IT"}, "date": "2026-03-04"},
    ]
    with patch.object(server.info_api, "list_payment_accounts",
                      return_value=_accounts_response(WISE)), \
         patch.object(server.cashbook_api, "list_cashbook_entries",
                      return_value=_entries_response(entries)):
        result = _run(server, "get_account_balance",
                      {"payment_account_id": 11, "date_from": "2026-03-01",
                       "date_to": "2026-03-31"})
    assert result["total_in"] == 150.0
    assert result["total_out"] == 30.0
    assert result["net"] == 120.0
    assert result["movement_count"] == 3
    assert result["payment_account"]["id"] == 11


def test_get_account_balance_counts_only_matching_leg(server_module):
    """A transfer (out of acct 11 into acct 10) filtered by acct 11 must count only
    the out leg for 11, never the in leg that belongs to 10."""
    server = server_module
    entries = [
        {"id": "1", "type": "out", "amount_out": 40.0,
         "payment_account_out": {"id": 11, "name": "Bank IT"},
         "amount_in": 40.0, "payment_account_in": {"id": 10, "name": "Mock Account EUR"},
         "date": "2026-03-02"},
    ]
    with patch.object(server.info_api, "list_payment_accounts",
                      return_value=_accounts_response(WISE)), \
         patch.object(server.cashbook_api, "list_cashbook_entries",
                      return_value=_entries_response(entries)):
        result = _run(server, "get_account_balance",
                      {"payment_account_id": 11, "date_from": "2026-03-01",
                       "date_to": "2026-03-31"})
    assert result["total_in"] == 0.0
    assert result["total_out"] == 40.0
    assert result["net"] == -40.0


def test_get_account_balance_handles_none_amounts(server_module):
    server = server_module
    entries = [
        {"id": "1", "type": "in", "amount_in": None,
         "payment_account_in": {"id": 11}, "date": "2026-03-02"},
    ]
    with patch.object(server.info_api, "list_payment_accounts",
                      return_value=_accounts_response(WISE)), \
         patch.object(server.cashbook_api, "list_cashbook_entries",
                      return_value=_entries_response(entries)):
        result = _run(server, "get_account_balance",
                      {"payment_account_id": 11, "date_from": "2026-03-01",
                       "date_to": "2026-03-31"})
    assert result["total_in"] == 0.0
    assert result["net"] == 0.0


def test_get_account_balance_empty_range(server_module):
    server = server_module
    with patch.object(server.info_api, "list_payment_accounts",
                      return_value=_accounts_response(WISE)), \
         patch.object(server.cashbook_api, "list_cashbook_entries",
                      return_value=_entries_response([])):
        result = _run(server, "get_account_balance",
                      {"payment_account_id": 11, "date_from": "2026-03-01",
                       "date_to": "2026-03-31"})
    assert result["total_in"] == 0.0
    assert result["total_out"] == 0.0
    assert result["net"] == 0.0
    assert result["movement_count"] == 0


def test_get_account_balance_unknown_account_rejected(server_module):
    server = server_module
    with patch.object(server.info_api, "list_payment_accounts",
                      return_value=_accounts_response(WISE)), \
         patch.object(server.cashbook_api, "list_cashbook_entries") as lst:
        result = _run(server, "get_account_balance",
                      {"payment_account_id": 999, "date_from": "2026-03-01",
                       "date_to": "2026-03-31"})
    assert result["success"] is False
    lst.assert_not_called()


# --------------------------------------------------------------------- create

def test_create_cashbook_entry_in_direction(server_module):
    server = server_module
    captured = {}

    def _create(**kwargs):
        captured.update(kwargs)
        return _entry_response({"id": "99", **kwargs["create_cashbook_entry_request"]["data"]})

    with patch.object(server.info_api, "list_payment_accounts",
                      return_value=_accounts_response(WISE)), \
         patch.object(server.cashbook_api, "create_cashbook_entry", side_effect=_create):
        result = _run(server, "create_cashbook_entry",
                      {"date": "2026-03-01", "description": "Interessi",
                       "type": "in", "amount": 100, "payment_account_id": 11})
    assert result["success"] is True
    data = captured["create_cashbook_entry_request"]["data"]
    assert data["kind"] == "cashbook"        # manual entries are always kind=cashbook
    assert data["amount_in"] == 100.0
    assert data["payment_account_in"] == {"id": 11}
    assert "amount_out" not in data


def test_create_cashbook_entry_out_direction(server_module):
    server = server_module
    captured = {}

    def _create(**kwargs):
        captured.update(kwargs)
        return _entry_response({"id": "99", **kwargs["create_cashbook_entry_request"]["data"]})

    with patch.object(server.info_api, "list_payment_accounts",
                      return_value=_accounts_response(WISE)), \
         patch.object(server.cashbook_api, "create_cashbook_entry", side_effect=_create):
        result = _run(server, "create_cashbook_entry",
                      {"date": "2026-03-01", "description": "Commissioni",
                       "type": "out", "amount": 12.5, "payment_account_id": 11})
    assert result["success"] is True
    data = captured["create_cashbook_entry_request"]["data"]
    assert data["amount_out"] == 12.5
    assert data["payment_account_out"] == {"id": 11}
    assert "amount_in" not in data


def test_create_cashbook_entry_unknown_account_rejected(server_module):
    server = server_module
    with patch.object(server.info_api, "list_payment_accounts",
                      return_value=_accounts_response(WISE)), \
         patch.object(server.cashbook_api, "create_cashbook_entry") as create:
        result = _run(server, "create_cashbook_entry",
                      {"date": "2026-03-01", "description": "x", "type": "in",
                       "amount": 10, "payment_account_id": 999})
    assert result["success"] is False
    create.assert_not_called()


def test_create_cashbook_entry_negative_amount_rejected(server_module):
    server = server_module
    with patch.object(server.info_api, "list_payment_accounts",
                      return_value=_accounts_response(WISE)), \
         patch.object(server.cashbook_api, "create_cashbook_entry") as create:
        result = _run(server, "create_cashbook_entry",
                      {"date": "2026-03-01", "description": "x", "type": "in",
                       "amount": -10, "payment_account_id": 11})
    assert result["success"] is False
    create.assert_not_called()


def test_create_cashbook_entry_bad_date_rejected(server_module):
    server = server_module
    with patch.object(server.info_api, "list_payment_accounts",
                      return_value=_accounts_response(WISE)), \
         patch.object(server.cashbook_api, "create_cashbook_entry") as create:
        result = _run(server, "create_cashbook_entry",
                      {"date": "1-3-2026", "description": "x", "type": "in",
                       "amount": 10, "payment_account_id": 11})
    assert result["success"] is False
    create.assert_not_called()


# --------------------------------------------------------------------- modify

def test_modify_cashbook_entry_merges_and_preserves(server_module):
    server = server_module
    existing = {"id": "7", "date": "2026-03-05", "description": "Old",
                "kind": "cashbook", "type": "out", "amount_out": 3.5,
                "payment_account_out": {"id": 11, "name": "Bank IT"}}
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _entry_response({**existing, **kwargs["modify_cashbook_entry_request"]["data"]})

    with patch.object(server.cashbook_api, "get_cashbook_entry",
                      return_value=_entry_response(existing)), \
         patch.object(server.cashbook_api, "modify_cashbook_entry", side_effect=_modify):
        result = _run(server, "modify_cashbook_entry",
                      {"entry_id": "7", "description": "New description"})
    assert result["success"] is True
    data = captured["modify_cashbook_entry_request"]["data"]
    assert data["description"] == "New description"
    # direction preserved from the existing entry
    assert data["amount_out"] == 3.5
    assert data["payment_account_out"] == {"id": 11}


def test_modify_cashbook_entry_corrupted_amount_errors(server_module):
    """A cashbook entry with a missing amount/account must not crash or write
    {"id": null}; preserve-branch modify should return a clean error."""
    server = server_module
    existing = {"id": "7", "kind": "cashbook", "type": "in", "date": "2026-03-01",
                "description": "Old", "amount_in": None, "payment_account_in": None}
    with patch.object(server.cashbook_api, "get_cashbook_entry",
                      return_value=_entry_response(existing)), \
         patch.object(server.cashbook_api, "modify_cashbook_entry") as modify:
        result = _run(server, "modify_cashbook_entry",
                      {"entry_id": "7", "description": "just a label change"})
    assert result["success"] is False
    modify.assert_not_called()


def test_modify_cashbook_entry_refuses_non_cashbook(server_module):
    server = server_module
    existing = {"id": "7", "kind": "issued_document", "type": "in",
                "amount_in": 122.0, "payment_account_in": {"id": 11}}
    with patch.object(server.cashbook_api, "get_cashbook_entry",
                      return_value=_entry_response(existing)), \
         patch.object(server.cashbook_api, "modify_cashbook_entry") as modify:
        result = _run(server, "modify_cashbook_entry",
                      {"entry_id": "7", "description": "hack"})
    assert result["success"] is False
    modify.assert_not_called()


# --------------------------------------------------------------------- delete

def test_delete_cashbook_entry_happy(server_module):
    server = server_module
    existing = {"id": "7", "kind": "cashbook", "type": "out", "amount_out": 3.5}
    with patch.object(server.cashbook_api, "get_cashbook_entry",
                      return_value=_entry_response(existing)), \
         patch.object(server.cashbook_api, "delete_cashbook_entry") as delete:
        result = _run(server, "delete_cashbook_entry", {"entry_id": "7"})
    assert result["success"] is True
    delete.assert_called_once()


def test_delete_cashbook_entry_refuses_non_cashbook(server_module):
    server = server_module
    existing = {"id": "7", "kind": "tax", "type": "out", "amount_out": 500.0}
    with patch.object(server.cashbook_api, "get_cashbook_entry",
                      return_value=_entry_response(existing)), \
         patch.object(server.cashbook_api, "delete_cashbook_entry") as delete:
        result = _run(server, "delete_cashbook_entry", {"entry_id": "7"})
    assert result["success"] is False
    delete.assert_not_called()


# --------------------------------------------------- real-enum kind normalization
# Regression: the real SDK `to_dict()` keeps `kind` as a str-mixin enum member, and on
# Python 3.11+ `str(CashbookEntryKind.CASHBOOK)` is 'CashbookEntryKind.CASHBOOK' — the
# UPPERCASE member name, not the 'cashbook' value. Earlier mocks used a lowercased
# member string, so they never exercised this and the guards wrongly rejected genuine
# manual entries. These feed the actual enum members through the guards.

def _kind_enum(name):
    from fattureincloud_python_sdk.models.cashbook_entry_kind import CashbookEntryKind
    return CashbookEntryKind(name)


def test_delete_cashbook_entry_accepts_real_enum_member(server_module):
    server = server_module
    existing = {"id": "7", "kind": _kind_enum("cashbook"), "type": "out", "amount_out": 3.5}
    with patch.object(server.cashbook_api, "get_cashbook_entry",
                      return_value=_entry_response(existing)), \
         patch.object(server.cashbook_api, "delete_cashbook_entry") as delete:
        result = _run(server, "delete_cashbook_entry", {"entry_id": "7"})
    assert result["success"] is True
    delete.assert_called_once()


def test_delete_cashbook_entry_refuses_real_non_cashbook_enum(server_module):
    server = server_module
    existing = {"id": "7", "kind": _kind_enum("tax"), "type": "out", "amount_out": 500.0}
    with patch.object(server.cashbook_api, "get_cashbook_entry",
                      return_value=_entry_response(existing)), \
         patch.object(server.cashbook_api, "delete_cashbook_entry") as delete:
        result = _run(server, "delete_cashbook_entry", {"entry_id": "7"})
    assert result["success"] is False
    delete.assert_not_called()


def test_modify_cashbook_entry_accepts_real_enum_member(server_module):
    server = server_module
    existing = {"id": "7", "kind": _kind_enum("cashbook"), "type": "out",
                "date": "2026-03-01", "description": "Old", "amount_out": 3.5,
                "payment_account_out": {"id": 11}}
    with patch.object(server.cashbook_api, "get_cashbook_entry",
                      return_value=_entry_response(existing)), \
         patch.object(server.cashbook_api, "modify_cashbook_entry",
                      return_value=_entry_response(existing)) as modify:
        result = _run(server, "modify_cashbook_entry",
                      {"entry_id": "7", "description": "relabel"})
    assert result["success"] is True
    modify.assert_called_once()
