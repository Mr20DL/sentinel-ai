import pytest

from src.adapters.langchain_diagnoser import LangChainDiagnoser, build_openai_diagnoser
from src.domain.diagnosis import (
    DiagnosisProviderError,
    DiagnosisTimeoutError,
    SemanticDiagnosisError,
    StructuredDiagnosisError,
    validate_diagnosis_semantics,
)
from src.domain.state import AnomalyAnalysisOutput, RootCauseReport, TelemetryEvent


class _FakeStructuredModel:
    def __init__(
        self,
        results: RootCauseReport | dict | list[RootCauseReport | dict | Exception],
    ) -> None:
        self.results = results if isinstance(results, list) else [results]
        self.prompt = ""
        self.prompts: list[str] = []
        self.calls = 0

    def invoke(self, prompt: str) -> RootCauseReport | dict:
        self.prompt = prompt
        self.prompts.append(prompt)
        index = min(self.calls, len(self.results) - 1)
        result = self.results[index]
        self.calls += 1
        if isinstance(result, Exception):
            raise result
        return result


class _FakeChatModel:
    def __init__(
        self,
        result: RootCauseReport | dict | list[RootCauseReport | dict | Exception],
    ) -> None:
        self.structured = _FakeStructuredModel(result)
        self.schema = None
        self.method = None

    def with_structured_output(self, schema, method=None):
        self.schema = schema
        self.method = method
        return self.structured


def _event(
    log_level: str = "CRITICAL",
    metrics: dict | None = None,
) -> TelemetryEvent:
    return TelemetryEvent(
        id=501,
        service_name="payment-service",
        environment="production",
        timestamp="2026-10-06T16:00:00Z",
        log_level=log_level,
        message="Connection failure to payment gateway API.",
        metrics=metrics or {"cpu": 95.5, "error_rate": 0.45},
    )


def _analysis() -> AnomalyAnalysisOutput:
    return AnomalyAnalysisOutput(
        is_anomaly=True,
        anomaly_score=0.9,
        severity="critical",
        reasoning="Log level 'CRITICAL' is critical/high severity.",
    )


def test_langchain_diagnoser_returns_pydantic_report():
    expected = RootCauseReport(
        root_cause="Payment gateway connection pool exhausted",
        severity="critical",
        recommended_action="Restart the connection pool.",
        runbook_steps=["1. Restart the connection pool."],
    )
    fake_model = _FakeChatModel(expected)
    diagnoser = LangChainDiagnoser(fake_model)

    result = diagnoser.generate(_event(), _analysis(), ["past incident"])

    assert result is expected
    assert fake_model.schema is RootCauseReport
    assert fake_model.method == "function_calling"
    assert "payment-service" in fake_model.structured.prompt
    assert "past incident" in fake_model.structured.prompt


def test_langchain_diagnoser_validates_dict_output():
    expected = RootCauseReport(
        root_cause="Payment gateway connection pool exhausted",
        severity="critical",
        recommended_action="Restart the connection pool.",
        runbook_steps=["1. Restart the connection pool."],
    )
    fake_model = _FakeChatModel(expected.model_dump())
    diagnoser = LangChainDiagnoser(fake_model)

    result = diagnoser.generate(_event(), _analysis(), [])

    assert result == expected


def test_langchain_diagnoser_passes_structured_method():
    expected = RootCauseReport(
        root_cause="Payment gateway connection pool exhausted",
        severity="critical",
        recommended_action="Restart the connection pool.",
        runbook_steps=["1. Restart the connection pool."],
    )
    fake_model = _FakeChatModel(expected)
    diagnoser = LangChainDiagnoser(fake_model, structured_method="json_mode")

    diagnoser.generate(_event(), _analysis(), [])

    assert fake_model.method == "json_mode"


@pytest.mark.parametrize("method", ["function_calling", "json_mode", "json_schema"])
def test_langchain_diagnoser_passes_all_structured_methods(method):
    expected = RootCauseReport(
        root_cause="Payment gateway connection pool exhausted",
        severity="critical",
        recommended_action="Restart the connection pool.",
        runbook_steps=["1. Restart the connection pool."],
    )
    fake_model = _FakeChatModel(expected)
    diagnoser = LangChainDiagnoser(fake_model, structured_method=method)

    diagnoser.generate(_event(), _analysis(), [])

    assert fake_model.method == method


