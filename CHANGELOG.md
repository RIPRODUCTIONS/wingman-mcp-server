# Changelog

## 2026-12-25

**`docker-compose.yml` and `.env.example` now start with payments off.** Before, they started with payments on, on the
testnet.

| How you run it | What changes |
|---|---|
| With the `docker-compose.yml` you already have | Nothing, also after `docker compose up -d --build` |
| With `REQUIRE_PAYMENT` set, in `.env` or the environment | Nothing |
| You download or pull the new `docker-compose.yml`, `REQUIRE_PAYMENT` is not set, testnet | Calls become free. To keep payments on, put `REQUIRE_PAYMENT=true` in `.env` next to it first |
| The same with `NETWORK=base` | The server refuses to start and says why, until `REQUIRE_PAYMENT=true` is set. It never serves free calls there |
| Without Docker | Nothing: a server started without `REQUIRE_PAYMENT` still has payments on |

The server now says at every start whether payments are on or off; off is logged as a warning.
