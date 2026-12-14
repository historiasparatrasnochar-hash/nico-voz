# -*- coding: utf-8 -*-
"""
NICO 5000 // Motor de Autoconfiguracion Dinamica, Neuroventas, Perfilamiento DISC y Skills Inteligentes.

Arquitectura de 4 Modulos (100% Python stdlib + SQLite WAL, cero dependencias externas obligatorias):
  - Modulo 1: Rastreador de Contexto y Auto-Aprendizaje del Negocio (`investigar_rubro`)
      Busca en internet (Tavily/Serper si hay API key, o DuckDuckGo Lite + Wikipedia ES sin llaves extra),
      extrae jerga tecnica, marcas, fallas comunes, dolores vs. soluciones y redacta mediante Meta-Prompting
      un System Prompt Maestro persistente en SQLite WAL (`data/nico_brain.db`).
  - Modulo 2: Motor Neuropsicologico de Ventas y Servicio al Cliente (`construir_directiva_neuroventas`)
      Cerebro Reptiliano (alivio/seguridad antes de especificaciones), Ley del Esquimal, Sesgos Cognitivos
      (Efecto Anclaje, Aversion a la Perdida, Prueba Social/Autoridad, Encuadre de Control) y Neuronas Espejo.
  - Modulo 3: Perfilamiento Conductual DISC en Tiempo Real (`perfilar_cliente`)
      Clasifica al cliente en segundo plano como Dominante (D), Influyente (I), Estable (S) o Cumplidor (C),
      mas estado emocional y estilo linguistico, persistiendo su perfil evolutivo por chat en SQLite WAL.
  - Modulo 4: Skills de Ejecucion (`consultar_inventario_inteligente`, `calcular_argumento_valor`, `ejecutar_flujo_nico`)
      Cruce inteligente de inventario en COP con sustitucion automatica cuando hay agotados, seleccion de ancla
      premium y argumentos de valor verificables (escasez estrictamente real solo si 1 <= stock <= 3).
"""

from __future__ import annotations

import html as _html
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


# ==============================================================================
# UTILIDADES DE TEXTO Y NORMALIZACION
# ==============================================================================

def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _norm_low(text: str) -> str:
    return re.sub(r"\s+", " ", _strip_accents(text).lower()).strip()


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", _norm_low(text)).strip("_")
    return s[:48] or f"negocio_{int(time.time())}"


def _fmt_cop(amount: Any) -> str:
    try:
        val = int(round(float(amount or 0)))
    except Exception:
        val = 0
    return f"${val:,}".replace(",", ".") + " COP"


