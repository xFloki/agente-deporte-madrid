# Agente Deporte municipal de Madrid — Project Break 3 (MLOps)

El agente multiagente del **PB2** (LangGraph + RAG del PB1), publicado como servicio:
**API FastAPI** con Swagger, historial en **PostgreSQL**, imagen **Docker**, despliegue en **Render**
y un **front Streamlit** que solo habla HTTP con la URL pública.

Equipo 04 — María Muriel · Davide Campi · Alejandro Dietta

Proyecto de uso educativo (bootcamp de AI Engineering de The Bridge). Usa datos públicos del Ayuntamiento de
Madrid y no incluye ninguna clave: cada persona pone la suya en `.env`.

```text
Front Streamlit (en local)
        │  HTTPS   API_BASE_URL = URL de Render
        ▼
FastAPI  +  agente PB2  +  RAG          ← un solo contenedor en Render
        │  /health   /docs   /ask   /approve   /threads/{id}/messages
        │  DATABASE_URL
        ▼
PostgreSQL managed (Render)
```

## Contrato HTTP

Escrito antes del código (SDD). Los schemas están en [`schemas.py`](schemas.py). Cambiar el contrato
se acuerda con el equipo y va en una PR propia.

| Método | Ruta | `api_key` (query) | Qué hace |
|---|---|---|---|
| GET | `/health` | No | Pulso: `{"status": "ok", "storage": "postgres"}` |
| GET | `/docs` | No | Swagger con los schemas (`/` redirige aquí) |
| POST | `/ask` | Sí | `AskIn{pregunta, thread_id, auto_aprobar=true}` → `AskOut` |
| POST | `/approve` | Sí | `ApproveIn{thread_id, aprobado}` → `AskOut` |
| GET | `/threads/{thread_id}/messages` | Sí | `list[MessageOut{role, content, created_at}]`, en orden, desde Postgres |

`AskOut{respuesta, thread_id, done, pendiente_hitl, plan, error}`. `plan` es la lista de viñetas que el front
enseña antes de Aprobar / Rechazar.

- **`auto_aprobar=true`:** si el grafo pide aprobación, la API aprueba sola y el turno queda cerrado (cómodo en Swagger).
- **`auto_aprobar=false`:** vuelve `pendiente_hitl=true` y se decide con `POST /approve`.
- **Historial:** se guardan los turnos cerrados (`user` + `assistant`). Un turno está cerrado cuando no queda
  pendiente de aprobación: aprobado, rechazado o sin plan. No hay que confundirlo con `done`, que solo es `true`
  al aprobar. Si el turno queda pendiente, se guarda cuando se decide con `POST /approve`. El checkpoint del grafo
  sigue en `MemorySaver`: un reinicio pierde un HITL a medias, pero no el historial.

| Código | Cuándo |
|---|---|
| 401 | Falta `api_key` o es incorrecta |
| 422 | El body no es válido |
| 429 | Más de `RATE_LIMIT_PER_MINUTE` peticiones por minuto |
| 503 | El servicio no tiene `API_KEY` configurada |
| 504 | El turno supera `ASK_TIMEOUT_SECONDS` |
| 404 / 400 | En `/approve`: no hay sesión para ese hilo / no hay plan pendiente |

## Seguridad de la API

- **`api_key` en la query** (`?api_key=…`). En Swagger, cada ruta protegida tiene el campo `api_key` en «Try it out».
- **Variables** (`.env` en local, panel de Render en la nube): `API_KEY`, `RATE_LIMIT_PER_MINUTE` (30),
  `ASK_TIMEOUT_SECONDS` (300) y `CORS_ORIGINS` (`http://localhost:8501`, el front local).
- **Rate limit** en memoria, por clave y en una ventana de 60 s. Solo cuentan las peticiones con la clave correcta.
  Se reinicia con el proceso y vale para una sola réplica, que es nuestro caso.
- **Timeout:** si el agente tarda más de `ASK_TIMEOUT_SECONDS`, la API responde 504 y no guarda el turno.
- **Log:** una línea por petición protegida, por ejemplo `POST /ask thread_id=demo duration_ms=8421 status=200`.
  Se escribe la ruta sin la query, así que ni la `api_key` ni `GOOGLE_API_KEY` ni `DATABASE_URL` llegan al log.

### Probar 401, 429 y 504 en local