def test_openai_diagnoser_defaults_http_retries_to_zero(monkeypatch):
    import langchain_openai

    options = {}

    def fake_chat_openai(**kwargs):
        options.update(kwargs)
        return _FakeChatModel(
            RootCauseReport(
                root_cause="Payment gateway connection failure",
                severity="critical",
                recommended_action="Inspect the gateway.",
                runbook_steps=[],
            )
        )

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", fake_chat_openai)

    diagnoser = build_openai_diagnoser(model="test-model", api_key="test-key")

    assert isinstance(diagnoser, LangChainDiagnoser)
    assert options["max_retries"] == 0


@pytest.mark.parametrize(
    "invalid_result",
    [
        {"severity": "critical", "recommended_action": "Restart.", "runbook_steps": []},
        {
            "root_cause": "Pool exhausted",
            "severity": "critical",
            "recommended_action": ["Restart"],
            "runbook_steps": [],
        },
        {
            "root_cause": "Pool exhausted",
            "severity": "fatal",
            "recommended_action": "Restart.",
            "runbook_steps": [],
        },
    ],
    ids=["missing-field", "wrong-type", "invalid-enum"],
)
def test_langchain_diagnoser_rejects_structurally_invalid_output(invalid_result):
    fake_model = _FakeChatModel(invalid_result)
    diagnoser = LangChainDiagnoser(fake_model)

    with pytest.raises(StructuredDiagnosisError):
        diagnoser.generate(_event(), _analysis(), [])

    assert fake_model.structured.calls == 2


def test_langchain_diagnoser_retries_score_severity_contradiction():
    contradictory = RootCauseReport(
        root_cause="Payment gateway connection pool exhausted",
        severity="ok",
        recommended_action="No action required.",
        runbook_steps=["1. Monitor the gateway."],
    )
    valid = RootCauseReport(
        root_cause="Payment gateway connection pool exhausted",
        severity="critical",
        recommended_action="Restart the connection pool.",
        runbook_steps=["1. Restart the connection pool."],
    )
    fake_model = _FakeChatModel([contradictory, valid])
    diagnoser = LangChainDiagnoser(fake_model)

    result = diagnoser.generate(_event(), _analysis(), [])

    assert result == valid
    assert fake_model.structured.calls == 2
    retry_prompt = fake_model.structured.prompts[1]
    assert "failed semantic checks" in retry_prompt
    assert "contradicts score 0.90" in retry_prompt
    assert "Corrective" in retry_prompt


def test_langchain_diagnoser_rejects_semantic_contradiction_after_retry():
    contradictory = RootCauseReport(
        root_cause="Normal activity",
        severity="major",
        recommended_action="No action required.",
        runbook_steps=[],
    )
    fake_model = _FakeChatModel([contradictory, contradictory])
    diagnoser = LangChainDiagnoser(fake_model)

    with pytest.raises(SemanticDiagnosisError):
        diagnoser.generate(_event(), _analysis(), [])

    assert fake_model.structured.calls == 2
    retry_prompt = fake_model.structured.prompts[1]
    assert "critical log level is incompatible" in retry_prompt
    assert "Normal activity" not in retry_prompt


def test_langchain_diagnoser_rejects_metric_cited_but_unavailable():
    event = TelemetryEvent(
        id=502,
        service_name="payment-service",
        timestamp="2026-10-06T16:00:00Z",
        log_level="INFO",
        message="Payment timeout",
        metrics={"cpu": None, "error_rate": None},
    )
    analysis = AnomalyAnalysisOutput(
        is_anomaly=True,
        anomaly_score=0.5,
        severity="minor",
        reasoning="Event is anomalous.",
    )
    report = RootCauseReport(
        root_cause="CPU is saturated at 99%",
        severity="minor",
        recommended_action="Restart the service.",
        runbook_steps=["1. Check CPU."],
    )
    fake_model = _FakeChatModel([report, report])
    diagnoser = LangChainDiagnoser(fake_model)

    with pytest.raises(SemanticDiagnosisError):
        diagnoser.generate(event, analysis, [])

    assert "insufficient evidence" in validate_diagnosis_semantics(
        event, analysis, report
    ).errors[0]


