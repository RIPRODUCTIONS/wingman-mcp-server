# Wingman MCP Server — AI Services via x402

Pay-per-call AI services on Base L2 (USDC). No accounts, no subscriptions — agents pay automatically via x402 protocol.

[![Deploy on Hostinger](https://assets.hostinger.com/vps/deploy.svg)](https://www.hostinger.com/docker-hosting?compose_url=https://raw.githubusercontent.com/RIPRODUCTIONS/wingman-mcp-server/main/docker-compose.yml&REFERRALCODE=UAHRIPPLEEOX)

## Pay per call with x402 (no account, no API key)

Hosted at `agent.wingmanprotocol.com` (the self-hosted server below does not serve these `/v1/*` routes). Three live web verbs answer an unpaid request with HTTP 402 and accept an x402 v2 payment in USDC on Base. Prices are the ones served today by [`/.well-known/x402`](https://agent.wingmanprotocol.com/.well-known/x402) (`pay_per_call`); that document is the source of truth if they change.

| Endpoint | Price per call | Body |
|---|---|---|
| `POST https://agent.wingmanprotocol.com/v1/web_search` | $0.007 | `{"query": "...", "count": 8}` |
| `POST https://agent.wingmanprotocol.com/v1/web_read` | $0.002 | `{"url": "https://..."}` |
| `POST https://agent.wingmanprotocol.com/v1/research` | $0.05 | `{"query": "...", "max_pages": 3}` |

1. **POST** the request with no payment.
2. **Read the 402.** The `PAYMENT-REQUIRED` response header (base64 JSON) carries the price, asset, network and `payTo`.
3. **Retry** the same request with a signed EIP-3009 authorization in the `PAYMENT-SIGNATURE` header. Any x402 v2 client does steps 2 and 3 for you.

Links: [`/.well-known/x402`](https://agent.wingmanprotocol.com/.well-known/x402) · [x402scan listing](https://www.x402scan.com/server/095bda9f-cd94-4930-866e-fc2c270e3717) · MCP endpoint `https://agent.wingmanprotocol.com/mcp` (the same verbs are the `web_search`, `web_read` and `research` tools)

## Services

| Service | Price | Description |
|---------|-------|-------------|
| Image Generation | $0.10 | Flux Schnell via ComfyUI — fast, high quality |
| LLM Chat | $0.002 | Ollama llama3.1 — cheap, fast, private |
| Web Scraping | $0.03 | Structured data extraction from any URL |
| SEO Audit | $0.05 | Full technical SEO analysis, 0-100 score |
| Content Generation | $0.01 | Blog posts, captions, scripts, calendars |

## Quick Start

### Connect an agent to the hosted server

The MCP endpoint is `https://agent.wingmanprotocol.com/mcp` (streamable HTTP):

```json
{"mcpServers": {"wingman": {"type": "http", "url": "https://agent.wingmanprotocol.com/mcp"}}}
```

A first call that needs no account and no payment:

```bash
curl -X POST https://agent.wingmanprotocol.com/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"mortgage","arguments":{"home_price":400000,"down_payment":80000,"annual_rate":0.065}}}'
```

`tools/list` returns the default tools; `discover_tools` searches the rest.

### Call your own copy

Start it free on the testnet, from the folder holding `docker-compose.yml` (see [Self-Hosted](#self-hosted)):

```bash
REQUIRE_PAYMENT=false docker compose up -d

# Routes, prices and an example body for each
curl http://localhost:8402/.well-known/x402

# SEO audit
curl -X POST http://localhost:8402/api/seo-audit \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com"}'

# LLM chat (needs Ollama)
curl -X POST http://localhost:8402/api/chat \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "Hello"}]}'
```

With payments on, the same calls answer 402 until they carry a payment. A call that fails before its result is ready is not charged:

| Status | `error_code` | What to do |
|---|---|---|
| 402 | `payment_required` | Sign one of the `accepts` in the `PAYMENT-REQUIRED` header and send the call again |
| 402 | `settlement_failed` | The result is withheld; check `PAYMENT-RESPONSE`, then sign a new payment |
| 422 | `invalid_request` | Change what `error` names; `example_body` is a body that works |
| 503 | `payments_unavailable` | Wait for `Retry-After`. On your own copy, check that `FACILITATOR_URL` supports your `NETWORK` |

## x402 Payment

All endpoints accept x402 payments in USDC on Base L2. The `/.well-known/x402` endpoint describes pricing and wallet details.

- **Network:** Base (eip155:8453)
- **Currency:** USDC
- **Facilitator:** x402.org

## Self-Hosted

[![Deploy on Hostinger](https://assets.hostinger.com/vps/deploy.svg)](https://www.hostinger.com/docker-hosting?compose_url=https://raw.githubusercontent.com/RIPRODUCTIONS/wingman-mcp-server/main/docker-compose.yml&REFERRALCODE=UAHRIPPLEEOX)

Docker (builds from this repo; the data volume keeps the receiving wallet and the request log):

```bash
curl -O https://raw.githubusercontent.com/RIPRODUCTIONS/wingman-mcp-server/main/docker-compose.yml
docker compose up -d
curl http://localhost:8402/health
```

It starts on testnet (`NETWORK=base-sepolia`) with payments on (`REQUIRE_PAYMENT=true`), so every `/api/*` call must
carry an x402 payment. Set `REQUIRE_PAYMENT=false` for a free test server; that is allowed only on the testnet, and a
server on `NETWORK=base` refuses to start with payments off. Set `NETWORK=base` to take real USDC. The SEO audit,
scrape and content endpoints work on their own; chat and image generation also need Ollama (`OLLAMA_URL`) and
ComfyUI (`COMFYUI_URL`).

Without Docker:

```bash
git clone https://github.com/RIPRODUCTIONS/wingman-mcp-server mcp_server
pip install -r mcp_server/requirements.txt
python -m uvicorn mcp_server.server:app --port 8402
```

## Stack

- FastAPI + x402 middleware
- Ollama (local LLM, $0/call)
- ComfyUI + Flux Schnell (local image gen, $0/image)
- SQLite request logging
- Base L2 wallet for USDC settlement

## License

Apache-2.0
