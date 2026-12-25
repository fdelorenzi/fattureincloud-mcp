"""Tests for self-invoice (autofattura) support.

Covers the two issued self-invoice write tools (`create_self_own_invoice`,
`create_self_supplier_invoice`), the received `self_invoice` type, and that the
list tools forward the self-invoice `type` to the SDK.
"""

import asyncio
import contextlib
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


def _pre_create(payload, status=200):
    """Raw pre-create response, as returned by the SDK's *_without_preload_content."""
    raw = MagicMock()
    raw.status = status
    raw.data = json.dumps({"data": payload}).encode()
    return raw


@pytest.fixture(autouse=True)
def _no_named_series(server_module):
    """By default FIC reports no numbering series, so creation is not blocked."""
    with patch.object(server_module.issued_api, "get_issued_document_pre_create_info_without_preload_content",
                      return_value=_pre_create({"numerations": {}})):
        yield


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
    schema = tool.input_schema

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


# ---------------------------------------------------------------------------
# Self-supplier invoice against the supplier registry
# ---------------------------------------------------------------------------

_SUPPLIER_ARGS = {
    "items": [{"name": "Servizi esteri", "qty": 1, "net_price": 100, "vat_rate": 22}],
    "e_invoice_type": "TD17",
    "related_documents": [{"id_documento": "INV-9", "date": "2026-02-15"}],
}


def test_create_self_supplier_invoice_accepts_supplier_id(server_module):
    """Foreign suppliers live in the supplier registry, not among clients: the
    entity is built from suppliers_api and carries the supplier's id and fiscal
    data; the client registry is never touched."""
    server = server_module
    captured = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _obj_response({"id": 101, "number": 9, "type": "self_supplier_invoice", "date": "2026-05-31"})

    supplier = _obj_response({
        "id": 77, "name": "Foreign Ltd", "type": "company", "vat_number": "GB123456789",
        "tax_code": "", "address_street": "1 High St", "address_city": "London",
        "address_postal_code": "EC1", "country": "Regno Unito", "country_iso": "GB",
    })

    with patch.object(server.suppliers_api, "get_supplier", return_value=supplier) as get_sup, \
         patch.object(server.clients_api, "get_client") as get_client, \
         patch.object(server.issued_api, "create_issued_document", side_effect=_capture):
        out = asyncio.run(server.call_tool("create_self_supplier_invoice",
                                           {"supplier_id": 77, **_SUPPLIER_ARGS}))

    result = json.loads(out[0].text)
    assert result["success"] is True, result
    assert result["client"] == "Foreign Ltd"
    get_sup.assert_called_once_with(company_id=100, supplier_id=77)
    get_client.assert_not_called()
    entity = captured["create_issued_document_request"]["data"]["entity"]
    assert entity["id"] == 77
    assert entity["name"] == "Foreign Ltd"
    assert entity["vat_number"] == "GB123456789"
    assert entity["country"] == "Regno Unito"
    assert entity["country_iso"] == "GB"
    assert entity["type"] == "company"
    assert "ei_code" not in entity  # suppliers have no SDI code; never fabricate one


@pytest.mark.parametrize("args, fragment", [
    ({}, "supplier_id"),
    ({"client_id": 5, "supplier_id": 77}, "non entrambi"),
])
def test_create_self_supplier_invoice_needs_exactly_one_counterparty(server_module, args, fragment):
    server = server_module
    with patch.object(server.issued_api, "create_issued_document") as create:
        out = asyncio.run(server.call_tool("create_self_supplier_invoice", {**args, **_SUPPLIER_ARGS}))
    result = json.loads(out[0].text)
    assert result["success"] is False
    assert fragment in result["error"]
    create.assert_not_called()


def test_create_self_supplier_invoice_unknown_supplier(server_module):
    server = server_module
    from fattureincloud_python_sdk.exceptions import ApiException
    with patch.object(server.suppliers_api, "get_supplier", side_effect=ApiException(status=404)), \
         patch.object(server.issued_api, "create_issued_document") as create:
        out = asyncio.run(server.call_tool("create_self_supplier_invoice",
                                           {"supplier_id": 404, **_SUPPLIER_ARGS}))
    result = json.loads(out[0].text)
    assert result["success"] is False
    assert "404" in result["error"]
    create.assert_not_called()


# ---------------------------------------------------------------------------
# Numbering series (numeration) and number
# ---------------------------------------------------------------------------

