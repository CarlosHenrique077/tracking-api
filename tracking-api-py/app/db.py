"""Conexao com o MongoDB e criacao dos indices (ver docs/MODELAGEM.md)."""
import os

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

_client: AsyncIOMotorClient | None = None
_db: AsyncIOMotorDatabase | None = None


def get_db() -> AsyncIOMotorDatabase:
    assert _db is not None, "Banco nao conectado"
    return _db


async def ensure_indexes(db: AsyncIOMotorDatabase) -> None:
    """Cada indice existe para UMA consulta do case. Nenhum indice sobrando.

    Os indices de listagem terminam em _id:-1 como desempate: muitas entregas
    podem ter o mesmo updatedAt, e sem desempate a paginacao por cursor
    pularia registros.
    """
    d, e = db.deliveries, db.tracking_events
    await d.create_index("trackingCode", unique=True)                          # consulta pontual
    await d.create_index([("customerId", 1), ("updatedAt", -1), ("_id", -1)])  # por cliente
    await d.create_index([("status", 1), ("updatedAt", -1), ("_id", -1)])      # por situacao
    await d.create_index([("updatedAt", -1), ("_id", -1)])                     # recentes (fallback)
    await e.create_index([("trackingCode", 1), ("occurredAt", -1)])            # ultimos eventos
    await e.create_index(                                                      # idempotencia
        [("trackingCode", 1), ("eventId", 1)],
        unique=True,
        partialFilterExpression={"eventId": {"$type": "string"}},
    )


async def connect() -> None:
    global _client, _db
    uri = os.environ.get("MONGODB_URI")
    if not uri:
        raise RuntimeError("Defina MONGODB_URI")
    # tz_aware=True: datas voltam do Mongo com fuso UTC
    _client = AsyncIOMotorClient(uri, maxPoolSize=10, tz_aware=True)
    _db = _client.get_default_database(default="tracking")
    await ensure_indexes(_db)


async def disconnect() -> None:
    if _client:
        _client.close()
