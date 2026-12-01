"""Redis = camada de leitura rapida. O MongoDB e a fonte da verdade.

Toda funcao aqui e "segura": se o Redis cair ou nao estiver configurado,
devolve None e o sistema cai para o MongoDB.

Chaves:
  delivery:{code}     -> JSON do estado atual          (TTL 7 dias)
  events:{code}       -> ZSET dos ultimos 50 eventos   (score = occurredAt)
  deliveries:recent   -> ZSET dos codigos atualizados  (score = updatedAt)
"""
import functools
import json
import logging
import os
from datetime import datetime

import redis.asyncio as aioredis

log = logging.getLogger("cache")

TTL = 60 * 60 * 24 * 7
MAX_EVENTS = 50
MAX_RECENT = 1000

_url = os.environ.get("REDIS_URL")
_r = (
    aioredis.from_url(_url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2)
    if _url
    else None
)
enabled = _r is not None


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def safe(fn):
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        if _r is None:
            return None
        try:
            return await fn(*args, **kwargs)
        except Exception as e:  # Redis fora do ar nao pode derrubar a API
            log.warning("redis: %s", e)
            return None

    return wrapper


@safe
async def set_state(d: dict):
    async with _r.pipeline(transaction=True) as p:
        p.set(f"delivery:{d['trackingCode']}", json.dumps(d), ex=TTL)
        p.zadd("deliveries:recent", {d["trackingCode"]: _ts(d["updatedAt"])})
        p.zremrangebyrank("deliveries:recent", 0, -(MAX_RECENT + 1))
        await p.execute()


@safe
async def get_state(code: str):
    raw = await _r.get(f"delivery:{code}")
    return json.loads(raw) if raw else None


@safe
async def invalidate(code: str):
    await _r.delete(f"delivery:{code}")


@safe
async def push_event(code: str, ev: dict):
    key = f"events:{code}"
    async with _r.pipeline(transaction=True) as p:
        p.zadd(key, {json.dumps(ev): _ts(ev["occurredAt"])})
        p.zremrangebyrank(key, 0, -(MAX_EVENTS + 1))
        p.expire(key, TTL)
        await p.execute()


@safe
async def get_events(code: str, limit: int):
    if limit > MAX_EVENTS:
        return None
    rows = await _r.zrevrange(f"events:{code}", 0, limit - 1)
    return [json.loads(x) for x in rows]


@safe
async def get_recent(limit: int):
    codes = await _r.zrevrange("deliveries:recent", 0, limit - 1)
    if len(codes) < limit:
        return None  # cache incompleto -> usa o Mongo
    raws = await _r.mget([f"delivery:{c}" for c in codes])
    if any(x is None for x in raws):
        return None  # algum expirou -> usa o Mongo
    return [json.loads(x) for x in raws]
