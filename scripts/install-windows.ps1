<#
.SYNOPSIS
  Installs the Fatture in Cloud MCP connector for Claude Desktop on Windows,
  without a system-wide Python. Run it from the extracted connector folder.

.DESCRIPTION
  1. Installs a pinned uv version for the current user if missing (no admin).
  2. Prepares the connector's environment (uv downloads its own Python 3.12).
  3. Asks for the FIC token (hidden) and company ID, or keeps the ones already
     configured, and verifies them against the FIC API.
  4. Adds or updates only the "fattureincloud" entry in
     claude_desktop_config.json, after backing up the existing file.

  Safe to re-run (e.g. after an update): press Enter to keep the current token.
  Run it in Windows PowerShell (not ISE), with Claude Desktop closed.
  Keep this file ASCII-only: Windows PowerShell 5.1 reads BOM-less files as ANSI.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1
#>
[CmdletBinding()]
param(
  [string]$ConnectorDir = "",
  [string]$PythonVersion = "3.12",
  [string]$UvVersion = "0.12.13",
  [string]$ServerName = "fattureincloud",
  [string]$ConfigPath = "",
  [switch]$SkipVerify
)

$ErrorActionPreference = "Stop"
# Windows PowerShell 5.1: make sure HTTPS calls can use TLS 1.2.
try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch {}

function Step($m) { Write-Host ""; Write-Host "==> $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "  OK  $m" -ForegroundColor Green }
function Fail($m) { Write-Host "  ERRORE  $m" -ForegroundColor Red; exit 1 }
# Run a native program without letting its stderr (uv prints progress there)
# trip $ErrorActionPreference = Stop on Windows PowerShell 5.1. Returns the exit code.
function Invoke-Native {
  param([string]$Exe, [string[]]$Arguments)
  $prev = $ErrorActionPreference; $ErrorActionPreference = "Continue"
  try { & $Exe @Arguments | Out-Host; return $LASTEXITCODE } finally { $ErrorActionPreference = $prev }
}

# --- 0. Preconditions -------------------------------------------------------
Step "Controlli iniziali"
if ($Host.Name -match "ISE") { Fail "Esegui lo script in Windows PowerShell, non in PowerShell ISE." }
if (Get-Process -Name "claude" -ErrorAction SilentlyContinue) {
  Fail "Claude Desktop e' aperto. Chiudilo del tutto (anche dall'icona vicino all'orologio) e rilancia lo script."
}
if (-not $ConnectorDir) { $ConnectorDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path) }
$ConnectorDir = (Resolve-Path $ConnectorDir).Path
if (-not (Test-Path (Join-Path $ConnectorDir "server.py"))) { Fail "server.py non trovato in $ConnectorDir. Esegui lo script dalla cartella estratta dello zip." }
if (-not (Test-Path (Join-Path $ConnectorDir "uv.lock")))   { Fail "uv.lock mancante: lo zip non e' completo." }
if ($ConnectorDir -match 'OneDrive|Google Drive|Dropbox|LN-Contabilita|\\Sync(\\|$)') {
  Fail "La cartella e' sincronizzata ($ConnectorDir). Estrai lo zip in $env:USERPROFILE\LeaderNova\fattureincloud-mcp e rilancia."
}
Ok "cartella del connettore: $ConnectorDir"

