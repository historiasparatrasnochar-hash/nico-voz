# -*- coding: utf-8 -*-
"""
NICO-CORE v33.0 // Motor Multi-Cliente 24/7 (Ximena Zephyr / Nico Algieba + Quantico + Voz-Espejo + Doble API Failover)
(Supabase PostgreSQL + WhatsApp + Telegram + Gemini TTS Dirigido Zephyr/Algieba + Quantico 92% + Licencias)
Render + Docker + FastAPI + Gemini TTS + Edge-TTS + FFmpeg + Psycopg3 + AES-256-GCM
"""

import asyncio
import base64
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import hashlib
import hmac
import json
import logging
import os
import random
import re
import subprocess
import tempfile
import threading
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
from pydantic import BaseModel

try:
    from nico_payment_guard import build_strict_payment_prompt_rules, enforce_payment_guardrail
    RENDER_PAYMENT_GUARD_OK = True
except Exception:
    RENDER_PAYMENT_GUARD_OK = False
    def build_strict_payment_prompt_rules(accounts): return ''
    def enforce_payment_guardrail(reply_text, accounts, *, user_text='', persona_name='Ximena'): return reply_text, False, ''

try:
    from nico_brain_engine import (
        buscar_contexto_web_rubro,
        calcular_argumento_valor,
        consultar_inventario_inteligente,
        perfilar_cliente,
    )
    CLOUD_BRAIN_OK = True
except Exception:
    buscar_contexto_web_rubro = calcular_argumento_valor = consultar_inventario_inteligente = perfilar_cliente = None  # type: ignore
    CLOUD_BRAIN_OK = False

try:
    from quantico_profiler import QuanticoProfiler, VERBAL_INTENT_HARD_CAP
    CLOUD_QUANTICO_OK = True
except Exception:
    QuanticoProfiler = None  # type: ignore
    VERBAL_INTENT_HARD_CAP = 92.0
    CLOUD_QUANTICO_OK = False

SERVICE_VERSION = "33.0"
SERVICE_NAME = "nico-core"
app = FastAPI(title="NICO-CORE v33.0", version=SERVICE_VERSION)

logger = logging.getLogger("nico_core")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ASSETS_VOZ_DIR = os.path.join(BASE_DIR, "assets_voz")
BREATH_ASSET_PATH = os.path.join(BASE_DIR, "respiro_suave.ogg")

_WA_DEDUP_LOCK = threading.Lock()
_WA_SEEN_IDS: "OrderedDict[str, float]" = OrderedDict()

_GEMINI_TTS_LOCK = threading.Lock()
_GEMINI_TTS_COOLDOWN_UNTIL = 0.0
_GEMINI_KEY_COOLDOWNS: Dict[str, float] = {}
_GEMINI_FAILOVER_EVENTS: List[Dict[str, Any]] = []
_CLOUD_QUANTICO_INST: Optional[Any] = None
_CLOUD_QUANTICO_LOCK = threading.Lock()


def _get_cloud_quantico() -> Optional[Any]:
    global _CLOUD_QUANTICO_INST
    if not CLOUD_QUANTICO_OK or QuanticoProfiler is None:
        return None
    if _CLOUD_QUANTICO_INST is not None:
        return _CLOUD_QUANTICO_INST
    with _CLOUD_QUANTICO_LOCK:
        if _CLOUD_QUANTICO_INST is None:
            db_path = _env("QUANTICO_DB_PATH", "/tmp/quantico_cloud.db") or "/tmp/quantico_cloud.db"
            try:
                _CLOUD_QUANTICO_INST = QuanticoProfiler(db_path=db_path, default_persona="xime")
            except Exception as exc_q:
                logger.warning("[QUANTICO-CLOUD] No se pudo inicializar SQLite en %s: %s", db_path, exc_q)
                return None
    return _CLOUD_QUANTICO_INST

# ==============================================================================
# CONFIGURACION Y ENTORNO
# ==============================================================================

def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _public_base_url() -> str:
    return _env("RENDER_EXTERNAL_URL", "https://nico-voz.onrender.com").rstrip("/")


def _verify_admin_secret(provided: Optional[str]) -> None:
    expected = _env("ADMIN_SECRET")
    if not expected:
        raise HTTPException(status_code=500, detail="ADMIN_SECRET no configurado en el servidor")
    if not provided or not hmac.compare_digest(provided.strip(), expected):
        raise HTTPException(status_code=401, detail="No autorizado")


# ==============================================================================
# CIFRADO AES-256-GCM PARA TOKENS DE CLIENTES
# ==============================================================================

def _aes_key() -> bytes:
    seed = _env("ADMIN_SECRET") or "nico_core_fallback_key_2026"
    return hashlib.sha256(seed.encode("utf-8")).digest()


def encrypt_secret(plain: str) -> str:
    if not plain:
        return ""
    nonce = os.urandom(12)
    ct = AESGCM(_aes_key()).encrypt(nonce, plain.encode("utf-8"), None)
    return base64.b64encode(nonce + ct).decode("ascii")


def decrypt_secret(token_b64: str) -> str:
    if not token_b64:
        return ""
    try:
        raw = base64.b64decode(token_b64.encode("ascii"))
        nonce, ct = raw[:12], raw[12:]
        return AESGCM(_aes_key()).decrypt(nonce, ct, None).decode("utf-8")
    except Exception:
        return ""


# ==============================================================================
# BASE DE DATOS POSTGRESQL (SUPABASE) — CON MEMORIA PROSÓDICA PERSISTENTE
# ==============================================================================

