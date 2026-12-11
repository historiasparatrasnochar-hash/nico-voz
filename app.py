# -*- coding: utf-8 -*-
"""
NICO-CORE v2.0.0 // Backend Unificado Multi-Cliente (Cerebro Gemini + Postgres + Voz + Telegram + WhatsApp)
Reemplaza por completo Google Apps Script. Controlable desde NICO 5000 Desktop via /api/setup.
"""

from contextlib import asynccontextmanager
import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import edge_tts
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

SERVICE_VERSION = "2.0.0"
MAX_TG_MESSAGE_AGE_S = 180
HISTORY_MAX_TURNS = 10
DEFAULT_PUBLIC_BASE_URL = "https://nico-voz.onrender.com"
TG_API_BASE = "https://api.telegram.org/bot"
TG_FILE_BASE = "https://api.telegram.org/file/bot"
GEM_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

MODELOS_RESPALDO: Tuple[str, ...] = (
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.0-flash",
    "gemini-2.5-pro",
)

TENANT_ID_RE = re.compile(r"^[a-z0-9_-]{3,40}$")
TG_TOKEN_RE = re.compile(r"^\d{5,20}:[A-Za-z0-9_-]{20,100}$")
WA_PHONE_ID_RE = re.compile(r"^\d{5,30}$")
BAD_SECRET_CHARS_RE = re.compile(r"[\s\[\]<>\"']")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BREATH_ASSET_PATH = os.path.join(BASE_DIR, "respiro_suave.ogg")

logger = logging.getLogger("nico_core")
if not logger.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

_DB_READY = False

CATALOGO_VOCES: Dict[str, List[str]] = {
    "female": [
        "es-CO-SalomeNeural",
        "es-US-PalomaNeural",
        "es-MX-DaliaNeural",
        "es-VE-PaolaNeural",
        "es-AR-ElenaNeural",
        "es-ES-ElviraNeural",
    ],
    "male": [
        "es-CO-GonzaloNeural",
        "es-US-AlonsoNeural",
        "es-MX-JorgeNeural",
        "es-ES-AlvaroNeural",
        "es-AR-TomasNeural",
        "es-CL-LorenzoNeural",
    ],
}
ALL_VOICES = set(CATALOGO_VOCES["female"]) | set(CATALOGO_VOCES["male"])
FALLBACK_VOICE = {
    "female": "es-US-PalomaNeural",
    "male": "es-US-AlonsoNeural",
}

_ANY_BRACES_RE = re.compile(r"\{\{.*?\}\}")
_CLOSE_MARKERS = (
    "precio", "cuanto", "cuánto", "vale", "cuesta", "total", "pagar",
    "nequi", "daviplata", "bancolombia", "transferencia", "pse",
    "envio", "envío", "direccion", "dirección", "despacho", "despachar",
    "confirmar", "confirmo", "pedido", "orden", "stock", "unidades",
    "cop", "px-", "$",
)


# ==============================================================================
# CONFIGURACIÓN, CRIPTOGRAFÍA Y SEGURIDAD
# ==============================================================================

def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _public_base_url() -> str:
    return _env("PUBLIC_BASE_URL", DEFAULT_PUBLIC_BASE_URL).rstrip("/")


def _master_key_bytes() -> bytes:
    raw = _env("MASTER_KEY") or _env("ADMIN_SECRET")
    if not raw:
        raise RuntimeError("Falta ADMIN_SECRET o MASTER_KEY en variables de entorno.")
    return hashlib.sha256(raw.encode("utf-8")).digest()


def encrypt_secret(plaintext: str) -> str:
    clean = str(plaintext or "").strip()
    if not clean:
        return ""
    nonce = os.urandom(12)
    ciphertext = AESGCM(_master_key_bytes()).encrypt(nonce, clean.encode("utf-8"), None)
    return "v1:" + base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def decrypt_secret(encoded: Optional[str]) -> str:
    if not encoded:
        return ""
    raw = str(encoded).strip()
    if not raw.startswith("v1:"):
        return ""
    try:
        blob = base64.urlsafe_b64decode(raw[3:].encode("ascii"))
        if len(blob) < 28:
            return ""
        nonce, ciphertext = blob[:12], blob[12:]
        return AESGCM(_master_key_bytes()).decrypt(nonce, ciphertext, None).decode("utf-8")
    except Exception as exc:
        logger.error("Error descifrando secreto (¿cambió ADMIN_SECRET/MASTER_KEY?): %s", exc)
        return ""


def _hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _mask_hint(secret_val: str) -> str:
    if not secret_val or len(secret_val) < 8:
        return ""
    return f"{secret_val[:4]}...{secret_val[-4:]}"


def _derive_tg_webhook_secret(tenant_id: str) -> str:
    return hmac.new(
        _master_key_bytes(),
        f"tg-webhook:{tenant_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:48]


def _require_admin(x_admin_secret: Optional[str]) -> None:
    expected = _env("ADMIN_SECRET")
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="ADMIN_SECRET no está configurado en Environment de Render.",
        )
    provided = (x_admin_secret or "").strip()
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="ADMIN_SECRET inválido.")


def _validate_clean_token(value: Optional[str], field_name: str, min_len: int = 8) -> str:
    clean = str(value or "").strip()
    if not clean:
        return ""
    if BAD_SECRET_CHARS_RE.search(clean):
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} contiene espacios o caracteres inválidos (como corchetes). Pegalo limpio.",
        )
    if len(clean) < min_len:
        raise HTTPException(status_code=400, detail=f"{field_name} parece incompleto.")
    return clean


# ==============================================================================
# CAPA DE BASE DE DATOS (SUPABASE POSTGRESQL MULTI-CLIENTE)
# ==============================================================================

def _get_db_conn() -> psycopg.Connection:
    dsn = _env("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL no configurado en Environment de Render.")
    if not dsn.startswith(("postgres://", "postgresql://")):
        raise RuntimeError("DATABASE_URL inválida: debe empezar por postgresql:// (sin corchetes).")
    kwargs: Dict[str, Any] = {
        "connect_timeout": 10,
        "prepare_threshold": None,
        "row_factory": dict_row,
    }
    if "sslmode=" not in dsn.lower():
        kwargs["sslmode"] = "require"
    return psycopg.connect(dsn, **kwargs)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tenants (
    tenant_id TEXT PRIMARY KEY,
    business_name TEXT NOT NULL,
    api_key_hash TEXT NOT NULL,
    telegram_token_enc TEXT NOT NULL DEFAULT '',
    telegram_bot_username TEXT NOT NULL DEFAULT '',
    whatsapp_token_enc TEXT NOT NULL DEFAULT '',
    whatsapp_phone_id TEXT NOT NULL DEFAULT '',
    whatsapp_verify_token TEXT NOT NULL DEFAULT '',
    whatsapp_app_secret_enc TEXT NOT NULL DEFAULT '',
    gemini_api_key_enc TEXT NOT NULL DEFAULT '',
    system_persona TEXT NOT NULL DEFAULT '',
    voice_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    voice_gender TEXT NOT NULL DEFAULT 'male',
    voice_name TEXT NOT NULL DEFAULT 'es-CO-GonzaloNeural',
    voice_rate TEXT NOT NULL DEFAULT '+3%',
    voice_pitch TEXT NOT NULL DEFAULT '+0Hz',
    voice_send_text BOOLEAN NOT NULL DEFAULT TRUE,
    group_mode BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS inventory (
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    referencia TEXT NOT NULL,
    precio_cop BIGINT NOT NULL CHECK (precio_cop >= 0),
    stock INTEGER NOT NULL CHECK (stock >= 0),
    gancho TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, referencia)
);

CREATE TABLE IF NOT EXISTS clients (
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    chat_key TEXT NOT NULL,
    cliente_label TEXT NOT NULL DEFAULT '',
    estilo TEXT NOT NULL DEFAULT '',
    gustos TEXT NOT NULL DEFAULT '',
    estado_pedido TEXT NOT NULL DEFAULT 'Explorando',
    gancho_regreso TEXT NOT NULL DEFAULT '',
    ultima_actividad TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, chat_key)
);

CREATE TABLE IF NOT EXISTS chat_history (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    chat_key TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'model')),
    message TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_chat_history_lookup
    ON chat_history (tenant_id, chat_key, id DESC);

CREATE TABLE IF NOT EXISTS sales_alerts (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    chat_key TEXT NOT NULL,
    cliente_label TEXT NOT NULL,
    resumen TEXT NOT NULL,
    estado TEXT NOT NULL DEFAULT 'PENDIENTE',
    orden_id TEXT NOT NULL DEFAULT '',
    sede TEXT NOT NULL DEFAULT 'COLOMBIA',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sales_alerts_tenant
    ON sales_alerts (tenant_id, id DESC);

CREATE TABLE IF NOT EXISTS processed_events (
    tenant_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, event_key)
);

CREATE TABLE IF NOT EXISTS error_logs (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'SYSTEM',
    origen TEXT NOT NULL,
    detalle TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


def init_db_sync() -> bool:
    global _DB_READY
    if not _env("DATABASE_URL"):
        logger.warning("DATABASE_URL aún no está configurada. Esperando variable en Render.")
        _DB_READY = False
        return False
    try:
        with _get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(SCHEMA_SQL)
            conn.commit()
        _DB_READY = True
        logger.info("Base de datos PostgreSQL inicializada y lista.")
        return True
    except Exception as exc:
        _DB_READY = False
        logger.error("Error inicializando PostgreSQL: %s", exc)
        return False


def _ensure_db_sync() -> None:
    if not _DB_READY and not init_db_sync():
        raise HTTPException(
            status_code=503,
            detail="Base de datos no conectada. Verificá DATABASE_URL en Render.",
        )


def db_log_error_sync(tenant_id: str, origen: str, detalle: str) -> None:
    logger.error("[%s][%s] %s", tenant_id, origen, detalle[:500])
    if not _DB_READY:
        return
    try:
        with _get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO error_logs (tenant_id, origen, detalle) VALUES (%s, %s, %s)",
                    (tenant_id, origen[:120], str(detalle)[:1500]),
                )
            conn.commit()
    except Exception:
        pass


