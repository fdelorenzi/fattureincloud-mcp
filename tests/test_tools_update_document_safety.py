"""Regression tests for destructive update_document behavior reported in #522098269."""

import asyncio
import importlib
import json
import sys
from datetime import date
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def server_module(tmp_path, monkeypatch):
    monkeypatch.setenv("FIC_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("FIC_ACCESS_TOKEN", "test_token")
    monkeypatch.setenv("FIC_COMPANY_ID", "100")
    for module in ("server", "cache"):
        sys.modules.pop(module, None)
    yield importlib.import_module("server")


def _response(payload):
    response = MagicMock()
    response.data.to_dict.return_value = payload
    return response


def _document(*, payment_status="not_paid", amount=122):
    return {
        "id": 42,
        "number": 48,
        "type": "invoice",
        "date": "2026-04-30",
        "entity": {"id": 5, "name": "Acme"},
        "currency": {"id": "USD", "exchange_rate": 1.1738},
        "items_list": [{
            "name": "Old",
            "qty": 1,
            "net_price": 100,
            "vat": {"id": 1, "value": 22},
        }],
        "payments_list": [{
            "id": 9,
            "amount": amount,
            "due_date": "2026-04-30",
            "status": payment_status,
            "paid_date": "2026-04-28" if payment_status == "paid" else None,
            "payment_account": {"id": 1559573} if payment_status == "paid" else None,
        }],
        "ei_status": "not_sent",
        "locked": False,
    }


def _vat_types():
    types = [
        {"id": 1, "value": 22, "is_disabled": False},
        {"id": 10, "value": 0, "is_disabled": False},
        {"id": 11, "value": 0, "is_disabled": False},
    ]
    response = MagicMock()
    response.data = types
    return response


def _run(server, arguments):
    result = asyncio.run(server.call_tool("update_document", arguments))
    return json.loads(result[0].text)


def test_schema_declares_vat_id_preview_and_rejects_unknown_item_fields(server_module):
    tools = asyncio.run(server_module.list_tools())
    schema = next(tool for tool in tools if tool.name == "update_document").input_schema
    assert schema["properties"]["preview"]["type"] == "boolean"
    assert schema["properties"]["items"]["items"]["additionalProperties"] is False
    assert schema["properties"]["items"]["items"]["properties"]["vat_id"]["type"] == "integer"
    assert schema["properties"]["currency"]["type"] == "string"


def test_explicit_currency_is_forwarded_with_unit_exchange_rate(server_module):
    server = server_module
    original = _response(_document())
    modified = _response(_document())

    with patch.object(server.issued_api, "get_issued_document", return_value=original), \
         patch.object(server, "get_client_by_id", return_value=None), \
         patch.object(server.issued_api, "modify_issued_document",
                      return_value=modified) as modify:
        result = _run(server, {"document_id": 42, "currency": "eur"})

    assert result["success"] is True
    body = modify.call_args.kwargs["modify_issued_document_request"]["data"]
    assert body["currency"] == {"id": "EUR", "exchange_rate": "1"}


def test_explicit_currency_preview_uses_sdk_compatible_string_exchange_rate(server_module):
    server = server_module
    original = _response(_document())
    totals = _response({"amount_due": 122, "amount_gross": 122})

    with patch.object(server.issued_api, "get_issued_document", return_value=original), \
         patch.object(server, "get_client_by_id", return_value=None), \
         patch.object(server.issued_api, "get_existing_issued_document_totals",
                      return_value=totals) as get_totals, \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        result = _run(server, {
            "document_id": 42,
            "currency": "EUR",
            "preview": True,
        })

    assert result["success"] is True
    body = get_totals.call_args.kwargs[
        "get_existing_issued_document_totals_request"
    ]["data"]
    assert body["currency"] == {"id": "EUR", "exchange_rate": "1"}
    modify.assert_not_called()


def test_preview_serializes_dates_returned_by_fic_totals(server_module):
    server = server_module
    totals = _response({
        "amount_due": 122,
        "amount_gross": 122,
        "due_date": date(2026, 4, 30),
    })

    with patch.object(server.issued_api, "get_issued_document",
                      return_value=_response(_document())), \
         patch.object(server, "get_client_by_id", return_value=None), \
         patch.object(server.issued_api, "get_existing_issued_document_totals",
                      return_value=totals), \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        result = _run(server, {
            "document_id": 42,
            "currency": "EUR",
            "preview": True,
        })

    assert result["success"] is True
    assert result["totals"]["due_date"] == "2026-04-30"
    modify.assert_not_called()


def test_existing_currency_is_preserved_when_currency_is_omitted(server_module):
    server = server_module
    original = _response(_document())
    modified = _response(_document())

    with patch.object(server.issued_api, "get_issued_document", return_value=original), \
         patch.object(server, "get_client_by_id", return_value=None), \
         patch.object(server.issued_api, "modify_issued_document",
                      return_value=modified) as modify:
        result = _run(server, {"document_id": 42})

    assert result["success"] is True
    body = modify.call_args.kwargs["modify_issued_document_request"]["data"]
    assert body["currency"] == {"id": "USD", "exchange_rate": 1.1738}


def test_vat_id_is_forwarded_and_unpaid_installment_is_adjusted(server_module):
    server = server_module
    original = _response(_document())
    modified = _response(_document(amount=100))
    totals = _response({"amount_due": 100, "amount_gross": 100})

    with patch.object(server.issued_api, "get_issued_document", return_value=original), \
         patch.object(server.issued_api, "get_existing_issued_document_totals",
                      return_value=totals), \
         patch.object(server, "get_client_by_id", return_value=None), \
         patch.object(server.issued_api, "modify_issued_document", return_value=modified) as modify:
        result = _run(server, {
            "document_id": 42,
            "items": [{"name": "Zero", "qty": 1, "net_price": 100, "vat_id": 10}],
        })

    assert result["success"] is True
    body = modify.call_args.kwargs["modify_issued_document_request"]["data"]
    assert body["items_list"][0]["vat"] == {"id": 10}
    assert body["payments_list"][0]["amount"] == 100
    assert body["payments_list"][0]["status"] == "not_paid"
    assert "status" not in result


def test_ambiguous_zero_vat_rate_is_rejected_before_write(server_module):
    server = server_module
    with patch.object(server.issued_api, "get_issued_document",
                      return_value=_response(_document())), \
         patch.object(server.info_api, "list_vat_types", return_value=_vat_types()), \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        result = _run(server, {
            "document_id": 42,
            "items": [{"name": "Zero", "qty": 1, "net_price": 100, "vat_rate": 0}],
        })

    assert result["success"] is False
    assert "vat_id disponibili: [10, 11]" in result["error"]
    modify.assert_not_called()


def test_paid_payment_blocks_total_changing_item_update(server_module):
    server = server_module
    totals = _response({"amount_due": 100, "amount_gross": 100})
    with patch.object(server.issued_api, "get_issued_document",
                      return_value=_response(_document(payment_status="paid"))), \
         patch.object(server.issued_api, "get_existing_issued_document_totals",
                      return_value=totals), \
         patch.object(server, "get_client_by_id", return_value=None), \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        result = _run(server, {
            "document_id": 42,
            "items": [{"name": "Zero", "qty": 1, "net_price": 100, "vat_id": 10}],
        })

    assert result["success"] is False
    assert "pagamenti PAGATI" in result["error"]
    modify.assert_not_called()


def test_preview_uses_fic_totals_endpoint_and_never_writes(server_module):
    server = server_module
    totals = _response({"amount_due": 100, "amount_gross": 100, "payments_sum": 100})
    with patch.object(server.issued_api, "get_issued_document",
                      return_value=_response(_document())), \
         patch.object(server.info_api, "list_vat_types", return_value=_vat_types()), \
         patch.object(server, "get_client_by_id", return_value=None), \
         patch.object(server.issued_api, "get_existing_issued_document_totals",
                      return_value=totals) as get_totals, \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        result = _run(server, {
            "document_id": 42,
            "preview": True,
            "items": [{"name": "Zero", "qty": 1, "net_price": 100, "vat_id": 10}],
        })

    assert result["preview"] is True
    assert result["totals"]["amount_due"] == 100
    get_totals.assert_called_once()
    modify.assert_not_called()