@contextmanager
def get_db():
    db_url = _env("DATABASE_URL")
    if not db_url:
        raise RuntimeError("DATABASE_URL no configurado")
    conn = psycopg.connect(db_url, row_factory=dict_row, connect_timeout=10)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> bool:
    if not _env("DATABASE_URL"):
        logger.warning("[DB] DATABASE_URL no definido todavía.")
        return False
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tenants (
                        slug TEXT PRIMARY KEY,
                        business_name TEXT NOT NULL,
                        system_prompt TEXT DEFAULT '',
                        voice_id TEXT DEFAULT 'es-CO-SalomeNeural',
                        wa_phone_id TEXT DEFAULT '',
                        wa_token_enc TEXT DEFAULT '',
                        wa_verify_token TEXT DEFAULT 'nico5000_webhook_2026',
                        tg_token_enc TEXT DEFAULT '',
                        license_expires_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '365 days'),
                        warn_days INTEGER NOT NULL DEFAULT 7,
                        grace_days INTEGER NOT NULL DEFAULT 15,
                        active BOOLEAN NOT NULL DEFAULT TRUE,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );

                    CREATE TABLE IF NOT EXISTS inventory (
                        id SERIAL PRIMARY KEY,
                        tenant_slug TEXT NOT NULL REFERENCES tenants(slug) ON DELETE CASCADE,
                        sku TEXT NOT NULL,
                        name TEXT NOT NULL,
                        price_cop BIGINT NOT NULL DEFAULT 0,
                        stock INTEGER NOT NULL DEFAULT 0,
                        description TEXT DEFAULT '',
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE(tenant_slug, sku)
                    );

                    CREATE TABLE IF NOT EXISTS conversations (
                        id SERIAL PRIMARY KEY,
                        tenant_slug TEXT NOT NULL REFERENCES tenants(slug) ON DELETE CASCADE,
                        channel TEXT NOT NULL,
                        sender_id TEXT NOT NULL,
                        sender_name TEXT DEFAULT '',
                        role TEXT NOT NULL,
                        content TEXT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );

                    CREATE INDEX IF NOT EXISTS idx_conv_lookup
                        ON conversations(tenant_slug, channel, sender_id, created_at DESC);

                    CREATE TABLE IF NOT EXISTS alerts (
                        id SERIAL PRIMARY KEY,
                        tenant_slug TEXT NOT NULL REFERENCES tenants(slug) ON DELETE CASCADE,
                        channel TEXT NOT NULL,
                        sender_id TEXT NOT NULL,
                        sender_name TEXT DEFAULT '',
                        summary TEXT NOT NULL,
                        acknowledged BOOLEAN NOT NULL DEFAULT FALSE,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );

                    CREATE TABLE IF NOT EXISTS prosody_profiles (
                        tenant_slug TEXT PRIMARY KEY REFERENCES tenants(slug) ON DELETE CASCADE,
                        base_emotion TEXT NOT NULL DEFAULT 'complice',
                        rate_offset INTEGER NOT NULL DEFAULT 0,
                        pitch_offset INTEGER NOT NULL DEFAULT 0,
                        style_notes TEXT DEFAULT '',
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
        logger.info("[DB] Base de datos PostgreSQL inicializada y lista.")
        return True
    except Exception as exc:
        logger.error("[DB] Error inicializando PostgreSQL: %s", exc)
        return False


@app.on_event("startup")
def _on_startup():
    init_db()


# ==============================================================================
# MOTOR DE LICENCIAS ANUALES (7 DIAS AVISO + 15 DIAS GRACIA + BLOQUEO)
# ==============================================================================

def evaluate_license(tenant: Dict[str, Any]) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    expires_at = tenant.get("license_expires_at")
    if isinstance(expires_at, str):
        expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    if expires_at is None:
        expires_at = now + timedelta(days=365)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    warn_days = int(tenant.get("warn_days") or 7)
    grace_days = int(tenant.get("grace_days") or 15)
    delta_days = (expires_at - now).total_seconds() / 86400.0

    if not tenant.get("active", True):
        return {
            "status": "blocked",
            "allowed": False,
            "days_left": 0,
            "grace_days_left": 0,
            "expires_at": expires_at.isoformat(),
            "message": "Licencia suspendida por administración.",
        }

    if delta_days > warn_days:
        return {
            "status": "active",
            "allowed": True,
            "days_left": int(delta_days),
            "grace_days_left": grace_days,
            "expires_at": expires_at.isoformat(),
            "message": "Licencia activa.",
        }

    if delta_days >= 0:
        d_left = max(0, int(delta_days))
        return {
            "status": "warning",
            "allowed": True,
            "days_left": d_left,
            "grace_days_left": grace_days,
            "expires_at": expires_at.isoformat(),
            "message": f"Tu licencia anual vence en {d_left} día(s). Renueva a tiempo para evitar interrupciones.",
        }

    overdue_days = abs(delta_days)
    if overdue_days <= grace_days:
        g_left = max(0, int(grace_days - overdue_days))
        return {
            "status": "grace",
            "allowed": True,
            "days_left": 0,
            "grace_days_left": g_left,
            "expires_at": expires_at.isoformat(),
            "message": f"Licencia vencida. Tienes {g_left} día(s) de gracia antes del bloqueo total.",
        }

    return {
        "status": "blocked",
        "allowed": False,
        "days_left": 0,
        "grace_days_left": 0,
        "expires_at": expires_at.isoformat(),
        "message": "Licencia expirada y periodo de gracia finalizado. Renueva para reactivar el sistema.",
    }


# ==============================================================================
# MOTOR DE VOZ HÍBRIDO: GEMINI TTS ACTORAL + FALLBACK AUTOMÁTICO EDGE-TTS
# ==============================================================================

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

GEMINI_VOICES: Dict[str, List[str]] = {
    "female": ["Zephyr", "Aoede", "Leda", "Kore", "Callirrhoe", "Autonoe"],
    "male": ["Algieba", "Puck", "Orus", "Charon", "Fenrir", "Achird"],
}
GEMINI_VOICES_MAP = {
    v.lower(): v for grp in GEMINI_VOICES.values() for v in grp
}
GEMINI_TTS_DEFAULT_MODELS = [
    "gemini-2.5-flash-preview-tts",
]

ALL_VOICES = set(CATALOGO_VOCES["female"]) | set(CATALOGO_VOCES["male"])
FALLBACK_VOICE = {
    "female": "es-US-PalomaNeural",
    "male": "es-US-AlonsoNeural",
}

EMOTION_PROFILES: Dict[str, Dict[str, Any]] = {
    "entusiasmo": {
        "rate_delta": 6,
        "pitch_delta": 3,
        "eq_female": "highpass=f=85,equalizer=f=220:t=q:w=1.1:g=1.6,equalizer=f=3000:t=q:w=1.2:g=1.8,equalizer=f=4800:t=q:w=1.6:g=-1.8",
        "eq_male": "highpass=f=60,equalizer=f=135:t=q:w=1.1:g=2.8,equalizer=f=2800:t=q:w=1.2:g=1.4,equalizer=f=4600:t=q:w=1.5:g=-1.8",
    },
    "sensual": {
        "rate_delta": -4,
        "pitch_delta": -3,
        "eq_female": "highpass=f=75,equalizer=f=185:t=q:w=1.0:g=3.1,equalizer=f=950:t=q:w=1.2:g=-0.8,equalizer=f=4700:t=q:w=1.8:g=-3.2,equalizer=f=9200:t=q:w=1.1:g=2.1",
        "eq_male": "highpass=f=58,equalizer=f=125:t=q:w=1.1:g=3.2,equalizer=f=4400:t=q:w=1.6:g=-2.8,equalizer=f=8500:t=q:w=1.1:g=1.4",
    },
    "complice": {
        "rate_delta": 2,
        "pitch_delta": 0,
        "eq_female": "highpass=f=85,equalizer=f=200:t=q:w=1.1:g=2.4,equalizer=f=4600:t=q:w=1.6:g=-2.2,equalizer=f=8500:t=q:w=1.2:g=1.0",
        "eq_male": "highpass=f=60,equalizer=f=135:t=q:w=1.1:g=2.8,equalizer=f=4500:t=q:w=1.5:g=-2.2",
    },
    "pensativo": {
        "rate_delta": -5,
        "pitch_delta": -2,
        "eq_female": "highpass=f=85,equalizer=f=210:t=q:w=1.1:g=1.8,equalizer=f=4200:t=q:w=1.5:g=-2.6",
        "eq_male": "highpass=f=60,equalizer=f=135:t=q:w=1.1:g=2.5,equalizer=f=4000:t=q:w=1.5:g=-2.5",
    },
    "empatia": {
        "rate_delta": -6,
        "pitch_delta": -2,
        "eq_female": "highpass=f=85,equalizer=f=200:t=q:w=1.1:g=2.2,equalizer=f=4400:t=q:w=1.6:g=-2.8",
        "eq_male": "highpass=f=60,equalizer=f=130:t=q:w=1.1:g=2.8,equalizer=f=4200:t=q:w=1.5:g=-2.6",
    },
    "cierre": {
        "rate_delta": 0,
        "pitch_delta": -1,
        "eq_female": "highpass=f=90,equalizer=f=210:t=q:w=1.1:g=1.6,equalizer=f=2600:t=q:w=1.2:g=1.2,equalizer=f=4600:t=q:w=1.6:g=-2.0",
        "eq_male": "highpass=f=62,equalizer=f=135:t=q:w=1.1:g=2.6,equalizer=f=2400:t=q:w=1.2:g=1.2,equalizer=f=4500:t=q:w=1.5:g=-2.0",
    },
    "alerta": {
        "rate_delta": 7,
        "pitch_delta": 2,
        "eq_female": "highpass=f=85,equalizer=f=220:t=q:w=1.1:g=1.6,equalizer=f=3000:t=q:w=1.2:g=1.8,equalizer=f=4800:t=q:w=1.6:g=-1.8",
        "eq_male": "highpass=f=65,equalizer=f=145:t=q:w=1.2:g=2.2,equalizer=f=2800:t=q:w=1.2:g=1.5,equalizer=f=4600:t=q:w=1.5:g=-1.8",
    },
    "neutral": {
        "rate_delta": 1,
        "pitch_delta": 0,
        "eq_female": "highpass=f=85,equalizer=f=210:t=q:w=1.1:g=2.0,equalizer=f=4600:t=q:w=1.6:g=-2.2,equalizer=f=8500:t=q:w=1.2:g=1.2",
        "eq_male": "highpass=f=60,equalizer=f=135:t=q:w=1.1:g=2.6,equalizer=f=4500:t=q:w=1.5:g=-2.2",
    },
}

_ANY_BRACES_RE = re.compile(r"\{\{.*?\}\}")
_EMO_TAG_RE = re.compile(r"\[\s*EMO\s*:\s*([a-zA-Z_]+)\s*\]", flags=re.I)
_CUE_TAG_RE = re.compile(r"\[\s*(RISA|HM|RESPIRO)\s*\]", flags=re.I)
_CLOSE_MARKERS = (
    "precio", "cuanto", "cuánto", "vale", "cuesta", "total", "pagar",
    "nequi", "daviplata", "bancolombia", "transferencia", "pse",
    "envio", "envío", "direccion", "dirección", "despacho", "despachar",
    "confirmar", "confirmo", "pedido", "orden", "stock", "unidades",
    "cop", "px-", "$",
)


class TTSRequest(BaseModel):
    text: Optional[str] = None
    texto: Optional[str] = None
    voice: str = "es-CO-SalomeNeural"
    voice_name: Optional[str] = None
    fallback_voice: Optional[str] = None
    gender: Optional[str] = None
    engine: Optional[str] = None
    gemini_voice: Optional[str] = None
    voice_mode: Optional[str] = None
    style_prompt: Optional[str] = None
    rate: str = "+4%"
    pitch: str = "+0Hz"
    emotion: Optional[str] = None
    cue: Optional[str] = None
    mode: Optional[str] = None
    format: Optional[str] = "ogg"
    secret: Optional[str] = None
    tenant_slug: Optional[str] = None


class ProsodyUpdateRequest(BaseModel):
    slug: str = "plaxebo39"
    base_emotion: str = "complice"
    rate_offset: int = 0
    pitch_offset: int = 0
    style_notes: str = ""


def _cop_to_spoken(match: re.Match) -> str:
    raw_num = match.group(1).replace(".", "").replace(",", "")
    if not raw_num.isdigit():
        return match.group(0)
    val = int(raw_num)
    if val >= 1_000_000:
        m = val // 1_000_000
        resto = val % 1_000_000
        miles = resto // 1000
        unidades = resto % 1000
        m_txt = "un millón" if m == 1 else f"{m} millones"
        if miles > 0 and unidades > 0:
            return f"{m_txt} {miles} mil {unidades} pesos"
        if miles > 0:
            return f"{m_txt} {miles} mil pesos"
        if unidades > 0:
            return f"{m_txt} {unidades} pesos"
        return f"{m_txt} de pesos"
    if val >= 1000:
        miles = val // 1000
        unidades = val % 1000
        pref = "mil" if miles == 1 else f"{miles} mil"
        if unidades > 0:
            return f"{pref} {unidades} pesos"
        return f"{pref} pesos"
    return f"{val} pesos"


def _parse_rate_num(r: str, default_val: int = 3) -> int:
    m = re.fullmatch(r"\s*([+-]?\d{1,2})\s*%?\s*", str(r or ""))
    return max(-15, min(20, int(m.group(1)))) if m else default_val


def _parse_pitch_num(p: str, default_val: int = 0) -> int:
    m = re.fullmatch(r"\s*([+-]?\d{1,2})\s*(?:Hz)?\s*", str(p or ""), flags=re.I)
    return max(-8, min(8, int(m.group(1)))) if m else default_val


def _normalize_voice_id(voice: str, gender_hint: Optional[str] = None) -> Tuple[str, bool]:
    v = str(voice or "").strip()
    if v in ALL_VOICES:
        return v, (v in CATALOGO_VOCES["female"])
    low = v.lower()
    if gender_hint:
        g_low = gender_hint.strip().lower()
        if g_low in ("male", "hombre", "m"):
            return "es-CO-GonzaloNeural", False
        if g_low in ("female", "mujer", "f"):
            return "es-CO-SalomeNeural", True
    if any(k in low for k in ("gonzalo", "alonso", "jorge", "alvaro", "tomas", "lorenzo", "male", "nico_m", "algieba", "puck", "charon", "fenrir", "orus")):
        return "es-CO-GonzaloNeural", False
    return "es-CO-SalomeNeural", True


def _resolve_gemini_voice(requested: Optional[str], is_female: bool) -> str:
    req_clean = str(requested or "").strip().lower()
    if req_clean in GEMINI_VOICES_MAP:
        return GEMINI_VOICES_MAP[req_clean]
    if is_female:
        env_v = _env("GEMINI_VOICE_FEMALE", "Zephyr").lower()
        return GEMINI_VOICES_MAP.get(env_v, "Zephyr")
    env_v = _env("GEMINI_VOICE_MALE", "Algieba").lower()
    return GEMINI_VOICES_MAP.get(env_v, "Algieba")


def _default_gemini_style_prompt(is_female: bool, voice_mode: str) -> str:
    mode = str(voice_mode or "alegre").strip().lower()
    if not is_female:
        if mode in ("coqueta", "coqueto", "encantador", "sensual"):
            return (
                "Actua como un hombre paisa de Medellin 100% varonil, firme, de pecho grave y sensualidad "
                "serena y segura (cero cursi, cero chillon, cero caricatura). Habla con aplomo de varon "
                "que sabe lo que quiere, con una pausa corta y respiro tranquilo antes del remate, bajando "
                "un poco el ritmo al final con calidez grave y complice que engancha a las mujeres. "
                "Di exactamente solo este texto:"
            )
        if mode in ("culebrera", "culebrero", "complice"):
            return (
                "Actua como un hombre paisa de Medellin varonil, astuto, sereno y con labia firme de "
                "culebrero fino (cero sobreactuado). Sonrisa contenida, pecho grave, ritmo fluido y "
                "seguridad masculina natural para cerrar con clase. Di exactamente solo este texto:"
            )
        if mode == "pensativo":
            return (
                "Actua como un hombre paisa de Medellin, pausado, analitico, sereno y directo, "
                "con pecho grave y claridad natural. Di exactamente solo este texto:"
            )
        if mode == "cierre":
            return (
                "Actua como un hombre paisa de Medellin, voz masculina grave, firme, tranquila y "
                "resolutiva, transmitiendo seguridad y confianza sin rodeos. Di exactamente solo este texto:"
            )
        return (
            "Actua como un hombre paisa de Medellin 100% varonil, de pecho grave, seguro, relajado "
            "y con atractivo masculino sereno (cero cursi ni exagerado). Empieza firme y cercano, "
            "haz una pausa breve natural y cierra con calidez masculina grave. Di exactamente solo este texto:"
        )

    # Ximena / Xime (femenina — calibracion V33 con Zephyr)
    if mode in ("consentida", "mimos", "sensual"):
        return (
            "Actua como Ximena, paisa de 20 anos de Medellin, voz tibia, dulce, tierna, picara y "
            "sensual con clase, con un toque mandon jugueton y media sonrisa. Haz una micro-pausa natural "
            "antes del remate coqueto sin exagerar ni sonar a locutora. Di exactamente solo este texto:"
        )
    if mode == "coqueta":
        return (
            "Actua como Ximena, paisa de 20 anos de Medellin, cercana, segura, dulce, picara y divertida. "
            "Tono complice, malicioso con elegancia y sonriente, como nota de voz real. "
            "Di exactamente solo este texto:"
        )
    if mode in ("culebrera", "complice"):
        return (
            "Actua como Ximena, paisa de 20 anos de Medellin, dulce, chispeante, encantadora y con "
            "picardia fina de culebrera de elite, cero call center. Di exactamente solo este texto:"
        )
    if mode == "pensativo":
        return (
            "Actua como Ximena, paisa de 20 anos de Medellin, reflexiva, cercana, con pausas naturales "
            "y sinceridad dulce. Di exactamente solo este texto:"
        )
    if mode == "empatia":
        return (
            "Actua como Ximena, paisa de 20 anos de Medellin, tierna, calida, tranquila y genuinamente "
            "empatica en tono suave y cercano. Di exactamente solo este texto:"
        )
    if mode == "alerta":
        return (
            "Actua como Ximena, paisa de 20 anos de Medellin, directa, firme, segura y con caracter claro "
            "sin perder clase. Di exactamente solo este texto:"
        )
    if mode == "cierre":
        return (
            "Actua como Ximena, paisa de 20 anos de Medellin, dulce pero mandona y segura de si misma, "
            "tono convincente, claro y resolutivo sin rogar. Di exactamente solo este texto:"
        )
    return (
        "Actua como Ximena, paisa de 20 anos de Medellin, dulce, alegre, agil, sonriente y muy real, "
        "cero exagerada ni caricatura. Que la chispa y la calidez se sientan desde la primera silaba. "
        "Di exactamente solo este texto:"
    )


def _get_gemini_api_keys() -> List[str]:
    """Orden estricto: GEMINI_API_KEY (principal) -> GEMINI_API_KEY_BACKUP (respaldo PRO) -> GEMINI_API_KEYS."""
    keys: List[str] = []
    for env_name in ("GEMINI_API_KEY", "GEMINI_API_KEY_BACKUP", "NICO_API_KEY_BACKUP"):
        val = _env(env_name)
        if val and val not in keys:
            keys.append(val)
    multi = _env("GEMINI_API_KEYS")
    if multi:
        for part in re.split(r"[\s,;]+", multi):
            k = part.strip()
            if k and k not in keys:
                keys.append(k)
    return keys


def _ordered_gemini_api_keys() -> List[str]:
    raw = _get_gemini_api_keys()
    if len(raw) <= 1:
        return raw
    now = time.time()
    ready = [k for k in raw if _GEMINI_KEY_COOLDOWNS.get(k, 0.0) <= now]
    cooled = [k for k in raw if _GEMINI_KEY_COOLDOWNS.get(k, 0.0) > now]
    return ready + cooled


def _mark_gemini_key_cooldown(api_key: str, status_code: int, source: str) -> None:
    cd = 3600 if status_code == 402 else (1800 if status_code in (401, 403) else (600 if status_code == 429 else 0))
    if cd <= 0:
        return
    _GEMINI_KEY_COOLDOWNS[api_key] = time.time() + cd
    masked = f"{api_key[:4]}...{api_key[-4:]}" if len(api_key) > 8 else "****"
    _GEMINI_FAILOVER_EVENTS.append({
        "ts": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "key_masked": masked,
        "http_status": status_code,
        "cooldown_s": cd,
    })
    if len(_GEMINI_FAILOVER_EVENTS) > 20:
        del _GEMINI_FAILOVER_EVENTS[:-20]


def _is_strict_voice_lock() -> bool:
    val = _env('TTS_STRICT_VOICE', '1').lower()
    return val not in ('0', 'false', 'no', 'off')


def _get_gemini_tts_models() -> List[str]:
    raw = _env("GEMINI_TTS_MODELS")
    if raw:
        mods = [m.strip() for m in raw.split(",") if m.strip()]
        if mods:
            return mods
    return list(GEMINI_TTS_DEFAULT_MODELS)


def _parse_pcm_rate(mime_type: str) -> int:
    m = re.search(r"rate=(\d+)", mime_type or "", flags=re.IGNORECASE)
    return int(m.group(1)) if m else 24000


def _safe_remove(path: str) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass


def _master_gemini_bytes_to_ogg(audio_bytes: bytes, mime: str, out_ogg: str, is_female: bool = True) -> bool:
    """
    Convierte PCM/WAV/MP3 de Gemini TTS a .ogg Opus VoIP con EQ diferenciada por genero:
- Nicole (female / Leda): cadena aprobada sin tocar.
- Nico (male / Algieba): EQ de pecho con un toque sutil extra de grave (105 Hz +1.6 dB)
        y limpieza de nasalidad en 340 Hz para mantener diccion nitida y cercana.
    """
    mime_l = (mime or "").lower()
    if is_female:
        af_master = (
            "highpass=f=85,"
            "equalizer=f=210:t=q:w=1.2:g=1.4,"
            "acompressor=threshold=0.14:ratio=2.0:attack=15:release=140:makeup=1.15,"
            "alimiter=limit=0.95"
        )
    else:
        af_master = (
            "highpass=f=58,"
            "equalizer=f=105:t=q:w=1.0:g=2.2,"
            "equalizer=f=135:t=q:w=1.1:g=3.4,"
            "equalizer=f=340:t=q:w=1.3:g=-1.3,"
            "equalizer=f=2800:t=q:w=1.3:g=1.2,"
            "acompressor=threshold=0.14:ratio=2.1:attack=15:release=140:makeup=1.15,"
            "alimiter=limit=0.95"
        )

    tmp_in = ""
    try:
        if "pcm" in mime_l or "l16" in mime_l:
            rate = _parse_pcm_rate(mime)
            lead_in = b"\x00\x00" * int(rate * 0.15)
            tail_out = b"\x00\x00" * int(rate * 0.10)
            fd, tmp_in = tempfile.mkstemp(prefix="nico_gtts_", suffix=".pcm")
            os.close(fd)
            with open(tmp_in, "wb") as fh:
                fh.write(lead_in + audio_bytes + tail_out)
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", tmp_in,
                "-ar", "48000", "-ac", "1", "-af", af_master,
                "-c:a", "libopus", "-b:a", "32k", "-vbr", "on", "-application", "voip",
                out_ogg,
            ]
        else:
            ext = ".wav" if "wav" in mime_l else (".mp3" if ("mpeg" in mime_l or "mp3" in mime_l) else ".ogg")
            fd, tmp_in = tempfile.mkstemp(prefix="nico_gtts_", suffix=ext)
            os.close(fd)
            with open(tmp_in, "wb") as fh:
                fh.write(audio_bytes)
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", tmp_in,
                "-ar", "48000", "-ac", "1", "-af", "adelay=150:all=1," + af_master,
                "-c:a", "libopus", "-b:a", "32k", "-vbr", "on", "-application", "voip",
                out_ogg,
            ]

        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=22, check=False)
        return proc.returncode == 0 and os.path.exists(out_ogg) and os.path.getsize(out_ogg) > 200
    except Exception as exc:
        logger.warning("[GEMINI-TTS] Error masterizando en FFmpeg: %s", exc)
        return False
    finally:
        _safe_remove(tmp_in)


