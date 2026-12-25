#!/usr/bin/env python3
"""Fatture in Cloud MCP Server - v2.0.0

MCP Server per integrare Fatture in Cloud con Claude AI.
Permette di gestire fatture elettroniche italiane tramite conversazione.

Author: Mediaform s.c.r.l. (https://media-form.it)
License: MIT
"""

import asyncio
import calendar
import contextvars
import hashlib
import ipaddress
import json
import os
import re
import socket
import sys
import urllib.parse
from pathlib import Path
import time
import traceback
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from concurrent.futures import ThreadPoolExecutor
from enum import Enum

import certifi
import urllib3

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
from mcp.shared.exceptions import MCPError
from mcp.types import (CallToolResult, INTERNAL_ERROR, INVALID_PARAMS, ListToolsResult,
                       RequestParams, Tool, TextContent, ToolAnnotations)
from pydantic import ConfigDict
import jsonschema

import auth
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


def _load_dotenv(path: Path) -> None:
    """Load KEY=VALUE pairs from a .env file next to server.py, without
    overriding variables already set. Lets `uv run` start the server on
    Windows, where run.sh is not available."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.removeprefix("export ").strip()
        os.environ.setdefault(key, value.strip().strip("'\""))


_load_dotenv(Path(__file__).resolve().parent / ".env")

ACCESS_TOKEN = os.getenv("FIC_ACCESS_TOKEN", "")
COMPANY_ID = int(os.getenv("FIC_COMPANY_ID", "0"))


def active_company_id() -> int:
    company = auth.current_company.get()
    return COMPANY_ID if company is None else company
SENDER_EMAIL = os.getenv("FIC_SENDER_EMAIL", "")

# Show full tracebacks in tool errors (useful locally); the HTTP server turns this off.
EXPOSE_TRACEBACKS = True
# Set by the HTTP server: hides tools that touch the server's own filesystem.
REMOTE_MODE = False
ATTACHMENT_MAX_BYTES = 20 * 1024 * 1024
ATTACHMENT_FETCH_SECONDS = 60
ATTACHMENT_MAX_REDIRECTS = 3
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _is_public_ip(ip) -> bool:
    """True only for globally routable unicast addresses, IPv4 embedded in IPv6 included."""
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if ip in _NAT64:
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return _is_public_ip(inner)
    return ip.is_global and not ip.is_multicast


def _origin(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    return f"{parts.scheme}://{(parts.hostname or '').lower()}:{port}"


TRUSTED_ATTACHMENT_ORIGINS = {
    _origin(o.strip()) for o in os.getenv("FIC_ATTACHMENT_ORIGINS", "").split(",") if o.strip()
}


def _fetch_attachment(url: str) -> bytes:
    """Download a URL for upload to FIC, refusing any non-public target (SSRF).

    Every hop is resolved, every address checked, and the connection goes to the
    checked address (certificate verified against the hostname), so a DNS answer
    that changes between check and connect cannot reach an internal host.
    The only exception is an origin the operator lists in FIC_ATTACHMENT_ORIGINS,
    such as the deployment's own document store, reached as named.
    shortcut: connects directly and ignores HTTPS_PROXY, add proxy support if a deployment needs egress through one.
    """
    deadline = time.monotonic() + ATTACHMENT_FETCH_SECONDS
    for _ in range(ATTACHMENT_MAX_REDIRECTS + 1):
        parts = urllib.parse.urlsplit(url)
        try:
            port = parts.port
        except ValueError:
            port = -1
        host = parts.hostname
        host_header = host
        if port != -1 and host and parts.username is None and parts.password is None \
                and _origin(url) in TRUSTED_ATTACHMENT_ORIGINS:
            host_header = parts.netloc
            tls = {"cert_reqs": "CERT_REQUIRED", "ca_certs": certifi.where()} if parts.scheme == "https" else {}
            pool = urllib3.connection_from_url(
                url, timeout=urllib3.Timeout(connect=10, read=30), retries=False, maxsize=1, **tls)
        else:
            if (parts.scheme != "https" or not host or parts.username is not None
                    or parts.password is not None or port not in (None, 443)):
                raise ValueError("file_url deve essere un URL https:// sulla porta 443, senza credenziali.")
            try:
                infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            except (socket.gaierror, UnicodeError):
                raise ValueError(f"Host non risolvibile: {host}")
            ips = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
            if not ips or not all(_is_public_ip(ip) for ip in ips):
                raise ValueError(f"file_url punta a un indirizzo non pubblico: {host}")
            pool = urllib3.HTTPSConnectionPool(
                str(ips[0]), 443, server_hostname=host, assert_hostname=host,
                cert_reqs="CERT_REQUIRED", ca_certs=certifi.where(),
                timeout=urllib3.Timeout(connect=10, read=30), retries=False, maxsize=1)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        resp = pool.urlopen("GET", target, headers={"Host": host_header, "User-Agent": "fattureincloud-mcp",
                                                    "Accept-Encoding": "identity"},
                            redirect=False, preload_content=False, assert_same_host=False)
        try:
            if resp.status in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                url = urllib.parse.urljoin(url, resp.headers["Location"])
                continue
            if resp.status != 200:
                raise ValueError(f"Download di file_url non riuscito: HTTP {resp.status}")
            declared = resp.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > ATTACHMENT_MAX_BYTES:
                raise ValueError("File troppo grande (massimo 20 MiB).")
            data = bytearray()
            # read1 does one socket read per call (stream() fills 64 KiB first), so a server
            # dripping bytes still hits the deadline; raw bytes, so no decompression bomb.
            while chunk := resp.read1(64 * 1024, decode_content=False):
                data += chunk
                if len(data) > ATTACHMENT_MAX_BYTES:
                    raise ValueError("File troppo grande (massimo 20 MiB).")
                if time.monotonic() > deadline:
                    raise ValueError("Download di file_url troppo lento: interrotto.")
            return bytes(data)
        finally:
            resp.release_conn()
            pool.close()
    raise ValueError("Troppi redirect per file_url.")
# (connect, read) seconds for every FIC call, so a stuck request cannot pin a worker.
FIC_REQUEST_TIMEOUT = (10, 60)

configuration = auth.RequestScopedConfiguration()
configuration.access_token = ACCESS_TOKEN
api_client = fic.ApiClient(configuration)

_sdk_request = api_client.rest_client.request


def _request_with_default_timeout(*args, _request_timeout=None, **kwargs):
    return _sdk_request(*args, _request_timeout=_request_timeout or FIC_REQUEST_TIMEOUT, **kwargs)


api_client.rest_client.request = _request_with_default_timeout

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


def get_total_from_doc(d):
    payments = d.get('payments_list', [])
    if payments:
        return sum(p.get('amount', 0) for p in payments)
    items = d.get('items_list', [])
    return sum((i.get('qty', 0) * i.get('gross_price', 0)) for i in items)


def get_client_by_id(client_id, *, company_id=None, fresh=False):
    """`fresh` skips the cached copy: a document's SDI code and fiscal data, or a
    client about to be rewritten, must reflect edits made in the FIC UI."""
    if company_id is None:
        company_id = active_company_id()
    resource = f"client_{client_id}"
    hit = None if fresh else cache.get(resource, company_id, ttl=timedelta(hours=24))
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
        company_id = active_company_id()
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


def _normalize_f24(data):
    """Return a stable JSON-friendly representation of an SDK F24 dict."""
    status = _normalize_status(data.get("status")) or None
    return {
        "id": data.get("id"),
        "due_date": str(data.get("due_date", ""))[:10],
        "amount": data.get("amount"),
        "status": status.lower() if status else None,
        "description": data.get("description"),
        "payment_account": _account_ref(data.get("payment_account")),
        "attachment_url": data.get("attachment_url"),
    }


def _validate_f24_data(*, due_date, amount, status, payment_account_id=None):
    """Validate money-critical F24 fields before sending a write request."""
    try:
        datetime.strptime(str(due_date), "%Y-%m-%d")
    except (TypeError, ValueError):
        return "due_date deve essere in formato YYYY-MM-DD."
    try:
        parsed_amount = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError):
        return "amount deve essere un numero positivo."
    if not parsed_amount.is_finite() or parsed_amount <= 0:
        return "amount deve essere un numero positivo."
    if status not in ("paid", "not_paid", "reversed"):
        return "status deve essere uno tra: paid, not_paid, reversed."
    if status == "paid" and payment_account_id is None:
        return "payment_account_id è obbligatorio quando status=paid."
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


# FIC answers 422 "The number field is required" to a modify without the number, and the
# SDK fills its model defaults (type=invoice, show_totals=all) into every modify body: an
# omitted type turned autofatture and credit notes into invoices. Resend the document's own.
KEPT_ON_MODIFY = ("number", "numeration", "type", "show_totals", "e_invoice", "ei_raw")


def _keep_number(data, doc):
    sent_to_sdi = doc.get("ei_status") not in (None, "not_sent")
    for key in KEPT_ON_MODIFY:
        # A sent e-invoice's XML is final: leave its e-invoice fields alone.
        if sent_to_sdi and key in ("e_invoice", "ei_raw"):
            continue
        if key not in data and doc.get(key) is not None:
            data[key] = doc[key]
    return data


def _read_back(get_fn, document_id):
    """Re-read a document just written; a failed read must not look like a failed write."""
    try:
        return _list_page(get_fn, company_id=active_company_id(), document_id=document_id,
                          fieldset="detailed").data.to_dict()
    except Exception as exc:
        raise RuntimeError(
            f"Modifica SCRITTA sul documento {document_id}, ma la rilettura di verifica è fallita "
            f"({type(exc).__name__} {getattr(exc, 'status', '') or ''}). NON ripetere l'operazione: "
            "controllare il documento con get_invoice / get_received_document.") from None


def _modify_issued(document_id, data, orig):
    """Modify an issued document, then re-read it and fail if its type changed.

    Returns ``(modify_response, document_as_read_back)``."""
    response = issued_api.modify_issued_document(
        company_id=active_company_id(), document_id=document_id,
        modify_issued_document_request={"data": _keep_number(dict(data), orig)})
    after = _read_back(issued_api.get_issued_document, document_id)
    _check_type_kept(document_id, orig, after)
    return response, after


def _modify_received(document_id, data, orig):
    """Received-document twin of ``_modify_issued``: the SDK defaults type to expense."""
    data = dict(data)
    if orig.get("type") is not None:
        data.setdefault("type", orig["type"])
    response = received_api.modify_received_document(
        company_id=active_company_id(), document_id=document_id,
        modify_received_document_request={"data": data})
    after = _read_back(received_api.get_received_document, document_id)
    _check_type_kept(document_id, orig, after)
    return response, after


def _check_type_kept(document_id, orig, after):
    before_type, after_type = (getattr(t, "value", t) for t in (orig.get("type"), after.get("type")))
    if after_type != before_type:
        raise RuntimeError(
            f"ATTENZIONE: la modifica è stata scritta ma il documento {document_id} ora è di tipo "
            f"{after_type} invece di {before_type}. Ripristinarlo in Fatture in Cloud prima di continuare.")


DETECTION_FIELDS = ("debt_vat_detect", "revenue_detect")


def _detections(arguments, doc):
    """The document's extra_data with the Rilevazioni flags passed in arguments, or None."""
    if not any(k in arguments for k in DETECTION_FIELDS):
        return None
    return {**{k: v for k, v in (doc.get("extra_data") or {}).items() if v is not None},
            **{k: arguments[k] for k in DETECTION_FIELDS if k in arguments}}


def _edit_registered_payment(
    orig_payments, *, payment_id, paid_date=None, payment_account_id=None,
    status=None,
):
    """Rebuild ``payments_list`` editing one payment and its settlement state."""
    lines = []
    changed = []
    target_found = False
    for p in orig_payments:
        line = preserve_payment(p)
        current_status = _normalize_status(p.get("status")) or "not_paid"
        current_date = str(p.get("paid_date") or "")[:10] or None
        account = p.get("payment_account")
        if hasattr(account, "to_dict"):
            account = account.to_dict()
        current_account_id = account.get("id") if isinstance(account, dict) else None
        is_target = p.get("id") == payment_id
        if is_target:
            target_found = True
        target_status = status or current_status
        if is_target and target_status == "paid":
            effective_date = paid_date or current_date
            effective_account_id = payment_account_id or current_account_id
            missing = []
            if effective_date is None:
                missing.append("paid_date")
            if effective_account_id is None:
                missing.append("payment_account_id")
            if missing:
                return None, [], (
                    "Lo stato paid richiede " + " e ".join(missing) + "."
                )
        else:
            effective_date = None
            effective_account_id = None
        date_changes = (
            target_status == "paid"
            and paid_date is not None
            and current_date != paid_date
        )
        account_changes = (
            target_status == "paid"
            and
            payment_account_id is not None
            and current_account_id != payment_account_id
        )
        status_changes = is_target and target_status != current_status
        if is_target and (status_changes or date_changes or account_changes):
            change = {
                "payment_id": p.get("id"),
                "amount": p.get("amount", 0),
            }
            if status_changes:
                line["status"] = target_status
                change["from_status"] = current_status
                change["to_status"] = target_status
            if target_status == "paid":
                if date_changes or status_changes:
                    line["paid_date"] = effective_date
                    if date_changes:
                        change["from_paid_date"] = current_date
                        change["to_paid_date"] = effective_date
                if account_changes or status_changes:
                    line["payment_account"] = {"id": effective_account_id}
                    if account_changes:
                        change["from_payment_account_id"] = current_account_id
                        change["to_payment_account_id"] = effective_account_id
            else:
                line.pop("paid_date", None)
                line.pop("payment_account", None)
                if current_date is not None:
                    change["cleared_paid_date"] = current_date
                if current_account_id is not None:
                    change["cleared_payment_account_id"] = current_account_id
            changed.append(change)
        lines.append(line)
    if not target_found:
        return lines, [], f"Pagamento {payment_id} non trovato."
    return lines, changed, None