def _strip_html_tags(raw: str) -> str:
    txt = re.sub(r"<script[\s\S]*?</script>", " ", raw or "", flags=re.I)
    txt = re.sub(r"<style[\s\S]*?</style>", " ", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = _html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


# ==============================================================================
# MODULO 3: PERFILAMIENTO CONDUCTUAL DISC + NEURONAS ESPEJO EN TIEMPO REAL
# ==============================================================================

DISC_STRATEGIES: Dict[str, Dict[str, str]] = {
    "D": {
        "nombre": "Dominante (D)",
        "resumen": "Directo, orientado a resultados y velocidad",
        "estrategia": (
            "Ve directo al grano en 1 a 3 frases cortas, sin rodeos ni introducciones largas. "
            "Entrega disponibilidad real, precio en COP y resultado inmediato. Cierra con una accion concreta de doble opcion."
        ),
        "gatillo": "Velocidad, eficiencia, control de la decision y ahorro de tiempo inmediato",
    },
    "I": {
        "nombre": "Influyente (I)",
        "resumen": "Calido, social, entusiasta y expresivo",
        "estrategia": (
            "Responde con calidez, chispa y entusiasmo genuino. Valida su idea, pinta una escena sensorial "
            "de como se va a sentir disfrutando la solucion y comparte prueba social natural antes del cierre."
        ),
        "gatillo": "Dopamina por anticipacion, reconocimiento, estatus y prueba social cercana",
    },
    "S": {
        "nombre": "Estable (S)",
        "resumen": "Cauteloso, busca respaldo, garantia y cero sobresaltos",
        "estrategia": (
            "Habla con calma, paciencia y cero presion. Da seguridad inmediata al cerebro reptiliano "
            "(garantia real, acompanamiento paso a paso, entrega segura) y devuelvele el control total de la decision."
        ),
        "gatillo": "Seguridad, respaldo real, reduccion de riesgo y encuadre de control sin presion",
    },
    "C": {
        "nombre": "Cumplidor (C)",
        "resumen": "Analitico, tecnico, exige precision y datos verificables",
        "estrategia": (
            "Entrega datos exactos, compatibilidades verificables y logica pura sin exageraciones ni adjetivos vacios. "
            "Justifica con durabilidad, relacion costo-beneficio en COP y precision tecnica real."
        ),
        "gatillo": "Logica verificable, especificaciones exactas, compatibilidad y retorno de inversion",
    },
}

_DISC_PATTERNS: Dict[str, List[Tuple[str, float]]] = {
    "D": [
        (r"\b(cuanto|cuanto vale|precio|valor|ya|urgente|rapido|hoy mismo|de una|resumen|al grano|disponible|tienen|hay stock|me urge|varado|ahorita)\b", 2.2),
        (r"\b(envio hoy|para ya|cuanto sale|dame el precio|sin rodeos|cuanto cuesta|mandame el link|nequi|bancolombia)\b", 2.5),
    ],
    "I": [
        (r"\b(hola|buenas|parce|parcero|amig[oa]|genial|super|bacano|brutal|chevere|me encanta|jajaja|jeje|divino|espectacular|nota|feliz|regalo)\b", 2.1),
        (r"[!¡]{1,3}|[\U0001F300-\U0001FAFF]", 1.6),
    ],
    "S": [
        (r"\b(garantia|cambio|devolucion|seguro|confiable|desconfianza|estafa|contra entrega|tiempo de entrega|demora|cuanto tarda|respaldo|soporte|ayuda|tranquilo|pensar|miedo|duda)\b", 2.4),
        (r"\b(y si no sirve|si falla|como funciona el envio|me da cosa|primera vez|quien responde|tienen tienda fisica)\b", 2.8),
    ],
    "C": [
        (r"\b(ficha tecnica|especificacion|especificaciones|compatib|referencia|modelo|ano|cilindraje|medida|dimension|voltaje|amperaje|material|original|homologado|oem|comparar|diferencia|exacto|certificado|watts|ohmios|hz|db|mm|cm|kg|litros)\b", 2.5),
        (r"\b\d{4}\b|\b\d+(?:\.\d+)?\s*(?:mm|cm|v|w|hz|mah|gb|cc|l|kg|psi|bar)\b", 2.0),
    ],
}

_EMOTION_PATTERNS: List[Tuple[str, str]] = [
    ("frustrado", r"\b(malo|pesimo|no sirve|se dano|rabia|cansado|harto|molest|varado|problema|fallo|error|queja|reclamo|demorado|nunca llego)\b"),
    ("afanado", r"\b(urgente|rapido|ya|hoy mismo|afan|corriendo|ahorita|inmediato|varado|lo necesito ya)\b"),
    ("desconfiado", r"\b(estafa|desconfianza|seguro|garantia|caro|muy caro|costoso|lo voy a pensar|despues te aviso|no se|duda)\b"),
    ("listo_cierre", r"\b(donde pago|pasame el nequi|bancolombia|daviplata|qr|lo quiero|me lo llevo|confirm|despacha|mi direccion|enviamelo|cuenta para transferir)\b"),
    ("entusiasmado", r"\b(me encanta|brutal|genial|super|que nota|divino|perfecto|excelente|eso es lo que buscaba)\b"),
    ("analitico", r"\b(comparar|diferencia|ficha|especificacion|compatib|medida|original|homologado|exacto)\b"),
]


def perfilar_cliente(
    historial_chat: Optional[List[Dict[str, Any]]] = None,
    texto_actual: str = "",
    perfil_previo: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Modulo 3: Analiza en tiempo real (< 1ms) el texto actual y el historial del cliente para detectar:
      - Perfil DISC dominante (D / I / S / C) y puntajes acumulados.
      - Estado emocional (afanado, frustrado, desconfiado, analitico, entusiasmado, listo_cierre, explorando).
      - Perfil linguistico para Neuronas Espejo (longitud, tono/formalidad, nivel tecnico).
    """
    client_msgs: List[str] = []
    for m in (historial_chat or [])[-10:]:
        if not isinstance(m, dict):
            continue
        role_or_tipo = str(m.get("tipo") or m.get("role") or "").lower()
        if role_or_tipo in ("cliente", "user"):
            t = str(m.get("texto") or m.get("content") or "").strip()
            if t:
                client_msgs.append(t)
    cur = str(texto_actual or "").strip()
    if cur:
        client_msgs.append(cur)

    scores: Dict[str, float] = {"D": 0.5, "I": 0.5, "S": 0.5, "C": 0.5}
    if isinstance(perfil_previo, dict) and isinstance(perfil_previo.get("scores"), dict):
        for k in ("D", "I", "S", "C"):
            try:
                scores[k] = max(0.2, float(perfil_previo["scores"].get(k, 0.5)) * 0.65)
            except Exception as exc_w:
                print(f"[NICO-BRAIN] Aviso consulta web: {type(exc_w).__name__}", flush=True)

    cues: List[str] = []
    for idx, raw_msg in enumerate(client_msgs):
        weight = 1.6 if idx == len(client_msgs) - 1 else 0.75
        low = _norm_low(raw_msg)
        words = low.split()
        # Regla estructural de longitud: mensajes muy cortos con preguntas directas puntuan D
        if 1 <= len(words) <= 6 and ("?" in raw_msg or any(w in low for w in ("precio", "cuanto", "hay", "tienen", "ya"))):
            scores["D"] += 1.4 * weight
        elif len(words) >= 22:
            scores["I"] += 0.9 * weight
            scores["S"] += 0.6 * weight

        for disc_key, pats in _DISC_PATTERNS.items():
            for pat, pts in pats:
                if re.search(pat, raw_msg if "U0001F" in pat else low, flags=re.I):
                    scores[disc_key] += pts * weight
                    if idx == len(client_msgs) - 1:
                        cues.append(f"{disc_key}:{pat[:26]}")

    # Ordenar perfiles
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    primary_code = ranked[0][0]
    total_pts = sum(scores.values()) or 1.0
    confidence = round(min(0.98, max(0.35, ranked[0][1] / total_pts * 1.45)), 2)

    # Estado emocional sobre el turno mas reciente (con contexto de los ultimos 2)
    recent_blob = _norm_low(" ".join(client_msgs[-2:]))
    emotion = "explorando"
    for emo_name, pat in _EMOTION_PATTERNS:
        if re.search(pat, recent_blob, flags=re.I):
            emotion = emo_name
            break

    # Neuronas Espejo: longitud, formalidad y nivel tecnico del cliente
    cur_low = _norm_low(cur)
    cur_words = len(cur_low.split())
    if cur_words <= 8:
        longitud = "corto"
    elif cur_words <= 24:
        longitud = "medio"
    else:
        longitud = "largo"

    if re.search(r"\b(buen dia|buenos dias|buenas tardes|estimad|cordial|usted|podria|agradeceria|cotizacion|factura)\b", cur_low):
        tono = "formal"
    elif re.search(r"\b(parce|parcero|mano|bro|hola|que mas|oe|parcera|bacano|chevere|jaja|jajaja|super|de una|hagale)\b", cur_low):
        tono = "informal_cercano"
    else:
        tono = "neutral_cercano"

    if re.search(r"\b(ohm|hz|db|volt|amper|oem|cilindraje|torque|inyeccion|diesel|ficha|especificacion|diametro|mm|psi|garantia tecnica|referencia|sku)\b", recent_blob):
        nivel_tecnico = "alto"
    elif re.search(r"\b(modelo|marca|version|calidad|duracion|compatible|original|generico|tamano)\b", recent_blob):
        nivel_tecnico = "medio"
    else:
        nivel_tecnico = "basico"

    info = DISC_STRATEGIES[primary_code]
    return {
        "disc": primary_code,
        "disc_nombre": info["nombre"],
        "disc_resumen": info["resumen"],
        "estrategia_cierre": info["estrategia"],
        "gatillo_principal": info["gatillo"],
        "confianza": confidence,
        "estado_emocional": emotion,
        "espejo": {
            "longitud": longitud,
            "tono": tono,
            "nivel_tecnico": nivel_tecnico,
        },
        "scores": {k: round(v, 2) for k, v in scores.items()},
        "senales": cues[:5],
    }


# ==============================================================================
# MODULO 4: SKILLS DE INVENTARIO INTELIGENTE Y ARGUMENTO DE VALOR (COP)
# ==============================================================================

_STOPWORDS_ES = {
    "hola", "buenas", "buenos", "dias", "tardes", "noches", "quiero", "busco", "necesito",
    "tienen", "tienes", "precio", "cuanto", "vale", "cuesta", "para", "con", "sin", "unos",
    "unas", "este", "esta", "eso", "algo", "como", "donde", "favor", "porfa", "gracias",
    "disponible", "stock", "envio", "foto", "fotos", "del", "las", "los", "una", "uno", "que",
}


def _extract_query_tokens(query: str) -> List[str]:
    toks = re.findall(r"[a-z0-9]+", _norm_low(query))
    return [t for t in toks if len(t) >= 2 and t not in _STOPWORDS_ES]


def consultar_inventario_inteligente(
    query: str,
    catalogo: Optional[List[Dict[str, Any]]] = None,
    max_results: int = 4,
) -> Dict[str, Any]:
    """
    Skill `consultar_inventario_inteligente`:
    - Busca coincidencias exactas/difusas en el catalogo real (COP).
    - Si el producto consultado esta agotado (stock <= 0) o no aparece, sugiere automaticamente
      sustitutos disponibles (priorizando afinidad de palabras clave y mayor margen COP).
    - Selecciona un producto de anclaje premium (mayor precio disponible) para activar Efecto Anclaje.
    """
    items = [dict(p) for p in (catalogo or []) if isinstance(p, dict) and str(p.get("nombre") or p.get("name") or "").strip()]
    if not items:
        return {
            "encontrados": [],
            "agotados_consultados": [],
            "sustitutos": [],
            "ancla_premium": None,
            "total_catalogo": 0,
        }

    def _norm_item(p: Dict[str, Any]) -> Dict[str, Any]:
        nombre = str(p.get("nombre") or p.get("name") or "").strip()
        precio = int(round(float(p.get("precio") if p.get("precio") is not None else (p.get("price_cop") or 0))))
        costo = int(round(float(p.get("costo") or 0)))
        stock = int(p.get("stock") or 0)
        gancho = str(p.get("gancho") or p.get("description") or "").strip()
        sku = str(p.get("sku") or "").strip()
        margen = max(0, precio - costo) if costo > 0 else int(round(precio * 0.40))
        return {
            "id": p.get("id"),
            "sku": sku,
            "nombre": nombre,
            "precio": precio,
            "costo": costo,
            "margen_cop": margen,
            "stock": stock,
            "gancho": gancho,
            "_blob": _norm_low(f"{sku} {nombre} {gancho}"),
        }

    norm_items = [_norm_item(p) for p in items]
    available = [p for p in norm_items if p["stock"] > 0]
    tokens = _extract_query_tokens(query)
    q_norm = _norm_low(query)

    scored_all: List[Tuple[float, Dict[str, Any]]] = []
    for p in norm_items:
        sc = 0.0
        n_low = _norm_low(p["nombre"])
        if q_norm and (n_low in q_norm or (len(q_norm) >= 4 and q_norm in n_low)):
            sc += 10.0
        if p["sku"] and p["sku"].lower() in q_norm:
            sc += 12.0
        for tok in tokens:
            if tok in n_low:
                sc += 3.2
            elif tok in p["_blob"]:
                sc += 1.6
        if sc > 0:
            scored_all.append((sc, p))

    scored_all.sort(key=lambda x: (x[0], x[1]["stock"] > 0, x[1]["margen_cop"]), reverse=True)

    # Si la coincidencia principal (mayor puntaje) esta agotada, mover las coincidencias parciales disponibles a sustitutos
    top_is_oos = bool(scored_all and scored_all[0][1]["stock"] <= 0)
    if top_is_oos:
        top_score = scored_all[0][0]
        agotados_consultados = [p for sc, p in scored_all if p["stock"] <= 0 and sc >= top_score * 0.6][:2]
        encontrados = [p for sc, p in scored_all if p["stock"] > 0 and sc >= top_score * 0.85][:max_results]
    else:
        encontrados = [p for _, p in scored_all if p["stock"] > 0][:max_results]
        agotados_consultados = [p for _, p in scored_all if p["stock"] <= 0][:2]

    sustitutos: List[Dict[str, Any]] = []
    if (agotados_consultados or not encontrados) and available:
        # Buscar sustitutos disponibles cercanos por palabras del agotado o mayor margen rentable
        ref_tokens = list(tokens)
        for ag in agotados_consultados:
            ref_tokens.extend(_extract_query_tokens(f"{ag['nombre']} {ag['gancho']}"))
        ref_set = set(ref_tokens)
        used_names = {p["nombre"] for p in encontrados}

        sub_scored: List[Tuple[float, int, Dict[str, Any]]] = []
        for cand in available:
            if cand["nombre"] in used_names:
                continue
            overlap = sum(1.0 for t in ref_set if t in cand["_blob"])
            sub_scored.append((overlap, cand["margen_cop"], cand))
        sub_scored.sort(key=lambda x: (x[0], x[1], x[2]["precio"]), reverse=True)
        sustitutos = [x[2] for x in sub_scored[:3]]

    # Ancla premium: referencia disponible de mayor valor para contraste de precio
    ancla_premium = None
    if available:
        by_price = sorted(available, key=lambda x: x["precio"], reverse=True)
        top_p = by_price[0]
        if encontrados and top_p["nombre"] == encontrados[0]["nombre"] and len(by_price) > 1:
            ancla_premium = top_p
        elif top_p["precio"] > 0:
            ancla_premium = top_p

    def _clean_out(p: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not p:
            return None
        return {k: v for k, v in p.items() if k != "_blob"}

    return {
        "encontrados": [_clean_out(p) for p in encontrados],
        "agotados_consultados": [_clean_out(p) for p in agotados_consultados],
        "sustitutos": [_clean_out(p) for p in sustitutos],
        "ancla_premium": _clean_out(ancla_premium),
        "total_catalogo": len(norm_items),
        "disponibles_count": len(available),
    }


def calcular_argumento_valor(
    producto: Dict[str, Any],
    catalogo: Optional[List[Dict[str, Any]]] = None,
    ancla: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Skill `calcular_argumento_valor`:
    Genera municion logica y emocional verificable en COP sin inventar datos:
    - Precio formateado COP, margen real, comparativa de ahorro frente al ancla premium.
    - Señal de escasez ETICA (solo se activa cuando 1 <= stock <= 3).
    """
    if not isinstance(producto, dict):
        return {"ok": False}

    nombre = str(producto.get("nombre") or producto.get("name") or "").strip()
    precio = int(round(float(producto.get("precio") if producto.get("precio") is not None else (producto.get("price_cop") or 0))))
    costo = int(round(float(producto.get("costo") or 0)))
    stock = int(producto.get("stock") or 0)
    gancho = str(producto.get("gancho") or producto.get("description") or "").strip()
    margen_cop = max(0, precio - costo) if costo > 0 else 0
    margen_pct = round((margen_cop / precio) * 100, 1) if (precio > 0 and costo > 0) else 0.0

    ahorro_vs_ancla = 0
    ancla_nombre = ""
    if isinstance(ancla, dict) and ancla.get("nombre") != nombre:
        ap = int(round(float(ancla.get("precio") or 0)))
        if ap > precio > 0:
            ahorro_vs_ancla = ap - precio
            ancla_nombre = str(ancla.get("nombre") or "")

    # Escasez estrictamente verificable
    escasez_real = (1 <= stock <= 3)
    nota_escasez = (
        f"ESCASEZ REAL VERIFICADA: solo quedan {stock} unidad(es) en inventario."
        if escasez_real
        else "Stock holgado: NO inventar escasez falsa."
    )

    argumentos: List[str] = []
    if gancho:
        argumentos.append(f"Beneficio clave real: {gancho}")
    if ahorro_vs_ancla > 0 and ancla_nombre:
        argumentos.append(
            f"Anclaje de valor: cuesta {_fmt_cop(ahorro_vs_ancla)} menos que la opcion tope ({ancla_nombre}), manteniendo desempeño confiable."
        )
    if precio > 0:
        cuota_30d = max(500, int(round(precio / 30.0)))
        argumentos.append(f"Reencuadre diario: equivale a unos {_fmt_cop(cuota_30d)} al dia en el primer mes de uso.")

    return {
        "ok": True,
        "nombre": nombre,
        "precio_cop": precio,
        "precio_fmt": _fmt_cop(precio),
        "costo_cop": costo,
        "margen_cop": margen_cop,
        "margen_pct": margen_pct,
        "stock": stock,
        "escasez_real": escasez_real,
        "nota_escasez": nota_escasez,
        "ahorro_vs_ancla_cop": ahorro_vs_ancla,
        "ancla_nombre": ancla_nombre,
        "argumentos": argumentos,
    }


# ==============================================================================
# MODULO 1: RASTREADOR DE CONTEXTO WEB (ZERO-KEY DUCKDUCKGO/WIKI + TAVILY/SERPER)
# ==============================================================================

def _web_search_tavily(query: str, max_results: int = 4) -> List[Dict[str, str]]:
    api_key = os.environ.get("TAVILY_API_KEY", "").strip()
    if not api_key:
        return []
    try:
        payload = json.dumps({
            "api_key": api_key,
            "query": query,
            "search_depth": "basic",
            "max_results": max_results,
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.tavily.com/search",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return [
            {
                "title": str(r.get("title") or "").strip(),
                "snippet": str(r.get("content") or "").strip()[:360],
                "url": str(r.get("url") or "").strip(),
            }
            for r in (data.get("results") or [])[:max_results]
            if r.get("content")
        ]
    except Exception:
        return []


def _web_search_serper(query: str, max_results: int = 4) -> List[Dict[str, str]]:
    api_key = os.environ.get("SERPER_API_KEY", "").strip()
    if not api_key:
        return []
    try:
        payload = json.dumps({"q": query, "gl": "co", "hl": "es", "num": max_results}).encode("utf-8")
        req = urllib.request.Request(
            "https://google.serper.dev/search",
            data=payload,
            headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return [
            {
                "title": str(r.get("title") or "").strip(),
                "snippet": str(r.get("snippet") or "").strip()[:360],
                "url": str(r.get("link") or "").strip(),
            }
            for r in (data.get("organic") or [])[:max_results]
            if r.get("snippet")
        ]
    except Exception:
        return []


def _web_search_ddg_lite(query: str, max_results: int = 4) -> List[Dict[str, str]]:
    """Buscador ligero DuckDuckGo Lite por HTTP puro (cero API keys, cero dependencias)."""
    try:
        body = urllib.parse.urlencode({"q": query, "kl": "co-es"}).encode("utf-8")
        req = urllib.request.Request(
            "https://lite.duckduckgo.com/lite/",
            data=body,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=9) as resp:
            raw_html = resp.read().decode("utf-8", errors="replace")
        titles = re.findall(r'class=["\']result-link["\'][^>]*>(.*?)</a>', raw_html, flags=re.I | re.S)
        snippets = re.findall(r'class=["\']result-snippet["\'][^>]*>(.*?)</td>', raw_html, flags=re.I | re.S)
        out: List[Dict[str, str]] = []
        for idx in range(min(max_results, len(snippets))):
            sn = _strip_html_tags(snippets[idx])
            tl = _strip_html_tags(titles[idx]) if idx < len(titles) else ""
            if sn and len(sn) > 25:
                out.append({"title": tl[:140], "snippet": sn[:340], "url": ""})
        return out
    except Exception:
        return []


def _web_search_wikipedia_es(query: str, max_results: int = 2) -> List[Dict[str, str]]:
    """Consulta rapida a Wikipedia en espanol para terminologia tecnica y definiciones del sector."""
    try:
        qs = urllib.parse.urlencode({
            "action": "query",
            "list": "search",
            "srsearch": query,
            "format": "json",
            "srlimit": max_results,
            "utf8": 1,
        })
        req = urllib.request.Request(
            f"https://es.wikipedia.org/w/api.php?{qs}",
            headers={"User-Agent": "NICO5000Brain/1.0"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        hits = ((data.get("query") or {}).get("search") or [])[:max_results]
        return [
            {
                "title": str(h.get("title") or "").strip(),
                "snippet": _strip_html_tags(str(h.get("snippet") or ""))[:320],
                "url": f"https://es.wikipedia.org/wiki/{urllib.parse.quote(str(h.get('title') or '').replace(' ', '_'))}",
            }
            for h in hits
            if h.get("snippet")
        ]
    except Exception:
        return []


def buscar_contexto_web_rubro(rubro: str, pais: str = "Colombia") -> Dict[str, Any]:
    """Ejecuta 3 consultas focalizadas para extraer jerga, dolores y objeciones reales del rubro."""
    rubro_clean = str(rubro or "").strip()
    queries = [
        ("jerga_y_especificaciones", f"{rubro_clean} terminos tecnicos marcas lideres especificaciones {pais}"),
        ("dolores_y_fallas", f"{rubro_clean} problemas frecuentes clientes fallas comunes garantia"),
        ("objeciones_y_servicio", f"como vender en {rubro_clean} objeciones clientes atencion al cliente"),
    ]
    findings: Dict[str, List[Dict[str, str]]] = {}
    sources_used: List[str] = []
    total_hits = 0

    for bucket, q in queries:
        hits = _web_search_tavily(q, 3)
        if hits:
            if "tavily" not in sources_used:
                sources_used.append("tavily")
        if not hits:
            hits = _web_search_serper(q, 3)
            if hits and "serper" not in sources_used:
                sources_used.append("serper")
        if not hits:
            hits = _web_search_ddg_lite(q, 3)
            if hits and "duckduckgo" not in sources_used:
                sources_used.append("duckduckgo")
        if bucket == "jerga_y_especificaciones":
            wiki = _web_search_wikipedia_es(rubro_clean, 2)
            if wiki:
                hits = (hits or []) + wiki
                if "wikipedia_es" not in sources_used:
                    sources_used.append("wikipedia_es")
        findings[bucket] = hits[:4]
        total_hits += len(findings[bucket])

    return {
        "rubro": rubro_clean,
        "pais": pais,
        "sources_used": sources_used or ["conocimiento_ia_interno"],
        "total_hits": total_hits,
        "findings": findings,
    }


# ==============================================================================
# MOTOR CENTRAL CON PERSISTENCIA SQLITE WAL (`NicoBrainEngine`)
# ==============================================================================

class NicoBrainEngine:
    """
    Orquestador unificado de los 4 Modulos:
      1. Auto-aprendizaje y Meta-Prompting por rubro (`investigar_rubro`)
      2. Motor Neuropsicologico de Ventas y Servicio (`construir_directiva_neuroventas`)
      3. Perfilamiento DISC + Neuronas Espejo persistente (`perfilar_y_guardar_cliente`)
      4. Skills de Inventario Inteligente y Argumento de Valor (`ejecutar_flujo_nico`)
    """

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "nico_brain.db"
        self._lock = threading.RLock()
        self._init_db()

    @contextmanager
    def _conn(self):
        con = sqlite3.connect(str(self.db_path), timeout=15.0)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA journal_mode=WAL;")
            con.execute("PRAGMA synchronous=NORMAL;")
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def _init_db(self) -> None:
        with self._lock, self._conn() as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS business_profiles (
                    slug TEXT PRIMARY KEY,
                    business_name TEXT NOT NULL,
                    rubro TEXT NOT NULL,
                    ciudad_pais TEXT NOT NULL DEFAULT 'Medellín / Colombia (COP)',
                    manual_json TEXT NOT NULL,
                    system_prompt_maestro TEXT NOT NULL,
                    web_sources TEXT NOT NULL DEFAULT '',
                    is_active INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS client_disc_profiles (
                    chat_key TEXT PRIMARY KEY,
                    disc TEXT NOT NULL DEFAULT 'I',
                    emotion TEXT NOT NULL DEFAULT 'explorando',
                    profile_json TEXT NOT NULL,
                    turns_count INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                """
            )

    # ---------------- GESTION DE MANUALES DE NEGOCIO ----------------

    def list_profiles(self) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as con:
            rows = con.execute(
                """
                SELECT slug, business_name, rubro, ciudad_pais, manual_json,
                       system_prompt_maestro, web_sources, is_active, created_at, updated_at
                FROM business_profiles
                ORDER BY is_active DESC, updated_at DESC
                """
            ).fetchall()
        out = []
        for r in rows:
            try:
                manual = json.loads(r["manual_json"] or "{}")
            except Exception:
                manual = {}
            out.append({
                "slug": r["slug"],
                "business_name": r["business_name"],
                "rubro": r["rubro"],
                "ciudad_pais": r["ciudad_pais"],
                "manual": manual,
                "system_prompt_maestro": r["system_prompt_maestro"],
                "web_sources": r["web_sources"],
                "is_active": bool(r["is_active"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            })
        return out

    def get_active_profile(self) -> Optional[Dict[str, Any]]:
        profiles = self.list_profiles()
        for p in profiles:
            if p.get("is_active"):
                return p
        return profiles[0] if profiles else None

    def activate_profile(self, slug: str) -> Dict[str, Any]:
        s = _slugify(slug)
        with self._lock, self._conn() as con:
            row = con.execute("SELECT slug, business_name, rubro FROM business_profiles WHERE slug=?", (s,)).fetchone()
            if not row:
                return {"ok": False, "error": f"Perfil '{slug}' no encontrado."}
            con.execute("UPDATE business_profiles SET is_active=0")
            con.execute("UPDATE business_profiles SET is_active=1, updated_at=? WHERE slug=?", (datetime.now(timezone.utc).isoformat(), s))
        return {"ok": True, "slug": s, "msg": f"Manual activo cambiado a: {row['business_name']} ({row['rubro']}).", "profiles": self.list_profiles()}

    def delete_profile(self, slug: str) -> Dict[str, Any]:
        s = _slugify(slug)
        with self._lock, self._conn() as con:
            cur = con.execute("DELETE FROM business_profiles WHERE slug=?", (s,))
            if cur.rowcount == 0:
                return {"ok": False, "error": "Perfil no encontrado."}
            rem = con.execute("SELECT slug FROM business_profiles ORDER BY updated_at DESC LIMIT 1").fetchone()
            if rem:
                con.execute("UPDATE business_profiles SET is_active=1 WHERE slug=?", (rem["slug"],))
        return {"ok": True, "msg": f"Perfil '{s}' eliminado.", "profiles": self.list_profiles()}

    def save_manual_direct(
        self,
        *,
        business_name: str,
        rubro: str,
        system_prompt_maestro: str,
        ciudad_pais: str = "Colombia (COP)",
        manual: Optional[Dict[str, Any]] = None,
        web_sources: str = "manual_editado",
        activate: bool = True,
        slug: str = "",
    ) -> Dict[str, Any]:
        bname = str(business_name or rubro or "Negocio").strip()
        rname = str(rubro or bname).strip()
        sl = _slugify(slug or f"{bname}_{rname}")
        now_iso = datetime.now(timezone.utc).isoformat()
        manual_obj = dict(manual or {})
        manual_obj.setdefault("business_name", bname)
        manual_obj.setdefault("rubro", rname)
        prompt_clean = str(system_prompt_maestro or "").strip()
        if not prompt_clean:
            return {"ok": False, "error": "El System Prompt Maestro no puede estar vacío."}

        with self._lock, self._conn() as con:
            if activate:
                con.execute("UPDATE business_profiles SET is_active=0")
            con.execute(
                """
                INSERT INTO business_profiles
                    (slug, business_name, rubro, ciudad_pais, manual_json, system_prompt_maestro, web_sources, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    business_name=excluded.business_name,
                    rubro=excluded.rubro,
                    ciudad_pais=excluded.ciudad_pais,
                    manual_json=excluded.manual_json,
                    system_prompt_maestro=excluded.system_prompt_maestro,
                    web_sources=excluded.web_sources,
                    is_active=CASE WHEN ?=1 THEN 1 ELSE is_active END,
                    updated_at=excluded.updated_at
                """,
                (
                    sl, bname, rname, ciudad_pais,
                    json.dumps(manual_obj, ensure_ascii=False),
                    prompt_clean, web_sources, 1 if activate else 0,
                    now_iso, now_iso, 1 if activate else 0,
                ),
            )
        return {
            "ok": True,
            "slug": sl,
            "profile": next((p for p in self.list_profiles() if p["slug"] == sl), None),
            "profiles": self.list_profiles(),
            "msg": f"Manual Maestro guardado y activado para {bname} ({rname}).",
        }

    # ---------------- MODULO 1: INVESTIGAR RUBRO + META-PROMPTING ----------------

    def _build_fallback_manual(
        self,
        rubro: str,
        business_name: str,
        ciudad_pais: str,
        extra_notes: str,
        web_data: Dict[str, Any],
    ) -> Dict[str, Any]:
        snippets_txt = []
        for items in (web_data.get("findings") or {}).values():
            for it in items[:2]:
                if it.get("snippet"):
                    snippets_txt.append(f"{it.get('title', '')}: {it.get('snippet', '')}")
        ref_ctx = " | ".join(snippets_txt[:4])
        prompt_maestro = (
            f"Eres el especialista comercial y de servicio al cliente con 20 años de experiencia en {rubro} "
            f"trabajando para {business_name} ({ciudad_pais}).\n"
            "OPERACIÓN DEL RUBRO:\n"
            f"- Hablas con dominio natural del sector '{rubro}', traduciendo terminología técnica a alivio tangible para el cliente.\n"
            "- Atención y Servicio al Cliente: ante reclamos, dudas técnicas o garantías, primero valida con calma, da certeza inmediata y resuelve paso a paso sin poner trabas.\n"
            "- Ventas Consultivas (Ley del Esquimal): diagnostica el dolor real del cliente (tiempo perdido, miedo a comprar mal, urgencia operativa o estatus) antes de empujar fichas técnicas.\n"
            "- Cero datos inventados: respeta estrictamente el inventario vivo, precios en COP y políticas reales del negocio.\n"
            + (f"- Reglas particulares del negocio: {extra_notes}\n" if extra_notes else "")
            + (f"- Contexto del sector investigado: {ref_ctx[:500]}\n" if ref_ctx else "")
        )
        return {
            "business_name": business_name,
            "rubro": rubro,
            "ciudad_pais": ciudad_pais,
            "jerga_tecnica": [rubro, "garantía real", "compatibilidad", "calidad verificada", "entrega oportuna"],
            "marcas_y_especificaciones": ["Referencias originales y homologadas verificadas en catálogo vivo"],
            "unidades_medida": ["unidad", "referencia", "COP"],
            "dolores_vs_soluciones": [
                {
                    "dolor": "Miedo a perder plata comprando algo que no sirva o salga defectuoso",
                    "costo_de_no_actuar": "Pagar doble, perder tiempo y pasar rabia con devoluciones",
                    "solucion_inmediata": "Asesoría exacta antes del pago, compatibilidad confirmada y respaldo real",
                },
                {
                    "dolor": "Perder tiempo esperando respuestas frías o sin stock real",
                    "costo_de_no_actuar": "Retrasar la operación o la necesidad urgente del cliente",
                    "solucion_inmediata": "Verificación inmediata de inventario y alternativa equivalente si algo está agotado",
                },
            ],
            "objeciones_frecuentes": [
                {
                    "objecion": "Está muy caro",
                    "reencuadre_judo": "Validar con calma, comparar contra el costo de comprar barato dos veces y mostrar el ahorro frente a la opción tope.",
                },
                {
                    "objecion": "Lo voy a pensar",
                    "reencuadre_judo": "Dar control total sin presión y preguntar cuál es el detalle exacto que genera duda (precio, compatibilidad o entrega).",
                },
            ],
            "preguntas_esquimal": [
                f"¿Qué es lo que más te ha dado dolor de cabeza buscando esto en {rubro}?",
                "¿Lo necesitas para salir de un apuro hoy o buscas algo que te dure bastante sin volver a gastar?",
            ],
            "politicas_servicio": extra_notes or "Atención cercana, garantía transparente, precios exactos en COP.",
            "system_prompt_maestro": prompt_maestro,
        }

    def investigar_rubro(
        self,
        nombre_negocio: str,
        rubro: str,
        *,
        ciudad_pais: str = "Colombia (COP)",
        extra_notes: str = "",
        llm_call: Optional[Callable[[str, str], str]] = None,
        use_web: bool = True,
        activate: bool = True,
    ) -> Dict[str, Any]:
        """
        Modulo 1 + Skill `investigar_rubro`:
        1) Rastrea internet sobre el rubro (jerga, marcas, fallas, dolores, objeciones).
        2) Ejecuta Meta-Prompting con la IA activa para redactar el Manual Operativo y System Prompt Maestro.
        3) Guarda y activa el perfil en `data/nico_brain.db` (SQLite WAL).
        """
        r_clean = str(rubro or "").strip()
        b_clean = str(nombre_negocio or r_clean).strip()
        if not r_clean:
            return {"ok": False, "error": "Debes ingresar el rubro o tipo de negocio (ej: Almacén de repuestos diésel)."}

        t0 = time.monotonic()
        web_data = buscar_contexto_web_rubro(r_clean, pais=ciudad_pais) if use_web else {
            "rubro": r_clean, "pais": ciudad_pais, "sources_used": ["conocimiento_ia_interno"], "total_hits": 0, "findings": {}
        }

        research_lines: List[str] = []
        for bucket, hits in (web_data.get("findings") or {}).items():
            if hits:
                research_lines.append(f"### {bucket.upper()}")
                for h in hits:
                    research_lines.append(f"- {h.get('title', '')}: {h.get('snippet', '')}")
        research_blob = "\n".join(research_lines)[:4200] or "Sin resultados web externos; usa tu conocimiento técnico profundo del sector en Colombia."

        meta_sys = (
            "Eres un Arquitecto Maestro de Operaciones Comerciales, Servicio al Cliente y Neuroventas en Colombia (COP). "
            "Tu trabajo es investigar el rubro indicado y devolver EXCLUSIVAMENTE un objeto JSON válido (sin texto fuera del JSON, sin bloques markdown) "
            "que funcione como Manual Operativo Dinámico y System Prompt Maestro para un asesor experto con 20 años de experiencia en ese rubro."
        )
        meta_user = (
            f"NEGOCIO: {b_clean}\n"
            f"RUBRO / SECTOR: {r_clean}\n"
            f"UBICACIÓN / MONEDA: {ciudad_pais}\n"
            f"POLÍTICAS / NOTAS DEL DUEÑO: {extra_notes or 'Estándar comercial colombiano, transparencia total en COP y servicio excepcional.'}\n\n"
            f"INVESTIGACIÓN RECOLECTADA DEL SECTOR:\n{research_blob}\n\n"
            "Devuelve un JSON exacto con estas claves:\n"
            "{\n"
            '  "business_name": "...",\n'
            '  "rubro": "...",\n'
            '  "jerga_tecnica": ["8 a 12 términos técnicos reales del sector"],\n'
            '  "marcas_y_especificaciones": ["marcas líderes, compatibilidades, estándares o normativas del rubro"],\n'
            '  "unidades_medida": ["unidades reales en que se cotiza o mide en este rubro"],\n'
            '  "dolores_vs_soluciones": [\n'
            '    {"dolor": "...", "costo_de_no_actuar": "...", "solucion_inmediata": "..."}\n'
            '  ],\n'
            '  "objeciones_frecuentes": [\n'
            '    {"objecion": "...", "reencuadre_judo": "..."}\n'
            '  ],\n'
            '  "preguntas_esquimal": ["3 preguntas de diagnóstico de dolor real para abrir la venta"],\n'
            '  "protocolo_servicio_cliente": "Reglas concretas para garantías, quejas, soporte técnico y fidelización en este rubro",\n'
            '  "system_prompt_maestro": "Prompt operativo completo en español (máx 1800 caracteres) redactado en segunda persona (Eres...) que convierte al agente en experto con 20 años en este rubro, integrando atención al cliente impecable, jerga real, diagnóstico del dolor, manejo de compatibilidades/especificaciones y cierre consultivo en COP."\n'
            "}"
        )

        manual_obj: Optional[Dict[str, Any]] = None
        used_meta_ai = False
        if callable(llm_call):
            try:
                raw_out = llm_call(meta_sys, meta_user)
                cleaned_json = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(raw_out or "").strip(), flags=re.I)
                m_obj = re.search(r"\{[\s\S]*\}", cleaned_json)
                if m_obj:
                    parsed = json.loads(m_obj.group(0))
                    if isinstance(parsed, dict) and str(parsed.get("system_prompt_maestro") or "").strip():
                        manual_obj = parsed
                        used_meta_ai = True
            except Exception:
                manual_obj = None

        if manual_obj is None:
            manual_obj = self._build_fallback_manual(r_clean, b_clean, ciudad_pais, extra_notes, web_data)

        manual_obj["business_name"] = b_clean
        manual_obj["rubro"] = r_clean
        manual_obj["ciudad_pais"] = ciudad_pais
        manual_obj["web_hits"] = web_data.get("total_hits", 0)
        manual_obj["web_sources"] = web_data.get("sources_used", [])
        manual_obj["meta_ai_generated"] = used_meta_ai

        saved = self.save_manual_direct(
            business_name=b_clean,
            rubro=r_clean,
            ciudad_pais=ciudad_pais,
            manual=manual_obj,
            system_prompt_maestro=str(manual_obj.get("system_prompt_maestro") or ""),
            web_sources=",".join(web_data.get("sources_used") or []),
            activate=activate,
        )
        saved["elapsed_s"] = round(time.monotonic() - t0, 2)
        saved["web_hits"] = web_data.get("total_hits", 0)
        saved["web_sources"] = web_data.get("sources_used", [])
        saved["meta_ai_generated"] = used_meta_ai
        return saved

    # ---------------- PERSISTENCIA DE PERFILES DISC POR CLIENTE ----------------

    def get_client_disc(self, chat_key: str) -> Optional[Dict[str, Any]]:
        ck = str(chat_key or "").strip()
        if not ck:
            return None
        with self._lock, self._conn() as con:
            row = con.execute("SELECT profile_json, turns_count FROM client_disc_profiles WHERE chat_key=?", (ck,)).fetchone()
        if not row:
            return None
        try:
            d = json.loads(row["profile_json"] or "{}")
            d["turns_count"] = int(row["turns_count"] or 1)
            return d
        except Exception:
            return None

    def perfilar_y_guardar_cliente(
        self,
        chat_key: str,
        historial_chat: Optional[List[Dict[str, Any]]] = None,
        texto_actual: str = "",
    ) -> Dict[str, Any]:
        prev = self.get_client_disc(chat_key)
        prof = perfilar_cliente(historial_chat=historial_chat, texto_actual=texto_actual, perfil_previo=prev)
        turns = (int(prev.get("turns_count", 0)) + 1) if isinstance(prev, dict) else 1
        prof["turns_count"] = turns
        ck = str(chat_key or "").strip()
        if ck:
            now_iso = datetime.now(timezone.utc).isoformat()
            with self._lock, self._conn() as con:
                con.execute(
                    """
                    INSERT INTO client_disc_profiles (chat_key, disc, emotion, profile_json, turns_count, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(chat_key) DO UPDATE SET
                        disc=excluded.disc,
                        emotion=excluded.emotion,
                        profile_json=excluded.profile_json,
                        turns_count=excluded.turns_count,
                        updated_at=excluded.updated_at
                    """,
                    (ck, prof["disc"], prof["estado_emocional"], json.dumps(prof, ensure_ascii=False), turns, now_iso),
                )
        return prof

    # ---------------- MODULO 2 + 4: ORQUESTADOR EN CADA MENSAJE ----------------

    def ejecutar_flujo_nico(
        self,
        *,
        chat_key: str,
        mensaje: str,
        history: Optional[List[Dict[str, Any]]] = None,
        catalogo: Optional[List[Dict[str, Any]]] = None,
        mode: str = "cliente",
    ) -> Dict[str, Any]:
        """
        Ejecuta el flujo completo de 5 pasos en cada turno del cliente:
          1. Carga el Manual Dinamico del rubro activo (Modulo 1).
          2. Perfila conducta DISC + emocion + Neuronas Espejo (Modulo 3).
          3. Consulta inventario inteligente con sustitucion automatica + ancla (Modulo 4).
          4. Calcula argumentos de valor verificables en COP (Modulo 4).
          5. Ensambla el bloque tactico de Neuroventas + Servicio al Cliente (Modulo 2).
        """
        active_profile = self.get_active_profile()

        # En modo socio directo con Diego, solo entregamos contexto del negocio activo sin activar cierre agresivo sobre Diego
        if mode == "socio":
            manual_block = ""
            if active_profile:
                manual_block = (
                    f"NEGOCIO / RUBRO ACTIVO CONFIGURADO EN NICO BRAIN: {active_profile['business_name']} ({active_profile['rubro']}).\n"
                    f"RESUMEN DEL MANUAL ACTIVO:\n{active_profile['system_prompt_maestro'][:900]}"
                )
            return {
                "active_profile": active_profile,
                "disc_profile": None,
                "inventory_intel": None,
                "value_args": None,
                "prompt_block": manual_block,
            }

        # Paso 1 & 2: Perfilamiento DISC en tiempo real + Neuronas Espejo
        disc = self.perfilar_y_guardar_cliente(chat_key, historial_chat=history, texto_actual=mensaje)

        # Paso 3: Inventario inteligente (disponibles + sustitutos si hay agotados + ancla premium)
        inv = consultar_inventario_inteligente(mensaje, catalogo or [])

        # Paso 4: Argumentos de valor COP para el producto principal encontrado o sustituto
        target_prod = (inv["encontrados"][0] if inv["encontrados"] else (inv["sustitutos"][0] if inv["sustitutos"] else None))
        val_args = calcular_argumento_valor(target_prod, catalogo=catalogo, ancla=inv.get("ancla_premium")) if target_prod else None

        # Paso 5: Construccion del bloque tactico compacto de Neuroventas + Servicio + Rubro
        sections: List[str] = []

        if active_profile:
            m_data = active_profile.get("manual") or {}
            sections.append(
                f"=== MÓDULO 1 · MANUAL MAESTRO DEL RUBRO ACTIVO ({active_profile['business_name']} // {active_profile['rubro']}) ===\n"
                f"{active_profile['system_prompt_maestro']}"
            )
            jerga = m_data.get("jerga_tecnica") or []
            if isinstance(jerga, list) and jerga:
                sections.append("JERGA Y ESTÁNDARES DEL RUBRO: " + ", ".join(str(x) for x in jerga[:10]))
            dolores = m_data.get("dolores_vs_soluciones") or []
            if isinstance(dolores, list) and dolores:
                d_lines = [
                    f"- Dolor: {d.get('dolor', '')} -> Costo de no actuar: {d.get('costo_de_no_actuar', '')} -> Alivio: {d.get('solucion_inmediata', '')}"
                    for d in dolores[:3] if isinstance(d, dict)
                ]
                if d_lines:
                    sections.append("MAPA DOLOR VS SOLUCIÓN DEL RUBRO:\n" + "\n".join(d_lines))
            serv = str(m_data.get("protocolo_servicio_cliente") or m_data.get("politicas_servicio") or "").strip()
            if serv:
                sections.append(f"PROTOCOLO DE SERVICIO AL CLIENTE Y GARANTÍA: {serv}")

        esp = disc["espejo"]
        sections.append(
            "=== MÓDULO 2 Y 3 · MOTOR NEUROPSICOLÓGICO + PERFIL DISC DETECTADO EN VIVO ===\n"
            f"- PERFIL CONDUCTUAL: {disc['disc_nombre']} (confianza {int(disc['confianza']*100)}%) | ESTADO EMOCIONAL: {disc['estado_emocional'].upper()}\n"
            f"- ESTRATEGIA DE CIERRE OBLIGATORIA PARA ESTE CLIENTE: {disc['estrategia_cierre']}\n"
            f"- GATILLO NEUROPSICOLÓGICO PRIORITARIO: {disc['gatillo_principal']}\n"
            f"- NEURONAS ESPEJO (RAPPORT): el cliente escribe {esp['longitud']}, con tono {esp['tono']} y nivel técnico {esp['nivel_tecnico']}. "
            "Iguala su ritmo y vocabulario.\n"
            "- REGLAS DE NEUROVENTAS Y ATENCIÓN:\n"
            "  1. CEREBRO REPTILIANO PRIMERO: reduce miedo, fricción o incertidumbre antes de dar fichas técnicas.\n"
            "  2. LEY DEL ESQUIMAL: vende el alivio, el ahorro de tiempo, la tranquilidad o el estatus, nunca un objeto frío.\n"
            "  3. AVERSIÓN A LA PÉRDIDA + ANCLAJE: contrasta el valor real contra el costo de comprar mal o esperar de más.\n"
            "  4. SERVICIO AL CLIENTE IMPECABLE: si detectas frustración, queja o duda de garantía, valida primero con empatía táctica y da solución clara de inmediato."
        )

        # Inyectar hallazgos de Skills (Inventario Inteligente + Argumento de Valor)
        skill_lines: List[str] = []
        if inv.get("encontrados"):
            e_str = "; ".join(f"{p['nombre']} ({_fmt_cop(p['precio'])}, stock {p['stock']})" for p in inv["encontrados"])
            skill_lines.append(f"- COINCIDENCIAS EN STOCK: {e_str}")
        if inv.get("agotados_consultados"):
            ag_str = ", ".join(p["nombre"] for p in inv["agotados_consultados"])
            skill_lines.append(f"- ALERTA AGOTADO CONSULTADO: {ag_str} está en stock 0. NO lo vendas; pivota de inmediato a un sustituto disponible.")
        if inv.get("sustitutos"):
            su_str = "; ".join(f"{p['nombre']} ({_fmt_cop(p['precio'])}, stock {p['stock']})" for p in inv["sustitutos"])
            skill_lines.append(f"- SUSTITUTOS RENTABLES DISPONIBLES: {su_str}")
        if inv.get("ancla_premium"):
            ap = inv["ancla_premium"]
            skill_lines.append(f"- ANCLA PREMIUM (EFECTO ANCLAJE): {ap['nombre']} a {_fmt_cop(ap['precio'])}")
        if val_args and val_args.get("ok"):
            skill_lines.append(f"- MUNICIÓN DE VALOR ({val_args['nombre']}): " + " | ".join(val_args.get("argumentos") or []))
            skill_lines.append(f"- CONTROL DE ESCASEZ: {val_args['nota_escasez']}")

        if skill_lines:
            sections.append("=== MÓDULO 4 · SKILLS DE INVENTARIO INTELIGENTE Y VALOR (COP) ===\n" + "\n".join(skill_lines))

        return {
            "active_profile": active_profile,
            "disc_profile": disc,
            "inventory_intel": inv,
            "value_args": val_args,
            "prompt_block": "\n\n".join(sections),
        }
