# -*- coding: utf-8 -*-
"""
NICO-VOZ // Micro-servicio 24/7 de Notas de Voz Paisas con Emocion por Frase
Render + Docker + Edge-TTS + FFmpeg
"""

import base64
import os
import random
import re
import subprocess
import tempfile
from typing import List, Optional, Tuple

import edge_tts
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="NICO-VOZ PAISA", version="1.2.0")

VOICE_SECRET = os.environ.get("VOICE_SECRET", "").strip()
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BREATH_ASSET_PATH = os.path.join(BASE_DIR, "respiro_suave.ogg")

CATALOGO_VOCES = {
    "female": [
        "es-CO-SalomeNeural",
        "es-MX-DaliaNeural",
        "es-VE-PaolaNeural",
    ],
    "male": [
        "es-CO-GonzaloNeural",
        "es-MX-JorgeNeural",
    ],
}


class TTSRequest(BaseModel):
    text: str
    voice: str = "es-CO-SalomeNeural"
    rate: str = "+4%"
    pitch: str = "+0Hz"
    breath_prob: float = 0.35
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


def split_into_phrases(cleaned: str) -> List[str]:
    parts = re.split(r"(?<=[.!?])\s+", cleaned.strip())
    phrases = [p.strip() for p in parts if p and p.strip()]
    return phrases if phrases else ([cleaned.strip()] if cleaned.strip() else [])


def prosodia_por_frase(
    phrase: str,
    base_rate: int,
    base_pitch: int,
    is_female: bool,
    idx: int,
    total: int,
) -> Tuple[str, str]:
    """
    Ajusta ritmo y tono de forma suave segun la intencion emocional de cada frase
    para evitar lectura plana sin deformar el timbre natural.
    """
    p_low = phrase.lower()
    r_delta = 0
    p_delta = 0

    if "?" in phrase or p_low.startswith(("qué ", "que ", "cómo ", "como ", "cuál ", "cual ", "cuándo ", "cuando ", "dónde ", "donde ")):
        # Pregunta curiosa / cercana: sube un pelin la viveza
        r_delta += 2
        p_delta += 2 if is_female else 1
    elif "!" in phrase or any(k in p_low for k in ("chimba", "excelente", "de una", "firme", "joya", "qué más", "que mas")):
        # Chispa / entusiasmo paisa: mas agilidad y brillo
        r_delta += 3
        p_delta += 2 if is_female else 1
    elif any(k in p_low for k in ("cuidado", "ojo", "pero", "sin embargo", "piénsalo", "piensalo", "cuesta", "vale")):
        # Ponderacion / objecion / valor: baja un poco la velocidad para sonar convincente
        r_delta -= 2
        p_delta -= 1

    if idx == total - 1 and total > 1:
        # Cierre de idea: un toque mas reposado y natural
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


async def _synth_phrase_opus_async(
    phrase: str, voice_id: str, rate: str, pitch: str, is_female: bool, out_ogg: str
) -> bool:
    fd, tmp_mp3 = tempfile.mkstemp(prefix="nico_p_", suffix=".mp3")
    os.close(fd)
    try:
        comm = edge_tts.Communicate(text=phrase, voice=voice_id, rate=rate, pitch=pitch)
        await comm.save(tmp_mp3)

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
    finally:
        _safe_remove(tmp_mp3)


@app.get("/")
def health():
    return {"ok": True, "service": "nico-voz", "version": "1.2.0", "status": "online"}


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

    phrases = split_into_phrases(cleaned)
    voice_id = (req.voice or "es-CO-SalomeNeural").strip()
    is_female = voice_id in CATALOGO_VOCES["female"]
    base_rate = _parse_rate_num(req.rate, 4)
    base_pitch = _parse_pitch_num(req.pitch, 0)
    prob = max(0.0, min(0.70, float(req.breath_prob if req.breath_prob is not None else 0.35)))

    segment_files: List[str] = []
    breath_file = ""
    fd_out, final_ogg = tempfile.mkstemp(prefix="nico_final_", suffix=".ogg")
    os.close(fd_out)

    try:
        respiro_anterior = False
        total = len(phrases)
        for idx, ph in enumerate(phrases):
            r_str, p_str = prosodia_por_frase(ph, base_rate, base_pitch, is_female, idx, total)
            fd_seg, seg_path = tempfile.mkstemp(prefix=f"nico_s{idx}_", suffix=".ogg")
            os.close(fd_seg)
            ok_ph = await _synth_phrase_opus_async(ph, voice_id, r_str, p_str, is_female, seg_path)
            if ok_ph:
                segment_files.append(seg_path)
            else:
                _safe_remove(seg_path)

            es_intermedia = (idx < total - 1) and (len(ph.split()) >= 4)
            if es_intermedia and not respiro_anterior and (random.random() < prob):
                if not breath_file:
                    fd_b, b_tmp = tempfile.mkstemp(prefix="nico_breath_", suffix=".ogg")
                    os.close(fd_b)
                    if _build_subtle_breath_ogg(b_tmp, is_female):
                        breath_file = b_tmp
                    else:
                        _safe_remove(b_tmp)
                if breath_file:
                    segment_files.append(breath_file)
                    respiro_anterior = True
            else:
                respiro_anterior = False

        if not segment_files:
            raise HTTPException(status_code=500, detail="No se pudo generar audio")

        if len(segment_files) == 1:
            with open(segment_files[0], "rb") as src, open(final_ogg, "wb") as dst:
                dst.write(src.read())
        else:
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
                if proc.returncode != 0 or not os.path.exists(final_ogg) or os.path.getsize(final_ogg) < 200:
                    raise HTTPException(status_code=500, detail="Error uniendo segmentos de audio")
            finally:
                _safe_remove(list_path)

        duration = _get_duration_seconds(final_ogg)
        with open(final_ogg, "rb") as fh:
            b64_audio = base64.b64encode(fh.read()).decode("ascii")

        return {
            "ok": True,
            "voice": voice_id,
            "duration": duration,
            "ogg_base64": b64_audio,
        }
    finally:
        for sf in set(segment_files):
            if sf != breath_file:
                _safe_remove(sf)
        _safe_remove(breath_file)
        _safe_remove(final_ogg)
