# Using the Wingman MCP Server

## Pay per call with x402 (no account, no API key)

Hosted at `agent.wingmanprotocol.com` (the self-hosted server below does not serve these `/v1/*` routes). `web_read` answers an unpaid request with HTTP 402 and accepts an x402 v2 payment in USDC on Base. The price is the one served today by [`/.well-known/x402`](https://agent.wingmanprotocol.com/.well-known/x402) (`pay_per_call`); that document is the source of truth if it changes.

| Endpoint | Price per call | Body |
|---|---|---|
| `POST https://agent.wingmanprotocol.com/v1/web_read` | $0.002 | `{"url": "https://..."}` |

1. **POST** the request with no payment.
2. **Read the 402.** The `PAYMENT-REQUIRED` response header (base64 JSON) carries the price, asset, network and `payTo`.
3. **Retry** the same request with a signed EIP-3009 authorization in the `PAYMENT-SIGNATURE` header. Any x402 v2 client does steps 2 and 3 for you.

Links: [`/.well-known/x402`](https://agent.wingmanprotocol.com/.well-known/x402) · [x402scan listing](https://www.x402scan.com/server/095bda9f-cd94-4930-866e-fc2c270e3717) · MCP endpoint `https://agent.wingmanprotocol.com/mcp` (the same verb is the `web_read` tool)

## Connect an agent to the hosted server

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

## Call your own copy

Start it on the testnet, where payments are off and only this machine can call it, from the folder holding `docker-compose.yml` (see the [README](../README.md#deploy)):

```bash
docker compose up -d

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

With payments on (`REQUIRE_PAYMENT=true`), the same calls answer 402 until they carry a payment:

| Status | `error_code` | What to do |
|---|---|---|
| 402 | `payment_required` | Sign one of the `accepts` in the `PAYMENT-REQUIRED` header and send the call again |
| 402 | `payment_rejected` | The call did not run; `reason` says why. Sign a new payment unless an earlier call with this one answered `settlement_unknown` |
| 402 | `settlement_failed` | The payment was refused and the result is withheld. Fix `reason`, then sign a new payment |
| 502 | `settlement_unknown` | The payment may have been taken. Check the chain, or send the same `PAYMENT-SIGNATURE` again; do not sign a new one yet |
| 409 | `payment_in_use` | A call with this payment is still running. Wait for its answer |
| 422 | `invalid_request` | Change what `error` names; `example_body` is a body that works |
| 429 | `too_many_calls` | Wait for `Retry-After`, or for one of your running calls to finish, then send it again |
| 413 | `body_too_large` | Send a smaller request |
| 408 | `body_too_slow` | Send the whole request within 20 seconds |
| 503 | `payments_unavailable` | Wait for `Retry-After`. On your own copy, check that `FACILITATOR_URL` supports your `NETWORK` |

Scrape and SEO audit read pages of up to 5 MB, before and after decompression, and wait at most 60 seconds. A larger page
answers 400, a slower one 503; neither is charged. A page is read in a process of its own, for at most
5 seconds and in at most 512 MB. One that takes more, or that has too many parts to be read within that (about 130,000
table cells), also answers 400 and is not charged. Two pages are read at a time; further calls wait.
When a process is over a limit it is killed, and the next call gets its turn at most 2 seconds later. Should the system take
longer to end the process, there are more than two for that long. macOS and Windows have only the limit on time.

### Limits on calls

These hold with payments on and off. A refused call is never charged.

| Limit | Default | Setting | Answer over it |
|---|---|---|---|
| Calls running at once from one address (IPv6: one /64 network) | 4 | `MAX_CALLS_PER_CALLER` | 429, `too_many_calls`, `Retry-After` |
| Calls running at once in total | 8 | `MAX_CALLS` | 429, `too_many_calls`, `Retry-After` |
| `messages` of a chat, as JSON | 32,000 characters | `MAX_CHAT_CHARACTERS` | 413, `error` names the limit |
| Whole request | 64,000 bytes and 12 for each allowed chat character | | 413, `body_too_large` |
| Time for the request to arrive | 20 seconds | | 408, `body_too_slow` |
| `model` of a chat | the default model only | `DEFAULT_LLM_MODEL`, `CHAT_MODELS` | 400, `error` names the models on offer |

Behind a reverse proxy, or when Docker hides the callers' addresses, all callers count as one: set
`MAX_CALLS_PER_CALLER` as high as `MAX_CALLS`. Each server process counts for itself; the Docker image runs one.

## x402 Payment

All endpoints accept x402 payments in USDC on Base L2. The `/.well-known/x402` endpoint describes pricing and wallet details.

- **Network:** Base (eip155:8453)
- **Currency:** USDC
- **Facilitator:** x402.org by default, which serves testnets only

## Taking real USDC

To take real USDC, set `REQUIRE_PAYMENT=true` and `NETWORK=base`, and point
`FACILITATOR_URL` at an x402 v2 facilitator that supports Base (`eip155:8453`) and needs no API key, because this
server sends none; with the default, paid calls on Base answer 503. `https://facilitator.payai.network` is one: a real
0.002 USDC chat call settled through it on 2026-12-23. To be paid at your own wallet, set `WALLET_ADDRESS`; the server
never needs the private key. The SEO audit, scrape and content endpoints work on their own; chat and image generation also need Ollama (`OLLAMA_URL`) and
ComfyUI (`COMFYUI_URL`).

## Stack

- FastAPI + x402 middleware
- Ollama (local LLM, $0/call)
- ComfyUI + Flux Schnell (local image gen, $0/image)
- SQLite request logging
- Base L2 wallet for USDC settlement
