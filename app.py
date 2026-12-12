# -*- coding: utf-8 -*-
"""
NICO-CORE v2.0.0 // Motor Multi-Cliente 24/7 (Supabase PostgreSQL + WhatsApp + Telegram + Voz Paisa + Licencias)
Render + Docker + FastAPI + Edge-TTS + FFmpeg + Psycopg3 + AES-256-GCM
"""

import asyncio
import base64
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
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
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import edge_tts
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel

SERVICE_VERSION = "2.0.0"
SERVICE_NAME = "nico-core"
app = FastAPI(title="NICO-CORE v2.0.0", version=SERVICE_VERSION)

logger = logging.getLogger("nico_core")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BREATH_ASSET_PATH = os.path.join(BASE_DIR, "respiro_suave.ogg")

_WA_DEDUP_LOCK = threading.Lock()
_WA_SEEN_IDS: "OrderedDict[str, float]" = OrderedDict()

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
# BASE DE DATOS POSTGRESQL (SUPABASE)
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
# MOTOR DE VOZ PAISA (EDGE-TTS + FFMPEG)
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


class TTSRequest(BaseModel):
    text: str
    voice: str = "es-CO-SalomeNeural"
    rate: str = "+4%"
    pitch: str = "+0Hz"
    breath_prob: float = 0.35
    mode: Optional[str] = None
    secret: Optional[str] = None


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
    raw = re.sub(r"\[\s*(?:RADAR|ALERTA)\s*:[^\]]*\]", " ", raw, flags=re.I)
    raw = re.sub(r"\[[^\]]{1,90}\]", " ", raw)
    raw = re.sub(r"https?://\S+", " ", raw)
    raw = re.sub(r"[*_`~#<>|{}]+", "", raw)
    raw = re.sub(r"[\U00010000-\U0010ffff]", " ", raw)
    raw = re.sub(r"\$\s*([\d.,]+)\s*(?:COP|cop)?\b", _cop_to_spoken, raw)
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
    ]
    for pat, rep in replacements:
        raw = re.sub(pat, rep, raw, flags=re.I)

    raw = re.sub(r"\s*\(([^)]{1,140})\)\s*", r", \1, ", raw)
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
    phrase: str, base_rate: int, base_pitch: int, is_female: bool, idx: int, total: int, mode: str = "chat_mode"
) -> Tuple[str, str]:
    p_low = phrase.lower()
    r_delta, p_delta = 0, 0
    if mode == "close_mode":
        if "?" in phrase:
            r_delta += 1
            p_delta += 1
        elif idx == total - 1 and total > 1:
            r_delta -= 1
    else:
        if "?" in phrase or p_low.startswith(("qué ", "que ", "cómo ", "como ", "cuál ", "cual ")):
            r_delta += 2
            p_delta += 2 if is_female else 1
        elif "!" in phrase or any(k in p_low for k in ("chimba", "excelente", "de una", "firme", "joya")):
            r_delta += 3
            p_delta += 2 if is_female else 1
        elif any(k in p_low for k in ("cuidado", "ojo", "pero", "cuesta", "vale")):
            r_delta -= 2
            p_delta -= 1
        if idx == total - 1 and total > 1:
            r_delta -= 1
    return f"{max(-15, min(22, base_rate + r_delta)):+d}%", f"{max(-8, min(8, base_pitch + p_delta)):+d}Hz"


def _get_duration_seconds(path: str) -> float:
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return round(max(1.0, float((proc.stdout or "").strip())), 2)
    except Exception:
        return 4.0


def _safe_remove(path: str) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass


def _build_silence_ogg(out_path: str, duration_s: float) -> bool:
    try:
        dur = max(0.08, min(0.50, float(duration_s)))
        proc = subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", f"{dur:.2f}",
             "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1", out_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6, check=False,
        )
        return proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 80
    except Exception:
        return False


def _build_subtle_breath_ogg(out_path: str, is_female: bool) -> bool:
    try:
        if os.path.exists(BREATH_ASSET_PATH) and os.path.getsize(BREATH_ASSET_PATH) > 100:
            proc = subprocess.run(
                ["ffmpeg", "-y", "-i", BREATH_ASSET_PATH,
                 "-af", "volume=0.20,afade=t=in:st=0:d=0.10,afade=t=out:st=0.24:d=0.18",
                 "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1", out_path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8, check=False,
            )
            return proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 100
        hp, lp = (450, 2500) if is_female else (340, 2000)
        af = f"highpass=f={hp},lowpass=f={lp},volume=0.04,afade=t=in:st=0:d=0.14,afade=t=out:st=0.22:d=0.20"
        proc = subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "anoisesrc=d=0.40:c=pink:r=48000", "-af", af,
             "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1", out_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8, check=False,
        )
        return proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 100
    except Exception:
        return False