def _delete_payment(orig_payments, *, payment_id):
    """Remove one payment by id while preserving every other schedule line."""
    lines = []
    deleted = None
    for payment in orig_payments:
        if payment.get("id") == payment_id and deleted is None:
            account = payment.get("payment_account")
            if hasattr(account, "to_dict"):
                account = account.to_dict()
            deleted = {
                "payment_id": payment.get("id"),
                "amount": payment.get("amount", 0),
                "status": _normalize_status(payment.get("status")) or "not_paid",
                "paid_date": str(payment.get("paid_date") or "")[:10] or None,
                "payment_account_id": (
                    account.get("id") if isinstance(account, dict) else None
                ),
            }
            continue
        lines.append(preserve_payment(payment))
    return lines, deleted


def _replace_payment(orig_payments, *, payment_id, replacements):
    """Replace one schedule line in place, preserving every other payment."""
    lines = []
    original = None
    for payment in orig_payments:
        if payment.get("id") != payment_id or original is not None:
            lines.append(preserve_payment(payment))
            continue

        original = preserve_payment(payment)
        default_due_date = original.get("due_date", "")
        payment_terms = original.get("payment_terms")
        for replacement in replacements:
            line = {
                "amount": replacement["amount"],
                "due_date": replacement.get("due_date") or default_due_date,
                "status": "not_paid",
            }
            # A line without settlement fields stays open (partial payment, new due date).
            if "paid_date" in replacement:
                line["status"] = "paid"
                line["paid_date"] = replacement["paid_date"]
                line["payment_account"] = {"id": replacement["payment_account_id"]}
            if payment_terms is not None:
                line["payment_terms"] = payment_terms
            lines.append(line)
    return lines, original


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
# A Retry-After is server-supplied: never let it park a shared worker for long.
RATE_LIMIT_MAX_SLEEP = 10.0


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
            time.sleep(min(retry_after if retry_after is not None else delay,
                           RATE_LIMIT_MAX_SLEEP))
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


SUPPLIER_ENTITY_FIELDS = ("name", "type", "vat_number", "tax_code", "address_street",
                          "address_city", "address_postal_code", "address_province",
                          "country", "country_iso", "certified_email")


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
    vat_types = None
    for index, item in enumerate(items_data):
        vat_rate = item.get("vat_rate", 22)
        net_price = item["net_price"]
        if negate:
            net_price = -abs(net_price)
        # A real VAT code wins over a bare rate: several codes share 0%, and only
        # the id selects the nature code. `value` comes from FIC, never the caller.
        vat = {"id": 0, "value": vat_rate}
        if item.get("vat_id") is not None:
            if item.get("vat_value") is not None:
                # Tokens without the settings scope get 403 on the VAT types list.
                # The rate only drives the amount due, and FIC rejects a document
                # whose payments do not match the total it computes from the id.
                vat = {"id": item["vat_id"], "value": item["vat_value"]}
            else:
                if vat_types is None:
                    try:
                        vat_types = fetch_vat_types()
                    except ApiException as exc:
                        raise ValueError(
                            f"Riga {index + 1}: impossibile leggere i codici IVA da FIC "
                            f"({exc.status}); indicare anche vat_value"
                        ) from exc
                matches = [v for v in vat_types if v.get("id") == item["vat_id"]]
                if not matches:
                    raise ValueError(
                        f"Riga {index + 1}: vat_id {item['vat_id']} non esiste tra i codici IVA attivi"
                    )
                vat = {"id": item["vat_id"], "value": matches[0].get("value", 0)}
        items_list.append({
            "name": item["name"],
            "description": item.get("description", ""),
            "qty": item["qty"],
            "net_price": net_price,
            "vat": vat
        })
    return items_list


def _money(value):
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def invoice_totals(items_list):
    """Net and gross the way FIC computes them: VAT on the net summed per rate.

    Algebraic, so a negative credit line reduces the amount due. FIC rejects a
    document whose payments do not equal this gross.
    """
    by_rate = {}
    for item in items_list:
        rate = Decimal(str(item["vat"]["value"]))
        line = Decimal(str(item["qty"])) * Decimal(str(item["net_price"]))
        by_rate[rate] = by_rate.get(rate, Decimal("0")) + line
    net = sum(by_rate.values(), Decimal("0"))
    vat = sum((_money(n * r / 100) for r, n in by_rate.items()), Decimal("0"))
    return float(_money(net)), float(_money(net + vat))


CLICKUP_TAG_RE = re.compile(r"ClickUp:\s*([A-Za-z0-9]+)")
LANGUAGES = {"en": "English", "it": "Italiano"}
SDI_CODE_RE = re.compile(r"[A-Z0-9]{6,7}")


def _plain(value):
    return getattr(value, "value", value)


def _day(value):
    return str(value)[:10] if value else None