def _capture_create(captured):
    def _capture(**kwargs):
        captured.update(kwargs)
        return _obj_response({"id": 102, "number": 69, "type": "self_supplier_invoice", "date": "2026-05-31"})
    return _capture


def _supplier():
    return _obj_response({"id": 77, "name": "Foreign Ltd", "type": "company", "vat_number": "GB1",
                          "country": "Regno Unito", "country_iso": "GB"})


def test_create_self_supplier_invoice_forwards_numeration_and_number(server_module):
    server = server_module
    captured = {}
    with patch.object(server.suppliers_api, "get_supplier", return_value=_supplier()), \
         patch.object(server.issued_api, "create_issued_document", side_effect=_capture_create(captured)):
        out = asyncio.run(server.call_tool("create_self_supplier_invoice", {
            "supplier_id": 77, "numeration": "/AF", "number": 69, "date": "2026-05-31", **_SUPPLIER_ARGS}))
    assert json.loads(out[0].text)["success"] is True
    body = captured["create_issued_document_request"]["data"]
    assert body["numeration"] == "/AF"
    assert body["number"] == 69


def test_create_self_supplier_invoice_refuses_ambiguous_series(server_module):
    """Reported: FIC put the autofattura in the default series as n. 1 instead of
    n. 69 of the series used so far. With named series in use for the year and no
    numeration given, nothing is created and the series are listed."""
    server = server_module
    info = _pre_create({"numerations": {"2026": {"": 2, "/AF": 69}}, "dn_numerations": []})
    with patch.object(server.issued_api, "get_issued_document_pre_create_info_without_preload_content",
                      return_value=info) as pre, \
         patch.object(server.suppliers_api, "get_supplier", return_value=_supplier()), \
         patch.object(server.issued_api, "create_issued_document") as create:
        out = asyncio.run(server.call_tool("create_self_supplier_invoice", {
            "supplier_id": 77, "date": "2026-05-31", **_SUPPLIER_ARGS}))
    result = json.loads(out[0].text)
    assert result["success"] is False
    assert "numeration" in result["error"]
    assert result["series"] == {"": 2, "/AF": 69}
    pre.assert_called_once_with(company_id=100, type="self_supplier_invoice")
    create.assert_not_called()


def test_create_self_supplier_invoice_default_series_only_needs_no_choice(server_module):
    server = server_module
    captured = {}
    info = _pre_create({"numerations": {"2026": {"": 5}}})
    with patch.object(server.issued_api, "get_issued_document_pre_create_info_without_preload_content",
                      return_value=info), \
         patch.object(server.suppliers_api, "get_supplier", return_value=_supplier()), \
         patch.object(server.issued_api, "create_issued_document", side_effect=_capture_create(captured)):
        out = asyncio.run(server.call_tool("create_self_supplier_invoice", {
            "supplier_id": 77, "date": "2026-05-31", **_SUPPLIER_ARGS}))
    assert json.loads(out[0].text)["success"] is True
    assert "numeration" not in captured["create_issued_document_request"]["data"]


def test_update_document_sets_number_and_numeration(server_module):
    """A draft autofattura created in the wrong series can be renumbered."""
    server = server_module
    orig = {
        "id": 500, "number": 1, "numeration": "", "type": "self_supplier_invoice", "date": "2026-05-31",
        "entity": {"id": 77, "name": "Foreign Ltd"},
        "items_list": [{"name": "Servizi", "qty": 1, "net_price": 100, "vat": {"id": 1, "value": 22}}],
        "payments_list": [{"amount": 122, "due_date": "2026-06-30", "status": "not_paid",
                           "payment_terms": {"days": 30, "type": "standard"}}],
        "ei_status": "not_sent", "locked": False,
    }
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _obj_response({**orig, "number": 69, "numeration": "/AF"})

    with patch.object(server.issued_api, "get_issued_document", return_value=_obj_response(orig)), \
         patch.object(server.clients_api, "get_client") as get_client, \
         patch.object(server.issued_api, "modify_issued_document", side_effect=_modify):
        out = asyncio.run(server.call_tool("update_document", {
            "document_id": 500, "number": 69, "numeration": "/AF"}))
    result = json.loads(out[0].text)
    assert result["success"] is True, result
    assert result["number"] == 69
    body = captured["modify_issued_document_request"]["data"]
    # The counterparty is a supplier: its id must not be looked up among clients.
    get_client.assert_not_called()
    assert body["entity"] == orig["entity"]
    assert body["number"] == 69
    assert body["numeration"] == "/AF"


