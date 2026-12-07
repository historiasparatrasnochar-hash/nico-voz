# -*- coding: utf-8 -*-
"""
NICO-VOZ // Micro-servicio 24/7 de Notas de Voz Paisas con Emocion por Frase y Cadencia Contextual
Render + Docker + FastAPI + Edge-TTS + FFmpeg (Sincronizado con NICO 5000 V21)
"""

import asyncio
import base64
import hmac
import os
import random
import re
import subprocess
import tempfile
from typing import Dict, List, Optional, Tuple

import edge_tts
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

SERVICE_VERSION = "1.3.0"
app = FastAPI(title="NICO-VOZ PAISA", version=SERVICE_VERSION)

VOICE_SECRET = os.environ.get("VOICE_SECRET", "").strip()
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BREATH_ASSET_PATH = os.path.join(BASE_DIR, "respiro_suave.ogg")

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
    """
    Limpia texto para sintesis natural colombiana sin leer etiquetas ni simbolos tecnicos.
    Bloquea cualquier etiqueta residual {{cue:*}} / {{pause:*}} antes de llegar a Edge-TTS.
    """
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
    """
    Ajusta ritmo y tono de forma suave segun la intencion emocional de cada frase
    para evitar lectura plana sin deformar el timbre natural.
    En `close_mode` mantiene el tono firme y limpio para cifras y confirmaciones.
    """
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
    """Genera una micro-pausa natural silenciosa en Opus para separar frases con ritmo humano."""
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
    """Sintetiza una frase con reintento + respaldo neutro sin bloquear el event loop de FastAPI."""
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

    # Regla de oro: en `close_mode` (precios COP, stock, confirmacion) CERO respiros/cues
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


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
