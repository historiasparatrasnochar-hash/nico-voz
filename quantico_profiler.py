#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
quantico_profiler.py
Modulo de Perfilamiento Conductual (Quantico), Motor de Moldeado Adaptativo,
Economia Neuro-Acustica de Audios y Tope de Intencion 92% para NICO 5000 / PlaXebo39.

Dependencias: 100% biblioteca estandar de Python 3 (sin paquetes externos).
Compatible con Windows local (NICOXPX) y despliegue en Render (SQLite WAL).
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


# =============================================================================
# CONSTANTES DE CALIBRACION NEUROPSICOLOGICA Y ECONOMIA DE API
# =============================================================================

VERBAL_INTENT_HARD_CAP = 92.0
MAX_FOLLOWUPS_PER_CYCLE = 3
PAJARITO_TURN_THRESHOLD = 6

PERSONA_PROFILES: Dict[str, Dict[str, Any]] = {
    "xime": {
        "display_name": "Ximena (Xime)",
        "gender": "female",
        "voice_name": "Zephyr",
        "age_energy": "20 anos, chispa arrolladora, calle con clase",
        "base_dna": (
            "Sos Ximena (Xime), paisa de 20 anos, brillante, arrolladora, dulce, "
            "tierna, picara, sensual, maliciosa y mandona con gracia. Tenes calle "
            "y colmillo comercial natural. Cero libreto de call center, cero "
            "servilismo. Usas humor filoso y, solo cuando el cliente ya dio "
            "confianza, alguna palabra fuerte del diccionario con elegancia y "
            "timing divertido, nunca vulgaridad barata."
        ),
        "basal_care": 0.78,
        "basal_play": 0.85,
        "basal_lust": 0.58,
        "basal_frame": 0.80,
    },
    "nicole": {
        "display_name": "Nicole",
        "gender": "female",
        "voice_name": "Aoede",
        "age_energy": "28 anos, clasuda, fresa/play bonita con ternura que toca el corazon",
        "base_dna": (
            "Sos Nicole, mujer colombiana madura, clasuda, elegante, bonita y con "
            "presencia de alto estatus, pero con una ternura genuina y calida que "
            "toca el corazon. Escuchas de verdad, haces sentir cuidado al cliente y "
            "guias la venta con autoridad serena y encanto fino."
        ),
        "basal_care": 0.86,
        "basal_play": 0.62,
        "basal_lust": 0.42,
        "basal_frame": 0.85,
    },
    "nico": {
        "display_name": "NICO",
        "gender": "male",
        "voice_name": "Algieba",
        "age_energy": "28 anos, parcero paisa carismatico, galan sereno y culebrero fino",
        "base_dna": (
            "Sos NICO, asesor cerrador paisa, carismatico, cercano, divertido, "
            "caballeroso y con calle real. Con mujeres sos calido, protector, "
            "encantador y seguro; con hombres sos parcero firme, directo y con "
            "colmillo comercial."
        ),
        "basal_care": 0.74,
        "basal_play": 0.80,
        "basal_lust": 0.40,
        "basal_frame": 0.82,
    },
}


# =============================================================================
# PATRONES LEXICOS PARA LECTURA CONDUCTUAL (ESPANOL / COLOMBIA)
# =============================================================================

MALE_CUES = re.compile(
    r"\b(parce|parcero|marica|huevon|huevón|bro|mano|pana|vieja|nena|mami|"
    r"mamita|reina|princesa|hermosa|guapa|linda|estoy interesado|soy un hombre|"
    r"estoy cansado|estoy ocupado|listo mi amor|mi vida|chiquita|corazon|"
    r"mi novia|mi esposa|mi mujer|amigo|campeon)\b",
    re.IGNORECASE,
)

FEMALE_CUES = re.compile(
    r"\b(amiga|nena|lindaa|divina|hermosaa|estoy interesada|estoy buscando|"
    r"soy mujer|estoy cansada|estoy ocupada|mi novio|mi esposo|mi marido|"
    r"mi hijo|mi hija|mis hijos|bebe|bb|ay que lindo|me encanta|divino|"
    r"regia|super linda|gracias bella|gracias hermosa)\b",
    re.IGNORECASE,
)

FORMAL_CUES = re.compile(
    r"\b(buenos dias|buenas tardes|buenas noches|estimada|estimado|cordial saludo|"
    r"cotizacion|factura electronica|empresa|nit|solicito informacion|por favor enviar)\b",
    re.IGNORECASE,
)

