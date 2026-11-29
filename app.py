"""API del agente de Deporte Municipal.

  /ask     → procesar_turno (y aprobar_plan si auto_aprobar) → historial en PostgreSQL (src/db.py)
  /approve → aprobar_plan → historial

  uvicorn app:app --reload        # http://127.0.0.1:8000/docs
"""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

import config
from schemas import AskIn, AskOut, ApproveIn, HealthOut, MessageOut
from security import require_api_key
from src import db
from src.agent import aprobar_plan, procesar_turno

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)

RUTAS_PROTEGIDAS = ("/ask", "/approve", "/threads/")

# Pregunta de cada hilo con un plan pendiente: el turno se guarda cuando se decide en /approve.
_pendientes: dict[str, str] = {}
# Hilos que han pasado por /ask desde que arrancó el proceso. Tras un reinicio se vacía, igual que el MemorySaver
# del grafo: por eso /approve responde 404 (la API ya no tiene esa conversación) en vez de 400.
_hilos: set[str] = set()


def _con_timeout(thread_id: str, fn, *args):
    """Ejecuta fn(*args) con un máximo de ASK_TIMEOUT_SECONDS; si se pasa, 504.

    Sin `with`: así el 504 sale al llegar al límite, sin esperar a que el turno termine (el hilo sigue en segundo plano).
    Python no puede parar ese hilo: cuando termine, _descartar_turno_tardio deja la conversación lista para seguir.
    """
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(fn, *args)
    try:
        return future.result(timeout=config.ASK_TIMEOUT_SECONDS)
    except FuturesTimeoutError:
        logger.error("timeout 504: el agente no ha respondido en %s s", config.ASK_TIMEOUT_SECONDS)
        future.add_done_callback(lambda f: _descartar_turno_tardio(thread_id, f))
        raise HTTPException(status_code=504, detail="El agente ha tardado demasiado en responder.") from None
    finally:
        pool.shutdown(wait=False)


def _descartar_turno_tardio(thread_id: str, future) -> None:
    """El turno que dio 504 ha terminado en segundo plano: se descarta, igual que si no hubiera terminado.

    Si ha dejado un plan pendiente, se rechaza; si no, la conversación se quedaría atascada (un /ask nuevo daría
    «plan pendiente» y /approve, 400). No se guarda nada en el historial: para el usuario, ese turno falló con el 504.
    """
    try:
        if future.result()["pendiente_hitl"]:
            aprobar_plan(thread_id, False)
            logger.warning("turno tardío descartado: plan pendiente rechazado thread_id=%s", thread_id)
    except Exception:  # noqa: BLE001 — corre en segundo plano: un error aquí solo se registra
        logger.exception("turno tardío: no se ha podido descartar thread_id=%s", thread_id)
    finally:
        _pendientes.pop(thread_id, None)


def _turno(pregunta: str, thread_id: str, auto_aprobar: bool) -> dict:
    """Un turno del agente; con auto_aprobar, si queda un plan pendiente lo aprueba en el mismo turno."""
    resultado = procesar_turno(pregunta, thread_id)
    if auto_aprobar and resultado["pendiente_hitl"]:
        resultado = aprobar_plan(thread_id, True)
    return resultado


def _a_ask_out(resultado: dict) -> AskOut:
    """Del dict que devuelve src/agent.py al contrato AskOut."""
    return AskOut(
        respuesta=resultado["respuesta"],
        thread_id=resultado["thread_id"],
        done=resultado["done"],
        pendiente_hitl=resultado["pendiente_hitl"],
        plan=resultado["plan"],
        error=resultado["error"],
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.ensure_schema()
    yield


app = FastAPI(
    title="Agente de Deporte Municipal · API",
    version="0.1.0",
    description="El agente multiagente (LangGraph + RAG) detrás de una API REST. "
                "/health y /docs son públicos; el resto pide api_key en la query.",
    lifespan=lifespan,
)

# El front (Streamlit) llama desde otro origen: solo se aceptan los de CORS_ORIGINS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def log_peticion(request: Request, call_next):
    """Una línea de log por petición protegida: método, ruta, thread_id, duración y status.

    Se escribe la ruta sin la query, así la api_key nunca llega al log.
    """
    if not request.url.path.startswith(RUTAS_PROTEGIDAS):
        return await call_next(request)
    inicio = time.perf_counter()
    status = 500
    try:
        respuesta = await call_next(request)
        status = respuesta.status_code
        return respuesta
    finally:
        logger.info("%s %s thread_id=%s duration_ms=%d status=%s", request.method, request.url.path,
                    getattr(request.state, "thread_id", "-"), (time.perf_counter() - inicio) * 1000, status)


@app.get("/", include_in_schema=False)
def raiz() -> RedirectResponse:
    return RedirectResponse("/docs")


@app.get("/health", response_model=HealthOut, tags=["servicio"])
def health() -> HealthOut:
    """Pulso del servicio y dónde vive el historial."""
    return HealthOut(status="ok", storage=db.storage_mode())


@app.post("/ask", response_model=AskOut, tags=["agente"], dependencies=[Depends(require_api_key)])
def ask(body: AskIn, request: Request) -> AskOut:
    """Un turno del agente. Con auto_aprobar=true, si queda un plan pendiente la API lo aprueba sola."""
    request.state.thread_id = body.thread_id  # para el log de la petición
    _hilos.add(body.thread_id)
    resultado = _con_timeout(body.thread_id, _turno, body.pregunta, body.thread_id, body.auto_aprobar)

    if resultado["error"]:  # el agente no ha completado el turno (plan pendiente, límite de turnos…): no se guarda
        return _a_ask_out(resultado)
    if resultado["pendiente_hitl"]:
        _pendientes[body.thread_id] = body.pregunta
    else:  # turno cerrado: aprobado o sin plan
        db.save_turn(body.thread_id, body.pregunta, resultado["respuesta"])
    return _a_ask_out(resultado)


@app.post("/approve", response_model=AskOut, tags=["agente"], dependencies=[Depends(require_api_key)])
def approve(body: ApproveIn, request: Request) -> AskOut:
    """Aprueba o rechaza el plan pendiente de un hilo; el turno queda cerrado y se guarda."""
    request.state.thread_id = body.thread_id
    if body.thread_id not in _hilos:
        raise HTTPException(status_code=404, detail="No hay sesión para ese thread_id. Haz antes un POST /ask.")
    if body.thread_id not in _pendientes:
        raise HTTPException(status_code=400, detail="No hay plan pendiente de aprobación en este hilo.")

    resultado = _con_timeout(body.thread_id, aprobar_plan, body.thread_id, body.aprobado)
    if resultado["error"]:  # no se ha podido aplicar: el plan sigue pendiente y no se guarda nada
        return _a_ask_out(resultado)
    db.save_turn(body.thread_id, _pendientes.pop(body.thread_id), resultado["respuesta"])
    return _a_ask_out(resultado)


@app.get("/threads/{thread_id}/messages", response_model=list[MessageOut], tags=["historial"],
         dependencies=[Depends(require_api_key)])
def messages(thread_id: str, request: Request) -> list[MessageOut]:
    """Historial del hilo, en orden temporal."""
    request.state.thread_id = thread_id
    return [MessageOut(**m) for m in db.list_messages(thread_id)]
