# Claude Desktop extension (.mcpb), Windows and macOS

The `.mcpb` bundle installs the connector in Claude Desktop from a single file. You don't need
to install Python or edit a JSON config.

The bundle uses the MCPB **uv runtime** (`manifest_version` 0.4). It ships only
the source, `pyproject.toml` and `uv.lock`. On first launch Claude Desktop runs
it with [uv](https://docs.astral.sh/uv/), which downloads Python 3.12 and
the exact dependency versions in `uv.lock` into the extension folder. The same
file works on Windows, macOS and Linux.

Tested on 30 Nov 2026: the bundle built by `scripts/build.sh` was unpacked into
an empty folder and started with the manifest's exact command
(`uv run --frozen --python 3.12 --directory <folder> server.py`). MCP
`initialize` + `tools/list` returned 52 tools.

## Before you start

- **Claude Desktop, recent version.** The uv runtime is newer than the original
  MCPB format. If installing the file shows an error about the manifest version
  or the server type, update Claude Desktop first, or use the
  [local uv install](INSTALL_LOCAL.md).
- **FattureInCloud token and company ID.** See
  [Token and scopes](INSTALL_LOCAL.md#token-and-scopes).
- **Network on first launch.** uv downloads Python from `github.com` and packages
  from `pypi.org` / `files.pythonhosted.org`. Corporate proxies must allow them.

## 1. Get the bundle

Use a `.mcpb` file built from this fork. The upstream release does not include
this fork's tools.

To build it yourself on macOS or Linux, with Node.js and uv installed:

```bash
./scripts/build.sh            # → dist/fattureincloud.mcpb
./scripts/validate.sh         # optional: schema, versions, icon
```

To build it on Windows (PowerShell, Node.js installed), run this from the repo root:

```powershell
uv lock --check                                    # lock must match pyproject.toml
npx -y @anthropic-ai/mcpb@2.1.2 pack . dist\fattureincloud.mcpb
```

`.mcpbignore` keeps tests, docs, scripts, `.env` files and the container files
out of the bundle. Check the contents before you share the file:

```bash
unzip -l dist/fattureincloud.mcpb   # expect ~12 files, no .env, no .venv
```

## 2a. Install on Windows

1. Quit Claude Desktop completely: right-click its tray icon, then **Quit**.
   Closing the window is not enough.
2. Reopen Claude Desktop, then either double-click `fattureincloud.mcpb` or
   go to **Settings → Extensions → Advanced settings → Install Extension…** and
   pick the file.
3. Review the permissions and click **Install**.
4. Fill in:
   - **FattureInCloud API Token**: starts with `a/`. It is stored as a
     sensitive value in the Windows credential store, not in plain text.
   - **FattureInCloud Company ID**: the number after `/c/` in the FIC URL.
   - **Sender Email**: optional, only for `send_email`.
5. Enable the extension. The first start takes up to a minute while uv
   downloads Python and the dependencies. Later starts take a few seconds.

The extension's files live under
`%APPDATA%\Claude\Claude Extensions\fattureincloud\`.

## 2b. Install on macOS

Same steps: double-click the `.mcpb` file or use **Settings → Extensions →
Advanced settings → Install Extension…**, fill in the token and company ID, and
enable the extension. The files live under
`~/Library/Application Support/Claude/Claude Extensions/fattureincloud/`.

## 3. Verify

In a new chat, ask *"Use get_company_info"*. It should return your company
name. In **Settings → Extensions**, FattureInCloud shows as enabled. If it
shows an error, see Troubleshooting below.

## Updating

Build or download the new `.mcpb` and install it the same way. Claude Desktop
replaces the old version and keeps your token and company ID. Bump `version`
in `manifest.json` (and `pyproject.toml` / `CHANGELOG.md`; `validate.sh` checks
they match) for every new build you hand out. Otherwise you can't tell two
builds apart in Settings.

## Removing

**Settings → Extensions → FattureInCloud → Uninstall**. Then revoke the token
in FattureInCloud (*Impostazioni → Applicazioni collegate*). Uninstalling
only deletes the local copy, and the token stays valid until you revoke it.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| "Unsupported manifest version" / "server type uv" on install | Claude Desktop too old for the uv runtime | Update Claude Desktop, or use the [local uv install](INSTALL_LOCAL.md) |
| Extension "failed" or times out on first start | uv still downloading Python / packages, or blocked network | Wait and toggle the extension off/on. Behind a proxy, allow `github.com`, `pypi.org`, `files.pythonhosted.org` |
| `spawn uv ENOENT` | This Desktop build does not supply uv itself | Install uv ([pinned installer](INSTALL_LOCAL.md#2a-windows)), quit Desktop from the tray, reopen |
| `401` / `Invalid token` on every tool | Wrong or expired token | **Settings → Extensions → FattureInCloud → Configure**, paste a new token |
| `403` on cashbook / F24 / receipts / self-invoice tools | Token lacks that OAuth scope | Re-issue the token with the scope (see [Token and scopes](INSTALL_LOCAL.md#token-and-scopes)) |
| Logs | | Windows: `%APPDATA%\Claude\logs\mcp-server-FattureInCloud.log`. macOS: `~/Library/Logs/Claude/` |
