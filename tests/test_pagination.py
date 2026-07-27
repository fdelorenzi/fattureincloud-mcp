"""Tests for FIC list pagination.

FIC v2 paginates every list endpoint (1-based pages) and returns `last_page` /
`total` in the body. The bug these tests guard against: reading only the first
page silently truncated results (e.g. self_supplier_invoice 2025 -> 91 of 187
records) with nothing flagging the response as incomplete.

Covers `fetch_all_pages` directly plus its use in the `list_invoices`,
`list_received_documents`, `list_clients` and `get_situation` tools.
"""

import asyncio
import importlib
import json
import sys

import pytest
from unittest.mock import MagicMock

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


def _doc(**fields):
    """A model object whose to_dict() returns the given fields."""
    obj = MagicMock()
    obj.to_dict.return_value = dict(fields)
    return obj


def _page(items, *, last_page, total, current_page):
    resp = MagicMock()
    resp.data = list(items)
    resp.last_page = last_page
    resp.total = total
    resp.per_page = 100
    resp.current_page = current_page
    return resp


def paged_list_fn(all_items, *, per_page=100):
    """Build a fake FIC list endpoint that serves `all_items` across pages.

    Records every page number it is asked for so tests can assert the caller
    walks pages 1-based and stops at last_page (no off-by-one, no extra calls)."""
    import math

    total = len(all_items)
    last_page = max(1, math.ceil(total / per_page))
    calls = []

    def _fn(*, page, **kwargs):
        calls.append(page)
        start = (page - 1) * per_page
        chunk = all_items[start:start + per_page]
        return _page(chunk, last_page=last_page, total=total, current_page=page)

    _fn.calls = calls
    _fn.last_page = last_page
    return _fn


# ---------------------------------------------------------------------------
# fetch_all_pages unit behaviour
# ---------------------------------------------------------------------------

def test_fetch_all_pages_concatenates_every_page(server_module):
    server = server_module
    items = [_doc(id=i) for i in range(187)]  # 2 pages at per_page=100
    fn = paged_list_fn(items, per_page=100)

    result, meta = server.fetch_all_pages(fn, per_page=100)

    assert len(result) == 187
    assert meta["total"] == 187
    assert meta["returned_count"] == 187
    assert meta["last_page"] == 2
    assert meta["truncated"] is False
    # 1-based pages, exactly last_page calls, no duplicates / off-by-one
    assert fn.calls == [1, 2]


def test_fetch_all_pages_single_page(server_module):
    server = server_module
    items = [_doc(id=i) for i in range(5)]
    fn = paged_list_fn(items, per_page=100)

    result, meta = server.fetch_all_pages(fn, per_page=100)

    assert len(result) == 5
    assert meta["last_page"] == 1
    assert meta["truncated"] is False
    assert fn.calls == [1]  # never asks for page 2 when last_page == 1


def test_fetch_all_pages_empty(server_module):
    server = server_module
    fn = paged_list_fn([], per_page=100)

    result, meta = server.fetch_all_pages(fn, per_page=100)

    assert result == []
    assert meta["total"] == 0
    assert meta["returned_count"] == 0
    assert meta["truncated"] is False
    assert fn.calls == [1]


def test_fetch_all_pages_coerces_noninteger_last_page(server_module):
    """A missing / None / non-int last_page must not break the range() math —
    it degrades to a single page rather than raising."""
    server = server_module

    def fn(*, page, **kwargs):
        resp = MagicMock()
        resp.data = [_doc(id=1)]
        resp.last_page = None      # e.g. endpoint omitted pagination metadata
        resp.total = None
        return resp

    result, meta = server.fetch_all_pages(fn, per_page=100)
    assert len(result) == 1
    assert meta["last_page"] == 1
    assert meta["total"] == 1
    assert meta["truncated"] is False