def test_create_self_supplier_invoice_tolerates_fic_empty_lists(server_module):
    """Reported: FIC answers dn_numerations: [] (and numerations: [] when empty),
    which the SDK's pre-create model rejects with a ValidationError. The series
    check reads the raw JSON, so creation goes ahead."""
    server = server_module
    captured = {}
    info = _pre_create({"numerations": [], "dn_numerations": []})
    with patch.object(server.issued_api, "get_issued_document_pre_create_info_without_preload_content",
                      return_value=info), \
         patch.object(server.suppliers_api, "get_supplier", return_value=_supplier()), \
         patch.object(server.issued_api, "create_issued_document", side_effect=_capture_create(captured)):
        out = asyncio.run(server.call_tool("create_self_supplier_invoice", {
            "supplier_id": 77, "date": "2026-10-01", **_SUPPLIER_ARGS}))
    assert json.loads(out[0].text)["success"] is True
    assert captured


def test_create_self_supplier_invoice_series_lookup_http_error(server_module):
    server = server_module
    with patch.object(server.issued_api, "get_issued_document_pre_create_info_without_preload_content",
                      return_value=_pre_create({}, status=403)), \
         patch.object(server.issued_api, "create_issued_document") as create:
        out = asyncio.run(server.call_tool("create_self_supplier_invoice", {
            "supplier_id": 77, "date": "2026-10-01", **_SUPPLIER_ARGS}))
    result = json.loads(out[0].text)
    assert result["success"] is False and "403" in result["error"]
    create.assert_not_called()


def _create_self(server, **extra):
    captured = {}
    with patch.object(server.suppliers_api, "get_supplier", return_value=_supplier()), \
         patch.object(server.issued_api, "create_issued_document", side_effect=_capture_create(captured)):
        out = asyncio.run(server.call_tool("create_self_supplier_invoice", {
            "supplier_id": 77, "numeration": "/AF", "date": "2026-05-31", **_SUPPLIER_ARGS, **extra}))
    assert json.loads(out[0].text)["success"] is True, out[0].text
    return captured["create_issued_document_request"]["data"]


def test_create_self_supplier_invoice_sets_reversed_installment_and_detections(server_module):
    body = _create_self(server_module, payment_status="reversed", debt_vat_detect=False,
                        revenue_detect=True)
    assert body["payments_list"][0]["status"] == "reversed"
    assert body["extra_data"] == {"debt_vat_detect": False, "revenue_detect": True}


def test_create_self_supplier_invoice_records_vat_not_revenue_by_default(server_module):
    """FIC: the autofattura records only the VAT due, else the dashboard counts it as revenue."""
    body = _create_self(server_module)
    assert body["payments_list"][0]["status"] == "not_paid"
    assert body["extra_data"] == {"debt_vat_detect": True, "revenue_detect": False}


def test_create_self_supplier_invoice_installment_matches_fic_rounding(server_module):
    """FIC sums VAT per rate; summing it line by line can be a cent off (0.30 vs 0.31)."""
    items = [{"name": "A", "qty": 1, "net_price": 0.01, "vat_rate": 22},
             {"name": "B", "qty": 1, "net_price": 0.24, "vat_rate": 22}]
    body = _create_self(server_module, items=items)
    assert body["payments_list"][0]["amount"] == 0.31


def test_get_invoice_exposes_installment_id_and_debt_vat(server_module):
    server = server_module
    doc = {"id": 500, "number": 69, "type": "self_supplier_invoice", "date": "2026-05-31",
           "entity": {"id": 77, "name": "Foreign Ltd"}, "items_list": [],
           "payments_list": [{"id": 9001, "amount": 122, "due_date": "2026-06-30",
                              "status": "not_paid"}],
           "extra_data": {"debt_vat_detect": False}}
    with patch.object(server.issued_api, "get_issued_document", return_value=_obj_response(doc)):
        out = asyncio.run(server.call_tool("get_invoice", {"document_id": 500}))
    result = json.loads(out[0].text)
    assert result["payments"][0]["id"] == 9001
    assert result["debt_vat_detect"] is False


