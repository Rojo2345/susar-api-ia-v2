"""Notificaciones operativas SUSAR mediante SendGrid Mail Send v3.

No se importan ni almacenan API keys en el código. El envío es opcional,
limita alertas repetitivas y NUNCA modifica el resultado de /susar.
"""

from __future__ import annotations

import hashlib
from contextlib import closing
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

logger = logging.getLogger("susar_api")
_CONFIG_WARNING_SHOWN = False
SENDGRID_URL = "https://api.sendgrid.com/v3/mail/send"
SUSAR_EMAIL_ALERTS_VERSION = "2026-12-29-sendgrid-limitado-v10"


def _enabled(value: Optional[str]) -> bool:
    return str(value or "").strip().lower() in {"1", "yes", "true", "on"}


def _safe_detail(value: object) -> str:
    """Sólo errores técnicos resumidos; eliminar secretos y datos identificables.

    No se adjuntan documentos, OCR, nombres de pacientes ni trazas completas.
    La sanitización es defensiva, no una garantía para texto arbitrario. Por eso
    recomendamos no pasar contenido de PDF como `reason`.
    """
    s = str(value or "").replace("\r", " ").replace("\n", " ")[:450]
    s = re.sub(r"SG\.[A-Za-z0-9_\-]{12,}", "[REDACTED-KEY]", s, flags=re.I)
    s = re.sub(r"\b(?:sk|sk-proj)-[A-Za-z0-9_\-]{12,}\b", "[REDACTED-KEY]", s, flags=re.I)
    s = re.sub(r"(?i)Bearer\s+[A-Za-z0-9._\-]{12,}", "Bearer [REDACTED]", s)
    s = re.sub(r"(?i)(api[_ -]?key|password|token|secret)\s*[:=]\s*\S+", r"\1=[REDACTED]", s)
    s = re.sub(r"[A-Za-z]:\\[^\s]+", "[REDACTED-PATH]", s)
    s = re.sub(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", "[REDACTED-EMAIL]", s)
    s = re.sub(r"\b20\d{2}-\d{4,9}\(\d{1,4}\)", "[REDACTED-ID]", s)
    return s[:350]


def _sqlite_file() -> Path:
    # Una ubicación compartida por procesos del mismo host, configurable en prod.
    return Path(os.getenv("SUSAR_ALERT_DB_PATH") or
                os.path.join(tempfile.gettempdir(), "susar_sendgrid_alerts.sqlite3"))


def _reserve(signature: str, now: float, cooldown: int) -> bool:
    if cooldown <= 0:
        return True
    path = _sqlite_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path), timeout=5)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS alert_cooldown (signature TEXT PRIMARY KEY, sent_at REAL NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        entry = db.execute("SELECT sent_at FROM alert_cooldown WHERE signature = ?", (signature,)).fetchone()
        if entry and now - float(entry[0]) < cooldown:
            db.commit()
            return False
        db.execute("INSERT INTO alert_cooldown(signature, sent_at) VALUES(?, ?) "
                   "ON CONFLICT(signature) DO UPDATE SET sent_at=excluded.sent_at", (signature, now))
        db.commit()
    return True


def _unreserve(signature: str, now: float, cooldown: int) -> None:
    if cooldown <= 0:
        return
    try:
        with closing(sqlite3.connect(str(_sqlite_file()), timeout=5)) as db, db:
            db.execute("DELETE FROM alert_cooldown WHERE signature=? AND sent_at=?", (signature, now))
    except (OSError, sqlite3.Error):
        # El error primario se conserva; fallar la limpieza no debe fallar la API.
        pass


def alert_susar_incident(*, category: str, stage: str, execution_id: str,
                         provider: str = "openai", detail: str = "",
                         exception_class: str = "", http_status: Optional[int] = None) -> bool:
    """Enviar una alerta, devolviendo bool sin propagación de errores.

    Envío opt-in: SUSAR_ALERTS_ENABLED=1. Nunca incluir PDF, OCR o JSON clínico.
    Para NO_CREDITS, agrupa por entorno y proveedor (sin importar etapa,
    excepción o PDF), y usa por defecto una ventana de 24 horas.
    Otros errores se agrupan por su firma durante 1 hora por defecto.
    """
    if not _enabled(os.getenv("SUSAR_ALERTS_ENABLED")):
        return False

    api_key = (os.getenv("SENDGRID_API_KEY") or "").strip()
    from_email = (os.getenv("SUSAR_ALERT_FROM") or "").strip()
    recipients = list(dict.fromkeys(
        a.strip() for a in (os.getenv("SUSAR_ALERT_TO") or "").split(",") if a.strip()
    ))
    if not api_key or not from_email or not recipients:
        global _CONFIG_WARNING_SHOWN
        if not _CONFIG_WARNING_SHOWN:
            logger.warning("ALERTA SENDGRID sin enviar: configurar SENDGRID_API_KEY, SUSAR_ALERT_FROM y SUSAR_ALERT_TO")
            _CONFIG_WARNING_SHOWN = True
        return False

    environment = re.sub(r"[^a-zA-Z0-9_.-]", "_",
                         os.getenv("SUSAR_ENV") or os.getenv("ENV") or "unspecified")[:50]
    provider = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(provider))[:60]
    execution_id = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(execution_id))[:60]
    category = re.sub(r"[^A-Z0-9_]+", "_", str(category).upper())[:50] or "ERROR"
    stage = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(stage))[:60]
    exception_class = re.sub(r"[^a-zA-Z0-9_.]+", "", str(exception_class))[:60]
    # Una cuenta sin saldo suele generar el mismo error en cada PDF.
    # NO_CREDITS es UN solo incidente por proveedor y entorno, aunque
    # el fallo ocurra en llm_text, llm_image o llm_text_image.
    if category == "NO_CREDITS":
        incident_key = f"{environment}|{provider}|NO_CREDITS"
        cooldown_variable = "SUSAR_ALERT_NO_CREDITS_COOLDOWN_SECONDS"
        default_cooldown = 86400  # máximo una alerta cada 24 horas
    else:
        incident_key = f"{environment}|{provider}|{category}|{stage}|{exception_class}|{http_status or ''}"
        cooldown_variable = "SUSAR_ALERT_COOLDOWN_SECONDS"
        default_cooldown = 3600  # máximo una alerta por hora por firma
    signature = hashlib.sha256(incident_key.encode()).hexdigest()
    try:
        cooldown = max(0, int(os.getenv(cooldown_variable, str(default_cooldown))))
    except ValueError:
        cooldown = default_cooldown
    now = time.time()
    try:
        if not _reserve(signature, now, cooldown):
            logger.debug("ALERTA SENDGRID agrupada por cooldown | categoria=%s | etapa=%s", category, stage)
            return False
    except (OSError, sqlite3.Error) as exc:
        logger.warning("ALERTA SENDGRID: deduplicacion no disponible (%s); se intenta envio", type(exc).__name__)
        cooldown = 0

    safe_detail = _safe_detail(detail)
    body = (
        "Se detectó una incidencia en SUSAR.\n\n"
        f"Fecha UTC: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}\n"
        f"Entorno: {environment}\n"
        f"ID de ejecución: {execution_id}\n"
        f"Etapa: {stage}\n"
        f"Categoría: {category}\n"
        f"Proveedor: {provider}\n"
        f"Clase de excepción: {exception_class or 'No aplica'}\n"
        f"Estado HTTP del error: {http_status or 'No disponible'}\n"
        f"Detalle: {safe_detail or 'No disponible'}\n"
    )
    payload = {
        "personalizations": [{"to": [{"email": email} for email in recipients]}],
        "from": {"email": from_email},
        "subject": f"[SUSAR][{environment}] {category} ({provider})"[:150],
        "content": [{"type": "text/plain", "value": body}],
    }
    if _enabled(os.getenv("SUSAR_ALERT_SANDBOX")):
        payload["mail_settings"] = {"sandbox_mode": {"enable": True}}

    try:
        request = Request(
            SENDGRID_URL,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": f"Bearer {api_key}",
                     "Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=5) as response:
            status = response.status
        accepted = status == (200 if _enabled(os.getenv("SUSAR_ALERT_SANDBOX")) else 202)
        if not accepted:
            logger.warning("ALERTA SENDGRID no aceptada | codigo_http=%s", status)
            _unreserve(signature, now, cooldown)
            return False
        logger.info("ALERTA SENDGRID aceptada | categoria=%s | etapa=%s | id=%s", category, stage, execution_id)
        return True
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        status = getattr(exc, "code", None)
        logger.warning("ALERTA SENDGRID envio fallido | error=%s | http=%s", type(exc).__name__, status)
        _unreserve(signature, now, cooldown)
        return False
    except Exception as exc:  # No propagar fallos del servicio de correo.
        logger.warning("ALERTA SENDGRID envio fallido | error=%s", type(exc).__name__)
        _unreserve(signature, now, cooldown)
        return False