def db_mark_event_processed_sync(tenant_id: str, event_key: str) -> bool:
    """Retorna True si el evento YA fue procesado; False si es nuevo (y lo registra atómicamente)."""
    if not event_key:
        return False
    with _get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO processed_events (tenant_id, event_key)
                VALUES (%s, %s)
                ON CONFLICT (tenant_id, event_key) DO NOTHING
                RETURNING event_key
                """,
                (tenant_id, event_key[:160]),
            )
            inserted = cur.fetchone() is not None
        conn.commit()
    return not inserted


def db_get_tenant_sync(tenant_id: str) -> Optional[Dict[str, Any]]:
    _ensure_db_sync()
    with _get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT tenant_id, business_name, api_key_hash,
                       telegram_token_enc, telegram_bot_username,
                       whatsapp_token_enc, whatsapp_phone_id,
                       whatsapp_verify_token, whatsapp_app_secret_enc,
                       gemini_api_key_enc, system_persona,
                       voice_enabled, voice_gender, voice_name,
                       voice_rate, voice_pitch, voice_send_text,
                       group_mode, created_at, updated_at
                FROM tenants
                WHERE tenant_id = %s
                """,
                (tenant_id,),
            )
            return cur.fetchone()


def _require_tenant_auth_sync(
    tenant_id: str,
    x_admin_secret: Optional[str],
    x_tenant_key: Optional[str],
) -> Dict[str, Any]:
    tenant = db_get_tenant_sync(tenant_id)
    if not tenant:
        raise HTTPException(status_code=404, detail=f"Negocio '{tenant_id}' no existe.")
    admin_expected = _env("ADMIN_SECRET")
    if admin_expected and x_admin_secret and hmac.compare_digest(x_admin_secret.strip(), admin_expected):
        return tenant
    if x_tenant_key and hmac.compare_digest(_hash_api_key(x_tenant_key.strip()), tenant["api_key_hash"]):
        return tenant
    raise HTTPException(status_code=401, detail="No autorizado para este negocio.")


def format_cop(valor: int) -> str:
    return "$" + f"{int(valor):,}".replace(",", ".") + " COP"


def db_read_inventory_text_sync(tenant_id: str) -> Tuple[str, List[str]]:
    with _get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT referencia, precio_cop, stock, gancho
                FROM inventory
                WHERE tenant_id = %s AND stock > 0
                ORDER BY referencia ASC
                """,
                (tenant_id,),
            )
            rows = cur.fetchall()
    if not rows:
        return "Sin stock cargado todavía.", []
    lines: List[str] = []
    keywords: List[str] = []
    for r in rows:
        ref = str(r["referencia"])
        lines.append(
            f"- {ref}: {format_cop(int(r['precio_cop']))} | Stock: {int(r['stock'])} uds | {r['gancho']}"
        )
        ref_low = ref.lower()
        keywords.append(ref_low)
        for word in ref_low.split():
            if len(word) >= 4:
                keywords.append(word)
    return "\n".join(lines), list(dict.fromkeys(keywords))


def db_get_client_memory_sync(tenant_id: str, chat_key: str) -> str:
    with _get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT estilo, gustos, estado_pedido, gancho_regreso
                FROM clients
                WHERE tenant_id = %s AND chat_key = %s
                """,
                (tenant_id, chat_key),
            )
            row = cur.fetchone()
    if not row:
        return "Cliente nuevo."
    return (
        f"Estilo: {row['estilo']} | Gustos: {row['gustos']} | "
        f"Estado: {row['estado_pedido']} | Gancho previo: {row['gancho_regreso']}"
    )


