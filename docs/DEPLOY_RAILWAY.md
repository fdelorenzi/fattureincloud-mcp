# Deploying the remote MCP server on Railway

`http_server.py` runs the same tools as the local stdio server, over MCP
Streamable HTTP. The server **holds no Fatture in Cloud credentials**. Every
client sends its own FIC access token on every request:

```
Authorization: Bearer <FIC access token>
```

How a request is handled:

1. **Format check.** A missing, non-Bearer or malformed token gets `401` before
   any MCP processing.
2. **Verification with FIC.** The server calls `GET /c/{FIC_COMPANY_ID}/company/info`
   with the caller's token. If FIC rejects it, the client gets `401`. If FIC is
   unreachable, the client gets `503`. A successful check is remembered for 5
   minutes (keyed by a SHA-256 fingerprint, never the token itself).
3. **Rate limiting.** Each client IP gets ten unverified attempts per 60 seconds;
   after that it receives `429`. Attempts are counted before verification, so
   parallel requests cannot race past the limit. Concurrent requests carrying the
   same new token trigger only one FIC verification.
4. **Token binding.** The token is bound to that request only (a `ContextVar`).
   Every SDK call made for the request uses it. Concurrent clients never see each
   other's token, and cached reference data is stored per token fingerprint.
5. **Stateless transport.** Each HTTP request is authenticated on its own, so no
   MCP session can outlive or borrow another request's credentials.

`FIC_COMPANY_ID` is fixed on the server. Clients cannot choose a company, and a
token that has no access to that company is rejected at step 2. That keeps a
deployment tied to one company and discourages public use.

## 1. Create the service

Either of these works:

- **From GitHub (recommended):** in Railway, choose *New Project → Deploy from
  GitHub repo*, pick the fork and the `feat/remote-http-server` branch (or `main`
  once merged). Railway reads `railway.json` and builds the `Dockerfile`.
- **From the CLI:**
  ```bash
  railway login
  railway init           # or: railway link   (existing project)
  railway up             # builds the Dockerfile from the local directory
  ```
  `.dockerignore` keeps `.env`, `.git`, tests and local state out of the build
  context. The Dockerfile also copies only the four source files it needs.

## 2. Variables (Service → Variables)

| Variable | Value | Notes |
|---|---|---|
| `FIC_COMPANY_ID` | your company id | Required. The only company this deployment serves. |
| `MCP_ALLOWED_HOSTS` | `your-app.up.railway.app` | Comma-separated. Turns on Host/Origin validation (DNS-rebinding protection). Add a custom domain here if you use one. |
| `TRUSTED_PROXY_HOPS` | `1` (default) | Number of proxies that append to `X-Forwarded-For`. Railway's edge is one. Only the entry that many hops from the right is trusted as the client IP. Add 1 if you put Cloudflare in front. |
| `FIC_ACCESS_TOKEN` | **do not set** | The server refuses to start if it is present. |

`PORT` is injected by Railway and read automatically. Do not add any token or
secret to the service variables: there is nothing server-side to steal.

## 3. Networking

- *Settings → Networking → Generate Domain* gives you `https://<name>.up.railway.app`.
  Railway terminates TLS at its edge, so clients must use the `https://` URL.
  The bearer token is a live accounting credential and must never travel over
  plain HTTP.
- The health check is `GET /healthz` (configured in `railway.json`). It needs no auth.
- The MCP endpoint is `https://<name>.up.railway.app/mcp`.

## 4. Verify the deployment

From your machine, with your own token:

```bash
MCP_URL=https://<name>.up.railway.app/mcp FIC_TOKEN=<your FIC token> \
  .venv/bin/python scripts/smoke_remote.py
```

It checks that missing, malformed and wrong tokens are refused. It then runs a
real MCP session: initialize, list tools, `get_company_info`. It is read-only.

## 5. Connect clients

Each user puts **their own** token in their own client config.

**Claude Code:**

```bash
claude mcp add --transport http fattureincloud https://<name>.up.railway.app/mcp \
  --header "Authorization: Bearer $FIC_TOKEN"
```

**Clients that only speak stdio** (e.g. Claude Desktop) can use the
`mcp-remote` bridge:

```json
{
  "mcpServers": {
    "fattureincloud": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://<name>.up.railway.app/mcp",
               "--header", "Authorization:Bearer ${FIC_TOKEN}"],
      "env": { "FIC_TOKEN": "<your FIC token>" }
    }
  }
}
```

claude.ai's custom connectors UI expects OAuth rather than a static header, so it
cannot pass this token directly.

## 6. Tokens: what to issue

- Create a **manual (personal) token** in Fatture in Cloud (*Impostazioni → App
  collegate / Sviluppatori*). Grant only the scopes the person needs. For example,
  give read-only scopes to someone who only queries, since the server exposes
  write tools (invoices, payments, prima nota) and FIC enforces scopes on each call.
- Give each person their own token so you can revoke one without affecting the
  others. After revocation, the server accepts the old token for at most 5 more
  minutes, and only for calls that do not reach FIC. Every real FIC call fails
  immediately.
- Never put tokens in the repo, `railway.json`, service variables or shared chat.

## 7. Operational notes and limits

- **Logs** contain only the first 8 hex characters of a token's SHA-256
  fingerprint, never the token itself. Tool errors returned to clients contain no
  stack traces. Full tracebacks go to the Railway logs.
- **Rate limiting and the verification cache** live in memory, per replica. With
  more than one replica, each keeps its own state, and restarts clear it.
- **Client IP.** uvicorn's own proxy-header handling is off, because it would trust
  the client-controlled left end of `X-Forwarded-For`. The app takes the entry
  `TRUSTED_PROXY_HOPS` from the right, which is the address Railway's edge
  appended. After the first deploy, check a `rejected token … from <ip>` log line
  and confirm it shows your real public IP. For stronger abuse protection, put
  Cloudflare (WAF and rate limiting) in front, set `TRUSTED_PROXY_HOPS=2`, and
  set `MCP_ALLOWED_HOSTS` to the Cloudflare hostname.
- **Local-file tool disabled.** `upload_received_document_attachment` reads a file
  from the server's own disk. On the remote server it would let any caller
  exfiltrate container files, so remote mode hides it and refuses it. Upload
  attachments from the local stdio server instead.
- **Timeouts and threads.** Every FIC call has a 10 s connect and 60 s read
  timeout. Tool work runs on a dedicated pool of 16 threads (`FIC_TOOL_WORKERS`),
  so token verification for new clients is never stuck behind slow tool calls.
- **Cache:** the image sets `FIC_CACHE_DISABLED=1`, so no financial data is kept
  at rest. If you turn caching on (`FIC_CACHE_DISABLED=0`), reference data is
  stored per token fingerprint under `/tmp/fic-cache/tokens/<fingerprint>/` in
  0600 files. A redeploy clears it.
- **Networking:** the server binds `[::]` dual-stack (IPv4 and IPv6), so both
  Railway's public edge and private networking (`*.railway.internal`) can reach it.
- **Container:** the image runs as a non-root user (uid 10001). Its code and venv
  are owned by root and read-only to that user. There is no shell for the user
  and no credentials in the image.
- **Prompt injection:** tools act with the caller's own token, so an injected
  instruction can only do what that user's token allows. Prefer read-only tokens
  for anyone who does not need to write.
