#!/usr/bin/env python3
"""Fatture in Cloud MCP Server - v2.0.0

MCP Server per integrare Fatture in Cloud con Claude AI.
Permette di gestire fatture elettroniche italiane tramite conversazione.

Author: Mediaform s.c.r.l. (https://media-form.it)
License: MIT
"""

import calendar
import json
import os
import time
import traceback
from datetime import datetime, timedelta
from enum import Enum

import fattureincloud_python_sdk as fic
from fattureincloud_python_sdk.exceptions import ApiException
from fattureincloud_python_sdk.api.issued_documents_api import IssuedDocumentsApi
from fattureincloud_python_sdk.api.issued_e_invoices_api import IssuedEInvoicesApi
from fattureincloud_python_sdk.api.received_documents_api import ReceivedDocumentsApi
from fattureincloud_python_sdk.api.clients_api import ClientsApi
from fattureincloud_python_sdk.api.companies_api import CompaniesApi
from fattureincloud_python_sdk.api.info_api import InfoApi
from fattureincloud_python_sdk.api.cashbook_api import CashbookApi
from fattureincloud_python_sdk.api.suppliers_api import SuppliersApi
from fattureincloud_python_sdk.api.taxes_api import TaxesApi
from fattureincloud_python_sdk.api.receipts_api import ReceiptsApi

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent, ToolAnnotations

import cache


def _ann(read_only=False, destructive=False, idempotent=False, open_world=True):
    """Shorthand for MCP tool annotations. openWorld defaults to True since
    every tool talks to the FattureInCloud API."""
    return ToolAnnotations(
        readOnlyHint=read_only,
        destructiveHint=destructive,
        idempotentHint=idempotent,
        openWorldHint=open_world,
    )

ACCESS_TOKEN = os.getenv("FIC_ACCESS_TOKEN", "")
COMPANY_ID = int(os.getenv("FIC_COMPANY_ID", "0"))
SENDER_EMAIL = os.getenv("FIC_SENDER_EMAIL", "")

configuration = fic.Configuration()
configuration.access_token = ACCESS_TOKEN
api_client = fic.ApiClient(configuration)

issued_api = IssuedDocumentsApi(api_client)
einvoice_api = IssuedEInvoicesApi(api_client)
received_api = ReceivedDocumentsApi(api_client)
clients_api = ClientsApi(api_client)
companies_api = CompaniesApi(api_client)
info_api = InfoApi(api_client)
cashbook_api = CashbookApi(api_client)
suppliers_api = SuppliersApi(api_client)
taxes_api = TaxesApi(api_client)
receipts_api = ReceiptsApi(api_client)

app = Server("fattureincloud")


def get_total_from_doc(d):
    payments = d.get('payments_list', [])
    if payments:
        return sum(p.get('amount', 0) for p in payments)
    items = d.get('items_list', [])
    return sum((i.get('qty', 0) * i.get('gross_price', 0)) for i in items)


def get_client_by_id(client_id, *, company_id=None):
    if company_id is None:
        company_id = COMPANY_ID
    resource = f"client_{client_id}"
    hit = cache.get(resource, company_id, ttl=timedelta(hours=24))
    if hit is not None:
        return hit
    try:
        response = clients_api.get_client(company_id=company_id, client_id=client_id)
        data = response.data.to_dict()
        cache.put(resource, company_id, data)
        return data
    except:
        return None


def get_ei_code_for_client(client_id, *, company_id=None):
    if company_id is None:
        company_id = COMPANY_ID
    try:
        client = get_client_by_id(client_id, company_id=company_id)
        if client:
            ei_code = (client.get('ei_code') or '').strip()
            if ei_code:
                return ei_code
            pec = (client.get('certified_email') or '').strip()
            if pec:
                return '0000000'
        return '0000000'
    except:
        return '0000000'


@cache.cached("cost_centers", ttl=timedelta(hours=24))
def fetch_cost_centers(*, company_id):
    """Cost centers (FIC `/info/cost_centers`). Used to validate `cost_center`
    on received documents only."""
    try:
        response = info_api.list_cost_centers(company_id=company_id)
        return list(response.data or [])
    except Exception:
        return []


@cache.cached("revenue_centers", ttl=timedelta(hours=24))
def fetch_revenue_centers(*, company_id):
    """Revenue centers (FIC `/info/revenue_centers`). Used to validate
    `revenue_center` on issued documents only.

    FIC keeps cost and revenue centers as two separate registries; the
    `list_cost_centers` MCP tool returns their union (matching the
    'Analisi centri c/r' view in the FIC UI), but mutation validation
    has to use the type-specific list to match how the FIC API itself
    accepts/rejects values."""
    try:
        response = info_api.list_revenue_centers(company_id=company_id)
        return list(response.data or [])
    except Exception:
        return []


@cache.cached("payment_accounts", ttl=timedelta(hours=24))
def fetch_payment_accounts(*, company_id):
    """Payment accounts (FIC `/info/payment_accounts`) — bank / cash / virtual legs
    such as a Wise EUR/USD/GBP account. Used to discover and validate
    `payment_account_id` when registering a payment on a document."""
    try:
        response = info_api.list_payment_accounts(company_id=company_id)
        return [pa.to_dict() for pa in (response.data or [])]
    except Exception:
        return []


def _normalize_status(value):
    """Return the lowercase API token (e.g. 'cashbook', 'not_paid') for an enum
    member or string produced by ``to_dict()``.

    ``to_dict()`` keeps str-mixin SDK enums as their member, not their value. On
    Python 3.11+ ``str(CashbookEntryKind.CASHBOOK)`` is ``'CashbookEntryKind.CASHBOOK'``
    — the UPPERCASE *member name*, not the ``'cashbook'`` value — so the old
    ``str(value).split('.')[-1]`` returned 'CASHBOOK'/'IN'/'PAID' and silently broke
    every case-sensitive guard and filter (kind/type/status). Read ``.value`` for enum
    members; fall back to the dotted-string split for plain strings (e.g. received-doc
    statuses that already arrive as 'not_paid')."""
    if isinstance(value, Enum):
        return str(value.value)
    return str(value or "").split(".")[-1]


def _build_cashbook_data(*, kind, var_date, description, entry_type, amount,
                         account_id, entity_name=None, document=None):
    """Build the ``data`` payload for a Cashbook (Prima Nota) entry.

    Direction is money-critical and encoded solely by ``entry_type``:
    ``in`` books to ``amount_in`` + ``payment_account_in``; ``out`` books to
    ``amount_out`` + ``payment_account_out``. The opposite pair is always omitted
    so a movement can never be recorded in both directions. Amounts are positive
    and rounded to 2 decimals. Raises ``ValueError`` on an invalid ``entry_type``
    or a non-positive amount. The ``date`` key uses the FIC JSON alias of the
    model's ``var_date`` field."""
    if entry_type not in ("in", "out"):
        raise ValueError(f"entry_type deve essere 'in' o 'out' (ricevuto: {entry_type})")
    try:
        amt = round(float(amount), 2)
    except (TypeError, ValueError):
        raise ValueError(f"amount non numerico (ricevuto: {amount!r})")
    if amt <= 0:
        raise ValueError(f"amount deve essere positivo (ricevuto: {amount})")
    data = {
        "kind": kind,
        "date": var_date,
        "description": description,
        "type": entry_type,
    }
    if entity_name:
        data["entity_name"] = entity_name
    if document:
        data["document"] = document
    if entry_type == "in":
        data["amount_in"] = amt
        data["payment_account_in"] = {"id": account_id}
    else:
        data["amount_out"] = amt
        data["payment_account_out"] = {"id": account_id}
    return data


def _account_ref(pa):
    """Compact {id, name} for a payment-account dict on a cashbook entry (or None)."""
    if isinstance(pa, dict) and pa.get("id") is not None:
        ref = {"id": pa["id"]}
        if pa.get("name"):
            ref["name"] = pa["name"]
        return ref
    return None


def _normalize_cashbook_entry(d):
    """Flatten a Cashbook entry `to_dict()` into a stable, compact shape.

    `kind`/`type` may arrive as enum reprs (e.g. 'CashbookEntryKind.cashbook') and
    the payment-account / document legs as nested dicts — normalise all of them."""
    doc = d.get("document")
    document = None
    if isinstance(doc, dict) and doc.get("id") is not None:
        document = {"id": doc.get("id"), "type": _normalize_status(doc.get("type")) or None}
    return {
        "id": d.get("id"),
        "date": str(d.get("date", "")),
        "description": d.get("description"),
        "kind": _normalize_status(d.get("kind")) or None,
        "type": _normalize_status(d.get("type")) or None,
        "entity_name": d.get("entity_name"),
        "amount_in": d.get("amount_in"),
        "amount_out": d.get("amount_out"),
        "account_in": _account_ref(d.get("payment_account_in")),
        "account_out": _account_ref(d.get("payment_account_out")),
        "document": document,
    }


def _in_period(date_str, year=None, month=None):
    """True if an ISO ``YYYY-MM-DD`` date falls in the given year (and month, if set).

    With no filter both None) everything passes. When a filter is active a
    missing/malformed date is excluded rather than silently kept."""
    if year is None and month is None:
        return True
    # Parse a real calendar date (rejects partials like "2026-03", invalid months/days
    # like "2026-13-05"/"2026-02-30", and wrong separators) rather than slicing blindly.
    try:
        d = datetime.strptime(str(date_str or "")[:10], "%Y-%m-%d")
    except ValueError:
        return False
    if year is not None and d.year != year:
        return False
    if month is not None and d.month != month:
        return False
    return True


def _settle_payments(orig_payments, paid_date, account_id, amount=None):
    """Rebuild a document's payments_list, flipping open installments to paid.

    The FIC modify endpoint replaces the entire payments array, so every existing
    line is resent with its `id` preserved (omitting one would delete it); only the
    targeted open lines are switched to paid with `paid_date` + `payment_account`.

    With `amount` set, only the single open installment matching that amount is
    settled; otherwise every open (not_paid) line is. Returns
    ``(payments_list, settled_count, settled_amount, error)``."""
    lines = []
    open_indices = []
    for idx, p in enumerate(orig_payments):
        status = _normalize_status(p.get("status")) or "not_paid"
        line = {
            "amount": p.get("amount", 0),
            "due_date": str(p.get("due_date", ""))[:10],
            "status": status,
        }
        if p.get("id"):
            line["id"] = p["id"]
        pt = p.get("payment_terms")
        if isinstance(pt, dict):
            line["payment_terms"] = {"days": pt.get("days", 0), "type": pt.get("type", "standard")}
        if status == "paid":
            # preserve an already-settled line exactly as-is
            if p.get("paid_date"):
                line["paid_date"] = str(p["paid_date"])[:10]
            pa = p.get("payment_account")
            if isinstance(pa, dict) and pa.get("id"):
                line["payment_account"] = {"id": pa["id"]}
        else:
            open_indices.append(idx)
        lines.append(line)

    if not open_indices:
        return lines, 0, 0.0, None  # already fully paid — nothing to do

    if amount is not None:
        targets = [i for i in open_indices if round(lines[i]["amount"], 2) == round(amount, 2)]
        if not targets:
            opens = [lines[i]["amount"] for i in open_indices]
            return None, 0, 0.0, (
                f"Nessuna rata aperta con importo {amount}. Rate aperte: {opens}"
            )
        to_settle = targets[:1]
    else:
        to_settle = open_indices

    settled_amount = 0.0
    for i in to_settle:
        lines[i]["status"] = "paid"
        lines[i]["paid_date"] = paid_date
        lines[i]["payment_account"] = {"id": account_id}
        settled_amount += lines[i]["amount"]

    return lines, len(to_settle), round(settled_amount, 2), None


def _repoint_payments(orig_payments, *, to_account_id, from_account_id=None, payment_id=None):
    """Rebuild a document's payments_list, swapping `payment_account` on the targeted
    line(s) to `to_account_id`.

    The FIC modify endpoint replaces the entire payments array, so every existing line is
    re-sent verbatim (id + all fields preserved, including issued docs' `ei_raw`); only the
    targeted lines get a new `payment_account`. Targets are selected by `payment_id` (one
    line) or `from_account_id` (every line currently on that account — only paid lines carry
    an account). Only lines whose account actually differs from `to_account_id` count as
    changed. Returns ``(payments_list, changed)`` where `changed` is a list of
    ``{payment_id, amount, from_account_id, to_account_id}``."""
    lines = []
    changed = []
    for p in orig_payments:
        line = {
            "amount": p.get("amount", 0),
            "due_date": str(p.get("due_date") or "")[:10],
            "status": _normalize_status(p.get("status")) or "not_paid",
        }
        if p.get("id"):
            line["id"] = p["id"]
        if p.get("paid_date"):
            line["paid_date"] = str(p["paid_date"])[:10]
        pt = p.get("payment_terms")
        if isinstance(pt, dict):
            line["payment_terms"] = {"days": pt.get("days", 0), "type": pt.get("type", "standard")}
        if p.get("ei_raw") is not None:  # issued e-invoice raw payment data — preserve verbatim
            line["ei_raw"] = p["ei_raw"]
        pa = p.get("payment_account") if isinstance(p.get("payment_account"), dict) else None
        cur_acc = pa.get("id") if pa else None
        if cur_acc is not None:
            line["payment_account"] = {"id": cur_acc}

        # Only repoint lines that ALREADY carry an account (i.e. registered/paid) — never
        # fabricate a payment_account on an unpaid line, even when addressed by payment_id.
        if payment_id is not None:
            is_target = p.get("id") == payment_id and cur_acc is not None
        else:
            is_target = cur_acc == from_account_id
        if is_target and cur_acc != to_account_id:
            line["payment_account"] = {"id": to_account_id}
            changed.append({
                "payment_id": p.get("id"), "amount": p.get("amount", 0),
                "from_account_id": cur_acc, "to_account_id": to_account_id,
            })
        lines.append(line)
    return lines, changed


