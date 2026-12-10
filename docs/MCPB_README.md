# FattureInCloud for Claude Desktop

`fattureincloud.mcpb` connects Claude Desktop to your FattureInCloud account.
Claude can then read and draft invoices, credit notes, self-invoices, clients
and suppliers, Prima Nota, F24 payments and payments. It works on
**Windows, macOS and Linux**, and you don't need to install Python.

> Unofficial integration. Not affiliated with TeamSystem S.p.A., owner of the
> FattureInCloud trademark.

## What you need

- **Claude Desktop**, recent version (update it first if the install fails).
- **A FattureInCloud API token**, which starts with `a/` (see below).
- **Your company ID**: the number after `/c/` in the FattureInCloud address
  bar once you've selected your company.
- **Internet on first start.** The extension downloads its own Python. Company
  networks must allow `github.com`, `pypi.org` and `files.pythonhosted.org`.

## 1. Create the token

In FattureInCloud: **Impostazioni → Applicazioni collegate → Collega una nuova
applicazione**. Enter the app's Client ID, pick the company, choose the
permissions and copy the token
([official guide](https://developers.fattureincloud.it/docs/authentication/manual-authentication/)).

Start with **read-only** permissions. Add write access per area only when
you need it. The token is the real limit on what Claude can change.

## 2. Install

### Windows

1. **Quit Claude Desktop completely**: right-click its icon in the system tray
   (bottom right), then **Quit**. Closing the window isn't enough.
2. Open Claude Desktop again.
3. Double-click `fattureincloud.mcpb`, or go to **Settings → Extensions →
   Advanced settings → Install Extension…** and select the file.
4. Click **Install** and fill in:
   - **API Token**: the `a/…` token from step 1
   - **Company ID**: the number from the URL
   - **Sender Email**: optional, only needed to email invoice copies
5. Turn the extension on. **The first start takes up to a minute** while it
   downloads what it needs. Later starts take a few seconds.

### macOS

Double-click `fattureincloud.mcpb` (or **Settings → Extensions → Advanced
settings → Install Extension…**), fill in the same fields and turn it on.

## 3. Check it works

Open a new chat and type: *"Use get_company_info"*. Claude should reply with
your company name.

## Updating

Install the new `.mcpb` file the same way. Your token and company ID are kept.

## Removing

1. **Settings → Extensions → FattureInCloud → Uninstall**.
2. In FattureInCloud, revoke the token under **Applicazioni collegate**.
   Uninstalling doesn't revoke it.

## If something goes wrong

| What you see | What to do |
|---|---|
| Error about the manifest version or "uv" when installing | Update Claude Desktop and try again |
| Extension shows "failed" the first time | Wait a minute, then turn it off and on. On a company network, ask IT to allow the hosts listed above |
| `spawn uv ENOENT` | Install uv from [docs.astral.sh/uv](https://docs.astral.sh/uv/), then quit Claude Desktop from the tray and reopen it |
| `401` / invalid token | **Settings → Extensions → FattureInCloud → Configure**, paste a new token |
| `403` on Prima Nota, F24, receipts or self-invoices | The token lacks that permission. Add it in **Applicazioni collegate → Gestisci → Modifica** |

Logs:
- **Windows:** `%APPDATA%\Claude\logs\mcp-server-FattureInCloud.log`
- **macOS:** `~/Library/Logs/Claude/`

Full technical guide: `docs/INSTALL_MCPB.md` in the source repository.