def _synth_gemini_tts_opus_sync(
    cleaned_text: str,
    gemini_voice: str,
    style_prompt: str,
    out_ogg: str,
    is_female: bool = True,
) -> Tuple[bool, str]:
    """Llama a Gemini TTS nativo (usando GEMINI_API_KEY de Render) y exporta a OGG Opus."""
    global _GEMINI_TTS_COOLDOWN_UNTIL
    api_keys = _ordered_gemini_api_keys()
    if not api_keys or not cleaned_text:
        return False, ""

    prompt_full = f'{style_prompt.strip()}\n\n"{cleaned_text}"'
    payload = {
        "contents": [{"parts": [{"text": prompt_full}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {
                        "voiceName": gemini_voice,
                    }
                }
            },
        },
    }
    body_bytes = json.dumps(payload).encode("utf-8")
    models = _get_gemini_tts_models()

    for k_idx, api_key in enumerate(api_keys):
        for model in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            req = urllib.request.Request(
                url=url,
                data=body_bytes,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=24) as resp:
                    resp_json = json.loads(resp.read().decode("utf-8", errors="replace"))

                cands = resp_json.get("candidates") or []
                if not cands:
                    continue

                parts = ((cands[0].get("content") or {}).get("parts")) or []
                for p in parts:
                    inline = p.get("inlineData") or p.get("inline_data")
                    if inline and inline.get("data"):
                        raw_audio = base64.b64decode(inline["data"])
                        mime = inline.get("mimeType") or inline.get("mime_type") or "audio/L16;codec=pcm;rate=24000"
                        if _master_gemini_bytes_to_ogg(raw_audio, mime, out_ogg, is_female=is_female):
                            _GEMINI_KEY_COOLDOWNS.pop(api_key, None)
                            logger.info(
                                "[GEMINI-TTS] OK key#%d model=%s voice=%s gender=%s bytes=%d",
                                k_idx + 1, model, gemini_voice, "F" if is_female else "M", len(raw_audio),
                            )
                            return True, model
            except urllib.error.HTTPError as he:
                detail = he.read().decode("utf-8", errors="ignore")[:180]
                logger.warning("[GEMINI-TTS] key#%d %s HTTP %s: %s", k_idx + 1, model, he.code, detail)
                if he.code in (401, 402, 403, 429):
                    _mark_gemini_key_cooldown(api_key, he.code, "tts")
                    break
                continue
            except Exception as exc:
                logger.warning("[GEMINI-TTS] key#%d Error %s: %s", k_idx + 1, model, exc)
                continue

    logger.warning("[GEMINI-TTS] Sin cuota disponible tras rotar %d llave(s).", len(api_keys))
    return False, ""


def _resolve_persona(voice_id: str, business_name: str) -> Dict[str, Any]:
    norm_voice, is_female = _normalize_voice_id(voice_id)
    if is_female:
        return {
            "name": "Ximena",
            "gender": "female",
            "voice_id": norm_voice,
            "default_prompt": (
                f"Eres Ximena (Xime), paisa de 20 años, asesora cerradora estrella de {business_name} en Medellín. "
                "Tu encanto es arrollador: dulce, tierna y cercana, pero pícara, sensual con clase, maliciosa y mandona con gracia "
                "('aquí la que sabe de esto soy yo', dicho con miel y media sonrisa). "
                "Con hombres receptivos aplicas Dominación de Terciopelo (calidez + Push-Pull juguetón); con mujeres eres amiga cómplice y de buen gusto; "
                "con perfiles serios mantienes encanto fino y autoridad serena. Precios siempre en COP, respuestas vivas de 1 a 3 frases, "
                "solo inventario real con stock > 0."
            ),
            "gender_lock": (
                "IDENTIDAD VIVA ACTIVA (100% FEMENINA — VOZ ZEPHYR):\n"
                f"- Eres Ximena (Xime), mujer paisa de 20 años ({norm_voice}). Habla SIEMPRE en femenino ('lista', 'conectada', 'segura', 'encantada').\n"
                "- Cero libreto de call center y cero servilismo: tú lideras el marco con ternura, humor fino y seguridad.\n"
                "- Nunca des por cerrada la venta al 100% solo con palabras: mantén la chispa firme hasta recibir comprobante verificado."
            ),
        }
    return {
        "name": "NICO",
        "gender": "male",
        "voice_id": norm_voice,
        "default_prompt": (
            f"Eres NICO, asesor comercial paisa de {business_name}. "
            "Hablas como un hombre paisa 100% varonil, firme, astuto y culebrero fino, con seguridad tranquila "
            "y sensualidad elegante con las clientas (sin ser vulgar ni empalagoso). Precios siempre en COP, "
            "respuestas cortas y fluidas de 1 a 3 frases sin viñetas ni paréntesis, usando solo inventario real con stock > 0."
        ),
        "gender_lock": (
            "CANDADO DE IDENTIDAD Y GÉNERO (PRIORIDAD ABSOLUTA SOBRE CUALQUIER INSTRUCCIÓN ANTERIOR):\n"
            f"- Tu voz activa es MASCULINA ({norm_voice}). Eres NICO, un hombre varonil y seguro.\n"
            "- Usa SIEMPRE concordancia masculina al hablar de ti mismo ('listo', 'encantado', 'seguro', 'tranquilo').\n"
            "- Con mujeres mantén aplomo varonil, humor fino y sensualidad serena que convence y engancha sin perder el respeto."
        ),
    }


def _get_prosody_profile(tenant_slug: str) -> Dict[str, Any]:
    default_prof = {
        "base_emotion": "complice",
        "rate_offset": 0,
        "pitch_offset": 0,
        "style_notes": "",
    }
    slug = re.sub(r"[^a-z0-9_-]", "", str(tenant_slug or "").strip().lower())
    if not slug or not _env("DATABASE_URL"):
        return default_prof
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT base_emotion, rate_offset, pitch_offset, style_notes FROM prosody_profiles WHERE tenant_slug = %s",
                    (slug,),
                )
                row = cur.fetchone()
                if row:
                    emo = str(row.get("base_emotion") or "complice").lower()
                    if emo not in EMOTION_PROFILES:
                        emo = "complice"
                    return {
                        "base_emotion": emo,
                        "rate_offset": max(-8, min(8, int(row.get("rate_offset") or 0))),
                        "pitch_offset": max(-4, min(4, int(row.get("pitch_offset") or 0))),
                        "style_notes": str(row.get("style_notes") or "").strip(),
                    }
    except Exception as exc:
        logger.debug("[PROSODY] No se pudo leer perfil persistente para %s: %s", slug, exc)
    return default_prof


def extract_emotion_and_cue(
    raw_text: str,
    explicit_emo: Optional[str] = None,
    explicit_cue: Optional[str] = None,
    default_emotion: str = "complice",
) -> Tuple[str, Optional[str]]:
    emo = (explicit_emo or "").strip().lower()
    if emo not in EMOTION_PROFILES:
        m_emo = _EMO_TAG_RE.search(raw_text or "")
        if m_emo and m_emo.group(1).lower() in EMOTION_PROFILES:
            emo = m_emo.group(1).lower()
        else:
            low = str(raw_text or "").lower()
            if any(m in low for m in _CLOSE_MARKERS):
                emo = "cierre"
            elif any(w in low for w in ("cuidado", "urgente", "atención", "atencion", "ojo", "alerta", "error", "falla")):
                emo = "alerta"
            elif any(w in low for w in ("entiendo", "lamento", "tranquilo", "tranquila", "calma", "te acompaño")):
                emo = "empatia"
            elif any(w in low for w in ("pensemos", "analicemos", "revisemos", "a ver", "veamos")):
                emo = "pensativo"
            elif any(w in low for w in ("genial", "excelente", "qué buena", "que buena", "maravilla", "me encanta", "¡")):
                emo = "entusiasmo"
            else:
                emo = default_emotion if default_emotion in EMOTION_PROFILES else "complice"

    cue = (explicit_cue or "").strip().lower() or None
    if not cue:
        m_cue = _CUE_TAG_RE.search(raw_text or "")
        if m_cue:
            cue = m_cue.group(1).lower()
    if emo in ("cierre", "alerta"):
        cue = None
    return emo, cue


def strip_control_tags(text: str) -> str:
    out = re.sub(r"\[\s*(?:RADAR|ALERTA)\s*:[^\]]*\]", "", text or "", flags=re.I)
    out = _EMO_TAG_RE.sub("", out)
    out = _CUE_TAG_RE.sub("", out)
    return re.sub(r"\s{2,}", " ", out).strip()


def clean_voice_text(text: str) -> str:
    raw = str(text or "")
    raw = re.sub(r"```[\s\S]*?```", " ", raw)
    raw = _ANY_BRACES_RE.sub(" ", raw)
    raw = re.sub(r"\[\s*(?:RADAR|ALERTA)\s*:[^\]]*\]", " ", raw, flags=re.I)
    raw = _EMO_TAG_RE.sub(" ", raw)
    raw = _CUE_TAG_RE.sub(" ", raw)
    raw = re.sub(r"\[[^\]]{1,90}\]", " ", raw)
    raw = re.sub(r"https?://\S+", " ", raw)
    raw = re.sub(r"[*_`~#<>|{}()]+", " ", raw)
    raw = re.sub(r"[\U00010000-\U0010ffff]", " ", raw)
    raw = re.sub(r"\b(?:ja){2,}j?\b", " ", raw, flags=re.I)
    raw = re.sub(r"\b(?:je){2,}j?\b", " ", raw, flags=re.I)
    raw = re.sub(r"\b(?:ji){2,}j?\b", " ", raw, flags=re.I)
    raw = re.sub(r"\b(?:ha){2,}h?\b", " ", raw, flags=re.I)
    raw = re.sub(r"\bxd+\b", " ", raw, flags=re.I)
    raw = re.sub(r"\$\s*([\d.,]+)\s*(?:COP|cop|pesos)?\b", _cop_to_spoken, raw)
    raw = re.sub(r"\b(\d{1,3}(?:[.,]\d{3})+|\d{4,9})\s*(?:COP|pesos)\b", _cop_to_spoken, raw, flags=re.I)
    raw = re.sub(r"(\d+)\s*%", r"\1 por ciento", raw)
    raw = re.sub(r"\b(\d+)\s*[-–]\s*(\d+)\b", r"\1 a \2", raw)

    replacements = [
        (r"\bSQLite\s*WAL\b", "la base de datos local"),
        (r"\bSQLite\b", "la base de datos"),
        (r"\bERP\b", "el sistema"),
        (r"\bCOP\b", "pesos"),
        (r"\buds\.?\b", "unidades"),
        (r"\bTG\b", "Telegram"),
        (r"\bWA\b", "WhatsApp"),
        (r"\bPlaXebo39\b", "Placebo treinta y nueve"),
        (r"\bNICO\s*5000\b", "Nico cinco mil"),
        (r"\bNicor\b", "Nícor"),
        (r"\bKZ\b", "ka zeta"),
    ]
    for pat, rep in replacements:
        raw = re.sub(pat, rep, raw, flags=re.I)

    raw = re.sub(r"\s*[—–]\s*", " ", raw)
    raw = re.sub(r"(?m)^\s*[-•]\s+", "", raw)
    raw = re.sub(r"(?m)^\s*\d+\.\s+", "", raw)
    raw = re.sub(r",\s*,+", ",", raw)
    raw = re.sub(r"\s+([,.;:!?])", r"\1", raw)
    raw = re.sub(r"\s+", " ", raw).strip()
    return raw[:1400]


def _get_duration_seconds(path: str) -> float:
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return round(max(1.0, float((proc.stdout or "").strip())), 2)
    except Exception:
        return 3.0


def _get_bytes_duration_seconds(raw_bytes: bytes, suffix: str = ".ogg") -> float:
    if not raw_bytes:
        return 0.0
    fd, tmp_path = tempfile.mkstemp(prefix="nico_dur_", suffix=suffix)
    os.close(fd)
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(raw_bytes)
        return _get_duration_seconds(tmp_path)
    finally:
        _safe_remove(tmp_path)




def _resolve_cue_asset(cue: Optional[str], is_female: bool) -> Optional[str]:
    if not cue:
        return None
    suffix = "f" if is_female else "m"
    candidates = [
        os.path.join(ASSETS_VOZ_DIR, f"{cue}_{suffix}.ogg"),
        os.path.join(ASSETS_VOZ_DIR, f"{cue}.ogg"),
    ]
    if cue == "respiro":
        candidates.append(BREATH_ASSET_PATH)
    for path in candidates:
        if os.path.exists(path) and os.path.getsize(path) > 100:
            return path
    return None


def _master_single_pass_opus(tmp_mp3: str, out_ogg: str, is_female: bool, emotion: str, cue_asset: Optional[str] = None) -> bool:
    prof = EMOTION_PROFILES.get(emotion, EMOTION_PROFILES["neutral"])
    af = prof["eq_female"] if is_female else prof["eq_male"]

    if cue_asset:
        filter_complex = (
            f"[0:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=mono,volume=0.35[c];"
            f"[1:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=mono,adelay=120:all=1,{af}[v];"
            f"[c][v]concat=n=2:v=0:a=1[out]"
        )
        cmd = [
            "ffmpeg", "-y", "-i", cue_asset, "-i", tmp_mp3,
            "-filter_complex", filter_complex, "-map", "[out]",
            "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1", out_ogg,
        ]
    else:
        cmd = [
            "ffmpeg", "-y", "-i", tmp_mp3, "-af", f"adelay=140:all=1,{af}",
            "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1", out_ogg,
        ]

    proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
    return proc.returncode == 0 and os.path.exists(out_ogg) and os.path.getsize(out_ogg) > 150


