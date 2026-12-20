# fattureincloud-mcp

[![PyPI](https://img.shields.io/pypi/v/fattureincloud-mcp)](https://pypi.org/project/fattureincloud-mcp/)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![MCPB](https://img.shields.io/badge/MCPB-compatible-blue)](https://github.com/modelcontextprotocol/mcpb)
[![Listed in italia-mcp-servers](https://img.shields.io/badge/listed%20in-italia--mcp--servers-blue)](https://github.com/bsab/italia-mcp-servers)

<!-- mcp-name: io.github.aringad/fattureincloud-mcp -->

by **[Mediaform s.c.r.l.](https://media-form.it)** — Genova, Italy

MCP server that connects Claude (Desktop, Code, or any MCP client) to **FattureInCloud**, the leading Italian SaaS for electronic invoicing. Manage invoices, credit notes, proformas, clients, suppliers, cost/revenue centers, and supplier expenses through natural language. Italy mandates B2B/B2C e-invoicing through the Sistema di Interscambio (SDI) — this server brings AI-assisted billing to that compliance-driven workflow.

> ⚠️ **Unofficial integration.** Not affiliated with, endorsed by, or sponsored by TeamSystem S.p.A., owner of the FattureInCloud trademark. The trademark is used here for descriptive purposes only.

## Features (52 tools)

| Tool | Description |
|------|-------------|
| `list_invoices` | List issued invoices / credit notes / proformas by year / month |
| `get_invoice` | Full document detail by ID |
| `get_pdf_url` | PDF URL and web link for a document |
| `list_clients` | List clients with optional filter |
| `get_company_info` | Connected company info |
| `create_client` | Create a new client |
| `update_client` | Update an existing client |
| `create_invoice` | Create a draft invoice: per-line `vat_id`, negative credit lines, optional `language`, `subject`, `e_invoice`, `revenue_center`, and `expected_net`/`expected_gross` that refuse a wrong total before posting |
| `find_billed_cards` | Read-only: which ClickUp cards a client's documents already carry, its credit lines, and the year's last invoice number and date |
| `verify_invoice` | Read-only: compare a document on FIC with the intended lines and totals |
| `create_self_own_invoice` | Create a draft autofattura propria (`self_own_invoice`); `client_id` points to the company's own registry entry (needed for its VAT / tax code). Scope `issued_documents.self_invoices` |
| `create_self_supplier_invoice` | Create a supplier self-invoice for a `supplier_id` (supplier registry, e.g. foreign suppliers) or a `client_id`, with explicit `TD17`/`TD18`/`TD19`, `DatiFattureCollegate`, and supplier tax regime. Scope `issued_documents.self_invoices` |
| `create_credit_note` | Create a draft credit note (optional `revenue_center`) |
| `create_proforma` | Create a draft proforma (optional `revenue_center`) |
| `convert_proforma_to_invoice` | Convert a proforma into a draft electronic invoice (optional `revenue_center`) |
| `update_document` | Partial update of a draft document (optional `revenue_center`); passing only `revenue_detect`/`debt_vat_detect` changes just the Rilevazioni flags, also on documents sent to SDI |
| `duplicate_invoice` | Duplicate an invoice with a new date (optional `revenue_center`) |
| `delete_invoice` | Delete a draft document |
| `send_to_sdi` | Send invoice / credit note to the Italian e-invoice system (SDI) |
| `get_invoice_status` | E-invoice status for a document |
| `send_email` | Send a courtesy copy by email |
| `list_received_documents` | List supplier documents incl. received self-invoices (exposes `cost_center` when present) |
| `get_received_document` | Full detail of a received document by ID |
| `create_received_document` | Create a passive document / expense / received self-invoice (`type=self_invoice`, optional `cost_center`) |
| `update_received_document` | Update a passive document / expense (partial; recomputes gross) |
| `delete_received_document` | Delete a passive document / expense (irreversible) |
| `upload_received_document_attachment` | Upload a local file or an https URL and return its token; optionally attach it to an existing received document |
| `delete_received_document_attachment` | Remove an attachment from a received document (irreversible) |
| `list_suppliers` | List suppliers (anagrafica) with optional filter. Scope `suppliers` |
| `create_supplier` | Create a new supplier. Scope `suppliers` |
| `update_supplier` | Update an existing supplier. Scope `suppliers` |
| `list_cost_centers` | List configured cost / revenue centers |
| `list_payment_accounts` | List payment accounts (banks, cash, virtual legs like Wise EUR/USD/GBP) with their `id` |
| `register_payment` | Mark a document's open installments as paid against a payment account (issued or received; full balance by default, or a single installment via `amount`) |
| `change_payment_account` | Move registered payments to another payment account, selected by source account or `payment_id` (supports preview) |
| `edit_payment` | Edit date/account or change status (`paid`/`not_paid`/`reversed`, issued and received) by `payment_id` (supports preview). `reversed` only changes the installment: issue any credit note separately |
| `delete_payment` | Delete one payment/installment by `payment_id` from an issued or received document while preserving the remaining schedule (supports preview; destructive) |
| `replace_payments` | Replace one payment with one or more paid installments in a single document update; validates accounts, dates, and exact total (supports preview) |
| `list_cashbook_entries` | **Prima Nota / ledger**: chronological cash & bank movements over a date range (kind, in/out, amounts, accounts). Scope `cashbook` |
| `get_cashbook_entry` | Detail of a single cashbook (prima nota) entry. Scope `cashbook` |
| `create_cashbook_entry` | Add a **manual** prima nota movement (bank fees, transfers, interest; `type=in/out`). Scope `cashbook` |
| `modify_cashbook_entry` | Edit a manual cashbook entry (refuses auto-generated entries). Scope `cashbook` |
| `delete_cashbook_entry` | Delete a manual cashbook entry (refuses auto-generated entries). Scope `cashbook` |
| `get_account_balance` | **Reconciliation view**: total in/out and net book movement for one payment account over a range (compare against your bank statement). Scope `cashbook` |
| `list_f24`, `get_f24`, `create_f24`, `modify_f24`, `delete_f24` | Manage F24 tax payments. Scope `taxes` |
| `list_receipts` | List receipts / corrispettivi (optional year/month). Scope `receipts` |
| `get_situation` | Yearly dashboard: net revenue, collected, outstanding, costs, margin |
| `check_numeration` | Verify invoice numbering continuity |

> **Bank reconciliation note:** FattureInCloud's automatic bank reconciliation (bank-statement import + AI matching via TS Pay) is a UI-only feature and is **not exposed by the public API**. This server instead gives you the underlying **Prima Nota (cashbook)** ledger and a computed book-balance per account (`get_account_balance`) so you can reconcile against a statement yourself.

> **Extra OAuth scopes** (only if you use the new tools): `cashbook`, `suppliers`, `taxes`, `receipts`. Manual tokens created before these tools existed must be re-issued with the scopes you need.

## Installation

### Option 0 — Local install with uv (macOS and Windows, no system Python)

Recommended for this fork and for anyone who needs the tools added after v2.0.0
(self-invoices, Prima Nota, payment editing). uv downloads its own Python 3.12
and installs the exact versions from `uv.lock`. On Windows a single script does
the whole setup:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1
```

Step-by-step guide for both platforms, token scopes, updating, revoking access
and troubleshooting: [`docs/INSTALL_LOCAL.md`](docs/INSTALL_LOCAL.md).

> The PyPI package (Option 2) is published upstream and may not include the
> tools of this fork.

### Option 1 — Claude Desktop extension (MCPB bundle, Windows and macOS)

1. Build `dist/fattureincloud.mcpb` with `./scripts/build.sh`, or take the file
   from whoever maintains your install. Upstream's release does not include this fork's tools.
2. Double-click the `.mcpb` file, or use **Settings → Extensions → Advanced settings → Install Extension…**.
3. When prompted, fill in your FattureInCloud API token, company ID, and (optional) sender email.

No Python setup: the bundle uses the MCPB uv runtime, so Claude Desktop fetches
Python 3.12 and the locked dependencies on first start, on Windows, macOS and
Linux alike. Full guide, Windows specifics and troubleshooting:
[`docs/INSTALL_MCPB.md`](docs/INSTALL_MCPB.md).

### Option 2 — Manual install via PyPI

For Claude Code users or any MCP client that reads `claude_desktop_config.json`-style configuration:

```bash
pip install fattureincloud-mcp
```

Then add to your MCP client configuration (for Claude Desktop, `~/Library/Application Support/Claude/claude_desktop_config.json` on macOS or `%APPDATA%\Claude\claude_desktop_config.json` on Windows):

```json
{
  "mcpServers": {
    "fattureincloud": {
      "command": "python",
      "args": ["-m", "fattureincloud_mcp"],
      "env": {
        "FIC_ACCESS_TOKEN": "a/xxxxx.yyyyy.zzzzz",
        "FIC_COMPANY_ID": "123456",
        "FIC_SENDER_EMAIL": "billing@yourcompany.com"
      }
    }
  }
}
```

Restart your MCP client after editing the config.

### Option 3 — Remote server for a team (Railway, Render, Fly.io, Cloud Run, Docker, Kubernetes…)

`http_server.py` serves the same tools over MCP Streamable HTTP from one shared
deployment. The server holds no FIC credentials: each person sends their own
token as `Authorization: Bearer …`, and the company is in the URL (`/mcp/c/<company id>`). Deployment guide for every platform:
[`docs/DEPLOY.md`](docs/DEPLOY.md).

## Configuration

| Env var | Required | Description |
|---|---|---|
| `FIC_ACCESS_TOKEN` | yes | Personal API access token (starts with `a/`) |
| `FIC_COMPANY_ID` | yes | Numeric company ID, visible in the URL when logged into FattureInCloud |
| `FIC_SENDER_EMAIL` | required for `send_email` | Sender mailbox for courtesy copies |
| `FIC_CACHE_DIR` | no | Override cache directory (default `~/.fattureincloud-mcp/cache`) |
| `FIC_CACHE_DISABLED` | no | Set to `1` to disable the local cache |

**How to get the FattureInCloud credentials:** log into [FattureInCloud](https://secure.fattureincloud.it/), go to *Impostazioni → Applicazioni collegate → Collega una nuova applicazione*, enter your app's Client ID, select the company and the permissions (start read-only), and copy the access token. See the [official guide](https://developers.fattureincloud.it/docs/authentication/manual-authentication/). The `COMPANY_ID` is in the URL after `/c/` once you select a company.

## Usage examples

### Example 1 — Create an invoice for a known client

> "Find client 'Acme Srl' and create a draft invoice for €1,500 + VAT for consulting services in November 2026, payable in 30 days, on revenue center 'Project Alpha'."

Claude will:
1. Call `list_clients` (cached) and pick the matching client
2. Call `list_cost_centers` (cached) to validate `Project Alpha` exists
3. Call `create_invoice` with `client_id`, items, dates, payment terms, and `revenue_center="Project Alpha"`
4. Return the draft number and ask whether to send it to SDI

### Example 2 — Cost-center analysis

> "How much did I bill on the 'Project Alpha' revenue center in 2025? Break down by month."

Claude will:
1. Call `list_cost_centers` to confirm the label
2. Call `list_invoices` for year 2025 (the result includes `revenue_center` per invoice when set)
3. Filter by `revenue_center == "Project Alpha"` and aggregate by month

### Example 3 — Recurring invoices replay

> "Duplicate every invoice issued to 'Recurring Customer Co' in October 2025, set the new dates in November, keep 30-day payment terms."

Claude will:
1. Call `list_invoices` with `query="Recurring Customer Co"` and `month=10`, `year=2025`
2. For each result, call `duplicate_invoice` with `new_date` set in November
3. Return the list of new draft invoices and ask before sending

## Caching

To minimize redundant calls to the FattureInCloud API, this server caches client lookups and the cost-centers list locally as JSON files (default location `~/.fattureincloud-mcp/cache/`, scoped per `company_id`, 24-hour TTL). The cache is transparent: tool signatures don't change.

```bash
# Force refresh:
rm -rf ~/.fattureincloud-mcp/cache

# Disable temporarily:
export FIC_CACHE_DISABLED=1
```

## Cost / Revenue Centers

FattureInCloud uses one shared registry for cost centers (on supplier documents) and revenue centers (on issued documents). With this server you can:

- `list_cost_centers` — read the registry
- `revenue_center="<label>"` — assign on `create_invoice`, `create_credit_note`, `create_proforma`, `convert_proforma_to_invoice`, `update_document`, `duplicate_invoice`
- `cost_center="<label>"` — assign on `create_received_document`

The label must already exist; centers are managed from FattureInCloud's web UI (Settings → Cost Centers). Passing an unknown label returns the list of valid labels in the error message.

## Privacy & Data Handling

- API calls go **directly** from your machine to FattureInCloud's servers (`api-v2.fattureincloud.it`). No data is routed through Mediaform or any third-party server.
- The local cache is plaintext JSON in your home directory. You control it.
- Credentials live only in your `.env` (gitignored), shell, or MCP client `user_config`. They are never logged or transmitted to anyone other than FattureInCloud.
- Full Privacy Policy: **https://media-form.it/privacy-policy.html**
- See also [`docs/PRIVACY.md`](docs/PRIVACY.md) for a mirrored copy of the policy.

## Known issues

Read [`docs/KNOWN_ISSUES.md`](docs/KNOWN_ISSUES.md) before using write tools on
real data. It lists the money-path issues (payments on passive credit notes,
documents waiting in "Da registrare", `create_invoice` VAT on creation), the
FIC API limits, and the safe workaround for each.

## Contributing

Issues and pull requests welcome at https://github.com/aringad/fattureincloud-mcp.

For any code change:

1. Fork and branch from `main` (`feat/...`, `fix/...`, `docs/...`).
2. Run `pytest tests/` — all 39 tests must stay green.
3. New code targeting cost-center / cache / new tools should ship with tests (target ≥80% coverage on new modules).
4. Conventional commits style (`feat:`, `fix:`, `docs:`, `chore:`, `test:`).
5. Open a PR. The maintainer reviews changes against the FattureInCloud API contract.

## Security

For vulnerability disclosure see [`SECURITY.md`](SECURITY.md). Preferred channel: [GitHub Security Advisories](https://github.com/aringad/fattureincloud-mcp/security/advisories/new).

## License

MIT — see [`LICENSE`](LICENSE).

## Trademark

"FattureInCloud" is a trademark of TeamSystem S.p.A. This is an independent, community-built integration. It is not affiliated with, endorsed by, or sponsored by TeamSystem S.p.A. The trademark is used solely for descriptive purposes (to indicate the third-party service this software interoperates with).

## Author / Support

- Maintainer: **[Mediaform s.c.r.l.](https://media-form.it)** — Genova, Italy
- Issues: https://github.com/aringad/fattureincloud-mcp/issues
- Email: assistenza@mediaform.it
