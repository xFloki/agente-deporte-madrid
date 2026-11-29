# Informe de decisiones — Project Break 3 (MLOps)

El agente del PB2 (multiagente LangGraph + RAG del PB1 sobre el deporte municipal de Madrid), publicado como servicio:
API FastAPI con Swagger, historial en PostgreSQL, una imagen Docker desplegada en Render y un front Streamlit que habla con la URL pública.

**URL del servicio:** https://agente-deporte-api.onrender.com (`/docs` y `/health` públicos; la API key de demo va por el canal de entrega)

| Apartado | Responsable |
|---|---|
| 1. Sistema desplegado | Davide |
| 2. Contrato | Alex |
| 3. Datos | María |
| 4. Prueba de vida | Davide |
| 5. Arquitectura y coste | Entre todos |
| 6. CI/CD | Entre todos |
| 7. Tres fallos | Uno cada uno |

---

## 1. Sistema desplegado

```mermaid
flowchart TD
    U["Persona<br/>(navegador)"] --> F["Front Streamlit<br/>front/streamlit_app.py<br/><i>en local</i>"]
    F -- "HTTPS · api_key en la query<br/>API_BASE_URL = URL de Render" --> W

    subgraph R["Render · Frankfurt"]
        W["Web Service (Docker)<br/>FastAPI + agente del PB2 + RAG<br/>agente-deporte-api.onrender.com"]
        P[("PostgreSQL managed<br/>historial: Conversation + Message")]
        W -- "Internal Database URL" --> P
    end

    W -- "GOOGLE_API_KEY" --> G["Gemini<br/>(supervisor, especialistas,<br/>sintetizar, imagen)"]
    W -- "HTTP" --> M["datos.madrid.es<br/>(agenda en vivo)"]
```

- **Front (local):** solo habla HTTP con la API, a través de `front/api_cliente.py`. No importa el grafo, ni `config.py`, ni nada de `src/` (hay un test que lo comprueba).
- **Web Service (Render):** una sola imagen Docker con la API, el agente, las tools y el índice del RAG ya construido.
- **PostgreSQL (Render):** guarda el historial de los turnos cerrados. Vive fuera del contenedor, así que sobrevive a reinicios y redeploys. El servicio y la base están en la misma región, y se hablan por la *Internal Database URL*, sin salir a internet.
- **Gemini y datos.madrid.es:** los únicos servicios externos. La clave de Gemini está en el panel de Render.
- **Lo que no sale del proceso:** el checkpoint del grafo (`MemorySaver`). Un reinicio pierde un HITL a medias, pero no el historial (apartado 3).

## 2. Contrato: qué es público y qué lleva `api_key`

| Ruta | `api_key` | Para qué |
|---|---|---|
| `GET /health` | No | Que Render, el front o cualquiera vea si el servicio está vivo y dónde vive el historial |
| `GET /docs` | No | Swagger: el contrato se puede leer sin clave, pero no usar |
| `POST /ask` | Sí | Un turno del agente (gasta tokens de Gemini) |
| `POST /approve` | Sí | Aprobar o rechazar el plan pendiente |
| `GET /threads/{thread_id}/messages` | Sí | El historial, que contiene las preguntas de los usuarios |

**Criterio:** es público lo que no cuesta dinero ni enseña datos; lleva clave todo lo que llama al LLM o lee el historial.

**Orden de las comprobaciones** en una ruta protegida (`security.py` y `rate_limit.py`):
1. **503** si el servidor no tiene `API_KEY`: mejor cerrado que abierto por un olvido en el panel.
2. **401** si falta la clave o no coincide.
3. **429** si esa clave pasa de `RATE_LIMIT_PER_MINUTE` (30) peticiones en 60 s. Una clave incorrecta da 401 y no gasta cupo.
4. **422** si el body no cumple el schema (FastAPI + Pydantic).
5. **504** si el agente tarda más de `ASK_TIMEOUT_SECONDS` (300 en Render). El turno no se guarda.
6. En `/approve`: **404** si la API no conoce ese hilo (por ejemplo, tras un reinicio) y **400** si no tiene plan pendiente.

**La clave va en la query** (`?api_key=…`), como pide el enunciado: en Swagger sale como un campo más y el front solo
añade un parámetro. El problema es que la URL entera acaba en los logs de acceso. Por eso uvicorn arranca con
`--no-access-log` y nuestro log escribe la ruta sin la query:

    POST /ask thread_id=cb3d1306 duration_ms=8421 status=200
    GET /threads/cb3d1306/messages thread_id=- duration_ms=1 status=401

Una línea por petición protegida, también en los 401, 429 y 504, que son los casos que interesa ver.