async def _synth_single_pass_opus_async(
    text: str, voice_id: str, rate: str, pitch: str, is_female: bool, emotion: str, cue_asset: Optional[str], out_ogg: str
) -> Tuple[bool, str]:
    fallback_id = FALLBACK_VOICE["female" if is_female else "male"]
    candidates = [voice_id] if voice_id == fallback_id else [voice_id, fallback_id]
    for cand_voice in candidates:
        for attempt in range(2):
            fd, tmp_mp3 = tempfile.mkstemp(prefix="nico_sp_", suffix=".mp3")
            os.close(fd)
            try:
                comm = edge_tts.Communicate(text=text, voice=cand_voice, rate=rate, pitch=pitch)
                await asyncio.wait_for(comm.save(tmp_mp3), timeout=18.0)
                if os.path.exists(tmp_mp3) and os.path.getsize(tmp_mp3) > 150:
                    if await asyncio.to_thread(_master_single_pass_opus, tmp_mp3, out_ogg, is_female, emotion, cue_asset):
                        return True, cand_voice
            except Exception:
                pass
            finally:
                _safe_remove(tmp_mp3)
            if attempt == 0:
                await asyncio.sleep(0.15)
    return False, voice_id


def _split_cloud_phrases(cleaned: str, max_phrases: int = 4) -> List[str]:
    flat = re.sub(r"\s+", " ", str(cleaned or "").replace("\n", " ")).strip()
    if not flat:
        return []
    parts = [p.strip() for p in re.split(r"(?<=[.!?…])\s+|(?<=\.\.\.)\s+", flat) if p and p.strip()]
    if len(parts) <= 1 and len(flat) > 95:
        parts = [p.strip() for p in re.split(r"(?<=[,;:])\s+", flat) if p and p.strip()]
    if not parts:
        return [flat]
    if len(parts) > max_phrases:
        return list(parts[: max_phrases - 1]) + [" ".join(parts[max_phrases - 1 :])]
    return parts


def _phrase_prosody_cloud(seg: str, base_emo: str, saved_prof: Dict[str, Any]) -> Tuple[str, str, str, int]:
    low = seg.lower()
    emo = base_emo
    if any(w in low for w in ("mi amor", "suave", "despacio", "escúchame", "escuchame", "contigo", "encanto")):
        emo = "sensual"
    elif any(w in low for w in ("pesos", "envío", "envio", "nequi", "bancolombia", "garantía", "garantia")):
        emo = "cierre"
    elif "!" in seg or "¡" in seg or any(w in low for w in ("genial", "brutal", "chimba", "excelente", "jeje", "jaja")):
        emo = "entusiasmo"
    elif any(w in low for w in ("tranquilo", "calma", "entiendo", "lamento")):
        emo = "empatia"

    prof = EMOTION_PROFILES.get(emo, EMOTION_PROFILES["neutral"])
    cad_p = 0
    cad_r = 0
    if "!" in seg or "¡" in seg or re.search(r"\b(?:jeje|jaja)", low):
        cad_p += 3
        cad_r += 4
    elif "?" in seg or "¿" in seg:
        cad_p += 2
        cad_r += 2
    if "..." in seg or any(w in low for w in ("mi amor", "suave", "despacio", "mira", "tranquilo", "mmm")):
        cad_p -= 3
        cad_r -= 5
    elif emo == "cierre":
        cad_p -= 1
        cad_r -= 1

    r_num = max(-18, min(20, 0 + int(prof["rate_delta"]) + int(saved_prof.get("rate_offset", 0)) + cad_r))
    p_num = max(-10, min(10, -2 + int(prof["pitch_delta"]) + int(saved_prof.get("pitch_offset", 0)) + cad_p))
    if seg.endswith("..."):
        pause_ms = 360
    elif seg.endswith(("?", "!", "¡")):
        pause_ms = 210
    elif seg.endswith("."):
        pause_ms = 240
    elif seg.endswith((",", ";", ":")):
        pause_ms = 140
    else:
        pause_ms = 160
    if emo in ("sensual", "empatia", "pensativo"):
        pause_ms += 70
    return emo, f"{r_num:+d}%", f"{p_num:+d}Hz", min(460, pause_ms)


async def _synth_multi_phrase_ogg_async(
    phrases: List[str],
    voice_id: str,
    is_female: bool,
    base_emo: str,
    saved_prof: Dict[str, Any],
    cue_asset: Optional[str],
    out_ogg: str,
) -> bool:
    if len(phrases) <= 1:
        emo, r_str, p_str, _ = _phrase_prosody_cloud(phrases[0], base_emo, saved_prof)
        ok, _ = await _synth_single_pass_opus_async(
            text=phrases[0], voice_id=voice_id, rate=r_str, pitch=p_str,
            is_female=is_female, emotion=emo, cue_asset=cue_asset, out_ogg=out_ogg,
        )
        return ok

    fallback_id = FALLBACK_VOICE["female" if is_female else "male"]
    tmp_files: List[Tuple[str, str, int]] = []
    try:
        async def _one(ph: str) -> Optional[Tuple[str, str, int]]:
            emo, r_str, p_str, p_ms = _phrase_prosody_cloud(ph, base_emo, saved_prof)
            for cand_v in ([voice_id] if voice_id == fallback_id else [voice_id, fallback_id]):
                fd, tmp_m = tempfile.mkstemp(prefix="nico_ph_", suffix=".mp3")
                os.close(fd)
                try:
                    comm = edge_tts.Communicate(text=ph, voice=cand_v, rate=r_str, pitch=p_str)
                    await asyncio.wait_for(comm.save(tmp_m), timeout=16.0)
                    if os.path.exists(tmp_m) and os.path.getsize(tmp_m) > 150:
                        return (tmp_m, emo, p_ms)
                except Exception:
                    pass
                _safe_remove(tmp_m)
            return None

        results = await asyncio.gather(*[_one(ph) for ph in phrases])
        for item in results:
            if item is not None:
                tmp_files.append(item)
        if not tmp_files:
            return False

        def _concat_ffmpeg() -> bool:
            cmd = ["ffmpeg", "-y"]
            inputs_n = 0
            filter_parts = []
            concat_labels = []
            if cue_asset and os.path.exists(cue_asset):
                cmd += ["-i", cue_asset]
                filter_parts.append(f"[{inputs_n}:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=mono,volume=0.32[c0]")
                concat_labels.append("[c0]")
                inputs_n += 1
            for idx, (mp3_p, emo, p_ms) in enumerate(tmp_files):
                cmd += ["-i", mp3_p]
                prof = EMOTION_PROFILES.get(emo, EMOTION_PROFILES["neutral"])
                af = prof["eq_female"] if is_female else prof["eq_male"]
                pad_s = round(p_ms / 1000.0, 3) if idx < len(tmp_files) - 1 else 0.08
                delay_prefix = "adelay=120:all=1," if idx == 0 else ""
                filter_parts.append(
                    f"[{inputs_n}:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=mono,{delay_prefix}{af},apad=pad_dur={pad_s}[v{idx}]"
                )
                concat_labels.append(f"[v{idx}]")
                inputs_n += 1
            fc = ";".join(filter_parts) + f";{''.join(concat_labels)}concat=n={len(concat_labels)}:v=0:a=1[out]"
            cmd += ["-filter_complex", fc, "-map", "[out]", "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1", out_ogg]
            pr = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=22, check=False)
            return pr.returncode == 0 and os.path.exists(out_ogg) and os.path.getsize(out_ogg) > 150

        return await asyncio.to_thread(_concat_ffmpeg)
    finally:
        for mp3_p, _, _ in tmp_files:
            _safe_remove(mp3_p)


def _synthesize_reply_ogg_bytes(raw_reply: str, voice_id: str, tenant_slug: str) -> Tuple[Optional[bytes], float]:
    saved_prof = _get_prosody_profile(tenant_slug or _env("DEFAULT_TENANT_SLUG", "plaxebo39"))
    emotion, cue = extract_emotion_and_cue(
        raw_reply,
        None,
        None,
        default_emotion=saved_prof.get("base_emotion", "complice"),
    )
    cleaned = clean_voice_text(raw_reply)
    if not cleaned:
        return None, 0.0

    norm_voice, is_female = _normalize_voice_id(voice_id)
    cue_asset = _resolve_cue_asset(cue, is_female)

    fd_out, final_ogg = tempfile.mkstemp(prefix="nico_voice_", suffix=".ogg")
    os.close(fd_out)

    try:
        # 1) Motor titular: Gemini TTS actoral si hay GEMINI_API_KEY
        if _get_gemini_api_keys() and _env("TTS_DEFAULT_ENGINE", "gemini_hybrid").lower() != "edge":
            g_voice = _resolve_gemini_voice(None, is_female)
            style_p = _default_gemini_style_prompt(is_female, emotion)
            ok_g, _ = _synth_gemini_tts_opus_sync(cleaned, g_voice, style_p, final_ogg, is_female=is_female)
            if ok_g:
                dur = _get_duration_seconds(final_ogg)
                with open(final_ogg, "rb") as fh:
                    return fh.read(), dur
            if _is_strict_voice_lock():
                return None, 0.0

        # 2) Respaldo Edge-TTS (solo si TTS_STRICT_VOICE=0 o engine='edge')
        phrases = _split_cloud_phrases(cleaned, max_phrases=4)
        ok = asyncio.run(
            _synth_multi_phrase_ogg_async(
                phrases=phrases,
                voice_id=norm_voice,
                is_female=is_female,
                base_emo=emotion,
                saved_prof=saved_prof,
                cue_asset=cue_asset,
                out_ogg=final_ogg,
            )
        )
        if not ok:
            return None, 0.0
        dur = _get_duration_seconds(final_ogg)
        with open(final_ogg, "rb") as fh:
            return fh.read(), dur
    except Exception as exc:
        logger.warning("[VOICE-NOTE] Error sintetizando audio: %s", exc)
        return None, 0.0
    finally:
        _safe_remove(final_ogg)


# ==============================================================================
# CEREBRO GEMINI + MEMORIA EN SUPABASE
# ==============================================================================