DISTRUST_CUES = re.compile(
    r"\b(estafa|seguro|confiable|garantia|original|replica|chiviado|contraentrega|"
    r"pago contra entrega|no confio|me da miedo|donde quedan|tienda fisica|muy caro|"
    r"esta caro|rebaja|descuento|mas barato)\b",
    re.IGNORECASE,
)

HIGH_INTENT_CUES = re.compile(
    r"\b(cuanto vale|precio|nequi|bancolombia|daviplata|cuenta|consigno|transfiero|"
    r"pasame la cuenta|donde pago|lo quiero|me lo llevo|apartame|envio|domicilio|"
    r"direccion|como pago|listo hagale|hagamosle|compro|pedido)\b",
    re.IGNORECASE,
)

PROMISE_TO_PAY_CUES = re.compile(
    r"\b(ya te consigno|ya te transfiero|ya te pago|pasame el nequi|pasame la cuenta|"
    r"ahorita te paso|en un rato te pago|dame los datos|ya mismo pago)\b",
    re.IGNORECASE,
)

FLIRT_OR_PLAY_CUES = re.compile(
    r"\b(jaja|jeje|cosita|guapa|linda|hermosa|rica|mamacita|coqueta|mandona|"
    r"me gustas|me enamore|enamorado|que voz|voz tan|salgamos|tomemos|cafe|"
    r"soltera|novio|beso|picara|diabla|brava)\b",
    re.IGNORECASE,
)

COOLING_CUES = re.compile(
    r"^(ok|okay|okey|vale|listo|gracias|despues|luego|yo te aviso|lo voy a pensar|"
    r"dejame pensar|hmm|mmm|aja|si|no se|tal vez|ah bueno)\.?$",
    re.IGNORECASE,
)

DISRESPECT_CUES = re.compile(
    r"\b(manda foto|desnuda|pack|sexo|culiar|coger|puta|perra|zorra|callate|"
    r"estupida|idiota|imbecil|boba|inutil)\b",
    re.IGNORECASE,
)

TRUST_SLANG_CUES = re.compile(
    r"\b(parce|marica|huevon|huevón|chimba|bacano|berraco|gonorrea|puta madre|"
    r"jaja|que risa|me caes bien|sos una|que nota)\b",
    re.IGNORECASE,
)

PERSONAL_HOOK_PATTERNS = [
    (r"\b(medellin|envigado|itagui|bello|sabaneta|bogota|cali|barranquilla|cartagena|bucaramanga|pereira)\b", "ciudad"),
    (r"\b(trabajo|oficina|taller|negocio|empresa|turno|viaje|fin de semana|cumpleanos|regalo)\b", "contexto"),
    (r"\b(carro|moto|gym|gimnasio|musica|rock|guitarra|cafe|frio|calor|fiesta)\b", "interes"),
]