def db_read_history_sync(tenant_id: str, chat_key: str, max_turns: int = HISTORY_MAX_TURNS) -> List[Dict[str, str]]:
    with _get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT role, message
                FROM chat_history
                WHERE tenant_id = %s AND chat_key = %s
                ORDER BY id DESC
                LIMIT %s
                """,
                (tenant_id, chat_key, max_turns),
            )
            rows = cur.fetchall()
    rows.reverse()
    return [{"role": str(r["role"]), "text": str(r["message"])[:1200]} for r in rows]


def db_save_turn_and_memory_sync(
    tenant_id: str,
    chat_key: str,
    cliente_label: str,
    user_text: str,
    model_text: str,
    ia: Dict[str, Any],
) -> None:
    estilo_raw = ia.get("estilo", "")
    gustos_raw = ia.get("gustos", "")
    estilo = ", ".join(estilo_raw) if isinstance(estilo_raw, list) else str(estilo_raw or "")
    gustos = ", ".join(gustos_raw) if isinstance(gustos_raw, list) else str(gustos_raw or "")
    estado = str(ia.get("estado_pedido") or "Explorando")[:80]
    gancho = str(ia.get("gancho_regreso") or "")[:300]
    alerta = bool(ia.get("alerta_venta"))
    resumen_alerta = str(ia.get("resumen_alerta") or "Cliente listo para compra")[:600]

    with _get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO chat_history (tenant_id, chat_key, role, message) VALUES (%s, %s, 'user', %s)",
                (tenant_id, chat_key, user_text[:1500]),
            )
            cur.execute(
                "INSERT INTO chat_history (tenant_id, chat_key, role, message) VALUES (%s, %s, 'model', %s)",
                (tenant_id, chat_key, model_text[:1500]),
            )
            cur.execute(
                """
                INSERT INTO clients (tenant_id, chat_key, cliente_label, estilo, gustos, estado_pedido, gancho_regreso, ultima_actividad)
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (tenant_id, chat_key) DO UPDATE SET
                    cliente_label = EXCLUDED.cliente_label,
                    estilo = EXCLUDED.estilo,
                    gustos = EXCLUDED.gustos,
                    estado_pedido = EXCLUDED.estado_pedido,
                    gancho_regreso = EXCLUDED.gancho_regreso,
                    ultima_actividad = NOW()
                """,
                (tenant_id, chat_key, cliente_label[:160], estilo[:160], gustos[:300], estado, gancho),
            )
            if alerta:
                cur.execute(
                    """
                    INSERT INTO sales_alerts (tenant_id, chat_key, cliente_label, resumen, estado, sede)
                    VALUES (%s, %s, %s, %s, 'PENDIENTE', 'COLOMBIA')
                    """,
                    (tenant_id, chat_key, cliente_label[:160], resumen_alerta),
                )
        conn.commit()


# ==============================================================================
# CEREBRO COMERCIAL NICO 5000 (GEMINI MULTI-MODELO + MULTIMODAL)
# ==============================================================================

def _parse_gemini_json(raw_text: str) -> Optional[Dict[str, Any]]:
    clean = re.sub(r"^```json\s*|^```\s*|\s*```$", "", str(raw_text or "").strip(), flags=re.I).strip()
    if not clean:
        return None
    try:
        obj = json.loads(clean)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    ini = clean.find("{")
    fin = clean.rfind("}")
    if ini != -1 and fin > ini:
        try:
            sub = json.loads(clean[ini : fin + 1])
            if isinstance(sub, dict):
                return sub
        except json.JSONDecodeError:
            pass
    return {
        "respuesta_cliente": clean[:3500],
        "estilo": "Natural",
        "gustos": "",
        "estado_pedido": "Explorando",
        "gancho_regreso": "",
        "alerta_venta": False,
        "resumen_alerta": "",
    }


def _build_system_prompt(
    tenant: Dict[str, Any],
    inventario_texto: str,
    memoria_cliente: str,
    cliente_label: str,
) -> str:
    biz = str(tenant.get("business_name") or "PlaXebo39").strip()
    gender = str(tenant.get("voice_gender") or "male").lower()
    custom_persona = str(tenant.get("system_persona") or "").strip()

    if gender == "female":
        identidad = (
            f"IDENTIDAD ACTIVA (100% FEMENINA): Eres Nicole (te dicen Nico), asesora comercial estrella de {biz} en Colombia. "
            'Hablas SIEMPRE en femenino ("lista", "conectada", "segura", "encantada") en español colombiano natural, cálido y magnético.'
        )
    else:
        identidad = (
            f"IDENTIDAD ACTIVA (100% MASCULINA): Eres NICO 5000, parcero cerrador estrella de {biz} en Colombia. "
            'Hablas SIEMPRE en masculino ("listo", "conectado", "firme", "seguro") en español paisa natural, carismático y elegante.'
        )

    blocks = [
        identidad,
        "",
        "CEREBRO MAESTRO DE NEUROPSICOLOGÍA DE VENTAS (CULEBRERO PAISA 2.0 + EQUIPO PUL):",
        "1. SISTEMA 1 PRIMERO (EMOCIÓN Y ESTATUS) -> SISTEMA 2 DESPUÉS (LÓGICA): despierta deseo y valor antes de datos fríos. Cero fichas técnicas largas salvo que el cliente pida especificaciones exactas.",
        "2. ESPEJO DE TRATO Y CALIDEZ HUMANA: adapta tu energía a la del cliente (chispa paisa medida si viene relajado; respeto ágil si viene formal). Jamás suenes a robot ni respondas en inglés.",
        "3. CONTINUIDAD OBLIGATORIA: si ya hubo mensajes en el historial, PROHIBIDO volver a saludar o presentarte; reacciona directo a lo que dijo el cliente y cierra SIEMPRE con UNA pregunta concreta que avance la venta.",
        "4. SPIN + STRAIGHT LINE + CIALDINI: perfila rápido, reencuadra objeciones sin inventar descuentos no autorizados, y menciona escasez real únicamente si el stock en inventario es <= 3.",
        "5. BLINDAJE DE CAJA EN COP: NUNCA inventes referencias, precios ni stock fuera del inventario vivo abajo. Cuando el cliente confirme compra, quiera separar o pida datos de pago/envío, marca alerta_venta=true con resumen exacto.",
        "6. FORMATO LISTO PARA VOZ Y TEXTO: párrafos cortos y fluidos (máximo 3 a 5 líneas claras) sin tablas ni exceso de asteriscos.",
    ]
    if custom_persona:
        blocks.extend(["", "INSTRUCCIONES ESPECÍFICAS DEL NEGOCIO:", custom_persona])

    blocks.extend([
        "",
        "INVENTARIO VIVO EN COP (ÚNICA FUENTE DE VERDAD):",
        inventario_texto,
        "",
        f"MEMORIA PERSISTENTE DEL CLIENTE ({cliente_label}):",
        memoria_cliente,
        "",
        "RESPONDE EXCLUSIVAMENTE UN OBJETO JSON VÁLIDO con estas claves exactas:",
        "{",
        '  "respuesta_cliente": "Tu respuesta natural con gancho y pregunta de avance",',
        '  "estilo": "Perfil corto del cliente (ej: Directo, Explorador, Caliente, Formal)",',
        '  "gustos": "Gustos o usos detectados",',
        '  "estado_pedido": "Explorando | Cotizando | Objeción | Listo para pago | Confirmado",',
        '  "gancho_regreso": "Siguiente paso concreto en 4-8 palabras",',
        '  "alerta_venta": false,',
        '  "resumen_alerta": "Solo si alerta_venta es true: referencia x cantidad, total COP y ciudad/datos"',
        "}",
    ])
    return "\n".join(blocks)


def _http_json_request(
    url: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout_s: int = 20,
) -> Tuple[int, str]:
    req_headers = {"User-Agent": f"nico-core/{SERVICE_VERSION}"}
    if headers:
        req_headers.update(headers)
    data_bytes = None
    if payload is not None:
        data_bytes = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url=url, data=data_bytes, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


def query_gemini_sync(
    tenant: Dict[str, Any],
    inventario_texto: str,
    memoria_cliente: str,
    historial: List[Dict[str, str]],
    texto_cliente: str,
    audio_b64: Optional[str],
    imagen_b64: Optional[str],
    cliente_label: str,
    audio_mime: str = "audio/ogg",
    image_mime: str = "image/jpeg",
) -> Dict[str, Any]:
    tenant_id = tenant["tenant_id"]
    biz = tenant["business_name"]
    api_key = decrypt_secret(tenant.get("gemini_api_key_enc")) or _env("GEMINI_API_KEY")
    if not api_key:
        db_log_error_sync(tenant_id, "query_gemini", "Falta GEMINI_API_KEY (ni en negocio ni en Render).")
        return {
            "respuesta_cliente": f"¿Qué más pues, parce? Aquí firme en {biz}. Contame qué estás buscando hoy.",
            "alerta_venta": False,
        }

    prompt_sistema = _build_system_prompt(tenant, inventario_texto, memoria_cliente, cliente_label)
    contents: List[Dict[str, Any]] = []
    for turn in historial:
        txt = turn.get("text", "").strip()
        if not txt:
            continue
        role = "model" if turn.get("role") == "model" else "user"
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"][0]["text"] += "\n" + txt
        else:
            contents.append({"role": role, "parts": [{"text": txt}]})

    current_parts: List[Dict[str, Any]] = []
    if texto_cliente:
        current_parts.append({"text": texto_cliente})
    elif audio_b64:
        current_parts.append({"text": "El cliente envió una nota de voz. Escúchala y respóndele comercialmente."})
    elif imagen_b64:
        current_parts.append({"text": "El cliente envió una imagen. Analízala y respóndele según el catálogo."})

    if audio_b64:
        current_parts.append({"inlineData": {"mimeType": audio_mime or "audio/ogg", "data": audio_b64}})
    if imagen_b64:
        current_parts.append({"inlineData": {"mimeType": image_mime or "image/jpeg", "data": imagen_b64}})

    if contents and contents[-1]["role"] == "user":
        contents[-1]["parts"].extend(current_parts)
    else:
        contents.append({"role": "user", "parts": current_parts})

    body = {
        "systemInstruction": {"parts": [{"text": prompt_sistema}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.78,
            "maxOutputTokens": 2048,
            "responseMimeType": "application/json",
        },
    }

    queue = list(MODELOS_RESPALDO)
    tried: set[str] = set()
    errors: List[str] = []
    discovered = False

    while queue or not discovered:
        if not queue and not discovered:
            discovered = True
            try:
                code_l, txt_l = _http_json_request(
                    f"{GEM_API_BASE}?pageSize=100",
                    method="GET",
                    headers={"x-goog-api-key": api_key},
                    timeout_s=12,
                )
                if code_l == 200:
                    models_data = json.loads(txt_l).get("models", [])
                    for m in models_data:
                        nm = str(m.get("name") or "").replace("models/", "")
                        methods = m.get("supportedGenerationMethods") or []
                        if (
                            "generateContent" in methods
                            and nm.startswith("gemini")
                            and not re.search(r"image|tts|embed|imagen|veo|audio|live|gemma", nm, re.I)
                            and nm not in tried
                            and nm not in queue
                        ):
                            queue.append(nm)
            except Exception as exc:
                errors.append(f"list:{exc}")
            if not queue:
                break

        model = queue.pop(0)
        if not model or model in tried:
            continue
        tried.add(model)

        try:
            code, resp_txt = _http_json_request(
                f"{GEM_API_BASE}/{model}:generateContent",
                method="POST",
                payload=body,
                headers={"x-goog-api-key": api_key},
                timeout_s=28,
            )
            if code == 200:
                data = json.loads(resp_txt)
                cand0 = (data.get("candidates") or [{}])[0]
                parts = (cand0.get("content") or {}).get("parts") or []
                txt = "".join(
                    p["text"] for p in parts if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)
                ).strip()
                parsed = _parse_gemini_json(txt)
                if parsed and str(parsed.get("respuesta_cliente") or "").strip():
                    return parsed
                errors.append(f"{model}:empty({cand0.get('finishReason', 'NONE')})")
            else:
                errors.append(f"{model}:HTTP{code} {resp_txt[:120]}")
                if code in (401, 403):
                    break
        except Exception as exc:
            errors.append(f"{model}:{str(exc)[:100]}")

    db_log_error_sync(tenant_id, "query_gemini", "Sin respuesta: " + " | ".join(errors[:5]))
    return {
        "respuesta_cliente": f"Parce, aquí tengo disponible el catálogo vivo de {biz}:\n{inventario_texto}\n¿Cuál te llama más la atención?",
        "alerta_venta": False,
    }


# ==============================================================================
# MOTOR DE VOZ (EDGE-TTS + FFMPEG OPUS)
# ==============================================================================

def _cop_to_spoken(match: re.Match) -> str:
    raw_num = match.group(1).replace(".", "").replace(",", "")
    if not raw_num.isdigit():
        return match.group(0)
    val = int(raw_num)
    if val >= 1_000_000:
        m = val // 1_000_000
        rem = (val % 1_000_000) // 1000
        m_txt = "un millón" if m == 1 else f"{m} millones"
        return f"{m_txt} {rem} mil pesos" if rem > 0 else f"{m_txt} de pesos"
    if val >= 1000 and val % 1000 == 0:
        return f"{val // 1000} mil pesos"
    return f"{val} pesos"


def _parse_rate_num(r: str, default_val: int = 4) -> int:
    m = re.fullmatch(r"\s*([+-]?\d{1,2})\s*%?\s*", str(r or ""))
    return max(-15, min(20, int(m.group(1)))) if m else default_val


def _parse_pitch_num(p: str, default_val: int = 0) -> int:
    m = re.fullmatch(r"\s*([+-]?\d{1,2})\s*(?:Hz)?\s*", str(p or ""), flags=re.I)
    return max(-8, min(8, int(m.group(1)))) if m else default_val


def _normalize_voice_id(voice: str) -> Tuple[str, bool]:
    v = str(voice or "").strip()
    if v in ALL_VOICES:
        return v, (v in CATALOGO_VOCES["female"])
    low = v.lower()
    if any(k in low for k in ("gonzalo", "alonso", "jorge", "alvaro", "tomas", "lorenzo", "male")):
        return "es-CO-GonzaloNeural", False
    return "es-CO-SalomeNeural", True


def detect_turn_mode(raw_text: str, explicit_mode: Optional[str] = None) -> str:
    if explicit_mode in ("chat_mode", "close_mode"):
        return explicit_mode
    low = str(raw_text or "").lower()
    return "close_mode" if any(m in low for m in _CLOSE_MARKERS) else "chat_mode"


def clean_voice_text(text: str) -> str:
    raw = str(text or "")
    raw = re.sub(r"```[\s\S]*?```", " ", raw)
    raw = _ANY_BRACES_RE.sub(" ", raw)
    raw = re.sub(r"\[\s*RADAR\s*:[^\]]*\]", " ", raw, flags=re.I)
    raw = re.sub(r"\[[^\]]{1,90}\]", " ", raw)
    raw = re.sub(r"https?://\S+", " ", raw)
    raw = re.sub(r"[*_`~#<>|{}]+", "", raw)
    raw = re.sub(r"[\U00010000-\U0010ffff]", " ", raw)
    raw = re.sub(r"\$\s*([\d.,]+)\s*(?:COP|cop)?\b", _cop_to_spoken, raw)
    raw = re.sub(r"(\d+)\s*%", r"\1 por ciento", raw)
    raw = re.sub(r"\b(\d+)\s*[-–]\s*(\d+)\b", r"\1 a \2", raw)

    replacements = (
        (r"\bERP\b", "el sistema"),
        (r"\bCOP\b", "pesos"),
        (r"\buds\.?\b", "unidades"),
        (r"\bTG\b", "Telegram"),
        (r"\bWA\b", "WhatsApp"),
        (r"\bPlaXebo39\b", "Placebo treinta y nueve"),
        (r"\bNICO\s*5000\b", "Nico cinco mil"),
    )
    for pat, rep in replacements:
        raw = re.sub(pat, rep, raw, flags=re.I)

    raw = re.sub(r"\s*[—–]\s*", ", ", raw)
    raw = re.sub(r"(?m)^\s*[-•]\s+", "", raw)
    raw = re.sub(r"(?m)^\s*\d+\.\s+", "", raw)
    raw = re.sub(r",\s*,+", ",", raw)
    raw = re.sub(r"\s+([,.;:!?)])", r"\1", raw)
    raw = re.sub(r"\s+", " ", raw).strip()
    return raw[:1400]


def split_into_phrases(cleaned: str) -> List[str]:
    parts = re.split(r"(?<!\b\d\.)(?<!\b\d\d\.)(?<=[.!?…])\s+", cleaned.strip())
    phrases = [p.strip() for p in parts if p and p.strip()]
    return phrases if phrases else ([cleaned.strip()] if cleaned.strip() else [])


def prosodia_por_frase(
    phrase: str,
    base_rate: int,
    base_pitch: int,
    is_female: bool,
    idx: int,
    total: int,
    mode: str = "chat_mode",
) -> Tuple[str, str]:
    p_low = phrase.lower()
    r_delta, p_delta = 0, 0
    if mode == "close_mode":
        if "?" in phrase:
            r_delta, p_delta = 1, 1
        elif idx == total - 1 and total > 1:
            r_delta = -1
    else:
        if "?" in phrase or p_low.startswith(("qué ", "que ", "cómo ", "como ", "cuál ", "cual ")):
            r_delta, p_delta = 2, (2 if is_female else 1)
        elif "!" in phrase or any(k in p_low for k in ("chimba", "excelente", "de una", "firme", "joya")):
            r_delta, p_delta = 3, (2 if is_female else 1)
        elif any(k in p_low for k in ("cuidado", "ojo", "pero", "cuesta", "vale")):
            r_delta, p_delta = -2, -1
        if idx == total - 1 and total > 1:
            r_delta -= 1
    return f"{max(-15, min(22, base_rate + r_delta)):+d}%", f"{max(-8, min(8, base_pitch + p_delta)):+d}Hz"


def _safe_remove(path: str) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _get_duration_seconds(path: str) -> float:
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return round(max(1.0, float((proc.stdout or "").strip())), 2)
    except Exception:
        return 4.0


def _build_silence_ogg(out_path: str, duration_s: float) -> bool:
    dur = max(0.08, min(0.50, float(duration_s)))
    proc = subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", f"{dur:.2f}",
         "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1", out_path],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6, check=False,
    )
    return proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 80


def _build_subtle_breath_ogg(out_path: str, is_female: bool) -> bool:
    if os.path.exists(BREATH_ASSET_PATH) and os.path.getsize(BREATH_ASSET_PATH) > 100:
        cmd = ["ffmpeg", "-y", "-i", BREATH_ASSET_PATH, "-af",
               "volume=0.20,afade=t=in:st=0:d=0.10,afade=t=out:st=0.24:d=0.18",
               "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1", out_path]
    else:
        hp, lp = (450, 2500) if is_female else (340, 2000)
        af = f"highpass=f={hp},lowpass=f={lp},volume=0.04,afade=t=in:st=0:d=0.14,afade=t=out:st=0.22:d=0.20"
        cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i", "anoisesrc=d=0.40:c=pink:r=48000", "-af", af,
               "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1", out_path]
    proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8, check=False)
    return proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 100


def _master_mp3_to_opus(tmp_mp3: str, out_ogg: str, is_female: bool) -> bool:
    af_chain = (
        "highpass=f=85,equalizer=f=210:t=q:w=1.1:g=2.0,equalizer=f=4600:t=q:w=1.6:g=-2.2,equalizer=f=8500:t=q:w=1.2:g=1.2"
        if is_female
        else "highpass=f=70,equalizer=f=150:t=q:w=1.2:g=2.2,equalizer=f=4500:t=q:w=1.5:g=-2.2"
    )
    proc = subprocess.run(
        ["ffmpeg", "-y", "-i", tmp_mp3, "-af", af_chain,
         "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1", out_ogg],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12, check=False,
    )
    return proc.returncode == 0 and os.path.exists(out_ogg) and os.path.getsize(out_ogg) > 150


def _concat_opus_files(segment_files: List[str], final_ogg: str) -> bool:
    fd_lst, list_path = tempfile.mkstemp(prefix="nico_list_", suffix=".txt")
    os.close(fd_lst)
    try:
        with open(list_path, "w", encoding="utf-8") as lf:
            for sf in segment_files:
                safe_p = sf.replace("'", "'\\''")
                lf.write(f"file '{safe_p}'\n")
        proc = subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_path,
             "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", final_ogg],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False,
        )
        return proc.returncode == 0 and os.path.exists(final_ogg) and os.path.getsize(final_ogg) >= 200
    finally:
        _safe_remove(list_path)


async def _synth_phrase_opus_async(
    phrase: str, voice_id: str, rate: str, pitch: str, is_female: bool, out_ogg: str
) -> Tuple[bool, str]:
    fallback_id = FALLBACK_VOICE["female" if is_female else "male"]
    candidates = [voice_id] if voice_id == fallback_id else [voice_id, fallback_id]
    for cand_voice in candidates:
        for attempt in range(2):
            fd, tmp_mp3 = tempfile.mkstemp(prefix="nico_p_", suffix=".mp3")
            os.close(fd)
            try:
                comm = edge_tts.Communicate(text=phrase, voice=cand_voice, rate=rate, pitch=pitch)
                await asyncio.wait_for(comm.save(tmp_mp3), timeout=18.0)
                if os.path.exists(tmp_mp3) and os.path.getsize(tmp_mp3) > 150:
                    if await asyncio.to_thread(_master_mp3_to_opus, tmp_mp3, out_ogg, is_female):
                        return True, cand_voice
            except Exception:
                pass
            finally:
                _safe_remove(tmp_mp3)
            if attempt == 0:
                await asyncio.sleep(0.15)
    return False, voice_id


async def synthesize_ogg_internal(
    text: str,
    voice: str = "es-CO-GonzaloNeural",
    rate: str = "+3%",
    pitch: str = "+0Hz",
    breath_prob: float = 0.35,
    mode: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    turn_mode = detect_turn_mode(text, mode)
    cleaned = clean_voice_text(text)
    if not cleaned:
        return None
    phrases = split_into_phrases(cleaned)
    voice_id, is_female = _normalize_voice_id(voice)
    base_rate = _parse_rate_num(rate, 4)
    base_pitch = _parse_pitch_num(pitch, 0)
    prob = 0.0 if turn_mode == "close_mode" else max(0.0, min(0.60, float(breath_prob)))
    pause_s = 0.12 if turn_mode == "close_mode" else 0.22

    segment_files: List[str] = []
    temp_extras: List[str] = []
    breath_file = ""
    silence_file = ""
    voice_used = voice_id

    fd_out, final_ogg = tempfile.mkstemp(prefix="nico_final_", suffix=".ogg")
    os.close(fd_out)
    try:
        respiro_anterior = False
        total = len(phrases)
        for idx, ph in enumerate(phrases):
            r_str, p_str = prosodia_por_frase(ph, base_rate, base_pitch, is_female, idx, total, mode=turn_mode)
            fd_seg, seg_path = tempfile.mkstemp(prefix=f"nico_s{idx}_", suffix=".ogg")
            os.close(fd_seg)
            ok_ph, used_v = await _synth_phrase_opus_async(ph, voice_id, r_str, p_str, is_female, seg_path)
            if ok_ph:
                segment_files.append(seg_path)
                voice_used = used_v
            else:
                _safe_remove(seg_path)
                continue

            if idx < total - 1:
                if len(ph.split()) >= 4 and not respiro_anterior and prob > 0.0 and random.random() < prob:
                    if not breath_file:
                        fd_b, b_tmp = tempfile.mkstemp(prefix="nico_breath_", suffix=".ogg")
                        os.close(fd_b)
                        if await asyncio.to_thread(_build_subtle_breath_ogg, b_tmp, is_female):
                            breath_file = b_tmp
                            temp_extras.append(b_tmp)
                        else:
                            _safe_remove(b_tmp)
                    if breath_file:
                        segment_files.append(breath_file)
                        respiro_anterior = True
                        continue
                respiro_anterior = False
                if not silence_file:
                    fd_sil, s_tmp = tempfile.mkstemp(prefix="nico_sil_", suffix=".ogg")
                    os.close(fd_sil)
                    if await asyncio.to_thread(_build_silence_ogg, s_tmp, pause_s):
                        silence_file = s_tmp
                        temp_extras.append(s_tmp)
                    else:
                        _safe_remove(s_tmp)
                if silence_file:
                    segment_files.append(silence_file)

        if not segment_files:
            return None
        if len(segment_files) == 1:
            with open(segment_files[0], "rb") as src, open(final_ogg, "wb") as dst:
                dst.write(src.read())
        elif not await asyncio.to_thread(_concat_opus_files, segment_files, final_ogg):
            return None

        duration = await asyncio.to_thread(_get_duration_seconds, final_ogg)
        with open(final_ogg, "rb") as fh:
            raw_bytes = fh.read()
        return {
            "voice": voice_used,
            "mode": turn_mode,
            "phrases": total,
            "duration": duration,
            "ogg_bytes": raw_bytes,
            "ogg_base64": base64.b64encode(raw_bytes).decode("ascii"),
        }
    finally:
        for sf in set(segment_files):
            if sf not in temp_extras:
                _safe_remove(sf)
        for ex in temp_extras:
            _safe_remove(ex)
        _safe_remove(final_ogg)


# ==============================================================================
# CONECTORES TELEGRAM Y WHATSAPP CLOUD API
# ==============================================================================

def _send_telegram_text_sync(token: str, chat_id: str, text: str, reply_to_message_id: Optional[int] = None) -> bool:
    payload: Dict[str, Any] = {"chat_id": chat_id, "text": str(text or "")[:4000]}
    if reply_to_message_id:
        payload["reply_to_message_id"] = reply_to_message_id
    code, body = _http_json_request(f"{TG_API_BASE}{token}/sendMessage", method="POST", payload=payload, timeout_s=15)
    if code != 200:
        logger.warning("[TG-SEND] HTTP %s: %s", code, body[:200])
        return False
    return True


def _send_telegram_voice_sync(
    token: str, chat_id: str, ogg_bytes: bytes, reply_to_message_id: Optional[int] = None, caption: str = ""
) -> bool:
    boundary = f"----NicoCoreBoundary{int(time.time() * 1000)}"
    chunks: List[bytes] = []

    def _add_field(name: str, val: str) -> None:
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"))
        chunks.append(val.encode("utf-8") + b"\r\n")

    _add_field("chat_id", str(chat_id))
    if reply_to_message_id:
        _add_field("reply_to_message_id", str(reply_to_message_id))
    if caption:
        _add_field("caption", caption[:1000])

    chunks.append(f"--{boundary}\r\n".encode("ascii"))
    chunks.append(b'Content-Disposition: form-data; name="voice"; filename="nota_voz.ogg"\r\n')
    chunks.append(b"Content-Type: audio/ogg\r\n\r\n")
    chunks.append(ogg_bytes + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))

    req = urllib.request.Request(
        url=f"{TG_API_BASE}{token}/sendVoice",
        data=b"".join(chunks),
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status == 200
    except Exception as exc:
        logger.warning("[TG-VOICE] Error enviando nota de voz: %s", exc)
        return False


def _download_telegram_file_b64_sync(token: str, file_id: str) -> Optional[str]:
    code, raw = _http_json_request(
        f"{TG_API_BASE}{token}/getFile?file_id={urllib.parse.quote(file_id)}", method="GET", timeout_s=15
    )
    if code != 200:
        return None
    file_path = (json.loads(raw).get("result") or {}).get("file_path")
    if not file_path:
        return None
    req = urllib.request.Request(url=f"{TG_FILE_BASE}{token}/{file_path}", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw_bytes = resp.read()
        if not raw_bytes or len(raw_bytes) > 6 * 1024 * 1024:
            return None
        return base64.b64encode(raw_bytes).decode("ascii")
    except Exception:
        return None


def _send_whatsapp_text_sync(token: str, phone_number_id: str, to_number: str, text: str) -> bool:
    api_version = _env("WHATSAPP_API_VERSION", "v21.0")
    url = f"[https://graph.facebook.com/](https://graph.facebook.com/){api_version}/{phone_number_id}/messages"
    body = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_number,
        "type": "text",
        "text": {"preview_url": False, "body": str(text or "")[:3900]},
    }
    code, resp_body = _http_json_request(
        url, method="POST", payload=body, headers={"Authorization": f"Bearer {token}"}, timeout_s=15
    )
    if code not in (200, 201):
        logger.error("[WA-SEND] HTTP %s: %s", code, resp_body[:250])
        return False
    return True


def _download_whatsapp_media_b64_sync(token: str, media_id: str) -> Tuple[Optional[str], Optional[str]]:
    api_version = _env("WHATSAPP_API_VERSION", "v21.0")
    code, raw = _http_json_request(
        f"[https://graph.facebook.com/](https://graph.facebook.com/){api_version}/{media_id}",
        method="GET",
        headers={"Authorization": f"Bearer {token}"},
        timeout_s=15,
    )
    if code != 200:
        return None, None
    meta = json.loads(raw)
    dl_url = meta.get("url")
    mime = str(meta.get("mime_type") or "").split(";")[0].strip() or None
    if not dl_url:
        return None, None
    req = urllib.request.Request(url=dl_url, method="GET", headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw_bytes = resp.read()
        if not raw_bytes or len(raw_bytes) > 6 * 1024 * 1024:
            return None, None
        return base64.b64encode(raw_bytes).decode("ascii"), mime
    except Exception:
        return None, None


# ==============================================================================
# PROCESADORES ASÍNCRONOS EN SEGUNDO PLANO (TELEGRAM Y WHATSAPP)
# ==============================================================================

async def _process_telegram_update_async(tenant: Dict[str, Any], data: Dict[str, Any]) -> None:
    tenant_id = tenant["tenant_id"]
    tg_token = decrypt_secret(tenant.get("telegram_token_enc"))
    if not tg_token:
        return
    try:
        upd_id = data.get("update_id")
        if upd_id and await asyncio.to_thread(db_mark_event_processed_sync, tenant_id, f"TG:{upd_id}"):
            return
        msg = data.get("message")
        if not isinstance(msg, dict) or not msg.get("chat"):
            return
        if (msg.get("from") or {}).get("is_bot"):
            return
        msg_date = msg.get("date")
        if isinstance(msg_date, int) and (int(time.time()) - msg_date) > MAX_TG_MESSAGE_AGE_S:
            return

        chat = msg["chat"]
        chat_id = str(chat["id"])
        es_grupo = chat.get("type") in ("group", "supergroup")
        reply_msg_id = msg.get("message_id") if es_grupo else None
        sender_obj = msg.get("from") or {}
        nombre = f"{sender_obj.get('first_name', '')} {sender_obj.get('last_name', '')}".strip()
        user_tag = f"(@{sender_obj['username']})" if sender_obj.get("username") else ""
        cliente_label = f"{nombre} {user_tag}".strip() or chat_id
        texto = str(msg.get("text") or msg.get("caption") or "").strip()

        inv_txt, inv_keywords = await asyncio.to_thread(db_read_inventory_text_sync, tenant_id)
        if es_grupo:
            if not tenant.get("group_mode", True):
                return
            reply_to_bot = bool(((msg.get("reply_to_message") or {}).get("from") or {}).get("is_bot"))
            bot_user = str(tenant.get("telegram_bot_username") or "").lower()
            t_low = texto.lower()
            triggers = ["precio", "envio", "envío", "catalogo", "catálogo", "nico", tenant["business_name"].lower()] + inv_keywords
            if not reply_to_bot and not (bot_user and f"@{bot_user}" in t_low) and not any(k in t_low for k in triggers if k):
                return

        audio_b64 = None
        img_b64 = None
        if isinstance(msg.get("voice"), dict) and msg["voice"].get("file_id"):
            audio_b64 = await asyncio.to_thread(_download_telegram_file_b64_sync, tg_token, msg["voice"]["file_id"])
        elif isinstance(msg.get("photo"), list) and msg["photo"]:
            img_b64 = await asyncio.to_thread(_download_telegram_file_b64_sync, tg_token, msg["photo"][-1]["file_id"])

        if not texto and not audio_b64 and not img_b64:
            return

        chat_key = f"TG_{chat_id}"
        mem = await asyncio.to_thread(db_get_client_memory_sync, tenant_id, chat_key)
        hist = await asyncio.to_thread(db_read_history_sync, tenant_id, chat_key, HISTORY_MAX_TURNS)
        ia = await asyncio.to_thread(
            query_gemini_sync, tenant, inv_txt, mem, hist, texto, audio_b64, img_b64, cliente_label
        )
        reply = str(ia.get("respuesta_cliente") or "").strip() or (
            f"¿Qué más pues, parce? Aquí firme en {tenant['business_name']}. Contame qué buscás hoy."
        )
        entry_log = texto or ("[Nota de voz Telegram]" if audio_b64 else "[Imagen Telegram]")
        await asyncio.to_thread(db_save_turn_and_memory_sync, tenant_id, chat_key, cliente_label, entry_log, reply, ia)

        voice_sent = False
        if tenant.get("voice_enabled"):
            synth = await synthesize_ogg_internal(
                text=reply,
                voice=tenant.get("voice_name") or "es-CO-GonzaloNeural",
                rate=tenant.get("voice_rate") or "+3%",
                pitch=tenant.get("voice_pitch") or "+0Hz",
            )
            if synth and synth.get("ogg_bytes"):
                cap = reply if (tenant.get("voice_send_text", True) and len(reply) <= 900) else ""
                voice_sent = await asyncio.to_thread(
                    _send_telegram_voice_sync, tg_token, chat_id, synth["ogg_bytes"], reply_msg_id, cap
                )
                if voice_sent and tenant.get("voice_send_text", True) and not cap:
                    await asyncio.to_thread(_send_telegram_text_sync, tg_token, chat_id, reply, None)

        if not voice_sent:
            await asyncio.to_thread(_send_telegram_text_sync, tg_token, chat_id, reply, reply_msg_id)
    except Exception as exc:
        await asyncio.to_thread(db_log_error_sync, tenant_id, "tg_webhook", str(exc))


async def _process_whatsapp_payload_async(tenant: Dict[str, Any], payload: Dict[str, Any]) -> None:
    tenant_id = tenant["tenant_id"]
    wa_token = decrypt_secret(tenant.get("whatsapp_token_enc"))
    phone_id = str(tenant.get("whatsapp_phone_id") or "").strip()
    if not wa_token or not phone_id:
        await asyncio.to_thread(db_log_error_sync, tenant_id, "wa_webhook", "Faltan credenciales de WhatsApp en este negocio.")
        return

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value") or {}
            contacts_map: Dict[str, str] = {}
            for c in value.get("contacts", []):
                wa_id = str(c.get("wa_id") or "").strip()
                p_name = str((c.get("profile") or {}).get("name") or "").strip()
                if wa_id:
                    contacts_map[wa_id] = p_name

            for msg in value.get("messages", []):
                try:
                    sender = str(msg.get("from") or "").strip()
                    msg_id = str(msg.get("id") or "").strip()
                    msg_type = str(msg.get("type") or "unknown").strip()
                    if not sender:
                        continue
                    if msg_id and await asyncio.to_thread(db_mark_event_processed_sync, tenant_id, f"WA:{msg_id}"):
                        continue

                    sender_name = contacts_map.get(sender, "")
                    cliente_label = f"{sender_name} (WA {sender})" if sender_name else f"WA {sender}"
                    text_body = ""
                    audio_b64, audio_mime, img_b64, img_mime = None, "audio/ogg", None, "image/jpeg"

                    if msg_type == "text":
                        text_body = str((msg.get("text") or {}).get("body") or "").strip()
                    elif msg_type == "button":
                        text_body = str((msg.get("button") or {}).get("text") or "").strip()
                    elif msg_type == "interactive":
                        inter = msg.get("interactive") or {}
                        text_body = str(
                            (inter.get("button_reply") or {}).get("title")
                            or (inter.get("list_reply") or {}).get("title")
                            or ""
                        ).strip()
                    elif msg_type == "audio":
                        aid = str((msg.get("audio") or {}).get("id") or "").strip()
                        if aid:
                            audio_b64, m = await asyncio.to_thread(_download_whatsapp_media_b64_sync, wa_token, aid)
                            audio_mime = m or "audio/ogg"
                    elif msg_type == "image":
                        img_obj = msg.get("image") or {}
                        text_body = str(img_obj.get("caption") or "").strip()
                        iid = str(img_obj.get("id") or "").strip()
                        if iid:
                            img_b64, m = await asyncio.to_thread(_download_whatsapp_media_b64_sync, wa_token, iid)
                            img_mime = m or "image/jpeg"

                    if not text_body and not audio_b64 and not img_b64:
                        continue

                    chat_key = f"WA_{sender}"
                    inv_txt, _ = await asyncio.to_thread(db_read_inventory_text_sync, tenant_id)
                    mem = await asyncio.to_thread(db_get_client_memory_sync, tenant_id, chat_key)
                    hist = await asyncio.to_thread(db_read_history_sync, tenant_id, chat_key, HISTORY_MAX_TURNS)
                    ia = await asyncio.to_thread(
                        query_gemini_sync,
                        tenant, inv_txt, mem, hist, text_body, audio_b64, img_b64, cliente_label, audio_mime, img_mime,
                    )
                    reply = str(ia.get("respuesta_cliente") or "").strip() or (
                        f"¿Qué más pues, parce? Aquí firme en {tenant['business_name']}. Contame qué estás buscando."
                    )
                    entry_log = text_body or ("[Nota de voz WhatsApp]" if audio_b64 else "[Imagen WhatsApp]")
                    await asyncio.to_thread(db_save_turn_and_memory_sync, tenant_id, chat_key, cliente_label, entry_log, reply, ia)
                    await asyncio.to_thread(_send_whatsapp_text_sync, wa_token, phone_id, sender, reply)
                except Exception as exc:
                    await asyncio.to_thread(db_log_error_sync, tenant_id, "wa_msg", str(exc))


# ==============================================================================
# MODELOS PYDANTIC Y APLICACIÓN FASTAPI
# ==============================================================================

class TTSRequest(BaseModel):
    text: str
    voice: str = "es-CO-SalomeNeural"
    rate: str = "+4%"
    pitch: str = "+0Hz"
    breath_prob: float = 0.35
    mode: Optional[str] = None
    secret: Optional[str] = None


class SetupTenantRequest(BaseModel):
    tenant_id: str = Field(..., min_length=3, max_length=40)
    business_name: str = Field(..., min_length=2, max_length=120)
    telegram_token: Optional[str] = None
    whatsapp_token: Optional[str] = None
    whatsapp_phone_id: Optional[str] = None
    whatsapp_verify_token: Optional[str] = None
    whatsapp_app_secret: Optional[str] = None
    gemini_api_key: Optional[str] = None
    system_persona: Optional[str] = None
    voice_enabled: Optional[bool] = None
    voice_gender: Optional[str] = None
    voice_name: Optional[str] = None
    voice_rate: Optional[str] = None
    voice_pitch: Optional[str] = None
    voice_send_text: Optional[bool] = None
    group_mode: Optional[bool] = None
    rotate_tenant_key: bool = False


class InventoryItem(BaseModel):
    referencia: str = Field(..., min_length=1, max_length=120)
    precio_cop: int = Field(..., ge=0)
    stock: int = Field(..., ge=0)
    gancho: str = Field(default="", max_length=400)


class InventorySyncRequest(BaseModel):
    items: List[InventoryItem]


class ManualSendRequest(BaseModel):
    chat_key: str = Field(..., min_length=2, max_length=120)
    texto: str = Field(..., min_length=1, max_length=3900)
    as_voice: bool = False


class AlertUpdateRequest(BaseModel):
    estado: str = Field(..., min_length=2, max_length=40)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await asyncio.to_thread(init_db_sync)
    yield


app = FastAPI(title="NICO-CORE UNIFICADO", version=SERVICE_VERSION, lifespan=lifespan)


@app.get("/")
def root_status():
    return {
        "ok": True,
        "service": "nico-core",
        "version": SERVICE_VERSION,
        "status": "online",
        "db_ready": _DB_READY,
    }


@app.get("/health")
def health_check():
    """Usar esta URL en cron-job.org cada 10 min para mantener vivos Render y Supabase."""
    db_status = "disconnected"
    try:
        if not _DB_READY:
            init_db_sync()
        with _get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS alive")
                cur.fetchone()
        db_status = "connected"
    except Exception as exc:
        logger.error("[HEALTH] Fallo ping DB: %s", exc)
    return {
        "ok": db_status == "connected",
        "service": "nico-core",
        "version": SERVICE_VERSION,
        "db": db_status,
        "ts": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/voices")
def list_voices():
    return {"ok": True, "version": SERVICE_VERSION, "voices": CATALOGO_VOCES, "fallbacks": FALLBACK_VOICE}


@app.post("/tts")
async def synthesize_voice_endpoint(
    req: TTSRequest,
    x_voice_secret: Optional[str] = Header(default=None),
):
    voice_secret = _env("VOICE_SECRET")
    if voice_secret:
        provided = (req.secret or x_voice_secret or "").strip()
        if not provided or not hmac.compare_digest(provided, voice_secret):
            raise HTTPException(status_code=401, detail="No autorizado")
    res = await synthesize_ogg_internal(
        text=req.text, voice=req.voice, rate=req.rate, pitch=req.pitch, breath_prob=req.breath_prob, mode=req.mode
    )
    if not res:
        raise HTTPException(status_code=500, detail="No se pudo generar el audio.")
    return {
        "ok": True,
        "voice": res["voice"],
        "mode": res["mode"],
        "phrases": res["phrases"],
        "duration": res["duration"],
        "ogg_base64": res["ogg_base64"],
        "version": SERVICE_VERSION,
    }


# ==============================================================================
# ENDPOINT MAESTRO DE AUTOCONFIGURACIÓN (LLAMADO DESDE NICO 5000 PYQT6)
# ==============================================================================

def _setup_tenant_sync(req: SetupTenantRequest) -> Dict[str, Any]:
    _ensure_db_sync()
    tenant_id = req.tenant_id.strip().lower()
    if not TENANT_ID_RE.match(tenant_id):
        raise HTTPException(
            status_code=400,
            detail="tenant_id inválido: usá solo minúsculas, números, guion o guion bajo (3-40 caracteres).",
        )

    tg_token = _validate_clean_token(req.telegram_token, "telegram_token", min_len=25)
    if tg_token and not TG_TOKEN_RE.match(tg_token):
        raise HTTPException(status_code=400, detail="Formato de telegram_token inválido (debe ser numeros:codigo).")

    wa_token = _validate_clean_token(req.whatsapp_token, "whatsapp_token", min_len=20)
    wa_phone_id = _validate_clean_token(req.whatsapp_phone_id, "whatsapp_phone_id", min_len=5)
    if wa_phone_id and not WA_PHONE_ID_RE.match(wa_phone_id):
        raise HTTPException(status_code=400, detail="whatsapp_phone_id debe contener solo dígitos.")

    wa_verify = _validate_clean_token(req.whatsapp_verify_token, "whatsapp_verify_token", min_len=6)
    wa_app_secret = _validate_clean_token(req.whatsapp_app_secret, "whatsapp_app_secret", min_len=10)
    gem_key = _validate_clean_token(req.gemini_api_key, "gemini_api_key", min_len=15)

    existing = db_get_tenant_sync(tenant_id)
    new_plain_tenant_key: Optional[str] = None
    if not existing or req.rotate_tenant_key:
        new_plain_tenant_key = "nk_" + secrets.token_urlsafe(24)
        api_key_hash = _hash_api_key(new_plain_tenant_key)
    else:
        api_key_hash = existing["api_key_hash"]

    effective_tg = tg_token or (decrypt_secret(existing["telegram_token_enc"]) if existing else "")
    effective_wa_token = wa_token or (decrypt_secret(existing["whatsapp_token_enc"]) if existing else "")
    effective_wa_phone = wa_phone_id or (existing["whatsapp_phone_id"] if existing else "")
    effective_wa_verify = wa_verify or (existing["whatsapp_verify_token"] if existing else f"nico_{tenant_id}_{secrets.token_hex(4)}")
    effective_wa_secret_enc = encrypt_secret(wa_app_secret) if wa_app_secret else (existing["whatsapp_app_secret_enc"] if existing else "")
    effective_gem_enc = encrypt_secret(gem_key) if gem_key else (existing["gemini_api_key_enc"] if existing else "")

    bot_username = existing["telegram_bot_username"] if existing else ""
    base_url = _public_base_url()
    tg_webhook_url = f"{base_url}/webhook/tg/{tenant_id}"
    wa_webhook_url = f"{base_url}/webhook/wa/{tenant_id}"

    diagnostics: Dict[str, Any] = {
        "db": {"ok": True, "detail": "Conectado a Supabase PostgreSQL"},
        "ai": {"ok": bool(gem_key or effective_gem_enc or _env("GEMINI_API_KEY")), "detail": ""},
        "telegram": {"ok": False, "detail": "No configurado"},
        "whatsapp": {"ok": False, "detail": "No configurado"},
    }
    diagnostics["ai"]["detail"] = (
        "Llave Gemini lista (propia o central)" if diagnostics["ai"]["ok"] else "Falta GEMINI_API_KEY en negocio o Render"
    )

    if effective_tg:
        code_me, txt_me = _http_json_request(f"{TG_API_BASE}{effective_tg}/getMe", method="GET", timeout_s=12)
        if code_me == 200:
            me_json = json.loads(txt_me)
            bot_username = str((me_json.get("result") or {}).get("username") or "")
            secret_tok = _derive_tg_webhook_secret(tenant_id)
            code_wh, txt_wh = _http_json_request(
                f"{TG_API_BASE}{effective_tg}/setWebhook",
                method="POST",
                payload={"url": tg_webhook_url, "secret_token": secret_tok, "drop_pending_updates": True},
                timeout_s=15,
            )
            wh_ok = code_wh == 200 and json.loads(txt_wh).get("ok") is True
            diagnostics["telegram"] = {
                "ok": wh_ok,
                "bot_username": bot_username,
                "webhook_url": tg_webhook_url,
                "detail": f"Bot @{bot_username} conectado automáticamente" if wh_ok else f"Error setWebhook: {txt_wh[:160]}",
            }
        else:
            diagnostics["telegram"] = {"ok": False, "detail": f"Token de Telegram rechazado (HTTP {code_me})."}

    if effective_wa_token and effective_wa_phone:
        api_v = _env("WHATSAPP_API_VERSION", "v21.0")
        code_wa, txt_wa = _http_json_request(
            f"[https://graph.facebook.com/](https://graph.facebook.com/){api_v}/{effective_wa_phone}?fields=display_phone_number,verified_name",
            method="GET",
            headers={"Authorization": f"Bearer {effective_wa_token}"},
            timeout_s=12,
        )
        if code_wa == 200:
            wa_info = json.loads(txt_wa)
            diagnostics["whatsapp"] = {
                "ok": True,
                "display_phone_number": wa_info.get("display_phone_number", ""),
                "verified_name": wa_info.get("verified_name", ""),
                "webhook_url": wa_webhook_url,
                "verify_token": effective_wa_verify,
                "detail": f"Credenciales Meta válidas ({wa_info.get('display_phone_number', effective_wa_phone)})",
            }
        else:
            diagnostics["whatsapp"] = {
                "ok": False,
                "webhook_url": wa_webhook_url,
                "verify_token": effective_wa_verify,
                "detail": f"Meta rechazó token/Phone ID (HTTP {code_wa}): {txt_wa[:160]}",
            }

    voice_enabled = req.voice_enabled if req.voice_enabled is not None else (existing["voice_enabled"] if existing else False)
    voice_gender = (req.voice_gender or (existing["voice_gender"] if existing else "male")).lower()
    if voice_gender not in ("male", "female"):
        voice_gender = "male"
    voice_name = req.voice_name or (existing["voice_name"] if existing else ("es-CO-SalomeNeural" if voice_gender == "female" else "es-CO-GonzaloNeural"))
    voice_rate = req.voice_rate or (existing["voice_rate"] if existing else "+3%")
    voice_pitch = req.voice_pitch or (existing["voice_pitch"] if existing else "+0Hz")
    voice_send_text = req.voice_send_text if req.voice_send_text is not None else (existing["voice_send_text"] if existing else True)
    group_mode = req.group_mode if req.group_mode is not None else (existing["group_mode"] if existing else True)
    persona = req.system_persona if req.system_persona is not None else (existing["system_persona"] if existing else "")

    with _get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO tenants (
                    tenant_id, business_name, api_key_hash,
                    telegram_token_enc, telegram_bot_username,
                    whatsapp_token_enc, whatsapp_phone_id,
                    whatsapp_verify_token, whatsapp_app_secret_enc,
                    gemini_api_key_enc, system_persona,
                    voice_enabled, voice_gender, voice_name,
                    voice_rate, voice_pitch, voice_send_text,
                    group_mode, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW()
                )
                ON CONFLICT (tenant_id) DO UPDATE SET
                    business_name = EXCLUDED.business_name,
                    api_key_hash = EXCLUDED.api_key_hash,
                    telegram_token_enc = EXCLUDED.telegram_token_enc,
                    telegram_bot_username = EXCLUDED.telegram_bot_username,
                    whatsapp_token_enc = EXCLUDED.whatsapp_token_enc,
                    whatsapp_phone_id = EXCLUDED.whatsapp_phone_id,
                    whatsapp_verify_token = EXCLUDED.whatsapp_verify_token,
                    whatsapp_app_secret_enc = EXCLUDED.whatsapp_app_secret_enc,
                    gemini_api_key_enc = EXCLUDED.gemini_api_key_enc,
                    system_persona = EXCLUDED.system_persona,
                    voice_enabled = EXCLUDED.voice_enabled,
                    voice_gender = EXCLUDED.voice_gender,
                    voice_name = EXCLUDED.voice_name,
                    voice_rate = EXCLUDED.voice_rate,
                    voice_pitch = EXCLUDED.voice_pitch,
                    voice_send_text = EXCLUDED.voice_send_text,
                    group_mode = EXCLUDED.group_mode,
                    updated_at = NOW()
                """,
                (
                    tenant_id, req.business_name.strip(), api_key_hash,
                    encrypt_secret(effective_tg) if effective_tg else "",
                    bot_username,
                    encrypt_secret(effective_wa_token) if effective_wa_token else "",
                    effective_wa_phone,
                    effective_wa_verify,
                    effective_wa_secret_enc,
                    effective_gem_enc,
                    persona,
                    voice_enabled, voice_gender, voice_name, voice_rate, voice_pitch, voice_send_text,
                    group_mode,
                ),
            )
        conn.commit()

    out: Dict[str, Any] = {
        "ok": True,
        "tenant_id": tenant_id,
        "business_name": req.business_name.strip(),
        "diagnostics": diagnostics,
        "whatsapp_webhook_url": wa_webhook_url,
        "whatsapp_verify_token": effective_wa_verify,
        "telegram_webhook_url": tg_webhook_url,
        "version": SERVICE_VERSION,
    }
    if new_plain_tenant_key:
        out["tenant_key"] = new_plain_tenant_key
    return out


