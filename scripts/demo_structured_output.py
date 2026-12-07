import json
import sys
from pathlib import Path

from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.adapters.langchain_diagnoser import LangChainDiagnoser
from src.domain.diagnosis import validate_diagnosis_semantics
from src.domain.nodes import create_response_node
from src.domain.state import AnomalyAnalysisOutput, RootCauseReport, TelemetryEvent


def _observe_response(
    result: RootCauseReport | dict,
    event: TelemetryEvent,
    analysis: AnomalyAnalysisOutput,
) -> dict[str, bool | str]:
    # Observa por separado las dos capas de validación para mostrar en consola
    # si una respuesta simulada cumple el contrato y si es coherente con datos.

    try:
        report = RootCauseReport.model_validate(result)
    except ValidationError as exc:
        issues = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or '<root>'} ({error['type']})"
            for error in exc.errors(
                include_input=False,
                include_context=False,
                include_url=False,
            )
        )
        return {
            "structural_valid": False,
            "semantic_valid": False,
            "reason": f"Structural validation rejected: {issues}",
        }

    semantic = validate_diagnosis_semantics(event, analysis, report)
    return {
        "structural_valid": True,
        "semantic_valid": semantic.valid,
        "reason": "; ".join(semantic.errors),
    }

# Modelo simulado que entrega respuestas predeterminadas y cuenta invocaciones.
class FakeStructuredModel:
    def __init__(
        self,
        results: list[RootCauseReport | dict],
        event: TelemetryEvent,
        analysis: AnomalyAnalysisOutput,
    ) -> None:
        self.results = results
        self.event = event
        self.analysis = analysis
        self.calls = 0
        self.observations: list[dict[str, bool | str]] = []

    def invoke(self, prompt: str) -> RootCauseReport | dict:
        del prompt
        result = self.results[min(self.calls, len(self.results) - 1)]
        self.calls += 1
        self.observations.append(
            _observe_response(result, self.event, self.analysis)
        )
        return result

# Adaptador simulado que reproduce la interfaz usada por LangChain.
class FakeChatModel:
    def __init__(
        self,
        results: list[RootCauseReport | dict],
        event: TelemetryEvent,
        analysis: AnomalyAnalysisOutput,
    ) -> None:
        self.structured = FakeStructuredModel(results, event, analysis)

    def with_structured_output(self, schema, method=None):
        return self.structured


def event() -> TelemetryEvent:
    return TelemetryEvent(
        id=99001,
        service_name="payment-service",
        environment="production",
        timestamp="2026-12-07T12:00:00Z",
        log_level="CRITICAL",
        message="Payment gateway connection failed",
        metrics={"cpu": 95.5, "error_rate": 0.45},
    )


def analysis() -> AnomalyAnalysisOutput:
    return AnomalyAnalysisOutput(
        is_anomaly=True,
        anomaly_score=0.90,
        severity="critical",
        reasoning="Critical log level and high CPU.",
    )


def valid_report() -> RootCauseReport:
    return RootCauseReport(
        root_cause="Critical connection failure to payment gateway",
        severity="critical",
        recommended_action="Restart the connection pool.",
        runbook_steps=["1. Check gateway health.", "2. Restart the pool."],
    )


def contradictory_report() -> RootCauseReport:
    return RootCauseReport(
        root_cause="Payment processing has returned to normal",
        severity="ok",
        recommended_action="No action required.",
        runbook_steps=[],
    )


def run_scenario(name: str, results: list[RootCauseReport | dict]) -> None:

    # Demostración offline de Structured Output.
    # Se inyectan respuestas simuladas para comprobar el comportamiento
    # de los componentes reales sin consumir una API externa.
    #
    # Los escenarios permiten observar:
    # - Aceptación de una respuesta válida.
    # - Rechazo estructural y activación del fallback.
    # - Rechazo semántico y activación del fallback.
    # - Recuperación mediante un segundo intento válido.
    # - Fallo combinado de validación estructural y semántica.

    current_event = event()
    current_analysis = analysis()
    chat_model = FakeChatModel(results, current_event, current_analysis)
    diagnoser = LangChainDiagnoser(chat_model)
    response = create_response_node(diagnoser=diagnoser)(
        {
            "raw_event": current_event,
            "is_anomaly": True,
            "anomaly_output": current_analysis,
            "historical_context": [],
        }
    )
    report = response["diagnosis"]
    fallback = "fallback" in response["audit_logs"][0].lower()

    print(f"Escenario: {name}")
    for index, observation in enumerate(chat_model.structured.observations, start=1):
        print(f"  Intento {index}:")
        print(f"    Validación estructural: {observation['structural_valid']}")
        semantic = (
            observation["semantic_valid"]
            if observation["structural_valid"]
            else "no ejecutada"
        )
        print(f"    Validación semántica: {semantic}")
        reason = observation["reason"] or "ninguno"
        print(f"    Motivo del rechazo: {reason}")
    print(f"  Invocaciones del diagnoser: {chat_model.structured.calls}")
    print(f"  Resultado final: {json.dumps(report.model_dump(), ensure_ascii=False)}")
    print(f"  Fallback heurístico: {'sí' if fallback else 'no'}")
    print()


def main() -> None:
    print("Demostración offline de Structured Output (sin APIs externas)\n")

    run_scenario("respuesta válida", [valid_report()])
    run_scenario(
        "respuesta estructuralmente inválida",
        [{"root_cause": "Missing required fields"}, {"severity": "invalid"}],
    )
    run_scenario(
        "respuesta semánticamente contradictoria",
        [contradictory_report(), contradictory_report()],
    )
    run_scenario(
        "primer intento inválido y segundo válido",
        [{"root_cause": "Missing required fields"}, valid_report()],
    )
    run_scenario(
        "dos intentos inválidos y fallback",
        [{"severity": "invalid"}, contradictory_report()],
    )


if __name__ == "__main__":
    main()
