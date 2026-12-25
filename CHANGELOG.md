# Changelog

## Unreleased
- NEW: the server publishes an MCP event (`io.modelcontextprotocol/events`, poll delivery) so a client can react to new supplier documents without asking for them: `received_document.arrived` fires once for each document that reaches the FIC inbox from any source (SDI e-invoices, e-mail, upload in the FIC web app). `events/poll` with `cursor: null` returns the current position (the newest id per source); later polls return each new document once, oldest first. Registered purchase documents publish no event, so a client that registers documents does not wake itself. The server asks clients to poll every 15 minutes, because FIC allows 40,000 requests a month per company and an idle poll costs one call per source (about 8,600 a month).
- CHANGE: requires the MCP Python SDK 2.4.0 and Python 3.11 or newer. The SDK's own types now read with snake_case attributes (`tool.input_schema`, `annotations.read_only_hint`, `result.is_error`); code that patches the server's tools must use those names.
- NEW: `FIC_ATTACHMENT_ORIGINS` lets `file_url` fetch from origins the operator trusts even though they are private, such as the deployment's own S3/MinIO document store (a presigned link). Those origins are reached by their own name and port, with the same size, time and redirect limits; every other URL keeps the public-HTTPS-only SSRF guard.
- `get_received_document` returns each installment's `id`. `edit_payment` no longer needs `payment_id` when the document has a single installment; with several it still asks for one.
- `edit_payment` accepts `status: reversed` (stornato) on received documents too. FIC does not document that status for received payments, so after every status change `edit_payment` reads the document back and fails if the installment does not carry the requested status.
- FIX (critical): a partial modify of an issued document turned it into an invoice. The FIC SDK's `IssuedDocument` model defaults `type` to `invoice` (and `show_totals` to `all`), so a body without `type` was sent as an invoice. This hit `update_document` when only Rilevazioni were changed, and every payment tool on issued documents (`edit_payment`, `register_payment`, `change_payment_account`, `delete_payment`, `replace_payments`) on autofatture, credit notes and proformas. The received-document payment tools had the same defect: the SDK sends `type: expense`, which turns a received autofattura or a received credit note into an expense. Every modify now resends the document's own `type`, `show_totals`, `e_invoice` and `ei_raw` (TipoDocumento, DatiFattureCollegate), then reads the document back and fails if its type changed. `update_document` on Rilevazioni also fails if the flags it reads back are not the ones it wrote.
- FIX: boolean parameters accept the strings `"true"`/`"false"`, which some clients send instead of real booleans. Before, the call failed with "Input validation error: 'false' is not of type 'boolean'". Arguments are still validated against the tool schema after this conversion.
- FIX: `create_self_supplier_invoice` now sets the autofattura's Rilevazioni as Fatture in Cloud recommends for a foreign purchase: "Rileva IVA a debito" on, "Rileva ricavo" off (`debt_vat_detect` default true, new `revenue_detect` default false). Before, it could leave "Rileva ricavo" on, so the dashboard counted each autofattura as revenue on top of the supplier invoice. `get_invoice` returns `revenue_detect`. `update_document` accepts `revenue_detect`. If only `debt_vat_detect`/`revenue_detect` are passed, it changes just those flags, without resending lines or payments, and is allowed on documents already sent to SDI (the flags are not in the XML), so existing autofatture can be fixed one at a time.
- NEW: `upload_received_document_attachment` accepts `file_url` as an alternative to `file_path`, and is now offered on the remote server, where only `file_url` is accepted. The download is SSRF-guarded: https on port 443 only, every resolved address must be public (private, loopback, link-local/metadata, CGNAT, multicast and IPv4-in-IPv6 forms refused), the connection is pinned to the checked address with the certificate verified against the hostname, each of up to 3 redirects is rechecked, and the file is capped at 20 MiB and 60 s.
- FIX: every modify of an issued document resends its current `number` and `numeration`. FIC answered 422 "The number field is required" to `edit_payment`, `register_payment`, `change_payment_account`, `delete_payment` and `replace_payments` on issued documents (e.g. setting an autofattura installment to `reversed`); `update_document` now keeps them too when not passed.
- `create_self_supplier_invoice` takes optional `payment_status` (`not_paid`/`reversed`, i.e. "stornato") and `debt_vat_detect` ("Rileva IVA a debito"); both are left unset unless passed. Its installment now equals FIC's own total (VAT summed per rate), not a line-by-line sum that could be a cent off. `get_invoice` returns each installment's `id` (for `edit_payment`) and `debt_vat_detect`; `update_document` accepts `debt_vat_detect`.
- Remote HTTP hardening (security audit run-1): each token gets at most 4 concurrent tool calls (extra ones wait for that token's own slots), calls still queued after 30 s are dropped instead of running for a client that left, and FIC `Retry-After` sleeps are capped at 10 s. `/mcp` accepts POST only (GET/DELETE get 405 before auth), bodies are capped at 1 MiB (413) and must arrive within 30 s (408), requests with both Content-Length and Transfer-Encoding get 400 and the connection is closed. Failed-auth attempts keep counting while FIC is unavailable, and IPv6 clients are rate-limited per /64. `create_app()` refuses a server-side FIC token. Remote tool errors log only the exception type and status, not FIC's response body. `send_to_sdi` and `send_email` are annotated destructive. `.gitignore` covers `.env.*`, `*.pem`, `*.key`.
- FIX: `create_self_supplier_invoice` accepts `numeration` (the numbering series) and `number`. If neither is given and FIC reports a named series for the year, creation is refused and the series are listed with their next number. Without a series, FIC used to put the autofattura in the default series as n. 1. `update_document` can change `number` and `numeration` of a draft, and no longer looks up an autofattura's supplier id in the client registry. The series are read from FIC's raw pre-create JSON, because FIC sends empty maps as `[]` and the SDK model rejects them.
- FIX: `create_self_supplier_invoice` accepts `supplier_id` and builds the entity from the supplier registry. Foreign suppliers no longer need a duplicate client record. Pass exactly one of `supplier_id` and `client_id`. The entity carries no SDI code, because suppliers don't have one.
- CHANGE: the MCPB bundle uses the uv runtime (`manifest_version` 0.4). It ships source + `pyproject.toml` + `uv.lock` instead of a `lib/` of macOS wheels, so one `.mcpb` installs on Windows, macOS and Linux. `scripts/build.sh` no longer needs Python 3.12 and falls back to `npx @anthropic-ai/mcpb` when the CLI is not installed. Install guide: `docs/INSTALL_MCPB.md`.
- FIX: `convert_proforma_to_invoice` and `duplicate_invoice` keep each line's VAT code. They used to send code 0, which FIC treats as 22%, so a zero-rated or nature-coded line came back at 22%.
- FIX: looking up VAT codes no longer fails with 403 on tokens without the settings scope. It falls back to the issued-documents pre-create info, which `update_document` with `vat_rate` and `create_invoice` with `vat_id` both use.
- FIX: issued documents take the client's SDI code (`ei_code`) live. Clients were cached for 24h, so an SDI code set in the FIC UI was ignored. `update_client` reads live and invalidates the cache, so it no longer writes stale cached fields back.
- NEW: `create_invoice` accepts `ei_code` to set the SDI code explicitly. It is validated as 6–7 alphanumeric characters.
- NEW: `replace_payments` replacement lines without `paid_date`/`payment_account_id` stay open. This lets you record a partial payment and leave the remainder open, or move an open installment's due date, in one write with no intermediate state.
- FIX: `create_invoice` sends the line's `vat_id` instead of always sending code 0, computes VAT on the net summed per rate, and accepts negative credit lines (the amount due is algebraic; a non-positive invoice is refused).
- NEW: `create_invoice` accepts `language`, `subject`, `e_invoice`, `expected_net`, `expected_gross`, and `vat_value` per line.
- NEW: `find_billed_cards` and `verify_invoice`, read-only gates for card-based client invoicing.
- NEW: CRUD F24 completo: `get_f24`, `create_f24`, `modify_f24` e `delete_f24` affiancano `list_f24`, con validazione preventiva di data, importo, stato e conto di pagamento e aggiornamenti parziali che preservano i campi non forniti. Scope OAuth `taxes`.
- NEW: `edit_payment` modifica `paid_date`, `payment_account_id` o lo stato di una rata senza registrarne una seconda. Supporta `paid`/`not_paid` per documenti emessi e ricevuti e `reversed` solo per gli emessi; tornando aperta/stornata rimuove coerentemente data e conto. `reversed` agisce solo sulla rata e non crea né sostituisce una nota di credito, che va emessa separatamente. Selezione chirurgica per `payment_id`, preview senza scrittura e preservazione dell'intera `payments_list`.
- NEW: `delete_payment` — elimina una singola rata/pagamento per `payment_id` da documenti emessi o ricevuti, con anteprima e preservazione delle altre rate.
- NEW: `replace_payments` — sostituisce una rata con una o più rate pagate in una singola modifica del documento, validando conti, date e uguaglianza esatta degli importi.
- NEW: **Prima Nota (Cashbook) + vista di riconciliazione + gap contabili** (27 → 40 tool). Percorso money-critical sviluppato in TDD.
  - Prima Nota: `list_cashbook_entries` (registro cronologico movimenti cassa/banca in un intervallo di date — kind, in/out, importi, conti), `get_cashbook_entry`, `create_cashbook_entry` (movimento MANUALE, `kind=cashbook`; `type=in/out` con importo sempre positivo — la direzione determina `amount_in`+`payment_account_in` vs `amount_out`+`payment_account_out`), `modify_cashbook_entry` e `delete_cashbook_entry`. Modifica/eliminazione **rifiutano** le voci auto-generate (`issued_document`/`received_document`/`tax`/`receipt`): appartengono ai rispettivi documenti e toccarle qui desincronizzerebbe la contabilità. Scope OAuth `cashbook`.
  - Riconciliazione: `get_account_balance` somma entrate/uscite di UN conto di pagamento nell'intervallo (conteggiando solo la gamba che appartiene al conto, così un giroconto non falsa il saldo) e restituisce `total_in`/`total_out`/`net`. È il saldo di **movimento lato libro (FIC)**, non un saldo bancario reale: l'API FIC non espone né il saldo conto né l'import estratto conto/TS Pay (riconciliazione automatica solo da UI). Confrontare `net`/movimenti con l'estratto conto per riconciliare.
  - Anagrafica fornitori: `list_suppliers`, `create_supplier`, `update_supplier` (speculari ai tool clienti, con `bank_iban`). Scope `suppliers`.
  - Vista libro/ledger: `list_f24` (versamenti fiscali) e `list_receipts` (corrispettivi), con filtro `year`/`month` lato client (gli endpoint FIC non filtrano per data). Scope `taxes` / `receipts`.
  - Acquisti CRUD completo: `update_received_document` (aggiornamento parziale, ricalcola `amount_gross`) e `delete_received_document`.
  - Validazioni money-path riusate da `register_payment`: `payment_account_id` verificato prima di ogni scrittura, importi positivi, date `YYYY-MM-DD`.
- CHORE: SDK `fattureincloud-python-sdk` portato a `>=2.1.5` (salta la 2.1.4, ritirata *(yanked)*).
- NEW: registrazione pagamenti. `list_payment_accounts` elenca i conti di pagamento (banche, cassa, conti virtuali tipo Wise EUR/USD/GBP) con il loro `id`; `register_payment` segna come pagate le rate aperte di un documento contro un conto, sui documenti emessi (`document_type=issued`) e ricevuti (`document_type=received`). Salda l'intero residuo per default, o la singola rata se si passa `amount`. Smentita la nota del README secondo cui "marcare i pagamenti come pagati non è esposto perché il conto di pagamento non è recuperabile dall'SDK": l'endpoint `/info/payment_accounts` restituisce i conti con `id`/`name`/`iban`, e le rate del documento (`payments_list`) si saldano via `modify_issued_document` / `modify_received_document` (status `paid` + `paid_date` + `payment_account`).
- HARDEN: `fetch_all_pages` ritenta con backoff esponenziale sugli HTTP 429 (rate limit FIC, onorando `Retry-After`) e tollera un `last_page` mancante/non intero. `get_situation` e `check_numeration` ora propagano il flag `truncated` con un `warning` esplicito quando si supera il cap di pagine (prima i totali finanziari potevano sottostimare in silenzio). Il filtro mensile usa `calendar.monthrange` invece di un `last_day` fisso a 29 (febbraio negli anni non bisestili generava la data invalida `YYYY-02-29`).
- FIX: i tool `list` leggevano solo la **prima pagina** della risposta FIC e scartavano i metadati di paginazione, restituendo risultati troncati senza segnalarlo (es. `self_supplier_invoice` 2025 → 91 record su 187 reali). L'API v2 pagina ogni lista (pagine a base 1) ed espone `last_page`/`total` nel body. Nuovo helper `fetch_all_pages` che cicla da pagina 1 a `last_page` concatenando tutti i `data`. Applicato a `list_invoices`, `list_received_documents`, `list_clients` e ai conteggi di `get_situation` (che prima sottostimava silenziosamente fatturato e costi). I tool `list` ora ritornano un oggetto con `total`, `returned_count`, `last_page` e un flag `truncated` (true solo se si supera il cap di sicurezza `MAX_LIST_PAGES`) invece di un array nudo, così un risultato parziale è rilevabile.
- NEW: Autofatture (self-invoice) come tipi di documento.
  - `create_self_own_invoice` — autofattura propria (`self_own_invoice`); `client_id` indica l'anagrafica della propria azienda (necessaria per P.IVA / cod. fiscale richiesti dall'e-invoice). Documento elettronico (e_invoice) inviabile allo SDI. Scope OAuth richiesto: `issued_documents.self_invoices`.
  - `create_self_supplier_invoice` — autofattura per fornitore (`self_supplier_invoice`). Scope OAuth richiesto: `issued_documents.self_invoices`.
  - Autofattura ricevuta (`self_invoice`) supportata da `create_received_document` (scope `received_documents`).
  - `list_invoices` / `list_received_documents` accettano i nuovi `type`; `get_invoice` / `get_received_document` funzionano già per qualsiasi tipo.
