
import os
import tempfile
import uuid
from typing import Any, Dict

from api_susar.api.utils.demo_ia import procesar_archivo_con_ia
from api_susar.api.utils.logger_config import setup_daily_logger
from api_susar.api.utils.email_alerts import alert_susar_incident

logger = setup_daily_logger()


def _clean_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return value


def _missing_fields(selected: Dict[str, Any]) -> list:
    fields = {
        "reporte": "Reporte",
        "id_reporte": "Id del reporte",
        "fecha_reporte": "Fecha del reporte",
        "pais": "País",
        "tipo": "Tipo",
    }
    return [label for key, label in fields.items() if not selected.get(key)]


def convertir_a_formato_api_original(resultado_demo: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    selected = resultado_demo.get("selected_result") or resultado_demo.get("heuristics") or {}
    tipo = _clean_value(selected.get("tipo"))
    if isinstance(tipo, str):
        tipo = tipo.upper()

    page_result = {
        "Reporte": _clean_value(selected.get("reporte")),
        "Id del reporte": _clean_value(selected.get("id_reporte")),
        "Fecha del reporte": _clean_value(selected.get("fecha_reporte")),
        "País": _clean_value(selected.get("pais")),
    }
    if tipo in {"INITIAL", "FOLLOWUP"}:
        page_result[tipo] = tipo
    return {"page_1": page_result}


def procesar_pdf_con_demo(file_storage, provider: str = "openai",
                          preprocess_only: bool = False,
                          debug_preprocess: bool = False) -> Dict[str, Any]:
    filename = os.path.basename(file_storage.filename or "archivo.pdf")
    execution_id = str(uuid.uuid4())[:8]
    if not filename.lower().endswith(".pdf"):
        raise ValueError("El archivo debe ser PDF.")

    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
        temp_path = tmp.name
        file_storage.save(temp_path)

    logger.info("[%s] Archivo recibido: %s", execution_id, filename)
    logger.info("Archivo temporal guardado en: %s", temp_path)

    try:
        resultado_demo = procesar_archivo_con_ia(
            input_path=temp_path,
            provider=provider,
            max_pages=3,
            dpi=200,
            result_view="best",
            preprocess_only=preprocess_only,
            debug_preprocess=debug_preprocess,
        )

        # Alertas de integridad: conservar los WARNING/ERROR y el JSON habitual.
        # No imprimir valores clínicos ni listas de campos corregidos.
        if resultado_demo.get("document_type"):
            logger.warning("[%s] DOCUMENTO NO CIOMS | archivo=%s | tipo=%s",
                           execution_id, filename, resultado_demo["document_type"])
        evidence_error = (resultado_demo.get("cioms_evidence") or {}).get("_error")
        if evidence_error:
            alert_susar_incident(category="CIOMS_EVIDENCE_ERROR", stage="validacion_documental",
                                 execution_id=execution_id, provider=provider,
                                 exception_class="CIOMSValidationError", detail=str(evidence_error))
            logger.warning("[%s] VALIDACION CIOMS NO DISPONIBLE | archivo=%s | error=%s",
                           execution_id, filename, evidence_error)

        # El proveedor puede fallar (429, créditos, timeout, 401, etc.) y aun así
        # devolver HTTP 200 gracias al fallback. Notificar igualmente.
        # Avisar también si una de tres llamadas falla, aunque las otras
        # devuelvan datos y el endpoint termine con HTTP 200.
        if resultado_demo.get("ai_error") and resultado_demo.get("ai_status") in {"failed", "partial"}:
            code = resultado_demo.get("ai_error_type") or "PROVIDER_ERROR"
            stage = resultado_demo.get("ai_error_stage") or "provider"
            model = resultado_demo.get("model_vision") or "no-disponible"
            safe_detail = f"modelo={model}; llamada={stage}; estado={resultado_demo.get('ai_status')}"
            alert_susar_incident(
                category=code, stage="proveedor_ia", execution_id=execution_id,
                provider=provider, detail=safe_detail,
                exception_class=resultado_demo.get("ai_error_class") or "ProviderError",
                http_status=resultado_demo.get("ai_error_http_status"),
            )

        logger.info("AI status: %s", resultado_demo.get("ai_status"))
        method = resultado_demo.get("selected_method") or "unknown"
        logger.info("Metodo seleccionado: %s", method)

        if resultado_demo.get("filled_from_heuristics"):
            logger.warning("[%s] CAMPOS COMPLETADOS POR HEURISTICAS | %s",
                           execution_id, resultado_demo["filled_from_heuristics"])

        # No registrar CAMPO CORREGIDO POR DOCUMENTO, EVIDENCIA CIOMS ni
        # listados auxiliares de 'corregidos'. Los WARNING/ERROR reales permanecen.
        logger.info("Resultado seleccionado: %s", resultado_demo.get("selected_result"))

        if resultado_demo.get("ai_error"):
            logger.warning("Problema con proveedor IA; se conservó el resultado disponible: %s",
                           resultado_demo["ai_error"])

        selected = resultado_demo.get("selected_result") or resultado_demo.get("heuristics") or {}
        missing = _missing_fields(selected)
        # El nombre del PDF no es la fuente de verdad: solo señalar diferencias.
        # Evita asociar un reporte al expediente equivocado sin alterar la salida.
        import re
        id_pattern = r"20\d{2}-\d{4,9}\(\d{1,4}\)"
        filename_match = re.search(id_pattern, filename)
        report_match = re.search(id_pattern, str(selected.get("id_reporte") or ""))
        if filename_match and report_match and filename_match.group() != report_match.group():
            logger.warning("[%s] ID PDF NO COINCIDE CON NOMBRE | archivo=%s | id_cioms=%s",
                           execution_id, filename, report_match.group())
        if (not resultado_demo.get("document_type")
                and "País" in missing
                and (resultado_demo.get("cioms_evidence") or {}).get("id_reporte")):
            logger.warning("[%s] CIOMS SIN PAIS EN RESULTADO | archivo=%s", execution_id, filename)
        fallback = method.startswith("heuristics_fallback")
        partial = bool(fallback or missing or resultado_demo.get("ai_status") == "partial"
                       or resultado_demo.get("document_type"))
        processing_status = "PARTIAL" if partial else "SUCCESS"

        logger.info("[%s] FINAL STATUS=%s | method=%s | missing_fields=%s",
                    execution_id, processing_status, method, missing)

        if missing and os.getenv("SUSAR_ALERT_ON_INCOMPLETE", "0").lower() in {"1", "true", "yes", "on"}:
            alert_susar_incident(category="INCOMPLETE_RESULT", stage="resultado_final",
                                 execution_id=execution_id, provider=provider,
                                 detail="Campos faltantes: " + ", ".join(missing))
        if fallback:
            logger.warning("[%s] RESULTADO PARCIAL POR HEURISTICAS | campos_faltantes=%s | motivo=%s",
                           execution_id, missing, resultado_demo.get("ai_error"))
        elif missing:
            logger.warning("[%s] RESULTADO INCOMPLETO | campos_faltantes=%s",
                           execution_id, missing)
        elif resultado_demo.get("ai_status") == "partial":
            logger.warning("[%s] IA PARCIAL | metodo=%s | revisar alertas",
                           execution_id, method)
        else:
            logger.info("[%s] RESULTADO COMPLETO IA | metodo=%s", execution_id, method)

        logger.info("[%s] EXTRACCION FINAL | id=%s | fecha=%s | pais=%s | reporte=%s | tipo=%s",
                    execution_id, selected.get("id_reporte", ""),
                    selected.get("fecha_reporte", ""), selected.get("pais", ""),
                    selected.get("reporte", ""), selected.get("tipo", ""))

        response = convertir_a_formato_api_original(resultado_demo)
        if debug_preprocess:
            response["debug_pre_openai"] = {
                "ocr_status": resultado_demo.get("ocr_status"),
                "ocr_preview": resultado_demo.get("ocr_preview"),
                "heuristics": resultado_demo.get("heuristics"),
                "ai_status": resultado_demo.get("ai_status"),
                "ai_error": resultado_demo.get("ai_error"),
                "selected_method": resultado_demo.get("selected_method"),
            }

        logger.info("Respuesta API: %s", response)
        return response
    except Exception as exc:
        logger.exception("[%s] ERROR procesando archivo %s", execution_id, filename)
        alert_susar_incident(category="UNEXPECTED_EXCEPTION", stage="procesar_pdf_con_demo",
                             execution_id=execution_id, provider=provider,
                             detail="Excepcion inesperada; revisar logs por ID de ejecucion",
                             exception_class=type(exc).__name__)
        raise
    finally:
        try:
            os.remove(temp_path)
            logger.info("Archivo temporal eliminado: %s", temp_path)
        except OSError:
            logger.warning("No se pudo eliminar archivo temporal: %s", temp_path)