# --- 1. uv -------------------------------------------------------------------
Step "uv (gestore Python, installazione per utente)"
$uv = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
if (-not (Test-Path $uv)) {
  $found = Get-Command uv -ErrorAction SilentlyContinue
  if ($found -and $found.Source -like "*.exe") { $uv = $found.Source }
}
if (-not (Test-Path $uv)) {
  $installer = "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-installer.ps1"
  Write-Host "  Installo uv $UvVersion (installer ufficiale: $installer)"
  $cmd = "[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072; irm '$installer' | iex"
  [void](Invoke-Native "powershell" @("-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $cmd))
  $uv = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
  if (-not (Test-Path $uv)) { Fail "uv non trovato dopo l'installazione ($uv). Controlla la connessione e rilancia." }
}
if ((Invoke-Native $uv @("--version")) -ne 0) { Fail "uv non risponde ($uv)." }
Ok "uv: $uv"

# --- 2. Environment (Python + dependencies, from the lock file) ---------------
Step "Preparazione ambiente (prima volta: 1-2 minuti)"
if ((Invoke-Native $uv @("sync", "--frozen", "--python", $PythonVersion, "--directory", $ConnectorDir)) -ne 0) {
  Fail "uv sync non riuscito. Controlla la connessione a internet e rilancia: nessuna modifica fatta a Claude."
}
if ((Invoke-Native $uv @("run", "--frozen", "--python", $PythonVersion, "--directory", $ConnectorDir, "python", "-c", "import server; print('connettore caricato')")) -ne 0) {
  Fail "Il connettore non si avvia (import server fallito)."
}
Ok "ambiente pronto"

# --- 3. Locate and read the Claude Desktop config -----------------------------
Step "Configurazione di Claude Desktop"
if ($ConfigPath) {
  $ConfigPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ConfigPath.Trim().Trim('"'))
} else {
  $candidates = @(Join-Path $env:APPDATA "Claude\claude_desktop_config.json")
  if ($env:LOCALAPPDATA -and (Test-Path (Join-Path $env:LOCALAPPDATA "Packages"))) {
    $candidates += @(Get-ChildItem -Path (Join-Path $env:LOCALAPPDATA "Packages") -Directory -Filter "Claude_*" -ErrorAction SilentlyContinue |
      ForEach-Object { Join-Path $_.FullName "LocalCache\Roaming\Claude\claude_desktop_config.json" })
  }
  $existing = @($candidates | Where-Object { Test-Path $_ })
  if ($existing.Count -gt 1) { Fail "Trovati piu' file di configurazione: $($existing -join '; '). Apri Claude Desktop > Impostazioni (Settings) > Sviluppatore (Developer) > Modifica configurazione (Edit Config), copia il percorso del file e rilancia con -ConfigPath <percorso>." }
  if ($existing.Count -eq 1) { $ConfigPath = $existing[0] }
  else {
    $dirs = @($candidates | Where-Object { Test-Path (Split-Path -Parent $_) })
    if ($dirs.Count -gt 1) { Fail "Trovate piu' cartelle di Claude: $($dirs -join '; '). Rilancia con -ConfigPath <percorso>." }
    if ($dirs.Count -eq 0) { Fail "Claude Desktop non sembra installato o non e' mai stato aperto. Aprilo, accedi, chiudilo e rilancia." }
    $ConfigPath = $dirs[0]
    Write-Host "  Nessuna configurazione trovata: la creo in $ConfigPath"
  }
}
$cfg = $null
if (Test-Path $ConfigPath) {
  $raw = [IO.File]::ReadAllText($ConfigPath)
  if ($raw.Trim()) {
    try { $cfg = $raw | ConvertFrom-Json } catch { Fail "claude_desktop_config.json non e' JSON valido: correggilo o rinominalo, poi rilancia." }
  }
}
if (-not $cfg) { $cfg = [pscustomobject]@{} }
if (-not ($cfg.PSObject.Properties.Name -contains "mcpServers")) {
  $cfg | Add-Member -NotePropertyName mcpServers -NotePropertyValue ([pscustomobject]@{})
} elseif ($null -eq $cfg.mcpServers) { $cfg.mcpServers = [pscustomobject]@{} }
$current = $null
if ($cfg.mcpServers.PSObject.Properties.Name -contains $ServerName) { $current = $cfg.mcpServers.$ServerName }
Ok "file: $ConfigPath"

# --- 4. Credentials -------------------------------------------------------------
Step "Credenziali Fatture in Cloud"
$oldToken = $null; $oldCompany = $null
if ($current -and $current.env) { $oldToken = $current.env.FIC_ACCESS_TOKEN; $oldCompany = $current.env.FIC_COMPANY_ID }
if ($oldToken) { Write-Host "  Un token e' gia' configurato. Premi Invio per mantenerlo, oppure incolla un token nuovo." }
else { Write-Host "  Incolla il TUO token personale (inizia con a/): clic destro una volta, poi Invio. Non vedrai nulla a schermo." }
$sec = Read-Host "  Token FIC" -AsSecureString
$token = [System.Net.NetworkCredential]::new("", $sec).Password.Trim()
if (-not $token -and $oldToken) { $token = $oldToken; Ok "mantengo il token attuale" }
if ($token -notmatch '^a/\S{20,}$') { Fail "Il token non ha il formato atteso (a/...)." }
try { Set-Clipboard -Value " " } catch {}

$prompt = "  ID azienda (numero, te lo da' Francesco)"
if ($oldCompany) { $prompt = "$prompt [Invio = $oldCompany]" }
$companyId = (Read-Host $prompt).Trim()
if (-not $companyId -and $oldCompany) { $companyId = "$oldCompany" }
if ($companyId -notmatch '^\d+$') { Fail "L'ID azienda deve essere un numero." }

if (-not $SkipVerify) {
  try {
    $r = Invoke-RestMethod -Method Get -Uri "https://api-v2.fattureincloud.it/c/$companyId/company/info" `
         -Headers @{ Authorization = "Bearer $token" } -TimeoutSec 30
    Ok "token valido per: $($r.data.name)"
  } catch {
    $code = $null
    if ($_.Exception.Response) { try { $code = [int]$_.Exception.Response.StatusCode } catch {} }
    if ($code -in 401, 403, 404) { Fail "Fatture in Cloud ha rifiutato token o ID azienda (HTTP $code). Controlla e rilancia: nessuna modifica fatta a Claude." }
    Fail "Impossibile contattare Fatture in Cloud ($($_.Exception.Message)). Controlla la connessione e rilancia: nessuna modifica fatta a Claude."
  }
}

# --- 5. Write the config ------------------------------------------------------
Step "Scrittura configurazione"
$cfgDir = Split-Path -Parent $ConfigPath
if (-not (Test-Path $cfgDir)) { New-Item -ItemType Directory -Path $cfgDir | Out-Null }
if (Test-Path $ConfigPath) {
  $backup = "$ConfigPath.bak-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
  Copy-Item $ConfigPath $backup
  # Backups contain the token: keep only the most recent one.
  Get-ChildItem -Path "$ConfigPath.bak-*" -ErrorAction SilentlyContinue | Sort-Object Name | Select-Object -SkipLast 1 | Remove-Item -ErrorAction SilentlyContinue
  Ok "copia di sicurezza: $backup"
}
$entry = [pscustomobject]@{
  command = $uv
  args    = @("run", "--frozen", "--python", $PythonVersion, "--directory", $ConnectorDir, "python", "server.py")
  env     = [pscustomobject]@{ FIC_ACCESS_TOKEN = $token; FIC_COMPANY_ID = $companyId }
}
if ($current) { $cfg.mcpServers.$ServerName = $entry }
else { $cfg.mcpServers | Add-Member -NotePropertyName $ServerName -NotePropertyValue $entry }
$json = $cfg | ConvertTo-Json -Depth 20
[IO.File]::WriteAllText($ConfigPath, $json, [Text.UTF8Encoding]::new($false))
$check = [IO.File]::ReadAllText($ConfigPath) | ConvertFrom-Json
if (-not ($check.mcpServers.PSObject.Properties.Name -contains $ServerName)) { Fail "Scrittura della configurazione non verificata." }
Ok "configurazione aggiornata"

Step "Fatto"
Write-Host "  1. Riapri Claude Desktop."
Write-Host "  2. Nel progetto Cowork chiedi: 'Leggi le informazioni azienda da Fatture in Cloud'."
Write-Host "     Deve rispondere con il nome dell'azienda."
Write-Host "  3. Premi Win+V ed elimina il token dalla cronologia degli appunti, se compare."
