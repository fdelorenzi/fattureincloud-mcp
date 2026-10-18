# Local install with uv (macOS and Windows, no system Python)

This is the recommended way to run this connector on a workstation that uses
Claude Desktop (including Cowork) or Claude Code. It needs no Python
installation: [uv](https://docs.astral.sh/uv/) downloads its own Python 3.12
into a per-user cache and installs the exact dependency versions from
`uv.lock`.

Tested on 18 Oct 2026 on Linux with uv 0.12.13: `uv sync --frozen --python 3.12`
using only a uv-managed Python, then an MCP `initialize` + `tools/list` over
stdio returning all 50 tools. `scripts/install-windows.ps1` was tested with
PowerShell 7.4 on Linux (fresh install, merge with other servers, re-run
keeping the token, invalid JSON, Store-app config path, two config files). Run
it once on real Windows PowerShell 5.1 (e.g. Windows Sandbox) before relying
on it.

- [Before you start](#before-you-start)
- [1. Get a pinned copy of the code](#1-get-a-pinned-copy-of-the-code)
- [2a. Windows](#2a-windows)
- [2b. macOS](#2b-macos)
- [3. Claude Code (optional)](#3-claude-code-optional)
- [4. Verify](#4-verify)
- [Token and scopes](#token-and-scopes)
- [Updating](#updating)
- [Removing access](#removing-access)
- [Troubleshooting](#troubleshooting)
- [Security notes](#security-notes)

## Before you start

| Item | Notes |
|---|---|
| A personal FIC access token | One per person. Never share or reuse another person's token: every write in FIC is attributed to the token's owner. See [Token and scopes](#token-and-scopes) |
| The Client ID of your FIC app | Needed to create the token (FIC → Sviluppatore → your application) |
| The company ID | Number after `/c/` in the FIC web URL |
| Claude Desktop, opened and signed in at least once | If your organization disables local MCP servers or desktop extensions, ask an Owner to allow them |
| A copy of the code at a known commit | See step 1. Do not install from a random branch |

## 1. Get a pinned copy of the code

Install from a specific commit, not from "whatever is on main today". The
person who maintains the connector produces the archive and its checksum:

```bash
# maintainer, in the connector repo
git archive --format=zip -o fattureincloud-mcp-<sha>.zip <sha>
# the archive only contains what is committed at <sha>: check the essentials
unzip -l fattureincloud-mcp-<sha>.zip | grep -cE ' (server\.py|uv\.lock|pyproject\.toml|scripts/install-windows\.ps1)$'   # must print 4
shasum -a 256 fattureincloud-mcp-<sha>.zip      # send this value through a different channel
```

On the receiving machine, check the checksum before extracting:

```powershell
# Windows PowerShell: must print True (the comparison ignores upper/lower case)
(Get-FileHash -Algorithm SHA256 .\fattureincloud-mcp-<sha>.zip).Hash -eq '<expected value>'
```
```bash
# macOS
shasum -a 256 fattureincloud-mcp-<sha>.zip
```

Extract it to a **local, non-synced** folder, for example
`%USERPROFILE%\LeaderNova\fattureincloud-mcp` on Windows or
`~/ln/fattureincloud-mcp` on macOS. Do not put it inside OneDrive, Google
Drive, Dropbox or a Syncthing folder: sync clients and the virtual environment
(`.venv`) interfere with each other.

## 2a. Windows

Quit Claude Desktop completely first (tray icon → Quit); the script refuses to
run while it is open. Then, in File Explorer, open the extracted folder (the
one containing `server.py`), click the address bar, type `powershell` and press
Enter. This opens Windows PowerShell (not ISE, not as administrator) in the
right folder. Run:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1
```

The script:

1. installs a pinned uv version for the current user if it is missing (the
   official installer attached to that uv release on GitHub, into
   `%USERPROFILE%\.local\bin`);
2. runs `uv sync --frozen --python 3.12` and checks that `server.py` imports;
3. asks for the token (hidden input) and the company ID, or keeps the ones
   already configured if you press Enter, and checks them against
   `GET /c/{company_id}/company/info`. A rejected token and a network problem
   give different messages;
4. backs up `claude_desktop_config.json`, then adds or replaces only the
   `fattureincloud` entry. Other servers and settings are preserved;
5. re-reads the file to confirm it is valid JSON.

It is safe to re-run, for example after an update or a token change. It keeps
only the most recent config backup, because backups contain the token.

Config file location: `%APPDATA%\Claude\claude_desktop_config.json`. The
Microsoft Store build of Claude Desktop keeps it under
`%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude\`. The script
detects both and stops if it finds two. In that case open **Claude Desktop →
Settings → Developer → Edit Config**, note which file it opens, and re-run with
`-ConfigPath "<that path>"`.

Then start Claude Desktop again.

Manual equivalent, if you prefer to edit the file yourself:

```json
{
  "mcpServers": {
    "fattureincloud": {
      "command": "C:\\Users\\<you>\\.local\\bin\\uv.exe",
      "args": ["run", "--frozen", "--python", "3.12",
               "--directory", "C:\\Users\\<you>\\LeaderNova\\fattureincloud-mcp",
               "python", "server.py"],
      "env": { "FIC_ACCESS_TOKEN": "a/...", "FIC_COMPANY_ID": "123456" }
    }
  }
}
```

Use the full path to `uv.exe`: Claude Desktop does not always inherit the
updated `PATH` right after uv is installed.

## 2b. macOS

```bash
curl -LsSf https://github.com/astral-sh/uv/releases/download/0.12.13/uv-installer.sh | sh   # pinned; installs ~/.local/bin/uv
cd ~/ln/fattureincloud-mcp
~/.local/bin/uv sync --frozen --python 3.12
~/.local/bin/uv run --frozen --python 3.12 python -c "import server; print('ok')"
```

Then **Claude Desktop → Settings → Developer → Edit Config** and add:

```json
{
  "mcpServers": {
    "fattureincloud": {
      "command": "/Users/<you>/.local/bin/uv",
      "args": ["run", "--frozen", "--python", "3.12",
               "--directory", "/Users/<you>/ln/fattureincloud-mcp",
               "python", "server.py"],
      "env": { "FIC_ACCESS_TOKEN": "a/...", "FIC_COMPANY_ID": "123456" }
    }
  }
}
```

Quit Claude Desktop (Cmd+Q) and reopen it.

## 3. Claude Code (optional)

In a project's `.mcp.json`:

```json
{
  "mcpServers": {
    "fattureincloud": {
      "type": "stdio",
      "command": "uv",
      "args": ["run", "--frozen", "--python", "3.12",
               "--directory", "${FIC_MCP_DIR:-../fattureincloud-mcp}",
               "python", "server.py"]
    }
  }
}
```

The token then comes from the environment or from a `.env` file next to
`server.py` (`FIC_ACCESS_TOKEN=...`, `FIC_COMPANY_ID=...`), if your build
loads it. Never commit `.env`.

## 4. Verify

1. In Claude, open the tools/connectors menu: `fattureincloud` must be listed
   and enabled.
2. Ask: *"Read the company info from Fatture in Cloud."* Claude calls
   `get_company_info` and must answer with your company's name.
3. Ask for something read-only, for example the payment accounts list.
4. Check the token's permissions in FIC (**Impostazioni → Applicazioni
   collegate → Gestisci**) rather than trying a write: the data is real.

The first start after install can take a few seconds longer while uv checks the
environment. If the server times out on first launch, run the `uv sync` step
again and restart Claude.

## Token and scopes

Create the token in FIC: **Impostazioni → Applicazioni collegate → Collega
una nuova applicazione**, enter the app's **Client ID**, select the company,
select the permissions, copy the token
([official guide](https://developers.fattureincloud.it/docs/authentication/manual-authentication/)).
Permissions can be changed later from **Applicazioni collegate → Gestisci →
Modifica** without regenerating the token.

Start **read-only** (`:r`) on everything you need, and add write (`:a`) per
area later, deliberately:

| Area | Needed for | Start with |
|---|---|---|
| Issued documents | invoices, credit notes, proformas, `get_invoice` | `:r` |
| Issued documents → self invoices | autofatture TD17/18/19 | `:r` |
| Received documents | expenses, passive documents | `:r` |
| Cashbook | Prima Nota, `get_account_balance` | `:r` |
| Taxes | F24 | `:r` |
| Registry (clients, suppliers) | anagrafiche | `:r` |
| Settings | payment accounts, cost centers, VAT types | `:r` |
| Receipts | corrispettivi | only if used |

A read-only token is the only control this connector cannot bypass. Prompt
instructions and Claude's tool-approval settings help, but the FIC token is
what actually limits what can be written.

## Updating

1. The maintainer publishes a new zip from a new commit, with its SHA-256.
2. Extract it into a new, empty folder (do not mix files from two versions).
3. Windows: quit Claude Desktop and re-run `install-windows.ps1` from the new
   folder; press Enter to keep the current token. It updates the path in the
   config. macOS: run `uv sync --frozen --python 3.12` and update `--directory`
   if the folder changed.
4. Restart Claude Desktop and repeat [Verify](#4-verify).

Never update during a month-end close or while a reconciliation is half done.

## Removing access

When a laptop is lost or a person stops working on the account:

1. **Revoke the token in FIC** (Impostazioni → Applicazioni collegate). This
   is the step that matters: it cuts access immediately, wherever the token is.
2. Remove the `fattureincloud` entry from `claude_desktop_config.json`, and
   delete any `.bak-*` copies of that file the installer made (they contain the
   old token).
3. Delete the connector folder and, optionally, uv's cache
   (`uv cache clean`).
4. Claude Desktop keeps MCP logs (`%APPDATA%\Claude\logs\mcp*.log` on Windows,
   `~/Library/Logs/Claude/mcp*.log` on macOS). They may contain accounting data
   returned by tools: delete them on a machine that leaves the company.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `fattureincloud` missing in Claude | Desktop not fully restarted, wrong config file, or invalid JSON | Quit from the tray/menu bar and reopen. Check the file via Settings → Developer → Edit Config |
| Server "failed" or times out on first start | Environment not prepared yet | Run `uv sync --frozen --python 3.12 --directory <folder>`, restart |
| `spawn uv ENOENT` / command not found | `uv` not on the PATH Desktop sees | Use the full path to `uv.exe` / `uv` in `command` |
| Installer: "Claude Desktop e' aperto" | Desktop still running | Quit from the tray icon, re-run |
| Installer: "Impossibile contattare Fatture in Cloud" | Network, proxy or firewall, not the token | Retry from another network. Do not create a new token |
| `401` / `unauthorized` from FIC | Token revoked, expired or wrong company ID | Check Applicazioni collegate, re-run the installer |
| `403` with missing scope | Token lacks the scope for that tool | Expected with a read-only token. Add the scope only if the write is intended |
| `403 USAGE_LIMIT_REACHED` | FIC API limits (about 1,000 calls/hour, 40,000/month) | Wait for the `Retry-After` time. Avoid bulk audits that call `get_*` per document |
| `uv sync` fails behind a proxy | Corporate network blocks `github.com` (uv and Python downloads) or `pypi.org` | Allow those hosts, or run once on another network |
| `--frozen` error about the lock file | Mixed files from two versions | Extract the zip into an empty folder |

## Security notes

- The token is stored in plain text in `claude_desktop_config.json` (or in
  `.env`). Both live in the user's profile. Use full-disk encryption
  (BitLocker / FileVault) and a separate OS account per person.
- Do not paste tokens into chats, emails, tickets or AI prompts, and do not
  open the config file while sharing your screen. On Windows, clear the token
  from clipboard history (Win+V) after installing.
- In Claude's tool permissions, never choose "Always allow" for tools that
  write (`create_*`, `update_*`, `modify_*`, `register_payment`, `edit_payment`,
  `replace_payments`, `change_payment_account`, `delete_*`, `send_*`).
- Install only from a zip whose SHA-256 you checked, and keep the connector out
  of synced folders.
- MCP tool descriptions are part of the code: review the diff of every update
  before rolling it out.
- `send_to_sdi`, deletions and payment edits act on real accounting data. Keep
  them behind explicit approval, and preferably keep SDI submission in the FIC
  web interface.
- The remote HTTP server (`http_server.py`) is a different deployment model with
  its own threat model. It is not needed for a local install.