**Límites que aceptamos:** el rate limit vive en memoria, así que se reinicia con el proceso y solo vale con una réplica
(nuestro caso). En el 504 la API responde a tiempo, pero el hilo del agente sigue hasta terminar: Python no puede matar
un hilo y ese turno sigue gastando tokens. Si ese turno deja un plan pendiente, la API lo rechaza al terminar (fallo 3).

**Cómo lo comprobamos:** tests sin LLM en `tests/test_api_contrato.py` (401, 503, 429, 504, CORS y que el log no
contiene la clave) y a mano en local, con los comandos de la sección «Seguridad de la API» del README.

## 3. Datos: qué hay en Postgres y qué se pierde al reiniciar

### Qué guardamos en PostgreSQL

El historial de los turnos cerrados, con SQLModel (`src/models.py` y `src/db.py`). Las tablas se crean al arrancar la API.

| Tabla | Columnas | Contenido |
|---|---|---|
| `conversation` | `id` (= `thread_id`), `created_at` | Una fila por conversación |
| `message` | `id` autoincremental, `thread_id` → `conversation.id`, `role`, `content`, `created_at` (UTC) | Dos filas por turno: la pregunta (`user`) y la respuesta (`assistant`) |

- **Qué es un turno cerrado:** aprobado, rechazado o sin plan. Un turno con el plan pendiente se guarda cuando se decide en `/approve`; si el agente devuelve `error`, no se guarda nada.
- **Una transacción por turno:** se guardan los dos mensajes o ninguno.
- **Orden por `id`, no por fecha:** la pregunta y la respuesta se guardan a la vez y pueden tener el mismo `created_at`.
- **Conexión:** `DATABASE_URL` sale del entorno (`.env` en local y panel de Render en la nube). `config.py` convierte el `postgres://` que da Render en `postgresql+psycopg://`. En local usamos un contenedor `postgres:16` con volumen; en Render, el Postgres gestionado.

### Qué vive solo en la memoria del proceso

- **El estado del grafo** (`MemorySaver`, por `thread_id`) y **los planes pendientes de aprobar** que guarda la API. Si el servicio se reinicia o se redespliega con un plan pendiente, ese plan se pierde: `/approve` devuelve 404 y hay que repetir la pregunta. **El historial de los turnos cerrados no se pierde.** Llevar el checkpoint de LangGraph a Postgres queda fuera del alcance del enunciado.
- **El archivo del plan aprobado** (`salidas/plan_….md`) se escribe en el disco del contenedor. Lo comprobamos en local: se crea dentro del contenedor y desaparece al pararlo. En Render pasa lo mismo en cada redeploy (ver apartado 7).

### Cómo lo hemos comprobado

- **Tests contra Postgres real** (`tests/test_db_postgres.py`): orden de los mensajes, dos `thread_id` que no se mezclan, y el historial tras cerrar todas las conexiones y abrir una nueva (como un proceso recién arrancado). Se saltan si Postgres no responde en 2 s, para no bloquear el CI. Los tests de las rutas usan una base de prueba en memoria; el servicio usa siempre Postgres.
- **Reinicio de la API en local:** un turno guardado desde uvicorn sigue ahí después de reiniciarlo, y el contenedor Docker lee los mismos mensajes del mismo Postgres.
- **Desde el front:** turno, reinicio de la API, «Recargar historial» y «Abrir una conversación» → el turno reaparece.
- **En la URL pública:** ver apartado 4.

### Una decisión que salió de un fallo real

Sin límite de espera, con Postgres caído, la conexión se quedó colgada **3 min 26 s** sin dar error. Con `connect_timeout=10` falla en **unos 22 s** (un intento por IPv6 y otro por IPv4) con un error claro, en vez de dejar la API colgada.

## 4. Prueba de vida

**URL enviada al profesorado:** https://agente-deporte-api.onrender.com

Hecha el 29/11/2026 con la **versión 1.0.0** (`main`, commit `b4fed27`): el **agente real** con el RAG, en el
plan **Standard** (1 CPU, 2 GB), desde el front con `API_BASE_URL` apuntando a la URL de Render.

