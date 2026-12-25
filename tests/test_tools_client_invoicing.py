"""The client-invoicing path used by the ln-client-invoice skill.

create_invoice has to reproduce the documents LeaderNova already issues: a real
VAT code on every line, a negative credit line, a chosen language and subject, and
optionally no e-invoice flag. find_billed_cards and verify_invoice are the
read-only gates around it. No test touches the network.
"""

import asyncio
import hashlib
import importlib
import json
import sys

import pytest
from unittest.mock import MagicMock, patch


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("FIC_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("FIC_CACHE_DISABLED", raising=False)
    monkeypatch.setenv("FIC_ACCESS_TOKEN", "test_token")
    monkeypatch.setenv("FIC_COMPANY_ID", "100")
    monkeypatch.setenv("FIC_SENDER_EMAIL", "test@example.invalid")
    for mod in ("server", "cache"):
        sys.modules.pop(mod, None)
    return importlib.import_module("server")


def _obj(d):
    r = MagicMock()
    r.data = MagicMock()
    # Like the real SDK model: the amounts are attributes, absent from to_dict().
    r.data.amount_net = d.get("amount_net")
    r.data.amount_gross = d.get("amount_gross")
    r.data.to_dict.return_value = {k: v for k, v in d.items() if k not in ("amount_net", "amount_gross")}
    return r


def _call(server, name, args):
    out = asyncio.run(server.call_tool(name, args))
    return json.loads(out[0].text)


VAT_TYPES = [
    {"id": 0, "value": 22, "description": "22%"},
    {"id": 10, "value": 0, "description": "N2.1"},
]
ITEMS = [
    {"name": "Card A [S]", "description": "ClickUp: abc | 2026-10", "qty": 1, "net_price": 400, "vat_id": 10},
    {"name": "Card B [M]", "description": "ClickUp: def | 2026-10", "qty": 1, "net_price": 750, "vat_id": 10},
    {"name": "October 26 Dev+ Engineering Credit", "description": "", "qty": 1, "net_price": -750, "vat_id": 10},
]


def _create(server, args, created=None):
    captured = {}

    def _capture(**kw):
        captured.update(kw)
        return _obj(created or {"id": 9, "number": 7, "date": "2026-11-01"})

    with patch.object(server, "get_client_by_id", return_value={"name": "Tripwix", "country": "PT"}), \
         patch.object(server, "get_ei_code_for_client", return_value="XXXXXXX"), \
         patch.object(server, "fetch_vat_types", return_value=VAT_TYPES), \
         patch.object(server.issued_api, "create_issued_document", side_effect=_capture):
        return _call(server, "create_invoice", args), captured


def _create_no_vat_patch(server, args):
    captured = {}

    def _capture(**kw):
        captured.update(kw)
        return _obj({"id": 9, "number": 7, "date": "2026-11-01"})

    with patch.object(server, "get_client_by_id", return_value={"name": "Tripwix"}), \
         patch.object(server, "get_ei_code_for_client", return_value="XXXXXXX"), \
         patch.object(server.issued_api, "create_issued_document", side_effect=_capture):
        return _call(server, "create_invoice", args), captured


def _body(captured):
    return captured["create_issued_document_request"]["data"]


def test_vat_id_reaches_every_line_with_its_real_rate(server):
    res, cap = _create(server, {"client_id": 1, "items": ITEMS, "date": "2026-11-01"})
    assert res["success"] is True
    assert all(i["vat"] == {"id": 10, "value": 0} for i in _body(cap)["items_list"])


def test_unknown_vat_id_is_refused_before_anything_is_posted(server):
    bad = [{**ITEMS[0], "vat_id": 999}]
    res, cap = _create(server, {"client_id": 1, "items": bad, "date": "2026-11-01"})
    assert res["success"] is False
    assert "999" in res["error"]
    assert cap == {}


def test_vat_value_avoids_the_vat_types_lookup(server):
    items = [{**ITEMS[0], "vat_value": 0}]
    with patch.object(server, "fetch_vat_types", side_effect=AssertionError("no lookup")) as lookup:
        res, cap = _create_no_vat_patch(server, {"client_id": 1, "items": items, "date": "2026-11-01"})
    assert res["success"] is True
    assert lookup.call_count == 0
    assert _body(cap)["items_list"][0]["vat"] == {"id": 10, "value": 0}


def test_forbidden_vat_lookup_explains_itself_and_posts_nothing(server):
    forbidden = server.ApiException(status=403, reason="Forbidden")
    with patch.object(server, "fetch_vat_types", side_effect=forbidden):
        res, cap = _create_no_vat_patch(server, {"client_id": 1, "items": [ITEMS[0]], "date": "2026-11-01"})
    assert res["success"] is False
    assert "vat_value" in res["error"]
    assert cap == {}


def test_negative_credit_line_reduces_the_payment(server):
    res, cap = _create(server, {"client_id": 1, "items": ITEMS, "date": "2026-11-01"})
    body = _body(cap)
    assert body["items_list"][2]["net_price"] == -750
    assert body["payments_list"][0]["amount"] == 400
    assert res["total"] == 400


def test_vat_is_computed_on_the_summed_net_like_fic(server):
    # VAT is 22% of the 0.20 net, rounded once: 0.04, so 0.24 gross.
    items = [
        {"name": "a", "qty": 1, "net_price": 0.1, "vat_id": 0},
        {"name": "b", "qty": 1, "net_price": 0.1, "vat_id": 0},
    ]
    _, cap = _create(server, {"client_id": 1, "items": items, "date": "2026-11-01"})
    assert _body(cap)["payments_list"][0]["amount"] == 0.24


def test_invoice_that_does_not_total_positive_is_refused(server):
    items = [ITEMS[0], {**ITEMS[2], "net_price": -400}]
    res, cap = _create(server, {"client_id": 1, "items": items, "date": "2026-11-01"})
    assert res["success"] is False
    assert cap == {}


def test_language_subject_and_no_e_invoice_are_honoured(server):
    _, cap = _create(server, {
        "client_id": 1, "items": ITEMS, "date": "2026-11-01",
        "language": "en", "subject": "Service Invoice – 2026-10", "e_invoice": False,
    })
    body = _body(cap)
    assert body["language"] == {"code": "en", "name": "English"}
    assert body["subject"] == "Service Invoice – 2026-10"
    assert "e_invoice" not in body
    assert "ei_data" not in body


def test_e_invoice_stays_the_default_for_existing_callers(server):
    _, cap = _create(server, {"client_id": 1, "items": ITEMS, "date": "2026-11-01"})
    assert _body(cap)["e_invoice"] is True


def test_rate_only_lines_keep_working(server):
    items = [{"name": "a", "qty": 1, "net_price": 100, "vat_rate": 22}]
    _, cap = _create(server, {"client_id": 1, "items": items, "date": "2026-11-01"})
    body = _body(cap)
    assert body["items_list"][0]["vat"] == {"id": 0, "value": 22}
    assert body["payments_list"][0]["amount"] == 122


def test_expected_totals_that_disagree_stop_the_post(server):
    res, cap = _create(server, {
        "client_id": 1, "items": ITEMS, "date": "2026-11-01",
        "expected_net": 401, "expected_gross": 401,
    })
    assert res["success"] is False
    assert "expected_net" in res["error"]
    assert cap == {}


def test_expected_totals_that_agree_let_it_through(server):
    res, cap = _create(server, {
        "client_id": 1, "items": ITEMS, "date": "2026-11-01",
        "expected_net": 400, "expected_gross": 400,
    })
    assert res["success"] is True
    assert cap


def test_credit_note_totals_are_unchanged(server):
    captured = {}

    def _capture(**kw):
        captured.update(kw)
        return _obj({"id": 9, "number": 7})

    items = [{"name": "a", "qty": 1, "net_price": 100, "vat_rate": 22}]
    with patch.object(server, "get_client_by_id", return_value={"name": "X"}), \
         patch.object(server, "get_ei_code_for_client", return_value="0"), \
         patch.object(server.issued_api, "create_issued_document", side_effect=_capture):
        _call(server, "create_credit_note", {"client_id": 1, "items": items, "date": "2026-11-01"})
    assert _body(captured)["payments_list"][0]["amount"] == 122


# find_billed_cards --------------------------------------------------------------

def _list(docs):
    r = MagicMock()
    r.data = [MagicMock(to_dict=MagicMock(return_value=d)) for d in docs]
    r.last_page = 1
    r.per_page = 100
    r.current_page = 1
    r.total = len(docs)
    return r


def _fic(server, invoices, credit_notes=(), company_year=None):
    """Patch list + detail. `company_year` is the unfiltered year listing."""
    details = {d["id"]: d for d in [*invoices, *credit_notes]}

    def _list_docs(**kw):
        if kw.get("type") == "credit_note":
            return _list(list(credit_notes))
        if "entity.id" in (kw.get("q") or ""):
            return _list(list(invoices))
        return _list(list(company_year if company_year is not None else invoices))

    return (
        patch.object(server.issued_api, "list_issued_documents", side_effect=_list_docs),
        patch.object(server.issued_api, "get_issued_document",
                     side_effect=lambda **kw: _obj(details[kw["document_id"]])),
    )


INV = {
    "id": 1, "number": 110, "date": "2026-10-05", "type": "invoice", "locked": False,
    "items_list": [
        {"name": "Card A [S]", "description": "Parent: P | ClickUp: abc | 2026-09", "net_price": 400},
        {"name": "September 26 Dev+ Engineering Credit", "description": "", "net_price": -750},
    ],
}


def test_find_billed_cards_reports_hits_credits_and_numeration(server):
    a, b = _fic(server, [INV], company_year=[INV, {"id": 2, "number": 125, "date": "2026-11-01"}])
    with a, b:
        res = _call(server, "find_billed_cards", {
            "client_id": 5, "task_ids": ["abc", "zzz"], "invoice_date": "2026-11-02",
        })
    assert res["hits"] == [{
        "task_id": "abc", "doc_id": 1, "number": 110, "date": "2026-10-05",
        "type": "invoice", "net_price": 400,
    }]
    assert res["credit_lines"] == [{
        "name": "September 26 Dev+ Engineering Credit", "doc_id": 1, "number": 110,
        "date": "2026-10-05", "net_price": -750,
    }]
    assert res["numeration"] == {"year": 2026, "last_number": 125, "last_date": "2026-11-01"}
    assert res["documents_scanned"] == 1
    assert res["task_ids_sha256"] == hashlib.sha256("abc\nzzz".encode()).hexdigest()
    assert res["fetched_at"]


def test_find_billed_cards_takes_the_first_clickup_tag_only(server):
    # The list name is written after the id and must not shadow the join key.
    doc = {**INV, "items_list": [{"name": "x", "description": "ClickUp: abc | List: ClickUp: zzz", "net_price": 1}]}
    a, b = _fic(server, [doc])
    with a, b:
        res = _call(server, "find_billed_cards", {
            "client_id": 5, "task_ids": ["zzz"], "invoice_date": "2026-11-02",
        })
    assert res["hits"] == []


def test_find_billed_cards_sees_a_credit_note_against_a_card(server):
    cn = {"id": 3, "number": 4, "date": "2026-10-20", "type": "credit_note",
          "items_list": [{"name": "x", "description": "ClickUp: abc", "net_price": 400}]}
    a, b = _fic(server, [], credit_notes=[cn])
    with a, b:
        res = _call(server, "find_billed_cards", {
            "client_id": 5, "task_ids": ["abc"], "invoice_date": "2026-11-02",
        })
    assert res["hits"][0]["type"] == "credit_note"


def test_find_billed_cards_filters_to_the_client_on_fic(server):
    seen = []
    def _list_docs(**kw):
        seen.append(kw.get("q"))
        return _list([])
    with patch.object(server.issued_api, "list_issued_documents", side_effect=_list_docs):
        _call(server, "find_billed_cards", {"client_id": 5, "task_ids": ["a"], "invoice_date": "2026-11-02"})
    assert any("entity.id = 5" in (q or "") for q in seen)


# verify_invoice -----------------------------------------------------------------

ISSUED = {
    "id": 9, "number": 7, "year": 2026, "date": "2026-11-01", "type": "invoice",
    "entity": {"id": 1, "name": "Tripwix"},
    "language": {"code": "en"}, "subject": "S",
    "currency": {"id": "EUR"},
    "amount_net": 400, "amount_gross": 400, "e_invoice": False, "locked": False,
    "items_list": [
        {"name": i["name"], "description": i["description"], "qty": 1, "net_price": i["net_price"],
         "vat": {"id": 10, "value": 0}}
        for i in ITEMS
    ],
    "payments_list": [{"amount": 400, "status": "not_paid"}],
}
EXPECT = {
    "document_id": 9, "client_id": 1, "date": "2026-11-01", "items": ITEMS,
    "expected_net": 400, "expected_gross": 400, "language": "en", "subject": "S",
}


def _verify(server, doc, expect=EXPECT):
    with patch.object(server.issued_api, "get_issued_document", return_value=_obj(doc)):
        return _call(server, "verify_invoice", expect)


def test_verify_passes_on_an_exact_document(server):
    res = _verify(server, ISSUED)
    assert res["ok"] is True
    assert res["mismatches"] == []
    assert res["document"]["number"] == 7


@pytest.mark.parametrize("mutate,field", [
    (lambda d: d.update(amount_net=401), "amount_net"),
    (lambda d: d.update(amount_gross=488), "amount_gross"),
    (lambda d: d.update(date="2026-11-02"), "date"),
    (lambda d: d.update(entity={"id": 2, "name": "Other"}), "client_id"),
    (lambda d: d.update(type="proforma"), "type"),
    (lambda d: d.update(language={"code": "it"}), "language"),
    (lambda d: d.update(subject="Other"), "subject"),
    (lambda d: d.update(currency={"id": "USD"}), "currency"),
    (lambda d: d.update(payments_list=[{"amount": 1150}]), "payments_total"),
    (lambda d: d.update(items_list=d["items_list"][:2]), "line_count"),
])
def test_verify_names_each_document_level_mismatch(server, mutate, field):
    doc = json.loads(json.dumps(ISSUED))
    mutate(doc)
    res = _verify(server, doc)
    assert res["ok"] is False
    assert field in [m["field"] for m in res["mismatches"]]


@pytest.mark.parametrize("key,value,field", [
    ("net_price", 401, "net_price"),
    ("name", "Other", "name"),
    ("description", "ClickUp: other", "description"),
    ("qty", 2, "qty"),
    ("vat", {"id": 0, "value": 22}, "vat_id"),
])
def test_verify_names_each_line_mismatch(server, key, value, field):
    doc = json.loads(json.dumps(ISSUED))
    doc["items_list"][1][key] = value
    res = _verify(server, doc)
    assert res["ok"] is False
    m = [x for x in res["mismatches"] if x["field"] == field]
    assert m and m[0]["line"] == 2


def test_new_tools_are_listed_and_the_gates_are_read_only(server):
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert tools["find_billed_cards"].annotations.read_only_hint is True
    assert tools["verify_invoice"].annotations.read_only_hint is True
    props = tools["create_invoice"].input_schema["properties"]
    assert {"language", "subject", "e_invoice", "expected_net", "expected_gross"} <= set(props)
    manifest = {t["name"] for t in json.load(open("manifest.json"))["tools"]}
    assert {"find_billed_cards", "verify_invoice"} <= manifest
