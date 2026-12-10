"""Regressions from real chats (Oct–Nov 2026) where the FIC connector misbehaved.

- A proforma converted (or an invoice duplicated) lost its VAT code and came back at 22%.
- update_document with vat_rate failed with 403: the token cannot read /info/vat_types.
- create_invoice ignored the SDI code saved on the client (24h client cache).
- An installment could not be split into paid + open, nor re-dated, in one write.
No test touches the network.
"""

import asyncio
import importlib
import json
import sys
from unittest.mock import MagicMock, patch

import pytest
from fattureincloud_python_sdk.exceptions import ApiException


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("FIC_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("FIC_CACHE_DISABLED", raising=False)
    monkeypatch.setenv("FIC_ACCESS_TOKEN", "test_token")
    monkeypatch.setenv("FIC_COMPANY_ID", "100")
    for mod in ("server", "cache"):
        sys.modules.pop(mod, None)
    return importlib.import_module("server")


def _response(payload):
    response = MagicMock()
    response.data.to_dict.return_value = payload
    return response


def _call(server, name, args):
    out = asyncio.run(server.call_tool(name, args))
    return json.loads(out[0].text)


CLIENT = {"id": 5, "name": "HLT Management", "vat_number": "IT123", "ei_code": "KRRH6B9"}

ZERO_RATED_DOC = {
    "id": 15, "number": 15, "type": "proforma", "date": "2026-10-14",
    "entity": {"id": 5, "name": "HLT Management"},
    "visible_subject": "Acconto 60%",
    "items_list": [{"name": "Acconto", "description": "", "qty": 1, "net_price": 1000,
                    "vat": {"id": 10, "value": 0}}],
    "payments_list": [{"amount": 1000, "due_date": "2026-11-13", "status": "not_paid",
                       "payment_terms": {"days": 30, "type": "standard"}}],
}


def _created_items(create_mock):
    return create_mock.call_args.kwargs["create_issued_document_request"]["data"]["items_list"]


# --- VAT code ---------------------------------------------------------------

@pytest.mark.parametrize("tool,args", [
    ("convert_proforma_to_invoice", {"document_id": 15, "keep_proforma": True}),
    ("duplicate_invoice", {"source_document_id": 15, "new_date": "2026-11-02"}),
])
def test_copied_documents_keep_the_vat_code(server, tool, args):
    doc = dict(ZERO_RATED_DOC, type="proforma" if tool.startswith("convert") else "invoice")
    with patch.object(server.issued_api, "get_issued_document", return_value=_response(doc)), \
         patch.object(server.clients_api, "get_client", return_value=_response(CLIENT)), \
         patch.object(server.issued_api, "create_issued_document",
                      return_value=_response({"id": 99, "number": 131})) as create:
        result = _call(server, tool, args)

    assert result["success"] is True
    assert _created_items(create)[0]["vat"] == {"id": 10, "value": 0}
    assert result["total"] == 1000


def test_vat_rate_resolves_without_the_settings_scope(server):
    forbidden = ApiException(status=403, reason="Forbidden")
    pre_create = _response({"vat_types_list": [
        {"id": 0, "value": 22, "is_disabled": False},
        {"id": 7, "value": 10, "is_disabled": False},
    ]})
    doc = dict(ZERO_RATED_DOC, type="invoice", ei_status="not_sent", locked=False)
    with patch.object(server.info_api, "list_vat_types", side_effect=forbidden), \
         patch.object(server.issued_api, "get_issued_document_pre_create_info",
                      return_value=pre_create), \
         patch.object(server.issued_api, "get_issued_document", return_value=_response(doc)), \
         patch.object(server.clients_api, "get_client", return_value=_response(CLIENT)), \
         patch.object(server.issued_api, "get_existing_issued_document_totals",
                      return_value=_response({"amount_due": 1100})) as totals, \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        result = _call(server, "update_document", {
            "document_id": 15, "preview": True,
            "items": [{"name": "Acconto", "qty": 1, "net_price": 1000, "vat_rate": 10}],
        })

    assert result["success"] is True, result
    modify.assert_not_called()
    sent = totals.call_args.kwargs["get_existing_issued_document_totals_request"]["data"]
    assert sent["items_list"][0]["vat"] == {"id": 7}


# --- SDI code ---------------------------------------------------------------

def test_invoice_reads_the_sdi_code_live_not_from_a_stale_cache(server):
    server.cache.put("client_5", server.COMPANY_ID, dict(CLIENT, ei_code=""))
    with patch.object(server.clients_api, "get_client", return_value=_response(CLIENT)), \
         patch.object(server.issued_api, "create_issued_document",
                      return_value=_response({"id": 1, "number": 113})) as create:
        result = _call(server, "create_invoice", {
            "client_id": 5, "date": "2026-10-12",
            "items": [{"name": "Servizio", "qty": 1, "net_price": 100, "vat_id": 0, "vat_value": 22}],
        })

    assert result["ei_code"] == "KRRH6B9"
    entity = create.call_args.kwargs["create_issued_document_request"]["data"]["entity"]
    assert entity["ei_code"] == "KRRH6B9"


def test_create_invoice_accepts_an_explicit_sdi_code(server):
    with patch.object(server.clients_api, "get_client",
                      return_value=_response(dict(CLIENT, ei_code=""))), \
         patch.object(server.issued_api, "create_issued_document",
                      return_value=_response({"id": 1, "number": 113})) as create:
        result = _call(server, "create_invoice", {
            "client_id": 5, "ei_code": "krrh6b9",
            "items": [{"name": "Servizio", "qty": 1, "net_price": 100, "vat_id": 0, "vat_value": 22}],
        })

    assert result["ei_code"] == "KRRH6B9"
    entity = create.call_args.kwargs["create_issued_document_request"]["data"]["entity"]
    assert entity["ei_code"] == "KRRH6B9"


def test_create_invoice_refuses_a_malformed_sdi_code(server):
    with patch.object(server.clients_api, "get_client", return_value=_response(CLIENT)), \
         patch.object(server.issued_api, "create_issued_document") as create:
        result = _call(server, "create_invoice", {
            "client_id": 5, "ei_code": "KRR-6B",
            "items": [{"name": "Servizio", "qty": 1, "net_price": 100, "vat_id": 0, "vat_value": 22}],
        })

    assert result["success"] is False
    create.assert_not_called()


def test_update_client_does_not_write_back_stale_cached_fields(server):
    server.cache.put("client_5", server.COMPANY_ID, dict(CLIENT, ei_code=""))
    with patch.object(server.clients_api, "get_client", return_value=_response(CLIENT)), \
         patch.object(server.clients_api, "modify_client",
                      return_value=_response(dict(CLIENT, phone="123"))) as modify:
        _call(server, "update_client", {"client_id": 5, "phone": "123"})

    sent = modify.call_args.kwargs["modify_client_request"]["data"]
    assert sent["ei_code"] == "KRRH6B9"
    assert server.cache.get("client_5", server.COMPANY_ID) is None


# --- Installments -----------------------------------------------------------

OPEN_INSTALLMENT_DOC = {
    "id": 131, "type": "invoice",
    "payments_list": [{
        "id": 9001, "amount": 8316.33, "due_date": "2026-11-02", "status": "not_paid",
        "payment_terms": {"days": 30, "type": "standard"},
    }],
}


def _replace(server, replacements, preview=False):
    accounts = MagicMock()
    account = MagicMock()
    account.to_dict.return_value = {"id": 10, "name": "Wise"}
    accounts.data = [account]
    with patch.object(server.info_api, "list_payment_accounts", return_value=accounts), \
         patch.object(server.issued_api, "get_issued_document",
                      return_value=_response(OPEN_INSTALLMENT_DOC)), \
         patch.object(server.issued_api, "modify_issued_document") as modify:
        result = _call(server, "replace_payments", {
            "document_id": 131, "payment_id": 9001, "document_type": "issued",
            "replacements": replacements, "preview": preview,
        })
    return result, modify


def test_installment_splits_into_paid_and_open_in_one_write(server):
    result, modify = _replace(server, [
        {"amount": 6713.21, "payment_account_id": 10, "paid_date": "2026-11-02"},
        {"amount": 1603.12, "due_date": "2026-12-02"},
    ])

    assert result["success"] is True, result
    modify.assert_called_once()
    lines = modify.call_args.kwargs["modify_issued_document_request"]["data"]["payments_list"]
    assert lines[0]["status"] == "paid" and lines[0]["payment_account"] == {"id": 10}
    assert lines[1] == {
        "amount": 1603.12, "due_date": "2026-12-02", "status": "not_paid",
        "payment_terms": {"days": 30, "type": "standard"},
    }


def test_open_installment_can_be_redated(server):
    result, modify = _replace(server, [{"amount": 8316.33, "due_date": "2026-12-02"}])

    assert result["success"] is True, result
    lines = modify.call_args.kwargs["modify_issued_document_request"]["data"]["payments_list"]
    assert lines == [{
        "amount": 8316.33, "due_date": "2026-12-02", "status": "not_paid",
        "payment_terms": {"days": 30, "type": "standard"},
    }]


@pytest.mark.parametrize("half_paid", [
    {"amount": 8316.33, "paid_date": "2026-11-02"},
    {"amount": 8316.33, "payment_account_id": 10},
])
def test_a_half_settled_replacement_is_refused(server, half_paid):
    result, modify = _replace(server, [half_paid])

    assert result["success"] is False
    modify.assert_not_called()
