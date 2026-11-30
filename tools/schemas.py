"""Контракты инструментов: валидация SQL, исполнение, графики, экспорт.

Источник: ``contracts/tool-contracts.md`` §1, §2, §3 и ``contracts/export-contracts.md``.

Направление зависимостей: ``tools`` → ``agent.schemas`` для ``ChartSpec``. Обратного
импорта нет, поэтому цикл не возникает: ``agent.schemas`` — лист графа и не импортирует
``tools``. Определять ``ChartSpec`` дважды запрещено (правило C6: единственное
определение на модель).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent.schemas import (
    AppliedFormula,
    ChartSpec,
    FilterRef,
    ResultColumn,
    ResultTable,
    SummaryBlock,
    TraceCard,
)

# Переэкспорт: потребители контрактов импортируют эти модели из одного места.
__all__ = [
    "ChartBuildResult",
    "ChartRequest",
    "ChartSpec",
    "ExportArtifact",
    "ExportPayload",
    "ExportRequest",
    "ExportResult",
    "ReportParameters",
    "SaveReportRequest",
    "SaveReportResult",
    "SavedReportSummary",
    "SqlExecutionFailure",
    "SqlExecutionRequest",
    "SqlExecutionResult",
    "SqlExecutionSuccess",
    "SqlValidationFailure",
    "SqlValidationRequest",
    "SqlValidationResult",
    "SqlValidationSuccess",
]

#: Коды отказа валидатора (tool-contracts §1.1).
ValidationCode = Literal[
    "EMPTY_STATEMENT",
    "MULTI_STATEMENT",
    "PARSE_ERROR",
    "NOT_A_SELECT",
    "FORBIDDEN_STATEMENT",
    "SYSTEM_TABLE",
    "TABLE_NOT_ALLOWED",
    "COLUMN_NOT_ALLOWED",
    "AMBIGUOUS_COLUMN",
    "SELECT_STAR_NOT_ALLOWED",
    "FORBIDDEN_FUNCTION",
    "SUBQUERY_WRITE",
]

#: Коды отказа исполнителя (tool-contracts §2).
ExecutionCode = Literal[
    "NOT_VALIDATED",
    "EXECUTION_ERROR",
    "TIMEOUT",
    "TOO_MANY_ROWS",
    "READONLY_VIOLATION",
]

# ===========================================================================
# 1. sql_validator
# ===========================================================================


class SqlValidationRequest(BaseModel):
    """Запрос на AST-валидацию. Схема передаётся отдельно (``AllowedSchema``).

    Схема не входит в модель, потому что она строится из ``meta.db`` и проверяется
    отдельным барьером; здесь фиксируется только то, что должен знать вызывающий.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    sql: str = Field(min_length=1, max_length=20_000)
    user_id: str = Field(min_length=1, max_length=64)
    dataset_id: str = Field(min_length=7, max_length=32)
    purpose: Literal["agent_query", "metric_expression"] = "agent_query"


