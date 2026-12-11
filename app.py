# -*- coding: utf-8 -*-
"""
NICO-VOZ // Micro-servicio 24/7 de Notas de Voz Paisas + Puente WhatsApp <-> Cerebro NICO 5000
Render + Docker + FastAPI + Edge-TTS + FFmpeg
"""

import asyncio
import base64
from collections import OrderedDict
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

import edge_tts
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

SERVICE_VERSION = "1.4.0"
app = FastAPI(title="NICO-VOZ PAISA", version=SERVICE_VERSION)

wa_logger = logging.getLogger("nico_voz.whatsapp")
if not wa_logger.handlers:
    logging.basicConfig(level=logging.INFO)

VOICE_SECRET = os.environ.get("VOICE_SECRET", "").strip()
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BREATH_ASSET_PATH = os.path.join(BASE_DIR, "respiro_suave.ogg")

_WA_DEDUP_LOCK = threading.Lock()
_WA_SEEN_IDS: "OrderedDict[str, float]" = OrderedDict()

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
    mode: Optional[str] = None  # "chat_mode" | "close_mode" | None (auto)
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
    if not m:
        return default_val
    return max(-15, min(20, int(m.group(1))))


def _parse_pitch_num(p: str, default_val: int = 0) -> int:
    m = re.fullmatch(r"\s*([+-]?\d{1,2})\s*(?:Hz)?\s*", str(p or ""), flags=re.I)
    if not m:
        return default_val
    return max(-8, min(8, int(m.group(1))))


def _normalize_voice_id(voice: str) -> Tuple[str, bool]:
    v = str(voice or "").strip()
    if v in ALL_VOICES:
        return v, (v in CATALOGO_VOCES["female"])
    low = v.lower()
    if any(k in low for k in ("gonzalo", "alonso", "jorge", "alvaro", "tomas", "lorenzo", "male")):
        return "es-CO-GonzaloNeural", False
    return "es-CO-SalomeNeural", True


def detect_turn_mode(raw_text: str, explicit_mode: Optional[str] = None) -> str:
    """Determina si el audio es transaccional (`close_mode`, 0 respiros) o conversacional (`chat_mode`)."""
    if explicit_mode in ("chat_mode", "close_mode"):
        return explicit_mode
    low = str(raw_text or "").lower()
    return "close_mode" if any(m in low for m in _CLOSE_MARKERS) else "chat_mode"


def clean_voice_text(text: str) -> str:
    """Limpia texto para sintesis natural colombiana sin leer etiquetas ni simbolos tecnicos."""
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

    replacements = [
        (r"\bSQLite\s*WAL\b", "la base de datos local"),
        (r"\bSQLite\b", "la base de datos"),
        (r"\bERP\b", "el sistema"),
        (r"\bCOP\b", "pesos"),
        (r"\buds\.?\b", "unidades"),
        (r"\bTG\b", "Telegram"),
        (r"\bWA\b", "WhatsApp"),
        (r"\bIG\b", "Instagram"),
        (r"\bFB\b", "Facebook"),
        (r"\bPlaXebo39\b", "Placebo treinta y nueve"),
        (r"\bNICO\s*5000\b", "Nico cinco mil"),
        (r"\b0\s*por ciento\b", "cero por ciento"),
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
    phrase: str,
    base_rate: int,
    base_pitch: int,
    is_female: bool,
    idx: int,
    total: int,
    mode: str = "chat_mode",
) -> Tuple[str, str]:
    """Ajusta ritmo y tono de forma suave segun la intencion emocional de cada frase."""
    p_low = phrase.lower()
    r_delta = 0
    p_delta = 0

    if mode == "close_mode":
        if "?" in phrase:
            r_delta += 1
            p_delta += 1
        elif idx == total - 1 and total > 1:
            r_delta -= 1
    else:
        if "?" in phrase or p_low.startswith(("qué ", "que ", "cómo ", "como ", "cuál ", "cual ", "cuándo ", "cuando ", "dónde ", "donde ")):
            r_delta += 2
            p_delta += 2 if is_female else 1
        elif "!" in phrase or any(k in p_low for k in ("chimba", "excelente", "de una", "firme", "joya", "qué más", "que mas")):
            r_delta += 3
            p_delta += 2 if is_female else 1
        elif any(k in p_low for k in ("cuidado", "ojo", "pero", "sin embargo", "piénsalo", "piensalo", "cuesta", "vale")):
            r_delta -= 2
            p_delta -= 1

        if idx == total - 1 and total > 1:
            r_delta -= 1

    r_final = max(-15, min(22, base_rate + r_delta))
    p_final = max(-8, min(8, base_pitch + p_delta))
    return f"{r_final:+d}%", f"{p_final:+d}Hz"