@app.post("/api/setup")
async def api_setup_tenant(
    req: SetupTenantRequest,
    x_admin_secret: Optional[str] = Header(default=None),
):
    _require_admin(x_admin_secret)
    return await asyncio.to_thread(_setup_tenant_sync, req)


# ==============================================================================
# API OPERATIVA DEL ERP DE ESCRITORIO (INVENTARIO, ESTADO, ALERTAS, ENVÍOS)
# ==============================================================================

@app.get("/api/tenant/{tenant_id}/state")
async def api_tenant_state(
    tenant_id: str,
    x_admin_secret: Optional[str] = Header(default=None),
    x_tenant_key: Optional[str] = Header(default=None),
):
    tid = tenant_id.strip().lower()
    tenant = await asyncio.to_thread(_require_tenant_auth_sync, tid, x_admin_secret, x_tenant_key)

    def _fetch() -> Dict[str, Any]:
        with _get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT referencia, precio_cop, stock, gancho, updated_at FROM inventory WHERE tenant_id = %s ORDER BY referencia ASC",
                    (tid,),
                )
                inv = cur.fetchall()
                cur.execute(
                    "SELECT chat_key, cliente_label, estilo, gustos, estado_pedido, gancho_regreso, ultima_actividad FROM clients WHERE tenant_id = %s ORDER BY ultima_actividad DESC LIMIT 100",
                    (tid,),
                )
                cli = cur.fetchall()
                cur.execute(
                    "SELECT id, chat_key, cliente_label, resumen, estado, orden_id, sede, created_at FROM sales_alerts WHERE tenant_id = %s ORDER BY id DESC LIMIT 100",
                    (tid,),
                )
                alerts = cur.fetchall()
        return {"inv": inv, "cli": cli, "alerts": alerts}

    data = await asyncio.to_thread(_fetch)
    return {
        "ok": True,
        "version": SERVICE_VERSION,
        "tenant": {
            "tenant_id": tenant["tenant_id"],
            "business_name": tenant["business_name"],
            "telegram_bot_username": tenant["telegram_bot_username"],
            "has_telegram": bool(tenant["telegram_token_enc"]),
            "has_whatsapp": bool(tenant["whatsapp_token_enc"] and tenant["whatsapp_phone_id"]),
            "whatsapp_phone_id": tenant["whatsapp_phone_id"],
            "whatsapp_verify_token": tenant["whatsapp_verify_token"],
            "voice_enabled": tenant["voice_enabled"],
            "voice_gender": tenant["voice_gender"],
            "voice_name": tenant["voice_name"],
            "voice_rate": tenant["voice_rate"],
            "voice_pitch": tenant["voice_pitch"],
        },
        "inventario": data["inv"],
        "clientes": data["cli"],
        "pedidos_alertas": data["alerts"],
    }