def _master_mp3_to_opus(tmp_mp3: str, out_ogg: str, is_female: bool) -> bool:
    af = (
        "highpass=f=85,equalizer=f=210:t=q:w=1.1:g=2.0,equalizer=f=4600:t=q:w=1.6:g=-2.2,equalizer=f=8500:t=q:w=1.2:g=1.2"
        if is_female else
        "highpass=f=70,equalizer=f=150:t=q:w=1.2:g=2.2,equalizer=f=4500:t=q:w=1.5:g=-2.2"
    )
    proc = subprocess.run(
        ["ffmpeg", "-y", "-i", tmp_mp3, "-af", af, "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1", out_ogg],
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
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_path, "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", final_ogg],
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
) -> str:
    api_key = _env("GEMINI_API_KEY")
    if not api_key:
        logger.error("[GEMINI] Falta GEMINI_API_KEY en Render.")
        return "Dame un segundo que estoy ajustando conexión. ¿Qué producto estás buscando?"

    inv_lines = [
        f"- {i['name']} (SKU: {i['sku']}) | Precio: ${int(i['price_cop']):,} COP | Stock: {i['stock']} | {i.get('description', '')}"
        for i in inventory
    ]
    inv_block = "\n".join(inv_lines) if inv_lines else "Sin productos cargados aún."

    base_prompt = tenant.get("system_prompt") or (
        f"Eres NICO, asesor comercial de {tenant['business_name']}. "
        "Habla natural, cercano y claro en español colombiano (precios siempre en COP). "
        "Solo ofrece productos que estén en el inventario real con stock > 0. "
        "Si el cliente confirma compra, pide datos de pago o pide despacho, incluye al final exactamente la etiqueta [ALERTA: resumen corto del pedido]."
    )

    system_text = f"{base_prompt}\n\nINVENTARIO REAL DISPONIBLE:\n{inv_block}"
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

    model = _env("GEMINI_MODEL", "gemini-2.5-flash")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "system_instruction": {"parts": [{"text": system_text}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.65, "maxOutputTokens": 600},
    }

    req = urllib.request.Request(
        url=url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=35) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        reply = "".join(p.get("text", "") for p in parts).strip()
        return reply or "Cuéntame qué estás buscando y te paso opciones y precio en COP de una."
    except Exception as exc:
        logger.error("[GEMINI] Error consultando modelo: %s", exc)
        return "Dame un segundito que me entró un pico de señal. Repíteme qué producto estás buscando y te ayudo ya mismo."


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
    )

    alert_match = re.search(r"\[\s*ALERTA\s*:\s*([^\]]+)\]", reply, flags=re.I)
    alert_summary = alert_match.group(1).strip() if alert_match else None
    clean_reply = re.sub(r"\[\s*ALERTA\s*:[^\]]*\]", "", reply, flags=re.I).strip()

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

    return clean_reply


# ==============================================================================
# UTILIDADES WHATSAPP Y TELEGRAM
# ==============================================================================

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


def _send_wa_text(phone_number_id: str, wa_token: str, to_number: str, text: str) -> bool:
    if not phone_number_id or not wa_token or not to_number or not text:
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
    except Exception as exc:
        logger.error("[WA-SEND] Error enviando a %s: %s", to_number, exc)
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


