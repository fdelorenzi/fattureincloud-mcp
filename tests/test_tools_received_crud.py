"""Completes acquisti CRUD: update_received_document + delete_received_document."""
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


def _doc_response(doc):
    resp = MagicMock()
    resp.data = MagicMock()
    resp.data.to_dict.return_value = doc
    return resp


def _run(server, name, args):
    return json.loads(asyncio.run(server.call_tool(name, args))[0].text)


EXISTING = {
    "id": 5, "type": "expense", "date": "2026-01-01",
    "entity": {"name": "Acme Srl", "vat_number": "IT1"},
    "amount_net": 100.0, "amount_vat": 22.0, "amount_gross": 122.0,
    "description": "Hosting", "category": "IT",
}


def test_update_received_document_merges_and_recomputes_gross(server_module):
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response({**EXISTING, **kwargs["modify_received_document_request"]["data"]})

    with patch.object(server.received_api, "get_received_document",
                      return_value=_doc_response(EXISTING)), \
         patch.object(server.received_api, "modify_received_document", side_effect=_modify):
        result = _run(server, "update_received_document",
                      {"document_id": 5, "amount_net": 200.0})
    assert result["success"] is True
    data = captured["modify_received_document_request"]["data"]
    assert data["amount_net"] == 200.0
    assert data["amount_vat"] == 22.0            # preserved
    assert data["amount_gross"] == 222.0         # recomputed
    assert data["entity"]["name"] == "Acme Srl"  # preserved


@pytest.mark.parametrize(
    ("amount_net", "amount_vat", "expected_gross"),
    [
        (100.0, 22.0, 122.0),
        (1110.92, 0.0, 1110.92),
        (42.735, 0.0, 42.73),
    ],
)
def test_create_received_document_payment_matches_rounded_gross(
    server_module, amount_net, amount_vat, expected_gross
):
    """FIC requires payments_sum == amount_gross, including VAT-zero documents."""
    server = server_module
    captured = {}

    def _create(**kwargs):
        captured.update(kwargs)
        data = kwargs["create_received_document_request"]["data"]
        return _doc_response({"id": 77, **data})

    with patch.object(server.received_api, "create_received_document", side_effect=_create):
        result = _run(server, "create_received_document", {
            "supplier_name": "Foreign Supplier",
            "date": "2026-07-24",
            "amount_net": amount_net,
            "amount_vat": amount_vat,
            "description": "ECB import — completato",
        })

    assert result["success"] is True
    data = captured["create_received_document_request"]["data"]
    assert data["amount_gross"] == expected_gross
    assert data["payments_list"] == [{
        "amount": expected_gross,
        "due_date": "2026-07-24",
        "status": "not_paid",
    }]


def test_create_received_document_does_not_premark_payment_as_paid(server_module):
    """Creation must not fabricate account/date history; register_payment owns that."""
    server = server_module

    def _create(**kwargs):
        return _doc_response({"id": 77, **kwargs["create_received_document_request"]["data"]})

    with patch.object(
        server.received_api, "create_received_document", side_effect=_create
    ) as create:
        _run(server, "create_received_document", {
            "supplier_name": "Foreign Supplier",
            "amount_net": 100,
            "amount_vat": 0,
        })

    payment = create.call_args.kwargs[
        "create_received_document_request"
    ]["data"]["payments_list"][0]
    assert payment["status"] == "not_paid"
    assert "paid_date" not in payment
    assert "payment_account" not in payment


def test_update_received_document_preserves_payment_schedule(server_module):
    """FIC modify REPLACES the resource: an existing payments_list must be re-sent,
    never silently dropped. A single-installment doc keeps its schedule; the amount is
    kept consistent with a changed gross."""
    server = server_module
    doc = {**EXISTING, "payments_list": [
        {"id": 9, "amount": 122.0, "due_date": "2026-02-01", "status": "not_paid"}]}
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response({**doc, **kwargs["modify_received_document_request"]["data"]})

    with patch.object(server.received_api, "get_received_document",
                      return_value=_doc_response(doc)), \
         patch.object(server.received_api, "modify_received_document", side_effect=_modify):
        result = _run(server, "update_received_document",
                      {"document_id": 5, "amount_net": 200.0})
    assert result["success"] is True
    data = captured["modify_received_document_request"]["data"]
    assert "payments_list" in data                       # not dropped
    line = data["payments_list"][0]
    assert line["id"] == 9                                # preserved id
    assert line["amount"] == 222.0                        # single installment tracks new gross


def test_update_received_document_refuses_line_item_docs(server_module):
    """Documents with detailed line items are out of scope for this simple editor;
    refuse rather than silently wiping items_list on a FIC replace."""
    server = server_module
    doc = {**EXISTING, "items_list": [{"name": "Laptop", "net_price": 100.0}]}
    with patch.object(server.received_api, "get_received_document",
                      return_value=_doc_response(doc)), \
         patch.object(server.received_api, "modify_received_document") as modify:
        result = _run(server, "update_received_document",
                      {"document_id": 5, "amount_net": 200.0})
    assert result["success"] is False
    modify.assert_not_called()


def test_update_received_document_bad_date_rejected(server_module):
    server = server_module
    with patch.object(server.received_api, "get_received_document",
                      return_value=_doc_response(EXISTING)), \
         patch.object(server.received_api, "modify_received_document") as modify:
        result = _run(server, "update_received_document",
                      {"document_id": 5, "date": "01-01-2026"})
    assert result["success"] is False
    modify.assert_not_called()


def test_update_received_document_not_found(server_module):
    server = server_module
    with patch.object(server.received_api, "get_received_document",
                      side_effect=ApiException(status=404)), \
         patch.object(server.received_api, "modify_received_document") as modify:
        result = _run(server, "update_received_document",
                      {"document_id": 999, "amount_net": 10})
    assert result["success"] is False
    modify.assert_not_called()


def test_delete_received_document_happy(server_module):
    server = server_module
    with patch.object(server.received_api, "delete_received_document") as delete:
        result = _run(server, "delete_received_document", {"document_id": 5})
    assert result["success"] is True
    delete.assert_called_once()


def test_delete_received_document_not_found(server_module):
    server = server_module
    with patch.object(server.received_api, "delete_received_document",
                      side_effect=ApiException(status=404)):
        result = _run(server, "delete_received_document", {"document_id": 999})
    assert result["success"] is False