@app.post("/api/tenant/{tenant_id}/inventory")
async def api_sync_inventory(
    tenant_id: str,
    req: InventorySyncRequest,
    x_admin_secret: Optional[str] = Header(default=None),
    x_tenant_key: Optional[str] = Header(default=None),
):
    tid = tenant_id.strip().lower()
    await asyncio.to_thread(_require_tenant_auth_sync, tid, x_admin_secret, x_tenant_key)

    def _replace() -> int:
        with _get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM inventory WHERE tenant_id = %s", (tid,))
                for it in req.items:
                    cur.execute(
                        """
                        INSERT INTO inventory (tenant_id, referencia, precio_cop, stock, gancho, updated_at)
                        VALUES (%s, %s, %s, %s, %s, NOW())
                        ON CONFLICT (tenant_id, referencia) DO UPDATE SET
                            precio_cop = EXCLUDED.precio_cop,
                            stock = EXCLUDED.stock,
                            gancho = EXCLUDED.gancho,
                            updated_at = NOW()
                        """,
                        (tid, it.referencia.strip(), it.precio_cop, it.stock, it.gancho.strip()),
                    )
            conn.commit()
        return len(req.items)

    count = await asyncio.to_thread(_replace)
    return {"ok": True, "tenant_id": tid, "items_synced": count, "version": SERVICE_VERSION}