# FIC v2 paginates every list endpoint (1-based pages) and returns last_page /
# total in the response body. Reading only the first page silently truncates the
# result — the defect this guards against. Cap the number of pages we will walk so
# a pathological account can't trigger thousands of round-trips; if we hit the cap
# the caller surfaces truncated=True instead of returning a partial list as total.
MAX_LIST_PAGES = 100
# FIC enforces per-minute rate limits; walking many pages back-to-back can hit
# HTTP 429. Retry the offending page a few times with exponential backoff before
# giving up, honouring a Retry-After header when present.
RATE_LIMIT_MAX_RETRIES = 4
RATE_LIMIT_BASE_DELAY = 1.0


def _list_page(list_fn, **kwargs):
    """Call a FIC list endpoint, retrying with backoff on HTTP 429."""
    delay = RATE_LIMIT_BASE_DELAY
    for attempt in range(RATE_LIMIT_MAX_RETRIES + 1):
        try:
            return list_fn(**kwargs)
        except ApiException as exc:
            if exc.status != 429 or attempt == RATE_LIMIT_MAX_RETRIES:
                raise
            retry_after = None
            try:
                retry_after = float((exc.headers or {}).get("Retry-After"))
            except (TypeError, ValueError):
                retry_after = None
            time.sleep(retry_after if retry_after is not None else delay)
            delay *= 2


def fetch_all_pages(list_fn, **kwargs):
    """Walk every page of a FIC v2 paginated list endpoint and concatenate `data`.

    `list_fn` is the generated client method (e.g. ``issued_api.list_issued_documents``)
    and must accept a ``page`` keyword. Returns ``(items, meta)`` where ``items`` is
    the concatenated list of raw model objects across all pages and ``meta`` is
    ``{"total", "last_page", "returned_count", "truncated"}`` so callers can expose
    pagination state and detect truncation instead of mistaking a partial page for
    the full set. Walks at most ``MAX_LIST_PAGES`` pages; if the API reports more,
    ``truncated`` is True so the result is never mistaken for complete."""
    kwargs.setdefault("per_page", 100)
    first = _list_page(list_fn, page=1, **kwargs)
    items = list(first.data or [])
    # Coerce defensively: a missing / None / non-int last_page must not break the
    # range() math below (e.g. a bare mock attribute or a float from the SDK).
    try:
        last_page = int(getattr(first, "last_page", 1) or 1)
    except (TypeError, ValueError):
        last_page = 1
    last_page = max(last_page, 1)
    total = getattr(first, "total", None)
    try:
        total = int(total) if total is not None else None
    except (TypeError, ValueError):
        total = None
    capped = min(last_page, MAX_LIST_PAGES)
    for page in range(2, capped + 1):
        resp = _list_page(list_fn, page=page, **kwargs)
        items.extend(resp.data or [])
    meta = {
        "total": total if total is not None else len(items),
        "last_page": last_page,
        "returned_count": len(items),
        "truncated": last_page > MAX_LIST_PAGES,
    }
    return items, meta


def build_entity_from_client(client_id, client_data=None):
    if not client_data:
        client_data = get_client_by_id(client_id)
    if not client_data:
        return None
    ei_code = get_ei_code_for_client(client_id)
    entity = {
        "id": client_id,
        "name": client_data.get("name", ""),
        "vat_number": client_data.get("vat_number", ""),
        "tax_code": client_data.get("tax_code", ""),
        "address_street": client_data.get("address_street", ""),
        "address_city": client_data.get("address_city", ""),
        "address_postal_code": client_data.get("address_postal_code", ""),
        "address_province": client_data.get("address_province", ""),
        "country": client_data.get("country", "Italia"),
        "ei_code": ei_code,
    }
    pec = (client_data.get("certified_email") or "").strip()
    if pec:
        entity["certified_email"] = pec
    return entity


def build_items_list(items_data, negate=False):
    items_list = []
    for item in items_data:
        vat_rate = item.get("vat_rate", 22)
        net_price = item["net_price"]
        if negate:
            net_price = -abs(net_price)
        items_list.append({
            "name": item["name"],
            "description": item.get("description", ""),
            "qty": item["qty"],
            "net_price": net_price,
            "vat": {"id": 0, "value": vat_rate}
        })
    return items_list


def build_issued_document(doc_type, client_id, items_data, date_str, payment_days,
                          visible_subject, negate_prices=False, source_invoice_id=None,
                          revenue_center=None):
    # Every issued document — autofatture proprie included — needs a recipient
    # entity carrying valid fiscal data (vat_number / tax_code), otherwise the
    # e-invoice is rejected by SDI. For an "autofattura propria" the recipient is
    # the company itself, registered in its own anagrafica: the caller passes that
    # registry id as client_id. The company-info endpoint does NOT expose the
    # fiscal identity, so we never fabricate an entity from it.
    if not client_id:
        return None, (
            "client_id obbligatorio: indica l'ID dell'anagrafica (per l'autofattura "
            "propria, la propria azienda registrata in anagrafica). Usa list_clients "
            "per trovarlo."
        )
    client_data = get_client_by_id(client_id)
    if not client_data:
        return None, f"Cliente con ID {client_id} non trovato"
    entity = build_entity_from_client(client_id, client_data)

    if revenue_center:
        known = fetch_revenue_centers(company_id=COMPANY_ID)
        if revenue_center not in known:
            return None, (
                f"revenue_center '{revenue_center}' non esiste. "
                f"Disponibili: {known}. Crearli da web FIC (Impostazioni → Centri di costo/ricavo)."
            )

    items_list = build_items_list(items_data, negate=False)

    invoice_date = datetime.strptime(date_str, "%Y-%m-%d")
    due_date = invoice_date + timedelta(days=payment_days)
    total_abs = sum(
        abs(i["qty"] * i["net_price"]) * (1 + i["vat"]["value"] / 100)
        for i in items_list
    )
    result_total = -total_abs if negate_prices else total_abs

    body_data = {
        "type": doc_type,
        "entity": entity,
        "date": date_str,
        "visible_subject": visible_subject,
        "items_list": items_list,
        "payments_list": [{
            "amount": round(total_abs, 2),
            "due_date": due_date.strftime("%Y-%m-%d"),
            "status": "not_paid",
            "payment_terms": {"days": payment_days, "type": "standard"}
        }]
    }

    if revenue_center:
        body_data["rc_center"] = revenue_center
    if doc_type in ("invoice", "credit_note", "self_own_invoice", "self_supplier_invoice"):
        body_data["e_invoice"] = True
        body_data["ei_data"] = {"payment_method": "MP05"}
    if source_invoice_id:
        body_data["original_document"] = {"id": source_invoice_id}

    response = issued_api.create_issued_document(
        company_id=COMPANY_ID,
        create_issued_document_request={"data": body_data}
    )
    d = response.data.to_dict()

    result = {
        "success": True,
        "id": d.get("id"),
        "number": d.get("number"),
        "date": str(d.get("date", "")),
        "due_date": due_date.strftime("%Y-%m-%d"),
        "client": client_data.get("name"),
        "ei_code": entity.get("ei_code", "N/A"),
        "total": round(result_total, 2),
        "type": doc_type,
        "status": "bozza",
    }
    if revenue_center:
        result["revenue_center"] = revenue_center
    if source_invoice_id:
        result["linked_to_invoice"] = source_invoice_id
    return result, None


