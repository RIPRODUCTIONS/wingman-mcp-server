# Changelog

## 2026-12-25

### Payments off, and only for your own machine

**`docker-compose.yml` and `.env.example` now start with payments off, and the port is open to this machine only.** Before,
they started with payments on, on the testnet, and the port was open to everyone. To open it to others on purpose, first set
`REQUIRE_PAYMENT=true`, then `BIND_ADDRESS=0.0.0.0`; with payments off, anyone who reaches the port uses your Ollama and
ComfyUI for free.

| How you run it | What changes |
|---|---|
| With the `docker-compose.yml` you already have | Nothing about payments or the port, also after `docker compose up -d --build` |
| You download or pull the new `docker-compose.yml` | Other machines can no longer reach it. To keep it open, put `BIND_ADDRESS=0.0.0.0` in `.env` next to it first |
| The same, and `REQUIRE_PAYMENT` is not set, testnet | Calls also become free. To keep payments on, put `REQUIRE_PAYMENT=true` in `.env` first |
| The same with `NETWORK=base` | The server refuses to start and says why, until `REQUIRE_PAYMENT=true` is set. It never serves free calls there |
| Without Docker | Nothing: a server started without `REQUIRE_PAYMENT` still has payments on |

The server now says at every start whether payments are on or off; off is logged as a warning.

### Limits on calls

These apply to every copy as soon as it runs the new code, with payments on or off:

- **Chat models:** a chat call may name only `DEFAULT_LLM_MODEL` and the models in `CHAT_MODELS`. Before, it could name any
  model. If your callers use others, set `CHAT_MODELS=first,second`; with Docker this needs the new `docker-compose.yml`.
- **Calls at once:** 8 in total and 4 from one address; more get a 429. Settings: `MAX_CALLS`, `MAX_CALLS_PER_CALLER`.
- **Size:** `messages` of a chat up to 32,000 characters (`MAX_CHAT_CHARACTERS`); more gets a 413.
- **Slow requests:** a request that takes more than 20 seconds to arrive gets a 408.
- **Images:** an image given up after 120 seconds is taken out of ComfyUI's queue, unless ComfyUI has already begun it.

All limits: [docs/usage.md](docs/usage.md#limits-on-calls).