def find_billed_cards(client_id, task_ids, invoice_date):
    """Which of these ClickUp cards a client's FIC documents already carry.

    The `ClickUp: <id>` line tag is the join key: the first tag on a line, the same
    rule lib/fic-api.js parseClickUpTaskId applies. Read live, every call.
    """
    wanted = sorted(set(task_ids))
    hits, credit_lines, scanned = [], [], 0
    for doc_type in ("invoice", "credit_note"):
        raw, _ = fetch_all_pages(
            issued_api.list_issued_documents,
            company_id=active_company_id(), type=doc_type, q=f"entity.id = {client_id}",
        )
        for summary in raw:
            doc_id = summary.to_dict().get("id")
            d = issued_api.get_issued_document(
                company_id=active_company_id(), document_id=doc_id, fieldset="detailed"
            ).data.to_dict()
            scanned += 1
            ref = {"doc_id": doc_id, "number": d.get("number"), "date": _day(d.get("date"))}
            for line in d.get("items_list") or []:
                net = line.get("net_price", 0)
                tag = CLICKUP_TAG_RE.search(line.get("description") or "")
                if tag and tag.group(1) in wanted:
                    hits.append({"task_id": tag.group(1), **ref, "type": doc_type, "net_price": net})
                if doc_type == "invoice" and not tag and (net or 0) < 0:
                    credit_lines.append({"name": line.get("name"), **ref, "net_price": net})

    year = int(invoice_date[:4])
    company_docs, _ = fetch_all_pages(
        issued_api.list_issued_documents, company_id=active_company_id(), type="invoice",
        q=f"date >= '{year}-01-01' and date <= '{year}-12-31'",
    )
    rows = [d.to_dict() for d in company_docs]
    numbers = [r.get("number") for r in rows if (r.get("number") or 0) > 0]
    dates = [_day(r.get("date")) for r in rows if r.get("date")]
    return {
        "client_id": client_id,
        "hits": hits,
        "credit_lines": credit_lines,
        "numeration": {
            "year": year,
            "last_number": max(numbers) if numbers else None,
            "last_date": max(dates) if dates else None,
        },
        "documents_scanned": scanned,
        "task_ids_sha256": hashlib.sha256("\n".join(wanted).encode()).hexdigest(),
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def verify_invoice(args):
    """Compare a document on FIC with what was meant to be issued, line by line."""
    doc = issued_api.get_issued_document(
        company_id=active_company_id(), document_id=args["document_id"], fieldset="detailed"
    ).data
    d = doc.to_dict()
    # The SDK keeps these on the model but strips them from to_dict().
    amount_net, amount_gross = doc.amount_net, doc.amount_gross
    mismatches = []

    def check(field, expected, actual, line=None):
        if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
            same = abs(expected - actual) < 0.005
        else:
            same = expected == actual
        if not same:
            row = {"field": field, "expected": expected, "actual": actual}
            if line is not None:
                row["line"] = line
            mismatches.append(row)

    entity = d.get("entity") or {}
    check("type", "invoice", _plain(d.get("type")))
    check("client_id", args["client_id"], entity.get("id"))
    check("date", args["date"], _day(d.get("date")))
    check("amount_net", args["expected_net"], amount_net)
    check("amount_gross", args["expected_gross"], amount_gross)
    payments = d.get("payments_list") or []
    check("payments_total", args["expected_gross"],
          float(_money(sum(Decimal(str(p.get("amount") or 0)) for p in payments))))
    currency = (d.get("currency") or {}).get("id")
    if currency is not None:
        check("currency", "EUR", currency)
    if args.get("language"):
        check("language", args["language"], (d.get("language") or {}).get("code"))
    if args.get("subject") is not None:
        check("subject", args["subject"], d.get("subject"))

    expected_items = args["items"]
    actual_items = d.get("items_list") or []
    check("line_count", len(expected_items), len(actual_items))
    for number, (want, got) in enumerate(zip(expected_items, actual_items), start=1):
        check("name", want["name"], got.get("name"), number)
        check("description", (want.get("description") or "").strip(),
              (got.get("description") or "").strip(), number)
        check("qty", want["qty"], got.get("qty"), number)
        check("net_price", want["net_price"], got.get("net_price"), number)
        if want.get("vat_id") is not None:
            check("vat_id", want["vat_id"], (got.get("vat") or {}).get("id"), number)

    return {
        "ok": not mismatches,
        "mismatches": mismatches,
        "document": {
            "id": d.get("id"), "number": d.get("number"), "year": d.get("year"),
            "date": _day(d.get("date")), "client": entity.get("name"),
            "amount_net": amount_net, "amount_gross": amount_gross,
            "e_invoice": d.get("e_invoice"), "ei_status": _plain(d.get("ei_status")),
            "locked": d.get("locked"), "url": d.get("url"),
        },
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def fetch_vat_types():
    """Return the company's usable VAT types as plain dictionaries."""
    try:
        vat_types = info_api.list_vat_types(company_id=active_company_id(), fieldset="detailed").data
    except ApiException as exc:
        if exc.status != 403:
            raise
        # Tokens without the settings scope get 403 here; the issued-documents
        # pre-create info carries the same list under the invoice scope.
        vat_types = issued_api.get_issued_document_pre_create_info(
            company_id=active_company_id(), type="invoice"
        ).data.to_dict().get("vat_types_list")
    result = []
    for vat_type in vat_types or []:
        value = vat_type.to_dict() if hasattr(vat_type, "to_dict") else dict(vat_type)
        if not value.get("is_disabled", False):
            result.append(value)
    return result


def build_update_items_list(items_data):
    """Build issued-document lines using real FIC VAT type ids.

    FIC's ``VatType.value`` is read-only: sending ``{"id": 0, "value": 0}``
    does not select a zero-rated nature code.  A rate is therefore only a
    convenience lookup and must resolve to exactly one configured VAT type.
    """
    allowed_keys = {"name", "description", "qty", "net_price", "vat_id", "vat_rate"}
    vat_types = None
    result = []

    for index, item in enumerate(items_data):
        unknown = sorted(set(item) - allowed_keys)
        if unknown:
            raise ValueError(
                f"Riga {index + 1}: campi non supportati: {', '.join(unknown)}"
            )
        if "vat_id" in item and "vat_rate" in item:
            raise ValueError(
                f"Riga {index + 1}: specificare uno solo tra vat_id e vat_rate"
            )
        if "vat_id" in item:
            vat_id = item["vat_id"]
            vat_value = None
        elif "vat_rate" in item:
            rate = item["vat_rate"]
            if vat_types is None:
                vat_types = fetch_vat_types()
            matches = [v for v in vat_types if v.get("value") == rate]
            if len(matches) != 1:
                ids = [v.get("id") for v in matches]
                detail = f" (vat_id disponibili: {ids})" if matches else ""
                raise ValueError(
                    f"Riga {index + 1}: vat_rate {rate} non identifica un solo "
                    f"codice IVA{detail}; usare vat_id"
                )
            vat_id = matches[0]["id"]
            vat_value = matches[0].get("value", 0)
        else:
            raise ValueError(
                f"Riga {index + 1}: vat_id o vat_rate è obbligatorio"
            )

        result.append({
            "name": item["name"],
            "description": item.get("description", ""),
            "qty": item["qty"],
            "net_price": item["net_price"],
            # ``value`` is retained only for the local total calculation and
            # removed before the API request (it is read-only in FIC).
            "vat": {"id": vat_id, "value": vat_value},
        })
    return result


def preserve_payment(payment):
    """Serialize an issued payment without erasing accounting metadata."""
    result = {
        "amount": payment.get("amount", 0),
        "due_date": str(payment.get("due_date", ""))[:10],
        "status": _normalize_status(payment.get("status")) or "not_paid",
    }
    for key in ("id", "paid_date", "payment_terms", "ei_raw"):
        if payment.get(key) is not None:
            result[key] = payment[key]
    account = payment.get("payment_account")
    if hasattr(account, "to_dict"):
        account = account.to_dict()
    if account is not None:
        result["payment_account"] = account
    return result


def build_issued_document(doc_type, client_id, items_data, date_str, payment_days,
                          visible_subject, negate_prices=False, source_invoice_id=None,
                          revenue_center=None, e_invoice_type=None,
                          related_documents=None, supplier_tax_regime=None,
                          language=None, subject=None, e_invoice=True,
                          expected_net=None, expected_gross=None, ei_code=None,
                          supplier_id=None, numeration=None, number=None,
                          payment_status=None, debt_vat_detect=None,
                          revenue_detect=None):
    # Every issued document — autofatture proprie included — needs a recipient
    # entity carrying valid fiscal data (vat_number / tax_code), otherwise the
    # e-invoice is rejected by SDI. For an "autofattura propria" the recipient is
    # the company itself, registered in its own anagrafica: the caller passes that
    # registry id as client_id. The company-info endpoint does NOT expose the
    # fiscal identity, so we never fabricate an entity from it.
    # A self-supplier invoice (TD17/18/19) names the supplier, which for a
    # foreign counterparty exists only in the supplier registry.
    if supplier_id:
        try:
            client_data = suppliers_api.get_supplier(
                company_id=active_company_id(), supplier_id=supplier_id).data.to_dict()
        except ApiException:
            return None, f"Fornitore con ID {supplier_id} non trovato"
        entity = {"id": supplier_id, **{
            k: client_data[k] for k in SUPPLIER_ENTITY_FIELDS if client_data.get(k) is not None
        }}
    else:
        if not client_id:
            return None, (
                "client_id obbligatorio: indica l'ID dell'anagrafica (per l'autofattura "
                "propria, la propria azienda registrata in anagrafica). Usa list_clients "
                "per trovarlo."
            )
        client_data = get_client_by_id(client_id, fresh=True)
        if not client_data:
            return None, f"Cliente con ID {client_id} non trovato"
        entity = build_entity_from_client(client_id, client_data)
    if ei_code is not None:
        ei_code = ei_code.strip().upper()
        if not SDI_CODE_RE.fullmatch(ei_code):
            return None, f"ei_code '{ei_code}' non valido: 7 caratteri alfanumerici (6 per la PA)"
        entity["ei_code"] = ei_code

    if revenue_center:
        known = fetch_revenue_centers(company_id=active_company_id())
        if revenue_center not in known:
            return None, (
                f"revenue_center '{revenue_center}' non esiste. "
                f"Disponibili: {known}. Crearli da web FIC (Impostazioni → Centri di costo/ricavo)."
            )

    try:
        items_list = build_items_list(items_data, negate=False)
    except ValueError as exc:
        return None, str(exc)

    if language is not None and language not in LANGUAGES:
        return None, f"language '{language}' non supportata: usare {sorted(LANGUAGES)}"

    invoice_date = datetime.strptime(date_str, "%Y-%m-%d")
    due_date = invoice_date + timedelta(days=payment_days)
    total_abs = sum(
        abs(i["qty"] * i["net_price"]) * (1 + i["vat"]["value"] / 100)
        for i in items_list
    )
    result_total = -total_abs if negate_prices else total_abs

    if doc_type == "self_supplier_invoice":
        # FIC rejects an installment that differs from its own total (VAT per rate).
        total_abs = result_total = invoice_totals(items_list)[1]

    # An invoice may carry a negative credit line, so its amount due is algebraic.
    # The other document types keep their sign handling.
    if doc_type == "invoice":
        net_total, gross_total = invoice_totals(items_list)
        if gross_total <= 0:
            return None, f"Il totale della fattura deve essere positivo (netto {net_total})"
        for field, expected, actual in (("expected_net", expected_net, net_total),
                                        ("expected_gross", expected_gross, gross_total)):
            if expected is not None and abs(expected - actual) >= 0.005:
                return None, (
                    f"{field} {expected} non corrisponde al totale calcolato {actual}. "
                    f"Nessun documento creato."
                )
        total_abs = gross_total
        result_total = gross_total

    body_data = {
        "type": doc_type,
        "entity": entity,
        "date": date_str,
        "visible_subject": visible_subject,
        "items_list": items_list,
        "payments_list": [{
            "amount": round(total_abs, 2),
            "due_date": due_date.strftime("%Y-%m-%d"),
            "status": payment_status or "not_paid",
            "payment_terms": {"days": payment_days, "type": "standard"}
        }]
    }
    extra_data = {k: v for k, v in (("debt_vat_detect", debt_vat_detect),
                                    ("revenue_detect", revenue_detect)) if v is not None}
    if extra_data:
        body_data["extra_data"] = extra_data

    if language:
        body_data["language"] = {"code": language, "name": LANGUAGES[language]}
    if subject is not None:
        body_data["subject"] = subject
    if revenue_center:
        body_data["rc_center"] = revenue_center
    if e_invoice and doc_type in ("invoice", "credit_note", "self_own_invoice", "self_supplier_invoice"):
        body_data["e_invoice"] = True
        body_data["ei_data"] = {"payment_method": "MP05"}
    if doc_type == "self_supplier_invoice":
        body_data["ei_raw"] = {
            "FatturaElettronicaBody": {
                "DatiGenerali": {
                    "DatiGeneraliDocumento": {
                        "TipoDocumento": e_invoice_type,
                    },
                    "DatiFattureCollegate": [
                        {
                            "IdDocumento": str(document["id_documento"]),
                            "Data": document["date"],
                        }
                        for document in related_documents
                    ],
                },
            },
            "FatturaElettronicaHeader": {
                "CedentePrestatore": {
                    "DatiAnagrafici": {
                        "RegimeFiscale": supplier_tax_regime,
                    },
                },
            },
        }
    if source_invoice_id:
        body_data["original_document"] = {"id": source_invoice_id}
    if numeration is not None:
        body_data["numeration"] = numeration
    if number is not None:
        body_data["number"] = number

    response = issued_api.create_issued_document(
        company_id=active_company_id(),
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
    if e_invoice_type:
        result["e_invoice_type"] = e_invoice_type
        result["related_documents"] = related_documents
        result["supplier_tax_regime"] = supplier_tax_regime
    return result, None


async def list_tools():
    return _all_tools()


def _all_tools():
    item_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "name": {"type": "string", "description": "Nome prodotto/servizio"},
            "description": {"type": "string", "description": "Descrizione estesa"},
            "qty": {"type": "number", "description": "Quantità"},
            "net_price": {"type": "number", "description": "Prezzo netto unitario. Positivo; su create_invoice è ammesso negativo per una riga di credito, se il totale resta positivo."},
            "vat_rate": {"type": "number", "description": "Aliquota IVA (es. 22). Se più codici hanno la stessa aliquota, usare vat_id."},
            "vat_id": {"type": "integer", "description": "ID del codice IVA FIC (necessario per aliquote 0% con natura specifica). Prevale su vat_rate."},
            "vat_value": {"type": "number", "description": "Aliquota % del vat_id. Evita la lettura dei codici IVA, che richiede lo scope impostazioni."}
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
                    "revenue_center": {"type": "string", "description": "Centro di ricavo (opzionale, deve esistere — vedi list_cost_centers)"},
                    "language": {"type": "string", "enum": ["en", "it"], "description": "Lingua del documento"},
                    "subject": {"type": "string", "description": "Oggetto interno del documento"},
                    "e_invoice": {"type": "boolean", "description": "Marca il documento come fattura elettronica (default: true)"},
                    "expected_net": {"type": "number", "description": "Se indicato, il documento non viene creato quando il netto calcolato è diverso"},
                    "expected_gross": {"type": "number", "description": "Se indicato, il documento non viene creato quando il lordo calcolato è diverso"},
                    "ei_code": {"type": "string", "description": "Codice destinatario SDI per questa fattura. Default: quello in anagrafica cliente, letto live (0000000 se assente)"}
                },
                "required": ["client_id", "items"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="find_billed_cards",
            description="Dice quali card ClickUp compaiono già sui documenti FIC di un cliente (tag 'ClickUp: <id>' sulle righe di fatture e note di credito), elenca le righe di credito e l'ultimo numero/data di fattura dell'anno. Sola lettura, sempre live.",
            inputSchema={
                "type": "object",
                "properties": {
                    "client_id": {"type": "integer", "description": "ID cliente"},
                    "task_ids": {"type": "array", "items": {"type": "string"}, "description": "ID delle card ClickUp da cercare"},
                    "invoice_date": {"type": "string", "description": "Data della nuova fattura YYYY-MM-DD: sceglie l'anno di numerazione"}
                },
                "required": ["client_id", "task_ids", "invoice_date"]
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="verify_invoice",
            description="Rilegge un documento da FIC e lo confronta riga per riga con quanto doveva essere emesso. Ritorna ok e l'elenco delle differenze. Sola lettura.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID documento FIC"},
                    "client_id": {"type": "integer", "description": "ID cliente atteso"},
                    "date": {"type": "string", "description": "Data attesa YYYY-MM-DD"},
                    "items": {"type": "array", "items": item_schema},
                    "expected_net": {"type": "number", "description": "Netto atteso"},
                    "expected_gross": {"type": "number", "description": "Lordo atteso"},
                    "language": {"type": "string", "description": "Lingua attesa (opzionale)"},
                    "subject": {"type": "string", "description": "Oggetto atteso (opzionale)"}
                },
                "required": ["document_id", "client_id", "date", "items", "expected_net", "expected_gross"]
            },
            annotations=_ann(read_only=True, idempotent=True),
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
            description="Crea autofattura per fornitore (self_supplier_invoice, bozza) completa dei dati XML fiscali: TipoDocumento TD17/TD18/TD19 e DatiFattureCollegate. TD17: servizi dall'estero; TD18: beni intra-UE; TD19: beni da soggetti non residenti ex art. 17 c.2. L'azienda figura come cliente e la controparte come fornitore: passare supplier_id (anagrafica fornitori) oppure client_id. IMPORTANTE: la scelta fiscale va confermata dall'utente/commercialista prima dell'esecuzione. Richiede scope OAuth issued_documents.self_invoices.",
            inputSchema={
                "type": "object",
                "properties": {
                    "supplier_id": {"type": "integer", "description": "ID del fornitore nell'anagrafica fornitori (vedi list_suppliers). Usare questo OPPURE client_id."},
                    "client_id": {"type": "integer", "description": "In alternativa a supplier_id: ID della controparte registrata come cliente"},
                    "items": {"type": "array", "items": item_schema},
                    "date": {"type": "string", "description": "Data YYYY-MM-DD (default: oggi)"},
                    "payment_days": {"type": "integer", "description": "Giorni pagamento (default: 30)"},
                    "visible_subject": {"type": "string", "description": "Oggetto visibile"},
                    "revenue_center": {"type": "string", "description": "Centro di ricavo (opzionale, deve esistere — vedi list_cost_centers)"},
                    "e_invoice_type": {
                        "type": "string",
                        "enum": ["TD17", "TD18", "TD19"],
                        "description": "TipoDocumento XML: TD17 servizi esteri, TD18 beni intra-UE, TD19 beni da non residenti ex art. 17 c.2"
                    },
                    "related_documents": {
                        "type": "array",
                        "minItems": 1,
                        "description": "Estremi della fattura estera da inserire in DatiFattureCollegate",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "id_documento": {"type": "string", "minLength": 1, "description": "Numero/identificativo della fattura collegata"},
                                "date": {"type": "string", "description": "Data fattura collegata YYYY-MM-DD"}
                            },
                            "required": ["id_documento", "date"]
                        }
                    },
                    "supplier_tax_regime": {
                        "type": "string",
                        "pattern": "^RF[0-9]{2}$",
                        "description": "RegimeFiscale XML del cedente/prestatore (default RF18)"
                    },
                    "numeration": {"type": "string", "description": "Serie di numerazione FIC (es. \"/AF\"; \"\" = serie predefinita). Se omessa ed esistono serie con nome per l'anno, la creazione è rifiutata e le serie vengono elencate con il prossimo numero."},
                    "number": {"type": "integer", "minimum": 1, "description": "Numero nella serie (default: prossimo numero assegnato da FIC)"},
                    "payment_status": {"type": "string", "enum": ["not_paid", "reversed"], "description": "Stato della rata: reversed = stornato (opzionale; se omesso: not_paid)"},
                    "debt_vat_detect": {"type": "boolean", "description": "Rilevazioni → \"Rileva IVA a debito\" (default: true)"},
                    "revenue_detect": {"type": "boolean", "description": "Rilevazioni → \"Rileva ricavo\" (default: false: l'autofattura rileva solo l'IVA a debito, il costo è già nella fattura del fornitore)"}
                },
                "required": ["items", "e_invoice_type", "related_documents"]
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
            description="Modifica parziale di un documento non bloccato e non ancora inviato allo SDI (fattura, NDC, proforma, autofattura). Permette anche di cambiare numero e serie di numerazione. Passa solo i campi da aggiornare. Le righe richiedono vat_id oppure un vat_rate non ambiguo. I pagamenti pagati sono preservati e una modifica che renderebbe incoerente il loro totale viene rifiutata. Usa preview=true per calcolare la richiesta senza scrivere. Se si passano solo debt_vat_detect/revenue_detect, cambia solo le Rilevazioni (righe e pagamenti intatti) ed è ammesso anche su documenti già inviati allo SDI. IMPORTANTE: Chiedere sempre conferma all'utente prima di eseguire (preview escluso).",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID documento da modificare"},
                    "date": {"type": "string", "description": "Nuova data YYYY-MM-DD (opzionale)"},
                    "visible_subject": {"type": "string", "description": "Nuovo oggetto visibile (opzionale)"},
                    "currency": {"type": "string", "description": "Nuova valuta documento ISO 4217 (es. EUR). Se omessa mantiene la valuta corrente."},
                    "payment_days": {"type": "integer", "description": "Nuovi giorni pagamento (opzionale)"},
                    "items": {
                        "type": "array",
                        "items": item_schema,
                        "description": "Nuove righe documento (opzionale). Per NDC, importi sempre positivi."
                    },
                    "revenue_center": {"type": "string", "description": "Centro di ricavo (opzionale, mantiene quello esistente se non passato)"},
                    "number": {"type": "integer", "minimum": 1, "description": "Nuovo numero del documento (opzionale)"},
                    "numeration": {"type": "string", "description": "Nuova serie di numerazione, es. \"/AF\" (\"\" = predefinita; opzionale)"},
                    "debt_vat_detect": {"type": "boolean", "description": "Rilevazioni → \"Rileva IVA a debito\" (opzionale; se omesso non viene impostato)"},
                    "revenue_detect": {"type": "boolean", "description": "Rilevazioni → \"Rileva ricavo\" (opzionale; se omesso non viene impostato). Su un'autofattura va false."}
                    ,"preview": {"type": "boolean", "description": "Calcola e mostra la modifica senza scrivere (default: false)"}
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
            annotations=_ann(destructive=True),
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
            annotations=_ann(destructive=True),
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
            description="Dashboard annuale per competenza, allineato ai KPI FIC: fatturato netto (fatture - NDC), utile e indice di redditività, incassato, crediti verso clienti al lordo IVA (rate aperte di fatture e proforma), costi, pagato e debiti verso fornitori. Supporta filtro per cliente.",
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
            name="edit_payment",
            description="Modifica una rata senza crearne una nuova. Seleziona tramite payment_id e consente di correggere paid_date/payment_account_id o cambiare status (paid, not_paid, reversed = stornato) su documenti emessi e ricevuti. Dopo la scrittura rilegge il documento e fallisce se lo stato della rata non è quello richiesto. Passando a not_paid/reversed rimuove data e conto; passando a paid richiede entrambi. ATTENZIONE: reversed modifica solo lo stato della rata e NON crea né sostituisce una nota di credito, che va emessa separatamente. Preserva importo e tutte le altre rate. Usa preview=true per verificare senza scrivere. IMPORTANTE: scrive sui dati contabili reali — chiedere sempre conferma prima dell'esecuzione (preview escluso).",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID del documento"},
                    "payment_id": {"type": "integer", "description": "ID della rata da modificare (vedi get_invoice / get_received_document). Facoltativo se il documento ha una sola rata."},
                    "paid_date": {"type": "string", "description": "Nuova data pagamento YYYY-MM-DD (opzionale)"},
                    "payment_account_id": {"type": "integer", "description": "Nuovo conto di pagamento (opzionale; vedi list_payment_accounts)"},
                    "status": {"type": "string", "enum": ["paid", "not_paid", "reversed"], "description": "Nuovo stato. reversed (stornato) non sostituisce una nota di credito, che va emessa separatamente."},
                    "document_type": {"type": "string", "description": "received (default) o issued"},
                    "preview": {"type": "boolean", "description": "Se true, mostra le modifiche senza scrivere. Default false."},
                },
                "required": ["document_id"],
            },
            annotations=_ann(),
        ),
        Tool(
            name="delete_payment",
            description="Elimina una singola rata/pagamento da un documento tramite payment_id, preservando tutte le altre righe della lista pagamenti. Funziona su documenti ricevuti (document_type=received, default) ed emessi (issued). Usa preview=true per verificare senza scrivere. ATTENZIONE: è un'operazione distruttiva e può rendere la somma delle rate diversa dal totale documento; chiedere sempre conferma prima dell'esecuzione (preview escluso).",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID del documento"},
                    "payment_id": {"type": "integer", "description": "ID della rata/pagamento da eliminare"},
                    "document_type": {"type": "string", "description": "received (default) o issued"},
                    "preview": {"type": "boolean", "description": "Se true, mostra la cancellazione senza scrivere. Default false."},
                },
                "required": ["document_id", "payment_id"],
            },
            annotations=_ann(destructive=True, idempotent=True),
        ),
        Tool(
            name="replace_payments",
            description="Sostituisce una singola rata identificata da payment_id con una o più rate in UNA sola modifica del documento, preservando tutte le altre rate. Un replacement con payment_account_id e paid_date è pagato; senza entrambi resta aperto (non pagato) con la sua due_date: così si registra un pagamento parziale lasciando aperto il residuo, o si sposta la scadenza di una rata aperta. La somma deve coincidere esattamente con l'importo originale. Funziona su documenti ricevuti (default) ed emessi. Usa preview=true per validare senza scrivere. IMPORTANTE: scrive sui dati contabili reali — chiedere sempre conferma prima dell'esecuzione.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID del documento"},
                    "payment_id": {"type": "integer", "description": "ID della rata da sostituire"},
                    "replacements": {
                        "type": "array",
                        "minItems": 1,
                        "description": "Nuove rate (pagate o aperte); la somma degli importi deve uguagliare la rata originale",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "amount": {"type": "number", "exclusiveMinimum": 0},
                                "payment_account_id": {"type": "integer"},
                                "paid_date": {"type": "string", "description": "YYYY-MM-DD"},
                                "due_date": {"type": "string", "description": "YYYY-MM-DD; default: scadenza originale"},
                            },
                            "required": ["amount"],
                        },
                    },
                    "document_type": {"type": "string", "description": "received (default) o issued"},
                    "preview": {"type": "boolean", "description": "Valida e mostra la sostituzione senza scrivere"},
                },
                "required": ["document_id", "payment_id", "replacements"],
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
            description="Crea documento passivo (spesa/fattura ricevuta, NDC passiva, autofattura ricevuta) registrando una spesa. Può associare un file già caricato tramite attachment_token (ottenuto da upload_received_document_attachment). L'autofattura ricevuta (self_invoice) richiede lo scope OAuth received_documents. IMPORTANTE: Chiedere conferma all'utente prima di eseguire.",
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
                    "cost_center": {"type": "string", "description": "Centro di costo (opzionale, deve esistere — vedi list_cost_centers)"},
                    "attachment_token": {"type": "string", "description": "Token di un allegato già caricato con upload_received_document_attachment (opzionale)"}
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
            name="upload_received_document_attachment",
            description="Carica un file (percorso locale o URL https pubblico) nell'area allegati FIC e restituisce attachment_token, utilizzabile in create_received_document. Se document_id è presente, associa subito il file a quel documento esistente (sostituendo l'eventuale allegato). Formati: png, jpg, gif, pdf, zip, xls, xlsx, doc, docx. IMPORTANTE: chiedere conferma prima di eseguire.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID del documento ricevuto a cui associare subito il file (opzionale)"},
                    "file_path": {"type": "string", "description": "Percorso locale assoluto del file da caricare. Solo server locale; in alternativa a file_url."},
                    "file_url": {"type": "string", "description": "URL https pubblico da cui scaricare il file (max 20 MiB), oppure un link temporaneo dello spazio documenti della deployment. In alternativa a file_path; l'unica opzione sul server remoto."},
                    "filename": {"type": "string", "description": "Nome file da mostrare in FattureInCloud (opzionale; default: nome del file nel percorso o nell'URL)"}
                }
            },
            annotations=_ann(),
        ),
        Tool(
            name="delete_received_document_attachment",
            description="Rimuove l'allegato dal documento ricevuto senza eliminare il documento. ATTENZIONE: azione irreversibile — chiedere SEMPRE conferma esplicita.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID del documento ricevuto"}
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
            name="get_f24",
            description="Dettaglio di un modello F24 per ID. Richiede scope OAuth taxes.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID del modello F24"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(read_only=True, idempotent=True),
        ),
        Tool(
            name="create_f24",
            description="Crea un modello F24. Stato ammesso: not_paid (default), paid o reversed. Per status=paid è obbligatorio payment_account_id. IMPORTANTE: scrive sui dati fiscali reali — chiedere conferma prima di eseguire. Richiede scope OAuth taxes.",
            inputSchema={
                "type": "object",
                "properties": {
                    "due_date": {"type": "string", "description": "Data di scadenza YYYY-MM-DD"},
                    "amount": {"type": "number", "description": "Importo positivo"},
                    "status": {"type": "string", "description": "not_paid (default), paid o reversed"},
                    "payment_account_id": {"type": "integer", "description": "ID conto di pagamento; obbligatorio se paid (vedi list_payment_accounts)"},
                    "description": {"type": "string", "description": "Descrizione opzionale"},
                    "attachment_token": {"type": "string", "description": "Token allegato F24 già caricato (opzionale)"}
                },
                "required": ["due_date", "amount"]
            },
            annotations=_ann(),
        ),
        Tool(
            name="modify_f24",
            description="Modifica un modello F24 preservando tutti i campi non forniti. Stato ammesso: not_paid, paid o reversed; per paid serve un conto di pagamento. IMPORTANTE: scrive sui dati fiscali reali — chiedere conferma prima di eseguire. Richiede scope OAuth taxes.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID del modello F24"},
                    "due_date": {"type": "string", "description": "Nuova scadenza YYYY-MM-DD (opzionale)"},
                    "amount": {"type": "number", "description": "Nuovo importo positivo (opzionale)"},
                    "status": {"type": "string", "description": "Nuovo stato: not_paid, paid o reversed (opzionale)"},
                    "payment_account_id": {"type": "integer", "description": "Nuovo conto di pagamento (opzionale; necessario se paid)"},
                    "description": {"type": "string", "description": "Nuova descrizione (opzionale)"},
                    "attachment_token": {"type": "string", "description": "Nuovo token allegato (opzionale)"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(idempotent=True),
        ),
        Tool(
            name="delete_f24",
            description="Elimina un modello F24. ATTENZIONE: azione irreversibile — chiedere SEMPRE conferma esplicita. Richiede scope OAuth taxes.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {"type": "integer", "description": "ID del modello F24 da eliminare"}
                },
                "required": ["document_id"]
            },
            annotations=_ann(destructive=True, idempotent=True),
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