```bash
uvicorn app:app --reload        # http://127.0.0.1:8000/docs

# 401: sin clave o con una clave incorrecta
curl -i "http://127.0.0.1:8000/threads/demo/messages"

# 429: con RATE_LIMIT_PER_MINUTE=3 en .env, la cuarta petición en un minuto
for i in 1 2 3 4; do curl -s -o /dev/null -w "%{http_code}
" "http://127.0.0.1:8000/threads/demo/messages?api_key=$API_KEY"; done

# 504: con ASK_TIMEOUT_SECONDS=1 en .env y el agente real (un turno tarda varios segundos)
curl -i -X POST "http://127.0.0.1:8000/ask?api_key=$API_KEY" -H "Content-Type: application/json"   -d '{"pregunta": "¿Cuánto cuesta la piscina de verano?", "thread_id": "demo"}'
```

## Historial en PostgreSQL

Cada turno cerrado se guarda en PostgreSQL con SQLModel (`src/models.py` y `src/db.py`). Las tablas se crean
solas al arrancar la API.

| Tabla | Columnas | Contenido |
|---|---|---|
| `conversation` | `id` (= `thread_id`), `created_at` | Una fila por conversación |
| `message` | `id` (autoincremental), `thread_id` → `conversation.id`, `role`, `content`, `created_at` (UTC) | Dos filas por turno: `user` y `assistant` |

- El historial se ordena por `id`: el mensaje del usuario y la respuesta se guardan a la vez y pueden tener el mismo `created_at`.
- Cada turno se guarda en **una sola transacción**: o se guardan los dos mensajes, o ninguno.
- Si Postgres no responde, la conexión falla a los 10 s (`connect_timeout`) con un error claro, en vez de quedarse colgada.
- El estado del grafo (un plan pendiente de aprobar) sigue en memoria (`MemorySaver`): se pierde al reiniciar; el historial no.

### Postgres en local con Docker

Requisito: Docker Desktop abierto (*Engine running*).

```bash
# La primera vez: crea el contenedor (con un volumen, los datos sobreviven aunque se borre) y la base «deporte»
docker run --name pg-deporte -e POSTGRES_PASSWORD=postgres -p 5432:5432 -v pg-deporte-data:/var/lib/postgresql/data -d postgres:16
docker exec -it pg-deporte createdb -U postgres deporte

# Las siguientes veces
docker start pg-deporte
```

El `DATABASE_URL` de `.env.example` ya apunta a este contenedor
(`postgresql://postgres:postgres@localhost:5432/deporte`). `config.py` lo convierte a `postgresql+psycopg://`.

Comprobar:

```bash
uvicorn app:app --reload        # GET /health → {"status": "ok", "storage": "postgres"}
docker exec -it pg-deporte psql -U postgres -d deporte -c "SELECT id, thread_id, role FROM message ORDER BY id;"
python -m pytest -q             # tests/test_db_postgres.py se salta si Postgres no responde en 2 s
```

> **Windows:** si tras instalar Docker Desktop la terminal no reconoce `docker`, cierra sesión y vuelve a entrar
> (el instalador por usuario actualiza el `PATH`, pero los programas abiertos no lo ven).

## Front (Streamlit, cliente HTTP)

`front/streamlit_app.py` solo habla HTTP con la API (a través de `front/api_cliente.py`): no importa el grafo,
ni `config.py`, ni nada de `src/`. Lee dos variables del `.env`:

- `API_BASE_URL`: la URL de la API (`http://127.0.0.1:8000` en local; en la demo final, la URL de Render).
- `API_KEY`: la misma clave que tiene configurada la API.

```bash
uvicorn app:app --reload                 # terminal 1: la API
streamlit run front/streamlit_app.py     # terminal 2: el front, en http://localhost:8501
```

Qué enseña:

- **Servicio:** el estado de `GET /health` (API activa y dónde vive el historial), con un botón para comprobarlo otra vez.
- **Chat:** cada pregunta es un `POST /ask` con `auto_aprobar=false`.
- **HITL:** si hay plan, se ve en la barra lateral con **Aprobar** y **Rechazar** (`POST /approve`), y el chat se bloquea hasta decidir.
- **Historial:** se pide a la API con `GET /threads/{thread_id}/messages` después de cada turno; no es una lista en memoria del front.
- **`thread_id`** visible, y **Nueva conversación** crea otro.
- **Recargar historial** vuelve a pedirlo a la API, y **Abrir una conversación** retoma un `thread_id` guardado
  (por ejemplo después de recargar la página). Así se hace la prueba de vida desde el front: un turno,
  redeploy o reinicio de la API, y **Recargar historial** enseña que el turno sigue en Postgres.