@app.post("/api/tenant/{tenant_id}/send")
async def api_manual_send(
    tenant_id: str,
    req: ManualSendRequest,
    x_admin_secret: Optional[str] = Header(default=None),
    x_tenant_key: Optional[str] = Header(default=None),
):
    tid = tenant_id.strip().lower()
    tenant = await asyncio.to_thread(_require_tenant_auth_sync, tid, x_admin_secret, x_tenant_key)
    chat_key = req.chat_key.strip()
    sent = False

    if chat_key.startswith("WA_"):
        wa_tok = decrypt_secret(tenant.get("whatsapp_token_enc"))
        phone_id = str(tenant.get("whatsapp_phone_id") or "").strip()
        if not wa_tok or not phone_id:
            raise HTTPException(status_code=400, detail="WhatsApp no configurado en este negocio.")
        sent = await asyncio.to_thread(_send_whatsapp_text_sync, wa_tok, phone_id, chat_key[3:], req.texto)
    else:
        tg_tok = decrypt_secret(tenant.get("telegram_token_enc"))
        if not tg_tok:
            raise HTTPException(status_code=400, detail="Telegram no configurado en este negocio.")
        tg_chat_id = chat_key[3:] if chat_key.startswith("TG_") else chat_key
        if req.as_voice:
            synth = await synthesize_ogg_internal(
                text=req.texto,
                voice=tenant.get("voice_name") or "es-CO-GonzaloNeural",
                rate=tenant.get("voice_rate") or "+3%",
                pitch=tenant.get("voice_pitch") or "+0Hz",
            )
            if synth and synth.get("ogg_bytes"):
                sent = await asyncio.to_thread(_send_telegram_voice_sync, tg_tok, tg_chat_id, synth["ogg_bytes"], None, req.texto[:900])
        if not sent:
            sent = await asyncio.to_thread(_send_telegram_text_sync, tg_tok, tg_chat_id, req.texto, None)

    if not sent:
        raise HTTPException(status_code=502, detail="No se pudo entregar el mensaje al canal externo.")

    def _log_turn() -> None:
        with _get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO chat_history (tenant_id, chat_key, role, message) VALUES (%s, %s, 'model', %s)",
                    (tid, chat_key, req.texto[:1500]),
                )
            conn.commit()

    await asyncio.to_thread(_log_turn)
    return {"ok": True, "chat_key": chat_key, "version": SERVICE_VERSION}


