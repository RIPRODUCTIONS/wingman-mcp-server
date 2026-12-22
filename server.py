"""
x402 MCP Server — AI compute services for USDC on Base L2.

Endpoints (all POST, require payment unless REQUIRE_PAYMENT=false on the testnet):
  /api/generate-image    $0.10 — Flux Schnell via ComfyUI
  /api/chat              $0.002 — LLM via Ollama/LiteLLM
  /api/scrape            $0.03  — web scraping + extraction
  /api/seo-audit         $0.05  — SEO analysis
  /api/generate-content  $0.01  — content generation

Free endpoints:
  GET /health
  GET /.well-known/x402
  GET /stats

Run:
  uvicorn mcp_server.server:app --port 8402 --host 0.0.0.0
"""
import base64
import logging
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import config
from . import db
from .payments import PAID_ROUTES, PaymentGate, network_id, paid_path, payer_and_amount
from .wallet import load_address
from .services import image_gen, llm as llm_service, scraper, seo, content as content_service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("mcp_server")


# ---------------------------------------------------------------------------
# Lifespan: init DB and wallet on startup
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    address = load_address()
    config.WALLET_ADDRESS = address
    log.info("=== x402 MCP Server ===")
    log.info("Wallet:        %s", address)
    log.info("Network:       %s", config.NETWORK)
    log.info("Payment gate:  %s", config.REQUIRE_PAYMENT)
    log.info("Facilitator:   %s", config.FACILITATOR_URL)
    for svc, price in config.PRICES.items():
        log.info("  %-20s %s", svc, price)
    yield


app = FastAPI(
    title="x402 MCP Server",
    description="AI compute services — pay per call in USDC on Base L2",
    version="1.0.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Payment gate
# ---------------------------------------------------------------------------

@app.middleware("http")
async def payment_router(request: Request, call_next):
    """Send paid routes through the x402 gate."""
    path = paid_path(request)
    if not config.REQUIRE_PAYMENT or path is None:
        return await call_next(request)

    # Built once, on the first paid call: the wallet address is loaded at startup.
    gate = getattr(app.state, "payment_gate", None)
    if gate is None:
        config.WALLET_ADDRESS = config.WALLET_ADDRESS or load_address()
        gate = app.state.payment_gate = PaymentGate(pay_to=config.WALLET_ADDRESS)
    return await gate(path, request, call_next)


# Added after the gate so it wraps it: a browser can then read the 402 and its headers.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["PAYMENT-REQUIRED", "PAYMENT-RESPONSE", "Retry-After"],
)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    """FastAPI's 422, plus one line saying what to change and a body that works."""
    problems = "; ".join(
        f"{'.'.join(str(part) for part in e['loc'][1:]) or 'body'}: {e['msg']}" for e in exc.errors()
    )
    body = {
        "error": f"Invalid request. {problems}",
        "error_code": "invalid_request",
        "detail": jsonable_encoder(exc.errors()),
    }
    path = paid_path(request)
    if path:
        body["example_body"] = PAID_ROUTES[path].example
    return JSONResponse(body, status_code=422)


# ---------------------------------------------------------------------------
# Request/Response models
# ---------------------------------------------------------------------------

class ImageGenRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=2000)
    width:  int = Field(default=1024, ge=64,  le=2048)
    height: int = Field(default=1024, ge=64,  le=2048)
    steps:  int = Field(default=4,    ge=1,   le=8)


class ChatRequest(BaseModel):
    messages:   list[dict] = Field(..., min_length=1)
    model:      Optional[str] = None
    max_tokens: int = Field(default=1024, ge=1, le=4096)


class ScrapeRequest(BaseModel):
    url:            str = Field(..., min_length=7)
    extract_fields: Optional[list[str]] = None


class SEOAuditRequest(BaseModel):
    url: str = Field(..., min_length=7)


class ContentRequest(BaseModel):
    type:               str = Field(..., description="blog_post | social_caption | script | email | product_description")
    topic:              str = Field(..., min_length=1, max_length=500)
    length:             str = Field(default="medium", description="short | medium | long")
    extra_instructions: str = Field(default="", max_length=500)


# ---------------------------------------------------------------------------
# Free endpoints
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    return {
        "status": "ok",
        "network": config.NETWORK,
        "require_payment": config.REQUIRE_PAYMENT,
        "wallet": config.WALLET_ADDRESS,
    }


@app.get("/.well-known/x402")
async def x402_discovery(request: Request):
    """x402 discovery endpoint — lists all paid routes and their prices."""
    base_url = str(request.base_url).rstrip("/")
    intel_url = "http://localhost:8403"

    # Intel API routes (served on :8403, listed here for unified discovery)
    intel_routes = {
        "/api/intel/company":  ("intel_company",  "$1.00", "Competitive intelligence report — jobs, patents, SEC, GitHub, news synthesized by AI"),
        "/api/intel/trending": ("intel_trending", "$0.50", "Top 10 most-requested companies this week"),
    }

    routes = []
    for path, route in PAID_ROUTES.items():
        routes.append({
            "path":         path,
            "method":       "POST",
            "service":      route.service,
            "price":        config.PRICES[route.service],
            "network":      config.NETWORK,
            "description":  route.description,
            "resource":     f"{base_url}{path}",
            "example_body": route.example,
        })

    for path, (svc, price, desc) in intel_routes.items():
        method = "POST" if path == "/api/intel/company" else "GET"
        routes.append({
            "path":        path,
            "method":      method,
            "service":     svc,
            "price":       price,
            "network":     config.NETWORK,
            "description": desc,
            "resource":    f"{intel_url}{path}",
        })

    return {
        "x402_version": 2,
        "pay_to":        config.WALLET_ADDRESS,
        "network":       config.NETWORK,
        "network_caip2": network_id(),
        "routes":        routes,
    }


