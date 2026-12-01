# Decisões de persistência

Ponto de partida: **padrões de acesso**, não a forma dos dados.

## 1. Padrões de acesso

| # | Consulta | Frequência | Como é atendida |
|---|---|---|---|
| 1 | Situação atual de uma entrega | Muito alta | Redis `delivery:{code}` → fallback Mongo (índice único) |
| 2 | Últimos eventos de uma entrega | Muito alta | Redis `events:{code}` (ZSET) → fallback Mongo (índice composto) |
| 3 | Entregas de um cliente | Alta | Mongo, índice `{customerId, updatedAt, _id}` |
| 4 | Entregas por situação | Alta | Mongo, índice `{status, updatedAt, _id}` |
| 5 | Entregas atualizadas recentemente | Alta | Redis `deliveries:recent` (ZSET) → fallback Mongo, índice `{updatedAt, _id}` |
| 6 | Registrar evento | **Altíssima** (escrita) | 1 insert + 1 update por `trackingCode` |
| 7 | Cadastrar entrega | Baixa | 1 insert |

Duas perguntas guiaram a modelagem: *"o que cresce sem limite?"* (os eventos) e *"o que é lido o tempo todo?"* (o estado atual).

---

## 2. MongoDB

### Collection `deliveries`

| Item | Decisão |
|---|---|
| **Responsabilidade** | Guardar o **estado atual** de cada entrega. Documento pequeno e de tamanho fixo. |
| **Estrutura** | `trackingCode`, `customerId`, `customerName`, `destination{address,city,state,zip,country}`, `carrier`, `status`, `lastEvent{description,location,occurredAt}`, `eventCount`, `createdAt`, `updatedAt` |
| **Embedding ou referência** | **Embedding** de `destination` (sempre lido junto, 1:1, nunca cresce), do cliente (`customerId`+`customerName`) e do **último evento** (`lastEvent`, 1 único, tamanho fixo). Os eventos **não** são embutidos (ver `tracking_events`). |
| **Principais consultas** | Por `trackingCode`; por `customerId` ordenado por `updatedAt`; por `status` ordenado por `updatedAt`; mais recentes por `updatedAt`. |
| **Índices** | `{trackingCode:1}` único · `{customerId:1, updatedAt:-1, _id:-1}` · `{status:1, updatedAt:-1, _id:-1}` · `{updatedAt:-1, _id:-1}` |
| **Justificativa** | Consultas 1, 3, 4 e 5 leem só esta collection, sem *join* e sem tocar nos eventos. Cada índice serve a **uma** consulta e já entrega a ordenação (sem `sort` em memória). `_id` no fim dos índices serve de **desempate** na paginação por cursor: sem ele, entregas com o mesmo `updatedAt` seriam puladas entre páginas. |

**Duplicações intencionais (com estratégia):**
- `lastEvent` repete dados do último evento → permite responder "situação atual" em 1 leitura de 1 documento. É mantido por *write-through* no mesmo fluxo que grava o evento.
- `status` fica só no nível raiz (não dentro de `lastEvent`), para não duplicar o que já é derivável; é o campo indexado.
- Não existe collection `customers`: o case não pede operações sobre clientes, só *filtrar entregas por cliente*. Criar a collection geraria referência sem consulta que a justifique.

### Collection `tracking_events`

| Item | Decisão |
|---|---|
| **Responsabilidade** | Histórico imutável de eventos de rastreamento (*append-only*). **É o dado que cresce sem limite.** |
| **Estrutura** | `trackingCode`, `eventId?` (chave de idempotência), `status`, `description`, `location`, `occurredAt` (quando aconteceu), `createdAt` (quando foi recebido) |
| **Embedding ou referência** | **Referência** à entrega por `trackingCode`. Não usa `deliveryId` (ObjectId): `trackingCode` já é a chave natural, única e indexada, e evita um campo redundante e um lookup extra a cada escrita. |
| **Principais consultas** | `find({trackingCode}).sort(occurredAt desc).limit(N)`; inserção. |
| **Índices** | `{trackingCode:1, occurredAt:-1}` · `{trackingCode:1, eventId:1}` único **parcial** (só quando `eventId` é string) |
| **Justificativa** | Embutir eventos num array geraria documento ilimitado (teto de 16 MB), reescrita crescente a cada `$push` e leitura do histórico inteiro para mostrar 20 itens. Separados, o insert tem custo constante e "últimos N" é uma **varredura de faixa no índice** (lê só N entradas, em ordem). O índice único parcial dá **idempotência real** no banco: reenvio do mesmo `eventId` (retry do cliente) não duplica nem infla `eventCount`, e eventos sem `eventId` não são afetados. |

