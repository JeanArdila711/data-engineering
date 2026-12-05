"""Cliente delgado sobre Gemini. Nunca se usa directo en tests — se inyecta.

El modelo es config, no código (mismo criterio que decisión 7 para el
catálogo): el nombre exacto vive en GEMINI_MODEL_SUMMARY / GEMINI_MODEL_JUDGE,
confirmados en Task 0 contra el pricing vigente al momento de implementar.
"""

import json
import unicodedata
from dataclasses import dataclass, field

from google import genai
from google.genai import types


@dataclass(frozen=True)
class SummaryDraft:
    text: str
    quotes: list[str] = field(default_factory=list)


_SUMMARY_PROMPT = """Resumí este artículo en 2-3 líneas para un data engineer, mencionando: {tools}.
Devolvé JSON: {{"text": "resumen", "quotes": ["cita literal 1", "cita literal 2"]}}
Cada cita en "quotes" DEBE ser una copia exacta de un fragmento del documento — nunca la parafrasees.

Documento:
{document}"""

_TRANSLATE_PROMPT = """Traducí el siguiente texto al español. Mantené el sentido exacto, sin agregar ni quitar información.
No comentes la traducción, no expliques nada, no evalúes si el texto ya está en español — solo traducí.

Devolvé JSON: {{"translation": "texto traducido"}}

Texto:
{text}"""

_DISCOVERY_PROMPT = """Leé este artículo de ingeniería de datos. Identificá nombres de herramientas, \
frameworks o productos de datos mencionados que NO estén en esta lista conocida: {known}.

Ignorá nombres genéricos ("the platform", "our tool") y cualquier variante de los nombres conocidos \
(mayúsculas, alias, abreviaciones). Si no encontrás ninguno, devolvé una lista vacía.

Devolvé JSON: {{"candidates": ["nombre1", "nombre2"]}}

Artículo:
{document}"""

_GLOSSARY_TERM_PROMPT = """Leé este artículo de ingeniería de datos. Identificá términos técnicos \
específicos —patrones, mecanismos o jerga concreta de una herramienta— que NO estén en esta lista ya \
definida: {known}.

Buscá términos "chimbas": patrones reales y específicos (ej: "predicate pushdown", "consumer group", \
"DAG Factory"), nunca vocabulario genérico ("base de datos", "API", "pipeline"). Ignorá cualquier \
variante de los términos ya definidos (mayúsculas, plural, con o sin guiones). Si no encontrás ninguno, \
devolvé una lista vacía.

Devolvé JSON: {{"terminos": ["termino1", "termino2"]}}

Artículo:
{document}"""

_BLURB_PROMPT = """Sos el autor de una ruta de aprendizaje de ingeniería de datos. Explicale a la persona, \
en segunda persona y en español rioplatense neutro (voseo), por qué esta ruta tiene este orden \
para este objetivo desde este punto de partida.

Objetivo: {objetivo} — {descripcion}
Punto de partida: {partida}
Ya sabe (no hace falta enseñárselo): {sabidos}

La ruta, en orden, con lo que resuelve cada paso:
{nodos}

Reglas:
- 3 o 4 oraciones, máximo 600 caracteres.
- Explicá el porqué del orden (qué desbloquea qué), no lo describas paso por paso.
- Nombrá como mucho 3 conceptos, y SOLO de la lista de arriba, escritos exactamente igual.
- No nombres herramientas, productos ni conceptos que no estén en la lista.
- Sin saludos, sin títulos, sin viñetas.

Devolvé JSON: {{"texto": "..."}}"""


# Sin retry_options el SDK hace un solo intento, y el free tier corta por
# requests/minuto: una corrida normal lo supera y cada llamada siguiente
# fallaba al instante con 429. El backoff (5, 10, 20, 40, 60 s) cruza la
# ventana de un minuto.
# ponytail: un 429 por cuota diaria también reintenta ~2 min por llamada;
# si eso pasa, cortar las llamadas al LLM por el resto de la corrida.
_RETRY = types.HttpRetryOptions(attempts=6, initial_delay=5, max_delay=60, exp_base=2)