@app.get("/stats")
async def stats():
    """Revenue and usage statistics."""
    return db.get_stats()


# ---------------------------------------------------------------------------
# Paid endpoints
# ---------------------------------------------------------------------------

@app.post("/api/generate-image")
async def api_generate_image(body: ImageGenRequest, request: Request):
    t0 = time.monotonic()
    payer, amount_usd = payer_and_amount(request)

    try:
        png_bytes = await image_gen.generate_image(
            prompt=body.prompt,
            width=body.width,
            height=body.height,
            steps=body.steps,
        )
    except RuntimeError as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("image_gen", 503, payer, amount_usd, ms, str(e))
        return JSONResponse({"error": str(e), "service": "ComfyUI"}, status_code=503)
    except Exception as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("image_gen", 500, payer, amount_usd, ms, str(e))
        log.exception("image_gen unexpected error")
        return JSONResponse({"error": "Internal error"}, status_code=500)

    ms = int((time.monotonic() - t0) * 1000)
    db.log_request("image_gen", 200, payer, amount_usd, ms)

    encoded = base64.b64encode(png_bytes).decode()
    return JSONResponse({
        "image_base64": encoded,
        "content_type": "image/png",
        "width":        body.width,
        "height":       body.height,
        "prompt":       body.prompt,
        "duration_ms":  ms,
    })


@app.post("/api/chat")
async def api_chat(body: ChatRequest, request: Request):
    t0 = time.monotonic()
    payer, amount_usd = payer_and_amount(request)

    try:
        result = await llm_service.chat(
            messages=body.messages,
            model=body.model,
            max_tokens=body.max_tokens,
        )
    except RuntimeError as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("chat", 503, payer, amount_usd, ms, str(e))
        return JSONResponse({"error": str(e), "service": "Ollama/LiteLLM"}, status_code=503)
    except Exception as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("chat", 500, payer, amount_usd, ms, str(e))
        log.exception("chat unexpected error")
        return JSONResponse({"error": "Internal error"}, status_code=500)

    ms = int((time.monotonic() - t0) * 1000)
    db.log_request("chat", 200, payer, amount_usd, ms)
    result["duration_ms"] = ms
    return JSONResponse(result)


@app.post("/api/scrape")
async def api_scrape(body: ScrapeRequest, request: Request):
    t0 = time.monotonic()
    payer, amount_usd = payer_and_amount(request)

    try:
        result = await scraper.scrape(
            url=body.url,
            extract_fields=body.extract_fields,
        )
    except ValueError as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("scrape", 400, payer, amount_usd, ms, str(e))
        return JSONResponse({"error": str(e)}, status_code=400)
    except RuntimeError as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("scrape", 503, payer, amount_usd, ms, str(e))
        return JSONResponse({"error": str(e)}, status_code=503)
    except Exception as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("scrape", 500, payer, amount_usd, ms, str(e))
        log.exception("scrape unexpected error")
        return JSONResponse({"error": "Internal error"}, status_code=500)

    ms = int((time.monotonic() - t0) * 1000)
    db.log_request("scrape", 200, payer, amount_usd, ms)
    result["duration_ms"] = ms
    return JSONResponse(result)


@app.post("/api/seo-audit")
async def api_seo_audit(body: SEOAuditRequest, request: Request):
    t0 = time.monotonic()
    payer, amount_usd = payer_and_amount(request)

    try:
        result = await seo.audit(url=body.url)
    except ValueError as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("seo_audit", 400, payer, amount_usd, ms, str(e))
        return JSONResponse({"error": str(e)}, status_code=400)
    except RuntimeError as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("seo_audit", 503, payer, amount_usd, ms, str(e))
        return JSONResponse({"error": str(e)}, status_code=503)
    except Exception as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("seo_audit", 500, payer, amount_usd, ms, str(e))
        log.exception("seo_audit unexpected error")
        return JSONResponse({"error": "Internal error"}, status_code=500)

    ms = int((time.monotonic() - t0) * 1000)
    db.log_request("seo_audit", 200, payer, amount_usd, ms)
    result["duration_ms"] = ms
    return JSONResponse(result)


@app.post("/api/generate-content")
async def api_generate_content(body: ContentRequest, request: Request):
    t0 = time.monotonic()
    payer, amount_usd = payer_and_amount(request)

    try:
        result = await content_service.generate(
            content_type=body.type,
            topic=body.topic,
            length=body.length,
            extra_instructions=body.extra_instructions,
        )
    except ValueError as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("content_gen", 400, payer, amount_usd, ms, str(e))
        return JSONResponse({"error": str(e)}, status_code=400)
    except RuntimeError as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("content_gen", 503, payer, amount_usd, ms, str(e))
        return JSONResponse({"error": str(e), "service": "Ollama/LiteLLM"}, status_code=503)
    except Exception as e:
        ms = int((time.monotonic() - t0) * 1000)
        db.log_request("content_gen", 500, payer, amount_usd, ms, str(e))
        log.exception("content_gen unexpected error")
        return JSONResponse({"error": "Internal error"}, status_code=500)

    ms = int((time.monotonic() - t0) * 1000)
    db.log_request("content_gen", 200, payer, amount_usd, ms)
    result["duration_ms"] = ms
    return JSONResponse(result)
