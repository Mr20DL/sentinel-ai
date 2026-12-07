"""Demo manual: 5 casos de Structured Output (estructura + semantica).

Ejecutar desde la raiz del repo:
    uv run python scripts/demo_structured_output.py
"""

from __future__ import annotations

import sys
from pathlib import Path

from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.domain.diagnosis import validate_diagnosis_semantics
from src.domain.state import AnomalyAnalysisOutput, RootCauseReport, TelemetryEvent


def _event(*, log_level: str = "CRITICAL", metrics: dict | None = None) -> TelemetryEvent:
    return TelemetryEvent(
        id=501,
        service_name="payment-service",
        environment="production",
        timestamp="2026-10-06T16:00:00Z",
        log_level=log_level,
        message="Connection failure to payment gateway API.",
        metrics=metrics or {"cpu": 95.5, "error_rate": 0.45},
    )


def _analysis(*, score: float = 0.9, severity: str = "critical") -> AnomalyAnalysisOutput:
    return AnomalyAnalysisOutput(
        is_anomaly=True,
        anomaly_score=score,
        severity=severity,
        reasoning="Log level 'CRITICAL' is critical/high severity.",
    )


def _check_structural(payload: dict) -> tuple[bool, str]:
    """Mecanismo 1: validacion estructural (schema Pydantic)."""
    try:
        RootCauseReport.model_validate(payload)
    except ValidationError as exc:
        issues = [
            f"{'.'.join(str(p) for p in e['loc']) or '<root>'} ({e['type']})"
            for e in exc.errors(include_input=False, include_context=False, include_url=False)
        ]
        return False, "; ".join(issues)
    return True, "ok"


def _check_semantic(
    event: TelemetryEvent, analysis: AnomalyAnalysisOutput, report: RootCauseReport
) -> tuple[bool, str]:
    """Mecanismo 2: validacion semantica (consistencia con telemetria/score)."""
    result = validate_diagnosis_semantics(event, analysis, report)
    if result.valid:
        return True, "ok"
    return False, " | ".join(result.errors)


CASES = [
    {
        "name": "Caso 1 - valido (estructura + semantica)",
        "event": _event(),
        "analysis": _analysis(),
        "payload": {
            "root_cause": "Payment gateway connection pool exhausted",
            "severity": "critical",
            "recommended_action": "Restart the connection pool and monitor latency.",
            "runbook_steps": ["1. Restart the connection pool.", "2. Monitor error_rate."],
        },
    },
    {
        "name": "Caso 2 - falla estructural (severity fuera de contrato)",
        "event": _event(),
        "analysis": _analysis(),
        "payload": {
            "root_cause": "Payment gateway connection pool exhausted",
            "severity": "fatal",  # no permitido por el schema
            "recommended_action": "Restart the connection pool.",
            "runbook_steps": ["1. Restart the connection pool."],
        },
    },
    {
        "name": "Caso 3 - falla estructural (falta recommended_action)",
        "event": _event(),
        "analysis": _analysis(),
        "payload": {
            "root_cause": "Payment gateway connection pool exhausted",
            "severity": "critical",
            # falta recommended_action
            "runbook_steps": ["1. Restart the connection pool."],
        },
    },
    {
        "name": "Caso 4 - falla semantica (log CRITICAL pero severity major)",
        "event": _event(),
        "analysis": _analysis(),
        "payload": {
            "root_cause": "Gateway response time increased",
            "severity": "major",
            "recommended_action": "Inspect the gateway.",
            "runbook_steps": [],
        },
    },
    {
        "name": "Caso 5 - falla semantica (CPU citada inconsistente y umbral CPU incompatible)",
        "event": _event(log_level="WARNING", metrics={"cpu": 95.5, "error_rate": 0.05}),
        "analysis": _analysis(score=0.8, severity="major"),
        "payload": {
            "root_cause": "CPU at 70% is elevated",
            "severity": "major",
            "recommended_action": "Inspect workload.",
            "runbook_steps": [],
        },
    },
]


def main() -> int:
    passed = 0
    failed = 0
    for case in CASES:
        print(f"\n== {case['name']} ==")
        structural_ok, structural_msg = _check_structural(case["payload"])
        print(f"estructura: {'PASS' if structural_ok else 'FAIL'} ({structural_msg})")
        if not structural_ok:
            print("semantica:  SKIP (no paso estructura)")
            failed += 1
            continue
        report = RootCauseReport.model_validate(case["payload"])
        semantic_ok, semantic_msg = _check_semantic(case["event"], case["analysis"], report)
        print(f"semantica:  {'PASS' if semantic_ok else 'FAIL'} ({semantic_msg})")
        if structural_ok and semantic_ok:
            passed += 1
        else:
            failed += 1

    print(f"\nResumen: {passed} validos, {failed} con fallo/skip")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