def _process_wa_events(tenant_slug: str, payload: Dict[str, Any]) -> None:
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT wa_phone_id, wa_token_enc FROM tenants WHERE slug = %s", (tenant_slug,))
                row = cur.fetchone()
        if not row:
            return
        wa_token = decrypt_secret(row.get("wa_token_enc", ""))
        phone_id = row.get("wa_phone_id", "")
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
            for msg in value.get("messages", []):
                sender = str(msg.get("from") or "").strip()
                msg_id = str(msg.get("id") or "").strip()
                msg_type = str(msg.get("type") or "").strip()
                if not sender or _is_wa_duplicate(msg_id):
                    continue

                text_body = ""
                audio_b64 = audio_mime = image_b64 = image_mime = None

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
                elif msg_type == "image":
                    img = msg.get("image") or {}
                    text_body = str(img.get("caption") or "").strip()
                    image_b64, image_mime = _download_wa_media(str(img.get("id") or "").strip(), wa_token)

                if not text_body and not audio_b64 and not image_b64:
                    continue

                reply = _handle_incoming_message(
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
                if reply:
                    _send_wa_text(phone_id, wa_token, sender, reply)


def _process_tg_update(tenant_slug: str, payload: Dict[str, Any]) -> None:
    msg = payload.get("message") or {}
    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id") or "").strip()
    text_body = str(msg.get("text") or "").strip()
    if not chat_id or not text_body:
        return
    sender_name = str((msg.get("from") or {}).get("first_name") or "").strip()
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT tg_token_enc FROM tenants WHERE slug = %s", (tenant_slug,))
                row = cur.fetchone()
        if not row:
            return
        tg_token = decrypt_secret(row.get("tg_token_enc", ""))
    except Exception:
        return

    reply = _handle_incoming_message(
        tenant_slug=tenant_slug,
        channel="telegram",
        sender_id=chat_id,
        sender_name=sender_name,
        text_body=text_body,
    )
    if reply:
        _send_tg_text(tg_token, chat_id, reply)


# ==============================================================================
# ENDPOINTS DE SALUD, SETUP, INVENTARIO, LICENCIAS Y VOZ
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
            logger.error("[HEALTH] Error DB: %s", exc)
    return {
        "ok": True,
        "service": SERVICE_NAME,
        "version": SERVICE_VERSION,
        "db": db_status,
        "status": "online",
    }


@app.get("/voices")
def list_voices():
    return {"ok": True, "version": SERVICE_VERSION, "voices": CATALOGO_VOCES, "fallbacks": FALLBACK_VOICE}


@app.post("/api/setup")
def setup_tenant(req: SetupRequest, x_admin_secret: Optional[str] = Header(default=None)):
    _verify_admin_secret(x_admin_secret)
    slug = re.sub(r"[^a-z0-9_-]", "", req.slug.lower().strip())
    if not slug:
        raise HTTPException(status_code=400, detail="slug inválido")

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
                        system_prompt = %s,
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
                        req.voice_id.strip(),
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
                        req.voice_id.strip(),
                        req.wa_phone_id.strip(),
                        wa_enc or "",
                        req.wa_verify_token.strip() or "nico5000_webhook_2026",
                        tg_enc or "",
                        expires_at,
                    ),
                )
            tenant = cur.fetchone()

    tg_hook_ok = _set_tg_webhook(req.tg_token.strip(), slug) if req.tg_token.strip() else False
    base = _public_base_url()
    return {
        "ok": True,
        "slug": slug,
        "business_name": tenant["business_name"],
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
    return {"ok": True, "slug": slug, "business_name": tenant["business_name"], "license": lic, "alerts": alerts}


@app.post("/api/alerts/{slug}/{alert_id}/ack")
def ack_alert(slug: str, alert_id: int, x_admin_secret: Optional[str] = Header(default=None)):
    _verify_admin_secret(x_admin_secret)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE alerts SET acknowledged = TRUE WHERE tenant_slug = %s AND id = %s", (slug.lower().strip(), alert_id))
    return {"ok": True}


@app.post("/tts")
async def synthesize_voice(req: TTSRequest, x_voice_secret: Optional[str] = Header(default=None)):
    voice_secret = _env("VOICE_SECRET")
    if voice_secret:
        provided = (req.secret or x_voice_secret or "").strip()
        if not provided or not hmac.compare_digest(provided, voice_secret):
            raise HTTPException(status_code=401, detail="No autorizado")

    turn_mode = detect_turn_mode(req.text, req.mode)
    cleaned = clean_voice_text(req.text)
    if not cleaned:
        raise HTTPException(status_code=400, detail="Texto vacío")

    phrases = split_into_phrases(cleaned)
    voice_id, is_female = _normalize_voice_id(req.voice)
    base_rate = _parse_rate_num(req.rate, 4)
    base_pitch = _parse_pitch_num(req.pitch, 0)
    prob = 0.0 if turn_mode == "close_mode" else max(0.0, min(0.60, float(req.breath_prob or 0.35)))
    pause_s = 0.12 if turn_mode == "close_mode" else 0.22

    segment_files: List[str] = []
    temp_extras: List[str] = []
    breath_file = silence_file = ""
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
            raise HTTPException(status_code=500, detail="No se pudo generar audio")
        if len(segment_files) == 1:
            with open(segment_files[0], "rb") as src, open(final_ogg, "wb") as dst:
                dst.write(src.read())
        elif not await asyncio.to_thread(_concat_opus_files, segment_files, final_ogg):
            raise HTTPException(status_code=500, detail="Error uniendo segmentos")

        duration = await asyncio.to_thread(_get_duration_seconds, final_ogg)
        with open(final_ogg, "rb") as fh:
            b64_audio = base64.b64encode(fh.read()).decode("ascii")

        return {"ok": True, "voice": voice_used, "mode": turn_mode, "phrases": total, "duration": duration, "ogg_base64": b64_audio, "version": SERVICE_VERSION}
    finally:
        for sf in set(segment_files):
            if sf not in temp_extras:
                _safe_remove(sf)
        for ex in temp_extras:
            _safe_remove(ex)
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
    if isinstance(payload, dict) and payload.get("object"):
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

# === FIN app.py ===