@app.list_tools()
async def list_tools():
    item_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Nome prodotto/servizio"},
            "description": {"type": "string", "description": "Descrizione estesa"},
            "qty": {"type": "number", "description": "Quantità"},
            "net_price": {"type": "number", "description": "Prezzo netto unitario (sempre positivo)"},
            "vat_rate": {"type": "number", "description": "Aliquota IVA (es. 22)"}
        },
        "required": ["name", "qty", "net_price"]
    }

    return [
        Tool(
            name="list_invoices",
            description="Lista documenti emessi (tutte le pagine FIC vengono lette e concatenate). Parametri: year (int), month (int opzionale), query (str opzionale), type (str opzionale: invoice, credit_note, proforma, self_own_invoice, self_supplier_invoice — default: invoice). Ritorna un oggetto {count, total, returned_count, last_page, truncated, invoices[]}: total è il totale lato FIC, truncated=true segnala un risultato parziale.",
            inputSchema={
                "type": "object",
                "properties": {
                    "year": {"type": "integer", "description": "Anno (es. 2024)"},
                    "month": {"type": "integer", "description": "Mese 1-12 (opzionale)"},
                    "query": {"type": "string", "description": "Filtro testuale (opzionale)"},
                    "type": {"type": "string", "description": "Tipo documento: invoice (default), credit_note, proforma, self_own_invoice, self_supplier_invoice"}
                },
                "required": ["year"]
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="get_invoice",
            description="Dettaglio documento per ID (fattura, NDC, proforma, autofattura). Funziona con qualsiasi tipo di documento emesso.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID documento"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="get_pdf_url",
            description="Restituisce URL PDF e link web di un documento (fattura, NDC, proforma)",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID documento"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="list_clients",
            description="Lista clienti (tutte le pagine FIC lette e concatenate). Ritorna {count, total, returned_count, last_page, truncated, clients[]}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Filtro nome/ragione sociale (opzionale)"}
                }
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="get_company_info",
            description="Info azienda collegata",
            inputSchema={"type": "object", "properties": {}},
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="create_client",
            description="Crea nuovo cliente in anagrafica",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Nome/Ragione sociale"},
                    "vat_number": {"type": "string", "description": "Partita IVA (opzionale)"},
                    "tax_code": {"type": "string", "description": "Codice fiscale (opzionale)"},
                    "ei_code": {"type": "string", "description": "Codice destinatario SDI (opzionale)"},
                    "certified_email": {"type": "string", "description": "PEC (opzionale)"},
                    "email": {"type": "string", "description": "Email ordinaria (opzionale)"},
                    "address_street": {"type": "string", "description": "Indirizzo (opzionale)"},
                    "address_city": {"type": "string", "description": "Città (opzionale)"},
                    "address_postal_code": {"type": "string", "description": "CAP (opzionale)"},
                    "address_province": {"type": "string", "description": "Provincia (opzionale)"},
                    "country": {"type": "string", "description": "Paese (default: Italia)"},
                    "phone": {"type": "string", "description": "Telefono (opzionale)"}
                },
                "required": ["name"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="update_client",
            description="Aggiorna dati cliente esistente. Passa solo i campi da modificare.",
            inputSchema={
                "type": "object",
                "properties": {
                    "client_id": {"type": "integer", "description": "ID cliente"},
                    "name": {"type": "string", "description": "Nome/Ragione sociale (opzionale)"},
                    "vat_number": {"type": "string", "description": "Partita IVA (opzionale)"},
                    "tax_code": {"type": "string", "description": "Codice fiscale (opzionale)"},
                    "ei_code": {"type": "string", "description": "Codice destinatario SDI (opzionale)"},
                    "certified_email": {"type": "string", "description": "PEC (opzionale)"},
                    "email": {"type": "string", "description": "Email ordinaria (opzionale)"},
                    "address_street": {"type": "string", "description": "Indirizzo (opzionale)"},
                    "address_city": {"type": "string", "description": "Città (opzionale)"},
                    "address_postal_code": {"type": "string", "description": "CAP (opzionale)"},
                    "address_province": {"type": "string", "description": "Provincia (opzionale)"},
                    "phone": {"type": "string", "description": "Telefono (opzionale)"}
                },
                "required": ["client_id"]
            },
            annotations=_ann(idempotent=True),
        ),
        Tool(
            name="list_suppliers",
            description="Lista fornitori (anagrafica; tutte le pagine FIC lette e concatenate). Ritorna {count, total, returned_count, last_page, truncated, suppliers[]}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Filtro nome/ragione sociale (opzionale)"}
                }
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="create_supplier",
            description="Crea nuovo fornitore in anagrafica.",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Nome/Ragione sociale"},
                    "vat_number": {"type": "string", "description": "Partita IVA (opzionale)"},
                    "tax_code": {"type": "string", "description": "Codice fiscale (opzionale)"},
                    "email": {"type": "string", "description": "Email ordinaria (opzionale)"},
                    "certified_email": {"type": "string", "description": "PEC (opzionale)"},
                    "address_street": {"type": "string", "description": "Indirizzo (opzionale)"},
                    "address_city": {"type": "string", "description": "Città (opzionale)"},
                    "address_postal_code": {"type": "string", "description": "CAP (opzionale)"},
                    "address_province": {"type": "string", "description": "Provincia (opzionale)"},
                    "country": {"type": "string", "description": "Paese (default: Italia)"},
                    "phone": {"type": "string", "description": "Telefono (opzionale)"},
                    "bank_iban": {"type": "string", "description": "IBAN del fornitore (opzionale)"}
                },
                "required": ["name"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="update_supplier",
            description="Aggiorna dati fornitore esistente. Passa solo i campi da modificare.",
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_id": {"type": "integer", "description": "ID fornitore"},
                    "name": {"type": "string", "description": "Nome/Ragione sociale (opzionale)"},
                    "vat_number": {"type": "string", "description": "Partita IVA (opzionale)"},
                    "tax_code": {"type": "string", "description": "Codice fiscale (opzionale)"},
                    "email": {"type": "string", "description": "Email ordinaria (opzionale)"},
                    "certified_email": {"type": "string", "description": "PEC (opzionale)"},
                    "address_street": {"type": "string", "description": "Indirizzo (opzionale)"},
                    "address_city": {"type": "string", "description": "Città (opzionale)"},
                    "address_postal_code": {"type": "string", "description": "CAP (opzionale)"},
                    "address_province": {"type": "string", "description": "Provincia (opzionale)"},
                    "phone": {"type": "string", "description": "Telefono (opzionale)"},
                    "bank_iban": {"type": "string", "description": "IBAN del fornitore (opzionale)"}
                },
                "required": ["supplier_id"]
            },
            annotations=_ann(idempotent=True),
        ),
        Tool(
            name="create_invoice",
            description="Crea nuova fattura (bozza). IMPORTANTE: Chiedere sempre conferma all'utente prima di eseguire.",
            inputSchema={
                "type": "object",
                "properties": {
                    "client_id": {"type": "integer", "description": "ID cliente"},
                    "items": {"type": "array", "items": item_schema},
                    "date": {"type": "string", "description": "Data YYYY-MM-DD (default: oggi)"},
                    "payment_days": {"type": "integer", "description": "Giorni pagamento (default: 30)"},
                    "visible_subject": {"type": "string", "description": "Oggetto visibile"},
                    "revenue_center": {"type": "string", "description": "Centro di ricavo (opzionale, deve esistere — vedi list_cost_centers)"}
                },
                "required": ["client_id", "items"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="create_self_own_invoice",
            description="Crea autofattura propria (self_own_invoice, bozza) — l'azienda figura sia come emittente sia come destinatario (autoconsumo, splafonamento, reverse charge). client_id deve puntare all'anagrafica della propria azienda (registrala come cliente se non c'è): serve per i dati fiscali (P.IVA / cod. fiscale) richiesti dall'e-invoice. Documento elettronico inviabile allo SDI. IMPORTANTE: Chiedere sempre conferma all'utente prima di eseguire. Richiede scope OAuth issued_documents.self_invoices.",
            inputSchema={
                "type": "object",
                "properties": {
                    "client_id": {"type": "integer", "description": "ID dell'anagrafica della propria azienda (intestatario dell'autofattura)"},
                    "items": {"type": "array", "items": item_schema},
                    "date": {"type": "string", "description": "Data YYYY-MM-DD (default: oggi)"},
                    "payment_days": {"type": "integer", "description": "Giorni pagamento (default: 30)"},
                    "visible_subject": {"type": "string", "description": "Oggetto visibile"},
                    "revenue_center": {"type": "string", "description": "Centro di ricavo (opzionale, deve esistere — vedi list_cost_centers)"}
                },
                "required": ["client_id", "items"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="create_self_supplier_invoice",
            description="Crea autofattura per fornitore (self_supplier_invoice, bozza) — l'azienda figura come cliente e la controparte come fornitore. Documento elettronico inviabile allo SDI. IMPORTANTE: Chiedere sempre conferma all'utente prima di eseguire. Richiede scope OAuth issued_documents.self_invoices.",
            inputSchema={
                "type": "object",
                "properties": {
                    "client_id": {"type": "integer", "description": "ID della controparte (fornitore) registrata in anagrafica"},
                    "items": {"type": "array", "items": item_schema},
                    "date": {"type": "string", "description": "Data YYYY-MM-DD (default: oggi)"},
                    "payment_days": {"type": "integer", "description": "Giorni pagamento (default: 30)"},
                    "visible_subject": {"type": "string", "description": "Oggetto visibile"},
                    "revenue_center": {"type": "string", "description": "Centro di ricavo (opzionale, deve esistere — vedi list_cost_centers)"}
                },
                "required": ["client_id", "items"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="create_credit_note",
            description="Crea nota di credito (bozza). Importi POSITIVI in input, resi negativi automaticamente. IMPORTANTE: Chiedere sempre conferma all'utente prima di eseguire.",
            inputSchema={
                "type": "object",
                "properties": {
                    "client_id": {"type": "integer", "description": "ID cliente"},
                    "items": {"type": "array", "items": item_schema},
                    "date": {"type": "string", "description": "Data YYYY-MM-DD (default: oggi)"},
                    "payment_days": {"type": "integer", "description": "Giorni pagamento (default: 30)"},
                    "visible_subject": {"type": "string", "description": "Oggetto visibile"},
                    "source_invoice_id": {"type": "integer", "description": "ID fattura originale da stornare (opzionale)"},
                    "revenue_center": {"type": "string", "description": "Centro di ricavo (opzionale, deve esistere — vedi list_cost_centers)"}
                },
                "required": ["client_id", "items"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="create_proforma",
            description="Crea proforma (bozza). Non inviabile allo SDI. IMPORTANTE: Chiedere sempre conferma all'utente prima di eseguire.",
            inputSchema={
                "type": "object",
                "properties": {
                    "client_id": {"type": "integer", "description": "ID cliente"},
                    "items": {"type": "array", "items": item_schema},
                    "date": {"type": "string", "description": "Data YYYY-MM-DD (default: oggi)"},
                    "payment_days": {"type": "integer", "description": "Giorni pagamento (default: 30)"},
                    "visible_subject": {"type": "string", "description": "Oggetto visibile"},
                    "revenue_center": {"type": "string", "description": "Centro di ricavo (opzionale, deve esistere — vedi list_cost_centers)"}
                },
                "required": ["client_id", "items"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="convert_proforma_to_invoice",
            description="Converte una proforma in fattura elettronica (bozza). Di default elimina la proforma originale. IMPORTANTE: Chiedere sempre conferma all'utente prima di eseguire.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID proforma da convertire"},
                    "date": {"type": "string", "description": "Data fattura YYYY-MM-DD (default: data proforma)"},
                    "keep_proforma": {"type": "boolean", "description": "Mantieni la proforma originale (default: false)"},
                    "revenue_center": {"type": "string", "description": "Centro di ricavo (opzionale, eredita da proforma se non passato)"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(destructive=True),
        ),
        Tool(
            name="update_document",
            description="Modifica parziale di un documento BOZZA (fattura, NDC, proforma). Passa solo i campi da aggiornare. Funziona solo su documenti non ancora inviati allo SDI. IMPORTANTE: Chiedere sempre conferma all'utente prima di eseguire.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID documento da modificare"},
                    "date": {"type": "string", "description": "Nuova data YYYY-MM-DD (opzionale)"},
                    "visible_subject": {"type": "string", "description": "Nuovo oggetto visibile (opzionale)"},
                    "payment_days": {"type": "integer", "description": "Nuovi giorni pagamento (opzionale)"},
                    "items": {
                        "type": "array",
                        "items": item_schema,
                        "description": "Nuove righe documento (opzionale). Per NDC, importi sempre positivi."
                    },
                    "revenue_center": {"type": "string", "description": "Centro di ricavo (opzionale, mantiene quello esistente se non passato)"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(idempotent=True),
        ),
        Tool(
            name="duplicate_invoice",
            description="Duplica una fattura esistente con nuova data (crea bozza). IMPORTANTE: Chiedere sempre conferma all'utente prima di eseguire.",
            inputSchema={
                "type": "object",
                "properties": {
                    "source_document_id": {"type": "integer", "description": "ID fattura da duplicare"},
                    "new_date": {"type": "string", "description": "Nuova data YYYY-MM-DD (default: oggi)"},
                    "payment_days": {"type": "integer", "description": "Giorni pagamento (default: eredita da originale)"},
                    "description_replace": {
                        "type": "object",
                        "description": "Sostituzioni testo nella descrizione (es. 2025->2026)",
                        "properties": {
                            "old": {"type": "string"},
                            "new": {"type": "string"}
                        }
                    },
                    "revenue_center": {"type": "string", "description": "Centro di ricavo (opzionale, eredita dalla fattura sorgente se non passato)"}
                },
                "required": ["source_document_id"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="delete_invoice",
            description="Elimina un documento BOZZA (fattura, NDC, proforma). ATTENZIONE: Azione irreversibile! Chiedere SEMPRE conferma esplicita all'utente.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID documento da eliminare"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(destructive=True, idempotent=True),
        ),
        Tool(
            name="send_to_sdi",
            description="Invia fattura/NDC allo SDI. ATTENZIONE: Azione irreversibile! Chiedere SEMPRE conferma esplicita all'utente.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID documento da inviare"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="get_invoice_status",
            description="Controlla stato e-invoice/SDI di un documento",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID documento"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="send_email",
            description="Invia copia cortesia via email al cliente. Requires FIC_SENDER_EMAIL to be configured in extension settings. IMPORTANTE: Chiedere conferma prima di eseguire.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID documento"},
                    "recipient_email": {"type": "string", "description": "Email destinatario (opzionale)"},
                    "subject": {"type": "string", "description": "Oggetto email (opzionale)"},
                    "body": {"type": "string", "description": "Corpo email (opzionale)"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="list_received_documents",
            description="Lista fatture PASSIVE (ricevute dai fornitori, incl. autofatture ricevute; tutte le pagine FIC lette e concatenate). Parametri: year, month (opzionale), type (opzionale: expense, passive_credit_note, passive_delivery_note, self_invoice). Ritorna {count, total, returned_count, last_page, truncated, documents[]}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "year": {"type": "integer", "description": "Anno"},
                    "month": {"type": "integer", "description": "Mese 1-12 (opzionale)"},
                    "type": {"type": "string", "description": "Tipo: expense (default), passive_credit_note, passive_delivery_note, self_invoice"},
                    "query": {"type": "string", "description": "Filtro testuale (opzionale)"}
                },
                "required": ["year"]
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="get_situation",
            description="Dashboard anno: fatturato netto (fatture - NDC), incassato, da incassare, costi, margine. Supporta filtro per cliente.",
            inputSchema={
                "type": "object",
                "properties": {
                    "year": {"type": "integer", "description": "Anno (default: corrente)"},
                    "client_name": {"type": "string", "description": "Filtro per nome cliente (opzionale, ricerca parziale)"}
                }
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="check_numeration",
            description="Verifica continuità numerica delle fatture emesse per un dato anno.",
            inputSchema={
                "type": "object",
                "properties": {
                    "year": {"type": "integer", "description": "Anno da verificare (es. 2025)"}
                },
                "required": ["year"]
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="list_cost_centers",
            description="Lista combinata di centri di costo e ricavo configurati in FattureInCloud. L'API FIC espone due liste separate (cost_centers per documenti ricevuti, revenue_centers per documenti emessi); questo tool ne ritorna l'unione deduplicata e ordinata, coerente con la vista 'Analisi centri c/r' della UI FIC. Le validation interne dei tool di mutazione sono type-specific: create_invoice/credit_note/proforma/update_document/duplicate_invoice/convert_proforma_to_invoice validano `revenue_center` contro la sola lista revenue_centers; create_received_document valida `cost_center` contro la sola lista cost_centers. Read-only.",
            inputSchema={"type": "object", "properties": {}},
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="list_payment_accounts",
            description="Lista dei conti di pagamento configurati in FattureInCloud (banche, cassa, conti virtuali come Wise EUR/USD/GBP). Ritorna id, name, iban, type, virtual. Usa l'id come `payment_account_id` in register_payment. Read-only.",
            inputSchema={"type": "object", "properties": {}},
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="register_payment",
            description="Registra un pagamento su un documento (segna come PAGATE le rate aperte) contro un conto di pagamento. Per impostazione predefinita salda l'intero residuo aperto; passa `amount` per saldare una singola rata di quell'importo. `payment_account_id` è l'id numerico di un conto (vedi list_payment_accounts). Funziona su documenti emessi (`document_type=issued`, default — fatture/NDC) e ricevuti (`document_type=received` — spese fornitori). NON modifica le bozze: opera sulle rate del documento. IMPORTANTE: scrive sui dati contabili reali — chiedere sempre conferma all'utente prima di eseguire.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID del documento da saldare"},
                    "payment_account_id": {"type": "integer", "description": "ID numerico del conto di pagamento (vedi list_payment_accounts)"},
                    "document_type": {"type": "string", "description": "issued (default, documenti emessi) o received (documenti ricevuti / spese fornitori)"},
                    "paid_date": {"type": "string", "description": "Data pagamento YYYY-MM-DD (default: oggi)"},
                    "amount": {"type": "number", "description": "Opzionale: salda solo la rata aperta con questo importo invece dell'intero residuo"}
                },
                "required": ["document_id", "payment_account_id"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="change_payment_account",
            description="Sposta un pagamento GIÀ REGISTRATO da un conto a un altro (es. pagamento imputato per errore su Wise che va su BPM) senza toccare il resto del documento. A differenza di register_payment (che salda rate aperte) e update_received_document (che rifiuta i documenti con righe di dettaglio, es. e-fatture SDI), questo tool riscrive solo la lista pagamenti, quindi funziona anche sulle e-fatture. Seleziona i pagamenti in UNO di due modi: `from_payment_account_id` (sposta TUTTE le righe pagate su quel conto → conto `to_payment_account_id`) oppure `payment_id` (una singola riga). Solo le righe PAGATE hanno un conto. `document_type`: received (default, spese fornitori) o issued (fatture emesse). Usa `preview=true` per vedere cosa cambierebbe senza scrivere. IMPORTANTE: scrive sui dati contabili reali — chiedere sempre conferma all'utente prima di eseguire (preview escluso).",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID del documento"},
                    "to_payment_account_id": {"type": "integer", "description": "ID del conto di DESTINAZIONE (vedi list_payment_accounts)"},
                    "from_payment_account_id": {"type": "integer", "description": "Sposta tutte le righe pagate attualmente su questo conto. Alternativo a payment_id (specificarne esattamente uno)."},
                    "payment_id": {"type": "integer", "description": "Sposta solo la riga di pagamento con questo id. Alternativo a from_payment_account_id (specificarne esattamente uno)."},
                    "document_type": {"type": "string", "description": "received (default, documenti ricevuti / spese) o issued (documenti emessi)"},
                    "preview": {"type": "boolean", "description": "Se true, mostra i pagamenti che verrebbero spostati SENZA scrivere (dry-run). Default false."}
                },
                "required": ["document_id", "to_payment_account_id"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="get_received_document",
            description="Dettaglio documento ricevuto per ID (fattura passiva, NDC passiva, autofattura ricevuta). Funziona con qualsiasi tipo di documento ricevuto. Read-only.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID documento ricevuto"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="create_received_document",
            description="Crea documento passivo (spesa/fattura ricevuta, NDC passiva, autofattura ricevuta) registrando una spesa. L'autofattura ricevuta (self_invoice) richiede lo scope OAuth received_documents. IMPORTANTE: Chiedere conferma all'utente prima di eseguire.",
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_name": {"type": "string", "description": "Nome/Ragione sociale del fornitore"},
                    "supplier_vat_number": {"type": "string", "description": "Partita IVA del fornitore (opzionale)"},
                    "type": {"type": "string", "description": "Tipo: expense (default), passive_credit_note, passive_delivery_note, self_invoice"},
                    "date": {"type": "string", "description": "Data documento YYYY-MM-DD (default: oggi)"},
                    "amount_net": {"type": "number", "description": "Importo netto"},
                    "amount_vat": {"type": "number", "description": "Importo IVA"},
                    "category": {"type": "string", "description": "Categoria spesa (opzionale)"},
                    "description": {"type": "string", "description": "Descrizione/oggetto (opzionale)"},
                    "cost_center": {"type": "string", "description": "Centro di costo (opzionale, deve esistere — vedi list_cost_centers)"}
                },
                "required": ["supplier_name", "amount_net"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="update_received_document",
            description="Aggiorna un documento passivo/spesa esistente (semplice, senza righe dettagliate). Passa solo i campi da modificare; gli altri sono preservati. Se cambi amount_net/amount_vat, amount_gross viene ricalcolato. IMPORTANTE: scrive sui dati contabili reali — chiedere sempre conferma all'utente.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID del documento ricevuto"},
                    "supplier_name": {"type": "string", "description": "Nome fornitore (opzionale)"},
                    "supplier_vat_number": {"type": "string", "description": "P.IVA fornitore (opzionale)"},
                    "date": {"type": "string", "description": "Data YYYY-MM-DD (opzionale)"},
                    "amount_net": {"type": "number", "description": "Importo netto (opzionale)"},
                    "amount_vat": {"type": "number", "description": "Importo IVA (opzionale)"},
                    "category": {"type": "string", "description": "Categoria spesa (opzionale)"},
                    "description": {"type": "string", "description": "Descrizione (opzionale)"},
                    "cost_center": {"type": "string", "description": "Centro di costo (opzionale, deve esistere)"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(idempotent=True),
        ),
        Tool(
            name="delete_received_document",
            description="Elimina un documento passivo/spesa. ATTENZIONE: azione irreversibile — chiedere SEMPRE conferma esplicita all'utente.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID del documento ricevuto da eliminare"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(destructive=True, idempotent=True),
        ),
        Tool(
            name="list_f24",
            description="Lista modelli F24 (versamenti fiscali) — parte della vista di libro/ledger. Filtri opzionali year e month applicati lato client sulla scadenza (due_date). Ritorna {count, total, returned_count, last_page, truncated, f24[]}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "year": {"type": "integer", "description": "Filtro anno sulla scadenza (opzionale)"},
                    "month": {"type": "integer", "description": "Filtro mese 1-12 sulla scadenza (opzionale)"}
                }
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="list_receipts",
            description="Lista corrispettivi/ricevute (receipts) — parte della vista di libro/ledger. Filtri opzionali year e month applicati lato client sulla data. Ritorna {count, total, returned_count, last_page, truncated, receipts[]}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "year": {"type": "integer", "description": "Filtro anno sulla data (opzionale)"},
                    "month": {"type": "integer", "description": "Filtro mese 1-12 sulla data (opzionale)"}
                }
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="list_cashbook_entries",
            description="Prima Nota (Cashbook): elenco cronologico dei movimenti di cassa/banca in un intervallo di date. Ogni voce ha kind (cashbook=manuale, issued_document, received_document, tax, receipt), type (in/out), amount_in/amount_out e i conti di pagamento. Parametri: date_from e date_to (YYYY-MM-DD, OBBLIGATORI), type (opzionale: in/out), payment_account_id (opzionale, filtra per conto), year (opzionale), kind (opzionale, filtro lato client). Ritorna {count, entries[]}. NB: questo è il registro contabile; non è la riconciliazione bancaria automatica (non esposta dall'API FIC).",
            inputSchema={
                "type": "object",
                "properties": {
                    "date_from": {"type": "string", "description": "Data inizio YYYY-MM-DD (obbligatoria)"},
                    "date_to": {"type": "string", "description": "Data fine YYYY-MM-DD (obbligatoria)"},
                    "type": {"type": "string", "description": "Filtro direzione: in o out (opzionale)"},
                    "payment_account_id": {"type": "integer", "description": "Filtra per conto di pagamento (opzionale, vedi list_payment_accounts)"},
                    "year": {"type": "integer", "description": "Filtro anno (opzionale)"},
                    "kind": {"type": "string", "description": "Filtro lato client per tipo movimento: cashbook, issued_document, received_document, tax, receipt (opzionale)"}
                },
                "required": ["date_from", "date_to"]
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="get_cashbook_entry",
            description="Dettaglio di una singola voce di Prima Nota (Cashbook) per id.",
            inputSchema={
                "type": "object",
                "properties": {
                    "entry_id": {"type": "string", "description": "ID della voce di prima nota"}
                },
                "required": ["entry_id"]
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="get_account_balance",
            description="Vista di riconciliazione: somma i movimenti di Prima Nota (entrate/uscite) di UN conto di pagamento in un intervallo di date. Ritorna {payment_account, date_from, date_to, total_in, total_out, net, movement_count, entries[]}. IMPORTANTE: è il saldo di movimento LATO LIBRO (FIC) nell'intervallo, NON un saldo bancario reale in tempo reale (l'API FIC non espone il saldo del conto né l'import estratto conto). Confrontare `net`/movimenti con l'estratto conto della banca per riconciliare.",
            inputSchema={
                "type": "object",
                "properties": {
                    "payment_account_id": {"type": "integer", "description": "ID del conto di pagamento (vedi list_payment_accounts)"},
                    "date_from": {"type": "string", "description": "Data inizio YYYY-MM-DD (obbligatoria)"},
                    "date_to": {"type": "string", "description": "Data fine YYYY-MM-DD (obbligatoria)"}
                },
                "required": ["payment_account_id", "date_from", "date_to"]
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="create_cashbook_entry",
            description="Crea una voce MANUALE di Prima Nota (Cashbook, kind=cashbook) — es. commissioni bancarie, giroconti, interessi, prelievi/versamenti contanti. `type` in=entrata, out=uscita; `amount` sempre positivo (la direzione la determina `type`). `payment_account_id` è l'id di un conto (vedi list_payment_accounts). IMPORTANTE: scrive sui dati contabili reali — chiedere sempre conferma all'utente prima di eseguire. Richiede lo scope OAuth cashbook.",
            inputSchema={
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "Data movimento YYYY-MM-DD (default: oggi)"},
                    "description": {"type": "string", "description": "Descrizione del movimento"},
                    "type": {"type": "string", "description": "Direzione: in (entrata) o out (uscita)"},
                    "amount": {"type": "number", "description": "Importo positivo"},
                    "payment_account_id": {"type": "integer", "description": "ID del conto di pagamento (vedi list_payment_accounts)"},
                    "entity_name": {"type": "string", "description": "Nome controparte (opzionale)"}
                },
                "required": ["description", "type", "amount", "payment_account_id"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="modify_cashbook_entry",
            description="Modifica una voce MANUALE di Prima Nota (solo kind=cashbook). Aggiorna solo i campi forniti (data, descrizione, direzione+importo, conto, controparte) preservando il resto. RIFIUTA le voci non manuali (issued_document/received_document/tax/receipt) perché appartengono ai rispettivi documenti. IMPORTANTE: scrive sui dati contabili reali — chiedere sempre conferma all'utente.",
            inputSchema={
                "type": "object",
                "properties": {
                    "entry_id": {"type": "string", "description": "ID della voce di prima nota da modificare"},
                    "date": {"type": "string", "description": "Nuova data YYYY-MM-DD (opzionale)"},
                    "description": {"type": "string", "description": "Nuova descrizione (opzionale)"},
                    "type": {"type": "string", "description": "Nuova direzione in/out (opzionale; richiede anche amount e payment_account_id)"},
                    "amount": {"type": "number", "description": "Nuovo importo positivo (opzionale; richiede type e payment_account_id)"},
                    "payment_account_id": {"type": "integer", "description": "Nuovo conto (opzionale; richiede type e amount)"},
                    "entity_name": {"type": "string", "description": "Nuova controparte (opzionale)"}
                },
                "required": ["entry_id"]
            },
            annotations=_ann(idempotent=True),
        ),
        Tool(
            name="delete_cashbook_entry",
            description="Elimina una voce MANUALE di Prima Nota (solo kind=cashbook). RIFIUTA le voci auto-generate (issued_document/received_document/tax/receipt): vanno gestite dai rispettivi documenti, eliminarle qui desincronizza la contabilità. ATTENZIONE: azione irreversibile — chiedere SEMPRE conferma esplicita all'utente.",
            inputSchema={
                "type": "object",
                "properties": {
                    "entry_id": {"type": "string", "description": "ID della voce di prima nota da eliminare"}
                },
                "required": ["entry_id"]
            },
            annotations=_ann(destructive=True, idempotent=True),
        ),
    ]


@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    try:
        if name == "list_invoices":
            year = arguments.get("year", 2024)
            month = arguments.get("month")
            query = arguments.get("query")
            doc_type = arguments.get("type", "invoice")

            q = f"date >= '{year}-01-01' and date <= '{year}-12-31'"
            if month:
                last_day = calendar.monthrange(year, month)[1]
                q = f"date >= '{year}-{month:02d}-01' and date <= '{year}-{month:02d}-{last_day}'"

            docs, meta = fetch_all_pages(
                issued_api.list_issued_documents,
                company_id=COMPANY_ID, type=doc_type, q=q, fieldset="detailed"
            )
            invoices = []
            for doc in docs:
                d = doc.to_dict()
                inv = {
                    "id": d.get("id"),
                    "number": d.get("number"),
                    "date": str(d.get("date", "")),
                    "client": d.get("entity", {}).get("name") if d.get("entity") else None,
                    "total": get_total_from_doc(d),
                    "subject": d.get("subject"),
                    "description": d.get("visible_subject")
                }
                if d.get("rc_center"):
                    inv["revenue_center"] = d["rc_center"]
                if query:
                    search_text = f"{inv['client']} {inv['subject']} {inv['description']}".lower()
                    if query.lower() not in search_text:
                        continue
                invoices.append(inv)
            result = {
                "count": len(invoices),
                "total": meta["total"],
                "returned_count": meta["returned_count"],
                "last_page": meta["last_page"],
                "truncated": meta["truncated"],
                "invoices": invoices,
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "get_invoice":
            doc_id = arguments["document_id"]
            response = issued_api.get_issued_document(
                company_id=COMPANY_ID, document_id=doc_id, fieldset="detailed"
            )
            d = response.data.to_dict()
            items = []
            for i in d.get("items_list", []):
                items.append({
                    "name": i.get("name"),
                    "description": i.get("description"),
                    "qty": i.get("qty"),
                    "net_price": i.get("net_price", 0),
                    "gross_price": i.get("gross_price", 0),
                    "vat": i.get("vat", {}).get("value") if i.get("vat") else None
                })
            payments = []
            for p in d.get("payments_list", []):
                pa = p.get("payment_account")
                if hasattr(pa, 'to_dict'):
                    pa = pa.to_dict()
                payments.append({
                    "amount": p.get("amount"),
                    "due_date": str(p.get("due_date", "")),
                    "status": str(p.get("status", "")).replace("IssuedDocumentStatus.", ""),
                    "paid_date": str(p.get("paid_date", "")) if p.get("paid_date") else None,
                    "payment_account_id": pa.get("id") if isinstance(pa, dict) else None
                })
            result = {
                "id": d.get("id"),
                "number": d.get("number"),
                "date": str(d.get("date", "")),
                "type": d.get("type"),
                "client_id": d.get("entity", {}).get("id") if d.get("entity") else None,
                "client": d.get("entity", {}).get("name") if d.get("entity") else None,
                "total": get_total_from_doc(d),
                "subject": d.get("subject"),
                "description": d.get("visible_subject"),
                "items": items,
                "payments": payments,
                "ei_status": d.get("ei_status"),
                "original_document": d.get("original_document")
            }
            if d.get("rc_center"):
                result["revenue_center"] = d["rc_center"]
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "get_pdf_url":
            doc_id = arguments["document_id"]
            response = issued_api.get_issued_document(
                company_id=COMPANY_ID, document_id=doc_id, fieldset="detailed"
            )
            d = response.data.to_dict()
            attachment_url = d.get("attachment_url") or d.get("url") or ""
            web_url = f"https://secure.fattureincloud.it/issued-documents-view-{doc_id}"
            result = {
                "id": doc_id,
                "number": d.get("number"),
                "type": d.get("type", "invoice"),
                "client": d.get("entity", {}).get("name") if d.get("entity") else "",
                "attachment_url": attachment_url,
                "web_url": web_url,
                "note": "attachment_url è il PDF diretto (se disponibile). web_url apre il documento nel browser FIC."
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "list_clients":
            query = arguments.get("query")
            raw_clients, meta = fetch_all_pages(
                clients_api.list_clients, company_id=COMPANY_ID
            )
            clients = []
            for c in raw_clients:
                cd = c.to_dict()
                client = {"id": cd.get("id"), "name": cd.get("name"),
                          "vat": cd.get("vat_number"), "tax_code": cd.get("tax_code"),
                          "email": cd.get("email")}
                if query and query.lower() not in (client['name'] or '').lower():
                    continue
                clients.append(client)
            result = {
                "count": len(clients),
                "total": meta["total"],
                "returned_count": meta["returned_count"],
                "last_page": meta["last_page"],
                "truncated": meta["truncated"],
                "clients": clients,
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "get_company_info":
            response = companies_api.get_company_info(company_id=COMPANY_ID)
            d = response.data.to_dict()
            info = d.get("info", d)
            result = {"name": info.get("name"), "vat": info.get("vat_number"),
                      "email": info.get("email"), "address": info.get("address_street"),
                      "city": info.get("address_city"), "province": info.get("address_province")}
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "create_client":
            client_data = {
                "name": arguments["name"],
                "vat_number": arguments.get("vat_number", ""),
                "tax_code": arguments.get("tax_code", ""),
                "ei_code": arguments.get("ei_code", ""),
                "certified_email": arguments.get("certified_email", ""),
                "email": arguments.get("email", ""),
                "address_street": arguments.get("address_street", ""),
                "address_city": arguments.get("address_city", ""),
                "address_postal_code": arguments.get("address_postal_code", ""),
                "address_province": arguments.get("address_province", ""),
                "country": arguments.get("country", "Italia"),
                "phone": arguments.get("phone", ""),
            }
            response = clients_api.create_client(
                company_id=COMPANY_ID,
                create_client_request={"data": client_data}
            )
            d = response.data.to_dict()
            result = {
                "success": True,
                "id": d.get("id"),
                "name": d.get("name"),
                "vat_number": d.get("vat_number"),
                "message": f"Cliente '{d.get('name')}' creato con ID {d.get('id')}."
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "update_client":
            client_id = arguments["client_id"]
            orig = get_client_by_id(client_id)
            if not orig:
                return [TextContent(type="text", text=json.dumps({"success": False, "error": f"Cliente {client_id} non trovato"}, ensure_ascii=False))]
            fields = ["name", "vat_number", "tax_code", "ei_code", "certified_email",
                      "email", "address_street", "address_city", "address_postal_code",
                      "address_province", "phone"]
            client_data = {}
            for f in fields:
                if f in arguments:
                    client_data[f] = arguments[f]
                elif orig.get(f) is not None:
                    client_data[f] = orig[f]
            response = clients_api.modify_client(
                company_id=COMPANY_ID,
                client_id=client_id,
                modify_client_request={"data": client_data}
            )
            d = response.data.to_dict()
            result = {
                "success": True,
                "id": d.get("id"),
                "name": d.get("name"),
                "message": f"Cliente '{d.get('name')}' aggiornato con successo."
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "list_suppliers":
            query = arguments.get("query")
            raw_suppliers, meta = fetch_all_pages(
                suppliers_api.list_suppliers, company_id=COMPANY_ID
            )
            suppliers = []
            for s in raw_suppliers:
                sd = s.to_dict()
                supplier = {"id": sd.get("id"), "name": sd.get("name"),
                            "vat": sd.get("vat_number"), "tax_code": sd.get("tax_code"),
                            "email": sd.get("email"), "bank_iban": sd.get("bank_iban")}
                if query and query.lower() not in (supplier["name"] or "").lower():
                    continue
                suppliers.append(supplier)
            result = {
                "count": len(suppliers),
                "total": meta["total"],
                "returned_count": meta["returned_count"],
                "last_page": meta["last_page"],
                "truncated": meta["truncated"],
                "suppliers": suppliers,
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "create_supplier":
            supplier_data = {
                "name": arguments["name"],
                "vat_number": arguments.get("vat_number", ""),
                "tax_code": arguments.get("tax_code", ""),
                "email": arguments.get("email", ""),
                "certified_email": arguments.get("certified_email", ""),
                "address_street": arguments.get("address_street", ""),
                "address_city": arguments.get("address_city", ""),
                "address_postal_code": arguments.get("address_postal_code", ""),
                "address_province": arguments.get("address_province", ""),
                "country": arguments.get("country", "Italia"),
                "phone": arguments.get("phone", ""),
                "bank_iban": arguments.get("bank_iban", ""),
            }
            response = suppliers_api.create_supplier(
                company_id=COMPANY_ID,
                create_supplier_request={"data": supplier_data}
            )
            d = response.data.to_dict()
            result = {
                "success": True,
                "id": d.get("id"),
                "name": d.get("name"),
                "vat_number": d.get("vat_number"),
                "message": f"Fornitore '{d.get('name')}' creato con ID {d.get('id')}."
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "update_supplier":
            supplier_id = arguments["supplier_id"]
            try:
                orig_resp = suppliers_api.get_supplier(company_id=COMPANY_ID, supplier_id=supplier_id)
                orig = orig_resp.data.to_dict()
            except ApiException:
                return [TextContent(type="text", text=json.dumps(
                    {"success": False, "error": f"Fornitore {supplier_id} non trovato"},
                    ensure_ascii=False))]
            fields = ["name", "vat_number", "tax_code", "email", "certified_email",
                      "address_street", "address_city", "address_postal_code",
                      "address_province", "phone", "bank_iban"]
            supplier_data = {}
            for f in fields:
                if f in arguments:
                    supplier_data[f] = arguments[f]
                elif orig.get(f) is not None:
                    supplier_data[f] = orig[f]
            response = suppliers_api.modify_supplier(
                company_id=COMPANY_ID,
                supplier_id=supplier_id,
                modify_supplier_request={"data": supplier_data}
            )
            d = response.data.to_dict()
            result = {
                "success": True,
                "id": d.get("id"),
                "name": d.get("name"),
                "message": f"Fornitore '{d.get('name')}' aggiornato con successo."
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "create_invoice":
            result, error = build_issued_document(
                doc_type="invoice",
                client_id=arguments["client_id"],
                items_data=arguments["items"],
                date_str=arguments.get("date", datetime.now().strftime("%Y-%m-%d")),
                payment_days=arguments.get("payment_days", 30),
                visible_subject=arguments.get("visible_subject", ""),
                revenue_center=arguments.get("revenue_center"),
            )
            if error:
                return [TextContent(type="text", text=json.dumps({"success": False, "error": error}, ensure_ascii=False))]
            result["message"] = f"Fattura #{result['number']} creata come bozza. SDI: {result['ei_code']}. Usa send_to_sdi per inviarla."
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "create_self_own_invoice":
            result, error = build_issued_document(
                doc_type="self_own_invoice",
                client_id=arguments.get("client_id"),
                items_data=arguments["items"],
                date_str=arguments.get("date", datetime.now().strftime("%Y-%m-%d")),
                payment_days=arguments.get("payment_days", 30),
                visible_subject=arguments.get("visible_subject", ""),
                revenue_center=arguments.get("revenue_center"),
            )
            if error:
                return [TextContent(type="text", text=json.dumps({"success": False, "error": error}, ensure_ascii=False))]
            result["message"] = f"Autofattura propria #{result['number']} creata come bozza. SDI: {result['ei_code']}. Usa send_to_sdi per inviarla."
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "create_self_supplier_invoice":
            result, error = build_issued_document(
                doc_type="self_supplier_invoice",
                client_id=arguments["client_id"],
                items_data=arguments["items"],
                date_str=arguments.get("date", datetime.now().strftime("%Y-%m-%d")),
                payment_days=arguments.get("payment_days", 30),
                visible_subject=arguments.get("visible_subject", ""),
                revenue_center=arguments.get("revenue_center"),
            )
            if error:
                return [TextContent(type="text", text=json.dumps({"success": False, "error": error}, ensure_ascii=False))]
            result["message"] = f"Autofattura per fornitore #{result['number']} creata come bozza. SDI: {result['ei_code']}. Usa send_to_sdi per inviarla."
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "create_credit_note":
            result, error = build_issued_document(
                doc_type="credit_note",
                client_id=arguments["client_id"],
                items_data=arguments["items"],
                date_str=arguments.get("date", datetime.now().strftime("%Y-%m-%d")),
                payment_days=arguments.get("payment_days", 30),
                visible_subject=arguments.get("visible_subject", ""),
                negate_prices=True,
                source_invoice_id=arguments.get("source_invoice_id"),
                revenue_center=arguments.get("revenue_center"),
            )
            if error:
                return [TextContent(type="text", text=json.dumps({"success": False, "error": error}, ensure_ascii=False))]
            msg = f"NDC #{result['number']} creata come bozza. Totale: {result['total']}."
            if result.get("linked_to_invoice"):
                msg += f" Collegata a fattura ID {result['linked_to_invoice']}."
            msg += " Usa send_to_sdi per inviarla."
            result["message"] = msg
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "create_proforma":
            result, error = build_issued_document(
                doc_type="proforma",
                client_id=arguments["client_id"],
                items_data=arguments["items"],
                date_str=arguments.get("date", datetime.now().strftime("%Y-%m-%d")),
                payment_days=arguments.get("payment_days", 30),
                visible_subject=arguments.get("visible_subject", ""),
                revenue_center=arguments.get("revenue_center"),
            )
            if error:
                return [TextContent(type="text", text=json.dumps({"success": False, "error": error}, ensure_ascii=False))]
            result["message"] = f"Proforma #{result['number']} creata come bozza. Non inviabile allo SDI."
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "convert_proforma_to_invoice":
            doc_id = arguments["document_id"]
            keep_proforma = arguments.get("keep_proforma", False)

            orig_resp = issued_api.get_issued_document(
                company_id=COMPANY_ID, document_id=doc_id, fieldset="detailed"
            )
            orig = orig_resp.data.to_dict()

            if orig.get("type") != "proforma":
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Il documento {doc_id} non è una proforma (tipo: {orig.get('type')})"
                }, ensure_ascii=False))]

            client_id = orig.get("entity", {}).get("id")
            client_data = get_client_by_id(client_id) if client_id else None
            entity = build_entity_from_client(client_id, client_data) if (client_id and client_data) else orig.get("entity", {})

            date_str = arguments.get("date") or str(orig.get("date", datetime.now().strftime("%Y-%m-%d")))

            items_list = []
            for i in orig.get("items_list", []):
                items_list.append({
                    "name": i.get("name", ""),
                    "description": i.get("description", ""),
                    "qty": i.get("qty"),
                    "net_price": abs(i.get("net_price", 0)),
                    "vat": {"id": 0, "value": i.get("vat", {}).get("value", 22)}
                })

            orig_payments = orig.get("payments_list", [{}])
            payment_days = orig_payments[0].get("payment_terms", {}).get("days", 30) if orig_payments else 30

            invoice_date = datetime.strptime(date_str[:10], "%Y-%m-%d")
            due_date = invoice_date + timedelta(days=payment_days)
            total_gross = sum(i["qty"] * i["net_price"] * (1 + i["vat"]["value"] / 100) for i in items_list)

            revenue_center = arguments.get("revenue_center") or orig.get("rc_center")
            if revenue_center:
                known = fetch_revenue_centers(company_id=COMPANY_ID)
                if revenue_center not in known:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"revenue_center '{revenue_center}' non esiste. Disponibili: {known}."
                    }, ensure_ascii=False))]

            body_data = {
                "type": "invoice",
                "e_invoice": True,
                "ei_data": {"payment_method": "MP05"},
                "entity": entity,
                "date": date_str[:10],
                "visible_subject": orig.get("visible_subject", ""),
                "items_list": items_list,
                "payments_list": [{
                    "amount": round(total_gross, 2),
                    "due_date": due_date.strftime("%Y-%m-%d"),
                    "status": "not_paid",
                    "payment_terms": {"days": payment_days, "type": "standard"}
                }]
            }
            if revenue_center:
                body_data["rc_center"] = revenue_center
            body = {"data": body_data}

            response = issued_api.create_issued_document(
                company_id=COMPANY_ID, create_issued_document_request=body
            )
            d = response.data.to_dict()

            if not keep_proforma:
                issued_api.delete_issued_document(company_id=COMPANY_ID, document_id=doc_id)

            result = {
                "success": True,
                "invoice_id": d.get("id"),
                "invoice_number": d.get("number"),
                "date": date_str[:10],
                "due_date": due_date.strftime("%Y-%m-%d"),
                "client": (client_data or {}).get("name", entity.get("name", "")),
                "ei_code": entity.get("ei_code", "N/A"),
                "total": round(total_gross, 2),
                "proforma_deleted": not keep_proforma,
                "message": f"Fattura #{d.get('number')} creata da proforma #{orig.get('number')}. {'Proforma eliminata.' if not keep_proforma else 'Proforma mantenuta.'} Usa send_to_sdi per inviarla."
            }
            if revenue_center:
                result["revenue_center"] = revenue_center
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "update_document":
            doc_id = arguments["document_id"]

            orig_resp = issued_api.get_issued_document(
                company_id=COMPANY_ID, document_id=doc_id, fieldset="detailed"
            )
            orig = orig_resp.data.to_dict()

            current_status = orig.get("ei_status")
            if current_status and current_status not in [None, "not_sent"]:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Impossibile modificare: documento già inviato allo SDI. Stato: {current_status}"
                }, ensure_ascii=False))]

            doc_type = orig.get("type", "invoice")
            is_credit_note = (doc_type == "credit_note")

            date_str = arguments.get("date") or str(orig.get("date", datetime.now().strftime("%Y-%m-%d")))
            visible_subject = arguments.get("visible_subject") if "visible_subject" in arguments else (orig.get("visible_subject") or "")

            if "items" in arguments:
                items_list = build_items_list(arguments["items"], negate=False)
            else:
                items_list = []
                for i in orig.get("items_list", []):
                    items_list.append({
                        "name": i.get("name", ""),
                        "description": i.get("description", ""),
                        "qty": i.get("qty"),
                        "net_price": abs(i.get("net_price", 0)),
                        "vat": {"id": 0, "value": i.get("vat", {}).get("value", 22)}
                    })

            if "payment_days" in arguments:
                payment_days = arguments["payment_days"]
            else:
                orig_payments = orig.get("payments_list", [{}])
                payment_days = orig_payments[0].get("payment_terms", {}).get("days", 30) if orig_payments else 30

            invoice_date = datetime.strptime(date_str[:10], "%Y-%m-%d")
            due_date = invoice_date + timedelta(days=payment_days)
            total_abs = sum(
                abs(i["qty"] * i["net_price"]) * (1 + i["vat"]["value"] / 100)
                for i in items_list
            )
            result_total = -total_abs if is_credit_note else total_abs

            client_id = orig.get("entity", {}).get("id")
            client_data = get_client_by_id(client_id) if client_id else None
            entity = build_entity_from_client(client_id, client_data) if (client_id and client_data) else orig.get("entity", {})

            if "revenue_center" in arguments:
                revenue_center = arguments["revenue_center"]
            else:
                revenue_center = orig.get("rc_center")
            if revenue_center:
                known = fetch_revenue_centers(company_id=COMPANY_ID)
                if revenue_center not in known:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"revenue_center '{revenue_center}' non esiste. Disponibili: {known}."
                    }, ensure_ascii=False))]

            body_data = {
                "type": doc_type,
                "entity": entity,
                "date": date_str[:10],
                "visible_subject": visible_subject,
                "items_list": items_list,
                "payments_list": [{
                    "amount": round(total_abs, 2),
                    "due_date": due_date.strftime("%Y-%m-%d"),
                    "status": "not_paid",
                    "payment_terms": {"days": payment_days, "type": "standard"}
                }]
            }
            if revenue_center:
                body_data["rc_center"] = revenue_center
            if doc_type in ("invoice", "credit_note"):
                body_data["e_invoice"] = True
                body_data["ei_data"] = {"payment_method": "MP05"}
            if orig.get("original_document"):
                body_data["original_document"] = orig["original_document"]

            response = issued_api.modify_issued_document(
                company_id=COMPANY_ID,
                document_id=doc_id,
                modify_issued_document_request={"data": body_data}
            )
            d = response.data.to_dict()

            result = {
                "success": True,
                "id": d.get("id"),
                "number": d.get("number"),
                "date": str(d.get("date", "")),
                "due_date": due_date.strftime("%Y-%m-%d"),
                "client": (client_data or {}).get("name", entity.get("name", "")),
                "total": round(result_total, 2),
                "type": doc_type,
                "status": "bozza",
                "message": f"Documento #{d.get('number')} aggiornato con successo."
            }
            if revenue_center:
                result["revenue_center"] = revenue_center
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "duplicate_invoice":
            source_id = arguments["source_document_id"]
            new_date_str = arguments.get("new_date", datetime.now().strftime("%Y-%m-%d"))
            desc_replace = arguments.get("description_replace", {})
            payment_days_override = arguments.get("payment_days")

            response = issued_api.get_issued_document(
                company_id=COMPANY_ID, document_id=source_id, fieldset="detailed"
            )
            orig = response.data.to_dict()

            client_id = orig.get("entity", {}).get("id")
            client_data = get_client_by_id(client_id) if client_id else None
            entity = build_entity_from_client(client_id, client_data) if (client_id and client_data) else orig.get("entity", {})

            items_list = []
            for i in orig.get("items_list", []):
                iname = i.get("name", "")
                idesc = i.get("description", "")
                if desc_replace.get("old") and desc_replace.get("new"):
                    iname = iname.replace(desc_replace["old"], desc_replace["new"])
                    idesc = idesc.replace(desc_replace["old"], desc_replace["new"])
                items_list.append({
                    "name": iname, "description": idesc,
                    "qty": i.get("qty"), "net_price": i.get("net_price"),
                    "vat": {"id": 0, "value": i.get("vat", {}).get("value", 22)}
                })

            visible_subject = orig.get("visible_subject", "")
            if desc_replace.get("old") and desc_replace.get("new"):
                visible_subject = visible_subject.replace(desc_replace["old"], desc_replace["new"])

            invoice_date = datetime.strptime(new_date_str, "%Y-%m-%d")
            if payment_days_override is not None:
                payment_days = payment_days_override
            else:
                orig_payments = orig.get("payments_list", [{}])
                payment_days = orig_payments[0].get("payment_terms", {}).get("days", 30) if orig_payments else 30

            due_date = invoice_date + timedelta(days=payment_days)
            total_gross = sum(i["qty"] * i["net_price"] * (1 + i["vat"]["value"] / 100) for i in items_list)

            revenue_center = arguments.get("revenue_center") or orig.get("rc_center")
            if revenue_center:
                known = fetch_revenue_centers(company_id=COMPANY_ID)
                if revenue_center not in known:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"revenue_center '{revenue_center}' non esiste. Disponibili: {known}."
                    }, ensure_ascii=False))]

            body_data = {
                "type": "invoice", "e_invoice": True, "ei_data": {"payment_method": "MP05"},
                "entity": entity, "date": new_date_str, "visible_subject": visible_subject,
                "items_list": items_list,
                "payments_list": [{"amount": round(total_gross, 2),
                                   "due_date": due_date.strftime("%Y-%m-%d"),
                                   "status": "not_paid",
                                   "payment_terms": {"days": payment_days, "type": "standard"}}]
            }
            if revenue_center:
                body_data["rc_center"] = revenue_center
            body = {"data": body_data}
            response = issued_api.create_issued_document(
                company_id=COMPANY_ID, create_issued_document_request=body
            )
            d = response.data.to_dict()
            result = {
                "success": True, "id": d.get("id"), "number": d.get("number"),
                "date": str(d.get("date", "")), "due_date": due_date.strftime("%Y-%m-%d"),
                "client": (client_data or {}).get("name", entity.get("name", "")),
                "ei_code": entity.get("ei_code", "N/A"), "total": round(total_gross, 2),
                "source_invoice": orig.get("number"), "status": "bozza",
                "message": f"Fattura #{d.get('number')} creata come bozza (duplicata da #{orig.get('number')}). Scadenza: {due_date.strftime('%d/%m/%Y')}."
            }
            if revenue_center:
                result["revenue_center"] = revenue_center
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "delete_invoice":
            doc_id = arguments["document_id"]
            check = issued_api.get_issued_document(
                company_id=COMPANY_ID, document_id=doc_id, fieldset="detailed"
            )
            check_data = check.data.to_dict()
            current_status = check_data.get("ei_status")
            if current_status and current_status not in ["null", "not_sent", None]:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Impossibile eliminare: documento già inviato allo SDI. Stato: {current_status}"
                }, ensure_ascii=False))]
            issued_api.delete_issued_document(company_id=COMPANY_ID, document_id=doc_id)
            result = {
                "success": True, "document_id": doc_id,
                "number": check_data.get("number"),
                "client": check_data.get("entity", {}).get("name"),
                "message": f"Documento #{check_data.get('number')} eliminato con successo."
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "send_to_sdi":
            doc_id = arguments["document_id"]
            check = issued_api.get_issued_document(
                company_id=COMPANY_ID, document_id=doc_id, fieldset="detailed"
            )
            check_data = check.data.to_dict()
            current_status = check_data.get("ei_status")
            if current_status and current_status not in ["null", "rejected", None, "not_sent"]:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Documento già inviato o in elaborazione. Stato: {current_status}"
                }, ensure_ascii=False))]
            einvoice_api.send_e_invoice(
                company_id=COMPANY_ID, document_id=doc_id,
                send_e_invoice_request={"data": {"withholding_tax_causal": None}}
            )
            result = {
                "success": True, "document_id": doc_id,
                "number": check_data.get("number"),
                "client": check_data.get("entity", {}).get("name"),
                "message": f"Fattura #{check_data.get('number')} inviata allo SDI con successo!"
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "get_invoice_status":
            doc_id = arguments["document_id"]
            response = issued_api.get_issued_document(
                company_id=COMPANY_ID, document_id=doc_id, fieldset="detailed"
            )
            d = response.data.to_dict()
            ei_status = d.get("ei_status")
            status_map = {
                None: "Bozza (non inviata)", "not_sent": "Bozza (non inviata)",
                "pending": "In attesa di invio", "sent": "Inviata, in attesa di risposta SDI",
                "delivered": "Consegnata al destinatario", "accepted": "Accettata",
                "rejected": "Rifiutata", "not_delivered": "Non consegnata (messa a disposizione)"
            }
            result = {
                "id": d.get("id"), "number": d.get("number"),
                "client": d.get("entity", {}).get("name"),
                "ei_status": ei_status,
                "ei_status_description": status_map.get(ei_status, ei_status),
                "date": str(d.get("date", ""))
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "send_email":
            if not SENDER_EMAIL:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "❌ Sender email not configured. Open Claude Desktop → Extensions → FattureInCloud → Settings and set the 'Sender email' field, then retry the operation."
                }, ensure_ascii=False))]
            doc_id = arguments["document_id"]
            check = issued_api.get_issued_document(
                company_id=COMPANY_ID, document_id=doc_id, fieldset="detailed"
            )
            check_data = check.data.to_dict()
            recipient_email = arguments.get("recipient_email") or check_data.get("entity", {}).get("email", "")
            if not recipient_email:
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "error": "Nessuna email specificata e cliente senza email in anagrafica"
                }, ensure_ascii=False))]
            email_data = {"data": {
                "sender_email": SENDER_EMAIL, "recipient_email": recipient_email, "cc_email": "",
                "subject": arguments.get("subject") or f"Fattura n. {check_data.get('number')}",
                "body": arguments.get("body") or f"In allegato la fattura n. {check_data.get('number')}.\n\nCordiali saluti.",
                "include": {"document": True, "delivery_note": False, "attachment": False, "accompanying_invoice": False},
                "attach_pdf": True, "send_copy": False
            }}
            issued_api.schedule_email(
                company_id=COMPANY_ID, document_id=doc_id, schedule_email_request=email_data
            )
            result = {
                "success": True, "document_id": doc_id,
                "number": check_data.get("number"), "recipient": recipient_email,
                "message": f"Email con documento #{check_data.get('number')} inviata a {recipient_email}"
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "list_received_documents":
            year = arguments.get("year", datetime.now().year)
            month = arguments.get("month")
            doc_type = arguments.get("type", "expense")
            query = arguments.get("query")
            q = f"date >= '{year}-01-01' and date <= '{year}-12-31'"
            if month:
                last_day = calendar.monthrange(year, month)[1]
                q = f"date >= '{year}-{month:02d}-01' and date <= '{year}-{month:02d}-{last_day}'"
            raw_docs, meta = fetch_all_pages(
                received_api.list_received_documents,
                company_id=COMPANY_ID, type=doc_type, q=q, fieldset="detailed"
            )
            docs = []
            for doc in raw_docs:
                d = doc.to_dict()
                supplier_name = d.get('entity', {}).get('name', '') if d.get('entity') else ''
                desc = d.get('description', '') or ''
                if query and query.lower() not in f"{supplier_name} {desc}".lower():
                    continue
                entry = {
                    "id": d.get("id"), "number": d.get("number"),
                    "date": str(d.get("date", "")), "supplier": supplier_name,
                    "description": desc[:80], "total": d.get('amount_gross') or d.get('amount_net') or 0
                }
                if d.get("rc_center"):
                    entry["cost_center"] = d["rc_center"]
                docs.append(entry)
            result = {
                "count": len(docs),
                "total": meta["total"],
                "returned_count": meta["returned_count"],
                "last_page": meta["last_page"],
                "truncated": meta["truncated"],
                "documents": docs,
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "get_situation":
            year = arguments.get("year", datetime.now().year)
            client_filter = (arguments.get("client_name") or "").lower().strip()
            q = f"date >= '{year}-01-01' and date <= '{year}-12-31'"

            emesse_docs, emesse_meta = fetch_all_pages(
                issued_api.list_issued_documents,
                company_id=COMPANY_ID, type="invoice", q=q, fieldset="detailed"
            )
            ndc_docs, ndc_meta = fetch_all_pages(
                issued_api.list_issued_documents,
                company_id=COMPANY_ID, type="credit_note", q=q, fieldset="detailed"
            )

            totale_fatturato = totale_incassato = totale_ndc = 0
            fatture_non_pagate = []

            for doc in emesse_docs:
                d = doc.to_dict()
                client_name = d.get('entity', {}).get('name', '') if d.get('entity') else ''
                if client_filter and client_filter not in client_name.lower():
                    continue
                totale_fatturato += get_total_from_doc(d)
                for p in d.get('payments_list', []):
                    status = str(p.get('status', '')).replace('IssuedDocumentStatus.', '')
                    if status == 'paid':
                        totale_incassato += p.get('amount', 0)
                    elif status == 'not_paid':
                        fatture_non_pagate.append({
                            "number": d.get("number"),
                            "client": client_name,
                            "amount": p.get('amount', 0),
                            "due_date": str(p.get('due_date', ''))
                        })

            for doc in ndc_docs:
                d = doc.to_dict()
                client_name = d.get('entity', {}).get('name', '') if d.get('entity') else ''
                if client_filter and client_filter not in client_name.lower():
                    continue
                totale_ndc += abs(get_total_from_doc(d))

            fatturato_netto = totale_fatturato - totale_ndc

            totale_costi = 0
            costi_meta = {"truncated": False}
            if not client_filter:
                ricevute_docs, costi_meta = fetch_all_pages(
                    received_api.list_received_documents,
                    company_id=COMPANY_ID, type="expense", q=q, fieldset="detailed"
                )
                totale_costi = sum(
                    d.to_dict().get('amount_gross') or d.to_dict().get('amount_net') or 0
                    for d in ricevute_docs
                )

            fatture_non_pagate.sort(key=lambda x: x.get('due_date', ''))
            result = {
                "anno": year,
                "filtro_cliente": client_filter or None,
                "fatturato_lordo": round(totale_fatturato, 2),
                "note_credito": round(totale_ndc, 2),
                "fatturato_netto": round(fatturato_netto, 2),
                "incassato": round(totale_incassato, 2),
                "da_incassare": round(fatturato_netto - totale_incassato, 2),
                "costi_totali": round(totale_costi, 2) if not client_filter else "N/A (filtro cliente attivo)",
                "margine_lordo": round(fatturato_netto - totale_costi, 2) if not client_filter else "N/A",
                "prossime_scadenze": fatture_non_pagate[:10]
            }
            # If any underlying list hit the pagination cap these totals understate
            # reality — flag it loudly rather than letting the summary look complete.
            if emesse_meta["truncated"] or ndc_meta["truncated"] or costi_meta["truncated"]:
                result["truncated"] = True
                result["warning"] = (
                    f"Risultato parziale: superato il limite di {MAX_LIST_PAGES} pagine "
                    "su almeno una lista; i totali sottostimano i valori reali."
                )
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "check_numeration":
            year = arguments.get("year", datetime.now().year)
            q = f"date >= '{year}-01-01' and date <= '{year}-12-31'"
            raw_docs, num_meta = fetch_all_pages(
                issued_api.list_issued_documents,
                company_id=COMPANY_ID, type="invoice", q=q
            )
            docs = [d.to_dict() for d in raw_docs]
            if not docs:
                return [TextContent(type="text", text=json.dumps({
                    "year": year, "status": "Nessuna fattura trovata per questo anno"
                }, ensure_ascii=False))]
            numbers = sorted(set(
                d.get("number") for d in docs
                if d.get("number") is not None and d.get("number") > 0
            ))
            gaps = []
            if numbers:
                if numbers[0] != 1:
                    gaps.append({"type": "start", "expected": 1, "actual": numbers[0],
                                 "missing": list(range(1, numbers[0])),
                                 "note": f"La numerazione parte da {numbers[0]} invece che da 1"})
                for i in range(len(numbers) - 1):
                    if numbers[i + 1] - numbers[i] > 1:
                        missing = list(range(numbers[i] + 1, numbers[i + 1]))
                        gaps.append({"type": "gap", "after": numbers[i], "before": numbers[i + 1],
                                     "missing": missing,
                                     "note": f"Mancano i numeri {missing} tra fattura {numbers[i]} e {numbers[i+1]}"})
            result = {
                "year": year, "total_invoices": len(numbers),
                "first_number": numbers[0] if numbers else None,
                "last_number": numbers[-1] if numbers else None,
                "continuous": len(gaps) == 0,
                "status": "✓ Numerazione continua" if len(gaps) == 0 else f"⚠ Trovati {len(gaps)} problemi",
                "gaps": gaps
            }
            # Truncated input would invent false "gaps" for the unread tail — say so.
            if num_meta["truncated"]:
                result["truncated"] = True
                result["warning"] = (
                    f"Risultato parziale: superato il limite di {MAX_LIST_PAGES} pagine; "
                    "i 'gaps' oltre l'ultima pagina letta non sono affidabili."
                )
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "list_cost_centers":
            cost = fetch_cost_centers(company_id=COMPANY_ID)
            revenue = fetch_revenue_centers(company_id=COMPANY_ID)
            centers = sorted(set(cost) | set(revenue))
            return [TextContent(type="text", text=json.dumps(centers, indent=2, ensure_ascii=False))]

        elif name == "list_payment_accounts":
            accounts = fetch_payment_accounts(company_id=COMPANY_ID)
            result = [
                {"id": a.get("id"), "name": a.get("name"), "iban": a.get("iban"),
                 "type": a.get("type"), "virtual": a.get("virtual")}
                for a in accounts
            ]
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "register_payment":
            document_id = arguments["document_id"]
            account_id = arguments["payment_account_id"]
            document_type = arguments.get("document_type", "issued")
            paid_date = arguments.get("paid_date") or datetime.now().strftime("%Y-%m-%d")
            amount = arguments.get("amount")

            if document_type not in ("issued", "received"):
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "error": "document_type deve essere 'issued' o 'received'"
                }, ensure_ascii=False))]
            try:
                datetime.strptime(paid_date, "%Y-%m-%d")
            except ValueError:
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "error": f"paid_date deve essere in formato YYYY-MM-DD (ricevuto: {paid_date})"
                }, ensure_ascii=False))]

            # Validate the payment account up front so we never attach a bogus id.
            accounts = fetch_payment_accounts(company_id=COMPANY_ID)
            valid_ids = [a.get("id") for a in accounts]
            if account_id not in valid_ids:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"payment_account_id {account_id} non esiste. Conti disponibili: "
                             + str([{"id": a.get("id"), "name": a.get("name")} for a in accounts])
                             + ". Usa list_payment_accounts."
                }, ensure_ascii=False))]

            if document_type == "received":
                resp = received_api.get_received_document(
                    company_id=COMPANY_ID, document_id=document_id, fieldset="detailed"
                )
            else:
                resp = issued_api.get_issued_document(
                    company_id=COMPANY_ID, document_id=document_id, fieldset="detailed"
                )
            orig = resp.data.to_dict()
            orig_payments = orig.get("payments_list") or []
            if not orig_payments:
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "error": "Il documento non ha rate di pagamento da saldare."
                }, ensure_ascii=False))]

            new_list, settled, settled_amount, err = _settle_payments(
                orig_payments, paid_date, account_id, amount
            )
            if err:
                return [TextContent(type="text", text=json.dumps({"success": False, "error": err}, ensure_ascii=False))]

            if settled == 0:
                return [TextContent(type="text", text=json.dumps({
                    "success": True, "document_id": document_id, "document_type": document_type,
                    "settled_installments": 0, "settled_amount": 0, "remaining_amount": 0,
                    "fully_paid": True, "message": "Documento già completamente saldato: nessuna modifica."
                }, ensure_ascii=False))]

            body = {"data": {"payments_list": new_list}}
            if document_type == "received":
                upd = received_api.modify_received_document(
                    company_id=COMPANY_ID, document_id=document_id, modify_received_document_request=body
                )
            else:
                upd = issued_api.modify_issued_document(
                    company_id=COMPANY_ID, document_id=document_id, modify_issued_document_request=body
                )
            d = upd.data.to_dict()
            remaining = sum(
                p.get("amount", 0) or 0
                for p in (d.get("payments_list") or [])
                if _normalize_status(p.get("status")) != "paid"
            )
            result = {
                "success": True,
                "document_id": document_id,
                "document_type": document_type,
                "paid_date": paid_date,
                "payment_account_id": account_id,
                "settled_installments": settled,
                "settled_amount": settled_amount,
                "remaining_amount": round(remaining, 2),
                "fully_paid": remaining <= 0.005,
                "message": f"Registrato pagamento di {settled_amount} su {settled} rata/e. "
                           f"Residuo: {round(remaining, 2)}.",
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "change_payment_account":
            document_id = arguments["document_id"]
            to_account_id = arguments["to_payment_account_id"]
            from_account_id = arguments.get("from_payment_account_id")
            payment_id = arguments.get("payment_id")
            document_type = arguments.get("document_type", "received")
            preview = bool(arguments.get("preview", False))

            if document_type not in ("issued", "received"):
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "error": "document_type deve essere 'issued' o 'received'"
                }, ensure_ascii=False))]
            # Exactly one selector: bulk (from_payment_account_id) XOR surgical (payment_id).
            if (from_account_id is None) == (payment_id is None):
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "Specifica esattamente uno tra from_payment_account_id (sposta tutte "
                             "le righe pagate su quel conto) e payment_id (una sola riga).",
                }, ensure_ascii=False))]

            # Validate the destination account up front so we never attach a bogus id.
            accounts = fetch_payment_accounts(company_id=COMPANY_ID)
            valid_ids = [a.get("id") for a in accounts]
            if to_account_id not in valid_ids:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"to_payment_account_id {to_account_id} non esiste. Conti disponibili: "
                             + str([{"id": a.get("id"), "name": a.get("name")} for a in accounts])
                             + ". Usa list_payment_accounts.",
                }, ensure_ascii=False))]
            if from_account_id is not None and from_account_id == to_account_id:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "from_payment_account_id e to_payment_account_id coincidono: "
                             "nulla da spostare.",
                }, ensure_ascii=False))]

            if document_type == "received":
                resp = received_api.get_received_document(
                    company_id=COMPANY_ID, document_id=document_id, fieldset="detailed"
                )
            else:
                resp = issued_api.get_issued_document(
                    company_id=COMPANY_ID, document_id=document_id, fieldset="detailed"
                )
            orig_payments = resp.data.to_dict().get("payments_list") or []

            new_list, changed = _repoint_payments(
                orig_payments, to_account_id=to_account_id,
                from_account_id=from_account_id, payment_id=payment_id,
            )

            if not changed:
                sel = (f"conto {from_account_id}" if from_account_id is not None
                       else f"payment_id {payment_id}")
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "document_id": document_id, "document_type": document_type,
                    "changed_count": 0,
                    "error": f"Nessun pagamento da spostare ({sel}). Solo le righe pagate hanno "
                             "un conto associato; verifica che il documento sia già saldato su "
                             "quel conto.",
                }, ensure_ascii=False))]

            if preview:
                return [TextContent(type="text", text=json.dumps({
                    "success": True, "preview": True, "document_id": document_id,
                    "document_type": document_type, "to_payment_account_id": to_account_id,
                    "changed_count": len(changed), "changed": changed,
                    "message": f"Anteprima: {len(changed)} pagamento/i verrebbe/ro spostato/i sul "
                               f"conto {to_account_id}. Nessuna modifica effettuata.",
                }, indent=2, ensure_ascii=False))]

            body = {"data": {"payments_list": new_list}}
            if document_type == "received":
                received_api.modify_received_document(
                    company_id=COMPANY_ID, document_id=document_id, modify_received_document_request=body
                )
            else:
                issued_api.modify_issued_document(
                    company_id=COMPANY_ID, document_id=document_id, modify_issued_document_request=body
                )
            return [TextContent(type="text", text=json.dumps({
                "success": True, "document_id": document_id, "document_type": document_type,
                "to_payment_account_id": to_account_id,
                "changed_count": len(changed), "changed": changed,
                "message": f"Spostato/i {len(changed)} pagamento/i sul conto {to_account_id}.",
            }, indent=2, ensure_ascii=False))]

        elif name == "get_received_document":
            doc_id = arguments["document_id"]
            response = received_api.get_received_document(
                company_id=COMPANY_ID, document_id=doc_id, fieldset="detailed"
            )
            d = response.data.to_dict()
            items = []
            for i in d.get("items_list", []) or []:
                items.append({
                    "name": i.get("name"),
                    "description": i.get("description"),
                    "qty": i.get("qty"),
                    "net_price": i.get("net_price", 0),
                    "vat": i.get("vat", {}).get("value") if i.get("vat") else None
                })
            payments = []
            for p in d.get("payments_list", []) or []:
                payments.append({
                    "amount": p.get("amount"),
                    "due_date": str(p.get("due_date", "")),
                    "status": str(p.get("status", "")).replace("ReceivedDocumentStatus.", ""),
                    "paid_date": str(p.get("paid_date", "")) if p.get("paid_date") else None,
                })
            result = {
                "id": d.get("id"),
                "type": d.get("type"),
                "number": d.get("invoice_number"),
                "date": str(d.get("date", "")),
                "supplier": d.get("entity", {}).get("name") if d.get("entity") else None,
                "supplier_vat": d.get("entity", {}).get("vat_number") if d.get("entity") else None,
                "description": d.get("description"),
                "category": d.get("category"),
                "amount_net": d.get("amount_net"),
                "amount_vat": d.get("amount_vat"),
                "amount_gross": d.get("amount_gross"),
                "items": items,
                "payments": payments,
            }
            if d.get("rc_center"):
                result["cost_center"] = d["rc_center"]
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "create_received_document":
            doc_type = arguments.get("type", "expense")
            valid_received_types = ("expense", "passive_credit_note", "passive_delivery_note", "self_invoice")
            if doc_type not in valid_received_types:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"type '{doc_type}' non valido. Valori ammessi: {list(valid_received_types)}."
                }, ensure_ascii=False))]

            cost_center = arguments.get("cost_center")
            if cost_center:
                known = fetch_cost_centers(company_id=COMPANY_ID)
                if cost_center not in known:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"cost_center '{cost_center}' non esiste. Disponibili: {known}."
                    }, ensure_ascii=False))]

            date_str = arguments.get("date", datetime.now().strftime("%Y-%m-%d"))
            amount_net = arguments["amount_net"]
            amount_vat = arguments.get("amount_vat", 0)

            entity = {"name": arguments["supplier_name"]}
            if arguments.get("supplier_vat_number"):
                entity["vat_number"] = arguments["supplier_vat_number"]

            body_data = {
                "type": doc_type,
                "entity": entity,
                "date": date_str,
                "amount_net": amount_net,
                "amount_vat": amount_vat,
                "amount_gross": amount_net + amount_vat,
            }
            if arguments.get("category"):
                body_data["category"] = arguments["category"]
            if arguments.get("description"):
                body_data["description"] = arguments["description"]
            if cost_center:
                body_data["rc_center"] = cost_center

            response = received_api.create_received_document(
                company_id=COMPANY_ID,
                create_received_document_request={"data": body_data}
            )
            d = response.data.to_dict()
            result = {
                "success": True,
                "id": d.get("id"),
                "type": d.get("type"),
                "supplier": d.get("entity", {}).get("name") if d.get("entity") else arguments["supplier_name"],
                "date": str(d.get("date", "")),
                "amount_gross": d.get("amount_gross") or (amount_net + amount_vat),
                "message": f"Documento ricevuto creato (ID {d.get('id')}).",
            }
            if cost_center:
                result["cost_center"] = cost_center
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "update_received_document":
            document_id = arguments["document_id"]
            new_date = arguments.get("date")
            if new_date is not None:
                try:
                    datetime.strptime(new_date, "%Y-%m-%d")
                except ValueError:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"date deve essere in formato YYYY-MM-DD (ricevuto: {new_date})"
                    }, ensure_ascii=False))]
            new_cc = arguments.get("cost_center")
            if new_cc:
                known = fetch_cost_centers(company_id=COMPANY_ID)
                if new_cc not in known:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"cost_center '{new_cc}' non esiste. Disponibili: {known}."
                    }, ensure_ascii=False))]
            try:
                orig_resp = received_api.get_received_document(
                    company_id=COMPANY_ID, document_id=document_id, fieldset="detailed"
                )
                orig = orig_resp.data.to_dict()
            except ApiException:
                return [TextContent(type="text", text=json.dumps(
                    {"success": False, "error": f"Documento ricevuto {document_id} non trovato"},
                    ensure_ascii=False))]

            # This simple editor rebuilds the document from scalar fields. A doc with
            # detailed line items would have them WIPED by the FIC replace-on-modify, so
            # refuse rather than silently destroy the item breakdown.
            if orig.get("items_list"):
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Il documento {document_id} ha righe dettagliate (items_list): "
                             "modificalo dall'interfaccia FattureInCloud per non perderle."
                }, ensure_ascii=False))]

            data = {}
            if orig.get("type"):
                data["type"] = _normalize_status(orig.get("type"))
            orig_entity = orig.get("entity") or {}
            entity = {"name": arguments.get("supplier_name", orig_entity.get("name"))}
            vat = arguments.get("supplier_vat_number", orig_entity.get("vat_number"))
            if vat:
                entity["vat_number"] = vat
            data["entity"] = entity
            data["date"] = new_date or str(orig.get("date", ""))[:10]
            amount_net = arguments.get("amount_net", orig.get("amount_net"))
            amount_vat = arguments.get("amount_vat", orig.get("amount_vat"))
            if amount_net is not None:
                data["amount_net"] = amount_net
            if amount_vat is not None:
                data["amount_vat"] = amount_vat
            if amount_net is not None and amount_vat is not None:
                data["amount_gross"] = round(amount_net + amount_vat, 2)
            elif orig.get("amount_gross") is not None:
                data["amount_gross"] = orig.get("amount_gross")
            category = arguments.get("category", orig.get("category"))
            if category:
                data["category"] = category
            description = arguments.get("description", orig.get("description"))
            if description:
                data["description"] = description
            rc_center = new_cc if new_cc else orig.get("rc_center")
            if rc_center:
                data["rc_center"] = rc_center

            # FIC modify REPLACES the resource, so the existing installment schedule must be
            # re-sent or it is wiped. Preserve every line (id kept). If the gross changed and
            # there is a single installment, keep it consistent with the new total; with
            # multiple installments refuse (the split must be managed via register_payment/UI).
            orig_payments = orig.get("payments_list") or []
            if orig_payments:
                old_gross = orig.get("amount_gross")
                new_gross = data.get("amount_gross")
                gross_changed = (
                    new_gross is not None and old_gross is not None
                    and round(new_gross, 2) != round(old_gross, 2)
                )
                if gross_changed and len(orig_payments) > 1:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"Il documento {document_id} ha più rate: cambiare il totale "
                                 "richiede di gestire le rate via register_payment o dalla UI FIC."
                    }, ensure_ascii=False))]
                preserved = []
                for p in orig_payments:
                    line = {
                        "amount": p.get("amount", 0),
                        "due_date": str(p.get("due_date", ""))[:10],
                        "status": _normalize_status(p.get("status")) or "not_paid",
                    }
                    if p.get("id"):
                        line["id"] = p["id"]
                    if p.get("paid_date"):
                        line["paid_date"] = str(p["paid_date"])[:10]
                    pa = p.get("payment_account")
                    if isinstance(pa, dict) and pa.get("id"):
                        line["payment_account"] = {"id": pa["id"]}
                    pt = p.get("payment_terms")
                    if isinstance(pt, dict):
                        line["payment_terms"] = {"days": pt.get("days", 0),
                                                 "type": pt.get("type", "standard")}
                    preserved.append(line)
                if gross_changed and len(preserved) == 1:
                    preserved[0]["amount"] = data["amount_gross"]
                data["payments_list"] = preserved

            response = received_api.modify_received_document(
                company_id=COMPANY_ID, document_id=document_id,
                modify_received_document_request={"data": data}
            )
            d = response.data.to_dict()
            result = {
                "success": True,
                "id": d.get("id"),
                "type": _normalize_status(d.get("type")),
                "supplier": d.get("entity", {}).get("name") if d.get("entity") else None,
                "date": str(d.get("date", "")),
                "amount_gross": d.get("amount_gross"),
                "message": f"Documento ricevuto {document_id} aggiornato.",
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "delete_received_document":
            document_id = arguments["document_id"]
            try:
                received_api.delete_received_document(
                    company_id=COMPANY_ID, document_id=document_id
                )
            except ApiException as exc:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Impossibile eliminare il documento {document_id}: {exc.status or ''} "
                             f"(non trovato o non eliminabile)."
                }, ensure_ascii=False))]
            return [TextContent(type="text", text=json.dumps({
                "success": True, "document_id": document_id,
                "message": f"Documento ricevuto {document_id} eliminato."
            }, ensure_ascii=False))]

        elif name == "list_f24":
            year = arguments.get("year")
            month = arguments.get("month")
            raw, meta = fetch_all_pages(taxes_api.list_f24, company_id=COMPANY_ID)
            rows = []
            for it in raw:
                d = it.to_dict()
                if not _in_period(d.get("due_date"), year, month):
                    continue
                rows.append({
                    "id": d.get("id"),
                    "due_date": str(d.get("due_date", "")),
                    "amount": d.get("amount"),
                    "status": _normalize_status(d.get("status")) or None,
                    "description": d.get("description"),
                    "payment_account": _account_ref(d.get("payment_account")),
                })
            result = {
                "count": len(rows),
                "total": meta["total"],
                "returned_count": meta["returned_count"],
                "last_page": meta["last_page"],
                "truncated": meta["truncated"],
                "f24": rows,
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "list_receipts":
            year = arguments.get("year")
            month = arguments.get("month")
            raw, meta = fetch_all_pages(receipts_api.list_receipts, company_id=COMPANY_ID)
            rows = []
            for it in raw:
                d = it.to_dict()
                if not _in_period(d.get("date"), year, month):
                    continue
                rows.append({
                    "id": d.get("id"),
                    "date": str(d.get("date", "")),
                    "number": d.get("number"),
                    "numeration": d.get("numeration"),
                    "type": _normalize_status(d.get("type")) or None,
                    "amount_net": d.get("amount_net"),
                    "amount_vat": d.get("amount_vat"),
                    "amount_gross": d.get("amount_gross"),
                    "description": d.get("description"),
                    "payment_account": _account_ref(d.get("payment_account")),
                    "rc_center": d.get("rc_center"),
                })
            result = {
                "count": len(rows),
                "total": meta["total"],
                "returned_count": meta["returned_count"],
                "last_page": meta["last_page"],
                "truncated": meta["truncated"],
                "receipts": rows,
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "list_cashbook_entries":
            date_from = arguments.get("date_from")
            date_to = arguments.get("date_to")
            for label, val in (("date_from", date_from), ("date_to", date_to)):
                if not val:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False, "error": f"{label} è obbligatoria (formato YYYY-MM-DD)."
                    }, ensure_ascii=False))]
                try:
                    datetime.strptime(val, "%Y-%m-%d")
                except ValueError:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"{label} deve essere in formato YYYY-MM-DD (ricevuto: {val})"
                    }, ensure_ascii=False))]
            kwargs = {"company_id": COMPANY_ID, "date_from": date_from, "date_to": date_to}
            if arguments.get("type") is not None:
                kwargs["type"] = arguments["type"]
            if arguments.get("payment_account_id") is not None:
                kwargs["payment_account_id"] = arguments["payment_account_id"]
            if arguments.get("year") is not None:
                kwargs["year"] = arguments["year"]
            resp = cashbook_api.list_cashbook_entries(**kwargs)
            kind_filter = arguments.get("kind")
            entries = []
            for item in (resp.data or []):
                norm = _normalize_cashbook_entry(item.to_dict())
                if kind_filter and norm["kind"] != kind_filter:
                    continue
                entries.append(norm)
            result = {"count": len(entries), "entries": entries}
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "get_cashbook_entry":
            entry_id = str(arguments["entry_id"])
            resp = cashbook_api.get_cashbook_entry(company_id=COMPANY_ID, document_id=entry_id)
            return [TextContent(type="text", text=json.dumps(
                _normalize_cashbook_entry(resp.data.to_dict()), indent=2, ensure_ascii=False))]

        elif name == "get_account_balance":
            account_id = arguments["payment_account_id"]
            date_from = arguments.get("date_from")
            date_to = arguments.get("date_to")
            for label, val in (("date_from", date_from), ("date_to", date_to)):
                if not val:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False, "error": f"{label} è obbligatoria (formato YYYY-MM-DD)."
                    }, ensure_ascii=False))]
                try:
                    datetime.strptime(val, "%Y-%m-%d")
                except ValueError:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"{label} deve essere in formato YYYY-MM-DD (ricevuto: {val})"
                    }, ensure_ascii=False))]
            accounts = fetch_payment_accounts(company_id=COMPANY_ID)
            valid = {a.get("id"): a for a in accounts}
            if account_id not in valid:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"payment_account_id {account_id} non esiste. Conti disponibili: "
                             + str([{"id": a.get("id"), "name": a.get("name")} for a in accounts])
                             + ". Usa list_payment_accounts."
                }, ensure_ascii=False))]
            resp = cashbook_api.list_cashbook_entries(
                company_id=COMPANY_ID, date_from=date_from, date_to=date_to,
                payment_account_id=account_id,
            )
            total_in = 0.0
            total_out = 0.0
            entries = []
            for item in (resp.data or []):
                norm = _normalize_cashbook_entry(item.to_dict())
                # Count only the leg that belongs to THIS account: a transfer between two
                # accounts is returned when either leg matches, but only its matching side
                # affects this account's balance.
                if norm["account_in"] and norm["account_in"]["id"] == account_id:
                    total_in += norm["amount_in"] or 0
                if norm["account_out"] and norm["account_out"]["id"] == account_id:
                    total_out += norm["amount_out"] or 0
                entries.append(norm)
            total_in = round(total_in, 2)
            total_out = round(total_out, 2)
            result = {
                "payment_account": {"id": account_id, "name": valid[account_id].get("name")},
                "date_from": date_from,
                "date_to": date_to,
                "total_in": total_in,
                "total_out": total_out,
                "net": round(total_in - total_out, 2),
                "movement_count": len(entries),
                "note": "Saldo di MOVIMENTO lato libro (FIC) nell'intervallo, non un saldo "
                        "bancario reale in tempo reale. Confronta net/movimenti con l'estratto "
                        "conto della banca per riconciliare.",
                "entries": entries,
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "create_cashbook_entry":
            entry_type = arguments["type"]
            amount = arguments["amount"]
            account_id = arguments["payment_account_id"]
            var_date = arguments.get("date") or datetime.now().strftime("%Y-%m-%d")
            description = arguments.get("description", "")
            entity_name = arguments.get("entity_name")
            try:
                datetime.strptime(var_date, "%Y-%m-%d")
            except ValueError:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"date deve essere in formato YYYY-MM-DD (ricevuto: {var_date})"
                }, ensure_ascii=False))]
            accounts = fetch_payment_accounts(company_id=COMPANY_ID)
            valid_ids = [a.get("id") for a in accounts]
            if account_id not in valid_ids:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"payment_account_id {account_id} non esiste. Conti disponibili: "
                             + str([{"id": a.get("id"), "name": a.get("name")} for a in accounts])
                             + ". Usa list_payment_accounts."
                }, ensure_ascii=False))]
            try:
                data = _build_cashbook_data(
                    kind="cashbook", var_date=var_date, description=description,
                    entry_type=entry_type, amount=amount, account_id=account_id,
                    entity_name=entity_name,
                )
            except ValueError as ve:
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "error": str(ve)
                }, ensure_ascii=False))]
            resp = cashbook_api.create_cashbook_entry(
                company_id=COMPANY_ID, create_cashbook_entry_request={"data": data}
            )
            d = resp.data.to_dict()
            result = {
                "success": True,
                "entry": _normalize_cashbook_entry(d),
                "message": f"Voce di prima nota creata (ID {d.get('id')}).",
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "modify_cashbook_entry":
            entry_id = str(arguments["entry_id"])
            resp = cashbook_api.get_cashbook_entry(company_id=COMPANY_ID, document_id=entry_id)
            existing = resp.data.to_dict()
            kind = _normalize_status(existing.get("kind")) or "cashbook"
            if kind != "cashbook":
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Solo le voci manuali (kind=cashbook) sono modificabili; questa è "
                             f"kind={kind} e appartiene al suo documento."
                }, ensure_ascii=False))]
            existing_type = _normalize_status(existing.get("type")) or "in"
            if existing_type == "in":
                existing_amount = existing.get("amount_in")
                existing_account = (existing.get("payment_account_in") or {}).get("id")
            else:
                existing_amount = existing.get("amount_out")
                existing_account = (existing.get("payment_account_out") or {}).get("id")
            var_date = arguments.get("date") or str(existing.get("date", ""))[:10]
            try:
                datetime.strptime(var_date, "%Y-%m-%d")
            except ValueError:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"date deve essere in formato YYYY-MM-DD (ricevuto: {var_date})"
                }, ensure_ascii=False))]
            description = arguments.get("description")
            if description is None:
                description = existing.get("description") or ""
            entity_name = arguments.get("entity_name", existing.get("entity_name"))
            # Any money-leg change requires type + amount + payment_account_id together, so
            # direction/amount/account stay internally consistent; otherwise preserve them.
            money_args = ("type", "amount", "payment_account_id")
            touches_money = any(arguments.get(k) is not None for k in money_args)
            if touches_money:
                if any(arguments.get(k) is None for k in money_args):
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": "Per cambiare importo/direzione servono insieme type, amount e "
                                 "payment_account_id."
                    }, ensure_ascii=False))]
                entry_type = arguments["type"]
                amount = arguments["amount"]
                account_id = arguments["payment_account_id"]
                accounts = fetch_payment_accounts(company_id=COMPANY_ID)
                if account_id not in [a.get("id") for a in accounts]:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"payment_account_id {account_id} non esiste. Conti disponibili: "
                                 + str([{"id": a.get("id"), "name": a.get("name")} for a in accounts])
                                 + ". Usa list_payment_accounts."
                    }, ensure_ascii=False))]
            else:
                entry_type = existing_type
                amount = existing_amount
                account_id = existing_account
                # A stored entry with a missing amount/account is corrupt: don't crash on
                # float(None) and never re-write {"id": null}. Ask for the money leg explicitly.
                if amount is None or account_id is None:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": "La voce esistente ha importo/conto mancante: passa type, amount e "
                                 "payment_account_id per specificarne il movimento."
                    }, ensure_ascii=False))]
            try:
                data = _build_cashbook_data(
                    kind="cashbook", var_date=var_date, description=description,
                    entry_type=entry_type, amount=amount, account_id=account_id,
                    entity_name=entity_name,
                )
            except ValueError as ve:
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "error": str(ve)
                }, ensure_ascii=False))]
            upd = cashbook_api.modify_cashbook_entry(
                company_id=COMPANY_ID, document_id=entry_id,
                modify_cashbook_entry_request={"data": data},
            )
            d = upd.data.to_dict()
            result = {
                "success": True,
                "entry": _normalize_cashbook_entry(d),
                "message": f"Voce di prima nota {entry_id} aggiornata.",
            }
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "delete_cashbook_entry":
            entry_id = str(arguments["entry_id"])
            resp = cashbook_api.get_cashbook_entry(company_id=COMPANY_ID, document_id=entry_id)
            existing = resp.data.to_dict()
            kind = _normalize_status(existing.get("kind")) or "cashbook"
            if kind != "cashbook":
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Solo le voci manuali (kind=cashbook) sono eliminabili; questa è "
                             f"kind={kind}. Gestiscila dal suo documento per non desincronizzare "
                             f"la contabilità."
                }, ensure_ascii=False))]
            cashbook_api.delete_cashbook_entry(company_id=COMPANY_ID, document_id=entry_id)
            return [TextContent(type="text", text=json.dumps({
                "success": True, "entry_id": entry_id,
                "message": f"Voce di prima nota {entry_id} eliminata."
            }, ensure_ascii=False))]

        else:
            return [TextContent(type="text", text=f"Tool '{name}' non trovato")]

    except Exception as e:
        return [TextContent(type="text", text=f"Errore: {str(e)}\n{traceback.format_exc()}")]


async def main():
    async with stdio_server() as (read, write):
        await app.run(read, write, app.create_initialization_options())


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
