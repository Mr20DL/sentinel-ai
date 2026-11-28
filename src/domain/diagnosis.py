import math
import re
from dataclasses import dataclass

from src.domain.state import AnomalyAnalysisOutput, RootCauseReport, TelemetryEvent

_CRITICAL_LEVELS = {"ERROR", "CRITICAL", "FATAL"}


class DiagnosisError(RuntimeError):
    """Base class for controlled diagnosis failures."""

    reason_code = "diagnosis_error"


class DiagnosisTimeoutError(DiagnosisError):
    reason_code = "timeout"


class DiagnosisProviderError(DiagnosisError):
    reason_code = "provider_unavailable"


class StructuredDiagnosisError(DiagnosisError):
    reason_code = "invalid_structure"


class SemanticDiagnosisError(DiagnosisError):
    reason_code = "invalid_semantics"


@dataclass(frozen=True)
class SemanticValidationResult:
    valid: bool
    errors: tuple[str, ...]


def _safe_finite_metric(value: float | int | str | None) -> float | None:
    # Normaliza una métrica a float y descarta valores ausentes, no numéricos,
    # infinitos o negativos para evitar que participen en las reglas semánticas.
 
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0.0:
        return None
    return number


def _expected_severity(is_anomaly: bool, score: float) -> str:

    # Mecanismo 2: determinación de severidad esperada.
    # Establece una referencia determinista para contrastar la severidad
    # que devuelve el LLM con el score de anomalía.
    #
    # Umbrales implementados:
    # - score >= 0.85: critical.
    # - score >= 0.60: major.
    # - Anomalía con score inferior: minor.
    # - Evento normal: ok.
    #
    # Esta regla permite detectar inconsistencias, pero no demuestra
    # que la causa raíz descrita por el LLM sea verdadera.

    if score >= 0.85:
        return "critical"
    if score >= 0.60:
        return "major"
    if is_anomaly:
        return "minor"
    return "ok"


def _metric_citation_errors(
    event: TelemetryEvent,
    report: RootCauseReport,
) -> tuple[str, ...]:
    # Comprueba afirmaciones explícitas sobre CPU y error rate en el diagnóstico.
    # Detecta métricas no disponibles (evidencia insuficiente) y valores citados
    # que difieren de la telemetría. Es una comprobación textual acotada, no una
    # comprensión general del significado ni una prueba de causalidad.
 
    text = " ".join(
        (
            report.root_cause,
            report.recommended_action,
            *report.runbook_steps,
        )
    ).lower()
    errors: list[str] = []

    if "cpu" in text:
        actual_cpu = _safe_finite_metric(event.metrics.cpu)
        if actual_cpu is None:
            errors.append(
                "report asserts CPU but telemetry is unavailable (insufficient evidence)"
            )
        else:
            match = re.search(r"cpu[^0-9]{0,20}(\d+(?:\.\d+)?)", text)
            if match:
                cited_cpu = float(match.group(1))
                if abs(cited_cpu - actual_cpu) > 0.01:
                    errors.append("report cites a CPU value inconsistent with telemetry")

    if "error rate" in text or "error_rate" in text:
        actual_error_rate = _safe_finite_metric(event.metrics.error_rate)
        if actual_error_rate is None:
            errors.append(
                "report asserts error_rate but telemetry is unavailable (insufficient evidence)"
            )
        else:
            match = re.search(
                r"(?:error\s*rate|error_rate)[^0-9]{0,20}"
                r"(\d+(?:\.\d+)?)",
                text,
            )
            if match:
                cited_error_rate = float(match.group(1))
                if abs(cited_error_rate - actual_error_rate) > 0.01:
                    errors.append("report cites an error_rate value inconsistent with telemetry")

    return tuple(errors)


def validate_diagnosis_semantics(
    event: TelemetryEvent,
    analysis: AnomalyAnalysisOutput,
    report: RootCauseReport,
) -> SemanticValidationResult:
    """Check severity consistency and unsupported or inconsistent metric citations."""
    # Mecanismo 2: validación semántica determinista.
    # Comprueba coherencia entre anomalía, score, severidad, nivel de log y
    # umbrales de métricas. No demuestra que la causa raíz propuesta sea cierta.
 
    errors: list[str] = []
    # Consistencia básica entre la clasificación de anomalía y la severidad.
    if analysis.is_anomaly and report.severity == "ok":
        errors.append("anomaly is incompatible with ok severity")
    if not analysis.is_anomaly and (analysis.anomaly_score >= 0.60 or report.severity != "ok"):
        errors.append("normal event has anomaly evidence or non-ok severity")

    expected_severity = _expected_severity(
        analysis.is_anomaly,
        analysis.anomaly_score,
    )
    if report.severity != expected_severity:
        errors.append(
            f"report severity '{report.severity}' contradicts score "
            f"{analysis.anomaly_score:.2f}; expected '{expected_severity}'"
        )

    # Los logs de nivel crítico tienen prioridad sobre la severidad sugerida.
    if event.log_level.upper() in _CRITICAL_LEVELS:
        if report.severity != "critical":
            errors.append("critical log level is incompatible with report severity")

    # Reglas adicionales sobre telemetría: CPU >= 90 exige critical; error
    # rate >= 0.40 exige major, salvo que un disparador superior exija critical.
    cpu = _safe_finite_metric(event.metrics.cpu)
    if cpu is not None and cpu >= 90.0:
        if report.severity != "critical":
            errors.append("CPU above 90% is incompatible with report severity")

    error_rate = _safe_finite_metric(event.metrics.error_rate)
    if error_rate is not None and error_rate >= 0.40:
        higher_trigger = event.log_level.upper() in _CRITICAL_LEVELS or (
            cpu is not None and cpu >= 90.0
        )
        if not higher_trigger and report.severity != "major":
            errors.append("error rate at or above 0.40 is incompatible with report severity")

    errors.extend(_metric_citation_errors(event, report))

    return SemanticValidationResult(valid=not errors, errors=tuple(errors))


def build_normal_report() -> RootCauseReport:
    """Return the structured report used when the event is not an anomaly."""
    # Genera el contrato de salida para un evento clasificado como normal,
    # sin invocar un diagnóstico LLM.
    return RootCauseReport(
        root_cause="Normal activity",
        severity="ok",
        recommended_action="No action required.",
        runbook_steps=[],
    )


def build_heuristic_report(
    event: TelemetryEvent,
    analysis: AnomalyAnalysisOutput | None,
) -> RootCauseReport:
    """Build a deterministic fallback diagnosis when no LLM is available."""
    # Mecanismo 4: fallback heurístico.
    # Construye un RootCauseReport determinista cuando el LLM no está disponible
    # o el flujo superior decide recuperarse de un diagnóstico rechazado. Usa
    # señales del análisis existente; no genera una nueva respuesta con un LLM.

    reasoning = analysis.reasoning if analysis else ""
    if "CPU" in reasoning:
        root_cause = f"CPU saturation detected in {event.service_name}"
    elif "Error rate" in reasoning:
        root_cause = f"Elevated error rate detected in {event.service_name}"
    else:
        root_cause = f"Critical log level detected in {event.service_name}"

    return RootCauseReport(
        root_cause=root_cause,
        severity=analysis.severity if analysis else "critical",
        recommended_action="Restart application connection pool and monitor latency.",
        runbook_steps=[
            "1. Confirm incident in downstream dependency (payment gateway).",
            f"2. Restart the connection pool of '{event.service_name}'.",
            "3. Monitor latency and error_rate for 15 minutes.",
            "4. Escalate to on-call SRE if anomalies persist.",
        ],
    )
