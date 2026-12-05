# -*- coding: utf-8 -*-
"""
NICO-VOZ // Micro-servicio 24/7 de Notas de Voz Humanas para Telegram (Render + Docker)
- Soporta TODAS las voces neuronales en espanol de Edge-TTS (mujer y hombre).
- Pre-procesador fonetico colombiano ($85.000 COP -> 85 mil pesos, siglas, pausas naturales).
- Ecualizacion calida via FFmpeg + conversion nativa a OGG/Opus para Telegram `sendVoice`.
- Devuelve `ogg_base64` + `duration` exacta en segundos para el retardo humano en Apps Script.
"""

import base64
import os
import re
import subprocess
import tempfile
from typing import Optional

import edge_tts
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="NICO-VOZ 24/7", version="1.0.0")

VOICE_SECRET = os.environ.get("VOICE_SECRET", "").strip()

CATALOGO_VOCES = {
    "female": [
        "es-CO-SalomeNeural",
        "es-MX-DaliaNeural",
        "es-VE-PaolaNeural",
        "es-AR-ElenaNeural",
        "es-ES-ElviraNeural",
        "es-CL-CatalinaNeural",
        "es-PE-CamilaNeural",
    ],
    "male": [
        "es-CO-GonzaloNeural",
        "es-MX-JorgeNeural",
        "es-VE-SebastianNeural",
        "es-AR-TomasNeural",
        "es-ES-AlvaroNeural",
        "es-CL-LorenzoNeural",
        "es-PE-AlexNeural",
    ],
}


class TTSRequest(BaseModel):
    text: str
    voice: str = "es-CO-SalomeNeural"
    rate: str = "+3%"
    pitch: str = "+0Hz"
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


def clean_voice_text(text: str) -> str:
    raw = str(text or "")
    raw = re.sub(r"```[\s\S]*?```", " ", raw)
    raw = re.sub(r"\[\s*RADAR\s*:[^\]]*\]", " ", raw, flags=re.I)
    raw = re.sub(r"https?://\S+", " ", raw)
    raw = re.sub(r"[*_`~#<>|]+", "", raw)
    raw = re.sub(r"[\U00010000-\U0010ffff]", " ", raw)
    raw = re.sub(r"\$\s*([\d.,]+)\s*(?:COP|cop)?\b", _cop_to_spoken, raw)
    raw = re.sub(r"(\d+)\s*%", r"\1 por ciento", raw)
    raw = re.sub(r"\b(\d+)\s*[-–]\s*(\d+)\b", r"\1 a \2", raw)

    replacements = [
        (r"\bCOP\b", "pesos"),
        (r"\buds\.?\b", "unidades"),
        (r"\bTG\b", "Telegram"),
        (r"\bWA\b", "WhatsApp"),
        (r"\bPlaXebo39\b", "Placebo treinta y nueve"),
    ]
    for pat, rep in replacements:
        raw = re.sub(pat, rep, raw, flags=re.I)

    raw = re.sub(r"\s*\(([^)]{1,140})\)\s*", r", \1, ", raw)
    raw = re.sub(r"\s*[—–]\s*", ", ", raw)
    raw = re.sub(r"(?m)^\s*[-•]\s+", "", raw)
    raw = re.sub(r"(?m)^\s*\d+\.\s+", "", raw)
    raw = re.sub(r"\s+", " ", raw).strip()
    return raw[:1400]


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


@app.get("/")
def health():
    return {"ok": True, "service": "nico-voz", "status": "online"}


@app.get("/voices")
def list_voices():
    return {"ok": True, "voices": CATALOGO_VOCES}


@app.post("/tts")
async def synthesize_voice(req: TTSRequest):
    if VOICE_SECRET and (req.secret or "").strip() != VOICE_SECRET:
        raise HTTPException(status_code=401, detail="No autorizado")

    cleaned = clean_voice_text(req.text)
    if not cleaned:
        raise HTTPException(status_code=400, detail="Texto vacío")

    voice_id = (req.voice or "es-CO-SalomeNeural").strip()
    rate = (req.rate or "+3%").strip()
    pitch = (req.pitch or "+0Hz").strip()
    is_female = voice_id in CATALOGO_VOCES["female"]

    fd1, mp3_path = tempfile.mkstemp(prefix="nico_in_", suffix=".mp3")
    os.close(fd1)
    fd2, ogg_path = tempfile.mkstemp(prefix="nico_out_", suffix=".ogg")
    os.close(fd2)

    try:
        comm = edge_tts.Communicate(text=cleaned, voice=voice_id, rate=rate, pitch=pitch)
        await comm.save(mp3_path)

        if is_female:
            af_chain = "highpass=f=85,equalizer=f=210:t=q:w=1.1:g=2.0,equalizer=f=4600:t=q:w=1.6:g=-2.2,equalizer=f=8500:t=q:w=1.2:g=1.2"
        else:
            af_chain = "highpass=f=70,equalizer=f=150:t=q:w=1.2:g=2.2,equalizer=f=4500:t=q:w=1.5:g=-2.2"

        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                mp3_path,
                "-af",
                af_chain,
                "-c:a",
                "libopus",
                "-b:a",
                "48k",
                "-vbr",
                "on",
                ogg_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0 or not os.path.exists(ogg_path) or os.path.getsize(ogg_path) < 200:
            raise HTTPException(status_code=500, detail="Error convirtiendo audio a OGG")

        duration = _get_duration_seconds(ogg_path)
        with open(ogg_path, "rb") as fh:
            b64_audio = base64.b64encode(fh.read()).decode("ascii")

        return {
            "ok": True,
            "voice": voice_id,
            "duration": duration,
            "ogg_base64": b64_audio,
        }
    finally:
        _safe_remove(mp3_path)
        _safe_remove(ogg_path)