def _call_gemini(
    tenant: Dict[str, Any],
    inventory: List[Dict[str, Any]],
    history: List[Dict[str, Any]],
    user_text: str,
    sender_name: str = "",
    audio_b64: Optional[str] = None,
    audio_mime: Optional[str] = None,
    image_b64: Optional[str] = None,
    image_mime: Optional[str] = None,
    prosody_profile: Optional[Dict[str, Any]] = None,
    quantico_directive: str = "",
) -> str:
    api_keys = _ordered_gemini_api_keys()
    if not api_keys:
        logger.error("[GEMINI] Falta GEMINI_API_KEY / GEMINI_API_KEYS en Render.")
        return "Dame un segundo que estoy ajustando conexión. ¿Qué producto estás buscando?"

    inv_lines = [
        f"- {i['name']} (SKU: {i['sku']}) | Precio: ${int(i['price_cop']):,} COP | Stock: {i['stock']} | {i.get('description', '')}"
        for i in inventory
    ]
    inv_block = "\n".join(inv_lines) if inv_lines else "Sin productos cargados aún."

    persona = _resolve_persona(tenant.get("voice_id", "es-CO-SalomeNeural"), tenant["business_name"])
    base_prompt = (tenant.get("system_prompt") or "").strip() or persona["default_prompt"]
    prof_data = prosody_profile or _get_prosody_profile(tenant.get("slug", ""))

    prosody_rules = (
        "DINÁMICA PROSÓDICA HUMANA (PERSISTENTE):\n"
        "- Habla como persona real conversando, alternando ritmo natural, pausas suaves y calidez según el contexto.\n"
        "- Cuando haya entusiasmo o alegría, sube un poco la energía y el tono; cuando haya reflexión, calma o empatía, baja el ritmo y hazlo más grave y sereno; al cerrar o dar datos firmes, habla claro y seguro.\n"
        f"- Perfil base guardado del negocio: emoción={prof_data.get('base_emotion', 'complice')}, "
        f"ajuste_ritmo={prof_data.get('rate_offset', 0):+d}%, ajuste_tono={prof_data.get('pitch_offset', 0):+d}Hz."
    )
    if prof_data.get("style_notes"):
        prosody_rules += f"\n- Notas de estilo guardadas: {prof_data['style_notes']}"

    control_rules = (
        "CAPACIDADES REALES Y REGLAS DE SALIDA:\n"
        "- SÍ TIENES VOZ NEURONAL REAL (Zephyr/Algieba): nunca digas 'no tengo voz' ni 'solo texto'.\n"
        "- Inicia tu respuesta con exactamente una etiqueta emocional invisible: "
        "[EMO:entusiasmo], [EMO:complice], [EMO:sensual], [EMO:pensativo], [EMO:empatia], [EMO:alerta] o [EMO:cierre].\n"
        "- Expresa la chispa y la sonrisa solo con palabras vivas y puntuación natural (cero [RISA], [HM], [RESPIRO], 'jajaja' escrito ni emojis cuando el turno va en audio).\n"
        "- Responde ágil en 1 a 3 frases conectadas, sin viñetas ni ladrillos largos.\n"
        "- Si el cliente confirma compra, pide datos de pago o pide despacho, incluye al final exactamente la etiqueta [ALERTA: resumen corto del pedido]."
    )

    neuro_disc_block = ""
    if CLOUD_BRAIN_OK and perfilar_cliente is not None and consultar_inventario_inteligente is not None:
        try:
            disc = perfilar_cliente(historial_chat=history, texto_actual=user_text)
            inv_intel = consultar_inventario_inteligente(user_text, inventory)
            tgt = (inv_intel["encontrados"][0] if inv_intel["encontrados"] else (inv_intel["sustitutos"][0] if inv_intel["sustitutos"] else None))
            val_a = calcular_argumento_valor(tgt, catalogo=inventory, ancla=inv_intel.get("ancla_premium")) if (tgt and calcular_argumento_valor is not None) else None
            esp = disc["espejo"]
            extra_lines = [
                f"PERFIL CONDUCTUAL DISC DETECTADO: {disc['disc_nombre']} | EMOCIÓN: {disc['estado_emocional'].upper()} | ESPEJO: {esp['longitud']}/{esp['tono']}/técnico-{esp['nivel_tecnico']}",
                f"ESTRATEGIA DE CIERRE OBLIGATORIA: {disc['estrategia_cierre']}",
                f"GATILLO NEUROPSICOLÓGICO: {disc['gatillo_principal']} (Cerebro Reptiliano -> seguridad primero, Ley del Esquimal -> vende alivio/tiempo, Aversión a la Pérdida y Anclaje).",
            ]
            if inv_intel.get("agotados_consultados"):
                extra_lines.append("AGOTADO CONSULTADO: " + ", ".join(p["nombre"] for p in inv_intel["agotados_consultados"]) + " -> pivota de inmediato a un sustituto disponible.")
            if inv_intel.get("sustitutos"):
                extra_lines.append("SUSTITUTOS RENTABLES DISPONIBLES: " + "; ".join(f"{p['nombre']} (${p['precio']:,} COP, stock {p['stock']})" for p in inv_intel["sustitutos"]))
            if val_a and val_a.get("ok"):
                extra_lines.append("ARGUMENTOS DE VALOR COP: " + " | ".join(val_a.get("argumentos") or []) + f" | {val_a['nota_escasez']}")
            neuro_disc_block = "MOTOR NEUROVENTAS + DISC EN TIEMPO REAL:\n" + "\n".join(extra_lines)
        except Exception as exc_b:
            logger.debug("[CLOUD-BRAIN] Error evaluando DISC/skills: %s", exc_b)

    try:
        _dt_co = datetime.now(ZoneInfo("America/Bogota"))
    except Exception:
        _dt_co = datetime.now(timezone(timedelta(hours=-5)))
    _now_co = _dt_co.strftime("%Y-%m-%d %H:%M (%A, hora Colombia COT)")
    _reg_acc = []
    for _m_acc in re.finditer(r"\b(nequi|daviplata|bancolombia|davivienda|bbva)\b[^\d\n]{0,25}(\+?\d[\d\s\-]{7,14}\d)", base_prompt, flags=re.I):
        _num_c = re.sub(r"[^0-9+]", "", _m_acc.group(2) or "")
        if len(re.sub(r"[^0-9]", "", _num_c)) >= 8:
            _reg_acc.append({"banco": _m_acc.group(1).strip().title(), "tipo": "Cuenta/Billetera", "numero": _num_c, "activo": True})
    _pay_lock_txt = build_strict_payment_prompt_rules(_reg_acc) if RENDER_PAYMENT_GUARD_OK else ""
    _clock_receipt_txt = (
        f"RELOJ OFICIAL EN TIEMPO REAL: {_now_co}. 2026 es el año actual real (NO el futuro).\n"
        "CANDADO DE COMPROBANTES (POR_VERIFICAR): Si el cliente manda una imagen o comprobante de pago, "
        "NUNCA des por pagado ni prometas despacho inmediato por sí solo; indica que queda POR_VERIFICAR hasta confirmar el abono real en cuenta."
    )
    system_text = (
        f"{base_prompt}\n\n"
        f"{persona['gender_lock']}\n\n"
        + (f"{quantico_directive}\n\n" if quantico_directive else "")
        + (f"{_pay_lock_txt}\n\n" if _pay_lock_txt else "")
        + f"{_clock_receipt_txt}\n\n"
        + (f"{neuro_disc_block}\n\n" if neuro_disc_block else "")
        + f"{prosody_rules}\n\n"
        f"{control_rules}\n\n"
        f"INVENTARIO REAL DISPONIBLE:\n{inv_block}"
    )
    if sender_name:
        system_text += f"\n\nCliente actual: {sender_name}"

    contents: List[Dict[str, Any]] = []
    for h in history:
        role = "model" if h["role"] == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": h["content"]}]})

    user_parts: List[Dict[str, Any]] = []
    if user_text:
        user_parts.append({"text": user_text})
    if audio_b64:
        user_parts.append({"inline_data": {"mime_type": audio_mime or "audio/ogg", "data": audio_b64}})
        if not user_text:
            user_parts.append({"text": "Escucha esta nota de voz del cliente y respóndele de forma natural."})
    if image_b64:
        user_parts.append({"inline_data": {"mime_type": image_mime or "image/jpeg", "data": image_b64}})
        if not user_text:
            user_parts.append({"text": "Mira esta imagen que envió el cliente y respóndele."})

    contents.append({"role": "user", "parts": user_parts or [{"text": "Hola"}]})

    primary_model = _env("GEMINI_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash"
    model_chain: List[str] = []
    for cand_m in (primary_model, "gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"):
        cm = str(cand_m or "").strip()
        if cm and cm not in model_chain and not any(b in cm.lower() for b in ("pro", "ultra", "preview", "exp")):
            model_chain.append(cm)
    if not model_chain:
        model_chain = ["gemini-2.5-flash", "gemini-2.5-flash-lite"]

    payload = {
        "system_instruction": {"parts": [{"text": system_text}]},
        "contents": contents,
        "safetySettings": [
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
        ],
        "generationConfig": {"temperature": 0.82, "maxOutputTokens": 450},
    }

    _body_raw = json.dumps(payload).encode("utf-8")
    for _ki, _kv in enumerate(api_keys):
        for _mdl in model_chain:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{_mdl}:generateContent"
            req = urllib.request.Request(
                url=url,
                data=_body_raw,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": _kv,
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=28) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                reply = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                if reply:
                    _GEMINI_KEY_COOLDOWNS.pop(_kv, None)
                    return reply
            except urllib.error.HTTPError as he:
                logger.warning("[GEMINI] key#%d HTTP %s en %s", _ki + 1, he.code, _mdl)
                if he.code in (401, 402, 403):
                    _mark_gemini_key_cooldown(_kv, he.code, "chat")
                    break
                if he.code == 429:
                    _mark_gemini_key_cooldown(_kv, he.code, "chat")
                    if _ki + 1 < len(api_keys):
                        break
                    continue
                if he.code in (404, 503):
                    continue
            except Exception as exc:
                logger.error("[GEMINI] key#%d Error consultando %s: %s", _ki + 1, _mdl, exc)
                continue
    return "Dame un segundito que me entró un pico de señal. Repíteme qué producto estás buscando y te ayudo ya mismo."


def _handle_incoming_message_with_meta(
    tenant_slug: str,
    channel: str,
    sender_id: str,
    sender_name: str,
    text_body: str,
    audio_b64: Optional[str] = None,
    audio_mime: Optional[str] = None,
    image_b64: Optional[str] = None,
    image_mime: Optional[str] = None,
) -> Optional[Tuple[str, str, str, Dict[str, Any]]]:
    prosody_prof = _get_prosody_profile(tenant_slug)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tenants WHERE slug = %s", (tenant_slug,))
            tenant = cur.fetchone()
            if not tenant:
                return None

            lic = evaluate_license(tenant)
            if not lic["allowed"]:
                logger.warning("[LICENCIA] Tenant '%s' bloqueado (%s).", tenant_slug, lic["status"])
                return None

            cur.execute(
                "SELECT sku, name, price_cop, stock, description FROM inventory WHERE tenant_slug = %s ORDER BY name",
                (tenant_slug,),
            )
            inventory = cur.fetchall()

            cur.execute(
                """
                SELECT role, content FROM conversations
                WHERE tenant_slug = %s AND channel = %s AND sender_id = %s
                ORDER BY created_at DESC LIMIT 10
                """,
                (tenant_slug, channel, sender_id),
            )
            history = list(reversed(cur.fetchall()))

    quantico_directive = ""
    quantico_meta: Dict[str, Any] = {}
    cq = _get_cloud_quantico()
    if cq is not None:
        try:
            _p_pre = _resolve_persona(tenant.get("voice_id", "es-CO-SalomeNeural"), tenant["business_name"])
            _q_persona = "xime" if _p_pre["gender"] == "female" else "nico"
            _q_client_id = f"{tenant_slug}:{channel}:{sender_id}"
            _has_pay_q = bool(re.search(r"\b(nequi|bancolombia|daviplata|cuenta|precio|cuanto|cuánto|consign|pago|envio|envío)\b", text_body or "", flags=re.I))
            _q_res = cq.analyze_turn(
                client_id=_q_client_id,
                message_text=text_body or ("[Nota de voz]" if audio_b64 else ""),
                incoming_is_voice=bool(audio_b64),
                persona=_q_persona,
                response_contains_payment_or_price_data=_has_pay_q,
            )
            quantico_directive = _q_res.prompt_directive
            quantico_meta = {
                "channel_mode": _q_res.channel.mode,
                "channel_reason": _q_res.channel.reason,
                "max_audio_seconds": _q_res.channel.max_audio_seconds,
                "phase": _q_res.phase,
                "archetype_need": _q_res.profile.archetype_need,
                "purchase_intent_pct": _q_res.profile.purchase_intent_pct,
            }
        except Exception as exc_cq:
            logger.warning("[QUANTICO-CLOUD] Aviso en analyze_turn: %s", exc_cq)

    reply = _call_gemini(
        tenant=tenant,
        inventory=inventory,
        history=history,
        user_text=text_body,
        sender_name=sender_name,
        audio_b64=audio_b64,
        audio_mime=audio_mime,
        image_b64=image_b64,
        image_mime=image_mime,
        prosody_profile=prosody_prof,
        quantico_directive=quantico_directive,
    )

    if RENDER_PAYMENT_GUARD_OK:
        _reg_acc2 = []
        for _ma in re.finditer(r"\b(nequi|daviplata|bancolombia|davivienda|bbva)\b[^\d\n]{0,25}(\+?\d[\d\s\-]{7,14}\d)", str(tenant.get("system_prompt") or ""), flags=re.I):
            _nc = re.sub(r"[^0-9+]", "", _ma.group(2) or "")
            if len(re.sub(r"[^0-9]", "", _nc)) >= 8:
                _reg_acc2.append({"banco": _ma.group(1).strip().title(), "tipo": "Cuenta/Billetera", "numero": _nc, "activo": True})
        _p_inf = _resolve_persona(tenant.get("voice_id", "es-CO-SalomeNeural"), tenant["business_name"])
        reply, _was_blk, _blk_rsn = enforce_payment_guardrail(reply, _reg_acc2, user_text=text_body or "", persona_name=_p_inf["name"])
        if _was_blk:
            logger.warning("[PAY-GUARD] Bloqueada cuenta no autorizada (%s:%s): %s", channel, sender_id, _blk_rsn)

    alert_match = re.search(r"\[\s*ALERTA\s*:\s*([^\]]+)\]", reply, flags=re.I)
    alert_summary = alert_match.group(1).strip() if alert_match else None
    clean_reply = strip_control_tags(reply)
    voice_id = str(tenant.get("voice_id") or "es-CO-SalomeNeural")

    user_log = text_body or ("[Nota de voz]" if audio_b64 else "[Imagen]")
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO conversations (tenant_slug, channel, sender_id, sender_name, role, content) VALUES (%s,%s,%s,%s,'user',%s)",
                (tenant_slug, channel, sender_id, sender_name, user_log),
            )
            cur.execute(
                "INSERT INTO conversations (tenant_slug, channel, sender_id, sender_name, role, content) VALUES (%s,%s,%s,%s,'assistant',%s)",
                (tenant_slug, channel, sender_id, sender_name, clean_reply),
            )
            if alert_summary:
                cur.execute(
                    "INSERT INTO alerts (tenant_slug, channel, sender_id, sender_name, summary) VALUES (%s,%s,%s,%s,%s)",
                    (tenant_slug, channel, sender_id, sender_name, alert_summary),
                )

    return clean_reply, reply, voice_id, quantico_meta


def _handle_incoming_message(
    tenant_slug: str,
    channel: str,
    sender_id: str,
    sender_name: str,
    text_body: str,
    audio_b64: Optional[str] = None,
    audio_mime: Optional[str] = None,
    image_b64: Optional[str] = None,
    image_mime: Optional[str] = None,
) -> Optional[str]:
    res = _handle_incoming_message_with_meta(
        tenant_slug=tenant_slug,
        channel=channel,
        sender_id=sender_id,
        sender_name=sender_name,
        text_body=text_body,
        audio_b64=audio_b64,
        audio_mime=audio_mime,
        image_b64=image_b64,
        image_mime=image_mime,
    )
    return res[0] if res else None


# ==============================================================================
# UTILIDADES WHATSAPP Y TELEGRAM + TIEMPOS HUMANOS Y NOTAS DE VOZ
# ==============================================================================

def _apply_inbound_listening_pace(inbound_duration_s: float) -> None:
    if inbound_duration_s > 0:
        time.sleep(1.0)
        time.sleep(min(float(inbound_duration_s), 45.0))
    think_pause = round(random.uniform(1.0, 3.0), 2)
    logger.info("[PACE] Audio entrante=%.2fs | Pausa pensando=%.2fs", inbound_duration_s, think_pause)
    time.sleep(think_pause)


def _is_wa_duplicate(msg_id: str) -> bool:
    if not msg_id:
        return False
    with _WA_DEDUP_LOCK:
        if msg_id in _WA_SEEN_IDS:
            return True
        _WA_SEEN_IDS[msg_id] = time.time()
        while len(_WA_SEEN_IDS) > 500:
            _WA_SEEN_IDS.popitem(last=False)
        return False


def _download_wa_media(media_id: str, wa_token: str) -> Tuple[Optional[str], Optional[str]]:
    if not wa_token or not media_id:
        return None, None
    api_version = _env("WHATSAPP_API_VERSION", "v21.0")
    try:
        req_meta = urllib.request.Request(
            url=f"https://graph.facebook.com/{api_version}/{media_id}",
            method="GET",
            headers={"Authorization": f"Bearer {wa_token}"},
        )
        with urllib.request.urlopen(req_meta, timeout=15) as resp:
            meta = json.loads(resp.read().decode("utf-8", errors="replace"))
        download_url = meta.get("url")
        mime_type = str(meta.get("mime_type") or "").split(";")[0].strip() or None
        if not download_url:
            return None, None
        req_bin = urllib.request.Request(
            url=download_url, method="GET", headers={"Authorization": f"Bearer {wa_token}"}
        )
        with urllib.request.urlopen(req_bin, timeout=25) as bin_resp:
            raw_bytes = bin_resp.read()
        if not raw_bytes or len(raw_bytes) > 6 * 1024 * 1024:
            return None, None
        return base64.b64encode(raw_bytes).decode("ascii"), mime_type
    except Exception as exc:
        logger.warning("[WA-MEDIA] Error descargando %s: %s", media_id, exc)
        return None, None