| Hora | Paso | Evidencia |
|---|---|---|
| 18:57 | Pregunta «¿Cuánto cuesta la entrada a la piscina de verano para adultos?» (`thread_id = a80251fc`). El agente responde **4,5 €** citando la fuente (`300083-10-deportes-tarifas.xlsx`) en **52 s**, deja el plan pendiente y se **aprueba** en el front | [`pb3_01_turno_aprobado.png`](capturas/pb3_01_turno_aprobado.png) |
| 18:59 | **Reinicio del servicio** en Render («Service restarted by you»). En la misma pantalla: plan `1c-2g`, rama `main`, commit `b4fed27` *Live* | [`pb3_02_render_events_reinicio.png`](capturas/pb3_02_render_events_reinicio.png) |
| 19:01 | Front recargado desde cero y **Abrir una conversación** `a80251fc`: el turno sigue ahí, leído de Postgres | [`pb3_03_historial_tras_reinicio.png`](capturas/pb3_03_historial_tras_reinicio.png) |

Antes, desde la terminal y contra la URL pública: `/health` devuelve `{"status":"ok","storage":"postgres"}`, `/docs`
da 200 sin clave y un `POST /ask` sin `api_key` da **401**. Las capturas de `/health`
([`pb3_04_health_render.png`](capturas/pb3_04_health_render.png)), `/docs`
([`pb3_05_docs_render.png`](capturas/pb3_05_docs_render.png)) y del proyecto de Render
([`pb3_06_render_proyecto.png`](capturas/pb3_06_render_proyecto.png)) son de la primera prueba, del 23/11, con la
API mínima en el plan gratuito; las rutas y la base son las mismas.

**Para la demo en directo:** preguntas sencillas como esta (52 s). Las compuestas, que pasan por varios
especialistas, pueden acercarse al timeout de 300 s (apartado 5).

Cómo repetirla:
1. Hacer un turno en el front y anotar el `thread_id`.
2. En Render, **Manual Deploy → Restart service** (o un redeploy).
3. En el front, **Recargar historial**, o, tras recargar la página, **Abrir una conversación** con ese `thread_id`. Sin front vale lo mismo con `GET /threads/{thread_id}/messages?api_key=…` en Swagger.

## 5. Conclusiones de arquitectura y coste

### Piezas y por qué la API va en un solo contenedor

- **Front Streamlit, en local:** solo cliente HTTP. No se despliega (el enunciado lo deja fuera).
- **Un Web Service en Render:** la imagen Docker con la API, el agente, las tools y el RAG con su índice.
- **PostgreSQL gestionado en Render:** el historial, fuera del contenedor.

La API va en **un solo contenedor** porque el agente y el RAG se llaman dentro del mismo proceso: separar el RAG
obligaría a montar otro servicio (fuera de alcance), con más latencia y otra cosa más que desplegar y pagar. Postgres
va aparte porque es lo único que tiene que sobrevivir a los redeploys.

### Un límite que hemos notado de verdad

**La memoria RAM del plan gratuito de Render (512 MB).** Nuestro RAG calcula los embeddings con un modelo
local (`paraphrase-multilingual-MiniLM-L12-v2`, con torch). Lo medimos dentro de la imagen Docker:

| Medida | Memoria |
|---|---|
| API + agente + Chroma, sin el modelo del RAG | 158 MB |
| + importar torch y sentence-transformers | 583 MB |
| + cargar el modelo y hacer una búsqueda | unos 1000 MB (pico) |
| Con 512 MB y sin swap (`--memory=512m --memory-swap=512m`, como el plan gratuito) | El contenedor muere al cargar el modelo (exit 137, falta de memoria) |
| Con 2 GB (plan Standard) y un `/ask` real del agente | 880 MiB (43 %) |

Con solo `--memory=512m` la prueba engaña: Docker permite otro tanto de swap (disco usado como memoria) y el
proceso sobrevive. Render no tiene swap, así que hay que medir con `--memory-swap` igual a `--memory`.

**Efecto en la demo:** con el plan gratuito, el servicio se caería en la primera pregunta que usara el RAG.
Planteamos tres salidas en el issue #4: subir al plan Standard (2 GB), calcular los embeddings con la API de
Gemini (lo probamos: la cuota gratuita cuenta por texto, 1.000 al día, y no da para indexar los 1.714 chunks
en un día) o pasar a una búsqueda por palabras clave (perdería la búsqueda semántica del PB1). Elegimos el plan
Standard. En clase no aparecía este límite porque el RAG de la Live Review era léxico, sin modelo.

### Escalado

- **Primer paso con más usuarios: subir de plan** (más CPU y RAM en la misma instancia). Es un cambio en el panel,
  sin tocar código.
- **Qué no montamos: varias réplicas ni colas.** El estado del grafo (`MemorySaver`), los planes pendientes y el
  rate limit viven en la memoria del proceso. Con dos réplicas, un `/approve` podría caer en una instancia que no
  tiene el plan pendiente, y cada réplica contaría su propio rate limit. Para escalar en horizontal habría que
  llevar ese estado a algo compartido (el checkpoint de LangGraph a Postgres, el rate limit a Redis), que queda
  fuera del alcance.