@app.post("/api/tenant/{tenant_id}/alerts/{alert_id}")
async def api_update_alert(
    tenant_id: str,
    alert_id: int,
    req: AlertUpdateRequest,
    x_admin_secret: Optional[str] = Header(default=None),
    x_tenant_key: Optional[str] = Header(default=None),
):
    tid = tenant_id.strip().lower()
    await asyncio.to_thread(_require_tenant_auth_sync, tid, x_admin_secret, x_tenant_key)

    def _upd() -> bool:
        with _get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE sales_alerts SET estado = %s WHERE id = %s AND tenant_id = %s RETURNING id",
                    (req.estado.strip().upper(), alert_id, tid),
                )
                ok = cur.fetchone() is not None
            conn.commit()
        return ok

    if not await asyncio.to_thread(_upd):
        raise HTTPException(status_code=404, detail="Alerta no encontrada.")
    return {"ok": True, "alert_id": alert_id, "estado": req.estado.strip().upper()}


# ==============================================================================
# WEBHOOKS MULTI-CLIENTE (TELEGRAM Y WHATSAPP)
# ==============================================================================

@app.post("/webhook/tg/{tenant_id}")
async def telegram_webhook_tenant(
    tenant_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
):
    tid = tenant_id.strip().lower()
    expected = _derive_tg_webhook_secret(tid)
    if not x_telegram_bot_api_secret_token or not hmac.compare_digest(x_telegram_bot_api_secret_token.strip(), expected):
        raise HTTPException(status_code=403, detail="Firma de Telegram inválida.")
    tenant = await asyncio.to_thread(db_get_tenant_sync, tid)
    if not tenant:
        raise HTTPException(status_code=404, detail="Negocio no encontrado.")
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON inválido.")
    if isinstance(payload, dict):
        background_tasks.add_task(_process_telegram_update_async, tenant, payload)
    return JSONResponse(content={"ok": True}, status_code=200)


