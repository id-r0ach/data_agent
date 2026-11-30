"""Контрактные тесты схем: сериализация, ``frozen``, ``extra=forbid``, дискриминаторы.

Задача T021. Проверяется, что контракты слоёв действительно защищают границы: лишнее
поле не проходит, изменение замороженной модели невозможно, а дискриминированные union
разбираются по своему полю.
"""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from agent.schemas import (
    AgentResponse,
    AnalyticsResult,
    ChartSpec,
    ClarificationRequest,
    RefusalResult,
    ResultColumn,
    ResultTable,
    SummaryBlock,
    TimeoutOrErrorResult,
    TraceCard,
)
from data_layer.schemas import (
    ImportFailure,
    ImportRequest,
    ImportResult,
)
from tools.schemas import (
    ChartBuildResult,
    ExportArtifact,
    ExportPayload,
    SaveReportResult,
    SqlExecutionFailure,
    SqlExecutionSuccess,
    SqlValidationFailure,
    SqlValidationResult,
    SqlValidationSuccess,
)

AGENT_RESPONSE_ADAPTER: TypeAdapter[AgentResponse] = TypeAdapter(AgentResponse)
SQL_VALIDATION_ADAPTER: TypeAdapter[SqlValidationResult] = TypeAdapter(SqlValidationResult)

# --- Вспомогательные конструкторы -------------------------------------------


def _trace(**overrides: object) -> TraceCard:
    base: dict[str, object] = {
        "trace_id": "TR-1",
        "sql": "SELECT c_1 FROM ds_bench0001_t1",
        "sql_executed": True,
        "steps": [],
        "steps_used": 0,
        "total_ms": 100,
    }
    base.update(overrides)
    return TraceCard(**base)  # type: ignore[arg-type]


def _table() -> ResultTable:
    return ResultTable(
        columns=[ResultColumn(name="Сумма", unit="руб.", kind="metric")],
        rows=[[1.0]],
        row_count_total=1,
    )


def _chart() -> ChartSpec:
    return ChartSpec(
        chart_type="bar",
        title="Портфель",
        period_label="январь 2025",
        filters_label="без фильтров",
        units_label="руб.",
        x_field="Продукт",
        y_fields=["Сумма"],
    )


# --- frozen и extra=forbid ---------------------------------------------------


@pytest.mark.contract
@pytest.mark.parametrize(
    "model, payload",
    [
        (ImportRequest, {"user_id": "u", "file_bytes": b"x", "source_filename": "f.xlsx"}),
        (ImportFailure, {"code": "NO_TABLES", "message": "нет данных"}),
        (
            ResultColumn,
            {"name": "Сумма", "unit": "руб.", "decimals": 2, "kind": "metric"},
        ),
        (
            SqlValidationFailure,
            {"code": "NOT_A_SELECT", "message": "не SELECT"},
        ),
        (
            SqlExecutionSuccess,
            {
                "columns": ["c_1"],
                "rows": [(1,)],
                "row_count": 1,
                "elapsed_ms": 1,
                "sql_sha256": "a" * 64,
            },
        ),
    ],
)
def test_models_forbid_extra_fields(model: type, payload: dict[str, object]) -> None:
    """Лишнее поле отвергается — «сырые» dict не просачиваются через границу слоя."""
    with pytest.raises(ValidationError):
        model(**payload, unexpected_field="x")  # type: ignore[call-arg]


@pytest.mark.contract
def test_models_are_frozen() -> None:
    """Замороженную модель нельзя изменить после создания."""
    column = ResultColumn(name="Сумма", kind="metric")
    with pytest.raises(ValidationError):
        column.name = "Другое"  # type: ignore[misc]


@pytest.mark.contract
def test_import_request_rejects_bad_dataset_id() -> None:
    """``dataset_id`` ограничен шаблоном, потому что попадает в физическое имя таблицы."""
    with pytest.raises(ValidationError):
        ImportRequest(
            user_id="u",
            file_bytes=b"x",
            source_filename="f.xlsx",
            dataset_id="bad-id!",  # дефис и восклицательный знак недопустимы
        )


# --- Инвариант атомарности импорта (FR-004) ---------------------------------


@pytest.mark.contract
def test_import_result_rejects_dataset_on_failure() -> None:
    """Неуспешный импорт не может вернуть датасет или профиль (FR-004)."""
    with pytest.raises(ValidationError, match="неуспешный импорт"):
        ImportResult(
            ok=False,
            dataset_id="bench0001",
            errors=[ImportFailure(code="NO_TABLES", message="нет данных")],
        )


@pytest.mark.contract
def test_import_result_requires_errors_on_failure() -> None:
    with pytest.raises(ValidationError, match="хотя бы одну ошибку"):
        ImportResult(ok=False)


@pytest.mark.contract
def test_import_result_rejects_errors_on_success() -> None:
    from tests.conftest import make_profile

    with pytest.raises(ValidationError, match="не может содержать ошибок"):
        ImportResult(
            ok=True,
            dataset_id="bench0001",
            profile=make_profile(),
            errors=[ImportFailure(code="NO_TABLES", message="нет данных")],
        )