**Alternativas consideradas:** *bucket pattern* (agrupar eventos em documentos de N itens). Rejeitado: a consulta é "últimos N por tempo" e o índice composto já a resolve de forma simples; bucket acrescentaria complexidade de escrita sem ganho mensurável aqui. Fica como evolução se o volume exigir.

**Por que não há TTL nos eventos:** histórico de rastreamento é dado de negócio (auditoria, reclamação). Retenção/arquivamento deve ser decisão de negócio (ver §6).

---

## 3. Redis

Princípio: **tudo no Redis é derivável do MongoDB**. Se uma chave sumir (TTL, LRU, reinício), a API reconstrói a partir do Mongo (*cache-aside*). Redis nunca é a fonte da verdade.

| Finalidade | Formato da chave | Estrutura | TTL | Justificativa |
|---|---|---|---|---|
| Estado atual da entrega (consultas 1) | `delivery:{trackingCode}` | **String** com JSON | 7 dias | Leitura mais frequente do sistema; 1 `GET` O(1) sem tocar no Mongo. TTL evita acumular entregas já encerradas; reaparece no primeiro acesso. |
| Últimos eventos (consulta 2) | `events:{trackingCode}` | **ZSET**: score = `occurredAt` (epoch), membro = JSON do evento | 7 dias (renovado a cada evento) | O score mantém a ordem **temporal real** mesmo se um evento chegar atrasado (uma lista FIFO ficaria fora de ordem). Limitado a **50** itens com `ZREMRANGEBYRANK` a cada escrita → memória por entrega é constante, mesmo com milhares de eventos. |
| Atualizadas recentemente (consulta 5) | `deliveries:recent` | **ZSET**: score = `updatedAt` (epoch), membro = `trackingCode` | sem TTL; limitado aos **1000** mais recentes | ZSET é a estrutura natural de "ranking por data": `ZREVRANGE` dá os N mais recentes em O(log N + N), e atualizar uma entrega apenas reposiciona o membro (sem duplicar). Guarda só códigos (leve); os dados vêm de `MGET` nas chaves `delivery:*`. |

**Consistência e falhas**
- Ordem de escrita: **Mongo primeiro, Redis depois**. Se o Redis falhar, a escrita já está durável.
- Toda chamada ao Redis é "segura": erro/ausência → a API segue pelo Mongo (testado em `test_works_without_redis`).
- Evento atrasado (anterior ao `lastEvent`) vai ao histórico, mas **não** altera o estado atual; o cache do estado é invalidado só para refletir `eventCount`.
- Risco conhecido: duas escritas simultâneas na mesma entrega podem gravar o estado no cache fora de ordem. O TTL e o próximo evento corrigem; para garantir estritamente, usaria-se script Lua com comparação de `updatedAt`.
- `maxmemory-policy allkeys-lru` (no `docker-compose`): como tudo é descartável, o Redis pode descartar chaves frias sem risco.

**Onde Redis NÃO foi usado:** listas por cliente e por situação. Seriam muitos conjuntos para manter sincronizados a cada evento (custo de escrita alto) e o Mongo já as atende com índice composto e paginação por cursor. Usar Redis ali seria complexidade sem finalidade arquitetural clara.

---

## 4. O que cresce sem limite e como foi tratado

| Dado | Crescimento | Tratamento |
|---|---|---|
| Eventos | Ilimitado | Collection própria, *append-only*; leitura sempre limitada por `limit` e índice |
| Cache de eventos | Poderia crescer | ZSET truncado em 50 + TTL |
| `deliveries:recent` | Poderia crescer | Truncado em 1000 |
| Listagens | Ilimitado | Paginação por cursor (`limit` máx. 100), nunca `skip` |
| Documento da entrega | Fixo | `lastEvent` é único; contador `eventCount` via `$inc` em vez de contar eventos |

## 5. Evitado de propósito
- Nenhuma consulta busca muito e filtra em Python: todo filtro e ordenação ocorrem no Mongo, com índice.
- Nenhum array ilimitado em documento.
- Nenhum `skip()` para paginar (custo cresce com a página); usa-se cursor `(updatedAt, _id)`.
- Nenhum índice sem consulta correspondente (são 6 no total, todos listados acima).

## 6. Evolução para volumes maiores
- **Sharding** de `tracking_events` por `hashed(trackingCode)` (distribui escrita; "últimos N" continua em um shard só).
- Retenção: mover eventos antigos para armazenamento frio ou aplicar TTL index conforme política do negócio.
- Endpoint de ingestão **em lote** (`insert_many` + 1 `update` por entrega) para reduzir idas ao banco.
- Redis Cluster / réplicas de leitura; *change streams* do Mongo para atualizar o cache de forma assíncrona.
