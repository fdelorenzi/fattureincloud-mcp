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
    fn_issued = paged_list_fn(invoices, per_page=100)

    def fn_empty(*, page, **kwargs):
        return _page([], last_page=1, total=0, current_page=page)

    import unittest.mock as m
    with m.patch.object(server.issued_api, "list_issued_documents", side_effect=fn_issued), \
         m.patch.object(server.received_api, "list_received_documents", side_effect=fn_empty):
        out = asyncio.run(server.call_tool("get_situation", {"year": 2025}))

    payload = json.loads(out[0].text)
    # 120 invoices summed across both pages, not just the first 100
    assert fn_issued.calls[:2] == [1, 2]
    assert payload["fatturato_lordo"] == pytest.approx(120 * 122)