def _coerce_bools(arguments, schema):
    """Turn "true"/"false" strings into booleans where the schema wants a boolean."""
    props = schema.get("properties") or {}
    return {k: (v == "true") if props.get(k, {}).get("type") == "boolean" and v in ("true", "false") else v
            for k, v in arguments.items()}


_TOOLS_BY_NAME = {tool.name: tool for tool in _all_tools()}


# Some clients send booleans as the strings "true"/"false": the SDK's own check would
# reject them, so validate here after coercing.
async def validated_call_tool(name: str, arguments: dict):
    arguments = arguments or {}
    tool = _TOOLS_BY_NAME.get(name)
    if tool:
        arguments = _coerce_bools(arguments, tool.input_schema)
        try:
            jsonschema.validate(instance=arguments, schema=tool.input_schema)
        except jsonschema.ValidationError as e:
            return CallToolResult(content=[TextContent(type="text", text=f"Input validation error: {e.message}")],
                                  isError=True)
    return await call_tool(name, arguments)


async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    # The FIC SDK is blocking: run it on a dedicated, bounded pool so one slow call
    # does not stall other clients (or token verification, which uses the default
    # pool). The copied context carries the caller's bound token (see auth.py).
    token = auth.current_token.get()
    release = None
    if token:
        release = await _take_token_slot(auth.token_fingerprint(token))
        if release is None:
            return _busy("Troppe operazioni in corso con questo token")
    ctx = contextvars.copy_context()
    try:
        fut = _TOOL_EXECUTOR.submit(ctx.run, _call_tool_sync, name, arguments)
    except BaseException:
        if release:
            release()
        raise
    if release:
        # Runs on completion or cancellation, so a slot is held exactly while its
        # call is queued or running, even after the client has gone away.
        loop = asyncio.get_running_loop()
        fut.add_done_callback(lambda _f: loop.call_soon_threadsafe(release))
    waiter = asyncio.wrap_future(fut)
    try:
        done, _ = await asyncio.wait({waiter}, timeout=TOOL_QUEUE_TIMEOUT_SECONDS)
        # Only a call that has not started is dropped: one already running may be
        # writing to FIC, so it is awaited to the end rather than reported failed.
        if not done and fut.cancel():
            return _busy("Server occupato")
        return await waiter
    except asyncio.CancelledError:
        fut.cancel()  # the client went away: drop the call if it has not started
        raise


def _busy(reason: str) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps({
        "success": False, "error": f"{reason}: nessuna azione eseguita, riprova tra poco."
    }, ensure_ascii=False))]


_TOOL_EXECUTOR = ThreadPoolExecutor(
    max_workers=int(os.getenv("FIC_TOOL_WORKERS", "16")), thread_name_prefix="fic-tool")
# Per-token share of the pool, so one token holder cannot starve the others:
# a token's extra calls wait for its own slots, not for shared workers.
TOOL_CALLS_PER_TOKEN = 4
TOOL_QUEUE_TIMEOUT_SECONDS = 30.0
_token_gates: dict[str, list] = {}  # fingerprint -> [Semaphore, calls holding or waiting]


