"""Tests for self-invoice (autofattura) support.

Covers the two issued self-invoice write tools (`create_self_own_invoice`,
`create_self_supplier_invoice`), the received `self_invoice` type, and that the
list tools forward the self-invoice `type` to the SDK.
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


def _list_response(items, *, last_page=1, total=None):
    """A single page of a FIC list response.

    `fetch_all_pages` reads `last_page`/`total` off the response, so they must be
    real ints (a bare MagicMock attribute would break the `range`/`min` math)."""
    resp = MagicMock()
    data = list(items) if items is not None else None
    resp.data = data
    resp.last_page = last_page
    resp.per_page = 100
    resp.current_page = 1
    resp.total = total if total is not None else (len(data) if data else 0)
    return resp


def _obj_response(obj_dict):
    resp = MagicMock()
    resp.data = MagicMock()
    resp.data.to_dict.return_value = obj_dict
    return resp


# ---------------------------------------------------------------------------
# Issued self-invoices
# ---------------------------------------------------------------------------

def test_create_self_own_invoice_builds_entity_with_fiscal_data(server_module):
    """self_own_invoice points client_id at the company's own anagrafica; the
    entity must carry real fiscal data (vat_number / tax_code) — these are what
    SDI requires — and the document is flagged electronic (e_invoice + ei_data)."""
    server = server_module
    captured = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _obj_response({"id": 99, "number": 7, "type": "self_own_invoice", "date": "2026-05-31"})

    own_company = _obj_response({
        "id": 42, "name": "Mia Azienda Srl", "vat_number": "IT12345678901",
        "tax_code": "MIAZND80A01H501X", "ei_code": "ABCDEFG", "certified_email": "",
    })

    with patch.object(server.clients_api, "get_client", return_value=own_company), \
         patch.object(server.issued_api, "create_issued_document", side_effect=_capture):
        out = asyncio.run(server.call_tool("create_self_own_invoice", {
            "client_id": 42,
            "items": [{"name": "Autoconsumo", "qty": 1, "net_price": 100, "vat_rate": 22}],
        }))

    result = json.loads(out[0].text)
    assert result["success"] is True
    assert result["type"] == "self_own_invoice"

    body = captured["create_issued_document_request"]["data"]
    assert body["type"] == "self_own_invoice"
    assert body["entity"]["name"] == "Mia Azienda Srl"
    # the regression guard: fiscal identity must not be empty
    assert body["entity"]["vat_number"] == "IT12345678901"
    assert body["entity"]["tax_code"] == "MIAZND80A01H501X"
    assert body["e_invoice"] is True
    assert body["ei_data"]["payment_method"] == "MP05"


def test_create_self_own_invoice_requires_client_id(server_module):
    """Without client_id we cannot obtain the recipient's fiscal data, so we must
    refuse with a clear error rather than emit an invalid (empty-VAT) e-invoice."""
    server = server_module
    with patch.object(server.issued_api, "create_issued_document") as create:
        out = asyncio.run(server.call_tool("create_self_own_invoice", {
            "items": [{"name": "Autoconsumo", "qty": 1, "net_price": 100, "vat_rate": 22}],
        }))
    result = json.loads(out[0].text)
    assert result["success"] is False
    assert "client_id" in result["error"]
    create.assert_not_called()  # never reached the FIC API


def test_create_self_supplier_invoice_uses_counterparty_entity(server_module):
    server = server_module
    captured = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _obj_response({"id": 100, "number": 8, "type": "self_supplier_invoice", "date": "2026-05-31"})

    fake_client = _obj_response({"id": 5, "name": "Fornitore Spa", "ei_code": "ABCDEFG", "certified_email": ""})

    with patch.object(server.clients_api, "get_client", return_value=fake_client), \
         patch.object(server.issued_api, "create_issued_document", side_effect=_capture):
        out = asyncio.run(server.call_tool("create_self_supplier_invoice", {
            "client_id": 5,
            "items": [{"name": "Reverse charge", "qty": 1, "net_price": 200, "vat_rate": 22}],
            "e_invoice_type": "TD17",
            "related_documents": [{
                "id_documento": "MOCK-FOREIGN-INVOICE-001",
                "date": "2026-02-15",
            }],
            "supplier_tax_regime": "RF18",
        }))

    result = json.loads(out[0].text)
    assert result["success"] is True
    assert result["type"] == "self_supplier_invoice"

    body = captured["create_issued_document_request"]["data"]
    assert body["type"] == "self_supplier_invoice"
    assert body["entity"]["name"] == "Fornitore Spa"
    assert body["e_invoice"] is True
    assert body["ei_raw"] == {
        "FatturaElettronicaBody": {
            "DatiGenerali": {
                "DatiGeneraliDocumento": {"TipoDocumento": "TD17"},
                "DatiFattureCollegate": [{
                    "IdDocumento": "MOCK-FOREIGN-INVOICE-001",
                    "Data": "2026-02-15",
                }],
            },
        },
        "FatturaElettronicaHeader": {
            "CedentePrestatore": {
                "DatiAnagrafici": {"RegimeFiscale": "RF18"},
            },
        },
    }
    assert result["e_invoice_type"] == "TD17"


@pytest.mark.parametrize("document_type", ["TD17", "TD18", "TD19"])
def test_create_self_supplier_invoice_supports_reverse_charge_types(
    server_module, document_type
):
    server = server_module
    fake_client = _obj_response({
        "id": 5, "name": "Foreign Supplier", "ei_code": "0000000",
    })

    with patch.object(server.clients_api, "get_client", return_value=fake_client), \
         patch.object(
             server.issued_api,
             "create_issued_document",
             return_value=_obj_response({
                 "id": 100, "number": 8, "type": "self_supplier_invoice",
                 "date": "2026-05-31",
             }),
         ) as create:
        out = asyncio.run(server.call_tool("create_self_supplier_invoice", {
            "client_id": 5,
            "items": [{"name": "Reverse charge", "qty": 1, "net_price": 200,
                       "vat_rate": 22}],
            "e_invoice_type": document_type,
            "related_documents": [{
                "id_documento": "INV-2026-42",
                "date": "2026-05-20",
            }],
        }))

    assert json.loads(out[0].text)["success"] is True
    raw = create.call_args.kwargs["create_issued_document_request"]["data"]["ei_raw"]
    assert raw["FatturaElettronicaBody"]["DatiGenerali"][
        "DatiGeneraliDocumento"
    ]["TipoDocumento"] == document_type
    assert raw["FatturaElettronicaHeader"]["CedentePrestatore"][
        "DatiAnagrafici"
    ]["RegimeFiscale"] == "RF18"


def test_create_self_supplier_invoice_rejects_bad_related_date(server_module):
    server = server_module
    with patch.object(server.issued_api, "create_issued_document") as create:
        out = asyncio.run(server.call_tool("create_self_supplier_invoice", {
            "client_id": 5,
            "items": [{"name": "X", "qty": 1, "net_price": 10, "vat_rate": 22}],
            "e_invoice_type": "TD18",
            "related_documents": [{
                "id_documento": "INV-1",
                "date": "31/03/2026",
            }],
        }))
    result = json.loads(out[0].text)
    assert result["success"] is False
    assert "YYYY-MM-DD" in result["error"]
    create.assert_not_called()


def test_self_supplier_invoice_schema_requires_fiscal_xml_fields(server_module):
    tools = asyncio.run(server_module.list_tools())
    tool = next(t for t in tools if t.name == "create_self_supplier_invoice")
    schema = tool.inputSchema

    assert {"e_invoice_type", "related_documents"} <= set(schema["required"])
    assert schema["properties"]["e_invoice_type"]["enum"] == [
        "TD17", "TD18", "TD19",
    ]
    related = schema["properties"]["related_documents"]
    assert related["minItems"] == 1
    assert set(related["items"]["required"]) == {"id_documento", "date"}
    assert related["items"]["additionalProperties"] is False


@pytest.mark.parametrize(
    ("overrides", "error_fragment"),
    [
        ({"e_invoice_type": None}, "e_invoice_type è obbligatorio"),
        ({"e_invoice_type": "TD20"}, "non valido"),
        ({"related_documents": []}, "almeno una fattura"),
        ({
            "related_documents": [{
                "id_documento": "",
                "date": "2026-01-10",
            }],
        }, "id_documento"),
        ({"supplier_tax_regime": "18"}, "formato RF"),
    ],
)
def test_self_supplier_invoice_rejects_incomplete_fiscal_xml_before_api(
    server_module, overrides, error_fragment
):
    server = server_module
    arguments = {
        "client_id": 7001,
        "items": [{
            "name": "Mock cross-border service",
            "qty": 1,
            "net_price": 50,
            "vat_rate": 22,
        }],
        "e_invoice_type": "TD17",
        "related_documents": [{
            "id_documento": "MOCK-INV-9001",
            "date": "2026-01-10",
        }],
    }
    arguments.update(overrides)

    with patch.object(server.issued_api, "create_issued_document") as create:
        out = asyncio.run(server.call_tool(
            "create_self_supplier_invoice", arguments
        ))

    result = json.loads(out[0].text)
    assert result["success"] is False
    assert error_fragment in result["error"]
    create.assert_not_called()


def test_self_own_invoice_revenue_center_validation(server_module):
    """revenue_center validation still applies to self-invoices."""
    server = server_module
    own_company = _obj_response({
        "id": 42, "name": "Mia Azienda Srl", "vat_number": "IT123",
        "tax_code": "TC1", "ei_code": "ABCDEFG", "certified_email": "",
    })

    with patch.object(server.info_api, "list_cost_centers", return_value=_list_response(["CostOnly"])), \
         patch.object(server.info_api, "list_revenue_centers", return_value=_list_response(["RevenueOnly"])), \
         patch.object(server.clients_api, "get_client", return_value=own_company), \
         patch.object(server.issued_api, "create_issued_document",
                      return_value=_obj_response({"id": 1, "number": 1, "date": "2026-05-31"})):

        good = asyncio.run(server.call_tool("create_self_own_invoice", {
            "client_id": 42,
            "items": [{"name": "X", "qty": 1, "net_price": 10, "vat_rate": 22}],
            "revenue_center": "RevenueOnly",
        }))
        assert json.loads(good[0].text)["success"] is True

        bad = asyncio.run(server.call_tool("create_self_own_invoice", {
            "client_id": 42,
            "items": [{"name": "X", "qty": 1, "net_price": 10, "vat_rate": 22}],
            "revenue_center": "CostOnly",
        }))
        bad_payload = json.loads(bad[0].text)
        assert bad_payload["success"] is False
        assert "CostOnly" in bad_payload["error"]


def test_list_invoices_forwards_self_invoice_type(server_module):
    server = server_module
    with patch.object(server.issued_api, "list_issued_documents", return_value=_list_response([])) as m:
        asyncio.run(server.call_tool("list_invoices", {"year": 2026, "type": "self_own_invoice"}))
    assert m.call_args.kwargs["type"] == "self_own_invoice"


# ---------------------------------------------------------------------------
# Received self-invoice
# ---------------------------------------------------------------------------

def test_create_received_document_accepts_self_invoice(server_module):
    server = server_module
    captured = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _obj_response({"id": 55, "type": "self_invoice", "amount_gross": 122})

    with patch.object(server.received_api, "create_received_document", side_effect=_capture):
        out = asyncio.run(server.call_tool("create_received_document", {
            "supplier_name": "Fornitore Estero",
            "type": "self_invoice",
            "amount_net": 100,
            "amount_vat": 22,
        }))

    result = json.loads(out[0].text)
    assert result["success"] is True
    assert captured["create_received_document_request"]["data"]["type"] == "self_invoice"


def test_create_received_document_rejects_invalid_type(server_module):
    server = server_module
    out = asyncio.run(server.call_tool("create_received_document", {
        "supplier_name": "X",
        "type": "not_a_real_type",
        "amount_net": 10,
    }))
    result = json.loads(out[0].text)
    assert result["success"] is False
    assert "non valido" in result["error"]


def test_list_received_documents_forwards_self_invoice_type(server_module):
    server = server_module
    with patch.object(server.received_api, "list_received_documents", return_value=_list_response([])) as m:
        asyncio.run(server.call_tool("list_received_documents", {"year": 2026, "type": "self_invoice"}))
    assert m.call_args.kwargs["type"] == "self_invoice"
