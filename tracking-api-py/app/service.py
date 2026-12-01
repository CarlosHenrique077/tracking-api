"""Regras de negocio: Mongo (fonte da verdade) + Redis (velocidade)."""
import secrets
from datetime import datetime, timezone

from bson import ObjectId
from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from . import cache
from .db import get_db
from .models import DeliveryIn, EventIn


def utcnow() -> datetime:
    # Mongo guarda milissegundos: truncamos aqui para o valor devolvido na
    # criacao ser identico ao que sera lido do banco depois.
    n = datetime.now(timezone.utc)
    return n.replace(microsecond=(n.microsecond // 1000) * 1000)


def aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt):
    return dt.isoformat() if dt else None


def to_delivery(d: dict) -> dict:
    """Documento do Mongo -> JSON (mesmo formato vindo do Redis)."""
    last = d.get("lastEvent")
    return {
        "trackingCode": d["trackingCode"],
        "customerId": d["customerId"],
        "customerName": d["customerName"],
        "destination": d["destination"],
        "carrier": d["carrier"],
        "status": d["status"],
        "lastEvent": {**last, "occurredAt": iso(last["occurredAt"])} if last else None,
        "eventCount": d["eventCount"],
        "createdAt": iso(d["createdAt"]),
        "updatedAt": iso(d["updatedAt"]),
    }


def to_event(e: dict) -> dict:
    out = {
        "id": str(e["_id"]),
        "trackingCode": e["trackingCode"],
        "status": e["status"],
        "description": e.get("description"),
        "location": e.get("location"),
        "occurredAt": iso(e["occurredAt"]),
    }
    if e.get("eventId"):
        out["eventId"] = e["eventId"]
    return out


# ---------- escrita ----------

async def create_delivery(data: DeliveryIn) -> dict:
    code = data.trackingCode or "BR" + secrets.token_hex(5).upper()
    now = utcnow()
    doc = {
        **data.model_dump(exclude={"trackingCode"}),
        "trackingCode": code,
        "status": "CREATED",
        "lastEvent": None,
        "eventCount": 0,
        "createdAt": now,
        "updatedAt": now,
    }
    try:
        await get_db().deliveries.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(409, "trackingCode ja existe")
    dto = to_delivery(doc)
    await cache.set_state(dto)
    return dto


async def add_event(code: str, data: EventIn) -> dict:
    db = get_db()
    # Existe? (projecao so do trackingCode -> resolvido pelo indice unico)
    if not await db.deliveries.find_one({"trackingCode": code}, {"trackingCode": 1}):
        raise HTTPException(404, "Entrega nao encontrada")

    occurred = aware(data.occurredAt) if data.occurredAt else utcnow()
    ev = {
        "trackingCode": code,  # referencia a entrega (chave natural, indexada)
        "status": data.status,
        "description": data.description,
        "location": data.location,
        "occurredAt": occurred,
        "createdAt": utcnow(),
    }
    if data.eventId:
        ev["eventId"] = data.eventId

    try:
        await db.tracking_events.insert_one(ev)
    except DuplicateKeyError:
        # Reenvio do mesmo eventId: idempotente, devolve o evento ja gravado.
        existing = await db.tracking_events.find_one({"trackingCode": code, "eventId": data.eventId})
        return {"event": to_event(existing), "delivery": None, "duplicate": True}

    # Estado atual (snapshot) so muda se este for o evento mais recente.
    # Evento atrasado (fora de ordem) entra no historico, mas nao "volta no tempo".
    last = {"description": data.description, "location": data.location, "occurredAt": occurred}
    updated = await db.deliveries.find_one_and_update(
        {
            "trackingCode": code,
            "$or": [{"lastEvent": None}, {"lastEvent.occurredAt": {"$lte": occurred}}],
        },
        {
            "$set": {"status": data.status, "lastEvent": last, "updatedAt": utcnow()},
            "$inc": {"eventCount": 1},
        },
        return_document=ReturnDocument.AFTER,
    )

    event_dto = to_event(ev)
    await cache.push_event(code, event_dto)

    if updated:
        dto = to_delivery(updated)
        await cache.set_state(dto)
        return {"event": event_dto, "delivery": dto, "duplicate": False}

    await db.deliveries.update_one({"trackingCode": code}, {"$inc": {"eventCount": 1}})
    await cache.invalidate(code)
    return {"event": event_dto, "delivery": None, "duplicate": False}


# ---------- leitura ----------

async def get_delivery(code: str) -> dict:
    """Cache-aside: tenta Redis; senao Mongo e repovoa o cache."""
    cached = await cache.get_state(code)
    if cached:
        return cached
    doc = await get_db().deliveries.find_one({"trackingCode": code})
    if not doc:
        raise HTTPException(404, "Entrega nao encontrada")
    dto = to_delivery(doc)
    await cache.set_state(dto)
    return dto


async def get_status(code: str) -> dict:
    d = await get_delivery(code)
    return {
        "trackingCode": d["trackingCode"],
        "status": d["status"],
        "lastEvent": d["lastEvent"],
        "updatedAt": d["updatedAt"],
    }


async def get_latest_events(code: str, limit: int) -> list[dict]:
    cached = await cache.get_events(code, limit)
    # Cache com "limit" itens esta completo. Com menos, pode ser entrega
    # pequena OU cache frio: o Mongo (indexado) resolve os dois casos.
    if cached is not None and len(cached) == limit:
        return cached
    rows = (
        await get_db()
        .tracking_events.find({"trackingCode": code})
        .sort("occurredAt", -1)
        .limit(limit)
        .to_list(limit)
    )
    return [to_event(r) for r in rows]


def parse_cursor(cursor: str) -> tuple[datetime, ObjectId]:
    try:
        ts, oid = cursor.rsplit("|", 1)
        return aware(datetime.fromisoformat(ts)), ObjectId(oid)
    except Exception:
        raise HTTPException(400, "cursor invalido")


async def list_deliveries(filt: dict, limit: int, cursor: str | None) -> dict:
    """Paginacao por cursor (updatedAt, _id): custo constante em qualquer pagina
    e sem pular registros quando varios tem o mesmo updatedAt."""
    query = dict(filt)
    if cursor:
        ts, oid = parse_cursor(cursor)
        query["$or"] = [
            {"updatedAt": {"$lt": ts}},
            {"updatedAt": ts, "_id": {"$lt": oid}},
        ]
    rows = (
        await get_db()
        .deliveries.find(query)
        .sort([("updatedAt", -1), ("_id", -1)])
        .limit(limit)
        .to_list(limit)
    )
    items = [to_delivery(r) for r in rows]
    next_cursor = f"{iso(rows[-1]['updatedAt'])}|{rows[-1]['_id']}" if len(rows) == limit else None
    return {"items": items, "nextCursor": next_cursor}


async def get_recent(limit: int) -> dict:
    cached = await cache.get_recent(limit)
    if cached is not None:
        return {"items": cached, "source": "redis"}
    res = await list_deliveries({}, limit, None)
    return {"items": res["items"], "source": "mongodb"}