def _get_duration_seconds(path: str) -> float:
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        val = float((proc.stdout or "").strip())
        return round(max(1.0, val), 2)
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
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=mono",
                "-t",
                f"{dur:.2f}",
                "-c:a",
                "libopus",
                "-b:a",
                "48k",
                "-ar",
                "48000",
                "-ac",
                "1",
                out_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=6,
            check=False,
        )
        return proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 80
    except Exception:
        return False


def _build_subtle_breath_ogg(out_path: str, is_female: bool) -> bool:
    try:
        if os.path.exists(BREATH_ASSET_PATH) and os.path.getsize(BREATH_ASSET_PATH) > 100:
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    BREATH_ASSET_PATH,
                    "-af",
                    "volume=0.20,afade=t=in:st=0:d=0.10,afade=t=out:st=0.24:d=0.18",
                    "-c:a",
                    "libopus",
                    "-b:a",
                    "48k",
                    "-ar",
                    "48000",
                    "-ac",
                    "1",
                    out_path,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                check=False,
            )
            return proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 100

        hp = 450 if is_female else 340
        lp = 2500 if is_female else 2000
        af = (
            f"highpass=f={hp},lowpass=f={lp},"
            "volume=0.04,"
            "afade=t=in:st=0:d=0.14,"
            "afade=t=out:st=0.22:d=0.20"
        )
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "anoisesrc=d=0.40:c=pink:r=48000",
                "-af",
                af,
                "-c:a",
                "libopus",
                "-b:a",
                "48k",
                "-ar",
                "48000",
                "-ac",
                "1",
                out_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
        )
        return proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 100
    except Exception:
        return False


def _master_mp3_to_opus(tmp_mp3: str, out_ogg: str, is_female: bool) -> bool:
    if is_female:
        af_chain = (
            "highpass=f=85,equalizer=f=210:t=q:w=1.1:g=2.0,"
            "equalizer=f=4600:t=q:w=1.6:g=-2.2,equalizer=f=8500:t=q:w=1.2:g=1.2"
        )
    else:
        af_chain = "highpass=f=70,equalizer=f=150:t=q:w=1.2:g=2.2,equalizer=f=4500:t=q:w=1.5:g=-2.2"

    proc = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            tmp_mp3,
            "-af",
            af_chain,
            "-c:a",
            "libopus",
            "-b:a",
            "48k",
            "-ar",
            "48000",
            "-ac",
            "1",
            out_ogg,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=12,
        check=False,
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
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                list_path,
                "-c:a",
                "libopus",
                "-b:a",
                "48k",
                "-vbr",
                "on",
                final_ogg,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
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
                    ok_master = await asyncio.to_thread(_master_mp3_to_opus, tmp_mp3, out_ogg, is_female)
                    if ok_master:
                        return True, cand_voice
            except Exception:
                pass
            finally:
                _safe_remove(tmp_mp3)
            if attempt == 0:
                await asyncio.sleep(0.15)
    return False, voice_id


@app.get("/")
def health():
    return {
        "ok": True,
        "service": "nico-voz",
        "version": SERVICE_VERSION,
        "status": "online",
    }


@app.get("/voices")
def list_voices():
    return {
        "ok": True,
        "version": SERVICE_VERSION,
        "voices": CATALOGO_VOCES,
        "fallbacks": FALLBACK_VOICE,
    }


