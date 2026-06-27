# Connect ChatGPT to the SHS VPS (same access as Claude)

This guide explains how to give **ChatGPT** the same full access to the SHS VPS
that Claude already has — running shell commands, reading and writing files,
checking services and logs, and querying the shared agent memory.

It works because the VPS already runs a small **MCP server** (Model Context
Protocol). Claude connects to it today; ChatGPT can connect to the *same* server.
Nothing about the server's capabilities changes — we only issue ChatGPT its own
access token so it can be revoked independently.

> **Plain-English summary:** the VPS exposes a secure, token-protected web
> address. Any AI client that speaks MCP — Claude *or* ChatGPT — can point at that
> address, paste a token, and get the same set of tools. We give ChatGPT its own
> token so you can switch it off later without affecting Claude.

---

## How the access works

| Piece | Value |
|-------|-------|
| Server | `shs-mcp.service` (Node + Express) on the VPS, listening on `127.0.0.1` |
| Public address | `https://<your-mcp-host>/mcp`  *(Streamable HTTP transport — the modern one ChatGPT uses)* |
| Legacy address | `https://<your-mcp-host>/sse`  *(older SSE transport — used by some Claude connectors)* |
| Auth | `Authorization: Bearer <token>` header (a `?token=<token>` query param is also accepted) |
| Tokens | Stored **only** in `/etc/shs` on the VPS (`SHS_MCP_TOKEN` + `SHS_MCP_TOKENS_EXTRA`) |
| Tools | `bash_exec`, `read_file`, `write_file`, `list_dir`, `systemctl_status`, `journalctl_tail`, `memory_query`, `memory_write`, `session_search` |

Every valid token gets the **full** toolset — there is no per-token scope-down.
That means a token issued to ChatGPT has the same power as the one Claude uses, so
**treat every token like a root password.**

---

## Part 1 — Issue ChatGPT its own token (on the VPS)

The server already supports extra tokens via the `SHS_MCP_TOKENS_EXTRA`
environment variable (comma-separated). Add one dedicated to ChatGPT so it can be
revoked on its own.

```bash
# 1. Back up the env file first
sudo cp -a /etc/shs /etc/shs.bak-$(date +%s)

# 2. Generate a strong token (prefix makes it identifiable in logs/config)
NEWTOK="chatgpt_$(openssl rand -hex 24)"

# 3. Append it to SHS_MCP_TOKENS_EXTRA (preserving any existing extra tokens),
#    then restart the service. (See the helper steps in your runbook, or edit
#    /etc/shs by hand: SHS_MCP_TOKENS_EXTRA=existing_token,<NEWTOK>)
sudoedit /etc/shs
sudo systemctl restart shs-mcp.service

# 4. Verify the new token authenticates (expect HTTP 200)
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://<your-mcp-host>/mcp \
  -H "Authorization: Bearer $NEWTOK" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","method":"initialize","id":1,"params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"chatgpt","version":"1"}}}'
```

> ⚠️ **Never commit a real token to this repo or paste it into a chat you don't
> control.** Tokens live only in `/etc/shs`. This document uses placeholders on
> purpose.

---

## Part 2 — Add the connector in ChatGPT

Custom MCP connectors live behind ChatGPT's **Developer Mode**, available on
**Plus, Pro, Team, Enterprise, and Edu** plans (not Free). On Team/Enterprise a
workspace admin may need to allow Developer Mode first.

1. **Enable Developer Mode**
   - ChatGPT → **Settings → Connectors → Advanced** → toggle **Developer mode** on.
   - Accept the warning that custom connectors run third-party code on your behalf.
2. **Add the connector**
   - Settings → Connectors → **Create / Add custom connector**.
   - **Name:** `SHS VPS`
   - **Description:** `Full access to the SHS VPS (shell, files, services, memory).`
   - **URL:** `https://<your-mcp-host>/mcp`
   - **Authentication:** choose the token / API-key option and **paste the
     ChatGPT token** from Part 1. (Our server uses static bearer-token auth, so
     there is no OAuth sign-in step.)
3. **Trust & enable**
   - Confirm you trust the provider. The connector appears in your Connectors list.
   - In a chat, open the connector picker (Developer Mode) and enable **SHS VPS**
     for that conversation. You can scope down which tools the model may call.
4. **Test it**
   - Ask ChatGPT: *"Using the SHS VPS connector, run `hostname && uptime`."*
   - Write actions (`write_file`, `bash_exec`) will prompt for confirmation the
     first time — that's expected.

---

## Security notes

- **A token = full root-level access to the VPS.** Anyone holding it can run
  arbitrary shell commands. Guard it like the server's SSH key.
- **Revoke ChatGPT independently:** remove its entry from `SHS_MCP_TOKENS_EXTRA`
  in `/etc/shs` and `sudo systemctl restart shs-mcp.service`. Claude's token is
  untouched.
- **Rotate** by generating a new token, swapping it in `/etc/shs`, restarting, and
  updating the ChatGPT connector.
- The server only listens on `127.0.0.1`; it is reached from the internet through
  the VPS reverse proxy over HTTPS, and rejects any request without a valid token
  (`401 Unauthorized`).
- Keep this file free of real hostnames and tokens — it is intended to be safe to
  publish.
