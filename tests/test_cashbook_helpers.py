"""Unit tests for the pure Cashbook (Prima Nota) payload helper.

Direction integrity is money-critical: `type=in` must book to amount_in /
payment_account_in and `type=out` to amount_out / payment_account_out, with the
opposite pair absent. A bug here books money the wrong way, so the helper is tested
in isolation before any tool wiring.
"""
import importlib
import sys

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


def test_in_direction_books_to_amount_in(server_module):
    data = server_module._build_cashbook_data(
        kind="cashbook", var_date="2026-03-01", description="Interessi attivi",
        entry_type="in", amount=100.0, account_id=10,
    )
    assert data["date"] == "2026-03-01"
    assert data["kind"] == "cashbook"
    assert data["type"] == "in"
    assert data["amount_in"] == 100.0
    assert data["payment_account_in"] == {"id": 10}
    # opposite pair MUST be absent — never book an "in" against the out leg
    assert "amount_out" not in data
    assert "payment_account_out" not in data


def test_out_direction_books_to_amount_out(server_module):
    data = server_module._build_cashbook_data(
        kind="cashbook", var_date="2026-03-01", description="Commissioni banca",
        entry_type="out", amount=12.5, account_id=11,
    )
    assert data["type"] == "out"
    assert data["amount_out"] == 12.5
    assert data["payment_account_out"] == {"id": 11}
    assert "amount_in" not in data
    assert "payment_account_in" not in data


def test_amount_is_rounded_to_two_decimals(server_module):
    data = server_module._build_cashbook_data(
        kind="cashbook", var_date="2026-03-01", description="x",
        entry_type="in", amount=10.005, account_id=10,
    )
    assert data["amount_in"] == 10.0 or data["amount_in"] == 10.01  # banker's rounding tolerant
    # a clearly-rounding value must be exact to 2 dp
    data2 = server_module._build_cashbook_data(
        kind="cashbook", var_date="2026-03-01", description="x",
        entry_type="in", amount=33.333, account_id=10,
    )
    assert data2["amount_in"] == 33.33


def test_entity_name_included_when_provided(server_module):
    data = server_module._build_cashbook_data(
        kind="cashbook", var_date="2026-03-01", description="x",
        entry_type="out", amount=5, account_id=11, entity_name="Acme Srl",
    )
    assert data["entity_name"] == "Acme Srl"


def test_entity_name_omitted_when_absent(server_module):
    data = server_module._build_cashbook_data(
        kind="cashbook", var_date="2026-03-01", description="x",
        entry_type="out", amount=5, account_id=11,
    )
    assert "entity_name" not in data


def test_non_numeric_amount_raises_valueerror(server_module):
    # None / non-numeric must surface as ValueError (the handlers catch ValueError and
    # return clean JSON) — not a raw TypeError that escapes to a traceback response.
    for bad in (None, "abc", "", object()):
        with pytest.raises(ValueError):
            server_module._build_cashbook_data(
                kind="cashbook", var_date="2026-03-01", description="x",
                entry_type="in", amount=bad, account_id=10,
            )


def test_invalid_direction_raises(server_module):
    with pytest.raises(ValueError):
        server_module._build_cashbook_data(
            kind="cashbook", var_date="2026-03-01", description="x",
            entry_type="sideways", amount=5, account_id=11,
        )


def test_non_positive_amount_raises(server_module):
    with pytest.raises(ValueError):
        server_module._build_cashbook_data(
            kind="cashbook", var_date="2026-03-01", description="x",
            entry_type="in", amount=0, account_id=10,
        )
    with pytest.raises(ValueError):
        server_module._build_cashbook_data(
            kind="cashbook", var_date="2026-03-01", description="x",
            entry_type="out", amount=-5, account_id=10,
        )