@app.post("/tts")
async def synthesize_voice(
    req: TTSRequest,
    x_voice_secret: Optional[str] = Header(default=None),
):
    if VOICE_SECRET:
        provided = (req.secret or x_voice_secret or "").strip()
        if not provided or not hmac.compare_digest(provided, VOICE_SECRET):
            raise HTTPException(status_code=401, detail="No autorizado")

    turn_mode = detect_turn_mode(req.text, req.mode)
    cleaned = clean_voice_text(req.text)
    if not cleaned:
        raise HTTPException(status_code=400, detail="Texto vacío")

    phrases = split_into_phrases(cleaned)
    voice_id, is_female = _normalize_voice_id(req.voice)
    base_rate = _parse_rate_num(req.rate, 4)
    base_pitch = _parse_pitch_num(req.pitch, 0)

    if turn_mode == "close_mode":
        prob = 0.0
        pause_s = 0.12
    else:
        prob = max(0.0, min(0.60, float(req.breath_prob if req.breath_prob is not None else 0.35)))
        pause_s = 0.22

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
                es_intermedia = len(ph.split()) >= 4
                if es_intermedia and not respiro_anterior and prob > 0.0 and (random.random() < prob):
                    if not breath_file:
                        fd_b, b_tmp = tempfile.mkstemp(prefix="nico_breath_", suffix=".ogg")
                        os.close(fd_b)
                        ok_b = await asyncio.to_thread(_build_subtle_breath_ogg, b_tmp, is_female)
                        if ok_b:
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
                    ok_s = await asyncio.to_thread(_build_silence_ogg, s_tmp, pause_s)
                    if ok_s:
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
        else:
            ok_cat = await asyncio.to_thread(_concat_opus_files, segment_files, final_ogg)
            if not ok_cat:
                raise HTTPException(status_code=500, detail="Error uniendo segmentos de audio")

        duration = await asyncio.to_thread(_get_duration_seconds, final_ogg)
        with open(final_ogg, "rb") as fh:
            b64_audio = base64.b64encode(fh.read()).decode("ascii")

        return {
            "ok": True,
            "voice": voice_used,
            "mode": turn_mode,
            "phrases": total,
            "duration": duration,
            "ogg_base64": b64_audio,
            "version": SERVICE_VERSION,
        }
    finally:
        for sf in set(segment_files):
            if sf not in temp_extras:
                _safe_remove(sf)
        for ex in temp_extras:
            _safe_remove(ex)
        _safe_remove(final_ogg)


# ==============================================================================
# WEBHOOK WHATSAPP CLOUD API (META -> RENDER -> APPS SCRIPT NICO 5000 -> META)
# ==============================================================================

def _get_wa_env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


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


def _verify_meta_signature(raw_body: bytes, signature_header: Optional[str]) -> bool:
    """Valida X-Hub-Signature-256 solo si WHATSAPP_APP_SECRET está configurado."""
    app_secret = _get_wa_env("WHATSAPP_APP_SECRET")
    if not app_secret:
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    received_sig = signature_header.split("=", 1)[1].strip()
    expected_sig = hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(received_sig, expected_sig)


def _download_whatsapp_media_b64(media_id: str) -> Tuple[Optional[str], Optional[str]]:
    """Descarga un audio o imagen de WhatsApp Cloud API y lo devuelve en Base64."""
    token = _get_wa_env("WHATSAPP_TOKEN")
    api_version = _get_wa_env("WHATSAPP_API_VERSION", "v21.0")
    if not token or not media_id:
        return None, None

    meta_url = f"[https://graph.facebook.com/](https://graph.facebook.com/){api_version}/{media_id}"
    req_meta = urllib.request.Request(
        url=meta_url,
        method="GET",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req_meta, timeout=15) as resp:
            meta = json.loads(resp.read().decode("utf-8", errors="replace"))
        download_url = meta.get("url")
        mime_type = str(meta.get("mime_type") or "").split(";")[0].strip() or None
        if not download_url:
            return None, None

        req_bin = urllib.request.Request(
            url=download_url,
            method="GET",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req_bin, timeout=25) as bin_resp:
            raw_bytes = bin_resp.read()
        if not raw_bytes or len(raw_bytes) > 6 * 1024 * 1024:
            return None, None
        return base64.b64encode(raw_bytes).decode("ascii"), mime_type
    except Exception as exc:
        wa_logger.warning("[WA-MEDIA] Error descargando media %s: %s", media_id, exc)
        return None, None


