# Wingman MCP Server — AI Services via x402

Pay-per-call AI services on Base L2 (USDC). No accounts, no subscriptions — agents pay automatically via x402 protocol.
This repo is the self-hosted server: a FastAPI app with five paid `/api/*` routes behind an x402 v2 payment gate.

| Service | Price | Description |
|---------|-------|-------------|
| Image Generation | $0.10 | Flux Schnell via ComfyUI — fast, high quality |
| LLM Chat | $0.002 | Ollama llama3.1 — cheap, fast, private |
| Web Scraping | $0.03 | Structured data extraction from any URL |
| SEO Audit | $0.05 | Full technical SEO analysis, 0-100 score |
| Content Generation | $0.01 | Blog posts, captions, scripts, calendars |

**Status, 2026-12-24:** works on the testnet by default; all automated checks pass, with the facilitator, model and
image services replaced by stand-ins. Chat and content need Ollama or LiteLLM, image generation needs ComfyUI.
Example calls, every error code, limits and how to take real USDC: [docs/usage.md](docs/usage.md).

**Hosted, nothing to install:** `POST https://agent.wingmanprotocol.com/v1/web_read`, $0.002 per call with x402, no
account or API key. [How to pay and connect](docs/usage.md#pay-per-call-with-x402-no-account-no-api-key).

## Run

```bash
git clone https://github.com/RIPRODUCTIONS/wingman-mcp-server mcp_server   # the folder name matters
pip install -r mcp_server/requirements.txt                                 # Python 3.12
REQUIRE_PAYMENT=false python -m uvicorn mcp_server.server:app --port 8402  # free calls, testnet only
curl http://localhost:8402/health
```

## Check

One command, from the repo folder. No wallet, network or secret needed; CI runs the same one.

```bash
python -m unittest discover -s tests
```

## Deploy

[![Deploy on Hostinger](https://assets.hostinger.com/vps/deploy.svg)](https://www.hostinger.com/docker-hosting?compose_url=https://raw.githubusercontent.com/RIPRODUCTIONS/wingman-mcp-server/main/docker-compose.yml&REFERRALCODE=UAHRIPPLEEOX)

```bash
curl -O https://raw.githubusercontent.com/RIPRODUCTIONS/wingman-mcp-server/main/docker-compose.yml
docker compose up -d --build     # builds the main branch from GitHub; run it again to update
```

It starts on the testnet with payments off: every `/api/*` call is free.

**Switch payments on:** put `REQUIRE_PAYMENT=true` in a file `.env` next to `docker-compose.yml` and run
`docker compose up -d`. Try it on the testnet first, then [take real USDC](docs/usage.md#taking-real-usdc).

Already running a copy? [CHANGELOG.md](CHANGELOG.md) says what changes for you.

The `wingman-data` volume holds the receiving wallet and the request log. Back it up; `docker compose down -v` deletes it.

**Take back:** in `docker-compose.yml` change `#main` at the end of `build:` to the last good commit id, then
`docker compose up -d --build`. The volume is kept.

## Settings

Names only; [.env.example](.env.example) and [config.py](config.py) explain them. `NETWORK`, `REQUIRE_PAYMENT`,
`WALLET_ADDRESS`, `FACILITATOR_URL`, `OLLAMA_URL`, `LITELLM_URL`, `COMFYUI_URL`, `DEFAULT_LLM_MODEL`, `PORT`, `DB_PATH`,
`WALLET_KEY_FILE`, `WALLET_PRIVATE_KEY` (never needed).

## License

Apache-2.0