def test_update_document_sets_debt_vat_detect(server_module):
    server = server_module
    orig = {
        "id": 500, "number": 69, "numeration": "/AF", "type": "self_supplier_invoice",
        "date": "2026-05-31", "entity": {"id": 77, "name": "Foreign Ltd"},
        "items_list": [{"name": "Servizi", "qty": 1, "net_price": 100, "vat": {"id": 1, "value": 22}}],
        "payments_list": [{"id": 9001, "amount": 122, "due_date": "2026-06-30", "status": "reversed"}],
        "extra_data": {"ts_communication": False},
        "ei_status": "not_sent", "locked": False,
    }
    with _fake_fic(server, orig) as captured:
        out = asyncio.run(server.call_tool("update_document", {
            "document_id": 500, "debt_vat_detect": True}))
    assert json.loads(out[0].text)["success"] is True, out[0].text
    body = captured[0]
    # Only a Rilevazioni flag: lines and payments are not resent, the type is.
    assert body == {"extra_data": {"ts_communication": False, "debt_vat_detect": True},
                    "number": 69, "numeration": "/AF", "type": "self_supplier_invoice"}


@contextlib.contextmanager
def _fake_fic(server, doc, *, keep_flags=True, type_after=None):
    """FIC stand-in: reads return the stored document, modifies merge into it.

    Yields the list of modify bodies sent."""
    state, sent = dict(doc), []

    def _modify(**kwargs):
        data = kwargs["modify_issued_document_request"]["data"]
        sent.append(data)
        state.update({k: v for k, v in data.items() if keep_flags or k != "extra_data"})
        if type_after:
            state["type"] = type_after
        return _obj_response(dict(state))

    with patch.object(server.issued_api, "get_issued_document", side_effect=lambda **_: _obj_response(dict(state))), \
         patch.object(server.issued_api, "modify_issued_document", side_effect=_modify):
        yield sent


def _sent_self_invoice():
    return {
        "id": 600, "number": 12, "numeration": "/AF", "type": "self_supplier_invoice",
        "date": "2026-12-09", "entity": {"id": 77, "name": "Foreign Ltd"},
        "items_list": [{"name": "Servizi", "qty": 1, "net_price": 100, "vat": {"id": 1, "value": 22}}],
        "payments_list": [{"id": 9002, "amount": 122, "due_date": "2027-01-08", "status": "reversed"}],
        "extra_data": {"ts_communication": False, "debt_vat_detect": True, "revenue_detect": True},
        "ei_status": "sent", "locked": False,
    }


def test_update_document_changes_only_detections_even_after_sdi(server_module):
    server = server_module
    doc = {**_sent_self_invoice(), "e_invoice": True, "ei_raw": {"FatturaElettronicaBody": {"DatiGenerali": {
        "DatiGeneraliDocumento": {"TipoDocumento": "TD17"}}}}}
    with _fake_fic(server, doc) as sent:
        out = asyncio.run(server.call_tool("update_document", {
            "document_id": 600, "revenue_detect": False}))
    result = json.loads(out[0].text)
    assert result["success"] is True, result
    assert result["before"]["revenue_detect"] is True and result["after"]["revenue_detect"] is False
    assert sent == [{
        "extra_data": {"ts_communication": False, "debt_vat_detect": True, "revenue_detect": False},
        "number": 12, "numeration": "/AF", "type": "self_supplier_invoice"}]


def test_modify_body_keeps_type_through_the_sdk(server_module):
    """The SDK model defaults type to invoice: an autofattura became an invoice."""
    from fattureincloud_python_sdk.models.modify_issued_document_request import ModifyIssuedDocumentRequest
    body = server_module._keep_number({"extra_data": {"revenue_detect": False}}, _sent_self_invoice())
    wire = ModifyIssuedDocumentRequest.from_dict({"data": body}).to_dict()["data"]
    assert str(getattr(wire["type"], "value", wire["type"])) == "self_supplier_invoice"


def test_update_document_fails_if_fic_changes_the_type(server_module):
    with _fake_fic(server_module, _sent_self_invoice(), type_after="invoice"):
        out = asyncio.run(server_module.call_tool("update_document", {
            "document_id": 600, "revenue_detect": False}))
    assert "ora è di tipo invoice invece di self_supplier_invoice" in out[0].text