class SqlValidationSuccess(BaseModel):
    """Успешная валидация: нормализованный SQL и то, что он затрагивает."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: Literal[True] = True
    normalized_sql: str = Field(min_length=1)
    referenced_tables: list[str] = Field(default_factory=list)
    referenced_columns: list[str] = Field(default_factory=list)
    cte_names: list[str] = Field(default_factory=list)
    is_aggregated: bool = False
    has_order_by: bool = False


class SqlValidationFailure(BaseModel):
    """Отказ валидации. SQL не исполняется ни при каких условиях (tool-contracts §1, E-2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: Literal[False] = False
    code: ValidationCode
    message: str = Field(min_length=1)
    hint: str = ""
    node_kind: str | None = None
    position: tuple[int, int] | None = None


SqlValidationResult = Annotated[
    SqlValidationSuccess | SqlValidationFailure, Field(discriminator="ok")
]


# ===========================================================================
# 2. sql_executor
# ===========================================================================


class SqlExecutionRequest(BaseModel):
    """Запрос на исполнение уже провалидированного SQL.

    Исполнитель повторно валидирует ``sql`` перед запуском: между шагами текст мог быть
    подменён, и доверять ему без повторной проверки нельзя (E-2).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    sql: str = Field(min_length=1, max_length=20_000)
    user_id: str = Field(min_length=1, max_length=64)
    dataset_id: str = Field(min_length=7, max_length=32)
    max_rows: int = Field(default=500, ge=1, le=5_000)
    timeout_ms: int = Field(default=10_000, ge=100, le=60_000)


class SqlExecutionSuccess(BaseModel):
    """Результат чтения. Значения возвращаются «сырыми»: форматирует ``agent/render.py``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: Literal[True] = True
    columns: list[str] = Field(min_length=1)
    rows: list[tuple[Any, ...]] = Field(default_factory=list)
    row_count: int = Field(ge=0)
    truncated: bool = False
    elapsed_ms: int = Field(ge=0)
    sql_sha256: str = Field(min_length=64, max_length=64)

    @model_validator(mode="after")
    def _counts_are_consistent(self) -> Self:
        if self.row_count != len(self.rows):
            raise ValueError(
                f"row_count={self.row_count} не совпадает с числом строк {len(self.rows)}"
            )
        width = len(self.columns)
        for index, row in enumerate(self.rows):
            if len(row) != width:
                raise ValueError(
                    f"строка {index} содержит {len(row)} значений, ожидалось {width}"
                )
        return self


class SqlExecutionFailure(BaseModel):
    """Типизированный сбой исполнения."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: Literal[False] = False
    code: ExecutionCode
    message: str = Field(min_length=1)
    sqlite_error: str | None = None
    elapsed_ms: int = Field(default=0, ge=0)


SqlExecutionResult = Annotated[
    SqlExecutionSuccess | SqlExecutionFailure, Field(discriminator="ok")
]


# ===========================================================================
# 3. chart_builder
# ===========================================================================


class ChartRequest(BaseModel):
    """Запрос на построение графика из готовых строк результата."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scenario: Literal["comparison", "dynamics", "structure"]
    columns: list[ResultColumn] = Field(min_length=1)
    rows: list[list[Any]] = Field(default_factory=list)
    title: str = Field(min_length=1)
    period_label: str = Field(min_length=1)
    filters_label: str = Field(min_length=1)
    units_label: str = Field(min_length=1)
    preferred_type: Literal["line", "bar", "pie"] | None = None

    @model_validator(mode="after")
    def _rows_match_columns(self) -> Self:
        width = len(self.columns)
        for index, row in enumerate(self.rows):
            if len(row) != width:
                raise ValueError(
                    f"строка {index} содержит {len(row)} значений, ожидалось {width}"
                )
        return self


class ChartBuildResult(BaseModel):
    """Результат построения: либо спецификация, либо причина отказа."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    spec: ChartSpec | None = None
    error: Literal[
        "NO_NUMERIC_COLUMN",
        "EMPTY_DATA",
        "TOO_MANY_CATEGORIES",
    ] | None = None

    @model_validator(mode="after")
    def _result_is_consistent(self) -> Self:
        if not self.ok and self.error is None:
            raise ValueError("неуспешное построение обязано нести код причины")
        if self.ok and self.spec is None:
            raise ValueError("успешное построение обязано вернуть спецификацию графика")
        return self


# ===========================================================================
# 4. Экспорт и сохранённые отчёты
# ===========================================================================

ExportFormat = Literal["csv", "xlsx", "pdf"]


class ReportParameters(BaseModel):
    """Параметры отчёта. Период, фильтры и единицы обязательны к показу (FR-057)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dataset_id: str
    dataset_display_name: str
    scenario: Literal["comparison", "dynamics", "structure"]
    period: str | None = None
    filters: list[FilterRef] = Field(default_factory=list)
    units: list[str] = Field(default_factory=list)
    formulas: list[AppliedFormula] = Field(default_factory=list)
    sql: str | None = None
    card_version: int = Field(ge=1)
    generated_at: datetime


class ExportPayload(BaseModel):
    """Полная полезная нагрузка экспорта.

    Собирается только из готового ``AnalyticsResult``: никаких новых запросов к данным
    при экспорте (инвариант X-1).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    parameters: ReportParameters
    table: ResultTable
    summary: SummaryBlock
    chart: ChartSpec
    trace: TraceCard


class ExportRequest(BaseModel):
    """Запрос на выгрузку в конкретный формат."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    payload: ExportPayload
    format: ExportFormat
    output_dir: Path


class ExportArtifact(BaseModel):
    """Созданный файл. ``degraded`` отмечает отсутствие изображения графика (X-4)."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    format: ExportFormat
    path: Path
    bytes_size: int = Field(gt=0)
    media_type: str = Field(min_length=1)
    degraded: bool = False
    notes: list[str] = Field(default_factory=list)
    sha256: str = Field(min_length=64, max_length=64)


class ExportResult(BaseModel):
    """Результат выгрузки: артефакт либо типизированная причина отказа."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    artifact: ExportArtifact | None = None
    error: Literal[
        "RENDER_FAILED",
        "FONT_MISSING",
        "TOO_LARGE",
        "EMPTY_PAYLOAD",
    ] | None = None
    message: str | None = None

    @model_validator(mode="after")
    def _result_is_consistent(self) -> Self:
        if self.ok and self.artifact is None:
            raise ValueError("успешный экспорт обязан вернуть артефакт")
        if not self.ok and self.error is None:
            raise ValueError("неуспешный экспорт обязан нести код ошибки")
        return self


class SavedReportSummary(BaseModel):
    """Краткая запись о сохранённом отчёте для списка в интерфейсе."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    report_id: str
    name: str = Field(min_length=1, max_length=120)
    dataset_id: str
    dataset_display_name: str
    scenario: Literal["comparison", "dynamics", "structure"]
    created_at: datetime
    is_demo: bool
    row_count: int = Field(ge=0)


class SaveReportRequest(BaseModel):
    """Запрос на сохранение снимка ответа (FR-051)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    user_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    dataset_id: str = Field(min_length=7, max_length=32)
    message_id: str | None = None
    scenario: Literal["comparison", "dynamics", "structure"]
    card_version: int = Field(ge=1)
    snapshot_json: str = Field(min_length=2)


class SaveReportResult(BaseModel):
    """Результат сохранения отчёта."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    report_id: str | None = None
    error: Literal["DUPLICATE_NAME", "EMPTY_NAME", "NOT_ANALYTICS_RESULT"] | None = None
    message: str | None = None

    @model_validator(mode="after")
    def _result_is_consistent(self) -> Self:
        if self.ok and self.report_id is None:
            raise ValueError("успешное сохранение обязано вернуть report_id")
        if not self.ok and self.error is None:
            raise ValueError("неуспешное сохранение обязано нести код ошибки")
        return self
