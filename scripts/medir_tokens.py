"""Mide los tokens de Gemini que gasta un turno real del agente, y su coste.

Cuenta todas las llamadas a Gemini del turno: supervisor, especialistas, sintetizar y la generación del RAG
(todas pasan por google-genai). No usa la API ni Postgres: llama directamente a src/agent.py.

  python scripts/medir_tokens.py

Necesita GOOGLE_API_KEY en .env y el índice del RAG construido (python -m rag --index).
"""

import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from google.genai import models as genai_models  # noqa: E402

# Precio de gemini-3.1-flash-lite, en $ por millón de tokens (ai.google.dev/pricing)
PRECIO_ENTRADA = 0.25
PRECIO_SALIDA = 1.50

PREGUNTAS = [
    "¿Cuánto cuesta la entrada a la piscina de verano para adultos?",
    "¿Qué actividades hay este fin de semana y cuánto cuesta el abono de piscina?",
]

_uso = {"llamadas": 0, "entrada": 0, "salida": 0}
_generate_content = genai_models.Models.generate_content


def _contando(self, *args, **kwargs):
    """Igual que generate_content, pero suma los tokens de cada respuesta."""
    respuesta = _generate_content(self, *args, **kwargs)
    uso = getattr(respuesta, "usage_metadata", None)
    if uso is not None:
        _uso["llamadas"] += 1
        _uso["entrada"] += uso.prompt_token_count or 0
        # Los tokens de razonamiento, si los hay, se cobran como salida
        _uso["salida"] += (uso.candidates_token_count or 0) + (getattr(uso, "thoughts_token_count", 0) or 0)
    return respuesta


genai_models.Models.generate_content = _contando

from src.agent import aprobar_plan, procesar_turno  # noqa: E402


def medir(pregunta: str) -> dict:
    """Un turno completo (y el aprobar, si queda un plan pendiente), como un /ask con auto_aprobar=true."""
    _uso.update(llamadas=0, entrada=0, salida=0)
    thread_id = f"tokens-{uuid.uuid4().hex[:8]}"
    resultado = procesar_turno(pregunta, thread_id)
    if resultado["pendiente_hitl"]:
        resultado = aprobar_plan(thread_id, True)
    coste = _uso["entrada"] * PRECIO_ENTRADA / 1e6 + _uso["salida"] * PRECIO_SALIDA / 1e6
    return {**_uso, "coste": coste, "log": resultado["log"]}


if __name__ == "__main__":
    filas = []
    for pregunta in PREGUNTAS:
        m = medir(pregunta)
        filas.append(m)
        print(f"\n{pregunta}")
        print(f"  llamadas a Gemini: {m['llamadas']}  ·  entrada: {m['entrada']} tokens  ·  "
              f"salida: {m['salida']} tokens  ·  coste: {m['coste']:.6f} $")
        for linea in m["log"]:
            print(f"    {linea}")
    media = sum(f["coste"] for f in filas) / len(filas)
    print(f"\nCoste medio de un /ask: {media:.6f} $  (unas {1 / media:,.0f} preguntas por 1 $)")
