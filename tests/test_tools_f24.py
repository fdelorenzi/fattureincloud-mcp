"""CRUD coverage for the F24 (taxes) MCP tools."""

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
    for mod in ("server", "cache"):
        if mod in sys.modules:
            del sys.modules[mod]
    return importlib.import_module("server")


def _response(data):
    response = MagicMock()
    response.data = MagicMock()
    response.data.to_dict.return_value = data
    return response


def _run(server, name, args):
    return json.loads(asyncio.run(server.call_tool(name, args))[0].text)


def test_f24_tools_are_exposed(server_module):
    names = {tool.name for tool in asyncio.run(server_module.list_tools())}
    assert {"list_f24", "get_f24", "create_f24", "modify_f24", "delete_f24"} <= names


def test_get_f24_normalizes_response(server_module):
    raw = {
        "id": 7, "due_date": "2026-08-20", "amount": 125.5,
        "status": "F24Status.PAID", "description": "IVA",
        "payment_account": {"id": 11, "name": "Banca"},
        "attachment_url": "https://example.invalid/f24",
    }
    with patch.object(server_module.taxes_api, "get_f24", return_value=_response(raw)) as get:
        result = _run(server_module, "get_f24", {"document_id": 7})
    assert result["id"] == 7
    assert result["status"] == "paid"
    assert result["payment_account"] == {"id": 11, "name": "Banca"}
    get.assert_called_once_with(company_id=100, document_id=7)


def test_create_f24_builds_sdk_payload(server_module):
    created = {
        "id": 8, "due_date": "2026-09-16", "amount": 250.0,
        "status": "paid", "description": "INPS",
        "payment_account": {"id": 11, "name": "Banca"},
    }
    accounts = [{"id": 11, "name": "Banca"}]
    with patch.object(server_module, "fetch_payment_accounts", return_value=accounts), \
         patch.object(server_module.taxes_api, "create_f24",
                      return_value=_response(created)) as create:
        result = _run(server_module, "create_f24", {
            "due_date": "2026-09-16", "amount": 250, "status": "paid",
            "payment_account_id": 11, "description": "INPS",
        })
    assert result["success"] is True
    assert create.call_args.kwargs["create_f24_request"] == {"data": {
        "due_date": "2026-09-16", "amount": 250.0, "status": "paid",
        "payment_account": {"id": 11}, "description": "INPS",
    }}


@pytest.mark.parametrize("args,error_fragment", [
    ({"due_date": "16/09/2026", "amount": 10}, "YYYY-MM-DD"),
    ({"due_date": "2026-09-16", "amount": 0}, "positivo"),
    ({"due_date": "2026-09-16", "amount": 10, "status": "unknown"}, "status"),
    ({"due_date": "2026-09-16", "amount": 10, "status": "paid"}, "obbligatorio"),
])
def test_create_f24_rejects_invalid_data(server_module, args, error_fragment):
    with patch.object(server_module.taxes_api, "create_f24") as create:
        result = _run(server_module, "create_f24", args)
    assert result["success"] is False
    assert error_fragment in result["error"]
    create.assert_not_called()


def test_modify_f24_preserves_unspecified_fields(server_module):
    existing = {
        "id": 9, "due_date": "2026-10-16", "amount": 300.0,
        "status": "not_paid", "description": "IRPEF",
        "payment_account": None, "attachment_url": "read-only",
    }
    updated = {**existing, "amount": 325.0}
    with patch.object(server_module.taxes_api, "get_f24",
                      return_value=_response(existing)), \
         patch.object(server_module.taxes_api, "modify_f24",
                      return_value=_response(updated)) as modify:
        result = _run(server_module, "modify_f24", {
            "document_id": 9, "amount": 325,
        })
    assert result["success"] is True
    assert modify.call_args.kwargs["modify_f24_request"] == {"data": {
        "due_date": "2026-10-16", "amount": 325.0,
        "status": "not_paid", "description": "IRPEF",
    }}


def test_modify_f24_validates_new_account(server_module):
    existing = {
        "id": 9, "due_date": "2026-10-16", "amount": 300,
        "status": "not_paid", "payment_account": None,
    }
    with patch.object(server_module.taxes_api, "get_f24",
                      return_value=_response(existing)), \
         patch.object(server_module, "fetch_payment_accounts",
                      return_value=[{"id": 1, "name": "Cash"}]), \
         patch.object(server_module.taxes_api, "modify_f24") as modify:
        result = _run(server_module, "modify_f24", {
            "document_id": 9, "status": "paid", "payment_account_id": 99,
        })
    assert result["success"] is False
    assert "non esiste" in result["error"]
    modify.assert_not_called()


def test_delete_f24_calls_sdk(server_module):
    with patch.object(server_module.taxes_api, "delete_f24") as delete:
        result = _run(server_module, "delete_f24", {"document_id": 10})
    assert result == {
        "success": True, "document_id": 10, "message": "F24 10 eliminato."
    }
    delete.assert_called_once_with(company_id=100, document_id=10)