- **Otro límite: el cold start.** En el plan gratuito el servicio se dormía tras unos 15 minutos sin uso, y la
  primera petición tardaba unos 50 s. El front lo tiene en cuenta (60 s de espera en `/health` y un mensaje claro).
  En el plan Standard el servicio no se duerme.

### Dos facturas: infraestructura y tokens

<!-- Orden de magnitud: web + Postgres en Render, y tokens de un /ask. -->

**Infraestructura (Render):**

| Pieza | Plan | Coste |
|---|---|---|
| Web Service (API + agente + RAG) | Standard: 1 CPU, 2 GB | 25 $/mes, prorrateado por segundos |
| PostgreSQL | Gratuito: 256 MB de RAM y 1 GB de almacenamiento | 0 $ (caduca a los 30 días, más 14 de gracia; suficiente para la entrega y la presentación) |

Desde el despliegue hasta la presentación son unos 10 días: **del orden de 8–9 $**, repartidos entre los tres.
Después de la presentación el servicio vuelve al plan gratuito. Para dejar de pagar hay que bajar la máquina o
borrar el servicio; cambiar el plan del espacio de trabajo no basta.

**Tokens de un `/ask`:** lo medimos con `scripts/medir_tokens.py`, que cuenta todas las llamadas a Gemini de un
turno real (supervisor, especialistas, sintetizar y la generación del RAG), con el plan aprobado como hace `/ask`.

| Pregunta | Llamadas a Gemini | Entrada | Salida | Coste |
|---|---|---|---|---|
| «¿Cuánto cuesta la entrada a la piscina de verano para adultos?» | 5 | 1.114 tokens | 105 tokens | 0,00044 $ |
| «¿Qué actividades hay este fin de semana y cuánto cuesta el abono de piscina?» | 7 | 1.407 tokens | 103 tokens | 0,00051 $ |

Con `gemini-3.1-flash-lite` (0,25 $ por millón de tokens de entrada y 1,50 $ por millón de salida), **un `/ask`
cuesta de media unos 0,0005 $: unas 2.100 preguntas por 1 $**. El gasto en LLM es despreciable al lado de la
máquina (25 $/mes). Lo que sí pesa es el tiempo: cada pregunta encadena 5–7 llamadas, y una sola generación del
RAG llegó a tardar 42 s. La segunda pregunta tardó en local **más de 5 minutos** en total, más que el timeout de
`/ask` (300 s): en Render habría dado 504, justo el caso del fallo 3.

## 6. Conclusiones de CI/CD

### Qué comprobaríamos antes de cada deploy

<!-- Un test que no llama al LLM y un docker build. -->

1. **Tests que no llaman al LLM:** `python -m pytest -q`. El agente y la API se sustituyen por
   versiones falsas, así que no hace falta clave ni red. Los tests contra Postgres real se saltan si no hay
   Postgres. GitHub Actions ya los ejecuta en cada push y en cada PR (`.github/workflows/tests.yml`), y una
   PR no se mergea sin ellos en verde.
2. **Un `docker build`:** comprueba que la imagen se construye (dependencias, torch e índice del RAG) antes de
   que lo intente Render. Tarda unos 10 minutos la primera vez o si cambia la imagen base `python:3.12-slim`;
   con caché y cambios solo de código, segundos. Después, un `docker run` y `GET /health` →
   `"storage": "postgres"`. Este paso no está en el CI; añadirlo como job sería el siguiente paso.

### Dónde están los secretos

- **En local:** en el `.env`, que está en `.gitignore` (no se sube) y en `.dockerignore` (no entra en la imagen).
  El contenedor los recibe al arrancar con `--env-file .env`. En el repo solo está `.env.example`, sin valores reales.
- **En Render:** en las variables de entorno del panel del servicio (`DATABASE_URL`, `GOOGLE_API_KEY`, `API_KEY`…).
- **Fuera de los logs:** uvicorn arranca con `--no-access-log` porque la `api_key` va en la URL (`?api_key=…`) y
  el log de accesos la escribiría. Los logs propios de la API no incluyen claves ni la `DATABASE_URL`.

### Cómo desplegamos y qué es un rollback

- **Cómo desplegamos:** el servicio despliega la rama `main`, a la que solo se llega desde `develop` con una PR
  revisada. Cada push a `main` pasa los tests en GitHub Actions y, **solo si están en verde**, el job `deploy`
  llama al *deploy hook* de Render (una URL secreta, guardada como secreto `RENDER_DEPLOY_HOOK` en GitHub). Render
  construye la imagen con nuestro `Dockerfile` y la arranca con las variables del panel. Así a producción nunca
  llega un `main` con los tests en rojo. A mano también se puede lanzar con **Manual Deploy**.
