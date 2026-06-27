# Connect an AI coding agent (Codex) to the SHS VPS

This guide gives **OpenAI Codex** (the CLI / coding agent) the same full access to
the SHS VPS that Claude already has — running shell commands, reading and writing
files, checking services and logs, and querying the shared agent memory.

It works because the VPS runs a small **MCP server** (Model Context Protocol).
Claude connects to it today; any MCP-capable client — Codex, the ChatGPT app,
Claude — can connect to the *same* server. We issue each client its **own token**
so any one of them can be revoked without affecting the others.

> **Plain-English summary:** the VPS exposes a secure, token-protected web address.
> Codex points at that address (via its config file), supplies a token from an
> environment variable, and the VPS tools appear inside Codex.

---

## How the access works

| Piece | Value |
|-------|-------|
| Server | `shs-mcp.service` (Node + Express) on the VPS, bound to `127.0.0.1` |
| Public address | `https://<your-mcp-host>/mcp`  *(Streamable HTTP transport)* |
| Auth | `Authorization: Bearer <token>` header |
| Tokens | Stored **only** in `/etc/shs` on the VPS (`SHS_MCP_TOKEN` + `SHS_MCP_TOKENS_EXTRA`) |
| Tools | `bash_exec`, `read_file`, `write_file`, `list_dir`, `systemctl_status`, `journalctl_tail`, `memory_query`, `memory_write`, `session_search` |

Every valid token gets the **full** toolset — there is no per-token scope-down, so
**treat every token like a root password.**

---

## Part 1 — Issue the client its own token (on the VPS)

The server already supports extra tokens via `SHS_MCP_TOKENS_EXTRA`
(comma-separated). Add one dedicated to this client so it can be revoked on its own.

```bash
sudo cp -a /etc/shs /etc/shs.bak-$(date +%s)          # back up first
NEWTOK="codex_$(openssl rand -hex 24)"                 # identifiable prefix
sudoedit /etc/shs   # append to SHS_MCP_TOKENS_EXTRA:  existing_token,<NEWTOK>
sudo systemctl restart shs-mcp.service

# verify (expect HTTP 200)
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://<your-mcp-host>/mcp \
  -H "Authorization: Bearer $NEWTOK" -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","method":"initialize","id":1,"params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"codex","version":"1"}}}'
```

> ⚠️ **Never commit a real token to git or paste it where others can see it.**
> Tokens live only in `/etc/shs`. This document uses placeholders on purpose.

---

## Part 2 — Point Codex at the server

Codex reads MCP servers from `~/.codex/config.toml` (global) or a trusted project's
`.codex/config.toml`. Remote Streamable-HTTP servers use a `url` plus a
`bearer_token_env_var` that names an **environment variable holding the token**
(not the token itself).

1. **Put the token in an environment variable** (e.g. in your shell profile):

   ```bash
   export SHS_VPS_TOKEN="codex_xxxxxxxx..."   # the token from Part 1
   ```

2. **Add the server to `~/.codex/config.toml`:**

   ```toml
   # Some Codex versions need the experimental remote-MCP client enabled:
   [features]
   experimental_use_rmcp_client = true

   [mcp_servers.shs-vps]
   url = "https://<your-mcp-host>/mcp"
   bearer_token_env_var = "SHS_VPS_TOKEN"
   ```

   …or do it from the CLI:

   ```bash
   codex mcp add shs-vps --url https://<your-mcp-host>/mcp \
     --bearer-token-env-var SHS_VPS_TOKEN
   ```

3. **Start Codex** in the same shell where `SHS_VPS_TOKEN` is exported (if the env
   var isn't set at launch, the server fails to connect). Codex lists the `shs-vps`
   tools; ask it to run e.g. `hostname && uptime` to confirm.

> If the server doesn't appear, check `codex mcp list`, confirm your Codex version
> supports remote (`url`) MCP servers, and enable the `experimental_use_rmcp_client`
> feature flag shown above.

### Other MCP clients (same token mechanism)

- **ChatGPT app (Developer Mode):** Settings → Connectors → enable Developer mode →
  add a custom connector with URL `https://<your-mcp-host>/mcp` and paste the token.
- **Claude:** add it as a custom connector / MCP server with the same URL + token.

---

## Security notes

- **A token = full root-level access to the VPS.** Guard it like the server's SSH key.
- **Revoke one client independently:** remove its entry from `SHS_MCP_TOKENS_EXTRA`
  in `/etc/shs` and `sudo systemctl restart shs-mcp.service`. Other clients' tokens
  are untouched.
- **Rotate** by generating a new token, swapping it in `/etc/shs`, restarting, and
  updating the client's env var / connector.
- The server listens only on `127.0.0.1`, is reached over HTTPS through the VPS
  reverse proxy, and rejects any request without a valid token (`401 Unauthorized`).
- Keep this file free of real hostnames and tokens — it is intended to be safe to publish.
