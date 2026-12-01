"""Testes de integracao da API com Mongo/Redis simulados em memoria."""
from contextlib import asynccontextmanager

import fakeredis.aioredis
import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from app import cache, db
from app.main import app

H = {"x-api-key": "k"}


@pytest.fixture
def client(monkeypatch):
    @asynccontextmanager
    async def no_lifespan(_):
        mdb = AsyncMongoMockClient()["tracking"]
        monkeypatch.setattr(db, "_db", mdb)
        await db.ensure_indexes(mdb)  # os mesmos indices de producao
        monkeypatch.setattr(cache, "_r", fakeredis.aioredis.FakeRedis(decode_responses=True))
        yield

    monkeypatch.setenv("API_KEY", "k")
    monkeypatch.setattr(app.router, "lifespan_context", no_lifespan)
    with TestClient(app) as c:
        yield c


def new_delivery(c, customer="c1", code=None):
    body = {
        "customerId": customer, "customerName": "Maria", "carrier": "Loggi",
        "destination": {"address": "Rua A, 10", "city": "Palmas", "state": "TO"},
    }
    if code:
        body["trackingCode"] = code
    r = c.post("/deliveries", json=body, headers=H)
    assert r.status_code == 201
    return r.json()["trackingCode"]


def test_write_requires_key(client):
    r = client.post("/deliveries", json={})
    assert r.status_code == 401


def test_create_and_get(client):
    code = new_delivery(client)
    d = client.get(f"/deliveries/{code}").json()
    assert d["status"] == "CREATED" and d["eventCount"] == 0 and d["lastEvent"] is None
    assert client.get("/deliveries/NAOEXISTE").status_code == 404


def test_duplicate_code_conflict(client):
    new_delivery(client, code="BR12345")
    r = client.post("/deliveries", headers=H, json={
        "trackingCode": "BR12345", "customerId": "c", "customerName": "n", "carrier": "x",
        "destination": {"address": "a", "city": "b", "state": "c"}})
    assert r.status_code == 409


def test_events_update_state_and_out_of_order(client):
    code = new_delivery(client)
    post = lambda **b: client.post(f"/deliveries/{code}/events", json=b, headers=H)
    assert post(status="IN_TRANSIT", occurredAt="2026-01-02T10:00:00Z").status_code == 201
    # evento ATRASADO (mais antigo) nao pode sobrescrever a situacao atual
    post(status="CREATED", occurredAt="2026-01-01T10:00:00Z", description="antigo")
    s = client.get(f"/deliveries/{code}/status").json()
    assert s["status"] == "IN_TRANSIT"
    d = client.get(f"/deliveries/{code}").json()
    assert d["eventCount"] == 2
    evs = client.get(f"/deliveries/{code}/events?limit=10").json()
    assert [e["status"] for e in evs] == ["IN_TRANSIT", "CREATED"]  # mais recente primeiro


def test_event_idempotency(client):
    code = new_delivery(client)
    body = {"eventId": "abc", "status": "IN_TRANSIT"}
    r1 = client.post(f"/deliveries/{code}/events", json=body, headers=H)
    r2 = client.post(f"/deliveries/{code}/events", json=body, headers=H)
    assert r1.status_code == 201 and r2.status_code == 200 and r2.json()["duplicate"]
    assert client.get(f"/deliveries/{code}").json()["eventCount"] == 1


def test_event_on_missing_delivery(client):
    r = client.post("/deliveries/NADA123/events", json={"status": "DELIVERED"}, headers=H)
    assert r.status_code == 404


def test_invalid_status_rejected(client):
    code = new_delivery(client)
    r = client.post(f"/deliveries/{code}/events", json={"status": "VOANDO"}, headers=H)
    assert r.status_code == 422


def test_list_by_status_and_customer_with_cursor(client):
    codes = [new_delivery(client, customer="cliente-x") for _ in range(3)]
    new_delivery(client, customer="outro")
    for c in codes:
        client.post(f"/deliveries/{c}/events", json={"status": "IN_TRANSIT"}, headers=H)

    p1 = client.get("/customers/cliente-x/deliveries?limit=2").json()
    assert len(p1["items"]) == 2 and p1["nextCursor"]
    p2 = client.get("/customers/cliente-x/deliveries", params={"limit": 2, "cursor": p1["nextCursor"]}).json()
    got = [i["trackingCode"] for i in p1["items"] + p2["items"]]
    assert sorted(got) == sorted(codes)  # sem repetir e sem pular

    by_status = client.get("/deliveries?status=IN_TRANSIT&limit=10").json()["items"]
    assert {i["trackingCode"] for i in by_status} == set(codes)
    assert client.get("/deliveries?cursor=lixo").status_code == 400


def test_recent_comes_from_redis(client):
    a, b = new_delivery(client), new_delivery(client)
    client.post(f"/deliveries/{a}/events", json={"status": "IN_TRANSIT"}, headers=H)
    r = client.get("/deliveries/recent?limit=2").json()
    assert r["source"] == "redis"
    assert [i["trackingCode"] for i in r["items"]][0] == a  # a foi atualizada por ultimo


def test_works_without_redis(client, monkeypatch):
    code = new_delivery(client)
    monkeypatch.setattr(cache, "_r", None)  # Redis fora do ar
    assert client.get(f"/deliveries/{code}/status").status_code == 200
    r = client.get("/deliveries/recent?limit=1").json()
    assert r["source"] == "mongodb"