def _query_nico_brain(
    sender: str,
    msg_id: str,
    sender_name: str,
    text_body: str,
    audio_b64: Optional[str] = None,
    audio_mime: Optional[str] = None,
    image_b64: Optional[str] = None,
    image_mime: Optional[str] = None,
) -> Dict[str, Any]:
    """Envía el mensaje entrante al cerebro NICO 5000 en Google Apps Script y devuelve su JSON."""
    brain_url = _get_wa_env("NICO_BRAIN_URL")
    erp_secret = _get_wa_env("ERP_SECRET")

    if not brain_url or not erp_secret:
        wa_logger.error("[WA-BRAIN] Faltan NICO_BRAIN_URL o ERP_SECRET en Environment de Render.")
        return {"ok": False, "error": "missing_brain_config"}

    body = {
        "secret": erp_secret,
        "accion": "procesar_whatsapp",
        "sender": sender,
        "msg_id": msg_id,
        "nombre": sender_name,
        "texto": text_body,
        "audio_base64": audio_b64,
        "audio_mime": audio_mime,
        "imagen_base64": image_b64,
        "imagen_mime": image_mime,
    }
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url=brain_url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"nico-voz/{SERVICE_VERSION}",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=50) as resp:
            raw_resp = resp.read().decode("utf-8", errors="replace").strip()
            wa_logger.info("[WA-BRAIN] Apps Script (%s): %s", resp.status, raw_resp[:300])
            try:
                return json.loads(raw_resp)
            except json.JSONDecodeError:
                wa_logger.error("[WA-BRAIN] Respuesta no JSON de Apps Script: %s", raw_resp[:300])
                return {"ok": False, "error": "non_json_response"}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        wa_logger.error("[WA-BRAIN] Error HTTP Apps Script (%s): %s", exc.code, err_body[:300])
        return {"ok": False, "status": exc.code, "error": err_body[:300]}
    except Exception as exc:
        wa_logger.exception("[WA-BRAIN] Error de red consultando Apps Script: %s", exc)
        return {"ok": False, "error": str(exc)}


def send_whatsapp_text(to_number: str, message_text: str) -> Dict[str, Any]:
    """Envía un mensaje de texto por WhatsApp Cloud API usando solo stdlib."""
    token = _get_wa_env("WHATSAPP_TOKEN")
    phone_number_id = _get_wa_env("PHONE_NUMBER_ID")
    api_version = _get_wa_env("WHATSAPP_API_VERSION", "v21.0")

    if not token or not phone_number_id:
        wa_logger.error(
            "[WA-SEND] Faltan WHATSAPP_TOKEN o PHONE_NUMBER_ID en Environment de Render."
        )
        return {"ok": False, "error": "missing_credentials"}

    url = f"[https://graph.facebook.com/](https://graph.facebook.com/){api_version}/{phone_number_id}/messages"
    body = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_number,
        "type": "text",
        "text": {"preview_url": False, "body": str(message_text or "")[:3900]},
    }
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp_body = resp.read().decode("utf-8", errors="replace")
            wa_logger.info("[WA-SEND] Respuesta Meta (%s): %s", resp.status, resp_body)
            return {"ok": True, "status": resp.status, "body": resp_body}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        wa_logger.error("[WA-SEND] Error HTTP Meta (%s): %s", exc.code, err_body)
        return {"ok": False, "status": exc.code, "error": err_body}
    except Exception as exc:
        wa_logger.exception("[WA-SEND] Error de red enviando a Meta: %s", exc)
        return {"ok": False, "error": str(exc)}


