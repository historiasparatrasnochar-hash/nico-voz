# -*- coding: utf-8 -*-
"""
NICO 5000 // Firewall Bancario Determinista (Zero Payment Hallucination Guard)
- Garantiza por codigo puro (no solo por prompt) que el bot JAMAS invente numeros de cuenta,
  bancos o billeteras inexistentes, sin importar cuanto insista o presione el cliente.
- Reutilizable tanto en el ERP local (app.py) como en el servidor nube 24/7 (Render).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple

KNOWN_ENTITIES: Dict[str, Tuple[str, ...]] = {
    "nequi": ("nequi",),
    "bancolombia": ("bancolombia", "ahorros bancolombia", "corriente bancolombia"),
    "daviplata": ("daviplata", "davi plata"),
    "davivienda": ("davivienda",),
    "bbva": ("bbva",),
    "banco de bogota": ("banco de bogota",),
    "banco de occidente": ("banco de occidente",),
    "banco popular": ("banco popular",),
    "av villas": ("av villas", "avvillas"),
    "nu": ("nubank", "nu colombia", "cuenta nu"),
    "lulo": ("lulo bank", "lulobank"),
    "dale": ("dale!",),
    "efecty": ("efecty",),
    "pse": ("pse",),
    "wompi": ("wompi",),
    "bold": ("bold",),
    "llave bre-b": ("bre-b", "breb"),
}

# Detecta secuencias numericas de cuenta/celular (8 a 16 digitos con guiones/espacios o separador "a"/"-")
_ACCOUNT_NUM_CANDIDATE_RE = re.compile(
    r"(?<![$\d])\b\d{2,4}(?:[\s\-\.aA]+\d{2,8}){1,4}\b|\b\d{8,16}\b"
)
# Detecta contexto monetario inmediato antes/despues (para NO confundir precios COP con cuentas)
_MONEY_AFTER_RE = re.compile(r"^\s*(?:cop|pesos|usd|dolares|mil)\b", re.I)
_MONEY_BEFORE_RE = re.compile(r"(?:\$|cop|pesos|total|vale|cuesta|precio|valor|envio|subtotal)\s*$", re.I)
# Detecta contexto de instruccion de pago/transferencia
_PAYMENT_OFFER_RE = re.compile(
    r"\b(transferencia|transfiere|transfiereme|consigna|consigname|consignacion|cuenta\s+de\s+ahorros|"
    r"cuenta\s+corriente|numero\s+de\s+cuenta|paga\s+(?:por|a|en)|pagar\s+(?:por|a|en)|"
    r"envia\s+a|manda(?:me)?\s+(?:la\s+)?plata|hagale\s+(?:pues\s+)?(?:la\s+)?transferencia|"
    r"datos\s+de\s+pago|llave)\b",
    re.I,
)
# Detecta negacion explicita cerca del banco ("no manejamos Bancolombia", "sin Bancolombia")
_NEGATION_BEFORE_RE = re.compile(
    r"\b(no\s+(?:manejamos|tenemos|usamos|recibimos|aceptamos|cuento\s+con|contamos\s+con|hay|existe)|"
    r"sin|tampoco|solo\s+(?:manejamos|recibimos|tenemos)|unicamente)\b[^.\n]{0,40}$",
    re.I,
)


def _norm(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower().strip()


def _digits_only(text: str) -> str:
    return re.sub(r"[^0-9]", "", str(text or ""))


def _active_accounts_clean(accounts: Optional[Sequence[Dict[str, Any]]]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for raw in (accounts or []):
        if not isinstance(raw, dict):
            continue
        if raw.get("activo") is False:
            continue
        banco = str(raw.get("banco") or "").strip()
        numero = str(raw.get("numero") or "").strip()
        if not banco or not numero:
            continue
        out.append({
            "banco": banco,
            "tipo": str(raw.get("tipo") or "Ahorros").strip(),
            "numero": numero,
            "digits": _digits_only(numero),
            "titular": str(raw.get("titular") or "").strip(),
            "documento": str(raw.get("documento") or "").strip(),
            "doc_digits": _digits_only(raw.get("documento") or ""),
        })
    return out


def format_verified_accounts_text(accounts: Optional[Sequence[Dict[str, Any]]]) -> str:
    """Devuelve texto limpio y exacto UNICAMENTE con las cuentas reales activas."""
    act = _active_accounts_clean(accounts)
    if not act:
        return ""
    lines = []
    for a in act:
        tit = f" a nombre de {a['titular']}" if a["titular"] else ""
        doc = f" (CC/NIT {a['documento']})" if a["documento"] else ""
        tipo = f" ({a['tipo']})" if a["tipo"] and a["banco"].lower() not in ("nequi", "daviplata") else ""
        lines.append(f"{a['banco']}{tipo}: {a['numero']}{tit}{doc}")
    return "; ".join(lines)


def build_strict_payment_prompt_rules(accounts: Optional[Sequence[Dict[str, Any]]]) -> str:
    """Bloque de reglas duras para el System Prompt sincronizado con la whitelist real."""
    act = _active_accounts_clean(accounts)
    if not act:
        return (
            "CANDADO FINANCIERO ABSOLUTO (CERO ALUCINACIONES BANCARIAS):\n"
            "- Actualmente NO hay cuentas bancarias configuradas en el sistema.\n"
            "- PROHIBIDO inventar números de cuenta, celulares, Nequi, Bancolombia o Daviplata.\n"
            "- Si el cliente pide datos para pagar, dile que en un momento un asesor le confirma la cuenta oficial y escribe [ESCALAR_HUMANO: solicitar cuenta oficial de pago]."
        )
    allowed_names = ", ".join(dict.fromkeys(a["banco"] for a in act))
    exact_list = "\n".join(
        f"  * {a['banco']} ({a['tipo']}): {a['numero']}"
        + (f" | Titular: {a['titular']}" if a["titular"] else "")
        + (f" | Doc: {a['documento']}" if a["documento"] else "")
        for a in act
    )
    return (
        "CANDADO FINANCIERO ABSOLUTO (CERO INVENCIÓN DE CUENTAS BANCARIAS):\n"
        f"- ÚNICOS medios de pago autorizados actualmente: {allowed_names}.\n"
        f"{exact_list}\n"
        "- PROHIBIDO mencionar, aceptar o inventar números de cuenta de cualquier otro banco (ej. Bancolombia, Daviplata, BBVA, Davivienda) si NO aparece arriba.\n"
        "- Si el cliente pide pagar por un banco que NO está arriba, dile con frescura y claridad que por ahora únicamente manejamos "
        f"{allowed_names} y entrégale SOLO el número exacto de arriba."
    )


def _extract_allowed_entities(act: List[Dict[str, str]]) -> set:
    allowed = set()
    for a in act:
        b_low = _norm(a["banco"])
        allowed.add(b_low)
        for canon, aliases in KNOWN_ENTITIES.items():
            if canon in b_low or any(al in b_low for al in aliases):
                allowed.add(canon)
    return allowed


def enforce_payment_guardrail(
    reply_text: str,
    accounts: Optional[Sequence[Dict[str, Any]]],
    *,
    user_text: str = "",
    persona_name: str = "Nicole",
) -> Tuple[str, bool, str]:
    """
    Firewall determinista post-LLM:
    1) Bloquea cualquier numero de cuenta/celular (8-16 digitos) que NO este en la whitelist activa.
    2) Bloquea cualquier ofrecimiento de banco/billetera no registrada (ej. Bancolombia cuando solo hay Nequi).
    Retorna: (texto_seguro, fue_bloqueado, motivo)
    """
    raw = str(reply_text or "").strip()
    if not raw:
        return raw, False, ""

    act = _active_accounts_clean(accounts)
    allowed_digits = {a["digits"] for a in act if len(a["digits"]) >= 6}
    allowed_doc_digits = {a["doc_digits"] for a in act if len(a["doc_digits"]) >= 6}
    allowed_entities = _extract_allowed_entities(act)

    # Extraer cualquier prefijo [EMO:...] para preservar prosodia en caso de reemplazo seguro
    m_emo = re.match(r"^(\[\s*EMO\s*:\s*[a-zA-Z_]+\s*\])\s*", raw, flags=re.I)
    emo_prefix = (m_emo.group(1) + " ") if m_emo else ""
    body_no_emo = raw[m_emo.end():] if m_emo else raw
    norm_body = _norm(body_no_emo)
    norm_user = _norm(user_text)

    # Detectar si estamos en un turno donde el cliente o el bot hablan de pagos / cuentas
    payment_ctx = bool(_PAYMENT_OFFER_RE.search(norm_body) or _PAYMENT_OFFER_RE.search(norm_user))
    for canon, aliases in KNOWN_ENTITIES.items():
        if any(re.search(r"\b" + re.escape(al) + r"\b", norm_body) for al in aliases):
            payment_ctx = True
            break

    reasons: List[str] = []

    # CHECK 1: Numeros de cuenta / celular no autorizados en la respuesta del bot
    if payment_ctx:
        for m in _ACCOUNT_NUM_CANDIDATE_RE.finditer(body_no_emo):
            token = m.group(0)
            digits = _digits_only(token)
            if len(digits) < 8 or len(digits) > 16:
                continue
            before = body_no_emo[max(0, m.start() - 25): m.start()]
            after = body_no_emo[m.end(): min(len(body_no_emo), m.end() + 20)]
            # Ignorar precios con $ o seguidos de COP/pesos si tienen separador de miles estandar
            if _MONEY_BEFORE_RE.search(before) and ("." in token or "," in token) and len(digits) <= 9:
                continue
            if _MONEY_AFTER_RE.search(after) and len(digits) <= 9:
                continue
            # Validar contra whitelist (acepta celular 10 digitos con/sin prefijo 57)
            in_whitelist = (
                digits in allowed_digits
                or digits in allowed_doc_digits
                or (digits.startswith("57") and digits[2:] in allowed_digits)
                or any(d.endswith(digits) or digits.endswith(d) for d in allowed_digits if len(d) >= 10)
            )
            if not in_whitelist:
                reasons.append(f"numero_cuenta_no_autorizado({token})")

    # CHECK 2: Mencion afirmativa de banco/billetera NO registrada en contexto de pago
    if payment_ctx:
        for canon, aliases in KNOWN_ENTITIES.items():
            if canon in allowed_entities:
                continue
            for al in aliases:
                for m_ent in re.finditer(r"\b" + re.escape(al) + r"\b", norm_body):
                    pre_ctx = norm_body[max(0, m_ent.start() - 55): m_ent.start()]
                    # Si el bot esta NEGANDO el banco ("no manejamos Bancolombia"), es correcto y se permite
                    if _NEGATION_BEFORE_RE.search(pre_ctx):
                        continue
                    reasons.append(f"banco_no_registrado({canon})")
                    break

    if not reasons:
        return raw, False, ""

    # Construir reemplazo seguro y 100% veridico con SOLO las cuentas reales activas
    reason_str = ", ".join(dict.fromkeys(reasons))
    if act:
        verified_str = format_verified_accounts_text(act)
        bancos_str = " y ".join(dict.fromkeys(a["banco"] for a in act))
        safe_msg = (
            f"{emo_prefix}Ey, te hablo claro para que no vayas a embolatar esa plata: "
            f"por ahora únicamente manejamos pago por {bancos_str}. "
            f"La única cuenta oficial habilitada es {verified_str}. "
            f"Apenas hagas la transferencia me pasás el comprobante y te despacho de una."
        )
    else:
        safe_msg = (
            f"{emo_prefix}Te hablo con total claridad para cuidar tu plata: "
            f"en este instante todavía no tengo un número de cuenta oficial habilitado en el sistema. "
            f"Dame un momento que un asesor te comparte el dato verificado para que transfieras seguro."
        )
    return safe_msg.strip(), True, reason_str
