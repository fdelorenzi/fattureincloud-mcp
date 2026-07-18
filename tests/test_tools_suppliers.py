"""Supplier anagrafica tools: list / create / update (mirror the client tools)."""
import asyncio
import importlib
import json
import sys
from unittest.mock import MagicMock, patch

import pytest
from fattureincloud_python_sdk.exceptions import ApiException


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


def _page(items, *, last_page=1, total=None, current_page=1):
    resp = MagicMock()
    data = []
    for it in items:
        m = MagicMock()
        m.to_dict.return_value = it
        data.append(m)
    resp.data = data
    resp.last_page = last_page
    resp.total = total if total is not None else len(items)
    resp.per_page = 100
    resp.current_page = current_page
    return resp


def _entity_response(entity):
    resp = MagicMock()
    resp.data = MagicMock()
    resp.data.to_dict.return_value = entity
    return resp


def _run(server, name, args):
    return json.loads(asyncio.run(server.call_tool(name, args))[0].text)


def test_list_suppliers_normalizes_and_filters(server_module):
    server = server_module
    suppliers = [
        {"id": 1, "name": "Acme Srl", "vat_number": "IT1", "tax_code": "TC1", "email": "a@x.it"},
        {"id": 2, "name": "Beta Spa", "vat_number": "IT2", "tax_code": "TC2", "email": "b@x.it"},
    ]
    with patch.object(server.suppliers_api, "list_suppliers",
                      return_value=_page(suppliers)):
        result = _run(server, "list_suppliers", {})
    assert result["count"] == 2
    assert {s["id"] for s in result["suppliers"]} == {1, 2}

    with patch.object(server.suppliers_api, "list_suppliers",
                      return_value=_page(suppliers)):
        filtered = _run(server, "list_suppliers", {"query": "acme"})
    assert filtered["count"] == 1
    assert filtered["suppliers"][0]["name"] == "Acme Srl"


def test_create_supplier_sends_data(server_module):
    server = server_module
    captured = {}

    def _create(**kwargs):
        captured.update(kwargs)
        return _entity_response({"id": 7, "name": kwargs["create_supplier_request"]["data"]["name"],
                                 "vat_number": kwargs["create_supplier_request"]["data"].get("vat_number")})

    with patch.object(server.suppliers_api, "create_supplier", side_effect=_create):
        result = _run(server, "create_supplier",
                      {"name": "Acme Srl", "vat_number": "IT123", "bank_iban": "IT60X0"})
    assert result["success"] is True
    assert result["id"] == 7
    data = captured["create_supplier_request"]["data"]
    assert data["name"] == "Acme Srl"
    assert data["vat_number"] == "IT123"
    assert data["bank_iban"] == "IT60X0"


def test_update_supplier_merges_existing(server_module):
    server = server_module
    existing = {"id": 7, "name": "Acme Srl", "vat_number": "IT123",
                "email": "old@acme.it", "phone": "111"}
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _entity_response({**existing, **kwargs["modify_supplier_request"]["data"]})

    with patch.object(server.suppliers_api, "get_supplier",
                      return_value=_entity_response(existing)), \
         patch.object(server.suppliers_api, "modify_supplier", side_effect=_modify):
        result = _run(server, "update_supplier", {"supplier_id": 7, "email": "new@acme.it"})
    assert result["success"] is True
    data = captured["modify_supplier_request"]["data"]
    assert data["email"] == "new@acme.it"      # updated
    assert data["name"] == "Acme Srl"          # preserved
    assert data["phone"] == "111"              # preserved


def test_update_supplier_not_found(server_module):
    server = server_module
    with patch.object(server.suppliers_api, "get_supplier",
                      side_effect=ApiException(status=404)), \
         patch.object(server.suppliers_api, "modify_supplier") as modify:
        result = _run(server, "update_supplier", {"supplier_id": 999, "email": "x@y.it"})
    assert result["success"] is False
    modify.assert_not_called()
