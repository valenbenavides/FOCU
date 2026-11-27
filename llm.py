"""Capa de IA con Groq: texto, JSON y chat con herramientas, con reintentos y modelos de respaldo."""
import json
import os
import re
import time

# El proveedor principal se elige con LLM_PRINCIPAL (groq por defecto); el otro es el respaldo. Cada proveedor solo cuenta si tiene su clave.
# Los alias "-latest" siguen al modelo vigente aunque Google cambie los nombres.
PROVEEDORES = {
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai/", "clave": "GEMINI_API_KEY"},
    "groq": {"base_url": "https://api.groq.com/openai/v1", "clave": "GROQ_API_KEY"},
}
MODELO_GEMINI = os.environ.get("GEMINI_LLM_MODEL", "gemini-flash-latest")
MODELO_GEMINI_RESPALDO = os.environ.get("GEMINI_LLM_MODEL_RESPALDO", "gemini-flash-lite-latest")
MODELO_PRINCIPAL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
MODELO_RESPALDO = os.environ.get("GROQ_MODEL_RESPALDO", "openai/gpt-oss-20b")
MODELO_EXTRA_CHAT = os.environ.get("GROQ_MODEL_EXTRA_CHAT", "llama-3.3-70b-versatile")
MODELO_EXTRA_LECTURA = os.environ.get("GROQ_MODEL_EXTRA_LECTURA", "llama-3.1-8b-instant")

_clientes: dict = {}


def hay_ia() -> bool:
    """True si hay al menos un proveedor de IA con clave configurada."""
    return any(os.environ.get(p["clave"]) for p in PROVEEDORES.values())


def _candidatos(pares: list) -> list:
    """Pares (proveedor, modelo) sin repetir y solo de proveedores con clave."""
    return [p for p in dict.fromkeys(pares) if os.environ.get(PROVEEDORES[p[0]]["clave"])]


def _principal() -> str:
    """Proveedor que se intenta primero: LLM_PRINCIPAL=groq (por defecto) o gemini. El otro queda de respaldo."""
    return "gemini" if os.environ.get("LLM_PRINCIPAL", "groq").strip().lower() == "gemini" else "groq"


def _ordenar(grupos: dict) -> list:
    primero = _principal()
    otro = "groq" if primero == "gemini" else "gemini"
    return _candidatos(grupos[primero] + grupos[otro])


def modelos_chat() -> list:
    return _ordenar({
        "gemini": [("gemini", MODELO_GEMINI), ("gemini", MODELO_GEMINI_RESPALDO)],
        "groq": [("groq", MODELO_PRINCIPAL), ("groq", MODELO_RESPALDO), ("groq", MODELO_EXTRA_CHAT)]})


def modelos_extraccion() -> list:
    return _ordenar({
        "gemini": [("gemini", MODELO_GEMINI_RESPALDO), ("gemini", MODELO_GEMINI)],
        "groq": [("groq", MODELO_RESPALDO), ("groq", MODELO_PRINCIPAL), ("groq", MODELO_EXTRA_LECTURA)]})


def obtener_cliente(proveedor: str = "groq"):
    """Un cliente compartido por proveedor, creado la primera vez que se usa."""
    if proveedor not in _clientes:
        from openai import OpenAI
        cfg = PROVEEDORES[proveedor]
        # Sin reintentos propios del cliente (ya reintentamos aquí) y con tope de espera: por defecto el cliente
        # reintenta 2 veces y espera hasta 10 minutos, y el chat se quedaba en «Pensando…».
        _clientes[proveedor] = OpenAI(api_key=os.environ[cfg["clave"]], base_url=cfg["base_url"],
                                      timeout=float(os.environ.get("LLM_TIMEOUT", "25")), max_retries=0)
    return _clientes[proveedor]


def es_error_temporal(e: Exception) -> bool:
    """True si el error es de saturación o de límite de uso."""
    t = str(e).lower()
    return any(c in t for c in ("503", "429", "unavailable", "rate limit", "rate_limit",
                                "overloaded", "capacity"))