def test_update_document_fails_if_fic_ignores_the_flag(server_module):
    with _fake_fic(server_module, _sent_self_invoice(), keep_flags=False):
        out = asyncio.run(server_module.call_tool("update_document", {
            "document_id": 600, "revenue_detect": False}))
    result = json.loads(out[0].text)
    assert result["success"] is False and "non ha salvato" in result["error"]


def test_payment_edit_keeps_self_invoice_type(server_module):
    doc = _sent_self_invoice()
    with _fake_fic(server_module, doc) as sent:
        asyncio.run(server_module.call_tool("edit_payment", {
            "document_id": 600, "document_type": "issued", "payment_id": 9002, "status": "not_paid"}))
    assert sent and all(body["type"] == "self_supplier_invoice" for body in sent)


def test_update_document_detections_preview_writes_nothing(server_module):
    server = server_module
    with patch.object(server.issued_api, "get_issued_document", return_value=_obj_response(_sent_self_invoice())), \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        out = asyncio.run(server.call_tool("update_document", {
            "document_id": 600, "revenue_detect": False, "preview": True}))
    assert json.loads(out[0].text)["after"]["revenue_detect"] is False
    modify.assert_not_called()


def test_update_document_other_fields_still_refused_after_sdi(server_module):
    server = server_module
    with patch.object(server.issued_api, "get_issued_document", return_value=_obj_response(_sent_self_invoice())), \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        out = asyncio.run(server.call_tool("update_document", {
            "document_id": 600, "revenue_detect": False, "visible_subject": "x"}))
    assert json.loads(out[0].text)["success"] is False
    modify.assert_not_called()


def test_string_booleans_are_coerced(server_module):
    """Some clients send "false" for a boolean: it must reach the tool as False."""
    server = server_module
    with patch.object(server.issued_api, "get_issued_document", return_value=_obj_response(_sent_self_invoice())), \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        out = asyncio.run(server.validated_call_tool("update_document", {
            "document_id": 600, "revenue_detect": "false", "preview": "true"}))
    assert json.loads(out[0].text)["after"]["revenue_detect"] is False
    modify.assert_not_called()
    bad = asyncio.run(server.validated_call_tool("update_document", {"document_id": 600, "revenue_detect": "no"}))
    assert bad.is_error and "not of type 'boolean'" in bad.content[0].text


def test_received_payment_edit_keeps_self_invoice_type(server_module):
    """The SDK defaults a received document's type to expense on every modify."""
    server = server_module
    state = {"id": 700, "type": "self_invoice", "date": "2026-12-09",
             "payments_list": [{"id": 9100, "amount": 122, "due_date": "2026-12-09",
                                "status": "paid", "paid_date": "2026-12-09",
                                "payment_account": {"id": 5}}]}
    sent = []

    def _modify(**kwargs):
        data = kwargs["modify_received_document_request"]["data"]
        sent.append(data)
        state["type"] = getattr(data.get("type"), "value", data.get("type")) or "expense"
        return _obj_response(dict(state))

    with patch.object(server.received_api, "get_received_document", side_effect=lambda **_: _obj_response(dict(state))), \
         patch.object(server.received_api, "modify_received_document", side_effect=_modify):
        out = asyncio.run(server.call_tool("edit_payment", {
            "document_id": 700, "document_type": "received", "payment_id": 9100, "status": "not_paid"}))
    assert sent and sent[0]["type"] == "self_invoice", out[0].text
    assert state["type"] == "self_invoice"


def test_sent_document_keeps_type_but_not_einvoice_fields(server_module):
    doc = {**_sent_self_invoice(), "e_invoice": True, "ei_raw": {"x": 1}}
    body = server_module._keep_number({"payments_list": []}, doc)
    assert body["type"] == "self_supplier_invoice"
    assert "ei_raw" not in body and "e_invoice" not in body


def test_failed_read_back_says_the_write_happened(server_module):
    from fattureincloud_python_sdk.exceptions import ApiException
    server = server_module
    calls = {"n": 0}

    def _get(**_):
        calls["n"] += 1
        if calls["n"] > 1:
            raise ApiException(status=500)
        return _obj_response(_sent_self_invoice())

    with patch.object(server.issued_api, "get_issued_document", side_effect=_get), \
         patch.object(server.issued_api, "modify_issued_document", return_value=_obj_response({})):
        out = asyncio.run(server.call_tool("update_document", {"document_id": 600, "revenue_detect": False}))
    assert "SCRITTA" in out[0].text and "NON ripetere" in out[0].text