def _verify_wa_sig(raw_body: bytes, sig_header: Optional[str], app_secret: str) -> bool:
    if not app_secret:
        return True
    if not sig_header or not sig_header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig_header.split("=", 1)[1].strip(), expected)


async def _handle_wa_verify(
    tid: str,
    hub_mode: Optional[str],
    hub_verify_token: Optional[str],
    hub_challenge: Optional[str],
) -> PlainTextResponse:
    expected = ""
    if _DB_READY or _env("DATABASE_URL"):
        try:
            tenant = await asyncio.to_thread(db_get_tenant_sync, tid)
            if tenant:
                expected = str(tenant.get("whatsapp_verify_token") or "").strip()
        except Exception:
            pass
    if not expected:
        expected = _env("VERIFY_TOKEN")
    if (
        expected
        and hub_mode == "subscribe"
        and hub_verify_token is not None
        and hub_challenge is not None
        and hmac.compare_digest(hub_verify_token, expected)
    ):
        return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Verificación de webhook fallida.")


async def _handle_wa_post(tid: str, request: Request, background_tasks: BackgroundTasks) -> JSONResponse:
    raw_body = await request.body()
    tenant = await asyncio.to_thread(db_get_tenant_sync, tid)
    if not tenant:
        return JSONResponse(content={"status": "tenant_not_configured"}, status_code=200)
    app_secret = decrypt_secret(tenant.get("whatsapp_app_secret_enc")) or _env("WHATSAPP_APP_SECRET")
    if not _verify_wa_sig(raw_body, request.headers.get("X-Hub-Signature-256"), app_secret):
        raise HTTPException(status_code=403, detail="Firma X-Hub-Signature-256 inválida.")
    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="JSON inválido.")
    if isinstance(payload, dict) and payload.get("object"):
        background_tasks.add_task(_process_whatsapp_payload_async, tenant, payload)
    return JSONResponse(content={"status": "ok"}, status_code=200)


@app.get("/webhook/wa/{tenant_id}")
async def whatsapp_webhook_verify_tenant(
    tenant_id: str,
    hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
):
    return await _handle_wa_verify(tenant_id.strip().lower(), hub_mode, hub_verify_token, hub_challenge)


@app.post("/webhook/wa/{tenant_id}")
async def whatsapp_webhook_receive_tenant(
    tenant_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
):
    return await _handle_wa_post(tenant_id.strip().lower(), request, background_tasks)


@app.get("/webhook")
async def whatsapp_webhook_verify_default(
    hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
):
    """Retrocompatibilidad: si Meta ya apunta a /webhook, usa DEFAULT_TENANT_ID (plaxebo39)."""
    default_tid = _env("DEFAULT_TENANT_ID", "plaxebo39").lower()
    return await _handle_wa_verify(default_tid, hub_mode, hub_verify_token, hub_challenge)


@app.post("/webhook")
async def whatsapp_webhook_receive_default(
    request: Request,
    background_tasks: BackgroundTasks,
):
    default_tid = _env("DEFAULT_TENANT_ID", "plaxebo39").lower()
    return await _handle_wa_post(default_tid, request, background_tasks)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))

# === FIN app.py ===