def _llamar(modelos=None, **kwargs):
    """Llama al modelo con 2 intentos y pasa al siguiente (de Gemini a Groq) si falla."""
    ultimo_error = None
    for proveedor, modelo in (modelos or modelos_chat()):
        for i in range(2):
            try:
                extra = {"reasoning_effort": "low"} if proveedor == "gemini" else {}  # menos «pensar» = más rápido
                return obtener_cliente(proveedor).chat.completions.create(model=modelo, **{**extra, **kwargs})
            except Exception as e:
                ultimo_error = e
                print(f"[llm] {proveedor}/{modelo} falló: {str(e)[:200]}")
                if es_error_temporal(e):
                    time.sleep(2 ** i)
                    continue
                break
    raise ultimo_error or RuntimeError("No hay ninguna IA configurada (falta GEMINI_API_KEY o GROQ_API_KEY).")


def generar_texto(prompt: str) -> str:
    r = _llamar(messages=[{"role": "user", "content": prompt}], temperature=0.4)
    return (r.choices[0].message.content or "").strip()


def generar_json(prompt: str) -> dict:
    """Pide una respuesta JSON y la devuelve como dict. ValueError si no es válida."""
    r = _llamar(modelos=modelos_extraccion(), messages=[{"role": "user", "content": prompt}],
                temperature=0, response_format={"type": "json_object"})
    texto = (r.choices[0].message.content or "").strip()
    texto = re.sub(r"^```(?:json)?|```$", "", texto, flags=re.M).strip()
    try:
        datos = json.loads(texto)
    except json.JSONDecodeError as e:
        raise ValueError(f"La IA no devolvió un JSON válido: {e}")
    if not isinstance(datos, dict):
        raise ValueError("La IA no devolvió un objeto JSON.")
    return datos


class RespuestaChat:
    def __init__(self, text: str):
        self.text = text


class ChatAgente:
    """Chat con herramientas: funciones es {nombre: callable} y esquemas están en formato OpenAI."""

    MAX_VUELTAS = 6

    def __init__(self, sistema: str, funciones: dict, esquemas: list):
        self.funciones = funciones
        self.esquemas = esquemas
        self._sistema = sistema
        self.mensajes = [{"role": "system", "content": sistema}]

    def _ejecutar(self, tc) -> dict | list:
        nombre = tc.function.name
        try:
            args = json.loads(tc.function.arguments or "{}")
        except json.JSONDecodeError:
            return {"error": "Argumentos inválidos."}
        if nombre not in self.funciones:
            return {"error": f"Herramienta desconocida: {nombre}"}
        try:
            return self.funciones[nombre](**args)
        except Exception as e:
            return {"error": f"Falló la herramienta {nombre}: {e}"}

    def send_message(self, texto: str) -> RespuestaChat:
        from schema import fecha_hora_texto
        # La fecha y la hora se renuevan en cada turno: el modelo no tiene reloj propio.
        self.mensajes[0]["content"] = (f"FECHA Y HORA ACTUAL: {fecha_hora_texto()}. Úsala siempre que te pregunten "
                                       f"por la fecha, la hora o el día, y para saber qué convocatorias ya cerraron.\n\n"
                                       + self._sistema)
        self.mensajes.append({"role": "user", "content": texto})
        inicio = len(self.mensajes) - 1
        try:
            for _ in range(self.MAX_VUELTAS):
                r = _llamar(messages=self.mensajes, tools=self.esquemas,
                            tool_choice="auto", temperature=0.3)
                msg = r.choices[0].message
                if not msg.tool_calls:
                    respuesta = (msg.content or "").strip()
                    self.mensajes.append({"role": "assistant", "content": respuesta})
                    return RespuestaChat(respuesta)

                self.mensajes.append({
                    "role": "assistant", "content": msg.content or "",
                    "tool_calls": [{"id": tc.id, "type": "function",
                                    "function": {"name": tc.function.name,
                                                 "arguments": tc.function.arguments or "{}"}}
                                   for tc in msg.tool_calls],
                })
                for tc in msg.tool_calls:
                    self.mensajes.append({
                        "role": "tool", "tool_call_id": tc.id,
                        "content": json.dumps(self._ejecutar(tc), ensure_ascii=False, default=str),
                    })
            return RespuestaChat("No logré completar la consulta. ¿Puedes reformular tu pregunta?")
        except Exception:
            del self.mensajes[inicio:]
            raise