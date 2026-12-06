# 17. Checkpoints persistentes del grafo con PostgresSaver

- **Status:** accepted
- **Date:** 2026-12-06
- **Deciders:** Equipo SentinelAI

## Context

El grafo LangGraph compilaba con `MemorySaver`, por lo que los checkpoints vivian solo en
memoria del proceso. En Render Free el servicio se reinicia o duerme, y cualquier estado
de ejecucion del grafo se pierde. El proyecto ya usa Neon PostgreSQL (`DATABASE_URL`) para
RAG y no quiere agregar otra base de datos.

## Decision

1. **Checkpointer inyectado:** `create_sentinel_graph` acepta un checkpointer generico;
   si no se inyecta, usa `MemorySaver` para compatibilidad local/tests.
2. **Seleccion por entorno:** `SENTINEL_CHECKPOINTER_PROVIDER=memory|postgres` (default
   `memory`). `postgres` exige `DATABASE_URL` y usa `PostgresSaver`.
3. **Composition root:** `build_checkpointer()` en `src/composition.py` crea el saver.
   Para Postgres ejecuta `setup()` al iniciar para crear/migrar tablas de checkpoints.
4. **Lifecycle FastAPI:** `src/adapters/fastapi_app.py` inicializa el engine en el
   lifespan de la app, manteniendo un engine en memoria por defecto para imports/tests.
5. **Rollback:** cambiar `SENTINEL_CHECKPOINTER_PROVIDER=memory` vuelve al comportamiento
   anterior sin tocar codigo.

## Considered Options

- **PostgresSaver con Neon (elegido):** reutiliza `DATABASE_URL`, persiste checkpoints y
  no agrega infraestructura nueva.
- **Mantener MemorySaver:** simple, pero pierde estado en reinicios/despliegues.
- **RedisSaver/Upstash:** posible, pero ya reservamos Redis REST para rate limit, dedup y
  feed; Postgres es mejor para checkpoints durables.
- **SQLite/local file:** no sirve para Render ni multiples instancias.

## Consequences

- **Positivas:**
  - Checkpoints sobreviven reinicios cuando se usa Postgres.
  - Sin nueva infraestructura: reutiliza Neon.
  - Configuracion explicita y reversible.
  - Tests siguen usando `MemorySaver`.
- **Negativas:**
  - Agrega dependencia `langgraph-checkpoint-postgres` y costo de conexion a DB.
  - `setup()` ejecuta DDL al arrancar; requiere permisos normales en Neon.
  - El estado de checkpoints crece con el tiempo; se necesitara politica de limpieza si
    el volumen aumenta.

## Links

- [ADR-0010: LLM y Render](0010-proveedores-llm-gratuitos-y-render.md)
- [ADR-0012: Ingesta OTLP](0012-ingesta-opentelemetry-demo.md)
- [ADR-0016: Estado distribuido Redis](0016-estado-distribuido-upstash-redis.md)
