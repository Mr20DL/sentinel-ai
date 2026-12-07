import json
from typing import Literal

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import SecretStr, ValidationError

from src.domain.diagnosis import (
    DiagnosisProviderError,
    DiagnosisTimeoutError,
    SemanticDiagnosisError,
    StructuredDiagnosisError,
    validate_diagnosis_semantics,
)
from src.domain.state import AnomalyAnalysisOutput, RootCauseReport, TelemetryEvent
from src.ports.diagnosis import DiagnosisPort

# Métodos de Structured Output admitidos por la integración con LangChain.
# La compatibilidad efectiva depende del proveedor y debe verificarse por separado.

StructuredMethod = Literal["function_calling", "json_mode", "json_schema"]

# Contrato de instrucciones para el LLM: limita la respuesta a la evidencia
# proporcionada y solicita los campos que componen RootCauseReport.
# Este prompt orienta al modelo, pero no sustituye las validaciones posteriores.
_SYSTEM_PROMPT = (
    "You are SentinelAI, an autonomous incident diagnostician. "
    "Use only the telemetry payload and historical context provided. "
    "Return only the structured response requested by the schema, without markdown fences "
    "or extra text. The JSON object must include root_cause, severity, recommended_action "
    "and runbook_steps. The severity must be one of critical, major, minor or ok. "
    "Provide a root cause, a recommended action and a concise ordered runbook. "
    "Do not invent credentials or external facts."
)


def _build_prompt(
    # Construye el contexto de diagnóstico con el evento, el análisis de anomalía
    # y el contexto histórico. Si existe correction, incorpora feedback del
    # intento anterior para guiar una nueva generación.
    event: TelemetryEvent,
    analysis: AnomalyAnalysisOutput,
    historical_context: list[str],
    correction: str | None = None,
) -> str:
    payload = {
        "event": {
            "id": event.id,
            "service_name": event.service_name,
            "environment": event.environment,
            "timestamp": event.timestamp.isoformat(),
            "log_level": event.log_level,
            "message": event.message,
            "metrics": event.metrics.model_dump(exclude_none=True),
        },
        "analysis": analysis.model_dump(),
        "historical_context": historical_context,
    }
    prompt = _SYSTEM_PROMPT
    if correction:
        prompt = f"{prompt}\n{correction}"
    return f"{prompt}\nPayload:\n{json.dumps(payload, ensure_ascii=False)}"


def _structural_retry_guidance(exc: Exception) -> str:

    # Mecanismo 3: feedback correctivo para errores estructurales.
    # Resume ubicaciones y tipos de error de Pydantic, sin reenviar los valores
    # de entrada ni reproducir la respuesta rechazada del modelo.
 
    issues = []
    if isinstance(exc, ValidationError):
        issues = [
            f"{'.'.join(str(part) for part in issue['loc']) or '<root>'} ({issue['type']})"
            for issue in exc.errors(
                include_input=False,
                include_context=False,
                include_url=False,
            )[:8]
        ]
    issue_summary = "; ".join(issues) or "structured response rejected by the parser"
    return (
        "The previous response failed structural validation. "
        f"Rejected fields or issues: {issue_summary}. "
        "Corrective instructions: return only a RootCauseReport object with string fields "
        "root_cause and recommended_action, severity set to critical, major, minor or ok, "
        "and runbook_steps as an array of strings. Do not repeat the rejected response."
    )


class LangChainDiagnoser:
    """Generate a validated RootCauseReport with a LangChain chat model."""

    def __init__(
        self,
        model: BaseChatModel,
        structured_method: StructuredMethod = "function_calling",
    ):
        # Configura Structured Output en LangChain usando RootCauseReport como
        # esquema de salida. El método seleccionado define cómo se solicita
        # la estructura al proveedor; no elimina la validación local posterior.
        self._structured_model = model.with_structured_output(
            RootCauseReport, method=structured_method
        )

    def generate(
        self,
        event: TelemetryEvent,
        analysis: AnomalyAnalysisOutput,
        historical_context: list[str],
    ) -> RootCauseReport:
        # Se permiten como máximo dos invocaciones: una generación inicial y
        # un único reintento correctivo. Así se evita un ciclo ilimitado.
        correction: str | None = None
        for attempt in range(2):
            prompt = _build_prompt(event, analysis, historical_context, correction)
            try:
                result = self._structured_model.invoke(prompt)
                if isinstance(result, RootCauseReport):
                    report = result
                else:
                    # Mecanismo 1: validación estructural.
                    # Convierte el resultado del LLM en RootCauseReport y
                    # comprueba que cumpla el contrato definido por Pydantic.
                    report = RootCauseReport.model_validate(result)

                    # Casos que provocan el rechazo:
                    # - Falta un campo obligatorio, como root_cause.
                    # - recommended_action tiene un tipo incorrecto.
                    # - severity contiene un valor no permitido, como "fatal".
                    #
                    # Si todos los campos cumplen el esquema, la respuesta
                    # queda validada estructuralmente.
                    #
                    # Importante: esto no garantiza que el diagnóstico sea
                    # coherente con la telemetría; esa comprobación es semántica.

            except (StructuredDiagnosisError, ValidationError) as exc:
                if attempt == 0:
                    correction = _structural_retry_guidance(exc)
                    continue
                raise StructuredDiagnosisError(
                    "response remained structurally invalid after retry"
                ) from exc
            except (TimeoutError, httpx.TimeoutException) as exc:
                if attempt == 0:
                    correction = (
                        "The previous generation attempt timed out. Make one fresh attempt "
                        "using the same schema and provided evidence."
                    )
                    continue
                raise DiagnosisTimeoutError("LLM request timed out") from exc
            except Exception as exc:
                raise DiagnosisProviderError(
                    f"LLM provider unavailable: {type(exc).__name__}"
                ) from exc

            # Mecanismo 2: validación semántica.
            # La respuesta ya cumple el esquema; ahora se contrasta su severidad
            # y las métricas citadas con el análisis y la telemetría disponibles.

            semantic = validate_diagnosis_semantics(event, analysis, report)
            if semantic.valid:
                # Solo se devuelve el diagnóstico cuando supera ambas capas:
                # validación estructural y validación semántica.
                return report
            if attempt == 0:
                correction = (
                    "The previous response passed structural validation but failed semantic "
                    f"checks: {'; '.join(semantic.errors)}. Correct those checks using only "
                    "the provided telemetry. Corrective instructions: do not assert "
                    "unavailable metrics or invent unsupported values."
                )
                continue
            raise SemanticDiagnosisError("diagnosis remained semantically invalid after retry")

        raise StructuredDiagnosisError("response remained invalid after retry")


def build_openai_diagnoser(
    *,
    model: str,
    api_key: str,
    base_url: str | None = None,
    structured_method: StructuredMethod = "function_calling",
    timeout: float = 30.0,
    max_retries: int = 0,
) -> DiagnosisPort:
    from langchain_openai import ChatOpenAI

    chat_model = ChatOpenAI(
        model=model,
        api_key=SecretStr(api_key),
        base_url=base_url,
        temperature=0.0,
        timeout=timeout,
        max_retries=max_retries,
    )
    return LangChainDiagnoser(chat_model, structured_method=structured_method)