# --- Дискриминированные union -----------------------------------------------


@pytest.mark.contract
def test_sql_validation_union_discriminates() -> None:
    success = SQL_VALIDATION_ADAPTER.validate_python({"ok": True, "normalized_sql": "SELECT 1"})
    failure = SQL_VALIDATION_ADAPTER.validate_python(
        {"ok": False, "code": "PARSE_ERROR", "message": "не разобран"}
    )
    assert isinstance(success, SqlValidationSuccess)
    assert isinstance(failure, SqlValidationFailure)


@pytest.mark.contract
def test_sql_validation_union_rejects_unknown_discriminator() -> None:
    with pytest.raises(ValidationError):
        SQL_VALIDATION_ADAPTER.validate_python({"ok": "maybe"})


@pytest.mark.contract
def test_agent_response_union_round_trip() -> None:
    """Все четыре вида ответа сериализуются и разбираются обратно."""
    from agent.schemas import FactLine

    responses: list[AgentResponse] = [
        AnalyticsResult(
            table=_table(),
            chart=_chart(),
            summary=SummaryBlock(facts=[FactLine(text="Сумма: 1.0", numbers=[1.0])]),
            trace=_trace(),
            facts_render="llm_checked",
        ),
        ClarificationRequest(
            question="За какой период считать?",
            blocking_reason="missing_period",
            trace=_trace(sql=None, sql_executed=False),
        ),
        RefusalResult(
            reason_code="destructive_request",
            message="Изменение данных недоступно.",
            alternative="Постройте отчёт с фильтром по просрочке.",
            trace=_trace(sql=None, sql_executed=False),
        ),
        TimeoutOrErrorResult(
            reason_code="deadline_exceeded",
            message="Превышен лимит 180 секунд.",
            trace=_trace(sql=None, sql_executed=False),
        ),
    ]
    for response in responses:
        dumped = response.model_dump(mode="json")
        restored = AGENT_RESPONSE_ADAPTER.validate_python(dumped)
        assert restored.kind == response.kind


@pytest.mark.contract
def test_agent_response_union_rejects_unknown_kind() -> None:
    with pytest.raises(ValidationError):
        AGENT_RESPONSE_ADAPTER.validate_python({"kind": "something_else"})


# --- Прочие дискриминированные и составные результаты ------------------------


@pytest.mark.contract
def test_chart_build_result_consistency() -> None:
    assert ChartBuildResult(ok=True, spec=_chart()).spec is not None
    assert ChartBuildResult(ok=False, error="EMPTY_DATA").error == "EMPTY_DATA"
    with pytest.raises(ValidationError, match="код причины"):
        ChartBuildResult(ok=False)


@pytest.mark.contract
def test_save_report_result_consistency() -> None:
    assert SaveReportResult(ok=True, report_id="rep-1").report_id == "rep-1"
    with pytest.raises(ValidationError, match="report_id"):
        SaveReportResult(ok=True)
    with pytest.raises(ValidationError, match="код ошибки"):
        SaveReportResult(ok=False)


@pytest.mark.contract
def test_export_artifact_requires_positive_size_and_hash() -> None:
    from pathlib import Path

    with pytest.raises(ValidationError):
        ExportArtifact(
            format="csv",
            path=Path("x.csv"),
            bytes_size=0,
            media_type="text/csv",
            sha256="a" * 64,
        )
    with pytest.raises(ValidationError):
        ExportArtifact(
            format="csv",
            path=Path("x.csv"),
            bytes_size=10,
            media_type="text/csv",
            sha256="too-short",
        )


@pytest.mark.contract
def test_sql_execution_failure_carries_code() -> None:
    failure = SqlExecutionFailure(code="TIMEOUT", message="прервано по времени")
    assert failure.ok is False
    assert failure.code == "TIMEOUT"


@pytest.mark.contract
def test_result_table_rejects_ragged_rows() -> None:
    """Ширина строки обязана совпадать с числом колонок."""
    with pytest.raises(ValidationError, match="значений"):
        ResultTable(
            columns=[ResultColumn(name="A", kind="metric"), ResultColumn(name="B", kind="metric")],
            rows=[[1.0]],
            row_count_total=1,
        )


@pytest.mark.contract
def test_sql_execution_success_rejects_mismatched_row_count() -> None:
    with pytest.raises(ValidationError, match="row_count"):
        SqlExecutionSuccess(
            columns=["c_1"],
            rows=[(1,), (2,)],
            row_count=1,
            elapsed_ms=1,
            sql_sha256="b" * 64,
        )


@pytest.mark.contract
def test_export_payload_requires_trace() -> None:
    """Трассировка обязательна и в полезной нагрузке экспорта (FR-056)."""
    from datetime import UTC, datetime

    from tools.schemas import ReportParameters

    with pytest.raises(ValidationError):
        ExportPayload(
            parameters=ReportParameters(
                dataset_id="bench0001",
                dataset_display_name="Д",
                scenario="structure",
                card_version=1,
                generated_at=datetime.now(UTC),
            ),
            table=_table(),
            summary=SummaryBlock(),
            chart=_chart(),
            # trace отсутствует
        )