- **Errores** de la API (401, 429, 504, servicio dormido…) en un mensaje claro, sin enseñar la clave.

```bash
python -m pytest tests/test_front.py -v  # con una API falsa: sin red y sin API arrancada
```

## Imagen Docker

La API, el agente y el RAG viajan en **una sola imagen** (`Dockerfile`), la misma en local y en Render.

```bash
docker build -t agente-deporte .
docker run --rm -p 8000:8000 --env-file .env -e DATABASE_URL=postgresql://postgres:postgres@host.docker.internal:5432/deporte agente-deporte
```

- **Secretos al arrancar, no en la imagen:** `--env-file .env` en local y el panel de Render en la nube. `.dockerignore` deja fuera `.env`, `.venv/`, `.git/` y el índice local.
- **`host.docker.internal`:** dentro del contenedor, `localhost` es el propio contenedor; así se llega al Postgres del PC (`pg-deporte`).
- **El índice del RAG se construye en el `docker build`** (`python -m rag --index`, unos 3 minutos; no necesita claves), en una capa propia que solo se rehace si cambia `rag/`.
- **Puerto:** escucha en `0.0.0.0:${PORT:-8000}`; Render inyecta `PORT`. Sin log de accesos de uvicorn, porque la `api_key` va en la URL.
- **Tiempo de build:** el primero tarda unos 10 minutos (torch, dependencias e índice); después, cambiar código solo rehace la última capa (segundos). Si se actualiza la imagen base `python:3.12-slim`, se reconstruye todo.
- **Memoria:** con un `/ask` real (agente + RAG cargado) el contenedor usa unos 880 MiB. Por eso el servicio va en el plan Standard de Render (2 GB): con 512 MB muere al cargar el modelo de embeddings (ver issue #4).

> **Antes de probar en local**, comprueba que en el puerto 8000 solo está el servicio que esperas
> (`netstat -ano | findstr :8000` en Windows): un uvicorn olvidado en otra terminal puede contestar en su lugar.

## Despliegue en Render

**URL del servicio:** https://agente-deporte-api.onrender.com (`/docs` y `/health` son públicos).

En Render hay dos piezas, en la misma región (Frankfurt):

- **Web Service** `agente-deporte-api`: la imagen del `Dockerfile`, construida a partir de la rama `main`.
- **PostgreSQL** `agente-deporte-db`: el historial. El servicio se conecta con la *Internal Database URL*.

Variables en el panel del servicio (**Environment**), nunca en el repo:

| Variable | Valor |
|---|---|
| `DATABASE_URL` | *Internal Database URL* de la base de Render |
| `API_KEY` | la clave de la API (la de demo se envía al profesorado por el canal de entrega) |
| `GOOGLE_API_KEY`, `LLM_MODEL` | clave y modelo de Gemini |
| `CORS_ORIGINS` | `http://localhost:8501` (el front corre en local) |
| `ASK_TIMEOUT_SECONDS` | `300` (margen para un turno real del multiagente) |
| `RATE_LIMIT_PER_MINUTE` | `30` |

`PORT` no se pone: lo inyecta Render.

**Cómo se despliega:** cada push a `main` (es decir, cada merge de `develop` a `main`) pasa los tests en GitHub Actions y,
si están en verde, el job `deploy` llama al *deploy hook* de Render (secreto `RENDER_DEPLOY_HOOK` en GitHub), que
construye y arranca la imagen nueva. También se puede lanzar a mano con **Manual Deploy** en el panel.
**Rollback:** en Render, **Deploys → un deploy anterior → Rollback**.

**Memoria:** con el agente real, el servicio necesita el plan **Standard (2 GB)**. En el gratuito (512 MB) el
contenedor muere al cargar el modelo de embeddings del RAG (issue #4).

**Front contra Render:** en el `.env` del front, `API_BASE_URL=https://agente-deporte-api.onrender.com` y la misma
`API_KEY` que tiene el servicio. Después, `streamlit run front/streamlit_app.py`. Si el servicio estaba dormido, el
primer `/health` puede tardar cerca de un minuto.

**Prueba de vida:** un turno en el front, **Manual Deploy → Restart service** en Render, y **Recargar historial**: el turno
sigue ahí porque está en Postgres. Detalle y capturas en `entregables/informe_decisiones.md` (apartado 4).

---

# Del PB2: el agente

## Instalación

```bash
git clone https://github.com/xFloki/agente-deporte-madrid.git
cd agente-deporte-madrid
python3.12 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
cp .env.example .env               # y pon tu GOOGLE_API_KEY
```

## RAG del PB1

El RAG del PB1 vive en `rag/` como paquete (importado con `scripts/importar_pb1.py`).
Construir el índice una vez (la primera vez descarga el modelo de embeddings, ~470 MB):

```bash
python -m rag --index
python -m rag --ask "¿Cuánto cuesta el abono de piscina?"
```
Resultado del indexado: **1714 chunks** en la colección `deporte_municipal` (~1 minuto, embeddings
locales de 384 dimensiones). `rag/chroma/` y `rag/output/` no se suben a Git: hay que indexar en local.
Si cambia el modelo de embeddings, el chunking o el corpus, hay que volver a indexar.

## Tools y allowlist

El agente tiene cuatro tools (`src/tools/`). Ninguna se ejecuta directamente: todas pasan por
`ejecutar_tool`, la única puerta de ejecución.

| Tool | Qué hace | La usa |
|---|---|---|
| `rag_ask` | Envuelve `rag.responder()` del PB1: tarifas, descuentos, instalaciones y normas | `especialista_tarifas` |
| `api_deporte` | Agenda de actividades deportivas del Ayuntamiento (ver abajo) | `especialista_instalaciones` |
| `hora_actual` | Día y hora actuales en Madrid (determinista, sin red) | ambos |
| `describir_imagen` | Imagen → texto con Gemini (ver sección de la tool multimodal) | `especialista_instalaciones` |

- Cada tool devuelve un dict `{"status", "texto", ...}`; el `texto` es lo que lee el LLM.
  `status`: `ok` | `abstencion` | `error`.
- `ejecutar_tool(nombre, args, permitidas=None)` devuelve la entrada de traza
  `{tool, args, status, preview, resultado}` (`preview` ≤ 200 caracteres). Si el nombre no está en
  `TOOLS_PERMITIDAS`, o no está en `permitidas` (las tools del especialista), **no se ejecuta nada** y el
  status es `blocked`. Nunca lanza excepciones: un fallo de la tool queda como `error`.
- `rag_ask` necesita el índice construido y `GOOGLE_API_KEY`. Si el RAG se abstiene devuelve `abstencion`
  y sin fuentes. El RAG se importa de forma diferida: el modelo de embeddings solo se carga en la primera consulta.

Probar las tools fuera del grafo:

```bash
python scripts/probar_tools.py                # prueba cada tool con ejecutar_tool (rag_ask y describir_imagen usan Gemini)
python scripts/probar_tools.py --sin-gemini   # solo las que no llaman a Gemini ni necesitan clave
python -m pytest -q    # tests de las tools: sin red ni clave
python -c "from src.tools import ejecutar_tool; print(ejecutar_tool('hora_actual'))"
python -c "from src.tools import ejecutar_tool; print(ejecutar_tool('rag_ask', {'consulta': 'cuanto cuesta la entrada a la piscina de verano para adultos'}))"
python -c "from src.tools import ejecutar_tool; print(ejecutar_tool('borrar_todo'))"   # status blocked
```

### API externa: `api_deporte`

- **Fuente:** [Agenda de actividades deportivas](https://datos.madrid.es/dataset/212504-0-agenda-actividades-deportes)
  del Ayuntamiento de Madrid (formato JSON-LD; las actividades están en `@graph`). Descargada el 20/10/2026.
- **Qué hace:** pide la agenda con timeout de 12 s, descarta lo ya terminado, filtra por las palabras de la
  consulta (y por «gratis») y devuelve un resumen corto (5 líneas por defecto, máximo 10) con lugar, días,
  hora y precio. Nunca devuelve el JSON entero.
- **Fallback:** si falla la red, la respuesta o el formato, lee `data/fallback_api.json` (copia del 20/10/2026)
  y lo indica en el texto: `Fuente: api (datos.madrid.es)` o `Fuente: local (copia del 20/10/2026)`.
- **Estados:** `ok`, `abstencion` (no hay actividades vigentes que encajen) y `error` (ni API ni respaldo).

## Fuentes del corpus

Descargadas de datos.madrid.es y madrid.es durante el PB1 y añadidas al repositorio del PB1 a partir del
**13/09/2026**. Importadas a este
repositorio el 15/10/2026. Datos públicos del Ayuntamiento de Madrid.

| Fichero (`rag/data/`) | Fuente |
|---|---|
| `200186-0-polideportivos-csv.csv` | https://datos.madrid.es/dataset/200186-0-polideportivos |
| `200215-0-instalaciones-deportivas-csv.csv` | https://datos.madrid.es/dataset/200215-0-instalaciones-deportivas |
| `210227-0-piscinas-publicas-csv.csv` | https://datos.madrid.es/dataset/210227-0-piscinas-publicas |
| `300083-10-deportes-tarifas.xlsx` | https://datos.madrid.es/dataset/300083-0-deportes-tarifas |
| `300097-3-deportes-descuentos-csv.csv` | https://datos.madrid.es/dataset/300097-0-deportes-descuentos |
| `PreciosPublicos2026.pdf` | https://www.madrid.es/UnidadesDescentralizadas/Deportes/Colecciones/ficheros/TarifasD/PreciosPublicos2026.pdf |
| `Tarifas_deportivas.pdf` | https://www.madrid.es/UnidadesDescentralizadas/Deportes/Colecciones/ficheros/TarifasD/Tarifas_deportivas.pdf |
| `20250912_InfografíaCómoAdquirirOrenovarUnADM.pdf` | https://www.madrid.es/UnidadesDescentralizadas/Deportes/Faq/ficheros/infografias%20faq%202025/20250912_Infograf%C3%ADaC%C3%B3moAdquirirOrenovarUnADM.pdf |
| `eli-es-md-01860896-reg-2012-10-15-(1)-dof-spa.pdf` | <https://sede.madrid.es/eli/es-md-01860896/reg/2012/10/15/(1)/dof/spa/pdf> |

## Agente por terminal (CLI)

```bash
python main.py                         # chat: escribe tu pregunta y luego 'aprobar' o 'rechazar'
python main.py --demo                  # guion: un rechazo y una aprobación en el mismo thread_id
python main.py --demo --auto-aprobar   # el mismo guion aprobando todo
```

Comandos del modo interactivo: `aprobar`, `rechazar`, `nueva` (conversación nueva = `thread_id` nuevo) y `salir`.

Cada turno muestra el log del grafo (`supervisor → especialista_tarifas (llm, iter 1)`),
la traza de tools (`tool`, `status`, `preview`), la respuesta, el plan propuesto y
`pendiente_hitl` / `done`.

### Probar el human-in-the-loop

1. Haz una pregunta → el grafo se detiene **antes de `aplicar`** y muestra el plan (`pendiente_hitl=True`).
2. Mientras haya un plan pendiente no se aceptan preguntas nuevas.
3. `aprobar` → se guarda el plan en `salidas/` y `done=True`.
   `rechazar` → no se aplica nada (`done=False`) y puedes seguir preguntando en el mismo `thread_id`.

### Cómo decide el grafo

```mermaid
graph TD
  START --> supervisor
  supervisor -.-> especialista_tarifas
  supervisor -.-> especialista_instalaciones
  supervisor -.-> sintetizar
  especialista_tarifas --> supervisor
  especialista_instalaciones --> supervisor
  sintetizar -->|interrupt_before| aplicar
  sintetizar -->|sin datos útiles| END
  aplicar --> END
```

- **El LLM propone, Python decide.** El supervisor y los especialistas preguntan a Gemini, pero si la
  respuesta no es válida o Gemini falla, se aplica un fallback en Python y el log indica el motivo.
- Cada especialista solo puede usar sus tools (`permitidas`); cualquier otra sale `blocked` en la traza.
- Si ninguna tool devuelve datos, se responde directamente, sin plan ni HITL.

| Límite | Valor | Lo aplica |
|---|---|---|
| `MAX_ITER` | 6 vueltas del supervisor por turno | `src/graph.py` |
| `MAX_STEPS` | 3 tools por especialista | `src/graph.py` |
| `MAX_TURNS` | 10 turnos por `thread_id` | `src/agent.py` |

Detalle completo en [`specs/grafo.md`](specs/grafo.md).

### Sin clave ni red (mocks)

Con `USE_MOCKS=1` en el `.env`, el grafo usa tools falsas (`src/mocks/tools_fake.py`) y no necesita
el índice del RAG ni red. Sin `GOOGLE_API_KEY`, el grafo funciona igual con los fallbacks en Python.

```bash
python -m pytest -q   # tests del grafo y de las tools: sin red ni clave
```

## Agente en el navegador (Streamlit)

```bash
streamlit run app_streamlit_pb2.py                   # abre http://localhost:8501
USE_MOCKS=1 streamlit run app_streamlit_pb2.py       # tools falsas: sin índice del RAG ni red
```

`app_streamlit_pb2.py` es solo cliente de `src/agent.py` (mismas funciones que la CLI: `procesar_turno` y `aprobar_plan`):

- **Chat:** cada mensaje es un turno del grafo en el mismo `thread_id` (se ve en la barra lateral).
- **Barra lateral:** el `thread_id`, los límites del agente (`MAX_ITER`, `MAX_STEPS`, `MAX_TURNS`, solo informativos:
  los aplica Python) y, cuando hay un plan pendiente, el plan y los botones **Aprobar** / **Rechazar**.
- **Nueva conversación:** vacía el chat y empieza con un `thread_id` nuevo (sin memoria de la anterior).
- **Estado / log / tools (debug):** expander al final de la página con lo que hizo el agente en el último turno.

![Chat con un plan pendiente y los botones Aprobar / Rechazar en la barra lateral](entregables/capturas/01_chat_hitl.png)

### Probar el human-in-the-loop en la web

1. Pregunta, p. ej. «¿Cuánto cuesta la entrada a la piscina de verano para adultos?» → la respuesta sale con
   **Plan (pendiente de aprobación)** y el chat se bloquea hasta que decidas.
2. **Rechazar** → «Plan rechazado…», no se aplica nada y puedes seguir preguntando en la misma conversación.
3. Otra pregunta → **Aprobar** → «✅ Plan aprobado y guardado en salidas/…» (`done=True`).

### Panel de debug

El expander **Estado / log / tools (debug)** muestra el último turno:

- **Estado:** `thread_id`, `pendiente_hitl`, `done`, `error`, el plan y el `log` del grafo
  (`supervisor → especialista_tarifas (llm, iter 1)`, `pausa HITL antes de aplicar`, `aplicar → aprobado`…).
- **Traza de tools:** una tabla con una fila por llamada (`tool`, `status`, `preview`). El `status` dice si la tool
  dio datos (`ok`), se abstuvo (`abstencion`), falló (`error`) o la bloqueó la allowlist (`blocked`).

![Panel de debug: flags, log del grafo y traza de tools](entregables/capturas/02_debug.png)

```bash
python -m pytest tests/test_app.py -v   # HITL y panel de debug (AppTest, sin red ni clave)
```

## Tool multimodal (`describir_imagen`)

Imagen → texto con Gemini (`src/tools/describir_imagen.py`). Envía los bytes de la imagen y un prompt
(más la pregunta del usuario, si la hay) y devuelve `{"status": "ok" | "error", "texto": ...}`; nunca lanza excepciones.

- **Imagen demo:** `assets/imagen_demo.jpg`, la infografía «Cómo adquirir online un Abono Deporte Madrid». Sin ruta, la tool usa esta imagen.
- **En el grafo:** la usa `especialista_instalaciones` cuando la pregunta menciona imagen, foto, cartel o infografía.
- **Requiere** `GOOGLE_API_KEY` en `.env` (mismo modelo que el grafo, `LLM_MODEL`).

**Cómo verla en el agente:** pregunta directamente por la imagen, p. ej. **«¿Qué se ve en la imagen?»**.
El supervisor manda la pregunta a `especialista_instalaciones`, que llama a `describir_imagen`.

Probarla aislada:

```bash
python -c "from src.tools.describir_imagen import describir_imagen; print(describir_imagen(pregunta='¿Qué pasos hay que seguir?'))"
python -m pytest tests/test_describir_imagen.py -v   # sin red ni clave (Gemini simulado)
```

## Tests

```bash
python -m pytest -q   # todos los tests: sin red, sin índice del RAG y sin clave de Gemini
```

GitHub Actions los ejecuta en cada PR a `develop` y `main` y en cada push a cualquier rama
([`.github/workflows/tests.yml`](.github/workflows/tests.yml)); el resultado aparece en la propia PR.

## Estructura

```
├── app.py                # API FastAPI (PB3)
├── schemas.py            # contrato HTTP (PB3)
├── main.py               # CLI del PB2
├── app_streamlit_pb2.py  # Streamlit del PB2 (referencia para el front)
├── config.py             # límites, modelo y rutas
├── src/                  # estado, grafo, agente, LLM
│   └── tools/            # allowlist + tools
├── rag/                  # RAG del PB1 como paquete
├── data/                 # fallback de la API
├── assets/               # imagen para la tool multimodal
├── specs/                # especificación (SDD)
├── scripts/              # utilidades
├── tests/
└── entregables/          # informe de decisiones
```