- CHANGE: `create_received_document` valida ora il parametro `type` contro l'enum `ReceivedDocumentType` (`expense`, `passive_credit_note`, `passive_delivery_note`, `self_invoice`); le descrizioni dei tool documenti ricevuti riportano i valori corretti (prima indicavano erroneamente `credit_note`).

## v2.0.0
- FIX: `list_cost_centers` and `revenue_center` / `cost_center` validation now correctly query the right FIC API endpoint. FIC exposes cost centers and revenue centers as **two separate registries** (`/info/cost_centers` and `/info/revenue_centers`); the previous implementation only queried `/info/cost_centers`, which silently broke `revenue_center` validation on every issued document tool when the account had only revenue centers configured (the common case). Fix: two internal cached fetchers (`fetch_cost_centers`, `fetch_revenue_centers`), the `list_cost_centers` MCP tool returns their deduplicated union (matching the FIC UI "Analisi centri c/r" view), and validation on document mutations is type-specific (issued documents validate `revenue_center` against revenue_centers; received documents validate `cost_center` against cost_centers).
- NEW: MCPB bundle for Claude Desktop one-click installation. Distributable artifact `dist/fattureincloud.mcpb` produced by `scripts/build.sh`. Same 23 tools as v1.9.0, no behavioral changes for users.
- NEW: `manifest.json` (manifest_version 0.3) declaring the server entry point, runtime deps, user_config (API token + company ID + sender email), and tool annotations.
- NEW: tool annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) on all 23 tools, both in `manifest.json` and on the `Tool()` declarations in `server.py`. Helps MCP clients reason about safe-to-replay vs side-effecting calls.
- NEW: `SECURITY.md` (vulnerability disclosure policy).
- NEW: `docs/PRIVACY.md` (Privacy Policy, mirrored at https://media-form.it/privacy-policy.html and referenced from `manifest.json`).
- NEW: `scripts/build.sh` and `scripts/validate.sh` to produce and validate the bundle.
- NEW: `.mcpbignore` to keep the bundle minimal (no tests, no dev artifacts).
- CHANGE: README extended with MCPB installation path, Privacy & Data handling, Trademark disclaimer, and Contributing sections.
- NOTE: v2.0.0 does not introduce or modify any tool. The version bump reflects the new packaging surface (MCPB) targeted at the Anthropic Software Directory.

## v1.9.0
- NEW: `list_cost_centers` — lista i centri di costo/ricavo configurati in FattureInCloud
- NEW: `get_received_document` — dettaglio fattura passiva per ID
- NEW: `create_received_document` — crea documento passivo (expense / credit_note) con fornitore, importi, categoria, descrizione, opzionale `cost_center`
- NEW: parametro opzionale `revenue_center` su `create_invoice`, `create_credit_note`, `create_proforma`, `convert_proforma_to_invoice`, `update_document`, `duplicate_invoice` (validato contro `list_cost_centers`; convert e duplicate ereditano dal documento sorgente se non passato)
- NEW: parametro opzionale `cost_center` su `create_received_document`
- NEW: cache locale file-based per fetch di anagrafica clienti e centri di costo (key per `company_id`, TTL 24h). Configurabile via `FIC_CACHE_DIR` (default `~/.fattureincloud-mcp/cache/`) e disattivabile via `FIC_CACHE_DISABLED=1`. Riduce le chiamate API ridondanti durante il flusso di creazione fatture (la stessa anagrafica veniva fetchata due volte, ora una sola)
- CHANGE: `get_invoice`, `list_invoices`, `list_received_documents` espongono `revenue_center`/`cost_center` nei risultati quando presenti
- KNOWN ISSUE: la duplicazione fatture può fallire per configurazioni cliente specifiche (workaround: duplicare manualmente dal pannello web FIC). Tracciato in `docs/KNOWN_ISSUES.md`
- NOTE: il modulo `cache.py` è collocato a top level; sarà spostato in `server/cache.py` durante un futuro refactor strutturale del modulo `server`

## v1.8.0
- NEW: `convert_proforma_to_invoice` — converte proforma in fattura elettronica (elimina proforma di default, `keep_proforma=True` per mantenerla)
- NEW: `get_pdf_url` — restituisce URL PDF e link web del documento
- NEW: `create_client` — crea nuovo cliente in anagrafica
- NEW: `update_client` — aggiorna dati cliente esistente
- FIX: `get_situation` — ora sottrae le NDC dal fatturato (fatturato_netto = fatture - NDC) e supporta filtro per cliente
- REMOVED: `mark_payment_paid` / `mark_payment_unpaid` / `list_payment_accounts` — l'API FIC richiede un conto di saldo obbligatorio non recuperabile in modo affidabile via SDK. La marcatura pagamenti va eseguita direttamente dal pannello FIC.

## v1.6.4
- FIX: `create_credit_note` — prezzi e payment positivi, FIC inverte internamente per type=credit_note
- FIX: `update_document` — stessa logica per NDC

## v1.6.3
- FIX: tentativo NDC senza payments_list (non funzionava)

## v1.6.2
- FIX: tentativo NDC con payment negativo (non funzionava)

## v1.6.1
- FIX: tentativo abs() su payment per NDC (non funzionava)

## v1.6.0
- NEW: `update_document` — modifica parziale di qualsiasi documento bozza (fattura, NDC, proforma): data, oggetto, righe, giorni pagamento. Carica l'originale e applica solo i campi passati.

## v1.5.0
- NEW: `create_credit_note` — crea nota di credito; importi positivi in input, negativi automaticamente; `source_invoice_id` opzionale
- NEW: `create_proforma` — crea proforma, non inviabile allo SDI
- CHANGE: `list_invoices` accetta parametro `type`: `invoice` (default), `credit_note`, `proforma`

## v1.4.0
- NEW: `list_invoices` accetta parametro `type`

## v1.3.0
- FIX: `create_invoice` include `ei_code` dall'anagrafica
- FIX: `duplicate_invoice` aggiorna `ei_code`
- NEW: `check_numeration`

## v1.2.0
- NEW: `delete_invoice`
- NEW: `payment_days` in `duplicate_invoice`

## v1.1.0
- Release iniziale