def test_langchain_diagnoser_structural_retry_is_specific_without_echoing_output():
    invalid = {"root_cause": "DO_NOT_ECHO_THIS_RESPONSE"}
    valid = RootCauseReport(
        root_cause="Payment gateway connection pool exhausted",
        severity="critical",
        recommended_action="Restart the connection pool.",
        runbook_steps=["1. Restart the connection pool."],
    )
    fake_model = _FakeChatModel([invalid, valid])
    diagnoser = LangChainDiagnoser(fake_model)

    assert diagnoser.generate(_event(), _analysis(), []) == valid

    retry_prompt = fake_model.structured.prompts[1]
    assert fake_model.structured.calls == 2
    assert "failed structural validation" in retry_prompt
    assert "severity" in retry_prompt
    assert "runbook_steps" in retry_prompt
    assert "DO_NOT_ECHO_THIS_RESPONSE" not in retry_prompt


def test_semantic_validator_checks_critical_log_severity():
    report = RootCauseReport(
        root_cause="Gateway response time increased",
        severity="major",
        recommended_action="Inspect the gateway.",
        runbook_steps=[],
    )

    result = validate_diagnosis_semantics(_event(), _analysis(), report)

    assert not result.valid
    assert "critical log level is incompatible with report severity" in result.errors


def test_semantic_validator_checks_cpu_threshold_and_cited_value():
    event = _event("WARNING", {"cpu": 95.5, "error_rate": 0.05})
    analysis = AnomalyAnalysisOutput(
        is_anomaly=True,
        anomaly_score=0.8,
        severity="major",
        reasoning="Anomaly detected.",
    )
    report = RootCauseReport(
        root_cause="CPU at 70% is elevated",
        severity="major",
        recommended_action="Inspect workload.",
        runbook_steps=[],
    )

    result = validate_diagnosis_semantics(event, analysis, report)

    assert not result.valid
    assert "CPU above 90% is incompatible with report severity" in result.errors
    assert "report cites a CPU value inconsistent with telemetry" in result.errors


def test_semantic_validator_checks_error_rate_threshold():
    event = _event("WARNING", {"cpu": 10.0, "error_rate": 0.45})
    analysis = AnomalyAnalysisOutput(
        is_anomaly=True,
        anomaly_score=0.8,
        severity="major",
        reasoning="Anomaly detected.",
    )
    report = RootCauseReport(
        root_cause="Elevated request failures",
        severity="critical",
        recommended_action="Inspect the service.",
        runbook_steps=[],
    )

    result = validate_diagnosis_semantics(event, analysis, report)

    assert not result.valid
    assert "error rate at or above 0.40 is incompatible with report severity" in result.errors


def test_semantic_validator_does_not_infer_conflict_from_monitoring_text():
    event = _event("INFO", {"cpu": 10.0, "error_rate": 0.01})
    analysis = AnomalyAnalysisOutput(
        is_anomaly=False,
        anomaly_score=0.1,
        severity="ok",
        reasoning="Expected behavior.",
    )
    report = RootCauseReport(
        root_cause="Expected request volume",
        severity="ok",
        recommended_action="No action required; continue monitoring.",
        runbook_steps=["Monitor normal service metrics."],
    )

    result = validate_diagnosis_semantics(event, analysis, report)

    assert result.valid
    assert result.errors == ()

def test_langchain_diagnoser_retries_timeout_once():
    valid = RootCauseReport(
        root_cause="Payment gateway connection pool exhausted",
        severity="critical",
        recommended_action="Restart the connection pool.",
        runbook_steps=["1. Restart the connection pool."],
    )
    fake_model = _FakeChatModel([TimeoutError("request timeout"), valid])
    diagnoser = LangChainDiagnoser(fake_model)

    result = diagnoser.generate(_event(), _analysis(), [])

    assert result == valid
    assert fake_model.structured.calls == 2


def test_langchain_diagnoser_raises_timeout_after_failed_retry():
    fake_model = _FakeChatModel([TimeoutError("timeout"), TimeoutError("timeout")])
    diagnoser = LangChainDiagnoser(fake_model)

    with pytest.raises(DiagnosisTimeoutError):
        diagnoser.generate(_event(), _analysis(), [])


def test_langchain_diagnoser_does_not_retry_provider_unavailable():
    fake_model = _FakeChatModel(RuntimeError("provider unavailable"))
    diagnoser = LangChainDiagnoser(fake_model)

    with pytest.raises(DiagnosisProviderError):
        diagnoser.generate(_event(), _analysis(), [])

    assert fake_model.structured.calls == 1