async def _take_token_slot(fp: str):
    """Wait for one of the token's slots. Returns the function that frees it
    (to be called on the event loop), or None if none freed up in time."""
    gate = _token_gates.setdefault(fp, [asyncio.Semaphore(TOOL_CALLS_PER_TOKEN), 0])
    gate[1] += 1

    def leave():
        gate[1] -= 1
        if gate[1] == 0:
            _token_gates.pop(fp, None)

    def release():
        gate[0].release()
        leave()

    try:
        await asyncio.wait_for(gate[0].acquire(), TOOL_QUEUE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        leave()
        return None
    except BaseException:
        leave()
        raise
    return release


def _call_tool_sync(name: str, arguments: dict) -> list[TextContent]:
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
                company_id=active_company_id(), type=doc_type, q=q, fieldset="detailed"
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
                company_id=active_company_id(), document_id=doc_id, fieldset="detailed"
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
                    "id": p.get("id"),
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
                "original_document": d.get("original_document"),
                "debt_vat_detect": (d.get("extra_data") or {}).get("debt_vat_detect"),
                "revenue_detect": (d.get("extra_data") or {}).get("revenue_detect"),
            }
            if d.get("rc_center"):
                result["revenue_center"] = d["rc_center"]
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "get_pdf_url":
            doc_id = arguments["document_id"]
            response = issued_api.get_issued_document(
                company_id=active_company_id(), document_id=doc_id, fieldset="detailed"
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
                clients_api.list_clients, company_id=active_company_id()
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
            response = companies_api.get_company_info(company_id=active_company_id())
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
                company_id=active_company_id(),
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
            orig = get_client_by_id(client_id, fresh=True)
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
                company_id=active_company_id(),
                client_id=client_id,
                modify_client_request={"data": client_data}
            )
            cache.invalidate(f"client_{client_id}", active_company_id())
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
                suppliers_api.list_suppliers, company_id=active_company_id()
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
                company_id=active_company_id(),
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
                orig_resp = suppliers_api.get_supplier(company_id=active_company_id(), supplier_id=supplier_id)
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
                company_id=active_company_id(),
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
                language=arguments.get("language"),
                subject=arguments.get("subject"),
                e_invoice=arguments.get("e_invoice", True),
                expected_net=arguments.get("expected_net"),
                expected_gross=arguments.get("expected_gross"),
                ei_code=arguments.get("ei_code"),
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
            if bool(arguments.get("client_id")) == bool(arguments.get("supplier_id")):
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "Indicare supplier_id (anagrafica fornitori) oppure client_id, non entrambi."
                }, ensure_ascii=False))]
            e_invoice_type = arguments.get("e_invoice_type")
            if not e_invoice_type:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "e_invoice_type è obbligatorio: scegliere TD17, TD18 o TD19."
                }, ensure_ascii=False))]
            if e_invoice_type not in ("TD17", "TD18", "TD19"):
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "e_invoice_type non valido: usare TD17, TD18 o TD19."
                }, ensure_ascii=False))]
            related_documents = arguments.get("related_documents")
            if not isinstance(related_documents, list) or not related_documents:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "related_documents deve contenere almeno una fattura collegata."
                }, ensure_ascii=False))]
            for document in related_documents:
                if not str(document.get("id_documento") or "").strip():
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": "Ogni fattura collegata richiede id_documento."
                    }, ensure_ascii=False))]
                try:
                    datetime.strptime(document.get("date", ""), "%Y-%m-%d")
                except (TypeError, ValueError):
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": "La data di ogni fattura collegata deve essere YYYY-MM-DD."
                    }, ensure_ascii=False))]
            supplier_tax_regime = arguments.get("supplier_tax_regime", "RF18")
            if (
                len(supplier_tax_regime) != 4
                or not supplier_tax_regime.startswith("RF")
                or not supplier_tax_regime[2:].isdigit()
            ):
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "supplier_tax_regime deve avere formato RF seguito da due cifre."
                }, ensure_ascii=False))]
            date_str = arguments.get("date", datetime.now().strftime("%Y-%m-%d"))
            numeration = arguments.get("numeration")
            if numeration is None:
                # Omitting the series makes FIC use the default one, which restarted
                # at n. 1 when the year's autofatture lived in a named series.
                # Raw JSON: FIC sends empty maps as [] (e.g. dn_numerations), which
                # the SDK's pre-create model rejects.
                raw = issued_api.get_issued_document_pre_create_info_without_preload_content(
                    company_id=active_company_id(), type="self_supplier_invoice"
                )
                if raw.status != 200:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"Impossibile leggere le serie di numerazione (HTTP {raw.status}): indicare numeration (\"\" = serie predefinita)."
                    }, ensure_ascii=False))]
                numerations = (json.loads(raw.data).get("data") or {}).get("numerations")
                series = (numerations.get(date_str[:4]) if isinstance(numerations, dict) else None) or {}
                series = series if isinstance(series, dict) else {}
                if any(name != "" for name in series):
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"Per il {date_str[:4]} esistono serie di numerazione delle autofatture con nome: indicare numeration (e se serve number). Nessun documento creato.",
                        "series": series,
                    }, ensure_ascii=False))]
            result, error = build_issued_document(
                doc_type="self_supplier_invoice",
                client_id=arguments.get("client_id"),
                supplier_id=arguments.get("supplier_id"),
                items_data=arguments["items"],
                date_str=date_str,
                numeration=numeration,
                number=arguments.get("number"),
                payment_status=arguments.get("payment_status"),
                # FIC guidance: the autofattura records only the VAT due, never revenue.
                debt_vat_detect=arguments.get("debt_vat_detect", True),
                revenue_detect=arguments.get("revenue_detect", False),
                payment_days=arguments.get("payment_days", 30),
                visible_subject=arguments.get("visible_subject", ""),
                revenue_center=arguments.get("revenue_center"),
                e_invoice_type=e_invoice_type,
                related_documents=related_documents,
                supplier_tax_regime=supplier_tax_regime,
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
                company_id=active_company_id(), document_id=doc_id, fieldset="detailed"
            )
            orig = orig_resp.data.to_dict()

            if orig.get("type") != "proforma":
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Il documento {doc_id} non è una proforma (tipo: {orig.get('type')})"
                }, ensure_ascii=False))]

            client_id = orig.get("entity", {}).get("id")
            client_data = get_client_by_id(client_id, fresh=True) if client_id else None
            entity = build_entity_from_client(client_id, client_data) if (client_id and client_data) else orig.get("entity", {})

            date_str = arguments.get("date") or str(orig.get("date", datetime.now().strftime("%Y-%m-%d")))

            items_list = []
            for i in orig.get("items_list", []):
                items_list.append({
                    "name": i.get("name", ""),
                    "description": i.get("description", ""),
                    "qty": i.get("qty"),
                    "net_price": abs(i.get("net_price", 0)),
                    "vat": {"id": i.get("vat", {}).get("id", 0), "value": i.get("vat", {}).get("value", 22)}
                })

            orig_payments = orig.get("payments_list", [{}])
            payment_days = orig_payments[0].get("payment_terms", {}).get("days", 30) if orig_payments else 30

            invoice_date = datetime.strptime(date_str[:10], "%Y-%m-%d")
            due_date = invoice_date + timedelta(days=payment_days)
            total_gross = sum(i["qty"] * i["net_price"] * (1 + i["vat"]["value"] / 100) for i in items_list)

            revenue_center = arguments.get("revenue_center") or orig.get("rc_center")
            if revenue_center:
                known = fetch_revenue_centers(company_id=active_company_id())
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
                company_id=active_company_id(), create_issued_document_request=body
            )
            d = response.data.to_dict()

            if not keep_proforma:
                issued_api.delete_issued_document(company_id=active_company_id(), document_id=doc_id)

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
                company_id=active_company_id(), document_id=doc_id, fieldset="detailed"
            )
            orig = orig_resp.data.to_dict()

            if set(arguments) - {"document_id", "preview"} <= set(DETECTION_FIELDS) and _detections(arguments, orig):
                # Rilevazioni are bookkeeping only, not in the SDI XML: change them alone,
                # even on a sent document, without resending lines or payments.
                if orig.get("locked"):
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": "Impossibile modificare: il documento è bloccato in Fatture in Cloud"
                    }, ensure_ascii=False))]
                body_data = _keep_number({"extra_data": _detections(arguments, orig)}, orig)
                before = {k: (orig.get("extra_data") or {}).get(k) for k in DETECTION_FIELDS}
                if not arguments.get("preview", False):
                    _, saved = _modify_issued(doc_id, body_data, orig)
                    wrong = {k: (saved.get("extra_data") or {}).get(k) for k in DETECTION_FIELDS
                             if k in arguments and (saved.get("extra_data") or {}).get(k) != arguments[k]}
                    if wrong:
                        return [TextContent(type="text", text=json.dumps({
                            "success": False, "id": doc_id,
                            "error": f"Fatture in Cloud non ha salvato le Rilevazioni: rilette {wrong}.",
                        }, ensure_ascii=False))]
                return [TextContent(type="text", text=json.dumps({
                    "success": True, "id": doc_id, "number": orig.get("number"),
                    "preview": bool(arguments.get("preview", False)),
                    "before": before,
                    "after": {k: body_data["extra_data"].get(k) for k in DETECTION_FIELDS},
                    "message": "Rilevazioni aggiornate." if not arguments.get("preview") else "Anteprima: nessuna modifica effettuata.",
                }, ensure_ascii=False))]

            current_status = orig.get("ei_status")
            if current_status and current_status not in [None, "not_sent"]:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Impossibile modificare: documento già inviato allo SDI. Stato: {current_status}"
                }, ensure_ascii=False))]
            if orig.get("locked"):
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "Impossibile modificare: il documento è bloccato in Fatture in Cloud"
                }, ensure_ascii=False))]

            doc_type = orig.get("type", "invoice")
            is_credit_note = (doc_type == "credit_note")

            date_str = arguments.get("date") or str(orig.get("date", datetime.now().strftime("%Y-%m-%d")))
            visible_subject = arguments.get("visible_subject") if "visible_subject" in arguments else (orig.get("visible_subject") or "")

            if "items" in arguments:
                try:
                    items_list = build_update_items_list(arguments["items"])
                except ValueError as exc:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False, "error": str(exc)
                    }, ensure_ascii=False))]
            else:
                items_list = []
                for i in orig.get("items_list", []):
                    items_list.append({
                        "name": i.get("name", ""),
                        "description": i.get("description", ""),
                        "qty": i.get("qty"),
                        "net_price": abs(i.get("net_price", 0)),
                        "vat": {
                            "id": i.get("vat", {}).get("id"),
                            "value": i.get("vat", {}).get("value", 0),
                        }
                    })

            if "payment_days" in arguments:
                payment_days = arguments["payment_days"]
            else:
                orig_payments = orig.get("payments_list", [{}])
                payment_days = orig_payments[0].get("payment_terms", {}).get("days", 30) if orig_payments else 30

            invoice_date = datetime.strptime(date_str[:10], "%Y-%m-%d")
            due_date = invoice_date + timedelta(days=payment_days)
            calculated_totals = None
            if all(i["vat"].get("value") is not None for i in items_list):
                total_abs = sum(
                    abs(i["qty"] * i["net_price"]) * (1 + i["vat"]["value"] / 100)
                    for i in items_list
                )
            else:
                totals_items = []
                for item in items_list:
                    totals_item = dict(item)
                    totals_item["vat"] = {"id": item["vat"]["id"]}
                    totals_items.append(totals_item)
                totals_response = issued_api.get_existing_issued_document_totals(
                    company_id=active_company_id(),
                    document_id=doc_id,
                    get_existing_issued_document_totals_request={
                        "data": {"items_list": totals_items}
                    },
                )
                calculated_totals = totals_response.data.to_dict()
                total_abs = calculated_totals.get("amount_due")
                if total_abs is None:
                    raise ValueError(
                        "Fatture in Cloud non ha restituito amount_due nel calcolo totali"
                    )
            result_total = -total_abs if is_credit_note else total_abs

            # An autofattura's counterparty is a supplier: its id is not a client id.
            client_id = orig.get("entity", {}).get("id") if doc_type != "self_supplier_invoice" else None
            client_data = get_client_by_id(client_id, fresh=True) if client_id else None
            entity = build_entity_from_client(client_id, client_data) if (client_id and client_data) else orig.get("entity", {})

            if "revenue_center" in arguments:
                revenue_center = arguments["revenue_center"]
            else:
                revenue_center = orig.get("rc_center")
            if revenue_center:
                known = fetch_revenue_centers(company_id=active_company_id())
                if revenue_center not in known:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"revenue_center '{revenue_center}' non esiste. Disponibili: {known}."
                    }, ensure_ascii=False))]

            orig_payments = [preserve_payment(p) for p in (orig.get("payments_list") or [])]
            old_due = round(sum(float(p.get("amount", 0)) for p in orig_payments), 2)
            new_due = round(total_abs, 2)
            paid_payments = [
                p for p in orig_payments if _normalize_status(p.get("status")) == "paid"
            ]
            if paid_payments and old_due != new_due:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": (
                        "La modifica cambierebbe il totale da "
                        f"{old_due:.2f} a {new_due:.2f}, ma il documento contiene "
                        "pagamenti PAGATI. Nessuna modifica eseguita; correggere o "
                        "stornare esplicitamente i pagamenti prima di aggiornare le righe."
                    )
                }, ensure_ascii=False))]

            payments_list = orig_payments
            if not payments_list:
                payments_list = [{
                    "amount": new_due,
                    "due_date": due_date.strftime("%Y-%m-%d"),
                    "status": "not_paid",
                    "payment_terms": {"days": payment_days, "type": "standard"},
                }]
            elif old_due != new_due:
                unpaid = [
                    idx for idx, p in enumerate(payments_list)
                    if _normalize_status(p.get("status")) != "paid"
                ]
                if not unpaid:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": "Impossibile riallineare il totale: non esistono rate non pagate"
                    }, ensure_ascii=False))]
                idx = unpaid[-1]
                payments_list[idx]["amount"] = round(
                    float(payments_list[idx].get("amount", 0)) + new_due - old_due, 2
                )
            if "payment_days" in arguments or "date" in arguments:
                for payment in payments_list:
                    if _normalize_status(payment.get("status")) != "paid":
                        payment["due_date"] = due_date.strftime("%Y-%m-%d")
                        payment["payment_terms"] = {"days": payment_days, "type": "standard"}

            for item in items_list:
                item["vat"].pop("value", None)

            body_data = {
                "type": doc_type,
                "entity": entity,
                "date": date_str[:10],
                "visible_subject": visible_subject,
                "items_list": items_list,
                "payments_list": payments_list
            }
            if "currency" in arguments:
                body_data["currency"] = {
                    "id": arguments["currency"].upper(),
                    "exchange_rate": "1",
                }
            elif orig.get("currency"):
                body_data["currency"] = orig["currency"]
            if revenue_center:
                body_data["rc_center"] = revenue_center
            if doc_type in ("invoice", "credit_note"):
                body_data["e_invoice"] = True
                body_data["ei_data"] = {"payment_method": "MP05"}
            if orig.get("original_document"):
                body_data["original_document"] = orig["original_document"]
            for key in ("number", "numeration"):
                if key in arguments:
                    body_data[key] = arguments[key]
            _keep_number(body_data, orig)
            detections = _detections(arguments, orig)
            if detections:
                body_data["extra_data"] = detections

            if arguments.get("preview", False):
                if calculated_totals is None:
                    totals_response = issued_api.get_existing_issued_document_totals(
                        company_id=active_company_id(),
                        document_id=doc_id,
                        get_existing_issued_document_totals_request={"data": body_data},
                    )
                    calculated_totals = totals_response.data.to_dict()
                return [TextContent(type="text", text=json.dumps({
                    "success": True,
                    "preview": True,
                    "document_id": doc_id,
                    "totals": calculated_totals,
                    "payments": payments_list,
                    "message": "Anteprima calcolata da Fatture in Cloud. Nessuna modifica effettuata."
                }, indent=2, ensure_ascii=False, default=str))]

            response, _ = _modify_issued(doc_id, body_data, orig)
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
                company_id=active_company_id(), document_id=source_id, fieldset="detailed"
            )
            orig = response.data.to_dict()

            client_id = orig.get("entity", {}).get("id")
            client_data = get_client_by_id(client_id, fresh=True) if client_id else None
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
                    "vat": {"id": i.get("vat", {}).get("id", 0), "value": i.get("vat", {}).get("value", 22)}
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
                known = fetch_revenue_centers(company_id=active_company_id())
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
                company_id=active_company_id(), create_issued_document_request=body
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
                company_id=active_company_id(), document_id=doc_id, fieldset="detailed"
            )
            check_data = check.data.to_dict()
            current_status = check_data.get("ei_status")
            if current_status and current_status not in ["null", "not_sent", None]:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Impossibile eliminare: documento già inviato allo SDI. Stato: {current_status}"
                }, ensure_ascii=False))]
            issued_api.delete_issued_document(company_id=active_company_id(), document_id=doc_id)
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
                company_id=active_company_id(), document_id=doc_id, fieldset="detailed"
            )
            check_data = check.data.to_dict()
            current_status = check_data.get("ei_status")
            if current_status and current_status not in ["null", "rejected", None, "not_sent"]:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Documento già inviato o in elaborazione. Stato: {current_status}"
                }, ensure_ascii=False))]
            einvoice_api.send_e_invoice(
                company_id=active_company_id(), document_id=doc_id,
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
                company_id=active_company_id(), document_id=doc_id, fieldset="detailed"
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
                company_id=active_company_id(), document_id=doc_id, fieldset="detailed"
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
                company_id=active_company_id(), document_id=doc_id, schedule_email_request=email_data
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
                company_id=active_company_id(), type=doc_type, q=q, fieldset="detailed"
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
                company_id=active_company_id(), type="invoice", q=q, fieldset="detailed"
            )
            ndc_docs, ndc_meta = fetch_all_pages(
                issued_api.list_issued_documents,
                company_id=active_company_id(), type="credit_note", q=q, fieldset="detailed"
            )
            proforma_docs, proforma_meta = fetch_all_pages(
                issued_api.list_issued_documents,
                company_id=active_company_id(), type="proforma", q=q, fieldset="detailed"
            )

            totale_fatturato = totale_incassato = totale_da_incassare = totale_ndc = 0
            fatture_non_pagate = []

            for doc in emesse_docs:
                d = doc.to_dict()
                client_name = d.get('entity', {}).get('name', '') if d.get('entity') else ''
                if client_filter and client_filter not in client_name.lower():
                    continue
                totale_fatturato += get_total_from_doc(d)
                for p in d.get('payments_list', []):
                    status = _normalize_status(p.get('status'))
                    if status == 'paid':
                        totale_incassato += p.get('amount', 0)
                    elif status == 'not_paid':
                        totale_da_incassare += p.get('amount', 0)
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

            # FIC's "Crediti verso clienti" KPI explicitly includes proformas.
            # They contribute to open customer credit, but never to revenue or
            # collected invoice revenue.
            for doc in proforma_docs:
                d = doc.to_dict()
                client_name = d.get('entity', {}).get('name', '') if d.get('entity') else ''
                if client_filter and client_filter not in client_name.lower():
                    continue
                for payment in d.get("payments_list", []) or []:
                    if _normalize_status(payment.get("status")) == "not_paid":
                        amount = payment.get("amount", 0) or 0
                        totale_da_incassare += amount
                        fatture_non_pagate.append({
                            "number": d.get("number"),
                            "client": client_name,
                            "amount": amount,
                            "due_date": str(payment.get("due_date") or ""),
                            "document_type": "proforma",
                        })

            totale_costi = totale_pagato_fornitori = totale_da_pagare = 0
            scadenze_fornitori = []
            costi_meta = {"truncated": False}
            if not client_filter:
                ricevute_docs, costi_meta = fetch_all_pages(
                    received_api.list_received_documents,
                    company_id=active_company_id(), type="expense", q=q, fieldset="detailed"
                )
                for doc in ricevute_docs:
                    d = doc.to_dict()
                    gross = d.get('amount_gross') or d.get('amount_net') or 0
                    totale_costi += gross
                    payments = d.get("payments_list") or []
                    if not payments:
                        # Older/simple received documents can have no schedule.
                        # With no evidence of a registered payment, expose the
                        # full gross as outstanding instead of hiding the debt.
                        totale_da_pagare += gross
                        scadenze_fornitori.append({
                            "document_id": d.get("id"),
                            "supplier": (d.get("entity") or {}).get("name", ""),
                            "amount": gross,
                            "due_date": str(d.get("next_due_date") or ""),
                        })
                        continue
                    for payment in payments:
                        amount = payment.get("amount", 0) or 0
                        status = _normalize_status(payment.get("status"))
                        if status == "paid":
                            totale_pagato_fornitori += amount
                        elif status == "not_paid":
                            totale_da_pagare += amount
                            scadenze_fornitori.append({
                                "document_id": d.get("id"),
                                "supplier": (d.get("entity") or {}).get("name", ""),
                                "amount": amount,
                                "due_date": str(payment.get("due_date") or ""),
                            })

            fatture_non_pagate.sort(key=lambda x: x.get('due_date', ''))
            scadenze_fornitori.sort(key=lambda x: x.get('due_date', ''))
            utile_impresa = fatturato_netto - totale_costi
            indice_redditivita = (
                round((utile_impresa / fatturato_netto) * 100, 2)
                if fatturato_netto and not client_filter else
                (0.0 if not client_filter else "N/A")
            )
            result = {
                "anno": year,
                "filtro_cliente": client_filter or None,
                "fatturato_lordo": round(totale_fatturato, 2),
                "note_credito": round(totale_ndc, 2),
                "fatturato_netto": round(fatturato_netto, 2),
                "incassato": round(totale_incassato, 2),
                # Receivables come from open installments. They are not a
                # balancing plug against net revenue: credit notes and
                # payments are separate accounting events.
                "da_incassare": round(totale_da_incassare, 2),
                "crediti_verso_clienti": round(totale_da_incassare, 2),
                "costi_totali": round(totale_costi, 2) if not client_filter else "N/A (filtro cliente attivo)",
                "pagato_fornitori": round(totale_pagato_fornitori, 2) if not client_filter else "N/A (filtro cliente attivo)",
                "da_pagare": round(totale_da_pagare, 2) if not client_filter else "N/A (filtro cliente attivo)",
                "debiti_verso_fornitori": round(totale_da_pagare, 2) if not client_filter else "N/A (filtro cliente attivo)",
                "utile_impresa": round(utile_impresa, 2) if not client_filter else "N/A",
                "indice_redditivita_percentuale": indice_redditivita,
                "margine_lordo": round(utile_impresa, 2) if not client_filter else "N/A",
                "prossime_scadenze": fatture_non_pagate[:10],
                "prossime_scadenze_fornitori": scadenze_fornitori[:10] if not client_filter else [],
            }
            # If any underlying list hit the pagination cap these totals understate
            # reality — flag it loudly rather than letting the summary look complete.
            if (emesse_meta["truncated"] or ndc_meta["truncated"]
                    or proforma_meta["truncated"] or costi_meta["truncated"]):
                result["truncated"] = True
                result["warning"] = (
                    f"Risultato parziale: superato il limite di {MAX_LIST_PAGES} pagine "
                    "su almeno una lista; i totali sottostimano i valori reali."
                )
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "find_billed_cards":
            result = find_billed_cards(
                arguments["client_id"], arguments["task_ids"], arguments["invoice_date"]
            )
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "verify_invoice":
            result = verify_invoice(arguments)
            return [TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]

        elif name == "check_numeration":
            year = arguments.get("year", datetime.now().year)
            q = f"date >= '{year}-01-01' and date <= '{year}-12-31'"
            raw_docs, num_meta = fetch_all_pages(
                issued_api.list_issued_documents,
                company_id=active_company_id(), type="invoice", q=q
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
            cost = fetch_cost_centers(company_id=active_company_id())
            revenue = fetch_revenue_centers(company_id=active_company_id())
            centers = sorted(set(cost) | set(revenue))
            return [TextContent(type="text", text=json.dumps(centers, indent=2, ensure_ascii=False))]

        elif name == "list_payment_accounts":
            accounts = fetch_payment_accounts(company_id=active_company_id())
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
            accounts = fetch_payment_accounts(company_id=active_company_id())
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
                    company_id=active_company_id(), document_id=document_id, fieldset="detailed"
                )
            else:
                resp = issued_api.get_issued_document(
                    company_id=active_company_id(), document_id=document_id, fieldset="detailed"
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
                upd, _ = _modify_received(document_id, body["data"], resp.data.to_dict())
            else:
                upd, _ = _modify_issued(document_id, body["data"], resp.data.to_dict())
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
            accounts = fetch_payment_accounts(company_id=active_company_id())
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
                    company_id=active_company_id(), document_id=document_id, fieldset="detailed"
                )
            else:
                resp = issued_api.get_issued_document(
                    company_id=active_company_id(), document_id=document_id, fieldset="detailed"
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
                _modify_received(document_id, body["data"], resp.data.to_dict())
            else:
                _modify_issued(document_id, body["data"], resp.data.to_dict())
            return [TextContent(type="text", text=json.dumps({
                "success": True, "document_id": document_id, "document_type": document_type,
                "to_payment_account_id": to_account_id,
                "changed_count": len(changed), "changed": changed,
                "message": f"Spostato/i {len(changed)} pagamento/i sul conto {to_account_id}.",
            }, indent=2, ensure_ascii=False))]

        elif name == "edit_payment":
            document_id = arguments["document_id"]
            payment_id = arguments.get("payment_id")
            paid_date = arguments.get("paid_date")
            payment_account_id = arguments.get("payment_account_id")
            status = arguments.get("status")
            document_type = arguments.get("document_type", "received")
            preview = bool(arguments.get("preview", False))

            if document_type not in ("issued", "received"):
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "error": "document_type deve essere 'issued' o 'received'"
                }, ensure_ascii=False))]
            if paid_date is None and payment_account_id is None and status is None:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "Specifica almeno uno tra paid_date, payment_account_id e status.",
                }, ensure_ascii=False))]
            if status not in (None, "paid", "not_paid", "reversed"):
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "status deve essere paid, not_paid o reversed.",
                }, ensure_ascii=False))]
            if status in ("not_paid", "reversed") and (
                paid_date is not None or payment_account_id is not None
            ):
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Lo stato {status} non accetta paid_date o payment_account_id.",
                }, ensure_ascii=False))]
            if paid_date is not None:
                try:
                    datetime.strptime(paid_date, "%Y-%m-%d")
                except (TypeError, ValueError):
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"paid_date deve essere in formato YYYY-MM-DD (ricevuto: {paid_date})",
                    }, ensure_ascii=False))]

            if payment_account_id is not None:
                accounts = fetch_payment_accounts(company_id=active_company_id())
                valid_ids = [a.get("id") for a in accounts]
                if payment_account_id not in valid_ids:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"payment_account_id {payment_account_id} non esiste. "
                                 f"Conti disponibili: "
                                 + str([{"id": a.get("id"), "name": a.get("name")}
                                        for a in accounts])
                                 + ". Usa list_payment_accounts.",
                    }, ensure_ascii=False))]

            if document_type == "received":
                resp = received_api.get_received_document(
                    company_id=active_company_id(), document_id=document_id, fieldset="detailed"
                )
            else:
                resp = issued_api.get_issued_document(
                    company_id=active_company_id(), document_id=document_id, fieldset="detailed"
                )
            orig_payments = resp.data.to_dict().get("payments_list") or []
            if payment_id is None:
                if len(orig_payments) != 1:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"Il documento ha {len(orig_payments)} rate: indicare payment_id.",
                    }, ensure_ascii=False))]
                payment_id = orig_payments[0].get("id")
            new_list, changed, edit_error = _edit_registered_payment(
                orig_payments, payment_id=payment_id, paid_date=paid_date,
                payment_account_id=payment_account_id, status=status,
            )
            if edit_error:
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "document_id": document_id,
                    "document_type": document_type, "changed_count": 0,
                    "error": edit_error,
                }, ensure_ascii=False))]
            if not changed:
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "document_id": document_id,
                    "document_type": document_type, "changed_count": 0,
                    "error": f"Nessuna modifica applicabile al pagamento {payment_id}. "
                             "Verifica che sia già pagato e che i nuovi valori siano diversi.",
                }, ensure_ascii=False))]

            result = {
                "success": True, "preview": preview, "document_id": document_id,
                "document_type": document_type,
                "changed_count": len(changed), "changed": changed,
            }
            if status == "reversed":
                result["note"] = (
                    "Lo stato reversed riguarda solo la rata: non crea né sostituisce "
                    "una nota di credito, che va emessa separatamente."
                )
            if preview:
                result["message"] = (
                    f"Anteprima: {len(changed)} pagamento/i verrebbe/ro modificato/i. "
                    "Nessuna modifica effettuata."
                )
                return [TextContent(type="text", text=json.dumps(
                    result, indent=2, ensure_ascii=False
                ))]

            body = {"data": {"payments_list": new_list}}
            if document_type == "received":
                _, saved = _modify_received(document_id, body["data"], resp.data.to_dict())
            else:
                _, saved = _modify_issued(document_id, body["data"], resp.data.to_dict())
            if status is not None:
                # reversed on received documents is not in FIC's documented enum: trust the read-back.
                saved_status = next((_normalize_status(p.get("status"))
                                     for p in saved.get("payments_list") or [] if p.get("id") == payment_id), None)
                if saved_status != status:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False, "document_id": document_id, "document_type": document_type,
                        "error": f"Scrittura eseguita, ma rileggendo il documento la rata {payment_id} "
                                 f"risulta {saved_status} invece di {status}. Dati rimossi dalla rata, "
                                 "da ripristinare con edit_payment se serve: vedi changed.",
                        "changed": changed,
                    }, ensure_ascii=False))]
            result["message"] = f"Modificato/i {len(changed)} pagamento/i."
            return [TextContent(type="text", text=json.dumps(
                result, indent=2, ensure_ascii=False
            ))]

        elif name == "delete_payment":
            document_id = arguments["document_id"]
            payment_id = arguments.get("payment_id")
            document_type = arguments.get("document_type", "received")
            preview = bool(arguments.get("preview", False))

            if document_type not in ("issued", "received"):
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "document_type deve essere 'issued' o 'received'",
                }, ensure_ascii=False))]
            if payment_id is None:
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "error": "payment_id è obbligatorio.",
                }, ensure_ascii=False))]

            if document_type == "received":
                resp = received_api.get_received_document(
                    company_id=active_company_id(), document_id=document_id, fieldset="detailed"
                )
            else:
                resp = issued_api.get_issued_document(
                    company_id=active_company_id(), document_id=document_id, fieldset="detailed"
                )
            orig_payments = resp.data.to_dict().get("payments_list") or []
            new_list, deleted = _delete_payment(
                orig_payments, payment_id=payment_id
            )
            if deleted is None:
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "document_id": document_id,
                    "document_type": document_type,
                    "error": f"Pagamento {payment_id} non trovato. Nessuna modifica effettuata.",
                }, ensure_ascii=False))]

            result = {
                "success": True, "preview": preview, "document_id": document_id,
                "document_type": document_type, "deleted": deleted,
                "remaining_payment_count": len(new_list),
            }
            if preview:
                result["message"] = (
                    f"Anteprima: il pagamento {payment_id} verrebbe eliminato. "
                    "Nessuna modifica effettuata."
                )
                return [TextContent(type="text", text=json.dumps(
                    result, indent=2, ensure_ascii=False
                ))]

            body = {"data": {"payments_list": new_list}}
            if document_type == "received":
                _modify_received(document_id, body["data"], resp.data.to_dict())
            else:
                _modify_issued(document_id, body["data"], resp.data.to_dict())
            result["message"] = f"Pagamento {payment_id} eliminato."
            return [TextContent(type="text", text=json.dumps(
                result, indent=2, ensure_ascii=False
            ))]

        elif name == "replace_payments":
            document_id = arguments["document_id"]
            payment_id = arguments.get("payment_id")
            replacements = arguments.get("replacements")
            document_type = arguments.get("document_type", "received")
            preview = bool(arguments.get("preview", False))

            if document_type not in ("issued", "received"):
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "document_type deve essere 'issued' o 'received'",
                }, ensure_ascii=False))]
            if payment_id is None:
                return [TextContent(type="text", text=json.dumps({
                    "success": False, "error": "payment_id è obbligatorio.",
                }, ensure_ascii=False))]
            if not isinstance(replacements, list) or not replacements:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "replacements deve contenere almeno una nuova rata.",
                }, ensure_ascii=False))]

            allowed_keys = {"amount", "payment_account_id", "paid_date", "due_date"}
            replacement_total = Decimal("0")
            account_ids = set()
            for index, replacement in enumerate(replacements, 1):
                if not isinstance(replacement, dict):
                    error = f"Replacement {index}: deve essere un oggetto."
                    return [TextContent(type="text", text=json.dumps({
                        "success": False, "error": error,
                    }, ensure_ascii=False))]
                unknown = set(replacement) - allowed_keys
                settlement = {"payment_account_id", "paid_date"}
                required = {"amount"} | (settlement if settlement & set(replacement) else set())
                missing = required - set(replacement)
                if unknown or missing:
                    detail = (
                        f"campi mancanti {sorted(missing)}" if missing
                        else f"campi non supportati {sorted(unknown)}"
                    )
                    return [TextContent(type="text", text=json.dumps({
                        "success": False, "error": f"Replacement {index}: {detail}.",
                    }, ensure_ascii=False))]
                try:
                    amount_decimal = Decimal(str(replacement["amount"]))
                except (InvalidOperation, TypeError, ValueError):
                    amount_decimal = Decimal("0")
                if amount_decimal <= 0:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"Replacement {index}: amount deve essere positivo.",
                    }, ensure_ascii=False))]
                for date_key in ("paid_date", "due_date"):
                    if date_key not in replacement:
                        continue
                    try:
                        datetime.strptime(replacement[date_key], "%Y-%m-%d")
                    except (TypeError, ValueError):
                        return [TextContent(type="text", text=json.dumps({
                            "success": False,
                            "error": f"Replacement {index}: {date_key} deve essere YYYY-MM-DD.",
                        }, ensure_ascii=False))]
                replacement_total += amount_decimal
                if "payment_account_id" not in replacement:
                    continue
                account_id = replacement["payment_account_id"]
                if not isinstance(account_id, int) or isinstance(account_id, bool):
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"Replacement {index}: payment_account_id deve essere intero.",
                    }, ensure_ascii=False))]
                account_ids.add(account_id)

            accounts = fetch_payment_accounts(company_id=active_company_id()) if account_ids else []
            valid_ids = {a.get("id") for a in accounts}
            unknown_accounts = sorted(account_ids - valid_ids)
            if unknown_accounts:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"payment_account_id inesistenti: {unknown_accounts}. "
                             "Usa list_payment_accounts.",
                }, ensure_ascii=False))]

            if document_type == "received":
                resp = received_api.get_received_document(
                    company_id=active_company_id(), document_id=document_id, fieldset="detailed"
                )
            else:
                resp = issued_api.get_issued_document(
                    company_id=active_company_id(), document_id=document_id, fieldset="detailed"
                )
            orig_payments = resp.data.to_dict().get("payments_list") or []
            new_list, original = _replace_payment(
                orig_payments, payment_id=payment_id, replacements=replacements
            )
            if original is None:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Pagamento {payment_id} non trovato. Nessuna modifica effettuata.",
                }, ensure_ascii=False))]

            original_amount = Decimal(str(original.get("amount", 0)))
            if replacement_total.quantize(Decimal("0.01")) != original_amount.quantize(Decimal("0.01")):
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"La somma delle nuove rate ({replacement_total:.2f}) deve "
                             f"coincidere con l'importo originale ({original_amount:.2f}).",
                }, ensure_ascii=False))]

            result = {
                "success": True, "preview": preview, "document_id": document_id,
                "document_type": document_type, "payment_id": payment_id,
                "replaced_amount": float(original_amount),
                "replacement_count": len(replacements),
                "replacements": replacements,
            }
            if preview:
                result["message"] = (
                    f"Anteprima: il pagamento {payment_id} verrebbe sostituito con "
                    f"{len(replacements)} rate in una sola richiesta. Nessuna modifica effettuata."
                )
                return [TextContent(type="text", text=json.dumps(
                    result, indent=2, ensure_ascii=False
                ))]

            body = {"data": {"payments_list": new_list}}
            if document_type == "received":
                _modify_received(document_id, body["data"], resp.data.to_dict())
            else:
                _modify_issued(document_id, body["data"], resp.data.to_dict())
            result["message"] = (
                f"Pagamento {payment_id} sostituito con {len(replacements)} rate "
                "in una sola modifica del documento."
            )
            return [TextContent(type="text", text=json.dumps(
                result, indent=2, ensure_ascii=False
            ))]

        elif name == "get_received_document":
            doc_id = arguments["document_id"]
            response = received_api.get_received_document(
                company_id=active_company_id(), document_id=doc_id, fieldset="detailed"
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
                    "id": p.get("id"),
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
                known = fetch_cost_centers(company_id=active_company_id())
                if cost_center not in known:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"cost_center '{cost_center}' non esiste. Disponibili: {known}."
                    }, ensure_ascii=False))]

            date_str = arguments.get("date", datetime.now().strftime("%Y-%m-%d"))
            amount_net = arguments["amount_net"]
            amount_vat = arguments.get("amount_vat", 0)
            amount_gross = round(amount_net + amount_vat, 2)

            entity = {"name": arguments["supplier_name"]}
            if arguments.get("supplier_vat_number"):
                entity["vat_number"] = arguments["supplier_vat_number"]

            body_data = {
                "type": doc_type,
                "entity": entity,
                "date": date_str,
                "amount_net": amount_net,
                "amount_vat": amount_vat,
                "amount_gross": amount_gross,
                # FIC validates payments_sum against amount_gross even while
                # creating an unpaid received document. Keep registration of
                # the real payment separate: register_payment will later turn
                # this installment into PAID and attach its account/date.
                "payments_list": [{
                    "amount": amount_gross,
                    "due_date": date_str,
                    "status": "not_paid",
                }],
            }
            if arguments.get("category"):
                body_data["category"] = arguments["category"]
            if arguments.get("description"):
                body_data["description"] = arguments["description"]
            if cost_center:
                body_data["rc_center"] = cost_center
            if arguments.get("attachment_token"):
                body_data["attachment_token"] = arguments["attachment_token"]

            response = received_api.create_received_document(
                company_id=active_company_id(),
                create_received_document_request={"data": body_data}
            )
            d = response.data.to_dict()
            result = {
                "success": True,
                "id": d.get("id"),
                "type": d.get("type"),
                "supplier": d.get("entity", {}).get("name") if d.get("entity") else arguments["supplier_name"],
                "date": str(d.get("date", "")),
                "amount_gross": (
                    d.get("amount_gross")
                    if d.get("amount_gross") is not None
                    else amount_gross
                ),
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
                known = fetch_cost_centers(company_id=active_company_id())
                if new_cc not in known:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"cost_center '{new_cc}' non esiste. Disponibili: {known}."
                    }, ensure_ascii=False))]
            try:
                orig_resp = received_api.get_received_document(
                    company_id=active_company_id(), document_id=document_id, fieldset="detailed"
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
                company_id=active_company_id(), document_id=document_id,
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
                    company_id=active_company_id(), document_id=document_id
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

        elif name == "upload_received_document_attachment":
            document_id = arguments.get("document_id")
            file_url = arguments.get("file_url")
            if bool(file_url) == bool(arguments.get("file_path")):
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "Indicare esattamente uno tra file_path e file_url."
                }, ensure_ascii=False))]
            if REMOTE_MODE and not file_url:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "file_path legge file dal disco del server e non è disponibile "
                             "sul server remoto: usa file_url."
                }, ensure_ascii=False))]
            if file_url:
                url_name = Path(urllib.parse.unquote(urllib.parse.urlsplit(file_url).path)).name
                file_path = None
                filename = arguments.get("filename") or url_name
            else:
                file_path = Path(arguments["file_path"]).expanduser()
                filename = arguments.get("filename") or file_path.name
            allowed_extensions = {
                ".png", ".jpg", ".gif", ".pdf", ".zip",
                ".xls", ".xlsx", ".doc", ".docx",
            }
            if file_path is not None and not file_path.is_absolute():
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "file_path deve essere un percorso assoluto."
                }, ensure_ascii=False))]
            if file_path is not None and not file_path.is_file():
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"File non trovato o non regolare: {file_path}"
                }, ensure_ascii=False))]
            if Path(filename).suffix.lower() not in allowed_extensions:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": "Formato allegato non supportato. Formati ammessi: "
                             + ", ".join(sorted(allowed_extensions))
                             + (". Con file_url indicare filename se l'URL non termina col nome del file." if file_url else "")
                }, ensure_ascii=False))]
            if file_url:
                try:
                    content = _fetch_attachment(file_url)
                except (ValueError, urllib3.exceptions.HTTPError, OSError) as exc:
                    msg = str(exc) if isinstance(exc, ValueError) else f"Download di file_url non riuscito ({type(exc).__name__})."
                    return [TextContent(type="text", text=json.dumps({
                        "success": False, "error": msg
                    }, ensure_ascii=False))]
            else:
                content = file_path.read_bytes()

            try:
                original = None
                if document_id is not None:
                    original_response = received_api.get_received_document(
                        company_id=active_company_id(), document_id=document_id, fieldset="detailed"
                    )
                    original = original_response.data.to_dict()
                upload_response = received_api.upload_received_document_attachment(
                    company_id=active_company_id(),
                    filename=filename,
                    attachment=(filename, content),
                )
                token = (
                    upload_response.data.attachment_token
                    if upload_response.data is not None else None
                )
                if not token:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": "FattureInCloud non ha restituito il token dell'allegato."
                    }, ensure_ascii=False))]

                if original is not None:
                    # FIC's upload endpoint only stages the file. Association requires a
                    # document update with the returned token. The modify endpoint replaces
                    # the resource, so preserve all writable fields from the detailed document.
                    readonly_fields = {
                        "id", "amount_gross", "e_invoice", "next_due_date",
                        "attachment_url", "attachment_preview_url", "locked",
                        "created_at", "updated_at", "ei_reception_date",
                        "is_from_pending_expenses",
                    }
                    data = {
                        key: value for key, value in original.items()
                        if key not in readonly_fields and value is not None
                    }
                    data["attachment_token"] = token
                    received_api.modify_received_document(
                        company_id=active_company_id(),
                        document_id=document_id,
                        modify_received_document_request={"data": data},
                    )
            except (OSError, ApiException) as exc:
                status = getattr(exc, "status", None)
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Impossibile caricare l'allegato sul documento {document_id}"
                             + (f": HTTP {status}" if status else f": {exc}")
                }, ensure_ascii=False))]

            return [TextContent(type="text", text=json.dumps({
                "success": True,
                "document_id": document_id,
                "filename": filename,
                "attachment_token": token,
                "associated": document_id is not None,
                "message": (
                    f"Allegato '{filename}' caricato sul documento ricevuto {document_id}."
                    if document_id is not None else
                    "File caricato. Usa attachment_token in create_received_document."
                )
            }, ensure_ascii=False))]

        elif name == "delete_received_document_attachment":
            document_id = arguments["document_id"]
            try:
                received_api.delete_received_document_attachment(
                    company_id=active_company_id(), document_id=document_id
                )
            except ApiException as exc:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Impossibile rimuovere l'allegato dal documento {document_id}: "
                             f"{exc.status or ''} (documento o allegato non trovato)."
                }, ensure_ascii=False))]
            return [TextContent(type="text", text=json.dumps({
                "success": True,
                "document_id": document_id,
                "message": f"Allegato rimosso dal documento ricevuto {document_id}."
            }, ensure_ascii=False))]

        elif name == "list_f24":
            year = arguments.get("year")
            month = arguments.get("month")
            raw, meta = fetch_all_pages(taxes_api.list_f24, company_id=active_company_id())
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

        elif name == "get_f24":
            document_id = arguments["document_id"]
            resp = taxes_api.get_f24(company_id=active_company_id(), document_id=document_id)
            return [TextContent(type="text", text=json.dumps(
                _normalize_f24(resp.data.to_dict()), indent=2, ensure_ascii=False))]

        elif name == "create_f24":
            due_date = arguments["due_date"]
            amount = arguments["amount"]
            status = arguments.get("status", "not_paid")
            account_id = arguments.get("payment_account_id")
            error = _validate_f24_data(
                due_date=due_date, amount=amount, status=status,
                payment_account_id=account_id,
            )
            if error:
                return [TextContent(type="text", text=json.dumps(
                    {"success": False, "error": error}, ensure_ascii=False))]
            if account_id is not None:
                accounts = fetch_payment_accounts(company_id=active_company_id())
                if account_id not in [a.get("id") for a in accounts]:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"payment_account_id {account_id} non esiste. Usa list_payment_accounts."
                    }, ensure_ascii=False))]
            data = {
                "due_date": due_date,
                "amount": round(float(Decimal(str(amount))), 2),
                "status": status,
            }
            if account_id is not None:
                data["payment_account"] = {"id": account_id}
            for field in ("description", "attachment_token"):
                if arguments.get(field) is not None:
                    data[field] = arguments[field]
            resp = taxes_api.create_f24(
                company_id=active_company_id(), create_f24_request={"data": data}
            )
            f24 = _normalize_f24(resp.data.to_dict())
            return [TextContent(type="text", text=json.dumps({
                "success": True, "f24": f24,
                "message": f"F24 creato (ID {f24['id']}).",
            }, indent=2, ensure_ascii=False))]

        elif name == "modify_f24":
            document_id = arguments["document_id"]
            current_resp = taxes_api.get_f24(
                company_id=active_company_id(), document_id=document_id
            )
            current = current_resp.data.to_dict()
            due_date = arguments.get("due_date", str(current.get("due_date", ""))[:10])
            amount = arguments.get("amount", current.get("amount"))
            status = arguments.get(
                "status", _normalize_status(current.get("status")) or "not_paid"
            )
            current_account = current.get("payment_account") or {}
            account_id = arguments.get("payment_account_id", current_account.get("id"))
            error = _validate_f24_data(
                due_date=due_date, amount=amount, status=status,
                payment_account_id=account_id,
            )
            if error:
                return [TextContent(type="text", text=json.dumps(
                    {"success": False, "error": error}, ensure_ascii=False))]
            if account_id is not None and (
                arguments.get("payment_account_id") is not None
                or arguments.get("status") == "paid"
            ):
                accounts = fetch_payment_accounts(company_id=active_company_id())
                if account_id not in [a.get("id") for a in accounts]:
                    return [TextContent(type="text", text=json.dumps({
                        "success": False,
                        "error": f"payment_account_id {account_id} non esiste. Usa list_payment_accounts."
                    }, ensure_ascii=False))]
            data = {
                "due_date": due_date,
                "amount": round(float(Decimal(str(amount))), 2),
                "status": status,
            }
            description = arguments.get("description", current.get("description"))
            if description is not None:
                data["description"] = description
            if account_id is not None:
                data["payment_account"] = {"id": account_id}
            if arguments.get("attachment_token") is not None:
                data["attachment_token"] = arguments["attachment_token"]
            resp = taxes_api.modify_f24(
                company_id=active_company_id(), document_id=document_id,
                modify_f24_request={"data": data},
            )
            f24 = _normalize_f24(resp.data.to_dict())
            return [TextContent(type="text", text=json.dumps({
                "success": True, "f24": f24,
                "message": f"F24 {document_id} aggiornato.",
            }, indent=2, ensure_ascii=False))]

        elif name == "delete_f24":
            document_id = arguments["document_id"]
            taxes_api.delete_f24(company_id=active_company_id(), document_id=document_id)
            return [TextContent(type="text", text=json.dumps({
                "success": True, "document_id": document_id,
                "message": f"F24 {document_id} eliminato.",
            }, ensure_ascii=False))]

        elif name == "list_receipts":
            year = arguments.get("year")
            month = arguments.get("month")
            raw, meta = fetch_all_pages(receipts_api.list_receipts, company_id=active_company_id())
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
            kwargs = {"company_id": active_company_id(), "date_from": date_from, "date_to": date_to}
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
            resp = cashbook_api.get_cashbook_entry(company_id=active_company_id(), document_id=entry_id)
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
            accounts = fetch_payment_accounts(company_id=active_company_id())
            valid = {a.get("id"): a for a in accounts}
            if account_id not in valid:
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"payment_account_id {account_id} non esiste. Conti disponibili: "
                             + str([{"id": a.get("id"), "name": a.get("name")} for a in accounts])
                             + ". Usa list_payment_accounts."
                }, ensure_ascii=False))]
            resp = cashbook_api.list_cashbook_entries(
                company_id=active_company_id(), date_from=date_from, date_to=date_to,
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
            accounts = fetch_payment_accounts(company_id=active_company_id())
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
                company_id=active_company_id(), create_cashbook_entry_request={"data": data}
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
            resp = cashbook_api.get_cashbook_entry(company_id=active_company_id(), document_id=entry_id)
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
                accounts = fetch_payment_accounts(company_id=active_company_id())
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
                company_id=active_company_id(), document_id=entry_id,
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
            resp = cashbook_api.get_cashbook_entry(company_id=active_company_id(), document_id=entry_id)
            existing = resp.data.to_dict()
            kind = _normalize_status(existing.get("kind")) or "cashbook"
            if kind != "cashbook":
                return [TextContent(type="text", text=json.dumps({
                    "success": False,
                    "error": f"Solo le voci manuali (kind=cashbook) sono eliminabili; questa è "
                             f"kind={kind}. Gestiscila dal suo documento per non desincronizzare "
                             f"la contabilità."
                }, ensure_ascii=False))]
            cashbook_api.delete_cashbook_entry(company_id=active_company_id(), document_id=entry_id)
            return [TextContent(type="text", text=json.dumps({
                "success": True, "entry_id": entry_id,
                "message": f"Voce di prima nota {entry_id} eliminata."
            }, ensure_ascii=False))]

        else:
            return [TextContent(type="text", text=f"Tool '{name}' non trovato")]

    except Exception as e:
        if not EXPOSE_TRACEBACKS:
            # Remote mode: str(e) of an ApiException carries FIC's response body
            # (client and invoice data), which must not end up in the host's logs.
            print(f"tool {name} failed: {type(e).__name__} {getattr(e, 'status', '') or ''}",
                  file=sys.stderr)
            return [TextContent(type="text", text=f"Errore: {str(e)}")]
        return [TextContent(type="text", text=f"Errore: {str(e)}\n{traceback.format_exc()}")]


# MCP Events (io.modelcontextprotocol/events), poll delivery. FIC allows 40,000
# requests a month per company, so a subscription polls every 15 minutes: one
# list call per document type, about 2,900 calls a month each.
EVENTS_EXTENSION = "io.modelcontextprotocol/events"
EVENT_POLL_MS = 15 * 60 * 1000
EVENT_PAGE_SIZE = 20


def _payload_schema(**extra) -> dict:
    fields = {"title": "string", "id": "integer", "supplier": "string", "date": "string",
              "total": "number", **extra}
    return {"type": "object", "properties": {k: {"type": t} for k, t in fields.items()}}


def _pending_event(d) -> dict:
    return {
        "title": d.subject or d.filename or f"Documento in arrivo {d.id}",
        "id": d.id, "source": d.type.value if d.type else None,
        "supplier": d.supplier_name, "date": str(d.var_date or ""),
        "total": d.amount_gross,
    }


def _received_event(d) -> dict:
    supplier = d.entity.name if d.entity else None
    return {
        "title": f"{supplier or 'Fornitore'}: {d.description or d.invoice_number or d.id}",
        "id": d.id, "type": d.type.value if d.type else None, "supplier": supplier,
        "number": d.invoice_number, "date": str(d.var_date or ""), "total": d.amount_gross,
    }


EVENTS = {
    "received_document.arrived": {
        "description": "A supplier document reached the FIC inbox (SDI e-invoice or e-mail) "
                       "and waits to be registered",
        "list": received_api.list_pending_received_documents,
        "types": ("agyo", "mail"),
        "data": _pending_event,
        "payloadSchema": _payload_schema(source="string"),
    },
    "received_document.created": {
        "description": "A purchase invoice was registered in FIC",
        "list": received_api.list_received_documents,
        "types": ("expense",),
        "data": _received_event,
        "payloadSchema": _payload_schema(type="string", number="string"),
    },
}


def _newer_than(list_fn, doc_type: str, floor: int) -> list:
    found, page = [], 1
    while True:
        resp = _list_page(list_fn, company_id=active_company_id(), type=doc_type,
                          sort="-id", page=page, per_page=EVENT_PAGE_SIZE)
        rows = resp.data or []
        fresh = [d for d in rows if d.id > floor]
        found.extend(fresh)
        if len(fresh) < len(rows) or page >= (resp.last_page or 1):
            return found
        page += 1


def poll_event(name: str, cursor: str | None) -> dict:
    spec = EVENTS[name]
    list_fn = spec["list"]
    if cursor is None:
        newest = [d.id for t in spec["types"]
                  for d in (_list_page(list_fn, company_id=active_company_id(), type=t,
                                       sort="-id", page=1, per_page=1).data or [])]
        return {"events": [], "cursor": str(max(newest, default=0)), "nextPollMs": EVENT_POLL_MS}
    floor = int(cursor)
    docs = sorted((d for t in spec["types"] for d in _newer_than(list_fn, t, floor)),
                  key=lambda d: d.id)
    seen_at = datetime.now().astimezone().isoformat(timespec="seconds")
    return {
        "events": [{"eventId": str(d.id), "name": name, "timestamp": seen_at,
                    "data": spec["data"](d)} for d in docs],
        "cursor": str(max((d.id for d in docs), default=floor)),
        "nextPollMs": EVENT_POLL_MS,
    }


class EventPollParams(RequestParams):
    model_config = ConfigDict(extra="allow")
    name: str
    cursor: str | None = None


async def _list_events(_ctx, _params) -> dict:
    return {"events": [
        {"name": name, "description": spec["description"], "delivery": ["poll"],
         "inputSchema": {"type": "object"}, "payloadSchema": spec["payloadSchema"]}
        for name, spec in EVENTS.items()
    ]}


async def _poll_events(_ctx, params: EventPollParams) -> dict:
    if params.name not in EVENTS:
        raise MCPError(INVALID_PARAMS, f"unknown event {params.name}")
    if params.cursor is not None and not params.cursor.isdigit():
        raise MCPError(INVALID_PARAMS, f"invalid cursor {params.cursor}")
    ctx = contextvars.copy_context()
    try:
        return await asyncio.get_running_loop().run_in_executor(
            _TOOL_EXECUTOR, ctx.run, poll_event, params.name, params.cursor)
    except ApiException as e:
        raise MCPError(INTERNAL_ERROR, f"FIC {e.status}: {e.reason}") from e


async def _on_list_tools(_ctx, _params) -> ListToolsResult:
    return ListToolsResult(tools=await list_tools())


async def _on_call_tool(_ctx, params) -> CallToolResult:
    out = await validated_call_tool(params.name, params.arguments)
    return out if isinstance(out, CallToolResult) else CallToolResult(content=out)


app = Server("fattureincloud", on_list_tools=_on_list_tools, on_call_tool=_on_call_tool)
app.extensions[EVENTS_EXTENSION] = {}
app.add_request_handler("events/list", RequestParams, _list_events)
app.add_request_handler("events/poll", EventPollParams, _poll_events)


async def main():
    async with stdio_server() as (read, write):
        await app.run(read, write, app.create_initialization_options())


def run():
    """Console-script entry point (stdio)."""
    asyncio.run(main())


if __name__ == "__main__":
    run()