- **Rollback:** en Render, **Deploys → un deploy anterior → Rollback**. Vuelve a la imagen anterior en un par de minutos, sin tocar Git. Después se corrige en una rama y se vuelve a mergear a `main` (o se hace `git revert` en `main`). El historial no se toca, porque está en Postgres y no en la imagen.

### Qué separa desarrollo de producción

Lo que cambia son las variables, no el código:

| | Desarrollo (local) | Producción (Render) |
|---|---|---|
| Dónde están las variables | `.env` | panel del servicio |
| API | `uvicorn app:app --reload` en `127.0.0.1:8000` | la imagen Docker, en el `PORT` que inyecta Render |
| Base de datos | Postgres en Docker local o la *External Database URL* de Render | la *Internal Database URL* (misma región) |
| `API_KEY` | una clave de pruebas | otra distinta, que solo se comparte con el profesorado |
| Front | `API_BASE_URL=http://127.0.0.1:8000` | `API_BASE_URL=https://agente-deporte-api.onrender.com` |

## 7. Tres fallos y qué haríamos después

1. **El plan aprobado se pierde en cada redeploy** (María). Al aprobar un plan, el agente lo escribe en
   `salidas/plan_….md`, en el disco del contenedor. Ese disco es temporal: lo comprobamos en local (el archivo
   se crea dentro del contenedor y desaparece al pararlo) y en Render se borra en cada despliegue. El historial
   de la conversación no se pierde porque va a Postgres; el archivo del plan, sí.
   **Qué haríamos:** guardar el plan aprobado en Postgres, en una tabla `Plan` (`thread_id`, pasos y fecha),
   igual que el historial. Lo señaló Davide en la revisión de la PR #7.

2. **El auto-deploy no se pudo conectar desde la cuenta de Render del equipo** (Davide). El servicio de Render
   está en la cuenta de Davide, pero el repo está en la de Alex. Render solo ve los repos de las cuentas donde se instala su
   app de GitHub, y esa app solo la puede instalar el dueño de la cuenta. Por eso el servicio quedó conectado como
   **repositorio público**: desplegaba bien, pero no redesplegaba solo con cada push a `main`.
   **Cómo lo resolvimos:** con un *deploy hook* de Render (una URL secreta) que GitHub Actions llama en cada push a
   `main`, solo si pasan los tests (PR #11). Alex, como dueño del repo, guardó la URL como secreto. De paso, el
   deploy quedó condicionado a los tests, algo que el auto-deploy de Render no hace por sí solo.
   **Un tropiezo más con el despliegue final:** el primer merge a `main` pasó los tests, pero el job `deploy` falló:
   Render respondía **500** al deploy hook. El servicio seguía apuntando a la rama `feature/dockerfile`, que se
   había borrado al mergear su PR, y Render no la encontraba (el panel daba el mismo error al cambiar de plan:
   «failed to fetch commit or branch from Github»). Al apuntar el servicio a `main`, se desplegó bien.
   **Qué haríamos distinto:** tener desde el primer día el repo y el servicio de despliegue en la misma cuenta u
   organización, y apuntar Render a `main` desde el principio (o no borrar la rama que despliega).

3. **Tras un 504, la conversación se quedaba atascada** (Alex). El timeout corta la espera, pero no el agente: en Python
   no se puede parar un hilo, así que el turno sigue en segundo plano después de responder 504. Si al terminar dejaba un
   plan pendiente, la API no se enteraba, porque guarda los planes pendientes por su cuenta (`_pendientes`) y el grafo
   en su `MemorySaver`. Resultado: un `/ask` nuevo daba «Hay un plan pendiente» y `/approve` daba 400 («no hay plan
   pendiente»), y solo se salía con «Nueva conversación». Lo encontró Davide en la revisión de la PR #13; el código de
   clase tiene el mismo problema.
   **Qué hicimos:** cuando el turno que dio 504 termina, la API rechaza el plan que haya dejado y limpia `_pendientes`
   (PR #14). El turno no se guarda en el historial: para el usuario, falló con el 504.
   **Qué haríamos:** responder 409 si llega otro `/ask` al mismo hilo mientras el turno anterior sigue en marcha (hoy
   se cruzarían), y con más tiempo pasar `/ask` a asíncrono: responder 202 al momento y que el front consulte el estado
   hasta que el turno termine. Así no habría timeout HTTP que deje trabajo a medias, aunque cambia el contrato.
