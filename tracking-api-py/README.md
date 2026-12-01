# Tracking API — FastAPI + MongoDB + Redis

API de rastreamento de entregas. O foco é a **modelagem de persistência**:
leia `docs/MODELAGEM.md` (collections, índices, Redis, justificativas).

## Subir tudo com Docker (API + MongoDB + Redis)
    docker compose up --build
    # API:   http://localhost:3000        Docs interativas: http://localhost:3000/docs
    # Mongo: mongodb://localhost:27017/tracking  (MongoDB Compass)
    # Chave de escrita padrao: dev-key  (troque com API_KEY=... docker compose up)

## Rodar os testes (Mongo/Redis simulados em memoria)
    pip install -r requirements-dev.txt
    pytest

## Rodar sem Docker (usando Atlas/Upstash)
    pip install -r requirements.txt
    cp .env.example .env     # preencha MONGODB_URI e REDIS_URL
    set -a; source .env; set +a
    uvicorn app.main:app --reload --port 3000

## Requisitos do case -> endpoints
| Requisito | Endpoint |
|---|---|
| Cadastrar entrega | `POST /deliveries` |
| Registrar evento | `POST /deliveries/{code}/events` |
| Consultar entrega | `GET /deliveries/{code}` |
| Ultimos eventos | `GET /deliveries/{code}/events?limit=20` |
| Listar por situacao | `GET /deliveries?status=IN_TRANSIT&limit=20&cursor=...` |
| Entregas de um cliente | `GET /customers/{customerId}/deliveries` |
| Atualizadas recentemente | `GET /deliveries/recent?limit=20` |
| Situacao atual (baixa latencia) | `GET /deliveries/{code}/status` |

Rotas de escrita (POST) exigem o header `x-api-key`.

## Exemplo
    curl -X POST localhost:3000/deliveries -H "x-api-key: dev-key" -H "content-type: application/json" \
      -d '{"customerId":"c1","customerName":"Maria","carrier":"Loggi","destination":{"address":"Rua A, 10","city":"Palmas","state":"TO"}}'

    curl -X POST localhost:3000/deliveries/<CODIGO>/events -H "x-api-key: dev-key" -H "content-type: application/json" \
      -d '{"eventId":"evt-1","status":"IN_TRANSIT","description":"Saiu do CD","location":"Goiania-GO"}'