def _process_whatsapp_payload(payload: Dict[str, Any]) -> None:
    """Procesa eventos entrantes en segundo plano sin bloquear el 200 OK a Meta."""
    auto_echo = _get_wa_env("WHATSAPP_AUTO_ECHO", "false").lower() in (
        "1",
        "true",
        "yes",
        "si",
    )

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})

            for status_item in value.get("statuses", []):
                wa_logger.info(
                    "[WA-STATUS] id=%s status=%s recipient=%s",
                    status_item.get("id"),
                    status_item.get("status"),
                    status_item.get("recipient_id"),
                )

            contacts_map: Dict[str, str] = {}
            for c in value.get("contacts", []):
                wa_id = str(c.get("wa_id") or "").strip()
                prof_name = str((c.get("profile") or {}).get("name") or "").strip()
                if wa_id:
                    contacts_map[wa_id] = prof_name

            for msg in value.get("messages", []):
                sender = str(msg.get("from") or "").strip()
                msg_id = str(msg.get("id") or "").strip()
                msg_type = str(msg.get("type") or "unknown").strip()

                if not sender or _is_wa_duplicate(msg_id):
                    continue

                sender_name = contacts_map.get(sender, "")
                text_body = ""
                audio_b64: Optional[str] = None
                audio_mime: Optional[str] = None
                image_b64: Optional[str] = None
                image_mime: Optional[str] = None

                if msg_type == "text":
                    text_body = str((msg.get("text") or {}).get("body") or "").strip()
                elif msg_type == "button":
                    text_body = str((msg.get("button") or {}).get("text") or "").strip()
                elif msg_type == "interactive":
                    inter = msg.get("interactive") or {}
                    br = inter.get("button_reply") or {}
                    lr = inter.get("list_reply") or {}
                    text_body = str(br.get("title") or lr.get("title") or "").strip()
                elif msg_type == "audio":
                    audio_id = str((msg.get("audio") or {}).get("id") or "").strip()
                    if audio_id:
                        audio_b64, audio_mime = _download_whatsapp_media_b64(audio_id)
                elif msg_type == "image":
                    img_obj = msg.get("image") or {}
                    text_body = str(img_obj.get("caption") or "").strip()
                    img_id = str(img_obj.get("id") or "").strip()
                    if img_id:
                        image_b64, image_mime = _download_whatsapp_media_b64(img_id)

                wa_logger.info(
                    "[WA-IN] from=%s (%s) | id=%s | type=%s | text=%r",
                    sender,
                    sender_name,
                    msg_id,
                    msg_type,
                    text_body,
                )

                if auto_echo:
                    reply = (
                        f"NICO 5000 en línea. Recibí: {text_body}"
                        if text_body
                        else f"NICO 5000 en línea. Recibí un mensaje tipo '{msg_type}'."
                    )
                    send_whatsapp_text(sender, reply)
                    continue

                if not text_body and not audio_b64 and not image_b64:
                    continue

                brain_res = _query_nico_brain(
                    sender=sender,
                    msg_id=msg_id,
                    sender_name=sender_name,
                    text_body=text_body,
                    audio_b64=audio_b64,
                    audio_mime=audio_mime,
                    image_b64=image_b64,
                    image_mime=image_mime,
                )

                if brain_res.get("duplicado"):
                    continue

                reply_text = str(brain_res.get("respuesta_cliente") or "").strip()
                if reply_text:
                    send_whatsapp_text(sender, reply_text)
                elif not brain_res.get("ok"):
                    send_whatsapp_text(
                        sender,
                        "Parce, dame un segundito que me entró un pico de señal. Repetime qué equipo de PlaXebo39 estás buscando y te paso opciones y precio en COP de una.",
                    )


@app.get("/webhook")
def whatsapp_webhook_verify(
    hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
):
    """Reto GET inicial de Meta para verificar la URL del webhook."""
    expected_token = _get_wa_env("VERIFY_TOKEN")

    if not expected_token:
        wa_logger.error(
            "[WA-VERIFY] VERIFY_TOKEN no está definido en Environment de Render."
        )
        raise HTTPException(status_code=403, detail="VERIFY_TOKEN not configured")

    if (
        hub_mode == "subscribe"
        and hub_verify_token is not None
        and hub_challenge is not None
        and hmac.compare_digest(hub_verify_token, expected_token)
    ):
        wa_logger.info("[WA-VERIFY] Webhook verificado correctamente por Meta.")
        return PlainTextResponse(content=hub_challenge, status_code=200)

    wa_logger.warning(
        "[WA-VERIFY] Falló verificación (mode=%r, token_present=%s).",
        hub_mode,
        bool(hub_verify_token),
    )
    raise HTTPException(status_code=403, detail="Verification failed")


@app.post("/webhook")
async def whatsapp_webhook_receive(
    request: Request,
    background_tasks: BackgroundTasks,
):
    """Recepción POST de eventos de WhatsApp Cloud API con respuesta 200 inmediata."""
    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")

    if not _verify_meta_signature(raw_body, signature):
        wa_logger.warning("[WA-POST] Firma X-Hub-Signature-256 inválida.")
        raise HTTPException(status_code=403, detail="Invalid signature")

    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except json.JSONDecodeError:
        wa_logger.warning("[WA-POST] Body no es JSON válido.")
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if isinstance(payload, dict) and payload.get("object"):
        background_tasks.add_task(_process_whatsapp_payload, payload)
    else:
        wa_logger.info("[WA-POST] Payload recibido sin campo 'object': %s", payload)

    return JSONResponse(content={"status": "ok"}, status_code=200)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