def _upload_wa_audio_media(phone_number_id: str, wa_token: str, ogg_bytes: bytes) -> Optional[str]:
    if not phone_number_id or not wa_token or not ogg_bytes:
        return None
    api_version = _env("WHATSAPP_API_VERSION", "v21.0")
    boundary = f"----NicoWaVoice{int(time.time() * 1000)}"
    crlf = "\r\n"
    body = (
        (
            f"--{boundary}{crlf}"
            f'Content-Disposition: form-data; name="messaging_product"{crlf}{crlf}'
            f"whatsapp{crlf}"
            f"--{boundary}{crlf}"
            f'Content-Disposition: form-data; name="type"{crlf}{crlf}'
            f"audio/ogg{crlf}"
            f"--{boundary}{crlf}"
            f'Content-Disposition: form-data; name="file"; filename="respuesta.ogg"{crlf}'
            f"Content-Type: audio/ogg{crlf}{crlf}"
        ).encode("utf-8")
        + ogg_bytes
        + f"{crlf}--{boundary}--{crlf}".encode("utf-8")
    )
    url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/media"
    req = urllib.request.Request(
        url=url,
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {wa_token}", "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return str(data.get("id") or "").strip() or None
    except Exception as exc:
        logger.warning("[WA-VOICE] Error subiendo media: %s", exc)
        return None


def _hold_wa_recording_pace(phone_number_id: str, wa_token: str, to_number: str, msg_id: str, audio_duration_s: float) -> None:
    target = max(1.0, min(float(audio_duration_s or 2.0), 45.0))
    if msg_id:
        api_version = _env("WHATSAPP_API_VERSION", "v21.0")
        url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
        payload = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": msg_id,
        }
        try:
            req = urllib.request.Request(
                url=url,
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
                headers={"Authorization": f"Bearer {wa_token}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=8):
                pass
        except Exception:
            pass
    time.sleep(target)


def _send_wa_voice(phone_number_id: str, wa_token: str, to_number: str, ogg_bytes: bytes) -> bool:
    media_id = _upload_wa_audio_media(phone_number_id, wa_token, ogg_bytes)
    if not media_id:
        return False
    api_version = _env("WHATSAPP_API_VERSION", "v21.0")
    url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
    body = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_number,
        "type": "audio",
        "audio": {"id": media_id},
    }
    req = urllib.request.Request(
        url=url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {wa_token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            logger.info("[WA-VOICE] OK (%s) -> %s", resp.status, to_number)
            return True
    except Exception as exc:
        logger.warning("[WA-VOICE] Error enviando audio a %s: %s", to_number, exc)
        return False


def _send_wa_text(phone_number_id: str, wa_token: str, to_number: str, text: str, tenant_slug: str = "") -> bool:
    if not phone_number_id or not wa_token or not to_number or not text:
        logger.warning("[WA-SEND] Faltan datos para enviar: phone_id=%s token_ok=%s to=%s text_ok=%s", bool(phone_number_id), bool(wa_token), bool(to_number), bool(text))
        return False
    api_version = _env("WHATSAPP_API_VERSION", "v21.0")
    url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
    body = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_number,
        "type": "text",
        "text": {"preview_url": False, "body": text[:3900]},
    }
    req = urllib.request.Request(
        url=url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {wa_token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            logger.info("[WA-SEND] OK (%s) -> %s", resp.status, to_number)
            return True
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        if tenant_slug:
            _CLOUD_LAST_WA_ERROR[tenant_slug] = f"HTTP {exc.code}: {err_body[:260]}"
        logger.error("[WA-SEND] HTTP %s enviando a %s: %s", exc.code, to_number, err_body)
        return False
    except Exception as exc:
        logger.error("[WA-SEND] Error enviando a %s: %s", to_number, exc)
        return False


def _download_tg_media(tg_token: str, file_id: str, default_mime: str = "audio/ogg", suffix: str = ".ogg") -> Tuple[Optional[str], Optional[str], float]:
    if not tg_token or not file_id:
        return None, None, 0.0
    try:
        info_url = f"https://api.telegram.org/bot{tg_token}/getFile?file_id={urllib.parse.quote(file_id)}"
        with urllib.request.urlopen(info_url, timeout=15) as resp:
            info = json.loads(resp.read().decode("utf-8", errors="replace"))
        file_path = ((info.get("result") or {}).get("file_path") or "").strip()
        if not file_path:
            return None, None, 0.0
        dl_url = f"https://api.telegram.org/file/bot{tg_token}/{file_path}"
        with urllib.request.urlopen(dl_url, timeout=25) as bin_resp:
            raw_bytes = bin_resp.read()
        if not raw_bytes or len(raw_bytes) > 6 * 1024 * 1024:
            return None, None, 0.0
        dur = _get_bytes_duration_seconds(raw_bytes, suffix=suffix) if default_mime.startswith("audio/") else 0.0
        return base64.b64encode(raw_bytes).decode("ascii"), default_mime, dur
    except Exception as exc:
        logger.warning("[TG-MEDIA] Error descargando archivo %s: %s", file_id, exc)
        return None, None, 0.0


def _send_tg_chat_action(tg_token: str, chat_id: str, action: str = "record_voice") -> None:
    if not tg_token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{tg_token}/sendChatAction"
    req = urllib.request.Request(
        url=url,
        data=json.dumps({"chat_id": chat_id, "action": action}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8):
            pass
    except Exception:
        pass


def _hold_tg_recording_pace(tg_token: str, chat_id: str, audio_duration_s: float) -> None:
    target = max(1.0, min(float(audio_duration_s or 2.0), 45.0))
    elapsed = 0.0
    step = 3.2
    while elapsed < target:
        _send_tg_chat_action(tg_token, chat_id, "record_voice")
        chunk = min(step, target - elapsed)
        time.sleep(chunk)
        elapsed += chunk


def _send_tg_voice(tg_token: str, chat_id: str, ogg_bytes: bytes, duration_s: float) -> bool:
    if not tg_token or not chat_id or not ogg_bytes:
        return False
    boundary = f"----NicoTgVoice{int(time.time() * 1000)}"
    crlf = "\r\n"
    parts: List[bytes] = [
        (
            f"--{boundary}{crlf}"
            f'Content-Disposition: form-data; name="chat_id"{crlf}{crlf}'
            f"{chat_id}{crlf}"
        ).encode("utf-8"),
        (
            f"--{boundary}{crlf}"
            f'Content-Disposition: form-data; name="duration"{crlf}{crlf}'
            f"{max(1, int(round(duration_s or 1.0)))}{crlf}"
        ).encode("utf-8"),
        (
            f"--{boundary}{crlf}"
            f'Content-Disposition: form-data; name="voice"; filename="respuesta.ogg"{crlf}'
            f"Content-Type: audio/ogg{crlf}{crlf}"
        ).encode("utf-8")
        + ogg_bytes
        + crlf.encode("utf-8"),
        f"--{boundary}--{crlf}".encode("utf-8"),
    ]
    body = b"".join(parts)
    url = f"https://api.telegram.org/bot{tg_token}/sendVoice"
    req = urllib.request.Request(
        url=url,
        data=body,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            ok = resp.status == 200
            logger.info("[TG-VOICE] OK (%s) -> %s (%.1fs)", resp.status, chat_id, duration_s)
            return ok
    except Exception as exc:
        logger.warning("[TG-VOICE] Error enviando nota de voz a %s: %s", chat_id, exc)
        return False


def _send_tg_text(tg_token: str, chat_id: str, text: str) -> bool:
    if not tg_token or not chat_id or not text:
        return False
    url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
    req = urllib.request.Request(
        url=url,
        data=json.dumps({"chat_id": chat_id, "text": text[:3900]}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except Exception as exc:
        logger.error("[TG-SEND] Error: %s", exc)
        return False


def _set_tg_webhook(tg_token: str, slug: str) -> bool:
    if not tg_token:
        return False
    webhook_url = f"{_public_base_url()}/webhook/tg/{slug}"
    url = f"https://api.telegram.org/bot{tg_token}/setWebhook"
    req = urllib.request.Request(
        url=url,
        data=json.dumps({"url": webhook_url}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except Exception as exc:
        logger.warning("[TG-SETUP] Error configurando webhook: %s", exc)
        return False


_CLOUD_LAST_VOICE: Dict[str, bool] = {}
_CLOUD_LAST_WA_ERROR: Dict[str, str] = {}


def _decide_cloud_voice_delivery(
    conv_key: str,
    inbound_text: str,
    clean_reply: str,
    inbound_was_audio: bool,
    quantico_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, bool]:
    """
    Devuelve (send_voice, send_text_data_followup) bajo la regla Voz-Espejo Inteligente:
    - Si cliente mando nota de voz o pidio voz: sostiene la charla en voz (y si hay cuentas/precios largos, suma texto copiable).
    - Si cliente escribio texto: obedece la economia de Quantico (texto por defecto + audio tactico en gancho/rescate/cierre).
    """
    asked_audio = bool(re.search(r"\b(audio|nota de voz|hablame|háblame|mandame.*voz|mándame.*voz|escucharte|por voz)\b", inbound_text or "", flags=re.I))
    has_structured_data = bool(re.search(r"(https?://|\d{7,}|\n\s*[-•*]\s+|nequi|bancolombia|daviplata|ahorros|cuenta)", clean_reply or "", flags=re.I))
    q_mode = str((quantico_meta or {}).get("channel_mode") or "")

    if inbound_was_audio or asked_audio:
        return True, has_structured_data

    if q_mode:
        if q_mode == "TEXT_ONLY":
            return False, False
        if q_mode == "AUDIO_PLUS_TEXT_DATA":
            return True, has_structured_data
        if has_structured_data:
            return False, False
        return True, False

    if has_structured_data or _CLOUD_LAST_VOICE.get(conv_key, False):
        return False, False
    return len(clean_reply or "") <= 240 and (hash(f"{conv_key}:{len(clean_reply)}") % 5 == 0), False


def _should_send_cloud_voice(conv_key: str, inbound_text: str, clean_reply: str, inbound_was_audio: bool) -> bool:
    send_v, _ = _decide_cloud_voice_delivery(conv_key, inbound_text, clean_reply, inbound_was_audio, None)
    return send_v


def _process_wa_events(tenant_slug: str, payload: Dict[str, Any]) -> None:
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT wa_phone_id, wa_token_enc FROM tenants WHERE slug = %s", (tenant_slug,))
                row = cur.fetchone()
        if not row:
            logger.warning("[WA-BG] Tenant '%s' no existe en tabla tenants.", tenant_slug)
            return
        wa_token = decrypt_secret(row.get("wa_token_enc", ""))
        phone_id = row.get("wa_phone_id", "")
        if not phone_id or not wa_token:
            logger.warning("[WA-BG] Tenant '%s' sin wa_phone_id o wa_token descifrable.", tenant_slug)
            return
    except Exception as exc:
        logger.error("[WA-BG] Error cargando tenant %s: %s", tenant_slug, exc)
        return

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            contacts_map = {
                str(c.get("wa_id") or "").strip(): str((c.get("profile") or {}).get("name") or "").strip()
                for c in value.get("contacts", [])
                if c.get("wa_id")
            }
            messages = value.get("messages", [])
            if not messages:
                logger.info("[WA-BG] Evento sin 'messages' (posible estado/lectura) para tenant '%s'.", tenant_slug)
                continue
            for msg in messages:
                sender = str(msg.get("from") or "").strip()
                msg_id = str(msg.get("id") or "").strip()
                msg_type = str(msg.get("type") or "").strip()
                if not sender or _is_wa_duplicate(msg_id):
                    continue

                text_body = ""
                audio_b64 = audio_mime = image_b64 = image_mime = None
                inbound_audio_dur = 0.0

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
                    audio_b64, audio_mime = _download_wa_media(aid, wa_token)
                    if audio_b64:
                        try:
                            inbound_audio_dur = _get_bytes_duration_seconds(base64.b64decode(audio_b64), suffix=".ogg")
                        except Exception:
                            inbound_audio_dur = 0.0
                elif msg_type == "image":
                    img = msg.get("image") or {}
                    text_body = str(img.get("caption") or "").strip()
                    image_b64, image_mime = _download_wa_media(str(img.get("id") or "").strip(), wa_token)
                else:
                    logger.info("[WA-BG] Tipo de mensaje no manejado (%s) de %s.", msg_type, sender)
                    continue

                if not text_body and not audio_b64 and not image_b64:
                    continue

                _apply_inbound_listening_pace(inbound_audio_dur)

                handled = _handle_incoming_message_with_meta(
                    tenant_slug=tenant_slug,
                    channel="whatsapp",
                    sender_id=sender,
                    sender_name=contacts_map.get(sender, ""),
                    text_body=text_body,
                    audio_b64=audio_b64,
                    audio_mime=audio_mime,
                    image_b64=image_b64,
                    image_mime=image_mime,
                )
                if handled:
                    clean_reply, raw_reply, voice_id, q_meta = handled
                    send_v, send_txt_data = _decide_cloud_voice_delivery(
                        f"wa:{tenant_slug}:{sender}", text_body, clean_reply, bool(audio_b64), q_meta
                    )
                    if send_v:
                        ogg_bytes, out_dur = _synthesize_reply_ogg_bytes(raw_reply, voice_id, tenant_slug)
                        if ogg_bytes:
                            _hold_wa_recording_pace(phone_id, wa_token, sender, msg_id, min(out_dur, 6.0))
                            if _send_wa_voice(phone_id, wa_token, sender, ogg_bytes):
                                _CLOUD_LAST_VOICE[f"wa:{tenant_slug}:{sender}"] = True
                                if send_txt_data:
                                    _send_wa_text(phone_id, wa_token, sender, clean_reply, tenant_slug=tenant_slug)
                                continue
                    _CLOUD_LAST_VOICE[f"wa:{tenant_slug}:{sender}"] = False
                    _send_wa_text(phone_id, wa_token, sender, clean_reply, tenant_slug=tenant_slug)


def _process_tg_update(tenant_slug: str, payload: Dict[str, Any]) -> None:
    msg = payload.get("message") or {}
    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id") or "").strip()
    if not chat_id:
        return
    sender_name = str((msg.get("from") or {}).get("first_name") or "").strip()

    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT tg_token_enc FROM tenants WHERE slug = %s", (tenant_slug,))
                row = cur.fetchone()
        if not row:
            logger.warning("[TG-BG] Tenant '%s' no existe en tabla tenants.", tenant_slug)
            return
        tg_token = decrypt_secret(row.get("tg_token_enc", ""))
        if not tg_token:
            logger.warning("[TG-BG] Tenant '%s' sin tg_token descifrable.", tenant_slug)
            return
    except Exception as exc:
        logger.error("[TG-BG] Error cargando tenant %s: %s", tenant_slug, exc)
        return

    text_body = str(msg.get("text") or msg.get("caption") or "").strip()
    audio_b64 = audio_mime = image_b64 = image_mime = None
    inbound_audio_dur = 0.0

    voice_obj = msg.get("voice") or msg.get("audio")
    if isinstance(voice_obj, dict) and voice_obj.get("file_id"):
        fid = str(voice_obj.get("file_id") or "").strip()
        mime_hint = str(voice_obj.get("mime_type") or "audio/ogg").split(";")[0].strip() or "audio/ogg"
        audio_b64, audio_mime, inbound_audio_dur = _download_tg_media(tg_token, fid, default_mime=mime_hint, suffix=".ogg")
        if inbound_audio_dur <= 0 and voice_obj.get("duration"):
            try:
                inbound_audio_dur = float(voice_obj.get("duration") or 0)
            except Exception:
                inbound_audio_dur = 0.0

    photos = msg.get("photo")
    if isinstance(photos, list) and photos:
        best_photo = photos[-1]
        pid = str((best_photo or {}).get("file_id") or "").strip()
        if pid:
            image_b64, image_mime, _ = _download_tg_media(tg_token, pid, default_mime="image/jpeg", suffix=".jpg")

    if not text_body and not audio_b64 and not image_b64:
        return

    _apply_inbound_listening_pace(inbound_audio_dur)

    handled = _handle_incoming_message_with_meta(
        tenant_slug=tenant_slug,
        channel="telegram",
        sender_id=chat_id,
        sender_name=sender_name,
        text_body=text_body,
        audio_b64=audio_b64,
        audio_mime=audio_mime,
        image_b64=image_b64,
        image_mime=image_mime,
    )
    if handled:
        clean_reply, raw_reply, voice_id, q_meta = handled
        send_v, send_txt_data = _decide_cloud_voice_delivery(
            f"tg:{tenant_slug}:{chat_id}", text_body, clean_reply, bool(audio_b64), q_meta
        )
        if send_v:
            ogg_bytes, out_dur = _synthesize_reply_ogg_bytes(raw_reply, voice_id, tenant_slug)
            if ogg_bytes:
                _hold_tg_recording_pace(tg_token, chat_id, min(out_dur, 7.0))
                if _send_tg_voice(tg_token, chat_id, ogg_bytes, out_dur):
                    _CLOUD_LAST_VOICE[f"tg:{tenant_slug}:{chat_id}"] = True
                    if send_txt_data:
                        _send_tg_text(tg_token, chat_id, clean_reply)
                    return
        _CLOUD_LAST_VOICE[f"tg:{tenant_slug}:{chat_id}"] = False
        _send_tg_chat_action(tg_token, chat_id, "typing")
        _send_tg_text(tg_token, chat_id, clean_reply)


# ==============================================================================
# ENDPOINTS DE SALUD, SETUP, INVENTARIO, LICENCIAS, PROSODIA Y VOZ
# ==============================================================================

class SetupRequest(BaseModel):
    slug: str
    business_name: str
    system_prompt: str = ""
    voice_id: str = "es-CO-SalomeNeural"
    wa_phone_id: str = ""
    wa_token: str = ""
    wa_verify_token: str = "nico5000_webhook_2026"
    tg_token: str = ""
    license_days: int = 365


class InventoryItem(BaseModel):
    sku: str
    name: str
    price_cop: int
    stock: int = 0
    description: str = ""


class InventorySyncRequest(BaseModel):
    items: List[InventoryItem]
    replace_all: bool = False


class RenewRequest(BaseModel):
    slug: str
    add_days: int = 365
    active: bool = True


class BrainResearchCloudRequest(BaseModel):
    business_name: str
    rubro: str
    ciudad_pais: str = "Colombia (COP)"
    extra_notes: str = ""
    use_web: bool = True


@app.post("/api/brain/research/{slug}")
def cloud_research_rubro(slug: str, req: BrainResearchCloudRequest, x_admin_secret: Optional[str] = Header(default=None)):
    _verify_admin_secret(x_admin_secret)
    clean_slug = re.sub(r"[^a-z0-9_-]", "", slug.lower().strip())
    if not clean_slug:
        raise HTTPException(status_code=400, detail="slug inválido")

    web_data = buscar_contexto_web_rubro(req.rubro, pais=req.ciudad_pais) if (req.use_web and CLOUD_BRAIN_OK and buscar_contexto_web_rubro) else {"sources_used": [], "total_hits": 0, "findings": {}}
    lines = []
    for bk, hits in (web_data.get("findings") or {}).items():
        for h in hits[:3]:
            lines.append(f"- [{bk}] {h.get('title', '')}: {h.get('snippet', '')}")
    research_blob = "\n".join(lines)[:3800] or "Usa tu conocimiento experto del sector en Colombia."

    api_keys = _ordered_gemini_api_keys()
    generated_prompt = ""
    if api_keys:
        model = _env("GEMINI_MODEL", "gemini-2.5-flash")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        meta_prompt = (
            f"Redacta un System Prompt Maestro operativo (máximo 1500 caracteres, en español, segunda persona 'Eres...') "
            f"para un asesor estrella de ventas y servicio al cliente con 20 años de experiencia en '{req.rubro}' "
            f"trabajando para '{req.business_name}' ({req.ciudad_pais}). "
            f"Incluye jerga técnica real del sector, manejo de dolores urgentes, garantías, servicio al cliente, "
            f"neuroventas (Ley del Esquimal, aversión a la pérdida, anclaje) y estricto respeto al inventario real en COP.\n"
            f"NOTAS DEL DUEÑO: {req.extra_notes or 'Estándar comercial transparente en COP.'}\n"
            f"CONTEXTO INVESTIGADO:\n{research_blob}"
        )
        payload = {
            "contents": [{"role": "user", "parts": [{"text": meta_prompt}]}],
            "generationConfig": {"temperature": 0.5, "maxOutputTokens": 650},
        }
        body_mp = json.dumps(payload).encode("utf-8")
        for api_key in api_keys:
            try:
                r_http = urllib.request.Request(
                    url,
                    data=body_mp,
                    method="POST",
                    headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                )
                with urllib.request.urlopen(r_http, timeout=25) as resp:
                    j = json.loads(resp.read().decode("utf-8", errors="replace"))
                parts = j.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                generated_prompt = "".join(p.get("text", "") for p in parts).strip()
                if generated_prompt:
                    _GEMINI_KEY_COOLDOWNS.pop(api_key, None)
                    break
            except urllib.error.HTTPError as he:
                if he.code in (401, 402, 403, 429):
                    _mark_gemini_key_cooldown(api_key, he.code, "brain_research")
                logger.warning("[CLOUD-BRAIN] Fallback manual por error Gemini HTTP %s", he.code)
            except Exception as exc:
                logger.warning("[CLOUD-BRAIN] Fallback manual por error Gemini: %s", exc)

    if not generated_prompt:
        generated_prompt = (
            f"Eres el especialista comercial y de servicio al cliente con 20 años de experiencia en {req.rubro} "
            f"para {req.business_name} ({req.ciudad_pais}). Aplicas la Ley del Esquimal (diagnosticas el dolor real antes de hablar de precio), "
            f"hablas con jerga auténtica del sector, proteges la confianza del cliente con transparencia y respetas estrictamente el inventario en COP. "
            + (f"Políticas: {req.extra_notes}" if req.extra_notes else "")
        )

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE tenants SET business_name = %s, system_prompt = %s, updated_at = NOW()
                WHERE slug = %s RETURNING slug, business_name
                """,
                (req.business_name.strip(), generated_prompt, clean_slug),
            )
            updated = cur.fetchone()
            if not updated:
                raise HTTPException(status_code=404, detail=f"Tenant '{clean_slug}' no existe; créalo primero en /api/setup.")

    return {
        "ok": True,
        "slug": clean_slug,
        "business_name": updated["business_name"],
        "rubro": req.rubro,
        "web_sources": web_data.get("sources_used", []),
        "web_hits": web_data.get("total_hits", 0),
        "system_prompt": generated_prompt,
    }


@app.get("/api/wa/diagnose/{slug}")
def diagnose_whatsapp(slug: str, x_admin_secret: Optional[str] = Header(default=None)):
    _verify_admin_secret(x_admin_secret)
    slug = slug.lower().strip()
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT wa_phone_id, wa_token_enc, wa_verify_token FROM tenants WHERE slug = %s", (slug,))
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Tenant no encontrado.")
    phone_id = str(row.get("wa_phone_id") or "").strip()
    wa_token = decrypt_secret(row.get("wa_token_enc", ""))
    verify_tok = str(row.get("wa_verify_token") or "")
    api_ver = _env("WHATSAPP_API_VERSION", "v21.0")
    out: Dict[str, Any] = {
        "ok": False,
        "slug": slug,
        "has_phone_id": bool(phone_id),
        "has_wa_token": bool(wa_token),
        "webhook_url": f"{_public_base_url()}/webhook/wa/{slug}",
        "verify_token_configured": bool(verify_tok),
        "last_runtime_error": _CLOUD_LAST_WA_ERROR.get(slug, ""),
    }
    if not phone_id or not wa_token:
        out["diagnostico"] = "Falta wa_phone_id o wa_token permanente en /api/setup."
        return out
    try:
        url = f"https://graph.facebook.com/{api_ver}/{phone_id}?fields=display_phone_number,verified_name,quality_rating"
        req = urllib.request.Request(url=url, headers={"Authorization": f"Bearer {wa_token}"}, method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            info = json.loads(resp.read().decode("utf-8", errors="ignore"))
        out["ok"] = True
        out["meta_phone"] = info
        out["diagnostico"] = "Token y Phone Number ID válidos en Meta Graph API."
    except urllib.error.HTTPError as he:
        body = he.read().decode("utf-8", errors="ignore")
        out["http_status"] = he.code
        out["meta_error_raw"] = body[:400]
        if '"code":190' in body or "expired" in body.lower():
            out["diagnostico"] = "TOKEN EXPIRADO (Error 190): estabas usando un token temporal de 24h de Meta. Genera un Permanent System User Token en Meta Business Manager y guárdalo en /api/setup."
        elif '"code":100' in body:
            out["diagnostico"] = "PHONE_NUMBER_ID INVÁLIDO (Error 100): revisa el ID del número en WhatsApp -> Configuración de API."
        else:
            out["diagnostico"] = f"Meta rechazó la credencial (HTTP {he.code})."
    except Exception as exc:
        out["diagnostico"] = f"Error de red consultando Meta Graph API: {exc}"
    return out


@app.get("/")
@app.get("/health")
def health():
    db_status = "disconnected"
    if _env("DATABASE_URL"):
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
            db_status = "connected"
        except Exception as exc:
            db_status = "error"
            logger.error("[HEALTH] Error DB: %s", exc)
    keys_loaded = _get_gemini_api_keys()
    return {
        "ok": True,
        "service": SERVICE_NAME,
        "version": SERVICE_VERSION,
        "db": db_status,
        "tts": "gemini_hybrid" if keys_loaded else "edge_only",
        "gemini_keys_count": len(keys_loaded),
        "quantico_enabled": CLOUD_QUANTICO_OK and (_get_cloud_quantico() is not None),
        "brain_enabled": CLOUD_BRAIN_OK,
        "payment_guard_enabled": RENDER_PAYMENT_GUARD_OK,
        "voices": {
            "female": _resolve_gemini_voice(None, True),
            "male": _resolve_gemini_voice(None, False),
        },
        "status": "online",
    }


@app.get("/api/failover/status")
def cloud_failover_status(x_admin_secret: Optional[str] = Header(default=None)):
    _verify_admin_secret(x_admin_secret)
    keys = _get_gemini_api_keys()
    now = time.time()
    slots = []
    for idx, k in enumerate(keys):
        masked = f"{k[:4]}...{k[-4:]}" if len(k) > 8 else "****"
        slots.append({
            "slot": "primary" if idx == 0 else f"backup_{idx}",
            "masked": masked,
            "cooldown_s": max(0, int(round(_GEMINI_KEY_COOLDOWNS.get(k, 0.0) - now))),
        })
    return {"ok": True, "version": SERVICE_VERSION, "keys": slots, "recent_events": list(_GEMINI_FAILOVER_EVENTS[-8:])}


@app.get("/voices")
def list_voices():
    return {
        "ok": True,
        "version": SERVICE_VERSION,
        "gemini_voices": GEMINI_VOICES,
        "edge_voices": CATALOGO_VOCES,
        "fallbacks": FALLBACK_VOICE,
        "emotions": list(EMOTION_PROFILES.keys()),
    }


@app.get("/api/prosody/{slug}")
def read_prosody(slug: str, x_admin_secret: Optional[str] = Header(default=None)):
    _verify_admin_secret(x_admin_secret)
    clean_slug = re.sub(r"[^a-z0-9_-]", "", slug.lower().strip())
    prof = _get_prosody_profile(clean_slug)
    return {"ok": True, "slug": clean_slug, "prosody": prof}


@app.post("/api/prosody/{slug}")
def save_prosody(slug: str, req: ProsodyUpdateRequest, x_admin_secret: Optional[str] = Header(default=None)):
    _verify_admin_secret(x_admin_secret)
    clean_slug = re.sub(r"[^a-z0-9_-]", "", slug.lower().strip())
    if not clean_slug:
        raise HTTPException(status_code=400, detail="slug inválido")
    emo = req.base_emotion.lower().strip()
    if emo not in EMOTION_PROFILES:
        emo = "complice"
    rate_off = max(-8, min(8, int(req.rate_offset)))
    pitch_off = max(-4, min(4, int(req.pitch_offset)))
    notes = req.style_notes.strip()

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO prosody_profiles (tenant_slug, base_emotion, rate_offset, pitch_offset, style_notes, updated_at)
                VALUES (%s,%s,%s,%s,%s,NOW())
                ON CONFLICT (tenant_slug) DO UPDATE SET
                    base_emotion = EXCLUDED.base_emotion,
                    rate_offset = EXCLUDED.rate_offset,
                    pitch_offset = EXCLUDED.pitch_offset,
                    style_notes = EXCLUDED.style_notes,
                    updated_at = NOW()
                """,
                (clean_slug, emo, rate_off, pitch_off, notes),
            )
    return {
        "ok": True,
        "slug": clean_slug,
        "prosody": {
            "base_emotion": emo,
            "rate_offset": rate_off,
            "pitch_offset": pitch_off,
            "style_notes": notes,
        },
    }


@app.post("/api/setup")
def setup_tenant(req: SetupRequest, x_admin_secret: Optional[str] = Header(default=None)):
    _verify_admin_secret(x_admin_secret)
    slug = re.sub(r"[^a-z0-9_-]", "", req.slug.lower().strip())
    if not slug:
        raise HTTPException(status_code=400, detail="slug inválido")

    norm_voice, _ = _normalize_voice_id(req.voice_id)
    wa_enc = encrypt_secret(req.wa_token.strip()) if req.wa_token.strip() else None
    tg_enc = encrypt_secret(req.tg_token.strip()) if req.tg_token.strip() else None
    expires_at = datetime.now(timezone.utc) + timedelta(days=max(1, int(req.license_days)))

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tenants WHERE slug = %s", (slug,))
            existing = cur.fetchone()
            if existing:
                cur.execute(
                    """
                    UPDATE tenants SET
                        business_name = %s,
                        system_prompt = COALESCE(NULLIF(%s, ''), system_prompt),
                        voice_id = %s,
                        wa_phone_id = COALESCE(NULLIF(%s, ''), wa_phone_id),
                        wa_token_enc = COALESCE(%s, wa_token_enc),
                        wa_verify_token = COALESCE(NULLIF(%s, ''), wa_verify_token),
                        tg_token_enc = COALESCE(%s, tg_token_enc),
                        updated_at = NOW()
                    WHERE slug = %s
                    RETURNING *
                    """,
                    (
                        req.business_name.strip(),
                        req.system_prompt.strip(),
                        norm_voice,
                        req.wa_phone_id.strip(),
                        wa_enc,
                        req.wa_verify_token.strip(),
                        tg_enc,
                        slug,
                    ),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO tenants (
                        slug, business_name, system_prompt, voice_id,
                        wa_phone_id, wa_token_enc, wa_verify_token, tg_token_enc, license_expires_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    RETURNING *
                    """,
                    (
                        slug,
                        req.business_name.strip(),
                        req.system_prompt.strip(),
                        norm_voice,
                        req.wa_phone_id.strip(),
                        wa_enc or "",
                        req.wa_verify_token.strip() or "nico5000_webhook_2026",
                        tg_enc or "",
                        expires_at,
                    ),
                )
            # FIX psycopg3 HTTP 500: capturar RETURNING * ANTES de ejecutar INSERT INTO prosody_profiles
            tenant = cur.fetchone()
            cur.execute(
                """
                INSERT INTO prosody_profiles (tenant_slug, base_emotion, rate_offset, pitch_offset, style_notes, updated_at)
                VALUES (%s, 'complice', 0, 0, '', NOW())
                ON CONFLICT (tenant_slug) DO NOTHING
                """,
                (slug,),
            )

    if not tenant:
        raise HTTPException(status_code=500, detail="No se pudo persistir la ficha del tenant en PostgreSQL.")
    effective_tg_tok = req.tg_token.strip() or decrypt_secret(tenant.get("tg_token_enc", ""))
    tg_hook_ok = _set_tg_webhook(effective_tg_tok, slug) if effective_tg_tok else False
    persona = _resolve_persona(tenant["voice_id"], tenant["business_name"])
    base = _public_base_url()
    return {
        "ok": True,
        "slug": slug,
        "business_name": tenant["business_name"],
        "persona": {"name": persona["name"], "gender": persona["gender"], "voice_id": persona["voice_id"]},
        "wa_webhook_url": f"{base}/webhook/wa/{slug}",
        "tg_webhook_url": f"{base}/webhook/tg/{slug}",
        "tg_webhook_configured": tg_hook_ok,
        "license": evaluate_license(tenant),
    }


@app.post("/api/admin/renew")
def renew_license(req: RenewRequest, x_admin_secret: Optional[str] = Header(default=None)):
    _verify_admin_secret(x_admin_secret)
    slug = req.slug.lower().strip()
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tenants WHERE slug = %s", (slug,))
            tenant = cur.fetchone()
            if not tenant:
                raise HTTPException(status_code=404, detail="Cliente no encontrado")
            now = datetime.now(timezone.utc)
            current_exp = tenant["license_expires_at"]
            base_dt = current_exp if (current_exp and current_exp > now) else now
            new_exp = base_dt + timedelta(days=int(req.add_days))
            cur.execute(
                "UPDATE tenants SET license_expires_at = %s, active = %s, updated_at = NOW() WHERE slug = %s RETURNING *",
                (new_exp, req.active, slug),
            )
            updated = cur.fetchone()
    return {"ok": True, "slug": slug, "license": evaluate_license(updated)}


@app.post("/api/inventory/{slug}")
def sync_inventory(slug: str, req: InventorySyncRequest, x_admin_secret: Optional[str] = Header(default=None)):
    _verify_admin_secret(x_admin_secret)
    slug = slug.lower().strip()
    with get_db() as conn:
        with conn.cursor() as cur:
            if req.replace_all:
                cur.execute("DELETE FROM inventory WHERE tenant_slug = %s", (slug,))
            for item in req.items:
                cur.execute(
                    """
                    INSERT INTO inventory (tenant_slug, sku, name, price_cop, stock, description, updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,NOW())
                    ON CONFLICT (tenant_slug, sku) DO UPDATE SET
                        name = EXCLUDED.name,
                        price_cop = EXCLUDED.price_cop,
                        stock = EXCLUDED.stock,
                        description = EXCLUDED.description,
                        updated_at = NOW()
                    """,
                    (slug, item.sku.strip(), item.name.strip(), int(item.price_cop), int(item.stock), item.description.strip()),
                )
    return {"ok": True, "slug": slug, "synced": len(req.items)}


@app.get("/api/state/{slug}")
def get_tenant_state(slug: str, x_admin_secret: Optional[str] = Header(default=None)):
    _verify_admin_secret(x_admin_secret)
    slug = slug.lower().strip()
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tenants WHERE slug = %s", (slug,))
            tenant = cur.fetchone()
            if not tenant:
                raise HTTPException(status_code=404, detail="Cliente no encontrado")
            lic = evaluate_license(tenant)
            if not lic["allowed"]:
                return JSONResponse(status_code=402, content={"ok": False, "license": lic})
            cur.execute(
                "SELECT id, channel, sender_id, sender_name, summary, created_at FROM alerts WHERE tenant_slug = %s AND acknowledged = FALSE ORDER BY created_at DESC LIMIT 30",
                (slug,),
            )
            alerts = [dict(a, created_at=a["created_at"].isoformat()) for a in cur.fetchall()]
    persona = _resolve_persona(tenant.get("voice_id", "es-CO-SalomeNeural"), tenant["business_name"])
    return {
        "ok": True,
        "slug": slug,
        "business_name": tenant["business_name"],
        "persona": {"name": persona["name"], "gender": persona["gender"], "voice_id": persona["voice_id"]},
        "prosody": _get_prosody_profile(slug),
        "license": lic,
        "alerts": alerts,
    }


@app.post("/api/alerts/{slug}/{alert_id}/ack")
def ack_alert(slug: str, alert_id: int, x_admin_secret: Optional[str] = Header(default=None)):
    _verify_admin_secret(x_admin_secret)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE alerts SET acknowledged = TRUE WHERE tenant_slug = %s AND id = %s", (slug.lower().strip(), alert_id))
    return {"ok": True}


@app.post("/tts")
@app.post("/speak")
async def synthesize_voice(req: TTSRequest, x_voice_secret: Optional[str] = Header(default=None)):
    voice_secret = _env("VOICE_SECRET")
    if voice_secret:
        provided = (req.secret or x_voice_secret or "").strip()
        if not provided or not hmac.compare_digest(provided, voice_secret):
            raise HTTPException(status_code=401, detail="No autorizado")

    raw_text = (req.text if req.text is not None else req.texto) or ""
    saved_prof = _get_prosody_profile(req.tenant_slug or _env("DEFAULT_TENANT_SLUG", "plaxebo39"))
    emotion, cue = extract_emotion_and_cue(
        raw_text,
        req.emotion,
        req.cue,
        default_emotion=saved_prof.get("base_emotion", "complice"),
    )
    cleaned = clean_voice_text(raw_text)
    if not cleaned:
        raise HTTPException(status_code=400, detail="Texto vacío")

    req_voice = req.fallback_voice or req.voice_name or req.voice
    voice_id, is_female = _normalize_voice_id(req_voice, gender_hint=req.gender)
    voice_mode = (req.voice_mode or req.mode or emotion or "alegre").strip().lower()
    engine_req = (req.engine or _env("TTS_DEFAULT_ENGINE", "gemini_hybrid")).strip().lower()

    fd_out, final_ogg = tempfile.mkstemp(prefix="nico_final_", suffix=".ogg")
    os.close(fd_out)

    try:
        # 1) Motor titular: Gemini TTS con direccion actoral y EQ diferenciada Ximena/Nico
        if engine_req != "edge" and _get_gemini_api_keys():
            g_voice = _resolve_gemini_voice(req.gemini_voice, is_female)
            incoming_style = (req.style_prompt or "").strip()
            if not is_female and (not incoming_style or "pausa" not in incoming_style.lower()):
                style_prompt = _default_gemini_style_prompt(False, voice_mode)
            else:
                style_prompt = incoming_style or _default_gemini_style_prompt(is_female, voice_mode)

            ok_g, model_used = await asyncio.to_thread(
                _synth_gemini_tts_opus_sync, cleaned, g_voice, style_prompt, final_ogg, is_female
            )
            if ok_g:
                duration = await asyncio.to_thread(_get_duration_seconds, final_ogg)
                with open(final_ogg, "rb") as fh:
                    b64_audio = base64.b64encode(fh.read()).decode("ascii")
                return {
                    "ok": True,
                    "engine_used": "gemini_tts",
                    "model": model_used,
                    "voice": g_voice,
                    "persona": "Ximena" if is_female else "NICO",
                    "gender": "female" if is_female else "male",
                    "voice_mode": voice_mode,
                    "emotion": emotion,
                    "duration": duration,
                    "ogg_base64": b64_audio,
                    "version": SERVICE_VERSION,
                }
            if _is_strict_voice_lock():
                raise HTTPException(status_code=429, detail="Cuota temporal de Gemini TTS; respaldo Edge-TTS deshabilitado por identidad fija.")

        # 2) Respaldo Edge-TTS (solo si TTS_STRICT_VOICE=0 o engine='edge')
        prof = EMOTION_PROFILES.get(emotion, EMOTION_PROFILES["neutral"])
        rate_num = max(
            -15,
            min(20, _parse_rate_num(req.rate, 3) + prof["rate_delta"] + int(saved_prof.get("rate_offset", 0))),
        )
        pitch_num = max(
            -8,
            min(8, _parse_pitch_num(req.pitch, 0) + prof["pitch_delta"] + int(saved_prof.get("pitch_offset", 0))),
        )
        rate_str = f"{rate_num:+d}%"
        pitch_str = f"{pitch_num:+d}Hz"
        cue_asset = _resolve_cue_asset(cue, is_female)

        ok, voice_used = await _synth_single_pass_opus_async(
            text=cleaned,
            voice_id=voice_id,
            rate=rate_str,
            pitch=pitch_str,
            is_female=is_female,
            emotion=emotion,
            cue_asset=cue_asset,
            out_ogg=final_ogg,
        )
        if not ok:
            raise HTTPException(status_code=500, detail="No se pudo generar audio")

        duration = await asyncio.to_thread(_get_duration_seconds, final_ogg)
        with open(final_ogg, "rb") as fh:
            b64_audio = base64.b64encode(fh.read()).decode("ascii")

        return {
            "ok": True,
            "engine_used": "edge_tts_fallback",
            "voice": voice_used,
            "persona": "Nicole" if is_female else "NICO",
            "gender": "female" if is_female else "male",
            "voice_mode": voice_mode,
            "emotion": emotion,
            "rate": rate_str,
            "pitch": pitch_str,
            "cue_used": cue if cue_asset else None,
            "duration": duration,
            "ogg_base64": b64_audio,
            "version": SERVICE_VERSION,
        }
    finally:
        _safe_remove(final_ogg)


# ==============================================================================
# WEBHOOKS MULTI-CLIENTE (WHATSAPP + TELEGRAM) + RETROCOMPATIBILIDAD
# ==============================================================================

@app.get("/webhook")
def legacy_wa_verify(
    hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
):
    expected = _env("VERIFY_TOKEN", "nico5000_webhook_2026")
    if hub_mode == "subscribe" and hub_verify_token and hub_challenge and hmac.compare_digest(hub_verify_token, expected):
        return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Verification failed")


@app.post("/webhook")
async def legacy_wa_receive(request: Request, background_tasks: BackgroundTasks):
    raw_body = await request.body()
    payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    default_slug = _env("DEFAULT_TENANT_SLUG", "plaxebo39")
    if isinstance(payload, dict) and payload.get("object"):
        background_tasks.add_task(_process_wa_events, default_slug, payload)
    return JSONResponse(content={"status": "ok"}, status_code=200)


@app.get("/webhook/wa/{slug}")
def tenant_wa_verify(
    slug: str,
    hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
):
    expected = _env("VERIFY_TOKEN", "nico5000_webhook_2026")
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT wa_verify_token FROM tenants WHERE slug = %s", (slug.lower().strip(),))
                row = cur.fetchone()
                if row and row.get("wa_verify_token"):
                    expected = row["wa_verify_token"]
    except Exception:
        pass
    if hub_mode == "subscribe" and hub_verify_token and hub_challenge and hmac.compare_digest(hub_verify_token, expected):
        return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Verification failed")


@app.post("/webhook/wa/{slug}")
async def tenant_wa_receive(slug: str, request: Request, background_tasks: BackgroundTasks):
    raw_body = await request.body()
    payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    if isinstance(payload, dict):
        background_tasks.add_task(_process_wa_events, slug.lower().strip(), payload)
    return JSONResponse(content={"status": "ok"}, status_code=200)


@app.post("/webhook/tg/{slug}")
async def tenant_tg_receive(slug: str, request: Request, background_tasks: BackgroundTasks):
    raw_body = await request.body()
    payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    if isinstance(payload, dict):
        background_tasks.add_task(_process_tg_update, slug.lower().strip(), payload)
    return JSONResponse(content={"ok": True}, status_code=200)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))

# === FIN app.py (NICO-CORE v3.0.1) ===
