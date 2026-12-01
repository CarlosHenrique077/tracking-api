import hmac
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response

from . import cache, db, service
from .models import DeliveryIn, EventIn, Status


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await db.connect()
    yield
    await db.disconnect()


app = FastAPI(title="Tracking API", version="1.0.0", lifespan=lifespan)


def require_key(x_api_key: str | None = Header(default=None)):
    """Chave simples nas rotas de escrita (POST)."""
    expected = os.environ.get("API_KEY")
    if not expected:
        return
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(401, "API key invalida")


@app.get("/health")
async def health():
    try:
        await db.get_db().command("ping")
        mongo = True
    except Exception:
        mongo = False
    return {"ok": True, "mongo": mongo, "redis": cache.enabled}


@app.post("/deliveries", status_code=201, dependencies=[Depends(require_key)])
async def create_delivery(body: DeliveryIn):
    """Cadastrar uma entrega."""
    return await service.create_delivery(body)


# IMPORTANTE: /recent vem antes de /{code}, senao "recent" viraria um codigo
@app.get("/deliveries/recent")
async def recent(limit: int = Query(20, ge=1, le=100)):
    """Entregas atualizadas recentemente (Redis ZSET; fallback Mongo)."""
    return await service.get_recent(limit)


@app.get("/deliveries")
async def list_by_status(
    status: Status | None = None,
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = None,
):
    """Listar entregas por situacao (mais recentes primeiro, paginado por cursor)."""
    return await service.list_deliveries({"status": status} if status else {}, limit, cursor)


@app.get("/deliveries/{code}")
async def get_delivery(code: str):
    """Consultar uma entrega (estado atual; Redis primeiro)."""
    return await service.get_delivery(code)


@app.get("/deliveries/{code}/status")
async def get_status(code: str):
    """Situacao atual, em baixa latencia (Redis primeiro)."""
    return await service.get_status(code)


@app.post("/deliveries/{code}/events", status_code=201, dependencies=[Depends(require_key)])
async def add_event(code: str, body: EventIn, response: Response):
    """Registrar evento. Com eventId repetido responde 200 (idempotente)."""
    result = await service.add_event(code, body)
    if result.get("duplicate"):
        response.status_code = 200
    return result


@app.get("/deliveries/{code}/events")
async def latest_events(code: str, limit: int = Query(20, ge=1, le=200)):
    """Ultimos eventos da entrega (Redis ZSET dos ultimos 50; fallback Mongo)."""
    return await service.get_latest_events(code, limit)


@app.get("/customers/{customer_id}/deliveries")
async def by_customer(
    customer_id: str,
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = None,
):
    """Entregas de um cliente (mais recentes primeiro, paginado por cursor)."""
    return await service.list_deliveries({"customerId": customer_id}, limit, cursor)