# Sin timeout, un request colgado tras el último 503 esperó hasta que el job
# murió por timeout-minutes (run 44116368498). Verificado en google-genai 2.19.0:
# HttpOptions.timeout va en milisegundos (_api_client.get_timeout_in_seconds lo
# divide por 1000) y es por fase de httpx (connect/read/write; sin streaming,
# en la práctica el tiempo hasta la respuesta) y por intento: viaja en cada request que _request_once
# manda y tenacity reintenta; httpx.TimeoutException cuenta como transitorio.
# 60 s cubre de sobra un resumen JSON de 2-3 líneas; el httpx.TimeoutException
# final cae en el try/except por ítem del caller (cuarentena).
# ponytail: peor caso por llamada ~6×60 s + ~135 s de backoff ≈ 8 min; si Gemini
# cuelga todos los requests, pocos ítems agotan el job. Tope por corrida si pasa.
_TIMEOUT_MS = 60_000


class GeminiClient:
    def __init__(self, api_key: str, summary_model: str, judge_model: str):
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(retry_options=_RETRY, timeout=_TIMEOUT_MS),
        )
        self._summary_model = summary_model
        self._judge_model = judge_model

    def draft_summary(self, document: str, tool_names: list[str]) -> SummaryDraft:
        response = self._client.models.generate_content(
            model=self._summary_model,
            contents=_SUMMARY_PROMPT.format(tools=", ".join(tool_names), document=document),
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        # response_mime_type fuerza JSON sin markdown/prosa alrededor — el modelo
        # todavía puede devolver texto vacío (bloqueo de seguridad, corte por
        # longitud); json.loads("") ya levanta JSONDecodeError con contexto claro.
        payload = json.loads(response.text)
        return SummaryDraft(text=payload["text"], quotes=payload.get("quotes", []))

    def judge_entailment(self, claim_quote: str, summary_text: str) -> bool:
        prompt = (
            f'¿La siguiente afirmación se sigue lógicamente de esta cita? '
            f'Respondé solo "si" o "no".\n\nCita: {claim_quote}\nAfirmación: {summary_text}'
        )
        response = self._client.models.generate_content(model=self._judge_model, contents=prompt)
        # El modelo contesta "Sí." con tilde: sin quitarla, un sí cuenta como no.
        answer = "".join(
            ch for ch in unicodedata.normalize("NFD", response.text) if not unicodedata.combining(ch)
        )
        return answer.strip().lower().startswith("si")

    def translate(self, text: str) -> str:
        # Sin response_mime_type, el modelo a veces respondía con meta-comentario
        # sobre la traducción ("el texto ya está en español...") en vez de
        # traducir — forzar JSON elimina esa clase de respuesta estructuralmente,
        # igual que en draft_summary.
        response = self._client.models.generate_content(
            model=self._summary_model,
            contents=_TRANSLATE_PROMPT.format(text=text),
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        payload = json.loads(response.text)
        return payload["translation"].strip()

    def extract_candidates(self, document: str, known_names: list[str]) -> list[str]:
        response = self._client.models.generate_content(
            model=self._summary_model,
            contents=_DISCOVERY_PROMPT.format(known=", ".join(known_names), document=document),
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        payload = json.loads(response.text)
        return payload.get("candidates", [])

    def extract_glossary_terms(self, document: str, known_terms: list[str]) -> list[str]:
        response = self._client.models.generate_content(
            model=self._summary_model,
            contents=_GLOSSARY_TERM_PROMPT.format(known=", ".join(known_terms), document=document),
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        payload = json.loads(response.text)
        return payload.get("terminos", [])

    def draft_route_blurb(
        self, objetivo: str, descripcion: str, partida: str,
        nodos: list[tuple[str, str]], sabidos: list[str],
    ) -> str:
        response = self._client.models.generate_content(
            model=self._summary_model,
            contents=_BLURB_PROMPT.format(
                objetivo=objetivo, descripcion=descripcion, partida=partida,
                sabidos=", ".join(sabidos) or "nada todavía",
                nodos="\n".join(f"- {nombre}: {resuelve}" for nombre, resuelve in nodos),
            ),
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        payload = json.loads(response.text)
        return str(payload["texto"]).strip()
