# Deploying the remote MCP server (Railway and other PaaS)

`http_server.py` serves the same tools as the local stdio server, over MCP
Streamable HTTP, so a team can share one deployment instead of each person
installing the server. This guide covers:

1. [How the remote server works](#1-how-the-remote-server-works)
2. [Configuration reference](#2-configuration-reference)
3. [Before you deploy: checklist](#3-before-you-deploy-checklist)
4. Platforms: [Railway](#4-railway) · [Render](#5-render) · [Fly.io](#6-flyio) ·
   [Google Cloud Run](#7-google-cloud-run) · [Heroku](#8-heroku) ·
   [Your own server (Docker, Compose + Caddy)](#9-your-own-server-docker--caddy) ·
   [Any other platform: Azure, Kubernetes, …](#10-any-other-container-platform)
5. [Verify the deployment](#11-verify-the-deployment)
6. [Connect clients](#12-connect-clients)
7. [Tokens: what to issue](#13-tokens-what-to-issue)
8. [Operations, limits and security notes](#14-operations-limits-and-security-notes)
9. [Troubleshooting](#15-troubleshooting)

Every platform below builds the same `Dockerfile`, so the application behaves
the same everywhere. Only three things change between platforms: how you set
environment variables, the public hostname, and how many proxies sit in front
of the container.

---

## 1. How the remote server works

The server **holds no Fatture in Cloud credentials**. Every client sends its
own FIC access token on every request:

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
   same new token trigger only one FIC verification. IPv6 clients are counted
   per /64.
4. **Token binding.** The token is bound to that request only (a `ContextVar`).
   Every SDK call made for the request uses it. Concurrent clients never see each
   other's token, and cached reference data is stored per token fingerprint.
5. **Stateless transport.** Each HTTP request is authenticated and served on its
   own, with a plain JSON response (no SSE stream, no MCP session). No session can
   outlive or borrow another request's credentials. This also means the server
   works behind any HTTP proxy, needs no sticky sessions, and can scale to zero.

`FIC_COMPANY_ID` is fixed on the server. Clients cannot choose a company, and a
token that has no access to that company is rejected at step 2. One deployment
serves one company. To serve two companies, deploy twice.

Endpoints:

| Path | Method | Auth | Purpose |
|---|---|---|---|
| `/mcp` | `POST` only | Bearer token | MCP endpoint. `GET`/`DELETE` get `405` before auth. |
| `/healthz` | `GET` | none | Health check for the platform. Never calls FIC. |

---

## 2. Configuration reference

The server reads only these environment variables:

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `FIC_COMPANY_ID` | **yes** | — | Positive integer. The only company this deployment serves. The server refuses to start without it. |
| `MCP_ALLOWED_HOSTS` | strongly recommended | empty (checks off) | Comma-separated public hostnames, e.g. `fic-mcp.up.railway.app,mcp.example.com`. Turns on Host and Origin validation (DNS-rebinding protection). Origins allowed are `https://<host>`. The value must match the `Host` header exactly: if clients connect with an explicit port, include it (`localhost:8000`). |
| `TRUSTED_PROXY_HOPS` | depends on platform | `1` | How many proxies in front of the container append to `X-Forwarded-For`. The entry that many hops from the right is taken as the client IP; anything further left is ignored because the client controls it. `0` = use the TCP peer address (no proxy). See [§14](#client-ip-and-trusted_proxy_hops) for how to check it. |
| `PORT` | no | `8000` (set in the image) | Listen port. Railway, Render, Cloud Run and Heroku inject their own value; the server reads it. |
| `HOST` | no | `::` | Bind address. `::` is dual-stack (IPv4 and IPv6). Set `0.0.0.0` only if the platform has no IPv6 at all and startup fails (see [Troubleshooting](#15-troubleshooting)). |
| `FIC_SENDER_EMAIL` | no | empty | Sender address for the `send_email` tool. Without it, that tool returns an error and everything else works. |
| `FIC_TOOL_WORKERS` | no | `16` | Threads that run tool calls. Each token is also limited to 4 concurrent tool calls; calls still queued after 30 s are dropped. |
| `FIC_CACHE_DISABLED` | no | `1` (set in the image) | Keep at `1` so no financial data is stored at rest. See [§14](#cache). |
| `FIC_ACCESS_TOKEN` | **must not be set** | — | The server refuses to start if it is present, because the remote server must not hold a token. |

Never put a token in platform variables, `railway.json`, `fly.toml`,
`render.yaml` or anywhere in the repository. There is nothing secret to
configure on the server side.

---

## 3. Before you deploy: checklist

- [ ] Your company id. In Fatture in Cloud it appears in the API responses and in
      the developer settings; with the local server, `get_company_info` returns it.
- [ ] A fork or copy of this repository on GitHub/GitLab (for platforms that build
      from git), or Docker on your machine (for the CLI-based ones).
- [ ] A plan of **one instance**. Rate limiting and the verification cache are in
      memory, per instance (see [§14](#scaling-and-state)).
- [ ] A FIC token for yourself, to run the smoke test ([§11](#11-verify-the-deployment)).
- [ ] Decide the public hostname (platform default or custom domain): you need it
      for `MCP_ALLOWED_HOSTS`. On platforms that only assign the hostname at the
      first deploy, deploy once, then set the variable and redeploy.

The build context is filtered by `.dockerignore` (no `.env`, `.git`, tests or
docs), and the `Dockerfile` copies only `server.py`, `cache.py`, `auth.py` and
`http_server.py`, so local secrets never end up in the image even if they are in
the working directory.

---

## 4. Railway

`railway.json` in the repository already sets the Dockerfile builder, the
`/healthz` health check and the restart policy.

### Create the service

Either of these works:

- **From GitHub (recommended):** *New Project → Deploy from GitHub repo*, pick
  your fork and the `main` branch. Railway reads `railway.json` and builds the
  `Dockerfile`. Every push to `main` redeploys.
- **From the CLI:**
  ```bash
  railway login
  railway init           # or: railway link   (existing project)
  railway up             # builds the Dockerfile from the local directory
  ```

### Variables (Service → Variables)

| Variable | Value |
|---|---|
| `FIC_COMPANY_ID` | your company id |
| `MCP_ALLOWED_HOSTS` | `<name>.up.railway.app` (plus your custom domain, if any) |
| `TRUSTED_PROXY_HOPS` | `1` (Railway's edge). Add 1 if you put Cloudflare in front. |

`PORT` is injected by Railway.

### Networking

- *Settings → Networking → Generate Domain* gives you `https://<name>.up.railway.app`.
  Railway terminates TLS at its edge.
- MCP endpoint: `https://<name>.up.railway.app/mcp`.
- The server binds dual-stack, so Railway's private network
  (`<service>.railway.internal`, IPv6) can reach it too, for example from another
  service in the same project. Private traffic does not pass through the edge, so
  a service that is only reached privately should use `TRUSTED_PROXY_HOPS=0`.

### Custom domain

*Settings → Networking → Custom Domain*, add the CNAME Railway shows at your DNS
provider, then append the domain to `MCP_ALLOWED_HOSTS`.

---

## 5. Render

### Create the service (dashboard)

1. *New → Web Service*, connect your fork, branch `main`.
2. Render detects the `Dockerfile`; keep **Language: Docker**.
3. Pick an instance type. The free type sleeps after inactivity and the first
   request after that can take up to about a minute, which MCP clients may report
   as a timeout. Use a paid instance for daily work.
4. *Advanced → Health Check Path*: `/healthz`.
5. *Environment*:

   | Variable | Value |
   |---|---|
   | `FIC_COMPANY_ID` | your company id |
   | `MCP_ALLOWED_HOSTS` | `<name>.onrender.com` |
   | `TRUSTED_PROXY_HOPS` | start with `1`, then check it ([§14](#client-ip-and-trusted_proxy_hops)) |

Render injects `PORT` (10000 by default) and terminates TLS. The endpoint is
`https://<name>.onrender.com/mcp`. Auto-deploy on push is on by default.

### Or as a Blueprint

Commit a `render.yaml` at the repository root and use *New → Blueprint*:

```yaml
services:
  - type: web
    name: fattureincloud-mcp
    runtime: docker
    plan: starter
    healthCheckPath: /healthz
    envVars:
      - key: FIC_COMPANY_ID
        sync: false          # Render asks for the value at creation
      - key: MCP_ALLOWED_HOSTS
        value: fattureincloud-mcp.onrender.com
      - key: TRUSTED_PROXY_HOPS
        value: "1"
```

---

## 6. Fly.io

Fly builds the `Dockerfile` and runs it on Machines in the region you choose.

```bash
fly auth login
fly launch --no-deploy --name fic-mcp-<yourco>   # detects the Dockerfile, writes fly.toml
```

Edit `fly.toml` so it contains:

```toml
app = "fic-mcp-<yourco>"
primary_region = "fra"            # pick the region closest to you

[env]
  FIC_COMPANY_ID = "123456"
  MCP_ALLOWED_HOSTS = "fic-mcp-<yourco>.fly.dev"
  TRUSTED_PROXY_HOPS = "1"

[http_service]
  internal_port = 8000            # the image's PORT
  force_https = true
  auto_stop_machines = "stop"     # safe: the server is stateless
  auto_start_machines = true
  min_machines_running = 0

  [[http_service.checks]]
    method = "GET"
    path = "/healthz"
    interval = "30s"
    timeout = "5s"
    grace_period = "10s"
```

Then:

```bash
fly deploy
fly scale count 1                 # fly launch may create 2 Machines; see §14
```

The endpoint is `https://fic-mcp-<yourco>.fly.dev/mcp`. For a custom domain:
`fly certs add mcp.example.com`, point DNS as instructed, and add the domain to
`MCP_ALLOWED_HOSTS`.

`FIC_COMPANY_ID` is not a secret, so `[env]` is fine. Do not use `fly secrets`
for a FIC token: the server must not hold one.

---

## 7. Google Cloud Run

Cloud Run builds the `Dockerfile` with Cloud Build when you deploy from source.

```bash
gcloud auth login
gcloud config set project <your-project>

gcloud run deploy fattureincloud-mcp \
  --source . \
  --region europe-west8 \
  --allow-unauthenticated \
  --max-instances 1 \
  --set-env-vars FIC_COMPANY_ID=123456,TRUSTED_PROXY_HOPS=1
```

- `--allow-unauthenticated` is required. Cloud Run's own IAM authentication
  would expect a Google identity token in the `Authorization` header, which is
  where clients put their FIC token. Authentication is done by the server itself.
- Cloud Run injects `PORT=8080`; the server reads it. It ignores the image's
  `HEALTHCHECK`; its default TCP startup probe is enough.
- `--source .` uploads the working directory to Cloud Storage before building.
  gcloud skips files listed in `.gcloudignore` (generated from `.gitignore` if
  missing). Check that it excludes `.env` before the first deploy.

The command prints the service URL. Add its hostname, then redeploy:

```bash
gcloud run services update fattureincloud-mcp --region europe-west8 \
  --update-env-vars MCP_ALLOWED_HOSTS=fattureincloud-mcp-<hash>.europe-west8.run.app
```

The endpoint is `https://<that host>/mcp`. Scaling to zero is fine: after a cold
start the only cost is one more FIC verification per token.

---

## 8. Heroku

Use the container registry so Heroku runs the same `Dockerfile`:

```bash
heroku login
heroku container:login
heroku create fic-mcp-<yourco>
heroku config:set FIC_COMPANY_ID=123456 \
  MCP_ALLOWED_HOSTS=fic-mcp-<yourco>-<hash>.herokuapp.com \
  TRUSTED_PROXY_HOPS=1
heroku container:push web
heroku container:release web
```

`heroku create` prints the app's hostname; use it in `MCP_ALLOWED_HOSTS`.
Heroku injects `PORT` and terminates TLS. It does not use the image's
`HEALTHCHECK`.

Heroku's router ends any request that takes longer than 30 seconds (error
`H12`). Most tools finish well within that, but a slow FIC response on a large
list can exceed it. If it happens often, choose another platform.

---

## 9. Your own server (Docker + Caddy)

On any Linux server with Docker and a domain pointing to it:

```bash
git clone https://github.com/<you>/fattureincloud-mcp.git
cd fattureincloud-mcp
docker build -t fattureincloud-mcp .

docker run -d --name fic-mcp --restart unless-stopped \
  -p 127.0.0.1:8000:8000 \
  -e FIC_COMPANY_ID=123456 \
  -e MCP_ALLOWED_HOSTS=mcp.example.com \
  -e TRUSTED_PROXY_HOPS=1 \
  fattureincloud-mcp
```

Publish the port on `127.0.0.1` only, so the plain-HTTP port is not reachable
from the internet. Put a TLS proxy in front. With Caddy, which obtains the
certificate automatically, `/etc/caddy/Caddyfile` is:

```
mcp.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Caddy adds the client IP to `X-Forwarded-For`, so `TRUSTED_PROXY_HOPS=1` is
right. With nginx, use `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`
and the same value.

To update: `git pull && docker build -t fattureincloud-mcp . && docker rm -f fic-mcp`,
then the same `docker run`.

The same setup with Docker Compose, server and Caddy together
(`docker compose up -d --build`; update with `git pull && docker compose up -d --build`):

```yaml
# compose.yaml
services:
  fic-mcp:
    build: .
    restart: unless-stopped
    environment:
      FIC_COMPANY_ID: "123456"
      MCP_ALLOWED_HOSTS: mcp.example.com
      TRUSTED_PROXY_HOPS: "1"
    # no "ports": only Caddy reaches it, over the compose network
  caddy:
    image: caddy:2
    restart: unless-stopped
    ports: ["80:80", "443:443"]
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy_data:/data
volumes:
  caddy_data:
```

with this `Caddyfile` next to it:

```
mcp.example.com {
    reverse_proxy fic-mcp:8000
}
```

For a quick local test without a proxy, run with `-p 127.0.0.1:8000:8000
-e TRUSTED_PROXY_HOPS=0 -e MCP_ALLOWED_HOSTS=localhost:8000` and use
`http://localhost:8000/mcp`. Use plain HTTP only on your own machine.

---

## 10. Any other container platform

DigitalOcean App Platform, Koyeb, Northflank, Azure Container Apps, AWS App
Runner or ECS behind a load balancer all work the same way. The server needs:

| Requirement | Value |
|---|---|
| Build | the repository's `Dockerfile` (or an image you built from it) |
| Port | the platform's `PORT`, or `8000` if it doesn't inject one |
| Protocol | plain HTTP/1.1 behind the platform's TLS. No WebSockets, no SSE, no sticky sessions. |
| Health check | `GET /healthz`, expects `200` |
| Request timeout | at least 60 s (FIC calls have a 60 s read timeout) |
| Instances | 1 (see [§14](#scaling-and-state)); scale-to-zero is fine |
| Disk | none. Nothing is written except optional cache files under `/tmp`. |
| Egress | outbound HTTPS to FIC and, for `file_url` attachments, to the public internet |
| Variables | `FIC_COMPANY_ID`, `MCP_ALLOWED_HOSTS`, `TRUSTED_PROXY_HOPS` |
| Public URL | HTTPS only |

Do not use a platform's own HTTP authentication in front of `/mcp` if it reads
the `Authorization` header: that header carries the FIC token.

### Azure Container Apps

```bash
az containerapp up --name fic-mcp --resource-group <rg> --location westeurope \
  --source . --ingress external --target-port 8000 \
  --env-vars FIC_COMPANY_ID=123456 TRUSTED_PROXY_HOPS=1
```

Then set `MCP_ALLOWED_HOSTS` to the printed `*.azurecontainerapps.io` hostname
(`az containerapp update --name fic-mcp --resource-group <rg> --set-env-vars
MCP_ALLOWED_HOSTS=<host> --max-replicas 1`).

### Kubernetes

Build and push the image to your registry, then apply (TLS is done by your
Ingress controller; `TRUSTED_PROXY_HOPS=1` fits a single ingress-nginx in front,
check it as in [§14](#client-ip-and-trusted_proxy_hops)):

```yaml
apiVersion: apps/v1
kind: Deployment
metadata: { name: fic-mcp }
spec:
  replicas: 1
  selector: { matchLabels: { app: fic-mcp } }
  template:
    metadata: { labels: { app: fic-mcp } }
    spec:
      securityContext: { runAsNonRoot: true, runAsUser: 10001 }
      containers:
        - name: fic-mcp
          image: <registry>/fattureincloud-mcp:<tag>
          ports: [{ containerPort: 8000 }]
          env:
            - { name: FIC_COMPANY_ID, value: "123456" }
            - { name: MCP_ALLOWED_HOSTS, value: mcp.example.com }
            - { name: TRUSTED_PROXY_HOPS, value: "1" }
          readinessProbe: { httpGet: { path: /healthz, port: 8000 } }
          livenessProbe: { httpGet: { path: /healthz, port: 8000 }, periodSeconds: 30 }
          securityContext: { allowPrivilegeEscalation: false, readOnlyRootFilesystem: true }
          volumeMounts: [{ name: tmp, mountPath: /tmp }]
      volumes: [{ name: tmp, emptyDir: {} }]
---
apiVersion: v1
kind: Service
metadata: { name: fic-mcp }
spec:
  selector: { app: fic-mcp }
  ports: [{ port: 80, targetPort: 8000 }]
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata: { name: fic-mcp }
spec:
  tls: [{ hosts: [mcp.example.com], secretName: fic-mcp-tls }]
  rules:
    - host: mcp.example.com
      http:
        paths:
          - path: /
            pathType: Prefix
            backend: { service: { name: fic-mcp, port: { number: 80 } } }
```

---

## 11. Verify the deployment

1. Health check, no token needed:
   ```bash
   curl -i https://<host>/healthz
   ```
2. Smoke test from your machine, with your own token:
   ```bash
   MCP_URL=https://<host>/mcp FIC_TOKEN=<your FIC token> \
     .venv/bin/python scripts/smoke_remote.py
   ```
   It checks that missing, malformed and wrong tokens are refused. It then runs
   a real MCP session: initialize, list tools, `get_company_info`. It is
   read-only.
3. Check the client IP in the platform logs ([§14](#client-ip-and-trusted_proxy_hops)).

---

## 12. Connect clients

Each user puts **their own** token in their own client config.

**Claude Code:**

```bash
claude mcp add --transport http fattureincloud https://<host>/mcp \
  --header "Authorization: Bearer $FIC_TOKEN"
```

**Clients that only speak stdio** (e.g. Claude Desktop) can use the
`mcp-remote` bridge:

```json
{
  "mcpServers": {
    "fattureincloud": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://<host>/mcp",
               "--header", "Authorization:Bearer ${FIC_TOKEN}"],
      "env": { "FIC_TOKEN": "<your FIC token>" }
    }
  }
}
```

claude.ai's custom connectors UI expects OAuth rather than a static header, so it
cannot pass this token directly.

---

## 13. Tokens: what to issue

- Create a **manual (personal) token** in Fatture in Cloud (*Impostazioni → App
  collegate / Sviluppatori*). Grant only the scopes the person needs. For example,
  give read-only scopes to someone who only queries, since the server exposes
  write tools (invoices, payments, prima nota) and FIC enforces scopes on each call.
- Give each person their own token so you can revoke one without affecting the
  others. After revocation, the server accepts the old token for at most 5 more
  minutes, and only for calls that do not reach FIC. Every real FIC call fails
  immediately.
- Never put tokens in the repo, platform variables or shared chat.

---

## 14. Operations, limits and security notes

### Client IP and `TRUSTED_PROXY_HOPS`

uvicorn's own proxy-header handling is off, because it would trust the
client-controlled left end of `X-Forwarded-For`. The server takes the entry
`TRUSTED_PROXY_HOPS` from the right instead. The right value depends on how many
proxies append to the header, which platforms do not always document. Check it
after the first deploy:

1. Send a request with a wrong token from your own connection:
   ```bash
   curl -s -o /dev/null -w '%{http_code}\n' -X POST https://<host>/mcp \
     -H 'Authorization: Bearer not-a-real-token-0000000000'
   ```
2. In the platform logs, find the line `rejected token …… from <ip>`.
3. It must show **your** public IP (compare with `curl https://ifconfig.me`).
   - It shows a platform/internal address: the value is too low; increase it by 1.
   - It shows an address you sent yourself (try adding
     `-H 'X-Forwarded-For: 1.2.3.4'`): the value is too high; decrease it.

If you put Cloudflare or another CDN in front of the platform, add 1 and set
`MCP_ALLOWED_HOSTS` to the CDN hostname. A CDN's WAF and rate limiting give
stronger abuse protection than the in-memory limiter.

### Scaling and state

Rate limiting, the verification cache and the per-token concurrency limit live
in memory, per instance. With several instances, each keeps its own state, so a
client gets ten attempts per instance. Restarts and scale-to-zero clear it. Run
one instance; one is enough for a team, since the work is waiting on FIC.

### Limits

| Limit | Value |
|---|---|
| Request body | 1 MiB (`413`) |
| Body upload time | 30 s (`408`) |
| Both `Content-Length` and `Transfer-Encoding` | `400`, connection closed |
| Unverified attempts per IP (IPv6: per /64) | 10 per 60 s (`429`) |
| Concurrent tool calls per token | 4; extra calls wait up to 30 s, then are dropped |
| FIC timeouts | 10 s connect, 60 s read; `Retry-After` waits capped at 10 s |

### Logs

Logs contain only the first 8 hex characters of a token's SHA-256 fingerprint,
never the token itself. Tool errors returned to clients contain no stack traces,
and remote tool errors log only the exception type and HTTP status, not FIC's
response body.

### Attachments: URL only

`upload_received_document_attachment` takes either `file_path` (a file on the
server's disk) or `file_url`. On a remote server `file_path` would let any caller
read container files, so remote mode refuses it and accepts only `file_url`.

Because the server downloads `file_url` itself, the download is restricted so it
cannot be pointed at your infrastructure (SSRF):

- `https://` on port 443 only, no credentials in the URL, at most 3 redirects.
- The hostname is resolved and **every** address must be public. Loopback,
  private (10/8, 172.16/12, 192.168/16, IPv6 ULA such as Railway's
  `*.railway.internal`), link-local (including the cloud metadata address
  `169.254.169.254`), carrier-grade NAT (100.64/10), multicast and reserved
  ranges are refused, also when wrapped in IPv6 (IPv4-mapped, 6to4, Teredo, NAT64).
- The connection goes to the address that was checked, with the TLS certificate
  verified against the hostname, so a DNS answer that changes between check and
  connect cannot redirect it. Each redirect is checked again the same way.
- At most 20 MiB and 60 seconds; the file name must end with an allowed
  extension (pass `filename` when the URL doesn't).
- Errors report only the HTTP status, never the downloaded content.

The container therefore needs outbound HTTPS to the internet. The download
connects directly and does not use `HTTPS_PROXY`.

### Cache

The image sets `FIC_CACHE_DISABLED=1`, so no financial data is kept at rest. If
you set `FIC_CACHE_DISABLED=0`, reference data is stored per token fingerprint
under `/tmp/fic-cache/tokens/<fingerprint>/` in 0600 files, and a redeploy
clears it.

### Container

The image runs as a non-root user (uid 10001). Its code and virtualenv are owned
by root and read-only to that user. The user has no login shell, and the image
contains no credentials.

### Prompt injection

Tools act with the caller's own token, so an injected instruction (for example
in a supplier's document) can only do what that user's token allows. Prefer
read-only tokens for anyone who does not need to write.

### Updating

Platforms connected to GitHub (Railway, Render) redeploy on every push to the
deployed branch. For the others, rerun the deploy command (`fly deploy`,
`gcloud run deploy …`, `heroku container:push web && heroku container:release web`,
or rebuild the Docker image).

---

## 15. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Service exits with `config error: FIC_ACCESS_TOKEN is set` | Remove `FIC_ACCESS_TOKEN` from the platform variables. |
| Service exits with `config error: FIC_COMPANY_ID must be set` | Set `FIC_COMPANY_ID` to the numeric id. |
| Startup fails with `Address family not supported` | The platform has no IPv6. Set `HOST=0.0.0.0`. |
| Health check fails, logs show `listening on [::]:8000` but the platform expects another port | The platform did not inject `PORT`. Set `PORT` to the port it expects, or set its internal port to 8000. |
| `421 Misdirected Request` / `Invalid Host header` | The `Host` the client used is not in `MCP_ALLOWED_HOSTS`. Add it exactly, with the port if there is one. |
| `403` with an `Origin` error | A browser-based client sent an `Origin` that is not `https://<allowed host>`. |
| `401` with a token that works locally | The token has no access to `FIC_COMPANY_ID`, or was revoked. |
| `503` | FIC was unreachable while verifying the token. Retry; check FIC status. |
| `429` | Ten failed attempts from your IP in 60 s. Wait a minute. If everyone shares one IP in the logs, fix `TRUSTED_PROXY_HOPS`. |
| `405` | The client sent `GET` (SSE) to `/mcp`. The server is stateless and accepts `POST` only; use a client that supports Streamable HTTP with JSON responses. |
| Timeouts on the first request of the day | The instance was asleep (Render free plan, scale-to-zero). Retry, or keep one instance running. |
