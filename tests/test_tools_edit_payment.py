"""Tests for editing an already registered payment.

FIC replaces ``payments_list`` wholesale: editing one payment must preserve every
installment and must never call ``register_payment`` or add another line.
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
        sys.modules.pop(mod, None)
    return importlib.import_module("server")


def _doc_response(doc):
    response = MagicMock()
    response.data = MagicMock()
    response.data.to_dict.return_value = doc
    return response


def _reads(doc, captured, request_key):
    """GET side effect: the document as stored after the last captured modify."""
    def _get(**_):
        sent = (captured.get(request_key) or {}).get("data") or {}
        return _doc_response({**doc, **({"payments_list": sent["payments_list"]} if "payments_list" in sent else {})})
    return _get


def _run(server, arguments):
    output = asyncio.run(server.call_tool("edit_payment", arguments))
    return json.loads(output[0].text)


RECEIVED_DOC = {
    "id": 4242,
    "type": "expense",
    "payments_list": [
        {
            "id": 9001,
            "amount": 123.45,
            "due_date": "2099-01-31",
            "paid_date": "2099-02-03",
            "status": "paid",
            "payment_terms": {"days": 0, "type": "standard"},
            "payment_account": {"id": 7001, "name": "Mock payment account"},
        },
        {
            "id": 9002,
            "amount": 67.89,
            "due_date": "2099-03-01",
            "status": "not_paid",
        },
    ],
}


def test_changes_existing_paid_date_without_creating_a_payment(server_module):
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(RECEIVED_DOC)

    with patch.object(
        server.received_api, "get_received_document",
        side_effect=_reads(RECEIVED_DOC, captured, "modify_received_document_request"),
    ), patch.object(
        server.received_api, "modify_received_document", side_effect=_modify
    ) as modify:
        result = _run(server, {
            "document_id": 4242,
            "payment_id": 9001,
            "paid_date": "2099-02-25",
        })

    assert result["success"] is True
    assert result["changed_count"] == 1
    modify.assert_called_once()
    lines = captured["modify_received_document_request"]["data"]["payments_list"]
    assert len(lines) == 2
    by_id = {line["id"]: line for line in lines}
    assert by_id[9001]["paid_date"] == "2099-02-25"
    assert by_id[9001]["amount"] == 123.45
    assert by_id[9001]["payment_account"]["id"] == 7001
    assert by_id[9002]["status"] == "not_paid"


@pytest.mark.parametrize("arguments", [
    {"document_id": 4242, "payment_id": 9001},
])
def test_requires_at_least_one_change(server_module, arguments):
    server = server_module
    with patch.object(server.received_api, "get_received_document") as get_document, \
         patch.object(server.received_api, "modify_received_document") as modify:
        result = _run(server, arguments)

    assert result["success"] is False
    get_document.assert_not_called()
    modify.assert_not_called()


def test_rejects_non_iso_date_before_reading_or_writing(server_module):
    server = server_module
    arguments = {
        "document_id": 4242,
        "payment_id": 9001,
        "paid_date": "25-02-2099",
    }
    with patch.object(server.received_api, "get_received_document") as get_document, \
         patch.object(server.received_api, "modify_received_document") as modify:
        result = _run(server, arguments)

    assert result["success"] is False
    get_document.assert_not_called()
    modify.assert_not_called()


def test_preview_reports_change_without_writing(server_module):
    server = server_module
    with patch.object(
        server.received_api, "get_received_document", return_value=_doc_response(RECEIVED_DOC)
    ), patch.object(server.received_api, "modify_received_document") as modify:
        result = _run(server, {
            "document_id": 4242,
            "payment_id": 9001,
            "paid_date": "2099-02-25",
            "preview": True,
        })

    assert result["success"] is True
    assert result["preview"] is True
    assert result["changed"] == [{
        "payment_id": 9001,
        "amount": 123.45,
        "from_paid_date": "2099-02-03",
        "to_paid_date": "2099-02-25",
    }]
    modify.assert_not_called()


def test_unpaid_installment_is_never_redated(server_module):
    server = server_module
    with patch.object(
        server.received_api, "get_received_document", return_value=_doc_response(RECEIVED_DOC)
    ), patch.object(server.received_api, "modify_received_document") as modify:
        result = _run(server, {
            "document_id": 4242,
            "payment_id": 9002,
            "paid_date": "2099-02-25",
        })

    assert result["success"] is False
    assert result["changed_count"] == 0
    modify.assert_not_called()


def test_issued_document_uses_issued_endpoint_and_preserves_e_invoice_data(server_module):
    server = server_module
    issued_doc = {
        "id": 4343,
        "type": "invoice",
        "payments_list": [{
            "id": 9101,
            "amount": 222.22,
            "due_date": "2099-04-01",
            "paid_date": "2099-04-02",
            "status": "paid",
            "ei_raw": {"mock": "metadata"},
            "payment_account": {"id": 7101, "name": "Mock issued account"},
        }],
    }
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(issued_doc)

    with patch.object(
        server.issued_api, "get_issued_document",
        side_effect=_reads(issued_doc, captured, "modify_issued_document_request"),
    ), patch.object(
        server.issued_api, "modify_issued_document", side_effect=_modify
    ), patch.object(server.received_api, "modify_received_document") as modify_received:
        result = _run(server, {
            "document_id": 4343,
            "document_type": "issued",
            "payment_id": 9101,
            "paid_date": "2099-04-20",
        })

    assert result["success"] is True
    modify_received.assert_not_called()
    line = captured["modify_issued_document_request"]["data"]["payments_list"][0]
    assert line["paid_date"] == "2099-04-20"
    assert line["ei_raw"] == {"mock": "metadata"}


def test_received_payment_can_change_account_and_date_together(server_module):
    server = server_module
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(RECEIVED_DOC)

    mock_accounts = [
        {"id": 7001, "name": "Mock source account"},
        {"id": 7002, "name": "Mock target account"},
    ]
    account_response = MagicMock()
    account_response.data = []
    for account in mock_accounts:
        item = MagicMock()
        item.to_dict.return_value = account
        account_response.data.append(item)

    with patch.object(
        server.info_api, "list_payment_accounts", return_value=account_response
    ), patch.object(
        server.received_api, "get_received_document",
        side_effect=_reads(RECEIVED_DOC, captured, "modify_received_document_request"),
    ), patch.object(
        server.received_api, "modify_received_document", side_effect=_modify
    ):
        result = _run(server, {
            "document_id": 4242,
            "payment_id": 9001,
            "paid_date": "2099-02-25",
            "payment_account_id": 7002,
        })

    assert result["success"] is True
    assert result["changed"][0]["from_payment_account_id"] == 7001
    assert result["changed"][0]["to_payment_account_id"] == 7002
    line = captured["modify_received_document_request"]["data"]["payments_list"][0]
    assert line["paid_date"] == "2099-02-25"
    assert line["payment_account"] == {"id": 7002}


def test_issued_payment_can_change_only_account(server_module):
    server = server_module
    issued_doc = {
        "id": 4343,
        "type": "invoice",
        "payments_list": [{
            "id": 9101,
            "amount": 222.22,
            "due_date": "2099-04-01",
            "paid_date": "2099-04-02",
            "status": "paid",
            "payment_account": {"id": 7101, "name": "Mock source account"},
        }],
    }
    account_response = MagicMock()
    target = MagicMock()
    target.to_dict.return_value = {"id": 7102, "name": "Mock target account"}
    account_response.data = [target]
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(issued_doc)

    with patch.object(
        server.info_api, "list_payment_accounts", return_value=account_response
    ), patch.object(
        server.issued_api, "get_issued_document",
        side_effect=_reads(issued_doc, captured, "modify_issued_document_request"),
    ), patch.object(
        server.issued_api, "modify_issued_document", side_effect=_modify
    ):
        result = _run(server, {
            "document_id": 4343,
            "document_type": "issued",
            "payment_id": 9101,
            "payment_account_id": 7102,
        })

    assert result["success"] is True
    line = captured["modify_issued_document_request"]["data"]["payments_list"][0]
    assert line["paid_date"] == "2099-04-02"
    assert line["payment_account"] == {"id": 7102}


@pytest.mark.parametrize("target_status", ["not_paid", "reversed"])
def test_issued_paid_payment_can_change_status_and_clears_settlement_fields(
    server_module, target_status
):
    server = server_module
    issued_doc = {
        "id": 4343,
        "type": "self_supplier_invoice",
        "number": 69,
        "numeration": "/AF",
        "payments_list": [{
            "id": 9101,
            "amount": 222.22,
            "due_date": "2099-04-01",
            "paid_date": "2099-04-02",
            "status": "paid",
            "payment_account": {"id": 7101, "name": "Mock issued account"},
            "ei_raw": {"mock": "metadata"},
        }],
    }
    captured = {}

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(issued_doc)

    with patch.object(
        server.issued_api, "get_issued_document",
        side_effect=_reads(issued_doc, captured, "modify_issued_document_request"),
    ), patch.object(
        server.issued_api, "modify_issued_document", side_effect=_modify
    ):
        result = _run(server, {
            "document_id": 4343,
            "document_type": "issued",
            "payment_id": 9101,
            "status": target_status,
        })

    assert result["success"] is True
    assert result["changed"] == [{
        "payment_id": 9101,
        "amount": 222.22,
        "from_status": "paid",
        "to_status": target_status,
        "cleared_paid_date": "2099-04-02",
        "cleared_payment_account_id": 7101,
    }]
    sent = captured["modify_issued_document_request"]["data"]
    # FIC 422s an issued-document modify without the current number.
    assert (sent["number"], sent["numeration"]) == (69, "/AF")
    line = sent["payments_list"][0]
    assert line["status"] == target_status
    assert "paid_date" not in line
    assert "payment_account" not in line
    assert line["ei_raw"] == {"mock": "metadata"}


def _received_store(server, *, ignore_status=False):
    state = {"id": 4242, "type": "expense", "payments_list": [{
        "id": 9001, "amount": 2885.99, "due_date": "2026-01-16", "paid_date": "2026-01-16",
        "status": "paid", "payment_account": {"id": 1}}]}

    def _modify(**kwargs):
        if not ignore_status:
            state["payments_list"] = kwargs["modify_received_document_request"]["data"]["payments_list"]
        return _obj(dict(state))

    def _obj(d):
        resp = MagicMock()
        resp.data.to_dict.return_value = d
        return resp

    return (patch.object(server.received_api, "get_received_document", side_effect=lambda **_: _obj(dict(state))),
            patch.object(server.received_api, "modify_received_document", side_effect=_modify))


def test_received_payment_can_be_reversed(server_module):
    get, modify = _received_store(server_module)
    with get, modify:
        result = _run(server_module, {"document_id": 4242, "payment_id": 9001, "status": "reversed"})
    assert result["success"] is True, result


def test_received_reversed_fails_if_fic_does_not_keep_it(server_module):
    get, modify = _received_store(server_module, ignore_status=True)
    with get, modify:
        result = _run(server_module, {"document_id": 4242, "payment_id": 9001, "status": "reversed"})
    assert result["success"] is False
    assert "risulta paid invece di reversed" in result["error"]
    assert result["changed"][0]["payment_id"] == 9001


def test_reversed_preview_warns_that_credit_note_is_separate(server_module):
    server = server_module
    issued_doc = {
        "id": 4343,
        "type": "invoice",
        "payments_list": [{
            "id": 9101,
            "amount": 222.22,
            "due_date": "2099-04-01",
            "paid_date": "2099-04-02",
            "status": "paid",
            "payment_account": {"id": 7101},
        }],
    }
    with patch.object(
        server.issued_api, "get_issued_document", return_value=_doc_response(issued_doc)
    ), patch.object(server.issued_api, "modify_issued_document") as modify:
        result = _run(server, {
            "document_id": 4343,
            "document_type": "issued",
            "payment_id": 9101,
            "status": "reversed",
            "preview": True,
        })

    assert result["success"] is True
    assert "nota di credito" in result["note"]
    assert "separatamente" in result["note"]
    modify.assert_not_called()


def test_unpaid_payment_can_be_marked_paid_with_date_and_account(server_module):
    server = server_module
    captured = {}
    account_response = MagicMock()
    account = MagicMock()
    account.to_dict.return_value = {"id": 7001, "name": "Mock payment account"}
    account_response.data = [account]

    def _modify(**kwargs):
        captured.update(kwargs)
        return _doc_response(RECEIVED_DOC)

    with patch.object(
        server.info_api, "list_payment_accounts", return_value=account_response
    ), patch.object(
        server.received_api, "get_received_document",
        side_effect=_reads(RECEIVED_DOC, captured, "modify_received_document_request"),
    ), patch.object(
        server.received_api, "modify_received_document", side_effect=_modify
    ):
        result = _run(server, {
            "document_id": 4242,
            "payment_id": 9002,
            "status": "paid",
            "paid_date": "2099-03-02",
            "payment_account_id": 7001,
        })

    assert result["success"] is True
    line = {
        item["id"]: item
        for item in captured["modify_received_document_request"]["data"]["payments_list"]
    }[9002]
    assert line["status"] == "paid"
    assert line["paid_date"] == "2099-03-02"
    assert line["payment_account"] == {"id": 7001}


@pytest.mark.parametrize("arguments,error_part", [
    (
        {"status": "paid", "paid_date": "2099-03-02"},
        "payment_account_id",
    ),
    (
        {"status": "not_paid", "paid_date": "2099-03-02"},
        "non accetta",
    ),
    (
        {"status": "unknown"},
        "status",
    ),
])
def test_rejects_incoherent_status_arguments_before_api_calls(
    server_module, arguments, error_part
):
    server = server_module
    payload = {"document_id": 4242, "payment_id": 9002, **arguments}
    with patch.object(server.info_api, "list_payment_accounts") as accounts, \
         patch.object(
             server.received_api,
             "get_received_document",
             return_value=_doc_response(RECEIVED_DOC),
         ) as get_document:
        result = _run(server, payload)

    assert result["success"] is False
    assert error_part in result["error"]
    accounts.assert_not_called()
    if arguments["status"] == "paid":
        get_document.assert_called_once()
    else:
        get_document.assert_not_called()


def test_single_installment_is_picked_without_payment_id(server_module):
    get, modify = _received_store(server_module)
    with get, modify:
        result = _run(server_module, {"document_id": 4242, "status": "reversed"})
    assert result["success"] is True, result
    assert result["changed"][0]["payment_id"] == 9001


def test_payment_id_required_with_several_installments(server_module):
    doc = {"id": 4242, "type": "expense", "payments_list": [{"id": 1, "amount": 1}, {"id": 2, "amount": 1}]}
    with patch.object(server_module.received_api, "get_received_document", return_value=_doc_response(doc)), \
         patch.object(server_module.received_api, "modify_received_document") as modify:
        result = _run(server_module, {"document_id": 4242, "status": "reversed"})
    assert result["success"] is False and "2 rate" in result["error"]
    modify.assert_not_called()