def test_fetch_all_pages_retries_on_rate_limit(server_module, monkeypatch):
    """A 429 is retried with backoff (we don't actually sleep in the test)."""
    server = server_module
    monkeypatch.setattr(server.time, "sleep", lambda *_: None)

    calls = {"n": 0}

    def fn(*, page, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ApiException(status=429)
        return _page([_doc(id=1)], last_page=1, total=1, current_page=1)

    result, meta = server.fetch_all_pages(fn, per_page=100)
    assert len(result) == 1
    assert calls["n"] == 2  # failed once, succeeded on retry


def test_fetch_all_pages_reraises_after_max_retries(server_module, monkeypatch):
    server = server_module
    monkeypatch.setattr(server.time, "sleep", lambda *_: None)

    def fn(*, page, **kwargs):
        raise ApiException(status=429)

    with pytest.raises(ApiException):
        server.fetch_all_pages(fn, per_page=100)


def test_fetch_all_pages_does_not_retry_non_429(server_module, monkeypatch):
    """Non-rate-limit API errors propagate immediately (no pointless retries)."""
    server = server_module
    monkeypatch.setattr(server.time, "sleep", lambda *_: None)
    calls = {"n": 0}

    def fn(*, page, **kwargs):
        calls["n"] += 1
        raise ApiException(status=400)

    with pytest.raises(ApiException):
        server.fetch_all_pages(fn, per_page=100)
    assert calls["n"] == 1


def test_fetch_all_pages_flags_truncation_at_cap(server_module, monkeypatch):
    """When last_page exceeds the safety cap, surface truncated=True instead of
    pretending the partial list is complete."""
    server = server_module
    monkeypatch.setattr(server, "MAX_LIST_PAGES", 3)
    items = [_doc(id=i) for i in range(500)]  # 5 pages at per_page=100
    fn = paged_list_fn(items, per_page=100)

    result, meta = server.fetch_all_pages(fn, per_page=100)

    assert meta["last_page"] == 5
    assert meta["truncated"] is True
    # only walked up to the cap, never beyond
    assert fn.calls == [1, 2, 3]
    assert len(result) == 300


# ---------------------------------------------------------------------------
# Tool-level: full set is returned and metadata exposed
# ---------------------------------------------------------------------------

def test_list_invoices_returns_all_pages_with_metadata(server_module):
    server = server_module
    items = [
        _doc(id=i, number=i, date="2025-07-01", entity={"name": "C"},
             subject="", visible_subject="")
        for i in range(187)
    ]
    fn = paged_list_fn(items, per_page=100)

    import unittest.mock as m
    with m.patch.object(server.issued_api, "list_issued_documents", side_effect=fn):
        out = asyncio.run(server.call_tool(
            "list_invoices", {"year": 2025, "type": "self_supplier_invoice"}))

    payload = json.loads(out[0].text)
    assert payload["count"] == 187          # the regression: 187, not 91
    assert payload["total"] == 187
    assert payload["returned_count"] == 187
    assert payload["last_page"] == 2
    assert payload["truncated"] is False
    assert len(payload["invoices"]) == 187
    assert fn.calls == [1, 2]


def test_list_received_documents_returns_all_pages(server_module):
    server = server_module
    items = [
        _doc(id=i, number=f"F-{i}", date="2025-08-01",
             entity={"name": "S"}, description="", amount_gross=10)
        for i in range(150)
    ]
    fn = paged_list_fn(items, per_page=100)

    import unittest.mock as m
    with m.patch.object(server.received_api, "list_received_documents", side_effect=fn):
        out = asyncio.run(server.call_tool(
            "list_received_documents", {"year": 2025, "type": "self_supplier_invoice"}))

    payload = json.loads(out[0].text)
    assert payload["count"] == 150
    assert payload["total"] == 150
    assert len(payload["documents"]) == 150
    assert fn.calls == [1, 2]


def test_list_clients_returns_all_pages(server_module):
    server = server_module
    items = [_doc(id=i, name=f"Client {i}", vat_number="", tax_code="", email="")
             for i in range(250)]
    fn = paged_list_fn(items, per_page=100)

    import unittest.mock as m
    with m.patch.object(server.clients_api, "list_clients", side_effect=fn):
        out = asyncio.run(server.call_tool("list_clients", {}))

    payload = json.loads(out[0].text)
    assert payload["count"] == 250
    assert payload["total"] == 250
    assert len(payload["clients"]) == 250
    assert fn.calls == [1, 2, 3]


def test_get_situation_sums_across_all_pages(server_module):
    """Financial totals must aggregate every page, not just the first — a
    page-1-only read silently understates revenue."""
    server = server_module
    invoices = [
        _doc(id=i, number=i, entity={"name": "C"},
             payments_list=[{"amount": 122, "status": "paid"}])
        for i in range(120)  # 2 pages
    ]
    invoice_pages = paged_list_fn(invoices, per_page=100)
    invoice_calls = []

    def fn_issued(*, page, type, **kwargs):
        # get_situation queries invoices and credit_notes separately; only the
        # invoice query returns data, so credit notes don't pollute the total.
        if type == "invoice":
            invoice_calls.append(page)
            return invoice_pages(page=page, type=type, **kwargs)
        return _page([], last_page=1, total=0, current_page=page)

    def fn_empty(*, page, **kwargs):
        return _page([], last_page=1, total=0, current_page=page)

    import unittest.mock as m
    with m.patch.object(server.issued_api, "list_issued_documents", side_effect=fn_issued), \
         m.patch.object(server.received_api, "list_received_documents", side_effect=fn_empty):
        out = asyncio.run(server.call_tool("get_situation", {"year": 2025}))

    payload = json.loads(out[0].text)
    # 120 invoices summed across both pages, not just the first 100
    assert invoice_calls == [1, 2]
    assert payload["fatturato_lordo"] == pytest.approx(120 * 122)
    assert payload["note_credito"] == 0  # credit-note query was distinct and empty
    assert "truncated" not in payload


def test_get_situation_normalizes_sdk_payment_enums_and_sums_open_installments(
    server_module,
):
    """SDK enum members must count exactly like their lowercase API values."""
    from fattureincloud_python_sdk.models.issued_document_status import (
        IssuedDocumentStatus,
    )

    server = server_module
    invoices = [
        _doc(
            id=1,
            number=1,
            entity={"name": "Synthetic Client A"},
            payments_list=[
                {"amount": 800, "status": IssuedDocumentStatus.PAID},
                {"amount": 200, "status": IssuedDocumentStatus.NOT_PAID,
                 "due_date": "2026-08-01"},
            ],
        ),
        _doc(
            id=2,
            number=2,
            entity={"name": "Synthetic Client B"},
            payments_list=[{"amount": 500, "status": "paid"}],
        ),
    ]

    def fn_issued(*, page, type, **kwargs):
        docs = invoices if type == "invoice" else []
        return _page(docs, last_page=1, total=len(docs), current_page=page)

    def fn_empty(*, page, **kwargs):
        return _page([], last_page=1, total=0, current_page=page)

    import unittest.mock as m
    with m.patch.object(server.issued_api, "list_issued_documents", side_effect=fn_issued), \
         m.patch.object(server.received_api, "list_received_documents", side_effect=fn_empty):
        out = asyncio.run(server.call_tool("get_situation", {"year": 2026}))

    payload = json.loads(out[0].text)
    assert payload["incassato"] == 1300
    assert payload["da_incassare"] == 200
    assert payload["prossime_scadenze"] == [{
        "number": 1,
        "client": "Synthetic Client A",
        "amount": 200,
        "due_date": "2026-08-01",
    }]


def test_get_situation_exposes_paid_and_open_supplier_balances(server_module):
    server = server_module
    received = [
        _doc(
            id=10,
            entity={"name": "Supplier A"},
            amount_gross=1000,
            payments_list=[
                {"amount": 400, "status": "paid"},
                {"amount": 600, "status": "not_paid", "due_date": "2026-09-01"},
            ],
        ),
        _doc(
            id=11,
            entity={"name": "Supplier without schedule"},
            amount_gross=250,
            payments_list=[],
            next_due_date="2026-10-01",
        ),
    ]

    def fn_issued(*, page, **kwargs):
        return _page([], last_page=1, total=0, current_page=page)

    def fn_received(*, page, **kwargs):
        return _page(received, last_page=1, total=2, current_page=page)

    import unittest.mock as m
    with m.patch.object(server.issued_api, "list_issued_documents", side_effect=fn_issued), \
         m.patch.object(server.received_api, "list_received_documents",
                        side_effect=fn_received):
        out = asyncio.run(server.call_tool("get_situation", {"year": 2026}))

    payload = json.loads(out[0].text)
    assert payload["costi_totali"] == 1250
    assert payload["pagato_fornitori"] == 400
    assert payload["da_pagare"] == 850
    assert len(payload["prossime_scadenze_fornitori"]) == 2


def test_get_situation_customer_credit_includes_open_proformas_not_revenue(
    server_module,
):
    server = server_module
    invoice = _doc(
        id=1, number=1, entity={"name": "Client"},
        payments_list=[{"amount": 1000, "status": "paid"}],
    )
    proforma = _doc(
        id=2, number=9, entity={"name": "Client"},
        payments_list=[{
            "amount": 250,
            "status": "not_paid",
            "due_date": "2026-09-30",
        }],
    )

    def fn_issued(*, page, type, **kwargs):
        docs = {"invoice": [invoice], "proforma": [proforma]}.get(type, [])
        return _page(docs, last_page=1, total=len(docs), current_page=page)

    def fn_empty(*, page, **kwargs):
        return _page([], last_page=1, total=0, current_page=page)

    import unittest.mock as m
    with m.patch.object(server.issued_api, "list_issued_documents", side_effect=fn_issued), \
         m.patch.object(server.received_api, "list_received_documents", side_effect=fn_empty):
        out = asyncio.run(server.call_tool("get_situation", {"year": 2026}))

    payload = json.loads(out[0].text)
    assert payload["fatturato_netto"] == 1000
    assert payload["incassato"] == 1000
    assert payload["crediti_verso_clienti"] == 250
    assert payload["da_incassare"] == 250
    assert payload["prossime_scadenze"][0]["document_type"] == "proforma"


def test_get_situation_flags_truncation(server_module, monkeypatch):
    """If a list exceeds the page cap, get_situation must warn that its totals
    understate reality instead of looking complete."""
    server = server_module
    monkeypatch.setattr(server, "MAX_LIST_PAGES", 2)
    invoices = [
        _doc(id=i, number=i, entity={"name": "C"},
             payments_list=[{"amount": 100, "status": "paid"}])
        for i in range(500)  # 5 pages > cap of 2
    ]
    invoice_pages = paged_list_fn(invoices, per_page=100)

    def fn_issued(*, page, type, **kwargs):
        if type == "invoice":
            return invoice_pages(page=page, type=type, **kwargs)
        return _page([], last_page=1, total=0, current_page=page)

    def fn_empty(*, page, **kwargs):
        return _page([], last_page=1, total=0, current_page=page)

    import unittest.mock as m
    with m.patch.object(server.issued_api, "list_issued_documents", side_effect=fn_issued), \
         m.patch.object(server.received_api, "list_received_documents", side_effect=fn_empty):
        out = asyncio.run(server.call_tool("get_situation", {"year": 2025}))

    payload = json.loads(out[0].text)
    assert payload["truncated"] is True
    assert "parziale" in payload["warning"].lower()


def test_check_numeration_flags_truncation(server_module, monkeypatch):
    server = server_module
    monkeypatch.setattr(server, "MAX_LIST_PAGES", 2)
    invoices = [_doc(id=i, number=i + 1) for i in range(500)]  # 5 pages > cap
    fn = paged_list_fn(invoices, per_page=100)

    import unittest.mock as m
    with m.patch.object(server.issued_api, "list_issued_documents", side_effect=fn):
        out = asyncio.run(server.call_tool("check_numeration", {"year": 2025}))

    payload = json.loads(out[0].text)
    assert payload["truncated"] is True


def test_list_invoices_february_query_respects_leap_year(server_module):
    """February's upper-bound date must reflect the actual month length, not a
    hardcoded 29 (which produces an invalid 2025-02-29 in non-leap years)."""
    server = server_module
    captured = {}

    def fn(*, page, q, **kwargs):
        captured["q"] = q
        return _page([], last_page=1, total=0, current_page=page)

    import unittest.mock as m
    with m.patch.object(server.issued_api, "list_issued_documents", side_effect=fn):
        asyncio.run(server.call_tool("list_invoices", {"year": 2025, "month": 2}))
    assert "2025-02-28" in captured["q"]   # 2025 is not a leap year
    assert "2025-02-29" not in captured["q"]

    with m.patch.object(server.issued_api, "list_issued_documents", side_effect=fn):
        asyncio.run(server.call_tool("list_invoices", {"year": 2024, "month": 2}))
    assert "2024-02-29" in captured["q"]   # 2024 is a leap year