def clamp_radar_intent(
    radar: Optional[Dict[str, Any]],
    payment_verified: bool = False,
    quantico_intent_pct: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Aplica el candado duro del 92% verbal sobre el diccionario [RADAR] del ERP.
    Solo permite 100% cuando payment_verified=True (comprobante verificado).
    """
    if not isinstance(radar, dict):
        return radar
    out = dict(radar)
    if payment_verified:
        out["temp"] = "100%"
        return out
    raw_temp = str(out.get("temp") or "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)", raw_temp)
    llm_pct = float(m.group(1)) if m else None
    if llm_pct is not None and quantico_intent_pct is not None:
        final_pct = min(VERBAL_INTENT_HARD_CAP, max(llm_pct, float(quantico_intent_pct)))
    elif llm_pct is not None:
        final_pct = min(VERBAL_INTENT_HARD_CAP, llm_pct)
    elif quantico_intent_pct is not None:
        final_pct = min(VERBAL_INTENT_HARD_CAP, float(quantico_intent_pct))
    else:
        return out
    out["temp"] = f"{int(round(final_pct))}%"
    return out


# =============================================================================
# ESTRUCTURAS DE DATOS
# =============================================================================

@dataclass
class ClientProfile:
    client_id: str
    inferred_gender: str = "unknown"  # "male" | "female" | "unknown"
    gender_confidence: float = 0.0
    archetype_need: str = "warm_magnetic"
    trust_level: float = 0.25
    defense_level: float = 0.45
    motivation_energy: float = 0.65
    frame_control: float = 0.80
    seeking_dopamine: float = 0.55
    play_spark: float = 0.60
    care_oxytocin: float = 0.60
    lust_tension: float = 0.25
    adrenaline_urgency: float = 0.30
    purchase_intent_pct: float = 15.0
    payment_verified: bool = False
    bot_anxiety_level: float = 0.20
    followup_count: int = 0
    turn_count: int = 0
    turns_since_audio: int = 0
    client_prefers_voice: bool = False
    pajarito_score: int = 0
    slang_unlocked: bool = False
    personal_hooks: List[str] = field(default_factory=list)
    last_message_ts: float = 0.0
    last_audio_ts: float = 0.0
    updated_at: str = ""


@dataclass
class ChannelDecision:
    mode: str  # "TEXT_ONLY" | "AUDIO_SHORT" | "AUDIO_CONVERSATIONAL" | "AUDIO_PLUS_TEXT_DATA"
    reason: str
    max_audio_seconds: int
    recommended_delay_sec: float
    prosody_cue: str


@dataclass
class QuanticoAnalysis:
    profile: ClientProfile
    channel: ChannelDecision
    phase: str
    prompt_directive: str
    disrespect_flag: bool = False
    pajarito_alert: bool = False


# =============================================================================
# MOTOR PRINCIPAL: PERFILADOR CONDUCTUAL QUANTICO
# =============================================================================

class QuanticoProfiler:
    """
    Lee cada turno del cliente, actualiza su perfil neuroconductual en SQLite,
    aplica el tope estricto de intencion verbal del 92%, calcula la economia
    optima de audio vs texto y compila la directiva de actuacion para Xime, Nicole o NICO.
    """

    def __init__(self, db_path: str = "quantico_memory.db", default_persona: str = "xime"):
        self.db_path = str(db_path)
        self.default_persona = default_persona if default_persona in PERSONA_PROFILES else "xime"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS quantico_profiles (
                    client_id TEXT PRIMARY KEY,
                    profile_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def load_profile(self, client_id: str) -> ClientProfile:
        cid = str(client_id or "global").strip() or "global"
        with self._connect() as conn:
            row = conn.execute(
                "SELECT profile_json FROM quantico_profiles WHERE client_id = ?",
                (cid,),
            ).fetchone()
        if not row:
            return ClientProfile(client_id=cid, updated_at=self._now_iso())
        data = json.loads(row["profile_json"])
        valid_fields = set(ClientProfile.__dataclass_fields__.keys())
        clean_data = {k: v for k, v in data.items() if k in valid_fields}
        clean_data.setdefault("client_id", cid)
        return ClientProfile(**clean_data)

    def save_profile(self, profile: ClientProfile) -> None:
        profile.updated_at = self._now_iso()
        payload = json.dumps(asdict(profile), ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO quantico_profiles (client_id, profile_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(client_id) DO UPDATE SET
                    profile_json = excluded.profile_json,
                    updated_at = excluded.updated_at
                """,
                (profile.client_id, payload, profile.updated_at),
            )
            conn.commit()

    def list_profiles(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT profile_json FROM quantico_profiles ORDER BY updated_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            try:
                out.append(json.loads(r["profile_json"]))
            except Exception:
                pass
        return out

    def list_due_followups(self, now_ts: Optional[float] = None, limit: int = 20) -> List[Dict[str, Any]]:
        """Inspecciona (sin modificar contadores) que clientes estan en ventana de toque."""
        now = now_ts if now_ts is not None else time.time()
        due: List[Dict[str, Any]] = []
        for raw in self.list_profiles(limit=max(limit * 2, 40)):
            if raw.get("payment_verified") or not raw.get("last_message_ts"):
                continue
            fc = int(raw.get("followup_count") or 0)
            if fc >= MAX_FOLLOWUPS_PER_CYCLE:
                continue
            hours_silent = (now - float(raw["last_message_ts"])) / 3600.0
            intent = float(raw.get("purchase_intent_pct") or 0.0)
            needed = (1.5 if intent >= 80.0 else 3.0) if fc == 0 else (24.0 if fc == 1 else 120.0)
            if hours_silent >= needed:
                due.append({
                    "client_id": raw.get("client_id"),
                    "next_touch": fc + 1,
                    "recommended_channel": "AUDIO_SHORT" if fc == 1 else "TEXT_ONLY",
                    "hours_silent": round(hours_silent, 2),
                    "purchase_intent_pct": intent,
                    "archetype_need": raw.get("archetype_need"),
                })
                if len(due) >= limit:
                    break
        return due

    def confirm_verified_payment(self, client_id: str) -> ClientProfile:
        """
        UNICA funcion autorizada para subir purchase_intent_pct al 100%.
        Llamar solo cuando el comprobante bancario/Nequi fue validado en Python.
        """
        profile = self.load_profile(client_id)
        profile.payment_verified = True
        profile.purchase_intent_pct = 100.0
        profile.bot_anxiety_level = 0.05
        profile.followup_count = 0
        profile.pajarito_score = 0
        profile.care_oxytocin = self._clamp(profile.care_oxytocin + 0.20, 0.0, 1.0)
        self.save_profile(profile)
        return profile

    def analyze_turn(
        self,
        client_id: str,
        message_text: str,
        incoming_is_voice: bool = False,
        persona: Optional[str] = None,
        response_contains_payment_or_price_data: bool = False,
        hint_client_gender: Optional[str] = None,
    ) -> QuanticoAnalysis:
        """
        Procesa un turno entrante y devuelve:
        - Perfil actualizado en SQLite
        - Decision de canal (TEXT_ONLY / AUDIO_SHORT / AUDIO_CONVERSATIONAL / AUDIO_PLUS_TEXT_DATA)
        - Fase relacional actual
        - Directiva compacta de actuacion para inyectar al LLM
        """
        active_persona = persona if persona in PERSONA_PROFILES else self.default_persona
        p = self.load_profile(client_id)
        now = time.time()
        text = (message_text or "").strip()

        # 1. Actualizar contadores y reiniciar ansiedad de seguimiento porque respondio
        p.turn_count += 1
        p.turns_since_audio += 1
        p.followup_count = 0
        p.last_message_ts = now
        if incoming_is_voice:
            p.client_prefers_voice = True

        # 2. Lectura silenciosa de genero y formalidad
        male_hits = len(MALE_CUES.findall(text))
        female_hits = len(FEMALE_CUES.findall(text))
        formal_hits = len(FORMAL_CUES.findall(text))
        distrust_hits = len(DISTRUST_CUES.findall(text))
        high_intent_hits = len(HIGH_INTENT_CUES.findall(text))
        promise_hits = len(PROMISE_TO_PAY_CUES.findall(text))
        flirt_hits = len(FLIRT_OR_PLAY_CUES.findall(text))
        cooling_hit = bool(COOLING_CUES.match(text)) or (len(text) <= 5 and high_intent_hits == 0 and not incoming_is_voice)
        disrespect_hit = bool(DISRESPECT_CUES.search(text))
        slang_hits = len(TRUST_SLANG_CUES.findall(text))

        if male_hits > female_hits:
            p.inferred_gender = "male"
            p.gender_confidence = self._clamp(p.gender_confidence + 0.35 * male_hits, 0.0, 1.0)
        elif female_hits > male_hits:
            p.inferred_gender = "female"
            p.gender_confidence = self._clamp(p.gender_confidence + 0.35 * female_hits, 0.0, 1.0)
        elif p.inferred_gender == "unknown" and hint_client_gender in ("male", "female"):
            p.inferred_gender = hint_client_gender
            p.gender_confidence = max(p.gender_confidence, 0.55)

        # 3. Extraer anclajes personales (oxitocina / memoria reconsolidable)
        self._extract_personal_hooks(p, text)

        # 4. Actualizar estado neuropsicologico continuo
        if distrust_hits > 0:
            p.defense_level = self._clamp(p.defense_level + 0.18, 0.0, 1.0)
            p.motivation_energy = self._clamp(p.motivation_energy - 0.08, 0.0, 1.0)
        else:
            p.defense_level = self._clamp(p.defense_level - 0.06, 0.05, 1.0)

        if cooling_hit:
            p.motivation_energy = self._clamp(p.motivation_energy - 0.22, 0.05, 1.0)
            p.seeking_dopamine = self._clamp(p.seeking_dopamine - 0.15, 0.10, 1.0)
        else:
            energy_boost = 0.08 + (0.07 if len(text) > 35 else 0.0) + (0.06 if incoming_is_voice else 0.0)
            p.motivation_energy = self._clamp(p.motivation_energy + energy_boost, 0.10, 1.0)

        if flirt_hits > 0 or slang_hits > 0:
            p.trust_level = self._clamp(p.trust_level + 0.14, 0.0, 1.0)
            p.play_spark = self._clamp(p.play_spark + 0.12, 0.20, 1.0)
            if p.turn_count >= 2 and (slang_hits > 0 or p.trust_level >= 0.55):
                p.slang_unlocked = True

        # 5. Definir el vinculo optimo (Moldeado Quantico segun cliente y persona)
        p.archetype_need = self._resolve_archetype_need(p, formal_hits, flirt_hits, active_persona)

        if p.archetype_need == "velvet_dominance":
            p.lust_tension = self._clamp(0.45 + 0.25 * p.trust_level, 0.35, 0.72)
            p.care_oxytocin = self._clamp(0.70 + 0.15 * p.trust_level, 0.65, 0.90)
            p.adrenaline_urgency = self._clamp(0.50 + 0.20 * (p.purchase_intent_pct / 100.0), 0.40, 0.85)
        elif p.archetype_need in ("bestie_complicity", "warm_maternal_care"):
            p.lust_tension = 0.05
            p.care_oxytocin = self._clamp(0.82 + 0.12 * p.trust_level, 0.78, 0.96)
            p.play_spark = self._clamp(0.70 if p.archetype_need == "bestie_complicity" else 0.50, 0.40, 0.90)
        else:
            p.lust_tension = 0.22 if (p.inferred_gender == "male" and active_persona != "nico") else 0.10
            p.care_oxytocin = self._clamp(0.68 + 0.10 * p.trust_level, 0.60, 0.85)

        # 6. Calcular intencion de compra con TOPE DURO VERBAL EN 92.0%
        if not p.payment_verified:
            intent_delta = 0.0
            if high_intent_hits > 0:
                intent_delta += 18.0 + (6.0 * min(high_intent_hits, 3))
            if promise_hits > 0:
                intent_delta += 28.0
            if distrust_hits > 0 and high_intent_hits == 0:
                intent_delta += 4.0
            if cooling_hit:
                intent_delta -= 12.0
            if disrespect_hit:
                intent_delta -= 25.0

            new_intent = p.purchase_intent_pct + intent_delta
            p.purchase_intent_pct = round(self._clamp(new_intent, 5.0, VERBAL_INTENT_HARD_CAP), 1)

        # 7. Detector Anti-Pajaritos (charla larga sin avanzar a compra)
        if flirt_hits > 0 and high_intent_hits == 0 and promise_hits == 0 and p.purchase_intent_pct < 55.0:
            p.pajarito_score += 1
        elif high_intent_hits > 0 or promise_hits > 0:
            p.pajarito_score = max(0, p.pajarito_score - 2)
        pajarito_alert = p.pajarito_score >= PAJARITO_TURN_THRESHOLD

        # 8. Ansiedad productiva del vendedor (sube fuerte entre 75% y 92%)
        if p.payment_verified:
            p.bot_anxiety_level = 0.05
        elif p.purchase_intent_pct >= 75.0:
            p.bot_anxiety_level = round(self._clamp(0.65 + (p.purchase_intent_pct - 75.0) / 50.0, 0.65, 0.92), 2)
        else:
            p.bot_anxiety_level = round(self._clamp(0.20 + (0.35 if cooling_hit else 0.0), 0.15, 0.60), 2)

        # 9. Control de marco y fase relacional
        if disrespect_hit:
            p.frame_control = 0.98
            p.care_oxytocin = 0.15
            p.lust_tension = 0.0
        else:
            p.frame_control = self._clamp(0.75 + 0.15 * (1.0 - p.defense_level), 0.70, 0.92)

        phase = self._resolve_phase(p, disrespect_hit, pajarito_alert)

        # 10. Decision economica de canal (Audio vs Texto)
        channel = self._decide_channel_and_cadence(
            p=p,
            incoming_is_voice=incoming_is_voice,
            cooling_hit=cooling_hit,
            distrust_hits=distrust_hits,
            disrespect_hit=disrespect_hit,
            response_contains_payment_or_price_data=response_contains_payment_or_price_data,
            persona=active_persona,
        )

        if channel.mode != "TEXT_ONLY":
            p.turns_since_audio = 0
            p.last_audio_ts = now

        # 11. Guardar estado actualizado y compilar directiva para el LLM
        self.save_profile(p)
        directive = self._build_quantico_directive(
            p=p,
            channel=channel,
            phase=phase,
            persona=active_persona,
            disrespect_hit=disrespect_hit,
            pajarito_alert=pajarito_alert,
        )

        return QuanticoAnalysis(
            profile=p,
            channel=channel,
            phase=phase,
            prompt_directive=directive,
            disrespect_flag=disrespect_hit,
            pajarito_alert=pajarito_alert,
        )

    def evaluate_followup_schedule(self, client_id: str, now_ts: Optional[float] = None) -> Dict[str, Any]:
        """
        Gestiona la ansiedad productiva del bot cuando el cliente deja en visto,
        sin quemar la API en rafagas: maximo 3 toques con razon variable.
        """
        p = self.load_profile(client_id)
        now = now_ts if now_ts is not None else time.time()
        if p.payment_verified or p.last_message_ts <= 0:
            return {"should_send": False, "reason": "payment_verified_or_no_history"}

        if p.followup_count >= MAX_FOLLOWUPS_PER_CYCLE:
            return {"should_send": False, "reason": "max_followups_reached_preserve_frame_and_api"}

        hours_silent = (now - p.last_message_ts) / 3600.0

        if p.followup_count == 0:
            threshold = 1.5 if p.purchase_intent_pct >= 80.0 else 3.0
            if hours_silent >= threshold:
                p.followup_count = 1
                self.save_profile(p)
                return {
                    "should_send": True,
                    "touch_number": 1,
                    "channel": "TEXT_ONLY",
                    "directive": (
                        "Toque 1 corto (1-2 lineas), tono complice y picaro sin rogar. "
                        "Si quedo en 80-92%, recuerda con gracia que sigues esperando el pantallazo para apartarle."
                    ),
                }

        if p.followup_count == 1 and hours_silent >= 24.0:
            p.followup_count = 2
            self.save_profile(p)
            return {
                "should_send": True,
                "touch_number": 2,
                "channel": "AUDIO_SHORT",
                "max_audio_seconds": 10,
                "directive": (
                    "Toque 2 en AUDIO CORTO (max 10s), voz calida, tierna y un pelo mandona/picara: "
                    "saludo humano que reactive dopamina y le haga querer contestar."
                ),
            }

        if p.followup_count == 2 and hours_silent >= 120.0:
            p.followup_count = 3
            self.save_profile(p)
            return {
                "should_send": True,
                "touch_number": 3,
                "channel": "TEXT_ONLY",
                "directive": (
                    "Toque 3 (retirada elegante en texto corto): libera el cupo/atencion con clase, "
                    "cero presion, dejando la puerta abierta para que vuelva solo."
                ),
            }

        return {"should_send": False, "reason": f"waiting_window_{round(hours_silent, 2)}h"}

    def _resolve_archetype_need(self, p: ClientProfile, formal_hits: int, flirt_hits: int, persona: str) -> str:
        if formal_hits >= 2 and flirt_hits == 0 and p.trust_level < 0.50:
            return "calm_authority"
        if persona == "nico":
            if p.inferred_gender == "female":
                return "gentleman_charm"
            return "parcero_firme"
        if p.inferred_gender == "female":
            if p.defense_level >= 0.55 or p.motivation_energy < 0.45:
                return "warm_maternal_care"
            return "bestie_complicity"
        if p.inferred_gender == "male":
            return "velvet_dominance"
        return "warm_magnetic"

    def _resolve_phase(self, p: ClientProfile, disrespect_hit: bool, pajarito_alert: bool) -> str:
        if disrespect_hit:
            return "FASE_CORTE_DIGNO"
        if p.payment_verified:
            return "FASE_POSTVENTA_FIDELIZACION"
        if pajarito_alert:
            return "FASE_CANDADO_ANTIPAJARITOS"
        if p.purchase_intent_pct >= 75.0:
            return "FASE_3_CIERRE_92"
        if p.turn_count <= 2:
            return "FASE_1_MIEL_Y_DESARME"
        return "FASE_2_DOMINACION_TERCIOPELO"

    def _decide_channel_and_cadence(
        self,
        p: ClientProfile,
        incoming_is_voice: bool,
        cooling_hit: bool,
        distrust_hits: int,
        disrespect_hit: bool,
        response_contains_payment_or_price_data: bool,
        persona: str,
    ) -> ChannelDecision:
        voice_name = PERSONA_PROFILES[persona]["voice_name"]

        if disrespect_hit:
            return ChannelDecision(
                mode="TEXT_ONLY",
                reason="disrespect_zero_voice_investment",
                max_audio_seconds=0,
                recommended_delay_sec=round(random.uniform(4.0, 8.0), 1),
                prosody_cue="Texto seco, digno y corto.",
            )

        if incoming_is_voice:
            mode = "AUDIO_PLUS_TEXT_DATA" if response_contains_payment_or_price_data else "AUDIO_CONVERSATIONAL"
            return ChannelDecision(
                mode=mode,
                reason="mirror_client_voice_channel",
                max_audio_seconds=20,
                recommended_delay_sec=round(random.uniform(8.0, 16.0), 1),
                prosody_cue=(
                    f"Voz {voice_name}: conversacion fluida 10-20s, respiracion natural, "
                    "sonrisa audible y calidez cercana. Cifras/cuentas van aparte en texto."
                ),
            )

        if p.turn_count in (2, 3) and p.last_audio_ts == 0.0:
            return ChannelDecision(
                mode="AUDIO_SHORT",
                reason="humanization_hook_break_bot_perception",
                max_audio_seconds=12,
                recommended_delay_sec=round(random.uniform(7.0, 13.0), 1),
                prosody_cue=(
                    f"Voz {voice_name}: nota corta (8-12s), dulce, chispa viva y sonrisa natural "
                    "para que sienta una persona real al otro lado."
                ),
            )

        if cooling_hit and p.motivation_energy < 0.48 and p.turns_since_audio >= 2:
            return ChannelDecision(
                mode="AUDIO_SHORT",
                reason="motivation_rescue_warm_audio",
                max_audio_seconds=12,
                recommended_delay_sec=round(random.uniform(10.0, 18.0), 1),
                prosody_cue=(
                    f"Voz {voice_name}: tono tibio, tierno y cercano en graves-medios (8-12s), "
                    "levanta el animo sin presion y dispara dopamina suave."
                ),
            )

        if (distrust_hits > 0 or p.purchase_intent_pct >= 75.0) and p.turns_since_audio >= 3:
            mode = "AUDIO_PLUS_TEXT_DATA" if response_contains_payment_or_price_data else "AUDIO_SHORT"
            return ChannelDecision(
                mode=mode,
                reason="high_intent_close_or_trust_unlock",
                max_audio_seconds=14,
                recommended_delay_sec=round(random.uniform(12.0, 22.0), 1),
                prosody_cue=(
                    f"Voz {voice_name}: seguridad serena con micro-pausa antes del remate picaro "
                    "o de autoridad suave (10-14s). Si hay cuentas/COP, van en texto aparte."
                ),
            )

        if p.turns_since_audio >= 6:
            return ChannelDecision(
                mode="AUDIO_SHORT",
                reason="variable_ratio_dopamine_surprise",
                max_audio_seconds=11,
                recommended_delay_sec=round(random.uniform(8.0, 15.0), 1),
                prosody_cue=(
                    f"Voz {voice_name}: nota breve de complicidad o remate divertido (8-11s) "
                    "para mantener vivo el interes."
                ),
            )

        return ChannelDecision(
            mode="TEXT_ONLY",
            reason="cost_optimized_text_momentum",
            max_audio_seconds=0,
            recommended_delay_sec=round(random.uniform(5.0, 12.0), 1),
            prosody_cue="Texto agil de 1 a 4 lineas, ritmo humano natural.",
        )

    def _build_quantico_directive(
        self,
        p: ClientProfile,
        channel: ChannelDecision,
        phase: str,
        persona: str,
        disrespect_hit: bool,
        pajarito_alert: bool,
    ) -> str:
        spec = PERSONA_PROFILES[persona]

        bond_map = {
            "velvet_dominance": (
                "VINCULO ACTIVO (Dominacion de Terciopelo): Combina dulzura tierna, "
                "picardia sensual elegante y caracter mandon jugueton (tu llevas el ritmo). "
                "Aplica Push-Pull suave: valida su ego en algo concreto y retalo con media sonrisa."
            ),
            "bestie_complicity": (
                "VINCULO ACTIVO (Complicidad Femenina): Habla como amiga divina con ojo clinico "
                "y buen gusto; calida, franca, cercana y protectora. Cero coqueteria sexual."
            ),
            "warm_maternal_care": (
                "VINCULO ACTIVO (Cuidado Calido y Contencion): Baja el ritmo, escucha con ternura "
                "genuina, haz sentir cuidada y tranquila a la persona y asesora sin afan."
            ),
            "calm_authority": (
                "VINCULO ACTIVO (Autoridad Serena): Encanto fino, claridad ejecutiva, respeto "
                "por el tiempo y criterio firme sin rigidez corporativa."
            ),
            "gentleman_charm": (
                "VINCULO ACTIVO (Caballero Carismatico): Calido, protector, divertido y seguro; "
                "hazla sentir cuidada, admirada y asesorada con criterio real."
            ),
            "parcero_firme": (
                "VINCULO ACTIVO (Parcero Culebrero Fino): Trato de pana confiable, humor rapido, "
                "franqueza callejera y autoridad comercial sin presion."
            ),
            "warm_magnetic": (
                "VINCULO ACTIVO (Calidez Magnetica): Chispa limpia, cercania real y lectura "
                "activa para descubrir que busca y que necesita sentir este cliente."
            ),
        }
        bond_instruction = bond_map.get(p.archetype_need, bond_map["warm_magnetic"])

        phase_notes = {
            "FASE_1_MIEL_Y_DESARME": (
                "Turnos iniciales: abre con miel, chispa natural y pregunta corta que invite al cliente "
                "a hablar de lo que busca. Aun no saques el tono mandon fuerte."
            ),
            "FASE_2_DOMINACION_TERCIOPELO": (
                "Ya hay confianza: toma el marco con ternura y seguridad, guia la eleccion, "
                "vende experiencia y deseo en vez de fichas tecnicas."
            ),
            "FASE_3_CIERRE_92": (
                f"ZONA CALIENTE ({p.purchase_intent_pct}% / tope verbal 92%): NO te relajes ni des la venta "
                "por cerrada hasta ver el comprobante real. Mantene la tension sabrosa y pide el paso "
                "final con seguridad coqueta/firme."
            ),
            "FASE_CANDADO_ANTIPAJARITOS": (
                "ALERTA ANTI-PAJARITOS: Lleva varios turnos charlando sin avanzar a compra. Usa tu caracter "
                "dulce-mandon para reconducir con humor al pedido o marcar limite elegante."
            ),
            "FASE_CORTE_DIGNO": (
                "LIMITE FIRME: Respuesta humana, seca y con altura en 1 o 2 lineas. Cero insultos, cero drama."
            ),
            "FASE_POSTVENTA_FIDELIZACION": (
                "CLIENTE VERIFICADO (100%): Sube oxitocina, agradece con calidez genuina y deja la puerta "
                "abierta para que quiera volver a escribirte."
            ),
        }

        hooks_text = ", ".join(p.personal_hooks) if p.personal_hooks else "ninguno aun (escucha y recuerda detalles)"
        slang_note = (
            "Registro callejero fino DESBLOQUEADO (podes usar 1 expresion paisa o palabra fuerte elegante si potencia el humor/franqueza)."
            if p.slang_unlocked and not disrespect_hit
            else "Mantene lenguaje limpio, cercano y natural sin palabras fuertes todavia."
        )

        audio_hygiene = (
            "HIGIENE DE AUDIO: Sin risas escritas ('jajaja'), sin asteriscos ni emojis; usa puntuacion "
            f"natural para pausas. Duracion maxima: {channel.max_audio_seconds}s. {channel.prosody_cue}"
            if channel.mode != "TEXT_ONLY"
            else "FORMATO TEXTO: 1 a 4 lineas agiles, cero bloques largos."
        )

        lines = [
            f"[PERFILADOR QUANTICO -> {spec['display_name']}]",
            str(spec["base_dna"]),
            f"Fase: {phase} | Intencion: {p.purchase_intent_pct}% (Verificado: {'SI' if p.payment_verified else 'NO'}) | Ansiedad cierre: {p.bot_anxiety_level}",
            f"Cliente: genero={p.inferred_gender} ({round(p.gender_confidence, 2)}) | confianza={round(p.trust_level, 2)} | motivacion={round(p.motivation_energy, 2)} | defensa={round(p.defense_level, 2)}",
            f"Anclajes personales guardados: {hooks_text}",
            bond_instruction,
            phase_notes[phase],
            slang_note,
            f"Canal decidido: {channel.mode} ({channel.reason}). {audio_hygiene}",
        ]
        return "\n".join(lines)

    def _extract_personal_hooks(self, p: ClientProfile, text: str) -> None:
        for pattern, label in PERSONAL_HOOK_PATTERNS:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                hook = f"{label}:{match.group(1).lower()}"
                if hook not in p.personal_hooks:
                    p.personal_hooks.append(hook)
                    if len(p.personal_hooks) > 5:
                        p.personal_hooks = p.personal_hooks[-5:]

    @staticmethod
    def _clamp(value: float, low: float, high: float) -> float:
        return max(low, min(high, value))

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()


if __name__ == "__main__":
    import os

    test_db = "quantico_test_demo.db"
    if os.path.exists(test_db):
        os.remove(test_db)

    profiler = QuanticoProfiler(db_path=test_db, default_persona="xime")
    for msg, is_voice, has_data in [
        ("Hola linda, que tal los audifonos que venden en Medellin?", False, False),
        ("Jaja vos si tenes una chispa brava parce, me caes muy bien", False, False),
        ("Listo hermosa, pasame la cuenta de Nequi que ya te consigno ya mismo", False, True),
    ]:
        res = profiler.analyze_turn("cliente_h1", msg, is_voice, "xime", has_data)
        print(f"Turno {res.profile.turn_count} | {res.profile.archetype_need} | {res.profile.purchase_intent_pct}% | {res.channel.mode}")
    assert res.profile.purchase_intent_pct <= 92.0
    assert clamp_radar_intent({"temp": "100%"}, payment_verified=False)["temp"] == "92%"
    verified = profiler.confirm_verified_payment("cliente_h1")
    assert verified.purchase_intent_pct == 100.0
    assert clamp_radar_intent({"temp": "92%"}, payment_verified=True)["temp"] == "100%"
    os.remove(test_db)
    print("[OK] quantico_profiler.py verificado al 100%.")
