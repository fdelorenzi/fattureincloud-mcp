"""Ledger read tools: list_f24 (tax payments) and list_receipts (corrispettivi).

Neither FIC endpoint accepts a date/query filter, so date filtering is done
client-side after paging. These complete the ledger view alongside the cashbook.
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
        if mod in sys.modules:
            del sys.modules[mod]
    return importlib.import_module("server")


def _page(items):
    resp = MagicMock()
    data = []
    for it in items:
        m = MagicMock()
        m.to_dict.return_value = it
        data.append(m)
    resp.data = data
    resp.last_page = 1
    resp.total = len(items)
    resp.per_page = 100
    resp.current_page = 1
    return resp


def _run(server, name, args):
    return json.loads(asyncio.run(server.call_tool(name, args))[0].text)


# ------------------------------------------------------------------------ F24

def test_list_f24_filters_by_year(server_module):
    server = server_module
    f24s = [
        {"id": 1, "due_date": "2026-06-16", "amount": 1200.0, "status": "F24Status.paid",
         "description": "IVA maggio", "payment_account": {"id": 11, "name": "Bank IT"}},
        {"id": 2, "due_date": "2025-06-16", "amount": 900.0, "status": "waiting",
         "description": "IVA 2025"},
    ]
    with patch.object(server.taxes_api, "list_f24", return_value=_page(f24s)):
        result = _run(server, "list_f24", {"year": 2026})
    assert result["count"] == 1
    row = result["f24"][0]
    assert row["id"] == 1
    assert row["amount"] == 1200.0
    assert row["status"] == "paid"            # enum repr normalized
    assert row["payment_account"] == {"id": 11, "name": "Bank IT"}


def test_list_f24_filters_by_month(server_module):
    server = server_module
    f24s = [
        {"id": 1, "due_date": "2026-06-16", "amount": 100.0},
        {"id": 2, "due_date": "2026-07-16", "amount": 200.0},
    ]
    with patch.object(server.taxes_api, "list_f24", return_value=_page(f24s)):
        result = _run(server, "list_f24", {"year": 2026, "month": 7})
    assert result["count"] == 1
    assert result["f24"][0]["id"] == 2


def test_list_f24_no_filter_returns_all(server_module):
    server = server_module
    f24s = [{"id": 1, "due_date": "2026-06-16", "amount": 100.0},
            {"id": 2, "due_date": "2025-01-16", "amount": 200.0}]
    with patch.object(server.taxes_api, "list_f24", return_value=_page(f24s)):
        result = _run(server, "list_f24", {})
    assert result["count"] == 2


# -------------------------------------------------------------------- Receipts

def test_list_receipts_filters_by_month(server_module):
    server = server_module
    receipts = [
        {"id": 1, "date": "2026-03-05", "number": 1, "numeration": "",
         "type": "sales_receipt", "amount_net": 10.0, "amount_vat": 2.2,
         "amount_gross": 12.2, "description": "Scontrino",
         "payment_account": {"id": 12, "name": "Cassa"}},
        {"id": 2, "date": "2026-04-05", "number": 2, "amount_gross": 5.0},
    ]
    with patch.object(server.receipts_api, "list_receipts", return_value=_page(receipts)):
        result = _run(server, "list_receipts", {"year": 2026, "month": 3})
    assert result["count"] == 1
    row = result["receipts"][0]
    assert row["id"] == 1
    assert row["amount_gross"] == 12.2
    assert row["payment_account"] == {"id": 12, "name": "Cassa"}


def test_in_period_rejects_partial_and_invalid_dates(server_module):
    server = server_module
    # a day-level filter must not accept a month-only string
    assert server._in_period("2026-03", 2026, 3) is False
    assert server._in_period("2026/03/05", 2026, 3) is False   # wrong separator
    assert server._in_period("2026-13-05", 2026, 13) is False  # invalid month
    assert server._in_period("2026-02-30", 2026, 2) is False   # invalid day
    assert server._in_period("2026-03-05", 2026, 3) is True
    assert server._in_period("", 2026, 3) is False
    # no filter → everything passes regardless of shape
    assert server._in_period("2026-03") is True
    assert server._in_period(None) is True


def test_list_receipts_filters_by_year(server_module):
    server = server_module
    receipts = [
        {"id": 1, "date": "2026-03-05", "amount_gross": 12.2},
        {"id": 2, "date": "2025-04-05", "amount_gross": 5.0},
    ]
    with patch.object(server.receipts_api, "list_receipts", return_value=_page(receipts)):
        result = _run(server, "list_receipts", {"year": 2026})
    assert result["count"] == 1
    assert result["receipts"][0]["id"] == 1
